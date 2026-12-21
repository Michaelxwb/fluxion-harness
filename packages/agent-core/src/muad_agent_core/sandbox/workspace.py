"""Workspace 路径、租约与目录契约：Runtime/Worker 共用的唯一实现。

把启动设置变成可校验的目录布局（tenant/user/agent），并把「元数据 acquire/release」
与「PVC 目录创建」收口在 ``WorkspaceStore``。数据库访问通过 ``WorkspaceMetadataStore``
协议注入，本模块保持 stdlib-only，便于在真实 bwrap 探针/容器内复用。

约定：

- 只创建并挂载**当前 user + Agent** 目录；workspace 根（PVC 根）永远不进入沙箱。
- ``data/`` 跨执行持久；``outputs/{execution_id}/`` 每次执行独立。
- 沙箱内固定看到 ``/workspace/data`` 与 ``/workspace/outputs/{execution_id}``；
  空 root / 空路径必须在装配处显式失败，绝不回落到 cwd 或根目录。
- 输出文件由生产者先写临时文件再 ``os.replace``，避免执行中途被杀时留下半文件。
"""

from __future__ import annotations

import asyncio
import os
import stat
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from muad_logging import get_logger

from ..messages import agent_message

MIB = 1024 * 1024
DAY_SECONDS = 24 * 60 * 60
WORKSPACE_MOUNT = "/workspace"
WORKSPACE_DATA_MOUNT = f"{WORKSPACE_MOUNT}/data"
#: Platform-owned draft/metadata entries under the agent root; never exposed to production sandboxes.
WORKSPACE_DRAFT_ENTRIES: tuple[str, ...] = ("skill-drafts", "draft-tests")
WORKSPACE_STATE_ACTIVE = "ACTIVE"
#: 达到某个配额维度的 80% 时提示接近上限，不阻塞。
WORKSPACE_QUOTA_WARNING_RATIO = 0.8

logger = get_logger("muad_agent_core.sandbox.workspace")


def task_attempt_directory(attempt: int) -> str:
    """同一 Task 的续接共享目录，重新执行隔离旧文件。"""
    return f"attempt-{attempt}"


class WorkspaceSettings(Protocol):
    workspace_root: str
    workspace_quota_mib: int
    workspace_user_quota_mib: int
    workspace_file_limit: int
    workspace_data_ttl_days: int


class WorkspaceError(RuntimeError):
    """Workspace 元数据/目录不可用；error code 走既有 ``WORKSPACE_*`` 契约。"""

    code = "WORKSPACE_UNAVAILABLE"

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class WorkspaceUnavailable(WorkspaceError):
    code = "WORKSPACE_UNAVAILABLE"


class WorkspaceDeleting(WorkspaceError):
    code = "WORKSPACE_DELETING"


class WorkspaceQuotaExceeded(WorkspaceError):
    """配额已超出；调用方必须拒绝本次执行，不得静默截断或继续写入。"""

    code = "WORKSPACE_QUOTA_EXCEEDED"

    def __init__(
        self,
        reason: str,
        *,
        size_bytes: int = 0,
        file_count: int = 0,
        user_size_bytes: int = 0,
        user_file_count: int = 0,
        limits: WorkspaceQuotaPolicy | None = None,
    ) -> None:
        self.limits = limits
        self.reason = reason
        self.size_bytes = size_bytes
        self.file_count = file_count
        self.user_size_bytes = user_size_bytes
        self.user_file_count = user_file_count
        super().__init__(
            f"workspace quota exceeded ({reason}): "
            f"size={size_bytes} files={file_count} "
            f"user_size={user_size_bytes} user_files={user_file_count}"
        )


@dataclass(frozen=True, slots=True)
class WorkspaceUsage:
    """一次扫描/聚合得到的 workspace 用量。"""

    size_bytes: int = 0
    file_count: int = 0
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class WorkspaceQuotaPolicy:
    """单 workspace + 单用户聚合 + 文件数上限（值来自 ``WORKSPACE_*`` 启动配置）。"""

    workspace_bytes: int
    user_bytes: int
    file_limit: int

    def __post_init__(self) -> None:
        if self.workspace_bytes <= 0 or self.user_bytes <= 0 or self.file_limit <= 0:
            raise ValueError("workspace quota limits must be positive")

    @classmethod
    def from_layout(cls, layout: WorkspaceLayout) -> WorkspaceQuotaPolicy:
        return cls(
            workspace_bytes=layout.quota_bytes,
            user_bytes=layout.user_quota_bytes,
            file_limit=layout.file_limit,
        )

    def ensure_allowed(
        self, workspace: WorkspaceUsage, user: WorkspaceUsage
    ) -> None:
        """超过（不是等于）上限才拒绝；上限即允许到达的最大值。"""
        reason = ""
        if workspace.size_bytes > self.workspace_bytes:
            reason = "workspace_size"
        elif workspace.file_count > self.file_limit:
            reason = "workspace_files"
        elif user.size_bytes > self.user_bytes:
            reason = "user_size"
        elif user.file_count > self.file_limit:
            reason = "user_files"
        if reason:
            raise WorkspaceQuotaExceeded(
                reason,
                size_bytes=workspace.size_bytes,
                file_count=workspace.file_count,
                user_size_bytes=user.size_bytes,
                user_file_count=user.file_count, limits=self,
            )

    def warning(
        self, workspace: WorkspaceUsage, user: WorkspaceUsage
    ) -> WorkspaceQuotaWarning | None:
        """纯比较已有用量：达到任一维度的 80% 时返回告警，不新增读取。"""
        candidates = (
            ("workspace_size", workspace.size_bytes / self.workspace_bytes),
            ("workspace_files", workspace.file_count / self.file_limit),
            ("user_size", user.size_bytes / self.user_bytes),
            ("user_files", user.file_count / self.file_limit),
        )
        reason, ratio = max(candidates, key=lambda item: item[1])
        if ratio < WORKSPACE_QUOTA_WARNING_RATIO:
            return None
        return WorkspaceQuotaWarning(
            reason=reason,
            ratio=ratio,
            workspace=workspace,
            user=user,
            limits=self,
        )


@dataclass(frozen=True, slots=True)
class WorkspaceQuotaWarning:
    """达到告警阈值时的只读事实；由工具层按默认语言渲染。"""

    reason: str
    ratio: float
    workspace: WorkspaceUsage
    user: WorkspaceUsage
    limits: WorkspaceQuotaPolicy


def quota_warning_used_and_limit(
    warning: WorkspaceQuotaWarning,
) -> tuple[int, int | str]:
    """告警命中的实际值与上限；与 Runtime 既有展示口径一致。"""
    if warning.reason == "workspace_size":
        return warning.workspace.size_bytes, warning.limits.workspace_bytes
    if warning.reason == "workspace_files":
        return warning.workspace.file_count, warning.limits.file_limit
    if warning.reason == "user_size":
        return warning.user.size_bytes, warning.limits.user_bytes
    return warning.user.file_count, warning.limits.file_limit


def quota_warning_text(
    warning: WorkspaceQuotaWarning, locale: str | None = None
) -> str:
    """按 Runtime 同一词条渲染告警；Worker 不再读取不存在的字段。"""
    used, limit = quota_warning_used_and_limit(warning)
    return agent_message(
        "workspace.quota_warning",
        locale,
        reason=agent_message(f"workspace.quota_reason.{warning.reason}", locale),
        used=used,
        limit=limit,
        command=agent_message("workspace.quota_cleanup_command", locale),
    )


def scan_workspace_usage(
    directory: Path | str, *, file_limit: int | None = None
) -> WorkspaceUsage:
    """扫描目录的**逻辑大小**和文件数；不跟随 symlink，也不越过根目录。

    文件数超过 ``file_limit`` 时提前返回 ``file_count=file_limit+1``：用于配额判定只需要
    知道“已超限”，不应为一个恶意目录遍历到无限深。目录不可读时抛
    ``WorkspaceUnavailable``（fail closed），单个文件在扫描中消失则跳过。
    """
    root = Path(directory)
    if not root.exists():
        return WorkspaceUsage()
    if not root.is_dir():
        raise WorkspaceUnavailable(f"workspace path is not a directory: {root}")

    size_bytes = 0
    file_count = 0
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                snapshot = list(entries)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise WorkspaceUnavailable(
                f"workspace directory is unreadable: {current}"
            ) from exc
        for entry in snapshot:
            try:
                metadata = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise WorkspaceUnavailable(
                    f"workspace entry is unreadable: {entry.path}"
                ) from exc
            if stat.S_ISDIR(metadata.st_mode):
                pending.append(Path(entry.path))
                continue
            file_count += 1
            size_bytes += int(metadata.st_size)
            if file_limit is not None and file_count > file_limit:
                return WorkspaceUsage(
                    size_bytes=size_bytes,
                    file_count=file_count,
                    truncated=True,
                )
    return WorkspaceUsage(size_bytes=size_bytes, file_count=file_count)


class WorkspaceUsageStore(Protocol):
    """配额判定/用量回写的最小读写协议（实现方负责 PG 事务）。"""

    async def workspace_usage(self, workspace_id: uuid.UUID) -> WorkspaceUsage: ...

    async def user_usage(self, tenant_id: str, user_id: str) -> WorkspaceUsage: ...

    async def record_usage(
        self, workspace_id: uuid.UUID, usage: WorkspaceUsage
    ) -> None: ...


def _safe_component(value: str, label: str) -> str:
    text = str(value)
    if not text or text in {".", ".."} or "/" in text or "\\" in text or "\x00" in text:
        raise ValueError(f"invalid workspace {label}: {value!r}")
    return text


@dataclass(frozen=True, slots=True)
class WorkspaceLayout:
    root: Path
    quota_bytes: int
    user_quota_bytes: int
    file_limit: int
    data_ttl_seconds: int

    def __post_init__(self) -> None:
        text = str(self.root).strip()
        if not text or text in {".", "/"}:
            raise ValueError(
                "workspace root must be an explicit directory; refusing to use the "
                "current directory or filesystem root"
            )

    def workspace_dir(self, *, tenant_id: str, user_id: str, agent_id: str) -> Path:
        return (
            self.root
            / _safe_component(tenant_id, "tenant_id")
            / _safe_component(user_id, "user_id")
            / _safe_component(agent_id, "agent_id")
        )

    def data_dir(self, *, tenant_id: str, user_id: str, agent_id: str) -> Path:
        return self.workspace_dir(
            tenant_id=tenant_id, user_id=user_id, agent_id=agent_id
        ) / "data"

    def output_dir(
        self, *, tenant_id: str, user_id: str, agent_id: str, execution_id: str
    ) -> Path:
        return self.workspace_dir(
            tenant_id=tenant_id, user_id=user_id, agent_id=agent_id
        ) / "outputs" / _safe_component(execution_id, "execution_id")


def workspace_layout_from_settings(settings: WorkspaceSettings) -> WorkspaceLayout:
    """读取 ``WORKSPACE_*`` 启动项；单位换算只在装配处做一次。"""
    root = str(settings.workspace_root).strip()
    if not root:
        raise ValueError("workspace_root must not be empty")
    return WorkspaceLayout(
        root=Path(root),
        quota_bytes=settings.workspace_quota_mib * MIB,
        user_quota_bytes=settings.workspace_user_quota_mib * MIB,
        file_limit=settings.workspace_file_limit,
        data_ttl_seconds=settings.workspace_data_ttl_days * DAY_SECONDS,
    )


@dataclass(frozen=True, slots=True)
class WorkspaceLeaseRecord:
    """数据库中的活跃租约（不含路径；路径由 ``WorkspaceStore`` 补齐）。"""

    id: uuid.UUID
    workspace_id: uuid.UUID
    execution_id: str
    lease_until: datetime


class WorkspaceMetadataStore(Protocol):
    """``task.workspace`` / ``task.workspace_lease`` 的最小读写协议。

    实现方必须保证：

    - 同一 tenant+user+agent 只复用一条活跃 workspace；
    - 同一 workspace 的 execution_id 租约幂等更新，不产生重复活跃行；
    - workspace 非 ACTIVE（DELETING/DELETED）时拒绝执行，抛
      ``WorkspaceDeleting``，绝不自动恢复。
    """

    async def acquire(
        self,
        *,
        tenant_id: str,
        user_id: str,
        agent_id: str,
        execution_id: str,
        run_id: str,
        task_id: str,
        lease_sec: float,
    ) -> WorkspaceLeaseRecord: ...

    async def release(self, lease_id: uuid.UUID) -> None: ...


@dataclass(frozen=True, slots=True)
class WorkspaceLease:
    """一次执行的 workspace 句柄：目录、租约和沙箱内可见路径。"""

    id: uuid.UUID
    workspace_id: uuid.UUID
    execution_id: str
    lease_until: datetime
    workspace_dir: Path
    data_dir: Path
    output_dir: Path
    data_mount: str
    output_mount: str
    workspace_mount: str
    quota_warning: WorkspaceQuotaWarning | None = None


class WorkspaceStore:
    """把元数据租约与 PVC 目录绑定在一起；不碰 artifacts/PVC 根之外的目录。"""

    def __init__(
        self,
        *,
        layout: WorkspaceLayout,
        metadata: WorkspaceMetadataStore,
        sandbox_mount: str | None = WORKSPACE_MOUNT,
        quota: WorkspaceQuotaPolicy | None = None,
        usage: WorkspaceUsageStore | None = None,
        on_quota_rejected: Callable[[], None] | None = None,
    ) -> None:
        if (quota is None) != (usage is None):
            raise ValueError("workspace quota and usage store must be configured together")
        self._layout = layout
        self._metadata = metadata
        self._mount = sandbox_mount
        self._quota = quota
        self._usage = usage
        self._on_quota_rejected = on_quota_rejected

    async def acquire(
        self,
        *,
        tenant_id: str,
        user_id: str,
        agent_id: str,
        execution_id: str,
        run_id: str = "",
        task_id: str = "",
        lease_sec: float = 300.0,
        prepare: Callable[[Path], None] | None = None,
        quota_exempt: bool = False,
    ) -> WorkspaceLease:
        if lease_sec <= 0:
            raise WorkspaceUnavailable("workspace lease_sec must be positive")
        workspace_dir, data_dir, output_dir = self._directory_paths(
            tenant_id, user_id, agent_id, execution_id
        )
        combined = getattr(self._metadata, "acquire_with_quota", None)
        warning: WorkspaceQuotaWarning | None = None
        combined_used = False
        if callable(combined):
            try:
                record, warning = await combined(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    agent_id=agent_id,
                    execution_id=execution_id,
                    run_id=run_id,
                    task_id=task_id,
                    lease_sec=lease_sec,
                    quota=None if quota_exempt else self._quota,
                    quota_exempt=quota_exempt,
                )
            except WorkspaceQuotaExceeded as exc:
                self._log_quota_rejected(exc, tenant_id, user_id, agent_id)
                raise
            combined_used = True
        else:
            record = await self._metadata.acquire(
                tenant_id=tenant_id,
                user_id=user_id,
                agent_id=agent_id,
                execution_id=execution_id,
                run_id=run_id,
                task_id=task_id,
                lease_sec=lease_sec,
            )
        try:
            if prepare is not None:
                await self._prepare_workspace(record.workspace_id, workspace_dir, prepare)
            if not combined_used:
                warning = await self._ensure_quota(
                    record, tenant_id, user_id, agent_id, quota_exempt=quota_exempt
                )
            data_dir.mkdir(parents=True, exist_ok=True)
            output_dir.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError) as exc:
            await self._release_quietly(record.id)
            raise WorkspaceUnavailable(f"workspace directory is unavailable: {exc}") from exc
        except BaseException:
            await self._release_quietly(record.id)
            raise
        return self._lease(record, workspace_dir, data_dir, output_dir, quota_warning=warning)

    async def _prepare_workspace(
        self, workspace_id: uuid.UUID, directory: Path, prepare: Callable[[Path], None]
    ) -> None:
        task = asyncio.create_task(asyncio.to_thread(prepare, directory))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # 线程中的清理不可取消；结束前必须继续持有租约与调用方的草稿锁。
            try:
                await task
            except Exception as exc:  # noqa: BLE001 - 保留原取消，清理失败可见
                logger.warning("workspace_prepare_failed_during_cancel error=%s", type(exc).__name__)
            raise
        return None

    def _directory_paths(
        self, tenant_id: str, user_id: str, agent_id: str, execution_id: str
    ) -> tuple[Path, Path, Path]:
        try:
            workspace = self._layout.workspace_dir(tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
            output = self._layout.output_dir(
                tenant_id=tenant_id, user_id=user_id, agent_id=agent_id, execution_id=execution_id
            )
            return workspace, workspace / "data", output
        except ValueError as exc:
            raise WorkspaceUnavailable(str(exc)) from exc

    def _lease(
        self,
        record: WorkspaceLeaseRecord,
        workspace_dir: Path,
        data_dir: Path,
        output_dir: Path,
        *,
        quota_warning: WorkspaceQuotaWarning | None = None,
    ) -> WorkspaceLease:
        workspace_mount = self._mount or str(workspace_dir)
        if self._mount is None:
            data_mount, output_mount = str(data_dir), str(output_dir)
        else:
            base = self._mount.rstrip("/") or "/"
            data_mount = f"{base}/data"
            output_mount = f"{base}/outputs/{record.execution_id}"
        return WorkspaceLease(
            id=record.id,
            workspace_id=record.workspace_id,
            execution_id=record.execution_id,
            lease_until=record.lease_until,
            workspace_dir=workspace_dir,
            data_dir=data_dir,
            output_dir=output_dir,
            data_mount=data_mount,
            output_mount=output_mount,
            workspace_mount=workspace_mount,
            quota_warning=quota_warning,
        )

    async def refresh_usage(self, lease: WorkspaceLease) -> WorkspaceUsage | None:
        """执行后统计：扫描当前目录并回写元数据；未配置 usage store 时为空操作。"""
        return await self._refresh_usage(lease.workspace_id, lease.workspace_dir)

    async def _refresh_usage(self, workspace_id: uuid.UUID, workspace_dir: Path) -> WorkspaceUsage | None:
        if self._usage is None:
            return None
        usage = await asyncio.to_thread(
            scan_workspace_usage,
            workspace_dir,
            file_limit=self._layout.file_limit,
        )
        await self._usage.record_usage(workspace_id, usage)
        return usage

    async def release(self, lease: WorkspaceLease) -> None:
        await self._metadata.release(lease.id)

    async def finish(self, lease: WorkspaceLease) -> WorkspaceUsage | None:
        """执行收尾：扫描 usage 与释放租约合并（支持的事务适配器内一次短事务）。"""
        usage: WorkspaceUsage | None = None
        if self._usage is not None:
            try:
                usage = await asyncio.to_thread(
                    scan_workspace_usage,
                    lease.workspace_dir,
                    file_limit=self._layout.file_limit,
                )
            except Exception as exc:  # noqa: BLE001 - 统计失败保留旧 usage，租约仍须释放
                logger.warning(
                    "workspace_usage_scan_failed execution_id=%s error=%s",
                    lease.execution_id,
                    type(exc).__name__,
                )
        combined = getattr(self._metadata, "finish_lease", None)
        if callable(combined):
            await combined(lease.id, lease.workspace_id, usage)
            return usage
        if usage is not None and self._usage is not None:
            await self._usage.record_usage(lease.workspace_id, usage)
        await self._metadata.release(lease.id)
        return usage

    async def _ensure_quota(
        self,
        record: WorkspaceLeaseRecord,
        tenant_id: str,
        user_id: str,
        agent_id: str,
        *,
        quota_exempt: bool = False,
    ) -> WorkspaceQuotaWarning | None:
        if quota_exempt or self._quota is None or self._usage is None:
            return None
        try:
            workspace_usage = await self._usage.workspace_usage(record.workspace_id)
            user_usage = await self._usage.user_usage(tenant_id, str(user_id))
        except WorkspaceError:
            raise
        except Exception as exc:  # noqa: BLE001 - 配额检查失败必须 fail closed
            raise WorkspaceUnavailable("workspace quota check is unavailable") from exc
        try:
            self._quota.ensure_allowed(workspace_usage, user_usage)
        except WorkspaceQuotaExceeded as exc:
            self._log_quota_rejected(exc, tenant_id, user_id, agent_id)
            raise
        warning = self._quota.warning(workspace_usage, user_usage)
        if warning is not None:
            logger.info(
                "workspace_quota_warning",
                extra={
                    "tenant_id": tenant_id,
                    "user_id": str(user_id),
                    "agent_id": str(agent_id),
                    "reason": warning.reason,
                    "ratio": warning.ratio,
                },
            )
        return warning

    def _log_quota_rejected(
        self, exc: WorkspaceQuotaExceeded, tenant_id: str, user_id: str, agent_id: str
    ) -> None:
        logger.warning(
            "workspace_quota_exceeded",
            extra={
                "tenant_id": tenant_id,
                "user_id": str(user_id),
                "agent_id": str(agent_id),
                "reason": exc.reason,
                "size_bytes": exc.size_bytes,
                "file_count": exc.file_count,
                "user_size_bytes": exc.user_size_bytes,
                "user_file_count": exc.user_file_count,
            },
        )
        if self._on_quota_rejected is not None:
            self._on_quota_rejected()

    async def _release_quietly(self, lease_id: uuid.UUID) -> None:
        try:
            await self._metadata.release(lease_id)
        except Exception as exc:  # noqa: BLE001 - 目录失败优先，租约残留需可见
            logger.warning(
                "workspace_lease_release_failed lease_id=%s error=%s", lease_id, type(exc).__name__
            )


__all__ = [
    "DAY_SECONDS",
    "MIB",
    "WORKSPACE_DATA_MOUNT",
    "WORKSPACE_DRAFT_ENTRIES",
    "WORKSPACE_MOUNT",
    "WORKSPACE_STATE_ACTIVE",
    "WorkspaceDeleting",
    "WorkspaceError",
    "WorkspaceLayout",
    "WorkspaceLease",
    "WorkspaceLeaseRecord",
    "WorkspaceMetadataStore",
    "WorkspaceQuotaExceeded",
    "WorkspaceQuotaPolicy",
    "WorkspaceQuotaWarning",
    "WorkspaceSettings",
    "WorkspaceStore",
    "WorkspaceUnavailable",
    "WorkspaceUsage",
    "WorkspaceUsageStore",
    "scan_workspace_usage",
    "task_attempt_directory",
    "workspace_layout_from_settings",
]
