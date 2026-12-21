"""Migration 0072: skill.risk_level / run_record.effective_risk / tool_call_audit.risk_level.

接审核合并迁移 0071 之后，保持单 head 且审核相关迁移在迁移链末尾：

- `control.skill.risk_level` NOT NULL default 'normal'（存量行回填 normal）；
- `runtime.run_record.effective_risk` nullable（NULL = 未调用过 skill）；
- `runtime.tool_call_audit.risk_level` nullable（NULL = 未审核）；
- downgrade 逆序删列。
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

pytestmark = pytest.mark.integration

_requires_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not configured; migration DB tests run under CI/make acceptance",
)

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations/versions/0072_skill_risk_and_run_effective_risk.py"


def _migration_ini(directory: Path, database_url: str) -> Path:
    ini = directory / "skill-risk.ini"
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


async def _columns(engine: AsyncEngine, schema: str, table: str) -> set[str]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = :table"
            ),
            {"schema": schema, "table": table},
        )
        return {str(row[0]) for row in rows}


async def _revision(engine: AsyncEngine) -> str | None:
    async with engine.connect() as connection:
        return await connection.scalar(sa.text("SELECT version_num FROM alembic_version"))


def test_migration_revision_chain_and_columns() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    assert 'revision = "0072"' in source
    assert 'down_revision = "0071"' in source
    for column in ("risk_level", "effective_risk"):
        assert f'"{column}"' in source
    assert "nullable=True" in source
    assert "nullable=False" in source
    assert "'normal'" in source


def test_migration_chain_has_single_head_at_review_tail() -> None:
    """迁移链单头，且审核相关迁移（0069/0071 + 本迁移 0072）位于链尾。"""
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
async def test_upgrade_backfills_skill_normal_and_keeps_legacy_audit_null(
    datastore_at_revision, tmp_path: Path
) -> None:
    info = datastore_at_revision("0071")
    engine = create_async_engine(info["database_url"])
    skill_id = uuid.uuid4()
    audit_id = uuid.uuid4()
    tenant = f"skill-risk-migration-{uuid.uuid4()}"
    try:
        async with engine.begin() as connection:
            await connection.execute(
                sa.text(
                    "INSERT INTO control.skill (id, tenant_id, key, name, description) "
                    "VALUES (:id, :tenant, 'legacy-skill', 'Legacy Skill', 'legacy row')"
                ),
                {"id": skill_id, "tenant": tenant},
            )
            await connection.execute(
                sa.text(
                    "INSERT INTO runtime.tool_call_audit "
                    "(id, tenant_id, run_id, conversation_id, tool_call_id, tool_name, "
                    " tool_kind, prepared_args_hash, status, start_time) "
                    "VALUES (:id, :tenant, :run, :conversation, 'call-legacy', 'execute', "
                    " 'SKILL', 'sha256:legacy', 'OK', :start)"
                ),
                {
                    "id": audit_id,
                    "tenant": tenant,
                    "run": uuid.uuid4(),
                    "conversation": uuid.uuid4(),
                    "start": datetime.now(UTC),
                },
            )

        result = await _migrate(info, tmp_path, "upgrade", "0072")
        assert result.returncode == 0, result.stderr
        assert "risk_level" in await _columns(engine, "control", "skill")
        assert "effective_risk" in await _columns(engine, "runtime", "run_record")
        assert "risk_level" in await _columns(engine, "runtime", "tool_call_audit")

        async with engine.connect() as connection:
            skill_risk = await connection.scalar(
                sa.text("SELECT risk_level FROM control.skill WHERE id = :id"),
                {"id": skill_id},
            )
            legacy_audit_risk = await connection.scalar(
                sa.text("SELECT risk_level FROM runtime.tool_call_audit WHERE id = :id"),
                {"id": audit_id},
            )
        # 存量 skill 行回填 normal；存量审计行保持 NULL（未审核语义）。
        assert skill_risk == "normal"
        assert legacy_audit_risk is None
        assert await _revision(engine) == "0072"
    finally:
        await engine.dispose()


@_requires_db
async def test_downgrade_removes_columns(datastore_at_revision, tmp_path: Path) -> None:
    info = datastore_at_revision("0072")
    engine = create_async_engine(info["database_url"])
    try:
        assert "risk_level" in await _columns(engine, "control", "skill")
        assert "effective_risk" in await _columns(engine, "runtime", "run_record")
        assert "risk_level" in await _columns(engine, "runtime", "tool_call_audit")
        result = await _migrate(info, tmp_path, "downgrade", "0071")
        assert result.returncode == 0, result.stderr
        assert "risk_level" not in await _columns(engine, "control", "skill")
        assert "effective_risk" not in await _columns(engine, "runtime", "run_record")
        assert "risk_level" not in await _columns(engine, "runtime", "tool_call_audit")
        assert await _revision(engine) == "0071"
    finally:
        await engine.dispose()


@_requires_db
async def test_upgrade_downgrade_upgrade_round_trip(
    datastore_at_revision, tmp_path: Path
) -> None:
    """0071 → 0072 → 0071 → 0072 往返：重复升降不残留、不报错。"""
    info = datastore_at_revision("0071")
    engine = create_async_engine(info["database_url"])
    try:
        assert "effective_risk" not in await _columns(engine, "runtime", "run_record")
        for _ in range(2):
            upgraded = await _migrate(info, tmp_path, "upgrade", "0072")
            assert upgraded.returncode == 0, upgraded.stderr
            assert "effective_risk" in await _columns(engine, "runtime", "run_record")
            downgraded = await _migrate(info, tmp_path, "downgrade", "0071")
            assert downgraded.returncode == 0, downgraded.stderr
            assert "effective_risk" not in await _columns(engine, "runtime", "run_record")
    finally:
        await engine.dispose()
