from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from muad_platform_sdk.adapter.mss_config import PlatformAuthError
from muad_platform_sdk.skill_access import PlatformSessionReport
from muad_platform_sdk.skill_bridge import skill_platform_environment
from muad_skill_sdk import SkillPackage, SkillPackageError, locate_package_root
from redis.exceptions import RedisError

from .contracts import (
    MAX_OUTPUT_BYTES,
    SkillArtifactResolver,
    SkillExecutionError,
    SkillExecutionRequest,
    SkillExecutionResult,
    SkillExecutionStatus,
    SkillExecutor,
)
from .result_profiles import ensure_result_entrypoint, review_argv, validate_result_profile
from .selection import script_command, select_entry_script, select_script

TERMINATE_GRACE_SEC = 2.0
ENV_ALLOWLIST = ("PATH", "HOME", "LANG")
#: 有界失败摘要：2 个平台远小于现有 evidence/render 预算；详情只保留短原因。
PLATFORM_SUMMARY_LIMIT = 300


def platform_session_summary(report: PlatformSessionReport) -> str:
    """把最后报告压成一行安全摘要，供失败收尾/证据读取。"""
    parts: list[str] = []
    for attempt in report.attempts():
        if attempt.available is True:
            parts.append(f"{attempt.key}=ok")
            continue
        if attempt.available is False:
            detail = attempt.detail or {}
            status = detail.get("http_status")
            message = detail.get("message")
            suffix = f"(http={status})" if status is not None else ""
            if isinstance(message, str) and message:
                suffix += f" {message[:80]}"
            parts.append(f"{attempt.key}={attempt.code or 'ERROR'}{suffix}")
            continue
        reason = f"({attempt.reason})" if attempt.reason else ""
        parts.append(f"{attempt.key}=not_checked{reason}")
    return ("platform_sessions: " + "; ".join(parts))[:PLATFORM_SUMMARY_LIMIT]


def attach_platform_report(
    result: SkillExecutionResult, report: PlatformSessionReport | None
) -> SkillExecutionResult:
    """失败执行附逐平台报告和一行摘要；正常成功保持原结果。"""
    if report is None or not report.has_failures:
        return result
    summary = platform_session_summary(report)
    stderr = f"{summary}\n{result.stderr}" if result.stderr else summary
    return replace(result, stderr=stderr, platform_sessions=report.payload())


class ScriptSkillExecutor:
    """宿主进程执行器：只用于本地开发/测试，不提供沙箱隔离。

    Runtime/Worker 的装配必须使用 ``SandboxedSkillExecutor``；保留本类是为了让
    本地脚本调试与旧单元测试仍能在无 bwrap 的机器上跑通。
    """

    async def execute(self, request: SkillExecutionRequest) -> SkillExecutionResult:
        from dataclasses import replace

        try:
            name = ""
            if request.platform_context is not None:
                try:
                    root, _ = locate_package_root(request.ready_dir)
                    name = SkillPackage.load(root).manifest.name
                except SkillPackageError:
                    # v2 platform-key commands do not bind to a Skill name;
                    # test/task runners may execute a script-only fixture.
                    name = ""
            async with skill_platform_environment(request.platform_context, name) as session:
                result = await self._execute(replace(request, env={**request.env, **session.env}))
                return attach_platform_report(result, session.report)
        except SkillPackageError as exc:
            raise SkillExecutionError(exc.message) from exc
        except PlatformAuthError as exc:
            raise SkillExecutionError(
                exc.code,
                detail=exc.detail,
                retryable=exc.retryable,
                platform_sessions=exc.platform_sessions,
            ) from None
        except RedisError:
            raise SkillExecutionError("PLATFORM_SESSION_STORE_UNAVAILABLE") from None

    async def _execute(self, request: SkillExecutionRequest) -> SkillExecutionResult:
        ready_dir = Path(request.ready_dir).resolve()
        if not (ready_dir / "scripts").is_dir() and not (ready_dir / "SKILL.md").is_file():
            try:
                ready_dir, _ = locate_package_root(ready_dir)
            except SkillPackageError as exc:
                raise SkillExecutionError(exc.message) from exc
        script = select_script(ready_dir, request.script)
        ensure_result_entrypoint(request, root=ready_dir, script=script)
        started = time.monotonic()
        env = build_child_env(request.env)
        try:
            process = await asyncio.create_subprocess_exec(
                *script_command(script, env),
                *review_argv(request, native=True),
                cwd=str(ready_dir),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # 自成会话/进程组，超时与取消才能**连孙进程一起**回收（见 `_terminate`）
                start_new_session=True,
            )
        except OSError as exc:
            raise SkillExecutionError("failed to start skill interpreter") from exc
        status, stdout_bytes, stderr_bytes, budget_exhausted = await _collect(process, request)
        if budget_exhausted:
            raise SkillExecutionError("LOCAL_BUDGET_EXHAUSTED", code="LOCAL_BUDGET_EXHAUSTED")
        duration_ms = int((time.monotonic() - started) * 1000)
        stdout = decode_capped(stdout_bytes)
        stderr = decode_capped(stderr_bytes)
        result = SkillExecutionResult(
            status=status,
            execution_started=True,
            stdout=stdout,
            stderr=stderr,
            result=parse_result(stdout) if status is SkillExecutionStatus.SUCCEEDED else None,
            duration_ms=duration_ms,
            exit_code=process.returncode,
        )
        return validate_result_profile(request, result, native=True)


async def _collect(
    process: asyncio.subprocess.Process,
    request: SkillExecutionRequest,
) -> tuple[SkillExecutionStatus, bytes, bytes, bool]:
    stdin_payload = json.dumps(dict(request.input), ensure_ascii=False).encode("utf-8")
    communicate: asyncio.Task[tuple[bytes, bytes]] = asyncio.ensure_future(process.communicate(stdin_payload))
    cancel_waiter = asyncio.ensure_future(request.cancel_event.wait()) if request.cancel_event else None
    budget_waiter = (
        asyncio.ensure_future(request.budget_exhausted_event.wait())
        if request.budget_exhausted_event else None
    )
    timed_out = False
    cancelled = False
    try:
        watched: set[asyncio.Future[Any]] = {communicate}
        if cancel_waiter is not None:
            watched.add(cancel_waiter)
        if budget_waiter is not None:
            watched.add(budget_waiter)
        try:
            done, _ = await asyncio.wait(
                watched,
                timeout=request.timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            await _terminate(process, communicate)
            raise
        timed_out = not done
        cancelled = cancel_waiter is not None and cancel_waiter in done and communicate not in done
        budget_exhausted = budget_waiter is not None and budget_waiter in done and communicate not in done
        if timed_out or cancelled or budget_exhausted:
            await _terminate(process, communicate)
        stdout_bytes, stderr_bytes = await _drain_output(communicate)
    finally:
        if cancel_waiter is not None:
            cancel_waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cancel_waiter
        if budget_waiter is not None:
            budget_waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await budget_waiter
    if budget_exhausted:
        return SkillExecutionStatus.FAILED, stdout_bytes, stderr_bytes, True
    if cancelled:
        return SkillExecutionStatus.CANCELLED, stdout_bytes, stderr_bytes, False
    if timed_out:
        return SkillExecutionStatus.TIMED_OUT, stdout_bytes, stderr_bytes, False
    if process.returncode != 0:
        return SkillExecutionStatus.FAILED, stdout_bytes, stderr_bytes, False
    return SkillExecutionStatus.SUCCEEDED, stdout_bytes, stderr_bytes, False


async def _drain_output(communicate: asyncio.Future[tuple[bytes, bytes]]) -> tuple[bytes, bytes]:
    """取回子进程输出，**有界等待**。

    正常路径上 `communicate` 早就完成了，这个等待是零成本的；只有终止之后仍等不到 EOF
    （管道还被谁抓着）时才会超时。那时宁可丢掉输出，也不能把 worker 无限期钉在这儿
    —— `_terminate` 负责把整组杀掉，这里负责"即使杀不掉也不挂死"（2026-10-03 review）。
    """
    try:
        return await asyncio.wait_for(communicate, TERMINATE_GRACE_SEC)
    except TimeoutError:
        return b"", b""


def _signal_group(process: asyncio.subprocess.Process, sig: int) -> None:
    """把信号发给子进程**所在的整个进程组**，而不只是它自己。

    Skill 脚本自己 spawn 的孙进程不挂在 `process.pid` 上：只 `terminate()/kill()` 直接子进程
    会把它们留成孤儿继续跑（占端口、写文件、抓着 stdout 管道）。Python 与 Node 同理 —— 这
    不是 JS 独有的问题。

    组 id 直接用 `process.pid`：子进程以 `start_new_session=True` 启动，`setsid()` 之后它
    既是会话首进程也是组长，组 id 就等于自己的 pid。**不调 `os.getpgid(pid)`** 是有意的：
    子进程被回收之后 `getpgid` 就查不到了，而"孙进程还抓着管道"恰恰发生在它已退出之后 ——
    那时唯一还有效的线索就是组 id 本身（组里只要还有活着的成员，组 id 就不会被回收）。
    """
    try:
        os.killpg(process.pid, sig)
    except OSError:
        # 组已消失或权限不足：退回只发给直接子进程，不吞掉这次终止
        with contextlib.suppress(OSError):
            process.send_signal(sig)


async def _terminate(process: asyncio.subprocess.Process, communicate: asyncio.Future[Any]) -> None:
    """超时/取消时回收**整棵进程树**。

    这里**不按 `process.returncode` 早返回**：子进程自己先退出、而它 spawn 的孙进程还抓着
    stdout 管道，是真实存在的形状。早返回会同时造成两个后果 —— 孙进程不被回收，且后面的
    `await communicate()` 永远等不到 EOF，**worker 挂死**（2026-10-03 review）。
    """
    _signal_group(process, signal.SIGTERM)
    try:
        await asyncio.wait_for(asyncio.shield(communicate), TERMINATE_GRACE_SEC)
    except TimeoutError:
        _signal_group(process, signal.SIGKILL)


def build_child_env(extra: Mapping[str, str]) -> dict[str, str]:
    env = {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ}
    env.update(extra)
    return env


def decode_capped(data: bytes) -> str:
    return data[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")


def parse_result(stdout: str) -> Mapping[str, object] | None:
    """解析脚本结果，接受两种合法写法：整段 JSON 文档，或末尾往前的一个 JSON 对象行。

    脚本常用 ``json.dumps(payload, indent=2)`` 打印多行缩进 JSON。这种输出逐行看都
    不是完整对象，只按行解析会返回 ``None``，``interpret_execution`` 随后把整坨 stdout
    当成 ``{"text": ...}``，结构化结果丢失、成功语义退化成"结果未知"（2026-12-04）。

    因此**先整段解析**：整个 stdout 是合法 JSON 对象时直接采用。失败再回退到逐行——
    从末尾往前找第一个可解析为 JSON 对象的非空行，保持"结果行之后还能打日志"的既有
    契约（2026-10-03 review）。

    两条路径都只接受对象，不接受数组或标量；整段可解析时不再用逐行结果覆盖，避免把
    末尾那行 JSON 日志顶替成业务结果。
    """
    text = stdout.strip()
    if text:
        try:
            whole = json.loads(text)
        except ValueError:
            whole = None
        if isinstance(whole, dict):
            return whole
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


__all__ = [
    "MAX_OUTPUT_BYTES",
    "ScriptSkillExecutor",
    "SkillArtifactResolver",
    "SkillExecutionError",
    "SkillExecutionRequest",
    "SkillExecutionResult",
    "SkillExecutionStatus",
    "SkillExecutor",
    "build_child_env",
    "decode_capped",
    "parse_result",
    "script_command",
    "select_entry_script",
    "select_script",
]
