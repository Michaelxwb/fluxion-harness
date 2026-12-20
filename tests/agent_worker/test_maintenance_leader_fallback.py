"""TASK-012：维护循环 Redis leader + PG 跨周期降级、连接安全与指标。

真实边界：隔离 PostgreSQL 上的会话级 advisory lock / 行状态、真实 Redis compare-owner
（不可用路径用显式 ``LeaderUnavailable`` 故障注入）；不 mock 存储或锁语义。
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from muad_agent_worker.metrics import (
    MAINTENANCE_LEADER_COORDINATION_METRIC,
    MAINTENANCE_SCAN_METRIC,
    install_worker_metrics,
)
from muad_agent_worker.scheduler.service import SchedulerLoop
from muad_agent_worker.worker.human_timeouts import HumanTimeoutLoop
from muad_agent_worker.worker.leader_fallback import (
    MAINTENANCE_FALLBACK_CONNECTION_BUDGET,
    MAINTENANCE_LOOP_NAMES,
    MaintenanceLeaderLoop,
    build_maintenance_fallback_engine,
    fallback_lock_key,
)
from muad_agent_worker.worker.service import WorkerLoop
from muad_api import render_metrics
from muad_common import SharedSettings
from muad_common.leader_election import (
    LeaderUnavailable,
    RedisLeaderElector,
    leader_lease,
)
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from agent_worker.conftest import TenantContext
from agent_worker.helpers import (
    fetch_events,
    fetch_task,
    persist_task,
    retry_safe_snapshot,
)

pytestmark = pytest.mark.integration

_BASE_METRIC = re.compile(
    r"^(?P<name>[A-Za-z_:][A-Za-z0-9_:]*)(?:\{(?P<labels>.*)\})?\s+(?P<value>[0-9eE+\-.]+)$"
)


@pytest.fixture(autouse=True)
def _worker_metrics_installed() -> None:
    install_worker_metrics(FastAPI())


def _metric(text: str, name: str, **labels: str) -> float:
    expected = {key: str(value) for key, value in labels.items()}
    total = 0.0
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        matched = _BASE_METRIC.match(line.strip())
        if matched is None or matched.group("name") != name:
            continue
        parsed: dict[str, str] = {}
        raw = matched.group("labels")
        if raw:
            for pair in raw.split(","):
                key, _, value = pair.partition("=")
                parsed[key.strip()] = value.strip().strip('"')
        if parsed == expected:
            total += float(matched.group("value"))
    return total


def _delta(after: str, before: str, name: str, **labels: str) -> float:
    return _metric(after, name, **labels) - _metric(before, name, **labels)


async def _wait_for(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition not reached before timeout")
        await asyncio.sleep(0.02)


async def _cancel(*tasks: asyncio.Task[Any]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class _DownElector:
    """显式 Redis 不可用：acquire/renew 抛 LeaderUnavailable。"""

    async def acquire(self, **_: object) -> bool:
        raise LeaderUnavailable("redis down")

    async def renew(self, **_: object) -> bool:
        raise LeaderUnavailable("redis down")

    async def release(self, **_: object) -> bool:
        raise LeaderUnavailable("redis down")

    async def aclose(self) -> None:
        return None


class _SwitchableElector:
    def __init__(self, *, available: bool = False) -> None:
        self.available = available
        self.owner: str | None = None

    async def acquire(
        self, *, loop_name: str, scope: str, owner: str, ttl_ms: int
    ) -> bool:
        del loop_name, scope, ttl_ms
        if not self.available:
            raise LeaderUnavailable("redis down")
        if self.owner is None:
            self.owner = owner
            return True
        return self.owner == owner

    async def renew(
        self, *, loop_name: str, scope: str, owner: str, ttl_ms: int
    ) -> bool:
        del loop_name, scope, ttl_ms
        if not self.available:
            raise LeaderUnavailable("redis down")
        return self.owner == owner

    async def release(self, *, loop_name: str, owner: str) -> bool:
        del loop_name
        if self.owner == owner:
            self.owner = None
            return True
        return False

    async def aclose(self) -> None:
        return None


async def _try_lock_free(database_url: str, key: str) -> bool:
    """从独立连接探测 PG advisory lock 是否空闲；拿到后立即显式解锁。"""
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        conn = await engine.connect()
        try:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            result = await conn.execute(
                sa.text(
                    "SELECT pg_try_advisory_lock("
                    "hashtextextended(CAST(:key AS text), 0))"
                ),
                {"key": key},
            )
            locked = bool(result.scalar())
            result.close()
            if locked:
                unlocked = await conn.execute(
                    sa.text(
                        "SELECT pg_advisory_unlock("
                        "hashtextextended(CAST(:key AS text), 0))"
                    ),
                    {"key": key},
                )
                unlocked.close()
            return locked
        finally:
            await conn.close()
    finally:
        await engine.dispose()


async def test_leader_lease_exposes_failure_reason_for_held_and_unavailable() -> None:
    loop_name = f"test.maintenance.lease.{uuid.uuid4().hex[:8]}"
    first = RedisLeaderElector(os.environ["REDIS_URL"])
    second = RedisLeaderElector(os.environ["REDIS_URL"])
    redis = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    lease_a = leader_lease(first, loop_name=loop_name, owner="pod-a", ttl_ms=5_000)
    lease_b = leader_lease(second, loop_name=loop_name, owner="pod-b", ttl_ms=5_000)
    down = leader_lease(_DownElector(), loop_name=loop_name, owner="pod-c", ttl_ms=5_000)
    try:
        assert await lease_a.acquire() is True
        assert lease_a.last_failure is None
        assert await lease_b.ensure() is False
        assert lease_b.last_failure == "held", "必须区分他人持有与 Redis 不可用"
        await lease_a.release()
        assert await lease_b.ensure() is True
        assert lease_b.last_failure is None
        await redis.delete(f"muad:leader:{loop_name}:default")
        assert await lease_b.confirm() is False
        assert lease_b.last_failure == "lost"
        assert await down.ensure() is False
        assert down.last_failure == "unavailable"
    finally:
        await lease_a.release()
        await lease_b.release()
        await first.aclose()
        await second.aclose()
        await redis.aclose()


async def test_redis_healthy_keeps_single_leader_without_pg_fallback(
    tenant: TenantContext,
) -> None:
    assert tenant.settings.database_url is not None
    scope = f"t-{uuid.uuid4().hex[:8]}"
    first = RedisLeaderElector(os.environ["REDIS_URL"])
    second = RedisLeaderElector(os.environ["REDIS_URL"])
    engines = [build_maintenance_fallback_engine(tenant.settings) for _ in range(2)]
    assert all(engine is not None for engine in engines)
    calls: list[str] = []
    before = render_metrics()

    async def run(index: int, owner: str, elector: RedisLeaderElector) -> None:
        async def work() -> None:
            calls.append(owner)

        loop = MaintenanceLeaderLoop(
            loop_name="worker.maintenance",
            scope=scope,
            owner=owner,
            interval_sec=0.1,
            leader=elector,
            fallback_engine=engines[index],
        )
        await loop.run_forever(work)

    tasks = [
        asyncio.create_task(run(0, "pod-a", first)),
        asyncio.create_task(run(1, "pod-b", second)),
    ]
    try:
        await _wait_for(lambda: len(calls) >= 2)
        assert len(set(calls)) == 1 and calls[0] in {"pod-a", "pod-b"}, (
            f"Redis 正常时只能有一个 leader 扫描：{calls}"
        )
    finally:
        await _cancel(*tasks)
        await first.aclose()
        await second.aclose()
        for engine in engines:
            assert engine is not None
            await engine.dispose()
    after = render_metrics()
    assert _delta(
        after, before, MAINTENANCE_SCAN_METRIC, loop="worker.maintenance", runner="redis"
    ) == len(calls)
    assert _delta(
        after,
        before,
        MAINTENANCE_LEADER_COORDINATION_METRIC,
        source="pg_try",
        outcome="acquired",
    ) == 0
    assert _metric(
        after, MAINTENANCE_SCAN_METRIC, loop="worker.maintenance", runner="pg_fallback"
    ) == _metric(
        before, MAINTENANCE_SCAN_METRIC, loop="worker.maintenance", runner="pg_fallback"
    )


async def test_pg_fallback_holds_across_cycles_and_bounds_fixed_window_scans(
    tenant: TenantContext,
) -> None:
    """错峰启动/错峰 tick 的全部 Redis 故障：只有一个 PG 持有者跨周期扫描。"""
    assert tenant.settings.database_url is not None
    assert MAINTENANCE_FALLBACK_CONNECTION_BUDGET == len(MAINTENANCE_LOOP_NAMES) == 3
    scope = f"t-{uuid.uuid4().hex[:8]}"
    key = fallback_lock_key("worker.maintenance", scope)
    engines = [build_maintenance_fallback_engine(tenant.settings) for _ in range(3)]
    assert all(engine is not None and isinstance(engine.pool, NullPool) for engine in engines)
    calls: list[int] = []
    before = render_metrics()

    async def replica(index: int, delay: float) -> None:
        await asyncio.sleep(delay)

        async def work() -> None:
            calls.append(index)

        loop = MaintenanceLeaderLoop(
            loop_name="worker.maintenance",
            scope=scope,
            owner=f"pod-{index}",
            interval_sec=0.15,
            leader=_DownElector(),
            fallback_engine=engines[index],
        )
        await loop.run_forever(work)

    tasks = [
        asyncio.create_task(replica(0, 0.0)),
        asyncio.create_task(replica(1, 0.05)),
        asyncio.create_task(replica(2, 0.10)),
    ]
    try:
        await _wait_for(lambda: len(calls) >= 2)
        assert len(set(calls)) == 1, f"错峰 replicas 只有一个持锁执行者：{calls}"
        holder = calls[0]
        assert await _try_lock_free(tenant.settings.database_url, key) is False, (
            "持有者必须在周期之间持续持有 PG session advisory lock"
        )
        seen = len(calls)
        await _wait_for(lambda: len(calls) > seen)
        assert set(calls) == {holder}
        await _wait_for(
            lambda: _delta(
                render_metrics(),
                before,
                MAINTENANCE_LEADER_COORDINATION_METRIC,
                source="pg_try",
                outcome="busy",
            )
            >= 2
        )
    finally:
        await _cancel(*tasks)
        for engine in engines:
            assert engine is not None
            await engine.dispose()

    assert await _try_lock_free(tenant.settings.database_url, key) is True, (
        "取消后必须释放 PG 降级锁（不泄漏带锁连接）"
    )
    after = render_metrics()
    scan_delta = _delta(
        after,
        before,
        MAINTENANCE_SCAN_METRIC,
        loop="worker.maintenance",
        runner="pg_fallback",
    )
    # 固定窗口内扫描次数有界：按间隔最多约 1 次/周期，不随 3 个错峰副本放大。
    assert scan_delta == len(calls)
    assert 2 <= scan_delta <= len(calls) + 1
    assert _delta(
        after,
        before,
        MAINTENANCE_LEADER_COORDINATION_METRIC,
        source="pg_try",
        outcome="acquired",
    ) == 1, "只允许一个副本获得降级权，不是每 tick 抢/放"
    assert _delta(
        after,
        before,
        MAINTENANCE_LEADER_COORDINATION_METRIC,
        source="pg_unlock",
        outcome="invalidated",
    ) >= 1


async def test_pg_fallback_try_failure_skips_scan_without_killing_loop() -> None:
    """Redis 与 PG 都不可用：协调失败可见，业务扫描不执行，循环也继续存活。"""
    settings = SharedSettings(
        _env_file=None,
        database_url="postgresql+asyncpg://muad:muad@127.0.0.1:1/muad",
    )
    engine = build_maintenance_fallback_engine(settings)
    assert engine is not None
    scope = f"t-failed-{uuid.uuid4().hex[:8]}"
    before = render_metrics()
    calls: list[int] = []

    async def work() -> None:
        calls.append(1)

    loop = MaintenanceLeaderLoop(
        loop_name="worker.maintenance",
        scope=scope,
        owner="pod-no-pg",
        interval_sec=0.05,
        leader=_DownElector(),
        fallback_engine=engine,
    )
    task = asyncio.create_task(loop.run_forever(work))
    try:
        await _wait_for(
            lambda: _delta(
                render_metrics(),
                before,
                MAINTENANCE_LEADER_COORDINATION_METRIC,
                source="pg_try",
                outcome="failed",
            )
            >= 1,
            timeout=5.0,
        )
        assert calls == [], "协调查询失败时不得扫描业务表"
        assert not task.done()
    finally:
        await _cancel(task)
        await engine.dispose()


async def test_partial_partition_scans_are_bounded_to_two_runners(
    tenant: TenantContext,
) -> None:
    """局部分区：Redis 侧 leader 与 PG 降级持有者最多各 1 个（固定窗口 ≤2）。"""
    assert tenant.settings.database_url is not None
    scope = f"t-partition-{uuid.uuid4().hex[:8]}"
    first = RedisLeaderElector(os.environ["REDIS_URL"])
    second = RedisLeaderElector(os.environ["REDIS_URL"])
    engines = [build_maintenance_fallback_engine(tenant.settings) for _ in range(3)]
    assert all(engine is not None for engine in engines)
    calls: list[str] = []
    before = render_metrics()

    async def run(owner: str, elector: Any, engine: Any, delay: float) -> None:
        await asyncio.sleep(delay)

        async def work() -> None:
            calls.append(owner)

        loop = MaintenanceLeaderLoop(
            loop_name="worker.maintenance",
            scope=scope,
            owner=owner,
            interval_sec=0.1,
            leader=elector,
            fallback_engine=engine,
        )
        await loop.run_forever(work)

    tasks = [
        asyncio.create_task(run("pod-redis-a", first, engines[0], 0.0)),
        asyncio.create_task(run("pod-redis-b", second, engines[1], 0.03)),
        asyncio.create_task(run("pod-fallback", _DownElector(), engines[2], 0.0)),
    ]
    try:
        await _wait_for(
            lambda: "pod-fallback" in calls
            and bool({"pod-redis-a", "pod-redis-b"} & set(calls))
        )
        await _wait_for(lambda: len(calls) >= 4)
        runners = set(calls)
        assert len(runners) == 2, f"局部分区最多 2 个扫描执行者：{runners}"
        assert "pod-fallback" in runners
        assert runners & {"pod-redis-a", "pod-redis-b"}
        after = render_metrics()
        scan_delta = sum(
            _delta(
                after,
                before,
                MAINTENANCE_SCAN_METRIC,
                loop="worker.maintenance",
                runner=runner,
            )
            for runner in ("redis", "pg_fallback")
        )
        assert scan_delta == len(calls)
    finally:
        await _cancel(*tasks)
        await first.aclose()
        await second.aclose()
        for engine in engines:
            assert engine is not None
            await engine.dispose()


async def test_redis_recovery_releases_pg_fallback_and_returns_to_redis_leader(
    tenant: TenantContext,
) -> None:
    assert tenant.settings.database_url is not None
    scope = f"t-{uuid.uuid4().hex[:8]}"
    key = fallback_lock_key("worker.human_timeouts", scope)
    elector = _SwitchableElector(available=False)
    engine = build_maintenance_fallback_engine(tenant.settings)
    assert engine is not None
    calls: list[int] = []
    before = render_metrics()

    async def work() -> None:
        calls.append(1)

    loop = MaintenanceLeaderLoop(
        loop_name="worker.human_timeouts",
        scope=scope,
        owner="pod-recover",
        interval_sec=0.1,
        leader=elector,
        fallback_engine=engine,
    )
    task = asyncio.create_task(loop.run_forever(work))
    try:
        await _wait_for(lambda: len(calls) >= 1)
        assert await _try_lock_free(tenant.settings.database_url, key) is False
        elector.available = True
        await _wait_for(
            lambda: _delta(
                render_metrics(),
                before,
                MAINTENANCE_SCAN_METRIC,
                loop="worker.human_timeouts",
                runner="redis",
            )
            >= 1
        )
        assert await _try_lock_free(tenant.settings.database_url, key) is True, (
            "探测到 Redis 恢复后必须显式解锁并关闭专用连接"
        )
        after = render_metrics()
        assert _delta(
            after,
            before,
            MAINTENANCE_LEADER_COORDINATION_METRIC,
            source="pg_unlock",
            outcome="ok",
        ) >= 1
        fallback_scans = _delta(
            after,
            before,
            MAINTENANCE_SCAN_METRIC,
            loop="worker.human_timeouts",
            runner="pg_fallback",
        )
        await asyncio.sleep(0.15)
        recovered = render_metrics()
        assert _delta(
            recovered,
            after,
            MAINTENANCE_SCAN_METRIC,
            loop="worker.human_timeouts",
            runner="pg_fallback",
        ) == 0
        assert fallback_scans >= 1
    finally:
        await _cancel(task)
        await engine.dispose()


async def test_cancel_exception_and_disconnect_never_leak_locked_connection(
    tenant: TenantContext,
) -> None:
    assert tenant.settings.database_url is not None
    database_url = tenant.settings.database_url

    # 1) 取消持有者：invalidate 终止底层会话释放锁。
    scope_cancel = f"t-cancel-{uuid.uuid4().hex[:8]}"
    key_cancel = fallback_lock_key("worker.maintenance", scope_cancel)
    engine_a = build_maintenance_fallback_engine(tenant.settings)
    assert engine_a is not None
    calls_a: list[int] = []
    before_a = render_metrics()

    async def work_a() -> None:
        calls_a.append(1)

    loop_a = MaintenanceLeaderLoop(
        loop_name="worker.maintenance",
        scope=scope_cancel,
        owner="pod-cancel",
        interval_sec=0.1,
        leader=_DownElector(),
        fallback_engine=engine_a,
    )
    task_a = asyncio.create_task(loop_a.run_forever(work_a))
    try:
        await _wait_for(lambda: len(calls_a) >= 1)
        assert await _try_lock_free(database_url, key_cancel) is False
    finally:
        await _cancel(task_a)
    assert await _try_lock_free(database_url, key_cancel) is True
    assert _delta(
        render_metrics(),
        before_a,
        MAINTENANCE_LEADER_COORDINATION_METRIC,
        source="pg_unlock",
        outcome="invalidated",
    ) >= 1
    await engine_a.dispose()

    # 2) work 异常：终止当前连接释放锁，下一周期重新取得并继续扫描。
    scope_error = f"t-error-{uuid.uuid4().hex[:8]}"
    key_error = fallback_lock_key("worker.maintenance", scope_error)
    engine_b = build_maintenance_fallback_engine(tenant.settings)
    assert engine_b is not None
    before_b = render_metrics()
    attempts: list[int] = []

    async def flaky_work() -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("maintenance tick failed")

    loop_b = MaintenanceLeaderLoop(
        loop_name="worker.maintenance",
        scope=scope_error,
        owner="pod-error",
        interval_sec=0.05,
        leader=_DownElector(),
        fallback_engine=engine_b,
    )
    task_b = asyncio.create_task(loop_b.run_forever(flaky_work))
    try:
        await _wait_for(lambda: len(attempts) >= 2)
        after_b = render_metrics()
        assert _delta(
            after_b,
            before_b,
            MAINTENANCE_LEADER_COORDINATION_METRIC,
            source="pg_try",
            outcome="acquired",
        ) >= 2, "异常后必须重新取得降级权"
        assert _delta(
            after_b,
            before_b,
            MAINTENANCE_LEADER_COORDINATION_METRIC,
            source="pg_unlock",
            outcome="invalidated",
        ) >= 1
    finally:
        await _cancel(task_b)
    assert await _try_lock_free(database_url, key_error) is True
    await engine_b.dispose()

    # 3) 持锁连接中途断开：下一周期健康检查发现失效、invalidate 并重新获取。
    scope_drop = f"t-drop-{uuid.uuid4().hex[:8]}"
    key_drop = fallback_lock_key("worker.maintenance", scope_drop)
    engine_c = build_maintenance_fallback_engine(tenant.settings)
    assert engine_c is not None
    before_c = render_metrics()
    calls_c: list[int] = []
    first_call = asyncio.Event()

    async def work_c() -> None:
        calls_c.append(1)
        first_call.set()

    loop_c = MaintenanceLeaderLoop(
        loop_name="worker.maintenance",
        scope=scope_drop,
        owner="pod-drop",
        interval_sec=0.3,
        leader=_DownElector(),
        fallback_engine=engine_c,
    )
    task_c = asyncio.create_task(loop_c.run_forever(work_c))
    try:
        await asyncio.wait_for(first_call.wait(), timeout=3)
        conn = loop_c._fallback_conn  # noqa: SLF001 - test injects real backend disconnect
        assert conn is not None
        result = await conn.execute(sa.text("SELECT pg_backend_pid()"))
        pid = int(result.scalar_one())
        result.close()
        admin = create_async_engine(database_url, poolclass=NullPool)
        try:
            admin_conn = await admin.connect()
            try:
                admin_conn = await admin_conn.execution_options(
                    isolation_level="AUTOCOMMIT"
                )
                terminated = await admin_conn.execute(
                    sa.text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}
                )
                assert bool(terminated.scalar())
                terminated.close()
            finally:
                await admin_conn.close()
        finally:
            await admin.dispose()
        await _wait_for(lambda: len(calls_c) >= 2, timeout=4.0)
        after_c = render_metrics()
        assert _delta(
            after_c,
            before_c,
            MAINTENANCE_LEADER_COORDINATION_METRIC,
            source="pg_try",
            outcome="acquired",
        ) >= 2
        assert _delta(
            after_c,
            before_c,
            MAINTENANCE_LEADER_COORDINATION_METRIC,
            source="pg_unlock",
            outcome="invalidated",
        ) >= 1
    finally:
        await _cancel(task_c)
    assert await _try_lock_free(database_url, key_drop) is True
    await engine_c.dispose()


async def test_three_invariant_loops_use_pg_fallback_when_redis_unavailable(
    tenant: TenantContext,
) -> None:
    """DeadlineSweeper / reclaim / HumanTimeout 三个循环都接入降级 helper。"""
    assert tenant.settings.database_url is not None
    engine = build_maintenance_fallback_engine(tenant.settings)
    assert engine is not None
    settings = tenant.settings.model_copy(
        update={
            "run_reaper_interval_sec": 1,
            "scheduler_poll_interval_sec": 1,
        }
    )
    deadline_calls: list[int] = []
    reclaim_calls: list[int] = []
    timeout_calls: list[int] = []

    worker = WorkerLoop(
        tenant.session_factory,
        settings,
        instance_id="fallback-worker",
        leader=_DownElector(),
        fallback_engine=engine,
    )
    scheduler = SchedulerLoop(
        tenant.session_factory,
        object(),  # type: ignore[arg-type]
        settings,
        leader=_DownElector(),
        owner="fallback-scheduler",
        fallback_engine=engine,
    )
    sweeper = _CountingSweeper(timeout_calls)
    human = HumanTimeoutLoop(
        sweeper,  # type: ignore[arg-type]
        interval_sec=1,
        leader=_DownElector(),
        owner="fallback-human",
        fallback_engine=engine,
    )

    async def fake_reclaim() -> int:
        reclaim_calls.append(1)
        return 0

    async def fake_deadline() -> int:
        deadline_calls.append(1)
        return 0

    worker.reclaim_expired = fake_reclaim  # type: ignore[method-assign]
    scheduler.sweep_deadlines_if_due = fake_deadline  # type: ignore[method-assign]

    tasks = [
        asyncio.create_task(worker.run_maintenance_forever()),
        asyncio.create_task(scheduler.run_sweep_forever()),
        asyncio.create_task(human.run_forever()),
    ]
    try:
        await _wait_for(
            lambda: bool(deadline_calls) and bool(reclaim_calls) and bool(timeout_calls)
        )
        assert deadline_calls == [1]
        assert reclaim_calls == [1]
        assert timeout_calls == [1]
    finally:
        await _cancel(*tasks)
        await engine.dispose()


class _CountingSweeper:
    def __init__(self, calls: list[int]) -> None:
        self._calls = calls

    async def sweep(self, *, now: datetime | None = None) -> int:
        del now
        self._calls.append(1)
        return 0


async def test_worker_reclaim_pg_fallback_has_no_duplicate_transition(
    tenant: TenantContext,
) -> None:
    """Redis 全故障时多副本维护只发生一次状态迁移/事件（行锁 + CAS）。"""
    assert tenant.settings.database_url is not None
    now = datetime.now(UTC)
    task = await persist_task(
        tenant,
        status="RUNNING",
        attempt=2,
        lease_owner="dead:1",
        lease_until=now - timedelta(seconds=5),
        started_at=now - timedelta(minutes=1),
        not_before=now,
        execution_snapshot_json=retry_safe_snapshot(),
    )
    settings = tenant.settings.model_copy(update={"run_reaper_interval_sec": 1})
    engines = [build_maintenance_fallback_engine(settings) for _ in range(2)]
    assert all(engine is not None for engine in engines)
    before = render_metrics()
    workers = [
        WorkerLoop(
            tenant.session_factory,
            settings,
            instance_id=f"fallback-worker-{index}",
            leader=_DownElector(),
            fallback_engine=engines[index],
        )
        for index in range(2)
    ]
    tasks = [
        asyncio.create_task(worker.run_maintenance_forever()) for worker in workers
    ]
    try:
        await _wait_for(
            lambda: _delta(
                render_metrics(), before, "task_reclaim_total"
            )
            >= 1,
            timeout=4.0,
        )
        await asyncio.sleep(0.1)
    finally:
        await _cancel(*tasks)
        for engine in engines:
            assert engine is not None
            await engine.dispose()

    refreshed = await fetch_task(tenant, task.id)
    assert refreshed.status == "QUEUED"
    assert refreshed.lease_owner is None
    events = await fetch_events(tenant, task.id)
    assert [event.event_type for event in events] == ["RECLAIMED"]
    assert _delta(render_metrics(), before, "task_reclaim_total") == 1


async def test_pg_fallback_lock_hashes_loop_and_scope() -> None:
    key = fallback_lock_key("worker.maintenance", "scope-a")
    assert key == "muad:maintenance-fallback:worker.maintenance:scope-a"
    with pytest.raises(ValueError):
        fallback_lock_key("bad loop", "default")
    with pytest.raises(ValueError):
        fallback_lock_key("worker.maintenance", "bad scope")


def test_shared_settings_database_url_is_used_for_fallback_engine() -> None:
    settings = SharedSettings(_env_file=None, database_url="postgresql+asyncpg://u:p@127.0.0.1:1/db")
    engine = build_maintenance_fallback_engine(settings)
    assert engine is not None
    assert isinstance(engine.pool, NullPool)
    empty = SharedSettings(_env_file=None).model_copy(update={"database_url": None})
    assert build_maintenance_fallback_engine(empty) is None

