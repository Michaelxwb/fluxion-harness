"""草稿 Shell：Console 草稿 zip → 可写副本 → 沙箱 → 变更校验 → revision CAS 回写。

设计定位（backend design §3.2/§3.4 API-10）：

- Runtime ``skill_draft_shell`` 从 Console 取回**当前用户当前草稿**的 zip 与 revision；
- 草稿代码解包到独立临时副本；仅额外挂载本草稿的持久测试数据，不挂正式 data、其他
  草稿或 READY 缓存；测试数据与临时 outputs 不参与 revision 回写或提交；
- 草稿声明 ``platforms`` 时复用 TASK-004 的 ``skill_platform_environment`` 注入
  ``session-manager``；允许集合仍由 Console 按受信身份计算；
- 执行后只接受普通文件、白名单扩展名、单文件/总量/文件数上限内的变更；路径穿越、
  symlink、可执行位、超限文件显式拒绝；
- 合法变更以**抓取时 revision** 一次性 CAS 回写；冲突返回 ``DRAFT_REVISION_CONFLICT``。

这里不实现 HTTP，也不直接写 Console 数据库：调用方通过 ``DraftShellStore`` 注入取件/
回写边界，便于 Runtime 与验收使用同一套沙箱/校验逻辑。
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile
import time
import uuid
import zipfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from muad_logging import get_logger
from muad_platform_sdk.adapter.mss_config import PlatformAuthError
from muad_platform_sdk.skill_access import PlatformSessionReport, SkillPlatformContext
from muad_platform_sdk.skill_bridge import SessionMount, skill_platform_environment
from muad_skill_sdk.skill_package import SkillPackage, SkillPackageError, locate_package_root
from redis.exceptions import RedisClusterException, RedisError

from ..sandbox import (
    SANDBOX_DEFAULT_PATH,
    SandboxCancelled,
    SandboxError,
    SandboxLimits,
    SandboxMount,
    SandboxOutputLimit,
    SandboxPolicy,
    SandboxProfile,
    SandboxResult,
    SandboxRunner,
    SandboxSpec,
    SandboxTimeout,
    SandboxUnavailable,
)
from ..tools.result import ToolError
from .sandboxed import SESSION_SANDBOX_ROOT

logger = get_logger("muad_agent_core.skill.draft_shell")

DRAFT_SHELL_ALLOWED_EXTENSIONS = frozenset(
    {
        ".md",
        ".py",
        ".json",
        ".yaml",
        ".yml",
        ".txt",
        ".csv",
        ".html",
        ".css",
        ".js",
        ".mjs",
        ".cjs",
        ".png",
        ".jpg",
        ".svg",
    }
)
#: 只存在于执行期、不参与回写的目录/后缀（py_compile、node_modules 等工具副产物）。
DRAFT_SHELL_IGNORED_DIRS = frozenset(
    {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".venv", "node_modules"}
)
DRAFT_SHELL_IGNORED_SUFFIXES = frozenset({".pyc", ".pyo"})
DRAFT_SHELL_MOUNT_ROOT = "/workspace/draft"
DRAFT_SHELL_TEMP_PREFIX = "muad-draft-shell-"
DRAFT_SHELL_PATH_LIMIT = 1024
DRAFT_SHELL_DEFAULT_TIMEOUT_SEC = 60.0
#: 完整受保护链路中除 Shell 命令外的抓取/解包/准备/差异/回写预算。
DRAFT_SHELL_PREP_BUDGET_SEC = 30.0
ZIP_SYMLINK_MODE = 0o120000


class DraftShellError(ToolError):
    """草稿 Shell 的封闭错误码；``result`` 保留超时/输出超限前的有界输出。"""

    def __init__(
        self, code: str, message: str, *,
        result: SandboxResult | None = None,
        retryable: bool | None = None,
        data: Mapping[str, Any] | None = None,
        platform_sessions: dict[str, object] | None = None,
        outcome_known: bool = True,
    ) -> None:
        if retryable is None and data:
            retryable = not code.startswith(
                ("PLATFORM_", "CREDENTIAL_", "CONTROL_", "SANDBOX_", "MODEL_")
            )
        super().__init__(
            code,
            message,
            detail=dict(data) if data else None,
            retryable=retryable,
            platform_sessions=platform_sessions,
            outcome_known=outcome_known,
        )
        self.result = result
        #: Console 错误体里的可执行诊断（path/draft_id/repair 等），原样交给模型。
        self.data = dict(data) if data else {}


@dataclass(frozen=True, slots=True)
class DraftShellRequest:
    tenant_id: str
    owner_user_id: str
    agent_id: str
    draft_id: str
    command: str
    cwd: str = "."
    timeout_sec: float = DRAFT_SHELL_DEFAULT_TIMEOUT_SEC
    execution_id: str = ""
    run_id: str = ""
    reset_data: bool = False
    #: 整条草稿测试链路的绝对单调时钟截止点；由 Runner 统一注入并传给 Workspace/Console。
    operation_deadline_monotonic: float | None = None

    def __post_init__(self) -> None:
        for name in ("tenant_id", "owner_user_id", "agent_id", "draft_id", "command"):
            value = str(getattr(self, name)).strip()
            if not value:
                raise ValueError(f"draft shell {name} must not be empty")
        if self.timeout_sec <= 0:
            raise ValueError("draft shell timeout_sec must be positive")
        if not isinstance(self.reset_data, bool):
            raise ValueError("draft shell reset_data must be a boolean")


@dataclass(frozen=True, slots=True)
class DraftShellArchive:
    draft_id: str
    revision: int
    zip_bytes: bytes
    agent_id: str
    #: 草稿测试占用的 owner token；由具备占用能力的 workspace guard 注入并随 apply 回传。
    occupancy_owner_token: str | None = None


@dataclass(frozen=True, slots=True)
class DraftShellChange:
    path: str
    content: bytes


@dataclass(frozen=True, slots=True)
class DraftShellApplyResult:
    revision: int
    changed_files: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DraftShellResult:
    stdout: str
    stderr: str
    exit_code: int | None
    duration_ms: int
    changed_files: tuple[str, ...]
    revision: int
    #: stdout/stderr 采集是否被上限截断；结果证据必须可见地标注不完整。
    output_truncated: bool = False
    #: 有平台失败时附带的逐平台报告；正常成功为空。
    platform_sessions: dict[str, object] | None = None


class DraftShellStore(Protocol):
    """Console 内部 API 的取件/回写边界；Runtime 用真实 HTTP 实现，验收可注入内存实现。"""

    async def fetch_archive(self, request: DraftShellRequest) -> DraftShellArchive: ...

    async def apply_changes(
        self,
        request: DraftShellRequest,
        *,
        expected_revision: int,
        changes: Sequence[DraftShellChange],
        deletions: Sequence[str],
        owner_token: str | None = None,
    ) -> DraftShellApplyResult: ...


PlatformContextFactory = Callable[[DraftShellRequest, tuple[str, ...]], SkillPlatformContext | None]


class DraftShellWorkspaceStore(Protocol):
    def guard(
        self, request: DraftShellRequest
    ) -> AbstractAsyncContextManager[DraftShellArchive | None]: ...

    def open(
        self, request: DraftShellRequest, archive: DraftShellArchive
    ) -> AbstractAsyncContextManager[Path]: ...


class DraftShellRunner:
    """临时草稿副本 + 草稿专属持久测试数据 + 一次 CAS 回写。"""

    def __init__(
        self,
        *,
        store: DraftShellStore,
        workspaces: DraftShellWorkspaceStore,
        runner_factory: Callable[[], SandboxRunner],
        max_file_bytes: int,
        max_total_bytes: int,
        max_files: int,
        output_limit_bytes: int,
        sandbox_limits: SandboxLimits,
        platform_context_factory: PlatformContextFactory | None = None,
        temp_root: str | None = None,
    ) -> None:
        for name, value in (
            ("max_file_bytes", max_file_bytes),
            ("max_total_bytes", max_total_bytes),
            ("max_files", max_files),
            ("output_limit_bytes", output_limit_bytes),
        ):
            if value <= 0:
                raise ValueError(f"draft shell {name} must be positive")
        self._store = store
        self._workspaces = workspaces
        self._runner_factory = runner_factory
        self._max_file_bytes = max_file_bytes
        self._max_total_bytes = max_total_bytes
        self._max_files = max_files
        self._output_limit_bytes = output_limit_bytes
        self._sandbox_limits = sandbox_limits
        self._platform_context_factory = platform_context_factory
        self._temp_root = temp_root

    async def run(self, request: DraftShellRequest) -> DraftShellResult:
        if not request.execution_id:
            request = replace(request, execution_id=f"draft-{uuid.uuid4()}")
        deadline = request.operation_deadline_monotonic
        if deadline is None:
            deadline = time.monotonic() + request.timeout_sec + DRAFT_SHELL_PREP_BUDGET_SEC
            request = replace(request, operation_deadline_monotonic=deadline)
        async with self._workspaces.guard(request) as held_archive:
            archive = held_archive if held_archive is not None else await self._store.fetch_archive(request)
            async with self._workspaces.open(request, archive) as data_dir:
                return await self._run_copy(request, archive, data_dir)

    @staticmethod
    def _remaining(request: DraftShellRequest) -> float:
        deadline = request.operation_deadline_monotonic
        if deadline is None:
            return request.timeout_sec
        return deadline - time.monotonic()

    async def _run_copy(
        self, request: DraftShellRequest, archive: DraftShellArchive, data_dir: Path
    ) -> DraftShellResult:
        workspace = Path(tempfile.mkdtemp(prefix=DRAFT_SHELL_TEMP_PREFIX, dir=self._temp_root))
        try:
            draft_root = workspace / "draft"
            draft_root.mkdir()
            self._require_time(request)
            extract_draft_archive(
                archive,
                draft_root,
                max_files=self._max_files,
                max_total_bytes=self._max_total_bytes,
                max_file_bytes=self._max_file_bytes,
            )
            package_root = _draft_package_root(draft_root)
            baseline = _snapshot_tree(draft_root)
            result, report = await self._execute(
                request,
                workspace=workspace,
                draft_root=draft_root,
                package_root=package_root,
                data_dir=data_dir,
            )
            self._require_time(request)
            changes, deletions = _collect_changes(
                draft_root,
                baseline,
                max_file_bytes=self._max_file_bytes,
                max_total_bytes=self._max_total_bytes,
                max_files=self._max_files,
            )
            self._require_time(request)
            return await self._apply_result(
                request, archive, result, changes, deletions, report=report
            )
        finally:
            try:
                shutil.rmtree(workspace)
            except OSError as exc:
                logger.warning("draft_shell_temp_cleanup_failed error=%s", type(exc).__name__)

    def _require_time(self, request: DraftShellRequest) -> None:
        if self._remaining(request) <= 0:
            raise DraftShellError(
                "SANDBOX_TIMEOUT", "draft test operation deadline exceeded", outcome_known=False
            )

    async def _apply_result(
        self,
        request: DraftShellRequest,
        archive: DraftShellArchive,
        result: SandboxResult,
        changes: Sequence[DraftShellChange],
        deletions: Sequence[str],
        *,
        report: PlatformSessionReport | None = None,
    ) -> DraftShellResult:
        changed_paths: tuple[str, ...] = ()
        revision = archive.revision
        if changes or deletions:
            applied = await self._store.apply_changes(
                request,
                expected_revision=revision,
                changes=changes,
                deletions=deletions,
                owner_token=archive.occupancy_owner_token,
            )
            changed_paths = tuple([change.path for change in changes] + list(deletions))
            revision = applied.revision
        return DraftShellResult(
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
            duration_ms=result.duration_ms,
            changed_files=changed_paths,
            revision=revision,
            output_truncated=result.output_truncated,
            platform_sessions=(
                report.payload() if report is not None and report.has_failures else None
            ),
        )

    async def _execute(
        self,
        request: DraftShellRequest,
        *,
        workspace: Path,
        draft_root: Path,
        package_root: Path,
        data_dir: Path,
    ) -> tuple[SandboxResult, PlatformSessionReport | None]:
        try:
            return await self._execute_command(request, workspace, draft_root, package_root, data_dir)
        except PlatformAuthError as exc:
            raise DraftShellError(
                exc.code, str(exc), platform_sessions=exc.platform_sessions
            ) from exc
        except (RedisError, RedisClusterException):
            raise DraftShellError(
                "PLATFORM_SESSION_STORE_UNAVAILABLE",
                "platform session store is unavailable",
            ) from None
        except (SandboxTimeout, SandboxOutputLimit, SandboxCancelled) as exc:
            raise DraftShellError(exc.code, exc.message, result=exc.result, outcome_known=False) from exc
        except SandboxUnavailable as exc:
            raise DraftShellError(
                "SANDBOX_UNAVAILABLE", exc.message, outcome_known=not exc.started
            ) from exc
        except SandboxError as exc:
            raise DraftShellError(
                "SANDBOX_ERROR", str(exc), result=exc.result, outcome_known=not exc.started
            ) from exc

    async def _execute_command(
        self,
        request: DraftShellRequest,
        workspace: Path,
        draft_root: Path,
        package_root: Path,
        data_dir: Path,
    ) -> tuple[SandboxResult, PlatformSessionReport | None]:
        package_rel = _relative_package(package_root, draft_root)
        cwd_rel = _resolve_cwd(request.cwd, package_rel, draft_root)
        (workspace / "data").mkdir()
        output_dir = workspace / "outputs" / request.execution_id
        output_dir.mkdir(parents=True)
        declared = _declared_platforms(package_root)
        context = (
            self._platform_context_factory(request, declared)
            if self._platform_context_factory is not None
            else None
        )
        remaining = self._remaining(request)
        if remaining <= 0:
            raise DraftShellError(
                "SANDBOX_TIMEOUT", "draft test operation deadline exceeded", outcome_known=False
            )
        effective_timeout = min(request.timeout_sec, remaining)
        runner = self._runner_factory()
        dev_unsafe = getattr(runner, "name", "") == "dev-unsafe"
        async with skill_platform_environment(
            context,
            _skill_name(package_root),
            sandbox_root=None if dev_unsafe else SESSION_SANDBOX_ROOT,
        ) as session:
            result = await runner.run(
                _sandbox_spec(
                    request,
                    workspace=workspace,
                    draft_root=draft_root,
                    cwd_rel=cwd_rel,
                    data_dir=data_dir,
                    output_dir=output_dir,
                    dev_unsafe=dev_unsafe,
                    session_env=session.env,
                    session_mounts=session.mounts,
                    output_limit_bytes=self._output_limit_bytes,
                    sandbox_limits=self._sandbox_limits,
                    timeout_sec=effective_timeout,
                )
            )
            return result, session.report


def extract_draft_archive(
    archive: DraftShellArchive,
    target: Path,
    *,
    max_files: int,
    max_total_bytes: int,
    max_file_bytes: int,
) -> Path:
    """安全解包草稿 zip：拒绝穿越/绝对路径/symlink/加密条目与超限包。"""
    target.mkdir(parents=True, exist_ok=True)
    try:
        package = zipfile.ZipFile(io.BytesIO(archive.zip_bytes))
    except zipfile.BadZipFile as exc:
        raise DraftShellError("SKILL_PACKAGE_INVALID", "draft archive is not a valid zip") from exc
    with package:
        entries = [info for info in package.infolist() if not info.is_dir()]
        if len(entries) > max_files:
            raise DraftShellError(
                "DRAFT_QUOTA_EXCEEDED", f"draft has more than {max_files} files"
            )
        total = sum(info.file_size for info in entries)
        if total > max_total_bytes:
            raise DraftShellError(
                "DRAFT_QUOTA_EXCEEDED", f"draft exceeds {max_total_bytes} bytes"
            )
        seen: set[str] = set()
        for info in entries:
            relative = _archive_member_path(info)
            if relative in seen:
                raise DraftShellError("DRAFT_PATH_INVALID", f"duplicate draft path: {relative}")
            seen.add(relative)
            if info.flag_bits & 0x1:
                raise DraftShellError("SKILL_PACKAGE_INVALID", "encrypted draft entries are not allowed")
            if info.file_size > max_file_bytes:
                raise DraftShellError(
                    "DRAFT_QUOTA_EXCEEDED", f"draft file exceeds {max_file_bytes} bytes: {relative}"
                )
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(package.read(info))
    return target


def _archive_member_path(info: zipfile.ZipInfo) -> str:
    raw = info.filename
    if "\x00" in raw or "\\" in raw:
        raise DraftShellError("DRAFT_PATH_INVALID", "draft entry contains an invalid character")
    pure = PurePosixPath(raw)
    if pure.is_absolute() or ".." in pure.parts or not pure.parts:
        raise DraftShellError("DRAFT_PATH_INVALID", f"draft entry escapes the draft: {raw}")
    if _is_zip_symlink(info):
        raise DraftShellError("DRAFT_PATH_INVALID", f"draft entry is a symlink: {raw}")
    relative = pure.as_posix()
    if len(relative) > DRAFT_SHELL_PATH_LIMIT:
        raise DraftShellError("DRAFT_PATH_INVALID", "draft entry path is too long")
    return relative


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    return (info.external_attr >> 16) & 0o170000 == ZIP_SYMLINK_MODE


def _draft_package_root(draft_root: Path) -> Path:
    if (draft_root / "SKILL.md").is_file():
        return draft_root
    try:
        package_root, _ = locate_package_root(draft_root)
    except SkillPackageError:
        return draft_root
    return package_root


def _relative_package(package_root: Path, draft_root: Path) -> str:
    relative = package_root.relative_to(draft_root)
    return relative.as_posix() if relative.parts else "."


def _declared_platforms(package_root: Path) -> tuple[str, ...]:
    skill_md = package_root / "SKILL.md"
    if not skill_md.is_file():
        return ()
    try:
        return tuple(SkillPackage.load(package_root).manifest.platforms)
    except SkillPackageError as exc:
        # Shell 本身仍可运行；platforms 解析失败时不注入 session（fail closed 到无登录态）。
        logger.warning("draft_shell_manifest_invalid error=%s", type(exc).__name__)
        return ()


def _skill_name(package_root: Path) -> str:
    skill_md = package_root / "SKILL.md"
    if not skill_md.is_file():
        return ""
    try:
        return SkillPackage.load(package_root).manifest.name
    except SkillPackageError:
        return ""


def _resolve_cwd(raw: str, package_rel: str, draft_root: Path) -> str:
    value = (raw or ".").strip()
    for prefix in (f"{DRAFT_SHELL_MOUNT_ROOT}/", "/draft/", DRAFT_SHELL_MOUNT_ROOT, "/draft"):
        if value == prefix.rstrip("/") or value.startswith(prefix):
            value = value[len(prefix) :]
            break
    value = value.lstrip("/") or "."
    pure = PurePosixPath(value)
    if ".." in pure.parts or "\x00" in value or "\\" in value:
        raise DraftShellError("COMMON_VALIDATION_ERROR", f"cwd escapes the draft: {raw!r}")
    relative = PurePosixPath(package_rel) / pure if package_rel != "." else pure
    if not (draft_root / relative).is_dir():
        raise DraftShellError("COMMON_VALIDATION_ERROR", f"cwd does not exist: {raw!r}")
    return relative.as_posix()


def _sandbox_spec(
    request: DraftShellRequest,
    *,
    workspace: Path,
    draft_root: Path,
    cwd_rel: str,
    data_dir: Path,
    output_dir: Path,
    dev_unsafe: bool,
    session_env: Mapping[str, str],
    session_mounts: Sequence[SessionMount],
    output_limit_bytes: int,
    sandbox_limits: SandboxLimits,
    timeout_sec: float | None = None,
) -> SandboxSpec:
    env, dev_unsafe_cwd = _sandbox_environment(
        request, draft_root, cwd_rel, data_dir, output_dir, dev_unsafe, session_env
    )
    mounts = (
        SandboxMount(source=data_dir, target="/workspace/data", readonly=False),
        *(
            SandboxMount(source=mount.source, target=mount.target, readonly=mount.readonly)
            for mount in session_mounts
        ),
    )
    return SandboxSpec(
        policy=SandboxPolicy(
            profile=SandboxProfile.UNTRUSTED,
            network=True,
            dev_unsafe=dev_unsafe,
            env_inject=("MUAD_SESSION_SOCKET",) if session_env else (),
            limits=sandbox_limits,
        ),
        command=("sh", "-c", request.command),
        workspace_dir=workspace,
        env=env,
        timeout_sec=request.timeout_sec if timeout_sec is None else timeout_sec,
        output_limit_bytes=output_limit_bytes,
        cwd=f"{DRAFT_SHELL_MOUNT_ROOT}/{cwd_rel}",
        dev_unsafe_cwd=dev_unsafe_cwd,
        mounts=mounts,
        name="draft_shell",
    )


def _sandbox_environment(
    request: DraftShellRequest,
    draft_root: Path,
    cwd_rel: str,
    data_dir: Path,
    output_dir: Path,
    dev_unsafe: bool,
    session_env: Mapping[str, str],
) -> tuple[dict[str, str], Path | None]:
    if dev_unsafe:
        env = {
            **dict(session_env),
            "SKILL_DATA_DIR": str(data_dir),
            "SKILL_OUTPUT_DIR": str(output_dir),
        }
        env["PATH"] = session_env.get("PATH", os.environ.get("PATH", os.defpath))
        dev_unsafe_cwd = draft_root / cwd_rel
    else:
        env = {
            **dict(session_env),
            "SKILL_DATA_DIR": "/workspace/data",
            "SKILL_OUTPUT_DIR": f"/workspace/outputs/{request.execution_id or 'shell'}",
            "PATH": _session_path(session_env),
        }
        dev_unsafe_cwd = None
    return env, dev_unsafe_cwd


def _session_path(session_env: Mapping[str, str]) -> str:
    socket = session_env.get("MUAD_SESSION_SOCKET", "")
    command_dir = PurePosixPath(socket).parent.as_posix() if socket else ""
    if command_dir and command_dir != ".":
        return f"{command_dir}:{SANDBOX_DEFAULT_PATH}"
    return SANDBOX_DEFAULT_PATH


@dataclass(frozen=True, slots=True)
class _FileStamp:
    size: int
    mode: int
    checksum: str


def _snapshot_tree(root: Path) -> dict[str, _FileStamp]:
    stamps: dict[str, _FileStamp] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if _ignored(relative):
            continue
        if path.is_symlink():
            raise DraftShellError("DRAFT_PATH_INVALID", f"draft contains a symlink: {relative}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise DraftShellError("DRAFT_PATH_INVALID", f"draft contains a special file: {relative}")
        stat = path.stat()
        stamps[relative] = _FileStamp(
            size=stat.st_size,
            mode=stat.st_mode & 0o777,
            checksum=_checksum_file(path),
        )
    return stamps


def _collect_changes(
    root: Path,
    baseline: Mapping[str, _FileStamp],
    *,
    max_file_bytes: int,
    max_total_bytes: int,
    max_files: int,
) -> tuple[list[DraftShellChange], list[str]]:
    after = _snapshot_tree(root)
    if len(after) > max_files:
        raise DraftShellError("DRAFT_QUOTA_EXCEEDED", f"draft has more than {max_files} files")
    if sum(stamp.size for stamp in after.values()) > max_total_bytes:
        raise DraftShellError("DRAFT_QUOTA_EXCEEDED", "draft exceeds the total size limit")
    changes: list[DraftShellChange] = []
    for relative, stamp in after.items():
        if baseline.get(relative) == stamp:
            continue
        _validate_change_path(relative)
        if stamp.mode & 0o111:
            raise DraftShellError(
                "DRAFT_PATH_INVALID", f"draft shell cannot write executable files: {relative}"
            )
        if PurePosixPath(relative).suffix.lower() not in DRAFT_SHELL_ALLOWED_EXTENSIONS:
            raise DraftShellError(
                "DRAFT_PATH_INVALID", f"draft shell cannot write this file type: {relative}"
            )
        if stamp.size > max_file_bytes:
            raise DraftShellError(
                "DRAFT_QUOTA_EXCEEDED", f"draft file exceeds {max_file_bytes} bytes: {relative}"
            )
        changes.append(DraftShellChange(path=relative, content=(root / relative).read_bytes()))
    deletions = sorted(set(baseline) - set(after))
    for relative in deletions:
        _validate_change_path(relative)
    return changes, deletions


def _validate_change_path(relative: str) -> None:
    if len(relative) > DRAFT_SHELL_PATH_LIMIT or "\x00" in relative or "\\" in relative:
        raise DraftShellError("DRAFT_PATH_INVALID", f"invalid draft path: {relative}")
    pure = PurePosixPath(relative)
    if pure.is_absolute() or ".." in pure.parts or not pure.parts:
        raise DraftShellError("DRAFT_PATH_INVALID", f"invalid draft path: {relative}")


def _ignored(relative: str) -> bool:
    pure = PurePosixPath(relative)
    if any(part in DRAFT_SHELL_IGNORED_DIRS for part in pure.parts):
        return True
    return pure.suffix.lower() in DRAFT_SHELL_IGNORED_SUFFIXES


def _checksum_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = [
    "DRAFT_SHELL_ALLOWED_EXTENSIONS",
    "DRAFT_SHELL_DEFAULT_TIMEOUT_SEC",
    "DRAFT_SHELL_IGNORED_DIRS",
    "DRAFT_SHELL_IGNORED_SUFFIXES",
    "DRAFT_SHELL_MOUNT_ROOT",
    "DRAFT_SHELL_PATH_LIMIT",
    "DRAFT_SHELL_TEMP_PREFIX",
    "DraftShellApplyResult",
    "DraftShellArchive",
    "DraftShellChange",
    "DraftShellError",
    "DraftShellRequest",
    "DraftShellResult",
    "DraftShellRunner",
    "DraftShellStore",
    "DraftShellWorkspaceStore",
    "extract_draft_archive",
]
