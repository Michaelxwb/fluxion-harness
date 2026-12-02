"""恢复被误删的发布事件（`ARTIFACT_CREATED`），让历史重新渲染附件。

背景：保留清理 `cleanup_stream_replay` 曾按 `stream_type IS NOT NULL` 单维判定流增量，
把带 `stream_type="artifact.created"` 的发布事件当过期重放数据软删，导致会话附件在
保留期后从历史消失。代码已修复（发布事实不再进流增量候选），但**已损数据**需要把发布
事件的 `is_deleted` 置回 `false` 才能恢复附件卡片。

安全性：只恢复满足以下全部条件的行，任一不满足即跳过并计数——
1. `event_type = 'ARTIFACT_CREATED'` 且当前 `is_deleted = true`（本就可见的不动）；
2. 关联的 `runtime.artifact` 行仍存在且 `is_deleted = false`（附件字节与元信息都还在）。

默认 `--dry-run` 只报告不写库；确认后加 `--apply` 执行。可 `--conversation <id>` 只恢复单个会话。

用法（在能连库的环境里，如容器内）::

    python scripts/restore_misdeleted_publish_events.py --dry-run
    python scripts/restore_misdeleted_publish_events.py --conversation <id> --apply

连接串取环境变量 `DATABASE_URL`（asyncpg），与既有运维脚本口径一致。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

PUBLISH_EVENT_TYPE = "ARTIFACT_CREATED"

#: 候选 = 被软删的发布事件 + 其 artifact 行仍可用（存在且未删）。
_CANDIDATE_SQL = sa.text(
    """
    SELECT ce.id AS event_id, ce.conversation_id, ce.artifact_id, ce.seq
    FROM runtime.canonical_event AS ce
    JOIN runtime.artifact AS a ON a.id = ce.artifact_id
    WHERE ce.event_type = :event_type
      AND ce.is_deleted = true
      AND a.is_deleted = false
      AND (CAST(:conversation_id AS uuid) IS NULL OR ce.conversation_id = CAST(:conversation_id AS uuid))
    ORDER BY ce.conversation_id, ce.seq
    """
)

_UNRECOVERABLE_SQL = sa.text(
    """
    SELECT ce.id AS event_id, ce.conversation_id, ce.artifact_id
    FROM runtime.canonical_event AS ce
    LEFT JOIN runtime.artifact AS a ON a.id = ce.artifact_id
    WHERE ce.event_type = :event_type
      AND ce.is_deleted = true
      AND (a.id IS NULL OR a.is_deleted = true)
      AND (CAST(:conversation_id AS uuid) IS NULL OR ce.conversation_id = CAST(:conversation_id AS uuid))
    """
)

_RESTORE_SQL = sa.text(
    """
    UPDATE runtime.canonical_event
    SET is_deleted = false, update_time = now()
    WHERE id IN :event_ids
    """
)


def _build_engine() -> AsyncEngine:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise SystemExit("DATABASE_URL 未设置（需要 asyncpg 连接串）")
    return create_async_engine(dsn)


async def _run(*, conversation_id: str | None, apply: bool) -> int:
    engine = _build_engine()
    async with engine.connect() as conn:
        params = {"event_type": PUBLISH_EVENT_TYPE, "conversation_id": conversation_id}
        recoverable = (await conn.execute(_CANDIDATE_SQL, params)).all()
        unrecoverable = (await conn.execute(_UNRECOVERABLE_SQL, params)).all()
        await conn.rollback()

    conversations = {str(row.conversation_id) for row in recoverable}
    print(
        f"可恢复发布事件：{len(recoverable)} 条，涉及会话 {len(conversations)} 个"
    )
    for row in recoverable:
        print(f"  conversation={row.conversation_id} seq={row.seq} artifact={row.artifact_id}")

    if unrecoverable:
        print(f"\n跳过（artifact 行缺失或已删，无法无损恢复）：{len(unrecoverable)} 条")
        for row in unrecoverable:
            print(f"  conversation={row.conversation_id} artifact={row.artifact_id}")

    if not apply:
        print("\n[dry-run] 未写库。确认无误后加 --apply 执行恢复。")
        return 0

    if not recoverable:
        print("\n无需要恢复的行。")
        return 0

    ids = [row.event_id for row in recoverable]
    async with engine.begin() as conn:
        result = await conn.execute(
            _RESTORE_SQL.bindparams(sa.bindparam("event_ids", expanding=True)),
            {"event_ids": ids},
        )
        restored = result.rowcount
    await engine.dispose()
    print(f"\n[apply] 已恢复 {restored} 条发布事件，历史附件应重新可见。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--conversation", default=None, help="只恢复指定会话（默认全部）")
    parser.add_argument(
        "--apply", action="store_true", help="执行写库（默认 dry-run 只报告）"
    )
    args = parser.parse_args(argv)
    return asyncio.run(_run(conversation_id=args.conversation, apply=args.apply))


if __name__ == "__main__":
    sys.exit(main())
