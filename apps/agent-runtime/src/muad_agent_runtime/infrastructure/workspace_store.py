"""``task.workspace`` / ``task.workspace_lease`` 的 PostgreSQL 适配器。

Runtime 在执行前 acquire（复用/创建 workspace、touch last_access、幂等续租），执行后
release（软删租约）。时间全部取 PG ``now()``：租约归属跨 Pod，不能用本机墙钟判定。

``DELETING``/``DELETED`` 的 workspace 拒绝新执行并抛 ``WorkspaceDeleting``；本模块不实现
配额/TTL/清理，那些归 Worker 的 ``workspace.maintenance`` 循环（TASK-006）。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime

import sqlalchemy as sa
from muad_agent_core.sandbox.workspace import (
    WORKSPACE_STATE_ACTIVE,
    WorkspaceDeleting,
    WorkspaceLeaseRecord,
    WorkspaceQuotaPolicy,
    WorkspaceQuotaWarning,
    WorkspaceUnavailable,
    WorkspaceUsage,
)
from muad_logging import get_logger
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models.workspace import Workspace, WorkspaceLease

logger = get_logger("muad_agent_runtime.workspace")

SessionFactoryProvider = Callable[[], async_sessionmaker[AsyncSession]]


def _uuid(value: str | uuid.UUID, label: str) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise WorkspaceUnavailable(f"invalid workspace {label}: {value!r}") from exc


def _lease_until(lease_sec: float) -> sa.ColumnElement[datetime]:
    return sa.func.now() + sa.text("make_interval(secs => :lease_sec)").bindparams(
        lease_sec=lease_sec
    )


class SqlWorkspaceMetadataStore:
    """``WorkspaceMetadataStore`` 协议的 PG 实现（每次 acquire/release 独立短事务）。"""

    def __init__(self, session_factory_provider: SessionFactoryProvider) -> None:
        self._session_factory_provider = session_factory_provider

    @staticmethod
    def _validate_acquire(
        *, tenant_id: str, execution_id: str, lease_sec: float
    ) -> None:
        if not tenant_id:
            raise WorkspaceUnavailable("workspace tenant_id must not be empty")
        if not execution_id:
            raise WorkspaceUnavailable("workspace execution_id must not be empty")
        if lease_sec <= 0:
            raise WorkspaceUnavailable("workspace lease_sec must be positive")

    async def _acquire_in_session(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        user_id: str,
        agent_id: str,
        execution_id: str,
        run_id: str,
        task_id: str,
        lease_sec: float,
    ) -> WorkspaceLeaseRecord:
        user_uuid = _uuid(user_id, "user_id")
        agent_uuid = _uuid(agent_id, "agent_id")
        await session.execute(
            pg_insert(Workspace)
            .values(tenant_id=tenant_id, user_id=user_uuid, agent_id=agent_uuid)
            .on_conflict_do_nothing(
                index_elements=[Workspace.tenant_id, Workspace.user_id, Workspace.agent_id],
                index_where=sa.text("is_deleted = false"),
            )
        )
        workspace = await session.scalar(
            sa.select(Workspace)
            .where(
                Workspace.tenant_id == tenant_id,
                Workspace.user_id == user_uuid,
                Workspace.agent_id == agent_uuid,
                Workspace.is_deleted.is_(False),
            )
            .with_for_update()
        )
        if workspace is None:
            raise WorkspaceUnavailable("workspace metadata is unavailable after upsert")
        if workspace.state != WORKSPACE_STATE_ACTIVE:
            raise WorkspaceDeleting(f"workspace is not active: {workspace.state}")
        workspace.last_access_time = sa.func.now()
        workspace.update_time = sa.func.now()
        await session.execute(
            pg_insert(WorkspaceLease)
            .values(
                workspace_id=workspace.id,
                run_id=run_id,
                task_id=task_id,
                execution_id=execution_id,
                lease_until=_lease_until(lease_sec),
            )
            .on_conflict_do_update(
                index_elements=[WorkspaceLease.workspace_id, WorkspaceLease.execution_id],
                index_where=sa.text("is_deleted = false"),
                set_={
                    "run_id": run_id,
                    "task_id": task_id,
                    "lease_until": _lease_until(lease_sec),
                    "update_time": sa.func.now(),
                },
            )
        )
        lease = await session.scalar(
            sa.select(WorkspaceLease).where(
                WorkspaceLease.workspace_id == workspace.id,
                WorkspaceLease.execution_id == execution_id,
                WorkspaceLease.is_deleted.is_(False),
            )
        )
        if lease is None:
            raise WorkspaceUnavailable("workspace lease is unavailable after upsert")
        return WorkspaceLeaseRecord(
            id=lease.id,
            workspace_id=workspace.id,
            execution_id=lease.execution_id,
            lease_until=lease.lease_until,
        )

    async def acquire(
        self,
        *,
        tenant_id: str,
        user_id: str,
        agent_id: str,
        execution_id: str,
        run_id: str,
        task_id: str,
        lease_sec: float,
    ) -> WorkspaceLeaseRecord:
        self._validate_acquire(
            tenant_id=tenant_id, execution_id=execution_id, lease_sec=lease_sec
        )
        factory = self._session_factory_provider()
        async with factory() as session:
            async with session.begin():
                return await self._acquire_in_session(
                    session,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    agent_id=agent_id,
                    execution_id=execution_id,
                    run_id=run_id,
                    task_id=task_id,
                    lease_sec=lease_sec,
                )

    async def acquire_with_quota(
        self,
        *,
        tenant_id: str,
        user_id: str,
        agent_id: str,
        execution_id: str,
        run_id: str,
        task_id: str,
        lease_sec: float,
        quota: WorkspaceQuotaPolicy | None,
        quota_exempt: bool,
    ) -> tuple[WorkspaceLeaseRecord, WorkspaceQuotaWarning | None]:
        self._validate_acquire(
            tenant_id=tenant_id, execution_id=execution_id, lease_sec=lease_sec
        )
        user_uuid = _uuid(user_id, "user_id")
        factory = self._session_factory_provider()
        async with factory() as session:
            async with session.begin():
                record = await self._acquire_in_session(
                    session,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    agent_id=agent_id,
                    execution_id=execution_id,
                    run_id=run_id,
                    task_id=task_id,
                    lease_sec=lease_sec,
                )
                if quota is None or quota_exempt:
                    return record, None
                workspace_usage = await self._workspace_usage_query(session, record.workspace_id)
                user_usage = await self._user_usage_query(session, tenant_id, user_uuid)
                quota.ensure_allowed(workspace_usage, user_usage)
                return record, quota.warning(workspace_usage, user_usage)

    async def _workspace_usage_query(
        self, session: AsyncSession, workspace_id: uuid.UUID
    ) -> WorkspaceUsage:
        row = (
            await session.execute(
                sa.select(Workspace.size_bytes, Workspace.file_count).where(
                    Workspace.id == workspace_id,
                    Workspace.is_deleted.is_(False),
                )
            )
        ).one_or_none()
        if row is None:
            raise WorkspaceUnavailable(f"workspace metadata is unavailable: {workspace_id}")
        return WorkspaceUsage(size_bytes=int(row.size_bytes), file_count=int(row.file_count))

    async def _user_usage_query(
        self, session: AsyncSession, tenant_id: str, user_uuid: uuid.UUID
    ) -> WorkspaceUsage:
        row = (
            await session.execute(
                sa.select(
                    sa.func.coalesce(sa.func.sum(Workspace.size_bytes), 0),
                    sa.func.coalesce(sa.func.sum(Workspace.file_count), 0),
                ).where(
                    Workspace.tenant_id == tenant_id,
                    Workspace.user_id == user_uuid,
                    Workspace.is_deleted.is_(False),
                )
            )
        ).one()
        return WorkspaceUsage(size_bytes=int(row[0]), file_count=int(row[1]))

    async def finish_lease(
        self,
        lease_id: uuid.UUID,
        workspace_id: uuid.UUID,
        usage: WorkspaceUsage | None,
    ) -> None:
        factory = self._session_factory_provider()
        async with factory() as session:
            async with session.begin():
                if usage is not None:
                    row = (
                        await session.execute(
                            sa.select(Workspace.size_bytes, Workspace.file_count).where(
                                Workspace.id == workspace_id,
                                Workspace.is_deleted.is_(False),
                            )
                        )
                    ).one_or_none()
                    if row is not None and (
                        int(row.size_bytes) != usage.size_bytes
                        or int(row.file_count) != usage.file_count
                    ):
                        await session.execute(
                            sa.update(Workspace)
                            .where(
                                Workspace.id == workspace_id,
                                Workspace.is_deleted.is_(False),
                            )
                            .values(
                                size_bytes=usage.size_bytes,
                                file_count=usage.file_count,
                                update_time=sa.func.now(),
                            )
                        )
                await session.execute(
                    sa.update(WorkspaceLease)
                    .where(
                        WorkspaceLease.id == lease_id,
                        WorkspaceLease.is_deleted.is_(False),
                    )
                    .values(is_deleted=True, update_time=sa.func.now())
                )

    async def release(self, lease_id: uuid.UUID) -> None:
        factory = self._session_factory_provider()
        async with factory() as session:
            async with session.begin():
                await session.execute(
                    sa.update(WorkspaceLease)
                    .where(
                        WorkspaceLease.id == lease_id,
                        WorkspaceLease.is_deleted.is_(False),
                    )
                    .values(is_deleted=True, update_time=sa.func.now())
                )

    async def workspace_usage(self, workspace_id: uuid.UUID) -> WorkspaceUsage:
        factory = self._session_factory_provider()
        async with factory() as session:
            return await self._workspace_usage_query(session, workspace_id)

    async def user_usage(self, tenant_id: str, user_id: str) -> WorkspaceUsage:
        user_uuid = _uuid(user_id, "user_id")
        factory = self._session_factory_provider()
        async with factory() as session:
            return await self._user_usage_query(session, tenant_id, user_uuid)

    async def record_usage(
        self, workspace_id: uuid.UUID, usage: WorkspaceUsage
    ) -> None:
        factory = self._session_factory_provider()
        async with factory() as session:
            async with session.begin():
                await session.execute(
                    sa.update(Workspace)
                    .where(
                        Workspace.id == workspace_id,
                        Workspace.is_deleted.is_(False),
                    )
                    .values(
                        size_bytes=usage.size_bytes,
                        file_count=usage.file_count,
                        update_time=sa.func.now(),
                    )
                )

    async def record_touch(self, workspace_id: uuid.UUID) -> None:
        """Shell/Skill 访问只更新 last_access_time；配额统计由 ``record_usage`` 单独回写。"""
        factory = self._session_factory_provider()
        async with factory() as session:
            async with session.begin():
                await session.execute(
                    sa.update(Workspace)
                    .where(
                        Workspace.id == workspace_id,
                        Workspace.is_deleted.is_(False),
                    )
                    .values(last_access_time=sa.func.now(), update_time=sa.func.now())
                )


__all__ = ["SessionFactoryProvider", "SqlWorkspaceMetadataStore"]
