"""TASK-016: shared Redis leader election, leader-only maintenance and per-Pod HPA gauges.

真实边界：隔离 Redis（standalone 6.2.x）上的 compare-owner Lua；真实 PostgreSQL 上的
HPA 合并查询计数与每 Pod 指标发布。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.capacity_metrics import (
    capacity_metrics_loop,
    publish_capacity_gauges,
    read_capacity_gauges,
)
from muad_agent_runtime.application.runtime_wakeup import (
    RUNTIME_WAKEUP_CHANNEL,
    RuntimeWakeupHint,
    arm_runtime_wakeup_on_commit,
    configure_runtime_wakeup,
    create_runtime_wakeup_hint,
)
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Conversation, RunRecord
from muad_agent_worker.infrastructure.db import get_engine as worker_get_engine
from muad_agent_worker.infrastructure.db import get_session_factory as worker_session_factory
from muad_agent_worker.worker.claimer import TaskClaimer
from muad_api import render_metrics
from muad_common import SharedSettings
from muad_common.leader_election import (
    LeaderUnavailable,
    NullLeaderElector,
    RedisLeaderElector,
    run_leader_only,
)
from redis.asyncio import Redis
from sqlalchemy import event
from sqlalchemy.engine import Connection, ExecutionContext

from agent_runtime.conftest import TenantContext

pytestmark = pytest.mark.integration


async def _redis() -> Redis:
    client = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    await client.ping()
    return client


async def _clear_leader_keys() -> None:
    client = await _redis()
    try:
        keys = [key async for key in client.scan_iter(match="muad:leader:*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


def _capture_sql(fragment: str) -> tuple[list[str], Callable[[], None]]:
    hits: list[str] = []
    bind = runtime_db.get_engine().sync_engine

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
            hits.append(statement)

    event.listen(bind, "before_cursor_execute", listener)

    def stop() -> None:
        event.remove(bind, "before_cursor_execute", listener)

    return hits, stop


class _FlashElector:
    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.released = False

    async def acquire(self, **_: object) -> bool:
        if not self.available:
            raise LeaderUnavailable("redis down")
        return True

    async def renew(self, **_: object) -> bool:
        if not self.available:
            raise LeaderUnavailable("redis down")
        return False

    async def release(self, **_: object) -> bool:
        self.released = True
        return True

    async def aclose(self) -> None:
        return None


async def _seed_run(
    tenant: TenantContext, *, status: str = "RUNNING"
) -> tuple[uuid.UUID, uuid.UUID]:
    async with get_session_factory()() as session:
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=status,
            input_text="leadership",
            trace_id=uuid.uuid4().hex,
        )
        session.add(run)
        await session.commit()
        return conversation.id, run.id


async def test_redis_leader_compare_owner_exclusive_expiry_and_release() -> None:
    first = RedisLeaderElector(os.environ["REDIS_URL"])
    second = RedisLeaderElector(os.environ["REDIS_URL"])
    loop_name = f"test.loop.{uuid.uuid4().hex[:8]}"
    try:
        assert await first.acquire(
            loop_name=loop_name, scope="default", owner="pod-a", ttl_ms=5_000
        )
        assert not await second.acquire(
            loop_name=loop_name, scope="default", owner="pod-b", ttl_ms=5_000
        )
        assert not await second.renew(
            loop_name=loop_name, scope="default", owner="pod-b", ttl_ms=5_000
        )
        assert await first.renew(
            loop_name=loop_name, scope="default", owner="pod-a", ttl_ms=5_000
        )
        assert not await second.release(
            loop_name=loop_name, scope="default", owner="pod-b"
        )
        assert await first.release(loop_name=loop_name, scope="default", owner="pod-a")
        assert await second.acquire(
            loop_name=loop_name, scope="default", owner="pod-b", ttl_ms=200
        )
        await asyncio.sleep(0.35)
        assert await first.acquire(
            loop_name=loop_name, scope="default", owner="pod-a", ttl_ms=5_000
        )
        assert not await second.renew(
            loop_name=loop_name, scope="default", owner="pod-b", ttl_ms=5_000
        )
        assert not await second.release(
            loop_name=loop_name, scope="default", owner="pod-b"
        )
        assert await first.renew(
            loop_name=loop_name, scope="default", owner="pod-a", ttl_ms=5_000
        )
    finally:
        await first.aclose()
        await second.aclose()


async def test_leader_lease_skips_work_on_lost_token_or_redis_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[str] = []

    async def work() -> str:
        calls.append("ran")
        return "done"

    lost = _FlashElector()
    with caplog.at_level(logging.WARNING):
        status, result = await run_leader_only(
            lost, loop_name="test.lost", owner="pod-a", work=work
        )
    assert (status, result) == ("skipped", None)
    assert calls == []
    assert "maintenance_leader_lost" in caplog.text

    caplog.clear()
    down = _FlashElector(available=False)
    with caplog.at_level(logging.WARNING):
        status, result = await run_leader_only(
            down, loop_name="test.down", owner="pod-a", work=work
        )
    assert (status, result) == ("skipped", None)
    assert calls == []
    assert "maintenance_leader_unavailable" in caplog.text

    status, result = await run_leader_only(
        NullLeaderElector(), loop_name="test.null", owner="pod-a", work=work
    )
    assert (status, result) == ("ok", "done")
    assert calls == ["ran"]


async def test_worker_maintenance_loop_is_leader_only_across_redis_replicas(
    monkeypatch: pytest.MonkeyPatch,
    tenant: TenantContext,
) -> None:
    from muad_agent_worker.worker.service import WorkerLoop

    await _clear_leader_keys()
    calls: list[str] = []

    async def fake_reclaim(self: WorkerLoop) -> int:
        # Hold the lease briefly so the second replica really attempts during the same tick.
        await asyncio.sleep(0.2)
        calls.append(self._instance_id)
        return 0

    monkeypatch.setattr(WorkerLoop, "reclaim_expired", fake_reclaim)
    settings = SharedSettings(run_reaper_interval_sec=1)
    elector_a = RedisLeaderElector(os.environ["REDIS_URL"])
    elector_b = RedisLeaderElector(os.environ["REDIS_URL"])
    worker_a = WorkerLoop(
        get_session_factory(), settings, instance_id="worker-a", leader=elector_a
    )
    worker_b = WorkerLoop(
        get_session_factory(), settings, instance_id="worker-b", leader=elector_b
    )
    tasks = [
        asyncio.create_task(worker_a.run_maintenance_forever()),
        asyncio.create_task(worker_b.run_maintenance_forever()),
    ]
    try:
        deadline = asyncio.get_running_loop().time() + 5.0
        while not calls:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.25)
        assert len(calls) == 1, f"only one replica may reclaim: {calls}"
        assert calls[0] in {"worker-a", "worker-b"}
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await elector_a.aclose()
        await elector_b.aclose()
        await _clear_leader_keys()


async def test_worker_maintenance_stops_when_leader_token_lost(
    monkeypatch: pytest.MonkeyPatch,
    tenant: TenantContext,
) -> None:
    from muad_agent_worker.worker.service import WorkerLoop

    calls: list[str] = []

    async def fake_reclaim(self: WorkerLoop) -> int:
        calls.append(self._instance_id)
        return 0

    monkeypatch.setattr(WorkerLoop, "reclaim_expired", fake_reclaim)
    settings = SharedSettings(run_reaper_interval_sec=1)
    worker = WorkerLoop(
        get_session_factory(),
        settings,
        instance_id="worker-lost",
        leader=_FlashElector(),
    )
    task = asyncio.create_task(worker.run_maintenance_forever())
    try:
        await asyncio.sleep(0.15)
        assert calls == [], "leader lost/redis unavailable must skip destructive cleanup"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_hpa_gauges_are_published_per_pod_with_merged_single_query(
    tenant: TenantContext,
) -> None:
    """HPA 指标不因 leader-only 缺失：每次采样只发一条合并 SELECT 并暴露 gauge。"""
    conversation_id, run_id = await _seed_run(tenant)
    async with get_session_factory()() as session:
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run_id)
            .values(
                status="CREATED",
                queue_stage="WAITING_RUNTIME",
                queued_at=datetime.now(UTC) - timedelta(seconds=5),
            )
        )
        await session.commit()

    statements, stop = _capture_sql("FROM runtime.run_record")
    try:
        gauges = await read_capacity_gauges(
            get_session_factory(), tenant_id=tenant.tenant_id
        )
    finally:
        stop()
    assert len(statements) == 1, f"capacity metrics must merge into one SELECT: {statements}"
    assert gauges.queue_depth["WAITING_RUNTIME"] == 1
    assert gauges.oldest_queue_age_sec["WAITING_RUNTIME"] >= 4.0
    assert gauges.open_runs == 1
    publish_capacity_gauges(gauges)
    rendered = render_metrics()
    assert "runtime_queue_depth" in rendered
    assert "runtime_oldest_queue_age_seconds" in rendered
    # 容量指标循环不接受 leader 参数：每个 Pod 都独立发布 HPA series。
    assert "leader" not in capacity_metrics_loop.__code__.co_varnames[
        : capacity_metrics_loop.__code__.co_argcount
    ]

    worker_hits: list[str] = []
    worker_bind = worker_get_engine().sync_engine

    def listener(
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        del conn, cursor, parameters, context, executemany
        if statement.lstrip().upper().startswith("SELECT"):
            worker_hits.append(statement)

    event.listen(worker_bind, "before_cursor_execute", listener)
    try:
        claimer = TaskClaimer(worker_session_factory(), SharedSettings())
        await claimer.sample_queue_depth()
    finally:
        event.remove(worker_bind, "before_cursor_execute", listener)
    assert len(worker_hits) == 1, f"task_queue_depth sampling must fold clock: {worker_hits}"
    assert "task_queue_depth" in render_metrics()
    del conversation_id


async def test_runtime_wakeup_hint_broadcasts_by_topic_and_outer_commit(
    tenant: TenantContext,
) -> None:
    """PG durable 外层提交后的轻量 hint：按 topic 本地唤醒 + Redis Pub/Sub，不串 topic。"""
    first = await create_runtime_wakeup_hint(os.environ["REDIS_URL"])
    second = await create_runtime_wakeup_hint(os.environ["REDIS_URL"])
    assert first.enabled and second.enabled
    configure_runtime_wakeup(first)
    try:
        await asyncio.sleep(0.25)
        remote_waiter = asyncio.create_task(second.wait(5, topic="delivery"))
        unrelated_remote = asyncio.create_task(second.wait(0.4, topic="memory"))
        await asyncio.sleep(0.05)
        await first.notify("delivery")
        await asyncio.wait_for(remote_waiter, timeout=3)
        await asyncio.sleep(0.05)
        assert not unrelated_remote.done()
        await unrelated_remote

        conversation_id, run_id = await _seed_run(tenant)
        local_waiter = asyncio.create_task(first.wait(5, topic="continuation"))
        unrelated_local = asyncio.create_task(first.wait(0.4, topic="memory"))
        await asyncio.sleep(0.05)
        async with get_session_factory()() as session:
            async with session.begin():
                arm_runtime_wakeup_on_commit(session, "continuation")
        await asyncio.wait_for(local_waiter, timeout=3)
        await asyncio.sleep(0.05)
        assert not unrelated_local.done()
        await unrelated_local
        del conversation_id, run_id
    finally:
        configure_runtime_wakeup(None)
        await first.aclose()
        await second.aclose()


async def test_runtime_wakeup_redis_echo_does_not_trigger_another_scan() -> None:
    channel = f"{RUNTIME_WAKEUP_CHANNEL}:{uuid.uuid4().hex}"
    sender = await _redis()
    first = RuntimeWakeupHint(sender, channel=channel)
    second = RuntimeWakeupHint(await _redis(), channel=channel)
    configure_runtime_wakeup(first)
    try:
        async with asyncio.timeout(5):
            while (await sender.pubsub_numsub(channel))[0][1] != 2:
                await asyncio.sleep(0.05)
            await first.notify("delivery")
            async with get_session_factory().begin() as session:
                arm_runtime_wakeup_on_commit(session, "continuation", "control")
            if not second.generation("control"):
                await second.wait(3, topic="control")
            assert second.generation("control") == 1
            # 同频道后发的无来源消息被双方消费时，前两次发布的回声也都已处理。
            await sender.publish(channel, '["late_results", 1]')
            await sender.publish(channel, '["unknown", "memory", "memory"]')
            for hint in (first, second):
                if not hint.generation("memory"):
                    await hint.wait(3, topic="memory")
                assert hint.generation("memory") == 1
                assert hint.generation("late_results") == 0
                assert hint.generation("delivery") == 1
                assert hint.generation("continuation") == 1
                assert hint.generation("control") == 1
    finally:
        configure_runtime_wakeup(None)
        await first.aclose()
        await second.aclose()


async def test_periodic_leader_lease_holds_across_ticks_and_hands_over() -> None:
    from muad_common.leader_election import LEADER_KEY_PREFIX, leader_lease

    first = RedisLeaderElector(os.environ["REDIS_URL"])
    second = RedisLeaderElector(os.environ["REDIS_URL"])
    loop_name = f"test.periodic.{uuid.uuid4().hex[:8]}"
    lease_a = leader_lease(first, loop_name=loop_name, owner="pod-a", ttl_ms=500)
    lease_b = leader_lease(second, loop_name=loop_name, owner="pod-b", ttl_ms=500)
    client = await _redis()
    try:
        assert await lease_a.ensure() is True
        assert await lease_b.ensure() is False
        assert await lease_a.sleep(0.05) is True
        assert await lease_b.ensure() is False
        await lease_a.release()
        assert await lease_b.ensure() is True
        await client.delete(f"{LEADER_KEY_PREFIX}{loop_name}:default")
        assert await lease_b.ensure() is False
        assert await lease_a.ensure() is True
    finally:
        await lease_a.release()
        await lease_b.release()
        await client.aclose()
        await first.aclose()
        await second.aclose()


class _MemoryElector:
    def __init__(self) -> None:
        self.owner: str | None = None
        self.acquired_owners: list[str] = []

    async def acquire(self, *, loop_name: str, scope: str, owner: str, ttl_ms: int) -> bool:
        del loop_name, scope, ttl_ms
        if self.owner is None:
            self.owner = owner
            self.acquired_owners.append(owner)
            return True
        return self.owner == owner

    async def renew(self, *, loop_name: str, scope: str, owner: str, ttl_ms: int) -> bool:
        del loop_name, scope, ttl_ms
        return self.owner == owner

    async def release(self, *, loop_name: str, scope: str, owner: str) -> bool:
        del loop_name, scope
        if self.owner == owner:
            self.owner = None
            return True
        return False

    async def aclose(self) -> None:
        return None


async def test_model_control_loop_outer_leader_skips_tenant_query_and_takes_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import muad_agent_runtime.main as main_module

    elector = _MemoryElector()
    page_owners: list[str | None] = []

    async def fake_page(provider, *, cursor, limit=100):
        del provider, cursor, limit
        page_owners.append(elector.owner)
        return [], ""

    monkeypatch.setattr(main_module, "_control_tenants_page", fake_page)
    task_a = asyncio.create_task(
        main_module.model_control_loop(
            get_session_factory,
            owner="pod-a",
            interval_sec=0.02,
            leader=elector,
        )
    )
    task_b: asyncio.Task[None] | None = None
    try:
        deadline = asyncio.get_running_loop().time() + 3.0
        while not page_owners:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        task_b = asyncio.create_task(
            main_module.model_control_loop(
                get_session_factory,
                owner="pod-b",
                interval_sec=0.02,
                leader=elector,
            )
        )
        await asyncio.sleep(0.15)
        assert elector.acquired_owners == ["pod-a"]
        assert page_owners and set(page_owners) == {"pod-a"}
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_a
        before = len(page_owners)
        deadline = asyncio.get_running_loop().time() + 3.0
        while len(page_owners) == before:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        assert page_owners[-1] == "pod-b"
        assert elector.acquired_owners == ["pod-a", "pod-b"]
    finally:
        for task in (task_a, task_b):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
