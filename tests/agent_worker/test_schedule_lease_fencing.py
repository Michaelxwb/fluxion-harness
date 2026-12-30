"""TASK-010：调度租约领取、锁后/配额锁后租约栅栏与生命周期清租约。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_worker.application.schedule_lifecycle import ScheduleService
from muad_agent_worker.application.schedule_quota import ScheduleQuota
from muad_agent_worker.infrastructure.models.task import (
    TaskSchedule,
    TaskScheduleRevision,
)
from muad_agent_worker.metrics import SCHEDULE_FIRE_LEASE_LOST_METRIC, value
from muad_agent_worker.scheduler.fire import (
    WRITE_FIRE_LEASE_LOST,
    WRITE_FIRE_SUPERSEDED,
    write_fire,
)
from muad_agent_worker.scheduler.recurrence import build_rule, plan_occurrence
from muad_agent_worker.scheduler.service import SchedulerLoop
from muad_common import SharedSettings
from muad_contracts import SchedulePolicy, SkipReason
from muad_contracts.platform_settings import default_platform_settings

from agent_worker.conftest import RecordingNotifier, TenantContext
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


async def test_claim_batch_sets_pg_lease_and_blocks_second_claim(
    tenant: TenantContext,
) -> None:
    seeded = [await seed(tenant, next_fire_at=SLOT) for _ in range(3)]
    loop = loop_for(tenant, MaterialsClient(materials_for()))
    loop._owner = "worker-" + "x" * 128
    moment = SLOT + timedelta(seconds=1)

    scanned = await loop._scan_due_schedules(moment, limit=10)  # noqa: SLF001
    assert len(scanned) == 3 and all(item.lease_token == "" for item in scanned)
    updated = {item.id: (await fetch_schedule(tenant, item.id)).update_time for item in scanned}
    claimed = await loop._claim_due_candidates(scanned, moment)  # noqa: SLF001
    assert len(claimed) == 3
    tokens = {item.lease_token for item in claimed}
    assert len(tokens) == 1 and len(next(iter(tokens))) <= 128
    for due in claimed:
        row = await fetch_schedule(tenant, due.id)
        assert row.update_time == updated[due.id]
        assert row.fire_lease_owner == due.lease_token
        assert row.fire_lease_until is not None
        assert row.fire_lease_until > moment

    assert await loop._scan_due_schedules(moment, limit=10) == []  # noqa: SLF001

    first = seeded[0]
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskSchedule)
            .where(TaskSchedule.id == first.schedule_id)
            .values(fire_lease_until=sa.text("statement_timestamp() - interval '1 second'"))
        )
    reclaimed_scan = await loop._scan_due_schedules(moment, limit=10)  # noqa: SLF001
    assert [item.id for item in reclaimed_scan] == [first.schedule_id]
    reclaimed = await loop._claim_due_candidates(reclaimed_scan, moment)  # noqa: SLF001
    assert reclaimed[0].lease_token != claimed[0].lease_token


async def test_run_due_limits_each_claim_to_admission_concurrency(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch, notifier: RecordingNotifier,
) -> None:
    seeded = [await seed(tenant, next_fire_at=SLOT) for _ in range(5)]
    loop = loop_for(tenant, MaterialsClient(materials_for()))
    loop._notifier = notifier
    limits: list[int] = []
    original = loop._scan_due_schedules  # noqa: SLF001

    async def spy(moment: datetime, *, limit: int, **kwargs):
        limits.append(limit)
        return await original(moment, limit=limit, **kwargs)

    monkeypatch.setattr(loop, "_scan_due_schedules", spy)
    loop._settings = loop._settings.model_copy(  # noqa: SLF001
        update={"scheduler_batch_size": 5, "scheduler_admission_concurrency": 2}
    )

    assert await loop.run_due(now=SLOT + timedelta(seconds=1)) == 5
    assert limits and max(limits) <= 2
    assert sum(limits) == 5
    assert notifier.calls == ["claim"] * 3
    for item in seeded:
        assert len(await executions(tenant, item.schedule_id)) == 1
        refreshed = await fetch_schedule(tenant, item.schedule_id)
        assert refreshed.fire_lease_owner is None and refreshed.fire_lease_until is None


async def test_expired_lease_blocks_write_without_any_business_row(
    tenant: TenantContext,
) -> None:
    seeded = await seed(tenant, next_fire_at=SLOT)
    before = value(SCHEDULE_FIRE_LEASE_LOST_METRIC)

    async def expire_during_admission() -> None:
        async with tenant.session_factory() as session, session.begin():
            await session.execute(
                sa.update(TaskSchedule)
                .where(TaskSchedule.id == seeded.schedule_id)
                .values(
                    fire_lease_until=sa.text(
                        "statement_timestamp() - interval '1 second'"
                    )
                )
            )

    loop = loop_for(
        tenant, MaterialsClient(materials_for(), hook=expire_during_admission)
    )
    assert await loop.run_once(now=SLOT + timedelta(seconds=1)) is None

    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "ACTIVE"
    assert refreshed.next_fire_at == SLOT
    assert refreshed.occurrence_count == 0
    assert value(SCHEDULE_FIRE_LEASE_LOST_METRIC) == before + 1


def _plan_for(slot: datetime):
    rule = build_rule(kind="CRON", timezone="UTC", cron="0 9 * * *")
    return plan_occurrence(
        rule=rule,
        policy=SchedulePolicy(),
        next_fire_at=slot,
        now=slot + timedelta(seconds=1),
        grace_sec=60,
        occurrence_count=0,
    )


async def test_schedule_row_lock_wait_rechecks_lease_with_new_pg_statement(
    tenant: TenantContext,
) -> None:
    seeded = await seed(
        tenant, next_fire_at=SLOT, cron="0 9 * * *", timezone="UTC"
    )
    plan = _plan_for(SLOT)
    token = f"lock-wait-{uuid.uuid4().hex}"
    settings = default_platform_settings()
    before = value(SCHEDULE_FIRE_LEASE_LOST_METRIC)
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskSchedule)
            .where(TaskSchedule.id == seeded.schedule_id)
            .values(
                fire_lease_owner=token,
                fire_lease_until=sa.text("statement_timestamp() + interval '150 milliseconds'"),
            )
        )

    async def write() -> object:
        async with tenant.session_factory() as session, session.begin():
            revision = await session.get(TaskScheduleRevision, seeded.revision_id)
            assert revision is not None
            return await write_fire(
                session,
                schedule_id=seeded.schedule_id,
                tenant_id=tenant.tenant_id,
                revision=revision,
                expected_next_fire_at=SLOT,
                policy=SchedulePolicy(),
                plan=plan,
                now=SLOT + timedelta(seconds=1),
                admission=None,
                quota=ScheduleQuota.from_settings(settings),
                task_defaults=settings.task,
                lease_token=token,
                precheck_reason=SkipReason.QUOTA,
            )

    async with tenant.session_factory() as blocker:
        async with blocker.begin():
            await blocker.execute(
                sa.select(TaskSchedule)
                .where(TaskSchedule.id == seeded.schedule_id)
                .with_for_update()
            )
            pending = asyncio.create_task(write())
            await asyncio.sleep(0.25)
            assert not pending.done()
    outcome = await pending

    assert outcome.result == WRITE_FIRE_LEASE_LOST  # type: ignore[attr-defined]
    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []
    assert value(SCHEDULE_FIRE_LEASE_LOST_METRIC) >= before + 1


async def test_quota_advisory_lock_wait_rechecks_lease_before_first_write(
    tenant: TenantContext,
) -> None:
    seeded = await seed(
        tenant, next_fire_at=SLOT, cron="0 9 * * *", timezone="UTC"
    )
    plan = _plan_for(SLOT)
    token = f"quota-wait-{uuid.uuid4().hex}"
    settings = default_platform_settings()
    before = value(SCHEDULE_FIRE_LEASE_LOST_METRIC)
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskSchedule)
            .where(TaskSchedule.id == seeded.schedule_id)
            .values(
                fire_lease_owner=token,
                fire_lease_until=sa.text("statement_timestamp() + interval '1 second'"),
            )
        )
    lock_acquired = asyncio.Event()

    async def hold_quota_lock() -> None:
        async with tenant.session_factory() as holder:
            async with holder.begin():
                await holder.execute(
                    sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
                    {
                        "identity": (
                            f"muad:schedule-quota:{tenant.tenant_id}:{seeded.owner_user_id}"
                        )
                    },
                )
                lock_acquired.set()
                await asyncio.sleep(1.3)

    async def write() -> object:
        async with tenant.session_factory() as session, session.begin():
            revision = await session.get(TaskScheduleRevision, seeded.revision_id)
            assert revision is not None
            return await write_fire(
                session,
                schedule_id=seeded.schedule_id,
                tenant_id=tenant.tenant_id,
                revision=revision,
                expected_next_fire_at=SLOT,
                policy=SchedulePolicy(),
                plan=plan,
                now=SLOT + timedelta(seconds=1),
                admission=None,
                quota=ScheduleQuota.from_settings(settings),
                task_defaults=settings.task,
                lease_token=token,
                precheck_reason=SkipReason.QUOTA,
            )

    holder_task = asyncio.create_task(hold_quota_lock())
    await asyncio.wait_for(lock_acquired.wait(), timeout=2)
    pending = asyncio.create_task(write())
    await asyncio.sleep(0.5)
    assert not pending.done(), "write transaction must wait for the quota advisory lock"
    await holder_task
    outcome = await pending

    assert outcome.result == WRITE_FIRE_LEASE_LOST  # type: ignore[attr-defined]
    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "ACTIVE" and refreshed.next_fire_at == SLOT
    assert refreshed.occurrence_count == 0
    assert value(SCHEDULE_FIRE_LEASE_LOST_METRIC) >= before + 1


async def test_lifecycle_pause_clears_lease_and_old_token_write_is_rejected(
    tenant: TenantContext,
) -> None:
    seeded = await seed(
        tenant, next_fire_at=SLOT, cron="0 9 * * *", timezone="UTC"
    )
    plan = _plan_for(SLOT)
    token = f"lifecycle-{uuid.uuid4().hex}"
    settings = default_platform_settings()
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskSchedule)
            .where(TaskSchedule.id == seeded.schedule_id)
            .values(
                fire_lease_owner=token,
                fire_lease_until=sa.text("statement_timestamp() + interval '1 minute'"),
            )
        )
    async with tenant.session_factory() as session, session.begin():
        await ScheduleService(session, now=SLOT).pause(
            seeded.schedule_id,
            tenant_id=tenant.tenant_id,
            actor_user_id=seeded.owner_user_id,
            reason="test pause",
        )
    paused = await fetch_schedule(tenant, seeded.schedule_id)
    assert paused.status == "PAUSED"
    assert paused.fire_lease_owner is None and paused.fire_lease_until is None

    async with tenant.session_factory() as session, session.begin():
        revision = await session.get(TaskScheduleRevision, seeded.revision_id)
        assert revision is not None
        outcome = await write_fire(
            session,
            schedule_id=seeded.schedule_id,
            tenant_id=tenant.tenant_id,
            revision=revision,
            expected_next_fire_at=SLOT,
            policy=SchedulePolicy(),
            plan=plan,
            now=SLOT + timedelta(seconds=1),
            admission=None,
            quota=ScheduleQuota.from_settings(settings),
            task_defaults=settings.task,
            lease_token=token,
            precheck_reason=SkipReason.QUOTA,
        )
    assert outcome.result == WRITE_FIRE_SUPERSEDED
    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []


def test_lease_budget_validation_rejects_too_small_configured_lease() -> None:
    settings = SharedSettings(
        _env_file=None,
        scheduler_fire_lease_sec=30,
        control_http_read_timeout_sec=60.0,
    )
    with pytest.raises(ValueError, match="scheduler_fire_lease_sec"):
        SchedulerLoop(
            object(),  # type: ignore[arg-type]
            object(),  # type: ignore[arg-type]
            settings,
        )
    valid = SharedSettings(_env_file=None)
    assert SchedulerLoop(object(), object(), valid)  # type: ignore[arg-type]


async def test_held_schedule_is_skipped_before_admission_and_wrong_tenant_cannot_lease(
    tenant: TenantContext, notifier: RecordingNotifier,
) -> None:
    from dataclasses import replace

    first, second = [await seed(tenant, next_fire_at=SLOT) for _ in range(2)]
    loop = loop_for(tenant, MaterialsClient(materials_for()))
    loop._notifier = notifier
    candidates = await loop._scan_due_schedules(SLOT, limit=2)
    assert not await loop._claim_due_candidates([replace(candidates[0], tenant_id="incorrect")], SLOT)
    async with tenant.session_factory() as blocker, blocker.begin():
        await blocker.execute(
            sa.select(TaskSchedule).where(TaskSchedule.id == first.schedule_id).with_for_update()
        )
        assert await asyncio.wait_for(loop.run_due(now=SLOT), 3) == 1
        assert await asyncio.wait_for(loop.run_due(now=SLOT), 3) == 0
        assert not await fires(tenant, first.schedule_id)
        assert len(await executions(tenant, second.schedule_id)) == 1
        assert notifier.calls == ["claim"]
    assert await loop.run_due(now=SLOT) == 1
    assert len(await executions(tenant, first.schedule_id)) == 1


async def test_batch_lease_starts_after_a_delayed_statement_can_lock(tenant: TenantContext) -> None:
    seeded = await seed(tenant, next_fire_at=SLOT)
    loop = loop_for(tenant, MaterialsClient(materials_for()))
    due = await loop._scan_due_schedules(SLOT, limit=2)
    async with tenant.session_factory() as blocker, blocker.begin():
        await blocker.execute(sa.text("LOCK TABLE task.task_schedule IN SHARE MODE"))
        claim = asyncio.create_task(loop._claim_due_candidates(due, SLOT))
        async with asyncio.timeout(3):
            while not await blocker.scalar(sa.text(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                "AND relation='task.task_schedule'::regclass AND mode='RowExclusiveLock')"
            )):
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.12)
        released = await blocker.scalar(sa.select(sa.func.clock_timestamp()))
    assert len(await asyncio.wait_for(claim, 3)) == 1
    row = await fetch_schedule(tenant, seeded.schedule_id)
    assert row.fire_lease_until is not None
    assert row.fire_lease_until >= released + timedelta(seconds=tenant.settings.scheduler_fire_lease_sec)


def test_lease_covers_control_read_settings_request_and_write_lock() -> None:
    from muad_agent_worker.scheduler.service import _lease_budget_invalid
    from muad_api.platform_settings import PLATFORM_SETTINGS_TIMEOUT_SEC

    settings = SharedSettings(_env_file=None, control_http_read_timeout_sec=60, scheduler_fire_lease_sec=80)
    assert PLATFORM_SETTINGS_TIMEOUT_SEC == 5
    assert _lease_budget_invalid(settings) is None
    insufficient = settings.model_copy(update={"scheduler_fire_lease_sec": 79})
    assert _lease_budget_invalid(insufficient) is not None
