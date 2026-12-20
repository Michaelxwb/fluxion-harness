"""PG 只读模型配置（reserve 短事务内 `FOR SHARE`，不写锁、不缓存、不持有密钥）。"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

import sqlalchemy as sa
from muad_contracts.model_pool import derive_model_key_resource_id
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from .model_control_store import Candidate

UUID_ARRAY = postgresql.ARRAY(postgresql.UUID(as_uuid=True))


class ModelConfigMissing(LookupError):
    """显式目标（Probe/Task）当前配置不存在或已软删除。"""


@dataclass(frozen=True, slots=True)
class MemberRef:
    """模型成员的冻结非密钥引用（权重随 Run 冻结）。"""

    deployment_id: uuid.UUID
    credential_id: uuid.UUID
    weight: int


_MODEL_SQL = sa.text(
    "SELECT id, enabled FROM control.model_definition"
    " WHERE tenant_id = :tenant_id AND id = :model_id AND is_deleted = false"
    " FOR SHARE"
)
_MEMBERS_SQL = sa.text(
    "SELECT model_id, id, credential_id, weight FROM control.model_deployment"
    " WHERE tenant_id = :tenant_id AND model_id = ANY(:model_ids) AND is_deleted = false"
    " ORDER BY key, id"
).bindparams(sa.bindparam("model_ids", type_=UUID_ARRAY))
_DEPLOYMENTS_SQL = sa.text(
    "SELECT id, credential_id, weight, enabled FROM control.model_deployment"
    " WHERE tenant_id = :tenant_id AND model_id = :model_id AND is_deleted = false"
    " AND id = ANY(:deployment_ids) ORDER BY id FOR SHARE"
).bindparams(sa.bindparam("deployment_ids", type_=UUID_ARRAY))
_PROBE_DEPLOYMENT_SQL = sa.text(
    "SELECT id, credential_id, weight, enabled FROM control.model_deployment"
    " WHERE tenant_id = :tenant_id AND model_id = :model_id AND credential_id = :credential_id"
    " AND is_deleted = false ORDER BY id LIMIT 1 FOR SHARE"
)
_CREDENTIALS_SQL = sa.text(
    "SELECT id, revision, provider_key, api_key_digest, quota_group_id, max_inflight, enabled"
    " FROM control.model_credential"
    " WHERE tenant_id = :tenant_id AND id = ANY(:credential_ids) AND is_deleted = false"
    " ORDER BY id FOR SHARE"
).bindparams(sa.bindparam("credential_ids", type_=UUID_ARRAY))
_QUOTA_GROUPS_SQL = sa.text(
    "SELECT id, max_inflight, rpm, tpm FROM control.model_quota_group"
    " WHERE tenant_id = :tenant_id AND id = ANY(:group_ids) AND is_deleted = false"
    " ORDER BY id FOR SHARE"
).bindparams(sa.bindparam("group_ids", type_=UUID_ARRAY))


class ModelConfigReader:
    """reserve 路径的 PG 配置读取：所有容量相关配置行在同一事务 `FOR SHARE`。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def read_member_refs_many(
        self, *, tenant_id: str, model_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[MemberRef, ...]]:
        if not model_ids:
            return {}
        rows = (
            await self._session.execute(
                _MEMBERS_SQL, {"tenant_id": tenant_id, "model_ids": list(model_ids)}
            )
        ).mappings().all()
        grouped: dict[uuid.UUID, list[MemberRef]] = {}
        for row in rows:
            grouped.setdefault(row["model_id"], []).append(
                MemberRef(
                    deployment_id=row["id"],
                    credential_id=row["credential_id"],
                    weight=int(row["weight"]),
                )
            )
        return {model_id: tuple(refs) for model_id, refs in grouped.items()}

    async def read_candidates_for_reserve(
        self,
        *,
        tenant_id: str,
        model_id: uuid.UUID,
        members: Sequence[MemberRef],
    ) -> tuple[Candidate, ...]:
        """按冻结成员引用读当前可执行配置；无候选返回空元组。"""
        if not members:
            return ()
        model = await self._lock_model(tenant_id=tenant_id, model_id=model_id)
        if model is None:
            return ()
        refs = {member.deployment_id: member for member in members}
        weights = {member.deployment_id: member.weight for member in members}
        deployments = await self._lock_deployments(
            tenant_id=tenant_id,
            model_id=model_id,
            deployment_ids=list(weights),
        )
        creds = await self._lock_credentials(
            tenant_id=tenant_id,
            credential_ids=[row["credential_id"] for row in deployments],
        )
        groups = await self._lock_groups(
            tenant_id=tenant_id,
            group_ids=[
                row["quota_group_id"]
                for row in creds.values()
                if row["quota_group_id"] is not None
            ],
        )
        model_enabled = bool(model["enabled"])
        candidates: list[Candidate] = []
        for deployment in deployments:
            ref = refs.get(deployment["id"])
            if ref is None or ref.credential_id != deployment["credential_id"]:
                continue
            cred = creds.get(deployment["credential_id"])
            if cred is None:
                continue
            group = _group_of(cred, groups)
            if cred["quota_group_id"] is not None and group is None:
                continue
            candidates.append(
                _candidate(
                    tenant_id=tenant_id,
                    deployment=deployment,
                    cred=cred,
                    group=group,
                    weight=weights.get(deployment["id"], int(deployment["weight"])),
                    model_enabled=model_enabled,
                )
            )
        return tuple(candidates)

    async def read_probe_candidate(
        self, *, tenant_id: str, model_id: uuid.UUID, credential_id: uuid.UUID
    ) -> Candidate:
        model = await self._lock_model(tenant_id=tenant_id, model_id=model_id)
        if model is None:
            raise ModelConfigMissing("model not found")
        row = (
            await self._session.execute(
                _PROBE_DEPLOYMENT_SQL,
                {"tenant_id": tenant_id, "model_id": model_id, "credential_id": credential_id},
            )
        ).mappings().one_or_none()
        if row is None:
            raise ModelConfigMissing("deployment not found")
        return await self._candidate_for_deployment(
            tenant_id=tenant_id,
            model_id=model_id,
            deployment=row,
            model_enabled=bool(model["enabled"]),
        )

    async def read_task_candidate(
        self,
        *,
        tenant_id: str,
        model_id: uuid.UUID,
        deployment_id: uuid.UUID,
        credential_id: uuid.UUID,
    ) -> Candidate:
        model = await self._lock_model(tenant_id=tenant_id, model_id=model_id)
        if model is None:
            raise ModelConfigMissing("model not found")
        rows = await self._lock_deployments(
            tenant_id=tenant_id,
            model_id=model_id,
            deployment_ids=[deployment_id],
        )
        row = next(
            (
                item
                for item in rows
                if item["id"] == deployment_id and item["credential_id"] == credential_id
            ),
            None,
        )
        if row is None:
            raise ModelConfigMissing("deployment not found")
        return await self._candidate_for_deployment(
            tenant_id=tenant_id,
            model_id=model_id,
            deployment=row,
            model_enabled=bool(model["enabled"]),
        )

    async def _candidate_for_deployment(
        self,
        *,
        tenant_id: str,
        model_id: uuid.UUID,
        deployment: sa.RowMapping,
        model_enabled: bool,
    ) -> Candidate:
        creds = await self._lock_credentials(
            tenant_id=tenant_id, credential_ids=[deployment["credential_id"]]
        )
        cred = creds.get(deployment["credential_id"])
        if cred is None:
            raise ModelConfigMissing("credential not found")
        group_ids = [] if cred["quota_group_id"] is None else [cred["quota_group_id"]]
        groups = await self._lock_groups(tenant_id=tenant_id, group_ids=group_ids)
        group = _group_of(cred, groups)
        if cred["quota_group_id"] is not None and group is None:
            raise ModelConfigMissing("quota group not found")
        return _candidate(
            tenant_id=tenant_id,
            deployment=deployment,
            cred=cred,
            group=group,
            weight=int(deployment["weight"]),
            model_enabled=model_enabled,
        )

    async def _lock_model(
        self, *, tenant_id: str, model_id: uuid.UUID
    ) -> sa.RowMapping | None:
        return (
            await self._session.execute(
                _MODEL_SQL, {"tenant_id": tenant_id, "model_id": model_id}
            )
        ).mappings().one_or_none()

    async def _lock_deployments(
        self,
        *,
        tenant_id: str,
        model_id: uuid.UUID,
        deployment_ids: Sequence[uuid.UUID],
    ) -> list[sa.RowMapping]:
        if not deployment_ids:
            return []
        return list(
            (
                await self._session.execute(
                    _DEPLOYMENTS_SQL,
                    {
                        "tenant_id": tenant_id,
                        "model_id": model_id,
                        "deployment_ids": list(deployment_ids),
                    },
                )
            ).mappings().all()
        )

    async def _lock_credentials(
        self, *, tenant_id: str, credential_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, sa.RowMapping]:
        ids = list(dict.fromkeys(credential_ids))
        if not ids:
            return {}
        rows = (
            await self._session.execute(
                _CREDENTIALS_SQL, {"tenant_id": tenant_id, "credential_ids": ids}
            )
        ).mappings().all()
        return {row["id"]: row for row in rows}

    async def _lock_groups(
        self, *, tenant_id: str, group_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, sa.RowMapping]:
        ids = list(dict.fromkeys(group_ids))
        if not ids:
            return {}
        rows = (
            await self._session.execute(
                _QUOTA_GROUPS_SQL, {"tenant_id": tenant_id, "group_ids": ids}
            )
        ).mappings().all()
        return {row["id"]: row for row in rows}


def _group_of(
    cred: sa.RowMapping, groups: dict[uuid.UUID, sa.RowMapping]
) -> sa.RowMapping | None:
    if cred["quota_group_id"] is None:
        return None
    return groups.get(cred["quota_group_id"])


def _candidate(
    *,
    tenant_id: str,
    deployment: sa.RowMapping,
    cred: sa.RowMapping,
    group: sa.RowMapping | None,
    weight: int,
    model_enabled: bool,
) -> Candidate:
    group_id = cred["quota_group_id"]
    return Candidate(
        deployment_id=deployment["id"],
        credential_id=cred["id"],
        credential_revision=int(cred["revision"]),
        key_resource_id=derive_model_key_resource_id(
            tenant_id, str(cred["provider_key"]), str(cred["api_key_digest"])
        ),
        quota_group_id=None if group_id is None else group_id,
        weight=max(1, int(weight)),
        enabled=bool(model_enabled and deployment["enabled"] and cred["enabled"]),
        key_max_inflight=int(cred["max_inflight"]),
        key_rpm=None,
        key_tpm=None,
        group_max_inflight=None if group is None else int(group["max_inflight"]),
        group_rpm=None if group is None or group["rpm"] is None else int(group["rpm"]),
        group_tpm=None if group is None or group["tpm"] is None else int(group["tpm"]),
    )


__all__ = ["MemberRef", "ModelConfigMissing", "ModelConfigReader"]
