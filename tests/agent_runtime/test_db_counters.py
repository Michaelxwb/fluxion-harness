"""DB 语句/事务计数器：service × stage 归因，纯观测、不改 SQL 语义。"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict

import pytest
from muad_agent_runtime.infrastructure import db_timing
from muad_agent_runtime.infrastructure.db_timing import TimedAsyncAdaptedQueuePool, install_db_timing
from muad_api import metrics
from muad_common.db_counters import (
    DEFAULT_STAGE,
    current_stage,
    db_stage,
    install_db_counters,
    publish_db_counters,
    reset_db_counters,
    snapshot_db_counters,
)
from sqlalchemy import event, text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool, PoolProxiedConnection

pytestmark = pytest.mark.integration


def _pool(url: str, *, timeout: float = 0.2) -> AsyncEngine:
    engine = create_async_engine(
        url, poolclass=TimedAsyncAdaptedQueuePool, pool_size=1, max_overflow=0, pool_timeout=timeout,
    )
    install_db_timing(engine)
    return engine


@pytest.fixture
def pool_times(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[float]]:
    durations: dict[str, list[float]] = defaultdict(list)
    record = db_timing.record_latency

    def capture(name: str, seconds: float) -> None:
        durations[name].append(seconds)
        record(name, seconds)

    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    monkeypatch.setattr(db_timing, "record_latency", capture)
    return durations


@pytest.mark.parametrize("concurrent", [False, True], ids=["serial", "concurrent"])
async def test_single_connection_eight_round_trips_match_independent_clock(
    async_tool_datastore: dict[str, str], monkeypatch: pytest.MonkeyPatch, concurrent: bool,
    pool_times: dict[str, list[float]],
) -> None:
    engine = _pool(async_tool_datastore["database_url"], timeout=5)
    issued: list[float] = []
    returned: list[float] = []
    inner_waits: list[float] = []
    caller_bounds: list[tuple[float, float, float]] = []
    connect = AsyncAdaptedQueuePool.connect

    def measure_connect(pool: AsyncAdaptedQueuePool) -> PoolProxiedConnection:
        # SQLAlchemy 的实际取连接耗时是下界，AsyncEngine 调用还含协程和 greenlet 开销。
        started = time.perf_counter()
        entry = connect(pool)
        inner_waits.append(time.perf_counter() - started)
        return entry

    async def borrow() -> None:
        started = time.perf_counter()
        async with engine.connect():
            acquired = time.perf_counter()
            await asyncio.sleep(0.002)
            caller_bounds.append((started, acquired, time.perf_counter()))

    monkeypatch.setattr(AsyncAdaptedQueuePool, "connect", measure_connect)
    event.listen(engine.pool, "checkout", lambda *_: issued.append(time.perf_counter()))
    event.listen(engine.pool, "checkin", lambda *_: returned.append(time.perf_counter()))
    try:
        if concurrent:
            await asyncio.gather(*(borrow() for _ in range(8)))
        else:
            for _ in range(8):
                await borrow()
    finally:
        await engine.dispose()

    waits = pool_times["db_pool_checkout_seconds"]
    holds = pool_times["db_connection_hold_seconds"]
    assert len(waits) == len(holds) == len(inner_waits) == 8
    assert len(issued) == len(returned) == len(caller_bounds) == 8
    for i, (started, acquired, leaving) in enumerate(caller_bounds):
        assert inner_waits[i] <= waits[i] <= acquired - started
        assert leaving - acquired <= holds[i] <= returned[i] - issued[i]
    samples = metrics.render_metrics().splitlines()
    assert 'db_pool_checkout_total{status="ok"} 8' in samples
    assert "db_pool_checkout_seconds_count 8" in samples
    assert "db_connection_hold_seconds_count 8" in samples


async def test_overlapping_pool_holds_survive_invalidation_and_detach(
    async_tool_datastore: dict[str, str], pool_times: dict[str, list[float]],
) -> None:
    first, second = (_pool(async_tool_datastore["database_url"]) for _ in range(2))
    holds = pool_times[db_timing.DB_CONNECTION_HOLD_SECONDS]
    try:
        async with first.connect() as original:
            start = time.perf_counter()
            await asyncio.sleep(0)
            async with second.connect() as other:
                overlap = time.perf_counter()
                await original.invalidate()
                assert len(holds) == 1 and holds[0] >= overlap - start
                async with first.connect() as replacement:
                    assert await replacement.scalar(text("SELECT 1")) == 1
                assert len(holds) == 2
                before_detach = time.perf_counter()
                await other.run_sync(lambda connection: connection.detach())
                assert len(holds) == 3 and holds[-1] >= before_detach - overlap
    finally:
        await first.dispose()
        await second.dispose()
    assert "db_connection_hold_seconds_count 3" in metrics.render_metrics().splitlines()


async def test_pool_counts_overlapping_waiters_timeout_cancellation_and_failed_checkout(
    async_tool_datastore: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _pool(async_tool_datastore["database_url"])
    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())

    async def acquire() -> None:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    def refuse_checkout(*args: object) -> None:
        raise RuntimeError("checkout rejected")

    try:
        async with engine.connect():
            waiting = asyncio.create_task(acquire())
            cancelled = asyncio.create_task(acquire())
            await asyncio.sleep(0)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            with pytest.raises(PoolTimeout):
                await waiting
        event.listen(engine.sync_engine.pool, "checkout", refuse_checkout, once=True)
        with pytest.raises(RuntimeError, match="checkout rejected"):
            await acquire()
        await acquire()
    finally:
        await engine.dispose()
    samples = metrics.render_metrics().splitlines()
    assert "db_pool_checkout_seconds_count 5" in samples
    assert "db_connection_hold_seconds_count 2" in samples
    assert 'db_pool_checkout_total{status="ok"} 2' in samples
    for status in ("cancelled", "timeout", "failed"):
        assert f'db_pool_checkout_total{{status="{status}"}} 1' in samples


async def test_pool_internal_retry_counts_once_and_nested_pool_counts_separately(
    async_tool_datastore: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = (_pool(async_tool_datastore["database_url"]) for _ in range(2))
    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    pool = first.sync_engine.pool
    assert isinstance(pool, AsyncAdaptedQueuePool)
    original = pool._inc_overflow
    retried = False

    def lose_first_slot() -> bool:
        nonlocal retried
        if retried:
            return original()
        retried = True
        with second.sync_engine.connect() as nested:
            assert nested.scalar(text("SELECT 1")) == 1
        return False  # QueuePool retries _do_get when another caller wins the slot.

    monkeypatch.setattr(pool, "_inc_overflow", lose_first_slot)
    try:
        async with first.connect() as connection:
            await connection.invalidate()
    finally:
        await first.dispose()
        await second.dispose()
    assert retried
    samples = metrics.render_metrics().splitlines()
    assert "db_pool_checkout_seconds_count 2" in samples
    assert "db_connection_hold_seconds_count 2" in samples
    assert 'db_pool_checkout_total{status="ok"} 2' in samples


def test_stage_context_defaults_and_nests() -> None:
    assert current_stage() == DEFAULT_STAGE
    with db_stage("model"):
        assert current_stage() == "model"
        with db_stage("admission"):
            assert current_stage() == "admission"
        assert current_stage() == "model"
    assert current_stage() == DEFAULT_STAGE


def test_unknown_stage_falls_back_to_background() -> None:
    with db_stage("not-a-stage"):
        assert current_stage() == DEFAULT_STAGE


async def test_counter_attributes_statements_and_transactions(
    async_tool_datastore: dict[str, str],
) -> None:
    engine = create_async_engine(async_tool_datastore["database_url"])
    install_db_counters(engine, service="test")
    reset_db_counters()
    try:
        with db_stage("model"):
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 2"))
    finally:
        await engine.dispose()

    counts = snapshot_db_counters()
    assert counts[("test", "model", "statement")] >= 1
    assert counts[("test", "model", "transaction")] >= 1
    assert counts[("test", DEFAULT_STAGE, "statement")] >= 1
    assert counts[("test", DEFAULT_STAGE, "transaction")] >= 1


async def test_publish_uses_service_and_stage_labels(
    async_tool_datastore: dict[str, str],
) -> None:
    engine = create_async_engine(async_tool_datastore["database_url"])
    install_db_counters(engine, service="test")
    reset_db_counters()
    try:
        with db_stage("event"):
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
    finally:
        await engine.dispose()

    published: list[tuple[str, float, dict[str, str] | None]] = []
    publish_db_counters(
        lambda name, value, labels: published.append((name, value, labels))
    )
    statements = [
        item for item in published if item[0] == "db_statements_total"
    ]
    transactions = [
        item for item in published if item[0] == "db_transactions_total"
    ]
    assert any(
        labels == {"service": "test", "stage": "event"}
        for _, _, labels in statements
    )
    assert any(
        labels == {"service": "test", "stage": "event"}
        for _, _, labels in transactions
    )
