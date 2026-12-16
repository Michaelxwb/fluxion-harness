"""TASK-004: 0071 RuntimeSnapshot sharing migration preflight, dedupe and schema."""

from __future__ import annotations

import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg
import pytest

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations/versions/0071_runtime_snapshot_sharing.py"


def _ini(tmp_path: Path, info: dict[str, str]) -> Path:
    ini = tmp_path / "runtime-snapshot.ini"
    ini.write_text(
        "[alembic]\nscript_location = migrations\nprepend_sys_path = .\n"
        f"sqlalchemy.url = {info['database_url']}\n",
        encoding="utf-8",
    )
    return ini


def _run_migration(ini: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "migrations/db_migrate.py", "-c", str(ini), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )


def _migrate(ini: Path, *args: str) -> None:
    completed = _run_migration(ini, *args)
    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]


def _snapshot_row(
    *,
    snapshot_id: uuid.UUID,
    tenant_id: str,
    run_id: uuid.UUID,
    content_hash: str,
    created: datetime,
    schema_version: int = 1,
    agent_revision: int = 1,
    policy: str = "{}",
    is_deleted: bool = False,
) -> tuple[str, list[object]]:
    sql = (
        "INSERT INTO runtime.runtime_snapshot "
        "(id, tenant_id, run_id, schema_version, agent_revision, model_revision, agent_json, "
        "model_json, skill_catalog_json, mcp_catalog_json, policy_json, prompt_template_version, "
        "content_hash, create_time, is_deleted) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb,$9::jsonb,$10::jsonb,$11::jsonb,$12,$13,$14,$15)"
    )
    return sql, [
        snapshot_id,
        tenant_id,
        run_id,
        schema_version,
        agent_revision,
        1,
        '{"key":"agent"}',
        '{"model_id":"m"}',
        "[]",
        "[]",
        policy,
        "1",
        content_hash,
        created,
        is_deleted,
    ]


def _shared_snapshot_sql(
    *,
    snapshot_id: uuid.UUID,
    tenant_id: str,
    content_hash: str,
    created: datetime,
    is_deleted: bool = False,
) -> tuple[str, list[object]]:
    sql = (
        "INSERT INTO runtime.runtime_snapshot "
        "(id, tenant_id, schema_version, agent_revision, model_revision, agent_json, "
        "model_json, skill_catalog_json, mcp_catalog_json, policy_json, prompt_template_version, "
        "content_hash, create_time, is_deleted) "
        "VALUES ($1,$2,1,1,1,$3::jsonb,$4::jsonb,$5::jsonb,$6::jsonb,$7::jsonb,$8,$9,$10,$11)"
    )
    return sql, [
        snapshot_id,
        tenant_id,
        '{"key":"agent"}',
        '{"model_id":"m"}',
        "[]",
        "[]",
        "{}",
        "1",
        content_hash,
        created,
        is_deleted,
    ]


async def _seed_reference_rows(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
) -> dict[str, object]:
    now = datetime.now(UTC)
    canonical = uuid.uuid4()
    duplicate = uuid.uuid4()
    conversation = uuid.uuid4()
    user = uuid.uuid4()
    agent = uuid.uuid4()
    await conn.execute(
        "INSERT INTO runtime.conversation (id, tenant_id, user_id, agent_id) VALUES ($1,$2,$3,$4)",
        conversation,
        tenant_id,
        user,
        agent,
    )
    content_hash = "sha256:" + "1" * 64
    for snap_id, run_id, created in (
        (canonical, uuid.uuid4(), now - timedelta(days=2)),
        (duplicate, uuid.uuid4(), now - timedelta(days=1)),
    ):
        sql, args = _snapshot_row(
            snapshot_id=snap_id,
            tenant_id=tenant_id,
            run_id=run_id,
            content_hash=content_hash,
            created=created,
        )
        await conn.execute(sql, *args)
    runs: dict[str, uuid.UUID] = {}
    for name, snap_id, deleted in (
        ("canonical", canonical, False),
        ("duplicate", duplicate, False),
        ("deleted_ref", duplicate, True),
    ):
        run_id = uuid.uuid4()
        runs[name] = run_id
        await conn.execute(
            "INSERT INTO runtime.run_record "
            "(id, tenant_id, conversation_id, user_id, agent_id, snapshot_id, status, "
            "input_text, trace_id, is_deleted) "
            "VALUES ($1,$2,$3,$4,$5,$6,'COMPLETED','fixture',$7,$8)",
            run_id,
            tenant_id,
            conversation,
            user,
            agent,
            snap_id,
            uuid.uuid4().hex,
            deleted,
        )
    continuation = uuid.uuid4()
    await conn.execute(
        "INSERT INTO runtime.run_continuation "
        "(id, tenant_id, run_id, snapshot_id, context_upto_seq, runner_state_json) "
        "VALUES ($1,$2,$3,$4,0,'{}'::jsonb)",
        continuation,
        tenant_id,
        runs["duplicate"],
        duplicate,
    )
    job = uuid.uuid4()
    await conn.execute(
        "INSERT INTO runtime.memory_consolidation_job "
        "(id, tenant_id, run_id, snapshot_id, conversation_id, user_id, through_seq, "
        "enqueued_scope_revision) VALUES ($1,$2,$3,$4,$5,$6,0,0)",
        job,
        tenant_id,
        runs["duplicate"],
        duplicate,
        conversation,
        user,
    )
    return {
        "canonical": canonical,
        "duplicate": duplicate,
        "runs": runs,
        "continuation": continuation,
        "job": job,
        "hash": content_hash,
    }


async def test_0071_dedupes_repoints_all_references_and_swaps_schema(
    datastore_at_revision, tmp_path: Path
) -> None:
    info = datastore_at_revision("0070")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        seeded = await _seed_reference_rows(conn, tenant_id="snap-migrate-a")
    finally:
        await conn.close()
    ini = _ini(tmp_path, info)
    _migrate(ini, "upgrade", "0071")
    conn = await asyncpg.connect(dsn)
    try:
        ids = [
            row["id"]
            for row in await conn.fetch("SELECT id FROM runtime.runtime_snapshot")
        ]
        assert ids == [seeded["canonical"]]
        runs = seeded["runs"]
        assert isinstance(runs, dict)
        run_rows = await conn.fetch(
            "SELECT id, snapshot_id FROM runtime.run_record WHERE tenant_id=$1",
            "snap-migrate-a",
        )
        assert {str(row["id"]) for row in run_rows} == {str(run_id) for run_id in runs.values()}
        assert {row["snapshot_id"] for row in run_rows} == {seeded["canonical"]}
        assert await conn.fetchval(
            "SELECT snapshot_id FROM runtime.run_continuation WHERE id=$1",
            seeded["continuation"],
        ) == seeded["canonical"]
        assert await conn.fetchval(
            "SELECT snapshot_id FROM runtime.memory_consolidation_job WHERE id=$1",
            seeded["job"],
        ) == seeded["canonical"]

        columns = {
            row["column_name"]
            for row in await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='runtime' AND table_name='runtime_snapshot'"
            )
        }
        assert "run_id" not in columns
        indexes = {
            row["indexname"]: row["indexdef"]
            for row in await conn.fetch(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname='runtime' AND tablename='runtime_snapshot'"
            )
        }
        assert "uq_runtime_snapshot_run_id" not in indexes
        assert "ix_runtime_snapshot_content_hash" not in indexes
        unique = indexes["uq_runtime_snapshot_tenant_content_hash"]
        assert "UNIQUE" in unique and "tenant_id" in unique and "content_hash" in unique
        assert "is_deleted = false" in unique
        for name in (
            "ix_run_record_snapshot_id",
            "ix_run_continuation_snapshot_id",
            "ix_memory_job_snapshot_id",
        ):
            assert await conn.fetchval("SELECT to_regclass($1)::text", f'runtime."{name}"')

        with pytest.raises(asyncpg.UniqueViolationError):
            sql, args = _shared_snapshot_sql(
                snapshot_id=uuid.uuid4(),
                tenant_id="snap-migrate-a",
                content_hash=str(seeded["hash"]),
                created=datetime.now(UTC),
            )
            await conn.execute(sql, *args)
        # Partial unique allows soft-deleted rows and other tenants with the same hash.
        sql, args = _shared_snapshot_sql(
            snapshot_id=uuid.uuid4(),
            tenant_id="snap-migrate-a",
            content_hash=str(seeded["hash"]),
            created=datetime.now(UTC),
            is_deleted=True,
        )
        await conn.execute(sql, *args)
        sql, args = _shared_snapshot_sql(
            snapshot_id=uuid.uuid4(),
            tenant_id="snap-migrate-b",
            content_hash=str(seeded["hash"]),
            created=datetime.now(UTC),
        )
        await conn.execute(sql, *args)
    finally:
        await conn.close()

    _migrate(ini, "downgrade", "0070")
    conn = await asyncpg.connect(dsn)
    try:
        columns = {
            row["column_name"]
            for row in await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='runtime' AND table_name='runtime_snapshot'"
            )
        }
        assert "run_id" in columns
        assert await conn.fetchval(
            "SELECT to_regclass('runtime.uq_runtime_snapshot_tenant_content_hash')"
        ) is None
        assert await conn.fetchval(
            "SELECT to_regclass('runtime.uq_runtime_snapshot_run_id')::text"
        ) == "runtime.uq_runtime_snapshot_run_id"
    finally:
        await conn.close()


async def test_0071_preflight_conflict_aborts_without_changes(
    datastore_at_revision, tmp_path: Path
) -> None:
    info = datastore_at_revision("0070")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        tenant = "snap-conflict"
        content_hash = "sha256:" + "2" * 64
        for index, schema_version in enumerate((1, 2)):
            sql, args = _snapshot_row(
                snapshot_id=uuid.uuid4(),
                tenant_id=tenant,
                run_id=uuid.uuid4(),
                content_hash=content_hash,
                created=datetime.now(UTC) - timedelta(days=index),
                schema_version=schema_version,
            )
            await conn.execute(sql, *args)
    finally:
        await conn.close()
    ini = _ini(tmp_path, info)
    completed = _run_migration(ini, "upgrade", "0071")
    assert completed.returncode != 0
    assert "runtime_snapshot preflight conflict" in completed.stderr
    assert "schema_version" in completed.stderr
    conn = await asyncpg.connect(dsn)
    try:
        assert await conn.fetchval(
            "SELECT count(*) FROM runtime.runtime_snapshot WHERE tenant_id=$1", "snap-conflict"
        ) == 2
        columns = {
            row["column_name"]
            for row in await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='runtime' AND table_name='runtime_snapshot'"
            )
        }
        assert "run_id" in columns
        assert await conn.fetchval(
            "SELECT to_regclass('runtime.uq_runtime_snapshot_tenant_content_hash')"
        ) is None
    finally:
        await conn.close()


async def test_0071_works_on_empty_table(datastore_at_revision, tmp_path: Path) -> None:
    info = datastore_at_revision("0070")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    ini = _ini(tmp_path, info)
    _migrate(ini, "upgrade", "0071")
    conn = await asyncpg.connect(dsn)
    try:
        assert await conn.fetchval("SELECT count(*) FROM runtime.runtime_snapshot") == 0
        assert await conn.fetchval(
            "SELECT to_regclass('runtime.uq_runtime_snapshot_tenant_content_hash')::text"
        ) == "runtime.uq_runtime_snapshot_tenant_content_hash"
    finally:
        await conn.close()
