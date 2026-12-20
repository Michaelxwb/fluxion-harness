"""TASK-007: historical 0022 legacy schema and latest evidence/legacy-removal parity."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.async_tool_datastores import migration_head

pytestmark = pytest.mark.integration
LEGACY_TABLES = ("model_capacity", "model_dispatch_state", "model_call_lease")
STANDARD = {"id", "is_deleted", "create_time", "update_time", "tenant_id"}


def _runtime_models() -> Any:
    return import_module("muad_agent_runtime.infrastructure.models.runtime")


async def _migrate(
    info: dict[str, str], tmp_path: Path, *, direction: str, target: str
) -> subprocess.CompletedProcess[str]:
    ini = tmp_path / "capacity.ini"
    ini.write_text(
        "[alembic]\nscript_location = migrations\nprepend_sys_path = .\n"
        f"sqlalchemy.url = {info['database_url']}\n"
    )
    return await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "migrations/db_migrate.py", "-c", str(ini), direction, target],
        capture_output=True,
        text=True,
        timeout=180,
    )


def _lease_values(**changes: object) -> dict[str, object]:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "tenant_id": "b210",
        "call_attempt_id": uuid.uuid4(),
        "probe_id": uuid.uuid4(),
        "deployment_id": uuid.uuid4(),
        "credential_id": uuid.uuid4(),
        "key_resource_id": uuid.uuid4(),
        "credential_revision": 3,
        "workload": "PROBE",
        "lease_owner": "probe-1",
        "epoch": 1,
        "lease_until": datetime.now(UTC) + timedelta(seconds=60),
        "reserved_tokens": 128,
        "state": "ACTIVE",
    }
    values.update(changes)
    return values


async def _insert_raw(connection: sa.AsyncConnection, table: str, values: dict[str, object]) -> None:
    cols = list(values)
    params = {f"p{i}": values[col] for i, col in enumerate(cols)}
    placeholders = ", ".join(f":p{i}" for i in range(len(cols)))
    await connection.execute(
        sa.text(f"INSERT INTO runtime.{table} ({', '.join(cols)}) VALUES ({placeholders})"),
        params,
    )


async def test_0022_legacy_schema_raw_fixture_constraints_and_backup_downgrade(
    datastore_at_revision: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    info = datastore_at_revision("0022")
    engine = create_async_engine(info["database_url"])
    try:
        async with engine.begin() as connection:
            tables = await connection.run_sync(lambda sync: set(sa.inspect(sync).get_table_names("runtime")))
            assert set(LEGACY_TABLES) <= tables
            columns = {
                name: {c["name"] for c in await connection.run_sync(
                    lambda sync, n=name: sa.inspect(sync).get_columns(n, "runtime")
                )}
                for name in LEGACY_TABLES
            }
            assert all(STANDARD <= columns[name] for name in LEGACY_TABLES)
            assert "lease_until" in columns["model_call_lease"]
            assert "reserved_tokens" in columns["model_capacity"]
            assert "dispatch_count" in columns["model_dispatch_state"]

            resource_id = uuid.uuid4()
            await _insert_raw(
                connection,
                "model_capacity",
                {
                    "id": uuid.uuid4(), "tenant_id": "b210", "resource_type": "KEY",
                    "resource_id": resource_id,
                },
            )
            with pytest.raises(IntegrityError):
                async with connection.begin_nested():
                    await _insert_raw(
                        connection,
                        "model_capacity",
                        {
                            "id": uuid.uuid4(), "tenant_id": "b210", "resource_type": "KEY",
                            "resource_id": resource_id,
                        },
                    )
            lease = _lease_values()
            await _insert_raw(connection, "model_call_lease", lease)
            with pytest.raises(IntegrityError):
                async with connection.begin_nested():
                    await _insert_raw(
                        connection,
                        "model_call_lease",
                        {**lease, "id": uuid.uuid4()},
                    )
            with pytest.raises(IntegrityError):
                async with connection.begin_nested():
                    await _insert_raw(
                        connection,
                        "model_call_lease",
                        _lease_values(state="BROKEN"),
                    )
            index = next(
                item for item in await connection.run_sync(
                    lambda sync: sa.inspect(sync).get_indexes("model_call_lease", "runtime")
                ) if item["name"] == "ix_model_call_lease_active"
            )
            predicate = str(index["dialect_options"]["postgresql_where"])
            assert "ACTIVE" in predicate and "UNKNOWN" in predicate
    finally:
        await engine.dispose()

    # Historical rollback protection: populated 0022 refuses downgrade to 0021.
    rejected = await _migrate(info, tmp_path, direction="downgrade", target="0021")
    assert rejected.returncode != 0
    assert "MODEL_CAPACITY_DOWNGRADE_REQUIRES_BACKUP" in rejected.stderr
    engine = create_async_engine(info["database_url"])
    try:
        async with engine.connect() as connection:
            assert (await connection.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == "0022"
            assert (await connection.execute(sa.text("SELECT count(*) FROM runtime.model_call_lease"))).scalar_one() == 1
    finally:
        await engine.dispose()


async def test_0022_downgrade_on_empty_tables_returns_to_0021_and_upgrades_head(
    datastore_at_revision: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    info = datastore_at_revision("0022")
    result = await _migrate(info, tmp_path, direction="downgrade", target="0021")
    assert result.returncode == 0, result.stderr
    engine = create_async_engine(info["database_url"])
    try:
        async with engine.connect() as connection:
            assert (await connection.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == "0021"
            tables = await connection.run_sync(lambda sync: set(sa.inspect(sync).get_table_names("runtime")))
            assert not (set(LEGACY_TABLES) & tables)
    finally:
        await engine.dispose()
    upgrade = await _migrate(info, tmp_path, direction="upgrade", target="head")
    assert upgrade.returncode == 0, upgrade.stderr


async def test_head_schema_has_evidence_and_draft_but_no_legacy_tables_or_orm(
    datastore_at_revision: Callable[[str], dict[str, str]],
) -> None:
    info = datastore_at_revision(migration_head())
    engine = create_async_engine(info["database_url"])
    try:
        async with engine.connect() as connection:
            for table in LEGACY_TABLES:
                assert await connection.scalar(
                    sa.text("SELECT to_regclass(:name)::text"), {"name": f"runtime.{table}"}
                ) is None
            evidence_columns = {
                row[0]
                for row in await connection.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_schema='runtime' AND table_name='model_call_evidence'"
                    )
                )
            }
            assert {
                "id", "tenant_id", "reservation_id", "owner_type", "owner_id",
                "task_actor_user_id", "model_id", "deployment_id", "credential_id",
                "credential_revision", "key_resource_id", "quota_group_id", "workload",
                "lease_owner", "epoch", "reserved_tokens", "issued_at", "lease_until",
                "deadline_at", "state", "outcome", "input_tokens", "output_tokens",
                "settled_at", "retention_until",
            } <= evidence_columns
            evidence_indexes = {
                row[0]
                for row in await connection.execute(
                    sa.text(
                        "SELECT indexname FROM pg_indexes WHERE schemaname='runtime'"
                        " AND tablename='model_call_evidence'"
                    )
                )
            }
            assert evidence_indexes == {
                "model_call_evidence_pkey",
                "ix_model_call_evidence_open",
                "ix_model_call_evidence_settled_retention",
            }
            draft_columns = {
                row[0]
                for row in await connection.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_schema='control' AND table_name='skill_draft'"
                    )
                )
            }
            assert {
                "test_lease_owner_token", "test_execution_id", "test_run_id", "test_lease_until"
            } <= draft_columns
            for table in ("runtime.run_record", "task.task_execution"):
                index = await connection.scalar(
                    sa.text(
                        "SELECT indexdef FROM pg_indexes WHERE schemaname = :schema"
                        " AND tablename = :table AND indexname LIKE 'ix_%_running'"
                    ),
                    {"schema": table.split(".")[0], "table": table.split(".")[1]},
                )
                assert index is not None and "RUNNING" in str(index) and "(id)" in str(index)
    finally:
        await engine.dispose()

    models = _runtime_models()
    for legacy in ("ModelCapacity", "ModelDispatchState", "ModelCallLease"):
        assert not hasattr(models, legacy)
    assert hasattr(models, "ModelCallEvidence")
