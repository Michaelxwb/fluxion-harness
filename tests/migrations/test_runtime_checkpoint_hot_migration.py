"""TASK-015: 0072 running partial indexes/fillfactor and last_checkpoint_id removal."""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path

import asyncpg
import pytest

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


def _ini(tmp_path: Path, info: dict[str, str]) -> Path:
    ini = tmp_path / "runtime-hot.ini"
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


async def _assert_hot_schema(conn: asyncpg.Connection) -> None:
    run_indexes = {
        row["indexname"]: row["indexdef"]
        for row in await conn.fetch(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname='runtime' AND tablename='run_record'"
        )
    }
    task_indexes = {
        row["indexname"]: row["indexdef"]
        for row in await conn.fetch(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname='task' AND tablename='task_execution'"
        )
    }
    assert "ix_run_record_running_lease_until" not in run_indexes
    assert "ix_run_record_running" in run_indexes
    assert "id" in run_indexes["ix_run_record_running"]
    assert "RUNNING" in run_indexes["ix_run_record_running"]
    assert "ix_task_execution_running_lease_until" not in task_indexes
    assert "ix_task_execution_running" in task_indexes
    assert "id" in task_indexes["ix_task_execution_running"]
    assert "RUNNING" in task_indexes["ix_task_execution_running"]
    for schema, table in (("runtime", "run_record"), ("task", "task_execution")):
        reloptions = await conn.fetchval(
            "SELECT reloptions FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=$1 AND c.relname=$2",
            schema,
            table,
        )
        assert reloptions is not None and any(
            "fillfactor=80" in option for option in reloptions
        ), reloptions
    columns = {
        row["column_name"]
        for row in await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='task' AND table_name='task_execution'"
        )
    }
    assert "last_checkpoint_id" not in columns


async def test_0072_replaces_running_indexes_sets_fillfactor_and_drops_last_checkpoint_id(
    datastore_at_revision, tmp_path: Path
) -> None:
    info = datastore_at_revision("0071")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        assert await conn.fetchval(
            "SELECT to_regclass('runtime.ix_run_record_running_lease_until')::text"
        ) == "runtime.ix_run_record_running_lease_until"
        assert await conn.fetchval(
            "SELECT to_regclass('task.ix_task_execution_running_lease_until')::text"
        ) == "task.ix_task_execution_running_lease_until"
        columns = {
            row["column_name"]
            for row in await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='task' AND table_name='task_execution'"
            )
        }
        assert "last_checkpoint_id" in columns
        tenant = "hot-migration"
        conversation = uuid.uuid4()
        run_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO runtime.conversation (id, tenant_id, user_id, agent_id) VALUES ($1,$2,$3,$4)",
            conversation,
            tenant,
            uuid.uuid4(),
            uuid.uuid4(),
        )
        await conn.execute(
            "INSERT INTO runtime.run_record "
            "(id, tenant_id, conversation_id, user_id, agent_id, status, input_text, trace_id) "
            "VALUES ($1,$2,$3,$4,$5,'COMPLETED','hot','trace')",
            run_id,
            tenant,
            conversation,
            uuid.uuid4(),
            uuid.uuid4(),
        )
    finally:
        await conn.close()
    ini = _ini(tmp_path, info)
    _migrate(ini, "upgrade", "0072")
    conn = await asyncpg.connect(dsn)
    try:
        await _assert_hot_schema(conn)
        assert await conn.fetchval(
            "SELECT count(*) FROM runtime.run_record WHERE id=$1", run_id
        ) == 1
    finally:
        await conn.close()

    _migrate(ini, "downgrade", "0071")
    conn = await asyncpg.connect(dsn)
    try:
        assert await conn.fetchval(
            "SELECT to_regclass('runtime.ix_run_record_running_lease_until')::text"
        ) == "runtime.ix_run_record_running_lease_until"
        assert await conn.fetchval(
            "SELECT to_regclass('task.ix_task_execution_running_lease_until')::text"
        ) == "task.ix_task_execution_running_lease_until"
        columns = {
            row["column_name"]
            for row in await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='task' AND table_name='task_execution'"
            )
        }
        assert "last_checkpoint_id" in columns
        assert await conn.fetchval(
            "SELECT to_regclass('runtime.ix_run_record_running')"
        ) is None
    finally:
        await conn.close()
