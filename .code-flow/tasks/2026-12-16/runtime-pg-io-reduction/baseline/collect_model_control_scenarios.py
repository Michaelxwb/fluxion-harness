#!/usr/bin/env python3
"""Collect TASK-019 real model-control cleanup/retention/recovery scenario artifacts.

Runs against the local isolated PG/Redis used by integration tests, with a unique
tenant per measurement and full cleanup after each level. Never edits existing rows.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import resource
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
from muad_agent_runtime.application.model_control_recovery import ModelControlRecovery
from muad_agent_runtime.application.model_control_sweep import ModelControlSweep
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_control_store import ModelControlRedisStore
from muad_common import process_settings
from muad_contracts.model_control import (
    lease_key,
    reservation_key,
    settled_index_key,
)

try:
    from muad_contracts.model_control import reservation_id_for
except ImportError:  # pre-TASK-019 baseline lacks deterministic id helper
    from uuid import NAMESPACE_URL, uuid5

    def reservation_id_for(tenant_id: str, attempt_id: uuid.UUID) -> uuid.UUID:
        return uuid5(
            NAMESPACE_URL, f"muad:model-reservation:{tenant_id}:{attempt_id}"
        )
from redis.asyncio import Redis

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from run_profile_baseline import source_metadata  # noqa: E402

EVIDENCE_COLUMNS = (
    "id",
    "is_deleted",
    "create_time",
    "update_time",
    "tenant_id",
    "reservation_id",
    "owner_type",
    "owner_id",
    "task_actor_user_id",
    "model_id",
    "deployment_id",
    "credential_id",
    "credential_revision",
    "key_resource_id",
    "quota_group_id",
    "workload",
    "lease_owner",
    "epoch",
    "reserved_tokens",
    "issued_at",
    "lease_until",
    "deadline_at",
    "state",
    "outcome",
    "input_tokens",
    "output_tokens",
    "settled_at",
    "retention_until",
)


def _redis_url() -> str:
    return process_settings().require_redis_url()


def _pg_dsn() -> str:
    return process_settings().require_database_url().replace(
        "postgresql+asyncpg://", "postgresql://", 1
    )


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
    return ordered[index]


async def _environment(
    conn: asyncpg.Connection, client: Redis
) -> dict[str, Any]:
    pg_version = str(await conn.fetchval("SELECT current_setting('server_version')"))
    block_size = int(await conn.fetchval("SELECT current_setting('block_size')"))
    info = await client.info("server")
    return {
        "pg_version": pg_version,
        "pg_block_size": block_size,
        "redis_version": str(info.get("redis_version", "unknown")),
        "redis_role": str(info.get("role", "master")),
    }


async def _ready_control(store: ModelControlRedisStore, tenant_id: str) -> None:
    owner = f"scenario-ready-{uuid.uuid4().hex}"
    acquired = await store.leader_acquire(
        tenant_id,
        loop_name="model-control-recovery",
        scope="tenant",
        owner=owner,
        ttl_ms=30_000,
    )
    if not acquired.acquired:
        raise RuntimeError("scenario recovery leader unavailable")
    try:
        recovery_id = f"scenario-{uuid.uuid4().hex}"
        try:
            state = await store.rebuild_begin(
                tenant_id, recovery_id=recovery_id, owner=owner
            )
        except TypeError:  # pre-TASK-019 store has no owner argument
            state = await store.rebuild_begin(tenant_id, recovery_id=recovery_id)
        try:
            await store.rebuild_finish(
                tenant_id,
                gen=state.gen,
                recovery_id=state.recovery_id,
                owner=owner,
            )
        except TypeError:
            await store.rebuild_finish(
                tenant_id, gen=state.gen, recovery_id=state.recovery_id
            )
    finally:
        await store.leader_release(
            tenant_id,
            loop_name="model-control-recovery",
            scope="tenant",
            owner=owner,
        )


def _evidence_tuple(
    *,
    tenant_id: str,
    attempt_id: uuid.UUID,
    state: str,
    now: datetime,
    key_resource_id: uuid.UUID,
    retention_past: bool = False,
) -> tuple[Any, ...]:
    reservation_id = reservation_id_for(tenant_id, attempt_id)
    issued = now - timedelta(minutes=1)
    lease_until = now + timedelta(seconds=60)
    deadline = now + timedelta(seconds=120)
    if state == "SETTLED":
        outcome = "NOT_SENT"
        settled_at = now - timedelta(hours=2) if retention_past else now - timedelta(seconds=30)
        retention = now - timedelta(hours=1) if retention_past else now + timedelta(hours=1)
    else:
        outcome = None
        settled_at = None
        retention = None
    return (
        attempt_id,
        False,
        now,
        now,
        tenant_id,
        reservation_id,
        "PROBE",
        attempt_id,
        None,
        key_resource_id,
        key_resource_id,
        key_resource_id,
        1,
        key_resource_id,
        None,
        "PROBE",
        "scenario-bench",
        1,
        64,
        issued,
        lease_until,
        deadline,
        state,
        outcome,
        None,
        None,
        settled_at,
        retention,
    )


async def _copy_evidence(
    conn: asyncpg.Connection,
    tenant_id: str,
    count: int,
    *,
    key_resource_id: uuid.UUID,
    cleanup_due: bool = False,
    fixed_now: datetime | None = None,
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    now = fixed_now or datetime.now(UTC)
    records: list[tuple[Any, ...]] = []
    created: list[tuple[uuid.UUID, uuid.UUID]] = []
    for index in range(count):
        if cleanup_due:
            state = "SETTLED"
        else:
            state = "SETTLED" if index % 20 else ("ACTIVE" if index % 40 else "UNKNOWN")
        attempt_id = uuid.uuid4()
        reservation_id = reservation_id_for(tenant_id, attempt_id)
        records.append(
            _evidence_tuple(
                tenant_id=tenant_id,
                attempt_id=attempt_id,
                state=state,
                now=now,
                key_resource_id=key_resource_id,
                retention_past=cleanup_due,
            )
        )
        created.append((attempt_id, reservation_id))
        if len(records) >= 10000:
            await conn.copy_records_to_table(
                "model_call_evidence",
                records=records,
                columns=list(EVIDENCE_COLUMNS),
                schema_name="runtime",
            )
            records.clear()
    if records:
        await conn.copy_records_to_table(
            "model_call_evidence",
            records=records,
            columns=list(EVIDENCE_COLUMNS),
            schema_name="runtime",
        )
    return created


async def _delete_tenant(
    conn: asyncpg.Connection, client: Redis, tenant_id: str
) -> None:
    await conn.execute(
        "DELETE FROM runtime.model_call_evidence WHERE tenant_id = $1", tenant_id
    )
    pattern = f"muad:modelctl:{{{tenant_id}}}:*"
    batch: list[str] = []
    async for key in client.scan_iter(match=pattern, count=1000):
        batch.append(str(key))
        if len(batch) >= 1000:
            await client.unlink(*batch)
            batch.clear()
    if batch:
        await client.unlink(*batch)


async def _redis_cpu_seconds(client: Redis) -> float:
    info = await client.info("cpu")
    return float(info.get("used_cpu_sys", 0.0)) + float(info.get("used_cpu_user", 0.0))


async def _wal_lsn(conn: asyncpg.Connection) -> int:
    value = await conn.fetchval(
        "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0')::bigint"
    )
    return int(value or 0)


async def _wal_delta(conn: asyncpg.Connection, start_lsn: int) -> int:
    value = await conn.fetchval(
        "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0')::bigint"
    )
    return max(0, int(value or 0) - start_lsn)


async def _cleanup_rate(
    *,
    conn: asyncpg.Connection,
    client: Redis,
    store: ModelControlRedisStore,
    rate: int,
    tick_interval_sec: int = 30,
    ticks: int = 2,
) -> dict[str, Any]:
    """真实维护节拍（默认 30s 一次 SWEEP）下的持续到期流量与积压测量。"""
    tenant_id = f"scen-clean-{rate}-{uuid.uuid4().hex[:8]}"
    key_resource = uuid.uuid4()
    await _ready_control(store, tenant_id)
    sweep = ModelControlSweep(get_session_factory, redis_store=store)
    cpu_start = await _redis_cpu_seconds(client)
    wall_start = time.perf_counter()
    lsn_start = await _wal_lsn(conn)
    durations: list[float] = []
    backlog_samples: list[int] = []
    added = cleaned = 0
    fixed_now = datetime.now(UTC)
    past_ms = _ms(fixed_now - timedelta(hours=1))
    for _tick in range(ticks):
        for _second in range(tick_interval_sec):
            second_started = time.monotonic()
            rows = await _copy_evidence(
                conn,
                tenant_id,
                rate,
                key_resource_id=key_resource,
                cleanup_due=True,
                fixed_now=fixed_now,
            )
            added += len(rows)
            pipe = client.pipeline(transaction=False)
            for attempt_id, reservation_id in rows:
                pipe.hset(
                    lease_key(tenant_id, attempt_id),
                    mapping={
                        "state": "SETTLED",
                        "retention_until_ms": str(past_ms),
                        "reservation_id": str(reservation_id),
                    },
                )
                pipe.set(reservation_key(tenant_id, reservation_id), "x")
                pipe.zadd(settled_index_key(tenant_id), {str(attempt_id): past_ms})
            await pipe.execute()
            await asyncio.sleep(max(0.0, 1.0 - (time.monotonic() - second_started)))
        started = time.perf_counter()
        report = await sweep.sweep_tenant(tenant_id)
        durations.append((time.perf_counter() - started) * 1000.0)
        if report.failure is not None:
            raise RuntimeError(f"sweep failed: {report.failure}")
        cleaned += report.cleaned_tombstones
        backlog_samples.append(added - cleaned)
    wall = time.perf_counter() - wall_start
    cpu = await _redis_cpu_seconds(client) - cpu_start
    wal_bytes = await _wal_delta(conn, lsn_start)
    await _delete_tenant(conn, client, tenant_id)
    return {
        "rate_per_sec": rate,
        "tick_interval_sec": tick_interval_sec,
        "ticks": ticks,
        "duration_sec": round(wall, 2),
        "arrival_total": added,
        "cleaned_total": cleaned,
        "backlog_samples": backlog_samples,
        "max_backlog": max(backlog_samples) if backlog_samples else 0,
        "backlog_converged": cleaned == added and added > 0,
        "throughput_per_sec": round(cleaned / wall, 1),
        "sweep_ms_p95": round(_percentile(durations, 0.95), 2),
        "sweep_ms_p99": round(_percentile(durations, 0.99), 2),
        "redis_cpu_pct": round(cpu / wall * 100.0, 2),
        "pg_wal_bytes": wal_bytes,
    }


async def _recover_level(
    *,
    conn: asyncpg.Connection,
    client: Redis,
    store: ModelControlRedisStore,
    level: int,
) -> dict[str, Any]:
    tenant_id = f"scen-rec-{level}-{uuid.uuid4().hex[:8]}"
    key_resource = uuid.uuid4()
    inserted = await _copy_evidence(
        conn, tenant_id, level, key_resource_id=key_resource
    )
    before_mem = int((await client.info("memory")).get("used_memory", 0))
    recovery = ModelControlRecovery(get_session_factory, redis_store=store)
    fence_ms: list[float] = []
    original_fence = getattr(recovery, "_config_fence", None)
    if original_fence is not None:
        async def timed_fence(tenant: str) -> None:
            started = time.perf_counter()
            await original_fence(tenant)
            fence_ms.append((time.perf_counter() - started) * 1000.0)

        recovery._config_fence = timed_fence  # type: ignore[method-assign]
    started = time.perf_counter()
    summary = await recovery.recover_tenant(tenant_id, force=True)
    elapsed = time.perf_counter() - started
    after_mem = int((await client.info("memory")).get("used_memory", 0))
    if not summary.recovered:
        raise RuntimeError(f"recovery failed: {summary.failure}")
    meta = await store.get_meta(tenant_id)
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform != "darwin":
        rss *= 1024
    result = {
        "rows": len(inserted),
        "recovery_sec": round(elapsed, 3),
        "config_lock_ms": round(sum(fence_ms), 3),
        "peak_rss_bytes": int(rss),
        "redis_memory_delta_bytes": max(0, after_mem - before_mem),
        "recovery_state": meta.get("control_state"),
        "seeded": {
            "active": summary.active_seeded,
            "unknown": summary.unknown_seeded,
            "settled_replay": summary.settled_replay_seeded,
        },
    }
    await _delete_tenant(conn, client, tenant_id)
    return result


async def _leader_switch_probe(store: ModelControlRedisStore, client: Redis) -> dict[str, Any]:
    tenant_id = f"scen-leader-{uuid.uuid4().hex[:8]}"
    key_resource = uuid.uuid4()
    # Small PG set is enough to exercise a real seed batch and forced leader loss.
    async with asyncpg.create_pool(_pg_dsn()) as pool:
        async with pool.acquire() as conn:
            await _copy_evidence(conn, tenant_id, 200, key_resource_id=key_resource)
            old_owner = "scenario-old-leader"
            released = False
            original_seed = store.rebuild_seed

            async def drop_after_first_seed(*args: Any, **kwargs: Any) -> Any:
                nonlocal released
                result = await original_seed(*args, **kwargs)
                if not released:
                    released = True
                    await store.leader_release(
                        tenant_id,
                        loop_name="model-control-recovery",
                        scope="tenant",
                        owner=old_owner,
                    )
                return result

            store.rebuild_seed = drop_after_first_seed  # type: ignore[method-assign]
            recovery = ModelControlRecovery(get_session_factory, redis_store=store)
            old_summary = await recovery.recover_tenant(
                tenant_id, force=True, owner=old_owner
            )
            store.rebuild_seed = original_seed  # type: ignore[method-assign]
            new_owner = "scenario-new-leader"
            new_recovery = ModelControlRecovery(get_session_factory, redis_store=store)
            new_summary = await new_recovery.recover_tenant(
                tenant_id, force=True, owner=new_owner
            )
            meta = await store.get_meta(tenant_id)
            await _delete_tenant(conn, client, tenant_id)
            return {
                "old_stopped": old_summary.recovered is False,
                "old_failure": old_summary.failure,
                "new_completed": new_summary.recovered is True,
                "final_state": meta.get("control_state"),
            }


async def _cleanup_scenario() -> dict[str, Any]:
    settings = process_settings()
    client = Redis.from_url(settings.require_redis_url(), decode_responses=True)
    conn = await asyncpg.connect(_pg_dsn())
    store = ModelControlRedisStore(client)
    try:
        rates = {}
        for rate in (50, 122):
            rates[str(rate)] = await _cleanup_rate(
                conn=conn, client=client, store=store, rate=rate
            )
        status = (
            "passed"
            if all(item["backlog_converged"] for item in rates.values())
            else "failed"
        )
        return {"rates": rates, "status": status}
    finally:
        await conn.close()
        await client.aclose()


async def _retention_scenarios(
    levels: list[int],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    settings = process_settings()
    client = Redis.from_url(settings.require_redis_url(), decode_responses=True)
    conn = await asyncpg.connect(_pg_dsn())
    store = ModelControlRedisStore(client)
    try:
        retention_levels = {}
        recovery_levels = {}
        for level in levels:
            measured = await _recover_level(
                conn=conn, client=client, store=store, level=level
            )
            retention_levels[str(level)] = {
                "rows": measured["rows"],
                "redis_memory_delta_bytes": measured["redis_memory_delta_bytes"],
                "recovery_sec": measured["recovery_sec"],
            }
            recovery_levels[str(level)] = measured
        leader = await _leader_switch_probe(store, client)
        retention = {"levels": retention_levels, "status": "passed"}
        recovery = {
            "levels": recovery_levels,
            "leader_switch": leader,
            "status": "passed" if leader["old_stopped"] and leader["new_completed"] else "failed",
        }
        return retention, recovery, leader
    finally:
        await conn.close()
        await client.aclose()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


async def main_async(args: argparse.Namespace) -> None:
    source = source_metadata()
    out_dir = Path(args.output_dir)
    levels = [int(item) for item in args.levels.split(",") if item.strip()]
    cleanup = await _cleanup_scenario()
    retention, recovery, _leader = await _retention_scenarios(levels)
    env_client = Redis.from_url(process_settings().require_redis_url(), decode_responses=True)
    env_conn = await asyncpg.connect(_pg_dsn())
    try:
        environment = await _environment(env_conn, env_client)
    finally:
        await env_conn.close()
        await env_client.aclose()
    documents = {
        "cleanup_50_122_per_sec": {
            "scenario": "cleanup_50_122_per_sec",
            "scenario_mode": "normal",
            "source": source,
            "environment": environment,
            "summary": cleanup,
        },
        "retained_100k_500k": {
            "scenario": "retained_100k_500k",
            "scenario_mode": "normal",
            "source": source,
            "environment": environment,
            "summary": retention,
        },
        "recovery_10k_100k_500k_leader_switch": {
            "scenario": "recovery_10k_100k_500k_leader_switch",
            "scenario_mode": "fault",
            "source": source,
            "environment": environment,
            "summary": recovery,
        },
    }
    for name, document in documents.items():
        _write_json(out_dir / f"{name}.json", document)
    print(json.dumps({"written": list(documents), "source": source}, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--levels", default="10000,100000,500000")
    parser.add_argument(
        "--output-dir",
        default=str(HERE / "perf-gate" / "scenarios"),
    )
    args = parser.parse_args()
    asyncio.run(main_async(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
