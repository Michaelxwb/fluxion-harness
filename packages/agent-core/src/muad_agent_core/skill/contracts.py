"""Skill 执行的公共值对象与 ``SkillExecutor`` 协议。

这个模块只依赖标准库与共享参数校验：Runtime/Worker 与真实 bwrap 验收探针都直接导入它，
避免因为平台 SDK/数据库驱动的导入副作用而把执行契约绑死在宿主进程里。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from muad_contracts.skill_invocation import validate_skill_argv
from muad_contracts.skill_results import (
    FrozenSkillResultContract,
    SkillBusinessConclusion,
    SkillCallStatus,
)
from muad_skill_sdk.path_safety import (
    UnsafePathError,
    assert_no_symlink_chain,
    canonical_root,
    open_file_no_follow,
)

from ..sandbox.workspace import task_attempt_directory

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查导入，运行时不加载平台 SDK
    from muad_platform_sdk.egress_ipc import InvocationEgressBroker
    from muad_platform_sdk.skill_access import SkillPlatformContext

#: stdout/stderr 单流上限（字节）；与 SandboxSpec 的默认上限同口径。
MAX_OUTPUT_BYTES = 64 * 1024
#: Skill 结果边界通知（闭集；优先级 path > directory limit > stream limit）。
SKILL_STDOUT_LIMIT = "SKILL_STDOUT_LIMIT"
SANDBOX_OUTPUT_LIMIT = "SANDBOX_OUTPUT_LIMIT"
SKILL_OUTPUT_PATH_INVALID = "SKILL_OUTPUT_PATH_INVALID"
OUTPUT_NOTICE_PRIORITY: tuple[str, ...] = (
    SKILL_OUTPUT_PATH_INVALID,
    SANDBOX_OUTPUT_LIMIT,
    SKILL_STDOUT_LIMIT,
)
DEFAULT_OUTPUT_MAX_FILES = 100
DEFAULT_OUTPUT_MAX_FILE_BYTES = 16 * 1024 * 1024
DEFAULT_OUTPUT_MAX_TOTAL_BYTES = 64 * 1024 * 1024
class SkillExecutionStatus(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"
    CANCELLED = "CANCELLED"


class SkillResultContractState(StrEnum):
    """显式结果契约的三态：校验通过/失败/因输出截断无法完成校验。"""

    PASSED = "PASSED"
    FAILED = "FAILED"
    UNVERIFIED_DUE_TO_TRUNCATION = "UNVERIFIED_DUE_TO_TRUNCATION"


class ProfileFailureCause(StrEnum):
    """结果契约失败原因：显式契约校验失败 vs 仅由输出截断诱发。"""

    CONTRACT = "CONTRACT"
    TRUNCATION = "TRUNCATION"


class SkillExecutionError(RuntimeError):
    """执行器拒绝执行或沙箱不可用。``message`` 保留给工具层作为错误码/原因。

    ``detail`` 只在**平台非正常响应**（HTTP 非 2xx / 业务 code≠0）时携带可读原因，
    由适配器采集并擦除凭据值后逐层透传到工具结果；成功路径与其它失败恒为 None。
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        detail: dict[str, object] | None = None,
        retryable: bool = False,
        platform_sessions: dict[str, object] | None = None,
        outcome_known: bool = True,
    ) -> None:
        self.message = message
        self.code = code or message
        self.detail = detail
        #: 只有**可重试**失败（网络/超时/5xx/429）才为 True；确定性失败第一次即终止 Run。
        self.retryable = retryable
        #: 预登录/批量获取的逐平台最后报告；只含安全投影，不落盘。
        self.platform_sessions = platform_sessions
        #: False = the execution boundary may have been crossed but the result is unknown.
        self.outcome_known = outcome_known
        super().__init__(message)


class SkillOutputLimitError(SkillExecutionError):
    """输出目录超过文件数/单文件/总大小上限；``partial`` 是已扫描到的安全产物。"""

    def __init__(self, message: str, *, partial: tuple[OutputFile, ...] = ()) -> None:
        super().__init__(message, code="SANDBOX_OUTPUT_LIMIT")
        self.partial = partial


class SkillOutputPathError(SkillExecutionError):
    """输出目录根链或形状不符合受信 workspace；拒绝登记任何产物。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="SKILL_OUTPUT_PATH_INVALID")


class SkillArtifactResolver(Protocol):
    async def ensure(self, *, artifact_id: str, storage_key: str, checksum: str) -> Path: ...


class SkillExecutor(Protocol):
    """唯一执行协议：Runtime/Worker 都只调用 ``execute(request)``。"""

    async def execute(self, request: SkillExecutionRequest) -> SkillExecutionResult: ...


class SkillExecutionObserver(Protocol):
    def __call__(self, event: SkillExecutionEvent) -> None: ...


@dataclass(frozen=True, slots=True)
class OutputLimits:
    max_files: int = DEFAULT_OUTPUT_MAX_FILES
    max_file_bytes: int = DEFAULT_OUTPUT_MAX_FILE_BYTES
    max_total_bytes: int = DEFAULT_OUTPUT_MAX_TOTAL_BYTES

    def __post_init__(self) -> None:
        for name in ("max_files", "max_file_bytes", "max_total_bytes"):
            if getattr(self, name) <= 0:
                raise ValueError(f"output limit {name} must be positive")


@dataclass(frozen=True, slots=True)
class OutputFile:
    """``SKILL_OUTPUT_DIR`` 内一个可交付文件的登记事实。"""

    relative_path: str
    size: int
    checksum: str
    path: Path
    #: Trusted workspace root used to reopen the file without following symlinks.
    workspace_root: Path | None = None


@dataclass(frozen=True, slots=True)
class SkillReviewTarget:
    """Private immutable snapshot owned by the trusted execution host."""

    root: Path
    draft_id: str
    revision: int
    fingerprint: str
    files: int


@dataclass(frozen=True, slots=True)
class SkillExecutionRequest:
    ready_dir: Path
    input: Mapping[str, Any]
    timeout_sec: float
    #: 服务端记录的唯一来源（SYSTEM/ADMIN/USER）；缺失/非法时执行器拒绝执行。
    source: str | None = None
    #: 绑定到沙箱 ``/workspace`` 的 user+Agent 目录；缺省时创建一次性临时目录。
    workspace_dir: Path | None = None
    #: 本次执行 id：``outputs/<execution_id>``，Task 在其下按 attempt 隔离。
    execution_id: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    cancel_event: asyncio.Event | None = None
    budget_exhausted_event: asyncio.Event | None = None
    #: 仅可信宿主构造；脚本只获得专属 socket，不获得身份或 Redis 凭据。
    egress_broker: InvocationEgressBroker | None = field(default=None, repr=False)
    script: Path | None = None
    platform_context: SkillPlatformContext | None = None
    output_limits: OutputLimits = field(default_factory=OutputLimits)
    #: Business CLI arguments appended after the selected script, never parsed by a shell.
    argv: tuple[str, ...] = ()
    result_contract: FrozenSkillResultContract | None = None
    review_target: SkillReviewTarget | None = None
    task_attempt: int | None = None
    #: 执行风险等级（high/normal）；`high` 要求 bwrap 隔离（RULE-D7），缺失/非法按 high fail-safe。
    #: 默认也必须是 high：调用方漏传时不能静默降级成 normal。
    risk_level: str = "high"

    def __post_init__(self) -> None:
        object.__setattr__(self, "argv", validate_skill_argv(self.argv))
        risk = str(self.risk_level).strip().lower()
        object.__setattr__(self, "risk_level", risk if risk in {"high", "normal"} else "high")
        if self.egress_broker is not None and (
            self.budget_exhausted_event is not None or
            (self.platform_context is not None and self.platform_context.budget_scope is not None)
        ):
            raise SkillExecutionError("EGRESS_SCOPE_CONFLICT")



@dataclass(frozen=True, slots=True)
class SkillExecutionResult:
    status: SkillExecutionStatus
    stdout: str = ""
    stderr: str = ""
    result: Mapping[str, Any] | None = None
    duration_ms: int = 0
    exit_code: int | None = None
    outputs: tuple[OutputFile, ...] = ()
    #: 产物被拒绝/截断时的可见标记（如 ``SANDBOX_OUTPUT_LIMIT``）；None 表示全部登记。
    output_notice: str | None = None
    #: stdout/stderr 采集是否被上限截断；证据 preview 必须可见地标注不完整。
    output_truncated: bool = False
    #: 本次执行实际使用的 workspace（临时目录也会返回，调用方负责后续生命周期）。
    workspace_dir: Path | None = None
    #: 有平台失败时附带的逐平台报告；正常成功为空。
    platform_sessions: dict[str, object] | None = None
    platform_window_limited: bool = False
    execution_status: SkillCallStatus | None = None
    business_conclusion: SkillBusinessConclusion | None = None
    result_error_code: str | None = None
    execution_started: bool | None = None
    #: 沙箱进程可信完成事实：未遭宿主强制终止且自然退出 0；流截断不改变该事实。
    process_completed: bool = False
    terminated_by_host: bool = False
    #: 兼容显式完成事实（设置后优先于 process_completed/terminated_by_host 的组合）。
    completion_proven: bool | None = None
    #: 显式结果契约状态与失败原因（仅在有/需校验结果契约时设置）。
    contract_state: SkillResultContractState | None = None
    profile_failure_cause: ProfileFailureCause | None = None

    @property
    def output_complete(self) -> bool:
        if self.completion_proven is not None:
            return self.completion_proven and not self.terminated_by_host
        return self.process_completed and not self.terminated_by_host and self.exit_code == 0


@dataclass(frozen=True, slots=True)
class SkillExecutionEvent:
    """结构化执行事件：审计/指标只消费这里，不解析 stdout。"""

    source: str
    status: SkillExecutionStatus
    duration_ms: int
    exit_code: int | None = None
    output_count: int = 0
    output_notice: str | None = None


def checksum_file(path: Path, *, chunk_bytes: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(chunk_bytes), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def checksum_and_size_no_follow(
    root: Path | str,
    parts: Iterable[str | os.PathLike[str]],
    *,
    chunk_bytes: int = 1024 * 1024,
) -> tuple[str, int]:
    """从受信根逐级打开普通文件，返回 checksum 与真实大小；拒绝任何 symlink 组件。"""
    descriptor = open_file_no_follow(root, parts)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise UnsafePathError("target is not a regular file")
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(chunk_bytes), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest(), info.st_size


def _validated_output_root(
    output_dir: Path | str, workspace_root: Path | str, task_attempt: int | None
) -> Path | None:
    try:
        trusted = canonical_root(workspace_root)
        output_root = assert_no_symlink_chain(trusted, output_dir, require_target=True)
    except FileNotFoundError:
        return None
    except UnsafePathError as exc:
        raise SkillOutputPathError(f"invalid skill output path: {output_dir}") from exc
    parts = output_root.relative_to(trusted).parts
    attempt_suffix = () if task_attempt is None else (task_attempt_directory(task_attempt),)
    if len(parts) < 2 or parts[0] != "outputs" or parts[2:] != attempt_suffix:
        raise SkillOutputPathError(f"invalid skill output directory for execution: {output_dir}")
    if not stat.S_ISDIR(os.stat(output_root, follow_symlinks=False).st_mode):
        raise SkillOutputPathError(f"skill output path is not a directory: {output_dir}")
    return output_root


def collect_outputs(
    output_dir: Path | str | None,
    limits: OutputLimits | None = None,
    *,
    workspace_root: Path | str,
    task_attempt: int | None = None,
) -> tuple[OutputFile, ...]:
    """从可信工作区扫描本次 Skill 输出，超限时保留已核实的文件。"""
    if output_dir is None:
        return ()
    output_root = _validated_output_root(output_dir, workspace_root, task_attempt)
    if output_root is None:
        return ()
    trusted_root = canonical_root(workspace_root)
    effective = limits or OutputLimits()
    files: list[OutputFile] = []
    total = 0
    for current, directories, names in os.walk(output_root, followlinks=False):
        current_path = Path(current)
        # 显式剪掉 symlink 目录：os.walk 在 followlinks=False 下仍会列出它，但不该被遍历。
        directories[:] = sorted(
            name for name in directories if not (current_path / name).is_symlink()
        )
        for name in sorted(names):
            candidate = current_path / name
            if candidate.is_symlink():
                continue
            try:
                info = os.stat(candidate, follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            size = info.st_size
            if (
                len(files) >= effective.max_files
                or size > effective.max_file_bytes
                or total + size > effective.max_total_bytes
            ):
                raise SkillOutputLimitError(
                    f"skill outputs exceed limits under {output_root}",
                    partial=tuple(files),
                )
            total += size
            files.append(
                OutputFile(
                    relative_path=candidate.relative_to(output_root).as_posix(),
                    size=size,
                    checksum=checksum_file(candidate),
                    path=candidate,
                    workspace_root=trusted_root,
                )
            )
    return tuple(files)


async def collect_outputs_async(
    output_dir: Path | str | None,
    limits: OutputLimits | None = None,
    *,
    workspace_root: Path | str,
    task_attempt: int | None = None,
) -> tuple[OutputFile, ...]:
    return await asyncio.to_thread(
        collect_outputs, output_dir, limits, workspace_root=workspace_root, task_attempt=task_attempt
    )


__all__ = [
    "DEFAULT_OUTPUT_MAX_FILES",
    "DEFAULT_OUTPUT_MAX_FILE_BYTES",
    "DEFAULT_OUTPUT_MAX_TOTAL_BYTES",
    "MAX_OUTPUT_BYTES",
    "OutputFile",
    "OutputLimits",
    "SkillArtifactResolver",
    "SkillExecutionError",
    "SkillExecutionEvent",
    "SkillExecutionObserver",
    "SkillExecutionRequest",
    "SkillExecutionResult",
    "SkillExecutionStatus",
    "SkillExecutor",
    "SkillOutputLimitError",
    "SkillOutputPathError",
    "checksum_file",
    "collect_outputs",
    "collect_outputs_async",
]
