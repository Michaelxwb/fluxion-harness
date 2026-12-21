"""TASK-016: fault injection and bad-state isolation with real PostgreSQL/Redis."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from muad_agent_worker.infrastructure.models.task import ScheduleFire
from muad_agent_worker.metrics import (
    MAINTENANCE_LEADER_COORDINATION_METRIC,
    MAINTENANCE_SCAN_METRIC,
    install_worker_metrics,
)
from muad_agent_worker.scheduler.fire import (
    WRITE_FIRE_SUPERSEDED,
    resolve_fire_conflict,
)
from muad_agent_worker.scheduler.recurrence import build_rule, execution_key, plan_occurrence
from muad_agent_worker.worker.leader_fallback import (
    MaintenanceLeaderLoop,
    build_maintenance_fallback_engine,
    fallback_lock_key,
)
from muad_api import render_metrics
from muad_common.leader_election import RedisLeaderElector
from muad_contracts import SchedulePolicy

from agent_worker.conftest import TenantContext
from agent_worker.helpers import persist_task
from agent_worker.test_maintenance_leader_fallback import (
    _cancel,
    _delta,
    _DownElector,
    _SwitchableElector,
    _try_lock_free,
    _wait_for,
)
from agent_worker.test_schedule_bad_revision_isolation import (
    _schedule_events,
    _seed_schedule_without_revision,
)
from agent_worker.test_scheduled_v2_fire import (
    SLOT,
    MaterialsClient,
    executions,
    fetch_schedule,
    fires,
    loop_for,
    materials_for,
    seed,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _worker_metrics_installed() -> None:
    install_worker_metrics(FastAPI())


def _plan_for(slot, *, cron: str = "0 * * * *"):
    rule = build_rule(kind="CRON", timezone="UTC", cron=cron)
    return plan_occurrence(
        rule=rule,
        policy=SchedulePolicy(),
        next_fire_at=slot,
        now=slot + timedelta(seconds=1),
        grace_sec=60,
        occurrence_count=0,
    )


async def test_bad_revision_and_invalid_recurrence_are_quarantined_without_hot_loop(
    tenant: TenantContext,
) -> None:
    missing = await _seed_schedule_without_revision(tenant, next_fire_at=SLOT)
    invalid = await seed(
        tenant,
        next_fire_at=SLOT,
        cron="0 9 31 2 *",
        timezone="UTC",
        owner=uuid.uuid4(),
    )
    healthy = await seed(tenant, next_fire_at=SLOT, cron="0 9 * * *", timezone="UTC")
    loop = loop_for(tenant, MaterialsClient(materials_for()))

    processed = await loop.run_due(now=SLOT + timedelta(seconds=1))

    assert processed == 3
    missing_row = await fetch_schedule(tenant, missing)
    assert (missing_row.status, missing_row.attention_reason) == (
        "NEEDS_ATTENTION",
        "REVISION_MISSING",
    )
    assert missing_row.next_fire_at is None
    assert missing_row.fire_lease_owner is None and missing_row.fire_lease_until is None
    assert [event.event_type for event in await _schedule_events(tenant, missing)] == [
        "NEEDS_ATTENTION"
    ]
    assert await fires(tenant, missing) == []

    invalid_row = await fetch_schedule(tenant, invalid.schedule_id)
    assert (invalid_row.status, invalid_row.attention_reason) == (
        "NEEDS_ATTENTION",
        "RECURRENCE_INVALID",
    )
    assert invalid_row.next_fire_at is None
    assert invalid_row.fire_lease_owner is None and invalid_row.fire_lease_until is None
    assert await fires(tenant, invalid.schedule_id) == []
    assert await executions(tenant, invalid.schedule_id) == []

    assert len(await fires(tenant, healthy.schedule_id)) == 1
    assert len(await executions(tenant, healthy.schedule_id)) == 1
    healthy_row = await fetch_schedule(tenant, healthy.schedule_id)
    assert healthy_row.status == "ACTIVE"
    assert healthy_row.fire_lease_owner is None

    # Quarantined rows no longer starve or re-enter the hot claim/attention loop.
    assert await loop.run_due(now=SLOT + timedelta(seconds=2)) == 0


async def test_multi_slot_fire_conflict_rolls_back_entire_plan_and_marks_attention(
    tenant: TenantContext,
) -> None:
    seeded = await seed(
        tenant, next_fire_at=SLOT, cron="0 * * * *", timezone="UTC"
    )
    async with tenant.session_factory() as session, session.begin():
        session.add(
            ScheduleFire(
                id=uuid.uuid4(),
                tenant_id=tenant.tenant_id,
                schedule_id=seeded.schedule_id,
                schedule_revision_id=seeded.revision_id,
                scheduled_at=SLOT,
                status="SKIPPED",
                skip_reason="MISFIRE",
                missed_count=0,
            )
        )
    loop = loop_for(tenant, MaterialsClient(materials_for()))
    now = SLOT + timedelta(hours=3, seconds=30)

    assert await loop.run_once(now=now) is None

    rows = await fires(tenant, seeded.schedule_id)
    assert [(row.scheduled_at, row.skip_reason) for row in rows] == [
        (SLOT, "MISFIRE")
    ], "no partial MISFIRE/FIRE entries beyond the pre-existing conflict row"
    assert await executions(tenant, seeded.schedule_id) == []
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "NEEDS_ATTENTION"
    assert refreshed.attention_reason == "FIRE_CONFLICT"
    assert refreshed.next_fire_at is None
    assert refreshed.fire_lease_owner is None and refreshed.fire_lease_until is None


async def test_execution_conflict_rolls_back_fire_and_never_reuses_existing_execution(
    tenant: TenantContext,
) -> None:
    seeded = await seed(tenant, next_fire_at=SLOT)
    existing = await persist_task(
        tenant,
        idempotency_key=execution_key(seeded.schedule_id, SLOT),
    )
    loop = loop_for(tenant, MaterialsClient(materials_for()))

    assert await loop.run_once(now=SLOT + timedelta(seconds=1)) is None

    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "NEEDS_ATTENTION"
    assert refreshed.attention_reason == "FIRE_CONFLICT"
    assert refreshed.fire_lease_owner is None and refreshed.fire_lease_until is None
    async with tenant.session_factory() as session:
        untouched = await session.get(type(existing), existing.id)
    assert untouched is not None and untouched.schedule_id is None


async def test_conflict_resolution_supersedes_stale_authoritative_pointer(
    tenant: TenantContext,
) -> None:
    seeded = await seed(tenant, next_fire_at=SLOT)

    resolution = await resolve_fire_conflict(
        tenant.session_factory,
        tenant_id=tenant.tenant_id,
        schedule_id=seeded.schedule_id,
        revision_id=seeded.revision_id,
        expected_next_fire_at=SLOT + timedelta(hours=1),
        lease_token="unused",
        now=SLOT + timedelta(seconds=1),
    )

    assert resolution == WRITE_FIRE_SUPERSEDED
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "ACTIVE"
    assert refreshed.next_fire_at == SLOT


async def test_redis_down_maintenance_fallback_holds_cross_cycle_and_releases_on_cancel(
    tenant: TenantContext,
) -> None:
    assert tenant.settings.database_url is not None
    scope = f"fault-{uuid.uuid4().hex[:8]}"
    key = fallback_lock_key("worker.maintenance", scope)
    engines = [build_maintenance_fallback_engine(tenant.settings) for _ in range(3)]
    assert all(engine is not None for engine in engines)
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
            interval_sec=0.12,
            leader=_DownElector(),
            fallback_engine=engines[index],
        )
        await loop.run_forever(work)

    tasks = [
        asyncio.create_task(replica(0, 0.0)),
        asyncio.create_task(replica(1, 0.04)),
        asyncio.create_task(replica(2, 0.08)),
    ]
    try:
        await _wait_for(lambda: len(calls) >= 2)
        assert len(set(calls)) == 1
        holder = calls[0]
        assert await _try_lock_free(tenant.settings.database_url, key) is False
        seen = len(calls)
        await _wait_for(lambda: len(calls) > seen)
        assert set(calls) == {holder}
    finally:
        await _cancel(*tasks)
        for engine in engines:
            assert engine is not None
            await engine.dispose()

    assert await _try_lock_free(tenant.settings.database_url, key) is True
    after = render_metrics()
    scan_delta = _delta(
        after,
        before,
        MAINTENANCE_SCAN_METRIC,
        loop="worker.maintenance",
        runner="pg_fallback",
    )
    assert scan_delta == len(calls)
    assert 2 <= scan_delta <= len(calls) + 1
    assert (
        _delta(
            after,
            before,
            MAINTENANCE_LEADER_COORDINATION_METRIC,
            source="pg_try",
            outcome="acquired",
        )
        == 1
    )


async def test_partial_redis_partition_bounds_scanning_to_two_runners(
    tenant: TenantContext,
) -> None:
    assert tenant.settings.database_url is not None
    scope = f"partition-{uuid.uuid4().hex[:8]}"
    first = RedisLeaderElector(os.environ["REDIS_URL"])
    second = RedisLeaderElector(os.environ["REDIS_URL"])
    engines = [build_maintenance_fallback_engine(tenant.settings) for _ in range(3)]
    assert all(engine is not None for engine in engines)
    calls: list[str] = []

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
        assert len(runners) == 2
        assert "pod-fallback" in runners
        assert runners & {"pod-redis-a", "pod-redis-b"}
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
    scope = f"recover-{uuid.uuid4().hex[:8]}"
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
        interval_sec=0.08,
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
        assert await _try_lock_free(tenant.settings.database_url, key) is True
        after = render_metrics()
        assert (
            _delta(
                after,
                before,
                MAINTENANCE_LEADER_COORDINATION_METRIC,
                source="pg_unlock",
                outcome="ok",
            )
            >= 1
        )
    finally:
        await _cancel(task)
        await engine.dispose()
