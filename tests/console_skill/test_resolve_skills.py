import uuid
from typing import Any, cast

import pytest
from httpx import AsyncClient
from muad_api import AppError
from muad_console_platform.application.resolve_service import ScheduleResolveService
from muad_console_platform.application.skill_artifact_validation import (
    CONTRACT_INVALID,
    require_activation_contract,
    revalidate_skill_versions,
)
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.models.control import ConfigAuditLog, Skill, SkillArtifact
from muad_console_platform.infrastructure.skill_artifact_store import write_artifact
from muad_console_platform.infrastructure.skill_validator import checksum_of
from muad_contracts.resolve import EXECUTION_EXPORT_SKILL_KEY, USAGE_EXPORT_SKILL_KEY
from sqlalchemy import select

from console_skill.conftest import ARTIFACT_CHECKSUM, SkillContext, import_skill, tenant_headers
from console_skill.packages import demo_package, skill_md, zip_bytes
from tests.internal_service import internal_service_token, service_headers  # noqa: F401  (fixture 注册)

RESOLVE_URL = "/internal/runtime/resolve-definition"


def _payload(
    context: SkillContext,
    *,
    actor_user_id: str | None = None,
) -> dict[str, str]:
    return {
        "agent_id": str(context.agent_id),
        "actor_user_id": actor_user_id or str(context.actor_user_id),
        "channel": "WECOM",
    }


async def _resolve(client: AsyncClient, context: SkillContext, **kwargs: Any) -> dict[str, Any]:
    response = await client.post(
        RESOLVE_URL,
        json=_payload(context, **kwargs),
        headers=service_headers(context.tenant_id),
    )
    assert response.status_code == 200
    return cast(dict[str, Any], response.json()["data"])


async def test_resolve_returns_effective_skills(
    client: AsyncClient,
    skill_env: SkillContext,
) -> None:
    data = await _resolve(client, skill_env)
    skills = data["skills"]
    assert {skill["key"] for skill in skills} == {"skill-all", "skill-granted"}

    entry = next(skill for skill in skills if skill["key"] == "skill-all")
    assert entry == {
        "skill_id": str(skill_env.skill_all_id),
        "artifact_id": str(skill_env.artifact_all_id),
        "key": "skill-all",
        "name": "Skill skill-all",
        "description": "Seeded skill.",
        "version": "1.0.0",
        "checksum": ARTIFACT_CHECKSUM,
        "storage_key": skill_env.artifact_all_storage_key,
        "execution_mode": "SYNC",
        "frontmatter": {"name": "Skill skill-all", "description": "Seeded skill."},
        "source": "ADMIN",
        "risk_level": "normal",
    }
    assert data["mcp_servers"] == []


async def test_resolve_excludes_selected_without_grant(
    client: AsyncClient,
    skill_env: SkillContext,
) -> None:
    data = await _resolve(client, skill_env)
    keys = {skill["key"] for skill in data["skills"]}
    assert "skill-ungranted" not in keys


async def test_resolve_excludes_selected_for_ungranted_user(
    client: AsyncClient,
    skill_env: SkillContext,
) -> None:
    data = await _resolve(client, skill_env, actor_user_id=str(skill_env.other_user_id))
    assert {skill["key"] for skill in data["skills"]} == {"skill-all"}


@pytest.mark.parametrize(
    ("source", "scope", "enabled"),
    [
        ("ADMIN", "SELECTED", True),
        ("ADMIN", "ALL", False),
        ("SYSTEM", "ALL", False),
        ("USER", "SELECTED", False),
    ],
)
@pytest.mark.parametrize("skill_key", [EXECUTION_EXPORT_SKILL_KEY, USAGE_EXPORT_SKILL_KEY])
async def test_tenant_export_requires_an_explicit_grant(
    client: AsyncClient, skill_env: SkillContext, source: str, scope: str, enabled: bool, skill_key: str,
) -> None:
    async with get_session_factory()() as session:
        skill = await session.get(Skill, skill_env.skill_selected_granted_id)
        assert skill is not None
        skill.key = skill_key
        skill.source = source
        skill.user_scope = scope
        await session.commit()

    authorized = await _resolve(client, skill_env)
    ungranted = await _resolve(client, skill_env, actor_user_id=str(skill_env.other_user_id))
    assert any(skill["key"] == skill_key for skill in authorized["skills"]) is enabled
    assert all(skill["key"] != skill_key for skill in ungranted["skills"])


async def _import_export_for_two_users(
    client: AsyncClient, context: SkillContext, skill_key: str,
) -> uuid.UUID:
    headers = tenant_headers(context)
    imported = await import_skill(client, context, demo_package(name=skill_key))
    assert imported.status_code == 200, imported.text
    data = imported.json()["data"]
    assert (data["key"], data["source"], data["user_scope"]) == (skill_key, "ADMIN", "SELECTED")
    skill_id = uuid.UUID(data["id"])
    bound = await client.post(f"/api/v1/agents/{context.agent_id}/skills/{skill_id}", headers=headers)
    assert bound.status_code == 200, bound.text
    first = await client.post(f"/api/v1/skills/{skill_id}/users/{context.actor_user_id}", headers=headers)
    second = await client.post(f"/api/v1/skills/{skill_id}/users/{context.other_user_id}", headers=headers)
    assert first.status_code == second.status_code == 200
    return skill_id


async def _export_visibility(
    client: AsyncClient, context: SkillContext, skill_key: str,
) -> tuple[bool, bool]:
    actor = await _resolve(client, context)
    other = await _resolve(client, context, actor_user_id=str(context.other_user_id))
    actor_keys = {item["key"] for item in actor["skills"]}
    other_keys = {item["key"] for item in other["skills"]}
    assert "skill-all" in actor_keys & other_keys
    return skill_key in actor_keys, skill_key in other_keys


@pytest.mark.integration
@pytest.mark.parametrize("skill_key", [EXECUTION_EXPORT_SKILL_KEY, USAGE_EXPORT_SKILL_KEY])
async def test_export_scope_correction_only_activates_reviewed_grants(
    client: AsyncClient, skill_env: SkillContext, skill_key: str,
) -> None:
    headers = tenant_headers(skill_env)
    skill_id = await _import_export_for_two_users(client, skill_env, skill_key)
    users = f"/api/v1/skills/{skill_id}/users"
    scope = f"/api/v1/skills/{skill_id}/user-scope"
    rejected = await client.put(scope, json={"user_scope": "ALL"}, headers=headers)
    assert rejected.status_code == 422 and rejected.json()["code"] == "SKILL_EXPORT_SCOPE_INVALID"
    assert await _export_visibility(client, skill_env, skill_key) == (True, True)
    async with get_session_factory().begin() as session:
        skill = await session.get(Skill, skill_id)
        assert skill is not None and skill.user_scope == "SELECTED"
        assert await session.scalar(select(ConfigAuditLog.id).where(
            ConfigAuditLog.tenant_id == skill_env.tenant_id,
            ConfigAuditLog.resource_id == skill_id, ConfigAuditLog.action == "UPDATE",
        )) is None
        # 只有历史数据可能处于 ALL，正常接口已禁止写入。
        skill.user_scope = "ALL"
    listed = await client.get(users, headers=headers)
    assert {item["user_id"] for item in listed.json()["data"]["items"]} == {
        str(skill_env.actor_user_id), str(skill_env.other_user_id),
    }
    assert await _export_visibility(client, skill_env, skill_key) == (False, False)
    revoked = f"{users}/{skill_env.other_user_id}"
    assert (await client.delete(revoked, headers=headers)).status_code == 200
    blocked = await client.post(revoked, headers=headers)
    assert blocked.status_code == 422 and blocked.json()["code"] == "SKILL_EXPORT_SCOPE_INVALID"
    assert await _export_visibility(client, skill_env, skill_key) == (False, False)
    changed = await client.put(scope, json={"user_scope": "SELECTED"}, headers=headers)
    assert changed.status_code == 200 and changed.json()["data"]["user_scope"] == "SELECTED"
    remaining = await client.get(users, headers=headers)
    assert [item["user_id"] for item in remaining.json()["data"]["items"]] == [str(skill_env.actor_user_id)]
    assert await _export_visibility(client, skill_env, skill_key) == (True, False)
    unbound = await client.delete(f"/api/v1/agents/{skill_env.agent_id}/skills/{skill_id}", headers=headers)
    assert unbound.status_code == 200
    assert await _export_visibility(client, skill_env, skill_key) == (False, False)


@pytest.mark.integration
@pytest.mark.parametrize("skill_key", [EXECUTION_EXPORT_SKILL_KEY, USAGE_EXPORT_SKILL_KEY])
async def test_export_scope_edit_cannot_fix_system_source(
    client: AsyncClient, skill_env: SkillContext, skill_key: str,
) -> None:
    skill_id = skill_env.skill_all_id
    async with get_session_factory().begin() as session:
        skill = await session.get(Skill, skill_id)
        assert skill is not None
        skill.key, skill.source = skill_key, "SYSTEM"
    url = f"/api/v1/skills/{skill_id}"
    headers = tenant_headers(skill_env)
    changed = await client.put(f"{url}/user-scope", json={"user_scope": "SELECTED"}, headers=headers)
    assert changed.status_code == 422 and changed.json()["code"] == "SKILL_EXPORT_SCOPE_INVALID"
    detail = (await client.get(url, headers=headers)).json()["data"]
    assert (detail["source"], detail["user_scope"]) == ("SYSTEM", "ALL")


async def test_resolve_excludes_disabled_skill(
    client: AsyncClient,
    skill_env: SkillContext,
) -> None:
    keys = {skill["key"] for skill in (await _resolve(client, skill_env))["skills"]}
    assert "skill-disabled" not in keys


async def test_resolve_excludes_unbound_skill(
    client: AsyncClient,
    skill_env: SkillContext,
) -> None:
    keys = {skill["key"] for skill in (await _resolve(client, skill_env))["skills"]}
    assert "skill-unbound" not in keys


async def test_resolve_excludes_soft_deleted_grant(
    client: AsyncClient,
    skill_env: SkillContext,
) -> None:
    keys = {skill["key"] for skill in (await _resolve(client, skill_env))["skills"]}
    assert "skill-revoked" not in keys


async def test_resolve_excludes_soft_deleted_binding(
    client: AsyncClient,
    skill_env: SkillContext,
) -> None:
    keys = {skill["key"] for skill in (await _resolve(client, skill_env))["skills"]}
    assert "skill-binding-removed" not in keys


async def test_resolve_excludes_other_tenant_skill(
    client: AsyncClient,
    skill_env: SkillContext,
) -> None:
    keys = {skill["key"] for skill in (await _resolve(client, skill_env))["skills"]}
    assert "skill-other-tenant" not in keys


async def test_revalidation_excludes_legacy_executables_and_preserves_instructions(
    client: AsyncClient, skill_env: SkillContext, tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ARTIFACT_ROOT", str(tmp_path))
    async with get_session_factory()() as session, session.begin():
        rows = await session.execute(
            select(Skill.key, SkillArtifact)
            .join(SkillArtifact, SkillArtifact.id == Skill.current_artifact_id)
            .where(Skill.tenant_id == skill_env.tenant_id)
        )
        for skill_key, artifact in rows:
            files = {"SKILL.md": skill_md("Legacy Skill")}
            if skill_key == "skill-all":
                files["muad.skill.json"] = '{"entrypoint":"bin/start.py"}'
                files["bin/start.py"] = "print('run')\n"
            content = zip_bytes(files)
            artifact.checksum = checksum_of(content)
            write_artifact(artifact.storage_key, content)

    async with get_session_factory()() as session, session.begin():
        invalid = await revalidate_skill_versions(session, skill_env.tenant_id)
        assert [version.artifact_id for version in invalid] == [skill_env.artifact_all_id]
        invalid_artifact = await session.get(SkillArtifact, skill_env.artifact_all_id)
        assert invalid_artifact is not None
        with pytest.raises(AppError, match="SKILL_PACKAGE_INVALID"):
            await require_activation_contract(invalid_artifact)
        with pytest.raises(AppError, match="SCHEDULE_DEPENDENCY_MISSING") as rejected:
            await ScheduleResolveService(session)._require_skill(
                skill_env.tenant_id, skill_env.skill_all_id, []
            )
        assert rejected.value.data == {
            "admission_code": "ARTIFACT_INVALID", "repair": "REIMPORT_SKILL"
        }

    skills = (await _resolve(client, skill_env))["skills"]
    assert {skill["key"] for skill in skills} == {"skill-granted"}


async def test_revalidation_records_unreadable_archives(
    skill_env: SkillContext, tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """归档文件缺失/不可读也必须被记录为不可用，而不是让整个清单中断。"""
    monkeypatch.setenv("ARTIFACT_ROOT", str(tmp_path))
    async with get_session_factory()() as session, session.begin():
        invalid = await revalidate_skill_versions(session, skill_env.tenant_id)
        assert skill_env.artifact_all_id in {version.artifact_id for version in invalid}
        artifact = await session.get(SkillArtifact, skill_env.artifact_all_id)
        assert artifact is not None
        assert artifact.validation_status == "INVALID"
        assert artifact.validation_message == CONTRACT_INVALID
