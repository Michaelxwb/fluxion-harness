"""持有者只使用本次领取的租户、执行、owner 与 epoch，禁止从重载行借用新身份。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from muad_agent_core.runner_errors import RunnerCancelled
from muad_contracts import TaskStatus
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.task import TaskExecution


class AgenticLeaseLost(RunnerCancelled):
    """执行权已失效，停止本地执行，状态仍交给 Worker 的 CAS 收尾。"""


@dataclass(frozen=True, slots=True)
class ExecutionIdentity:
    tenant_id: str
    execution_id: UUID
    owner: str
    epoch: int

    @classmethod
    def from_task(cls, task: TaskExecution) -> ExecutionIdentity:
        if not task.lease_owner:
            raise AgenticLeaseLost("execution has no lease owner")
        return cls(task.tenant_id, task.id, task.lease_owner, task.lease_epoch)

    def owned(self) -> sa.ColumnElement[bool]:
        return sa.and_(
            TaskExecution.tenant_id == self.tenant_id,
            TaskExecution.id == self.execution_id,
            TaskExecution.status == TaskStatus.RUNNING.value,
            TaskExecution.is_deleted.is_(False),
            TaskExecution.lease_owner == self.owner,
            TaskExecution.lease_epoch == self.epoch,
        )

    def active_at(self, moment: sa.ColumnElement[datetime]) -> sa.ColumnElement[bool]:
        return sa.and_(
            self.owned(), TaskExecution.cancel_requested.is_(False),
            TaskExecution.lease_until > moment, TaskExecution.deadline_at > moment,
        )

    def active(self, row: TaskExecution, moment: datetime) -> bool:
        """批量取锁后根据锁内的窄投影判断，不重新加载快照。"""
        return (
            row.tenant_id == self.tenant_id and row.id == self.execution_id
            and row.status == TaskStatus.RUNNING.value and not row.is_deleted
            and bool(row.lease_owner) and row.lease_owner == self.owner and row.lease_epoch == self.epoch
            and not row.cancel_requested and row.lease_until is not None
            and row.lease_until > moment and row.deadline_at > moment
        )

    async def lock_active(self, session: AsyncSession) -> datetime:
        """单行执行权在锁后取实时时钟，和写入共享事务。"""
        locked = (
            sa.select(TaskExecution.lease_until, TaskExecution.deadline_at)
            .where(self.owned(), TaskExecution.cancel_requested.is_(False))
            .with_for_update().cte("locked").prefix_with("MATERIALIZED")
        )
        moment: datetime | None = await session.scalar(
            sa.select(sa.func.clock_timestamp()).select_from(locked).where(
                locked.c.lease_until > sa.func.clock_timestamp(),
                locked.c.deadline_at > sa.func.clock_timestamp(),
            )
        )
        if moment is None:
            raise AgenticLeaseLost("execution authority expired or changed")
        return moment
