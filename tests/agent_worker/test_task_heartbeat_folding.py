"""TASK-015: Worker lease renewal and checkpoint writes fold PG clock and drop wide-row updates."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_worker.application.agentic.checkpoints import TaskCheckpointStore
from muad_agent_worker.application.execution_lease import ExecutionIdentity
from muad_agent_worker.infrastructure import db as worker_db
from muad_agent_worker.infrastructure.models.task import TaskExecution, TaskExecutionCheckpoint
from muad_agent_worker.worker import service as worker_service
from muad_agent_worker.worker.service import LeaseRenewal, TaskHeartbeatBatcher, WorkerLoop, renew_tasks_batch

from agent_worker.conftest import TenantContext
from agent_worker.helpers import fetch_task, persist_task
from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration


async def test_worker_renew_lease_is_single_update_returning_with_pg_clock(
    tenant: TenantContext,
) -> None:
    now = datetime.now(UTC)
    task = await persist_task(
        tenant,
        status="RUNNING",
        lease_owner="worker-heartbeat",
        lease_until=now + timedelta(minutes=1),
        deadline_at=now + timedelta(minutes=10),
    )
    row = await fetch_task(tenant, task.id)
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-heartbeat")
    with capture_sql(worker_db.get_engine()) as statements:
        renewal = await worker._renew_lease(task.id, lease_epoch=row.lease_epoch)
    assert renewal.owned is True and renewal.cancel_requested is False and renewal.expired is False
    assert len(statements) == 1
    sql = statements[0]
    assert sql.lstrip().upper().startswith("WITH LOCKED AS MATERIALIZED")
    assert "UPDATE TASK.TASK_EXECUTION" in sql.upper()
    assert "RETURNING" in sql.upper()
    assert "clock_timestamp()" in sql.lower()
    updated = await fetch_task(tenant, task.id)
    assert updated.lease_until is not None and updated.lease_until > now

    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskExecution)
            .where(TaskExecution.id == task.id)
            .values(lease_until=now - timedelta(seconds=1))
        )
    lost = await worker._renew_lease(task.id, lease_epoch=row.lease_epoch)
    assert lost.owned is False


async def test_worker_batch_renewal_uses_one_ordered_statement_and_per_row_fencing(
    tenant: TenantContext,
) -> None:
    now = datetime.now(UTC)
    async def running(until: datetime, *, deadline: datetime | None = None) -> TaskExecution:
        task = await persist_task(
            tenant,
            status="RUNNING",
            lease_owner="worker-batch",
            lease_epoch=4,
            lease_until=until,
            **({"deadline_at": deadline} if deadline is not None else {}),
        )

        assert isinstance(task, TaskExecution)
        return task

    active, elapsed = now + timedelta(seconds=30), now - timedelta(seconds=1)
    first = await running(active)
    second = await running(active)
    expired = await running(elapsed)
    deadline_passed = await running(active, deadline=elapsed)
    requests = [
        (task.id, 4, 60.0) for task in (first, second, expired, deadline_passed)
    ]
    requests.append((first.id, 3, 60.0))
    with capture_sql(worker_db.get_engine()) as statements:
        results = await renew_tasks_batch(
            tenant.session_factory, owner="worker-batch", requests=requests
        )
    batch_sql = [sql for sql in statements if "WITH requested AS" in sql]
    assert len(statements) == 1 and len(batch_sql) == 1
    assert "ORDER BY task.tenant_id, task.id" in batch_sql[0]
    assert "FOR UPDATE OF task" in batch_sql[0]
    assert "clock_timestamp()" in batch_sql[0]
    assert results[(first.id, 4)] == LeaseRenewal(True, False, False)
    assert results[(second.id, 4)] == LeaseRenewal(True, False, False)
    assert results[(expired.id, 4)].owned is False
    assert results[(deadline_passed.id, 4)].owned is False
    assert results[(deadline_passed.id, 4)].expired is True
    assert results[(first.id, 3)].owned is False
    assert (await fetch_task(tenant, expired.id)).lease_until == expired.lease_until
    assert (
        await fetch_task(tenant, deadline_passed.id)
    ).lease_until == deadline_passed.lease_until
    assert (await fetch_task(tenant, first.id)).lease_until > first.lease_until


class _RecordingHints:
    def __init__(self) -> None:
        self.calls: list[list[uuid.UUID]] = []
        self.hits: set[uuid.UUID] = set()

    async def mark(self, task_id: uuid.UUID) -> None:
        self.hits.add(task_id)

    async def is_marked(self, task_id: uuid.UUID) -> bool:
        return task_id in self.hits

    async def is_marked_many(self, task_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
        ids = list(task_ids)
        self.calls.append(ids)
        return self.hits.intersection(ids)

    async def aclose(self) -> None:
        return None


class _BatchHints(_RecordingHints):
    async def is_marked(self, task_id: uuid.UUID) -> bool:
        raise AssertionError("single is_marked must not be used when batch is available")


async def _failing_batch(*args: object, **kwargs: object) -> None:
    raise RuntimeError("batch query failed")


async def _assert_renew_fallback(
    monkeypatch: pytest.MonkeyPatch, batcher: TaskHeartbeatBatcher, tasks: list[TaskExecution]
) -> None:
    # 整批 DB 失败时降级为逐行重试，行间异常互不连坐。
    monkeypatch.setattr(worker_service, "renew_tasks_batch", _failing_batch)
    fallback_calls: list[uuid.UUID] = []
    results = []
    for task in tasks:
        async def fallback(task_id: uuid.UUID = task.id) -> LeaseRenewal:
            fallback_calls.append(task_id)
            return LeaseRenewal(owned=True, cancel_requested=False, expired=False)

        results.append(
            await batcher.renew(
                task.id,
                lease_epoch=task.lease_epoch,
                lease_sec=60.0,
                fallback=fallback,
            )
        )
    assert fallback_calls == [task.id for task in tasks]
    assert [item.owned for item in results] == [True, True, True]


async def test_worker_heartbeat_batcher_batches_hint_mget_and_renewals(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _BatchHints()
    tasks = [
        await persist_task(
            tenant,
            status="RUNNING",
            lease_owner="worker-a",
            lease_epoch=1,
            lease_until=datetime.now(UTC) + timedelta(seconds=30),
        )
        for _ in range(3)
    ]
    batcher = TaskHeartbeatBatcher(tenant.session_factory, "worker-a")
    try:
        for task in tasks:
            batcher.register(task.id, task.lease_epoch, store)
        deadline = datetime.now(UTC)
        while not store.calls and (datetime.now(UTC) - deadline).total_seconds() < 3:
            await asyncio.sleep(0.01)
        assert store.calls and sorted(store.calls[0], key=str) == sorted(
            [task.id for task in tasks], key=str
        )

        with capture_sql(worker_db.get_engine()) as statements:
            renewals = await asyncio.gather(
                *(
                    batcher.renew(
                        task.id,
                        lease_epoch=task.lease_epoch,
                        lease_sec=60.0,
                        fallback=lambda: (_ for _ in ()).throw(
                            AssertionError("fallback must not run when batch succeeds")
                        ),
                    )
                    for task in tasks
                )
            )
        assert [item.owned for item in renewals] == [True, True, True]
        batch_sql = [sql for sql in statements if "WITH requested AS" in sql]
        assert len(batch_sql) == 1, statements
        assert "ORDER BY task.tenant_id, task.id" in batch_sql[0]

        await _assert_renew_fallback(monkeypatch, batcher, tasks)
    finally:
        for task in tasks:
            batcher.unregister(task.id, task.lease_epoch)
        await batcher.aclose()


async def test_task_checkpoint_store_inserts_without_wide_row_update_or_checkpoint_lock(
    tenant: TenantContext,
) -> None:
    now = datetime.now(UTC)
    task = await persist_task(
        tenant,
        status="RUNNING",
        lease_owner="worker-checkpoint",
        lease_until=now + timedelta(minutes=2),
    )
    row = await fetch_task(tenant, task.id)
    assert not hasattr(TaskExecution, "last_checkpoint_id")
    store = TaskCheckpointStore(
        tenant.session_factory,
        ExecutionIdentity(tenant.tenant_id, task.id, "worker-checkpoint", row.lease_epoch),
    )
    with capture_sql(worker_db.get_engine()) as statements:
        await store.persist(RunnerCheckpoint(turns=1, tool_calls=0))
    assert any(
        sql.lstrip().upper().startswith("INSERT INTO TASK.TASK_EXECUTION_CHECKPOINT")
        and "MAX(" in sql.upper()
        and "CHECKPOINT_NO" in sql.upper()
        for sql in statements
    ), statements
    assert not any(
        sql.lstrip().upper().startswith("UPDATE TASK.TASK_EXECUTION")
        for sql in statements
    ), "checkpoint must not write the wide execution row"
    assert not any(
        "FOR UPDATE" in sql.upper() and "TASK_EXECUTION_CHECKPOINT" in sql.upper()
        for sql in statements
    ), "latest checkpoint lookup must not take a second lock"
    with capture_sql(worker_db.get_engine()) as statements:
        await store.persist(RunnerCheckpoint(turns=2, tool_calls=0))
    async with tenant.session_factory() as session:
        checkpoints = list(
            await session.scalars(
                sa.select(TaskExecutionCheckpoint)
                .where(TaskExecutionCheckpoint.execution_id == task.id)
                .order_by(TaskExecutionCheckpoint.checkpoint_no)
            )
        )
    assert [item.checkpoint_no for item in checkpoints] == [1, 2]
    assert checkpoints[1].state_json["turns"] == 2


async def test_worker_heartbeat_hint_timeout_does_not_block_renewals(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = await persist_task(
        tenant,
        status="RUNNING",
        lease_owner="worker-hang",
        lease_epoch=2,
        lease_until=datetime.now(UTC) + timedelta(seconds=30),
    )
    never = asyncio.Event()

    probing = asyncio.Event()

    class _HangingHints(_RecordingHints):
        async def is_marked_many(self, task_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
            probing.set()
            await never.wait()
            return set()

        async def is_marked(self, task_id: uuid.UUID) -> bool:
            await never.wait()
            return False

    monkeypatch.setattr(worker_service, "TASK_CANCEL_HINT_TIMEOUT_SEC", 0.03)
    batcher = TaskHeartbeatBatcher(tenant.session_factory, "worker-hang")
    try:
        batcher.register(task.id, task.lease_epoch, _HangingHints())
        await asyncio.wait_for(probing.wait(), timeout=1.0)
        renewal = await asyncio.wait_for(
            batcher.renew(
                task.id,
                lease_epoch=task.lease_epoch,
                lease_sec=60.0,
                fallback=lambda: asyncio.sleep(0, result=None),  # type: ignore[arg-type]
            ),
            timeout=2.0,
        )
        assert renewal.owned is True
    finally:
        batcher.unregister(task.id, task.lease_epoch)
        await batcher.aclose()


async def test_worker_heartbeat_batch_timeout_falls_back_per_row_and_isolates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batcher = TaskHeartbeatBatcher(None, "worker-unit")  # type: ignore[arg-type]
    never = asyncio.Event()
    calls: list[uuid.UUID] = []

    async def hanging_batch(*args, **kwargs):
        await never.wait()
        return {}

    def fallback_for(run_id: uuid.UUID):
        async def fallback() -> LeaseRenewal:
            calls.append(run_id)
            if run_id == bad:
                raise RuntimeError("row lease failed")
            return LeaseRenewal(owned=True, cancel_requested=False, expired=False)

        return fallback

    bad = uuid.uuid4()
    good = uuid.uuid4()
    monkeypatch.setattr(worker_service, "renew_tasks_batch", hanging_batch)
    monkeypatch.setattr(worker_service, "TASK_RENEW_QUERY_TIMEOUT_SEC", 0.03)
    try:
        results = await asyncio.wait_for(
            asyncio.gather(
                batcher.renew(
                    good, lease_epoch=1, lease_sec=60.0, fallback=fallback_for(good)
                ),
                batcher.renew(
                    bad, lease_epoch=1, lease_sec=60.0, fallback=fallback_for(bad)
                ),
                return_exceptions=True,
            ),
            timeout=1.0,
        )
    finally:
        await batcher.aclose()
    assert results[0].owned is True
    assert isinstance(results[1], RuntimeError)
    assert set(calls) == {good, bad}


async def test_worker_heartbeat_close_cancels_pending_and_rejects_new_renewals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batcher = TaskHeartbeatBatcher(None, "worker-unit")  # type: ignore[arg-type]
    never = asyncio.Event()

    async def hanging_batch(*args, **kwargs):
        await never.wait()
        return {}

    monkeypatch.setattr(worker_service, "renew_tasks_batch", hanging_batch)
    monkeypatch.setattr(worker_service, "TASK_RENEW_QUERY_TIMEOUT_SEC", 10.0)
    pending = asyncio.create_task(
        batcher.renew(
            uuid.uuid4(),
            lease_epoch=1,
            lease_sec=60.0,
            fallback=lambda: asyncio.sleep(0, result=None),  # type: ignore[arg-type]
        )
    )
    try:
        await asyncio.sleep(0.02)
        await batcher.aclose()
        with pytest.raises(asyncio.CancelledError):
            await pending
        with pytest.raises(RuntimeError, match="closed"):
            await batcher.renew(
                uuid.uuid4(),
                lease_epoch=1,
                lease_sec=60.0,
                fallback=lambda: asyncio.sleep(0, result=None),  # type: ignore[arg-type]
            )
    finally:
        await batcher.aclose()


async def test_worker_loop_close_still_closes_heartbeat_batcher_when_slots_fail() -> None:
    class FailingSlots:
        async def close(self):
            raise TimeoutError("slots stuck")

    class RecordingBatcher:
        def __init__(self):
            self.closed = False

        async def aclose(self):
            self.closed = True

    loop = WorkerLoop(session_factory=None)  # type: ignore[arg-type]
    loop._slots = FailingSlots()  # type: ignore[assignment]
    batcher = RecordingBatcher()
    loop._heartbeat_batcher = batcher  # type: ignore[assignment]
    with pytest.raises(TimeoutError, match="slots stuck"):
        await loop.aclose()
    assert batcher.closed is True


async def test_worker_renew_fallback_isolates_slow_row_and_prioritizes_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batcher = TaskHeartbeatBatcher(None, "worker-unit")  # type: ignore[arg-type]
    slow_id, healthy_id = uuid.uuid4(), uuid.uuid4()
    never = asyncio.Event()

    async def fallback(task_id: uuid.UUID) -> LeaseRenewal:
        if task_id == slow_id:
            await never.wait()
        return LeaseRenewal(True, False, False)

    monkeypatch.setattr(worker_service, "renew_tasks_batch", _failing_batch)
    monkeypatch.setattr(worker_service, "TASK_RENEW_QUERY_TIMEOUT_SEC", 1.0)
    monkeypatch.setattr(worker_service, "TASK_RENEW_TICK_BUDGET_SEC", 0.05)
    monkeypatch.setattr(worker_service, "TASK_RENEW_FALLBACK_CONCURRENCY", 2)
    try:
        results = await asyncio.wait_for(
            asyncio.gather(
                batcher.renew(
                    slow_id, lease_epoch=1, lease_sec=60.0, fallback=lambda: fallback(slow_id)
                ),
                batcher.renew(
                    healthy_id,
                    lease_epoch=1,
                    lease_sec=60.0,
                    fallback=lambda: fallback(healthy_id),
                ),
                return_exceptions=True,
            ),
            timeout=1.0,
        )
        assert isinstance(results[0], TimeoutError)
        assert results[1].owned is True
    finally:
        never.set()
        await batcher.aclose()


async def test_worker_renew_fallback_defers_rows_without_slot_and_keeps_fairness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batcher = TaskHeartbeatBatcher(None, "worker-unit")  # type: ignore[arg-type]
    first_id, second_id = uuid.uuid4(), uuid.uuid4()
    calls: list[uuid.UUID] = []
    never = asyncio.Event()

    async def fallback(task_id: uuid.UUID) -> LeaseRenewal:
        calls.append(task_id)
        if task_id == first_id and len(calls) == 1:
            await never.wait()
        return LeaseRenewal(True, False, False)

    monkeypatch.setattr(worker_service, "renew_tasks_batch", _failing_batch)
    monkeypatch.setattr(worker_service, "TASK_RENEW_FALLBACK_CONCURRENCY", 1)
    monkeypatch.setattr(worker_service, "TASK_RENEW_QUERY_TIMEOUT_SEC", 1.0)
    monkeypatch.setattr(worker_service, "TASK_RENEW_TICK_BUDGET_SEC", 0.05)
    first = asyncio.create_task(
        batcher.renew(first_id, lease_epoch=1, lease_sec=60.0, fallback=lambda: fallback(first_id))
    )
    second = asyncio.create_task(
        batcher.renew(
            second_id, lease_epoch=1, lease_sec=60.0, fallback=lambda: fallback(second_id)
        )
    )
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(first, timeout=1.0)
        result = await asyncio.wait_for(second, timeout=1.0)
        assert result.owned is True
        assert calls == [first_id, second_id]
    finally:
        never.set()
        for task in (first, second):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        await batcher.aclose()


async def test_worker_heartbeat_hint_cadence_and_wake_do_not_reprobe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _RecordingHints()
    monkeypatch.setattr(worker_service, "TASK_HEARTBEAT_TICK_INTERVAL_SEC", 0.01)
    batcher = TaskHeartbeatBatcher(None, "worker-hint", hint_interval_sec=0.15)  # type: ignore[arg-type]
    try:
        batcher.register(uuid.uuid4(), 1, store)
        deadline = asyncio.get_running_loop().time() + 2.0
        while not store.calls and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert len(store.calls) == 1
        batcher._batcher.wake()  # noqa: SLF001
        await asyncio.sleep(0.05)
        assert len(store.calls) == 1, "wake must not repeat hints before cadence"
    finally:
        await batcher.aclose()


async def test_worker_renew_round_delivers_healthy_result_before_outer_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batcher = TaskHeartbeatBatcher(None, "worker-unit")  # type: ignore[arg-type]
    slow_id, healthy_id = uuid.uuid4(), uuid.uuid4()
    never = asyncio.Event()

    store = _RecordingHints()

    async def fallback(task_id: uuid.UUID, *, lease_epoch: int) -> LeaseRenewal:
        if task_id == slow_id:
            await never.wait()
        return LeaseRenewal(True, False, False)

    monkeypatch.setattr(worker_service, "renew_tasks_batch", _failing_batch)
    monkeypatch.setattr(worker_service, "TASK_RENEW_TICK_BUDGET_SEC", 0.4)
    monkeypatch.setattr(worker_service, "TASK_RENEW_QUERY_TIMEOUT_SEC", 1.0)
    worker = object.__new__(WorkerLoop)
    worker._settings = SimpleNamespace(task_lease_sec=60)
    worker._instance_id = "worker-unit"
    worker._renew_lease = fallback  # type: ignore[method-assign]
    batcher.register(slow_id, 1, store)
    batcher.register(healthy_id, 1, store)
    slow_task = asyncio.create_task(
        worker._renew_with_retry_batch(slow_id, lease_epoch=1, batcher=batcher)
    )
    healthy_task = asyncio.create_task(
        worker._renew_with_retry_batch(healthy_id, lease_epoch=1, batcher=batcher)
    )
    try:
        started = time.monotonic()
        renewal = await asyncio.wait_for(healthy_task, timeout=0.3)
        elapsed = time.monotonic() - started
        assert renewal is not None and renewal.owned is True
        assert elapsed < 0.25, f"healthy renewal delayed by slow task: {elapsed:.3f}s"
        slow_task.cancel()
        await asyncio.gather(slow_task, return_exceptions=True)
    finally:
        never.set()
        for task in (slow_task, healthy_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(slow_task, healthy_task, return_exceptions=True)
        batcher.unregister(slow_id, 1)
        batcher.unregister(healthy_id, 1)
        await batcher.aclose()


async def test_worker_cancel_probe_cadence_uses_probe_start_time_with_redis_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamps: list[float] = []

    class _DelayedStore(_RecordingHints):
        async def is_marked_many(self, task_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
            timestamps.append(time.monotonic())
            await asyncio.sleep(0.015)
            return set()

    monkeypatch.setattr(worker_service, "TASK_HEARTBEAT_TICK_INTERVAL_SEC", 0.1)
    batcher = TaskHeartbeatBatcher(None, "worker-hint-delay")  # type: ignore[arg-type]
    task_id = uuid.uuid4()
    try:
        batcher.register(task_id, 1, _DelayedStore())
        deadline = asyncio.get_running_loop().time() + 1.5
        while len(timestamps) < 3 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert len(timestamps) >= 3
        intervals = [
            timestamps[index + 1] - timestamps[index]
            for index in range(len(timestamps) - 1)
        ]
        assert max(intervals) < 0.17, intervals
        assert sum(intervals) / len(intervals) < 0.15, intervals
    finally:
        batcher.unregister(task_id, 1)
        await batcher.aclose()
