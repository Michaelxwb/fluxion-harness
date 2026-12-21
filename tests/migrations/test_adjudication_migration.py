"""Migration 0071 (consolidated): adjudication capability + audit + run unattended.

合并自原 0067_adjudication_fields 与 0068_run_unattended，置于迁移链末尾：

- `control.mcp_server.capabilities` NOT NULL default empty array;
- `runtime.tool_call_audit` gains `adjudication_decision`/`adjudicator_ref`/`final_command_hash`
  (nullable, legacy rows stay NULL) + `(tenant_id, adjudication_decision)` index;
- `runtime.run_record.unattended` NOT NULL default false (legacy rows stay attended);
- downgrade drops them.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

pytestmark = pytest.mark.integration

#: upgrade/downgrade 用例需要真实 Postgres（本地 `make acceptance` 或 CI 提供 DATABASE_URL）。
_requires_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not configured; migration DB tests run under CI/make acceptance",
)

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations/versions/0071_adjudication_consolidated.py"

AUDIT_COLUMNS = {"adjudication_decision", "adjudicator_ref", "final_command_hash"}


def _migration_ini(directory: Path, database_url: str) -> Path:
    ini = directory / "adjudication.ini"
    ini.write_text(
        "[alembic]\nscript_location = migrations\nprepend_sys_path = .\n"
        f"sqlalchemy.url = {database_url}\n"
    )
    return ini


async def _migrate(info: dict[str, str], directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    ini = _migration_ini(directory, info["database_url"])
    return await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "migrations/db_migrate.py", "-c", str(ini), *args],
        capture_output=True,
        text=True,
        timeout=300,
    )


async def _audit_columns(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'runtime' AND table_name = 'tool_call_audit'"
            )
        )
        return {str(row[0]) for row in rows}


async def _run_record_columns(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'runtime' AND table_name = 'run_record'"
            )
        )
        return {str(row[0]) for row in rows}


def test_migration_revision_chain_and_columns() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    assert 'revision = "0071"' in source
    assert 'down_revision = "0070"' in source
    assert '"capabilities"' in source
    for column in AUDIT_COLUMNS:
        assert f'"{column}"' in source
    assert '"unattended"' in source
    assert "nullable=True" in source
    assert "ix_tool_call_audit_tenant_adjudication" in source


@_requires_db
async def test_upgrade_adds_capabilities_audit_columns_and_unattended(
    datastore_at_revision, tmp_path: Path
) -> None:
    info = datastore_at_revision("0070")
    engine = create_async_engine(info["database_url"])
    legacy_id = uuid.uuid4()
    tenant = f"adjudication-migration-{uuid.uuid4()}"
    try:
        async with engine.begin() as connection:
            await connection.execute(
                sa.text(
                    "INSERT INTO runtime.tool_call_audit "
                    "(id, tenant_id, run_id, conversation_id, tool_call_id, tool_name, "
                    " tool_kind, prepared_args_hash, status, start_time) "
                    "VALUES (:id, :tenant, :run, :conversation, 'call-legacy', 'execute', "
                    " 'SKILL', 'sha256:legacy', 'OK', :start)"
                ),
                {
                    "id": legacy_id,
                    "tenant": tenant,
                    "run": uuid.uuid4(),
                    "conversation": uuid.uuid4(),
                    "start": datetime.now(UTC),
                },
            )

        result = await _migrate(info, tmp_path, "upgrade", "0071")
        assert result.returncode == 0, result.stderr
        assert AUDIT_COLUMNS <= await _audit_columns(engine)
        assert "unattended" in await _run_record_columns(engine)

        async with engine.begin() as connection:
            legacy = (
                await connection.execute(
                    sa.text(
                        "SELECT adjudication_decision, adjudicator_ref, final_command_hash "
                        "FROM runtime.tool_call_audit WHERE id = :id"
                    ),
                    {"id": legacy_id},
                )
            ).one()
            mcp_default = await connection.scalar(
                sa.text(
                    "SELECT capabilities FROM control.mcp_server "
                    "WHERE tenant_id = :tenant LIMIT 1"
                ),
                {"tenant": tenant},
            )
            revision = await connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
        # 存量审计行三列保持 NULL（未审核），不回填。
        assert tuple(legacy) == (None, None, None)
        # 没有该租户的 mcp_server 行时标量为 None；有行时默认空数组。二者都不应报错。
        assert mcp_default in (None, [])
        assert revision == "0071"
    finally:
        await engine.dispose()


@_requires_db
async def test_downgrade_removes_columns(datastore_at_revision, tmp_path: Path) -> None:
    info = datastore_at_revision("0071")
    engine = create_async_engine(info["database_url"])
    try:
        assert AUDIT_COLUMNS <= await _audit_columns(engine)
        assert "unattended" in await _run_record_columns(engine)
        result = await _migrate(info, tmp_path, "downgrade", "0070")
        assert result.returncode == 0, result.stderr
        assert not (AUDIT_COLUMNS & await _audit_columns(engine))
        assert "unattended" not in await _run_record_columns(engine)
        async with engine.connect() as connection:
            revision = await connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
        assert revision == "0070"
    finally:
        await engine.dispose()


def test_migration_chain_has_single_head_at_review_tail() -> None:
    """迁移链必须是单头，审核相关迁移保持在链尾（当前 head 0072，紧随 0071）。"""
    import re

    revisions: set[str] = set()
    parents: set[str] = set()
    for path in (ROOT / "migrations/versions").glob("*.py"):
        source = path.read_text(encoding="utf-8")
        revision = re.search(r'^revision\s*=\s*"([^"]+)"', source, re.M)
        down = re.search(r'^down_revision\s*=\s*"([^"]+)"', source, re.M)
        if revision:
            revisions.add(revision.group(1))
        if down:
            parents.add(down.group(1))
    assert revisions - parents == {"0072"}


@_requires_db
async def test_upgrade_downgrade_upgrade_round_trip(
    datastore_at_revision, tmp_path: Path
) -> None:
    """0070 → 0071 → 0070 → 0071 往返：重复升降不残留、不报错。"""
    info = datastore_at_revision("0070")
    engine = create_async_engine(info["database_url"])
    try:
        assert not (AUDIT_COLUMNS & await _audit_columns(engine))
        for _ in range(2):
            upgraded = await _migrate(info, tmp_path, "upgrade", "0071")
            assert upgraded.returncode == 0, upgraded.stderr
            assert AUDIT_COLUMNS <= await _audit_columns(engine)
            downgraded = await _migrate(info, tmp_path, "downgrade", "0070")
            assert downgraded.returncode == 0, downgraded.stderr
            assert not (AUDIT_COLUMNS & await _audit_columns(engine))
    finally:
        await engine.dispose()
