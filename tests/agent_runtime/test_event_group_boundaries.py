"""TASK-012: Run event group atomicity, boundary flushes, immediate deltas and sync tools."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_core.agent import AgentRunner
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.hooks import HookPipeline
from muad_agent_core.model import ModelRequest, ModelResponse, ModelToolCall
from muad_agent_core.model.attempts import ModelAttempt
from muad_agent_core.tools import ToolCall, ToolDefinition, ToolEffect, ToolRegistry, ToolResult
from muad_agent_runtime.application import event_batcher
from muad_agent_runtime.application.async_tools.continuation_service import (
    ExecutionIdentity,
    ExecutionLeaseLost,
)
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.event_batcher import EventBatchEntry, EventBatcher, close_event_batcher
from muad_agent_runtime.application.executor import (
    AgentRunnerExecutor,
    ExecutorEvent,
    ExecutorRequest,
    _ExecutorEventEmitter,
    _FlushableEventPort,
    _QueuedGroup,
)
from muad_agent_runtime.application.ports import NullPlatformSettingsClient, ResolveClient
from muad_agent_runtime.application.run_events import DeltaWindow
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.application.run_submission import RunSubmissionService, submission_fingerprint
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunRecord,
)
from muad_api import AppError, metrics
from muad_api.error_codes import ErrorCode
from muad_contracts import ResolvedAgent, ResolvedModel, RunStatus, ToolCompletedEvent
from sqlalchemy import event, text
from sqlalchemy.engine import Connection, ExecutionContext
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration
INSTANCE = "event-group-boundary"


@dataclass(frozen=True)
class RunSeed:
    tenant_id: str
    conversation_id: uuid.UUID
    run_id: uuid.UUID
    run: RunRecord


async def _seed_run(*, tenant_id: str | None = None) -> RunSeed:
    tenant = tenant_id or f"eg-{uuid.uuid4().hex[:12]}"
    now = datetime.now(UTC)
    async with get_session_factory()() as session, session.begin():
        conversation = Conversation(
            tenant_id=tenant,
            user_id=uuid.uuid4(),
            agent_id=uuid.uuid4(),
            status="ACTIVE",
            last_seq=0,
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant,
            conversation_id=conversation.id,
            user_id=uuid.uuid4(),
            agent_id=uuid.uuid4(),
            status=RunStatus.RUNNING,
            input_text="event group",
            trace_id=uuid.uuid4().hex,
            lease_owner=INSTANCE,
            execution_epoch=1,
            lease_until=now + timedelta(minutes=10),
            deadline_at=now + timedelta(minutes=15),
        )
        session.add(run)
        await session.flush()
        return RunSeed(tenant, conversation.id, run.id, run)


def _entry(
    seed: RunSeed,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    source_event_id: uuid.UUID | None = None,
    event_id: uuid.UUID | None = None,
    flush_now: bool = False,
    on_commit: Callable[[CanonicalEvent | None], Awaitable[None]] | None = None,
) -> EventBatchEntry:
    identity = ExecutionIdentity(seed.tenant_id, seed.run_id, INSTANCE, 1)
    return EventBatchEntry(
        tenant_id=seed.tenant_id,
        conversation_id=seed.conversation_id,
        run_id=seed.run_id,
        identity=identity,
        event_type=event_type,
        payload=payload or {"ok": True},
        source_event_id=source_event_id,
        event_id=event_id,
        flush_now=flush_now,
        on_commit=on_commit,
    )


async def _rows(seed: RunSeed) -> list[CanonicalEvent]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                sa.select(CanonicalEvent)
                .where(CanonicalEvent.conversation_id == seed.conversation_id)
                .order_by(CanonicalEvent.seq)
            )
        )


async def _last_seq(conversation_id: uuid.UUID) -> int:
    async with get_session_factory()() as session:
        value = await session.scalar(
            sa.select(Conversation.last_seq).where(Conversation.id == conversation_id)
        )
    return int(value or 0)


def _count_sql(fragment: str) -> tuple[list[int], Callable[[], None]]:
    hits = [0]
    engine = runtime_db.get_engine().sync_engine

    def listener(
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        del conn, cursor, parameters, context, executemany
        if fragment in statement:
            hits[0] += 1

    event.listen(engine, "before_cursor_execute", listener)

    def stop() -> None:
        event.remove(engine, "before_cursor_execute", listener)

    return hits, stop


async def test_submit_group_commits_contiguous_seqs_with_one_last_seq_update() -> None:
    seed = await _seed_run()
    batcher = EventBatcher(get_session_factory, max_batch=8, flush_interval_sec=5.0)
    updates, stop = _count_sql("UPDATE runtime.conversation SET")
    try:
        entries = (
            _entry(seed, "RUN_CREATED", {"n": 0}),
            _entry(seed, "ASSISTANT_TURN", {"n": 1}),
            _entry(seed, "TOOL_CALL", {"n": 2}),
        )
        seqs = await batcher.submit_group(entries)
    finally:
        stop()
        await batcher.aclose()
    assert seqs == (1, 2, 3)
    assert updates[0] == 1
    assert await _last_seq(seed.conversation_id) == 3
    rows = await _rows(seed)
    assert [(row.seq, row.event_type) for row in rows] == [
        (1, "RUN_CREATED"),
        (2, "ASSISTANT_TURN"),
        (3, "TOOL_CALL"),
    ]


async def test_submit_group_failure_rolls_back_whole_group(monkeypatch: pytest.MonkeyPatch) -> None:
    seed = await _seed_run()
    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    batcher = EventBatcher(get_session_factory, max_batch=8)
    try:
        bad = _entry(seed, "X" * 300)
        with pytest.raises((sa.exc.DBAPIError, sa.exc.StatementError)):
            await batcher.submit_group((_entry(seed, "FIRST"), bad))
        samples = metrics.render_metrics().splitlines()
        assert 'event_batch_wait_seconds_count{status="failed"} 1' in samples
        assert "event_batch_insert_seconds_count 1" in samples
        assert "event_batch_flush_seconds_count 1" in samples
        assert not any(line.startswith("event_batch_commit_seconds_count") for line in samples)
        assert await _rows(seed) == []
        assert await _last_seq(seed.conversation_id) == 0
        seqs = await batcher.submit_group((_entry(seed, "FIRST"), _entry(seed, "SECOND")))
    finally:
        await batcher.aclose()
    assert seqs == (1, 2)
    assert [row.event_type for row in await _rows(seed)] == ["FIRST", "SECOND"]

    other = await _seed_run()
    expired = replace(
        _entry(other, "FIRST"),
        identity=ExecutionIdentity(other.tenant_id, other.run_id, "other-owner", 1),
    )
    batcher2 = EventBatcher(get_session_factory, max_batch=8)
    try:
        with pytest.raises(ExecutionLeaseLost):
            await batcher2.submit_group((expired, _entry(other, "SECOND")))
    finally:
        await batcher2.aclose()
    assert await _rows(other) == []
    assert await _last_seq(other.conversation_id) == 0


async def test_submit_group_source_event_idempotency_reuses_original_seq() -> None:
    seed, peer = await _seed_run(), await _seed_run()
    source_a = uuid.uuid4()
    source_b = uuid.uuid4()
    entries = (
        _entry(seed, "A", {"v": 1}, source_event_id=source_a),
        _entry(seed, "B", {"v": 2}, source_event_id=source_b),
    )
    batcher = EventBatcher(get_session_factory, max_batch=8)
    try:
        first = await batcher.submit_group(entries)
        other = _entry(peer, "OTHER", source_event_id=source_a)
        assert await batcher.submit_group((other,)) == (1,)
        replay = await batcher.submit_group(entries)
        mixed = await batcher.submit_group(
            (_entry(seed, "B", {"v": 2}, source_event_id=source_b), _entry(seed, "C", {"v": 3}))
        )
    finally:
        await batcher.aclose()
    assert first == (1, 2)
    assert replay == (1, 2)
    assert mixed == (2, 3)
    rows = await _rows(seed)
    assert [(row.seq, row.event_type) for row in rows] == [(1, "A"), (2, "B"), (3, "C")]
    assert await _last_seq(seed.conversation_id) == 3


async def test_ready_concurrent_groups_merge_while_serial_groups_do_not_wait() -> None:
    first = await _seed_run()
    second = await _seed_run()
    batcher = EventBatcher(get_session_factory, max_batch=8, flush_interval_sec=5.0)
    try:
        started = time.monotonic()
        single = await batcher.submit_group((_entry(first, "FIRST"),))
        elapsed = time.monotonic() - started
        assert single == (1,)
        assert elapsed < 1.0, "低并发单组不应等待 batch 窗口"
        updates, stop = _count_sql("UPDATE runtime.conversation SET")
        try:
            results = await asyncio.gather(
                batcher.submit_group((_entry(first, "MERGE_A"),)),
                batcher.submit_group((_entry(second, "MERGE_B"),)),
            )
        finally:
            stop()
        assert results == [(2,), (1,)]
        assert updates[0] == 1, "跨 Run 已就绪并发组应合并为一次 last_seq UPDATE"
    finally:
        await batcher.aclose()


async def test_submit_group_dedupes_wake_once_per_conversation_and_flush_now_is_immediate() -> None:
    seed = await _seed_run()
    wakes: list[CanonicalEvent | None] = []

    async def wake(delta: CanonicalEvent | None) -> None:
        wakes.append(delta)

    batcher = EventBatcher(get_session_factory, max_batch=8, flush_interval_sec=5.0)
    try:
        started = time.monotonic()
        await batcher.submit_group((_entry(seed, "QUICK", flush_now=True, on_commit=wake),))
        assert time.monotonic() - started < 1.0, "flush_now 不得进入等待窗口"
        delta = replace(
            _entry(seed, "ASSISTANT_DELTA", {"delta": "正文", "reply_generation": 0}, on_commit=wake),
            stream_type="message.delta",
        )
        groups = await asyncio.gather(
            batcher.submit_group((delta, _entry(seed, "G2", on_commit=wake))),
            batcher.submit_group((_entry(seed, "G3", on_commit=wake),)),
        )
    finally:
        await batcher.aclose()
    assert groups[0] == (2, 3)
    assert groups[1] == (4,)
    assert wakes == [None, None], "同会话多行只唤醒一次，整批从持久页读取"


async def test_group_timing_separates_blocked_put_queue_commit_and_failed_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = await _seed_run()
    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    batcher = EventBatcher(get_session_factory, queue_size=1, max_batch=1)
    release = asyncio.Event()
    entered = asyncio.Event()

    async def wake(delta: CanonicalEvent | None) -> None:
        assert delta is None
        entered.set()
        await release.wait()
        raise RuntimeError("wake unavailable")

    try:
        first = (_entry(seed, "ONE", on_commit=wake), _entry(seed, "TWO", on_commit=wake))
        assert await asyncio.wait_for(batcher.submit_group(first), timeout=5) == (1, 2)
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert await _last_seq(seed.conversation_id) == 2
        queued = asyncio.create_task(batcher.submit_group((_entry(seed, "THREE"),)))
        blocked = asyncio.create_task(batcher.submit_group((_entry(seed, "FOUR"),)))
        await asyncio.sleep(0)
        assert "event_batch_enqueue_seconds_count 2" in metrics.render_metrics().splitlines()
        blocked_at = time.perf_counter()
        await asyncio.sleep(0.02)
        blocked_for = time.perf_counter() - blocked_at
        release.set()
        results = await asyncio.wait_for(asyncio.gather(queued, blocked), timeout=5)
        assert tuple(results) == ((3,), (4,))
    finally:
        release.set()
        await batcher.aclose()
    samples = metrics.render_metrics().splitlines()
    assert "event_batch_events_total 4" in samples
    assert 'event_batch_wait_seconds_count{status="ok"} 3' in samples
    assert 'event_batch_wake_seconds_count{status="failed"} 1' in samples
    for phase in ("enqueue", "queue", "flush", "commit"):
        assert f"event_batch_{phase}_seconds_count 3" in samples
    for phase in ("enqueue", "queue", "wake", "wait"):
        sample = next(line for line in samples if line.startswith(f"event_batch_{phase}_seconds_sum"))
        assert float(sample.split()[-1]) >= blocked_for


@pytest.mark.parametrize(("phase", "fragment"), [
    ("conversation_lock", "FROM runtime.conversation"),
    ("run_lock", "FROM runtime.run_record"),
    ("continuation_lock", "FROM runtime.run_continuation"),
    ("clock", "statement_timestamp()"),
    ("seq", "UPDATE runtime.conversation SET"),
])
async def test_failed_batch_phase_is_timed_once_and_next_request_recovers(
    monkeypatch: pytest.MonkeyPatch, phase: str, fragment: str,
) -> None:
    seed = await _seed_run()
    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    batcher = EventBatcher(get_session_factory)
    engine = runtime_db.get_engine().sync_engine

    def fail_phase(conn: Connection, cursor: object, statement: str, *args: object) -> None:
        if fragment in statement:
            raise TimeoutError("batch phase timed out")

    try:
        event.listen(engine, "before_cursor_execute", fail_phase)
        try:
            with pytest.raises(TimeoutError, match="batch phase timed out"):
                await batcher.submit(_entry(seed, "FAILED"))
        finally:
            event.remove(engine, "before_cursor_execute", fail_phase)
        samples = metrics.render_metrics().splitlines()
        assert f"event_batch_{phase}_seconds_count 1" in samples
        assert "event_batch_lock_seconds_count 1" in samples
        assert 'event_batch_wait_seconds_count{status="failed"} 1' in samples
        assert not any(line.startswith("event_batch_insert_seconds_count") for line in samples)
        assert await batcher.submit(_entry(seed, "RECOVERED")) == 1
        assert f"event_batch_{phase}_seconds_count 2" in metrics.render_metrics().splitlines()
    finally:
        await batcher.aclose()


async def _record_submission(seed: RunSeed) -> uuid.UUID:
    async with get_session_factory()() as session, session.begin():
        row = await RunSubmissionService(get_session_factory).record_in(
            session, tenant_id=seed.tenant_id, idempotency_key=str(uuid.uuid4()), endpoint="create-run",
            actor_user_id=seed.run.user_id, run_id=seed.run_id, conversation_id=seed.conversation_id,
            request_fingerprint=submission_fingerprint(run_id=seed.run_id),
        )
        return row.id


@pytest.fixture
def batch_phases(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    phases: list[str] = []
    record = event_batcher.record_latency

    def capture(name: str, seconds: float, labels: Mapping[str, str] | None = None) -> None:
        phases.append(name.removeprefix("event_batch_").removesuffix("_seconds"))
        record(name, seconds, labels)

    monkeypatch.setattr(event_batcher, "record_latency", capture)
    return phases


@pytest.mark.parametrize("form", ["single", "group", "partial"])
async def test_stalled_commit_failure_is_persist_time_and_rolls_back(
    monkeypatch: pytest.MonkeyPatch, fake_resolve: ResolveClient,
    execution_supervisor_boundary: ExecutionSupervisor, form: str, batch_phases: list[str],
) -> None:
    seed = await _seed_run()
    submission_id = await _record_submission(seed)
    blocked_for = 0.0

    class Source:
        async def run(self) -> AsyncIterator[ExecutorEvent]:
            group = None if form == "single" else "g"
            yield ExecutorEvent("model.started", {}, group_id=group, group_last=form == "group")
            if form == "partial":
                yield ExecutorEvent("message.delta", {"delta": "x"})

    class StalledSession(AsyncSession):
        async def commit(self) -> None:
            nonlocal blocked_for
            started = time.perf_counter()
            await asyncio.sleep(0.02)
            blocked_for = time.perf_counter() - started
            raise TimeoutError("commit timed out")

    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    factory = async_sessionmaker(runtime_db.get_engine(), class_=StalledSession, expire_on_commit=False)
    event_batcher.get_event_batcher(lambda: factory)
    async with get_session_factory()() as session:
        service = RunService(
            session, fake_resolve, INSTANCE, NullPlatformSettingsClient(),
            supervisor=execution_supervisor_boundary,
        )
        try:
            before = time.perf_counter()
            if form == "partial":
                with pytest.raises(AppError) as invalid:
                    await service._consume_executor(seed.run, submission_id, Source())
                assert invalid.value.code == ErrorCode.RUN_EVENT_PERSISTENCE_FAILED
            else:
                with pytest.raises(TimeoutError, match="commit timed out"):
                    await service._consume_executor(seed.run, submission_id, Source())
            elapsed = time.perf_counter() - before
        finally:
            await close_event_batcher()
    if form == "partial":
        assert not batch_phases and not blocked_for
    else:
        assert batch_phases == [
            "enqueue", "queue", "conversation_lock", "run_lock", "continuation_lock",
            "lock", "clock", "seq", "insert", "commit", "flush", "wait",
        ]
        _assert_failed_commit_timing(blocked_for, elapsed)
    assert await _rows(seed) == []
    assert await _last_seq(seed.conversation_id) == 0


def _assert_failed_commit_timing(blocked: float, elapsed: float) -> None:
    lines = metrics.render_metrics().splitlines()
    samples = dict(line.rsplit(" ", 1) for line in lines if line and not line.startswith("#"))
    assert samples['event_batch_wait_seconds_count{status="failed"}'] == "1"
    assert not any(name.startswith("event_batch_wake_seconds_count") for name in samples)
    commit = float(samples["event_batch_commit_seconds_sum"])
    flush = float(samples["event_batch_flush_seconds_sum"])
    wait = float(samples['event_batch_wait_seconds_sum{status="failed"}'])
    persisted = float(samples["run_persist_event_seconds_sum"])
    total = float(samples['run_consume_seconds_sum{stage="total"}'])
    assert 0 < blocked <= commit <= flush <= wait <= persisted <= total <= elapsed
    assert float(samples['run_consume_seconds_sum{stage="persist"}']) == persisted
    other = float(samples['run_consume_seconds_sum{stage="wait"}'])
    assert persisted + other == pytest.approx(total, rel=1e-5)


async def test_consume_timing_preserves_group_boundaries_and_first_delta(
    monkeypatch: pytest.MonkeyPatch, fake_resolve: ResolveClient,
    execution_supervisor_boundary: ExecutionSupervisor,
) -> None:
    seed = await _seed_run()
    submission_id = await _record_submission(seed)
    submit = EventBatcher.submit_group
    groups: list[tuple[bool, ...]] = []

    class Source:
        async def run(self) -> AsyncIterator[ExecutorEvent]:
            yield ExecutorEvent("model.started", {}, group_id="g")
            yield ExecutorEvent("model.completed", {}, group_id="g", group_last=True)
            yield ExecutorEvent("tool.started", {}, group_id="pending", group_last=True)
            yield ExecutorEvent("message.delta", {"delta": "a"})
            yield ExecutorEvent("message.delta", {"delta": "b"})
            yield ExecutorEvent("model.completed", {}, seq=2)

    async def observe(batcher: EventBatcher, entries: Sequence[EventBatchEntry]) -> tuple[int, ...]:
        groups.append(tuple(entry.flush_now for entry in entries))
        return await submit(batcher, entries)

    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    monkeypatch.setattr(EventBatcher, "submit_group", observe)
    async with get_session_factory()() as session:
        service = RunService(
            session, fake_resolve, INSTANCE, NullPlatformSettingsClient(),
            supervisor=execution_supervisor_boundary,
        )
        try:
            result = await service._consume_executor(seed.run, submission_id, Source())
        finally:
            await close_event_batcher()
    assert result.final_text == "ab"
    assert groups == [(False, False), (False,), (True,), (False,)]
    assert [row.seq for row in await _rows(seed)] == [1, 2, 3, 4, 5]
    assert "run_persist_event_seconds_count 4" in metrics.render_metrics().splitlines()


async def test_event_batcher_aclose_fails_uncommitted_group_future(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()

    class _BlockingSessionContext:
        async def __aenter__(self) -> Any:
            entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *args: object) -> None:
            return None

    def factory() -> Callable[[], Any]:
        def session_provider() -> Any:
            return _BlockingSessionContext()

        return session_provider

    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    batcher = EventBatcher(factory, queue_size=1)  # type: ignore[arg-type]
    seed = await _seed_run()
    task = asyncio.create_task(batcher.submit_group((_entry(seed, "PENDING"),)))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    queued = asyncio.create_task(batcher.submit_group((_entry(seed, "QUEUED"),)))
    blocked = asyncio.create_task(batcher.submit_group((_entry(seed, "BLOCKED"),)))
    cancelled = asyncio.create_task(batcher.submit_group((_entry(seed, "CANCELLED"),)))
    await asyncio.sleep(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    await batcher.aclose()
    for pending in (task, queued, blocked):
        with pytest.raises(RuntimeError, match="closed"):
            await asyncio.wait_for(pending, timeout=2.0)
    samples = metrics.render_metrics().splitlines()
    assert 'event_batch_wait_seconds_count{status="failed"} 3' in samples
    assert 'event_batch_wait_seconds_count{status="cancelled"} 1' in samples
    assert "event_batch_enqueue_seconds_count 4" in samples
    assert "event_batch_queue_seconds_count 3" in samples
    assert "event_batch_flush_seconds_count 1" in samples


def _boundary_runner(
    seed: RunSeed, side_effect_rows: list[list[str]], model_call_rows: list[list[str]],
) -> AgentRunner:
    async def event_types() -> list[str]:
        rows = await _rows(seed)
        return [str(row.event_type) for row in rows]

    async def work(arguments: dict[str, object], *, call: ToolCall) -> ToolResult:
        del arguments, call
        side_effect_rows.append(await event_types())
        return ToolResult("worked")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="work",
            description="work",
            input_schema={"type": "object", "properties": {}},
            effect=ToolEffect.READ,
            handler=work,
        )
    )

    class Provider:
        def __init__(self) -> None:
            self.calls = 0

        async def complete(self, request: ModelRequest) -> ModelResponse:
            del request
            self.calls += 1
            model_call_rows.append(await event_types())
            if self.calls == 1:
                return ModelResponse(
                    content="",
                    finish_reason="tool_calls",
                    tool_calls=(ModelToolCall(id="call-1", name="work", arguments={}),),
                )
            return ModelResponse(content="done", finish_reason="stop")

    return AgentRunner(provider=Provider(), registry=registry, hooks=HookPipeline())


def _executor(
    runner: AgentRunner, drain: Callable[[Sequence[ExecutorEvent]], Awaitable[None]] | None = None,
) -> AgentRunnerExecutor:
    request = ExecutorRequest(
        agent=ResolvedAgent(
            id=uuid.uuid4(), key="event-group", revision=1, instructions="", runtime_config={}
        ),
        model=ResolvedModel(
            id=uuid.uuid4(),
            model_id="test",
            revision=1,
            protocol="OPENAI",
            base_url="http://localhost",
            params={},
        ),
        input_text="go",
        is_cancel_requested=_not_cancelled,
    )
    return AgentRunnerExecutor(runner=runner, request=request, persist_drained_events=drain)


async def _commit_boundary_groups(seed: RunSeed, runner: AgentRunner) -> list[list[str]]:
    executor = _executor(runner)
    batcher = EventBatcher(get_session_factory, max_batch=32)
    groups: list[list[str]] = []
    pending: list[ExecutorEvent] = []
    try:
        async for item in executor.run():
            if item.type == "runner.outcome":
                continue
            if item.group_id is not None:
                pending.append(item)
                if not item.group_last:
                    continue
                current = pending
                pending = []
                await batcher.submit_group(
                    tuple(
                        _entry(seed, event.type, event.data)
                        for event in current
                    )
                )
                groups.append([event.type for event in current])
            else:
                await batcher.submit_group((_entry(seed, item.type, item.data),))
                groups.append([item.type])
    finally:
        await batcher.aclose()

    return groups


async def test_executor_commits_boundary_groups_before_tool_and_next_model() -> None:
    seed = await _seed_run()
    side_effect_rows: list[list[str]] = []
    model_call_rows: list[list[str]] = []
    runner = _boundary_runner(seed, side_effect_rows, model_call_rows)
    groups = await _commit_boundary_groups(seed, runner)

    assert side_effect_rows, "工具副作用应已执行"
    pre_tool = side_effect_rows[0]
    assert ["model.completed", "assistant.turn", "tool.started"] == [
        item for item in pre_tool if item in {"model.completed", "assistant.turn", "tool.started"}
    ]
    assert "model.started" in model_call_rows[0]
    assert "tool.completed" in model_call_rows[1]
    assert "model.started" in model_call_rows[1]
    assert ["model.completed", "assistant.turn", "tool.started"] in groups
    assert ["tool.completed", "model.started"] in groups
    rows = await _rows(seed)
    payload = next(row.payload_json for row in rows if row.event_type == "tool.completed")
    assert "error_code" not in payload["outcome"]
    assert payload["outcome"]["outcome_known"] is True and payload["state"] == "COMPLETED"
    fact = ToolCompletedEvent.model_validate({
        k: v for k, v in payload.items() if k in ToolCompletedEvent.model_fields
    })
    assert fact.content == payload["preview"] == "worked" and fact.outcome.error_code is None
    assert [int(row.seq) for row in rows] == list(range(1, len(rows) + 1))
    async with get_session_factory()() as session:
        operations = await session.scalar(text("SELECT count(*) FROM runtime.tool_operation"))
    assert int(operations or 0) == 0, "同步工具不得新增 ToolOperation"


async def test_delta_is_committed_immediately_without_event_group_delay() -> None:
    seed = await _seed_run()
    batcher = EventBatcher(get_session_factory, max_batch=8)
    queue: asyncio.Queue[_QueuedGroup | None] = asyncio.Queue()
    request = ExecutorRequest(
        agent=ResolvedAgent(
            id=uuid.uuid4(), key="delta", revision=1, instructions="", runtime_config={}
        ),
        model=ResolvedModel(
            id=uuid.uuid4(),
            model_id="test",
            revision=1,
            protocol="OPENAI",
            base_url="http://localhost",
            params={},
        ),
        input_text="go",
        is_cancel_requested=_not_cancelled,
    )
    emitter = _ExecutorEventEmitter(
        queue=queue,
        window=DeltaWindow(flush_interval_sec=5.0, flush_bytes=65536, flush_first=True),
        request=request,
        model_trace=None,
    )

    async def consume() -> None:
        while True:
            item = await queue.get()
            assert item is not None
            await batcher.submit_group(tuple(_entry(seed, e.type, e.data) for e in item.events))
            item.committed.set_result(None)

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(emitter.on_model_started(ModelAttempt()), timeout=2.0)
        await asyncio.wait_for(emitter.on_delta("hello"), timeout=2.0)
        rows = await _rows(seed)
        assert [row.event_type for row in rows] == ["model.started", "message.delta"]
        assert rows[1].payload_json["delta"] == "hello"
    finally:
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        await batcher.aclose()


async def test_checkpoint_port_flushes_buffered_group_before_checkpoint() -> None:
    seed = await _seed_run()
    batcher = EventBatcher(get_session_factory, max_batch=8)
    queue: asyncio.Queue[_QueuedGroup | None] = asyncio.Queue()
    request = ExecutorRequest(
        agent=ResolvedAgent(
            id=uuid.uuid4(), key="checkpoint", revision=1, instructions="", runtime_config={}
        ),
        model=ResolvedModel(
            id=uuid.uuid4(),
            model_id="test",
            revision=1,
            protocol="OPENAI",
            base_url="http://localhost",
            params={},
        ),
        input_text="go",
        is_cancel_requested=_not_cancelled,
    )
    emitter = _ExecutorEventEmitter(
        queue=queue,
        window=DeltaWindow(flush_interval_sec=5.0, flush_bytes=65536, flush_first=True),
        request=request,
        model_trace=None,
    )

    async def consume() -> None:
        while True:
            item = await queue.get()
            assert item is not None
            await batcher.submit_group(tuple(_entry(seed, e.type, e.data) for e in item.events))
            item.committed.set_result(None)

    consumer = asyncio.create_task(consume())
    seen_before_checkpoint: list[str] = []

    class _InnerPort:
        async def drain_ready(self, cursor: int, limit: int) -> Any:
            raise AssertionError("not used")

        async def checkpoint(self, checkpoint: RunnerCheckpoint) -> None:
            del checkpoint
            seen_before_checkpoint.extend(row.event_type for row in await _rows(seed))

        async def try_wait(self, checkpoint: RunnerCheckpoint, *, assistant_text: str) -> Any:
            raise AssertionError("not used")

    port = _FlushableEventPort(_InnerPort())  # type: ignore[arg-type]
    port.set_flush(emitter.flush_group)
    try:
        attempt = ModelAttempt()
        await emitter.on_model_started(attempt)
        await emitter.on_model_completed(attempt)
        assert [row.event_type for row in await _rows(seed)] == ["model.started"]
        await port.checkpoint(RunnerCheckpoint())
        assert seen_before_checkpoint == ["model.started", "model.completed"]
    finally:
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        await batcher.aclose()


async def _not_cancelled() -> bool:
    return False


async def test_drained_tool_completed_event_persists_tool_call_fact() -> None:
    """外层消费者退出后，drainer 仍把已确认的工具完成事件写入 canonical_event。"""
    from muad_agent_core.tools import ToolConcurrency
    from muad_agent_runtime.application.run_service import STREAM_BUSINESS_TYPES

    seed = await _seed_run()
    batcher = EventBatcher(get_session_factory, max_batch=8)
    drained: list[str] = []
    persist_started = asyncio.Event()
    release_persist = asyncio.Event()

    async def persist_drained(events: Sequence[ExecutorEvent]) -> None:
        persist_started.set()
        await release_persist.wait()
        entries = tuple(
            EventBatchEntry(
                tenant_id=seed.tenant_id,
                conversation_id=seed.conversation_id,
                run_id=seed.run_id,
                identity=ExecutionIdentity(seed.tenant_id, seed.run_id, INSTANCE, 1),
                event_type=STREAM_BUSINESS_TYPES.get(event.type, event.type),
                payload=event.data,
                stream_type=event.type,
            )
            for event in events
        )
        await batcher.submit_group(entries)
        drained.extend(event.type for event in events)

    entered = asyncio.Event()
    cleaned = asyncio.Event()

    async def slow_work(arguments: dict[str, Any], *, call: Any) -> ToolResult:
        del arguments, call
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.02)
            cleaned.set()
            return ToolResult("confirmed-after-cancel")
        return ToolResult("unexpected")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="work",
            description="work",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=slow_work,
            concurrency=ToolConcurrency.PARALLEL_READ,
            resource_key=lambda arguments, name="work": name,
        )
    )

    class Provider:
        calls = 0

        async def complete(self, request: Any) -> ModelResponse:
            del request
            self.calls += 1
            return ModelResponse(
                content="",
                finish_reason="tool_calls",
                tool_calls=(ModelToolCall(id="call-drain", name="work", arguments={}),),
            )

    request = ExecutorRequest(
        agent=ResolvedAgent(
            id=uuid.uuid4(), key="drain-owner", revision=1, instructions="", runtime_config={}
        ),
        model=ResolvedModel(
            id=uuid.uuid4(),
            model_id="test",
            revision=1,
            protocol="OPENAI",
            base_url="http://localhost",
            params={},
        ),
        input_text="go",
        is_cancel_requested=_not_cancelled,
        persist_drained_events=persist_drained,
    )
    executor = AgentRunnerExecutor(
        runner=AgentRunner(provider=Provider(), registry=registry, hooks=HookPipeline()),
        request=request,
    )

    async def consume() -> None:
        async for _event in executor.run():
            pass

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), 1.0)
        consumer.cancel("consumer-stop")
        await asyncio.wait_for(persist_started.wait(), 1.0)
        release_persist.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consumer, 1.0)
        assert cleaned.is_set()
        assert "tool.completed" in drained
        rows = await _rows(seed)
        completed = [
            row
            for row in rows
            if row.event_type == "TOOL_CALL"
            and (row.payload_json or {}).get("state") == "COMPLETED"
        ]
        assert len(completed) == 1
        assert completed[0].stream_type == "tool.completed"
        payload = completed[0].payload_json or {}
        assert payload["tool_call_id"] == "call-drain"
        assert payload["status"] == "OK"
        assert payload["content"] == "confirmed-after-cancel"
    finally:
        await batcher.aclose()


async def test_close_mid_group_keeps_only_known_unsubmitted_completion() -> None:
    seed = await _seed_run()
    effects: list[list[str]] = []
    models: list[list[str]] = []
    drained: list[tuple[str, ...]] = []

    async def persist(events: Sequence[ExecutorEvent]) -> None:
        drained.append(tuple(e.type for e in events))

    stream = _executor(_boundary_runner(seed, effects, models), persist).run()
    async with asyncio.timeout(3):
        async for event in stream:
            if event.type == "tool.completed":
                assert not event.group_last
                break
        await stream.aclose()
    assert len(effects) == len(models) == 1
    assert drained == [("tool.completed",)]


@pytest.mark.parametrize("committed", [False, True])
async def test_missing_group_confirmation_never_dispatches_or_retries(
    monkeypatch: pytest.MonkeyPatch, fake_resolve: ResolveClient,
    execution_supervisor_boundary: ExecutionSupervisor, committed: bool,
) -> None:
    seed = await _seed_run()
    submission = await _record_submission(seed)
    effects: list[list[str]] = []
    models: list[list[str]] = []
    attempts: list[str] = []
    original = EventBatcher.submit_group

    async def submit(batcher: EventBatcher, entries: Sequence[EventBatchEntry]) -> tuple[int, ...]:
        if entries[-1].stream_type != "tool.started":
            return await original(batcher, entries)
        attempts.append("attempt")
        if committed:
            await original(batcher, entries)
        raise RuntimeError("ack lost")

    async def drain(events: Sequence[ExecutorEvent]) -> None:
        attempts.extend(e.type for e in events)

    monkeypatch.setattr(EventBatcher, "submit_group", submit)
    async with get_session_factory()() as session:
        service = RunService(session, fake_resolve, INSTANCE, NullPlatformSettingsClient(),
                             supervisor=execution_supervisor_boundary)
        executor = _executor(_boundary_runner(seed, effects, models), drain)
        try:
            async with asyncio.timeout(5):
                with pytest.raises(RuntimeError, match="ack lost"):
                    await service._consume_executor(seed.run, submission, executor)
        finally:
            await close_event_batcher()
    assert attempts == ["attempt"] and not effects and len(models) == 1
    assert sum(row.stream_type == "tool.started" for row in await _rows(seed)) == int(committed)


@pytest.mark.parametrize("next_id", [None, "other"])
async def test_unclosed_group_is_never_submitted(
    next_id: str | None, fake_resolve: ResolveClient, execution_supervisor_boundary: ExecutionSupervisor,
) -> None:
    seed = await _seed_run()
    submission = await _record_submission(seed)
    closed = asyncio.Event()

    class Source:
        async def run(self) -> AsyncIterator[ExecutorEvent]:
            try:
                yield ExecutorEvent("model.completed", {}, group_id="one")
                if next_id:
                    yield ExecutorEvent("tool.started", {}, group_id=next_id, group_last=True)
            finally:
                closed.set()

    async with get_session_factory()() as session:
        service = RunService(session, fake_resolve, INSTANCE, NullPlatformSettingsClient(),
                             supervisor=execution_supervisor_boundary)
        with pytest.raises(AppError) as stopped:
            await service._consume_executor(seed.run, submission, Source())
    assert stopped.value.code == ErrorCode.RUN_EVENT_PERSISTENCE_FAILED
    assert closed.is_set() and not await _rows(seed)
