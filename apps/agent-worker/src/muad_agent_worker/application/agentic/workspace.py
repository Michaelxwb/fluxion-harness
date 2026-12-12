"""定时 AGENT_TURN 的受控 workspace shell。

与交互式聊天的 ``execute(target=workspace)`` 对齐：命令在冻结的 user+Agent workspace
内执行；写入 ``SKILL_OUTPUT_DIR`` 的文件自动登记为 Task-owned ``OUTPUT``，由成功终态的
``task_message_outbox`` 统一投递。这里不新增第二条交付通道。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import stat
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from muad_agent_core.sandbox import (
    WORKSPACE_MOUNT,
    SandboxError,
    WorkspaceError,
    WorkspaceQuotaWarning,
    WorkspaceShellRequest,
    WorkspaceShellResult,
    WorkspaceShellRunner,
    quota_warning_text,
)
from muad_agent_core.sandbox.workspace import task_attempt_directory
from muad_agent_core.sandbox.workspace_shell import WORKSPACE_DELIVER_ROOT
from muad_agent_core.tools import ToolCall, ToolError, ToolResult
from muad_logging import get_logger
from muad_skill_sdk.path_safety import UnsafePathError, open_file_no_follow

from ...infrastructure.models.task import TaskExecution
from ...infrastructure.task_artifact_client import TaskArtifactClient, TaskArtifactError
from .outputs import RegisteredSkillOutput

logger = get_logger(__name__)

MAX_WORKSPACE_TIMEOUT_SEC = 300.0
MAX_CHANGED_FILE_PAYLOAD = 200
_CHECKSUM_CHUNK_BYTES = 1024 * 1024


class WorkspaceShellTool:
    def __init__(
        self,
        *,
        runner: WorkspaceShellRunner,
        artifacts: TaskArtifactClient | None,
        task: TaskExecution,
        locale: str | None = None,
    ) -> None:
        self._runner = runner
        self._artifacts = artifacts
        self._task = task
        self._locale = locale
        #: 同一执行内多次 workspace 调用不重复登记未变化文件。
        self._registered: dict[str, RegisteredSkillOutput] = {}
        #: 只读命令不重复读文件内容：缓存上次哈希时的 (size, mtime_ns, ctime_ns)。
        self._signatures: dict[str, tuple[int, int, int]] = {}

    async def execute(self, arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ToolError("COMMON_VALIDATION_ERROR", "command must be a non-empty string")
        cwd = arguments.get("cwd", WORKSPACE_MOUNT)
        if not isinstance(cwd, str) or not cwd.strip():
            raise ToolError("COMMON_VALIDATION_ERROR", "cwd must be a non-empty string")
        timeout = self._timeout(arguments)
        try:
            result = await self._runner.run(
                WorkspaceShellRequest(
                    tenant_id=self._task.tenant_id,
                    user_id=str(self._task.actor_user_id),
                    agent_id=str(self._task.agent_id),
                    execution_id=str(self._task.id),
                    task_attempt=self._task.attempt,
                    command=command.strip(),
                    cwd=cwd.strip(),
                    timeout_sec=timeout,
                    run_id=str(self._task.source_run_id or ""),
                    task_id=str(self._task.id),
                )
            )
        except SandboxError as exc:
            raise ToolError(
                exc.code, exc.message, outcome_known=not exc.started
            ) from exc
        except WorkspaceError as exc:
            raise ToolError(exc.code, str(exc)) from exc
        except ValueError as exc:
            raise ToolError("COMMON_VALIDATION_ERROR", str(exc)) from exc

        outputs = await self._register_outputs(result)
        payload: dict[str, Any] = {
            "stdout": result.stdout,
            "stderr": result.stderr,
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
            "changed_files": list(result.changed_files[:MAX_CHANGED_FILE_PAYLOAD]),
            "output_dir": result.output_dir,
            "output_truncated": result.output_truncated,
            "outputs": [item.as_payload() for item in outputs],
        }
        warning = result.quota_warning
        if isinstance(warning, WorkspaceQuotaWarning):
            payload["quota_warning"] = quota_warning_text(warning, self._locale)
        return ToolResult(json.dumps(payload, ensure_ascii=False))

    def _timeout(self, arguments: Mapping[str, Any]) -> float:
        raw = arguments.get("timeout_sec")
        if raw is None:
            requested = MAX_WORKSPACE_TIMEOUT_SEC
        elif isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
            raise ToolError("COMMON_VALIDATION_ERROR", "timeout_sec must be a positive number")
        else:
            requested = min(float(raw), MAX_WORKSPACE_TIMEOUT_SEC)
        remaining = (self._task.deadline_at - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            raise ToolError("TASK_DEADLINE_EXCEEDED", "task deadline has passed")
        return max(1.0, min(requested, remaining))

    async def _register_outputs(self, result: WorkspaceShellResult) -> tuple[RegisteredSkillOutput, ...]:
        if self._artifacts is None or not result.changed_files:
            return ()
        workspace_dir = Path(result.workspace_dir)
        output_parts = (
            WORKSPACE_DELIVER_ROOT, str(self._task.id), task_attempt_directory(self._task.attempt)
        )
        registered: list[RegisteredSkillOutput] = []
        for relative in result.changed_files:
            pure = PurePosixPath(relative)
            if pure.is_absolute() or ".." in pure.parts or "\\" in relative:
                logger.warning(
                    "workspace_output_path_invalid",
                    extra={"task_id": str(self._task.id), "relative_path": relative},
                )
                continue
            workspace_relative = pure.as_posix()
            media_type = mimetypes.guess_type(pure.name)[0] or "application/octet-stream"
            try:
                checksum, size, signature = await asyncio.to_thread(
                    _checksum_or_cached,
                    workspace_dir,
                    (*output_parts, *pure.parts),
                    self._signatures.get(workspace_relative),
                )
            except (OSError, UnsafePathError) as exc:
                logger.warning(
                    "workspace_output_missing",
                    extra={
                        "task_id": str(self._task.id),
                        "relative_path": relative,
                        "error_type": type(exc).__name__,
                    },
                )
                continue
            cached = self._registered.get(workspace_relative)
            if checksum is None:
                if cached is not None:
                    registered.append(cached)
                continue
            try:
                response = await self._artifacts.write_from_workspace(
                    tenant_id=self._task.tenant_id,
                    task_execution_id=self._task.id,
                    origin="WORKSPACE",
                    relative_path=workspace_relative,
                    media_type=media_type,
                    size=size,
                    checksum=checksum,
                    attempt=self._task.attempt,
                    lease_epoch=self._task.lease_epoch,
                    purpose="OUTPUT",
                )
            except (OSError, TaskArtifactError) as exc:
                logger.warning(
                    "workspace_output_registration_failed",
                    extra={
                        "task_id": str(self._task.id),
                        "relative_path": workspace_relative,
                        "error_code": getattr(exc, "code", type(exc).__name__),
                    },
                )
                continue
            output = RegisteredSkillOutput(
                artifact_id=response.artifact_id,
                relative_path=workspace_relative,
                filename=pure.name,
                media_type=media_type,
                size=size,
                checksum=response.checksum,
                version=int(response.version),
            )
            self._registered[workspace_relative] = output
            self._signatures[workspace_relative] = signature
            registered.append(output)
        return tuple(registered)


def _checksum_or_cached(
    root: Path,
    parts: tuple[str, ...],
    cached_signature: tuple[int, int, int] | None,
) -> tuple[str | None, int, tuple[int, int, int]]:
    """同一 fd 上取 stat 签名；签名未变就不读内容，返回 checksum=None。"""
    descriptor = open_file_no_follow(root, parts)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise UnsafePathError("target is not a regular file")
        signature = (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if cached_signature == signature:
            return None, info.st_size, signature
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(_CHECKSUM_CHUNK_BYTES), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest(), info.st_size, signature


__all__ = ["WorkspaceShellTool"]
