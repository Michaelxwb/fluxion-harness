"""TASK-012: TaskEventBatcher group atomicity and TaskEventSink boundary flush semantics."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from muad_agent_core.agent import RunnerPersistenceError
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.model import ModelMessage, ModelRole, ModelToolCall
from muad_agent_core.model.attempts import ModelAttempt
from muad_agent_core.tools import (
    AssistantTurn,
    PreparedCall,
    ToolCall,
    ToolCompleted,
    not_applicable_outcome,
)
from muad_agent_worker.application.agentic.checkpoints import (
    TaskCheckpointStore,
    checkpoint_state,
)
from muad_agent_worker.application.agentic.events import TaskEventSink
from muad_agent_worker.application.agentic.model import ModelTarget
from muad_agent_worker.application.agentic.run import load_resume_state
from muad_agent_worker.application.agentic.snapshot import load_frozen_execution
from muad_agent_worker.application.execution_lease import AgenticLeaseLost, ExecutionIdentity
from muad_agent_worker.application.task_events import (
    EntityType,
    TaskEventBatcher,
    TaskEventLeaseLost,
    TaskEventSeed,
    TaskEventType,
)
from muad_agent_worker.infrastructure import db as worker_db
from muad_agent_worker.infrastructure.models.task import TaskExecution, TaskExecutionCheckpoint
from muad_contracts import TaskStatus, ToolRetrySafety
from sqlalchemy import event, func, select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from agent_worker.conftest import TenantContext
from agent_worker.helpers import capture_statements, fetch_events, persist_task
from agent_worker.test_scheduled_v2_agentic_adapter import insert_task
from agent_worker.test_worker_leases import _now_pg, _wait_for_task_lock_waiter


def _event_model() -> ModelTarget:
    return ModelTarget(uuid.uuid4(), "gpt-test", "OPENAI", {}, ())


pytestmark = pytest.mark.integration
WORKER = "worker-event-group"


async def _running_task(tenant: TenantContext) -> TaskExecution:
    now = datetime.now(UTC)
    return await persist_task(
        tenant,
        now=now,
        status=str(TaskStatus.RUNNING),
        lease_owner=WORKER,
        lease_epoch=1,
        lease_until=now + timedelta(minutes=10),
        started_at=now,
    )


def _seed(
    tenant: TenantContext,
    execution_id: uuid.UUID,
    event_type: TaskEventType = TaskEventType.MODEL_CALL,
    payload: dict[str, Any] | None = None,
) -> TaskEventSeed:
    return TaskEventSeed(
        tenant_id=tenant.tenant_id,
        entity_type=EntityType.EXECUTION,
        entity_id=execution_id,
        event_type=event_type,
        payload=payload or {"state": "STARTED"},
    )


def _prepared(call_id: str = "call-1") -> PreparedCall:
    return PreparedCall(
        call=ToolCall(call_id, "work", "work", {"value": 1}),
        args_hash="sha256:test",
        args_preview={},
        source="PLATFORM",
        tool_name="work",
        retry_safety=ToolRetrySafety.NON_RETRYABLE,
    )


async def _payloads(tenant: TenantContext, execution_id: uuid.UUID) -> list[dict[str, Any]]:
    return [dict(item.payload_json) for item in await fetch_events(tenant, execution_id)]


def _model_events(tenant: TenantContext, task: TaskExecution) -> tuple[TaskEventSeed, TaskEventSeed]:
    return (
        _seed(tenant, task.id, TaskEventType.MODEL_CALL, {"state": "STARTED"}),
        _seed(tenant, task.id, TaskEventType.MODEL_CALL, {"state": "COMPLETED"}),
    )


async def test_task_event_batcher_merges_ready_groups_with_continuous_seq_and_wake_dedupe(
    tenant: TenantContext,
) -> None:
    first = await _running_task(tenant)
    second = await _running_task(tenant)
    wakes: list[tuple[str, uuid.UUID]] = []

    async def wake(tenant_id: str, execution_id: uuid.UUID) -> None:
        wakes.append((tenant_id, execution_id))

    batcher = TaskEventBatcher(tenant.session_factory, wake=wake, max_batch=32)
    with capture_statements() as statements:
        group_first_a = batcher.submit_group(
            ExecutionIdentity.from_task(first),
            _model_events(tenant, first),
        )
        group_first_b = batcher.submit_group(
            ExecutionIdentity.from_task(first),
            (_seed(tenant, first.id, TaskEventType.CONTEXT_COMPACTED, {"layer": "x"}),),
        )
        group_second = batcher.submit_group(
            ExecutionIdentity.from_task(second),
            (_seed(tenant, second.id, TaskEventType.MODEL_CALL, {"state": "STARTED"}),),
        )
        first_a, first_b, second_result = await asyncio.gather(
            group_first_a, group_first_b, group_second
        )

    assert first_a == (1, 2)
    assert first_b == (3,)
    assert second_result == (1,)
    selects = [sql for sql in statements if "FROM task.task_execution" in sql and "FOR UPDATE" in sql]
    assert len(selects) == 1, "同批多 Execution 只发一次 TaskExecution 校验/锁查询"
    assert [int(row.seq) for row in await fetch_events(tenant, first.id)] == [1, 2, 3]
    assert [int(row.seq) for row in await fetch_events(tenant, second.id)] == [1]
    assert sorted(wakes) == sorted(
        [(tenant.tenant_id, first.id), (tenant.tenant_id, second.id)]
    )


async def _assert_insert_rollback(
    tenant: TenantContext, batcher: TaskEventBatcher, task: TaskExecution
) -> None:
    engine = worker_db.get_engine().sync_engine
    failed = False

    def blow_up(conn: object, cursor: object, statement: str, *_: object) -> None:
        nonlocal failed
        if not failed and "INSERT INTO task.task_event" in statement:
            failed = True
            raise RuntimeError("injected task_event insert failure")

    event.listen(engine, "before_cursor_execute", blow_up)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            await batcher.submit_group(
                ExecutionIdentity.from_task(task),
                _model_events(tenant, task),
            )
    finally:
        event.remove(engine, "before_cursor_execute", blow_up)
    assert await fetch_events(tenant, task.id) == []


async def test_task_event_batcher_rejects_lost_lease_and_rolls_back_group(
    tenant: TenantContext,
) -> None:
    task = await _running_task(tenant)
    batcher = TaskEventBatcher(tenant.session_factory)
    wrong_identity = ExecutionIdentity(
        tenant.tenant_id, task.id, "other-worker", 1
    )
    with pytest.raises(TaskEventLeaseLost):
        await batcher.submit_group(
            wrong_identity,
            _model_events(tenant, task),
        )
    assert await fetch_events(tenant, task.id) == []

    expired = await persist_task(
        tenant,
        status=str(TaskStatus.RUNNING),
        lease_owner=WORKER,
        lease_epoch=1,
        lease_until=datetime.now(UTC) - timedelta(seconds=1),
    )
    with pytest.raises(TaskEventLeaseLost):
        await batcher.submit_group(
            ExecutionIdentity.from_task(expired),
            (_seed(tenant, expired.id),),
        )
    assert await fetch_events(tenant, expired.id) == []

    task2 = await _running_task(tenant)
    await _assert_insert_rollback(tenant, batcher, task2)
    seqs = await batcher.submit_group(
        ExecutionIdentity.from_task(task2),
        _model_events(tenant, task2),
    )
    assert seqs == (1, 2)
    await batcher.aclose()
    with pytest.raises(RuntimeError, match="closed"):
        await batcher.submit_group(
            ExecutionIdentity.from_task(task2), (_seed(tenant, task2.id),)
        )


class _SpyBatcher(TaskEventBatcher):
    def __init__(self, tenant: TenantContext) -> None:
        super().__init__(tenant.session_factory)
        self.calls: list[list[TaskEventType]] = []

    async def submit_group(
        self, identity: ExecutionIdentity, events: Sequence[TaskEventSeed],
        *, checkpoint: Mapping[str, object] | None = None,
    ) -> tuple[int, ...]:
        assert checkpoint is None
        await asyncio.sleep(0)
        batch = [seed.event_type for seed in events]
        self.calls.append(batch)
        start = len(self.calls) * 10
        return tuple(range(start, start + len(batch)))


async def test_task_event_sink_flushes_groups_at_side_effect_boundaries(tenant: TenantContext) -> None:
    task = await _running_task(tenant)
    spy = _SpyBatcher(tenant)
    calls = spy.calls
    sink = TaskEventSink(
        tenant.session_factory,
        identity=ExecutionIdentity.from_task(task),
        model=_event_model(), deadline_at=datetime.now(UTC),
        batcher=spy,
    )
    attempt = ModelAttempt()
    await sink.on_model_started(attempt)
    assert calls == [[TaskEventType.MODEL_CALL]]

    await sink.on_model_completed(attempt)
    await sink.on_assistant_turn(
        AssistantTurn(
            ModelMessage(
                role=ModelRole.ASSISTANT,
                content="",
                tool_calls=(ModelToolCall("call-1", "work", {"value": 1}),),
            ),
            (ToolCall("call-1", "work", "work", {"value": 1}),),
        )
    )
    assert len(calls) == 1, "model.completed/assistant.turn 在工具前随 tool.started 成组提交"
    await sink.on_tool_prepared(_prepared())
    assert calls[1] == [
        TaskEventType.MODEL_CALL,
        TaskEventType.ASSISTANT_TURN,
        TaskEventType.TOOL_CALL,
    ]

    await sink.on_tool_completed(
        ToolCompleted("call-1", "work", "SUCCEEDED", not_applicable_outcome(), "ok")
    )
    assert len(calls) == 2, "tool.completed 缓冲到下一模型调用边界"
    attempt = ModelAttempt()
    await sink.on_model_started(attempt)
    assert calls[2] == [TaskEventType.TOOL_CALL, TaskEventType.MODEL_CALL]

    await sink.on_model_completed(attempt)
    await sink.flush()
    assert calls[3] == [TaskEventType.MODEL_CALL]


def _boundary(tenant: TenantContext, task: TaskExecution) -> tuple[TaskEventSink, TaskCheckpointStore]:
    identity = ExecutionIdentity.from_task(task)
    sink = TaskEventSink(
        tenant.session_factory, identity=identity, model=_event_model(), deadline_at=task.deadline_at,
    )
    return sink, TaskCheckpointStore(tenant.session_factory, identity, events=sink)


async def _checkpoints(tenant: TenantContext, task: TaskExecution) -> list[TaskExecutionCheckpoint]:
    async with tenant.session_factory() as session:
        return list(await session.scalars(select(TaskExecutionCheckpoint).where(
            TaskExecutionCheckpoint.tenant_id == task.tenant_id,
            TaskExecutionCheckpoint.execution_id == task.id,
        ).order_by(TaskExecutionCheckpoint.checkpoint_no)))


async def test_completion_and_checkpoint_use_one_lock_and_commit(tenant: TenantContext) -> None:
    task = await _running_task(tenant)
    sink, store = _boundary(tenant, task)
    attempt = ModelAttempt()
    await sink.on_model_started(attempt)
    await sink.on_model_completed(attempt)
    assert len(await fetch_events(tenant, task.id)) == 1
    progress = RunnerCheckpoint(turns=1, input_tokens=7, call_attempt_id=attempt.call_attempt_id)
    commits: list[Connection] = []
    engine = worker_db.get_engine().sync_engine
    record = commits.append
    event.listen(engine, "commit", record)
    try:
        with capture_statements() as statements:
            await store.persist(progress)
    finally:
        event.remove(engine, "commit", record)
    assert len(commits) == 1
    assert sum("FOR UPDATE" in sql for sql in statements) == 1
    assert [sql.split()[2] for sql in statements if sql.startswith("INSERT")] == [
        "task.task_event", "task.task_execution_checkpoint",
    ]
    with capture_statements() as empty:
        await store.persist(RunnerCheckpoint(turns=2))
    assert len(empty) == 2 and all("task.task_event" not in sql for sql in empty)
    rows = await fetch_events(tenant, task.id)
    assert [row.payload_json["state"] for row in rows] == ["STARTED", "COMPLETED"]
    assert [row.seq for row in rows] == [1, 2] and {row.trace_id for row in rows} == {task.trace_id}
    checkpoints = await _checkpoints(tenant, task)
    assert [entry.checkpoint_no for entry in checkpoints] == [1, 2]
    assert checkpoints[0].state_json == checkpoint_state(progress)


@pytest.mark.parametrize("table", ["task_event", "task_execution_checkpoint"])
async def test_completion_write_failure_cannot_flush_half_a_turn(
    tenant: TenantContext, table: str,
) -> None:
    task = await insert_task(tenant)
    sink, store = _boundary(tenant, task)
    call = _prepared().call
    await sink.on_assistant_turn(AssistantTurn(
        ModelMessage(role=ModelRole.ASSISTANT, content="", tool_calls=(
            ModelToolCall(call.call_id, call.name, call.arguments),
        )), (call,),
    ))
    await sink.on_tool_prepared(_prepared())
    await sink.on_tool_completed(ToolCompleted("call-1", "work", "SUCCEEDED", not_applicable_outcome(), "ok"))
    engine = worker_db.get_engine().sync_engine

    def fail(_conn: object, _cursor: object, sql: str, *_rest: object) -> None:
        if sql.startswith(f"INSERT INTO task.{table} "):
            raise RuntimeError("injected boundary failure")

    event.listen(engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(RunnerPersistenceError) as failure:
            await store.persist(RunnerCheckpoint(turns=1, tool_calls=1))
        assert "injected boundary failure" in str(failure.value.__cause__)
    finally:
        event.remove(engine, "before_cursor_execute", fail)
    with pytest.raises(RunnerPersistenceError):
        await sink.flush()
    with pytest.raises(RunnerPersistenceError):
        await sink.on_model_started(ModelAttempt())
    assert not await _checkpoints(tenant, task)
    assert [row.event_type for row in await fetch_events(tenant, task.id)] == ["ASSISTANT_TURN", "TOOL_CALL"]
    resume = await load_resume_state(tenant.session_factory, load_frozen_execution(task), operations=None)
    assert resume and resume.checkpoint.used_call_ids == {"call-1"}
    assert resume.checkpoint.tool_calls == 1
    assert resume.checkpoint.failure_state and resume.checkpoint.failure_state["unknown_write_targets"]


async def test_checkpoint_confirmation_loss_recovers_original_attempt_without_resubmission(
    tenant: TenantContext,
) -> None:
    task = await insert_task(tenant)
    sink, store = _boundary(tenant, task)
    attempt = ModelAttempt()
    await sink.on_model_started(attempt)
    attempt.confirm("SUCCEEDED")
    await sink.on_model_completed(attempt)
    await sink.on_assistant_turn(AssistantTurn(
        ModelMessage(role=ModelRole.ASSISTANT, content="done"), call_attempt_id=attempt.call_attempt_id,
    ))
    progress = RunnerCheckpoint(turns=1, call_attempt_id=attempt.call_attempt_id)

    def lose_ack(_session: Session) -> None:
        raise RuntimeError("lost commit acknowledgement")

    event.listen(Session, "after_commit", lose_ack)
    try:
        with pytest.raises(RunnerPersistenceError) as failure:
            await store.persist(progress)
        assert "lost commit acknowledgement" in str(failure.value.__cause__)
    finally:
        event.remove(Session, "after_commit", lose_ack)
    with pytest.raises(RunnerPersistenceError):
        await sink.flush()
    with pytest.raises(RunnerPersistenceError):
        await store.persist(progress)
    assert [entry.state_json for entry in await _checkpoints(tenant, task)] == [checkpoint_state(progress)]
    assert [row.seq for row in await fetch_events(tenant, task.id)] == [1, 2, 3]
    resume = await load_resume_state(tenant.session_factory, load_frozen_execution(task), operations=None)
    assert resume and resume.checkpoint.call_attempt_id == attempt.call_attempt_id
    assert resume.checkpoint.model_retry is None


async def test_completion_rejects_wrong_execution(tenant: TenantContext) -> None:
    task, other = await _running_task(tenant), await _running_task(tenant)
    sink, _ = _boundary(tenant, task)
    await sink.on_model_completed(ModelAttempt())
    with pytest.raises(ValueError):
        store = TaskCheckpointStore(tenant.session_factory, ExecutionIdentity.from_task(other), events=sink)
        await store.persist(RunnerCheckpoint(turns=1))
    for row in (task, other):
        assert not await fetch_events(tenant, row.id) and not await _checkpoints(tenant, row)


async def test_task_event_batcher_close_fails_uncommitted_group_future() -> None:
    entered = asyncio.Event()

    class _BlockingSessionContext:
        async def __aenter__(self) -> Any:
            entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *args: object) -> None:
            return None

    def factory() -> Any:
        def provider() -> Any:
            return _BlockingSessionContext()

        return provider

    batcher = TaskEventBatcher(factory)
    tenant_id = "close-tenant"
    execution_id = uuid.uuid4()
    seed = TaskEventSeed(
        tenant_id=tenant_id,
        entity_type=EntityType.EXECUTION,
        entity_id=execution_id,
        event_type=TaskEventType.MODEL_CALL,
        payload={"state": "STARTED"},
    )
    identity = ExecutionIdentity(tenant_id, execution_id, WORKER, 1)
    task = asyncio.create_task(batcher.submit_group(identity, (seed,)))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    await batcher.aclose()
    with pytest.raises(RuntimeError, match="closed"):
        await asyncio.wait_for(task, timeout=2.0)


async def test_sink_unknown_commit_blocks_later_dispatch_and_cleanup_replay(tenant: TenantContext) -> None:
    task = await _running_task(tenant)
    batcher = TaskEventBatcher(tenant.session_factory)
    real = batcher.submit_group
    calls = 0

    async def lose_ack(
        identity: ExecutionIdentity, events: Sequence[TaskEventSeed],
        *, checkpoint: Mapping[str, object] | None = None,
    ) -> tuple[int, ...]:
        nonlocal calls
        calls += 1
        await real(identity, events, checkpoint=checkpoint)
        raise RuntimeError("confirmation lost")

    batcher.submit_group = lose_ack  # type: ignore[method-assign]
    sink = TaskEventSink(tenant.session_factory, identity=ExecutionIdentity.from_task(task),
                         model=_event_model(), deadline_at=datetime.now(UTC), batcher=batcher)
    await sink.on_model_completed(ModelAttempt())
    with pytest.raises(RunnerPersistenceError):
        await sink.on_tool_prepared(_prepared())
    with pytest.raises(RunnerPersistenceError):
        await sink.on_tool_prepared(_prepared("other"))
    with pytest.raises(RunnerPersistenceError):
        await sink.flush()
    assert calls == 1 and len(await fetch_events(tenant, task.id)) == 2


@pytest.mark.parametrize("expiry", ["lease_until", "deadline_at"])
async def test_entire_event_batch_is_locked_before_its_clock_and_seq_floor(
    tenant: TenantContext, expiry: str,
) -> None:
    """第一行先锁住，第二行阻塞到第一行失效。只有第二组有权准备工具。"""
    first, last = sorted([await _running_task(tenant), await _running_task(tenant)], key=lambda task: task.id)
    cutoff = await _now_pg(tenant) + timedelta(seconds=1)
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            update(TaskExecution).where(TaskExecution.id == first.id).values({expiry: cutoff})
        )
    batcher = TaskEventBatcher(tenant.session_factory)
    sinks = [
        TaskEventSink(
            tenant.session_factory, identity=ExecutionIdentity.from_task(task),
            model=_event_model(), deadline_at=datetime.now(UTC), batcher=batcher,
        )
        for task in (first, last)
    ]
    async with tenant.session_factory() as holder, holder.begin():
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        await holder.execute(select(TaskExecution.id).where(TaskExecution.id == last.id).with_for_update())
        writing = asyncio.gather(
            *(sink.on_tool_prepared(_prepared()) for sink in sinks), return_exceptions=True,
        )
        await _wait_for_task_lock_waiter(tenant, holder_pid=pid)
        assert not writing.done()
        while await _now_pg(tenant) < cutoff:
            await asyncio.sleep(0.05)
    first_result, last_result = await asyncio.wait_for(writing, timeout=3)
    await batcher.aclose()
    assert isinstance(first_result, AgenticLeaseLost) and last_result is None
    assert not await fetch_events(tenant, first.id)
    assert [fact.seq for fact in await fetch_events(tenant, last.id)] == [1]


@pytest.mark.parametrize("expiry", ["lease_until", "deadline_at"])
@pytest.mark.parametrize("pending", [False, True])
async def test_checkpoint_rechecks_expiry_after_lock(
    tenant: TenantContext, expiry: str, pending: bool,
) -> None:
    task = await _running_task(tenant)
    cutoff = await _now_pg(tenant) + timedelta(seconds=1)
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            update(TaskExecution).where(TaskExecution.id == task.id).values({expiry: cutoff})
        )
    sink, store = _boundary(tenant, task)
    if pending:
        await sink.on_model_completed(ModelAttempt())
    async with tenant.session_factory() as holder, holder.begin():
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        await holder.execute(select(TaskExecution.id).where(TaskExecution.id == task.id).with_for_update())
        writing = asyncio.create_task(store.persist(RunnerCheckpoint(turns=1)))
        await _wait_for_task_lock_waiter(tenant, holder_pid=pid)
        assert not writing.done()
        while await _now_pg(tenant) < cutoff:
            await asyncio.sleep(0.05)
    with pytest.raises(AgenticLeaseLost):
        await asyncio.wait_for(writing, timeout=3)
    assert not await fetch_events(tenant, task.id)
    async with tenant.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(TaskExecutionCheckpoint).where(
            TaskExecutionCheckpoint.tenant_id == tenant.tenant_id,
            TaskExecutionCheckpoint.execution_id == task.id,
        )) == 0


@pytest.mark.parametrize("change", [{"lease_epoch": 2}, {"cancel_requested": True}])
async def test_prepared_and_checkpoint_refuse_stale_ownership(
    tenant: TenantContext, change: dict[str, int | bool],
) -> None:
    task = await _running_task(tenant)
    identity = ExecutionIdentity.from_task(task)
    async with tenant.session_factory() as session, session.begin():
        await session.execute(update(TaskExecution).where(TaskExecution.id == task.id).values(change))
    sink = TaskEventSink(
        tenant.session_factory, identity=identity, model=_event_model(), deadline_at=datetime.now(UTC),
    )
    with pytest.raises(AgenticLeaseLost):
        await sink.on_tool_prepared(_prepared())
    summary_sink = TaskEventSink(
        tenant.session_factory, identity=identity, model=_event_model(),
        summary=_event_model(), deadline_at=task.deadline_at,
    )
    with pytest.raises(AgenticLeaseLost):
        await summary_sink.on_model_started(ModelAttempt(purpose="SUMMARY"))
    with pytest.raises(AgenticLeaseLost):
        await summary_sink.on_model_started(ModelAttempt())
    with pytest.raises(AgenticLeaseLost):
        await TaskCheckpointStore(tenant.session_factory, identity).persist(RunnerCheckpoint())
    sink, store = _boundary(tenant, task)
    await sink.on_model_completed(ModelAttempt())
    with pytest.raises(AgenticLeaseLost):
        await store.persist(RunnerCheckpoint(turns=1))
    assert not await _checkpoints(tenant, task)
    assert not await fetch_events(tenant, task.id)


async def test_concurrent_completion_groups_share_source_and_allocate_checkpoint_numbers(
    tenant: TenantContext,
) -> None:
    task = await _running_task(tenant)
    identity = ExecutionIdentity.from_task(task)
    batcher = TaskEventBatcher(tenant.session_factory)
    sinks = [TaskEventSink(
        tenant.session_factory, identity=identity, model=_event_model(),
        deadline_at=task.deadline_at, batcher=batcher,
    ) for _ in range(2)]
    for sink in sinks:
        await sink.on_model_completed(ModelAttempt())
    stores = [TaskCheckpointStore(tenant.session_factory, identity, events=sink) for sink in sinks]
    with capture_statements() as statements:
        await asyncio.gather(*(store.persist(RunnerCheckpoint(turns=i)) for i, store in enumerate(stores, 1)))
    assert sum("FOR UPDATE" in sql for sql in statements) == 1
    assert [row.seq for row in await fetch_events(tenant, task.id)] == [1, 2]
    assert [(c.checkpoint_no, c.state_json["turns"]) for c in await _checkpoints(tenant, task)] == [
        (1, 1), (2, 2),
    ]


async def test_interrupted_checkpoint_cannot_replay_or_strand_a_second_group(
    tenant: TenantContext,
) -> None:
    task, queued = await _running_task(tenant), await _running_task(tenant)
    batcher = TaskEventBatcher(tenant.session_factory)
    identity = ExecutionIdentity.from_task(task)
    sink = TaskEventSink(
        tenant.session_factory, identity=identity, model=_event_model(),
        deadline_at=task.deadline_at, batcher=batcher,
    )
    store = TaskCheckpointStore(tenant.session_factory, identity, events=sink)
    await sink.on_model_completed(ModelAttempt())
    async with tenant.session_factory.begin() as holder:
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        await holder.execute(select(TaskExecution.id).where(TaskExecution.id == task.id).with_for_update())
        writing = asyncio.create_task(store.persist(RunnerCheckpoint(turns=1)))
        await _wait_for_task_lock_waiter(tenant, holder_pid=pid)
        following = asyncio.create_task(batcher.submit_group(
            ExecutionIdentity.from_task(queued), [_seed(tenant, queued.id)],
        ))
        await asyncio.sleep(0)
        writing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(writing, timeout=4)
        with pytest.raises(RuntimeError, match="interrupted"):
            await asyncio.wait_for(following, timeout=4)
    with pytest.raises(RunnerPersistenceError):
        await sink.flush()
    assert not await _checkpoints(tenant, task)
    assert not await fetch_events(tenant, task.id)
    assert not await fetch_events(tenant, queued.id)
    assert await batcher.submit_group(ExecutionIdentity.from_task(queued), [_seed(tenant, queued.id)]) == (1,)


async def test_resume_reads_one_snapshot_with_only_the_latest_checkpoint(
    tenant: TenantContext,
) -> None:
    task = await insert_task(tenant)
    frozen = load_frozen_execution(task)
    sink, store = _boundary(tenant, task)

    async def read(expected: int | None) -> None:
        with capture_statements() as statements:
            state = await load_resume_state(tenant.session_factory, frozen, operations=None)
        assert len(statements) == 1
        assert "task.task_execution_checkpoint" in statements[0] and "task.task_event" in statements[0]
        assert "execution_snapshot_json" not in statements[0] and "trace_id" not in statements[0]
        if expected is None:
            assert state is None
        else:
            assert state and state.checkpoint.turns == expected
            assert state.checkpoint.model_retry is None

    await read(None)
    await store.persist(RunnerCheckpoint(turns=1))
    await read(1)
    attempt = ModelAttempt()
    await sink.on_model_started(attempt)
    attempt.confirm("SUCCEEDED")
    await sink.on_model_completed(attempt)
    await sink.on_assistant_turn(AssistantTurn(
        ModelMessage(role=ModelRole.ASSISTANT, content="done"), call_attempt_id=attempt.call_attempt_id,
    ))
    await store.persist(RunnerCheckpoint(turns=2, call_attempt_id=attempt.call_attempt_id))
    await read(2)


@pytest.mark.parametrize("mixed", [False, True])
async def test_summary_insert_failure_only_closes_mixed_event_sink(
    tenant: TenantContext, mixed: bool,
) -> None:
    from muad_agent_core.model.attempts import model_events
    from muad_agent_worker.application.agentic.compaction import SummaryGenerator

    from tests.kernel_adapter_contract import ScriptedModelProvider

    task = await _running_task(tenant)
    sink = TaskEventSink(
        tenant.session_factory, identity=ExecutionIdentity.from_task(task), deadline_at=task.deadline_at,
        model=_event_model(), summary=_event_model(),
    )
    if mixed:
        await sink.on_model_completed(ModelAttempt())
    engine = worker_db.get_engine().sync_engine

    def reject_insert(conn: object, cursor: object, statement: str, *_: object) -> None:
        if "INSERT INTO task.task_event" in statement:
            raise RuntimeError("injected task_event insert failure")

    event.listen(engine, "before_cursor_execute", reject_insert)
    try:
        with model_events(sink.on_model_started, sink.on_model_completed, False):
            summary = SummaryGenerator(ScriptedModelProvider([]), model_name="test")
            assert await summary(()) is None
    finally:
        event.remove(engine, "before_cursor_execute", reject_insert)
    if mixed:
        with pytest.raises(RunnerPersistenceError, match="closed"):
            await sink.on_model_started(ModelAttempt())
        assert not await fetch_events(tenant, task.id)
    else:
        await sink.on_model_started(ModelAttempt())
        assert [row.payload_json["purpose"] for row in await fetch_events(tenant, task.id)] == ["MAIN"]
