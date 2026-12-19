"""定时 AGENT_TURN 的受控 workspace shell。

与交互式聊天的 ``execute(target=workspace)`` 对齐：命令在冻结的 user+Agent workspace
内执行；写入 ``SKILL_OUTPUT_DIR`` 的文件自动登记为 Task-owned ``OUTPUT``，由成功终态的
``task_message_outbox`` 统一投递。这里不新增第二条交付通道。
"""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any

from muad_agent_core.sandbox import (
    WORKSPACE_MOUNT,
    SandboxError,
    WorkspaceError,
    WorkspaceShellRequest,
    WorkspaceShellResult,
    WorkspaceShellRunner,
)
from muad_agent_core.sandbox.workspace import task_attempt_directory
from muad_agent_core.sandbox.workspace_shell import WORKSPACE_DELIVER_ROOT
from muad_agent_core.tools import ToolCall, ToolError, ToolResult
from muad_agent_tools.shared.execute import workspace_result
from muad_common import SharedSettings
from muad_logging import get_logger
from muad_platform_sdk.adapter.mss_config import PlatformAuthError
from muad_platform_sdk.console_egress import load_platform_trace_base_urls
from muad_platform_sdk.egress_audit_store import DatabaseAttemptObserver, EgressAuditIdentity
from muad_platform_sdk.egress_ipc import InvocationEgressBroker
from muad_platform_sdk.host_egress_execution import HostEgressExecution
from muad_platform_sdk.shared_redis import MeteringUnavailable, SharedLimitExceeded
from muad_platform_sdk.skill_access import SkillPlatformContext, collect_workspace_platform_sessions
from muad_platform_sdk.workspace_access import workspace_scope
from muad_skill_sdk.path_safety import UnsafePathError, open_file_no_follow
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ...infrastructure.models.task import TaskExecution
from ...infrastructure.task_artifact_client import TaskArtifactClient, TaskArtifactError
from .outputs import RegisteredSkillOutput

logger = get_logger(__name__)

MAX_WORKSPACE_TIMEOUT_SEC = 300.0
MAX_CHANGED_FILE_PAYLOAD = 200
_CHECKSUM_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class WorkspaceAccess:
    settings: SharedSettings
    sessions: async_sessionmaker[AsyncSession]
    host: HostEgressExecution | None

    async def bind(
        self, request: WorkspaceShellRequest, task: TaskExecution, call_id: str, keys: tuple[str, ...],
    ) -> WorkspaceShellRequest:
        settings = self.settings
        platform = SkillPlatformContext(
            tenant_id=task.tenant_id, actor_user_id=str(task.actor_user_id),
            execution_id=str(task.id), execution_type="TASK",
            platform_keys=keys, authorize_selection=bool(keys),
            console_url=settings.console_platform_url, redis_url=settings.redis_url,
            redis_mode=settings.redis_mode, redis_cluster_seeds=settings.redis_cluster_seeds,
            service_token=settings.internal_service_token,
        )
        loader = partial(load_platform_trace_base_urls, settings, task.tenant_id)
        if self.host is not None:
            platform, broker = await workspace_scope(
                platform, self.host, call_id, request.timeout_sec, loader,
            )
        else:
            identity = EgressAuditIdentity(task.tenant_id, task.actor_user_id, task.source_run_id, task.id)
            cleanup = settings.egress_cleanup_sec
            broker = InvocationEgressBroker.for_tracing(
                observe=DatabaseAttemptObserver(self.sessions, identity, timeout_seconds=cleanup),
                deadline_seconds=request.timeout_sec, cleanup_seconds=cleanup,
                load_platform_base_urls=loader,
            )
        return replace(
            request, platform_context=platform, egress_broker=broker if keys else None,
            workspace_sessions=None if keys else partial(collect_workspace_platform_sessions, platform),
        )


class WorkspaceShellTool:
    def __init__(
        self,
        *,
        runner: WorkspaceShellRunner,
        artifacts: TaskArtifactClient | None,
        task: TaskExecution,
        locale: str | None = None,
        access: WorkspaceAccess | None = None,
    ) -> None:
        self._runner = runner
        self._access = access
        self._artifacts = artifacts
        self._task = task
        self._locale = locale
        #: 同一执行内多次 workspace 调用不重复登记未变化文件。
        self._registered: dict[str, RegisteredSkillOutput] = {}
        #: 只读命令不重复读文件内容：缓存上次哈希时的 (size, mtime_ns, ctime_ns)。
        self._signatures: dict[str, tuple[int, int, int]] = {}

    @property
    def supports_platforms(self) -> bool:
        return bool(self._access and self._access.settings.internal_service_token)

    async def execute(self, arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ToolError("COMMON_VALIDATION_ERROR", "command must be a non-empty string")
        cwd = arguments.get("cwd", WORKSPACE_MOUNT)
        if not isinstance(cwd, str) or not cwd.strip():
            raise ToolError("COMMON_VALIDATION_ERROR", "cwd must be a non-empty string")
        timeout = self._timeout(arguments)
        request = self._workspace_request(
            command=command.strip(), cwd=cwd.strip(), timeout=timeout
        )
        try:
            if self._access and self.supports_platforms:
                request = await self._access.bind(
                    request, self._task, call.call_id, tuple(arguments.get("platforms", ())),
                )
            elif "platforms" in arguments:
                raise ToolError("WORKSPACE_UNAVAILABLE", "platform workspace is not configured")
            result = await self._runner.run(request)
        except PlatformAuthError as exc:
            failed = _failed_platform_keys(exc.platform_sessions)
            message = "platform session unavailable"
            if failed:
                message = f"{message}: {', '.join(failed)}"
            raise ToolError(
                exc.code, message, platform_sessions=exc.platform_sessions
            ) from exc
        except MeteringUnavailable as exc:
            raise ToolError("EGRESS_METERING_UNAVAILABLE", "shared metering unavailable") from exc
        except SharedLimitExceeded as exc:
            code = "LOCAL_BUDGET_EXHAUSTED" if exc.kind == "TOTAL" else "LOCAL_RATE_LIMITED"
            raise ToolError(code, "shared limit exceeded") from exc
        except SandboxError as exc:
            raise ToolError(exc.code, exc.message, outcome_known=not exc.started) from exc
        except WorkspaceError as exc:
            raise ToolError(exc.code, str(exc)) from exc
        except ValueError as exc:
            raise ToolError("COMMON_VALIDATION_ERROR", str(exc)) from exc

        outputs = await self._register_outputs(result)
        return workspace_result(
            result, self._locale, outputs=[item.as_payload() for item in outputs],
            file_limit=MAX_CHANGED_FILE_PAYLOAD,
        )

    def _workspace_request(
        self, *, command: str, cwd: str, timeout: float
    ) -> WorkspaceShellRequest:
        return WorkspaceShellRequest(
            tenant_id=self._task.tenant_id,
            user_id=str(self._task.actor_user_id),
            agent_id=str(self._task.agent_id),
            execution_id=str(self._task.id),
            task_attempt=self._task.attempt,
            command=command,
            cwd=cwd,
            timeout_sec=timeout,
            run_id=str(self._task.source_run_id or ""),
            task_id=str(self._task.id),
        )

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


def _failed_platform_keys(report: Mapping[str, object] | None) -> tuple[str, ...]:
    """Point the model at the platform(s) that actually failed, not the first key."""
    if not isinstance(report, Mapping):
        return ()
    platforms = report.get("platforms")
    if not isinstance(platforms, list):
        return ()
    keys: list[str] = []
    for item in platforms:
        if not isinstance(item, Mapping) or item.get("available") is not False:
            continue
        key = item.get("key")
        if isinstance(key, str) and key:
            keys.append(key)
    return tuple(dict.fromkeys(keys))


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
