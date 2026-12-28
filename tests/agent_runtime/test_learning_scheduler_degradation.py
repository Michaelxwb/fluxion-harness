"""E-01: learning scheduler failures degrade without touching the Run (TASK-005)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application import learning_scheduler as scheduler_module
from muad_agent_runtime.application.learning_scheduler import LearningSupervisor
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import EvalCase, RunRecord, UserMemory
from muad_common.leader_election import LeaderLease
from muad_contracts.platform_settings import PlatformSettingsSnapshot

from tests.agent_runtime.learning_wiring_support import Settings, cleanup, seed_runs


async def test_e01_scheduler_failure_degrades_to_no_learning(
    database_guard: None, monkeypatch, caplog
) -> None:
    tenant, user = f"degrade-{uuid.uuid4()}", uuid.uuid4()
    await seed_runs(tenant, user, 3)
    recorded: list[tuple[str, dict[str, str]]] = []

    def _record(name: str, amount: float = 1.0, labels=None) -> None:
        recorded.append((name, dict(labels or {})))

    monkeypatch.setattr(scheduler_module, "record_counter", _record)

    class _BrokenExtractor:
        async def extract(self, *args, **kwargs):
            raise RuntimeError("extractor down")

    supervisor = LearningSupervisor(
        get_session_factory(),
        settings_client=Settings(tenant),
        extractor=_BrokenExtractor(),
    )
    try:
        with caplog.at_level("WARNING"):
            report = await supervisor.run_once()
        assert report.enabled >= 1 and report.extracted == 0 and report.candidates == 0
        assert any(name == "learning_pipeline_failures_total" for name, _ in recorded)
        assert any("learning_scheduler_tenant_failed" in record.message for record in caplog.records)

        async with get_session_factory()() as session:
            cases = await session.scalar(
                sa.select(sa.func.count()).select_from(EvalCase).where(EvalCase.tenant_id == tenant)
            )
            experiences = await session.scalar(
                sa.select(sa.func.count()).select_from(UserMemory).where(UserMemory.tenant_id == tenant)
            )
            statuses = (
                await session.scalars(
                    sa.select(RunRecord.status).where(RunRecord.tenant_id == tenant)
                )
            ).all()
        assert int(cases or 0) == 0 and int(experiences or 0) == 0
        assert statuses == ["COMPLETED", "COMPLETED", "COMPLETED"]
    finally:
        await cleanup(tenant)


async def test_learning_tenants_exclude_deleted_and_include_terminal_runs(database_guard: None) -> None:
    factory = get_session_factory()
    supervisor = LearningSupervisor(factory)
    assert await supervisor._tenants() == []
    deleted = await seed_runs("only-deleted", uuid.uuid4(), 2)
    async with factory.begin() as db:
        await db.execute(sa.update(RunRecord).where(RunRecord.id.in_(deleted)).values(is_deleted=True))
    assert await supervisor._tenants() == []
    for tenant in ("terminal-b", "terminal-a"):
        await seed_runs(tenant, uuid.uuid4(), 2)
    assert await supervisor._tenants() == ["terminal-a", "terminal-b"]


async def test_learning_loop_resumes_after_enumeration_and_settings_failures(
    database_guard: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    for tenant in ("first", "last"):
        await seed_runs(tenant, uuid.uuid4(), 2)
    visited: list[str] = []
    settings = Settings("last")
    supervisor = LearningSupervisor(get_session_factory(), settings_client=settings, interval_sec=0.01)
    enumerate_tenants, read = supervisor._tenants, settings.fetch_snapshot
    recorded = asyncio.Event()
    rounds = 0

    async def tenants() -> list[str]:
        nonlocal rounds
        rounds += 1
        if rounds == 1:
            raise ConnectionError("enumeration interrupted")
        return await enumerate_tenants()

    async def fetch(*, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
        visited.append(tenant_id)
        if rounds == 2:
            raise ConnectionError("settings unavailable")
        if rounds == 4:
            recorded.set()
            await asyncio.Event().wait()
        return await read(tenant_id=tenant_id, trace_id=trace_id)

    monkeypatch.setattr(supervisor, "_tenants", tenants)
    monkeypatch.setattr(settings, "fetch_snapshot", fetch)
    supervisor.start()
    try:
        await asyncio.wait_for(recorded.wait(), timeout=10)
    finally:
        await supervisor.close()
    assert visited == ["first", "first", "last", "first"]
    assert sum("learning_scheduler_failed" in r.message for r in caplog.records) == 2
    async with get_session_factory()() as db:
        cases = await db.scalars(sa.select(EvalCase.tenant_id))
        assert cases.all() == ["last", "last"]


async def test_learning_skip_lost_lease_and_resume_after_reacquiring(
    database_guard: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cycles: list[bool] = []
    entered: list[int] = []
    supervisor = LearningSupervisor(get_session_factory())
    original = supervisor._tenants

    async def record_tenants() -> list[str]:
        entered.append(len(cycles))
        return await original()

    async def ensure(_lease: LeaderLease) -> bool:
        return len(cycles) != 1

    async def next_tick(_lease: LeaderLease, interval_sec: float) -> bool:
        cycles.append(interval_sec > 0)
        if len(cycles) == 3:
            raise asyncio.CancelledError
        return True

    monkeypatch.setattr(supervisor, "_tenants", record_tenants)
    monkeypatch.setattr(LeaderLease, "ensure", ensure)
    monkeypatch.setattr(LeaderLease, "sleep", next_tick)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(supervisor.run_forever(), timeout=5)
    assert entered == [0, 2] and all(cycles)



async def test_learning_one_failure_does_not_repeat_successful_tenant(
    database_guard: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    class Enabled:
        async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
            return await Settings(tenant_id).fetch_snapshot(tenant_id=tenant_id, trace_id=trace_id)

    for tenant in ("first", "last"):
        await seed_runs(tenant, uuid.uuid4(), 2)
    supervisor = LearningSupervisor(get_session_factory(), settings_client=Enabled())
    aggregate = supervisor._aggregate_families

    async def fail_first(tenant_id: str, moment: datetime) -> None:
        if tenant_id == "first":
            raise ConnectionError("tenant aggregation failed")
        await aggregate(tenant_id, moment)

    with monkeypatch.context() as scoped:
        scoped.setattr(supervisor, "_aggregate_families", fail_first)
        assert (await supervisor.run_once()).extracted == 2
    assert sum("learning_scheduler_tenant_failed" in r.message for r in caplog.records) == 1
    async with get_session_factory()() as db:
        assert (await db.scalars(sa.select(EvalCase.tenant_id))).all() == ["last", "last"]
    assert (await supervisor.run_once()).extracted == 2
    assert (await supervisor.run_once()).extracted == 0
    async with get_session_factory()() as db:
        assert sorted(await db.scalars(sa.select(EvalCase.tenant_id))) == ["first", "first", "last", "last"]
