"""工具大结果的整轮外置（`ToolResultRoundPort` 的 Worker 实现；design ADR-04 / §3.5.6）。

- **判定单元是回合**：单条超阈值必落盘；其余合计仍超轮预算时按字节从大到小补落，一进预算即停。
- **整轮要么全外置、要么全内联**：任一条写失败就抛错，Kernel 保留内联结果（外置是优化，
  不得让执行失败）。写失败前已落盘的产物是未被引用的不可变行，不影响正确性。
- 模型可见形态只含引用与头尾预览：正文留在 Task 产物里，需要原文用 `read_attachment` 读取。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import replace
from uuid import UUID

from muad_agent_core.agent import RunnerCancelled
from muad_agent_core.tools import ArtifactRef, ToolResult, reference_payload
from muad_agent_core.tools.result_budget import (
    RoundCandidate,
    ToolResultBudget,
    select_round_persists,
)
from muad_agent_core.tools.result_budget import preview_head_tail as _preview_head_tail

from ...infrastructure.task_artifact_client import TaskArtifactClient
from ...metrics import CONTEXT_COMPACTION_METRIC, record_outcome

ARTIFACT_FILENAME = "tool-result-{call_id}.txt"
ARTIFACT_MEDIA_TYPE = "text/plain"


class TaskArtifactRoundWriter:
    """把本回合的大结果写成 Task 产物，并把消息替换成引用+预览。"""

    def __init__(
        self,
        client: TaskArtifactClient,
        settings: ToolResultBudget,
        *,
        tenant_id: str,
        execution_id: UUID,
    ) -> None:
        self._client = client
        self._settings = settings
        self._tenant_id = tenant_id
        self._execution_id = execution_id

    async def finish_round(self, results: Sequence[ToolResult]) -> Sequence[ToolResult]:
        try:
            return await self._write_round(results)
        except RunnerCancelled:
            raise
        except Exception:
            record_outcome(CONTEXT_COMPACTION_METRIC, "FAILED", {"layer": "tool_results"})
            raise

    async def _write_round(self, results: Sequence[ToolResult]) -> Sequence[ToolResult]:
        candidates = [
            RoundCandidate(result.call_id or "unknown", len(result.content.encode("utf-8")))
            for result in results
            if result.externalizable
        ]
        selected = set(
            select_round_persists(
                candidates,
                persist_threshold_bytes=self._settings.persist_threshold_bytes,
                round_budget_bytes=self._settings.round_budget_bytes,
            )
        )
        if not selected:
            return results
        replaced: list[ToolResult] = []
        for result in results:
            call_id = result.call_id or "unknown"
            if not result.externalizable or call_id not in selected:
                replaced.append(result)
                continue
            replaced.append(await self._externalize(result, call_id))
        return tuple(replaced)

    async def _externalize(self, result: ToolResult, call_id: str) -> ToolResult:
        text = result.content
        data = text.encode("utf-8")
        checksum = "sha256:" + hashlib.sha256(data).hexdigest()
        response = await self._client.write(
            tenant_id=self._tenant_id,
            execution_id=self._execution_id,
            filename=ARTIFACT_FILENAME.format(call_id=_safe_call_id(call_id)),
            media_type=ARTIFACT_MEDIA_TYPE,
            content=data,
            checksum=checksum,
            purpose="TOOL_RESULT",
        )
        preview = _preview_head_tail(
            text,
            head_bytes=self._settings.preview_head_bytes,
            tail_bytes=self._settings.preview_tail_bytes,
        )
        return replace(
            result,
            content=reference_payload(
                artifact_id=str(response.artifact_id),
                size=len(data),
                checksum=response.checksum,
                preview=preview,
            ),
            artifacts=(
                *result.artifacts,
                ArtifactRef(
                    artifact_id=str(response.artifact_id),
                    media_type=ARTIFACT_MEDIA_TYPE,
                    filename=ARTIFACT_FILENAME.format(call_id=_safe_call_id(call_id)),
                    checksum=response.checksum,
                    size=len(data),
                ),
            ),
        )


def _safe_call_id(call_id: str) -> str:
    cleaned = "".join(char if char.isalnum() or char in "-_" else "_" for char in call_id)
    return cleaned[:64] or "call"


__all__ = [
    "TaskArtifactRoundWriter",
    "reference_payload",
    "select_round_persists",
]
