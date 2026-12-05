"""Migration 0061: history paging index exists and matches HISTORY_EVENT_TYPES."""

from __future__ import annotations

from pathlib import Path

import pytest
from muad_agent_runtime.application.context_builder import HISTORY_EVENT_TYPES
from muad_agent_runtime.infrastructure.db import get_session_factory
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations/versions/0061_conversation_history_index.py"


def test_migration_revision_chain() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    assert 'revision = "0061"' in source
    assert 'down_revision = "0060"' in source
    assert "ix_canonical_event_history" in source


@pytest.mark.asyncio
async def test_history_index_is_present_and_has_every_history_event_type() -> None:
    async with get_session_factory()() as session:
        definition = await session.scalar(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE schemaname = 'runtime' AND tablename = 'canonical_event' "
                "AND indexname = 'ix_canonical_event_history'"
            )
        )
    assert definition is not None
    assert "is_deleted = false" in definition or "is_deleted=false" in definition
    for event_type in HISTORY_EVENT_TYPES:
        assert event_type in definition, f"history index predicate missing {event_type}"


def test_0064_replaces_the_hot_index_concurrently_with_explicit_predicates() -> None:
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[2]
        / "migrations/versions/0064_human_input_resolution_index.py"
    ).read_text(encoding="utf-8")
    assert "EVENT_TYPES[:-1]" not in source, "降级不能靠切片猜谓词"
    assert "OLD_EVENT_TYPES" in source and "NEW_EVENT_TYPES" in source
    assert "TOOL_SUBMISSION_FAILED" in source, "旧谓词必须保留 TOOL_SUBMISSION_FAILED"
    assert "CONCURRENTLY" in source and "autocommit_block" in source, (
        "热表索引替换必须并发，不能阻塞事件写入"
    )
    assert "TEMP_INDEX" in source and "RENAME" in source, (
        "必须先并发建临时索引，再切换名称，避免历史索引空窗"
    )
    assert "postgresql_concurrently=True" in source, "临时索引必须并发构建"


@pytest.mark.asyncio
async def test_0064_upgrade_and_downgrade_roundtrip(datastore_at_revision, tmp_path) -> None:
    """真实迁移 0063→0064→0063：升级含 HUMAN_INPUT_RESOLVED，降级恢复旧谓词。"""
    import subprocess
    import sys

    import asyncpg

    info = datastore_at_revision("0063")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
    # 模拟上一次迁移中断：主索引已改名为 __old、临时索引是坏形状。
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            'ALTER INDEX runtime."ix_canonical_event_history" '
            'RENAME TO "ix_canonical_event_history__old"'
        )
        await conn.execute(
            'CREATE INDEX "ix_canonical_event_history__new" '
            'ON runtime.canonical_event (conversation_id) WHERE is_deleted = false'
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

    def migrate(*args: str) -> None:
        completed = subprocess.run(
            [sys.executable, "migrations/db_migrate.py", "-c", str(ini), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]

    async def index_definition() -> str:
        conn = await asyncpg.connect(dsn)
        try:
            definition = await conn.fetchval(
                "SELECT indexdef FROM pg_indexes "
                "WHERE schemaname='runtime' AND tablename='canonical_event' "
                "AND indexname='ix_canonical_event_history'"
            )
        finally:
            await conn.close()
        assert definition is not None
        return definition

    migrate("upgrade", "0064")
    upgraded = await index_definition()
    assert "HUMAN_INPUT_RESOLVED" in upgraded
    assert "TOOL_SUBMISSION_FAILED" in upgraded

    migrate("downgrade", "0063")
    downgraded = await index_definition()
    assert "HUMAN_INPUT_RESOLVED" not in downgraded
    assert "TOOL_SUBMISSION_FAILED" in downgraded
    conn = await asyncpg.connect(dsn)
    try:
        leftovers = await conn.fetch(
            "SELECT indexname FROM pg_indexes "
            "WHERE schemaname='runtime' AND tablename='canonical_event' "
            "AND indexname IN ('ix_canonical_event_history__new', "
            "'ix_canonical_event_history__old')"
        )
    finally:
        await conn.close()
    assert leftovers == [], "迁移中断留下的 __new/__old 必须清理干净"
