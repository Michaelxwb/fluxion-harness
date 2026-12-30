"""工作区获取、配额和结算均在本宿主的独立短事务中完成。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import sqlalchemy as sa
from muad_agent_core.sandbox import workspace_sql as sql
from muad_agent_core.sandbox.workspace import (
    WORKSPACE_STATE_ACTIVE,
    WorkspaceLeaseRecord,
    WorkspaceQuotaPolicy,
    WorkspaceQuotaWarning,
    WorkspaceUsage,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models.workspace import Workspace

SessionFactoryProvider = Callable[[], async_sessionmaker[AsyncSession]]


_ACQUIRE = sa.text(sql.ACQUIRE)
_STATE = sa.text(sql.STATE)
_ISSUE_LEASE = sa.text(sql.ISSUE_LEASE)
_USER_USAGE = sa.text(sql.USER_USAGE)
_RELEASE = sa.text(sql.RELEASE)
_RESERVE_SCAN = sa.text(sql.RESERVE_SCAN)


class WorkerWorkspaceMetadataStore:
    """``WorkspaceMetadataStore`` 协议的 PG 实现（每次 acquire/release 独立短事务）。"""

    def __init__(self, session_factory_provider: SessionFactoryProvider) -> None:
        self._session_factory_provider = session_factory_provider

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
        params = sql.acquire_parameters(tenant_id, user_id, agent_id, execution_id, lease_sec)
        async with self._session_factory_provider().begin() as session:
            workspace = (await session.execute(_ACQUIRE, params)).one_or_none()
            if workspace is None:
                raise sql.unavailable(await session.scalar(_STATE, params))
            params.update(workspace_id=workspace.id, run_id=run_id, task_id=task_id)
            issued = (await session.execute(_ISSUE_LEASE, params)).tuples().one_or_none()
            record = sql.lease_record(workspace.id, workspace.update_time, issued)
            if quota is None or quota_exempt:
                return record, None
            usage = WorkspaceUsage(workspace.size_bytes, workspace.file_count)
            size, count = (await session.execute(_USER_USAGE, params)).one()
            user = WorkspaceUsage(int(size), int(count))
            quota.ensure_allowed(usage, user)
            return record, quota.warning(usage, user)

    async def finish_lease(
        self, record: WorkspaceLeaseRecord, usage: WorkspaceUsage, *, allow_rescan: bool
    ) -> WorkspaceUsage | WorkspaceLeaseRecord | None:
        params = sql.lease_parameters(record)
        async with self._session_factory_provider().begin() as session:
            locked = await session.execute(
                sa.select(Workspace.update_time, Workspace.size_bytes, Workspace.file_count)
                .where(Workspace.id == record.workspace_id, Workspace.is_deleted.is_(False),
                       Workspace.state == WORKSPACE_STATE_ACTIVE)
                .with_for_update()
            )
            row = locked.one_or_none()
            if row is None:
                return None
            changed = row.update_time != record.workspace_version
            if changed and allow_rescan:
                version = await session.scalar(_RESERVE_SCAN, params)
                return replace(record, workspace_version=version) if version is not None else None
            if await session.scalar(_RELEASE, params) is None or changed:
                return None
            if (row.size_bytes, row.file_count) != (usage.size_bytes, usage.file_count):
                await session.execute(
                    sa.update(Workspace).where(Workspace.id == record.workspace_id).values(
                        size_bytes=usage.size_bytes, file_count=usage.file_count,
                        update_time=sa.text(sql.NEXT_VERSION),
                    )
                )
            return usage

    async def release(self, record: WorkspaceLeaseRecord) -> None:
        async with self._session_factory_provider().begin() as session:
            await session.execute(_RELEASE, sql.lease_parameters(record))


__all__ = ["SessionFactoryProvider", "WorkerWorkspaceMetadataStore"]
