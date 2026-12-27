"""BATCH Parent 取消时向下级联（设计 §3.2.2 取消语义 + §3.2.4 Parent/Child）。

用户取消 Parent 即取消整个批量意图：同事务内把所有非终态后代
- `QUEUED/WAITING` → CAS `CANCELLED`（写 `CANCELLED` 事件）；
- `RUNNING` → `cancel_requested=true`，由持有 lease 的 Worker 在检查点协作停止。

按 `parent_id` 逐层下探，嵌套批量同样覆盖；已终态的后代不改。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from muad_contracts import TaskStatus, TerminalStatus
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ..infrastructure.models.task import TaskExecution
from .task_events import EntityType, TaskEventSeed, TaskEventType, append_events
from .terminal_tasks import TerminalChange, publish_results

IDLE_STATUSES = (
    str(TaskStatus.QUEUED),
    str(TaskStatus.WAITING_EXTERNAL),
    str(TaskStatus.WAITING_HUMAN),
)
MAX_CASCADE_DEPTH = 8


async def _cancel_idle_children(
    session: AsyncSession, tenant_id: str, parent_ids: list[uuid.UUID], moment: datetime
) -> list[TaskExecution]:
    result = await session.scalars(
        update(TaskExecution)
        .where(
            TaskExecution.tenant_id == tenant_id,
            TaskExecution.parent_id.in_(parent_ids),
            TaskExecution.status.in_(IDLE_STATUSES),
            TaskExecution.is_deleted.is_(False),
        )
        .values(
            status=str(TaskStatus.CANCELLED),
            cancel_requested=True,
            finished_at=moment,
            wait_kind=None,
            lease_owner=None,
            lease_until=None,
            update_time=moment,
        )
        .returning(TaskExecution)
        .options(load_only(
            TaskExecution.id, TaskExecution.tenant_id, TaskExecution.parent_id,
            TaskExecution.source_run_id, TaskExecution.source_operation_id,
            TaskExecution.completion_mode, TaskExecution.snapshot_hash, TaskExecution.actor_user_id,
        ))
        .execution_options(synchronize_session=False)
    )
    return list(result)


async def _flag_running_children(
    session: AsyncSession, tenant_id: str, parent_ids: list[uuid.UUID], moment: datetime
) -> list[uuid.UUID]:
    result = await session.scalars(
        update(TaskExecution)
        .where(
            TaskExecution.tenant_id == tenant_id,
            TaskExecution.parent_id.in_(parent_ids),
            TaskExecution.status == str(TaskStatus.RUNNING),
            TaskExecution.cancel_requested.is_(False),
            TaskExecution.is_deleted.is_(False),
        )
        .values(cancel_requested=True, update_time=moment)
        .returning(TaskExecution.id)
        .execution_options(synchronize_session=False)
    )
    return list(result)


async def cancel_children(session: AsyncSession, parent: TaskExecution, moment: datetime) -> int:
    """级联取消 `parent` 的全部非终态后代，返回受影响的 Child 数。"""
    frontier = [parent.id]
    affected = 0
    for _ in range(MAX_CASCADE_DEPTH):
        cancelled = await _cancel_idle_children(session, parent.tenant_id, frontier, moment)
        flagged = await _flag_running_children(session, parent.tenant_id, frontier, moment)
        events = await append_events(
            session,
            [
                TaskEventSeed(
                    tenant_id=task.tenant_id,
                    entity_type=EntityType.EXECUTION,
                    entity_id=task.id,
                    event_type=TaskEventType.CANCELLED,
                    payload={"cascade_from": str(parent.id)},
                    occurred_at=moment,
                )
                for task in cancelled
            ],
        )
        if cancelled:
            await publish_results(session, cancelled, TerminalChange(TerminalStatus.CANCELLED), events)
        # RUNNING 的后代只落 `cancel_requested=true`：§3.5.10 的执行事件目录没有
        # “取消请求”一项，状态权威是实体行，真正的 CANCELLED 事件由持有 lease 的
        # Worker 在协作停止时写。
        affected += len(cancelled) + len(flagged)
        frontier = [task.id for task in cancelled] + flagged
        if not frontier:
            break
    return affected


__all__ = ["cancel_children"]
