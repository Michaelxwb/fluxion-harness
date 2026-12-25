"""统一沙箱执行器：只读包、独立 workspace、有界输出与产物登记。

所有 Skill 来源（SYSTEM/ADMIN/USER）都走这里。执行器本身不写 READY 缓存，
只把已校验的包目录只读挂到 ``/skill``，把本次执行的 workspace 可写挂到
``/workspace``，并从 ``SKILL_OUTPUT_DIR`` 收集有界产物。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

from muad_logging import get_logger
from muad_platform_sdk.adapter.mss_config import PlatformAuthError
from muad_platform_sdk.egress_ipc_protocol import WINDOW_LIMIT_EXIT, WINDOW_LIMIT_MARKER
from muad_platform_sdk.skill_bridge import PlatformSessionEnvironment, skill_platform_environment
from muad_platform_sdk.skill_egress import ScriptEgressEnvironment, skill_egress_environment
from muad_skill_sdk.path_safety import UnsafePathError, open_dir_no_follow, write_bytes_at
from muad_skill_sdk.skill_package import (
    SkillPackage,
    SkillPackageError,
    locate_package_root,
    resolve_entrypoint,
)
from redis.exceptions import RedisClusterException, RedisError

from ..sandbox import (
    SandboxCancelled,
    SandboxError,
    SandboxLimits,
    SandboxMount,
    SandboxOutputLimit,
    SandboxPolicy,
    SandboxResult,
    SandboxRunner,
    SandboxSpec,
    SandboxStartFailed,
    SandboxTimeout,
    SandboxUnavailable,
    build_sandbox_runner_from_settings,
    sandbox_limits_from_settings,
)
from ..sandbox.workspace import WORKSPACE_DRAFT_ENTRIES, task_attempt_directory
from .contracts import (
    MAX_OUTPUT_BYTES,
    OUTPUT_NOTICE_PRIORITY,
    SANDBOX_OUTPUT_LIMIT,
    SKILL_OUTPUT_PATH_INVALID,
    SKILL_STDOUT_LIMIT,
    OutputFile,
    OutputLimits,
    SkillExecutionError,
    SkillExecutionEvent,
    SkillExecutionObserver,
    SkillExecutionRequest,
    SkillExecutionResult,
    SkillExecutionStatus,
    SkillOutputLimitError,
    SkillOutputPathError,
    collect_outputs_async,
)
from .executor import attach_platform_report, parse_result
from .outputs import assess_skill_outputs
from .result_profiles import ensure_result_entrypoint, review_argv, validate_result_profile
from .selection import SCRIPTS_DIR, SKILL_FILE, sandbox_script_path, script_command, select_script

logger = get_logger("muad_agent_core.skill.sandbox")

VALID_SOURCES = frozenset({"SYSTEM", "ADMIN", "USER"})
_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_WORKSPACE_DATA = "data"
_WORKSPACE_OUTPUTS = "outputs"
#: 沙箱内 broker 目录固定挂载点；每个 bwrap 进程有独立 mount namespace。
SESSION_SANDBOX_ROOT = "/tmp/fx-session"


async def _run_with_budget_stop(
    runner: SandboxRunner, spec: SandboxSpec, exhausted: asyncio.Event | None,
) -> SandboxResult:
    """预算耗尽取消 runner；runner 负责有界回收整个进程组后再退出。"""
    if exhausted is None:
        return await runner.run(spec)
    if exhausted.is_set():
        raise SkillExecutionError("LOCAL_BUDGET_EXHAUSTED", retryable=False)
    running = asyncio.create_task(runner.run(spec))
    stopped = asyncio.create_task(exhausted.wait())
    try:
        done, _ = await asyncio.wait({running, stopped}, return_when=asyncio.FIRST_COMPLETED)
        if stopped in done or exhausted.is_set():
            await _cancel_runner(running)
            raise SkillExecutionError("LOCAL_BUDGET_EXHAUSTED", retryable=False)
        return await running
    finally:
        stopped.cancel()
        if not running.done():
            await _cancel_runner(running)
        await asyncio.gather(stopped, return_exceptions=True)


async def _cancel_runner(running: asyncio.Task[SandboxResult]) -> None:
    if not running.done():
        running.cancel()
    outcomes = await asyncio.gather(running, return_exceptions=True)
    error = outcomes[0]
    if (isinstance(error, Exception) and
            not isinstance(error, (SandboxCancelled, SandboxTimeout, SandboxOutputLimit))):
        raise SkillExecutionError("EGRESS_STOP_UNCONFIRMED", retryable=False) from error


async def _run_controlled(runner: SandboxRunner, spec: SandboxSpec, request: SkillExecutionRequest,
                          egress: ScriptEgressEnvironment) -> SandboxResult:
    stopped = egress.exhausted if egress.exhausted is not None else request.budget_exhausted_event
    confirmed = False
    try:
        if request.egress_broker is not None:
            request.egress_broker.start_child()
        result = await _run_with_budget_stop(runner, spec, stopped)
        confirmed = True
        return result
    except (SandboxCancelled, SandboxTimeout, SandboxOutputLimit, asyncio.CancelledError):
        confirmed = True  # Native runner finishes process cleanup before these outcomes.
        raise
    except SkillExecutionError as exc:
        confirmed = exc.code == "LOCAL_BUDGET_EXHAUSTED"
        raise
    finally:
        if confirmed and request.egress_broker is not None:
            await request.egress_broker.confirm_clients_closed()


#: egress 启动器是平台 trusted 文件；bwrap 内固定只读挂载点必须落在 system mounts
#: （/usr /lib /bin /etc /opt）之外，否则挂载点会创建在只读挂载下而失败。源码态部署
#: （PYTHONPATH 指向 /app）下启动器路径对沙箱不可见，只能通过该挂载点进入沙箱。
EGRESS_LAUNCHER_TARGET = "/muad-egress/muad_egress_launch.py"


def _sandbox_command(script: Path, package_root: Path, dev_unsafe: bool,
                     egress: ScriptEgressEnvironment) -> tuple[str, ...]:
    host_path = os.environ.get("PATH", os.defpath)
    command = (
        *script_command(
            script if dev_unsafe else sandbox_script_path(package_root, script),
            {
                "PATH": host_path
                if dev_unsafe
                else "/opt/python3.12/bin:/usr/local/bin:/usr/bin:/bin"
            },
        ),
    )
    if egress.launcher is not None:
        launcher = str(egress.launcher) if dev_unsafe else EGRESS_LAUNCHER_TARGET
        command = (*command[:4], launcher, *command[4:])
    return command


def _sandbox_environment(request: SkillExecutionRequest, workspace: Path, output_dir: Path,
                         dev_unsafe: bool, session: PlatformSessionEnvironment,
                         egress: ScriptEgressEnvironment) -> dict[str, str]:
    data_dir = workspace / _WORKSPACE_DATA
    return {
        **dict(request.env),
        **session.env,
        **egress.env,
        "SKILL_DATA_DIR": str(data_dir) if dev_unsafe else f"/workspace/{_WORKSPACE_DATA}",
        "SKILL_OUTPUT_DIR": str(output_dir)
        if dev_unsafe
        else f"/workspace/{output_dir.relative_to(workspace).as_posix()}",
    }


def _sandbox_spec(request: SkillExecutionRequest, source: str, package_root: Path, script: Path,
                  workspace: Path, output_dir: Path, execution_id: str, dev_unsafe: bool,
                  session: PlatformSessionEnvironment, egress: ScriptEgressEnvironment,
                  *, allow_dev_unsafe: bool, stdout_limit_bytes: int,
                  limits: SandboxLimits) -> SandboxSpec:
    policy = SandboxPolicy.for_source(
        source, dev_unsafe=allow_dev_unsafe, limits=limits, env_inject=(*session.env, *egress.env),
    )
    offline = script.suffix.lower() != ".py"
    if offline:
        mounts = tuple(m for m in policy.system_mounts if m.target in {"/usr", "/lib", "/lib64", "/bin"})
        policy = replace(policy, system_mounts=mounts)
    return SandboxSpec(
        policy=replace(policy, network=not offline and request.review_target is None),
        command=(
            *_sandbox_command(script, package_root, dev_unsafe, egress),
            *review_argv(request, native=dev_unsafe),
        ),
        workspace_dir=workspace,
        package_dir=package_root,
        hidden_workspace_entries=(
            WORKSPACE_DRAFT_ENTRIES
            if not offline and request.review_target is None
            else ()
        ),
        env=_sandbox_environment(request, workspace, output_dir, dev_unsafe, session, egress),
        timeout_sec=request.timeout_sec,
        output_limit_bytes=stdout_limit_bytes,
        cancel_event=request.cancel_event,
        stdin=json.dumps(dict(request.input), ensure_ascii=False).encode("utf-8"),
        # 生产沙箱的 cwd 是只读包根 /skill；dev-unsafe 也以包根为 cwd，避免
        # 「本机相对路径能跑、进沙箱就找不到文件」的调试/生产错位。
        cwd="/skill",
        dev_unsafe_cwd=package_root,
        mounts=(
            *((SandboxMount(egress.launcher, EGRESS_LAUNCHER_TARGET, readonly=True),)
              if egress.launcher is not None and not dev_unsafe else ()),
            *(SandboxMount(mount.source, mount.target, readonly=mount.readonly) for mount in session.mounts),
            *(SandboxMount(mount.source, mount.target, readonly=mount.readonly) for mount in egress.mounts),
            *((SandboxMount(request.review_target.root, review_argv(request, native=False)[1]),)
              if request.review_target is not None and not dev_unsafe else ()),
        ),
        name=f"skill:{source}:{execution_id}",
    )


def _confirmed_window_limit(sandbox_result: SandboxResult, request: SkillExecutionRequest) -> bool:
    broker = request.egress_broker
    if broker is None or sandbox_result.output_truncated or sandbox_result.exit_code != WINDOW_LIMIT_EXIT:
        return False
    last_line = sandbox_result.stderr.rstrip("\n").rpartition("\n")[2]
    return last_line.startswith(WINDOW_LIMIT_MARKER) and broker.confirms_window_denial(
        last_line.removeprefix(WINDOW_LIMIT_MARKER),
    )


async def _sandbox_outcome(
    runner: SandboxRunner, spec: SandboxSpec, request: SkillExecutionRequest, egress: ScriptEgressEnvironment,
) -> tuple[SandboxResult, SkillExecutionStatus, str | None, bool, bool | None]:
    limited = False
    execution_started: bool | None = True
    try:
        sandbox_result = await _run_controlled(runner, spec, request, egress)
        if sandbox_result.start_failed:
            # bwrap 自身在创建/派生命令前失败：命令没有进入执行阶段，可安全重试。
            status = SkillExecutionStatus.FAILED
            output_notice = "SANDBOX_START_FAILED"
            execution_started = False
            limited = False
        else:
            status = (
                SkillExecutionStatus.SUCCEEDED
                if sandbox_result.exit_code == 0
                else SkillExecutionStatus.FAILED
            )
            output_notice = None
            limited = _confirmed_window_limit(sandbox_result, request)
            if limited:
                stderr = sandbox_result.stderr.rstrip("\n").rpartition("\n")[0]
                sandbox_result = replace(sandbox_result, stderr=stderr.removesuffix("\n"))
    except SandboxOutputLimit as exc:
        sandbox_result = exc.result or SandboxResult(
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=0,
            output_truncated=True,
            terminated_by_host=True,
        )
        status = SkillExecutionStatus.FAILED
        output_notice = SKILL_STDOUT_LIMIT
    except SandboxTimeout as exc:
        sandbox_result = exc.result or SandboxResult(
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=0,
            terminated_by_host=True,
        )
        status = SkillExecutionStatus.TIMED_OUT
        output_notice = None
    except SandboxCancelled as exc:
        sandbox_result = exc.result or SandboxResult(
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=0,
            terminated_by_host=True,
        )
        status = SkillExecutionStatus.CANCELLED
        output_notice = None
    except SandboxStartFailed as exc:
        sandbox_result = exc.result or SandboxResult(
            exit_code=None, stdout="", stderr=str(exc), duration_ms=0
        )
        status = SkillExecutionStatus.FAILED
        output_notice = exc.code
        execution_started = False
    except SandboxUnavailable:
        raise
    except SandboxError as exc:
        execution_started = True if exc.result is not None else None
        sandbox_result = exc.result or SandboxResult(
            exit_code=None, stdout="", stderr=str(exc), duration_ms=0
        )
        status = SkillExecutionStatus.FAILED
        output_notice = None

    return sandbox_result, status, output_notice, limited, execution_started


def _higher_priority_notice(current: str | None, candidate: str) -> str:
    """多故障并存时的闭集通知优先级：路径 > 目录限额 > 流超限。"""
    if current not in OUTPUT_NOTICE_PRIORITY:
        return candidate
    if candidate not in OUTPUT_NOTICE_PRIORITY:
        return current
    return min(
        current,
        candidate,
        key=OUTPUT_NOTICE_PRIORITY.index,
    )


class SandboxedSkillExecutor:
    """``SkillExecutor`` 的沙箱实现；runner 由装配侧显式提供或按 settings 构造。"""

    def __init__(
        self,
        *,
        runner: SandboxRunner | None = None,
        runner_factory: Callable[[], SandboxRunner] | None = None,
        dev_unsafe: bool = False,
        output_limits: OutputLimits | None = None,
        stdout_limit_bytes: int = MAX_OUTPUT_BYTES,
        sandbox_limits: SandboxLimits | None = None,
        observer: SkillExecutionObserver | None = None,
    ) -> None:
        if runner is not None and runner_factory is not None:
            raise ValueError("pass either runner or runner_factory, not both")
        if stdout_limit_bytes <= 0:
            raise ValueError("stdout_limit_bytes must be positive")
        self._runner = runner
        self._runner_factory = runner_factory
        self._dev_unsafe = dev_unsafe
        self._output_limits = output_limits or OutputLimits()
        self._stdout_limit_bytes = stdout_limit_bytes
        self._sandbox_limits = sandbox_limits or SandboxLimits()
        self._observer = observer

    async def execute(self, request: SkillExecutionRequest) -> SkillExecutionResult:
        source = validate_source(request.source)
        package_root = resolve_package_root(request.ready_dir)
        script = select_script(package_root, request.script)
        ensure_result_entrypoint(request, root=package_root, script=script)
        review = request.review_target is not None
        if not review and script.suffix.lower() == ".py":
            return await self._execute_prepared(request, source, package_root, script)
        if review and script.suffix.lower() != ".py":
            raise SkillExecutionError("SKILL_EXECUTION_INVALID")
        # Neither offline scripts nor review reports may observe the shared workspace.
        broker = request.egress_broker
        with tempfile.TemporaryDirectory(prefix="muad-isolated-") as root:
            isolated = replace(
                request, workspace_dir=Path(root), env={}, platform_context=None, egress_broker=None,
                budget_exhausted_event=broker.exhausted if broker else request.budget_exhausted_event,
            )
            result = await self._execute_prepared(isolated, source, package_root, script)
            if review:
                return replace(result, outputs=(), workspace_dir=None)
            if not result.outputs or not assess_skill_outputs(result).registerable:
                return replace(result, workspace_dir=request.workspace_dir, outputs=())
            return await asyncio.to_thread(
                _publish_offline, result, Path(root).resolve(), request.workspace_dir,
            )

    async def _execute_prepared(
        self, request: SkillExecutionRequest, source: str, package_root: Path, script: Path,
    ) -> SkillExecutionResult:
        try:
            runner = self._require_runner()
        except SandboxUnavailable as exc:
            raise SkillExecutionError(str(exc), code="SANDBOX_UNAVAILABLE") from exc
        self._require_isolated_for_risk(request, runner)
        workspace, output_dir, execution_id = _prepare_workspace(request, package_root)
        try:
            return await self._execute_with_session(
                request, source, package_root, script, workspace, output_dir, execution_id, runner
            )
        except PlatformAuthError as exc:
            raise SkillExecutionError(
                exc.code,
                code=exc.code,
                detail=exc.detail,
                retryable=exc.retryable,
                platform_sessions=exc.platform_sessions,
            ) from None
        except (RedisError, RedisClusterException):
            raise SkillExecutionError(
                "PLATFORM_SESSION_STORE_UNAVAILABLE",
                code="PLATFORM_SESSION_STORE_UNAVAILABLE",
            ) from None

    async def _execute_with_session(
        self,
        request: SkillExecutionRequest,
        source: str,
        package_root: Path,
        script: Path,
        workspace: Path,
        output_dir: Path,
        execution_id: str,
        runner: SandboxRunner,
    ) -> SkillExecutionResult:
        """按受信 platform_context 注入 session-manager；无平台时行为不变。"""
        if script.suffix.lower() != ".py" and getattr(runner, "name", "") != "bwrap":
            raise SkillExecutionError("JavaScript requires an isolated sandbox", code="SANDBOX_UNAVAILABLE")
        dev_unsafe = getattr(runner, "name", "") == "dev-unsafe"
        skill_name = ""
        if request.platform_context is not None:
            try:
                skill_name = _package_skill_name(package_root)
            except SkillExecutionError:
                # v2 platform-key commands do not require a package name.
                skill_name = ""
        async with (
            skill_egress_environment(request.egress_broker, dev_unsafe=dev_unsafe) as egress,
            skill_platform_environment(
                request.platform_context, skill_name,
                sandbox_root=None if dev_unsafe else SESSION_SANDBOX_ROOT,
            ) as session,
        ):
            result = await self._run_in_sandbox(
                request,
                source,
                package_root,
                script,
                workspace,
                output_dir,
                execution_id,
                runner,
                dev_unsafe=dev_unsafe,
                session=session,
                egress=egress,
            )
            return attach_platform_report(result, session.report)

    async def _run_in_sandbox(  # noqa: PLR0913 - 执行参数在装配处已冻结
        self,
        request: SkillExecutionRequest,
        source: str,
        package_root: Path,
        script: Path,
        workspace: Path,
        output_dir: Path,
        execution_id: str,
        runner: SandboxRunner,
        *,
        dev_unsafe: bool,
        session: PlatformSessionEnvironment,
        egress: ScriptEgressEnvironment,
    ) -> SkillExecutionResult:
        spec = _sandbox_spec(request, source, package_root, script, workspace, output_dir,
                             execution_id, dev_unsafe, session, egress, allow_dev_unsafe=self._dev_unsafe,
                             stdout_limit_bytes=self._stdout_limit_bytes,
                             limits=self._sandbox_limits)
        started = time.monotonic()
        try:
            sandbox_result, status, output_notice, limited, execution_started = await _sandbox_outcome(
                runner, spec, request, egress,
            )
        except SandboxUnavailable as exc:
            self._emit_failure(source, started)
            raise SkillExecutionError(
                str(exc), code="SANDBOX_UNAVAILABLE", outcome_known=not exc.started
            ) from exc

        outputs: tuple[OutputFile, ...] = ()
        try:
            outputs = await collect_outputs_async(
                output_dir, request.output_limits, workspace_root=workspace,
                task_attempt=request.task_attempt,
            )
        except SkillOutputLimitError as exc:
            outputs = exc.partial
            output_notice = _higher_priority_notice(output_notice, SANDBOX_OUTPUT_LIMIT)
        except SkillOutputPathError as exc:
            logger.warning(
                "skill_output_path_invalid workspace=%s output=%s error=%s",
                workspace,
                output_dir,
                type(exc).__name__,
            )
            outputs = ()
            output_notice = _higher_priority_notice(
                output_notice, SKILL_OUTPUT_PATH_INVALID
            )
        duration_ms = sandbox_result.duration_ms or int((time.monotonic() - started) * 1000)
        result = SkillExecutionResult(
            status=status,
            execution_started=execution_started,
            stdout=sandbox_result.stdout,
            stderr=sandbox_result.stderr,
            result=parse_result(sandbox_result.stdout) if status is SkillExecutionStatus.SUCCEEDED else None,
            duration_ms=duration_ms,
            exit_code=sandbox_result.exit_code,
            outputs=outputs,
            output_notice=output_notice,
            output_truncated=sandbox_result.output_truncated,
            workspace_dir=workspace,
            platform_window_limited=limited,
            process_completed=sandbox_result.process_completed,
            terminated_by_host=sandbox_result.terminated_by_host,
            completion_proven=sandbox_result.completion_proven,
        )
        result = validate_result_profile(request, result, native=dev_unsafe)
        self._emit_result(source, result)
        return result

    def _emit_failure(self, source: str, started: float) -> None:
        self._emit(SkillExecutionEvent(source=source, status=SkillExecutionStatus.FAILED,
                                      duration_ms=int((time.monotonic() - started) * 1000)))

    def _emit_result(self, source: str, result: SkillExecutionResult) -> None:
        self._emit(SkillExecutionEvent(
            source=source, status=result.status, duration_ms=result.duration_ms,
            exit_code=result.exit_code, output_count=len(result.outputs), output_notice=result.output_notice,
        ))

    def _require_isolated_for_risk(
        self, request: SkillExecutionRequest, runner: SandboxRunner
    ) -> None:
        """RULE-D7：高危 skill 只允许 bwrap 隔离，禁止 dev-unsafe/disabled/宿主回落。"""
        if request.risk_level != "high":
            return
        name = str(getattr(runner, "name", "") or "")
        if name != "bwrap":
            raise SkillExecutionError(
                f"high-risk skill requires bwrap isolation (runner={name or 'unknown'})",
                code="SANDBOX_UNAVAILABLE",
            )

    def _require_runner(self) -> SandboxRunner:
        if self._runner is None:
            if self._runner_factory is None:
                raise SandboxUnavailable(
                    "sandbox runner is not configured; refusing to execute skill on the host"
                )
            self._runner = self._runner_factory()
        return self._runner

    def _emit(self, event: SkillExecutionEvent) -> None:
        logger.info(
            "skill_execution source=%s status=%s duration_ms=%s exit_code=%s outputs=%s notice=%s",
            event.source,
            event.status.value,
            event.duration_ms,
            event.exit_code,
            event.output_count,
            event.output_notice,
        )
        if self._observer is not None:
            self._observer(event)


def validate_source(source: str | None) -> str:
    normalized = str(source).strip().upper() if source is not None else ""
    if normalized not in VALID_SOURCES:
        raise SkillExecutionError(
            f"skill source is missing or invalid: {source!r}", code="SKILL_SOURCE_INVALID"
        )
    return normalized


def resolve_package_root(ready_dir: Path) -> Path:
    root = Path(ready_dir).resolve()
    if not root.is_dir():
        raise SkillExecutionError(f"skill ready directory is unavailable: {root}")
    if (root / SKILL_FILE).is_file() or (root / SCRIPTS_DIR).is_dir():
        return root
    try:
        located, _ = locate_package_root(root)
    except SkillPackageError as exc:
        raise SkillExecutionError(exc.message, code="SKILL_PACKAGE_INVALID") from exc
    return located.resolve()


def frozen_script(ready_dir: Path, metadata: Mapping[str, object]) -> Path | None:
    if "entrypoint" not in metadata:
        return None
    root = resolve_package_root(ready_dir)
    try:
        script = resolve_entrypoint(root, metadata["entrypoint"])
    except SkillPackageError as exc:
        raise SkillExecutionError(exc.message, code="SKILL_PACKAGE_INVALID") from exc
    if not script.is_file():
        raise SkillExecutionError("missing frozen entrypoint", code="SKILL_PACKAGE_INVALID")
    return script


def _package_skill_name(package_root: Path) -> str:
    """broker 只认本次执行包的 SKILL.md 名称；Skill 无法用参数换身份。"""
    try:
        return SkillPackage.load(package_root).manifest.name
    except SkillPackageError as exc:
        raise SkillExecutionError(exc.message, code="SKILL_PACKAGE_INVALID") from exc


def _safe_component(value: str, label: str) -> str:
    text = str(value)
    if not text or text in {".", ".."} or not _SAFE_COMPONENT_RE.fullmatch(text):
        raise SkillExecutionError(
            f"invalid skill execution {label}: {value!r}", code="SKILL_EXECUTION_INVALID"
        )
    return text


def _publish_offline(
    result: SkillExecutionResult, root: Path, workspace: Path | None,
) -> SkillExecutionResult:
    try:
        destination = workspace or Path(tempfile.mkdtemp(prefix="muad-skill-workspace-"))
        destination.mkdir(parents=True, exist_ok=True)
        destination = destination.resolve(strict=True)
        outputs: list[OutputFile] = []
        for output in result.outputs:
            relative = output.path.relative_to(root)
            directory = open_dir_no_follow(destination, relative.parent.parts, create=True)
            try:
                write_bytes_at(directory, relative.name, output.path.read_bytes())
            finally:
                os.close(directory)
            outputs.append(replace(output, path=destination / relative))
    except (UnsafePathError, OSError) as exc:
        raise SkillExecutionError(
            "offline output publication failed", code=SKILL_OUTPUT_PATH_INVALID,
        ) from exc
    return replace(result, workspace_dir=destination, outputs=tuple(outputs))


def _prepare_workspace(request: SkillExecutionRequest, package_root: Path) -> tuple[Path, Path, str]:
    execution_id = _safe_component(request.execution_id or uuid.uuid4().hex, "execution_id")
    if request.workspace_dir is None:
        workspace = Path(tempfile.mkdtemp(prefix="muad-skill-workspace-")).resolve()
    else:
        workspace = Path(request.workspace_dir).resolve()
    if workspace == package_root or package_root in workspace.parents:
        raise SkillExecutionError(
            "skill workspace must not be inside the read-only skill package",
            code="SKILL_EXECUTION_INVALID",
        )
    data_dir = workspace / _WORKSPACE_DATA
    output_dir = workspace / _WORKSPACE_OUTPUTS / execution_id
    if request.task_attempt is not None:
        output_dir /= task_attempt_directory(request.task_attempt)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SkillExecutionError(
            f"skill workspace is unavailable: {workspace}", code="WORKSPACE_UNAVAILABLE"
        ) from exc
    return workspace, output_dir, execution_id


def build_sandboxed_skill_executor(
    settings: object,
    *,
    observer: SkillExecutionObserver | None = None,
) -> SandboxedSkillExecutor:
    """按启动配置装配（Runtime/Worker 共用）；runner 在首次执行时才探测 bwrap。"""
    output_limits = OutputLimits(
        max_files=int(getattr(settings, "skill_output_max_files", 100)),
        max_file_bytes=int(getattr(settings, "skill_output_max_file_mib", 16)) * 1024 * 1024,
        max_total_bytes=int(getattr(settings, "skill_output_max_total_mib", 64)) * 1024 * 1024,
    )
    return SandboxedSkillExecutor(
        runner_factory=lambda: build_sandbox_runner_from_settings(settings),
        dev_unsafe=str(getattr(settings, "sandbox_mode", "bwrap")) == "dev-unsafe",
        output_limits=output_limits,
        stdout_limit_bytes=int(getattr(settings, "sandbox_output_limit_bytes", MAX_OUTPUT_BYTES)),
        sandbox_limits=sandbox_limits_from_settings(settings),
        observer=observer,
    )


__all__ = [
    "SESSION_SANDBOX_ROOT",
    "SandboxedSkillExecutor",
    "VALID_SOURCES",
    "build_sandboxed_skill_executor",
    "resolve_package_root",
    "validate_source",
]
