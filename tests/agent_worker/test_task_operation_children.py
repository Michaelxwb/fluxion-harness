"""TASK-owned Skill 建子与取消，共用真实 PostgreSQL 操作锁、执行树和两个 HTTP 端点。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request
from muad_agent_runtime.api.tool_operations import router as operations_router
from muad_agent_runtime.api.tool_results import router as results_router
from muad_agent_runtime.application.async_tools.control_dispatcher import ControlDispatcher
from muad_agent_runtime.infrastructure.db import get_session as runtime_session
from muad_agent_runtime.infrastructure.models.async_tools import ToolControlOutbox
from muad_agent_worker.api.runtime_operations import router as cancellation_router
from muad_agent_worker.application.agentic.async_results import result_content, watermark_of
from muad_agent_worker.application.agentic.suspension import AgenticSuspension
from muad_agent_worker.application.execution_lease import AgenticLeaseLost
from muad_agent_worker.application.runtime_operations import cancel_operation
from muad_agent_worker.infrastructure.db import get_session as worker_session
from muad_agent_worker.infrastructure.models.runtime_operations import RuntimeOperation, RuntimeResultOutbox
from muad_agent_worker.infrastructure.models.task import TaskEvent, TaskExecution, TaskSchedule
from muad_agent_worker.infrastructure.task_operation_client import TaskOperationClient
from muad_agent_worker.results.dispatcher import ResultDispatcher
from muad_agent_worker.worker.agentic_skills import AgenticSkillTools
from muad_agent_worker.worker.executor import TaskExecutionError
from muad_api import AppError, install_api_foundation
from muad_common import SharedSettings
from muad_contracts import (
    CancelOperationRequest,
    CompletionMode,
    ControlOutboxStatus,
    OperationStatus,
    SnapshotSkill,
    TaskToolOperationOwner,
)
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from agent_worker.conftest import TenantContext
from agent_worker.test_agentic_skill_argv import _CapturingExecutor
from agent_worker.test_runtime_operation_races import _serving
from agent_worker.test_scheduled_v2_agentic_adapter import (
    STAGING_TOOL,
    StubResolver,
    agentic_snapshot,
    insert_task,
)
from agent_worker.test_scheduled_v2_transactions import _seed_scheduled

pytestmark = pytest.mark.integration


def _tools(tenant: TenantContext, task: TaskExecution) -> AgenticSkillTools:
    skill = SnapshotSkill.model_validate(task.execution_snapshot_json["skills"][0])
    return AgenticSkillTools(
        task=task, resolver=StubResolver(), executor=_CapturingExecutor(), settings=tenant.settings,
        sessions=tenant.session_factory, suspension=AgenticSuspension(execution_id=task.id),
        operations=None, skills={skill.skill_id: skill},
    )


async def _child(
    tools: AgenticSkillTools, operation_id: UUID, query: str = "frozen", call_id: str = "call-1",
) -> UUID | None:
    return await tools.ensure_child(
        call_id=call_id, operation_id=operation_id, tool_name=STAGING_TOOL,
        arguments={"input": {"q": query}, "argv": []},
    )


def _request(task: TaskExecution) -> CancelOperationRequest:
    return CancelOperationRequest(
        owner=TaskToolOperationOwner(task_execution_id=task.id),
        source_tool_call_id="call-1", actor_user_id=task.actor_user_id,
    )


async def _wait_blocked(session: AsyncSession) -> None:
    async with asyncio.timeout(4):
        while not await session.scalar(sa.text("""
            SELECT EXISTS (
                SELECT 1 FROM pg_locks
                WHERE NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid))
            )
        """)):
            await asyncio.sleep(0.01)


async def _children(tenant: TenantContext, parent: UUID) -> list[TaskExecution]:
    async with tenant.session_factory() as session:
        return list(await session.scalars(sa.select(TaskExecution).where(
            TaskExecution.tenant_id == tenant.tenant_id, TaskExecution.parent_id == parent,
        )))


async def test_cancel_lock_wins_before_pending_create(tenant: TenantContext) -> None:
    task = await insert_task(tenant)
    tools, op = _tools(tenant, task), uuid4()
    async with tenant.session_factory() as holder:
        response = await cancel_operation(holder, task.tenant_id, op, _request(task))
        assert response.task_id is None and response.cancel_recorded
        creating = asyncio.create_task(_child(tools, op))
        await _wait_blocked(holder)
        await holder.commit()
    assert await asyncio.wait_for(creating, timeout=3) is None
    assert await _child(tools, op) is None
    assert not await _children(tenant, task.id)


async def test_create_lock_wins_and_cancel_finds_exactly_one_child(tenant: TenantContext) -> None:
    task = await insert_task(tenant)
    tools, op = _tools(tenant, task), uuid4()
    async with tenant.session_factory() as holder:
        await holder.execute(sa.select(TaskExecution.id).where(TaskExecution.id == task.id).with_for_update())
        creating = asyncio.create_task(_child(tools, op))
        await _wait_blocked(holder)

        async def cancel() -> UUID | None:
            async with tenant.session_factory.begin() as session:
                return (await cancel_operation(session, task.tenant_id, op, _request(task))).task_id

        cancelling = asyncio.create_task(cancel())
        async with asyncio.timeout(4):
            while not await holder.scalar(sa.text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_locks
                    WHERE locktype='advisory' AND database=(SELECT oid FROM pg_database
                    WHERE datname=current_database()) AND NOT granted
                )
            """)):
                await asyncio.sleep(0.01)
        await holder.commit()
    child, cancelled = await asyncio.wait_for(asyncio.gather(creating, cancelling), timeout=4)
    assert child is not None and child == cancelled
    stored, = await _children(tenant, task.id)
    assert stored.id == child and stored.status == "CANCELLED"
    assert await _child(tools, op) is None
    async with tenant.session_factory() as session:
        assert (await cancel_operation(session, task.tenant_id, op, _request(task))).task_id == child
        events = list(await session.scalars(sa.select(TaskEvent.event_type).where(
            TaskEvent.entity_id == child, TaskEvent.tenant_id == task.tenant_id,
        ).order_by(TaskEvent.seq)))
        assert events == ["QUEUED", "CANCELLED"]
        result = (await session.scalars(sa.select(RuntimeResultOutbox).where(
            RuntimeResultOutbox.task_id == child,
        ))).one()
        assert result.payload_json["error_code"] == "TASK_CANCELLED"


async def test_distinct_calls_and_duplicate_creation_do_not_deadlock(tenant: TenantContext) -> None:
    task = await insert_task(tenant)
    tools, op, second = _tools(tenant, task), uuid4(), uuid4()
    first, repeated, other = await asyncio.wait_for(asyncio.gather(
        _child(tools, op), _child(tools, op), _child(tools, second, call_id="call-2"),
    ), timeout=5)
    assert first and other and first == repeated and first != other
    async with tenant.session_factory() as session:
        rows = (await session.scalars(sa.select(RuntimeOperation).where(
            RuntimeOperation.tenant_id == task.tenant_id, RuntimeOperation.task_execution_id == task.id,
        ))).all()
        assert {row.operation_id: row.task_id for row in rows} == {op: first, second: other}
        assert all(row.submission_hash and row.completion_mode == CompletionMode.JOIN for row in rows)
        assert await session.scalar(sa.select(sa.func.count()).select_from(TaskEvent).where(
            TaskEvent.tenant_id == task.tenant_id, TaskEvent.entity_id.in_([first, other]),
            TaskEvent.event_type == "QUEUED",
        )) == 2
    with pytest.raises(TaskExecutionError) as changed:
        await _child(tools, op, query="different")
    assert changed.value.code == "TOOL_OPERATION_INPUT_MISMATCH"
    with pytest.raises(TaskExecutionError) as call:
        await _child(tools, op, call_id="other")
    assert call.value.code == "TOOL_RESULT_BINDING_MISMATCH"
    assert len(await _children(tenant, task.id)) == 2


@pytest.mark.parametrize("field", ["source_tool_call_id", "actor_user_id", "input_json", "is_deleted"])
async def test_replay_rechecks_child_even_for_existing_key(tenant: TenantContext, field: str) -> None:
    task = await insert_task(tenant)
    tools, op = _tools(tenant, task), uuid4()
    child = await _child(tools, op)
    assert child
    changes: dict[str, object] = {
        "source_tool_call_id": "other", "actor_user_id": uuid4(), "input_json": {}, "is_deleted": True,
    }
    async with tenant.session_factory.begin() as session:
        await session.execute(sa.update(TaskExecution).where(
            TaskExecution.id == child, TaskExecution.tenant_id == task.tenant_id,
        ).values({field: changes[field]}))
    with pytest.raises(TaskExecutionError) as conflict:
        await _child(tools, op)
    assert conflict.value.code == "TOOL_RESULT_BINDING_MISMATCH"
    assert len(await _children(tenant, task.id)) == 1


async def test_operation_cancel_validates_actor_tenant_parent_and_child(tenant: TenantContext) -> None:
    task, other = await insert_task(tenant), await insert_task(tenant)
    tools, op = _tools(tenant, task), uuid4()
    child = await _child(tools, op)
    assert child
    request = _request(task)
    for owner, cancellation in (
        ("other", request), (task.tenant_id, request.model_copy(update={"actor_user_id": uuid4()})),
        (task.tenant_id, _request(other)),
        (task.tenant_id, request.model_copy(update={"source_tool_call_id": "another"})),
    ):
        with pytest.raises(AppError, match="TOOL_RESULT_BINDING_MISMATCH"):
            async with tenant.session_factory.begin() as session:
                await cancel_operation(session, owner, op, cancellation)
    async with tenant.session_factory.begin() as session:
        await session.execute(sa.update(RuntimeOperation).where(
            RuntimeOperation.tenant_id == task.tenant_id, RuntimeOperation.operation_id == op,
        ).values(task_id=other.id))
    with pytest.raises(AppError, match="TOOL_RESULT_BINDING_MISMATCH"):
        async with tenant.session_factory.begin() as session:
            await cancel_operation(session, task.tenant_id, op, request)
    async with tenant.session_factory() as session:
        assert (await session.get(TaskExecution, child)).status == "QUEUED"
        assert not (await session.get(TaskExecution, other.id)).cancel_requested


async def test_scheduled_creation_waits_before_taking_any_parent_lock(tenant: TenantContext) -> None:
    task = await _seed_scheduled(tenant)
    async with tenant.session_factory.begin() as session:
        task = (await session.scalars(sa.update(TaskExecution).where(
            TaskExecution.id == task.id, TaskExecution.tenant_id == tenant.tenant_id,
        ).values(
            status="RUNNING", lease_owner="worker", lease_epoch=1,
            lease_until=sa.func.statement_timestamp() + timedelta(minutes=1),
            execution_snapshot_json=agentic_snapshot(),
        ).returning(TaskExecution))).one()
    tools, op = _tools(tenant, task), uuid4()
    async with tenant.session_factory() as holder:
        await holder.execute(sa.select(TaskSchedule.id).where(
            TaskSchedule.id == task.schedule_id,
        ).with_for_update())
        creating = asyncio.create_task(_child(tools, op))
        await _wait_blocked(holder)
        # 外键过早取 KEY SHARE 会使这个 NOWAIT 直接报错。
        await holder.execute(sa.select(TaskExecution.id).where(
            TaskExecution.id == task.id,
        ).with_for_update(nowait=True))
        await holder.execute(sa.update(TaskExecution).where(
            TaskExecution.id == task.id, TaskExecution.tenant_id == task.tenant_id,
        ).values(lease_epoch=2))
        await holder.commit()
    with pytest.raises(AgenticLeaseLost):
        await asyncio.wait_for(creating, timeout=4)
    assert not await _children(tenant, task.id)


async def test_failed_queue_event_rolls_back_operation_and_child(tenant: TenantContext) -> None:
    task = await insert_task(tenant)
    tools, op = _tools(tenant, task), uuid4()
    engine = tenant.session_factory.kw["bind"].sync_engine

    def fail(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        if "INSERT INTO task.task_event " in statement:
            raise RuntimeError("injected queue event failure")

    sa.event.listen(engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="injected queue event failure"):
            await _child(tools, op)
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail)
    assert not await _children(tenant, task.id)
    async with tenant.session_factory() as session:
        assert await session.scalar(sa.select(RuntimeOperation.id).where(
            RuntimeOperation.tenant_id == task.tenant_id, RuntimeOperation.operation_id == op,
        )) is None
    assert await _child(tools, op)


def _services(engine: AsyncEngine, requests: list[str]) -> FastAPI:
    app = FastAPI()
    install_api_foundation(app)
    for router in (operations_router, results_router, cancellation_router):
        app.include_router(router)

    async def sessions(request: Request) -> AsyncIterator[AsyncSession]:
        requests.append(request.url.path)
        server_engine = create_async_engine(engine.url)
        try:
            async with async_sessionmaker(server_engine, expire_on_commit=False)() as session:
                yield session
        finally:
            await server_engine.dispose()

    app.dependency_overrides[runtime_session] = sessions
    app.dependency_overrides[worker_session] = sessions
    return app


@pytest.mark.parametrize("delivered", [False, True])
async def test_real_http_control_in_flight_and_late_delivery_do_not_restart(
    async_tool_database: AsyncEngine, internal_service_token: str, delivered: bool,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    tenant = TenantContext(f"test-{uuid4()}", factory, SharedSettings())
    task, requests = await insert_task(tenant), list[str]()
    tools = _tools(tenant, task)
    with _serving(_services(async_tool_database, requests)) as url:
        async with httpx.AsyncClient(trust_env=False) as http:
            operations = TaskOperationClient(url, http, service_token=internal_service_token)
            control = ControlDispatcher(factory, http, url, service_token=internal_service_token)
            results = ResultDispatcher(factory, http, url, service_token=internal_service_token)
            view = await operations.submit(
                tenant_id=task.tenant_id, actor_user_id=task.actor_user_id, execution_id=task.id,
                call_id="call-1", tool_name=STAGING_TOOL, arguments={"input": {"q": "frozen"}, "argv": []},
            )
            cancelled = await operations.cancel(
                tenant_id=task.tenant_id, actor_user_id=task.actor_user_id, execution_id=task.id,
                call_id="call-1",
            )
            assert cancelled.status is OperationStatus.CANCELLED
            if delivered:
                assert await control.run_once() == 1
            # 模拟已在途的提交。取消已传至本地时不建子，否则由同一控制命令定位已提交的唯一子项。
            child = await _child(tools, view.operation_id)
            if not delivered:
                assert child
                assert await control.run_once() == 1
                assert await results.run_once() == 1
            assert await control.run_once() == 0 and await results.run_once() == 0
            final = await operations.get(
                tenant_id=task.tenant_id, actor_user_id=task.actor_user_id, operation_id=view.operation_id,
            )
            assert (child is None) == delivered
            assert len(await _children(tenant, task.id)) == int(not delivered)
            assert final.cancel_requested and (final.result is None if delivered else final.result.late)
            mark = watermark_of(final)
            assert mark.status is OperationStatus.CANCELLED and mark.consumed_event_id is None
            assert "TASK_CANCELLED" in str(result_content(final, mark))
    assert requests.count(f"/internal/runtime-operations/{view.operation_id}/cancel") == 1
    async with factory() as session:
        assert await session.scalar(sa.select(ToolControlOutbox.status)) is ControlOutboxStatus.SENT
