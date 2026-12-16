"""Merged 0070 PG schema/index migration (evidence, snapshot sharing, hot schema, legacy drop)."""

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
MIGRATION = ROOT / "migrations/versions/0070_runtime_pg_io_control_schema.py"


def _ini(tmp_path: Path, info: dict[str, str]) -> Path:
    ini = tmp_path / "runtime-pg-io.ini"
    ini.write_text(
        "[alembic]\nscript_location = migrations\nprepend_sys_path = .\n"
        f"sqlalchemy.url = {info['database_url']}\n",
        encoding="utf-8",
    )
    return ini


def _migrate(ini: Path, *args: str) -> None:
    completed = subprocess.run(
        [sys.executable, "migrations/db_migrate.py", "-c", str(ini), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]


def _evidence_row(**changes: object) -> dict[str, object]:
    now = datetime.now(UTC)
    row: dict[str, object] = {
        "id": uuid.uuid4(),
        "tenant_id": "tenant-io",
        "reservation_id": uuid.uuid4(),
        "owner_type": "RUN",
        "owner_id": uuid.uuid4(),
        "model_id": uuid.uuid4(),
        "deployment_id": uuid.uuid4(),
        "credential_id": uuid.uuid4(),
        "credential_revision": 1,
        "key_resource_id": uuid.uuid4(),
        "quota_group_id": None,
        "workload": "INTERACTIVE",
        "lease_owner": "runtime-a",
        "epoch": 1,
        "reserved_tokens": 100,
        "issued_at": now,
        "lease_until": now + timedelta(seconds=30),
        "deadline_at": now + timedelta(minutes=5),
        "state": "ACTIVE",
    }
    row.update(changes)
    return row


def _insert_sql(row: dict[str, object]) -> tuple[str, list[object]]:
    cols = list(row)
    placeholders = ", ".join(f"${i + 1}" for i in range(len(cols)))
    return (
        f"INSERT INTO runtime.model_call_evidence ({', '.join(cols)}) VALUES ({placeholders})",
        [row[col] for col in cols],
    )


async def test_0070_upgrade_adds_evidence_draft_columns_and_additive_indexes(
    datastore_at_revision, tmp_path: Path
) -> None:
    info = datastore_at_revision("0069")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    ini = _ini(tmp_path, info)
    _migrate(ini, "upgrade", "0070")
    conn = await asyncpg.connect(dsn)
    try:
        columns = await conn.fetch(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema='runtime' AND table_name='model_call_evidence'"
        )
        names = {row["column_name"] for row in columns}
        assert {
            "id", "is_deleted", "create_time", "update_time", "tenant_id",
            "reservation_id", "owner_type", "owner_id", "task_actor_user_id",
            "model_id", "deployment_id", "credential_id", "credential_revision",
            "key_resource_id", "quota_group_id", "workload", "lease_owner", "epoch",
            "reserved_tokens", "issued_at", "lease_until", "deadline_at", "state",
            "outcome", "input_tokens", "output_tokens", "settled_at", "retention_until",
        } <= names
        indexes = await conn.fetch(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname='runtime' AND tablename='model_call_evidence'"
        )
        by_name = {row["indexname"]: row["indexdef"] for row in indexes}
        assert set(by_name) == {
            "model_call_evidence_pkey",
            "ix_model_call_evidence_open",
            "ix_model_call_evidence_settled_retention",
        }
        assert "ACTIVE" in by_name["ix_model_call_evidence_open"]
        assert "UNKNOWN" in by_name["ix_model_call_evidence_open"]
        assert "retention_until" in by_name["ix_model_call_evidence_settled_retention"]
        assert "SETTLED" in by_name["ix_model_call_evidence_settled_retention"]
        assert all("lease_until" not in definition for definition in by_name.values())

        pkey = await conn.fetchval(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'runtime.model_call_evidence'::regclass AND contype = 'p'"
        )
        assert "PRIMARY KEY (id)" in str(pkey)

        draft_cols = await conn.fetch(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema='control' AND table_name='skill_draft'"
        )
        draft = {row["column_name"]: row["is_nullable"] for row in draft_cols}
        for name in (
            "test_lease_owner_token", "test_execution_id", "test_run_id", "test_lease_until"
        ):
            assert name in draft and draft[name] == "YES"

        expected_indexes = {
            "channel_upload": "ix_channel_upload_expiry",
            "channel_notification": "ix_channel_notification_retention",
            "run_record": "ix_run_record_claimable",
            "canonical_event": "ix_canonical_event_summary",
            "tool_result_inbox": "ix_tool_result_inbox_late_unmaterialized",
            "memory_consolidation_job": "ix_memory_job_claim_global",
            "user_memory": "ix_user_memory_expiry_global",
            "run_interrupt": "ix_run_interrupt_confirm_expiry_global",
            "artifact": "uq_artifact_output_registration",
        }
        for table, index_name in expected_indexes.items():
            assert await conn.fetchval(
                "SELECT to_regclass($1)::text", f'runtime."{index_name}"'
            ), f"{table}.{index_name} missing"
        artifact_def = await conn.fetchval(
            "SELECT indexdef FROM pg_indexes WHERE schemaname='runtime' "
            "AND indexname='uq_artifact_output_registration'"
        )
        assert "metadata_json ->> 'relative_path'" in artifact_def
        assert "UNIQUE" in artifact_def and "artifact_type" in artifact_def
        channel_def = await conn.fetchval(
            "SELECT indexdef FROM pg_indexes WHERE schemaname='runtime' "
            "AND indexname='ix_channel_notification_conversation'"
        )
        assert "INCLUDE (read_at)" in channel_def
        # Legacy control tables and old running lease index are removed by merged 0070.
        for table in ("model_capacity", "model_dispatch_state", "model_call_lease"):
            assert await conn.fetchval(
                "SELECT to_regclass($1)::text", f"runtime.{table}"
            ) is None
        assert await conn.fetchval(
            "SELECT to_regclass($1)::text", 'runtime."ix_conversation_tenant_user_agent_update_time"'
        ) == "runtime.ix_conversation_tenant_user_agent_update_time"
        assert await conn.fetchval(
            "SELECT to_regclass($1)::text", 'runtime."ix_run_record_running_lease_until"'
        ) is None
        assert await conn.fetchval(
            "SELECT to_regclass($1)::text", 'runtime."ix_run_record_running"'
        ) == "runtime.ix_run_record_running"
        assert await conn.fetchval(
            "SELECT to_regclass($1)::text", 'task."ix_task_execution_running"'
        ) == "task.ix_task_execution_running"
        assert await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema='task' AND table_name='task_execution' "
            "AND column_name='last_checkpoint_id'"
        ) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema='runtime' AND table_name='runtime_snapshot' "
            "AND column_name='run_id'"
        ) == 0
        assert await conn.fetchval(
            "SELECT to_regclass('runtime.uq_runtime_snapshot_tenant_content_hash')::text"
        ) == "runtime.uq_runtime_snapshot_tenant_content_hash"
    finally:
        await conn.close()

    conn = await asyncpg.connect(dsn)
    try:
        active = _evidence_row()
        sql, args = _insert_sql(active)
        await conn.execute(sql, *args)
        settled = _evidence_row(
            state="SETTLED",
            outcome="SUCCEEDED",
            input_tokens=10,
            output_tokens=2,
            settled_at=datetime.now(UTC),
            retention_until=datetime.now(UTC) + timedelta(hours=1),
        )
        sql, args = _insert_sql(settled)
        await conn.execute(sql, *args)
        bad = _evidence_row(state="BROKEN")
        sql, args = _insert_sql(bad)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(sql, *args)
        task_bad = _evidence_row(owner_type="TASK")
        sql, args = _insert_sql(task_bad)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(sql, *args)
        settled_bad = _evidence_row(state="SETTLED")
        sql, args = _insert_sql(settled_bad)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(sql, *args)
    finally:
        await conn.close()

    failed = subprocess.run(
        [sys.executable, "migrations/db_migrate.py", "-c", str(ini), "downgrade", "0069"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert failed.returncode != 0
    assert "LEGACY_MODEL_CONTROL_DROP_IS_IRREVERSIBLE" in failed.stderr
    conn = await asyncpg.connect(dsn)
    try:
        assert await conn.fetchval(
            "SELECT to_regclass('runtime.model_call_evidence')::text"
        ) == "runtime.model_call_evidence"
        draft_cols = await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='control' AND table_name='skill_draft'"
        )
        assert "test_lease_until" in {row["column_name"] for row in draft_cols}
    finally:
        await conn.close()


def test_0070_revision_chain_and_source_markers() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    assert 'revision = "0070"' in source
    assert 'down_revision = "0069"' in source
    for marker in (
        "model_call_evidence",
        "test_lease_owner_token",
        "test_execution_id",
        "uq_artifact_output_registration",
        "ix_canonical_event_summary",
        "uq_runtime_snapshot_tenant_content_hash",
        "ix_run_record_running",
        "last_checkpoint_id",
        "model_call_lease",
        "LEGACY_MODEL_CONTROL_DROP_IS_IRREVERSIBLE",
    ):
        assert marker in source


async def test_artifact_output_registration_is_database_unique(
    datastore_at_revision, tmp_path: Path
) -> None:
    info = datastore_at_revision("0069")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    ini = _ini(tmp_path, info)
    _migrate(ini, "upgrade", "0070")
    tenant, conversation, run = "tenant-io", uuid.uuid4(), uuid.uuid4()
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO runtime.conversation (id, tenant_id, user_id, agent_id) "
            "VALUES ($1,$2,$3,$4)",
            conversation, tenant, uuid.uuid4(), uuid.uuid4(),
        )
        await conn.execute(
            "INSERT INTO runtime.run_record "
            " (id, tenant_id, conversation_id, user_id, agent_id, status, input_text, trace_id) "
            "VALUES ($1,$2,$3,$4,$5,'CREATED','hello','trace-io')",
            run, tenant, conversation, uuid.uuid4(), uuid.uuid4(),
        )
        insert = (
            "INSERT INTO runtime.artifact "
            " (tenant_id, run_id, artifact_type, storage_key, media_type, size, checksum, metadata_json) "
            "VALUES ($1,$2,'OUTPUT', $3, 'text/plain', 1, 'sha256:same', $4::jsonb)"
        )
        await conn.execute(
            insert, tenant, run, "outputs/a.txt", '{"relative_path":"a.txt"}'
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                insert, tenant, run, "outputs/a-copy.txt", '{"relative_path":"a.txt"}'
            )
        await conn.execute(
            insert, tenant, run, "outputs/b.txt", '{"relative_path":"b.txt"}'
        )
        await conn.execute(
            "INSERT INTO runtime.artifact "
            " (tenant_id, run_id, artifact_type, storage_key, media_type, size, checksum, metadata_json) "
            "VALUES ($1,$2,'INPUT', $3, 'text/plain', 1, 'sha256:same', $4::jsonb)",
            tenant, run, "inputs/a.txt", '{"relative_path":"a.txt"}',
        )
    finally:
        await conn.close()
