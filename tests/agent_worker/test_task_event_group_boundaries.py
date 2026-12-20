"""TASK-012: TaskEventBatcher group atomicity and TaskEventSink boundary flush semantics."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.model import ModelMessage, ModelRole, ModelToolCall
from muad_agent_core.tools import (
    AssistantTurn,
    PreparedCall,
    ToolCall,
    ToolCompleted,
    not_applicable_outcome,
)
from muad_agent_worker.application.agentic.checkpoints import (
    ExecutionIdentity,
    TaskCheckpointStore,
)
from muad_agent_worker.application.agentic.events import TaskEventSink
from muad_agent_worker.application.task_events import (
    EntityType,
    TaskEventBatcher,
    TaskEventLeaseLost,
    TaskEventSeed,
    TaskEventType,
)
from muad_agent_worker.infrastructure import db as worker_db
from muad_agent_worker.infrastructure.models.task import TaskExecution
from muad_contracts import TaskStatus, ToolRetrySafety
from sqlalchemy import event, text
from sqlalchemy.engine import Connection, ExecutionContext

from agent_worker.conftest import TenantContext
from agent_worker.helpers import fetch_events, persist_task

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


async def test_task_event_batcher_merges_ready_groups_with_continuous_seq_and_wake_dedupe(
    tenant: TenantContext,
) -> None:
    first = await _running_task(tenant)
    second = await _running_task(tenant)
    wakes: list[tuple[str, uuid.UUID]] = []

    async def wake(tenant_id: str, execution_id: uuid.UUID) -> None:
        wakes.append((tenant_id, execution_id))

    batcher = TaskEventBatcher(tenant.session_factory, wake=wake, max_batch=32)
    engine = worker_db.get_engine().sync_engine
    selects = [0]

    def listener(
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        del conn, cursor, parameters, context, executemany
        if "FROM task.task_execution" in statement and "FOR UPDATE" in statement:
            selects[0] += 1

    event.listen(engine, "before_cursor_execute", listener)
    try:
        group_first_a = batcher.submit_group(
            tenant.tenant_id,
            first.id,
            (
                _seed(tenant, first.id, TaskEventType.MODEL_CALL, {"state": "STARTED"}),
                _seed(tenant, first.id, TaskEventType.MODEL_CALL, {"state": "COMPLETED"}),
            ),
        )
        group_first_b = batcher.submit_group(
            tenant.tenant_id,
            first.id,
            (_seed(tenant, first.id, TaskEventType.CONTEXT_COMPACTED, {"layer": "x"}),),
        )
        group_second = batcher.submit_group(
            tenant.tenant_id,
            second.id,
            (_seed(tenant, second.id, TaskEventType.MODEL_CALL, {"state": "STARTED"}),),
        )
        first_a, first_b, second_result = await asyncio.gather(
            group_first_a, group_first_b, group_second
        )
    finally:
        event.remove(engine, "before_cursor_execute", listener)

    assert first_a == (1, 2)
    assert first_b == (3,)
    assert second_result == (1,)
    assert selects[0] == 1, "同批多 Execution 只发一次 TaskExecution 校验/锁查询"
    assert [int(row.seq) for row in await fetch_events(tenant, first.id)] == [1, 2, 3]
    assert [int(row.seq) for row in await fetch_events(tenant, second.id)] == [1]
    assert sorted(wakes) == sorted(
        [(tenant.tenant_id, first.id), (tenant.tenant_id, second.id)]
    )


async def test_task_event_batcher_rejects_lost_lease_and_rolls_back_group(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = await _running_task(tenant)
    batcher = TaskEventBatcher(tenant.session_factory)
    wrong_identity = ExecutionIdentity(
        tenant.tenant_id, task.id, "other-worker", 1
    )
    with pytest.raises(TaskEventLeaseLost):
        await batcher.submit_group(
            tenant.tenant_id,
            task.id,
            (
                _seed(tenant, task.id, TaskEventType.MODEL_CALL, {"state": "STARTED"}),
                _seed(tenant, task.id, TaskEventType.MODEL_CALL, {"state": "COMPLETED"}),
            ),
            identity=wrong_identity,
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
            tenant.tenant_id,
            expired.id,
            (_seed(tenant, expired.id),),
        )
    assert await fetch_events(tenant, expired.id) == []

    task2 = await _running_task(tenant)
    engine = worker_db.get_engine().sync_engine
    failed = {"done": False}

    def blow_up(
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        del conn, cursor, parameters, context, executemany
        if not failed["done"] and "INSERT INTO task.task_event" in statement:
            failed["done"] = True
            raise RuntimeError("injected task_event insert failure")

    event.listen(engine, "before_cursor_execute", blow_up)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            await batcher.submit_group(
                tenant.tenant_id,
                task2.id,
                (
                    _seed(tenant, task2.id, TaskEventType.MODEL_CALL, {"state": "STARTED"}),
                    _seed(tenant, task2.id, TaskEventType.MODEL_CALL, {"state": "COMPLETED"}),
                ),
            )
    finally:
        event.remove(engine, "before_cursor_execute", blow_up)
    assert await fetch_events(tenant, task2.id) == []
    seqs = await batcher.submit_group(
        tenant.tenant_id,
        task2.id,
        (
            _seed(tenant, task2.id, TaskEventType.MODEL_CALL, {"state": "STARTED"}),
            _seed(tenant, task2.id, TaskEventType.MODEL_CALL, {"state": "COMPLETED"}),
        ),
    )
    assert seqs == (1, 2)
    await batcher.aclose()
    with pytest.raises(RuntimeError, match="closed"):
        await batcher.submit_group(
            tenant.tenant_id, task2.id, (_seed(tenant, task2.id),)
        )


async def test_task_event_sink_flushes_groups_at_side_effect_boundaries(
    tenant: TenantContext,
) -> None:
    task = await _running_task(tenant)
    calls: list[list[TaskEventType]] = []

    class SpyBatcher:
        async def submit_group(
            self,
            tenant_id: str,
            execution_id: uuid.UUID,
            events: Any,
            *,
            identity: Any | None = None,
        ) -> tuple[int, ...]:
            del tenant_id, execution_id, identity
            await asyncio.sleep(0)
            batch = [seed.event_type for seed in events]
            calls.append(batch)
            start = len(calls)
            return tuple(range(start * 10, start * 10 + len(batch)))

    sink = TaskEventSink(
        tenant.session_factory,
        tenant_id=tenant.tenant_id,
        execution_id=task.id,
        model_id="gpt-test",
        batcher=SpyBatcher(),  # type: ignore[arg-type]
    )
    await sink.on_model_started()
    assert calls == [[TaskEventType.MODEL_CALL]]

    await sink.on_model_completed()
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
    await sink.on_model_started()
    assert calls[2] == [TaskEventType.TOOL_CALL, TaskEventType.MODEL_CALL]

    await sink.on_model_completed()
    await sink.flush()
    assert calls[3] == [TaskEventType.MODEL_CALL]


async def test_task_event_sink_and_checkpoint_flush_order_on_real_pg(
    tenant: TenantContext,
) -> None:
    task = await _running_task(tenant)
    identity = ExecutionIdentity(tenant.tenant_id, task.id, WORKER, 1)
    batcher = TaskEventBatcher(tenant.session_factory)
    sink = TaskEventSink(
        tenant.session_factory,
        tenant_id=tenant.tenant_id,
        execution_id=task.id,
        model_id="gpt-test",
        batcher=batcher,
        identity=identity,
    )
    store = TaskCheckpointStore(
        tenant.session_factory, identity, before_persist=sink.flush
    )
    await sink.on_model_started()
    await sink.on_model_completed()
    assert len(await fetch_events(tenant, task.id)) == 1

    engine = worker_db.get_engine().sync_engine
    order: list[str] = []

    def listener(
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        del conn, cursor, parameters, context, executemany
        if "INSERT INTO task.task_event" in statement:
            order.append("event")
        elif "INSERT INTO task.task_execution_checkpoint" in statement:
            order.append("checkpoint")

    event.listen(engine, "before_cursor_execute", listener)
    try:
        await store.persist(RunnerCheckpoint(turns=1))
    finally:
        event.remove(engine, "before_cursor_execute", listener)
        await batcher.aclose()

    assert order == ["event", "checkpoint"], "checkpoint 前必须先 flush 事件组"
    rows = await fetch_events(tenant, task.id)
    assert [row.payload_json["state"] for row in rows] == ["STARTED", "COMPLETED"]
    assert [int(row.seq) for row in rows] == [1, 2]
    async with tenant.session_factory() as session:
        checkpoints = await session.scalar(
            text(
                "SELECT count(*) FROM task.task_execution_checkpoint"
                " WHERE execution_id = :id"
            ),
            {"id": task.id},
        )
    assert int(checkpoints or 0) == 1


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
    task = asyncio.create_task(batcher.submit_group(tenant_id, execution_id, (seed,)))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    await batcher.aclose()
    with pytest.raises(RuntimeError, match="closed"):
        await asyncio.wait_for(task, timeout=2.0)
