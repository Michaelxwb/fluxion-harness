"""ASSISTANT deliveries survive upgrades and rollbacks of the kind and lookup index."""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path

import asyncpg
import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_0065_keeps_the_widened_kind_check_on_downgrade() -> None:
    """回滚不能删记录、也不能改 kind：旧泵把未知 kind 当纯文本发送。"""
    source = (
        ROOT / "migrations/versions/0065_message_delivery_assistant_kind.py"
    ).read_text(encoding="utf-8")
    assert "'ASSISTANT'" in source
    assert "def downgrade" in source
    assert "DELETE" not in source and "UPDATE" not in source, "降级不得改写投递记录"


@pytest.mark.asyncio
async def test_upgrade_insert_and_downgrade_preserves_assistant_rows(
    datastore_at_revision, tmp_path
) -> None:
    """插入 ASSISTANT 投递后建索引，再回滚两个迁移，记录原样保留。"""
    info = datastore_at_revision("0064")
    dsn = info["database_url"].replace("postgresql+asyncpg://", "postgresql://")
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

    migrate("upgrade", "0065")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO runtime.message_delivery"
            " (tenant_id, owner_type, owner_id, message_key, kind, target_key)"
            " VALUES ($1, 'RUN', $2, $3, 'ASSISTANT', $4)",
            "tenant-assistant-rollback",
            uuid.uuid4(),
            "run:roundtrip:message:preview",
            "WECOM:roundtrip",
        )
    finally:
        await conn.close()

    migrate("upgrade", "0066")
    index_name = "runtime.ix_message_delivery_assistant_target_time"
    conn = await asyncpg.connect(dsn)
    try:
        assert await conn.fetchval(
            "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass($1)", index_name
        ) is True
    finally:
        await conn.close()

    migrate("downgrade", "0064")
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            "SELECT kind FROM runtime.message_delivery WHERE tenant_id = $1",
            "tenant-assistant-rollback",
        )
        assert await conn.fetchval("SELECT to_regclass($1)", index_name) is None
    finally:
        await conn.close()

    assert [row["kind"] for row in rows] == ["ASSISTANT"]
