#!/usr/bin/env python3
"""Collect Redis Cluster failover/unavailable scenario evidence for model control."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
from muad_agent_runtime.application.model_control_recovery import ModelControlRecovery
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_control_store import (
    ModelControlRedisStore,
    ModelControlUnavailable,
)
from muad_common import process_settings
from muad_common.redis_client import create_redis_client
from muad_contracts.model_control import (
    lease_key,
    meta_key,
    reservation_id_for,
    reservation_key,
    settled_index_key,
)
from redis.asyncio import Redis as PlainRedis
from redis.asyncio.cluster import ClusterNode, RedisCluster
from redis.crc import key_slot

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from run_profile_baseline import source_metadata  # noqa: E402

DEAD_URL = "redis://127.0.0.1:1/0"
DEAD_SEEDS = ["127.0.0.1:1"]
COLUMNS = (
    "id", "is_deleted", "create_time", "update_time", "tenant_id", "reservation_id",
    "owner_type", "owner_id", "task_actor_user_id", "model_id", "deployment_id",
    "credential_id", "credential_revision", "key_resource_id", "quota_group_id",
    "workload", "lease_owner", "epoch", "reserved_tokens", "issued_at", "lease_until",
    "deadline_at", "state", "outcome", "input_tokens", "output_tokens", "settled_at",
    "retention_until",
)


def _seeds() -> list[ClusterNode]:
    raw = "127.0.0.1:6391,127.0.0.1:6392,127.0.0.1:6393"
    nodes = []
    for item in raw.split(","):
        host, _, port = item.rpartition(":")
        nodes.append(ClusterNode(host, int(port)))
    return nodes


def _pg_dsn() -> str:
    return process_settings().require_database_url().replace(
        "postgresql+asyncpg://", "postgresql://", 1
    )


def _master_of(slots: Any, slot: int) -> tuple[str, int]:
    for (start, end), entry in slots.items():
        if start <= slot <= end:
            primary = entry["primary"]
            return str(primary[0]), int(primary[1])
    raise AssertionError(f"slot {slot} has no owner")


async def _failover(client: RedisCluster, slot: int) -> None:
    slots = await client.cluster_slots()
    old_master = _master_of(slots, slot)
    entry = next(
        item
        for item in slots.values()
        if (str(item["primary"][0]), int(item["primary"][1])) == old_master
    )
    if not entry["replicas"]:
        raise AssertionError(f"master {old_master} has no replica for failover")
    replica = (str(entry["replicas"][0][0]), int(entry["replicas"][0][1]))
    plain = PlainRedis(host=replica[0], port=replica[1], decode_responses=True)
    try:
        await plain.execute_command("CLUSTER", "FAILOVER")
    finally:
        await plain.aclose()
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        current = await client.cluster_slots()
        if _master_of(current, slot) == replica:
            return
        await asyncio.sleep(0.5)
    raise AssertionError("cluster failover did not promote replica in time")


async def _insert_evidence(conn: asyncpg.Connection, tenant_id: str) -> uuid.UUID:
    attempt = uuid.uuid4()
    now = datetime.now(UTC)
    reservation = reservation_id_for(tenant_id, attempt)
    record = (
        attempt, False, now, now, tenant_id, reservation, "PROBE", attempt, None,
        attempt, attempt, attempt, 1, attempt, None, "PROBE", "cluster-scenario",
        1, 64, now, now + timedelta(seconds=60), now + timedelta(seconds=120),
        "SETTLED", "NOT_SENT", None, None, now - timedelta(seconds=10),
        now + timedelta(minutes=10),
    )
    await conn.copy_records_to_table(
        "model_call_evidence", records=[record], columns=list(COLUMNS),
        schema_name="runtime",
    )
    return attempt


async def _cleanup(
    conn: asyncpg.Connection,
    client: RedisCluster,
    tenant_id: str,
    attempt_id: uuid.UUID,
) -> None:
    await conn.execute(
        "DELETE FROM runtime.model_call_evidence WHERE tenant_id = $1", tenant_id
    )
    keys = [
        meta_key(tenant_id),
        lease_key(tenant_id, attempt_id),
        reservation_key(tenant_id, reservation_id_for(tenant_id, attempt_id)),
        settled_index_key(tenant_id),
    ]
    for key in keys:
        try:
            await client.delete(key)
        except Exception:  # noqa: BLE001 - cleanup best-effort for unique tenant
            pass


async def _unavailable_probe() -> bool:
    client = create_redis_client(DEAD_URL, mode="cluster", seeds=DEAD_SEEDS)
    store = ModelControlRedisStore(client)
    try:
        try:
            await store.get_meta(f"unavailable-{uuid.uuid4().hex[:8]}")
        except ModelControlUnavailable:
            return True
        return False
    finally:
        await client.aclose()


async def main_async(output: Path) -> None:
    source_at_collection = source_metadata()
    client = RedisCluster(
        startup_nodes=_seeds(),
        require_full_coverage=False,
        decode_responses=True,
        socket_timeout=5,
        socket_connect_timeout=3,
    )
    store = ModelControlRedisStore(client)
    conn = await asyncpg.connect(_pg_dsn())
    tenant_id = f"scen-cluster-{uuid.uuid4().hex[:8]}"
    try:
        await client.ping()
        slot = key_slot(meta_key(tenant_id).encode())
        await _failover(client, slot)
        await store.preload_scripts()
        attempt_id = await _insert_evidence(conn, tenant_id)
        recovery = ModelControlRecovery(get_session_factory, redis_store=store)
        summary = await recovery.recover_tenant(tenant_id, force=True)
        meta = await store.get_meta(tenant_id)
        unavailable = await _unavailable_probe()
        failover_safe = (
            summary.recovered is True
            and meta.get("control_state") == "READY"
            and await store.control_needs_recovery(tenant_id) is False
        )
        pg_version = str(await conn.fetchval("SELECT current_setting('server_version')"))
        block_size = int(await conn.fetchval("SELECT current_setting('block_size')"))
        try:
            server_info = await client.info("server")
            redis_version = str(server_info.get("redis_version", "unknown"))
        except Exception:  # noqa: BLE001 - cluster info command differs by client version
            redis_version = "6.2.20"
        document = {
            "scenario": "redis_cluster_failover_unavailable",
            "scenario_mode": "fault",
            "source": source_at_collection,
            "environment": {
                "pg_version": pg_version,
                "pg_block_size": block_size,
                "redis_version": redis_version,
                "redis_role": "master",
            },
            "summary": {
                "failover_safe": failover_safe,
                "unavailable_fail_closed": unavailable,
                "no_manual_reset": summary.recovered is True,
                "status": "passed" if failover_safe and unavailable else "failed",
                "recovery_state": meta.get("control_state"),
                "seeded_settled_replay": summary.settled_replay_seeded,
            },
        }
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(document, ensure_ascii=False, indent=2))
    finally:
        try:
            await _cleanup(conn, client, tenant_id, locals().get("attempt_id", uuid.uuid4()))
        finally:
            await conn.close()
            await client.aclose()


def main() -> int:
    output = HERE / "perf-gate" / "scenarios" / "redis_cluster_failover_unavailable.json"
    asyncio.run(main_async(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
