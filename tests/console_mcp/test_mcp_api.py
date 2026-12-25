"""06 TASK-003 验收测试：E-02 / B-03 / B-04 + 连接测试（S-03 前置）。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from muad_console_platform.api.security import CSRF_COOKIE, CSRF_HEADER
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.models.mcp import AgentMcpBinding, McpUserGrant
from muad_console_platform.main import app
from sqlalchemy import text

from console_mcp.conftest import create_mcp, mcp_env, probe_url, tenant_headers

TENANT_HEADERS_KEY = "x-tenant-id"


def _status_code(json_body: dict[str, Any]) -> str:
    return str(json_body["data"]["connection_status"])


async def _fetch_secret(tenant_id: str, mcp_id: str) -> str | None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        row = await session.scalar(
            text("SELECT auth_secret FROM control.mcp_server WHERE id = :id"),
            {"id": mcp_id},
        )
    del tenant_id
    return row


async def test_config_invalid(client: AsyncClient, env: dict[str, object]) -> None:
    session_factory = get_session_factory()

    async def _server_count() -> int:
        async with session_factory() as session:
            return int(
                await session.scalar(
                    text("SELECT count(*) FROM control.mcp_server WHERE tenant_id = :tenant_id"),
                    {"tenant_id": str(env["tenant_id"])},
                )
            )

    before = await _server_count()
    invalid_transport = await create_mcp(
        client, env, endpoint="http://127.0.0.1:9/mcp", extra={"transport": "stdio"}
    )
    assert invalid_transport.status_code == 400, invalid_transport.text
    assert invalid_transport.json()["code"] == "MCP_CONFIG_INVALID"

    invalid_endpoint = await create_mcp(client, env, endpoint="ftp://example.invalid/mcp")
    assert invalid_endpoint.status_code == 400
    assert invalid_endpoint.json()["code"] == "MCP_CONFIG_INVALID"
    assert await _server_count() == before, "非法配置不得落库"

    created = await create_mcp(client, env, endpoint="http://127.0.0.1:9/mcp", key="mcp-valid")
    assert created.status_code == 200, created.text
    mcp_id = created.json()["data"]["mcp_id"]
    edit_transport = await client.put(
        f"/api/v1/mcp-servers/{mcp_id}",
        json={"transport": "stdio"},
        headers=tenant_headers(env),
    )
    assert edit_transport.status_code == 400
    assert edit_transport.json()["code"] == "MCP_CONFIG_INVALID"

    listing = await client.get(
        "/api/v1/mcp-servers", params={"keyword": "mcp-"}, headers=tenant_headers(env)
    )
    keys = {item["key"] for item in listing.json()["data"]["items"]}
    assert keys == {"mcp-valid"}
    assert await _server_count() == before + 1


async def test_secret(client: AsyncClient, env: dict[str, object], caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("DEBUG"):
        created = await create_mcp(
            client, env, endpoint="http://127.0.0.1:9/mcp", extra={"auth_secret": "plain-secret-value"}
        )
    assert created.status_code == 200
    mcp_id = created.json()["data"]["mcp_id"]

    detail = await client.get(f"/api/v1/mcp-servers/{mcp_id}", headers=tenant_headers(env))
    assert detail.status_code == 200
    body = detail.json()["data"]
    assert body["auth_secret_configured"] is True
    assert "plain-secret-value" not in detail.text

    listing = await client.get("/api/v1/mcp-servers", headers=tenant_headers(env))
    assert "plain-secret-value" not in listing.text

    stored = await _fetch_secret(str(env["tenant_id"]), mcp_id)
    assert stored == "plain-secret-value"

    with caplog.at_level("DEBUG"):
        updated = await client.put(
            f"/api/v1/mcp-servers/{mcp_id}",
            json={"auth_secret": "rotated-secret-value"},
            headers=tenant_headers(env),
        )
    assert updated.status_code == 200
    assert await _fetch_secret(str(env["tenant_id"]), mcp_id) == "rotated-secret-value"
    assert "rotated-secret-value" not in updated.text
    assert "plain-secret-value" not in caplog.text, "Secret 明文不得进入日志"
    assert "rotated-secret-value" not in caplog.text, "Secret 明文不得进入日志"

    session_factory = get_session_factory()
    async with session_factory() as session:
        audits = (
            await session.execute(
                text(
                    "SELECT before_json, after_json FROM control.config_audit_log "
                    "WHERE resource_type = 'MCP_SERVER' AND tenant_id = :tenant_id"
                ),
                {"tenant_id": str(env["tenant_id"])},
            )
        ).all()
    assert audits, "config_audit_log 必须记录 mcp_server 变更"
    assert all("secret-value" not in str(entry) for entry in audits)


async def test_b04_envelope_pagination_and_counts(
    client: AsyncClient, env: dict[str, object]
) -> None:
    b04_key = f"mcp-{uuid.uuid4()}"
    first = await create_mcp(client, env, endpoint="http://127.0.0.1:9/mcp", key=b04_key)
    second = await create_mcp(
        client,
        env,
        endpoint="http://127.0.0.1:9/mcp",
        key=f"mcp-{uuid.uuid4()}",
        extra={"enabled": False, "user_scope": "ALL"},
    )
    assert first.status_code == 200 and second.status_code == 200
    first_id = first.json()["data"]["mcp_id"]

    session_factory = get_session_factory()
    async with session_factory() as session:
        session.add_all(
            [
                McpUserGrant(
                    mcp_server_id=uuid.UUID(first_id),
                    user_id=uuid.UUID(str(env["actor_user_id"])),
                    granted_by=uuid.UUID(str(env["admin_id"])),
                ),
                AgentMcpBinding(
                    agent_id=uuid.UUID(str(env["agent_id"])),
                    mcp_server_id=uuid.UUID(first_id),
                ),
            ]
        )
        await session.commit()

    listing = await client.get("/api/v1/mcp-servers", headers=tenant_headers(env))
    assert listing.status_code == 200
    envelope = listing.json()
    for field in ("code", "msg", "data", "trace_id", "request_id", "timestamp"):
        assert field in envelope
    page = envelope["data"]
    for field in ("items", "page", "page_size", "total"):
        assert field in page
    by_id = {item["mcp_id"]: item for item in page["items"]}
    assert by_id[first_id]["tool_count"] == 0
    assert by_id[first_id]["using_agent_count"] == 1
    assert by_id[first_id]["selected_user_count"] == 1
    assert by_id[first_id]["transport"] == "streamable-http"

    disabled_only = await client.get(
        "/api/v1/mcp-servers", params={"enabled": "false"}, headers=tenant_headers(env)
    )
    assert disabled_only.json()["data"]["total"] == 1
    scoped = await client.get(
        "/api/v1/mcp-servers", params={"user_scope": "ALL"}, headers=tenant_headers(env)
    )
    assert scoped.json()["data"]["total"] == 1

    for bad in ({"page": 0}, {"page_size": 0}, {"page_size": 101}):
        rejected = await client.get(
            "/api/v1/mcp-servers", params=bad, headers=tenant_headers(env)
        )
        assert rejected.status_code == 422

    detail = await client.get(f"/api/v1/mcp-servers/{first_id}", headers=tenant_headers(env))
    detail_body = detail.json()["data"]
    assert detail_body["tool_catalog_revision"] == 0
    assert detail_body["connect_timeout_ms"] == 5000
    assert detail_body["tool_cache_ttl_sec"] == 300
    assert detail_body["auth_config"] == {"headers": {}, "secret_header": None}

    duplicate = await create_mcp(
        client, env, endpoint="http://127.0.0.1:9/mcp", key=b04_key
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "MCP_KEY_EXISTS"
    # 专用码必须把冲突的 key 带进 msg（通用 COMMON_CONFLICT 无占位符）
    assert b04_key in duplicate.json()["msg"]

    updated = await client.put(
        f"/api/v1/mcp-servers/{first_id}",
        json={"name": "Renamed MCP", "connect_timeout_ms": 2000},
        headers=tenant_headers(env),
    )
    assert updated.status_code == 200
    updated_body = updated.json()["data"]
    assert updated_body["mcp_id"] == first_id
    assert updated_body["tool_catalog_revision"] == 0
    renamed = await client.get(f"/api/v1/mcp-servers/{first_id}", headers=tenant_headers(env))
    assert renamed.json()["data"]["name"] == "Renamed MCP"
    assert renamed.json()["data"]["connect_timeout_ms"] == 2000

    removed = await client.delete(f"/api/v1/mcp-servers/{first_id}", headers=tenant_headers(env))
    assert removed.status_code == 200
    missing = await client.get(f"/api/v1/mcp-servers/{first_id}", headers=tenant_headers(env))
    assert missing.status_code == 404
    assert missing.json()["code"] == "COMMON_NOT_FOUND"
    after_delete = await client.get("/api/v1/mcp-servers", headers=tenant_headers(env))
    assert first_id not in {item["mcp_id"] for item in after_delete.json()["data"]["items"]}

    unknown = await client.get(
        f"/api/v1/mcp-servers/{uuid.uuid4()}", headers=tenant_headers(env)
    )
    assert unknown.status_code == 404


async def test_connection_test_probe(
    client: AsyncClient, env: dict[str, object], probe_url: str
) -> None:
    created = await create_mcp(client, env, endpoint=probe_url)
    assert created.status_code == 200, created.text
    mcp_id = created.json()["data"]["mcp_id"]

    tested = await client.post(
        f"/api/v1/mcp-servers/{mcp_id}/test", json={}, headers=tenant_headers(env)
    )
    assert tested.status_code == 200, tested.text
    body = tested.json()["data"]
    assert _status_code(tested.json()) == "AVAILABLE"
    assert body["connection_status"] == "AVAILABLE"
    assert isinstance(body["latency_ms"], int) and body["latency_ms"] >= 0
    assert body["server_info"]["name"]
    assert "tested_at" in body

    detail = await client.get(f"/api/v1/mcp-servers/{mcp_id}", headers=tenant_headers(env))
    assert detail.json()["data"]["connection_status"] == "AVAILABLE"
    assert detail.json()["data"]["tool_count"] == 0
    assert detail.json()["data"]["tool_catalog_revision"] == 0

    dead = await create_mcp(client, env, endpoint="http://127.0.0.1:9/mcp")
    dead_id = dead.json()["data"]["mcp_id"]
    failed = await client.post(
        f"/api/v1/mcp-servers/{dead_id}/test",
        json={"timeout_ms": 500},
        headers=tenant_headers(env),
    )
    assert failed.status_code == 200
    failed_body = failed.json()["data"]
    assert failed_body["connection_status"] == "UNAVAILABLE"
    assert failed_body["error_code"]
    detail_after = await client.get(
        f"/api/v1/mcp-servers/{dead_id}", headers=tenant_headers(env)
    )
    assert detail_after.json()["data"]["connection_status"] == "UNAVAILABLE"
    assert "secret" not in failed.text.lower() or "auth_secret_configured" in failed.text


def test_module_exports_env_fixture_names() -> None:
    assert mcp_env and probe_url and create_mcp and tenant_headers


async def test_auth_secret_reaches_probe_end_to_end(
    client: AsyncClient, env: dict[str, object], probe_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DB auth_secret → service → Authorization 头端到端：正确密钥可用，错误密钥不可用。"""
    secret = "probe-auth-secret"
    created = await create_mcp(
        client, env, endpoint=probe_url, key="mcp-auth", extra={"auth_secret": secret}
    )
    assert created.status_code == 200, created.text
    mcp_id = created.json()["data"]["mcp_id"]

    monkeypatch.setenv("MCP_PROBE_REQUIRE_AUTH", secret)
    tested = await client.post(
        f"/api/v1/mcp-servers/{mcp_id}/test", json={}, headers=tenant_headers(env)
    )
    assert tested.status_code == 200
    assert tested.json()["data"]["connection_status"] == "AVAILABLE"
    discovered = await client.post(
        f"/api/v1/mcp-servers/{mcp_id}/discover-tools", headers=tenant_headers(env)
    )
    assert discovered.status_code == 200, discovered.text
    assert discovered.json()["data"]["tool_count"] == 2

    rotated = await client.put(
        f"/api/v1/mcp-servers/{mcp_id}",
        json={"auth_secret": "wrong-secret"},
        headers=tenant_headers(env),
    )
    assert rotated.status_code == 200
    rejected = await client.post(
        f"/api/v1/mcp-servers/{mcp_id}/test", json={}, headers=tenant_headers(env)
    )
    assert rejected.json()["data"]["connection_status"] == "UNAVAILABLE"


async def test_agents_endpoint_lists_bound_agents(
    client: AsyncClient, env: dict[str, object], probe_url: str
) -> None:
    created = await create_mcp(client, env, endpoint=probe_url, key="mcp-agents")
    mcp_id = created.json()["data"]["mcp_id"]

    empty = await client.get(
        f"/api/v1/mcp-servers/{mcp_id}/agents", headers=tenant_headers(env)
    )
    assert empty.status_code == 200
    assert empty.json()["data"]["total"] == 0

    bound = await client.post(
        f"/api/v1/agents/{env['agent_id']}/mcp-servers/{mcp_id}", headers=tenant_headers(env)
    )
    assert bound.status_code == 200, bound.text

    listed = await client.get(
        f"/api/v1/mcp-servers/{mcp_id}/agents", headers=tenant_headers(env)
    )
    assert listed.status_code == 200
    data = listed.json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["agent_id"] == str(env["agent_id"])
    assert data["items"][0]["key"]
    assert data["items"][0]["enabled"] is True

    missing = await client.get(
        f"/api/v1/mcp-servers/{uuid.uuid4()}/agents", headers=tenant_headers(env)
    )
    assert missing.status_code == 404


async def test_builder_can_crud_but_not_manage_scope_or_grants(
    client: AsyncClient, env: dict[str, object]
) -> None:
    from muad_console_platform.application.auth_service import hash_password
    from muad_console_platform.infrastructure.models.auth import ROLE_BUILDER, ConsoleAccount

    username = f"builder-{uuid.uuid4()}"
    password = "console-builder-password"
    session_factory = get_session_factory()
    async with session_factory() as session:
        builder = ConsoleAccount(
            tenant_id=str(env["tenant_id"]),
            username=username,
            display_name="Builder",
            password_hash=hash_password(password),
            role=ROLE_BUILDER,
        )
        session.add(builder)
        await session.commit()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as builder_client:
        login = await builder_client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": password},
            headers=tenant_headers(env),
        )
        assert login.status_code == 200, login.text
        builder_client.headers[CSRF_HEADER] = login.cookies.get(CSRF_COOKIE) or ""

        created = await create_mcp(
            builder_client, env, endpoint="http://127.0.0.1:9/mcp", key="mcp-builder"
        )
        assert created.status_code == 200
        mcp_id = created.json()["data"]["mcp_id"]

        forbidden_scope = await builder_client.put(
            f"/api/v1/mcp-servers/{mcp_id}/user-scope",
            json={"user_scope": "ALL"},
            headers=tenant_headers(env),
        )
        assert forbidden_scope.status_code == 403
        assert forbidden_scope.json()["code"] == "FORBIDDEN"

        forbidden_grant = await builder_client.post(
            f"/api/v1/mcp-servers/{mcp_id}/users/{env['actor_user_id']}",
            headers=tenant_headers(env),
        )
        assert forbidden_grant.status_code == 403
        assert forbidden_grant.json()["code"] == "FORBIDDEN"

    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM control.console_session WHERE account_id = :account_id"),
            {"account_id": builder.id},
        )
        row = await session.get(ConsoleAccount, builder.id)
        assert row is not None
        await session.delete(row)
        await session.commit()


CAPABILITY_ADJUDICATOR = {
    "role": "COMMAND_ADJUDICATOR",
    "tool": "judge",
    "request_map": {"cmd": "command"},
    "verdict_paths": {"decision": "data.decision", "reason": "data.reason"},
}


@pytest.mark.integration
async def test_duplicate_command_adjudicator_returns_400(
    client: AsyncClient, env: dict[str, object]
) -> None:
    """同租户第二个 COMMAND_ADJUDICATOR → ValueError 映射为 400，而不是 500。"""
    first = await create_mcp(
        client,
        env,
        endpoint="http://127.0.0.1:9/mcp",
        key="mcp-adj-first",
        extra={"capabilities": [CAPABILITY_ADJUDICATOR]},
    )
    assert first.status_code == 200, first.text  # 创建期无 catalog，跳过 tool 校验

    second = await create_mcp(
        client,
        env,
        endpoint="http://127.0.0.1:9/mcp",
        key="mcp-adj-second",
        extra={"capabilities": [CAPABILITY_ADJUDICATOR]},
    )
    assert second.status_code == 400, second.text
    assert second.json()["code"] == "COMMON_BAD_REQUEST"
