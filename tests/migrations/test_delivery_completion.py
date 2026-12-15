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
        assert await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns"
            " WHERE table_schema='task' AND table_name='task_delivery'"
            " AND column_name='superseded_at'"
        ) == 1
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
            "SELECT count(*) FROM information_schema.columns"
            " WHERE table_schema='task' AND table_name='task_delivery'"
            " AND column_name='superseded_at'"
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
    assert "superseded_at" in source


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
        assert first.backfilled_superseded == 0
        outbox = await conn.fetchrow(
            "SELECT status, message_key, payload_json FROM task.message_outbox"
            " WHERE tenant_id=$1 AND task_id=$2",
            tenant,
            execution_id,
        )
        assert outbox["status"] == "PREPARING"
        assert outbox["message_key"] == f"execution:{execution_id}:final"
        assert json.loads(outbox["payload_json"]) == {}
        legacy = await conn.fetchrow(
            "SELECT status, superseded_at FROM task.task_delivery"
            " WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            execution_id,
        )
        assert legacy["status"] == "CANCELLED"
        assert legacy["superseded_at"] is not None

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


async def _prepare_mixed_legacy_matrix(
    datastore_at_revision, tmp_path: Path
) -> tuple[dict, str, dict[str, object]]:
    from muad_contracts import DeliveryRouteInput, delivery_target_key

    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0068")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    tenant = "tenant-legacy-matrix"
    conn = await asyncpg.connect(dsn)
    try:
        delivered = await _execution(conn, tenant)
        delivered_route = await _route(conn, tenant, "delivered")
        await _delivery(conn, tenant, delivered, delivered_route, status="SENT")

        failed = await _execution(conn, tenant)
        failed_route = await _route(conn, tenant, "failed")
        await _delivery(conn, tenant, failed, failed_route, status="FAILED")

        pending = await _execution(conn, tenant)
        pending_route = await _route(conn, tenant, "pending")
        await _delivery(conn, tenant, pending, pending_route, status="PENDING")

        unknown_outbox = await _execution(conn, tenant)
        unknown_outbox_route = await _route(conn, tenant, "outbox")
        await _delivery(conn, tenant, unknown_outbox, unknown_outbox_route, status="PENDING")

        unknown_runtime = await _execution(conn, tenant)
        unknown_runtime_route = await _route(conn, tenant, "runtime")
        await _delivery(conn, tenant, unknown_runtime, unknown_runtime_route, status="PENDING")

        silent = await _execution(conn, tenant)
        await conn.execute(
            "UPDATE task.task_execution SET result_json=$2::jsonb WHERE id=$1",
            silent,
            json.dumps({"result_status": "no_change"}),
        )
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

    def target(suffix: str) -> str:
        route = DeliveryRouteInput.model_validate(
            {"channel": "WECOM", "bot_id": f"bot-{suffix}", "external_user_id": f"ext-{suffix}"}
        )
        return delivery_target_key(route)

    outbox_key = f"execution:{unknown_outbox}:final"
    runtime_key = f"execution:{unknown_runtime}:final"
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO task.message_outbox"
            " (id, tenant_id, task_id, message_key, kind, target_key, status, attempts)"
            " VALUES ($1,$2,$3,$4,'TASK_RESULT',$5,'APPLIED',1)",
            uuid.uuid4(),
            tenant,
            unknown_outbox,
            outbox_key,
            target("outbox"),
        )
        await conn.execute(
            "INSERT INTO runtime.message_delivery"
            " (id, tenant_id, owner_type, owner_id, message_key, kind, target_key, status)"
            " VALUES ($1,$2,'TASK',$3,$4,'TASK_RESULT',$5,'UNKNOWN')",
            uuid.uuid4(),
            tenant,
            unknown_runtime,
            runtime_key,
            target("runtime"),
        )
        first = await inventory(conn, [tenant], apply=True)
    finally:
        await conn.close()

    data: dict[str, object] = {
        "delivered": delivered,
        "failed": failed,
        "pending": pending,
        "unknown_outbox": unknown_outbox,
        "unknown_runtime": unknown_runtime,
        "silent": silent,
        "delivered_route": delivered_route,
        "failed_route": failed_route,
        "pending_route": pending_route,
        "unknown_outbox_route": unknown_outbox_route,
        "unknown_runtime_route": unknown_runtime_route,
        "outbox_key": outbox_key,
        "runtime_key": runtime_key,
        "first": first,
    }
    return info, tenant, data


@pytest.mark.asyncio
async def test_cutover_mixed_legacy_states_handoff(
    datastore_at_revision, tmp_path: Path
) -> None:
    """单侧存量矩阵：旧 schema 经 0069/cutover 只移交明确未发的一条并写显式接管标记。"""
    from scripts.delivery_cutover import inventory

    info, tenant, data = await _prepare_mixed_legacy_matrix(datastore_at_revision, tmp_path)
    delivered = data["delivered"]
    failed = data["failed"]
    pending = data["pending"]
    unknown_outbox = data["unknown_outbox"]
    unknown_runtime = data["unknown_runtime"]
    silent = data["silent"]
    outbox_key = data["outbox_key"]
    runtime_key = data["runtime_key"]
    first = data["first"]
    assert first.legacy_pending == 3
    assert first.legacy_migrated == 1
    assert first.already_handed_over == 2
    assert first.ambiguous == []

    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        statuses = {
            row["execution_id"]: row["status"]
            for row in await conn.fetch(
                "SELECT execution_id, status FROM task.task_delivery WHERE tenant_id=$1",
                tenant,
            )
        }
        assert statuses == {
            delivered: "SENT",
            failed: "FAILED",
            pending: "CANCELLED",
            unknown_outbox: "CANCELLED",
            unknown_runtime: "CANCELLED",
        }
        superseded = {
            row["execution_id"]: row["superseded_at"]
            for row in await conn.fetch(
                "SELECT execution_id, superseded_at FROM task.task_delivery"
                " WHERE tenant_id=$1",
                tenant,
            )
        }
        assert superseded[delivered] is None and superseded[failed] is None
        assert superseded[pending] is not None
        assert superseded[unknown_outbox] is not None
        assert superseded[unknown_runtime] is not None
        outbox_rows = await conn.fetch(
            "SELECT task_id, status, message_key FROM task.message_outbox WHERE tenant_id=$1",
            tenant,
        )
        assert {(row["task_id"], row["status"], row["message_key"]) for row in outbox_rows} == {
            (pending, "PREPARING", f"execution:{pending}:final"),
            (unknown_outbox, "APPLIED", outbox_key),
        }
        runtime_rows = await conn.fetch(
            "SELECT owner_id, status, message_key FROM runtime.message_delivery"
            " WHERE tenant_id=$1",
            tenant,
        )
        assert [(row["owner_id"], row["status"], row["message_key"]) for row in runtime_rows] == [
            (unknown_runtime, "UNKNOWN", runtime_key)
        ]
        routes = {
            row["id"]: row["immediate_route_id"]
            for row in await conn.fetch(
                "SELECT id, immediate_route_id FROM task.task_execution WHERE tenant_id=$1",
                tenant,
            )
        }
        assert routes == {
            delivered: data["delivered_route"],
            failed: data["failed_route"],
            pending: data["pending_route"],
            unknown_outbox: data["unknown_outbox_route"],
            unknown_runtime: data["unknown_runtime_route"],
            silent: None,
        }

        second = await inventory(conn, [tenant], apply=True)
        assert second.legacy_pending == 0 and second.legacy_migrated == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox WHERE tenant_id=$1", tenant
        ) == 2
        assert await conn.fetchval(
            "SELECT count(*) FROM runtime.message_delivery WHERE tenant_id=$1", tenant
        ) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM task.task_delivery WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            silent,
        ) == 0
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_cutover_mixed_legacy_states_read_model(
    datastore_at_revision, tmp_path: Path
) -> None:
    from muad_common.task_delivery import FINAL_MESSAGES_SQL, delivery_summary
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    info, tenant, data = await _prepare_mixed_legacy_matrix(datastore_at_revision, tmp_path)
    ids = [
        data["delivered"],
        data["failed"],
        data["pending"],
        data["unknown_outbox"],
        data["unknown_runtime"],
        data["silent"],
    ]
    engine = create_async_engine(info["database_url"])
    try:
        async with engine.connect() as sa_conn:
            result = await sa_conn.execute(
                text(FINAL_MESSAGES_SQL), {"tenant_id": tenant, "execution_ids": ids}
            )
            grouped: dict[uuid.UUID, list[dict[str, object]]] = {}
            for row in result.mappings():
                grouped.setdefault(row["id"], []).append(dict(row))
        summaries = {
            execution_id: delivery_summary(
                grouped.get(execution_id, []),
                has_outputs=any(
                    (row.get("artifact_count") or 0) > 0
                    for row in grouped.get(execution_id, [])
                ),
            ).status
            for execution_id in ids
        }
        assert summaries == {
            data["delivered"]: "DELIVERED",
            data["failed"]: "FAILED",
            data["pending"]: "PENDING",
            data["unknown_outbox"]: "UNKNOWN",
            data["unknown_runtime"]: "UNKNOWN",
            data["silent"]: "NOT_PUSHED",
        }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cutover_marks_only_same_target_cancelled_successor(
    datastore_at_revision, tmp_path: Path
) -> None:
    """旧取消行只在同 target 有后继事实时标 superseded；真实取消及跨 target 行保持可见。"""
    from muad_common.task_delivery import FINAL_MESSAGES_SQL, delivery_summary
    from muad_contracts import DeliveryRouteInput, delivery_target_key
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0068")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    tenant = "tenant-cutover-cancelled-target"
    conn = await asyncpg.connect(dsn)
    try:
        execution_id = await _execution(conn, tenant)
        matched = await _route(conn, tenant, "matched")
        cancelled = await _route(conn, tenant, "cancelled-only")
        mismatched = await _route(conn, tenant, "mismatched")
        successor_other = await _route(conn, tenant, "successor-other")
        for route_id in (matched, cancelled, mismatched):
            await _delivery(conn, tenant, execution_id, route_id, status="CANCELLED")
        await conn.execute(
            "UPDATE task.delivery_route SET status='INACTIVE' WHERE id=$1", matched
        )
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

    def target(suffix: str) -> str:
        route = DeliveryRouteInput.model_validate(
            {"channel": "WECOM", "bot_id": f"bot-{suffix}", "external_user_id": f"ext-{suffix}"}
        )
        return delivery_target_key(route)

    conn = await asyncpg.connect(dsn)
    try:
        key = f"execution:{execution_id}:final"
        for suffix in ("matched", "successor-other"):
            await conn.execute(
                "INSERT INTO task.message_outbox"
                " (id, tenant_id, task_id, message_key, kind, target_key, status, attempts)"
                " VALUES ($1,$2,$3,$4,'TASK_RESULT',$5,'APPLIED',1)",
                uuid.uuid4(),
                tenant,
                execution_id,
                key,
                target(suffix),
            )
        dry = await inventory(conn, [tenant], apply=False)
        assert dry.legacy_pending == 0 and dry.legacy_migrated == 0
        assert dry.superseded_candidates == 1 and dry.backfilled_superseded == 0
        before_write = await conn.fetch(
            "SELECT superseded_at FROM task.task_delivery WHERE tenant_id=$1",
            tenant,
        )
        assert all(row["superseded_at"] is None for row in before_write)

        report = await inventory(conn, [tenant], apply=True)
        assert report.legacy_pending == 0 and report.legacy_migrated == 0
        assert report.superseded_candidates == 1
        assert report.backfilled_superseded == 1
        rows = await conn.fetch(
            "SELECT delivery_route_id, superseded_at FROM task.task_delivery"
            " WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            execution_id,
        )
        superseded = {row["delivery_route_id"]: row["superseded_at"] is not None for row in rows}
        assert superseded == {matched: True, cancelled: False, mismatched: False}
        assert successor_other not in superseded
    finally:
        await conn.close()

    engine = create_async_engine(info["database_url"])
    try:
        async with engine.connect() as sa_conn:
            result = await sa_conn.execute(
                text(FINAL_MESSAGES_SQL),
                {"tenant_id": tenant, "execution_ids": [execution_id]},
            )
            grouped = [dict(row) for row in result.mappings()]
        summary = delivery_summary(grouped, has_outputs=False)
        assert summary.status == "MIXED"
        assert sorted(item.status for item in summary.items) == [
            "CANCELLED",
            "CANCELLED",
            "UNKNOWN",
            "UNKNOWN",
        ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cutover_backfill_uses_batched_queries(
    datastore_at_revision, tmp_path: Path
) -> None:
    from muad_contracts import DeliveryRouteInput, delivery_target_key

    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0068")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    tenant = "tenant-cutover-batched"
    conn = await asyncpg.connect(dsn)
    try:
        for index in range(3):
            execution_id = await _execution(conn, tenant)
            route_id = await _route(conn, tenant, f"batched-{index}")
            await _delivery(conn, tenant, execution_id, route_id, status="CANCELLED")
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

    class CountingConnection:
        def __init__(self, inner: asyncpg.Connection) -> None:
            self._inner = inner
            self.fetch_count = 0
            self.fetchval_count = 0
            self.execute_count = 0

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        async def fetch(self, *args, **kwargs):
            self.fetch_count += 1
            return await self._inner.fetch(*args, **kwargs)

        async def fetchval(self, *args, **kwargs):
            self.fetchval_count += 1
            return await self._inner.fetchval(*args, **kwargs)

        async def execute(self, *args, **kwargs):
            self.execute_count += 1
            return await self._inner.execute(*args, **kwargs)

    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            "SELECT d.execution_id, d.delivery_key, d.tenant_id, r.route_json"
            " FROM task.task_delivery d"
            " JOIN task.delivery_route r ON r.id=d.delivery_route_id"
            " WHERE d.tenant_id=$1",
            tenant,
        )
        for row in rows:
            raw_route = row["route_json"]
            if isinstance(raw_route, str):
                raw_route = json.loads(raw_route)
            target = delivery_target_key(DeliveryRouteInput.model_validate(raw_route))
            await conn.execute(
                "INSERT INTO task.message_outbox"
                " (id, tenant_id, task_id, message_key, kind, target_key, status, attempts)"
                " VALUES ($1,$2,$3,$4,'TASK_RESULT',$5,'APPLIED',1)",
                uuid.uuid4(),
                row["tenant_id"],
                row["execution_id"],
                row["delivery_key"],
                target,
            )
        counter = CountingConnection(conn)
        report = await inventory(counter, [tenant], apply=True)  # type: ignore[arg-type]
        assert report.backfilled_superseded == 3
        assert counter.fetchval_count == 0
        assert counter.fetch_count <= 8
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_cutover_keeps_real_legacy_cancelled_on_another_route(
    datastore_at_revision, tmp_path: Path
) -> None:
    from muad_common.task_delivery import FINAL_MESSAGES_SQL, delivery_summary
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0068")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    tenant = "tenant-cutover-multi-route"
    conn = await asyncpg.connect(dsn)
    try:
        execution_id = await _execution(conn, tenant)
        pending_route = await _route(conn, tenant, "multi-pending")
        cancelled_route = await _route(conn, tenant, "multi-cancelled")
        await _delivery(conn, tenant, execution_id, pending_route, status="PENDING")
        await _delivery(conn, tenant, execution_id, cancelled_route, status="CANCELLED")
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
        report = await inventory(conn, [tenant], apply=True)
        assert report.legacy_migrated == 1
        rows = await conn.fetch(
            "SELECT status, superseded_at FROM task.task_delivery"
            " WHERE tenant_id=$1 ORDER BY delivery_route_id",
            tenant,
        )
        assert {
            (row["status"], row["superseded_at"] is not None) for row in rows
        } == {("CANCELLED", True), ("CANCELLED", False)}
    finally:
        await conn.close()

    engine = create_async_engine(info["database_url"])
    try:
        async with engine.connect() as sa_conn:
            result = await sa_conn.execute(
                text(FINAL_MESSAGES_SQL),
                {"tenant_id": tenant, "execution_ids": [execution_id]},
            )
            grouped = [dict(row) for row in result.mappings()]
        summary = delivery_summary(grouped, has_outputs=False)
        assert summary.status == "MIXED"
        assert sorted(item.status for item in summary.items) == ["CANCELLED", "PENDING"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cutover_blocks_soft_deleted_outbox_identity_conflict(
    datastore_at_revision, tmp_path: Path
) -> None:
    from muad_contracts import DeliveryRouteInput, delivery_target_key

    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0068")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    tenant = "tenant-cutover-soft-deleted"
    conn = await asyncpg.connect(dsn)
    try:
        execution_id = await _execution(conn, tenant)
        route_id = await _route(conn, tenant, "soft-deleted")
        await _delivery(conn, tenant, execution_id, route_id, status="PENDING")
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
        target = delivery_target_key(
            DeliveryRouteInput.model_validate(
                {
                    "channel": "WECOM",
                    "bot_id": "bot-soft-deleted",
                    "external_user_id": "ext-soft-deleted",
                }
            )
        )
        await conn.execute(
            "INSERT INTO task.message_outbox"
            " (id, tenant_id, task_id, message_key, kind, target_key, status,"
            "  attempts, is_deleted)"
            " VALUES ($1,$2,$3,$4,'TASK_RESULT',$5,'CANCELLED',0,true)",
            uuid.uuid4(),
            tenant,
            execution_id,
            f"execution:{execution_id}:final",
            target,
        )
        dry = await inventory(conn, [tenant], apply=False)
        assert dry.legacy_migrated == 0
        assert any(item["reason"] == "deleted_outbox_conflict" for item in dry.ambiguous)

        report = await inventory(conn, [tenant], apply=True)
        assert report.legacy_migrated == 0
        assert any(item["reason"] == "deleted_outbox_conflict" for item in report.ambiguous)
        legacy = await conn.fetchrow(
            "SELECT status, superseded_at FROM task.task_delivery"
            " WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            execution_id,
        )
        assert legacy["status"] == "PENDING"
        assert legacy["superseded_at"] is None
        assert await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox"
            " WHERE tenant_id=$1 AND task_id=$2 AND NOT is_deleted",
            tenant,
            execution_id,
        ) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox WHERE tenant_id=$1 AND task_id=$2",
            tenant,
            execution_id,
        ) == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_cutover_batches_pending_handover_transactions_and_statements(
    datastore_at_revision, tmp_path: Path
) -> None:
    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0068")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    tenant = "tenant-cutover-batch-pending"
    conn = await asyncpg.connect(dsn)
    try:
        for index in range(6):
            execution_id = await _execution(conn, tenant)
            route_id = await _route(conn, tenant, f"pending-batch-{index}")
            await _delivery(conn, tenant, execution_id, route_id, status="PENDING")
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

    class CountingConnection:
        def __init__(self, inner: asyncpg.Connection) -> None:
            self._inner = inner
            self.fetch_count = 0
            self.fetchval_count = 0
            self.execute_count = 0
            self.transaction_count = 0

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def transaction(self, *args, **kwargs):
            self.transaction_count += 1
            return self._inner.transaction(*args, **kwargs)

        async def fetch(self, *args, **kwargs):
            self.fetch_count += 1
            return await self._inner.fetch(*args, **kwargs)

        async def fetchval(self, *args, **kwargs):
            self.fetchval_count += 1
            return await self._inner.fetchval(*args, **kwargs)

        async def execute(self, *args, **kwargs):
            self.execute_count += 1
            return await self._inner.execute(*args, **kwargs)

    conn = await asyncpg.connect(dsn)
    try:
        counter = CountingConnection(conn)
        report = await inventory(counter, [tenant], apply=True)  # type: ignore[arg-type]
        assert report.legacy_migrated == 6
        assert report.ambiguous == []
        assert counter.transaction_count <= 2
        assert counter.fetch_count + counter.execute_count <= 12
        assert await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox"
            " WHERE tenant_id=$1 AND NOT is_deleted AND status='PREPARING'",
            tenant,
        ) == 6
        assert await conn.fetchval(
            "SELECT count(*) FROM task.task_delivery"
            " WHERE tenant_id=$1 AND status='CANCELLED' AND superseded_at IS NOT NULL",
            tenant,
        ) == 6
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_cutover_blocks_legacy_rows_with_historical_attempt_facts(
    datastore_at_revision, tmp_path: Path
) -> None:
    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0068")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    tenant = "tenant-cutover-history"
    conn = await asyncpg.connect(dsn)
    try:
        timeout_execution = await _execution(conn, tenant)
        timeout_route = await _route(conn, tenant, "history-timeout")
        await _delivery(conn, tenant, timeout_execution, timeout_route)
        timeout_delivery = await conn.fetchval(
            "SELECT id FROM task.task_delivery WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            timeout_execution,
        )
        await conn.execute(
            "UPDATE task.task_delivery SET attempt_count=1, last_error_code='ACK_TIMEOUT'"
            " WHERE id=$1",
            timeout_delivery,
        )
        await conn.execute(
            "INSERT INTO task.task_delivery_attempt"
            " (id, tenant_id, delivery_id, attempt_no, status, error_code, started_at, finished_at)"
            " VALUES ($1,$2,$3,1,'FAILED','ACK_TIMEOUT',now(),now())",
            uuid.uuid4(),
            tenant,
            timeout_delivery,
        )

        unfinished_execution = await _execution(conn, tenant)
        unfinished_route = await _route(conn, tenant, "history-unfinished")
        await _delivery(conn, tenant, unfinished_execution, unfinished_route)
        unfinished_delivery = await conn.fetchval(
            "SELECT id FROM task.task_delivery WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            unfinished_execution,
        )
        await conn.execute(
            "UPDATE task.task_delivery SET attempt_count=1, lease_owner='old-worker',"
            " lease_until=now() + interval '5 minutes' WHERE id=$1",
            unfinished_delivery,
        )
        await conn.execute(
            "INSERT INTO task.task_delivery_attempt"
            " (id, tenant_id, delivery_id, attempt_no, status, started_at)"
            " VALUES ($1,$2,$3,1,'PENDING',now())",
            uuid.uuid4(),
            tenant,
            unfinished_delivery,
        )

        success_execution = await _execution(conn, tenant)
        success_route = await _route(conn, tenant, "history-success")
        await _delivery(conn, tenant, success_execution, success_route)
        success_delivery = await conn.fetchval(
            "SELECT id FROM task.task_delivery WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            success_execution,
        )
        await conn.execute(
            "UPDATE task.task_delivery SET attempt_count=1, sent_at=now() WHERE id=$1",
            success_delivery,
        )
        await conn.execute(
            "INSERT INTO task.task_delivery_attempt"
            " (id, tenant_id, delivery_id, attempt_no, status, started_at, finished_at)"
            " VALUES ($1,$2,$3,1,'SENT',now(),now())",
            uuid.uuid4(),
            tenant,
            success_delivery,
        )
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
        report = await inventory(conn, [tenant], apply=True)
        assert report.legacy_migrated == 0
        reasons = {item["execution_id"]: item["reason"] for item in report.ambiguous}
        assert reasons == {
            str(timeout_execution): "historical_attempt_uncertain",
            str(unfinished_execution): "unfinished_attempt",
            str(success_execution): "existing_success_evidence",
        }
        rows = await conn.fetch(
            "SELECT execution_id, status FROM task.task_delivery"
            " WHERE tenant_id=$1 AND execution_id = ANY($2::uuid[])",
            tenant,
            [timeout_execution, unfinished_execution, success_execution],
        )
        assert {row["execution_id"]: row["status"] for row in rows} == {
            timeout_execution: "PENDING",
            unfinished_execution: "PENDING",
            success_execution: "PENDING",
        }
        assert await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox WHERE tenant_id=$1", tenant
        ) == 0
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_cutover_rejects_legacy_row_changed_after_preflight(
    datastore_at_revision, tmp_path: Path
) -> None:
    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0068")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    tenant = "tenant-cutover-race"
    conn = await asyncpg.connect(dsn)
    try:
        execution_id = await _execution(conn, tenant)
        route_id = await _route(conn, tenant, "preflight-race")
        await _delivery(conn, tenant, execution_id, route_id)
        delivery_id = await conn.fetchval(
            "SELECT id FROM task.task_delivery WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            execution_id,
        )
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

    class RacingConnection:
        def __init__(self, inner: asyncpg.Connection) -> None:
            self._inner = inner
            self.raced = False

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        async def fetch(self, query: str, *args, **kwargs):
            if not self.raced and "INSERT INTO task.message_outbox" in query:
                self.raced = True
                other = await asyncpg.connect(dsn)
                try:
                    await other.execute(
                        "UPDATE task.task_delivery SET status='SENT', sent_at=now()"
                        " WHERE id=$1",
                        delivery_id,
                    )
                finally:
                    await other.close()
            return await self._inner.fetch(query, *args, **kwargs)

    conn = await asyncpg.connect(dsn)
    try:
        report = await inventory(RacingConnection(conn), [tenant], apply=True)  # type: ignore[arg-type]
        assert report.legacy_migrated == 0
        assert report.ambiguous
        assert await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox WHERE tenant_id=$1", tenant
        ) == 0
        legacy = await conn.fetchrow(
            "SELECT status FROM task.task_delivery WHERE id=$1", delivery_id
        )
        assert legacy["status"] == "SENT"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_cutover_blocks_ambiguous_legacy_rows_before_any_write(
    datastore_at_revision,
) -> None:
    from muad_contracts import DeliveryRouteInput, delivery_target_key

    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0069")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        tenant = "tenant-cutover-ambiguous"
        ambiguous_execution = await _execution(conn, tenant)
        ambiguous_route = await _route(
            conn, tenant, "ambiguous", route_json={"channel": "WECHAT"}
        )
        await _delivery(conn, tenant, ambiguous_execution, ambiguous_route)

        valid_execution = await _execution(conn, tenant)
        valid_route = await _route(conn, tenant, "valid-pending")
        await _delivery(conn, tenant, valid_execution, valid_route)

        cancelled_execution = await _execution(conn, tenant)
        cancelled_route = await _route(conn, tenant, "cancelled-candidate")
        await _delivery(conn, tenant, cancelled_execution, cancelled_route, status="CANCELLED")
        target = delivery_target_key(
            DeliveryRouteInput.model_validate(
                {
                    "channel": "WECOM",
                    "bot_id": "bot-cancelled-candidate",
                    "external_user_id": "ext-cancelled-candidate",
                }
            )
        )
        await conn.execute(
            "INSERT INTO task.message_outbox"
            " (id, tenant_id, task_id, message_key, kind, target_key, status, attempts)"
            " VALUES ($1,$2,$3,$4,'TASK_RESULT',$5,'APPLIED',1)",
            uuid.uuid4(),
            tenant,
            cancelled_execution,
            f"execution:{cancelled_execution}:final",
            target,
        )

        report = await inventory(conn, [tenant], apply=True)
        assert report.legacy_migrated == 0
        assert report.backfilled_superseded == 0
        assert report.superseded_candidates == 1
        assert report.ambiguous
        pending_rows = await conn.fetch(
            "SELECT execution_id, status, superseded_at FROM task.task_delivery"
            " WHERE tenant_id=$1 AND execution_id = ANY($2::uuid[])",
            tenant,
            [ambiguous_execution, valid_execution, cancelled_execution],
        )
        by_execution = {
            row["execution_id"]: (row["status"], row["superseded_at"]) for row in pending_rows
        }
        assert by_execution[ambiguous_execution] == ("PENDING", None)
        assert by_execution[valid_execution] == ("PENDING", None)
        assert by_execution[cancelled_execution] == ("CANCELLED", None)
        assert await conn.fetchval(
            "SELECT count(*) FROM task.message_outbox WHERE tenant_id=$1 AND task_id=$2",
            tenant,
            valid_execution,
        ) == 0
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_cutover_blocks_historical_success_with_pending_successor(
    datastore_at_revision, tmp_path: Path
) -> None:
    from muad_contracts import DeliveryRouteInput, delivery_target_key

    from scripts.delivery_cutover import inventory

    info = datastore_at_revision("0068")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    tenant = "tenant-cutover-history-active"
    conn = await asyncpg.connect(dsn)
    try:
        execution_id = await _execution(conn, tenant)
        route_id = await _route(conn, tenant, "history-active")
        await _delivery(conn, tenant, execution_id, route_id)
        delivery_id = await conn.fetchval(
            "SELECT id FROM task.task_delivery WHERE tenant_id=$1 AND execution_id=$2",
            tenant,
            execution_id,
        )
        await conn.execute(
            "UPDATE task.task_delivery SET attempt_count=1, sent_at=now() WHERE id=$1",
            delivery_id,
        )
        await conn.execute(
            "INSERT INTO task.task_delivery_attempt"
            " (id, tenant_id, delivery_id, attempt_no, status, started_at, finished_at)"
            " VALUES ($1,$2,$3,1,'SENT',now(),now())",
            uuid.uuid4(),
            tenant,
            delivery_id,
        )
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
        route = DeliveryRouteInput.model_validate(
            {"channel": "WECOM", "bot_id": "bot-history-active", "external_user_id": "ext-history-active"}
        )
        await conn.execute(
            "INSERT INTO task.message_outbox"
            " (id, tenant_id, task_id, message_key, kind, target_key, status, attempts)"
            " VALUES ($1,$2,$3,$4,'TASK_RESULT',$5,'PREPARING',0)",
            uuid.uuid4(),
            tenant,
            execution_id,
            f"execution:{execution_id}:final",
            delivery_target_key(route),
        )
        report = await inventory(conn, [tenant], apply=True)
        assert report.legacy_migrated == 0
        assert report.already_handed_over == 0
        assert any(
            item["delivery_id"] == str(delivery_id)
            and item["reason"] == "existing_success_evidence"
            for item in report.ambiguous
        )
        legacy = await conn.fetchrow(
            "SELECT status, superseded_at FROM task.task_delivery WHERE id=$1",
            delivery_id,
        )
        assert legacy["status"] == "PENDING" and legacy["superseded_at"] is None
        outbox_status = await conn.fetchval(
            "SELECT status FROM task.message_outbox"
            " WHERE tenant_id=$1 AND task_id=$2",
            tenant,
            execution_id,
        )
        assert outbox_status == "PREPARING"
    finally:
        await conn.close()
