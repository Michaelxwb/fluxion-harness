"""[S-02][E-03][B-05] MCP 用户范围与指定用户 API（真实 HTTP + 真实 PostgreSQL）。"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from console_mcp.conftest import create_mcp, tenant_headers


async def _registered_mcp(client: AsyncClient, env: dict[str, object]) -> str:
    created = await create_mcp(client, env, endpoint="http://127.0.0.1:9/mcp")
    assert created.status_code == 200
    return str(created.json()["data"]["mcp_id"])


async def test_s02_user_scope_and_grants(client: AsyncClient, env: dict[str, object]) -> None:
    """[S-02] 范围切换/添加/列表/移除/软删重建；只创建 McpUserGrant。"""
    mcp_id = await _registered_mcp(client, env)

    scope = await client.put(
        f"/api/v1/mcp-servers/{mcp_id}/user-scope",
        json={"user_scope": "ALL"},
        headers=tenant_headers(env),
    )
    assert scope.status_code == 200, scope.text
    assert scope.json()["data"]["user_scope"] == "ALL"

    back = await client.put(
        f"/api/v1/mcp-servers/{mcp_id}/user-scope",
        json={"user_scope": "SELECTED"},
        headers=tenant_headers(env),
    )
    assert back.status_code == 200

    empty = await client.get(f"/api/v1/mcp-servers/{mcp_id}/users", headers=tenant_headers(env))
    assert empty.status_code == 200
    assert empty.json()["data"]["items"] == []
    assert empty.json()["data"]["total"] == 0

    from muad_console_platform.infrastructure.db import get_session_factory
    from muad_console_platform.infrastructure.models.control import AgentAccessGrant
    from muad_console_platform.infrastructure.models.mcp import (
        AgentMcpBinding,
    )
    from muad_console_platform.infrastructure.models.mcp import (
        McpUserGrant as GrantModel,
    )
    from sqlalchemy import func, select

    async with get_session_factory()() as session:
        access_before = (
            await session.execute(
                select(func.count()).select_from(AgentAccessGrant).where(
                    AgentAccessGrant.user_id == uuid.UUID(str(env["actor_user_id"]))
                )
            )
        ).scalar_one()
        bindings_before = (
            await session.execute(
                select(func.count()).select_from(AgentMcpBinding).where(
                    AgentMcpBinding.mcp_server_id == uuid.UUID(mcp_id)
                )
            )
        ).scalar_one()

    granted = await client.post(
        f"/api/v1/mcp-servers/{mcp_id}/users/{env['actor_user_id']}",
        headers=tenant_headers(env),
    )
    assert granted.status_code == 200, granted.text
    grant = granted.json()["data"]
    assert grant["user_id"] == str(env["actor_user_id"])
    assert grant["display_name"] == "Actor"

    async with get_session_factory()() as session:
        grants = (
            await session.execute(
                select(GrantModel).where(
                    GrantModel.mcp_server_id == uuid.UUID(mcp_id),
                    GrantModel.user_id == uuid.UUID(str(env["actor_user_id"])),
                )
            )
        ).scalars().all()
        assert len(grants) == 1
        assert not hasattr(grants[0], "expires_at")
        access_after = (
            await session.execute(
                select(func.count()).select_from(AgentAccessGrant).where(
                    AgentAccessGrant.user_id == uuid.UUID(str(env["actor_user_id"]))
                )
            )
        ).scalar_one()
        bindings_after = (
            await session.execute(
                select(func.count()).select_from(AgentMcpBinding).where(
                    AgentMcpBinding.mcp_server_id == uuid.UUID(mcp_id)
                )
            )
        ).scalar_one()
    assert access_after == access_before  # 不创建 AgentAccessGrant
    assert bindings_after == bindings_before  # 不创建 AgentMcpBinding

    listed = (
        await client.get(f"/api/v1/mcp-servers/{mcp_id}/users", headers=tenant_headers(env))
    ).json()["data"]
    assert listed["total"] == 1
    assert [item["user_id"] for item in listed["items"]] == [str(env["actor_user_id"])]

    removed = await client.delete(
        f"/api/v1/mcp-servers/{mcp_id}/users/{env['actor_user_id']}",
        headers=tenant_headers(env),
    )
    assert removed.status_code == 200
    after_remove = (
        await client.get(f"/api/v1/mcp-servers/{mcp_id}/users", headers=tenant_headers(env))
    ).json()["data"]
    assert after_remove["items"] == []

    again = await client.delete(
        f"/api/v1/mcp-servers/{mcp_id}/users/{env['actor_user_id']}",
        headers=tenant_headers(env),
    )
    assert again.status_code == 404
    assert again.json()["code"] == "COMMON_NOT_FOUND"

    regranted = await client.post(
        f"/api/v1/mcp-servers/{mcp_id}/users/{env['actor_user_id']}",
        headers=tenant_headers(env),
    )
    assert regranted.status_code == 200  # 撤销=软删除，可重新创建


async def test_e03_duplicate_grant_is_idempotent(
    client: AsyncClient, env: dict[str, object]
) -> None:
    """[E-03] 重复授权已激活的 Grant → 幂等：返回既有记录，不新增行、不重复写审计。

    与「用户↔Agent 授权」（GrantService.grant）口径一致；此前这里抛 COMMON_CONFLICT。
    """
    from muad_console_platform.infrastructure.db import get_session_factory
    from sqlalchemy import text

    mcp_id = await _registered_mcp(client, env)
    user_id = str(env["actor_user_id"])
    url = f"/api/v1/mcp-servers/{mcp_id}/users/{user_id}"

    first = await client.post(url, headers=tenant_headers(env))
    assert first.status_code == 200

    async def _audit_count() -> int:
        async with get_session_factory()() as session:
            return int(
                await session.scalar(
                    text(
                        "SELECT count(*) FROM control.config_audit_log "
                        "WHERE resource_type = 'MCP_SERVER' AND action = 'UPDATE' "
                        "AND resource_id = CAST(:rid AS uuid)"
                    ),
                    {"rid": mcp_id},
                )
                or 0
            )

    audits_after_first = await _audit_count()

    duplicate = await client.post(url, headers=tenant_headers(env))
    assert duplicate.status_code == 200
    assert duplicate.json()["data"]["user_id"] == user_id

    async with get_session_factory()() as session:
        active_rows = await session.scalar(
            text(
                "SELECT count(*) FROM control.mcp_user_grant "
                "WHERE mcp_server_id = CAST(:sid AS uuid) AND user_id = CAST(:uid AS uuid) "
                "AND is_deleted = false"
            ),
            {"sid": mcp_id, "uid": user_id},
        )
    assert int(active_rows or 0) == 1, "幂等授权不得新增行"
    assert await _audit_count() == audits_after_first, "幂等授权不得重复写审计"


async def test_b05_paginated_envelope_and_unknown_user(
    client: AsyncClient, env: dict[str, object]
) -> None:
    """[B-05] 分页封套（非裸数组）；未知用户 404；范围切换不清空 Grant。"""
    mcp_id = await _registered_mcp(client, env)
    for user_key in ("actor_user_id", "other_user_id"):
        response = await client.post(
            f"/api/v1/mcp-servers/{mcp_id}/users/{env[user_key]}",
            headers=tenant_headers(env),
        )
        assert response.status_code == 200

    page = (
        await client.get(
            f"/api/v1/mcp-servers/{mcp_id}/users?page=1&page_size=1",
            headers=tenant_headers(env),
        )
    ).json()["data"]
    for field in ("items", "page", "page_size", "total"):
        assert field in page
    assert page["total"] == 2
    assert len(page["items"]) == 1

    await client.put(
        f"/api/v1/mcp-servers/{mcp_id}/user-scope",
        json={"user_scope": "ALL"},
        headers=tenant_headers(env),
    )
    still = (
        await client.get(f"/api/v1/mcp-servers/{mcp_id}/users", headers=tenant_headers(env))
    ).json()["data"]
    assert still["total"] == 2  # 切换 ALL 不清空既有 Grant

    unknown = await client.post(
        f"/api/v1/mcp-servers/{mcp_id}/users/{uuid.uuid4()}",
        headers=tenant_headers(env),
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "COMMON_NOT_FOUND"


async def test_selected_mcp_read_only_and_mutation_audits(
    client: AsyncClient, env: dict[str, object],
) -> None:
    from muad_console_platform.infrastructure.db import get_session_factory
    from muad_console_platform.infrastructure.models.auth import ROLE_BUILDER, ConsoleAccount
    from muad_console_platform.infrastructure.models.control import ConfigAuditLog
    from sqlalchemy import func, select

    server_id = await _registered_mcp(client, env)
    factory = get_session_factory()
    headers = tenant_headers(env)
    scope = await client.put(
        f"/api/v1/mcp-servers/{server_id}/user-scope", json={"user_scope": "SELECTED"}, headers=headers,
    )
    assert scope.status_code == 200
    users = f"/api/v1/mcp-servers/{server_id}/users"
    target = f"{users}/{env['actor_user_id']}"

    async def count_changes() -> int:
        async with factory() as session:
            return int(await session.scalar(select(func.count(ConfigAuditLog.id)).where(
                ConfigAuditLog.tenant_id == env["tenant_id"],
                ConfigAuditLog.resource_type == "MCP_SERVER",
                ConfigAuditLog.resource_id == uuid.UUID(server_id),
            )) or 0)

    before = await count_changes()
    added = await client.post(target, headers=headers)
    assert added.status_code == 200 and added.json()["data"]["user_id"] == str(env["actor_user_id"])
    assert await count_changes() == before + 1
    removed = await client.delete(target, headers=headers)
    assert removed.status_code == 200 and removed.json()["data"] == {}
    assert await count_changes() == before + 2
    assert (await client.post(target, headers=headers)).status_code == 200
    async with factory.begin() as session:
        account = await session.get(ConsoleAccount, env["admin_id"])
        assert account is not None and account.tenant_id == env["tenant_id"]
        account.role = ROLE_BUILDER
    visible = await client.get(users, headers=headers)
    assert visible.status_code == 200
    assert [item["user_id"] for item in visible.json()["data"]["items"]] == [str(env["actor_user_id"])]
    assert (await client.post(f"{users}/{env['other_user_id']}", headers=headers)).status_code == 403
    assert (await client.delete(target, headers=headers)).status_code == 403
    assert await count_changes() == before + 3


@pytest.mark.integration
@pytest.mark.parametrize("deleted", [True, False], ids=["soft_deleted", "foreign_tenant"])
async def test_mcp_grant_page_filters_users_before_pagination(
    client: AsyncClient, env: dict[str, object], deleted: bool,
) -> None:
    from muad_console_platform.infrastructure.db import get_session_factory
    from muad_console_platform.infrastructure.models.control import PlatformUser

    headers = tenant_headers(env)
    server_id = await _registered_mcp(client, env)
    resource = f"/api/v1/mcp-servers/{server_id}"
    users = f"{resource}/users"
    target = f"{users}/{env['actor_user_id']}"
    added = await client.post(target, headers=headers)
    assert added.status_code == 200
    other_id = uuid.UUID(str(env["other_user_id"]))
    assert (await client.post(f"{users}/{other_id}", headers=headers)).status_code == 200
    async with get_session_factory().begin() as session:
        other = await session.get(PlatformUser, other_id)
        assert other is not None and other.tenant_id == env["tenant_id"]
        if deleted:
            other.is_deleted = True
        else:
            other.tenant_id = str(uuid.uuid4())

    assert (await client.post(f"{users}/{other_id}", headers=headers)).status_code == 404
    first = await client.get(f"{users}?page_size=1", headers=headers)
    assert first.status_code == 200
    assert first.json()["data"] == {"items": [added.json()["data"]], "total": 1, "page": 1, "page_size": 1}
    more = await client.get(f"{users}?page=2&page_size=1", headers=headers)
    assert more.status_code == 200
    assert more.json()["data"] == {"items": [], "total": 1, "page": 2, "page_size": 1}
    assert (await client.delete(target, headers=headers)).status_code == 200
    empty = await client.get(users, headers=headers)
    assert empty.status_code == 200
    assert empty.json()["data"] == {"items": [], "total": 0, "page": 1, "page_size": 20}
    # 资源统计仍包含授权未撤销、用户已不可见的记录。
    detail = await client.get(resource, headers=headers)
    listing = await client.get("/api/v1/mcp-servers", headers=headers)
    assert detail.status_code == listing.status_code == 200
    row = next(item for item in listing.json()["data"]["items"] if item["mcp_id"] == server_id)
    assert detail.json()["data"]["selected_user_count"] == row["selected_user_count"] == 1
