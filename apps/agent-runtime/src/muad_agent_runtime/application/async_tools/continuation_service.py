"""Conversation-first transactions for complete-round checkpoints and waiting claims.

**时钟口径（design §3.5 时间，B-235）**：租约/排队期限/绝对期限的判定一律取 PG 服务端时钟
（`database_now`，行锁之后取值）；进程墙钟只用于计时、退避与展示。函数上的 `now` 参数是
显式的测试注入点，生产调用一律不传 ⇒ 默认走 PG 时钟。
"""

import asyncio
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import NamedTuple
from uuid import UUID, uuid4, uuid5

import sqlalchemy as sa
from muad_agent_core.agent.continuation import RunnerCheckpoint, WaitDecision
from muad_agent_core.agent.recovery import (
    COMMAND_REVIEW_PENDING_CODE,
    SYNTHETIC_OR_NOT_EXECUTED_CODES,
    OpenWrites,
)
from muad_agent_core.runner_errors import RunnerCancelled
from muad_contracts import CompletionMode, OperationKind, OperationStatus, RunStatus
from muad_logging.redaction import redact_text
from pydantic import JsonValue, TypeAdapter
from sqlalchemy import DateTime, func, literal, select, text, true, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only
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
from ..tool_result_receipts import OP_TERMINAL, locked_continuation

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
        self.dispatches: OpenWrites | None = None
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


def _locked_run(
    tenant_id: str, run_id: UUID | None, *, skip_locked: bool = False,
) -> sa.Select[tuple[RunRecord]]:
    # 只用主键定位，非空的租户列作等值复核，避免统计信息滞后时遍历租户索引。
    # 相关子查询先锁当前行所属会话，外层再锁 Run，无需另查一次 conversation_id。
    locked = select(Conversation.id).where(
        Conversation.id == RunRecord.conversation_id,
        Conversation.tenant_id.is_not_distinct_from(tenant_id),
        Conversation.is_deleted.is_(False),
    ).correlate(RunRecord).with_for_update(of=Conversation, skip_locked=skip_locked)
    return (
        select(RunRecord).where(
            RunRecord.id == run_id, RunRecord.tenant_id.is_not_distinct_from(tenant_id),
            RunRecord.is_deleted.is_(False), RunRecord.conversation_id == locked.scalar_subquery(),
        )
        .with_for_update(of=RunRecord, skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    )


async def lock_execution_run(
    session: AsyncSession, tenant_id: str, run_id: UUID | None,
) -> RunRecord | None:
    return (await session.execute(_locked_run(tenant_id, run_id))).scalar_one_or_none()


async def _lock_source(
    session: AsyncSession, identity: ExecutionIdentity,
) -> tuple[RunRecord, RunContinuation | None]:
    run = await lock_execution_run(session, identity.tenant_id, identity.run_id)
    if run is None:
        raise ExecutionLeaseLost("execution source missing")
    return run, await session.scalar(locked_continuation(identity.tenant_id, run.id))


def _checkpoint_state(progress: RunnerCheckpoint) -> dict[str, JsonValue]:
    """计数和水位由列持有，JSON 只保存其余恢复事实。"""
    columns = ("turns", "tool_calls", "input_tokens", "output_tokens", "consumed_event_seq")
    return JSON_OBJECT.validate_python({
        key: value for key, value in progress.as_state().items()
        if key not in columns and value is not None and value != []
    })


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
            tenant_id=run.tenant_id,
            run_id=run.id,
            snapshot_id=run.snapshot_id,
            phase="BEFORE_MODEL",
            ready=False,
            wait_generation=0,
            checkpoint_schema_version=1,
        )
        session.add(saved)
    elif (
        progress.turns < saved.turns
        or progress.tool_calls < saved.tool_calls
        or progress.consumed_event_seq < saved.consumed_event_seq
    ):
        raise ValueError("checkpoint cannot reset persisted counters or consumption cursor")
    saved.context_upto_seq = select(func.coalesce(func.max(CanonicalEvent.seq), 0)).where(
        CanonicalEvent.tenant_id == run.tenant_id,
        CanonicalEvent.run_id == run.id,
        CanonicalEvent.is_deleted == sa.false(),
    ).scalar_subquery()
    saved.turns, saved.tool_calls = progress.turns, progress.tool_calls
    saved.input_tokens, saved.output_tokens = progress.input_tokens, progress.output_tokens
    saved.consumed_event_seq, saved.update_time = progress.consumed_event_seq, now
    saved.runner_state_json = _checkpoint_state(progress)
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


async def _latest_tool_answers(
    session: AsyncSession, run: RunRecord,
) -> tuple[CanonicalEvent, list[list[str | None]] | None] | None:
    answer = aliased(CanonicalEvent)
    answers = select(func.jsonb_agg(sa.dialects.postgresql.aggregate_order_by(
        func.jsonb_build_array(answer.payload_json["tool_call_id"], answer.event_type,
                               answer.payload_json["state"], answer.payload_json["outcome"]["error_code"]),
        answer.seq,
    ))).where(
        answer.tenant_id == run.tenant_id, answer.run_id == run.id,
        answer.conversation_id == run.conversation_id,
        answer.event_type.in_(("TOOL_CALL", "TOOL_CALL_STARTED")), answer.seq > CanonicalEvent.seq,
        answer.is_deleted.is_(False),
    ).correlate(CanonicalEvent).scalar_subquery()
    return (await session.execute(
        select(CanonicalEvent, answers)
        .options(load_only(
            CanonicalEvent.id, CanonicalEvent.tenant_id, CanonicalEvent.conversation_id,
            CanonicalEvent.run_id, CanonicalEvent.submission_id, CanonicalEvent.payload_json,
            raiseload=True,
        ))
        .where(
            CanonicalEvent.tenant_id == run.tenant_id, CanonicalEvent.run_id == run.id,
            CanonicalEvent.event_type == "ASSISTANT_TURN", CanonicalEvent.is_deleted.is_(False),
        )
        .order_by(CanonicalEvent.seq.desc())
        .limit(1)
    )).tuples().one_or_none()


async def _ensure_complete_round(
    session: AsyncSession, run: RunRecord, progress: RunnerCheckpoint,
) -> None:
    """每条声明必须有结果、持久待审占位或本 Run 尚在执行的本地 JOIN。"""
    latest = await _latest_tool_answers(session, run)
    if latest is None:
        return
    declared, answered = latest
    started: set[str] = set()
    calls = _declared_call_ids(declared)
    missing = calls.copy()
    for key, kind, phase, code in answered or ():
        if key is None or key not in calls:
            continue
        if kind == "TOOL_CALL_STARTED" or phase == "STARTED":
            started.add(key)
            missing.add(key)
        elif key not in started or code not in SYNTHETIC_OR_NOT_EXECUTED_CODES:
            missing.discard(key)
    if missing and progress.pending_reviews:
        events = _pending_review_events(declared, missing - started, progress)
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
    ready = _ready_predicate(literal(cursor), literal(context_upto_seq), run)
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
            ToolOperation.is_deleted == sa.false(),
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
                    session, run, _background_ready(literal(progress.consumed_event_seq), run),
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


CANDIDATE_PAGE_SIZE = 128
ClaimCursor = tuple[datetime, UUID]


class ContinuationCandidate(NamedTuple):
    id: UUID
    tenant_id: str
    conversation_id: UUID
    update_time: datetime
    scanned_at: datetime

    @property
    def cursor(self) -> ClaimCursor:
        return self.update_time, self.id


@dataclass(frozen=True, slots=True)
class LaunchCandidate:
    """受理时已装配的执行流只能领取自己的那次提交。"""

    id: UUID
    tenant_id: str
    conversation_id: UUID
    execution_epoch: int
    submission_id: UUID

    @classmethod
    def of(cls, run: RunRecord, submission_id: UUID) -> "LaunchCandidate":
        return cls(run.id, run.tenant_id, run.conversation_id, run.execution_epoch, submission_id)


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
        candidates = await continuation_candidates(
            session, exclude_runs, run_id=run_id, wait_generation=wait_generation,
        )
        if not candidates:
            return None
        run, _ = await claim_from_page(session, candidates, instance_id, lease_sec, wait_generation, now)
        return run


def _active_candidate() -> ColumnElement[bool]:
    return (
        RunRecord.status.in_((RunStatus.CREATED, RunStatus.WAITING_TOOL))
        & (RunRecord.cancel_requested == sa.false())
        & (RunRecord.is_deleted == sa.false())
        & (RunRecord.deadline_at.is_(None) | (RunRecord.deadline_at > func.now()))
    )


async def continuation_candidates(
    session: AsyncSession, exclude_runs: frozenset[UUID], *,
    run_id: UUID | None = None, after: ClaimCursor | None = None, until: datetime | None = None,
    wait_generation: int | None = None,
) -> deque[ContinuationCandidate]:
    """按稳定顺序预选，和首次领取共用连接，锁后独立语句复核。"""
    query = _CANDIDATES
    if exclude_runs:
        query = query.where(RunRecord.id.not_in(exclude_runs))
    if run_id is not None:
        query = query.where(RunRecord.id == run_id)
    if until is not None:
        query = query.where(RunRecord.update_time <= until)
    if after is not None:
        query = query.where(sa.tuple_(RunRecord.update_time, RunRecord.id) > after)
    if wait_generation is not None:
        query = query.where(select(RunContinuation.id).where(
            RunContinuation.run_id == RunRecord.id,
            RunContinuation.tenant_id == RunRecord.tenant_id,
            RunContinuation.is_deleted == sa.false(),
            RunContinuation.wait_generation == wait_generation,
        ).exists())
    return deque(ContinuationCandidate(*row) for row in await session.execute(query))


def _has_snapshot(run: RunRecord | type[RunRecord]) -> ColumnElement[bool]:
    return select(RuntimeSnapshot.id).where(
        RuntimeSnapshot.id == run.snapshot_id,
        RuntimeSnapshot.tenant_id == run.tenant_id,
        RuntimeSnapshot.is_deleted == sa.false(),
    ).exists()


def _open_submission(
    run: RunRecord | type[RunRecord], launch: LaunchCandidate | None = None,
) -> ColumnElement[bool]:
    return select(RunSubmission.id).where(
        RunSubmission.run_id == run.id,
        RunSubmission.tenant_id == run.tenant_id,
        RunSubmission.id == launch.submission_id if launch is not None else true(),
        RunSubmission.status == "OPEN", RunSubmission.is_deleted == sa.false(),
    ).exists()


def _created_predicate() -> ColumnElement[bool]:
    # 过期的首次排队行由清理循环结算，不能占满整页、阻塞后面的可执行 Run。
    queued_in_time = (
        (RunRecord.execution_epoch != 0) | RunRecord.queue_stage.is_(None)
        | RunRecord.queue_deadline_at.is_(None) | (RunRecord.queue_deadline_at > func.now())
    )
    return (RunRecord.status == RunStatus.CREATED) & _open_submission(RunRecord) & queued_in_time


def _claimable_predicate() -> ColumnElement[bool]:
    """预选覆盖排队与续跑，锁后仅复查对应分支。"""
    waiting = (RunRecord.status == RunStatus.WAITING_TOOL) & select(
        RunContinuation.id
    ).where(
        RunContinuation.run_id == RunRecord.id,
        RunContinuation.tenant_id == RunRecord.tenant_id,
        ((RunContinuation.is_deleted) == sa.false()),
        _ready_predicate(
            RunContinuation.consumed_event_seq.expression, RunContinuation.context_upto_seq.expression,
            RunRecord,
        ),
    ).exists()
    return _has_snapshot(RunRecord) & (waiting | _created_predicate())


def _background_ready(
    cursor: ColumnElement[int], run: RunRecord | type[RunRecord],
) -> ColumnElement[bool]:
    inbox = (
        select(ToolResultInbox.id)
        .join(
            ToolOperation,
            (ToolOperation.id == ToolResultInbox.operation_id)
            & (ToolOperation.tenant_id == ToolResultInbox.tenant_id),
        )
        .where(
            ToolResultInbox.run_id == run.id,
            ToolResultInbox.tenant_id == run.tenant_id,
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
        CanonicalEvent.run_id == run.id,
        CanonicalEvent.tenant_id == run.tenant_id,
        CanonicalEvent.event_type.in_(CONSUMABLE_TYPES),
        CanonicalEvent.seq > cursor,
        ((CanonicalEvent.is_deleted) == sa.false()),
    ).correlate_except(CanonicalEvent).exists()
    return inbox | events


def _ready_predicate(
    cursor: ColumnElement[int], context_upto_seq: ColumnElement[int], run: RunRecord | type[RunRecord],
) -> ColumnElement[bool]:
    """预选关联候选行。已知 Run 时直接绑定两键，避免 OR 分支为其他 Run 构建哈希表。"""
    pending_local = select(ToolOperation.id).where(
        ToolOperation.run_id == run.id,
        ToolOperation.tenant_id == run.tenant_id,
        ToolOperation.operation_kind == OperationKind.LOCAL_SKILL,
        ToolOperation.completion_mode == CompletionMode.JOIN,
        ToolOperation.status.not_in(OP_TERMINAL),
        ((ToolOperation.is_deleted) == sa.false()),
    ).correlate(RunRecord).exists()
    local_result = select(ToolOperation.id).join(
        CanonicalEvent, CanonicalEvent.id == ToolOperation.result_event_id
    ).where(
        ToolOperation.run_id == run.id,
        ToolOperation.tenant_id == run.tenant_id,
        ToolOperation.operation_kind == OperationKind.LOCAL_SKILL,
        ToolOperation.completion_mode == CompletionMode.JOIN,
        ToolOperation.status == OperationStatus.COMPLETED,
        ToolOperation.result_event_id.is_not(None),
        ((ToolOperation.is_deleted) == sa.false()),
        CanonicalEvent.run_id == run.id,
        CanonicalEvent.tenant_id == run.tenant_id,
        CanonicalEvent.seq > context_upto_seq,
        ((CanonicalEvent.is_deleted) == sa.false()),
    ).correlate_except(ToolOperation, CanonicalEvent).exists()
    return ~pending_local & (_background_ready(cursor, run) | local_result)


_CANDIDATES = (
    select(RunRecord.id, RunRecord.tenant_id, RunRecord.conversation_id, RunRecord.update_time, func.now())
    .where(_active_candidate(), _claimable_predicate())
    .order_by(RunRecord.update_time, RunRecord.id)
    .limit(CANDIDATE_PAGE_SIZE)
)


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


async def claim_from_page(
    session: AsyncSession, page: deque[ContinuationCandidate], owner: str, lease_sec: int,
    generation: int | None = None, now: datetime | None = None,
) -> tuple[RunRecord | None, ClaimCursor]:
    """仅尝试非空页中第一个可锁会话。换会话前释放行锁，返回本次实际越过的位置。"""
    candidate = page.popleft()
    if page:
        candidate, locked = await _lock_page(session, candidate, page)
    else:
        locked = await _lock_candidate(session, candidate)
    run = await _claim_in_session(session, locked, owner, lease_sec, generation, now)
    if run is not None:
        await session.commit()
    else:
        await session.rollback()
    return run, candidate.cursor


def _page_lock() -> sa.Select[tuple[UUID, RunRecord]]:
    # 排序来自预选窄页。四个等长数组使不同余页长度共享同一条预编译语句。
    keys = func.unnest(
        sa.bindparam("runs", type_=sa.ARRAY(sa.Uuid)),
        sa.bindparam("tenants", type_=sa.ARRAY(sa.String)),
        sa.bindparam("conversations", type_=sa.ARRAY(sa.Uuid)),
        sa.bindparam("changed", type_=sa.ARRAY(DateTime(timezone=True))),
    ).table_valued("id", "tenant", "conversation", "changed", with_ordinality="pos").render_derived()
    # 先在窄页内排好顺序，避免在队首可领取时把整页会话联查后再排序。
    ordered = select(keys).order_by(keys.c.pos).limit(CANDIDATE_PAGE_SIZE).subquery()
    available = select(Conversation.id).where(
        Conversation.id == ordered.c.conversation,
        Conversation.tenant_id.is_not_distinct_from(ordered.c.tenant),
        Conversation.is_deleted.is_(False),
    ).correlate(ordered).with_for_update(of=Conversation, skip_locked=True)
    chosen = select(ordered).where(available.exists()).order_by(ordered.c.pos).limit(1).cte("chosen")
    # 保留选中的 ID 以区分整页会话被锁和选中后 Run 被锁或失效。
    locked = select(RunRecord).where(
        RunRecord.id == chosen.c.id, RunRecord.tenant_id == chosen.c.tenant,
        RunRecord.conversation_id == chosen.c.conversation, RunRecord.update_time == chosen.c.changed,
        _active_candidate(),
    ).with_for_update(of=RunRecord, skip_locked=True).cte("locked_run")
    run = aliased(RunRecord, locked)
    return select(chosen.c.id, run).outerjoin_from(chosen, run, run.id == chosen.c.id)


_PAGE_LOCK = _page_lock().execution_options(populate_existing=True)


async def _lock_candidate(
    session: AsyncSession, candidate: ContinuationCandidate | LaunchCandidate,
) -> RunRecord | None:
    query = _locked_run(candidate.tenant_id, candidate.id, skip_locked=True).where(
        RunRecord.conversation_id == candidate.conversation_id, _active_candidate(),
    )
    if isinstance(candidate, ContinuationCandidate):
        query = query.where(RunRecord.update_time == candidate.update_time)
    return (await session.execute(query)).scalar_one_or_none()


async def _lock_page(
    session: AsyncSession, candidate: ContinuationCandidate, remaining: deque[ContinuationCandidate],
) -> tuple[ContinuationCandidate, RunRecord | None]:
    page = [candidate, *remaining]
    selected = (await session.execute(_PAGE_LOCK, {
        "runs": [c.id for c in page], "tenants": [c.tenant_id for c in page],
        "conversations": [c.conversation_id for c in page], "changed": [c.update_time for c in page],
    })).tuples().one_or_none()
    if selected is None:
        remaining.clear()
        return page[-1], None
    while candidate.id != selected[0]:
        candidate = remaining.popleft()
    return candidate, selected[1]


async def claim_candidate(
    factory: SessionFactory,
    candidate: ContinuationCandidate | LaunchCandidate,
    owner: str,
    lease_sec: int,
    generation: int | None = None,
    now: datetime | None = None,
) -> RunRecord | None:
    async with factory.begin() as session:
        run = await _lock_candidate(session, candidate)
        launch = candidate if isinstance(candidate, LaunchCandidate) else None
        return await _claim_in_session(session, run, owner, lease_sec, generation, now, launch)


async def _claim_in_session(
    session: AsyncSession, run: RunRecord | None, owner: str, lease_sec: int,
    generation: int | None, now: datetime | None, launch: LaunchCandidate | None = None,
) -> RunRecord | None:
    """按会话、Run、所需续跑行的顺序加锁，再用同一 PG 语句复核快照、OPEN/就绪和时钟。"""
    if run is None or run.cancel_requested:
        return None
    # 只有领取后才能写检查点。人工恢复也会回到 CREATED，须按锁后 epoch 区分。
    initial = run.status == RunStatus.CREATED and run.execution_epoch == 0
    saved = None
    if not initial or generation is not None:
        checkpoint = locked_continuation(run.tenant_id, run.id).with_for_update(skip_locked=True)
        saved = await session.scalar(checkpoint.options(load_only(
            RunContinuation.wait_generation, RunContinuation.ready,
            RunContinuation.consumed_event_seq, RunContinuation.context_upto_seq, raiseload=True,
        )))
    if generation is not None and (saved is None or saved.wait_generation != generation):
        return None
    if run.status == RunStatus.CREATED:
        if launch is not None and run.execution_epoch != launch.execution_epoch:
            return None
        ready = _open_submission(run, launch)
        if not initial and saved is None:
            # 人工回答可无检查点。跳锁得到的空结果须排除被占用的检查点。
            ready &= ~select(RunContinuation.id).where(
                RunContinuation.run_id == run.id, RunContinuation.tenant_id == run.tenant_id,
                RunContinuation.is_deleted.is_(False),
            ).exists()
    elif run.status == RunStatus.WAITING_TOOL and saved is not None and launch is None:
        ready = _ready_predicate(literal(saved.consumed_event_seq), literal(saved.context_upto_seq), run)
    else:
        return None
    instant = await session.scalar(select(func.statement_timestamp()).where(_has_snapshot(run), ready))
    if instant is None:
        return None
    instant = now or instant
    if run.deadline_at is not None and run.deadline_at <= instant:
        return None
    if run.status == RunStatus.CREATED and _initial_queue_deadline_passed(run, instant):
        return None
    await _start_claimed_run(session, run, saved, owner, instant, lease_sec)
    return run


async def _start_claimed_run(
    session: AsyncSession, run: RunRecord, saved: RunContinuation | None,
    owner: str, instant: datetime, lease_sec: int,
) -> None:
    resuming = run.status == RunStatus.WAITING_TOOL
    run.status, run.execution_epoch = RunStatus.RUNNING, run.execution_epoch + 1
    run.lease_owner, run.lease_until = owner, instant + timedelta(seconds=lease_sec)
    run.heartbeat_at, run.update_time = instant, instant
    # 领取成功即离开排队：清空排队投影，旧排队期限不再影响本 Run 的后续续跑。
    run.queue_stage, run.queue_reason = None, None
    if saved is not None:
        saved.ready = False
    events = []
    if resuming:
        events.append(EventAppend(
            run.tenant_id, run.conversation_id, run.id, "RUN_RESUMED",
            {"execution_epoch": run.execution_epoch,
             "wait_generation": saved.wait_generation if saved is not None else 0},
            stream_type="run.resumed",
        ))
    events.append(_stage_event(run))
    await EventWriter(session).append_many(events)
    await session.flush()
