"""共享账号额度组仓储（设计 §3.3 `control.model_quota_group`）。

`(tenant_id, key)` 去重与并发由真实 partial unique（`uq_model_quota_group_tenant_key`）
兜底；本层只做带租户谓词的读写，不提交事务（提交/回滚由调用方决定）。

降额/新开限流维度的排空判定由 `ModelControlDrainReader` 读取 Redis live 索引完成，本仓储不再
查询旧 `runtime.model_call_lease`。
"""

from __future__ import annotations

import uuid
from typing import Any, cast

from sqlalchemy import CursorResult, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.control import ModelCredential, ModelQuotaGroup


class ModelQuotaGroupRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list(self, tenant_id: str, page: int, page_size: int) -> tuple[list[ModelQuotaGroup], int]:
        conditions = [
            ModelQuotaGroup.tenant_id == tenant_id,
            ModelQuotaGroup.is_deleted.is_(False),
        ]
        total = await self._session.scalar(
            select(func.count()).select_from(ModelQuotaGroup).where(*conditions)
        )
        rows = await self._session.scalars(
            select(ModelQuotaGroup)
            .where(*conditions)
            .order_by(ModelQuotaGroup.update_time.desc(), ModelQuotaGroup.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(rows), int(total or 0)

    async def get(self, tenant_id: str, group_id: uuid.UUID) -> ModelQuotaGroup | None:
        group: ModelQuotaGroup | None = await self._session.scalar(
            select(ModelQuotaGroup).where(
                ModelQuotaGroup.id == group_id,
                ModelQuotaGroup.tenant_id == tenant_id,
                ModelQuotaGroup.is_deleted.is_(False),
            )
        )
        return group

    async def get_for_update(
        self, tenant_id: str, group_id: uuid.UUID
    ) -> ModelQuotaGroup | None:
        group: ModelQuotaGroup | None = await self._session.scalar(
            select(ModelQuotaGroup)
            .where(
                ModelQuotaGroup.id == group_id,
                ModelQuotaGroup.tenant_id == tenant_id,
                ModelQuotaGroup.is_deleted.is_(False),
            )
            .with_for_update()
        )
        return group

    async def find_by_key(self, tenant_id: str, key: str) -> ModelQuotaGroup | None:
        group: ModelQuotaGroup | None = await self._session.scalar(
            select(ModelQuotaGroup).where(
                ModelQuotaGroup.tenant_id == tenant_id,
                ModelQuotaGroup.key == key,
                ModelQuotaGroup.is_deleted.is_(False),
            )
        )
        return group

    async def add(self, group: ModelQuotaGroup) -> ModelQuotaGroup:
        self._session.add(group)
        await self._session.flush()
        return group

    async def cas_update(
        self,
        tenant_id: str,
        group_id: uuid.UUID,
        expected_revision: int,
        values: dict[str, Any],
    ) -> bool:
        """条件更新做 CAS：只有 revision 仍等于 expected_revision 时才写入。

        返回是否命中（False = 期间被他人改过，调用方应抛 REVISION_CONFLICT）。
        """
        result = await self._session.execute(
            update(ModelQuotaGroup)
            .where(
                ModelQuotaGroup.id == group_id,
                ModelQuotaGroup.tenant_id == tenant_id,
                ModelQuotaGroup.revision == expected_revision,
                ModelQuotaGroup.is_deleted.is_(False),
            )
            .values(**values, revision=expected_revision + 1, update_time=func.now())
        )
        return cast(CursorResult[Any], result).rowcount == 1

    async def count_credential_references(self, tenant_id: str, group_id: uuid.UUID) -> int:
        """仍引用该额度组的活跃模型凭据数（删除冲突判定）。"""
        total = await self._session.scalar(
            select(func.count())
            .select_from(ModelCredential)
            .where(
                ModelCredential.tenant_id == tenant_id,
                ModelCredential.quota_group_id == group_id,
                ModelCredential.is_deleted.is_(False),
            )
        )
        return int(total or 0)
