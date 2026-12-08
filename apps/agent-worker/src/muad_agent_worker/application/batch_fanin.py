"""Child 终态时的原子 fan-in（设计 §3.2.4）。

在 Child 终态的同事务内锁住 Parent、统计兄弟终态：
- 仍有非终态兄弟 → 不聚合，按并发上限释放停放的 Child；
- 全部终态 → 按 `aggregate_mode` 聚合，CAS Parent 终态并写 `FAN_IN` 事件。

Parent 行锁先于兄弟统计获取，因此最后一个提交的 Child 事务一定能看到全部终态，
不依赖 Redis 唤醒顺序，也不会重复聚合。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from muad_contracts import TaskStatus, TaskType, TerminalStatus
from pydantic import JsonValue
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.task import TaskExecution
from .batch_fanout import AGGREGATE_ALL, AGGREGATE_BEST_EFFORT, BATCH_REF_KEY, PARKED_NOT_BEFORE
from .terminal_tasks import TerminalChange, lock_task_tree, write_terminal

BATCH_CHILD_FAILED = "BATCH_CHILD_FAILED"
NON_TERMINAL_STATUSES = (
    str(TaskStatus.QUEUED),
    str(TaskStatus.RUNNING),
    str(TaskStatus.WAITING_EXTERNAL),
    str(TaskStatus.WAITING_HUMAN),
)
TERMINAL_STATUSES = (
    str(TaskStatus.COMPLETED),
    str(TaskStatus.FAILED),
    str(TaskStatus.CANCELLED),
)


@dataclass(frozen=True, slots=True)
class FaninOutcome:
    aggregated: bool
    parent_status: str | None
    released: int


async def settle_child(
    session: AsyncSession,
    child: TaskExecution,
    moment: datetime,
) -> FaninOutcome:
    """Child 终态后的同事务收尾；非 Child 或 Parent 已终态时是 no-op。"""
    if child.parent_id is None:
        return FaninOutcome(aggregated=False, parent_status=None, released=0)
    await lock_task_tree(session, child)
    parent = (
        await session.execute(
            select(TaskExecution)
            .where(
                TaskExecution.id == child.parent_id,
                TaskExecution.is_deleted.is_(False),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if parent is None:
        return FaninOutcome(aggregated=False, parent_status=None, released=0)
    # 只有 BATCH（或显式 batch_ref）的 Parent 才做 fan-in；Agentic 的 ASYNC Skill 子 Task
    # 是操作载体，父 Execution 必须继续等待操作结果，不能被聚合成终态。
    if parent.task_type != TaskType.BATCH.value and BATCH_REF_KEY not in (parent.wait_payload_json or {}):
        return FaninOutcome(aggregated=False, parent_status=parent.status, released=0)
    if parent.status in TERMINAL_STATUSES:
        return FaninOutcome(aggregated=False, parent_status=parent.status, released=0)
    siblings = list(
        (
            await session.execute(
                select(TaskExecution).where(
                    TaskExecution.parent_id == parent.id,
                    TaskExecution.is_deleted.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )
    pending = [item for item in siblings if item.status in NON_TERMINAL_STATUSES]
    if pending:
        released = await _release_parked(session, parent, siblings, moment)
        return FaninOutcome(aggregated=False, parent_status=parent.status, released=released)
    status, result, error_code, error_message = _aggregate(parent, siblings)
    rowcount = await _cas_parent(session, parent, status, result, error_code, error_message, moment)
    if rowcount != 1:
        return FaninOutcome(aggregated=False, parent_status=None, released=0)
    return FaninOutcome(aggregated=True, parent_status=status, released=0)


def _is_parked(item: TaskExecution) -> bool:
    """只有 fan-out 停放哨兵才算停放；重试退避中的 QUEUED 有自己的 not_before，不是停放。"""
    return item.status == str(TaskStatus.QUEUED) and item.not_before == PARKED_NOT_BEFORE


async def _release_parked(
    session: AsyncSession,
    parent: TaskExecution,
    siblings: list[TaskExecution],
    moment: datetime,
) -> int:
    """按 Parent 记录的并发上限，把空出的名额释放给最早停放的 Child。

    占用名额的是所有「已放行但未终态」的 Child——包括重试退避中的 QUEUED 和外部等待
    中的 WAITING；否则它们到期后会和新释放的 Child 一起跑，突破并发上限。
    """
    concurrency = _concurrency(parent)
    active = [item for item in siblings if item.status in NON_TERMINAL_STATUSES and not _is_parked(item)]
    slots = concurrency - len(active)
    if slots <= 0:
        return 0
    parked = sorted(
        (item for item in siblings if _is_parked(item)),
        key=lambda item: (item.item_key or "", str(item.id)),
    )[:slots]
    if not parked:
        return 0
    await session.execute(
        update(TaskExecution)
        .where(TaskExecution.id.in_([item.id for item in parked]))
        .values(not_before=moment, update_time=moment)
    )
    return len(parked)


def _concurrency(parent: TaskExecution) -> int:
    batch = (parent.wait_payload_json or {}).get(BATCH_REF_KEY) or {}
    value = batch.get("concurrency")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return 1


def _aggregate(
    parent: TaskExecution, siblings: list[TaskExecution]
) -> tuple[str, dict[str, Any], str | None, str | None]:
    mode = ((parent.wait_payload_json or {}).get(BATCH_REF_KEY) or {}).get("aggregate_mode", AGGREGATE_ALL)
    succeeded = sum(1 for item in siblings if item.status == str(TaskStatus.COMPLETED))
    failed = sum(1 for item in siblings if item.status == str(TaskStatus.FAILED))
    cancelled = sum(1 for item in siblings if item.status == str(TaskStatus.CANCELLED))
    result = {
        "mode": mode,
        "total": len(siblings),
        "succeeded": succeeded,
        "failed": failed,
        "cancelled": cancelled,
    }
    if mode == AGGREGATE_BEST_EFFORT or succeeded == len(siblings):
        return str(TaskStatus.COMPLETED), result, None, None
    message = f"{failed + cancelled} of {len(siblings)} children did not succeed"
    return str(TaskStatus.FAILED), result, BATCH_CHILD_FAILED, message


async def _cas_parent(
    session: AsyncSession,
    parent: TaskExecution,
    status: str,
    result: dict[str, Any],
    error_code: str | None,
    error_message: str | None,
    moment: datetime,
) -> int:
    written = await write_terminal(
        session,
        parent,
        TerminalChange(
            status=TerminalStatus(status),
            result=cast(dict[str, JsonValue], result),
            error_code=error_code,
            error_message=error_message,
        ),
        moment,
        conditions=(TaskExecution.cancel_requested.is_(False),),
        # 聚合不是独立事件类型（§3.5.10 的 EXECUTION 事件就是状态本身）；聚合明细进 payload。
        event_payload=cast(dict[str, JsonValue], result),
    )
    if written:
        # 外层 BATCH 继续向上聚合；settle_child 对已终态/非 BATCH 短路。
        await settle_child(session, parent, moment)
    return int(written)


__all__ = [
    "BATCH_CHILD_FAILED",
    "FaninOutcome",
    "settle_child",
]
