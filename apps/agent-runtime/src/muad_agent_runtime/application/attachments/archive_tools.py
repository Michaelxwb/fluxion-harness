"""Create real ZIP artifacts from explicit text files without executing commands."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

from muad_agent_core.tools import ToolCall, ToolRegistry, ToolResult
from muad_agent_tools.runtime.archive import (
    ArchiveToolError,
    archive_arguments,
    create_archive_definition,
    prepare_archive,
)
from muad_contracts.platform_settings import ArtifactSettings

from .output_service import MAX_OUTPUT_BYTES, OutputArtifactError, OutputArtifactWriter


class ArchiveToolSet:
    def __init__(
        self,
        writer: OutputArtifactWriter,
        *,
        receipt_limit_bytes: int,
        max_archive_files: int | None = None,
    ) -> None:
        """`receipt_limit_bytes` = **本次 Run 生效的**外置阈值（冻结配置里的
        `tool_result.persist_threshold_bytes`）。

        回执必须裁到这条线**以下**，否则它自己会被外置成引用，模型就拿不到
        「已生成 ZIP（附件 ID …）。需要发给用户时请调用 deliver_artifact」这句指引。
        与 `ToolCallRecorder` 用**同一个生效值**（`harness-skill` 的 RULE-skill-001 要求
        阈值只有一处事实来源）：schema（`ToolResultSettings`）是唯一默认源，本类**不给第二套
        默认**，调用点必须显式传入（ADR-05）。

        `max_archive_files` = **本次 Run 冻结的** `artifact.max_archive_files`；缺失时取 contracts
        schema 默认（单一来源）。它同时钉住工具 schema 的 `maxItems` 与执行期校验，二者必须同值。
        """
        self._writer = writer
        self._receipt_limit_bytes = receipt_limit_bytes
        self._max_archive_files = (
            max_archive_files
            if max_archive_files is not None
            else ArtifactSettings().max_archive_files
        )

    def register(self, registry: ToolRegistry) -> None:
        registry.register(create_archive_definition(self.create_archive, max_files=self._max_archive_files))

    async def create_archive(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        filename, raw = archive_arguments(arguments)
        # 编码、校验和压缩都可能处理大文件，整段保留在线程内。
        files, data = await asyncio.to_thread(
            prepare_archive, raw, max_files=self._max_archive_files, max_bytes=MAX_OUTPUT_BYTES,
        )
        try:
            row = await self._writer.save(
                data, filename=filename, media_type="application/zip", kind="OTHER"
            )
        except OutputArtifactError as exc:
            # 与 `attachments.tools.write_artifact` **同口径**：存储/大小失败一律翻成工具自己的
            # 错误类型。直接放 `OutputArtifactError` 出去会让调用方拿到一个既不是本工具、也没
            # 走本工具错误码的错误（2026-10-03 review）。
            raise ArchiveToolError(exc.code, exc.message) from exc
        preview = [item.path for item in files[:3]]
        result = {
            "artifact_id": str(row.id),
            "filename": filename,
            "media_type": row.media_type,
            "size": row.size,
            "checksum": row.checksum,
            "file_count": len(files),
            "files": preview,
            "files_truncated": len(files) > 3,
            "message": f"已生成 ZIP（附件 ID {row.id}）。需要发给用户时请调用 deliver_artifact。",
        }
        receipt = json.dumps(result, ensure_ascii=False)
        while preview and len(receipt.encode("utf-8")) >= self._receipt_limit_bytes:
            preview.pop()
            result["files_truncated"] = True
            receipt = json.dumps(result, ensure_ascii=False)
        return ToolResult(receipt)
