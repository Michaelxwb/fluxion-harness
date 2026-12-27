"""B-07: real PG atomic terminal writes, inbox and durable HTTP acknowledgement.

只覆盖 TASK-003 拥有的边界：`write_terminal` 的终态事务、RuntimeOperation 的取消墓碑、
以及 outbox 的派发协议。Worker/Scheduler 的收尾接线（租约 CAS、deadline sweep、claim）
由各自 TASK 的套件覆盖。
"""

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from muad_agent_runtime.api.tool_results import router as result_router
from muad_agent_runtime.infrastructure.db import get_session
from muad_agent_runtime.infrastructure.models.async_tools import ToolResultInbox
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent
from muad_agent_worker.application.runtime_operations import cancel_operation, prepare_submission
from muad_agent_worker.application.task_events import EntityType, TaskEventType
from muad_agent_worker.application.terminal_tasks import TerminalChange, write_terminal
from muad_agent_worker.infrastructure.models.runtime_operations import RuntimeResultOutbox
from muad_agent_worker.infrastructure.models.task import TaskEvent, TaskExecution
from muad_agent_worker.results.dispatcher import ResultDispatcher, ResultDispatchPolicy
from muad_api import AppError, install_api_foundation
from muad_contracts import (
    CancelOperationRequest,
    ControlOutboxStatus,
    CreateTaskRequest,
    RunToolOperationOwner,
    TerminalStatus,
)
from muad_contracts.platform_settings import default_platform_settings
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from tests.acceptance.runtime.conftest import _Server
from tests.async_tool_helpers import seed_operation
from tests.async_tool_slots import occupy_slot

#: 执行超时来自平台设置默认值；测试不钉死具体秒数。
_TIMEOUT_SEC = default_platform_settings().task.execution_timeout_sec

pytestmark = pytest.mark.integration


async def _terminal(factory, task, status=TerminalStatus.COMPLETED):
    change = TerminalChange(
        status=status,
        result={"answer": "真实结果"} if status is TerminalStatus.COMPLETED else None,
        error_code=None if status is TerminalStatus.COMPLETED else "TEST_FAILURE",
    )
    async with factory() as session, session.begin():
        assert await write_terminal(session, task, change, datetime.now(UTC))
    async with factory() as session:
        return (
            await session.scalars(select(RuntimeResultOutbox).where(RuntimeResultOutbox.task_id == task.id))
        ).one()


async def _execution_events(factory, task_id) -> int:
    async with factory() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(TaskEvent)
                .where(
                    TaskEvent.entity_type == EntityType.EXECUTION.value,
                    TaskEvent.entity_id == task_id,
                )
            )
        )


async def test_b01_pending_limit_row_lock_and_distinct_tool_calls(async_tool_database):
    import asyncio

    from muad_agent_runtime.application.async_tools.operations import reserve_operation
    from muad_agent_runtime.infrastructure.models.async_tools import ToolControlOutbox, ToolOperation
    from muad_contracts import CompletionMode

    from tests.async_tool_submissions import seed_submission

    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    context, skill, _ = await seed_submission(factory)
    start = asyncio.Event()

    async def reserve(call_id):
        await start.wait()
        try:
            return await reserve_operation(
                factory,
                context,
                skill=skill,
                input_data={"same": True},
                call_id=call_id,
                completion_mode=CompletionMode.JOIN,
            )
        except AppError as exc:
            return str(exc.code)

    tasks = [asyncio.create_task(reserve(call)) for call in ("call-a", "call-b")]
    start.set()
    results = await asyncio.gather(*tasks)
    assert sum(isinstance(result, ToolOperation) for result in results) == 1
    assert "TOOL_OPERATION_CAPACITY_EXCEEDED" in results
    operation = next(result for result in results if isinstance(result, ToolOperation))
    replay = await reserve_operation(
        factory,
        context,
        skill=skill,
        input_data={"same": True},
        call_id=operation.source_tool_call_id,
        completion_mode=CompletionMode.JOIN,
    )
    assert replay.id == operation.id
    with pytest.raises(AppError) as conflict:
        await reserve_operation(
            factory,
            context,
            skill=skill,
            input_data={"same": False},
            call_id=operation.source_tool_call_id,
            completion_mode=CompletionMode.JOIN,
        )
    assert str(conflict.value.code) == "IDEMPOTENCY_MISMATCH"
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(ToolControlOutbox)) == 1
        assert operation.task_id is None
        assert operation.submission_json["idempotency_key"] == f"runtime-op:{operation.id}:submit"
        assert operation.submission_json["execution_snapshot"]["budget"]["max_attempts"] == 1


async def test_b01_close_registration_barrier_keeps_durable_intents(async_tool_database):
    import asyncio

    from muad_agent_runtime.application.async_tools.operations import reserve_operation
    from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
    from muad_agent_runtime.infrastructure.models.async_tools import ToolControlOutbox, ToolOperation
    from muad_contracts import CompletionMode

    from tests.async_tool_submissions import seed_submission

    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    context, skill, _ = await seed_submission(factory)
    registered, release = asyncio.Event(), asyncio.Event()
    supervisor = ExecutionSupervisor(close_timeout_sec=1)

    async def execution():
        operation = await reserve_operation(
            factory,
            context,
            skill=skill,
            input_data={},
            call_id="close-race",
            completion_mode=CompletionMode.JOIN,
        )
        registered.set()
        await release.wait()
        return operation.id

    assert await occupy_slot(supervisor, context.source_run_id, execution)
    await registered.wait()
    await supervisor.close()
    assert supervisor.execution_count == 0
    assert not await occupy_slot(supervisor, uuid4(), execution)
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(ToolOperation)) == 1
        assert await session.scalar(select(func.count()).select_from(ToolControlOutbox)) == 1


async def test_b07_atomic_terminal_rollback_and_single_event(async_tool_database):
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    task, _, _ = await seed_operation(factory)
    async with factory() as session:
        await write_terminal(
            session,
            task,
            TerminalChange(status=TerminalStatus.COMPLETED, result={"ok": True}),
            datetime.now(UTC),
        )
        await session.rollback()
        assert (await session.get(TaskExecution, task.id)).status == "QUEUED"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(TaskEvent)
                .where(
                    TaskEvent.entity_type == EntityType.EXECUTION.value,
                    TaskEvent.entity_id == task.id,
                )
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(RuntimeResultOutbox)
                .where(RuntimeResultOutbox.task_id == task.id)
            )
            == 0
        )
    outbox = await _terminal(factory, task)
    async with factory() as session, session.begin():
        assert not await write_terminal(
            session, task, TerminalChange(status=TerminalStatus.FAILED, error_code="LATE"), datetime.now(UTC)
        )
        assert await _execution_events(factory, task.id) == 1
        assert outbox.payload_json["result"] == {"answer": "真实结果"}


@pytest.mark.parametrize("status", list(TerminalStatus))
async def test_b07_each_terminal_shape_is_durable(async_tool_database, status):
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    task, _, _ = await seed_operation(factory)
    outbox = await _terminal(factory, task, status)
    assert outbox.payload_json["terminal_status"] == status.value
    assert outbox.payload_json["task_event_seq"] == 1
    assert outbox.status is ControlOutboxStatus.PENDING
    async with factory() as session:
        event = (
            await session.scalars(
                select(TaskEvent).where(TaskEvent.id == outbox.task_event_id)
            )
        ).one()
        assert event.entity_id == task.id
        assert event.event_type == status.value


@contextmanager
def _serving(app: FastAPI) -> Iterator[str]:
    server = _Server(app)
    url = server.start()
    try:
        yield url
    finally:
        server.stop()


@dataclass
class _Runtime:
    url: str
    token: str
    keys: list[str]


@pytest.fixture
def result_runtime(async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Runtime]:
    token = uuid4().hex
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", token)
    runtime = FastAPI()
    install_api_foundation(runtime)
    runtime.include_router(result_router)
    keys: list[str] = []

    async def sessions(request: Request) -> AsyncIterator[AsyncSession]:
        # TCP 服务的事件循环独立，不能复用测试线程中的连接。
        keys.append(request.headers.get("Idempotency-Key", ""))
        engine = create_async_engine(async_tool_database.url)
        try:
            async with async_sessionmaker(engine)() as session:
                yield session
        finally:
            await engine.dispose()

    runtime.dependency_overrides[get_session] = sessions
    with _serving(runtime) as url:
        yield _Runtime(url, token, keys)


def _invalid_receipts(url: str) -> FastAPI:
    proxy = FastAPI()
    calls = 0

    @proxy.post("/internal/tool-results")
    async def forward(request: Request) -> dict[str, object]:
        nonlocal calls
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(
                url + "/internal/tool-results", content=await request.body(), headers=dict(request.headers)
            )
        assert response.status_code == 200
        calls += 1
        if calls == 1:
            return {"data": {"event_id": response.json()["data"]["event_id"], "persisted": False}}
        return {"data": {"event_id": str(uuid4()), "persisted": True}}

    return proxy


async def test_b07_real_http_durable_ack_conflict_and_exhaustion(
    async_tool_database: AsyncEngine, result_runtime: _Runtime, caplog: pytest.LogCaptureFixture,
) -> None:
    """仅持久化且事件匹配可确认，缺 ACK 后真实退避，再遇错事件耗尽失败。"""
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    task, operation, _ = await seed_operation(factory)
    outbox = await _terminal(factory, task)
    policy = ResultDispatchPolicy(max_attempts=2, retry_base_sec=0.02, retry_cap_sec=0.02)
    with _serving(_invalid_receipts(result_runtime.url)) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            dispatcher = ResultDispatcher(
                factory, client, url, service_token=result_runtime.token, policy=policy
            )
            assert await dispatcher.run_once() == 1
            await asyncio.sleep(0.05)
            assert await dispatcher.run_once() == 1
            async with factory() as session:
                row = await session.get(RuntimeResultOutbox, outbox.id)
                assert row is not None and row.status is ControlOutboxStatus.FAILED and row.attempts == 2
                assert row.last_error_code == "RESULT_ACK_INVALID"
                assert await session.scalar(
                    select(func.count()).select_from(ToolResultInbox).where(
                        ToolResultInbox.operation_id == operation.id
                    )
                ) == 1
            assert "runtime_result_dispatch_failed" in caplog.text
            headers = {"X-Internal-Service": result_runtime.token, "X-Tenant-Id": task.tenant_id}
            changed = dict(outbox.payload_json) | {"result": {"changed": True}}
            response = await client.post(
                result_runtime.url + "/internal/tool-results", json=changed, headers=headers
            )
            assert response.status_code == 409 and response.json()["code"] == "IDEMPOTENCY_MISMATCH"


async def _outbox(
    factory: async_sessionmaker[AsyncSession], tenant: str | None = None,
) -> RuntimeResultOutbox:
    task, _, _ = await seed_operation(factory, tenant=tenant)
    return await _terminal(factory, task)


async def _wait_for_writers(factory: async_sessionmaker[AsyncSession]) -> None:
    async with asyncio.timeout(3):
        while True:
            async with factory() as session:
                waiting = await session.scalar(text("""
                    SELECT count(*) FROM pg_stat_activity
                    WHERE datname = current_database() AND wait_event_type = 'Lock'
                      AND query LIKE '%runtime_result_outbox%'
                """))
            if waiting == 2:
                return
            await asyncio.sleep(0.05)


async def test_b07_lease_reservation_blocks_stale_ack(async_tool_database: AsyncEngine) -> None:
    """ACK、拒绝都在原租期内开始，阻塞到期后不能写入；同 owner 换租也不可写。"""
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    rows = [await _outbox(factory) for _ in range(2)]
    policy = ResultDispatchPolicy(lease_sec=5.1, timeout_sec=1)
    async with httpx.AsyncClient() as client:
        dispatcher = ResultDispatcher(factory, client, "http://127.0.0.1:1", policy=policy)
        first, second = await dispatcher.claim()
        other = ResultDispatcher(factory, client, "http://127.0.0.1:1", instance_id="second")
        assert await other.claim() == []
        async with asyncio.TaskGroup() as group:
            async with factory() as session, session.begin():
                await session.execute(
                    select(RuntimeResultOutbox.id).where(
                        RuntimeResultOutbox.id.in_([row.id for row in rows])
                    ).with_for_update()
                )
                ack = group.create_task(dispatcher._settle(first, None, False))
                reject = group.create_task(dispatcher._settle(second, "RESULT_HTTP_400", True))
                await _wait_for_writers(factory)
                await asyncio.sleep(policy.lease_sec)
        assert not ack.result() and not reject.result()
        next_wave = await dispatcher.claim()
        assert len(next_wave) == 2 and all(item.attempts == 2 for item in next_wave)
        assert not await dispatcher._settle(first, None, False)
        assert not await dispatcher._settle(second, "RESULT_HTTP_RETRY", False)
        for current in next_wave:
            assert await dispatcher._settle(current, None, False)


async def test_ack_write_failure_replays_one_event_under_backlog(
    async_tool_database: AsyncEngine, result_runtime: _Runtime,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    failed = await _outbox(factory, tenant="ack-failure")
    peer = await _outbox(factory)
    async with factory() as session, session.begin():
        await session.execute(text("""
            ALTER TABLE task.runtime_result_outbox ADD CONSTRAINT fail_first_ack
            CHECK (tenant_id <> 'ack-failure' OR status <> 'SENT' OR attempts > 1)
        """))
    policy = ResultDispatchPolicy(lease_sec=5.1, timeout_sec=3, batch_size=2)
    async with httpx.AsyncClient(trust_env=False) as client:
        dispatcher = ResultDispatcher(
            factory, client, result_runtime.url, service_token=result_runtime.token, policy=policy,
        )
        assert await dispatcher.run_once() == 2
        async with factory() as session:
            first = await session.get(RuntimeResultOutbox, failed.id)
            done = await session.get(RuntimeResultOutbox, peer.id)
            assert first is not None and first.status is ControlOutboxStatus.PENDING and first.attempts == 1
            assert first.lease_until is not None
            assert done is not None and done.status is ControlOutboxStatus.SENT
        for _ in range(3):
            await _outbox(factory)
        assert await dispatcher.run_once() == 2
        await asyncio.sleep(policy.lease_sec)
        for _ in range(2):
            await _outbox(factory)
        assert await dispatcher.run_once() == 2
        assert result_runtime.keys.count(f"task-result:{failed.event_id}") == 2
        async with factory() as session:
            sent = await session.get(RuntimeResultOutbox, failed.id)
            assert sent is not None and sent.status is ControlOutboxStatus.SENT and sent.attempts == 2
            assert await session.scalar(
                select(func.count()).select_from(ToolResultInbox).where(
                    ToolResultInbox.tenant_id == failed.tenant_id, ToolResultInbox.event_id == failed.event_id
                )
            ) == 1
            assert await session.scalar(
                select(func.count()).select_from(CanonicalEvent).where(
                    CanonicalEvent.tenant_id == failed.tenant_id,
                    CanonicalEvent.event_type == "TOOL_RESULT_RECEIVED",
                )
            ) == 1


async def test_b07_detach_root_publishes_but_children_do_not(async_tool_database):
    from muad_contracts import CompletionMode

    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    parent, _, _ = await seed_operation(factory, mode=CompletionMode.DETACH)
    child, _, _ = await seed_operation(factory)
    async with factory() as session, session.begin():
        await session.execute(
            update(TaskExecution)
            .where(TaskExecution.id == child.id)
            .values(parent_id=parent.id, root_id=parent.id, tenant_id=parent.tenant_id)
        )
        child = await session.get(TaskExecution, child.id)
        assert await write_terminal(
            session, child, TerminalChange(status=TerminalStatus.COMPLETED, result={}), datetime.now(UTC)
        )
        assert await write_terminal(
            session, parent, TerminalChange(status=TerminalStatus.COMPLETED, result={}), datetime.now(UTC)
        )
    async with factory() as session:
        rows = list(await session.scalars(select(RuntimeResultOutbox)))
        assert len(rows) == 1, "Run-owned DETACH 根仍要发 Runtime 结果"
        assert rows[0].task_id == parent.id, "子 Task 不得直接向 Runtime 发根结果"


async def test_b07_failed_prefix_does_not_starve_other_tenants(async_tool_database: AsyncEngine) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    rows = [await _outbox(factory) for _ in range(3)]
    app = FastAPI()
    seen: list[str] = []

    @app.post("/internal/tool-results")
    async def receive(payload: dict[str, object]) -> dict[str, object]:
        seen.append(str(payload["event_id"]))
        if len(seen) == 1:
            raise HTTPException(status_code=503)
        return {"data": {"event_id": payload["event_id"], "persisted": True}}

    policy = ResultDispatchPolicy(batch_size=1, retry_base_sec=5)
    with _serving(app) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            dispatcher = ResultDispatcher(factory, client, url, policy=policy)
            for _ in range(3):
                assert await dispatcher.run_once() == 1
            assert await dispatcher.run_once() == 0
    assert seen == [str(row.event_id) for row in rows]
    async with factory() as session:
        first = await session.get(RuntimeResultOutbox, rows[0].id)
        assert first is not None and first.status is ControlOutboxStatus.PENDING
        assert first.lease_until is None and first.not_before > first.update_time
        assert first.last_error_code == "RESULT_HTTP_RETRY"


async def test_locked_head_skipped_and_exhaustion_settled_without_http(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    head, next_row = [await _outbox(factory) for _ in range(2)]
    async with factory() as session, session.begin():
        await session.execute(
            update(RuntimeResultOutbox).where(RuntimeResultOutbox.id == next_row.id).values(attempts=2)
        )
    async with httpx.AsyncClient() as client:
        dispatcher = ResultDispatcher(
            factory, client, "http://127.0.0.1:1", policy=ResultDispatchPolicy(batch_size=1, max_attempts=2)
        )
        async with factory() as session, session.begin():
            await session.get(RuntimeResultOutbox, head.id, with_for_update=True)
            assert await asyncio.wait_for(dispatcher.run_once(), timeout=1) == 1
            exhausted = await session.get(RuntimeResultOutbox, next_row.id)
            assert exhausted is not None and exhausted.status is ControlOutboxStatus.FAILED
            assert exhausted.attempts == 2 and exhausted.last_error_code == "RESULT_ATTEMPTS_EXHAUSTED"
        assert (await dispatcher.claim())[0].id == head.id


async def test_result_http_is_bounded_by_remaining_lease(
    async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    await _outbox(factory)
    await _outbox(factory)
    monkeypatch.setenv("WORKER_EXECUTION_CONCURRENCY", "1")
    monkeypatch.setenv("ASYNC_TOOL_DISPATCH_TIMEOUT_SEC", "3")
    served: list[str] = []
    app = FastAPI()

    @app.post("/internal/tool-results")
    async def receive(payload: dict[str, object], request: Request) -> dict[str, object]:
        served.append(str(payload["event_id"]))
        async with asyncio.timeout(3):
            while not await request.is_disconnected():
                await asyncio.sleep(0.02)
        return {"data": {"event_id": payload["event_id"], "persisted": True}}

    with _serving(app) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            dispatcher = ResultDispatcher(factory, client, url)
            (item,) = await dispatcher.claim()
            clock = asyncio.get_running_loop().time
            async with asyncio.timeout(2):
                assert await dispatcher._send(item, clock() + 0.25) == ("RESULT_TRANSPORT_ERROR", False)
                assert await dispatcher._send(item, clock()) == ("RESULT_LEASE_BUDGET_EXPIRED", False)
            assert served == [str(item.event_id)]


async def test_slow_item_does_not_block_fast_ack_and_shutdown_closes_http(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    slow, fast = [await _outbox(factory) for _ in range(2)]
    started, disconnected = threading.Event(), threading.Event()
    app = FastAPI()

    @app.post("/internal/tool-results")
    async def receive(payload: dict[str, object], request: Request) -> dict[str, object]:
        if payload["event_id"] == str(slow.event_id):
            started.set()
            async with asyncio.timeout(5):
                while not await request.is_disconnected():
                    await asyncio.sleep(0.02)
            disconnected.set()
        return {"data": {"event_id": payload["event_id"], "persisted": True}}

    with _serving(app) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            dispatcher = ResultDispatcher(factory, client, url, policy=ResultDispatchPolicy(batch_size=2))
            loop = asyncio.create_task(dispatcher.run_forever())
            try:
                assert await asyncio.to_thread(started.wait, 2)
                async with asyncio.timeout(2):
                    while True:
                        async with factory() as session:
                            row = await session.get(RuntimeResultOutbox, fast.id)
                            if row is not None and row.status is ControlOutboxStatus.SENT:
                                break
                        await asyncio.sleep(0.05)
            finally:
                loop.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await loop
            assert await asyncio.to_thread(disconnected.wait, 2)
            assert all(task.get_name() != "worker.result_send" for task in asyncio.all_tasks())
    async with factory() as session:
        pending = await session.get(RuntimeResultOutbox, slow.id)
        assert pending is not None and pending.status is ControlOutboxStatus.PENDING and pending.attempts == 1


async def test_b07_big_result_does_not_rollback_verified_terminal(async_tool_database):
    """发件投影失败只丢发件，不改写已验证的终态（Worker 正常路径会先外置/预览）。"""
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    task, _, _ = await seed_operation(factory)
    async with factory() as session, session.begin():
        assert await write_terminal(
            session,
            task,
            TerminalChange(status=TerminalStatus.COMPLETED, result={"large": "x" * (256 * 1024)}),
            datetime.now(UTC),
        )
    async with factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(RuntimeResultOutbox).where(
                    RuntimeResultOutbox.task_id == task.id
                )
            )
            == 0
        )
        stored = await session.get(TaskExecution, task.id)
        assert stored is not None and stored.status == "COMPLETED"


async def test_b07_cancel_before_submission_is_a_durable_tombstone(async_tool_database):
    """取消先到：operation 墓碑落在提交前，之后的受理被拒且不建执行行。"""
    from tests.contracts.test_runtime_strict_json import _submission

    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    data = _submission()
    data["execution_snapshot"] = {
        "schema_version": 1,
        "agent": {},
        "model": {},
        "skills": [],
        "mcp": [],
        "prompt_template_version": "v1",
        "budget": {"execution_timeout_sec": _TIMEOUT_SEC},
    }
    payload = CreateTaskRequest.model_validate(data)
    source = payload.runtime_operation
    cancel = CancelOperationRequest(
        owner=RunToolOperationOwner(run_id=source.source_run_id),
        source_tool_call_id=source.source_tool_call_id,
        actor_user_id=payload.actor_user_id,
    )
    async with factory() as session, session.begin():
        response = await cancel_operation(session, payload.tenant_id, source.operation_id, cancel)
        assert response.task_id is None and response.cancel_recorded

    async with factory() as session:
        with pytest.raises(AppError, match="TASK_OPERATION_CANCELLED"):
            await prepare_submission(session, payload)
        await session.rollback()
        from muad_agent_worker.infrastructure.models.runtime_operations import RuntimeOperation

        row = (
            await session.scalars(
                select(RuntimeOperation).where(RuntimeOperation.operation_id == source.operation_id)
            )
        ).one()
        assert row.cancel_requested and row.submission_hash is None
        assert (
            await session.scalar(
                select(func.count())
                .select_from(TaskExecution)
                .where(TaskExecution.tenant_id == payload.tenant_id)
            )
            == 0
        )
        with pytest.raises(AppError, match="TOOL_RESULT_BINDING_MISMATCH"):
            await cancel_operation(
                session,
                payload.tenant_id,
                source.operation_id,
                cancel.model_copy(update={"actor_user_id": uuid4()}),
            )


async def test_b07_terminal_event_is_execution_scoped(async_tool_database):
    """终态事件挂在 EXECUTION 实体上，不再写 `task_event.task_id`。"""
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    task, _, _ = await seed_operation(factory)
    await _terminal(factory, task)
    async with factory() as session:
        event = (
            await session.scalars(
                select(TaskEvent).where(
                    TaskEvent.entity_type == EntityType.EXECUTION.value,
                    TaskEvent.entity_id == task.id,
                )
            )
        ).one()
        assert event.event_type == str(TaskEventType.COMPLETED)
        assert event.seq == 1
