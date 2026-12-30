"""PG claim：Schedule 策略下的 FIFO/并发、三类外部等待与两段式领取。

**两套集合必须分开**（design §3.5.3）：

- **阻断集**（Fire 创建 / `SKIP_IF_RUNNING`，`scheduler.fire.BLOCKING_ROOT_STATUSES`）包含 QUEUED；
- **占槽集**（claim 的 `QUEUE`/`ALLOW_PARALLEL`，本模块 `SLOT_STATUSES`）**不含 QUEUED** —— 含进去
  就等于让候选自己挡自己，或者让排在它前面的 QUEUED 让它永远领不到。

**领取分两步**：先无锁预筛（占槽计数 + 等待类型分发）挑一个候选，避免被挡住的队头每次都被选中
空转、挤掉别的 Schedule；再按固定锁序（Schedule → Execution，design §3.3.12）在 Schedule 行锁内
**复检**占槽数。预筛只减少空转，正确性在锁内复检——两个 Worker 可以同时通过预筛。

被挡住的候选**保持 QUEUED 且不写 `not_before`**：排队不是"未到期"，伪造退避会让 FIFO 与
重试退避混成一份。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from muad_common import SharedSettings
from muad_contracts import ConcurrencyPolicy, TaskStatus, WaitKind
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ..application.agentic.suspension import TERMINAL_OPERATION_VALUES
from ..application.human_interactions import pending_interaction_id
from ..application.task_events import TaskEventType, transition_with_event
from ..infrastructure.models.task import TaskExecution, TaskSchedule, TaskScheduleRevision
from ..metrics import TASK_CLAIM_METRIC, TASK_QUEUE_DEPTH_METRIC, increment, record_gauge

#: 占槽集：`QUEUE`/`ALLOW_PARALLEL` 的 claim 只看这三种状态；QUEUED 不在其中。
SLOT_STATUSES = (
    str(TaskStatus.RUNNING),
    str(TaskStatus.WAITING_EXTERNAL),
    str(TaskStatus.WAITING_HUMAN),
)
#: 定时唤醒即可领取的状态只有 QUEUED（首次/重试/Human 回答后的续接）。
#: `WAITING_HUMAN` **不在其中**：等待人工时没有任何定时唤醒源，回答事务把执行改回 QUEUED
#: 才是唯一续接入点；否则问题到期那一刻会被 claim 起跑（等于凭空回答）。
TIMER_STATUSES = (str(TaskStatus.QUEUED),)
#: `wait_payload_json.operations[]` 里每个 operation 的终态；**全部**终态才续接（design §3.5.6）。
#: 单独的迟到记录只留证，带有确切取消事实的迟到记录由合并逻辑转成 CANCELLED。
WAIT_OPERATION_TERMINAL = tuple(sorted(TERMINAL_OPERATION_VALUES))
#: 匹配"仍有 operation 没到终态"的 jsonpath，由 `WAIT_OPERATION_TERMINAL` 生成（单一来源）。
_NON_TERMINAL_OPERATION_PATH = (
    "$.operations[*] ? ("
    + " && ".join(f'@.status != "{status}"' for status in WAIT_OPERATION_TERMINAL)
    + ")"
)
RESUME_REASON_HUMAN = "HUMAN"
RESUME_REASON_EXTERNAL = "EXTERNAL"
WAITING = str(TaskStatus.WAITING_EXTERNAL)
MAX_CLAIM_CANDIDATES = 8
Moment = datetime | sa.ColumnElement[datetime]


class JsonPath(sa.types.UserDefinedType[str]):
    """`jsonpath` 字面量参数：`jsonb_path_exists` 的第二个实参必须是 jsonpath 类型。"""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "jsonpath"


def _jsonpath(path: str) -> Any:
    return sa.cast(sa.literal(path), JsonPath())


def _wait_dispatch(moment: Moment) -> sa.ColumnElement[bool]:
    """`WAITING_EXTERNAL` 按 `wait_kind` 分发：三种等待的唤醒源不同，claim 口径也不同。

    - `EXTERNAL_POLL`：到 `not_before` 后带 `wait_payload_json.external_ref` 重入，由 Skill 自己轮询；
    - `ASYNC_OPERATION`：等结果 inbox 把 `operations[]` 的**每一条**水位推到终态（`not_before`
      不是唤醒源，定时器不得在结果没齐时把执行叫醒）。推进水位的是持久补扫
      （`AsyncResultSweeper`），claim 只按落库水位判定——因此丢 hint、Redis 不可用都不影响正确性；
    - `BATCH_FANIN`：没有定时唤醒源——Parent 由 Child 终态在 fan-in 事务里直接聚合终态，claim 永不领取。
    """
    operations = TaskExecution.wait_payload_json.op("->")("operations")
    return sa.or_(
        sa.and_(
            TaskExecution.wait_kind == WaitKind.EXTERNAL_POLL.value,
            TaskExecution.not_before <= moment,
        ),
        sa.and_(
            TaskExecution.wait_kind == WaitKind.ASYNC_OPERATION.value,
            sa.func.jsonb_typeof(operations) == "array",
            sa.func.jsonb_array_length(operations) > 0,
            sa.func.coalesce(
                sa.func.jsonb_path_exists(
                    TaskExecution.wait_payload_json, _jsonpath(_NON_TERMINAL_OPERATION_PATH)
                ),
                sa.false(),
            ).is_(sa.false()),
        ),
    )


def _claimable_conditions(moment: Moment) -> tuple[sa.ColumnElement[bool], ...]:
    """可 claim 条件：`task_queue_depth` 与 claim 本身共用同一口径。

    `deadline_at > moment` 是 2026-10-06 评审 #8 补上的一格：此前 claim 完全不看
    deadline，已过期的任务照样能被领走、跑完、写成 COMPLETED——超时的业务副作用真的
    发生了。过期行不在这里收尾（那是 Scheduler sweep 的职责，口径
    `FAILED(TASK_DEADLINE_EXCEEDED)`），这里只保证**不再执行**它。
    """
    timer_ready = sa.and_(
        TaskExecution.status.in_(TIMER_STATUSES),
        TaskExecution.not_before <= moment,
    )
    wait_ready = sa.and_(
        TaskExecution.status == WAITING,
        _wait_dispatch(moment),
    )
    return (
        sa.or_(timer_ready, wait_ready),
        TaskExecution.deadline_at > moment,
        TaskExecution.cancel_requested.is_(False),
        TaskExecution.is_deleted.is_(False),
    )


_OCCUPANT = aliased(TaskExecution)


def _occupants(execution: type[TaskExecution]) -> sa.sql.selectable.ScalarSelect[int]:
    """同 Schedule 的占槽执行数：正是 `SLOT_STATUSES`，排除候选自身与全部 Child。

    `parent_id IS NULL` 排除 Child（Child 的并发由 fan-out 的停放名额管，不占 Schedule 槽）；
    `id <> 候选` 同时排除"自己的 `WAITING_EXTERNAL` 续接"——候选行本身就是那条等待。
    """
    return (
        sa.select(sa.func.count())
        .select_from(_OCCUPANT)
        .where(
            _OCCUPANT.tenant_id == execution.tenant_id,
            _OCCUPANT.schedule_id == execution.schedule_id,
            _OCCUPANT.parent_id.is_(None),
            _OCCUPANT.id != execution.id,
            _OCCUPANT.status.in_(SLOT_STATUSES),
            _OCCUPANT.is_deleted.is_(False),
        )
        .correlate(execution)
        .scalar_subquery()
    )


def _slot_limit(execution: type[TaskExecution]) -> sa.ColumnElement[int]:
    """同 Schedule **当前 Revision** 的并发上限：`ALLOW_PARALLEL` 取 `max_concurrency`，其余为 1。

    上限只有一份来源（Revision `schedule_policy`），不写进 Execution；`ALLOW_PARALLEL` 必须真的
    按配置算出槽位，不能被一个笼统的 `NOT EXISTS` 降级成"永不并行"。
    """
    policy = TaskScheduleRevision.schedule_policy
    return sa.func.coalesce(
        sa.select(
            sa.case(
                (
                    policy.op("->>")("concurrency_policy") == ConcurrencyPolicy.ALLOW_PARALLEL.value,
                    sa.cast(policy.op("->>")("max_concurrency"), sa.Integer),
                ),
                else_=sa.literal(1),
            )
        )
        .select_from(TaskSchedule)
        .join(TaskScheduleRevision, TaskScheduleRevision.id == TaskSchedule.current_revision_id)
        .where(
            TaskSchedule.id == execution.schedule_id,
            TaskSchedule.tenant_id == execution.tenant_id,
            TaskScheduleRevision.tenant_id == TaskSchedule.tenant_id,
            TaskScheduleRevision.schedule_id == TaskSchedule.id,
            TaskSchedule.is_deleted.is_(False),
            TaskScheduleRevision.is_deleted.is_(False),
        )
        .correlate(execution)
        .scalar_subquery(),
        sa.literal(1),
    )


def _slot_available(execution: type[TaskExecution] = TaskExecution) -> sa.ColumnElement[bool]:
    """立即任务与 Batch Child 没有 Schedule 槽位；调度任务的占槽数必须低于策略上限。"""
    return sa.or_(execution.schedule_id.is_(None), _occupants(execution) < _slot_limit(execution))


# PG 每条语句求值，测试可以固定裁决时刻。
_CLAIM_TIME = sa.func.coalesce(
    sa.bindparam("claim_time", type_=sa.DateTime(timezone=True)), sa.func.statement_timestamp(),
)


def _ordered_queue() -> sa.Subquery:
    """先排轻量候选，PG 按序逐行验证槽位，首个可领即停。OFFSET 0 防止关联检查下推到排序前。"""
    scheduled = TaskExecution.scheduled_at.is_not(None).label("scheduled")
    priority = sa.case((scheduled, 0), else_=TaskExecution.priority).label("queue_priority")
    order = scheduled, priority, TaskExecution.scheduled_at, TaskExecution.create_time, TaskExecution.id
    return (
        select(TaskExecution.tenant_id, TaskExecution.schedule_id, *order)
        .where(*_claimable_conditions(_CLAIM_TIME))
        .order_by(*order)
        .offset(0)
        .subquery()
    )


_QUEUE = _ordered_queue()
_CANDIDATE = aliased(TaskExecution, _QUEUE)
_PREFILTER = (
    select(_CANDIDATE.id, _CANDIDATE.tenant_id, _CANDIDATE.schedule_id)
    .where(_slot_available(_CANDIDATE))
    .order_by(_QUEUE.c.scheduled, _QUEUE.c.queue_priority, _CANDIDATE.scheduled_at,
              _CANDIDATE.create_time, _CANDIDATE.id)
    .limit(1)
)
_NEXT_QUEUED = (
    select(TaskExecution.not_before)
    .where(
        TaskExecution.status.in_(TIMER_STATUSES),
        TaskExecution.not_before > _CLAIM_TIME,
        TaskExecution.deadline_at > TaskExecution.not_before,
        TaskExecution.is_deleted.is_(False),
        TaskExecution.cancel_requested.is_(False),
    )
    .order_by(TaskExecution.not_before)
    .limit(1)
    .scalar_subquery()
)


def _with_idle_delay(query: sa.Select[tuple[uuid.UUID, str, uuid.UUID | None]]) -> sa.Select[
    tuple[uuid.UUID, str, uuid.UUID | None, float]
]:
    """空轮才通过已有状态、not_before 索引取最近重试或预排时间。"""
    head = query.subquery()
    delay = sa.case((head.c.id.is_(None), sa.extract("epoch", _NEXT_QUEUED - _CLAIM_TIME)))
    return select(head.c.id, head.c.tenant_id, head.c.schedule_id, sa.cast(delay, sa.Float)).select_from(
        select(1).subquery().outerjoin(head, sa.true())
    )


_FIRST_CLAIM = _with_idle_delay(_PREFILTER)
_LOCK_EXECUTION = (
    select(TaskExecution)
    .where(
        TaskExecution.id == sa.bindparam("execution_id"),
        TaskExecution.tenant_id == sa.bindparam("tenant_id"),
        TaskExecution.schedule_id.is_not_distinct_from(sa.bindparam("schedule_id", type_=sa.Uuid())),
        *_claimable_conditions(_CLAIM_TIME),
    ).with_for_update(skip_locked=True)
)
_RECHECK_SCHEDULE = (
    select(_CLAIM_TIME).select_from(TaskExecution)
    .where(
        TaskExecution.id == sa.bindparam("execution_id"),
        TaskExecution.tenant_id == sa.bindparam("tenant_id"),
        _slot_available(),
    )
)
_RECHECK_IMMEDIATE = select(_CLAIM_TIME)


async def _claimable_depth(session: AsyncSession, moment: Moment) -> int:
    depth = await session.scalar(
        select(sa.func.count())
        .select_from(TaskExecution)
        .where(*_claimable_conditions(moment), _slot_available())
    )
    return int(depth or 0)


@dataclass(frozen=True, slots=True)
class ClaimCandidate:
    """预筛选出的候选：只带锁内复核需要的身份，不持有 Row 对象。"""

    id: uuid.UUID
    tenant_id: str
    schedule_id: uuid.UUID | None


class TaskClaimer:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: SharedSettings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or SharedSettings()
        self._next_check: float | None = None

    def idle_delay(self) -> float:
        """仅影响本领取循环的有界等待，不作为领取资格。"""
        fallback = self._settings.worker_poll_interval_sec
        if self._next_check is None:
            return fallback
        return min(fallback, max(0.0, self._next_check - time.monotonic()))

    async def claim_one(self, instance_id: str, *, now: datetime | None = None) -> TaskExecution | None:
        """抢空就结束事务，轮内跳过同一计划，立即任务只跳过被锁行。"""
        self._next_check = None
        skipped: list[ClaimCandidate] = []
        for _ in range(MAX_CLAIM_CANDIDATES):
            async with self._session_factory() as session, session.begin():
                candidate = await self._prefilter(session, now, skipped)
                if candidate is None:
                    return None
                task = await self._claim_candidate(session, candidate, now, instance_id)
            if task is not None:
                increment(TASK_CLAIM_METRIC)
                return task
            skipped.append(candidate)
        return None

    async def sample_queue_depth(self, *, now: datetime | None = None) -> int:
        """周期采样可领取深度；单语句合并 PG 时钟，与领取事务独立，失败不伪造零值。"""
        moment = now if now is not None else sa.func.statement_timestamp()
        async with self._session_factory() as session:
            depth = await _claimable_depth(session, moment)
        record_gauge(TASK_QUEUE_DEPTH_METRIC, float(depth))
        return depth

    async def _prefilter(
        self, session: AsyncSession, now: datetime | None, skipped: list[ClaimCandidate],
    ) -> ClaimCandidate | None:
        """只取锁序所需的候选身份，随预筛语句取时。"""
        query = _PREFILTER
        schedules = [item.schedule_id for item in skipped if item.schedule_id is not None]
        immediate = [item.id for item in skipped if item.schedule_id is None]
        if schedules:
            query = query.where(sa.or_(
                _CANDIDATE.schedule_id.is_(None), _CANDIDATE.schedule_id.not_in(schedules),
            ))
        if immediate:
            query = query.where(_CANDIDATE.id.not_in(immediate))
        stmt = _with_idle_delay(query) if skipped else _FIRST_CLAIM
        start = time.monotonic()
        task_id, tenant_id, schedule_id, delay = (await session.execute(stmt, {"claim_time": now})).one()
        if task_id is not None:
            return ClaimCandidate(task_id, tenant_id, schedule_id)
        if delay is not None:
            self._next_check = start + delay
        return None

    async def _claim_candidate(
        self, session: AsyncSession, candidate: ClaimCandidate, now: datetime | None, instance_id: str,
    ) -> TaskExecution | None:
        """按 Schedule → Execution 跳锁，全部锁定后的新语句才可判定资格和起租。"""
        if candidate.schedule_id is not None:
            schedule = await session.scalar(
                select(TaskSchedule.id).where(
                    TaskSchedule.id == candidate.schedule_id,
                    TaskSchedule.tenant_id == candidate.tenant_id,
                    TaskSchedule.is_deleted.is_(False),
                ).with_for_update(skip_locked=True)
            )
            if schedule is None:
                return None
        params = {
            "execution_id": candidate.id, "tenant_id": candidate.tenant_id,
            "schedule_id": candidate.schedule_id, "claim_time": now,
        }
        task: TaskExecution | None = await session.scalar(_LOCK_EXECUTION, params)
        if task is None:
            return None
        # 锁内状态和等待水位不再变化。只有时间与并发名额要由新语句裁决。
        check = _RECHECK_IMMEDIATE if candidate.schedule_id is None else _RECHECK_SCHEDULE
        claimed_at: datetime | None = await session.scalar(check, params)
        if claimed_at is None or task.deadline_at <= claimed_at or task.cancel_requested:
            return None
        values, reason = self._transition(task, claimed_at, instance_id)
        event = await transition_with_event(
            session, task, values=values, conditions=(TaskExecution.status == task.status,),
            event_type=TaskEventType.CLAIMED, moment=claimed_at,
            payload=lambda: {
                "lease_owner": instance_id, "lease_epoch": task.lease_epoch, "attempt": task.attempt,
                "resume_count": task.resume_count,
                "lease_until": task.lease_until.isoformat() if task.lease_until else None,
                "resume_reason": reason,
            },
        )
        return task if event is not None else None

    def _transition(
        self, task: TaskExecution, moment: datetime, instance_id: str,
    ) -> tuple[dict[str, object], str | None]:
        """续接不消耗业务重试。人工回答已计续接次数，其标记只消费一次。"""
        reason = RESUME_REASON_EXTERNAL if task.status == WAITING else None
        values: dict[str, object] = {
            "status": str(TaskStatus.RUNNING), "lease_epoch": task.lease_epoch + 1,
            "lease_owner": instance_id,
            "lease_until": moment + timedelta(seconds=self._settings.task_lease_sec),
            "heartbeat_at": moment, "wait_kind": None, "update_time": moment,
        }
        if task.status == str(TaskStatus.QUEUED) and pending_interaction_id(
            task.wait_payload_json
        ) is not None:
            reason = RESUME_REASON_HUMAN
            values["wait_payload_json"] = None
        if reason is None:
            values["attempt"] = task.attempt + 1
        else:
            if reason == RESUME_REASON_EXTERNAL:
                values["resume_count"] = task.resume_count + 1
            values["last_resume_reason"] = reason
        if task.started_at is None:
            values["started_at"] = moment
        return values, reason
