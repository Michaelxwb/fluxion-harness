"""多态审计事件：`(entity_type, entity_id)` 定位主体，`seq` 每实体递增（设计 §3.3.9/§3.5.10）。

事件是审计，实体行才是状态权威：写入方负责在与业务变更同一事务内追加，失败一起回滚。
`occurred_at` 是业务发生时间，与入库时间 `create_time` 分开。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from typing import Any
from uuid import UUID

from muad_logging import get_logger
from muad_logging.redaction import redact_value
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..infrastructure.models.task import (
    ScheduleFire,
    TaskDelivery,
    TaskEvent,
    TaskExecution,
    TaskHumanInteraction,
    TaskSchedule,
)

logger = get_logger(__name__)


class EntityType(StrEnum):
    SCHEDULE = "SCHEDULE"
    FIRE = "FIRE"
    EXECUTION = "EXECUTION"
    HUMAN = "HUMAN"
    DELIVERY = "DELIVERY"
    ARTIFACT = "ARTIFACT"
    ASYNC = "ASYNC"


class TaskEventType(StrEnum):
    """§3.5.10 的事件名全集；同一名字可挂在多个实体上（如 CREATED/CANCELLED）。"""

    CREATED = "CREATED"
    UPDATED = "UPDATED"
    PAUSED = "PAUSED"
    RESUMED = "RESUMED"
    CANCELLED = "CANCELLED"
    NEEDS_ATTENTION = "NEEDS_ATTENTION"
    ENDED = "ENDED"
    DST_GAP_SKIPPED = "DST_GAP_SKIPPED"
    DST_FOLD_SECOND_SKIPPED = "DST_FOLD_SECOND_SKIPPED"
    EXECUTION_CREATED = "EXECUTION_CREATED"
    SKIPPED = "SKIPPED"
    FAILED_ADMISSION = "FAILED_ADMISSION"
    QUEUED = "QUEUED"
    CLAIMED = "CLAIMED"
    WAITING_EXTERNAL = "WAITING_EXTERNAL"
    WAITING_HUMAN = "WAITING_HUMAN"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    RECLAIMED = "RECLAIMED"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
    REQUESTED = "REQUESTED"
    RESOLVED = "RESOLVED"
    TIMED_OUT = "TIMED_OUT"
    ENQUEUED = "ENQUEUED"
    SENT = "SENT"
    REGISTERED = "REGISTERED"
    DOWNLOADED = "DOWNLOADED"
    SUBMITTED = "SUBMITTED"
    RESULT_RECEIVED = "RESULT_RECEIVED"
    #: Agentic 执行回合的事实（TASK-019）：模型回合、assistant 正文、工具调用。
    #: 它们是**审计**，不是状态权威——Execution 的当前状态仍只由实体行表达。
    MODEL_CALL = "MODEL_CALL"
    ASSISTANT_TURN = "ASSISTANT_TURN"
    TOOL_CALL = "TOOL_CALL"
    #: 一次上下文压缩的结论（哪些层触发、省了多少字节）；降级同样记这一条。
    CONTEXT_COMPACTED = "CONTEXT_COMPACTED"


ENTITY_EVENT_TYPES: dict[EntityType, frozenset[TaskEventType]] = {
    EntityType.SCHEDULE: frozenset(
        {
            TaskEventType.CREATED,
            TaskEventType.UPDATED,
            TaskEventType.PAUSED,
            TaskEventType.RESUMED,
            TaskEventType.CANCELLED,
            TaskEventType.NEEDS_ATTENTION,
            TaskEventType.ENDED,
            TaskEventType.DST_GAP_SKIPPED,
            TaskEventType.DST_FOLD_SECOND_SKIPPED,
        }
    ),
    EntityType.FIRE: frozenset(
        {
            TaskEventType.CREATED,
            TaskEventType.EXECUTION_CREATED,
            TaskEventType.SKIPPED,
            TaskEventType.FAILED_ADMISSION,
            TaskEventType.CANCELLED,
        }
    ),
    EntityType.EXECUTION: frozenset(
        {
            TaskEventType.QUEUED,
            TaskEventType.CLAIMED,
            TaskEventType.WAITING_EXTERNAL,
            TaskEventType.WAITING_HUMAN,
            TaskEventType.RESUMED,
            TaskEventType.COMPLETED,
            TaskEventType.FAILED,
            TaskEventType.CANCELLED,
            TaskEventType.RECLAIMED,
            TaskEventType.DEADLINE_EXCEEDED,
            TaskEventType.MODEL_CALL,
            TaskEventType.ASSISTANT_TURN,
            TaskEventType.TOOL_CALL,
            TaskEventType.CONTEXT_COMPACTED,
        }
    ),
    EntityType.HUMAN: frozenset(
        {
            TaskEventType.REQUESTED,
            TaskEventType.RESOLVED,
            TaskEventType.TIMED_OUT,
            TaskEventType.CANCELLED,
        }
    ),
    EntityType.DELIVERY: frozenset(
        {
            TaskEventType.ENQUEUED,
            TaskEventType.SENT,
            TaskEventType.FAILED,
            TaskEventType.CANCELLED,
        }
    ),
    EntityType.ARTIFACT: frozenset({TaskEventType.REGISTERED, TaskEventType.DOWNLOADED}),
    EntityType.ASYNC: frozenset(
        {
            TaskEventType.SUBMITTED,
            TaskEventType.RESULT_RECEIVED,
            TaskEventType.CANCELLED,
            TaskEventType.FAILED,
        }
    ),
}

#: 只有 task schema 内的实体有物理行可 `FOR UPDATE`；ARTIFACT/ASYNC 在别的 schema，
#: 退化为实体级 advisory lock（§3.5.10 的两种 seq 分配方式）。
_ENTITY_ROWS: dict[EntityType, Any] = {
    EntityType.SCHEDULE: TaskSchedule,
    EntityType.FIRE: ScheduleFire,
    EntityType.EXECUTION: TaskExecution,
    EntityType.HUMAN: TaskHumanInteraction,
    EntityType.DELIVERY: TaskDelivery,
}

#: (tenant_id, entity_type, entity_id)：唯一键与序号下界都以租户为界。
EntityKey = tuple[str, EntityType, UUID]


@dataclass(frozen=True)
class TaskEventSeed:
    tenant_id: str
    entity_type: EntityType
    entity_id: UUID
    event_type: TaskEventType
    payload: dict[str, Any] = field(default_factory=dict)
    trace_id: str | None = None
    occurred_at: datetime | None = None


async def _lock_entities(
    session: AsyncSession, keys: Sequence[EntityKey]
) -> dict[EntityKey, str]:
    """串行化同一实体的序号分配。

    `max(seq)` 必须在锁内读取：否则两个并发事务读到同一个下界并写入相同 seq，
    唯一约束 `(tenant_id, entity_type, entity_id, seq)` 会让其中之一在提交时失败。
    行锁按 (entity_type, entity_id) 排序获取，避免多实体批次互相死锁；没有物理行的
    实体退化为 `pg_advisory_xact_lock`（事务级，与行锁一起在提交时释放）。锁一律带
    租户谓词：别的租户的同 id 行不参与本租户的序号分配。
    """
    traces: dict[EntityKey, str] = {}
    for entity_type, model in _ENTITY_ROWS.items():
        owned = sorted(
            {(tenant_id, entity_id) for tenant_id, kind, entity_id in keys if kind is entity_type},
            key=lambda item: (item[0], str(item[1])),
        )
        for tenant_id, entity_id in owned:
            column = TaskExecution.trace_id if entity_type is EntityType.EXECUTION else model.id
            locked = await session.scalar(
                select(column)
                .where(
                    model.id == entity_id,
                    model.tenant_id == tenant_id,
                    model.is_deleted.is_(False),
                )
                # Schedule writers already hold NO KEY UPDATE. Avoid upgrading against
                # concurrent foreign-key readers while serializing event sequences.
                .with_for_update(key_share=entity_type is EntityType.SCHEDULE)
            )
            if entity_type is EntityType.EXECUTION and isinstance(locked, str) and locked:
                traces[(tenant_id, entity_type, entity_id)] = locked
    for tenant_id, entity_type, entity_id in sorted(
        set(keys), key=lambda key: (key[1].value, key[0], str(key[2]))
    ):
        if entity_type in _ENTITY_ROWS:
            continue
        await session.execute(
            select(func.pg_advisory_xact_lock(_advisory_key(tenant_id, entity_type, entity_id)))
        )
    return traces


def _advisory_key(tenant_id: str, entity_type: EntityType, entity_id: UUID) -> int:
    identity = f"task_event:{tenant_id}:{entity_type.value}:{entity_id}"
    return int.from_bytes(sha256(identity.encode()).digest()[:8], "big", signed=True)


async def _seq_floor(session: AsyncSession, keys: Sequence[EntityKey]) -> dict[EntityKey, int]:
    if not keys:
        return {}
    rows = await session.execute(
        select(
            TaskEvent.tenant_id,
            TaskEvent.entity_type,
            TaskEvent.entity_id,
            func.max(TaskEvent.seq),
        )
        .where(
            TaskEvent.tenant_id.in_([tenant_id for tenant_id, _, _ in keys]),
            TaskEvent.entity_type.in_([kind.value for _, kind, _ in keys]),
            TaskEvent.entity_id.in_([entity_id for _, _, entity_id in keys]),
        )
        .group_by(TaskEvent.tenant_id, TaskEvent.entity_type, TaskEvent.entity_id)
    )
    wanted = set(keys)
    return {
        (tenant_id, EntityType(entity_type), entity_id): int(max_seq)
        for tenant_id, entity_type, entity_id, max_seq in rows.all()
        if (tenant_id, EntityType(entity_type), entity_id) in wanted
    }


def _check_event_type(seed: TaskEventSeed) -> None:
    allowed = ENTITY_EVENT_TYPES[seed.entity_type]
    if seed.event_type not in allowed:
        raise ValueError(
            f"event {seed.event_type} is not a {seed.entity_type} event"
        )


async def append_events(
    session: AsyncSession,
    seeds: Sequence[TaskEventSeed],
    *,
    new_entities: Sequence[EntityKey] = (),
) -> list[TaskEvent]:
    if not seeds:
        return []
    for seed in seeds:
        _check_event_type(seed)
    keys = {(seed.tenant_id, seed.entity_type, seed.entity_id) for seed in seeds}
    new_keys = set(new_entities)
    for key in new_keys:
        if key[1] not in _ENTITY_ROWS:
            raise ValueError(f"entity type {key[1]} cannot be declared newly created")
        if key not in keys:
            raise ValueError("newly created entity has no event seed")
    existing_keys = tuple(keys - new_keys)
    traces = await _lock_entities(session, existing_keys) if existing_keys else {}
    floor = await _seq_floor(session, existing_keys) if existing_keys else {}
    counters: dict[EntityKey, int] = {}
    rows: list[dict[str, Any]] = []
    for seed in seeds:
        key = (seed.tenant_id, seed.entity_type, seed.entity_id)
        seq = counters.get(key, floor.get(key, 0)) + 1
        counters[key] = seq
        rows.append(
            {
                "id": uuid.uuid4(),
                "tenant_id": seed.tenant_id,
                "entity_type": seed.entity_type.value,
                "entity_id": seed.entity_id,
                "seq": seq,
                "event_type": str(seed.event_type),
                "payload_json": redact_value(seed.payload),
                "occurred_at": seed.occurred_at or datetime.now(UTC),
                "trace_id": traces.get(key, seed.trace_id),
            }
        )
    await session.execute(pg_insert(TaskEvent).values(rows))
    return [TaskEvent(**row) for row in rows]


async def append_event(
    session: AsyncSession,
    *,
    tenant_id: str,
    entity_type: EntityType,
    entity_id: UUID,
    event_type: TaskEventType,
    payload: dict[str, Any] | None = None,
    trace_id: str | None = None,
    occurred_at: datetime | None = None,
) -> TaskEvent:
    events = await append_events(
        session,
        [
            TaskEventSeed(
                tenant_id=tenant_id,
                entity_type=entity_type,
                entity_id=entity_id,
                event_type=event_type,
                payload=payload or {},
                trace_id=trace_id,
                occurred_at=occurred_at,
            )
        ],
    )
    return events[0]


class TaskEventLeaseLost(RuntimeError):
    """事件组提交时源 Execution 行不存在、非 RUNNING、租约失效或身份不符。"""


@dataclass(slots=True)
class _TaskEventGroup:
    tenant_id: str
    execution_id: UUID
    seeds: tuple[TaskEventSeed, ...]
    identity: Any | None
    future: asyncio.Future[tuple[int, ...]]
    seqs: tuple[int, ...] | None = None


WakeCallback = Callable[[str, UUID], Awaitable[None]]
SessionFactoryLike = (
    async_sessionmaker[AsyncSession] | Callable[[], async_sessionmaker[AsyncSession]]
)


def _normalize_session_factory(
    factory: SessionFactoryLike,
) -> Callable[[], async_sessionmaker[AsyncSession]]:
    if isinstance(factory, async_sessionmaker):
        return lambda: factory
    return factory


class TaskEventBatcher:
    """同 Execution 事件组批：单事务锁源/校验/连续 seq/批插；只合并已就绪并发请求。"""

    def __init__(
        self,
        session_factory: SessionFactoryLike,
        *,
        max_batch: int = 64,
        wake: WakeCallback | None = None,
    ) -> None:
        if max_batch < 1:
            raise ValueError("max_batch must be positive")
        self._session_factory = _normalize_session_factory(session_factory)
        self._max_batch = max_batch
        self._wake = wake
        self._pending: list[_TaskEventGroup] = []
        self._active: list[_TaskEventGroup] = []
        self._flushing = False
        self._closed = False
        self._closed_event = asyncio.Event()

    def _sessions(self) -> async_sessionmaker[AsyncSession]:
        return self._session_factory()

    @staticmethod
    def _validate_group(
        tenant_id: str, execution_id: UUID, seeds: tuple[TaskEventSeed, ...]
    ) -> None:
        if not seeds:
            return
        for seed in seeds:
            if (
                seed.tenant_id != tenant_id
                or seed.entity_type is not EntityType.EXECUTION
                or seed.entity_id != execution_id
            ):
                raise ValueError("TaskEventBatcher requires EXECUTION seeds for one execution")
            _check_event_type(seed)

    async def submit_group(
        self,
        tenant_id: str,
        execution_id: UUID,
        events: Sequence[TaskEventSeed],
        *,
        identity: Any | None = None,
    ) -> tuple[int, ...]:
        if self._closed:
            raise RuntimeError("task event batcher is closed")
        seeds = tuple(events)
        if not seeds:
            return ()
        self._validate_group(tenant_id, execution_id, seeds)
        future: asyncio.Future[tuple[int, ...]] = asyncio.get_running_loop().create_future()
        self._pending.append(
            _TaskEventGroup(tenant_id, execution_id, seeds, identity, future)
        )
        # 只给已就绪并发请求一个让出点；没有其它就绪组时立即 flush，不等待窗口。
        await asyncio.sleep(0)
        if not self._flushing:
            self._flushing = True
            try:
                while self._pending:
                    groups, self._pending = self._take_batch()
                    self._active.extend(groups)
                    try:
                        await self._flush_batch(groups)
                    finally:
                        for group in groups:
                            if group in self._active:
                                self._active.remove(group)
            finally:
                self._flushing = False
        return await future

    def _take_batch(self) -> tuple[list[_TaskEventGroup], list[_TaskEventGroup]]:
        head = self._pending[0]
        selected = [head]
        total = len(head.seeds)
        index = 1
        while index < len(self._pending) and total < self._max_batch:
            selected.append(self._pending[index])
            total += len(self._pending[index].seeds)
            index += 1
        return selected, self._pending[index:]

    async def _flush_batch(self, groups: Sequence[_TaskEventGroup]) -> None:
        if self._closed:
            self._fail_groups(groups, RuntimeError("task event batcher closed"))
            return
        inner = asyncio.create_task(self._flush_committed(groups))
        closed = asyncio.create_task(self._closed_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {inner, closed}, return_when=asyncio.FIRST_COMPLETED
            )
            if inner in done:
                if not closed.done():
                    closed.cancel()
                with suppress(asyncio.CancelledError):
                    await closed
                exc = inner.exception()
                if exc is not None:
                    self._fail_groups(groups, exc)
                    logger.warning(
                        "task_event_batch_flush_failed",
                        extra={"batch_size": len(groups), "error_type": type(exc).__name__},
                    )
                return
            inner.cancel()
            with suppress(BaseException):
                await inner
            self._fail_groups(groups, RuntimeError("task event batcher closed"))
        except asyncio.CancelledError:
            inner.cancel()
            closed.cancel()
            with suppress(BaseException):
                await inner
            with suppress(BaseException):
                await closed
            self._fail_groups(groups, RuntimeError("task event batcher closed"))
            raise
        finally:
            for task in (inner, closed):
                if not task.done():
                    task.cancel()

    @staticmethod
    def _fail_groups(
        groups: Sequence[_TaskEventGroup], error: BaseException
    ) -> None:
        for group in groups:
            if not group.future.done():
                group.future.set_exception(error)

    async def _flush_committed(self, groups: Sequence[_TaskEventGroup]) -> None:
        async with self._sessions()() as session:
            async with session.begin():
                rows = await self._lock_executions(session, groups)
                valid, events, errors = await self._prepare_groups(session, groups, rows)
                session.add_all(events)
                await session.flush()
        for group, error in errors:
            if not group.future.done():
                group.future.set_exception(error)
        for group in valid:
            if not group.future.done():
                if group.seqs is None:
                    group.future.set_exception(RuntimeError("task event group produced no seq"))
                else:
                    group.future.set_result(group.seqs)
        await self._wake_groups(valid)

    @staticmethod
    async def _lock_executions(
        session: AsyncSession, groups: Sequence[_TaskEventGroup]
    ) -> dict[tuple[str, UUID], Any]:
        keys = sorted({(g.tenant_id, g.execution_id) for g in groups}, key=lambda k: (k[0], str(k[1])))
        rows = (
            await session.execute(
                select(
                    TaskExecution.tenant_id,
                    TaskExecution.id,
                    TaskExecution.status,
                    TaskExecution.lease_owner,
                    TaskExecution.lease_epoch,
                    TaskExecution.lease_until,
                    TaskExecution.cancel_requested,
                    TaskExecution.trace_id,
                    func.statement_timestamp().label("moment"),
                )
                .where(
                    TaskExecution.tenant_id.in_([t for t, _ in keys]),
                    TaskExecution.id.in_([i for _, i in keys]),
                    TaskExecution.is_deleted.is_(False),
                )
                .order_by(TaskExecution.tenant_id, TaskExecution.id)
                .with_for_update()
            )
        ).all()
        return {
            (str(row.tenant_id), row.id if isinstance(row.id, UUID) else UUID(str(row.id))): row
            for row in rows
        }

    async def _prepare_groups(
        self,
        session: AsyncSession,
        groups: Sequence[_TaskEventGroup],
        rows: dict[tuple[str, UUID], Any],
    ) -> tuple[list[_TaskEventGroup], list[TaskEvent], list[tuple[_TaskEventGroup, BaseException]]]:
        errors: list[tuple[_TaskEventGroup, BaseException]] = []
        valid: list[_TaskEventGroup] = []
        for group in groups:
            row = rows.get((group.tenant_id, group.execution_id))
            error = self._source_error(group, row)
            if error is not None:
                errors.append((group, error))
            else:
                valid.append(group)
        keys = tuple(
            (g.tenant_id, EntityType.EXECUTION, g.execution_id) for g in valid
        )
        floor = await _seq_floor(session, tuple(dict.fromkeys(keys)))
        counters: dict[tuple[str, UUID], int] = {}
        events: list[TaskEvent] = []
        for group in valid:
            row = rows[(group.tenant_id, group.execution_id)]
            key = (group.tenant_id, group.execution_id)
            seq = counters.get(key, floor.get((group.tenant_id, EntityType.EXECUTION, group.execution_id), 0))
            seqs: list[int] = []
            for seed in group.seeds:
                seq += 1
                seqs.append(seq)
                events.append(
                    TaskEvent(
                        tenant_id=seed.tenant_id,
                        entity_type=seed.entity_type.value,
                        entity_id=seed.entity_id,
                        seq=seq,
                        event_type=str(seed.event_type),
                        payload_json=redact_value(seed.payload),
                        occurred_at=seed.occurred_at or datetime.now(UTC),
                        trace_id=row.trace_id or seed.trace_id,
                    )
                )
            counters[key] = seq
            group.seqs = tuple(seqs)
        return valid, events, errors

    @staticmethod
    def _source_error(group: _TaskEventGroup, row: Any) -> BaseException | None:
        if row is None:
            return TaskEventLeaseLost("execution row missing")
        if str(row.status) != "RUNNING":
            return TaskEventLeaseLost("execution is not RUNNING")
        if row.cancel_requested:
            return TaskEventLeaseLost("execution cancellation requested")
        moment = row.moment
        if (
            not row.lease_owner
            or row.lease_until is None
            or row.lease_until <= moment
        ):
            return TaskEventLeaseLost("execution lease missing or expired")
        identity = group.identity
        if identity is not None:
            owner = getattr(identity, "owner", None)
            epoch = getattr(identity, "epoch", None)
            if owner != row.lease_owner or (epoch is not None and int(epoch) != int(row.lease_epoch)):
                return TaskEventLeaseLost("execution identity mismatch")
        return None

    async def _wake_groups(self, groups: Sequence[_TaskEventGroup]) -> None:
        if self._wake is None:
            return
        seen: set[tuple[str, UUID]] = set()
        for group in groups:
            key = (group.tenant_id, group.execution_id)
            if key in seen:
                continue
            seen.add(key)
            try:
                await self._wake(*key)
            except Exception:  # noqa: BLE001 —— 唤醒只是加速，失败留痕不改变已提交事实
                logger.warning(
                    "task_event_batch_wake_failed",
                    extra={
                        "tenant_id": group.tenant_id,
                        "execution_id": str(group.execution_id),
                    },
                )

    async def aclose(self) -> None:
        self._closed = True
        self._closed_event.set()
        pending = [*self._pending, *self._active]
        self._pending.clear()
        for group in pending:
            if not group.future.done():
                group.future.set_exception(RuntimeError("task event batcher closed"))
