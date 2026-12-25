"""TASK-016 (FEAT-19): process-local TickBatcher and Runtime batch hint/renewal.

真实边界：真实 PostgreSQL 行与 SQLAlchemy 语句捕获；仅 Redis hint store 用内存替身验证
一次批量 MGET 与失败回退，不触碰真实 Redis/网络。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application import run_service as run_service_module
from muad_agent_runtime.application.async_tools.continuation_service import ExecutionIdentity
from muad_agent_runtime.application.run_service import (
    BatchRunRenewRequest,
    RunTickCoordinator,
    rebuild_run_tick_coordinator,
    renew_runs_batch,
    run_tick_coordinator,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Conversation, RunRecord
from muad_common import TickBatcher

from agent_runtime.conftest import TenantContext

pytestmark = pytest.mark.integration


def _capture_sql():
    statements: list[str] = []
    engine = get_session_factory().kw["bind"]

    def before_execute(connection, cursor, statement, parameters, execution_context, executemany):
        statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", before_execute)
    try:
        yield statements
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", before_execute)


async def _seed_run(
    tenant: TenantContext,
    *,
    lease_owner: str = "owner-batch",
    epoch: int = 2,
    lease_until: datetime | None = None,
    deadline_at: datetime | None = None,
) -> RunRecord:
    now = datetime.now(UTC)
    async with get_session_factory()() as session:
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=uuid.uuid4(),
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="RUNNING",
            input_text="probe",
            start_time=now,
            deadline_at=deadline_at if deadline_at is not None else now + timedelta(minutes=5),
            trace_id=uuid.uuid4().hex,
            cancel_requested=False,
            lease_owner=lease_owner,
            execution_epoch=epoch,
            lease_until=lease_until if lease_until is not None else now + timedelta(minutes=1),
        )
        session.add(run)
        await session.commit()
        return run


async def _wait_until(predicate, *, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached in time")


async def test_tick_batcher_snapshots_active_registry_and_stops_when_empty() -> None:
    ticks: list[list[int]] = []
    intervals: list[float] = []

    async def tick(entries) -> None:
        ticks.append([entry.value for entry in entries])
        intervals.append(time.monotonic())

    batcher = TickBatcher(interval_sec=0.02, tick=tick, name="unit-batcher")
    try:
        for value in (1, 2, 3):
            batcher.register(f"k{value}", value)
        await _wait_until(lambda: bool(ticks))
        assert sorted(ticks[0]) == [1, 2, 3]
        assert all(entry.last_tick_at > 0 for entry in batcher.entries())
        assert batcher.ticks >= 1

        batcher.unregister("k2")
        await _wait_until(lambda: len(ticks) >= 2)
        assert 2 not in ticks[-1] and sorted(ticks[-1]) == [1, 3]

        batcher.unregister("k1")
        batcher.unregister("k3")
        await _wait_until(lambda: batcher._task is None)  # noqa: SLF001 - observe loop exit

        before = len(ticks)
        batcher.wake()
        await _wait_until(lambda: len(ticks) == before + 1)
        assert ticks[-1] == []
    finally:
        await batcher.aclose()


async def test_tick_batcher_callback_failure_is_visible_and_loop_survives() -> None:
    calls = 0
    recovered = asyncio.Event()

    async def tick(_entries) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient")
        recovered.set()

    batcher = TickBatcher(interval_sec=0.02, tick=tick, name="failing-batcher")
    try:
        batcher.register("k", 1)
        await asyncio.wait_for(recovered.wait(), timeout=2)
        assert batcher.failures == 1
        assert batcher.last_error is None
        assert batcher.ticks >= 2
    finally:
        await batcher.aclose()


async def test_batch_renew_runs_uses_one_ordered_pg_clock_statement(
    tenant: TenantContext,
) -> None:
    now = datetime.now(UTC)
    first = await _seed_run(tenant, lease_until=now + timedelta(seconds=30))
    second = await _seed_run(tenant, lease_until=now + timedelta(seconds=30))
    expired = await _seed_run(tenant, lease_until=now - timedelta(seconds=1))
    deadline_passed = await _seed_run(
        tenant,
        lease_until=now + timedelta(seconds=30),
        deadline_at=now - timedelta(seconds=1),
    )
    requests = [
        BatchRunRenewRequest(tenant.tenant_id, run.id, "owner-batch", 2, 60)
        for run in (first, second, expired, deadline_passed)
    ]
    requests.append(BatchRunRenewRequest(tenant.tenant_id, first.id, "stale-owner", 2, 60))
    requests.append(BatchRunRenewRequest(tenant.tenant_id, first.id, "owner-batch", 1, 60))

    statements: list[str] = []
    engine = get_session_factory().kw["bind"]

    def before_execute(connection, cursor, statement, parameters, execution_context, executemany):
        statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", before_execute)
    try:
        results = await renew_runs_batch(requests)
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", before_execute)

    assert len(statements) == 1
    sql = statements[0]
    assert "ORDER BY r.tenant_id, r.id" in sql
    assert "FOR UPDATE OF r" in sql
    assert "clock_timestamp()" in sql
    assert results[(tenant.tenant_id, first.id, "owner-batch", 2)] is True
    assert results[(tenant.tenant_id, second.id, "owner-batch", 2)] is True
    assert results[(tenant.tenant_id, expired.id, "owner-batch", 2)] is False
    assert results[(tenant.tenant_id, deadline_passed.id, "owner-batch", 2)] is False
    assert results[(tenant.tenant_id, first.id, "stale-owner", 2)] is False
    assert results[(tenant.tenant_id, first.id, "owner-batch", 1)] is False

    async with get_session_factory()() as session:
        refreshed_first = await session.get(RunRecord, first.id)
        refreshed_second = await session.get(RunRecord, second.id)
        refreshed_expired = await session.get(RunRecord, expired.id)
        refreshed_deadline = await session.get(RunRecord, deadline_passed.id)
    assert refreshed_first.lease_until is not None
    assert refreshed_first.lease_until > now + timedelta(seconds=30)
    assert refreshed_second.lease_until is not None
    assert refreshed_second.lease_until > now + timedelta(seconds=30)
    assert refreshed_expired.lease_until == expired.lease_until
    assert refreshed_deadline.lease_until == deadline_passed.lease_until


@dataclass
class _FakeHintStore:
    hits: set[uuid.UUID]
    calls: list[list[uuid.UUID]]
    fail: Exception | None = None
    single_calls: int = 0

    async def is_set_many(self, run_ids):
        ids = list(run_ids)
        self.calls.append(ids)
        if self.fail is not None:
            raise self.fail
        return set(ids) & self.hits

    async def is_set(self, run_id):
        self.single_calls += 1
        return run_id in self.hits

    async def set(self, run_id):
        return None

    async def aclose(self):
        return None


class _FakeProbeCoordinator:
    def __init__(self, cancelled: set[uuid.UUID]) -> None:
        self.cancelled = cancelled
        self.calls: list[ExecutionIdentity] = []

    async def check(self, identity: ExecutionIdentity) -> bool:
        self.calls.append(identity)
        return identity.run_id in self.cancelled


async def test_runtime_coordinator_batches_redis_hints_and_pg_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = []
    for _ in range(3):
        runs.append(
            SimpleNamespace(
                id=uuid.uuid4(),
                tenant_id="tenant-a",
                lease_owner="owner-a",
                execution_epoch=1,
            )
        )
    hit_id = runs[1].id
    store = _FakeHintStore(hits={hit_id}, calls=[])
    probe = _FakeProbeCoordinator(cancelled={hit_id})
    monkeypatch.setattr(run_service_module, "cancel_probe_coordinator", lambda: probe)
    coordinator = RunTickCoordinator()
    try:
        for run in runs:
            coordinator.register(run, hint_store=store, lease_sec=60)  # type: ignore[arg-type]
        await _wait_until(lambda: bool(probe.calls))
        assert len(store.calls) == 1
        assert sorted(store.calls[0], key=str) == sorted([run.id for run in runs], key=str)
        assert store.single_calls == 0
        assert [call.run_id for call in probe.calls] == [hit_id]
        assert await coordinator.hinted_or_cancelled(hit_id) is True
        assert await coordinator.hinted_or_cancelled(runs[0].id) is False
    finally:
        for run in runs:
            coordinator.unregister(run.id)
        await coordinator.aclose()


async def test_runtime_coordinator_redis_failure_degrades_to_hint_miss_without_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    run = SimpleNamespace(
        id=uuid.uuid4(), tenant_id="tenant-a", lease_owner="owner-a", execution_epoch=1
    )
    store = _FakeHintStore(hits=set(), calls=[], fail=RedisConnectionError("redis down"))
    probe = _FakeProbeCoordinator(cancelled=set())
    monkeypatch.setattr(run_service_module, "cancel_probe_coordinator", lambda: probe)
    coordinator = RunTickCoordinator()
    try:
        coordinator.register(run, hint_store=store, lease_sec=60)  # type: ignore[arg-type]
        await _wait_until(lambda: len(store.calls) >= 2)
        assert await coordinator.hinted_or_cancelled(run.id) is False
        assert probe.calls == []
        # Redis 故障不能阻断 PG 权威兜底路径。
        assert await coordinator.confirm_cancel(
            run.id, ExecutionIdentity("tenant-a", run.id, "owner-a", 1)
        ) is False
        assert len(probe.calls) == 1
    finally:
        coordinator.unregister(run.id)
        await coordinator.aclose()


async def test_runtime_coordinator_batches_renewal_requests_into_one_sql(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    first = await _seed_run(tenant, lease_until=now + timedelta(seconds=30))
    second = await _seed_run(tenant, lease_until=now + timedelta(seconds=30))
    await rebuild_run_tick_coordinator()
    coordinator = run_tick_coordinator()
    engine = get_session_factory().kw["bind"]
    statements: list[str] = []

    def before_execute(connection, cursor, statement, parameters, execution_context, executemany):
        statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", before_execute)
    try:
        identities = [
            ExecutionIdentity(tenant.tenant_id, run.id, "owner-batch", 2)
            for run in (first, second)
        ]
        results = await asyncio.gather(
            *(coordinator.renew(identity, lease_sec=60) for identity in identities)
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", before_execute)
        await rebuild_run_tick_coordinator()

    assert results == [True, True]
    batch_sql = [sql for sql in statements if "WITH requested AS" in sql]
    assert len(batch_sql) == 1, statements
    assert "ORDER BY r.tenant_id, r.id" in batch_sql[0]


async def test_runtime_coordinator_batch_db_failure_falls_back_per_row(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    first = await _seed_run(tenant, lease_until=now + timedelta(seconds=30))
    second = await _seed_run(tenant, lease_until=now + timedelta(seconds=30))
    await rebuild_run_tick_coordinator()
    coordinator = run_tick_coordinator()
    attempts = 0

    async def failing_batch(requests):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("batch failed")

    monkeypatch.setattr(run_service_module, "renew_runs_batch", failing_batch)
    engine = get_session_factory().kw["bind"]
    statements: list[str] = []

    def before_execute(connection, cursor, statement, parameters, execution_context, executemany):
        statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", before_execute)
    try:
        identities = [
            ExecutionIdentity(tenant.tenant_id, run.id, "owner-batch", 2)
            for run in (first, second)
        ]
        results = await asyncio.gather(
            *(coordinator.renew(identity, lease_sec=60) for identity in identities)
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", before_execute)
        await rebuild_run_tick_coordinator()

    assert attempts == 1
    assert results == [True, True]
    assert len([sql for sql in statements if "UPDATE runtime.run_record" in sql]) == 2


async def test_runtime_coordinator_hint_timeout_does_not_starve_renewals(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    run = await _seed_run(tenant, lease_until=now + timedelta(seconds=30))
    await rebuild_run_tick_coordinator()
    coordinator = run_tick_coordinator()
    never = asyncio.Event()

    class _HangingHintStore:
        async def is_set_many(self, run_ids):
            await never.wait()
            return set()

        async def is_set(self, run_id):
            await never.wait()
            return False

        async def set(self, run_id):
            return None

        async def aclose(self):
            return None

    monkeypatch.setattr(run_service_module, "RUN_CANCEL_HINT_TIMEOUT_SEC", 0.03)
    monkeypatch.setattr(run_service_module, "cancel_probe_coordinator", lambda: _FakeProbeCoordinator(set()))
    coordinator.register(run, hint_store=_HangingHintStore(), lease_sec=60)  # type: ignore[arg-type]
    try:
        result = await asyncio.wait_for(
            coordinator.renew(
                ExecutionIdentity(tenant.tenant_id, run.id, "owner-batch", 2),
                lease_sec=60,
            ),
            timeout=2.0,
        )
        assert result is True
    finally:
        coordinator.unregister(run.id)
        await rebuild_run_tick_coordinator()


async def test_runtime_renewal_budget_requeues_remaining_requests_without_starvation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application.run_service import _RenewRequest

    coordinator = RunTickCoordinator()
    processed: list[str] = []
    futures: list[asyncio.Future[bool]] = []

    async def slow_chunk(chunk):
        processed.append(chunk[0].identity.owner)
        for request in chunk:
            if not request.future.done():
                request.future.set_result(True)

    monkeypatch.setattr(coordinator, "_renew_chunk", slow_chunk)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_BATCH_SIZE", 1)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_TICK_BUDGET_SEC", 0.0)
    for index in range(3):
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        futures.append(future)
        coordinator._pending_renewals.append(
            _RenewRequest(
                identity=ExecutionIdentity(
                    "tenant-a", uuid.uuid4(), f"owner-{index}", 1
                ),
                lease_sec=60,
                future=future,
            )
        )
    await coordinator._tick_renewals()
    assert processed == ["owner-0"]
    assert len(coordinator._pending_renewals) == 2
    assert futures[0].done()
    await coordinator._tick_renewals()
    assert processed == ["owner-0", "owner-1"]
    assert len(coordinator._pending_renewals) == 1
    await coordinator._tick_renewals()
    assert processed == ["owner-0", "owner-1", "owner-2"]
    await coordinator.aclose()


async def test_runtime_renewal_cancellation_and_errors_complete_pending_futures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application.run_service import _RenewRequest

    for error in (asyncio.CancelledError(), RuntimeError("tick failed")):
        coordinator = RunTickCoordinator()
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        coordinator._pending_renewals.append(
            _RenewRequest(
                identity=ExecutionIdentity("tenant-a", uuid.uuid4(), "owner-a", 1),
                lease_sec=60,
                future=future,
            )
        )

        async def failing_chunk(chunk, error=error):
            raise error

        monkeypatch.setattr(coordinator, "_renew_chunk", failing_chunk)
        with pytest.raises(type(error)):
            await coordinator._tick_renewals()
        assert future.done(), "pending renewal must never hang after tick failure"
        if not future.cancelled():
            with pytest.raises(type(error)):
                future.result()
        await coordinator.aclose()


async def test_runtime_renewal_query_timeout_falls_back_per_row_and_isolates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator = RunTickCoordinator()
    never = asyncio.Event()
    good_run = uuid.uuid4()
    bad_run = uuid.uuid4()
    calls: list[uuid.UUID] = []

    async def hanging_batch(requests):
        await never.wait()
        return {}

    async def fallback(factory, identity, *, lease_sec):
        calls.append(identity.run_id)
        if identity.run_id == bad_run:
            raise RuntimeError("row lease failed")
        return True

    monkeypatch.setattr(run_service_module, "renew_runs_batch", hanging_batch)
    monkeypatch.setattr(run_service_module, "renew_execution", fallback)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_QUERY_TIMEOUT_SEC", 0.03)
    try:
        results = await asyncio.wait_for(
            asyncio.gather(
                coordinator.renew(
                    ExecutionIdentity("tenant-a", good_run, "owner-a", 1), lease_sec=60
                ),
                coordinator.renew(
                    ExecutionIdentity("tenant-a", bad_run, "owner-a", 1), lease_sec=60
                ),
                return_exceptions=True,
            ),
            timeout=1.0,
        )
    finally:
        await coordinator.aclose()
    assert results[0] is True
    assert isinstance(results[1], RuntimeError)
    assert set(calls) == {good_run, bad_run}


async def test_runtime_cancel_confirmation_timeout_does_not_starve_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = SimpleNamespace(
        id=uuid.uuid4(), tenant_id="tenant-a", lease_owner="owner-a", execution_epoch=1
    )
    store = _FakeHintStore(hits={run.id}, calls=[])
    never = asyncio.Event()

    class HangingProbe:
        async def check(self, identity):
            await never.wait()
            return True

    monkeypatch.setattr(run_service_module, "cancel_probe_coordinator", lambda: HangingProbe())
    monkeypatch.setattr(run_service_module, "RUN_CANCEL_CONFIRM_TIMEOUT_SEC", 0.03)
    coordinator = RunTickCoordinator()
    try:
        coordinator.register(run, hint_store=store, lease_sec=60)  # type: ignore[arg-type]
        await _wait_until(lambda: bool(store.calls))
        await asyncio.sleep(0.08)
        entry = coordinator._entries[run.id]
        assert entry.hint is True
        assert entry.cancelled is False
    finally:
        coordinator.unregister(run.id)
        await coordinator.aclose()


async def test_runtime_coordinator_close_cancels_pending_and_rejects_new_renewals() -> None:
    coordinator = RunTickCoordinator()
    never = asyncio.Event()

    async def hanging_batch(requests):
        await never.wait()
        return {}

    import muad_agent_runtime.application.run_service as module

    original = module.renew_runs_batch
    module.renew_runs_batch = hanging_batch
    try:
        pending = asyncio.create_task(
            coordinator.renew(
                ExecutionIdentity("tenant-a", uuid.uuid4(), "owner-a", 1), lease_sec=60
            )
        )
        await asyncio.sleep(0.02)
        await coordinator.aclose()
        with pytest.raises((asyncio.CancelledError, TimeoutError)):
            await pending
        with pytest.raises(RuntimeError, match="closed"):
            await coordinator.renew(
                ExecutionIdentity("tenant-a", uuid.uuid4(), "owner-a", 1), lease_sec=60
            )
    finally:
        module.renew_runs_batch = original


async def test_cancel_probe_coordinator_query_timeout_returns_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application.run_service import CancelProbeCoordinator

    coordinator = CancelProbeCoordinator()
    never = asyncio.Event()

    async def hanging_query(batch):
        await never.wait()
        return []

    monkeypatch.setattr(coordinator, "_query", hanging_query)
    monkeypatch.setattr(run_service_module, "CANCEL_PROBE_QUERY_TIMEOUT_SEC", 0.03)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            coordinator.check(
                ExecutionIdentity("tenant-a", uuid.uuid4(), "owner-a", 1)
            ),
            timeout=1.0,
        )


async def test_runtime_renew_fallback_isolates_slow_row_and_prioritizes_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application.run_service import _RenewRequest

    coordinator = RunTickCoordinator()
    slow_id = uuid.uuid4()
    healthy_id = uuid.uuid4()
    never = asyncio.Event()

    async def failing_batch(requests):
        raise RuntimeError("batch timeout simulated")

    async def fallback(factory, identity, *, lease_sec):
        if identity.run_id == slow_id:
            await never.wait()
        return True

    monkeypatch.setattr(run_service_module, "renew_runs_batch", failing_batch)
    monkeypatch.setattr(run_service_module, "renew_execution", fallback)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_QUERY_TIMEOUT_SEC", 1.0)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_TICK_BUDGET_SEC", 0.05)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_FALLBACK_CONCURRENCY", 2)
    slow_future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    healthy_future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    coordinator._pending_renewals.extend(  # noqa: SLF001
        [
            _RenewRequest(
                identity=ExecutionIdentity("tenant-a", slow_id, "owner-a", 1),
                lease_sec=60,
                future=slow_future,
            ),
            _RenewRequest(
                identity=ExecutionIdentity("tenant-a", healthy_id, "owner-a", 1),
                lease_sec=60,
                future=healthy_future,
            ),
        ]
    )
    try:
        await asyncio.wait_for(coordinator._tick_renewals(), timeout=1.0)  # noqa: SLF001
        assert healthy_future.done() and healthy_future.result() is True
        assert slow_future.done()
        with pytest.raises(TimeoutError):
            slow_future.result()
    finally:
        never.set()
        await coordinator.aclose()


async def test_runtime_renew_fallback_defers_rows_without_slot_and_keeps_fairness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application.run_service import _RenewRequest

    coordinator = RunTickCoordinator()
    first_id, second_id = uuid.uuid4(), uuid.uuid4()
    calls: list[uuid.UUID] = []
    active: set[uuid.UUID] = set()
    never = asyncio.Event()

    async def failing_batch(requests):
        raise RuntimeError("batch failed")

    async def fallback(factory, identity, *, lease_sec):
        calls.append(identity.run_id)
        if identity.run_id == first_id and not active:
            await never.wait()
        return True

    monkeypatch.setattr(run_service_module, "renew_runs_batch", failing_batch)
    monkeypatch.setattr(run_service_module, "renew_execution", fallback)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_FALLBACK_CONCURRENCY", 1)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_QUERY_TIMEOUT_SEC", 1.0)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_TICK_BUDGET_SEC", 0.05)
    first: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    second: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    coordinator._pending_renewals.extend(  # noqa: SLF001
        [
            _RenewRequest(
                identity=ExecutionIdentity("tenant-a", first_id, "owner-a", 1),
                lease_sec=60,
                future=first,
            ),
            _RenewRequest(
                identity=ExecutionIdentity("tenant-a", second_id, "owner-a", 1),
                lease_sec=60,
                future=second,
            ),
        ]
    )
    try:
        await asyncio.wait_for(coordinator._tick_renewals(), timeout=1.0)  # noqa: SLF001
        assert first.done()
        with pytest.raises(TimeoutError):
            first.result()
        assert not second.done(), "unstarted row must remain pending for the next tick"
        assert [item.identity.run_id for item in coordinator._pending_renewals] == [second_id]
        active.add(first_id)
        await asyncio.wait_for(coordinator._tick_renewals(), timeout=1.0)  # noqa: SLF001
        assert second.done() and second.result() is True
        assert calls == [first_id, second_id]
    finally:
        never.set()
        await coordinator.aclose()


async def test_tick_batcher_register_does_not_wake_existing_loop_and_staggered_register_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks: list[list[int]] = []

    async def tick(entries) -> None:
        ticks.append(sorted(entry.value for entry in entries))

    batcher = TickBatcher(interval_sec=0.15, tick=tick, name="staggered")
    try:
        batcher.register("first", 1)
        await _wait_until(lambda: bool(ticks))
        before = len(ticks)
        batcher.register("second", 2)
        batcher.register("third", 3)
        await asyncio.sleep(0.04)
        assert len(ticks) == before, "registration changes must only update memory"

        runs = [
            SimpleNamespace(
                id=uuid.uuid4(), tenant_id="tenant-a", lease_owner="owner-a", execution_epoch=1
            )
            for _ in range(8)
        ]
        store = _FakeHintStore(hits=set(), calls=[])
        monkeypatch.setattr(run_service_module, "RUN_TICK_INTERVAL_SEC", 0.15)
        monkeypatch.setattr(
            run_service_module,
            "cancel_probe_coordinator",
            lambda: _FakeProbeCoordinator(set()),
        )
        coordinator = RunTickCoordinator()
        try:
            for index, run in enumerate(runs):
                coordinator.register(run, hint_store=store, lease_sec=60)  # type: ignore[arg-type]
                if index:
                    await asyncio.sleep(0.006)
            await _wait_until(
                lambda: sum(len(call) for call in store.calls) >= len(runs), timeout=2.0
            )
            assert sum(len(call) for call in store.calls) <= 2 * len(runs)
            assert len(store.calls) <= 2
        finally:
            for run in runs:
                coordinator.unregister(run.id)
            await coordinator.aclose()
    finally:
        await batcher.aclose()


async def test_runtime_renew_wake_does_not_reprobe_cancel_hints(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    run = await _seed_run(tenant, lease_until=now + timedelta(seconds=30))
    await rebuild_run_tick_coordinator()
    coordinator = run_tick_coordinator()
    store = _FakeHintStore(hits=set(), calls=[])
    probe = _FakeProbeCoordinator(set())
    monkeypatch.setattr(run_service_module, "cancel_probe_coordinator", lambda: probe)
    try:
        coordinator.register(run, hint_store=store, lease_sec=60)  # type: ignore[arg-type]
        await _wait_until(lambda: len(store.calls) == 1)
        result = await coordinator.renew(
            ExecutionIdentity(tenant.tenant_id, run.id, "owner-batch", 2), lease_sec=60
        )
        assert result is True
        await asyncio.sleep(0.05)
        assert len(store.calls) == 1, "renewal wake must not repeat due cancel hints"
    finally:
        coordinator.unregister(run.id)
        await rebuild_run_tick_coordinator()


async def test_run_service_renew_round_delivers_healthy_result_before_outer_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application.run_service import RunService

    await rebuild_run_tick_coordinator()
    slow_id, healthy_id = uuid.uuid4(), uuid.uuid4()
    never = asyncio.Event()
    slow_run = SimpleNamespace(
        id=slow_id, tenant_id="tenant-a", lease_owner="owner-a", execution_epoch=1
    )
    healthy_run = SimpleNamespace(
        id=healthy_id, tenant_id="tenant-a", lease_owner="owner-a", execution_epoch=1
    )

    async def failing_batch(requests):
        raise RuntimeError("batch query failed")

    async def fallback(factory, identity, *, lease_sec):
        if identity.run_id == slow_id:
            await never.wait()
        return True

    monkeypatch.setattr(run_service_module, "renew_runs_batch", failing_batch)
    monkeypatch.setattr(run_service_module, "renew_execution", fallback)
    service = object.__new__(RunService)
    service._settings = SimpleNamespace(run_lease_sec=60, run_heartbeat_sec=1)
    loop = asyncio.get_running_loop()
    slow_task = asyncio.create_task(
        service._renew_lease_round(slow_run, deadline=loop.time() + 0.4)  # type: ignore[arg-type]
    )
    healthy_task = asyncio.create_task(
        service._renew_lease_round(healthy_run, deadline=loop.time() + 0.4)  # type: ignore[arg-type]
    )
    try:
        started = time.monotonic()
        outcome, pending = await asyncio.wait_for(healthy_task, timeout=0.3)
        elapsed = time.monotonic() - started
        assert outcome == "renewed"
        assert pending is None
        assert elapsed < 0.25, f"healthy renewal was delayed by slow sibling: {elapsed:.3f}s"
        slow_outcome, slow_pending = await asyncio.wait_for(slow_task, timeout=1.0)
        assert slow_outcome == "exhausted"
        if slow_pending is not None:
            await service._cancel_renew_task(slow_pending)
    finally:
        never.set()
        for task in (slow_task, healthy_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(slow_task, healthy_task, return_exceptions=True)
        await rebuild_run_tick_coordinator()


async def test_run_service_renew_round_reserves_fallback_time_before_batch_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application.run_service import RunService

    await rebuild_run_tick_coordinator()
    run_id = uuid.uuid4()
    run = SimpleNamespace(
        id=run_id, tenant_id="tenant-a", lease_owner="owner-a", execution_epoch=1
    )
    never = asyncio.Event()
    batch_timed_out = asyncio.Event()

    async def hanging_batch(requests):
        try:
            await never.wait()
            return {}
        except asyncio.CancelledError:
            batch_timed_out.set()
            raise

    async def fast_fallback(factory, identity, *, lease_sec):
        return True

    monkeypatch.setattr(run_service_module, "renew_runs_batch", hanging_batch)
    monkeypatch.setattr(run_service_module, "renew_execution", fast_fallback)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_QUERY_TIMEOUT_SEC", 1.0)
    monkeypatch.setattr(run_service_module, "RUN_RENEW_TICK_BUDGET_SEC", 0.4)
    service = object.__new__(RunService)
    service._settings = SimpleNamespace(run_lease_sec=60, run_heartbeat_sec=1)
    loop = asyncio.get_running_loop()
    try:
        started = time.monotonic()
        outcome, pending = await asyncio.wait_for(
            service._renew_lease_round(run, deadline=loop.time() + 0.4),  # type: ignore[arg-type]
            timeout=0.35,
        )
        elapsed = time.monotonic() - started
        assert outcome == "renewed"
        assert pending is None
        assert elapsed < 0.35, "batch timeout must reserve time for per-row fallback"
        assert elapsed >= 0.1, "batch query should still get its reserved primary budget"
    finally:
        never.set()
        await rebuild_run_tick_coordinator()


async def test_runtime_cancel_probe_cadence_uses_probe_start_time_with_redis_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamps: list[float] = []

    class _DelayedStore:
        async def is_set_many(self, run_ids):
            timestamps.append(time.monotonic())
            await asyncio.sleep(0.015)
            return set()

        async def is_set(self, run_id):
            return False

        async def set(self, run_id):
            return None

        async def aclose(self):
            return None

    monkeypatch.setattr(run_service_module, "RUN_TICK_INTERVAL_SEC", 0.1)
    monkeypatch.setattr(
        run_service_module, "cancel_probe_coordinator", lambda: _FakeProbeCoordinator(set())
    )
    run = SimpleNamespace(
        id=uuid.uuid4(), tenant_id="tenant-a", lease_owner="owner-a", execution_epoch=1
    )
    coordinator = RunTickCoordinator()
    try:
        coordinator.register(run, hint_store=_DelayedStore(), lease_sec=60)  # type: ignore[arg-type]
        await _wait_until(lambda: len(timestamps) >= 3, timeout=1.5)
        intervals = [
            timestamps[index + 1] - timestamps[index]
            for index in range(len(timestamps) - 1)
        ]
        assert intervals and max(intervals) < 0.17, intervals
        assert sum(intervals) / len(intervals) < 0.15, intervals
    finally:
        coordinator.unregister(run.id)
        await coordinator.aclose()


@pytest.mark.asyncio
async def test_expired_renewal_never_requeues_or_expires_a_healthy_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_runtime.application.run_service import _RenewRequest

    coordinator = RunTickCoordinator()
    identity = ExecutionIdentity("tenant-a", uuid.uuid4(), "owner", 1)
    loop = asyncio.get_running_loop()
    expired, healthy = loop.create_future(), loop.create_future()

    async def batch(items):
        assert len(items) == 1
        return {("tenant-a", identity.run_id, "owner", 1): True}

    monkeypatch.setattr(run_service_module, "renew_runs_batch", batch)
    coordinator._pending_renewals.extend([
        _RenewRequest(identity, 60, expired, loop.time() - 1),
        _RenewRequest(identity, 60, healthy, loop.time() + 1),
    ])
    await coordinator._tick_renewals()
    with pytest.raises(TimeoutError):
        expired.result()
    assert healthy.result() is True
    assert not coordinator._pending_renewals
    await coordinator.aclose()
