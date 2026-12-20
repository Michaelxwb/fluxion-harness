"""[TASK-001] Agent available 关系查询：排除已绑定、分页、权限与软删恢复。"""

from __future__ import annotations

import io
import uuid
import zipfile
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from muad_console_platform.api.security import CSRF_COOKIE, CSRF_HEADER
from muad_console_platform.application.auth_service import hash_password
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.models.auth import ROLE_BUILDER, ConsoleAccount
from muad_console_platform.infrastructure.models.control import PlatformUser
from muad_console_platform.main import app
from sqlalchemy import text

from console_platform.conftest import ADMIN_PASSWORD, TenantContext
from tests.internal_service import internal_service_token  # noqa: F401  (fixture 注册)


def _headers(tenant: TenantContext) -> dict[str, str]:
    return {"X-Tenant-Id": tenant.tenant_id}


async def _make_agent(client: AsyncClient, tenant: TenantContext) -> str:
    created = await client.post(
        "/api/v1/agents",
        json={
            "key": f"avail-{uuid.uuid4().hex[:8]}",
            "name": "Available Agent",
            "instructions": "inst",
            "model_id": str(tenant.model_id),
        },
        headers=_headers(tenant),
    )
    assert created.status_code == 200, created.text
    return created.json()["data"]["id"]


async def _make_skill(
    client: AsyncClient, tenant: TenantContext, *, source: str = "ADMIN"
) -> str:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "SKILL.md",
            "---\nname: Available Skill\ndescription: available test.\n"
            "invocation_contract:\n  version: 1\n  invocation: argv\n  schema:\n"
            "    type: object\n    properties: {}\n    additionalProperties: false\n"
            "---\n\n# Available\n",
        )
        archive.writestr("scripts/run.py", "print(1)\n")
    response = await client.post(
        "/api/v1/skills/import",
        files={"file": ("skill.zip", buffer.getvalue(), "application/zip")},
        data={
            "version": "1.0.0",
            "key": f"avail-{uuid.uuid4().hex[:8]}",
            "source": source,
        },
        headers=_headers(tenant),
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"]


async def _make_mcp(client: AsyncClient, tenant: TenantContext) -> str:
    response = await client.post(
        "/api/v1/mcp-servers",
        json={
            "name": "Available MCP",
            "key": f"avail-mcp-{uuid.uuid4().hex[:8]}",
            "endpoint": "http://127.0.0.1:9/mcp",
            "enabled": True,
        },
        headers=_headers(tenant),
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["mcp_id"]


async def _make_users(tenant: TenantContext, count: int) -> list[tuple[str, str]]:
    factory = get_session_factory()
    rows: list[tuple[str, str]] = []
    async with factory() as session:
        for _ in range(count):
            code = f"avail-u-{uuid.uuid4().hex[:10]}"
            user = PlatformUser(
                tenant_id=tenant.tenant_id,
                user_code=code,
                display_name=f"Available User {uuid.uuid4().hex[:4]}",
            )
            session.add(user)
            await session.flush()
            rows.append((str(user.id), code))
        await session.commit()
    return rows


async def _page(client: AsyncClient, tenant: TenantContext, path: str, **params: object) -> dict:
    response = await client.get(
        path,
        params=params,
        headers=_headers(tenant),
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.fixture
async def builder_client(tenant: TenantContext) -> AsyncIterator[AsyncClient]:
    """同租户 BUILDER 会话：available-users 的 ADMIN 边界用真实登录裁决。"""
    username = f"builder-{uuid.uuid4().hex[:8]}"
    factory = get_session_factory()
    async with factory() as session:
        account = ConsoleAccount(
            tenant_id=tenant.tenant_id,
            username=username,
            display_name="Console Builder",
            password_hash=hash_password(ADMIN_PASSWORD),
            role=ROLE_BUILDER,
        )
        session.add(account)
        await session.commit()
        account_id = account.id
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": ADMIN_PASSWORD},
            headers=_headers(tenant),
        )
        assert login.status_code == 200, login.text
        csrf = client.cookies.get(CSRF_COOKIE)
        assert csrf
        client.headers[CSRF_HEADER] = csrf
        yield client
    async with factory() as session:
        for statement in (
            "DELETE FROM control.console_session WHERE account_id = :account_id",
            "DELETE FROM control.console_account WHERE id = :account_id",
        ):
            await session.execute(text(statement), {"account_id": account_id})


async def test_available_relations_exclude_bound_and_system(
    client: AsyncClient, tenant: TenantContext
) -> None:
    agent_id = await _make_agent(client, tenant)
    skill_bound = await _make_skill(client, tenant)
    skill_free = await _make_skill(client, tenant)
    skill_system = await _make_skill(client, tenant, source="SYSTEM")
    mcp_bound = await _make_mcp(client, tenant)
    mcp_free = await _make_mcp(client, tenant)
    user_bound, user_bound_code = (await _make_users(tenant, 1))[0]
    user_free, _ = (await _make_users(tenant, 1))[0]

    bound_skill = await client.post(
        f"/api/v1/agents/{agent_id}/skills/{skill_bound}", headers=_headers(tenant)
    )
    assert bound_skill.status_code == 200, bound_skill.text
    bound_mcp = await client.post(
        f"/api/v1/agents/{agent_id}/mcp-servers/{mcp_bound}", headers=_headers(tenant)
    )
    assert bound_mcp.status_code == 200, bound_mcp.text
    granted = await client.post(
        f"/api/v1/agents/{agent_id}/users/{user_bound}", headers=_headers(tenant)
    )
    assert granted.status_code == 200, granted.text

    skills = await _page(client, tenant, f"/api/v1/agents/{agent_id}/available-skills", page_size=100)
    skill_ids = {item["skill_id"] for item in skills["items"]}
    assert skill_bound not in skill_ids
    assert skill_system not in skill_ids
    assert skill_free in skill_ids

    mcps = await _page(client, tenant, f"/api/v1/agents/{agent_id}/available-mcps", page_size=100)
    mcp_ids = {item["mcp_id"] for item in mcps["items"]}
    assert mcp_bound not in mcp_ids
    assert mcp_free in mcp_ids

    users = await _page(client, tenant, f"/api/v1/agents/{agent_id}/available-users", page_size=100)
    user_ids = {item["user_id"] for item in users["items"]}
    assert user_bound not in user_ids
    assert user_free in user_ids
    assert users["total"] == 1


async def test_available_users_default_page_and_keyword(
    client: AsyncClient, tenant: TenantContext
) -> None:
    agent_id = await _make_agent(client, tenant)
    users = await _make_users(tenant, 16)

    first = await _page(client, tenant, f"/api/v1/agents/{agent_id}/available-users")
    assert first["page"] == 1
    assert first["page_size"] == 15
    assert first["total"] == 16
    assert len(first["items"]) == 15

    second = await _page(
        client, tenant, f"/api/v1/agents/{agent_id}/available-users", page=2
    )
    assert second["page"] == 2
    assert len(second["items"]) == 1

    keyword = users[0][1]
    matched = await _page(
        client,
        tenant,
        f"/api/v1/agents/{agent_id}/available-users",
        keyword=keyword,
    )
    assert matched["total"] == 1
    assert matched["items"][0]["user_code"] == keyword


async def test_soft_deleted_binding_returns_to_available(
    client: AsyncClient, tenant: TenantContext
) -> None:
    agent_id = await _make_agent(client, tenant)
    skill_id = await _make_skill(client, tenant)
    mcp_id = await _make_mcp(client, tenant)
    user_id, _ = (await _make_users(tenant, 1))[0]

    for path in (
        f"/api/v1/agents/{agent_id}/skills/{skill_id}",
        f"/api/v1/agents/{agent_id}/mcp-servers/{mcp_id}",
        f"/api/v1/agents/{agent_id}/users/{user_id}",
    ):
        response = await client.post(path, headers=_headers(tenant))
        assert response.status_code == 200, response.text

    for path in (
        f"/api/v1/agents/{agent_id}/skills/{skill_id}",
        f"/api/v1/agents/{agent_id}/mcp-servers/{mcp_id}",
        f"/api/v1/agents/{agent_id}/users/{user_id}",
    ):
        response = await client.delete(path, headers=_headers(tenant))
        assert response.status_code == 200, response.text

    skills = await _page(client, tenant, f"/api/v1/agents/{agent_id}/available-skills", page_size=100)
    assert skill_id in {item["skill_id"] for item in skills["items"]}
    mcps = await _page(client, tenant, f"/api/v1/agents/{agent_id}/available-mcps", page_size=100)
    assert mcp_id in {item["mcp_id"] for item in mcps["items"]}
    users = await _page(client, tenant, f"/api/v1/agents/{agent_id}/available-users", page_size=100)
    assert user_id in {item["user_id"] for item in users["items"]}


async def test_available_users_requires_admin(
    client: AsyncClient,
    builder_client: AsyncClient,
    tenant: TenantContext,
) -> None:
    agent_id = await _make_agent(client, tenant)
    await _make_skill(client, tenant)

    denied = await builder_client.get(
        f"/api/v1/agents/{agent_id}/available-users", headers=_headers(tenant)
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "FORBIDDEN"

    # Skill/MCP available 与各自绑定点同为已认证操作。
    allowed = await builder_client.get(
        f"/api/v1/agents/{agent_id}/available-skills", headers=_headers(tenant)
    )
    assert allowed.status_code == 200, allowed.text

    unknown = await client.get(
        f"/api/v1/agents/{uuid.uuid4()}/available-users", headers=_headers(tenant)
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "AGENT_NOT_FOUND"


async def test_relations_bound_to_one_agent_stay_available_for_another(
    client: AsyncClient, tenant: TenantContext
) -> None:
    """同一用户/Skill/MCP 可分别绑定到多个 Agent，已绑定 A 不排除其出现在 B。"""
    agent_a = await _make_agent(client, tenant)
    agent_b = await _make_agent(client, tenant)
    skill_id = await _make_skill(client, tenant)
    mcp_id = await _make_mcp(client, tenant)
    user_id, _ = (await _make_users(tenant, 1))[0]

    for path in (
        f"/api/v1/agents/{agent_a}/skills/{skill_id}",
        f"/api/v1/agents/{agent_a}/mcp-servers/{mcp_id}",
        f"/api/v1/agents/{agent_a}/users/{user_id}",
    ):
        response = await client.post(path, headers=_headers(tenant))
        assert response.status_code == 200, response.text

    skills_b = await _page(
        client, tenant, f"/api/v1/agents/{agent_b}/available-skills", page_size=100
    )
    mcps_b = await _page(
        client, tenant, f"/api/v1/agents/{agent_b}/available-mcps", page_size=100
    )
    users_b = await _page(
        client, tenant, f"/api/v1/agents/{agent_b}/available-users", page_size=100
    )
    assert skill_id in {item["skill_id"] for item in skills_b["items"]}
    assert mcp_id in {item["mcp_id"] for item in mcps_b["items"]}
    assert user_id in {item["user_id"] for item in users_b["items"]}

    for path in (
        f"/api/v1/agents/{agent_b}/skills/{skill_id}",
        f"/api/v1/agents/{agent_b}/mcp-servers/{mcp_id}",
        f"/api/v1/agents/{agent_b}/users/{user_id}",
    ):
        response = await client.post(path, headers=_headers(tenant))
        assert response.status_code == 200, response.text

    for agent_id in (agent_a, agent_b):
        skills = await _page(
            client, tenant, f"/api/v1/agents/{agent_id}/skills", page_size=100
        )
        mcps = await _page(
            client, tenant, f"/api/v1/agents/{agent_id}/mcp-servers", page_size=100
        )
        users = await _page(
            client, tenant, f"/api/v1/agents/{agent_id}/users", page_size=100
        )
        assert skill_id in {item["skill_id"] for item in skills["items"]}
        assert mcp_id in {item["mcp_server_id"] for item in mcps["items"]}
        assert user_id in {item["user_id"] for item in users["items"]}
