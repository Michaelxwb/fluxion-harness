#!/usr/bin/env python3
"""Collect the real pre-change scheduled-task baseline in an isolated PG/Redis stack."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = next(
    parent for parent in Path(__file__).resolve().parents if (parent / "tests").is_dir()
)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import asyncpg  # noqa: E402
import redis as redis_sync  # noqa: E402
import verify_scheduled_task_hardening_baseline as baseline_verifier  # noqa: E402
from muad_agent_worker.application.ports import PlatformSettingsSnapshot  # noqa: E402
from muad_agent_worker.infrastructure.models.task import (  # noqa: E402
    ScheduleFire,
    TaskSchedule,
    TaskScheduleDraft,
    TaskScheduleRevision,
)
from muad_agent_worker.scheduler.service import SchedulerLoop  # noqa: E402
from muad_common import SharedSettings  # noqa: E402
from muad_contracts import (  # noqa: E402
    ResolvedAgent,
    ScheduleAdmissionMaterials,
    ScheduleAdmissionRequest,
    ScheduleGrantMaterials,
    ScheduleMemoryMaterials,
    ScheduleModelMaterials,
)
from sqlalchemy import event  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from tests.acceptance.datastores import create_datastore, drop_datastore  # noqa: E402

TENANT_PREFIX = "baseline-scheduled-"
REPEATS = 2
NORMALIZED_KEYS = (
    "sql_calls",
    "transactions",
    "shared_buffer_reads",
    "shared_buffer_hits",
    "wal_bytes",
    "db_time_ms",
)


def _run_async(factory: Callable[[], Awaitable[Any]]) -> Any:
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

    thread = threading.Thread(target=target, name="scheduled-baseline-collector")
    thread.start()
    thread.join()
    if failure:
        raise failure[0]
    return box[0] if box else None


def _p95(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(percentile / 100.0 * len(ordered)))
    return round(float(ordered[min(rank - 1, len(ordered) - 1)]), 3)


def _environment(pg_version: str, redis_version: str, redis_role: str) -> dict[str, Any]:
    metadata = baseline_verifier.source_metadata(REPO_ROOT)
    return {
        "pg_version": pg_version,
        "redis_version": redis_version,
        "redis_role": redis_role,
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count() or 1,
        "python": platform.python_version(),
        "source": {
            "revision": metadata["revision"],
            "digest": metadata["digest"],
            "git_dirty": metadata["git_dirty"],
        },
        "workspace": {
            "digest": metadata["workspace_digest"],
            "git_dirty": metadata["git_dirty"],
        },
    }


class _SettingsClient:
    def __init__(self, overrides: Mapping[str, Any]) -> None:
        self._settings = dict(overrides)

    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        return PlatformSettingsSnapshot(revision=1, settings=self._settings)


class _MaterialsClient:
    def __init__(self, now: datetime) -> None:
        self.calls = 0
        self._now = now
        self._model_id = uuid.uuid4()
        self._deployment_id = uuid.uuid4()

    async def resolve_schedule_materials(
        self, tenant_id: str, payload: ScheduleAdmissionRequest
    ) -> ScheduleAdmissionMaterials:
        self.calls += 1
        return ScheduleAdmissionMaterials(
            mode=payload.mode,
            agent=ResolvedAgent(
                id=payload.agent_id, key="baseline-agent", revision=1, instructions="baseline"
            ),
            model=ScheduleModelMaterials(
                id=self._model_id,
                revision=1,
                model_id="gpt-4o-mini",
                protocol="OPENAI",
                base_url="http://127.0.0.1:1/v1",
                deployment_id=self._deployment_id,
            ),
            skills=[],
            tools=[],
            memory=ScheduleMemoryMaterials(
                taxonomy_version=1, revision=1, as_of=self._now, candidates=[], degraded=False
            ),
            grants=ScheduleGrantMaterials(agent_access=True),
            settings_revision=1,
        )


def _collector_settings() -> SharedSettings:
    """Single collector settings entry point for both baseline and candidate code."""
    return SharedSettings()


def _settings_for(normal: bool) -> dict[str, Any]:
    if normal:
        return {
            "schedule": {
                "max_schedules_per_user": 1000,
                "max_fires_per_day_per_user": 1000,
                "max_agentic_runs_per_day_per_user": 1000,
                "max_concurrent_agentic_executions_per_user": 100,
            }
        }
    return {
        "schedule": {
            "max_schedules_per_user": 1000,
            "max_fires_per_day_per_user": 1,
            "max_agentic_runs_per_day_per_user": 1000,
            "max_concurrent_agentic_executions_per_user": 100,
        }
    }


async def _seed_schedule(
    factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    owner_user_id: uuid.UUID,
    agent_id: uuid.UUID,
    moment: datetime,
    prior_quota_fire: bool = False,
) -> tuple[uuid.UUID, uuid.UUID]:
    schedule_id = uuid.uuid4()
    revision_id = uuid.uuid4()
    async with factory() as session, session.begin():
        schedule = TaskSchedule(
            id=schedule_id,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            agent_id=agent_id,
            name=f"baseline-{schedule_id.hex[:8]}",
            status="ACTIVE",
            current_revision_id=None,
            next_fire_at=moment,
            occurrence_count=0,
            config_version=1,
            created_by=owner_user_id,
        )
        session.add(schedule)
        await session.flush()
        revision = TaskScheduleRevision(
            id=revision_id,
            tenant_id=tenant_id,
            schedule_id=schedule_id,
            revision_no=1,
            mode="AGENTIC",
            instruction_raw="baseline tick",
            normalized_goal="baseline tick",
            recurrence_kind="ONCE",
            cron_expr=None,
            run_at=moment,
            timezone="UTC",
            schedule_policy={},
            context_json={},
            payload_kind="AGENT_TURN",
            payload_json={"kind": "AGENT_TURN", "prompt": "baseline tick", "tools_allow": []},
            session_target="isolated",
            tools_policy_json={},
            delivery_intent="NONE",
            delivery_route_id=None,
            preflight_json={},
            created_by=owner_user_id,
        )
        session.add(revision)
        await session.flush()
        schedule.current_revision_id = revision_id
        if prior_quota_fire:
            prior_at = moment - timedelta(seconds=1)
            if prior_at.astimezone(UTC).date() != moment.astimezone(UTC).date():
                prior_at = moment + timedelta(seconds=1)
            session.add(
                ScheduleFire(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    schedule_id=schedule_id,
                    schedule_revision_id=revision_id,
                    scheduled_at=prior_at,
                    status="CREATED",
                    missed_count=0,
                )
            )
    return schedule_id, revision_id


async def _pg_stats_snapshot(conn: asyncpg.Connection) -> dict[str, dict[str, float]]:
    rows = await conn.fetch(
        "SELECT queryid, left(query, 160) AS query, calls, total_exec_time, "
        "shared_blks_hit, shared_blks_read, wal_bytes "
        "FROM pg_stat_statements "
        "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())"
    )
    snapshot: dict[str, dict[str, float]] = {}
    for row in rows:
        query = str(row["query"])
        if "pg_stat_statements" in query:
            continue
        key = f"{row['queryid']}:{query}"
        snapshot[key] = {
            "pg_calls": float(row["calls"] or 0),
            "db_time_ms": float(row["total_exec_time"] or 0.0),
            "shared_buffer_hits": float(row["shared_blks_hit"] or 0),
            "shared_buffer_reads": float(row["shared_blks_read"] or 0),
            "wal_bytes": float(row["wal_bytes"] or 0),
        }
    return snapshot


def _pg_stats_delta(
    before: Mapping[str, Mapping[str, float]], after: Mapping[str, Mapping[str, float]]
) -> dict[str, float]:
    totals = {
        "pg_calls": 0.0,
        "db_time_ms": 0.0,
        "shared_buffer_hits": 0.0,
        "shared_buffer_reads": 0.0,
        "wal_bytes": 0.0,
    }
    for key, values in after.items():
        previous = before.get(key, {})
        for name in totals:
            delta = float(values.get(name, 0.0)) - float(previous.get(name, 0.0))
            if name == "pg_calls":
                if delta > 0:
                    totals["pg_calls"] += delta
            elif delta > 0:
                totals[name] += delta
    return totals


def _normalize(metrics: Mapping[str, float], denominator: int) -> dict[str, float]:
    divisor = max(1, int(denominator))
    return {
        key: round(float(metrics.get(key, 0.0)) / divisor, 6) for key in NORMALIZED_KEYS
    }


async def _measure_repeat(
    *,
    database_url: str,
    scenario_id: str,
    path_kind: str,
    repeats: int,
    tenant_prefix: str,
    align_due: bool = True,
    warmup_repeats: int = 0,
    warmup_occurrences: bool = True,
) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    asyncpg_dsn = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    stats: dict[str, int] = {"sql_calls": 0, "transactions": 0}

    def on_execute(*args: Any, **kwargs: Any) -> None:
        stats["sql_calls"] += 1

    def on_begin(*args: Any, **kwargs: Any) -> None:
        stats["transactions"] += 1

    event.listen(engine.sync_engine, "before_cursor_execute", on_execute)
    event.listen(engine.sync_engine, "begin", on_begin)
    repeat_docs: list[dict[str, Any]] = []
    try:
        if warmup_occurrences:
            warm_tenant = f"{tenant_prefix}warm-{scenario_id}-{uuid.uuid4().hex[:8]}"
            warm_moment = (datetime.now(UTC) + timedelta(seconds=2)).replace(microsecond=0)
            await _seed_schedule(
                factory,
                tenant_id=warm_tenant,
                owner_user_id=uuid.uuid4(),
                agent_id=uuid.uuid4(),
                moment=warm_moment,
            )
            delay = (warm_moment - datetime.now(UTC)).total_seconds()
            if delay > 0:
                await asyncio.sleep(delay)
            await SchedulerLoop(
                factory,
                _MaterialsClient(warm_moment),
                settings=_collector_settings(),
                settings_client=_SettingsClient(_settings_for(True)),
            ).run_due(now=warm_moment)
        for repeat_index in range(warmup_repeats + repeats):
            tenant_id = f"{tenant_prefix}{scenario_id}-{repeat_index}-{uuid.uuid4().hex[:8]}"
            owner_ids = [uuid.uuid4() for _ in range(10)]
            agent_ids = [uuid.uuid4() for _ in range(10)]
            stats["sql_calls"] = 0
            stats["transactions"] = 0
            pg_conn = await asyncpg.connect(asyncpg_dsn, timeout=10)
            try:
                await pg_conn.execute("SELECT 1")
                before_stats = await _pg_stats_snapshot(pg_conn)
                moment = datetime.now(UTC).replace(microsecond=0)
                if align_due:
                    moment = (datetime.now(UTC) + timedelta(seconds=3)).replace(
                        microsecond=0
                    )
                schedule_specs: list[tuple[uuid.UUID, uuid.UUID, datetime]] = []
                if scenario_id == "single_low":
                    # Five strictly sequential single-schedule ticks (never batched).
                    for index in range(5):
                        tick = (
                            moment + timedelta(seconds=2 * index)
                            if align_due
                            else datetime.now(UTC).replace(microsecond=0)
                        )
                        schedule_specs.append(
                            (tenant_id, owner_ids[0], agent_ids[0], tick)
                        )
                elif scenario_id == "same_user_burst":
                    for _ in range(10):
                        schedule_specs.append((tenant_id, owner_ids[0], agent_ids[0], moment))
                elif scenario_id == "multi_user_burst":
                    for index in range(10):
                        schedule_specs.append(
                            (
                                tenant_id,
                                owner_ids[index],
                                agent_ids[index],
                                moment,
                            )
                        )
                elif scenario_id == "skip_quota":
                    for index in range(5):
                        tick = (
                            moment + timedelta(seconds=2 * index)
                            if align_due
                            else datetime.now(UTC).replace(microsecond=0)
                        )
                        schedule_specs.append(
                            (tenant_id, owner_ids[index], agent_ids[index], tick)
                        )
                else:
                    raise ValueError(f"unknown scenario: {scenario_id}")

                seeded: list[tuple[str, uuid.UUID, uuid.UUID, datetime]] = []
                for spec_tenant, owner, agent, tick in schedule_specs:
                    _, rev = await _seed_schedule(
                        factory,
                        tenant_id=spec_tenant,
                        owner_user_id=owner,
                        agent_id=agent,
                        moment=tick,
                        prior_quota_fire=path_kind == "skip",
                    )
                    seeded.append((spec_tenant, owner, agent, tick))
                # Seeding is outside the measured window.
                stats["sql_calls"] = 0
                stats["transactions"] = 0
                before_stats = await _pg_stats_snapshot(pg_conn)

                materials = _MaterialsClient(moment)
                settings_client = _SettingsClient(_settings_for(path_kind == "normal"))
                scheduler = SchedulerLoop(
                    factory,
                    materials,
                    settings=_collector_settings(),
                    settings_client=settings_client,
                )
                processed = 0
                active_wall = 0.0
                if scenario_id == "single_low" or scenario_id == "skip_quota":
                    for _tenant, _owner, _agent, tick in seeded:
                        delay = (tick - datetime.now(UTC)).total_seconds()
                        if delay > 0:
                            await asyncio.sleep(delay)
                        tick_started = time.perf_counter()
                        processed += await scheduler.run_due(now=tick)
                        active_wall += time.perf_counter() - tick_started
                else:
                    if align_due:
                        delay = (moment - datetime.now(UTC)).total_seconds()
                        if delay > 0:
                            await asyncio.sleep(delay)
                    wall_start = time.perf_counter()
                    processed = await scheduler.run_due(now=moment)
                    active_wall = time.perf_counter() - wall_start
                wall_seconds = max(active_wall, 1e-6)
                await asyncio.sleep(0.05)
                after_stats = await _pg_stats_snapshot(pg_conn)

                if path_kind == "normal":
                    latency_rows = await pg_conn.fetch(
                        "SELECT extract(epoch FROM (create_time - scheduled_at)) * 1000.0 AS latency "
                        "FROM task.task_execution WHERE tenant_id = $1",
                        tenant_id,
                    )
                    skipped_occurrences = 0
                    succeeded = len(latency_rows)
                    executions = len(latency_rows)
                else:
                    latency_rows = await pg_conn.fetch(
                        "SELECT extract(epoch FROM (create_time - scheduled_at)) * 1000.0 AS latency "
                        "FROM task.schedule_fire WHERE tenant_id = $1 AND status = 'SKIPPED'",
                        tenant_id,
                    )
                    skipped_occurrences = len(latency_rows)
                    succeeded = 0
                    executions = 0
                latencies = [max(0.0, float(row["latency"] or 0.0)) for row in latency_rows]
                pg_delta = _pg_stats_delta(before_stats, after_stats)
                metrics = {
                    "sql_calls": int(stats["sql_calls"]),
                    "transactions": int(stats["transactions"]),
                    "pg_stat_statements_calls": int(round(pg_delta["pg_calls"])),
                    "shared_buffer_hits": int(round(pg_delta["shared_buffer_hits"])),
                    "shared_buffer_reads": int(round(pg_delta["shared_buffer_reads"])),
                    "wal_bytes": int(round(pg_delta["wal_bytes"])),
                    "db_time_ms": round(float(pg_delta["db_time_ms"]), 3),
                    "console_material_calls": materials.calls,
                    "wall_seconds": round(wall_seconds, 6),
                    "throughput_occ_per_sec": round(
                        processed / wall_seconds if processed else 0.0, 3
                    ),
                    "p95_latency_ms": _p95(latencies, 95),
                    "p99_latency_ms": _p95(latencies, 99),
                }
                denominator = succeeded if path_kind == "normal" else skipped_occurrences
                if repeat_index < warmup_repeats:
                    continue
                repeat_docs.append(
                    {
                        "repeat": repeat_index - warmup_repeats + 1,
                        "tenant_id": tenant_id,
                        "occurrences_succeeded": succeeded,
                        "occurrences_skipped": skipped_occurrences,
                        "executions_created": executions,
                        "scheduler_processed": processed,
                        "metrics": metrics,
                        "normalized": _normalize(metrics, denominator),
                        "collection_started_at": datetime.now(UTC).isoformat(),
                        "collection_finished_at": datetime.now(UTC).isoformat(),
                    }
                )
            finally:
                await pg_conn.close()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", on_execute)
        event.remove(engine.sync_engine, "begin", on_begin)
        await engine.dispose()

    total_succeeded = sum(int(item["occurrences_succeeded"]) for item in repeat_docs)
    total_skipped = sum(int(item["occurrences_skipped"]) for item in repeat_docs)
    total_executions = sum(int(item["executions_created"]) for item in repeat_docs)
    aggregate_metrics: dict[str, float] = {}
    for key in (
        "sql_calls",
        "transactions",
        "shared_buffer_hits",
        "shared_buffer_reads",
        "wal_bytes",
        "db_time_ms",
        "console_material_calls",
    ):
        aggregate_metrics[key] = sum(float(item["metrics"][key]) for item in repeat_docs)
    denominator = total_succeeded if path_kind == "normal" else total_skipped
    return {
        "collection_origin": "real",
        "synthetic": False,
        "scenario_id": scenario_id,
        "path_kind": path_kind,
        "repeats": repeat_docs,
        "aggregate": {
            "occurrences_succeeded": total_succeeded,
            "occurrences_skipped": total_skipped,
            "executions_created": total_executions,
            "normalized": _normalize(aggregate_metrics, denominator),
            "console_material_calls": int(aggregate_metrics["console_material_calls"]),
        },
    }


async def _explain(
    pg_conn: asyncpg.Connection,
    *,
    explain_id: str,
    sql: str,
    params: tuple[Any, ...],
) -> dict[str, Any]:
    rows = await pg_conn.fetch(
        f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}", *params
    )
    payload = json.loads(rows[0][0])
    root = payload[0]
    plan = root.get("Plan") or {}

    def walk(node: Mapping[str, Any]) -> tuple[int, int, int]:
        rows_actual = int(node.get("Actual Rows") or 0)
        hits = int(node.get("Shared Hit Blocks") or 0)
        reads = int(node.get("Shared Read Blocks") or 0)
        for child in node.get("Plans") or []:
            child_rows, child_hits, child_reads = walk(child)
            rows_actual += child_rows
            hits += child_hits
            reads += child_reads
        return rows_actual, hits, reads

    scan_rows, hits, reads = walk(plan)
    return {
        "collection_origin": "real",
        "synthetic": False,
        "explain_id": explain_id,
        "explain_analyze_buffers": True,
        "sql": sql,
        "plan": json.dumps(root, ensure_ascii=False, indent=2),
        "execution_time_ms": round(float(root.get("Execution Time") or 0.0), 3),
        "planning_time_ms": round(float(root.get("Planning Time") or 0.0), 3),
        "scan_rows": scan_rows,
        "shared_buffer_hits": hits,
        "shared_buffer_reads": reads,
    }


async def _collect_explains_full(
    database_url: str, *, tenant_id: str, moment: datetime
) -> dict[str, dict[str, Any]]:
    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    pg_dsn = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    owner = uuid.uuid4()
    agent = uuid.uuid4()
    pg_conn = await asyncpg.connect(pg_dsn, timeout=10)
    try:
        for index in range(60):
            await _seed_schedule(
                factory,
                tenant_id=tenant_id,
                owner_user_id=owner,
                agent_id=agent,
                moment=moment + timedelta(hours=1 if index >= 3 else 0),
            )
        for index in range(2):
            async with factory() as session, session.begin():
                session.add(
                    TaskSchedule(
                        id=uuid.uuid4(),
                        tenant_id=tenant_id,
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
        draft_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(
                TaskScheduleDraft(
                    id=draft_id,
                    tenant_id=tenant_id,
                    owner_user_id=owner,
                    agent_id=agent,
                    kind="CREATE",
                    base_schedule_id=None,
                    base_config_version=None,
                    draft_hash="sha256:" + "a" * 64,
                    payload_json={"name": "baseline draft"},
                    preview_json={},
                    status="PENDING",
                    expires_at=moment + timedelta(hours=1),
                    confirmation_surface=None,
                    confirmation_ref=None,
                    confirmed_by_user_id=None,
                    confirmed_at=None,
                    schedule_id=None,
                    idempotency_key=uuid.uuid4().hex,
                )
            )
        claim_where = (
            "status = 'ACTIVE' AND next_fire_at IS NOT NULL AND next_fire_at <= $1 "
            "AND is_deleted = false"
        )
        claim_sql = (
            "SELECT id, tenant_id, agent_id, owner_user_id, current_revision_id, "
            "next_fire_at, occurrence_count FROM task.task_schedule "
            f"WHERE {claim_where} AND current_revision_id IS NOT NULL "
            "ORDER BY next_fire_at ASC, tenant_id ASC LIMIT 1 FOR UPDATE SKIP LOCKED"
        )
        claim_null_sql = (
            "SELECT id, tenant_id, agent_id, owner_user_id, current_revision_id, "
            "next_fire_at, occurrence_count FROM task.task_schedule "
            f"WHERE {claim_where} AND (current_revision_id IS NOT NULL OR current_revision_id IS NULL) "
            "ORDER BY next_fire_at ASC, tenant_id ASC LIMIT 1 FOR UPDATE SKIP LOCKED"
        )
        schedule_ids = [
            row["id"]
            for row in await pg_conn.fetch(
                "SELECT id FROM task.task_schedule WHERE tenant_id = $1 LIMIT 5", tenant_id
            )
        ]
        last_fire_sql = (
            "SELECT f.*, e.status AS execution_status FROM task.schedule_fire f "
            "LEFT JOIN task.task_execution e ON e.id = f.execution_id "
            "AND e.tenant_id = f.tenant_id AND e.is_deleted = false "
            "WHERE f.schedule_id = ANY($1::uuid[]) AND f.tenant_id = $2 "
            "AND f.is_deleted = false ORDER BY f.schedule_id, f.scheduled_at DESC"
        )
        quota_sql = (
            "SELECT count(*) FROM task.schedule_fire f "
            "JOIN task.task_schedule s ON s.id = f.schedule_id "
            "WHERE f.tenant_id = $1 AND f.is_deleted = false "
            "AND f.scheduled_at >= $3 AND f.scheduled_at < $4 "
            "AND f.status IN ('CREATED','EXECUTION_CREATED','FAILED_ADMISSION') "
            "AND s.tenant_id = $1 AND s.owner_user_id = $2 AND s.is_deleted = false"
        )
        start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        draft_sql = (
            "SELECT * FROM task.task_schedule_draft WHERE id = $1 AND tenant_id = $2 "
            "AND owner_user_id = $3 AND is_deleted = false"
        )
        results: dict[str, dict[str, Any]] = {}
        for explain_id, sql, params in (
            ("claim_query", claim_sql, (moment,)),
            ("claim_query_null_revision", claim_null_sql, (moment,)),
            ("last_fire_query", last_fire_sql, (schedule_ids, tenant_id)),
            ("quota_count_query", quota_sql, (tenant_id, owner, start, end)),
            ("draft_read_query", draft_sql, (draft_id, tenant_id, owner)),
        ):
            async with pg_conn.transaction():
                results[explain_id] = await _explain(
                    pg_conn, explain_id=explain_id, sql=sql, params=params
                )
                await pg_conn.execute("ROLLBACK")
        return results
    finally:
        await pg_conn.close()
        await engine.dispose()


async def _collect_all(output_dir: Path) -> dict[str, Any]:
    datastore = create_datastore(prefix="muad_sth_")
    database_url = datastore["database_url"]
    environ_backup = {
        key: os.environ.get(key) for key in ("DATABASE_URL", "REDIS_URL")
    }
    os.environ["DATABASE_URL"] = database_url
    os.environ["REDIS_URL"] = datastore["redis_url"]
    try:
        pg_dsn = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
        pg_conn = await asyncpg.connect(pg_dsn, timeout=10)
        try:
            pg_version = str(await pg_conn.fetchval("SHOW server_version"))
        finally:
            await pg_conn.close()
        redis_client = redis_sync.from_url(datastore["redis_url"])
        redis_info = redis_client.info()
        redis_version = str(redis_info.get("redis_version"))
        redis_role = str(redis_info.get("role") or "master")
        environment = _environment(pg_version, redis_version, redis_role)
        source = {
            "revision": environment["source"]["revision"],
            "digest": environment["source"]["digest"],
            "git_dirty": environment["source"]["git_dirty"],
        }
        now = datetime.now(UTC)
        scenario_docs: dict[str, dict[str, Any]] = {}
        for scenario_id, path_kind in (
            ("single_low", "normal"),
            ("same_user_burst", "normal"),
            ("multi_user_burst", "normal"),
            ("skip_quota", "skip"),
        ):
            document = await _measure_repeat(
                database_url=database_url,
                scenario_id=scenario_id,
                path_kind=path_kind,
                repeats=REPEATS,
                tenant_prefix=TENANT_PREFIX,
            )
            document["environment"] = environment
            document["source"] = source
            document["notes"] = "collected on isolated PostgreSQL/Redis stack"
            scenario_docs[scenario_id] = document
        explain_docs = await _collect_explains_full(
            database_url,
            tenant_id=f"{TENANT_PREFIX}explain-{uuid.uuid4().hex[:8]}",
            moment=now.replace(microsecond=0),
        )
        for document in explain_docs.values():
            document["environment"] = environment
            document["source"] = source
            document["notes"] = "EXPLAIN (ANALYZE, BUFFERS) on isolated PostgreSQL"
        raw_dir = output_dir / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        artifact_entries: list[dict[str, Any]] = []
        scenario_entries: list[dict[str, Any]] = []

        def write_artifact(relative: str, document: dict[str, Any]) -> None:
            target = output_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
            artifact_entries.append(
                {
                    "path": relative,
                    "sha256": baseline_verifier._sha256(target),
                    "bytes": target.stat().st_size,
                }
            )

        for scenario_id in ("single_low", "same_user_burst", "multi_user_burst", "skip_quota"):
            relative = f"raw/{scenario_id}.json"
            write_artifact(relative, scenario_docs[scenario_id])
            scenario_entries.append(
                {
                    "id": scenario_id,
                    "path_kind": scenario_docs[scenario_id]["path_kind"],
                    "artifact": relative,
                }
            )
        explain_entries: list[dict[str, Any]] = []
        for explain_id in (
            "claim_query",
            "claim_query_null_revision",
            "last_fire_query",
            "quota_count_query",
            "draft_read_query",
        ):
            relative = f"raw/explain_{explain_id}.json"
            write_artifact(relative, explain_docs[explain_id])
            explain_entries.append({"id": explain_id, "artifact": relative})
        manifest = {
            "manifest_version": 1,
            "collection_origin": "real",
            "scenario": "scheduled-task-hardening-baseline",
            "scenario_mode": "baseline",
            "captured_at": datetime.now(UTC).isoformat(),
            "environment": environment,
            "source": source,
            "policy": {
                "min_repeats": REPEATS,
                "normalization": "per_processed_occurrence",
                "io_tolerance_fraction": 0.0,
                "latency_tolerance_fraction": 0.1,
                "throughput_tolerance_fraction": 0.0,
            },
            "scenarios": scenario_entries,
            "explain": explain_entries,
            "artifacts": artifact_entries,
            "coverage": {
                "normal_path": ["single_low", "same_user_burst", "multi_user_burst"],
                "skip_path": ["skip_quota"],
                "explain": list(explain_docs),
                "database": "isolated PostgreSQL 15.x / Redis 6.2.x",
                "collector": "baseline/collect_scheduled_task_baseline.py",
            },
        }
        manifest_path = output_dir / "baseline-manifest.json"
        if manifest_path.exists():
            raise FileExistsError(f"refusing to overwrite existing baseline manifest: {manifest_path}")
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest
    finally:
        for key, value in environ_backup.items():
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
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args(argv)
    manifest = _run_async(lambda: _collect_all(args.output_dir))
    print(
        json.dumps(
            {
                "status": "COLLECTED",
                "manifest": str((args.output_dir / "baseline-manifest.json").resolve()),
                "scenarios": [item["id"] for item in manifest["scenarios"]],
                "explain": [item["id"] for item in manifest["explain"]],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
