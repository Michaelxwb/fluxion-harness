"""TASK-010：空/缺失 Revision、非法 recurrence 的坏行隔离与恢复。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_worker.application.schedule_admission import AdmissionOutcome
from muad_agent_worker.application.schedule_lifecycle import ScheduleService
from muad_agent_worker.infrastructure.models.task import (
    TaskEvent,
    TaskSchedule,
    TaskScheduleRevision,
)
from muad_agent_worker.metrics import SCHEDULE_INVALID_STATE_METRIC
from muad_api import render_metrics
from muad_contracts.platform_settings import default_platform_settings

from agent_worker.conftest import TenantContext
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


async def _seed_schedule_without_revision(
    tenant: TenantContext, *, next_fire_at: datetime | None
) -> uuid.UUID:
    schedule_id = uuid.uuid4()
    owner = uuid.uuid4()
    async with tenant.session_factory() as session, session.begin():
        session.add(
            TaskSchedule(
                id=schedule_id,
                tenant_id=tenant.tenant_id,
                owner_user_id=owner,
                agent_id=uuid.uuid4(),
                name="broken schedule",
                status="ACTIVE",
                config_version=1,
                next_fire_at=next_fire_at,
                created_by=owner,
            )
        )
    return schedule_id


async def _schedule_events(
    tenant: TenantContext, schedule_id: uuid.UUID
) -> list[TaskEvent]:
    async with tenant.session_factory() as session:
        rows = await session.scalars(
            sa.select(TaskEvent)
            .where(
                TaskEvent.tenant_id == tenant.tenant_id,
                TaskEvent.entity_type == "SCHEDULE",
                TaskEvent.entity_id == schedule_id,
            )
            .order_by(TaskEvent.seq)
        )
    return list(rows)


def _invalid_count(reason: str) -> int:
    text = render_metrics()
    prefix = f'{SCHEDULE_INVALID_STATE_METRIC}{{reason="{reason}"}}'
    for line in text.splitlines():
        if line.startswith(prefix):
            return int(line.split()[-1])
    return 0


async def test_null_revision_rows_are_claimed_flagged_and_do_not_starve_healthy(
    tenant: TenantContext,
) -> None:
    initial = _invalid_count("REVISION_MISSING")
    without_pointer = await _seed_schedule_without_revision(tenant, next_fire_at=None)
    with_pointer = await _seed_schedule_without_revision(
        tenant, next_fire_at=SLOT
    )
    healthy = await seed(tenant, next_fire_at=SLOT)
    loop = loop_for(tenant, MaterialsClient(materials_for()))

    loop._settings = loop._settings.model_copy(update={"scheduler_admission_concurrency": 1})
    processed = await loop.run_due(now=SLOT + timedelta(seconds=1))

    assert processed == 3
    assert len(await executions(tenant, healthy.schedule_id)) == 1
    for schedule_id in (without_pointer, with_pointer):
        row = await fetch_schedule(tenant, schedule_id)
        assert row.status == "NEEDS_ATTENTION"
        assert row.attention_reason == "REVISION_MISSING"
        assert row.next_fire_at is None
        assert row.fire_lease_owner is None and row.fire_lease_until is None
        events = await _schedule_events(tenant, schedule_id)
        assert [event.event_type for event in events] == ["NEEDS_ATTENTION"]
        assert events[0].payload_json["reason"] == "REVISION_MISSING"
        assert await fires(tenant, schedule_id) == []
    assert _invalid_count("REVISION_MISSING") - initial == 2
    # 坏行已转 NEEDS_ATTENTION 并清指针/租约，同一 drain 不热循环。
    assert await loop.run_due(now=SLOT + timedelta(seconds=2)) == 0


async def test_missing_or_deleted_revision_is_flagged_needs_attention(
    tenant: TenantContext,
) -> None:
    seeded = await seed(tenant, next_fire_at=SLOT)
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskScheduleRevision)
            .where(TaskScheduleRevision.id == seeded.revision_id)
            .values(is_deleted=True)
        )
    loop = loop_for(tenant, MaterialsClient(materials_for()))

    assert await loop.run_due(now=SLOT + timedelta(seconds=1)) == 1

    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "NEEDS_ATTENTION"
    assert refreshed.attention_reason == "REVISION_MISSING"
    assert refreshed.next_fire_at is None
    assert refreshed.fire_lease_owner is None and refreshed.fire_lease_until is None
    events = await _schedule_events(tenant, seeded.schedule_id)
    assert [event.event_type for event in events] == ["NEEDS_ATTENTION"]
    assert events[0].payload_json["reason"] == "REVISION_MISSING"
    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []


@pytest.mark.parametrize(
    ("cron", "policy"),
    [
        ("not a cron", None),
        ("0 9 31 2 *", None),
        ("0 9 * * *", {"concurrency_policy": "BOGUS"}),
    ],
)
async def test_invalid_revision_data_is_flagged_recurrence_invalid(
    tenant: TenantContext, cron: str, policy: dict[str, object] | None
) -> None:
    seeded = await seed(
        tenant,
        next_fire_at=SLOT,
        cron=cron,
        timezone="UTC",
        schedule_policy=policy,
    )
    loop = loop_for(tenant, MaterialsClient(materials_for()))

    assert await loop.run_due(now=SLOT + timedelta(seconds=1)) == 1

    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "NEEDS_ATTENTION"
    assert refreshed.attention_reason == "RECURRENCE_INVALID"
    assert refreshed.next_fire_at is None
    assert refreshed.fire_lease_owner is None and refreshed.fire_lease_until is None
    events = await _schedule_events(tenant, seeded.schedule_id)
    assert [event.event_type for event in events] == ["NEEDS_ATTENTION"]
    assert events[0].payload_json["reason"] == "RECURRENCE_INVALID"
    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []
    assert await loop.run_due(now=SLOT + timedelta(seconds=2)) == 0


async def test_resume_after_fixing_bad_schedule_recomputes_pointer_without_backfill(
    tenant: TenantContext,
) -> None:
    seeded = await seed(
        tenant,
        next_fire_at=SLOT,
        cron="0 9 * * *",
        timezone="Asia/Shanghai",
    )
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskScheduleRevision)
            .where(TaskScheduleRevision.id == seeded.revision_id)
            .values(is_deleted=True)
        )
    loop = loop_for(tenant, MaterialsClient(materials_for()))
    assert await loop.run_due(now=SLOT + timedelta(seconds=1)) == 1
    assert (await fetch_schedule(tenant, seeded.schedule_id)).status == "NEEDS_ATTENTION"

    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskScheduleRevision)
            .where(TaskScheduleRevision.id == seeded.revision_id)
            .values(is_deleted=False)
        )

    class _Accept:
        settings = default_platform_settings()

        async def admit(self, _request: object, *, retry_transient_once: bool = False):
            return AdmissionOutcome()

    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    async with tenant.session_factory() as session, session.begin():
        outcome = await ScheduleService(session, now=now).resume(
            seeded.schedule_id,
            tenant_id=tenant.tenant_id,
            actor_user_id=seeded.owner_user_id,
            admission=_Accept(),
            reason="fixed revision",
        )
        resumed = outcome.schedule
    assert resumed is not None
    assert resumed.status == "ACTIVE"
    assert resumed.attention_reason is None and resumed.attention_since is None
    assert resumed.fire_lease_owner is None and resumed.fire_lease_until is None
    assert resumed.next_fire_at == datetime(2026, 3, 11, 1, 0, tzinfo=UTC)
    assert await fires(tenant, seeded.schedule_id) == []
    assert await executions(tenant, seeded.schedule_id) == []
