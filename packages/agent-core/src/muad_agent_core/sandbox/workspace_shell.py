"""``workspace_shell`` 执行器：租约 → 目录注入 → 真实沙箱 → 输出扫描。

设计定位（§3.2 执行层）：所有一次性 Shell 命令都走同一个 ``WorkspaceShellRunner``，
只把当前 user + Agent 的 workspace 绑定到 ``/workspace``；默认不注入 session-manager，
平台专用工具可以注入执行期 Session，不绑定 Skill 包。
``SKILL_DATA_DIR``/``SKILL_OUTPUT_DIR`` 由本模块统一计算，调用方不能从模型参数里覆盖。

真实边界：WorkspaceStore（元数据/租约）→ 当前目录 → SandboxRunner（bwrap/宿主）
→ stdout/stderr/exit code。任何 release 失败只记录 warning，不吞掉执行结果。
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import stat
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from muad_logging import get_logger

if TYPE_CHECKING:
    from muad_platform_sdk.egress_ipc import InvocationEgressBroker
    from muad_platform_sdk.skill_access import PlatformSessionReport, SkillPlatformContext
    from muad_platform_sdk.skill_bridge import SessionMount

from .bwrap import BwrapRunner
from .runner import SandboxRunner
from .spec import (
    SANDBOX_OUTPUT_LIMIT_BYTES,
    WORKSPACE_INPUT_MOUNT,
    SandboxError,
    SandboxMount,
    SandboxPolicy,
    SandboxResult,
    SandboxSpec,
    SandboxStartFailed,
    SandboxUnavailable,
)
from .workspace import (
    WORKSPACE_DRAFT_ENTRIES,
    WORKSPACE_MOUNT,
    WorkspaceLease,
    WorkspaceQuotaWarning,
    WorkspaceStore,
    WorkspaceUnavailable,
    task_attempt_directory,
)

logger = get_logger("muad_agent_core.sandbox.workspace")

DEFAULT_WORKSPACE_LEASE_SEC = 300.0
DEFAULT_CHANGED_FILE_LIMIT = 1000
WORKSPACE_DELIVER_ROOT = "deliverables"


@dataclass(frozen=True, slots=True)
class WorkspaceShellRequest:
    tenant_id: str
    user_id: str
    agent_id: str
    execution_id: str
    command: str | tuple[str, ...]
    cwd: str = WORKSPACE_MOUNT
    timeout_sec: float = 60.0
    env: Mapping[str, str] = field(default_factory=dict)
    run_id: str = ""
    task_id: str = ""
    platform_context: SkillPlatformContext | None = field(default=None, repr=False)
    egress_broker: InvocationEgressBroker | None = field(default=None, repr=False)
    quota_exempt: bool = False
    task_attempt: int | None = None
    workspace_sessions: Callable[[], Awaitable[PlatformSessionReport]] | None = field(
        default=None, repr=False,
    )
    #: 宿主负责授权、暂存及回收。目录仅在当前命令持有租约时可见。
    input_directory: Callable[[], AbstractAsyncContextManager[Path]] | None = field(
        default=None, repr=False,
    )


@dataclass(frozen=True, slots=True)
class WorkspaceShellResult:
    stdout: str
    stderr: str
    exit_code: int | None
    duration_ms: int
    changed_files: tuple[str, ...]
    output_dir: str
    execution_id: str
    #: 宿主可见的 workspace 根；生产 bwrap 下 output_dir 是沙箱挂载路径，不能直接 stat。
    workspace_dir: str = ""
    #: stdout/stderr 采集是否被上限截断；结果证据必须可见地标注不完整。
    output_truncated: bool = False
    #: 有平台失败时附带的逐平台报告；正常成功为空。
    platform_sessions: dict[str, object] | None = None
    #: 本次 lease 的配额告警（只读事实；工具层按默认语言渲染）。
    quota_warning: WorkspaceQuotaWarning | None = None


class WorkspaceShellRunner:
    """在 user + Agent workspace 内执行一次性命令；平台登录态仅由可信调用方提供。"""

    def __init__(
        self,
        *,
        store: WorkspaceStore,
        runner_factory: Callable[[], SandboxRunner],
        policy: SandboxPolicy,
        lease_sec: float = DEFAULT_WORKSPACE_LEASE_SEC,
        sandbox_mount: str | None = WORKSPACE_MOUNT,
        output_limit_bytes: int = SANDBOX_OUTPUT_LIMIT_BYTES,
        changed_file_limit: int = DEFAULT_CHANGED_FILE_LIMIT,
    ) -> None:
        if lease_sec <= 0:
            raise ValueError("lease_sec must be positive")
        if output_limit_bytes <= 0 or changed_file_limit <= 0:
            raise ValueError("output limits must be positive")
        self._store = store
        self._runner_factory = runner_factory
        self._policy = policy
        self._lease_sec = lease_sec
        self._sandbox_mount = sandbox_mount
        self._output_limit_bytes = output_limit_bytes
        self._changed_file_limit = changed_file_limit

    async def run(self, request: WorkspaceShellRequest) -> WorkspaceShellResult:
        command = _command_tuple(request.command)
        if request.timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")
        self._validate_cwd(request.cwd)
        runner: SandboxRunner | None = self._input_runner() if request.input_directory is not None else None
        lease = await self._store.acquire(
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            agent_id=request.agent_id,
            execution_id=request.execution_id,
            run_id=request.run_id,
            task_id=request.task_id,
            lease_sec=max(self._lease_sec, request.timeout_sec + 30.0),
            quota_exempt=request.quota_exempt,
        )
        try:
            spec, deliver_parts, deliver_mount = await self._prepare_command(request, lease, command)
            if runner is None:
                runner = self._runner_factory()
            result, report = await self._run_command(spec, request, lease, runner)
            if request.input_directory is not None:
                _check_input_start(result)
            changed = await asyncio.to_thread(
                _scan_deliverables, lease.workspace_dir, deliver_parts, self._changed_file_limit,
            )
            return WorkspaceShellResult(
                stdout=result.stdout,
                stderr=result.stderr,
                exit_code=result.exit_code,
                duration_ms=result.duration_ms,
                changed_files=changed,
                workspace_dir=str(lease.workspace_dir),
                output_dir=deliver_mount,
                execution_id=request.execution_id,
                output_truncated=result.output_truncated,
                platform_sessions=(
                    report.payload() if report is not None and report.has_failures else None
                ),
                quota_warning=lease.quota_warning,
            )
        finally:
            try:
                await self._store.finish(lease)
            except Exception as exc:  # noqa: BLE001 - 释放失败不得覆盖执行结果
                logger.warning(
                    "workspace_shell_release_failed execution_id=%s error=%s",
                    request.execution_id,
                    type(exc).__name__,
                )

    def _input_runner(self) -> BwrapRunner:
        runner = self._runner_factory()
        if (
            self._policy.dev_unsafe or self._sandbox_mount != WORKSPACE_MOUNT
            or not isinstance(runner, BwrapRunner)
        ):
            raise SandboxUnavailable("workspace inputs require an isolated sandbox")
        return runner

    async def _prepare_command(
        self, request: WorkspaceShellRequest, lease: WorkspaceLease, command: tuple[str, ...]
    ) -> tuple[SandboxSpec, tuple[str, ...], str]:
        cwd = self._resolve_cwd(request.cwd, lease)
        deliver_parts: tuple[str, ...] = (WORKSPACE_DELIVER_ROOT, lease.record.execution_id)
        if request.task_attempt is not None:
            deliver_parts = (*deliver_parts, task_attempt_directory(request.task_attempt))
        try:
            fd = await asyncio.to_thread(
                _open_dir_no_follow, lease.workspace_dir, deliver_parts, create=True
            )
        except (OSError, _UnsafePath) as exc:
            raise WorkspaceUnavailable("workspace deliver directory is unsafe") from exc
        else:
            os.close(fd)
        deliver_mount = f"{lease.workspace_mount}/{'/'.join(deliver_parts)}"
        env = {
            **{str(key): str(value) for key, value in request.env.items()},
            "SKILL_DATA_DIR": lease.data_mount,
            "SKILL_OUTPUT_DIR": deliver_mount,
        }
        spec = SandboxSpec(
            policy=self._policy,
            command=command,
            workspace_dir=lease.workspace_dir,
            hidden_workspace_entries=WORKSPACE_DRAFT_ENTRIES,
            env=env,
            timeout_sec=request.timeout_sec,
            output_limit_bytes=self._output_limit_bytes,
            cwd=cwd,
            name="workspace_shell",
        )
        return spec, deliver_parts, deliver_mount

    async def _run_command(
        self, spec: SandboxSpec, request: WorkspaceShellRequest, lease: WorkspaceLease, runner: SandboxRunner,
    ) -> tuple[SandboxResult, PlatformSessionReport | None]:
        if request.input_directory is not None and lease.workspace_mount != WORKSPACE_MOUNT:
            raise SandboxUnavailable("workspace inputs require an isolated sandbox")
        if request.platform_context is None:
            async with _with_inputs(spec, request, lease) as command:
                return await runner.run(command), None
        from muad_platform_sdk.skill_bridge import skill_platform_environment
        from muad_platform_sdk.skill_egress import skill_egress_environment

        from ..skill.contracts import SkillExecutionRequest
        from ..skill.sandboxed import SESSION_SANDBOX_ROOT, _run_controlled

        dev_unsafe = self._policy.dev_unsafe
        async with skill_egress_environment(request.egress_broker, dev_unsafe=dev_unsafe) as egress:
            async with skill_platform_environment(
                request.platform_context, "workspace",
                sandbox_root=None if dev_unsafe else SESSION_SANDBOX_ROOT,
                workspace_sessions=request.workspace_sessions,
            ) as session:
                env = {**spec.env, **session.env, **egress.env}
                mounts = (
                    *spec.mounts,
                    *(SandboxMount(m.source, m.target, readonly=m.readonly) for m in session.mounts),
                    *(SandboxMount(m.source, m.target, readonly=m.readonly) for m in egress.mounts),
                )
                policy = replace(spec.policy, env_inject=tuple((*session.env, *egress.env)))
                controlled = replace(spec, env=env, mounts=mounts, policy=policy)
                execution = SkillExecutionRequest(
                    ready_dir=spec.workspace_dir, input={}, timeout_sec=spec.timeout_sec,
                    egress_broker=request.egress_broker,
                )
                async with _with_inputs(controlled, request, lease) as command:
                    result = await _run_controlled(runner, command, execution, egress)
                return _redact_session_output(result, session.env, session.mounts), session.report

    def _validate_cwd(self, cwd: str) -> None:
        if not isinstance(cwd, str) or not cwd.startswith("/"):
            raise ValueError(f"cwd must be an absolute sandbox path: {cwd!r}")
        pure = PurePosixPath(cwd)
        if ".." in pure.parts or "\x00" in cwd:
            raise ValueError(f"cwd escapes the workspace: {cwd!r}")
        if self._sandbox_mount is None:
            if cwd != WORKSPACE_MOUNT and not cwd.startswith(WORKSPACE_MOUNT + "/"):
                raise ValueError(f"cwd must stay under {WORKSPACE_MOUNT}: {cwd!r}")
            return
        mount = self._sandbox_mount.rstrip("/") or "/"
        if cwd != mount and not cwd.startswith(mount + "/"):
            raise ValueError(f"cwd must stay under {mount}: {cwd!r}")

    def _resolve_cwd(self, cwd: str, lease: WorkspaceLease) -> str:
        self._validate_cwd(cwd)
        if self._sandbox_mount is None:
            if cwd == WORKSPACE_MOUNT:
                return str(lease.workspace_dir)
            return str(lease.workspace_dir / cwd[len(WORKSPACE_MOUNT) + 1 :])
        return cwd


def _check_input_start(result: SandboxResult) -> None:
    if result.start_failed:
        raise SandboxStartFailed("workspace sandbox failed before execution", reason="bwrap")
    if result.exit_code not in (None, 0) and result.stderr.lstrip().startswith("bwrap:"):
        raise SandboxError("workspace sandbox start is unconfirmed", started=True, result=result)


@asynccontextmanager
async def _with_inputs(
    spec: SandboxSpec, request: WorkspaceShellRequest, lease: WorkspaceLease,
) -> AsyncIterator[SandboxSpec]:
    if request.input_directory is None:
        yield spec
        return
    mounts = (*spec.policy.system_mounts, *spec.mounts)
    target = PurePosixPath(WORKSPACE_INPUT_MOUNT)
    for mount in mounts:
        existing = PurePosixPath("/", mount.target.lstrip("/"))
        if existing.is_relative_to(target) or target.is_relative_to(existing):
            raise SandboxUnavailable("workspace input mount overlaps another mount")
    async with request.input_directory() as path:
        mount = await asyncio.to_thread(_input_mount, path, spec.workspace_dir, mounts)
        remaining = (lease.record.lease_until - datetime.now(UTC)).total_seconds()
        if remaining <= spec.timeout_sec:
            raise WorkspaceUnavailable("insufficient workspace lease for input command")
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        yield replace(spec, mounts=(*spec.mounts, mount))


def _input_mount(path: Path, workspace: Path, mounts: tuple[SandboxMount, ...]) -> SandboxMount:
    """输入目录不可通过另一个已有挂载访问，也不得连带挂入其他目录。"""
    try:
        if not path.is_absolute() or not stat.S_ISDIR(path.lstat().st_mode):
            raise SandboxUnavailable("invalid workspace input directory")
        source = path.resolve(strict=True)
        for exposed in (workspace, *(mount.source for mount in mounts)):
            root = exposed.resolve()
            if source.is_relative_to(root) or root.is_relative_to(source):
                raise SandboxUnavailable("workspace inputs must be private")
        return SandboxMount(source, WORKSPACE_INPUT_MOUNT, readonly=True, optional=False)
    except (OSError, RuntimeError, ValueError):
        # 验证错误可能携带暂存路径，不能透传给日志或模型。
        raise SandboxUnavailable("workspace input directory is unavailable") from None


def _redact_session_output(
    result: SandboxResult, env: Mapping[str, str], mounts: tuple[SessionMount, ...],
) -> SandboxResult:
    """Remove literal cookie values from command output before returning to the model."""
    state_dir = next((m.source for m in mounts if m.target.endswith("/state")), None)
    if state_dir is None:
        socket = env.get("MUAD_SESSION_SOCKET")
        if not socket:
            return result
        state_dir = Path(socket).parent.parent / "state"
    secrets: set[str] = set()
    for path in state_dir.glob("state-*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        for platform in data.get("platforms", {}).values():
            for cookie in platform.get("cookies", []):
                value = cookie.get("value")
                if isinstance(value, str) and value:
                    secrets.add(value)
    stdout, stderr = result.stdout, result.stderr
    for value in sorted(secrets, key=len, reverse=True):
        stdout, stderr = stdout.replace(value, "***"), stderr.replace(value, "***")
    return replace(result, stdout=stdout, stderr=stderr)


def _command_tuple(command: str | tuple[str, ...]) -> tuple[str, ...]:
    if isinstance(command, str):
        if not command.strip():
            raise ValueError("command must be a non-empty string")
        return ("sh", "-c", command)
    items = tuple(command)
    if not items or any(not isinstance(part, str) or not part or "\x00" in part for part in items):
        raise ValueError("command must be a non-empty argv tuple")
    return items


class _UnsafePath(ValueError):
    pass


def _open_dir_at(parent_fd: int, name: str, *, create: bool = False) -> int:
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise _UnsafePath(f"invalid directory component: {name!r}")
    if create:
        try:
            os.mkdir(name, 0o755, dir_fd=parent_fd)
        except FileExistsError:
            pass
    try:
        return os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise _UnsafePath(f"symlink or non-directory component rejected: {name}") from exc
        raise


def _open_dir_no_follow(
    root: Path | str, parts: tuple[str, ...], *, create: bool = False
) -> int:
    trusted = Path(root).expanduser().resolve(strict=True)
    fd = os.open(
        trusted,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
    )
    try:
        for part in parts:
            next_fd = _open_dir_at(fd, part, create=create)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _walk_regular_files(
    root: Path | str, parts: tuple[str, ...], limit: int
) -> list[str]:
    """从受信根逐级打开目录，最多返回 ``limit`` 个普通文件；任何 symlink 组件都拒绝。

    ``os.listdir(fd)`` 不会接管传入的 fd；目录 fd 由本函数显式关闭。
    """
    found: list[str] = []

    def walk(fd: int, prefix: str) -> None:
        if len(found) >= limit:
            return
        for name in sorted(os.listdir(fd)):
            if len(found) >= limit:
                return
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    child = _open_dir_at(fd, name)
                    try:
                        walk(child, prefix + name + "/")
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode):
                    found.append(prefix + name)
            except OSError:
                continue

    fd = _open_dir_no_follow(root, parts)
    try:
        walk(fd, "")
    finally:
        os.close(fd)
    return found


def _scan_deliverables(
    root: Path | str, parts: tuple[str, ...], limit: int
) -> tuple[str, ...]:
    """有界扫描交付目录；达到上限即停止，不跟随 symlink，不做全目录双扫。"""
    return tuple(_walk_regular_files(root, parts, limit))


__all__ = [
    "DEFAULT_CHANGED_FILE_LIMIT",
    "DEFAULT_WORKSPACE_LEASE_SEC",
    "WorkspaceShellRequest",
    "WorkspaceShellResult",
    "WorkspaceShellRunner",
]
