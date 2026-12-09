"""Owner-scoped workspace maintenance, independent of business execution admission."""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import sqlalchemy as sa
from muad_agent_core.sandbox.workspace import (
    WorkspaceLayout,
    WorkspaceQuotaExceeded,
    WorkspaceQuotaPolicy,
    WorkspaceUnavailable,
    WorkspaceUsage,
    scan_workspace_usage,
)
from sqlalchemy.ext.asyncio import AsyncSession

from .models.workspace import Workspace, WorkspaceLease


@dataclass(frozen=True)
class WorkspaceOwner:
    tenant_id: str
    user_id: uuid.UUID
    agent_id: uuid.UUID

    def directory(self, layout: WorkspaceLayout) -> Path:
        root = layout.workspace_dir(
            tenant_id=self.tenant_id, user_id=str(self.user_id), agent_id=str(self.agent_id)
        )
        if not root.is_dir() or root.resolve(strict=True) != layout.root.resolve(
            strict=True
        ) / root.relative_to(layout.root):
            raise WorkspaceUnavailable("workspace directory unavailable")
        return root


@dataclass(frozen=True)
class UsageReport:
    before: WorkspaceUsage
    current: WorkspaceUsage
    user: WorkspaceUsage
    limits: WorkspaceQuotaPolicy
    reason: str | None


@asynccontextmanager
async def idle_workspace(session: AsyncSession, owner: WorkspaceOwner) -> AsyncIterator[Workspace]:
    """Share the row lock used by Runtime/Worker lease acquisition and TTL maintenance."""
    async with session.begin():
        workspace = await session.scalar(sa.select(Workspace).where(
            Workspace.tenant_id == owner.tenant_id, Workspace.user_id == owner.user_id,
            Workspace.agent_id == owner.agent_id, Workspace.is_deleted.is_(False),
        ).with_for_update().execution_options(populate_existing=True))
        if workspace is None or workspace.state != "ACTIVE":
            raise WorkspaceUnavailable("workspace unavailable")
        active = await session.scalar(sa.select(WorkspaceLease.id).where(
            WorkspaceLease.workspace_id == workspace.id, WorkspaceLease.is_deleted.is_(False),
            WorkspaceLease.lease_until > sa.func.now(),
        ).limit(1))
        if active is not None:
            raise WorkspaceUnavailable("workspace in use")
        yield workspace


async def recount_workspace(
    session: AsyncSession, owner: WorkspaceOwner, layout: WorkspaceLayout,
) -> UsageReport:
    async with idle_workspace(session, owner) as workspace:
        directory = owner.directory(layout)
        before = WorkspaceUsage(workspace.size_bytes, workspace.file_count)
        current = await asyncio.to_thread(scan_workspace_usage, directory)
        owner.directory(layout)
        workspace.size_bytes, workspace.file_count = current.size_bytes, current.file_count
        await session.flush()
        totals = (await session.execute(sa.select(
            sa.func.sum(Workspace.size_bytes), sa.func.sum(Workspace.file_count),
        ).where(Workspace.tenant_id == owner.tenant_id, Workspace.user_id == owner.user_id,
                Workspace.is_deleted.is_(False)))).one()
        user = WorkspaceUsage(int(totals[0]), int(totals[1]))
        limits = WorkspaceQuotaPolicy.from_layout(layout)
        reason = None
        try:
            limits.ensure_allowed(current, user)
        except WorkspaceQuotaExceeded as exc:
            reason = exc.reason
        return UsageReport(before, current, user, limits, reason)
