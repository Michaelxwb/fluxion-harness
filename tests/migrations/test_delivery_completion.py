"""TASK-004: immediate-route freeze, outbox preparation states and cancelled delivery facts."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path

import asyncpg
import pytest

ROOT = Path(__file__).resolve().parents[2]


def _migrate(ini: Path, *args: str) -> None:
    completed = subprocess.run(
        [sys.executable, "migrations/db_migrate.py", "-c", str(ini), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]


async def _execution(conn: asyncpg.Connection, tenant: str) -> uuid.UUID:
    execution_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO task.task_execution"
        " (id, tenant_id, agent_id, actor_user_id, trigger_type, status, input_json,"
        "  execution_snapshot_json, snapshot_hash, idempotency_key)"
        " VALUES ($1,$2,$3,$4,'IMMEDIATE','COMPLETED','{}'::jsonb,'{}'::jsonb,$5,$6)",
        execution_id,
        tenant,
        uuid.uuid4(),
        uuid.uuid4(),
        "sha256:" + "a" * 64,
        f"migration-{execution_id}",
    )
    return execution_id


async def _route(
    conn: asyncpg.Connection,
    tenant: str,
    suffix: str,
    *,
    route_json: dict | None = None,
) -> uuid.UUID:
    route_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO task.delivery_route"
        " (id, tenant_id, channel, bot_id, platform_user_id, external_user_id, route_hash, route_json)"
        " VALUES ($1,$2,'WECOM',$3,$4,$5,$6,$7::jsonb)",
        route_id,
        tenant,
        f"bot-{suffix}",
        uuid.uuid4(),
        f"ext-{suffix}",
        f"sha256:{suffix}",
        json.dumps(
            route_json
            or {
                "channel": "WECOM",
                "bot_id": f"bot-{suffix}",
                "external_user_id": f"ext-{suffix}",
            }
        ),
    )
    return route_id


async def _delivery(
    conn: asyncpg.Connection,
    tenant: str,
    execution_id: uuid.UUID,
    route_id: uuid.UUID,
    *,
    status: str = "PENDING",
) -> None:
    await conn.execute(
        "INSERT INTO task.task_delivery"
        " (id, tenant_id, execution_id, delivery_route_id, delivery_kind, delivery_key, status)"
        " VALUES ($1,$2,$3,$4,'PUSH',$5,$6)",
        uuid.uuid4(),
        tenant,
        execution_id,
        route_id,
        f"execution:{execution_id}:final",
        status,
    )


@pytest.mark.asyncio
async def test_backfill_freezes_only_unambiguous_push_route(
    datastore_at_revision, tmp_path: Path
) -> None:
    info = datastore_at_revision("0068")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        unique = await _execution(conn, "tenant-unique")
        unique_route = await _route(conn, "tenant-unique", "unique")
        await _delivery(conn, "tenant-unique", unique, unique_route)
        cancelled = await _execution(conn, "tenant-cancelled")
        cancelled_route = await _route(conn, "tenant-cancelled", "cancelled")
        await _delivery(conn, "tenant-cancelled", cancelled, cancelled_route, status="CANCELLED")

        ambiguous = await _execution(conn, "tenant-ambiguous")
        first = await _route(conn, "tenant-ambiguous", "a")
        second = await _route(conn, "tenant-ambiguous", "b")
        await _delivery(conn, "tenant-ambiguous", ambiguous, first)
        await _delivery(conn, "tenant-ambiguous", ambiguous, second)

        empty = await _execution(conn, "tenant-empty")
    finally:
        await conn.close()

    ini = tmp_path / "alembic.ini"
    ini.write_text(
        "[alembic]\n"
        "script_location = migrations\n"
        "prepend_sys_path = .\n"
        f"sqlalchemy.url = {info['database_url']}\n",
        encoding="utf-8",
    )
    _migrate(ini, "upgrade", "0069")

    conn = await asyncpg.connect(dsn)
    try:
        values = await conn.fetch(
            "SELECT id, immediate_route_id FROM task.task_execution WHERE tenant_id = ANY($1::text[])",
            ["tenant-unique", "tenant-cancelled", "tenant-ambiguous", "tenant-empty"],
        )
        by_id = {row["id"]: row["immediate_route_id"] for row in values}
        assert by_id[unique] == unique_route
        assert by_id[cancelled] == cancelled_route
        assert by_id[ambiguous] is None
        assert by_id[empty] is None

        await conn.execute(
            "INSERT INTO task.message_outbox"
            " (id, tenant_id, task_id, message_key, kind, target_key, status)"
            " VALUES ($1,$2,$3,$4,'HUMAN_QUESTION','WECOM:target','PREPARING')",
            uuid.uuid4(),
            "tenant-unique",
            unique,
            f"human:{uuid.uuid4()}",
        )
        row = await conn.fetchrow(
            "SELECT prepare_attempts FROM task.message_outbox WHERE tenant_id = 'tenant-unique'"
        )
        assert row["prepare_attempts"] == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox WHERE status = 'PREPARING'"
        ) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox WHERE status = 'CANCELLED'"
        ) == 0

        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO task.message_outbox"
                " (id, tenant_id, task_id, message_key, kind, target_key, status)"
                " VALUES ($1,'tenant-unique',$2,'bad','WRONG','x','PENDING')",
                uuid.uuid4(),
                unique,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO runtime.message_delivery"
                " (id, tenant_id, owner_type, owner_id, message_key, kind, target_key, status)"
                " VALUES ($1,'tenant-unique','TASK',$2,'execution:x:final','TASK_RESULT','x','NOT_A_STATUS')",
                uuid.uuid4(),
                unique,
            )
        await conn.execute(
            "INSERT INTO runtime.message_delivery"
            " (id, tenant_id, owner_type, owner_id, message_key, kind, target_key, status)"
            " VALUES ($1,'tenant-unique','TASK',$2,'execution:y:final','TASK_RESULT','y','CANCELLED')",
            uuid.uuid4(),
            unique,
        )
    finally:
        await conn.close()

    _migrate(ini, "downgrade", "0068")
    conn = await asyncpg.connect(dsn)
    try:
        assert await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns"
            " WHERE table_schema='task' AND table_name='task_execution'"
            " AND column_name='immediate_route_id'"
        ) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox WHERE status = 'PREPARING'"
        ) == 1, "downgrade must not delete already persisted preparation facts"
    finally:
        await conn.close()


def test_new_outbox_states_and_index_are_in_the_migration() -> None:
    source = (ROOT / "migrations/versions/0069_delivery_completion.py").read_text(encoding="utf-8")
    assert "PREPARING" in source and "CANCELLED" in source and "UNKNOWN" in source
    assert "immediate_route_id" in source and "prepare_attempts" in source


@pytest.mark.asyncio
async def test_cutover_hands_over_only_definite_unsent_external_rows(
    datastore_at_revision,
) -> None:
    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0069")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        tenant = "tenant-cutover"
        execution_id = await _execution(conn, tenant)
        route_id = await _route(conn, tenant, "cutover")
        await _delivery(conn, tenant, execution_id, route_id)

        first = await inventory(conn, [tenant], apply=True)
        assert first.legacy_migrated == 1 and first.ambiguous == []
        outbox = await conn.fetchrow(
            "SELECT status, message_key, payload_json FROM task.message_outbox"
            " WHERE tenant_id=$1 AND task_id=$2",
            tenant,
            execution_id,
        )
        assert outbox["status"] == "PREPARING"
        assert outbox["message_key"] == f"execution:{execution_id}:final"
        assert json.loads(outbox["payload_json"]) == {}
        legacy = await conn.fetchval(
            "SELECT status FROM task.task_delivery WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            execution_id,
        )
        assert legacy == "CANCELLED"

        second = await inventory(conn, [tenant], apply=True)
        assert second.legacy_migrated == 0
        count = await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox WHERE tenant_id=$1 AND task_id=$2",
            tenant,
            execution_id,
        )
        assert count == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_cutover_blocks_ambiguous_legacy_rows(datastore_at_revision) -> None:
    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0069")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        tenant = "tenant-cutover-ambiguous"
        execution_id = await _execution(conn, tenant)
        route_id = await _route(
            conn, tenant, "ambiguous", route_json={"channel": "WECHAT"}
        )
        await _delivery(conn, tenant, execution_id, route_id)

        report = await inventory(conn, [tenant], apply=True)
        assert report.legacy_migrated == 0
        assert report.ambiguous
        legacy = await conn.fetchval(
            "SELECT status FROM task.task_delivery WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            execution_id,
        )
        assert legacy == "PENDING"
    finally:
        await conn.close()
