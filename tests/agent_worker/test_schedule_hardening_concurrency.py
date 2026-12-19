"""TASK-016: real PostgreSQL concurrency reliability for scheduled hardening.

Every race uses two or more real asyncpg sessions/transactions against an isolated
PostgreSQL clone. Only the Console network boundary is a protocol double.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from muad_agent_worker.application.schedule_quota import ScheduleQuota
from muad_agent_worker.infrastructure.models.task import TaskSchedule, TaskScheduleRevision
from muad_agent_worker.main import app
from muad_agent_worker.scheduler.fire import (
    PRECHECK_RACED_ALLOW,
    WRITE_FIRE_LEASE_LOST,
    write_fire,
)
from muad_agent_worker.scheduler.recurrence import build_rule, plan_occurrence
from muad_contracts import SchedulePolicy, SkipReason
from muad_contracts.platform_settings import default_platform_settings

from agent_worker.conftest import TenantContext
from agent_worker.test_scheduled_v2_confirm import (
    confirm,
    count_rows,
    seed_draft,
)
from agent_worker.test_scheduled_v2_confirm_quota import _Materials, _Settings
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


def _plan_for(slot):
    rule = build_rule(kind="CRON", timezone="UTC", cron="0 9 * * *")
    return plan_occurrence(
        rule=rule,
        policy=SchedulePolicy(),
        next_fire_at=slot,
        now=slot + timedelta(seconds=1),
        grace_sec=60,
        occurrence_count=0,
    )


async def test_two_scheduler_replicas_concurrently_claim_without_duplicate_execution(
    tenant: TenantContext,
) -> None:
    """Two replicas claim the same due batch through SKIP LOCKED leases: one Fire/Execution each."""
    seeded = [
        await seed(
            tenant,
            next_fire_at=SLOT,
            cron="0 * * * *",
            timezone="UTC",
            owner=uuid.uuid4(),
        )
        for _ in range(4)
    ]
    first = loop_for(tenant, MaterialsClient(materials_for()))
    second = loop_for(tenant, MaterialsClient(materials_for()))
    for loop in (first, second):
        loop._settings = loop._settings.model_copy(  # noqa: SLF001
            update={"scheduler_batch_size": 2, "scheduler_admission_concurrency": 2}
        )
    moment = SLOT + timedelta(seconds=1)

    processed = await asyncio.gather(
        first.run_due(now=moment),
        second.run_due(now=moment),
    )
    assert sum(processed) == 4

    for item in seeded:
        assert len(await fires(tenant, item.schedule_id)) == 1
        assert len(await executions(tenant, item.schedule_id)) == 1
        refreshed = await fetch_schedule(tenant, item.schedule_id)
        assert refreshed.fire_lease_owner is None
        assert refreshed.fire_lease_until is None
        assert refreshed.next_fire_at == SLOT + timedelta(hours=1)
        assert refreshed.occurrence_count == 1

    # A later tick for the advanced pointer creates nothing and does not duplicate rows.
    assert await first.run_due(now=moment) == 0
    for item in seeded:
        assert len(await fires(tenant, item.schedule_id)) == 1
        assert len(await executions(tenant, item.schedule_id)) == 1


async def test_expired_claim_lease_before_write_rolls_back_zero_business_rows(
    tenant: TenantContext,
) -> None:
    """The lease is rechecked with the new statement after the schedule row lock wait."""
    seeded = await seed(tenant, next_fire_at=SLOT, cron="0 9 * * *", timezone="UTC")
    plan = _plan_for(SLOT)
    token = f"lock-wait-{uuid.uuid4().hex}"
    settings = default_platform_settings()
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskSchedule)
            .where(TaskSchedule.id == seeded.schedule_id)
            .values(
                fire_lease_owner=token,
                fire_lease_until=sa.text("statement_timestamp() + interval '150 milliseconds'"),
            )
        )

    async def write():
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

    assert outcome.result == WRITE_FIRE_LEASE_LOST
    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "ACTIVE"
    assert refreshed.next_fire_at == SLOT
    assert refreshed.occurrence_count == 0


async def test_expired_lease_after_quota_advisory_lock_wait_rolls_back_zero_writes(
    tenant: TenantContext,
) -> None:
    """Quota advisory lock wait can outlive the lease; first write is still blocked."""
    seeded = await seed(tenant, next_fire_at=SLOT, cron="0 9 * * *", timezone="UTC")
    plan = _plan_for(SLOT)
    token = f"quota-wait-{uuid.uuid4().hex}"
    settings = default_platform_settings()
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

    async def write():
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
    assert not pending.done()
    await holder_task
    outcome = await pending

    assert outcome.result == WRITE_FIRE_LEASE_LOST
    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.next_fire_at == SLOT and refreshed.occurrence_count == 0


async def test_precheck_raced_allow_returns_zero_business_writes(
    tenant: TenantContext,
) -> None:
    """A raced allow after a precheck denial does not partially commit MISFIRE/FIRE entries."""
    seeded = await seed(tenant, next_fire_at=SLOT, cron="0 * * * *", timezone="UTC")
    now = SLOT + timedelta(hours=3, seconds=30)
    rule = build_rule(kind="CRON", timezone="UTC", cron="0 * * * *")
    policy = SchedulePolicy()
    plan = plan_occurrence(
        rule=rule,
        policy=policy,
        next_fire_at=SLOT,
        now=now,
        grace_sec=60,
        occurrence_count=0,
    )
    assert len(plan.entries) == 2
    settings = default_platform_settings()
    lease_token = f"precheck-lease-{uuid.uuid4().hex}"
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskSchedule)
            .where(TaskSchedule.id == seeded.schedule_id)
            .values(
                fire_lease_owner=lease_token,
                fire_lease_until=sa.text("statement_timestamp() + interval '5 minutes'"),
            )
        )

    async with tenant.session_factory() as session, session.begin():
        revision = await session.get(TaskScheduleRevision, seeded.revision_id)
        assert revision is not None
        outcome = await write_fire(
            session,
            schedule_id=seeded.schedule_id,
            tenant_id=tenant.tenant_id,
            revision=revision,
            expected_next_fire_at=SLOT,
            policy=policy,
            plan=plan,
            now=now,
            admission=None,
            quota=ScheduleQuota.from_settings(settings),
            task_defaults=settings.task,
            lease_token=lease_token,
            precheck_reason=SkipReason.QUOTA,
        )

    assert outcome.result == PRECHECK_RACED_ALLOW
    assert outcome.fires == () and outcome.execution_id is None
    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "ACTIVE"
    assert refreshed.next_fire_at == SLOT
    assert refreshed.occurrence_count == 0
    assert refreshed.fire_lease_owner == lease_token


async def test_concurrent_confirms_do_not_exceed_user_schedule_quota(
    client,
    tenant: TenantContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two concurrent confirms for the same owner with quota=1 create exactly one Schedule."""
    monkeypatch.setattr(app.state, "schedule_materials_client", _Materials(), raising=False)
    monkeypatch.setattr(
        app.state,
        "platform_settings_client",
        _Settings(1),
        raising=False,
    )
    owner, agent = uuid.uuid4(), uuid.uuid4()
    first_draft = await seed_draft(tenant, owner=owner, agent=agent)
    second_draft = await seed_draft(tenant, owner=owner, agent=agent)

    first, second = await asyncio.gather(
        confirm(
            client,
            tenant,
            first_draft,
            actor=owner,
            key="race-confirm-1",
            ref="race-ref-1",
        ),
        confirm(
            client,
            tenant,
            second_draft,
            actor=owner,
            key="race-confirm-2",
            ref="race-ref-2",
        ),
    )

    assert sorted([first.status_code, second.status_code]) == [200, 429]
    failure = first if first.status_code == 429 else second
    assert failure.json()["code"] == "SCHEDULE_QUOTA_EXCEEDED"
    assert await count_rows(tenant, TaskSchedule) == 1
    assert await count_rows(tenant, TaskScheduleRevision) == 1


async def test_user_quota_lock_wait_does_not_block_other_user_or_pg_clock(
    tenant: TenantContext,
) -> None:
    """A blocked user must not serialize other users' writes or the deadline clock."""
    owner_a, owner_b = uuid.uuid4(), uuid.uuid4()
    seeded_a = await seed(tenant, next_fire_at=SLOT, cron="0 * * * *", timezone="UTC", owner=owner_a)
    seeded_b = await seed(tenant, next_fire_at=SLOT, cron="0 * * * *", timezone="UTC", owner=owner_b)
    loop = loop_for(tenant, MaterialsClient(materials_for()))
    loop._settings = loop._settings.model_copy(  # noqa: SLF001
        update={"scheduler_batch_size": 2, "scheduler_admission_concurrency": 2}
    )
    acquired = asyncio.Event()

    async def hold_user_a_lock() -> None:
        async with tenant.session_factory() as holder:
            async with holder.begin():
                await holder.execute(
                    sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
                    {
                        "identity": (
                            f"muad:schedule-quota:{tenant.tenant_id}:{owner_a}"
                        )
                    },
                )
                acquired.set()
                await asyncio.sleep(0.8)

    holder_task = asyncio.create_task(hold_user_a_lock())
    await asyncio.wait_for(acquired.wait(), timeout=2)
    run_task = asyncio.create_task(loop.run_due(now=SLOT + timedelta(seconds=1)))
    try:
        for _ in range(50):
            if await executions(tenant, seeded_b.schedule_id):
                break
            await asyncio.sleep(0.02)
        assert await executions(tenant, seeded_b.schedule_id)
        assert not await executions(tenant, seeded_a.schedule_id)
        clock = await asyncio.wait_for(loop._pg_clock(), timeout=1)  # noqa: SLF001
        assert clock.tzinfo is not None
    finally:
        await holder_task
        await asyncio.wait_for(run_task, timeout=5)
    assert await executions(tenant, seeded_a.schedule_id)


async def test_tenant_settings_load_is_bounded_concurrent_and_isolated(
    tenant: TenantContext,
) -> None:
    from muad_agent_worker.application.ports import PlatformSettingsSnapshot

    good_tenants = [f"{tenant.tenant_id}-good-{index}" for index in range(3)]
    for _index, tenant_id in enumerate(good_tenants):
        await seed(
            tenant,
            tenant_id=tenant_id,
            next_fire_at=SLOT,
            cron="0 * * * *",
            timezone="UTC",
            owner=uuid.uuid4(),
        )
    failed_tenant = f"{tenant.tenant_id}-fail"
    for _ in range(2):
        await seed(
            tenant,
            tenant_id=failed_tenant,
            next_fire_at=SLOT,
            cron="0 * * * *",
            timezone="UTC",
            owner=uuid.uuid4(),
        )

    class _SettingsClient:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0
            self.calls: dict[str, int] = {}

        async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = ""):
            self.calls[tenant_id] = self.calls.get(tenant_id, 0) + 1
            if tenant_id == failed_tenant:
                raise RuntimeError("settings unavailable")
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(0.1)
            finally:
                self.active -= 1
            return PlatformSettingsSnapshot(revision=1, settings={})

    settings_client = _SettingsClient()
    loop = loop_for(tenant, MaterialsClient(materials_for()), settings_client=settings_client)
    loop._settings = loop._settings.model_copy(  # noqa: SLF001
        update={"scheduler_batch_size": 10, "scheduler_admission_concurrency": 8}
    )
    all_custom = [*good_tenants, failed_tenant]
    try:
        processed = await loop.run_due(now=SLOT + timedelta(seconds=1))
        assert processed == 5
        assert settings_client.max_active >= 2
        assert settings_client.calls[failed_tenant] == 1
        assert all(settings_client.calls[t] == 1 for t in good_tenants)
    finally:
        async with tenant.session_factory() as session, session.begin():
            await session.execute(
                sa.text(
                    "UPDATE task.schedule_fire SET execution_id = NULL "
                    "WHERE tenant_id = ANY(:tenants)"
                ),
                {"tenants": all_custom},
            )
            await session.execute(
                sa.text(
                    "UPDATE task.task_schedule SET current_revision_id = NULL "
                    "WHERE tenant_id = ANY(:tenants)"
                ),
                {"tenants": all_custom},
            )
            for table in (
                "task_delivery_attempt",
                "task_delivery",
                "message_outbox",
                "task_human_interaction",
                "task_execution_checkpoint",
                "runtime_result_outbox",
                "runtime_operation",
                "task_event",
                "task_submission",
                "task_execution",
                "schedule_fire",
                "task_schedule_revision",
            ):
                await session.execute(
                    sa.text(f"DELETE FROM task.{table} WHERE tenant_id = ANY(:tenants)"),
                    {"tenants": all_custom},
                )
            await session.execute(
                sa.text("DELETE FROM task.task_schedule WHERE tenant_id = ANY(:tenants)"),
                {"tenants": all_custom},
            )


async def test_failed_tenant_settings_are_not_retried_within_same_round(
    tenant: TenantContext,
) -> None:
    from muad_agent_worker.application.ports import PlatformSettingsSnapshot

    for _ in range(2):
        await seed(
            tenant,
            next_fire_at=SLOT,
            cron="0 * * * *",
            timezone="UTC",
            owner=uuid.uuid4(),
        )

    class _FlakySettings:
        def __init__(self) -> None:
            self.calls = 0

        async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = ""):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("settings unavailable")
            return PlatformSettingsSnapshot(revision=1, settings={})

    client = _FlakySettings()
    loop = loop_for(tenant, MaterialsClient(materials_for()), settings_client=client)
    loop._settings = loop._settings.model_copy(  # noqa: SLF001
        update={"scheduler_batch_size": 1, "scheduler_admission_concurrency": 1}
    )
    cache: dict[str, object] = {}
    failures: set[str] = set()
    await loop.run_due(
        now=SLOT + timedelta(seconds=1), settings_cache=cache, settings_failures=failures
    )
    assert client.calls == 1
    assert tenant.tenant_id in failures
    await loop.run_due(
        now=SLOT + timedelta(seconds=1), settings_cache=cache, settings_failures=failures
    )
    assert client.calls == 1
    next_failures: set[str] = set()
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskSchedule)
            .where(TaskSchedule.tenant_id == tenant.tenant_id)
            .values(fire_lease_until=sa.text("statement_timestamp() - interval '1 second'"))
        )
    await loop.run_due(
        now=SLOT + timedelta(seconds=1),
        settings_cache=cache,
        settings_failures=next_failures,
    )
    assert client.calls == 2
