import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import SkillReviewStatus, SkillSource
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.auth import ROLE_ADMIN
from ..infrastructure.models.control import (
    AgentDefinition,
    AgentSkillBinding,
    PlatformUser,
    Skill,
    SkillArtifact,
    SkillImportIdempotency,
    SkillUserGrant,
)
from ..infrastructure.repositories.agent_repository import AgentRepository
from ..infrastructure.repositories.agent_skill_binding_repository import AgentSkillBindingRepository
from ..infrastructure.repositories.platform_user_repository import PlatformUserRepository
from ..infrastructure.repositories.skill_repository import USER_SCOPE_ALL, SkillRepository
from ..infrastructure.repositories.skill_user_grant_repository import SkillUserGrantRepository
from ..infrastructure.skill_artifact_store import (
    artifact_storage_key,
    cleanup_orphan_files,
    remove_artifact,
    write_artifact,
)
from ..infrastructure.skill_validator import (
    VALIDATION_READY,
    ValidatedSkillPackage,
    checksum_of,
    invalid_package,
    require_result_entrypoint,
    validated_package,
)
from .audit_service import AuditActor, AuditService, sanitize_payload
from .dto import (
    AgentSkillBindingItem,
    SkillAgentItem,
    SkillArtifactDetail,
    SkillDetail,
    SkillListItem,
    SkillUpdateRequest,
    SkillUserGrantItem,
)
from .skill_artifact_validation import require_activation_contract
from .skill_audit import SkillAuditAction, SkillAuditEvent

AUDIT_SKILL = "SKILL"
#: 导入未提供版本且 manifest 也没写 version 时的稳定默认值。
DEFAULT_SKILL_VERSION = "1.0.0"
AUDIT_ARTIFACT = "SKILL_ARTIFACT"
AUDIT_GRANT = "SKILL_USER_GRANT"
AUDIT_BINDING = "AGENT_SKILL_BINDING"
USER_SCOPE_SELECTED = "SELECTED"


def _risk_level_of(skill: Skill) -> Literal["high", "normal"]:
    """读取风险标记：只有显式 normal 才放行，缺失/非法一律 fail-safe 为 high。

    与执行侧 `SkillExecutionRequest.__post_init__` 的口径一致；DB 层暂无 CHECK 约束，
    读取侧不能把非法值当成普通，否则展示 normal、执行 high。
    """
    return "normal" if skill.risk_level == "normal" else "high"


def skill_snapshot(skill: Skill) -> dict[str, Any]:
    return {
        "key": skill.key,
        "name": skill.name,
        "description": skill.description,
        "platform_label": skill.platform_label,
        "user_scope": skill.user_scope,
        "source": skill.source,
        "enabled": skill.enabled,
        "risk_level": _risk_level_of(skill),
        "current_artifact_id": str(skill.current_artifact_id) if skill.current_artifact_id else None,
    }


def artifact_snapshot(artifact: SkillArtifact) -> dict[str, Any]:
    return {
        "skill_id": str(artifact.skill_id),
        "version": artifact.version,
        "checksum": artifact.checksum,
        "storage_key": artifact.storage_key,
        "execution_mode": artifact.execution_mode,
        "default_script": artifact.default_script,
        "package_size": artifact.package_size,
        "validation_status": artifact.validation_status,
        "frontmatter": sanitize_payload(artifact.frontmatter_json),
        "manifest": sanitize_payload(artifact.manifest_json),
    }


def artifact_detail(artifact: SkillArtifact) -> SkillArtifactDetail:
    return SkillArtifactDetail(
        id=artifact.id,
        artifact_id=artifact.id,
        skill_id=artifact.skill_id,
        version=artifact.version,
        checksum=artifact.checksum,
        storage_key=artifact.storage_key,
        execution_mode=artifact.execution_mode,
        default_script=artifact.default_script,
        package_size=artifact.package_size,
        validation_status=artifact.validation_status,
        validation_message=artifact.validation_message,
        instructions=artifact.instructions,
        frontmatter=sanitize_payload(artifact.frontmatter_json),
        platforms=artifact.frontmatter_json.get("platforms", []),
        manifest=sanitize_payload(artifact.manifest_json),
        created_by=artifact.created_by,
        create_time=artifact.create_time,
        review_status=artifact.review_status,
        review_note=artifact.review_note,
        reviewed_by=artifact.reviewed_by,
        reviewed_at=artifact.reviewed_at,
        submitted_by_user_id=artifact.submitted_by_user_id,
        submitted_agent_id=artifact.submitted_agent_id,
        submitted_channel=artifact.submitted_channel,
        source=artifact.source,
    )


def skill_list_item(
    skill: Skill,
    artifact: SkillArtifact | None,
    *,
    agent_count: int = 0,
    user_count: int = 0,
    review_status: str | None = None,
) -> SkillListItem:
    return SkillListItem(
        id=skill.id,
        key=skill.key,
        name=skill.name,
        description=skill.description,
        platform_label=skill.platform_label,
        platforms=artifact.frontmatter_json.get("platforms", []) if artifact else [],
        source=skill.source,
        author=skill.author,
        owner_user_id=skill.owner_user_id,
        review_status=review_status or (artifact.review_status if artifact else None),
        user_scope=skill.user_scope,
        enabled=skill.enabled,
        risk_level=_risk_level_of(skill),
        current_artifact_id=skill.current_artifact_id,
        current_version=artifact.version if artifact else None,
        execution_mode=artifact.execution_mode if artifact else None,
        agent_count=agent_count,
        user_count=user_count,
        update_time=skill.update_time,
    )


def grant_item(grant: SkillUserGrant, user: PlatformUser) -> SkillUserGrantItem:
    return SkillUserGrantItem(
        user_id=user.id,
        user_code=user.user_code,
        display_name=user.display_name,
        granted_by=grant.granted_by,
        create_time=grant.create_time,
    )


def grant_snapshot(grant: SkillUserGrant) -> dict[str, Any]:
    return {
        "skill_id": str(grant.skill_id),
        "user_id": str(grant.user_id),
        "granted_by": str(grant.granted_by),
        "is_deleted": grant.is_deleted,
    }


def binding_item(
    binding: AgentSkillBinding,
    skill: Skill,
    artifact: SkillArtifact | None,
) -> AgentSkillBindingItem:
    return AgentSkillBindingItem(
        skill_id=skill.id,
        key=skill.key,
        name=skill.name,
        description=skill.description,
        platform_label=skill.platform_label,
        user_scope=skill.user_scope,
        enabled=skill.enabled,
        current_artifact_version=artifact.version if artifact else None,
        execution_mode=artifact.execution_mode if artifact else None,
        sort_order=binding.sort_order,
        create_time=binding.create_time,
    )


def skill_agent_item(agent: AgentDefinition, binding: AgentSkillBinding) -> SkillAgentItem:
    return SkillAgentItem(
        agent_id=agent.id,
        key=agent.key,
        name=agent.name,
        enabled=agent.enabled,
        sort_order=binding.sort_order,
        create_time=binding.create_time,
    )


def binding_snapshot(binding: AgentSkillBinding) -> dict[str, Any]:
    return {
        "agent_id": str(binding.agent_id),
        "skill_id": str(binding.skill_id),
        "sort_order": binding.sort_order,
        "is_deleted": binding.is_deleted,
    }


class SkillService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._skills = SkillRepository(session)
        self._grants = SkillUserGrantRepository(session)
        self._bindings = AgentSkillBindingRepository(session)
        self._platform_users = PlatformUserRepository(session)
        self._agents = AgentRepository(session)
        self._audit = AuditService(session)

    async def list_skills(
        self,
        tenant_id: str,
        page: int,
        page_size: int,
        keyword: str | None = None,
        user_scope: str | None = None,
        enabled: bool | None = None,
        execution_mode: str | None = None,
        source: str | None = None,
        review_status: str | None = None,
    ) -> tuple[list[SkillListItem], int]:
        rows, total = await self._skills.list_skills(
            tenant_id,
            page,
            page_size,
            keyword,
            user_scope,
            enabled,
            execution_mode,
            source,
            review_status,
        )
        return [
            skill_list_item(
                skill,
                artifact,
                agent_count=bound,
                user_count=granted,
                review_status=status,
            )
            for skill, artifact, bound, granted, status in rows
        ], total

    async def get_skill(self, tenant_id: str, skill_id: uuid.UUID) -> Skill:
        skill = await self._skills.get(tenant_id, skill_id)
        if skill is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return skill

    async def get_skill_detail(self, tenant_id: str, skill_id: uuid.UUID) -> SkillDetail:
        skill = await self.get_skill(tenant_id, skill_id)
        current = await self._skills.get_current_artifact(skill)
        # 展示用版本：待审/驳回版本还不是 current artifact，但详情要如实显示版本号；
        # current_artifact 字段仍只给已审批版本，避免待审版本被当成可执行/可编辑基线。
        artifact = current if current is not None else await self._skills.get_latest_artifact(skill)
        review_status = await self._skills.latest_review_status(skill.id)
        return SkillDetail(
            **skill_list_item(
                skill,
                artifact,
                agent_count=await self._skills.count_agent_bindings(skill.id),
                user_count=await self._grants.count_active(skill.id),
                review_status=review_status,
            ).model_dump(),
            create_time=skill.create_time,
            current_artifact=artifact_detail(current) if current else None,
        )

    async def update_skill(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        payload: SkillUpdateRequest,
        actor: AuditActor,
    ) -> SkillDetail:
        skill = await self.get_skill(tenant_id, skill_id)
        self._require_skill_mutable(skill, actor)
        if payload.enabled is True and not skill.enabled:
            artifact = await self._skills.get_current_artifact(skill)
            if artifact is not None:
                await require_activation_contract(artifact)
        before = skill_snapshot(skill)
        updates = payload.model_dump(exclude_unset=True)
        if "risk_level" in updates:
            # 风险标记只允许 ADMIN 调整：BUILDER 绕过 UI 直接调 API 也不能把高危降级。
            if actor.role != ROLE_ADMIN:
                raise AppError(ErrorCode.FORBIDDEN)
            raw_risk = updates.pop("risk_level")
            if raw_risk is not None:
                updates["risk_level"] = self._validated_risk_level(raw_risk)
        for field, value in updates.items():
            setattr(skill, field, value)
        skill.update_time = datetime.now(UTC)
        await self._session.flush()
        await self._record_audit(tenant_id, actor, AUDIT_SKILL, skill.id, "UPDATE", before, skill)
        return await self.get_skill_detail(tenant_id, skill_id)

    async def delete_skill(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        actor: AuditActor,
    ) -> None:
        """Soft-delete a Skill once no active Agent still binds it.

        Bound Skills are rejected with `SKILL_IN_USE` instead of silently removing the
        capability from those Agents; the caller can unbind from the Agent detail first.
        Artifact rows/files stay intact for audit and for re-importing the same key.
        """
        skill = await self.get_skill(tenant_id, skill_id)
        self._require_skill_mutable(skill, actor)
        bound = await self._skills.count_agent_bindings(skill.id)
        if bound > 0:
            raise AppError(
                ErrorCode.SKILL_IN_USE,
                message_args={"key": skill.key, "agent_count": bound},
            )
        before = skill_snapshot(skill)
        skill.is_deleted = True
        skill.update_time = datetime.now(UTC)
        await self._session.flush()
        await self._record_audit(tenant_id, actor, AUDIT_SKILL, skill.id, "DELETE", before, None)

    async def delete_skill_with_unbind(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        *,
        confirm: bool,
        actor: AuditActor,
    ) -> dict[str, Any]:
        """一键解绑并软删：单事务解除全部绑定/grant，保留 artifact/审批/审计。

        `confirm` 是服务端强制的二次确认参数；缺少时返回校验错误，而不是把破坏性
        操作交给客户端自觉。已软删的 Skill 再调用返回成功（幂等），不重复写审计。
        """
        skill = await self._skills.get_including_deleted(tenant_id, skill_id)
        if skill is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        if skill.is_deleted:
            return {"skill_id": str(skill.id), "unbound_agents": [], "deleted": True}
        if not confirm:
            raise AppError(
                ErrorCode.COMMON_VALIDATION_ERROR,
                data={"field": "confirm"},
            )

        unbound_agents, grant_count = await self._unbind_active_relations(skill.id)
        skill.is_deleted = True
        skill.update_time = datetime.now(UTC)
        await self._session.flush()
        await self._record_unbind_delete_audit(
            tenant_id,
            skill,
            actor,
            {"skill_key": skill.key, "unbound_agents": unbound_agents, "user_grant_count": grant_count},
        )
        return {
            "skill_id": str(skill.id),
            "unbound_agents": unbound_agents,
            "deleted": True,
        }

    async def _unbind_active_relations(
        self, skill_id: uuid.UUID
    ) -> tuple[list[dict[str, str]], int]:
        """解除全部 active 绑定/用户 grant，返回解绑 Agent 列表与 grant 数。"""
        binding_rows = await self._skills.list_active_bindings_for_skill(skill_id)
        grants = await self._grants.list_active_for_skill(skill_id)
        moment = datetime.now(UTC)
        for _agent, binding in binding_rows:
            binding.is_deleted = True
            binding.update_time = moment
        for grant in grants:
            grant.is_deleted = True
            grant.update_time = moment
        unbound_agents = [
            {"agent_id": str(agent.id), "key": agent.key, "name": agent.name}
            for agent, _binding in binding_rows
        ]
        return unbound_agents, len(grants)

    async def _record_unbind_delete_audit(
        self,
        tenant_id: str,
        skill: Skill,
        actor: AuditActor,
        detail: dict[str, Any],
    ) -> None:
        for action, result in (
            (SkillAuditAction.UNBIND, "SUCCESS"),
            (SkillAuditAction.DELETE, "DELETED"),
        ):
            await self._audit.record_skill_event(
                SkillAuditEvent(
                    tenant_id=tenant_id,
                    actor_id=actor.account_id,
                    action=action,
                    skill_id=skill.id,
                    result=result,
                    detail=detail,
                    source_ip=actor.source_ip,
                )
            )

    async def set_user_scope(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        user_scope: str,
        actor: AuditActor,
    ) -> SkillDetail:
        skill = await self.get_skill(tenant_id, skill_id)
        if skill.user_scope == user_scope:
            return await self.get_skill_detail(tenant_id, skill_id)
        before = skill_snapshot(skill)
        skill.user_scope = user_scope
        skill.update_time = datetime.now(UTC)
        await self._session.flush()
        await self._record_audit(tenant_id, actor, AUDIT_SKILL, skill.id, "UPDATE", before, skill)
        return await self.get_skill_detail(tenant_id, skill_id)

    def _fingerprint(self, endpoint: str, tenant_id: str, fields: dict[str, Any]) -> str:
        """导入/上传请求的规范化指纹（口径同 auth_service）：含 endpoint/tenant_id 判别键，键序无关。

        `fields` 是端点各自的可判别字段；判别键由本方法固定，调用方不得覆盖。
        """
        canonical = json.dumps(
            {**fields, "endpoint": endpoint, "tenant_id": tenant_id},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return checksum_of(canonical.encode("utf-8"))

    async def _lock_idempotency(
        self,
        tenant_id: str,
        idempotency_key: str,
        endpoint: str,
    ) -> None:
        digest = hashlib.sha256(f"{tenant_id}|{idempotency_key}|{endpoint}".encode()).digest()
        lock_key = int.from_bytes(digest[:8], "big", signed=True)
        await self._session.execute(select(func.pg_advisory_xact_lock(lock_key)))

    async def _idempotency_replay(
        self,
        tenant_id: str,
        idempotency_key: str,
        endpoint: str,
        fingerprint: str,
    ) -> dict[str, Any] | None:
        record = await self._skills.find_idempotency(tenant_id, idempotency_key, endpoint)
        if record is None:
            return None
        if record.request_fingerprint != fingerprint:
            raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
        return dict(record.response_json)

    async def _record_idempotency(
        self,
        tenant_id: str,
        idempotency_key: str,
        endpoint: str,
        fingerprint: str,
        response: dict[str, Any],
    ) -> None:
        self._session.add(
            SkillImportIdempotency(
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                endpoint=endpoint,
                request_fingerprint=fingerprint,
                response_json=response,
            )
        )
        await self._session.flush()

    async def import_skill(
        self,
        tenant_id: str,
        *,
        version: str | None,
        key: str | None,
        default_script: str | None,
        data: bytes,
        actor: AuditActor,
        user_scope: str | None = None,
        source: SkillSource | None = None,
        risk_level: str | None = None,
        idempotency_key: str | None = None,
    ) -> SkillDetail:
        requested_source = SkillSource(source) if source is not None else SkillSource.ADMIN
        self._validate_import_source(requested_source, actor)
        risk = self._validated_risk_level(risk_level)
        scope = (
            USER_SCOPE_ALL
            if requested_source == SkillSource.SYSTEM
            else user_scope or USER_SCOPE_SELECTED
        )
        with validated_package(data) as package:
            effective_version = (
                version or package.manifest.version or DEFAULT_SKILL_VERSION
            ).strip()
            fingerprint = self._fingerprint(
                "import",
                tenant_id,
                {
                    "key": key,
                    "version": effective_version,
                    "default_script": default_script,
                    "user_scope": scope,
                    "source": requested_source.value,
                    "risk_level": risk,
                    "data_checksum": checksum_of(data),
                },
            )
            if idempotency_key:
                await self._lock_idempotency(tenant_id, idempotency_key, "import")
                replayed = await self._idempotency_replay(
                    tenant_id, idempotency_key, "import", fingerprint
                )
                if replayed is not None:
                    return SkillDetail(**replayed)
            skill, _ = await self._persist_imported_skill(
                tenant_id,
                version=effective_version,
                key=key,
                default_script=default_script,
                data=data,
                package=package,
                actor=actor,
                user_scope=scope,
                source=requested_source,
                risk_level=risk,
            )
        detail = await self.get_skill_detail(tenant_id, skill.id)
        if idempotency_key:
            await self._record_idempotency(
                tenant_id, idempotency_key, "import", fingerprint, detail.model_dump(mode="json")
            )
        return detail

    def _validated_risk_level(self, risk_level: str | None) -> str:
        if risk_level is None or risk_level == "":
            return "normal"
        if risk_level not in ("high", "normal"):
            raise AppError(
                ErrorCode.COMMON_BAD_REQUEST,
                data={"field": "risk_level"},
            )
        return risk_level

    def _validate_import_source(self, source: SkillSource, actor: AuditActor) -> None:
        """导入只接受 SYSTEM/ADMIN；SYSTEM 只允许管理员，ADMIN 允许 BUILDER（显式与缺省同权）。"""
        if source == SkillSource.USER:
            raise AppError(
                ErrorCode.COMMON_VALIDATION_ERROR,
                data={"field": "source"},
            )
        if source == SkillSource.SYSTEM and actor.role != ROLE_ADMIN:
            raise AppError(ErrorCode.FORBIDDEN)

    async def _persist_imported_skill(
        self,
        tenant_id: str,
        *,
        version: str,
        key: str | None,
        default_script: str | None,
        data: bytes,
        package: ValidatedSkillPackage,
        actor: AuditActor,
        user_scope: str,
        source: SkillSource,
        risk_level: str,
    ) -> tuple[Skill, SkillArtifact]:
        chosen_key = key or package.default_key
        if not chosen_key:
            raise invalid_package("SKILL_KEY_MISSING")
        checksum = checksum_of(data)
        existing = await self._skills.find_by_key(tenant_id, chosen_key)
        if existing is not None:
            await self._require_absent_version(existing.id, version, checksum)
            raise AppError(ErrorCode.SKILL_KEY_EXISTS, message_args={"key": chosen_key})
        skill_id = uuid.uuid4()
        artifact_id = uuid.uuid4()
        storage_key = artifact_storage_key(skill_id, artifact_id)
        skill = Skill(
            id=skill_id,
            tenant_id=tenant_id,
            key=chosen_key,
            name=package.manifest.name,
            description=package.manifest.description,
            platform_label=package.manifest.platform_label,
            user_scope=user_scope,
            enabled=True,
            risk_level=risk_level,
            source=source,
        )
        artifact = self._build_artifact(
            skill_id=skill_id,
            artifact_id=artifact_id,
            storage_key=storage_key,
            version=version,
            checksum=checksum,
            default_script=self._validated_default_script(default_script, package),
            data=data,
            package=package,
            actor=actor,
            source=source,
        )
        skill.current_artifact_id = artifact_id
        write_artifact(storage_key, data)
        try:
            await self._skills.add(skill)
            self._session.add(artifact)
            await self._session.flush()
            await self._record_audit(tenant_id, actor, AUDIT_SKILL, skill.id, "CREATE", None, skill)
            await self._record_artifact_audit(tenant_id, actor, "CREATE", artifact, None)
        except IntegrityError as exc:
            remove_artifact(storage_key)
            raise AppError(ErrorCode.SKILL_KEY_EXISTS, message_args={"key": chosen_key}) from exc
        except BaseException:
            remove_artifact(storage_key)
            raise
        return skill, artifact

    async def add_artifact(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        *,
        version: str | None,
        default_script: str | None,
        data: bytes,
        actor: AuditActor,
        idempotency_key: str | None = None,
    ) -> SkillArtifactDetail:
        with validated_package(data) as package:
            effective_version = (
                version or package.manifest.version or DEFAULT_SKILL_VERSION
            ).strip()
            fingerprint = self._fingerprint(
                "artifact",
                tenant_id,
                {
                    "skill_id": str(skill_id),
                    "version": effective_version,
                    "default_script": default_script,
                    "data_checksum": checksum_of(data),
                },
            )
            if idempotency_key:
                await self._lock_idempotency(tenant_id, idempotency_key, "artifact")
                replayed = await self._idempotency_replay(
                    tenant_id, idempotency_key, "artifact", fingerprint
                )
                if replayed is not None:
                    return SkillArtifactDetail(**replayed)
            skill = await self.get_skill(tenant_id, skill_id)
            self._require_skill_mutable(skill, actor)
            checksum = checksum_of(data)
            await self._require_absent_version(skill.id, effective_version, checksum)
            artifact_id = uuid.uuid4()
            storage_key = artifact_storage_key(skill.id, artifact_id)
            artifact = self._build_artifact(
                skill_id=skill.id,
                artifact_id=artifact_id,
                storage_key=storage_key,
                version=effective_version,
                checksum=checksum,
                default_script=self._validated_default_script(default_script, package),
                data=data,
                package=package,
                actor=actor,
                source=SkillSource(skill.source),
            )
            before = skill_snapshot(skill)
            write_artifact(storage_key, data)
            try:
                self._session.add(artifact)
                await self._session.flush()
                skill.current_artifact_id = artifact.id
                skill.update_time = datetime.now(UTC)
                await self._session.flush()
                await self._record_artifact_audit(tenant_id, actor, "CREATE", artifact, None)
                await self._record_audit(tenant_id, actor, AUDIT_SKILL, skill.id, "UPDATE", before, skill)
            except IntegrityError as exc:
                remove_artifact(storage_key)
                raise AppError(ErrorCode.SKILL_VERSION_EXISTS) from exc
            except BaseException:
                remove_artifact(storage_key)
                raise
        detail = artifact_detail(artifact)
        if idempotency_key:
            await self._record_idempotency(
                tenant_id, idempotency_key, "artifact", fingerprint, detail.model_dump(mode="json")
            )
        return detail

    async def cleanup_orphan_artifacts(
        self,
        *,
        grace_seconds: float = 3600.0,
        root: str | Path | None = None,
    ) -> list[str]:
        """扫描 Artifact 目录，删除 DB 无记录且早于宽限期的孤儿文件。"""
        known = await self._skills.list_storage_keys()
        return cleanup_orphan_files(known, grace_seconds=grace_seconds, root=root)

    async def list_artifacts(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        page: int,
        page_size: int,
    ) -> tuple[list[SkillArtifactDetail], int]:
        skill = await self.get_skill(tenant_id, skill_id)
        artifacts, total = await self._skills.list_artifacts(skill.id, page, page_size)
        return [artifact_detail(artifact) for artifact in artifacts], total

    async def get_artifact(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        artifact_id: uuid.UUID,
    ) -> SkillArtifactDetail:
        skill = await self.get_skill(tenant_id, skill_id)
        artifact = await self._skills.get_artifact(skill.id, artifact_id)
        if artifact is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return artifact_detail(artifact)

    async def list_grants(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[SkillUserGrantItem], int]:
        skill = await self.get_skill(tenant_id, skill_id)
        rows, total = await self._grants.list_with_users(skill.id, page, page_size)
        return [grant_item(grant, user) for grant, user in rows], total

    async def list_agents(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[SkillAgentItem], int]:
        skill = await self.get_skill(tenant_id, skill_id)
        rows, total = await self._skills.list_agents_for_skill(skill.id, page, page_size)
        return [skill_agent_item(agent, binding) for agent, binding in rows], total

    async def add_grant(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        user_id: uuid.UUID,
        actor: AuditActor,
    ) -> SkillUserGrantItem:
        skill = await self.get_skill(tenant_id, skill_id)
        user = await self._require_platform_user(tenant_id, user_id)
        grant = await self._grants.find(skill.id, user_id)
        if grant is None or grant.is_deleted:
            before = grant_snapshot(grant) if grant is not None else None
            if grant is None:
                grant = SkillUserGrant(
                    skill_id=skill.id,
                    user_id=user_id,
                    granted_by=actor.account_id,
                )
                await self._grants.add(grant)
            else:
                grant.is_deleted = False
                grant.granted_by = actor.account_id
                grant.update_time = datetime.now(UTC)
                await self._session.flush()
            await self._record_grant_audit(tenant_id, actor, grant, before)
        # 幂等：已授权时直接返回既有记录，不重复写审计（与用户↔Agent 授权口径一致）
        return grant_item(grant, user)

    async def remove_grant(
        self,
        tenant_id: str,
        skill_id: uuid.UUID,
        user_id: uuid.UUID,
        actor: AuditActor,
    ) -> None:
        skill = await self.get_skill(tenant_id, skill_id)
        grant = await self._grants.find(skill.id, user_id)
        if grant is None or grant.is_deleted:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        before = grant_snapshot(grant)
        grant.is_deleted = True
        grant.update_time = datetime.now(UTC)
        await self._session.flush()
        await self._record_grant_audit(tenant_id, actor, grant, before)

    async def list_agent_skills(
        self,
        tenant_id: str,
        agent_id: uuid.UUID,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[AgentSkillBindingItem], int]:
        await self._require_agent(tenant_id, agent_id)
        rows, total = await self._bindings.list_for_agent(tenant_id, agent_id, page, page_size)
        items = [binding_item(binding, skill, artifact) for binding, skill, artifact in rows]
        return items, total

    async def list_available_for_agent(
        self,
        tenant_id: str,
        agent_id: uuid.UUID,
        keyword: str | None,
        page: int,
        page_size: int,
    ) -> tuple[list[dict[str, Any]], int]:
        await self._require_agent(tenant_id, agent_id)
        rows, total = await self._skills.list_available_for_agent(
            tenant_id, agent_id, keyword, page, page_size
        )
        return [
            {"skill_id": str(skill.id), "key": skill.key, "name": skill.name}
            for skill in rows
        ], total

    async def bind_skill(
        self,
        tenant_id: str,
        agent_id: uuid.UUID,
        skill_id: uuid.UUID,
        actor: AuditActor,
        sort_order: int = 0,
    ) -> AgentSkillBindingItem:
        agent = await self._require_agent(tenant_id, agent_id)
        skill = await self.get_skill(tenant_id, skill_id)
        if skill.source == SkillSource.SYSTEM:
            # 系统 Skill 是租户全局能力（不依赖 AgentSkillBinding）；绑定行没有效果，
            # 直接拒绝，避免 UI 之外的调用制造无效数据。
            raise AppError(
                ErrorCode.COMMON_VALIDATION_ERROR,
                data={"field": "skill_id", "reason": "SYSTEM_SKILL_GLOBAL"},
            )
        binding = await self._bindings.find(agent.id, skill.id)
        artifact = await self._skills.get_current_artifact(skill)
        if binding is not None and not binding.is_deleted:
            return binding_item(binding, skill, artifact)
        before = binding_snapshot(binding) if binding is not None else None
        if binding is None:
            binding = AgentSkillBinding(
                agent_id=agent.id, skill_id=skill.id, sort_order=sort_order
            )
            await self._bindings.add(binding)
        else:
            binding.is_deleted = False
            binding.sort_order = sort_order  # 恢复历史行时应用新排序
            binding.update_time = datetime.now(UTC)
            await self._session.flush()
        await self._record_binding_audit(tenant_id, actor, binding, before)
        return binding_item(binding, skill, artifact)

    async def unbind_skill(
        self,
        tenant_id: str,
        agent_id: uuid.UUID,
        skill_id: uuid.UUID,
        actor: AuditActor,
    ) -> dict[str, Any]:
        agent = await self._require_agent(tenant_id, agent_id)
        binding = await self._bindings.find(agent.id, skill_id)
        if binding is None or binding.is_deleted:
            # 幂等：关系不存在或已解除仍返回成功
            return {"agent_id": str(agent.id), "skill_id": str(skill_id), "is_deleted": True}
        before = binding_snapshot(binding)
        binding.is_deleted = True
        binding.update_time = datetime.now(UTC)
        await self._session.flush()
        await self._record_binding_audit(tenant_id, actor, binding, before)
        return {"agent_id": str(agent.id), "skill_id": str(skill_id), "is_deleted": True}

    def _build_artifact(
        self,
        *,
        skill_id: uuid.UUID,
        artifact_id: uuid.UUID,
        storage_key: str,
        version: str,
        checksum: str,
        default_script: str | None,
        data: bytes,
        package: ValidatedSkillPackage,
        actor: AuditActor,
        source: SkillSource,
    ) -> SkillArtifact:
        return SkillArtifact(
            id=artifact_id,
            skill_id=skill_id,
            version=version,
            checksum=checksum,
            storage_key=storage_key,
            frontmatter_json=package.frontmatter,
            manifest_json={
                "files": list(package.files),
                "file_count": len(package.files),
                "total_size": package.total_size,
            },
            execution_mode=package.manifest.execution.value,
            instructions=package.instructions,
            default_script=default_script,
            package_size=len(data),
            validation_status=VALIDATION_READY,
            created_by=actor.account_id,
            review_status=SkillReviewStatus.APPROVED,
            source=source,
        )

    def _validated_default_script(
        self,
        value: str | None,
        package: ValidatedSkillPackage,
    ) -> str | None:
        require_result_entrypoint(value, package)
        if value is None:
            return None
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts or path.suffix.lower() != ".py":
            raise invalid_package("DEFAULT_SCRIPT_INVALID", path=value)
        if not any(
            entry["path"] == value or entry["path"].endswith(f"/{value}")
            for entry in package.files
        ):
            raise invalid_package("DEFAULT_SCRIPT_INVALID", path=value)
        return value

    async def _require_absent_version(
        self,
        skill_id: uuid.UUID,
        version: str,
        checksum: str,
    ) -> None:
        if await self._skills.find_artifact_by_version(skill_id, version) is not None:
            raise AppError(ErrorCode.SKILL_VERSION_EXISTS)
        if await self._skills.find_artifact_by_checksum(skill_id, checksum) is not None:
            raise AppError(ErrorCode.SKILL_VERSION_EXISTS)

    def _require_skill_mutable(self, skill: Skill, actor: AuditActor) -> None:
        """Console 侧可变性门控。

        - USER 与 SYSTEM Skill 都只允许 ADMIN：BUILDER 不得改字段、追加 artifact 或软删；
          USER Skill 的正常变更仍走草稿提交链路，管理员可用「解绑 + 软删」专用端点。
        - ADMIN Skill 是 Console 账号共同维护的业务面，ADMIN/BUILDER 都可改。
        """
        if skill.source in (SkillSource.USER, SkillSource.SYSTEM) and actor.role != ROLE_ADMIN:
            raise AppError(ErrorCode.FORBIDDEN)

    async def _require_platform_user(self, tenant_id: str, user_id: uuid.UUID) -> PlatformUser:
        user = await self._platform_users.get(tenant_id, user_id)
        if user is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return user

    async def _require_agent(self, tenant_id: str, agent_id: uuid.UUID) -> AgentDefinition:
        agent = await self._agents.get(tenant_id, agent_id)
        if agent is None:
            raise AppError(ErrorCode.AGENT_NOT_FOUND)
        return agent

    async def _record_audit(
        self,
        tenant_id: str,
        actor: AuditActor,
        resource_type: str,
        resource_id: uuid.UUID,
        action: str,
        before: dict[str, Any] | None,
        skill: Skill | None,
    ) -> None:
        await self._audit.record_config_change(
            tenant_id=tenant_id,
            actor=actor,
            resource_type=resource_type,
            resource_id=resource_id,
            action=action,
            before=before,
            after=skill_snapshot(skill) if skill is not None else None,
        )

    async def _record_artifact_audit(
        self,
        tenant_id: str,
        actor: AuditActor,
        action: str,
        artifact: SkillArtifact,
        before: dict[str, Any] | None,
    ) -> None:
        await self._audit.record_config_change(
            tenant_id=tenant_id,
            actor=actor,
            resource_type=AUDIT_ARTIFACT,
            resource_id=artifact.id,
            action=action,
            before=before,
            after=artifact_snapshot(artifact),
        )

    async def _record_grant_audit(
        self,
        tenant_id: str,
        actor: AuditActor,
        grant: SkillUserGrant,
        before: dict[str, Any] | None,
    ) -> None:
        await self._audit.record_config_change(
            tenant_id=tenant_id,
            actor=actor,
            resource_type=AUDIT_GRANT,
            resource_id=grant.id,
            action="DELETE" if grant.is_deleted else "CREATE",
            before=before,
            after=grant_snapshot(grant),
        )

    async def _record_binding_audit(
        self,
        tenant_id: str,
        actor: AuditActor,
        binding: AgentSkillBinding,
        before: dict[str, Any] | None,
    ) -> None:
        await self._audit.record_config_change(
            tenant_id=tenant_id,
            actor=actor,
            resource_type=AUDIT_BINDING,
            resource_id=binding.id,
            action="DELETE" if binding.is_deleted else "CREATE",
            before=before,
            after=binding_snapshot(binding),
        )
