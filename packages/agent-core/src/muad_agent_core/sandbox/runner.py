"""SandboxRunner 协议、dev-unsafe 实现与进程树回收引擎。"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from muad_logging import get_logger

try:  # POSIX-only（Windows 无此模块）；仅保证模块可导入，非 POSIX 沙箱仍不可用。
    import resource
except ImportError:  # pragma: no cover - Windows
    resource = None  # type: ignore[assignment]

from .spec import (
    TERMINATE_GRACE_SEC,
    SandboxCancelled,
    SandboxError,
    SandboxLimits,
    SandboxOutputLimit,
    SandboxResult,
    SandboxSpec,
    SandboxStartFailed,
    SandboxTimeout,
    SandboxUnavailable,
    default_host_path,
    sanitize_env,
)

logger = get_logger("muad_agent_core.sandbox")

_OUTPUT_CHUNK_BYTES = 64 * 1024
_PR_SET_PDEATHSIG = 1


@runtime_checkable
class SandboxRunner(Protocol):
    name: str

    async def run(self, spec: SandboxSpec) -> SandboxResult: ...


@dataclass(frozen=True, slots=True)
class SandboxEvent:
    kind: str
    detail: Mapping[str, str] = field(default_factory=dict)


class DevUnsafeRunner:
    """仅本地开发显式开启：直接执行宿主进程，但仍做进程组回收、rlimit 与 env 过滤。"""

    name = "dev-unsafe"

    def __init__(self, *, observer: object | None = None) -> None:
        self._observer = observer

    async def run(self, spec: SandboxSpec) -> SandboxResult:
        if not spec.policy.dev_unsafe:
            raise SandboxUnavailable(
                "dev-unsafe runner requires SandboxPolicy(dev_unsafe=True); "
                "the default policy never falls back to host execution"
            )
        _emit(
            self._observer,
            "sandbox_dev_unsafe_execution",
            {
                "name": spec.name,
                "profile": str(spec.policy.profile),
                "workspace": str(spec.workspace_dir),
                "executable": os.path.basename(spec.command[0]),
                "args": str(len(spec.command) - 1),
            },
        )
        _require_directory(spec.workspace_dir, "workspace")
        if spec.package_dir is not None:
            _require_directory(spec.package_dir, "package")
        env = sanitize_env(
            spec.env,
            default_path=default_host_path(),
            home="/tmp",
            extra_keys=spec.policy.env_inject,
        )
        return await _execute(
            spec,
            spec.command,
            cwd=spec.dev_unsafe_cwd or spec.workspace_dir,
            env=env,
        )


class DisabledRunner:
    """显式 ``sandbox_mode=disabled``：只允许 dev；每次执行都 fail closed。"""

    name = "disabled"

    def __init__(self, *, observer: object | None = None) -> None:
        self._observer = observer

    async def run(self, spec: SandboxSpec) -> SandboxResult:
        _emit(self._observer, "sandbox_unavailable", {"mode": "disabled", "reason": "disabled"})
        raise SandboxUnavailable("sandbox is disabled; refusing to execute user code")


def _emit(observer: object | None, kind: str, detail: dict[str, str]) -> None:
    logger.info("sandbox_event kind=%s detail=%s", kind, detail)
    if observer is not None:
        observer(SandboxEvent(kind=kind, detail=dict(detail)))  # type: ignore[operator]


def _require_directory(path: object, label: str) -> None:
    from pathlib import Path

    resolved = Path(str(path))
    if not resolved.is_dir():
        raise SandboxUnavailable(f"sandbox {label} directory is unavailable: {resolved}")


@dataclass(slots=True)
class _Collector:
    limit: int
    data: bytearray = field(default_factory=bytearray)
    total: int = 0
    overflow: bool = False
    overflow_event: asyncio.Event | None = None

    async def pump(self, stream: asyncio.StreamReader) -> None:
        while True:
            chunk = await stream.read(_OUTPUT_CHUNK_BYTES)
            if not chunk:
                return
            self.total += len(chunk)
            remaining = self.limit - len(self.data)
            if remaining > 0:
                self.data.extend(chunk[:remaining])
            if self.total > self.limit and not self.overflow:
                self.overflow = True
                if self.overflow_event is not None:
                    self.overflow_event.set()

    def text(self) -> str:
        return bytes(self.data).decode("utf-8", errors="replace")


async def _write_stdin(process: asyncio.subprocess.Process, payload: bytes) -> None:
    assert process.stdin is not None
    try:
        if payload:
            process.stdin.write(payload)
            await process.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        with contextlib.suppress(Exception):
            process.stdin.close()


def _set_limit(kind: int, value: int | None) -> None:
    if value is None or resource is None:
        return
    try:
        _, hard = resource.getrlimit(kind)
    except (OSError, ValueError):
        return
    ceiling = value if hard == resource.RLIM_INFINITY else min(value, hard)
    try:
        resource.setrlimit(kind, (ceiling, ceiling))
    except (OSError, ValueError):
        return


def _apply_limits(limits: SandboxLimits) -> None:
    if resource is None:
        return
    for name, value in (
        ("RLIMIT_AS", limits.address_space_bytes),
        ("RLIMIT_CPU", limits.cpu_seconds),
        ("RLIMIT_NPROC", limits.max_processes),
        ("RLIMIT_FSIZE", limits.max_file_bytes),
        ("RLIMIT_NOFILE", limits.open_files),
    ):
        kind = getattr(resource, name, None)
        if kind is not None:
            _set_limit(kind, value)


def _set_parent_death_signal() -> None:
    """Linux 上让子进程在 runner 意外退出时收到 SIGKILL（macOS 无 prctl）。"""
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
    except (OSError, AttributeError):
        return


def _preexec(limits: SandboxLimits) -> Callable[[], None]:
    def apply() -> None:
        _apply_limits(limits)
        _set_parent_death_signal()

    return apply


def _signal_process(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return
    except OSError as exc:
        raise SandboxUnavailable("sandbox process signal failed", started=True) from exc


def _signal_group(pid: int, sig: int, *, inner: bool = False) -> None:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        # 内层 PID 1 在创建新会话前可能还没有独立进程组。
        if inner:
            _signal_process(pid, sig)
    except OSError as exc:
        raise SandboxUnavailable("sandbox process group signal failed", started=True) from exc


async def _wait_exit(wait_task: asyncio.Task[int], timeout: float) -> bool:
    if not wait_task.done():
        await asyncio.wait((wait_task,), timeout=timeout)
    if not wait_task.done():
        return False
    wait_task.result()  # 只有成功取得退出码才确认回收。
    return True


def _read_proc_children(monitor_pid: int) -> tuple[int, ...]:
    with open(f"/proc/{monitor_pid}/task/{monitor_pid}/children", "rb") as handle:
        return tuple(int(pid) for pid in handle.read().split() if pid.isdigit())


def _scan_proc_children(monitor_pid: int) -> tuple[int, ...]:
    """仅在 children 不可读时按 PPID 查找；进程名可以包含任意字节和右括号。"""
    parent = str(monitor_pid).encode("ascii")
    children: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return ()
    for name in entries:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as handle:
                fields = handle.read().rpartition(b")")[2].split(None, 2)
        except OSError:
            continue  # 枚举后进程可能已退出。
        if len(fields) >= 2 and fields[1] == parent:
            children.append(int(name))
    return tuple(children)


async def _inner_pid1_children(monitor_pid: int) -> tuple[int, ...]:
    try:
        return _read_proc_children(monitor_pid)
    except OSError:
        return await asyncio.to_thread(_scan_proc_children, monitor_pid)


async def _terminate(
    process: asyncio.subprocess.Process,
    wait_task: asyncio.Task[int],
    *,
    inner_pid1: bool = False,
) -> None:
    """优先让 bwrap 回收内层 PID 1，外层组和单进程共用原有的强杀确认预算。"""
    grace = TERMINATE_GRACE_SEC
    inner_pids = await _inner_pid1_children(process.pid) if inner_pid1 else ()
    if inner_pids:
        for sig, timeout in ((signal.SIGTERM, grace), (signal.SIGKILL, 2 * grace)):
            for pid in inner_pids:
                _signal_group(pid, sig, inner=True)
            if await _wait_exit(wait_task, timeout):
                return
    else:
        _signal_group(process.pid, signal.SIGTERM)
        await _wait_exit(wait_task, grace)

    # 组长退出后，同组后代仍可能存活，必须清理整个进程组。
    _signal_group(process.pid, signal.SIGKILL)
    if await _wait_exit(wait_task, grace):
        return
    if process.returncode is None:
        _signal_process(process.pid, signal.SIGKILL)
    if not await _wait_exit(wait_task, grace):
        raise SandboxUnavailable(
            f"sandbox termination not confirmed pid={process.pid} rc={process.returncode}",
            started=True,
        )


async def _drain(task: asyncio.Task[None]) -> None:
    try:
        await asyncio.wait_for(asyncio.shield(task), TERMINATE_GRACE_SEC)
    except TimeoutError:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _cancel_task(task: asyncio.Task[object] | None) -> None:
    if task is not None and not task.done():
        task.cancel()


async def _execute(
    spec: SandboxSpec,
    command: Iterable[str],
    *,
    cwd: object | None,
    env: dict[str, str],
    inner_pid1: bool = False,
) -> SandboxResult:
    started = time.monotonic()
    argv = tuple(command)
    if spec.cancel_event is not None and spec.cancel_event.is_set():
        raise SandboxCancelled(
            "sandbox execution was cancelled before start",
            result=SandboxResult(
                exit_code=None,
                stdout="",
                stderr="",
                duration_ms=0,
                terminated_by_host=True,
            ),
        )
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            preexec_fn=_preexec(spec.effective_limits),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxStartFailed(f"failed to start sandbox process: {exc}") from exc

    assert process.stdout is not None and process.stderr is not None
    overflow_event = asyncio.Event()
    stdout = _Collector(spec.output_limit_bytes, overflow_event=overflow_event)
    stderr = _Collector(spec.output_limit_bytes, overflow_event=overflow_event)
    stdout_task = asyncio.create_task(stdout.pump(process.stdout))
    stderr_task = asyncio.create_task(stderr.pump(process.stderr))
    wait_task = asyncio.create_task(process.wait())
    overflow_task = asyncio.create_task(overflow_event.wait())
    stdin_task = asyncio.create_task(_write_stdin(process, spec.stdin))
    cancel_task = asyncio.create_task(spec.cancel_event.wait()) if spec.cancel_event is not None else None

    timed_out = cancelled = overflow = False
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + spec.timeout_sec
        watched: set[asyncio.Task[object]] = {
            wait_task, stdout_task, stderr_task, overflow_task
        }
        if cancel_task is not None:
            watched.add(cancel_task)
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                timed_out = True
                break
            done, _ = await asyncio.wait(watched, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                timed_out = True
                break
            if cancel_task is not None and cancel_task in done and cancel_task.result():
                cancelled = True
                break
            if stdout.overflow or stderr.overflow:
                overflow = True
                break
            if wait_task in done:
                break
            watched.difference_update(done)

        terminated_by_host = timed_out or cancelled
        if overflow and not terminated_by_host:
            # 溢出不立即强杀：给子进程一个有界窗口自然退出（例如写完输出后 exit 0）。
            # 只有窗口内仍未退出才由宿主终止；两种结果由 completion facts 区分。
            if not wait_task.done():
                grace = min(TERMINATE_GRACE_SEC, max(0.01, deadline - loop.time()))
                try:
                    await asyncio.wait_for(asyncio.shield(wait_task), grace)
                except TimeoutError:
                    pass
            if not wait_task.done():
                terminated_by_host = True
        if terminated_by_host:
            await _terminate(process, wait_task, inner_pid1=inner_pid1)
        await _drain(stdout_task)
        await _drain(stderr_task)

        process_completed = (
            wait_task.done()
            and not terminated_by_host
            and process.returncode == 0
        )
        result = SandboxResult(
            exit_code=process.returncode,
            stdout=stdout.text(),
            stderr=stderr.text(),
            duration_ms=int((time.monotonic() - started) * 1000),
            output_truncated=overflow,
            process_completed=process_completed,
            terminated_by_host=terminated_by_host,
        )
        if overflow:
            raise SandboxOutputLimit(
                f"sandbox output exceeded {spec.output_limit_bytes} bytes", result=result
            )
        if cancelled:
            raise SandboxCancelled("sandbox execution was cancelled", result=result)
        if timed_out:
            raise SandboxTimeout(f"sandbox execution exceeded {spec.timeout_sec:g}s", result=result)
        return result
    except asyncio.CancelledError:
        await _terminate(process, wait_task, inner_pid1=inner_pid1)
        await _drain(stdout_task)
        await _drain(stderr_task)
        raise
    finally:
        _cancel_task(cancel_task)
        _cancel_task(stdin_task)
        _cancel_task(overflow_task if not overflow_task.done() else None)
        _cancel_task(wait_task if not wait_task.done() else None)
        with contextlib.suppress(Exception):
            if process.stdin is not None:
                process.stdin.close()


__all__ = [
    "DevUnsafeRunner",
    "DisabledRunner",
    "SandboxError",
    "SandboxResult",
    "SandboxRunner",
]
