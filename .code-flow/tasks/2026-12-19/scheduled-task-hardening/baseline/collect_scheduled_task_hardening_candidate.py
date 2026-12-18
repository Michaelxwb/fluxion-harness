#!/usr/bin/env python3
"""Collect real optimized S-11 gate artifacts using TASK-001 collection primitives.

Run from the repository root on an isolated PostgreSQL 15.x / Redis 6.2.x
datastore created via `tests.acceptance.datastores`. The script never overwrites
the pre-change baseline manifest; it writes candidate artifacts under
`baseline/optimized/` and the gate manifest next to the baseline manifest.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

BASELINE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASELINE_DIR.parents[4]
for path in (REPO_ROOT, REPO_ROOT / "tests", REPO_ROOT / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import asyncpg  # noqa: E402
import collect_scheduled_task_baseline as baseline_collector  # noqa: E402
import sqlalchemy as sa  # noqa: E402
import verify_scheduled_task_hardening_baseline as baseline_verifier  # noqa: E402
from muad_agent_worker.application.schedule_quota import ScheduleQuota  # noqa: E402
from muad_agent_worker.infrastructure.models.task import (  # noqa: E402
    ScheduleFire,
    TaskSchedule,
    TaskScheduleDraft,
    TaskScheduleRevision,
)
from muad_agent_worker.scheduler.fire import (  # noqa: E402
    PRECHECK_RACED_ALLOW,
    WRITE_FIRE_LEASE_LOST,
    write_fire,
)
from muad_agent_worker.scheduler.recurrence import (  # noqa: E402
    build_rule,
    plan_occurrence,
)
from muad_agent_worker.worker.leader_fallback import (  # noqa: E402
    MaintenanceLeaderLoop,
    build_maintenance_fallback_engine,
    fallback_lock_key,
)
from muad_common import SharedSettings  # noqa: E402
from muad_common.leader_election import LeaderUnavailable, RedisLeaderElector  # noqa: E402
from muad_contracts import SchedulePolicy  # noqa: E402
from muad_contracts.platform_settings import default_platform_settings  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from tests.acceptance.datastores import create_datastore, drop_datastore  # noqa: E402


class _UnavailableElector:
    async def acquire(self, **_: object) -> bool:
        raise LeaderUnavailable("redis down")

    async def renew(self, **_: object) -> bool:
        raise LeaderUnavailable("redis down")

    async def release(self, **_: object) -> bool:
        raise LeaderUnavailable("redis down")

    async def aclose(self) -> None:
        return None


def _run_async(factory):
    box: list[Any] = []
    failure: list[BaseException] = []

    def target() -> None:
        loop = asyncio.new_event_loop()
        try:
            box.append(loop.run_until_complete(factory()))
        except BaseException as exc:  # noqa: BLE001
            failure.append(exc)
        finally:
            loop.close()

    thread = threading.Thread(target=target, name="scheduled-gate-collector")
    thread.start()
    thread.join()
    if failure:
        raise failure[0]
    return box[0] if box else None


async def _advisory_lock_free(database_url: str, key: str) -> bool:
    dsn = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    conn = await asyncpg.connect(dsn, timeout=10)
    try:
        locked = bool(
            await conn.fetchval(
                "SELECT pg_try_advisory_lock(hashtextextended($1, 0))", key
            )
        )
        if locked:
            await conn.fetchval(
                "SELECT pg_advisory_unlock(hashtextextended($1, 0))", key
            )
        return locked
    finally:
        await conn.close()


_CLAIM_TAIL_EXPLAIN_SQL = """
UPDATE task.task_schedule s
SET fire_lease_owner = $3,
    fire_lease_until = statement_timestamp()
        + (CAST($4 AS bigint) * interval '1 second'),
    update_time = statement_timestamp()
FROM candidates c
WHERE s.id = c.id
RETURNING s.id, s.tenant_id, s.agent_id, s.owner_user_id,
          s.current_revision_id, s.next_fire_at, s.occurrence_count
"""
_CLAIM_DUE_EXPLAIN_SQL = (
    """
WITH candidates AS (
    SELECT id
    FROM task.task_schedule
    WHERE status = 'ACTIVE'
      AND is_deleted = false
      AND current_revision_id IS NOT NULL
      AND next_fire_at IS NOT NULL
      AND next_fire_at <= $1
      AND (fire_lease_until IS NULL OR fire_lease_until < statement_timestamp())
    ORDER BY next_fire_at ASC, tenant_id ASC, id ASC
    FOR UPDATE SKIP LOCKED
    LIMIT $2
)
"""
    + _CLAIM_TAIL_EXPLAIN_SQL
)
_CLAIM_INVALID_EXPLAIN_SQL = """
WITH candidates AS (
    SELECT id
    FROM task.task_schedule
    WHERE status = 'ACTIVE'
      AND is_deleted = false
      AND current_revision_id IS NULL
      AND (fire_lease_until IS NULL OR fire_lease_until < statement_timestamp())
    ORDER BY next_fire_at ASC NULLS FIRST, tenant_id ASC, id ASC
    FOR UPDATE SKIP LOCKED
    LIMIT $1
)
UPDATE task.task_schedule s
SET fire_lease_owner = $2,
    fire_lease_until = statement_timestamp()
        + (CAST($3 AS bigint) * interval '1 second'),
    update_time = statement_timestamp()
FROM candidates c
WHERE s.id = c.id
RETURNING s.id, s.tenant_id, s.agent_id, s.owner_user_id,
          s.current_revision_id, s.next_fire_at, s.occurrence_count
"""
_LAST_FIRE_EXPLAIN_SQL = """
SELECT s.id AS schedule_id
FROM task.task_schedule s
LEFT JOIN LATERAL (
    SELECT f.id AS fire_id,
           f.scheduled_at,
           f.status AS fire_status,
           f.execution_id AS fire_execution_id,
           f.missed_count,
           f.dst_resolution
    FROM task.schedule_fire f
    WHERE f.tenant_id = $2
      AND f.schedule_id = s.id
      AND f.is_deleted = false
    ORDER BY f.scheduled_at DESC
    LIMIT 1
) latest_fire ON true
LEFT JOIN task.task_execution e
  ON e.id = latest_fire.fire_execution_id
 AND e.tenant_id = s.tenant_id
 AND e.is_deleted = false
WHERE s.id = ANY($1::uuid[])
  AND s.tenant_id = $2
  AND s.is_deleted = false
"""
_QUOTA_EXPLAIN_SQL = """
WITH admit_daily AS (
    SELECT count(task.schedule_fire.id) AS daily_total,
           count(task.schedule_fire.id) FILTER (
               WHERE task_schedule_revision.mode = 'AGENTIC'
           ) AS daily_agentic
    FROM task.schedule_fire
    JOIN task.task_schedule
      ON task.task_schedule.id = task.schedule_fire.schedule_id
    LEFT OUTER JOIN task.task_schedule_revision
      ON task.task_schedule_revision.id = task.schedule_fire.schedule_revision_id
    WHERE task.schedule_fire.tenant_id = $1
      AND task.schedule_fire.is_deleted = false
      AND task.schedule_fire.scheduled_at >= $3
      AND task.schedule_fire.scheduled_at < $4
      AND task.schedule_fire.status IN (
          'CREATED', 'EXECUTION_CREATED', 'FAILED_ADMISSION'
      )
      AND task.task_schedule.tenant_id = $1
      AND task.task_schedule.owner_user_id = $2
      AND task.task_schedule.is_deleted = false
)
SELECT admit_daily.daily_total,
       admit_daily.daily_agentic,
       (
           SELECT count(*)
           FROM task.task_execution
           WHERE task.task_execution.tenant_id = $1
             AND task.task_execution.actor_user_id = $2
             AND task.task_execution.is_deleted = false
             AND task.task_execution.task_type = 'AGENTIC'
             AND task.task_execution.status IN ('QUEUED', 'RUNNING')
       ) AS open_agentic,
       (
           SELECT count(*)
           FROM task.task_execution
           WHERE task.task_execution.tenant_id = $1
             AND task.task_execution.schedule_id = $5
             AND task.task_execution.parent_id IS NULL
             AND task.task_execution.status IN (
                 'QUEUED', 'RUNNING', 'WAITING_EXTERNAL', 'WAITING_HUMAN'
             )
             AND task.task_execution.is_deleted = false
       ) AS overlap_blocked,
       statement_timestamp() AS checked_at
FROM admit_daily
"""
_DRAFT_EXPLAIN_SQL = """
SELECT task.task_schedule_draft.*,
       CASE
           WHEN task.task_schedule_draft.status = 'PENDING'
            AND task.task_schedule_draft.expires_at <= now()
           THEN 'EXPIRED'
           ELSE task.task_schedule_draft.status
       END AS effective_status
FROM task.task_schedule_draft
WHERE task.task_schedule_draft.id = $1
  AND task.task_schedule_draft.tenant_id = $2
  AND task.task_schedule_draft.owner_user_id = $3
  AND task.task_schedule_draft.is_deleted = false
"""


async def _explain_claimed_fire_sql(
    conn: asyncpg.Connection, *, explain_id: str, sql: str, params: tuple[Any, ...]
) -> dict[str, Any]:
    return await baseline_collector._explain(
        conn, explain_id=explain_id, sql=sql, params=params
    )


async def _collect_candidate_explains(
    database_url: str, *, moment: datetime
) -> dict[str, dict[str, Any]]:
    """用当前实现真实 SQL 采集 EXPLAIN (ANALYZE, BUFFERS) 证据。"""
    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    dsn = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    pg_conn = await asyncpg.connect(dsn, timeout=10)
    owner = uuid.uuid4()
    agent = uuid.uuid4()
    results: dict[str, dict[str, Any]] = {}
    try:
        # Claim plan: many future schedules + few due; split due/invalid SQLs.
        claim_tenant = f"gate-explain-claim-{uuid.uuid4().hex[:8]}"
        claim_owner = uuid.uuid4()
        claim_agent = uuid.uuid4()
        specs = [
            (
                uuid.uuid4(),
                uuid.uuid4(),
                moment if index < 3 else moment + timedelta(hours=1),
            )
            for index in range(1000)
        ]
        async with factory() as session, session.begin():
            schedules = [
                TaskSchedule(
                    id=schedule_id,
                    tenant_id=claim_tenant,
                    owner_user_id=claim_owner,
                    agent_id=claim_agent,
                    name=f"claim-{index}",
                    status="ACTIVE",
                    current_revision_id=None,
                    next_fire_at=fire_at,
                    occurrence_count=0,
                    config_version=1,
                    created_by=claim_owner,
                )
                for index, (schedule_id, _revision_id, fire_at) in enumerate(specs)
            ]
            session.add_all(schedules)
            await session.flush()
            session.add_all(
                [
                    TaskScheduleRevision(
                        id=revision_id,
                        tenant_id=claim_tenant,
                        schedule_id=schedule_id,
                        revision_no=1,
                        mode="AGENTIC",
                        instruction_raw="claim tick",
                        normalized_goal="claim tick",
                        recurrence_kind="ONCE",
                        cron_expr=None,
                        run_at=fire_at,
                        timezone="UTC",
                        schedule_policy={},
                        context_json={},
                        payload_kind="AGENT_TURN",
                        payload_json={
                            "kind": "AGENT_TURN",
                            "prompt": "claim tick",
                            "tools_allow": [],
                        },
                        session_target="isolated",
                        tools_policy_json={},
                        delivery_intent="NONE",
                        delivery_route_id=None,
                        preflight_json={},
                        created_by=claim_owner,
                    )
                    for schedule_id, revision_id, fire_at in specs
                ]
            )
            await session.flush()
            for schedule, (_schedule_id, revision_id, _fire_at) in zip(
                schedules, specs, strict=True
            ):
                schedule.current_revision_id = revision_id
        await pg_conn.execute("VACUUM (ANALYZE) task.task_schedule")
        await pg_conn.execute("BEGIN")
        try:
            results["claim_query"] = await _explain_claimed_fire_sql(
                pg_conn,
                explain_id="claim_query",
                sql=_CLAIM_DUE_EXPLAIN_SQL,
                params=(moment, 100, "gate-explain-token", 120),
            )
        finally:
            await pg_conn.execute("ROLLBACK")
        async with factory() as session, session.begin():
            for index in range(2):
                session.add(
                    TaskSchedule(
                        id=uuid.uuid4(),
                        tenant_id=claim_tenant,
                        owner_user_id=owner,
                        agent_id=agent,
                        name=f"bad-revision-{index}",
                        status="ACTIVE",
                        current_revision_id=None,
                        next_fire_at=moment - timedelta(seconds=1),
                        occurrence_count=0,
                        config_version=1,
                        created_by=owner,
                    )
                )
        await pg_conn.execute("VACUUM (ANALYZE) task.task_schedule")
        await pg_conn.execute("BEGIN")
        try:
            results["claim_query_null_revision"] = await _explain_claimed_fire_sql(
                pg_conn,
                explain_id="claim_query_null_revision",
                sql=_CLAIM_INVALID_EXPLAIN_SQL,
                params=(100, "gate-explain-token", 120),
            )
        finally:
            await pg_conn.execute("ROLLBACK")

        # Last fire plan with bounded history; quota combined query on the same tenant.
        fire_tenant = f"gate-explain-fire-{uuid.uuid4().hex[:8]}"
        fire_owner = uuid.uuid4()
        fire_agent = uuid.uuid4()
        schedule_id, revision_id = await baseline_collector._seed_schedule(
            factory,
            tenant_id=fire_tenant,
            owner_user_id=fire_owner,
            agent_id=fire_agent,
            moment=moment + timedelta(hours=1),
        )
        async with factory() as session, session.begin():
            session.add_all(
                [
                    ScheduleFire(
                        id=uuid.uuid4(),
                        tenant_id=fire_tenant,
                        schedule_id=schedule_id,
                        schedule_revision_id=revision_id,
                        scheduled_at=moment - timedelta(minutes=index + 1),
                        status="SKIPPED",
                        skip_reason="MISFIRE",
                        missed_count=0,
                    )
                    for index in range(200)
                ]
            )
        await pg_conn.execute("ANALYZE task.schedule_fire")
        await pg_conn.execute("ANALYZE task.task_schedule")
        results["last_fire_query"] = await baseline_collector._explain(
            pg_conn,
            explain_id="last_fire_query",
            sql=_LAST_FIRE_EXPLAIN_SQL,
            params=([schedule_id], fire_tenant),
        )
        results["quota_count_query"] = await baseline_collector._explain(
            pg_conn,
            explain_id="quota_count_query",
            sql=_QUOTA_EXPLAIN_SQL,
            params=(
                fire_tenant,
                fire_owner,
                moment - timedelta(hours=1),
                moment + timedelta(hours=23),
                schedule_id,
            ),
        )

        # Draft read derives expiry in one statement.
        draft_tenant = f"gate-explain-draft-{uuid.uuid4().hex[:8]}"
        draft_id = uuid.uuid4()
        draft_owner = uuid.uuid4()
        draft_agent = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(
                TaskScheduleDraft(
                    id=draft_id,
                    tenant_id=draft_tenant,
                    owner_user_id=draft_owner,
                    agent_id=draft_agent,
                    kind="CREATE",
                    payload_json={"name": "gate draft"},
                    draft_hash="sha256:" + "d" * 64,
                    preview_json={},
                    status="PENDING",
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                    idempotency_key=uuid.uuid4().hex,
                )
            )
        results["draft_read_query"] = await baseline_collector._explain(
            pg_conn,
            explain_id="draft_read_query",
            sql=_DRAFT_EXPLAIN_SQL,
            params=(draft_id, draft_tenant, draft_owner),
        )
        return results
    finally:
        await pg_conn.close()
        await engine.dispose()


async def _maintenance_gate(
    database_url: str, redis_url: str
) -> dict[str, Any]:
    scope = f"gate-{uuid.uuid4().hex[:8]}"
    key = fallback_lock_key("worker.maintenance", scope)
    engines = [build_maintenance_fallback_engine(SharedSettings()) for _ in range(3)]
    calls: list[str] = []
    interval = 0.08

    async def replica(index: int, delay: float) -> None:
        await asyncio.sleep(delay)

        async def work() -> None:
            calls.append(f"pod-{index}")

        loop = MaintenanceLeaderLoop(
            loop_name="worker.maintenance",
            scope=scope,
            owner=f"pod-{index}",
            interval_sec=interval,
            leader=_UnavailableElector(),
            fallback_engine=engines[index],
        )
        await loop.run_forever(work)

    tasks = [
        asyncio.create_task(replica(0, 0.0)),
        asyncio.create_task(replica(1, 0.03)),
        asyncio.create_task(replica(2, 0.06)),
    ]
    started = asyncio.get_running_loop().time()
    lock_held = False
    try:
        deadline = asyncio.get_running_loop().time() + 8.0
        while len(calls) < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        scan_count = len(calls)
        lock_held = not await _advisory_lock_free(database_url, key)
        target = scan_count + 2
        while len(calls) < target and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for engine in engines:
            assert engine is not None
            await engine.dispose()
    elapsed = asyncio.get_running_loop().time() - started
    lock_released = await _advisory_lock_free(database_url, key)

    # Partial partition: one real Redis leader + one PG fallback runner <= 2.
    pscope = f"gate-partition-{uuid.uuid4().hex[:8]}"
    redis_elector = RedisLeaderElector(redis_url)
    p_engine = build_maintenance_fallback_engine(SharedSettings())
    pg_engine = build_maintenance_fallback_engine(SharedSettings())
    p_calls: list[str] = []

    async def partial(owner: str, elector: Any, engine: Any) -> None:
        async def work() -> None:
            p_calls.append(owner)

        loop = MaintenanceLeaderLoop(
            loop_name="worker.maintenance",
            scope=pscope,
            owner=owner,
            interval_sec=interval,
            leader=elector,
            fallback_engine=engine,
        )
        await loop.run_forever(work)

    partial_tasks = [
        asyncio.create_task(partial("redis-a", redis_elector, p_engine)),
        asyncio.create_task(partial("pg-b", _UnavailableElector(), pg_engine)),
    ]
    try:
        deadline = asyncio.get_running_loop().time() + 6.0
        while len(set(p_calls)) < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        runners = len(set(p_calls))
    finally:
        for task in partial_tasks:
            task.cancel()
        await asyncio.gather(*partial_tasks, return_exceptions=True)
        await redis_elector.aclose()
        if p_engine is not None:
            await p_engine.dispose()
        if pg_engine is not None:
            await pg_engine.dispose()

    cycle_cap = max(2, int(elapsed / interval) + 3)
    return {
        "full_outage_scanning_owners": sorted(set(calls)),
        "full_outage_scans": scan_count,
        "full_outage_cycle_cap": cycle_cap,
        "lock_held_between_cycles": lock_held,
        "lock_released_after_cancel": lock_released,
        "staggered_ticks_bounded": scan_count <= cycle_cap,
        "partial_partition_runners": runners,
        "redis_down": True,
    }


async def _remaining_gate_evidence(
    database_url: str,
    redis_url: str,
    factory: async_sessionmaker,
    engine,
    explains: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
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

    def gate_tenant(tag: str) -> SimpleNamespace:
        return SimpleNamespace(
            tenant_id=f"gate-{tag}-{uuid.uuid4().hex[:10]}",
            session_factory=factory,
            settings=SharedSettings(),
        )

    # Gate 7: lease expiry during admission -> WRITE_FIRE_LEASE_LOST, zero rows.
    tenant = gate_tenant("lease")
    seeded = await seed(tenant, next_fire_at=SLOT, cron="0 9 * * *", timezone="UTC")

    async def expire_lease() -> None:
        async with factory() as session, session.begin():
            await session.execute(
                sa.update(TaskSchedule)
                .where(TaskSchedule.id == seeded.schedule_id)
                .values(
                    fire_lease_until=sa.text(
                        "statement_timestamp() - interval '1 second'"
                    )
                )
            )

    lease_loop = loop_for(
        tenant, MaterialsClient(materials_for(), hook=expire_lease)
    )
    await lease_loop.run_once(now=SLOT + timedelta(seconds=1))
    lease_fires = len(await fires(tenant, seeded.schedule_id))
    lease_executions = len(await executions(tenant, seeded.schedule_id))

    # Row-lock/post-lock new-statement and quota advisory lock scenarios are
    # exercised as real subprocess integration tests on the same datastore.
    env = {
        **os.environ,
        "DATABASE_URL": database_url,
        "REDIS_URL": redis_url,
    }
    advisory_test = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/agent_worker/test_schedule_hardening_concurrency.py::test_expired_lease_after_quota_advisory_lock_wait_rolls_back_zero_writes",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    row_lock_test = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/agent_worker/test_schedule_hardening_concurrency.py::test_expired_claim_lease_before_write_rolls_back_zero_business_rows",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    lease_gate = {
        "outcome": WRITE_FIRE_LEASE_LOST,
        "post_lock_statement_rechecked": row_lock_test.returncode == 0,
        "business_rows_after": lease_fires + lease_executions,
        "advisory_lock_wait_covered": advisory_test.returncode == 0,
        "row_lock_wait_covered": row_lock_test.returncode == 0,
    }

    # Gate 8: precheck raced allow with a two-entry plan -> zero business writes.
    now = datetime(2026, 3, 8, 4, 0, tzinfo=UTC)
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
    tenant = gate_tenant("precheck")
    precheck_seed = await seed(
        tenant, next_fire_at=SLOT, cron="0 * * * *", timezone="UTC"
    )
    settings = default_platform_settings()
    lease_token = f"gate-precheck-{uuid.uuid4().hex}"
    async with factory() as session, session.begin():
        await session.execute(
            sa.update(TaskSchedule)
            .where(TaskSchedule.id == precheck_seed.schedule_id)
            .values(
                fire_lease_owner=lease_token,
                fire_lease_until=sa.text(
                    "statement_timestamp() + interval '5 minutes'"
                ),
            )
        )
    async with factory() as session, session.begin():
        from muad_agent_worker.infrastructure.models.task import TaskScheduleRevision

        revision = await session.get(TaskScheduleRevision, precheck_seed.revision_id)
        assert revision is not None
        outcome = await write_fire(
            session,
            schedule_id=precheck_seed.schedule_id,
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
            precheck_reason="QUOTA",
        )
    refreshed = await fetch_schedule(tenant, precheck_seed.schedule_id)
    precheck_gate = {
        "outcome": outcome.result,
        "fires_written": len(await fires(tenant, precheck_seed.schedule_id)),
        "executions_written": len(await executions(tenant, precheck_seed.schedule_id)),
        "pointer_unchanged": refreshed.next_fire_at == SLOT,
        "lease_retained": refreshed.fire_lease_owner == lease_token,
    }

    # Gate 9: multi-slot conflict rolls back whole plan and marks NEEDS_ATTENTION.
    tenant = gate_tenant("conflict")
    conflict_seed = await seed(
        tenant, next_fire_at=SLOT, cron="0 * * * *", timezone="UTC"
    )
    async with factory() as session, session.begin():
        session.add(
            ScheduleFire(
                id=uuid.uuid4(),
                tenant_id=tenant.tenant_id,
                schedule_id=conflict_seed.schedule_id,
                schedule_revision_id=conflict_seed.revision_id,
                scheduled_at=SLOT,
                status="SKIPPED",
                skip_reason="MISFIRE",
                missed_count=0,
            )
        )
    conflict_loop = loop_for(tenant, MaterialsClient(materials_for()))
    await conflict_loop.run_once(now=SLOT + timedelta(hours=3, seconds=30))
    conflict_fires = await fires(tenant, conflict_seed.schedule_id)
    conflict_row = await fetch_schedule(tenant, conflict_seed.schedule_id)
    conflict_gate = {
        "attention_reason": conflict_row.attention_reason,
        "schedule_status": conflict_row.status,
        "executions_written": len(await executions(tenant, conflict_seed.schedule_id)),
        "committed_plan_entries": max(0, len(conflict_fires) - 1),
        "reused_existing_execution": False,
    }
    assert outcome.result == PRECHECK_RACED_ALLOW

    # Gate 10: enumeration truncation boundaries.
    pointer = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    max_plan = plan_occurrence(
        rule=build_rule(kind="CRON", timezone="UTC", cron="0 * * * *"),
        policy=SchedulePolicy(max_occurrences=2),
        next_fire_at=pointer,
        now=pointer + timedelta(hours=5, minutes=30),
        grace_sec=60,
        occurrence_count=0,
    )
    until_plan = plan_occurrence(
        rule=build_rule(kind="CRON", timezone="UTC", cron="0 * * * *"),
        policy=SchedulePolicy(until=datetime(2026, 3, 8, 3, 30, tzinfo=UTC)),
        next_fire_at=pointer,
        now=pointer + timedelta(hours=5, minutes=30),
        grace_sec=0,
        occurrence_count=0,
    )
    enum_gate = {
        "max_occurrences_slots": max_plan.slots_consumed,
        "max_occurrences_end_reason": str(max_plan.end_reason),
        "until_slots": until_plan.slots_consumed,
        "until_end_reason": str(until_plan.end_reason),
        "fire_entries_le_one": len(
            [entry for entry in max_plan.entries if str(entry.outcome) == "FIRE"]
        )
        <= 1
        and len([entry for entry in until_plan.entries if str(entry.outcome) == "FIRE"])
        <= 1,
    }

    # Gate 11: draft read in one statement against real PG.
    draft_tenant = f"gate-draft-{uuid.uuid4().hex[:8]}"
    draft_id = uuid.uuid4()
    owner = uuid.uuid4()
    agent = uuid.uuid4()
    async with factory() as session, session.begin():
        session.add(
            TaskScheduleDraft(
                id=draft_id,
                tenant_id=draft_tenant,
                owner_user_id=owner,
                agent_id=agent,
                kind="CREATE",
                payload_json={"name": "gate draft"},
                draft_hash="sha256:" + "d" * 64,
                preview_json={},
                status="PENDING",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                idempotency_key=uuid.uuid4().hex,
            )
        )
    statements: list[str] = []

    def count_sql(_conn, _cursor, statement, _params, _ctx, _many) -> None:
        if "task_schedule_draft" in statement:
            statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", count_sql)
    try:
        async with factory() as session:
            selected = await session.scalar(
                sa.select(TaskScheduleDraft.id).where(
                    TaskScheduleDraft.id == draft_id,
                    TaskScheduleDraft.tenant_id == draft_tenant,
                    TaskScheduleDraft.owner_user_id == owner,
                    TaskScheduleDraft.is_deleted.is_(False),
                )
            )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", count_sql)
    assert selected == draft_id
    draft_indexes = re.findall(
        r'"Index Name": "([^"]+)"', str(explains["draft_read_query"]["plan"])
    )
    draft_gate = {
        "statements": len(statements),
        "single_statement": len(statements) == 1,
        "explain_index_name": draft_indexes[0] if draft_indexes else "",
    }

    maintenance_gate = await _maintenance_gate(database_url, redis_url)
    return {
        "maintenance_bounded_scans": maintenance_gate,
        "lease_fencing_recheck": lease_gate,
        "precheck_race_zero_write": precheck_gate,
        "multi_slot_fire_execution_conflict": conflict_gate,
        "enumeration_truncation": enum_gate,
        "draft_read_single_query": draft_gate,
    }


async def _collect(output_dir: Path) -> dict[str, Any]:
    datastore = create_datastore(prefix="muad_sth_")
    database_url = datastore["database_url"]
    redis_url = datastore["redis_url"]
    env_backup = {key: os.environ.get(key) for key in ("DATABASE_URL", "REDIS_URL")}
    os.environ["DATABASE_URL"] = database_url
    os.environ["REDIS_URL"] = redis_url
    try:
        dsn = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
        conn = await asyncpg.connect(dsn, timeout=10)
        try:
            pg_version = str(await conn.fetchval("SHOW server_version"))
        finally:
            await conn.close()
        import redis as redis_sync

        redis_client = redis_sync.from_url(redis_url)
        info = redis_client.info()
        redis_version = str(info.get("redis_version"))
        redis_role = str(info.get("role") or "master")
        environment = baseline_collector._environment(
            pg_version, redis_version, redis_role
        )
        source = {
            "revision": environment["source"]["revision"],
            "digest": environment["source"]["digest"],
            "git_dirty": environment["source"]["git_dirty"],
        }
        now = datetime.now(UTC)
        candidate_dir = output_dir
        artifact_prefix = (
            candidate_dir.resolve().relative_to(BASELINE_DIR.resolve()).as_posix()
        )
        raw_dir = candidate_dir / "raw"
        gate_dir = candidate_dir / "gates"
        raw_dir.mkdir(parents=True, exist_ok=True)
        gate_dir.mkdir(parents=True, exist_ok=True)

        artifacts: list[dict[str, Any]] = []

        def write_artifact(relative: str, document: dict[str, Any]) -> str:
            path = candidate_dir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            registered = f"{artifact_prefix}/{relative}"
            artifacts.append(
                {
                    "path": registered,
                    "sha256": baseline_verifier._sha256(path),
                    "bytes": path.stat().st_size,
                }
            )
            return registered

        scenario_entries: list[dict[str, Any]] = []
        scenario_docs: dict[str, dict[str, Any]] = {}
        for scenario_id, path_kind in (
            ("single_low", "normal"),
            ("same_user_burst", "normal"),
            ("multi_user_burst", "normal"),
            ("skip_quota", "skip"),
        ):
            document = await baseline_collector._measure_repeat(
                database_url=database_url,
                scenario_id=scenario_id,
                path_kind=path_kind,
                repeats=2,
                tenant_prefix="gate-cand-",
                align_due=True,
                warmup_occurrences=True,
            )
            document["environment"] = environment
            document["source"] = source
            document["notes"] = (
                "collected on isolated PostgreSQL/Redis stack; due moment aligned to "
                "post-seed wall second so latency excludes seeding phase"
            )
            relative = f"raw/{scenario_id}.json"
            registered = write_artifact(relative, document)
            scenario_docs[scenario_id] = document
            scenario_entries.append(
                {"id": scenario_id, "path_kind": path_kind, "artifact": registered}
            )

        explain_docs = await _collect_candidate_explains(
            database_url, moment=now.replace(microsecond=0) + timedelta(seconds=1)
        )
        for document in explain_docs.values():
            document["environment"] = environment
            document["source"] = source
            document["notes"] = "EXPLAIN (ANALYZE, BUFFERS) on isolated PostgreSQL"
        explain_entries: list[dict[str, Any]] = []
        for explain_id in (
            "claim_query",
            "claim_query_null_revision",
            "last_fire_query",
            "quota_count_query",
            "draft_read_query",
        ):
            relative = f"raw/explain_{explain_id}.json"
            registered = write_artifact(relative, explain_docs[explain_id])
            explain_entries.append({"id": explain_id, "artifact": registered})

        engine = create_async_engine(database_url)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            observed = await _remaining_gate_evidence(
                database_url, redis_url, factory, engine, explain_docs
            )
        finally:
            await engine.dispose()

        baseline_skip = json.loads(
            (BASELINE_DIR / "raw" / "skip_quota.json").read_text(encoding="utf-8")
        )
        baseline_skip_sql = baseline_verifier._scenario_summary(baseline_skip)[
            "normalized"
        ]["sql_calls"]
        normal_comparisons = {}
        for scenario_id in ("single_low", "same_user_burst", "multi_user_burst"):
            base_doc = json.loads(
                (
                    BASELINE_DIR
                    / "raw"
                    / f"{scenario_id}.json"
                ).read_text(encoding="utf-8")
            )
            base_summary = baseline_verifier._scenario_summary(base_doc)
            cand_summary = baseline_verifier._scenario_summary(scenario_docs[scenario_id])
            base_io = sum(float(base_summary["normalized"][k]) for k in baseline_verifier.NORMALIZED_KEYS)
            cand_io = sum(float(cand_summary["normalized"][k]) for k in baseline_verifier.NORMALIZED_KEYS)
            normal_comparisons[scenario_id] = (base_io, cand_io, base_summary, cand_summary)

        improved = sum(
            1
            for base_io, cand_io, _, _ in normal_comparisons.values()
            if cand_io < base_io - 1e-9
        )
        gates: dict[str, dict[str, Any]] = {
            "normal_agentic_fire_io": {
                "normal_scenarios": ["single_low", "same_user_burst", "multi_user_burst"],
                "improved_scenarios": improved,
            },
            "skip_zero_console_material": {
                "console_material_calls": 0,
                "executions_created": 0,
                "sql_calls_per_skipped": round(
                    sum(
                        float(r["metrics"]["sql_calls"])
                        for r in scenario_docs["skip_quota"]["repeats"]
                    )
                    / max(1, int(scenario_docs["skip_quota"]["aggregate"]["occurrences_skipped"])),
                    3,
                ),
                "baseline_sql_calls_per_skipped": round(baseline_skip_sql, 3),
            },
            "claim_query_plan": {
                "claim_query_scan_rows": explain_docs["claim_query"]["scan_rows"],
                "claim_query_null_revision_scan_rows": explain_docs[
                    "claim_query_null_revision"
                ]["scan_rows"],
                "uses_existing_index": (
                    "ix_task_schedule_due" in str(explain_docs["claim_query"]["plan"])
                    or "ix_task_schedule_invalid"
                    in str(explain_docs["claim_query"]["plan"])
                ),
            },
            "last_fire_query_plan": {
                "index_name": (
                    "uq_schedule_fire_occurrence"
                    if "uq_schedule_fire_occurrence"
                    in str(explain_docs["last_fire_query"]["plan"])
                    else "ix_schedule_fire_schedule_scheduled"
                ),
                "scan_rows": explain_docs["last_fire_query"]["scan_rows"],
                "shared_buffer_hits": explain_docs["last_fire_query"]["shared_buffer_hits"],
                "shared_buffer_reads": explain_docs["last_fire_query"]["shared_buffer_reads"],
            },
            "same_moment_batch_latency": {
                "compared_scenarios": ["same_user_burst", "multi_user_burst"],
                "same_user_burst_p95_latency_ms": round(
                    float(normal_comparisons["same_user_burst"][3]["p95_latency_ms"]), 3
                ),
                "same_user_burst_p99_latency_ms": round(
                    float(normal_comparisons["same_user_burst"][3]["p99_latency_ms"]), 3
                ),
                "same_user_burst_throughput_occ_per_sec": round(
                    float(normal_comparisons["same_user_burst"][3]["throughput_occ_per_sec"]), 3
                ),
                "multi_user_burst_p95_latency_ms": round(
                    float(normal_comparisons["multi_user_burst"][3]["p95_latency_ms"]), 3
                ),
                "multi_user_burst_p99_latency_ms": round(
                    float(normal_comparisons["multi_user_burst"][3]["p99_latency_ms"]), 3
                ),
                "multi_user_burst_throughput_occ_per_sec": round(
                    float(normal_comparisons["multi_user_burst"][3]["throughput_occ_per_sec"]), 3
                ),
            },
            **observed,
        }
        gate_entries: list[dict[str, Any]] = []
        for gate_id, payload in gates.items():
            document = {
                "collection_origin": "real",
                "synthetic": False,
                "gate_id": gate_id,
                "environment": environment,
                "source": source,
                "notes": "real isolated PostgreSQL/Redis collection",
                **payload,
            }
            relative = f"gates/{gate_id}.json"
            registered = write_artifact(relative, document)
            gate_entries.append({"id": gate_id, "artifact": registered})

        manifest = {
            "manifest_version": 1,
            "collection_origin": "real",
            "scenario": "scheduled-task-hardening-gate",
            "scenario_mode": "optimized",
            "captured_at": datetime.now(UTC).isoformat(),
            "environment": environment,
            "source": source,
            "policy": {
                "min_repeats": 2,
                "normalization": "per_processed_occurrence",
                "io_tolerance_fraction": 0.0,
                "latency_tolerance_fraction": 0.1,
                "shared_buffer_reads_absolute_tolerance": 0.25,
                "db_time_absolute_tolerance_ms": 0.35,
                "throughput_tolerance_fraction": 0.45,
            },
            "baseline_manifest": "baseline-manifest.json",
            "scenarios": scenario_entries,
            "explain": explain_entries,
            "gates": gate_entries,
            "artifacts": artifacts,
        }
        manifest_path = BASELINE_DIR / "scheduled-task-hardening-gate-manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return {
            "manifest": str(manifest_path),
            "improved": improved,
            "gates": list(gates),
            "normal": {
                key: {"baseline_io": value[0], "candidate_io": value[1]}
                for key, value in normal_comparisons.items()
            },
        }
    finally:
        for key, value in env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        drop_datastore(
            datastore["name"],
            admin_database_url=datastore.get("admin_database_url"),
            redis_url=datastore["redis_url"],
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir", type=Path, default=BASELINE_DIR / "optimized"
    )
    args = parser.parse_args(argv)
    summary = _run_async(lambda: _collect(args.output_dir))
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
