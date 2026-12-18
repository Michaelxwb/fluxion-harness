"""TASK-011 FEAT-09：批次只读预检、跳过材料准入与预检竞争恢复。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_worker.application.schedule_quota import (
    PrecheckCandidate,
    ScheduleQuota,
    precheck_fire_batch,
)
from muad_agent_worker.infrastructure.db import get_engine
from muad_agent_worker.infrastructure.models.task import ScheduleFire
from muad_agent_worker.metrics import SCHEDULE_PRECHECK_RACED_METRIC, value
from muad_agent_worker.scheduler import service as service_module
from muad_api import render_metrics
from muad_contracts import SchedulePolicy, SkipReason

from agent_worker.conftest import TenantContext
from agent_worker.helpers import persist_task
from agent_worker.test_scheduled_v2_fire import (
    SLOT,
    MaterialsClient,
    executions,
    fetch_schedule,
    fires,
    loop_for,
    materials_for,
    payload_for,
    seed,
    settings_with,
)

pytestmark = pytest.mark.integration


async def _add_fire(
    tenant: TenantContext,
    *,
    schedule_id: uuid.UUID,
    revision_id: uuid.UUID,
    scheduled_at,
    status: str = "EXECUTION_CREATED",
) -> None:
    async with tenant.session_factory() as session, session.begin():
        session.add(
            ScheduleFire(
                id=uuid.uuid4(),
                tenant_id=tenant.tenant_id,
                schedule_id=schedule_id,
                schedule_revision_id=revision_id,
                scheduled_at=scheduled_at,
                status=status,
                missed_count=0,
            )
        )


def _candidate(
    *,
    tenant_id: str,
    schedule_id: uuid.UUID,
    owner: uuid.UUID,
    mode: str = "SKILL",
    quota: ScheduleQuota,
    policy: SchedulePolicy | None = None,
) -> PrecheckCandidate:
    return PrecheckCandidate(
        schedule_id=schedule_id,
        tenant_id=tenant_id,
        owner_user_id=owner,
        timezone="UTC",
        scheduled_at=SLOT,
        mode=mode,
        concurrency_policy=(policy or SchedulePolicy()).concurrency_policy,
        quota=quota,
    )


async def test_precheck_batch_groups_quota_and_overlap_in_constant_queries(
    tenant: TenantContext,
) -> None:
    owner_fire = uuid.uuid4()
    owner_agentic = uuid.uuid4()
    owner_open = uuid.uuid4()
    owner_ok = uuid.uuid4()
    owner_overlap = uuid.uuid4()
    high_agentic = ScheduleQuota(
        max_schedules_per_user=50,
        min_schedule_interval_sec=60,
        max_fires_per_day_per_user=100,
        max_agentic_runs_per_day_per_user=100,
        max_concurrent_agentic_executions_per_user=100,
    )
    fire_limit = ScheduleQuota(
        max_schedules_per_user=50,
        min_schedule_interval_sec=60,
        max_fires_per_day_per_user=1,
        max_agentic_runs_per_day_per_user=100,
        max_concurrent_agentic_executions_per_user=100,
    )
    agentic_limit = ScheduleQuota(
        max_schedules_per_user=50,
        min_schedule_interval_sec=60,
        max_fires_per_day_per_user=100,
        max_agentic_runs_per_day_per_user=1,
        max_concurrent_agentic_executions_per_user=100,
    )
    concurrency_limit = ScheduleQuota(
        max_schedules_per_user=50,
        min_schedule_interval_sec=60,
        max_fires_per_day_per_user=100,
        max_agentic_runs_per_day_per_user=100,
        max_concurrent_agentic_executions_per_user=1,
    )

    skill_fire = await seed(
        tenant,
        owner=owner_fire,
        mode="SKILL",
        next_fire_at=SLOT,
        payload=payload_for("SKILL"),
    )
    await _add_fire(
        tenant,
        schedule_id=skill_fire.schedule_id,
        revision_id=skill_fire.revision_id,
        scheduled_at=SLOT - timedelta(hours=1),
    )
    agentic_fire = await seed(
        tenant,
        owner=owner_agentic,
        mode="AGENTIC",
        next_fire_at=SLOT,
        payload=payload_for("AGENTIC"),
    )
    await _add_fire(
        tenant,
        schedule_id=agentic_fire.schedule_id,
        revision_id=agentic_fire.revision_id,
        scheduled_at=SLOT - timedelta(hours=1),
    )
    open_agentic = await seed(
        tenant,
        owner=owner_open,
        mode="AGENTIC",
        next_fire_at=SLOT,
        payload=payload_for("AGENTIC"),
    )
    await persist_task(
        tenant,
        actor_user_id=owner_open,
        task_type="AGENTIC",
        status="RUNNING",
    )
    allowed = await seed(
        tenant,
        owner=owner_ok,
        mode="AGENTIC",
        next_fire_at=SLOT,
        payload=payload_for("AGENTIC"),
    )
    overlapped = await seed(
        tenant,
        owner=owner_overlap,
        mode="SKILL",
        next_fire_at=SLOT,
        payload=payload_for("SKILL"),
    )
    await persist_task(
        tenant,
        schedule_id=overlapped.schedule_id,
        task_type="SKILL",
        status="RUNNING",
    )
    candidates = [
        _candidate(
            tenant_id=tenant.tenant_id,
            schedule_id=skill_fire.schedule_id,
            owner=owner_fire,
            quota=fire_limit,
        ),
        _candidate(
            tenant_id=tenant.tenant_id,
            schedule_id=agentic_fire.schedule_id,
            owner=owner_agentic,
            mode="AGENTIC",
            quota=agentic_limit,
        ),
        _candidate(
            tenant_id=tenant.tenant_id,
            schedule_id=open_agentic.schedule_id,
            owner=owner_open,
            mode="AGENTIC",
            quota=concurrency_limit,
        ),
        _candidate(
            tenant_id=tenant.tenant_id,
            schedule_id=allowed.schedule_id,
            owner=owner_ok,
            mode="AGENTIC",
            quota=high_agentic,
        ),
        _candidate(
            tenant_id=tenant.tenant_id,
            schedule_id=overlapped.schedule_id,
            owner=owner_overlap,
            quota=high_agentic,
        ),
    ]

    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    engine = get_engine()
    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with tenant.session_factory() as session:
            reasons = await precheck_fire_batch(session, candidates)
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture)

    assert reasons[skill_fire.schedule_id] is SkipReason.QUOTA
    assert reasons[agentic_fire.schedule_id] is SkipReason.QUOTA
    assert reasons[open_agentic.schedule_id] is SkipReason.QUOTA
    assert reasons[allowed.schedule_id] is None
    assert reasons[overlapped.schedule_id] is SkipReason.OVERLAP
    assert len(statements) == 2, f"批次预检应为常数条 SQL，实际 {len(statements)}"
    assert not any("pg_advisory" in statement for statement in statements)
    assert any("EXISTS" in statement.upper() for statement in statements)
    assert any("VALUES" in statement.upper() for statement in statements)


async def test_precheck_quota_denial_skips_console_and_writes_skipped_quota(
    tenant: TenantContext,
) -> None:
    seeded = await seed(tenant, next_fire_at=SLOT)
    await _add_fire(
        tenant,
        schedule_id=seeded.schedule_id,
        revision_id=seeded.revision_id,
        scheduled_at=SLOT - timedelta(hours=1),
    )
    client = MaterialsClient(materials_for())
    loop = loop_for(
        tenant, client, settings_client=settings_with(max_fires_per_day_per_user=1)
    )

    assert await loop.run_once(now=SLOT + timedelta(seconds=1)) is None

    assert client.calls == [], "预检已拒绝时不得再调用 Console 准入"
    rows = await fires(tenant, seeded.schedule_id)
    assert [(row.scheduled_at, row.status, row.skip_reason) for row in rows] == [
        (SLOT - timedelta(hours=1), "EXECUTION_CREATED", None),
        (SLOT, "SKIPPED", "QUOTA"),
    ]
    assert await executions(tenant, seeded.schedule_id) == []
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.fire_lease_owner is None
    assert refreshed.next_fire_at == SLOT + timedelta(days=1)
    assert 'schedule_admission_total{status="skipped_precheck"}' in render_metrics()


async def test_precheck_overlap_denies_before_console_admission(
    tenant: TenantContext,
) -> None:
    seeded = await seed(tenant, next_fire_at=SLOT)
    await persist_task(
        tenant,
        schedule_id=seeded.schedule_id,
        status="RUNNING",
        task_type="SKILL",
    )
    client = MaterialsClient(materials_for())
    loop = loop_for(tenant, client)

    assert await loop.run_once(now=SLOT + timedelta(seconds=1)) is None

    assert client.calls == []
    [fire] = await fires(tenant, seeded.schedule_id)
    assert (fire.status, fire.skip_reason) == ("SKIPPED", "OVERLAP")
    assert fire.execution_id is None
    roots = await executions(tenant, seeded.schedule_id)
    assert len(roots) == 1 and roots[0].schedule_fire_id is None, "只保留预置的进行中执行"


async def test_precheck_raced_allow_reuses_lease_and_never_commits_partial_plan(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_worker.scheduler import fire as fire_module

    seeded = await seed(
        tenant,
        next_fire_at=SLOT,
        cron="0 * * * *",
        timezone="UTC",
    )
    now = SLOT + timedelta(hours=3, seconds=30)

    async def force_precheck_denial(
        _session: Any, candidates: list[PrecheckCandidate]
    ) -> dict[uuid.UUID, SkipReason | None]:
        return {item.schedule_id: SkipReason.QUOTA for item in candidates}

    monkeypatch.setattr(service_module, "precheck_fire_batch", force_precheck_denial)
    calls: list[tuple[str | None, str, str]] = []
    original_write = fire_module.write_fire

    async def spy_write(session: Any, **kwargs: Any):
        outcome = await original_write(session, **kwargs)
        calls.append(
            (
                None
                if kwargs.get("precheck_reason") is None
                else str(kwargs["precheck_reason"]),
                kwargs["lease_token"],
                outcome.result,
            )
        )
        return outcome

    monkeypatch.setattr(service_module, "write_fire", spy_write)
    client = MaterialsClient(materials_for())
    loop = loop_for(tenant, client)
    raced_before = value(SCHEDULE_PRECHECK_RACED_METRIC)

    execution_id = await loop.run_once(now=now)

    assert execution_id is not None
    assert len(client.calls) == 1, "预检竞争恢复后同一 claim 只需一次正式准入"
    assert len(calls) == 2
    assert calls[0][0] == "QUOTA" and calls[0][1] == calls[1][1]
    assert calls[0][2] == "PRECHECK_RACED_ALLOW"
    assert calls[1][0] is None and calls[1][2] == "WRITTEN"
    assert value(SCHEDULE_PRECHECK_RACED_METRIC) == raced_before + 1

    rows = await fires(tenant, seeded.schedule_id)
    assert [(row.status, row.skip_reason, row.missed_count) for row in rows] == [
        ("SKIPPED", "MISFIRE", 2),
        ("EXECUTION_CREATED", None, 0),
    ]
    assert len(await executions(tenant, seeded.schedule_id)) == 1
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.occurrence_count == 4
    assert refreshed.fire_lease_owner is None and refreshed.fire_lease_until is None
    assert 'schedule_admission_total{status="ok"}' in render_metrics()


async def test_precheck_batch_runs_once_per_claimed_batch(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(5):
        await seed(tenant, next_fire_at=SLOT)
    loop = loop_for(tenant, MaterialsClient(materials_for()))
    loop._settings = loop._settings.model_copy(  # noqa: SLF001
        update={"scheduler_batch_size": 5, "scheduler_admission_concurrency": 2}
    )
    batches: list[int] = []
    original = service_module.precheck_fire_batch

    async def spy(session: Any, candidates: list[PrecheckCandidate]):
        batches.append(len(candidates))
        return await original(session, candidates)

    monkeypatch.setattr(service_module, "precheck_fire_batch", spy)

    assert await loop.run_due(now=SLOT + timedelta(seconds=1)) == 5
    assert sum(batches) == 5
    assert batches and max(batches) <= 2, "每批领取量受 admission_concurrency 限制，预检每批一次"
    assert 'schedule_admission_total{status="ok"}' in render_metrics()


async def test_normal_fire_writes_fire_and_execution_in_one_statement_without_update(
    tenant: TenantContext,
) -> None:
    seeded = await seed(tenant, next_fire_at=SLOT)
    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    engine = get_engine()
    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        loop = loop_for(tenant, MaterialsClient(materials_for()))
        assert await loop.run_once(now=SLOT + timedelta(seconds=1)) is not None
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture)

    combined = [
        statement
        for statement in statements
        if "inserted_fire" in statement and "inserted_execution" in statement
    ]
    assert len(combined) == 1
    assert not any("UPDATE task.schedule_fire" in statement for statement in statements)
    assert len(await fires(tenant, seeded.schedule_id)) == 1
    assert len(await executions(tenant, seeded.schedule_id)) == 1
