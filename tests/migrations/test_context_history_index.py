"""真实 PostgreSQL 上验证历史分页索引、并发替换、回退和中断恢复。"""

from __future__ import annotations

import re
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

import asyncpg
import pytest
from muad_agent_runtime.application.context_builder import HISTORY_EVENT_TYPES
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations/versions/0061_conversation_history_index.py"
HISTORY_INDEX = "ix_canonical_event_history"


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
    assert "(conversation_id, seq)" in definition
    assert _event_types(definition) == set(HISTORY_EVENT_TYPES)
    index = next(idx for idx in CanonicalEvent.__table__.indexes if idx.name == HISTORY_INDEX)
    assert index.columns.keys() == ["conversation_id", "seq"]
    assert _event_types(str(index.dialect_options["postgresql"]["where"])) == set(HISTORY_EVENT_TYPES)


def _event_types(definition: str) -> set[str]:
    assert "is_deleted = false" in definition or "is_deleted=false" in definition
    return set(re.findall(r"'([A-Z_]+)'", definition))


def test_0064_replaces_the_hot_index_concurrently_with_explicit_predicates() -> None:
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


def _migrate(tmp_path: Path, database_url: str, *args: str) -> None:
    ini = tmp_path / "alembic.ini"
    ini.write_text(
        "[alembic]\n"
        "script_location = migrations\n"
        "prepend_sys_path = .\n"
        f"sqlalchemy.url = {database_url}\n",
        encoding="utf-8",
    )

    completed = subprocess.run(
        [sys.executable, "migrations/db_migrate.py", "-c", str(ini), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]


async def _index_definition(conn: asyncpg.Connection) -> str:
    rows = await conn.fetch(
        "SELECT c.relname, i.indisvalid, i.indisready, pg_get_indexdef(i.indexrelid) AS definition "
        "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE i.indrelid = 'runtime.canonical_event'::regclass AND starts_with(c.relname, $1)",
        HISTORY_INDEX,
    )
    assert [row["relname"] for row in rows] == [HISTORY_INDEX], "必须清理 __new / __old"
    assert rows[0]["indisvalid"] and rows[0]["indisready"]
    definition = rows[0]["definition"]
    assert "(conversation_id, seq)" in definition
    return definition


async def _interrupt_replacement(conn: asyncpg.Connection, conversation: uuid.UUID) -> None:
    # 真实并发建索引失败会留下 indisvalid=false 的临时索引。
    await conn.execute(
        "INSERT INTO runtime.canonical_event (tenant_id, conversation_id, seq, event_type, payload_json) "
        "SELECT 'history-index', $1, n, coalesce(($2::text[])[n], 'RUN_STAGE'), "
        "'{}'::jsonb FROM generate_series(1, 4096) AS n",
        conversation, HISTORY_EVENT_TYPES,
    )
    await conn.execute(
        "ALTER INDEX runtime.ix_canonical_event_history RENAME TO ix_canonical_event_history__old"
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(
            "CREATE UNIQUE INDEX CONCURRENTLY ix_canonical_event_history__new "
            "ON runtime.canonical_event (conversation_id) WHERE is_deleted = false"
        )
    assert await conn.fetchval(
        "SELECT indisvalid FROM pg_index WHERE indexrelid='runtime.ix_canonical_event_history__new'::regclass"
    ) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("previous", "revision", "added"), [
    ("0063", "0064", {"HUMAN_INPUT_RESOLVED"}),
    ("0072", "0073", {"TOOL_CALL_STARTED", "CANCEL", "RUN_FAILED"}),
])
async def test_history_index_upgrade_and_downgrade_roundtrip(
    datastore_at_revision: Callable[[str], dict[str, str]], tmp_path: Path,
    previous: str, revision: str, added: set[str],
) -> None:
    url = datastore_at_revision(previous)["database_url"]
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        original = await _index_definition(conn)
        original_types = _event_types(original)
        assert "TOOL_SUBMISSION_FAILED" in original_types
        assert added.isdisjoint(original_types)
        conversation = uuid.uuid4()
        await _interrupt_replacement(conn, conversation)
        _migrate(tmp_path, url, "upgrade", revision)
        upgraded = await _index_definition(conn)
        assert _event_types(upgraded) == original_types | added
        if revision == "0073":
            await conn.execute("ANALYZE runtime.canonical_event")
            plan = await conn.fetch(
                "EXPLAIN (COSTS OFF) SELECT seq FROM runtime.canonical_event "
                "WHERE tenant_id = $1 AND conversation_id = $2 AND is_deleted = false "
                "AND event_type = ANY($3::varchar[]) ORDER BY seq DESC LIMIT 20",
                "history-index", conversation, HISTORY_EVENT_TYPES,
            )
            assert any(HISTORY_INDEX in row[0] for row in plan), plan
        _migrate(tmp_path, url, "downgrade", previous)
        assert await _index_definition(conn) == original
    finally:
        await conn.close()
