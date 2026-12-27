"""TASK-002: every Run-owned root with an operation publishes its terminal result."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest
from muad_agent_worker.application.result_repair import repair_result
from muad_agent_worker.application.schedule_retention import ScheduleRetentionService
from muad_agent_worker.application.task_cancel import cancel_children
from muad_agent_worker.application.task_events import EntityType, TaskEventType, append_event
from muad_agent_worker.application.terminal_tasks import TerminalChange, write_terminal
from muad_agent_worker.infrastructure.models.runtime_operations import RuntimeResultOutbox
from muad_agent_worker.infrastructure.models.task import TaskEvent, TaskExecution
from muad_agent_worker.worker.async_sweep import AsyncResultSweeper
from muad_agent_worker.worker.service import WorkerLoop
from muad_contracts import (
    CompletionMode,
    ControlOutboxStatus,
    TerminalStatus,
    ToolResultRequest,
    canonical_json,
)
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from agent_worker.conftest import TenantContext
from agent_worker.helpers import capture_statements, fetch_events, fetch_task, persist_task
from agent_worker.test_scheduled_v2_async_resume import MemoryOperations
from tests.async_tool_helpers import seed_operation

pytestmark = pytest.mark.integration


async def _outbox_count(factory, task_id) -> int:
    async with factory() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(RuntimeResultOutbox)
                .where(RuntimeResultOutbox.task_id == task_id)
            )
            or 0
        )


@pytest.mark.parametrize("mode", [CompletionMode.JOIN, CompletionMode.DETACH])
async def test_run_root_publishes_regardless_of_completion_mode(async_tool_database, mode) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    task, _, _ = await seed_operation(factory, mode=mode)

    async with factory() as session, session.begin():
        assert await write_terminal(
            session,
            task,
            TerminalChange(status=TerminalStatus.COMPLETED, result={"ok": True}),
            datetime.now(UTC),
        )

    assert await _outbox_count(factory, task.id) == 1


async def test_scheduled_task_does_not_publish_to_runtime(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    task, _, _ = await seed_operation(factory, mode=CompletionMode.JOIN)
    async with factory() as session, session.begin():
        await session.execute(
            update(TaskExecution)
            .where(TaskExecution.id == task.id)
            .values(source_run_id=None, source_operation_id=None, schedule_id=None)
        )
        await session.flush()
        stored = await session.get(TaskExecution, task.id)
        assert stored is not None

    async with factory() as session, session.begin():
        assert await write_terminal(
            session,
            stored,
            TerminalChange(status=TerminalStatus.COMPLETED, result={"ok": True}),
            datetime.now(UTC),
        )

    assert await _outbox_count(factory, task.id) == 0


async def test_run_task_without_operation_does_not_publish(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    task, _, _ = await seed_operation(factory, mode=CompletionMode.DETACH)
    async with factory() as session, session.begin():
        await session.execute(
            update(TaskExecution)
            .where(TaskExecution.id == task.id)
            .values(source_operation_id=None)
        )
        await session.flush()
        stored = await session.get(TaskExecution, task.id)
        assert stored is not None

    async with factory() as session, session.begin():
        assert await write_terminal(
            session,
            stored,
            TerminalChange(status=TerminalStatus.COMPLETED, result={"ok": True}),
            datetime.now(UTC),
        )

    assert await _outbox_count(factory, task.id) == 0


async def _child(tenant: TenantContext, parent: TaskExecution, key: str) -> TaskExecution:
    return await persist_task(
        tenant, parent_id=parent.id, root_id=parent.id, item_key=key,
        agent_id=parent.agent_id, actor_user_id=parent.actor_user_id, source_operation_id=uuid4(),
        source_tool_call_id=key, completion_mode=CompletionMode.JOIN,
    )


async def _outbox(tenant: TenantContext, task_id: UUID) -> RuntimeResultOutbox:
    async with tenant.session_factory() as session:
        return (await session.scalars(select(RuntimeResultOutbox).where(
            RuntimeResultOutbox.tenant_id == tenant.tenant_id, RuntimeResultOutbox.task_id == task_id,
        ))).one()


async def test_cancel_projects_one_result_per_join_in_one_batch(tenant: TenantContext) -> None:
    parent = await persist_task(tenant, status="WAITING_EXTERNAL", task_type="BATCH")
    batch = await persist_task(tenant, parent_id=parent.id, root_id=parent.id, item_key="batch")
    direct, *children = [await _child(tenant, parent, str(i)) for i in range(9)]
    now = datetime.now(UTC)
    async with tenant.session_factory() as session, session.begin():
        assert await write_terminal(session, direct, TerminalChange(TerminalStatus.CANCELLED), now)
        with capture_statements() as statements:
            assert await cancel_children(session, parent, now) == len(children) + 1
        assert await cancel_children(session, parent, now) == 0
    assert len(statements) <= 10
    assert sum("INSERT INTO task.runtime_result_outbox" in sql for sql in statements) == 1
    assert "execution_snapshot_json" not in statements[0]
    assert await _outbox_count(tenant.session_factory, batch.id) == 0
    for child in [direct, *children]:
        row = await _outbox(tenant, child.id)
        (fact,) = await fetch_events(tenant, child.id)
        request = ToolResultRequest.model_validate(row.payload_json)
        assert row.task_event_id == fact.id and request.task_event_seq == fact.seq
        assert request.owner.kind == "TASK" and request.owner.task_execution_id == parent.id
        assert request.operation_id == child.source_operation_id
        assert request.task_snapshot_hash == child.snapshot_hash
        assert request.terminal_status is TerminalStatus.CANCELLED
        assert request.error_code == "TASK_CANCELLED" and request.result is None
        assert request.completed_at == now == row.not_before
        assert request.event_id == uuid5(
            NAMESPACE_URL, f"muad:task-result:{tenant.tenant_id}:{child.id}:{fact.seq}"
        )


async def _failed_publish(
    tenant: TenantContext, task: TaskExecution, change: TerminalChange,
) -> TaskEvent:
    with capture_statements(fail_outbox=True) as statements:
        async with tenant.session_factory() as session, session.begin():
            assert await write_terminal(session, task, change, datetime.now(UTC))
    assert any("INSERT INTO task.runtime_result_outbox" in sql for sql in statements)
    assert (await fetch_task(tenant, task.id)).status == change.status.value
    assert await _outbox_count(tenant.session_factory, task.id) == 0
    (fact,) = await fetch_events(tenant, task.id)
    return fact


async def _repair(tenant: TenantContext, event_id: UUID) -> str:
    async with tenant.session_factory() as session, session.begin():
        return await repair_result(session, tenant_id=tenant.tenant_id, event_id=event_id)


async def _clean(tenant: TenantContext) -> int:
    async with tenant.session_factory() as session, session.begin():
        report = await ScheduleRetentionService(session).run_batch(
            tenant_id=tenant.tenant_id, fire_history_days=1, execution_history_days=1,
            now=datetime.now(UTC) + timedelta(days=7),
        )
        return report.executions


async def test_root_repair_survives_interruption_concurrency_and_cleanup(tenant: TenantContext) -> None:
    task = await persist_task(
        tenant, source_run_id=uuid4(), source_operation_id=uuid4(),
        source_tool_call_id="call", completion_mode=CompletionMode.DETACH,
    )
    fact = await _failed_publish(tenant, task, TerminalChange(TerminalStatus.CANCELLED))
    async with tenant.session_factory() as session:
        assert await repair_result(session, tenant_id="wrong", event_id=fact.id) == "UNVERIFIED"
        assert await repair_result(session, tenant_id=tenant.tenant_id, event_id=fact.id) == "REPAIRED"
        assert await _clean(tenant) == 0
        await session.rollback()
    assert await _outbox_count(tenant.session_factory, task.id) == 0
    assert sorted(await asyncio.gather(_repair(tenant, fact.id), _repair(tenant, fact.id))) == [
        "EXISTS", "REPAIRED",
    ]
    issued = await _outbox(tenant, task.id)
    request = ToolResultRequest.model_validate(issued.payload_json)
    assert request.owner.kind == "RUN" and request.owner.run_id == task.source_run_id
    assert request.error_code == "TASK_CANCELLED" and request.result is None
    assert request.completed_at == fact.occurred_at and request.task_event_seq == fact.seq
    assert await _clean(tenant) == 0
    async with tenant.session_factory() as session, session.begin():
        await session.execute(update(RuntimeResultOutbox).where(
            RuntimeResultOutbox.id == issued.id
        ).values(status=ControlOutboxStatus.FAILED, attempts=4))
    assert await _repair(tenant, fact.id) == "EXISTS"
    after = await _outbox(tenant, task.id)
    assert after.id == issued.id and after.attempts == 4 and after.status is ControlOutboxStatus.FAILED
    assert after.payload_hash == issued.payload_hash and after.event_id == issued.event_id
    assert await _clean(tenant) == 1
    assert await _repair(tenant, fact.id) == "UNVERIFIED"


async def test_join_repair_checks_original_wait_and_skips_existing(tenant: TenantContext) -> None:
    parent = await persist_task(tenant, status="WAITING_EXTERNAL", wait_kind="ASYNC_OPERATION")
    child = await _child(tenant, parent, "c")
    fact = await _failed_publish(tenant, child, TerminalChange(TerminalStatus.CANCELLED))
    operation = {
        "call_id": "c", "operation_id": str(child.source_operation_id), "status": "SUBMITTED",
        "receipt_seq": 0, "consumed_event_id": None,
    }

    async def waiting(call_id: str) -> None:
        async with tenant.session_factory() as session, session.begin():
            await session.execute(update(TaskExecution).where(TaskExecution.id == parent.id).values(
                wait_payload_json={"operations": [{**operation, "call_id": call_id}]},
            ))

    sweeper = AsyncResultSweeper(tenant.session_factory, MemoryOperations(), interval_sec=1)
    await waiting("another")
    await sweeper.sweep()
    assert await _outbox_count(tenant.session_factory, child.id) == 0
    await waiting("c")
    await sweeper.sweep()
    issued = await _outbox(tenant, child.id)
    assert issued.task_event_id == fact.id
    with capture_statements() as statements:
        await sweeper.sweep()
    assert sum("task.runtime_result_outbox" in sql for sql in statements) == 1
    assert not any("INSERT INTO task.runtime_result_outbox" in sql for sql in statements)
    async with tenant.session_factory() as session, session.begin():
        await session.execute(update(RuntimeResultOutbox).where(
            RuntimeResultOutbox.id == issued.id
        ).values(is_deleted=True))
    assert await _repair(tenant, fact.id) == "UNVERIFIED"
    await sweeper.sweep()
    assert (await _outbox(tenant, child.id)).is_deleted
    assert await _clean(tenant) == 0


async def test_reference_rebuild_verifies_unmodified_body_without_copy(tenant: TenantContext) -> None:
    task = await persist_task(
        tenant, source_run_id=uuid4(), source_operation_id=uuid4(),
        source_tool_call_id="call", completion_mode=CompletionMode.JOIN,
    )
    data = {"text": "我" * 110000}
    body = canonical_json(data).encode()
    # 2048 字节扣除 JSON 首尾后，分别能放下 679、682 个完整的汉字。
    preview = '{"text":"' + "我" * 679 + "\n…（中间 325917 字节已省略）…\n" + "我" * 682 + '"}'
    fallback = await WorkerLoop(tenant.session_factory)._bounded_outbox_result(task, data)
    assert fallback == {"truncated": True, "original_bytes": len(body), "preview": preview}
    artifact = {
        "artifact_id": str(uuid4()), "size": len(body),
        "checksum": "sha256:" + sha256(body).hexdigest(),
        "preview": preview,
    }
    fact = await _failed_publish(tenant, task, TerminalChange(
        TerminalStatus.COMPLETED, result=data, outbox_result={"artifact": artifact},
    ))
    assert fact.payload_json["result_reference"] == {
        key: value for key, value in artifact.items() if key != "preview"
    }
    assert len(canonical_json(fact.payload_json).encode()) < 256
    assert await _repair(tenant, fact.id) == "REPAIRED"
    issued = await _outbox(tenant, task.id)
    assert issued.payload_json["result"] == {"artifact": artifact}
    assert issued.payload_hash == "sha256:" + sha256(canonical_json(issued.payload_json).encode()).hexdigest()


async def test_ambiguous_terminal_facts_remain_unverified_and_protected(tenant: TenantContext) -> None:
    task = await persist_task(
        tenant, source_run_id=uuid4(), source_operation_id=uuid4(), source_tool_call_id="call",
    )
    fact = await _failed_publish(tenant, task, TerminalChange(TerminalStatus.CANCELLED))
    async with tenant.session_factory() as session, session.begin():
        await append_event(
            session, tenant_id=tenant.tenant_id, entity_type=EntityType.EXECUTION, entity_id=task.id,
            event_type=TaskEventType.CANCELLED, occurred_at=fact.occurred_at,
        )
    assert await _repair(tenant, fact.id) == "UNVERIFIED"
    assert await _clean(tenant) == 0
    assert await _outbox_count(tenant.session_factory, task.id) == 0


async def test_directed_repair_needs_original_parent_and_result(tenant: TenantContext) -> None:
    parent = await persist_task(tenant)
    child = await _child(tenant, parent, "original")
    fact = await _failed_publish(tenant, child, TerminalChange(
        TerminalStatus.COMPLETED, result={"status": "SUCCEEDED", "result": {"ok": True}},
    ))
    for row_id, values in [
        (parent.id, {"tenant_id": str(uuid4())}),
        (parent.id, {"actor_user_id": uuid4()}),
        (child.id, {"result_json": None}),
        (child.id, {"root_id": uuid4()}),
    ]:
        async with tenant.session_factory() as session:
            await session.execute(update(TaskExecution).where(TaskExecution.id == row_id).values(values))
            status = await repair_result(session, tenant_id=tenant.tenant_id, event_id=fact.id)
            assert status == "UNVERIFIED"
            await session.rollback()
    assert await _outbox_count(tenant.session_factory, child.id) == 0
    assert await _repair(tenant, fact.id) == "REPAIRED"
    issued = await _outbox(tenant, child.id)
    assert ToolResultRequest.model_validate(issued.payload_json).result == {"ok": True}
