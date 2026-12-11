"""Task 可交付产物的唯一读模型：终态 outbox、模型工具与空结果兜底共用。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

#: 模型一次可见的产物上限；outbox 按消息附件上限再截断。
MAX_TASK_OUTPUTS = 20

#: 用于 JOIN runtime.artifact a 与 task.task_execution e 的用户可见产物查询。
CURRENT_TASK_OUTPUT = (
    "a.tenant_id = e.tenant_id AND a.is_deleted = false AND a.artifact_type = 'OUTPUT' "
    "AND a.size > 0 AND a.metadata_json ->> 'attempt' = CAST(e.attempt AS text)"
)

_OUTPUTS_QUERY = (
    "SELECT * FROM ("
    "  SELECT DISTINCT ON (a.logical_file_id) "
    "    a.id, a.version, a.storage_key, a.media_type, a.size, a.checksum, "
    "    a.metadata_json, a.create_time "
    "  FROM runtime.artifact a "
    "  JOIN task.task_execution e ON e.id = a.task_id "
    "  WHERE e.tenant_id = :tenant_id AND e.is_deleted = false "
    "  AND ({task_scope}) "
    f"  AND {CURRENT_TASK_OUTPUT} "
    "  ORDER BY a.logical_file_id, a.version DESC"
    ") latest ORDER BY latest.create_time ASC, latest.id "
    "LIMIT :limit"
)


def _display_metadata(value: Any) -> dict[str, Any]:
    return dict(value or {})


@dataclass(frozen=True, slots=True)
class TaskOutput:
    """一条最新版交付产物；`metadata` 保留 filename/kind 等展示事实。"""

    artifact_id: UUID
    version: int
    storage_key: str
    media_type: str
    size: int
    checksum: str
    metadata: dict[str, Any]
    create_time: datetime


async def load_task_outputs(
    session: AsyncSession,
    *,
    tenant_id: str,
    task_id: UUID,
    limit: int = MAX_TASK_OUTPUTS,
    include_children: bool = True,
) -> list[TaskOutput]:
    """任务产物最新版；默认包含直接子任务，与终态投递使用同一范围。"""
    if limit < 1:
        raise ValueError("limit must be positive")
    scope = "a.task_id = :task_id OR e.parent_id = :task_id" if include_children else "a.task_id = :task_id"
    rows = (
        await session.execute(
            sa.text(_OUTPUTS_QUERY.format(task_scope=scope)),
            {"tenant_id": tenant_id, "task_id": task_id, "limit": limit},
        )
    ).mappings().all()
    return [
        TaskOutput(
            artifact_id=row["id"],
            version=int(row["version"]),
            storage_key=str(row["storage_key"]),
            media_type=str(row["media_type"]),
            size=int(row["size"]),
            checksum=str(row["checksum"]),
            metadata=_display_metadata(row["metadata_json"]),
            create_time=row["create_time"],
        )
        for row in rows
    ]


__all__ = ["CURRENT_TASK_OUTPUT", "MAX_TASK_OUTPUTS", "TaskOutput", "load_task_outputs"]
