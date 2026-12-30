"""In-memory metadata for sandbox tests. Locking and renewal are tested against PostgreSQL."""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from muad_agent_core.sandbox import (
    WorkspaceLeaseRecord,
    WorkspaceQuotaPolicy,
    WorkspaceQuotaWarning,
    WorkspaceUsage,
)


class MemoryWorkspaceMetadata:
    def __init__(self, usage: WorkspaceUsage | None = None) -> None:
        self.records: list[WorkspaceLeaseRecord] = []
        self.released: list[uuid.UUID] = []
        self.usage = usage or WorkspaceUsage()

    async def acquire_with_quota(
        self, *, tenant_id: str, user_id: str, agent_id: str, execution_id: str, run_id: str,
        task_id: str, lease_sec: float, quota: WorkspaceQuotaPolicy | None, quota_exempt: bool,
    ) -> tuple[WorkspaceLeaseRecord, WorkspaceQuotaWarning | None]:
        warning = None
        if quota is not None and not quota_exempt:
            quota.ensure_allowed(self.usage, self.usage)
            warning = quota.warning(self.usage, self.usage)
        now = datetime.now(UTC)
        record = WorkspaceLeaseRecord(
            id=uuid.uuid4(), workspace_id=uuid.uuid4(), execution_id=execution_id,
            lease_until=now + timedelta(seconds=lease_sec), lease_version=now, workspace_version=now,
        )
        self.records.append(record)
        return record, warning

    async def release(self, record: WorkspaceLeaseRecord) -> None:
        self.released.append(record.id)

    async def finish_lease(
        self, record: WorkspaceLeaseRecord, usage: WorkspaceUsage, *, allow_rescan: bool
    ) -> WorkspaceUsage:
        self.usage = usage or WorkspaceUsage()
        await self.release(record)
        return usage
