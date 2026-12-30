import asyncio
import uuid

import pytest
from httpx import AsyncClient

from console_skill.conftest import SkillContext, tenant_headers


async def test_user_scope_and_grants(client: AsyncClient, skill_env: SkillContext) -> None:
    scope = await client.put(
        f"/api/v1/skills/{skill_env.skill_all_id}/user-scope",
        json={"user_scope": "ALL"},
        headers=tenant_headers(skill_env),
    )
    assert scope.status_code == 200
    assert scope.json()["data"]["user_scope"] == "ALL"

    selected = await client.put(
        f"/api/v1/skills/{skill_env.skill_all_id}/user-scope",
        json={"user_scope": "SELECTED"},
        headers=tenant_headers(skill_env),
    )
    assert selected.status_code == 200
    assert selected.json()["data"]["user_scope"] == "SELECTED"

    empty = await client.get(
        f"/api/v1/skills/{skill_env.skill_all_id}/users",
        headers=tenant_headers(skill_env),
    )
    assert empty.status_code == 200
    assert empty.json()["data"]["items"] == []

    from muad_console_platform.infrastructure.db import get_session_factory
    from muad_console_platform.infrastructure.models.control import (
        AgentAccessGrant,
        AgentSkillBinding,
    )
    from muad_console_platform.infrastructure.models.control import (
        SkillUserGrant as SkillUserGrantModel,
    )
    from sqlalchemy import func, select

    async with get_session_factory()() as session:
        access_before = (
            await session.execute(
                select(func.count()).select_from(AgentAccessGrant).where(
                    AgentAccessGrant.user_id == skill_env.actor_user_id
                )
            )
        ).scalar_one()
        bindings_before = (
            await session.execute(
                select(func.count()).select_from(AgentSkillBinding).where(
                    AgentSkillBinding.skill_id == skill_env.skill_all_id
                )
            )
        ).scalar_one()

    granted = await client.post(
        f"/api/v1/skills/{skill_env.skill_all_id}/users/{skill_env.actor_user_id}",
        headers=tenant_headers(skill_env),
    )
    assert granted.status_code == 200
    grant = granted.json()["data"]
    assert grant["user_id"] == str(skill_env.actor_user_id)
    assert grant["granted_by"] == str(skill_env.admin_id)
    assert grant["user_code"]
    assert grant["display_name"] == "Actor"

    # [S-02] 只创建 SkillUserGrant，不产生新的 AgentAccessGrant/AgentSkillBinding
    async with get_session_factory()() as session:
        user_grants = (
            await session.execute(
                select(SkillUserGrantModel).where(
                    SkillUserGrantModel.skill_id == skill_env.skill_all_id,
                    SkillUserGrantModel.user_id == skill_env.actor_user_id,
                )
            )
        ).scalars().all()
        assert len(user_grants) == 1
        assert not hasattr(user_grants[0], "expires_at")
        access_after = (
            await session.execute(
                select(func.count()).select_from(AgentAccessGrant).where(
                    AgentAccessGrant.user_id == skill_env.actor_user_id
                )
            )
        ).scalar_one()
        bindings_after = (
            await session.execute(
                select(func.count()).select_from(AgentSkillBinding).where(
                    AgentSkillBinding.skill_id == skill_env.skill_all_id
                )
            )
        ).scalar_one()
    assert access_after == access_before
    assert bindings_after == bindings_before

    # 重复授权 → 幂等：返回既有记录、不新增行、不重复写审计（与用户↔Agent 授权口径一致）
    from sqlalchemy import text

    async def _grant_audits() -> int:
        async with get_session_factory()() as session:
            return int(
                await session.scalar(
                    text(
                        "SELECT count(*) FROM control.config_audit_log "
                        "WHERE resource_type = 'SKILL_USER_GRANT' AND tenant_id = :tid"
                    ),
                    {"tid": skill_env.tenant_id},
                )
                or 0
            )

    audits_before = await _grant_audits()
    repeated = await client.post(
        f"/api/v1/skills/{skill_env.skill_all_id}/users/{skill_env.actor_user_id}",
        headers=tenant_headers(skill_env),
    )
    assert repeated.status_code == 200
    assert str(repeated.json()["data"]["user_id"]) == str(skill_env.actor_user_id)
    assert await _grant_audits() == audits_before, "幂等授权不得重复写审计"

    listed = (
        await client.get(
            f"/api/v1/skills/{skill_env.skill_all_id}/users",
            headers=tenant_headers(skill_env),
        )
    ).json()["data"]
    assert listed["total"] == 1
    assert [item["user_id"] for item in listed["items"]] == [str(skill_env.actor_user_id)]

    removed = await client.delete(
        f"/api/v1/skills/{skill_env.skill_all_id}/users/{skill_env.actor_user_id}",
        headers=tenant_headers(skill_env),
    )
    assert removed.status_code == 200
    assert removed.json()["data"] == {"deleted": True}

    after_remove = (
        await client.get(
            f"/api/v1/skills/{skill_env.skill_all_id}/users",
            headers=tenant_headers(skill_env),
        )
    ).json()["data"]
    assert after_remove["items"] == []

    again = await client.delete(
        f"/api/v1/skills/{skill_env.skill_all_id}/users/{skill_env.actor_user_id}",
        headers=tenant_headers(skill_env),
    )
    assert again.status_code == 404
    assert again.json()["code"] == "COMMON_NOT_FOUND"

    regranted = await client.post(
        f"/api/v1/skills/{skill_env.skill_all_id}/users/{skill_env.actor_user_id}",
        headers=tenant_headers(skill_env),
    )
    assert regranted.status_code == 200
    assert regranted.json()["data"]["user_id"] == str(skill_env.actor_user_id)


async def test_grant_unknown_and_cross_tenant_user_returns_not_found(
    client: AsyncClient,
    skill_env: SkillContext,
) -> None:
    unknown = await client.post(
        f"/api/v1/skills/{skill_env.skill_all_id}/users/{uuid.uuid4()}",
        headers=tenant_headers(skill_env),
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "COMMON_NOT_FOUND"

    cross_tenant = await client.post(
        f"/api/v1/skills/{skill_env.skill_all_id}/users/{skill_env.other_tenant_user_id}",
        headers=tenant_headers(skill_env),
    )
    assert cross_tenant.status_code == 404
    assert cross_tenant.json()["code"] == "COMMON_NOT_FOUND"

    other_skill = await client.post(
        f"/api/v1/skills/{skill_env.skill_other_tenant_id}/users/{skill_env.actor_user_id}",
        headers=tenant_headers(skill_env),
    )
    assert other_skill.status_code == 404
    assert other_skill.json()["code"] == "COMMON_NOT_FOUND"

    invalid_scope = await client.put(
        f"/api/v1/skills/{skill_env.skill_all_id}/user-scope",
        json={"user_scope": "EVERYONE"},
        headers=tenant_headers(skill_env),
    )
    assert invalid_scope.status_code == 422
    assert invalid_scope.json()["code"] == "COMMON_VALIDATION_ERROR"


async def test_selected_skill_read_only_and_mutation_audits(
    client: AsyncClient, builder_client: AsyncClient, skill_env: SkillContext,
) -> None:
    from muad_console_platform.infrastructure.db import get_session_factory
    from muad_console_platform.infrastructure.models.control import ConfigAuditLog
    from sqlalchemy import func, select

    async def count_changes() -> int:
        async with get_session_factory()() as session:
            return int(await session.scalar(select(func.count(ConfigAuditLog.id)).where(
                ConfigAuditLog.tenant_id == skill_env.tenant_id,
                ConfigAuditLog.resource_type == "SKILL_USER_GRANT",
            )) or 0)

    headers = tenant_headers(skill_env)
    users = f"/api/v1/skills/{skill_env.skill_selected_ungranted_id}/users"
    target = f"{users}/{skill_env.actor_user_id}"
    before = await count_changes()
    added = await client.post(target, headers=headers)
    assert added.status_code == 200 and added.json()["data"]["user_id"] == str(skill_env.actor_user_id)
    assert await count_changes() == before + 1
    visible = await builder_client.get(users, headers=headers)
    assert visible.status_code == 200
    assert [item["user_id"] for item in visible.json()["data"]["items"]] == [str(skill_env.actor_user_id)]
    forbidden = await builder_client.post(f"{users}/{skill_env.other_user_id}", headers=headers)
    assert forbidden.status_code == 403
    assert (await builder_client.delete(target, headers=headers)).status_code == 403
    assert await count_changes() == before + 1
    removed = await client.delete(target, headers=headers)
    assert removed.status_code == 200 and removed.json()["data"] == {"deleted": True}
    assert await count_changes() == before + 2


@pytest.mark.integration
async def test_skill_grant_page_excludes_inactive_and_foreign_users(
    client: AsyncClient, builder_client: AsyncClient, skill_env: SkillContext,
) -> None:
    from muad_console_platform.infrastructure.db import get_session_factory
    from muad_console_platform.infrastructure.models.control import PlatformUser, SkillUserGrant

    headers = tenant_headers(skill_env)
    skill_id = skill_env.skill_selected_ungranted_id
    resource = f"/api/v1/skills/{skill_id}"
    users = f"{resource}/users"
    target = f"{users}/{skill_env.actor_user_id}"
    added = await client.post(target, headers=headers)
    assert added.status_code == 200
    async with get_session_factory().begin() as session:
        other = await session.get(PlatformUser, skill_env.other_user_id)
        assert other is not None and other.tenant_id == skill_env.tenant_id
        other.is_deleted = True
        # 模拟存量错配及用户软删，正常写入会拒绝这两类用户。
        session.add_all([
            SkillUserGrant(skill_id=skill_id, user_id=user_id, granted_by=skill_env.admin_id)
            for user_id in (skill_env.other_tenant_user_id, other.id)
        ])

    first = await builder_client.get(f"{users}?page_size=1", headers=headers)
    assert first.status_code == 200
    assert first.json()["data"] == {"items": [added.json()["data"]], "total": 1, "page": 1, "page_size": 1}
    more = await builder_client.get(f"{users}?page=2&page_size=1", headers=headers)
    assert more.status_code == 200
    assert more.json()["data"] == {"items": [], "total": 1, "page": 2, "page_size": 1}

    assert (await client.delete(target, headers=headers)).status_code == 200
    empty = await builder_client.get(users, headers=headers)
    assert empty.status_code == 200
    assert empty.json()["data"] == {"items": [], "total": 0, "page": 1, "page_size": 20}
    # 资源统计保留本资源未撤销的授权条数，不受用户可见性影响。
    detail = await client.get(resource, headers=headers)
    listing = await client.get("/api/v1/skills", headers=headers)
    assert detail.status_code == listing.status_code == 200
    row = next(item for item in listing.json()["data"]["items"] if item["id"] == str(skill_id))
    assert detail.json()["data"]["user_count"] == row["user_count"] == 2


@pytest.mark.integration
async def test_grant_refresh_observes_concurrent_review(client: AsyncClient, skill_env: SkillContext) -> None:
    """[S-02] 授权期间另一会话驳回待审产物，当前版本号未变，但审批页必须撤下该产物。"""
    from muad_console_platform.infrastructure.db import get_session_factory
    from muad_console_platform.infrastructure.models.control import Skill, SkillArtifact

    headers = tenant_headers(skill_env)
    skill_id = skill_env.skill_selected_ungranted_id
    resource = f"/api/v1/skills/{skill_id}"
    async with get_session_factory().begin() as session:
        skill = await session.get(Skill, skill_id)
        assert skill and skill.tenant_id == skill_env.tenant_id and skill.current_artifact_id
        artifact = await session.get(SkillArtifact, skill.current_artifact_id)
        assert artifact and artifact.skill_id == skill_id
        skill.current_artifact_id = None
        skill.source = artifact.source = "USER"
        skill.owner_user_id = artifact.submitted_by_user_id = skill_env.actor_user_id
        artifact.review_status = "PENDING"

    before = (await client.get(f"{resource}/artifacts", headers=headers)).json()["data"]["items"][0]
    assert before["review_status"] == "PENDING"
    review = {"artifact_id": before["artifact_id"], "action": "REJECT", "review_note": "Needs changes"}
    granted, rejected = await asyncio.gather(
        client.post(f"{resource}/users/{skill_env.other_user_id}", headers=headers),
        client.post(f"{resource}/review", json=review, headers=headers),
    )
    assert granted.status_code == rejected.status_code == 200
    detail = (await client.get(resource, headers=headers)).json()["data"]
    after = (await client.get(f"{resource}/artifacts", headers=headers)).json()["data"]["items"][0]
    assert detail["user_count"] == 1 and detail["review_status"] == "REJECTED"
    assert detail["current_artifact_id"] is None and detail["current_version"] == before["version"]
    assert after["artifact_id"] == before["artifact_id"] and after["review_status"] == "REJECTED"
