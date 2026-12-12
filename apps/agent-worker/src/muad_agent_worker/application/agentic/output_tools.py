"""模型可见的交付产物列表：与终态 outbox 共用 `load_task_outputs`。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from muad_agent_core.tools import ToolCall, ToolDefinition, ToolEffect, ToolError, ToolRegistry, ToolResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ...infrastructure.models.task import TaskExecution
from ..task_outputs import MAX_TASK_OUTPUTS, load_task_outputs

LIST_OUTPUTS_TOOL = "list_outputs"
OUTPUT_LOOKUP_FAILED = "OUTPUT_LOOKUP_FAILED"


class ListOutputsTool:
    """列出本执行与直接子任务的最新版 OUTPUT；不暴露 storage_key。"""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        task: TaskExecution,
    ) -> None:
        self._sessions = sessions
        self._task = task

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolDefinition(
                name=LIST_OUTPUTS_TOOL,
                description=(
                    "List the final deliverables registered for this execution. Use it when "
                    "you need to verify the registration receipt or after resuming an "
                    "execution. It does not deliver anything; the terminal outbox sends files."
                ),
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                effect=ToolEffect.READ,
                handler=self.list_outputs,
                externalizable_result=False,
            )
        )

    async def list_outputs(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        del arguments, call
        try:
            async with self._sessions() as session:
                outputs = await load_task_outputs(
                    session,
                    tenant_id=self._task.tenant_id,
                    task_id=self._task.id,
                    limit=MAX_TASK_OUTPUTS,
                    include_children=False,
                )
        except Exception as exc:  # noqa: BLE001 - 查询失败必须让模型看见并可重试
            raise ToolError(
                OUTPUT_LOOKUP_FAILED,
                f"failed to list task outputs: {type(exc).__name__}",
                retryable=True,
            ) from exc
        payload: dict[str, Any] = {
            "outputs": [
                {
                    "artifact_id": str(item.artifact_id),
                    "filename": item.metadata.get("filename") or str(item.artifact_id),
                    "media_type": item.media_type,
                    "size": item.size,
                    "version": item.version,
                    "created_at": item.create_time.isoformat(),
                }
                for item in outputs
            ]
        }
        payload["total"] = len(payload["outputs"])
        return ToolResult(json.dumps(payload, ensure_ascii=False))


__all__ = ["LIST_OUTPUTS_TOOL", "OUTPUT_LOOKUP_FAILED", "ListOutputsTool"]
