"""Conversation-first transactions for complete-round checkpoints and waiting claims.

**时钟口径（design §3.5 时间，B-235）**：租约/排队期限/绝对期限的判定一律取 PG 服务端时钟
（`database_now`，行锁之后取值）；进程墙钟只用于计时、退避与展示。函数上的 `now` 参数是
显式的测试注入点，生产调用一律不传 ⇒ 默认走 PG 时钟。
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4, uuid5

import sqlalchemy as sa
from muad_agent_core.agent.continuation import RunnerCheckpoint, WaitDecision
from muad_agent_core.agent.recovery import COMMAND_REVIEW_PENDING_CODE
from muad_agent_core.agent.runner import RunnerCancelled
from muad_contracts import CompletionMode, OperationKind, OperationStatus, RunStatus
from muad_logging.redaction import redact_text
from pydantic import JsonValue, TypeAdapter
from sqlalchemy import DateTime, func, literal, select, text, true, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from ...infrastructure.db import SessionFactory
from ...infrastructure.db_clock import database_now
from ...infrastructure.models.async_tools import RunContinuation, ToolOperation, ToolResultInbox
from ...infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunRecord,
    RunSubmission,
    RuntimeSnapshot,
)
from ...infrastructure.runtime_snapshot_store import RuntimeSnapshotStore, RuntimeSnapshotUnavailable
from ..execution_status import project_execution_status
from ..run_cancellation import finalize_cancelled_run
from ..run_events import EventAppend, EventWriter
from ..runtime_wakeup import arm_runtime_wakeup_on_commit
from ..tool_result_receipts import OP_TERMINAL, lock_run_source

CONSUMABLE_TYPES = ("TOOL_TASK_ACCEPTED", "BACKGROUND_RESULT", "TOOL_SUBMISSION_FAILED")
JSON_OBJECT = TypeAdapter(dict[str, JsonValue])


class ExecutionLeaseLost(RunnerCancelled):
    pass


class ExecutionStopReason(StrEnum):
    """本进程内的执行生命周期退出原因（不落库；租约状态仍以 PostgreSQL 为权威）。"""

    LEASE_LOST = "LEASE_LOST"
    HEARTBEAT_EXHAUSTED = "HEARTBEAT_EXHAUSTED"


class ExecutionLifecycle:
    """单次执行片段的内存生命周期：区分主动交还/终态提交与被动失权。

    不是持久状态机，也不替代 PG fence；仅用于同一进程内心跳与执行协程协调取消。
    """

    def __init__(self) -> None:
        self.terminal_intent = False
        self.terminal_stage = False
        self.terminal_committed = False
        self.active_yield = False
        self.stop_reason: ExecutionStopReason | None = None
        self._yield_pending = 0
        self._yield_resolved = asyncio.Event()
        self._yield_resolved.set()

    def claim_terminal_intent(self) -> bool:
        if self.terminal_intent:
            return False
        self.terminal_intent = True
        self.terminal_stage = True
        return True

    def mark_terminal_committed(self) -> None:
        self.terminal_stage = True
        self.terminal_committed = True

    def mark_active_yield(self) -> None:
        self.active_yield = True

    def begin_active_yield(self) -> None:
        self._yield_pending += 1
        self._yield_resolved.clear()

    def confirm_active_yield(self) -> None:
        self.active_yield = True
        self._finish_yield_attempt()

    def abort_active_yield(self) -> None:
        self._finish_yield_attempt()

    def _finish_yield_attempt(self) -> None:
        if self._yield_pending > 0:
            self._yield_pending -= 1
        if self._yield_pending == 0:
            self._yield_resolved.set()

    async def wait_for_yield_resolution(self) -> None:
        if self._yield_pending > 0:
            await self._yield_resolved.wait()

    @property
    def yield_in_progress(self) -> bool:
        return self._yield_pending > 0

    async def stop_heartbeat(self, heartbeat: asyncio.Task[None]) -> None:
        # 心跳主动停止执行后，续租任务已经由它负责回收，不能再打断清理。
        if self.stop_reason is None:
            heartbeat.cancel()
        try:
            await heartbeat
        except asyncio.CancelledError:
            if not heartbeat.cancelled():
                raise

    def request_stop(self, reason: ExecutionStopReason) -> None:
        if self.stop_reason is None:
            self.stop_reason = reason

    @property
    def protected_from_heartbeat_loss(self) -> bool:
        return self.active_yield or self.terminal_intent or self.terminal_stage


_CURRENT_EXECUTION_LIFECYCLE: ContextVar[ExecutionLifecycle | None] = ContextVar(
    "muad_execution_lifecycle", default=None
)


def bind_execution_lifecycle(lifecycle: ExecutionLifecycle) -> Token[ExecutionLifecycle | None]:
    return _CURRENT_EXECUTION_LIFECYCLE.set(lifecycle)


def reset_execution_lifecycle(token: Token[ExecutionLifecycle | None]) -> None:
    _CURRENT_EXECUTION_LIFECYCLE.reset(token)


def current_execution_lifecycle() -> ExecutionLifecycle | None:
    return _CURRENT_EXECUTION_LIFECYCLE.get()


class ActiveYieldScope:
    """事务内暂缓失权裁决：提交成功确认主动交还，失败/回滚撤销保护。"""

    def __init__(self) -> None:
        self._lifecycle = _CURRENT_EXECUTION_LIFECYCLE.get()
        self._begun = False

    def begin(self) -> None:
        if self._lifecycle is not None and not self._begun:
            self._lifecycle.begin_active_yield()
            self._begun = True

    def __enter__(self) -> "ActiveYieldScope":
        return self

    def __exit__(self, exc_type: object, _exc: object, _tb: object) -> None:
        if self._lifecycle is None or not self._begun:
            return
        if exc_type is None:
            self._lifecycle.confirm_active_yield()
        else:
            self._lifecycle.abort_active_yield()


@contextmanager
def active_yield_scope() -> Iterator[ActiveYieldScope]:
    scope = ActiveYieldScope()
    with scope:
        yield scope


@dataclass(frozen=True, slots=True)
class ExecutionIdentity:
    tenant_id: str
    run_id: UUID
    owner: str
    epoch: int

    @classmethod
    def of(cls, run: RunRecord) -> "ExecutionIdentity":
        if run.lease_owner is None:
            raise ExecutionLeaseLost("Run has no execution owner")
        return cls(run.tenant_id, run.id, run.lease_owner, run.execution_epoch)


def ensure_execution(run: RunRecord, identity: ExecutionIdentity, now: datetime) -> None:
    if (
        run.tenant_id != identity.tenant_id
        or run.id != identity.run_id
        or run.status != RunStatus.RUNNING
        or run.lease_owner != identity.owner
        or run.execution_epoch != identity.epoch
        or run.lease_until is None
        or run.lease_until <= now
        or (run.deadline_at is not None and run.deadline_at <= now)
    ):
        raise ExecutionLeaseLost("execution owner, epoch, lease or absolute deadline rejected")


async def lock_execution(
    session: AsyncSession, identity: ExecutionIdentity, now: datetime
) -> tuple[RunRecord, RunContinuation | None]:
    run, checkpoint = await _lock_source(session, identity)
    ensure_execution(run, identity, now)
    return run, checkpoint


async def _lock_source(
    session: AsyncSession, identity: ExecutionIdentity,
) -> tuple[RunRecord, RunContinuation | None]:
    run = (await session.execute(
        select(RunRecord.id, RunRecord.conversation_id, RunRecord.tenant_id).where(
            RunRecord.id == identity.run_id,
            RunRecord.tenant_id == identity.tenant_id,
            ((RunRecord.is_deleted) == sa.false()),
        )
    )).one_or_none()
    if run is None:
        raise ExecutionLeaseLost("execution source missing")
    return await lock_run_source(session, identity.tenant_id, run)


async def _write_checkpoint(
    session: AsyncSession,
    run: RunRecord,
    saved: RunContinuation | None,
    progress: RunnerCheckpoint,
    now: datetime,
) -> RunContinuation:
    await _ensure_complete_round(session, run, progress)
    if progress.consumed_event_seq > 0:
        await _complete_consumed(session, run, progress.consumed_event_seq, now)
    max_seq = (
        select(func.coalesce(func.max(CanonicalEvent.seq), 0))
        .where(
            CanonicalEvent.tenant_id == run.tenant_id,
            CanonicalEvent.run_id == run.id,
            ((CanonicalEvent.is_deleted) == sa.false()),
        )
        .scalar_subquery()
    )
    if saved is None:
        if run.snapshot_id is None:
            raise ValueError("checkpoint requires a frozen snapshot")
        try:
            await RuntimeSnapshotStore(session).lock_reference(run.snapshot_id, run.tenant_id)
        except RuntimeSnapshotUnavailable as exc:
            raise ValueError("checkpoint requires a frozen snapshot") from exc
        saved = RunContinuation(
            id=uuid4(),
            is_deleted=False,
            create_time=now,
            update_time=now,
            tenant_id=run.tenant_id,
            run_id=run.id,
            snapshot_id=run.snapshot_id,
            phase="BEFORE_MODEL",
            ready=False,
            context_upto_seq=max_seq,
            consumed_event_seq=0,
            turns=0,
            tool_calls=0,
            wait_generation=0,
            checkpoint_schema_version=1,
            runner_state_json={},
        )
        session.add(saved)
    if (
        progress.turns < saved.turns
        or progress.tool_calls < saved.tool_calls
        or progress.consumed_event_seq < saved.consumed_event_seq
    ):
        raise ValueError("checkpoint cannot reset persisted counters or consumption cursor")
    saved.context_upto_seq = max_seq
    saved.turns, saved.tool_calls = progress.turns, progress.tool_calls
    saved.input_tokens, saved.output_tokens = progress.input_tokens, progress.output_tokens
    saved.consumed_event_seq, saved.update_time = progress.consumed_event_seq, now
    saved.runner_state_json = JSON_OBJECT.validate_python(
        {"schema_version": 1, "phase": "BEFORE_MODEL", **progress.as_state()}
    )
    return saved


def _pending_review_events(
    declared: CanonicalEvent, missing: set[str], progress: RunnerCheckpoint,
) -> list[EventAppend]:
    """在首次检查点写待审占位。实际审计和完成流事件留给裁决后的真实执行。"""
    if declared.run_id is None:
        raise ValueError("pending review requires a run")
    events: list[EventAppend] = []
    for review in progress.pending_reviews:
        call_id = review.get("tool_call_id")
        if not isinstance(call_id, str) or call_id not in missing or review.get("dispatched"):
            continue
        frozen = review.get("frozen_args")
        args = frozen if isinstance(frozen, dict) else {}
        preview = redact_text(f"[待人工审批] 命令未执行，等待确认：{args.get('command', '')}")
        events.append(EventAppend(
            tenant_id=declared.tenant_id,
            conversation_id=declared.conversation_id,
            run_id=declared.run_id,
            submission_id=declared.submission_id,
            event_type="TOOL_CALL",
            source_event_id=uuid5(declared.id, call_id),
            payload={
                "tool_call_id": call_id,
                "tool_name": str(review.get("tool_name") or args.get("tool_name") or "execute"),
                "state": "COMPLETED",
                "status": "BLOCKED",
                "handler_entered": False,
                "content": preview,
                "preview": preview,
                "outcome": {
                    "business_status": "BLOCKED",
                    "failure_layer": "NONE",
                    "error_code": COMMAND_REVIEW_PENDING_CODE,
                    "retryable": False,
                },
            },
        ))
    return events


def _declared_call_ids(declared: CanonicalEvent) -> set[str]:
    raw = JSON_OBJECT.validate_python(declared.payload_json).get("tool_calls")
    if not isinstance(raw, list):
        raise ValueError("checkpoint requires a complete tool round")
    ids = {key for call in raw if isinstance(call, dict) and isinstance(key := call.get("id"), str)}
    if len(ids) != len(raw):
        raise ValueError("checkpoint requires a complete tool round")
    return ids


async def _ensure_complete_round(
    session: AsyncSession, run: RunRecord, progress: RunnerCheckpoint,
) -> None:
    """每条声明必须有结果、持久待审占位或本 Run 尚在执行的本地 JOIN。"""
    declared = await session.scalar(
        select(CanonicalEvent)
        .where(
            CanonicalEvent.tenant_id == run.tenant_id,
            CanonicalEvent.run_id == run.id,
            CanonicalEvent.event_type == "ASSISTANT_TURN",
            ((CanonicalEvent.is_deleted) == sa.false()),
        )
        .order_by(CanonicalEvent.seq.desc())
        .limit(1)
    )
    if declared is None:
        return
    ids = _declared_call_ids(declared)
    if not ids:
        return
    answered = await session.scalars(
        select(CanonicalEvent.payload_json["tool_call_id"].astext).where(
            CanonicalEvent.tenant_id == run.tenant_id,
            CanonicalEvent.run_id == run.id,
            CanonicalEvent.event_type == "TOOL_CALL",
            CanonicalEvent.seq > declared.seq,
            CanonicalEvent.is_deleted.is_(False),
        )
    )
    missing = ids.difference(answered)
    if missing and progress.pending_reviews:
        events = _pending_review_events(declared, missing, progress)
        await EventWriter(session).append_many(events)
        missing.difference_update(item.payload["tool_call_id"] for item in events)
    if missing:
        pending = set(
            await session.scalars(
                select(ToolOperation.source_tool_call_id).where(
                    ToolOperation.tenant_id == run.tenant_id,
                    ToolOperation.run_id == run.id,
                    ToolOperation.operation_kind == OperationKind.LOCAL_SKILL,
                    ToolOperation.completion_mode == CompletionMode.JOIN,
                    ToolOperation.status.not_in(OP_TERMINAL),
                    ToolOperation.source_tool_call_id.in_(missing),
                    ((ToolOperation.is_deleted) == sa.false()),
                )
            )
        )
        if pending != missing:
            raise ValueError("checkpoint requires a complete tool round")


async def _complete_consumed(session: AsyncSession, run: RunRecord, cursor: int, now: datetime) -> None:
    consumed = (
        select(ToolResultInbox.operation_id)
        .join(CanonicalEvent, CanonicalEvent.id == ToolResultInbox.canonical_event_id)
        .where(
            ToolResultInbox.tenant_id == run.tenant_id,
            ToolResultInbox.run_id == run.id,
            ((ToolResultInbox.materialized) == sa.true()),
            ((ToolResultInbox.late) == sa.false()),
            ((ToolResultInbox.is_deleted) == sa.false()),
            CanonicalEvent.tenant_id == run.tenant_id,
            ((CanonicalEvent.is_deleted) == sa.false()),
            CanonicalEvent.seq <= cursor,
        )
    )
    ops = list(
        await session.scalars(
            select(ToolOperation)
            .where(
                ToolOperation.id.in_(consumed),
                ToolOperation.tenant_id == run.tenant_id,
                ((ToolOperation.is_deleted) == sa.false()),
                ToolOperation.status == OperationStatus.MATERIALIZED,
            )
            .order_by(ToolOperation.id)
            .with_for_update()
        )
    )
    for op in ops:
        op.status, op.update_time = OperationStatus.COMPLETED, now
    if ops:
        await session.flush()


async def checkpoint_execution(
    factory: SessionFactory,
    identity: ExecutionIdentity,
    progress: RunnerCheckpoint,
    *,
    now: datetime | None = None,
) -> None:
    """持久检查点：期限/租约按 PG 时钟判定（`now` 仅测试注入）。"""
    async with factory() as session, session.begin():
        run, saved = await _lock_source(session, identity)
        instant = now if now is not None else await database_now(session)
        ensure_execution(run, identity, instant)
        await _write_checkpoint(session, run, saved, progress, instant)


async def has_ready(
    session: AsyncSession,
    run: RunRecord,
    cursor: int,
    *,
    context_upto_seq: int = 0,
) -> bool:
    ready = _ready_predicate(literal(cursor), literal(context_upto_seq))
    return await _check_ready(session, run, ready)


async def _check_ready(
    session: AsyncSession, run: RunRecord, predicate: ColumnElement[bool],
) -> bool:
    return bool(await session.scalar(
        select(predicate).select_from(RunRecord).where(
            RunRecord.tenant_id == run.tenant_id, RunRecord.id == run.id,
            RunRecord.is_deleted.is_(False),
        )
    ))


async def _pending_kinds(session: AsyncSession, run: RunRecord) -> set[OperationKind]:
    kinds = await session.scalars(
        select(ToolOperation.operation_kind)
        .where(
            ToolOperation.tenant_id == run.tenant_id, ToolOperation.run_id == run.id,
            ToolOperation.is_deleted.is_(False),
            ToolOperation.completion_mode == CompletionMode.JOIN,
            ToolOperation.status.not_in(OP_TERMINAL),
        )
        .order_by(ToolOperation.id)
        .with_for_update()
    )
    return set(kinds)


async def try_wait(
    factory: SessionFactory,
    identity: ExecutionIdentity,
    progress: RunnerCheckpoint,
    *,
    assistant_text: str = "",
    now: datetime | None = None,
    prefer_wait: bool = False,
) -> WaitDecision:
    """进入/恢复等待片段：期限/租约按 PG 时钟判定（`now` 仅测试注入）。"""
    with active_yield_scope() as yield_scope:
        async with factory() as session, session.begin():
            run, saved = await _lock_source(session, identity)
            instant = now if now is not None else await database_now(session)
            ensure_execution(run, identity, instant)
            if run.cancel_requested:
                await finalize_cancelled_run(session, run, instant, expected_status=run.status)
                return WaitDecision.FINISH
            saved = await _write_checkpoint(session, run, saved, progress, instant)
            # Finalize the checkpoint watermark before its first write.
            with session.no_autoflush:
                pending = await _pending_kinds(session, run)
                saved.ready = OperationKind.LOCAL_SKILL not in pending and await _check_ready(
                    session, run, _background_ready(literal(progress.consumed_event_seq)),
                )
                if saved.ready and not prefer_wait:
                    arm_runtime_wakeup_on_commit(session, "continuation")
                    return WaitDecision.CONTINUE
                if not pending:
                    return WaitDecision.FINISH
                yield_scope.begin()
                saved.wait_generation += 1
                run.status, run.lease_owner, run.lease_until = RunStatus.WAITING_TOOL, None, None
                run.update_time = instant
                events = _wait_events(run, saved.wait_generation, assistant_text)
                seqs = await EventWriter(session).append_many(events)
                saved.context_upto_seq = seqs[-2]
    return WaitDecision.WAIT


def _stage_event(run: RunRecord) -> EventAppend:
    return EventAppend.run_stage(
        run.tenant_id, run.conversation_id, run.id, project_execution_status(run),
    )


def _wait_events(run: RunRecord, generation: int, assistant_text: str) -> list[EventAppend]:
    events = []
    if assistant_text:
        events.append(EventAppend(
            run.tenant_id, run.conversation_id, run.id, "ASSISTANT_MESSAGE",
            {"text": assistant_text, "intermediate": True},
        ))
    events.append(EventAppend(
        run.tenant_id, run.conversation_id, run.id, "RUN_WAITING_TOOL",
        {"status": "WAITING_TOOL", "wait_generation": generation, "intermediate_text": assistant_text},
        stream_type="run.waiting_tool",
    ))
    events.append(_stage_event(run))
    return events


async def renew_execution(
    factory: SessionFactory, identity: ExecutionIdentity, *, lease_sec: float, now: datetime | None = None
) -> bool:
    """续租：先锁 Run 行，再以锁后的 PG 实际时间判定租约与绝对期限（`now` 仅测试注入）。

    单条 SQL（锁定 CTE + 外层 UPDATE）完成，避免等待行锁期间跨过租约/期限后仍按语句
    起点时间把过期租约复活。
    """
    async with factory() as session, session.begin():
        instant = (
            func.clock_timestamp()
            if now is None
            else literal(now, type_=DateTime(timezone=True))
        )
        lease_delta = text("make_interval(secs => :lease_sec)").bindparams(
            lease_sec=float(lease_sec)
        )
        locked = (
            select(RunRecord.id, RunRecord.lease_until, RunRecord.deadline_at)
            .where(
                RunRecord.id == identity.run_id,
                RunRecord.tenant_id == identity.tenant_id,
                ((RunRecord.is_deleted) == sa.false()),
                RunRecord.status == RunStatus.RUNNING,
                RunRecord.lease_owner == identity.owner,
                RunRecord.execution_epoch == identity.epoch,
            )
            .with_for_update()
            .cte("locked")
            .prefix_with("MATERIALIZED")
        )
        changed = await session.scalar(
            update(RunRecord)
            .where(
                RunRecord.id == locked.c.id,
                locked.c.lease_until > instant,
                (locked.c.deadline_at.is_(None) | (locked.c.deadline_at > instant)),
            )
            .values(
                lease_until=instant + lease_delta,
                heartbeat_at=instant,
                update_time=instant,
            )
            .returning(RunRecord.id)
        )
    return changed is not None


async def claim_continuation(
    factory: SessionFactory,
    *,
    instance_id: str,
    lease_sec: int,
    wait_generation: int | None = None,
    now: datetime | None = None,
    exclude_runs: frozenset[UUID] = frozenset(),
    run_id: UUID | None = None,
) -> RunRecord | None:
    """领取一条可执行 Run：候选预筛与逐行 fence 都按 PG 时钟（`now` 仅测试注入）。

    候选预筛用 PG `now()` 比较绝对期限；逐行判定在行锁之后取一次 PG 时间做 fence ——
    本机墙钟偏差既不能放弃一个 PG 尚未过期的 Run，也不能放行一个 PG 已过期的 Run。
    """
    async with factory() as session:
        candidates = list(
            await session.scalars(
                select(RunRecord)
                .where(
                    _claimable_predicate(),
                    ((RunRecord.cancel_requested) == sa.false()),
                    ((RunRecord.is_deleted) == sa.false()),
                    RunRecord.id.not_in(exclude_runs),
                    (RunRecord.deadline_at.is_(None) | (RunRecord.deadline_at > func.now())),
                    RunRecord.id == run_id if run_id is not None else true(),
                )
                .order_by(RunRecord.update_time, RunRecord.id)
                .limit(128)
            )
        )
    for candidate in candidates:
        claimed = await _claim_one(factory, candidate, instance_id, lease_sec, wait_generation, now)
        if claimed is not None:
            return claimed
    return None


def _claimable_predicate() -> ColumnElement[bool]:
    """可领取谓词：用 EXISTS 半连接替代 outerjoin，命中 run_continuation 唯一/partial 索引。"""
    frozen = select(RuntimeSnapshot.id).where(
        RuntimeSnapshot.id == RunRecord.snapshot_id,
        RuntimeSnapshot.tenant_id == RunRecord.tenant_id,
        ((RuntimeSnapshot.is_deleted) == sa.false()),
    ).exists()
    submitted = select(RunSubmission.id).where(
        RunSubmission.run_id == RunRecord.id,
        RunSubmission.tenant_id == RunRecord.tenant_id,
        RunSubmission.status == "OPEN", ((RunSubmission.is_deleted) == sa.false()),
    ).exists()
    continuation = aliased(RunContinuation)
    waiting = (RunRecord.status == RunStatus.WAITING_TOOL) & select(
        continuation.id
    ).where(
        continuation.run_id == RunRecord.id,
        continuation.tenant_id == RunRecord.tenant_id,
        ((continuation.is_deleted) == sa.false()),
        _ready_predicate(
            continuation.consumed_event_seq.expression, continuation.context_upto_seq.expression,
        ),
    ).exists()
    return frozen & (waiting | ((RunRecord.status == RunStatus.CREATED) & submitted))


def _background_ready(cursor: ColumnElement[int]) -> ColumnElement[bool]:
    inbox = (
        select(ToolResultInbox.id)
        .join(
            ToolOperation,
            (ToolOperation.id == ToolResultInbox.operation_id)
            & (ToolOperation.tenant_id == ToolResultInbox.tenant_id),
        )
        .where(
            ToolResultInbox.run_id == RunRecord.id,
            ToolResultInbox.tenant_id == RunRecord.tenant_id,
            ((ToolResultInbox.materialized) == sa.false()),
            ((ToolResultInbox.late) == sa.false()),
            ((ToolResultInbox.is_deleted) == sa.false()),
            ((ToolOperation.is_deleted) == sa.false()),
            ToolOperation.completion_mode == CompletionMode.JOIN,
        )
        .correlate(RunRecord)
        .exists()
    )
    events = select(CanonicalEvent.id).where(
        CanonicalEvent.run_id == RunRecord.id,
        CanonicalEvent.tenant_id == RunRecord.tenant_id,
        CanonicalEvent.event_type.in_(CONSUMABLE_TYPES),
        CanonicalEvent.seq > cursor,
        ((CanonicalEvent.is_deleted) == sa.false()),
    ).correlate_except(CanonicalEvent).exists()
    return inbox | events


def _ready_predicate(
    cursor: ColumnElement[int], context_upto_seq: ColumnElement[int],
) -> ColumnElement[bool]:
    pending_local = select(ToolOperation.id).where(
        ToolOperation.run_id == RunRecord.id,
        ToolOperation.tenant_id == RunRecord.tenant_id,
        ToolOperation.operation_kind == OperationKind.LOCAL_SKILL,
        ToolOperation.completion_mode == CompletionMode.JOIN,
        ToolOperation.status.not_in(OP_TERMINAL),
        ((ToolOperation.is_deleted) == sa.false()),
    ).correlate(RunRecord).exists()
    local_result = select(ToolOperation.id).join(
        CanonicalEvent, CanonicalEvent.id == ToolOperation.result_event_id
    ).where(
        ToolOperation.run_id == RunRecord.id,
        ToolOperation.tenant_id == RunRecord.tenant_id,
        ToolOperation.operation_kind == OperationKind.LOCAL_SKILL,
        ToolOperation.completion_mode == CompletionMode.JOIN,
        ToolOperation.status == OperationStatus.COMPLETED,
        ToolOperation.result_event_id.is_not(None),
        ((ToolOperation.is_deleted) == sa.false()),
        CanonicalEvent.run_id == RunRecord.id,
        CanonicalEvent.tenant_id == RunRecord.tenant_id,
        CanonicalEvent.seq > context_upto_seq,
        ((CanonicalEvent.is_deleted) == sa.false()),
    ).correlate_except(ToolOperation, CanonicalEvent).exists()
    return ~pending_local & (_background_ready(cursor) | local_result)


def _initial_queue_deadline_passed(run: RunRecord, now: datetime) -> bool:
    """初始排队期限已过且仍在初始排队（未被领取过）：不得被领取（超时后不再调用模型）。

    `execution_epoch == 0` 是「从未被领取」的持久标记：初始排队期限只约束**首次领取**前的等待，
    续跑/人工恢复（epoch ≥ 1）按原 Run 绝对期限收尾，不因初始排队期限过去而被拒绝。
    """
    return (
        run.execution_epoch == 0
        and run.queue_stage is not None
        and run.queue_deadline_at is not None
        and run.queue_deadline_at <= now
    )


async def _claim_one(
    factory: SessionFactory,
    candidate: RunRecord,
    owner: str,
    lease_sec: int,
    generation: int | None,
    now: datetime | None,
) -> RunRecord | None:
    """单行领取：行锁之后取 PG 时钟做 fence（租约期限也按 PG 写；`now` 仅测试注入）。"""
    async with factory() as session, session.begin():
        conversation = await session.scalar(
            select(Conversation.id)
            .where(
                Conversation.id == candidate.conversation_id,
                Conversation.tenant_id == candidate.tenant_id,
                ((Conversation.is_deleted) == sa.false()),
            )
            .with_for_update(skip_locked=True)
        )
        if conversation is None:
            return None
        run, saved = await lock_run_source(
            session, candidate.tenant_id, candidate, conversation_locked=True
        )
        instant = now if now is not None else await database_now(session)
        starting = run.status == RunStatus.CREATED
        if run.cancel_requested or (not starting and (saved is None or run.status != RunStatus.WAITING_TOOL)):
            return None
        if (run.deadline_at is not None and run.deadline_at <= instant) or (
            generation is not None and (saved is None or saved.wait_generation != generation)
        ):
            return None
        # 初始排队期限只约束**首次领取**前的等待：仍带排队投影（queue_stage 非空）、未被领取过
        # （epoch=0）且已过期的行不得被领取（超时后不得再调用模型）；终态由 `expire_queued_runs`
        # 的同一状态 CAS 裁决。续跑/人工恢复（epoch ≥ 1）不受初始排队期限约束。
        if starting and _initial_queue_deadline_passed(run, instant):
            return None
        if not starting and (
            saved is None
            or not await has_ready(
                session, run, saved.consumed_event_seq, context_upto_seq=saved.context_upto_seq
            )
        ):
            return None
        run.status, run.execution_epoch = RunStatus.RUNNING, run.execution_epoch + 1
        run.lease_owner, run.lease_until = owner, instant + timedelta(seconds=lease_sec)
        run.heartbeat_at, run.update_time = instant, instant
        # 领取成功即离开排队：清空排队投影，旧排队期限不再影响本 Run 的后续续跑。
        run.queue_stage, run.queue_reason = None, None
        if saved is not None:
            saved.ready = False
        events = []
        if not starting:
            events.append(EventAppend(
                run.tenant_id, run.conversation_id, run.id, "RUN_RESUMED",
                {"execution_epoch": run.execution_epoch,
                 "wait_generation": saved.wait_generation if saved is not None else 0},
                stream_type="run.resumed",
            ))
        events.append(_stage_event(run))
        await EventWriter(session).append_many(events)
        await session.flush()
    return run
