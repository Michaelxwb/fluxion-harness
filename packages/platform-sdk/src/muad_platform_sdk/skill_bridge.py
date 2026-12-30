"""Execution-bound legacy session-manager endpoint; no business request proxy.

执行期 broker：只服务本次 ``Run``/``Task`` 的一个 Skill 名，通过 Unix socket 返回
**普通只读 state 文件**（不使用 memfd/``/proc``），并在 stdout 同时保留旧 Skill 需要的
``platforms`` list。连接/请求/state 文件数按执行级预算收敛；Cookie 不写日志。
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, cast

from muad_logging import get_logger
from redis.exceptions import RedisClusterException, RedisError

from .adapter.mss_config import PlatformAuthError, settings
from .request_budget import LocalRateLimitError
from .shared_redis import SharedLimitExceeded
from .skill_access import (
    PlatformScope,
    PlatformSessionReport,
    SkillPlatformAccess,
    SkillPlatformContext,
)

BROKER_BUDGET_EXCEEDED = "PLATFORM_SESSION_BUDGET_EXCEEDED"
BROKER_INTERNAL_ERROR = "broker_internal_error"
MAX_BROKER_CONNECTIONS = 8
MAX_BROKER_REQUESTS = 32
MAX_BROKER_STATE_FILES = 8
STATE_FILE_MODE = 0o600
_DIRECTORY_MODE = 0o700
logger = get_logger("muad_platform_sdk.skill_bridge")


@dataclass(frozen=True, slots=True)
class SessionBrokerBudget:
    """一次执行内 broker 的硬预算；超限返回可见错误码，不静默降级。"""

    connections: int = MAX_BROKER_CONNECTIONS
    requests: int = MAX_BROKER_REQUESTS
    state_files: int = MAX_BROKER_STATE_FILES

    def __post_init__(self) -> None:
        for name in ("connections", "requests", "state_files"):
            if getattr(self, name) <= 0:
                raise ValueError(f"broker budget {name} must be positive")


@dataclass(frozen=True, slots=True)
class SessionMount:
    """broker 目录到沙箱的绑定；state 目录只读，运行目录可写（socket/launcher）。"""

    source: Path
    target: str
    readonly: bool


@dataclass(frozen=True, slots=True)
class PlatformSessionEnvironment:
    env: dict[str, str] = field(default_factory=dict)
    mounts: tuple[SessionMount, ...] = ()
    #: 执行级最后报告；executor/沙箱在退出前读取，不持久化。
    report: PlatformSessionReport | None = field(default=None, repr=False)


@dataclass(slots=True)
class _BudgetLedger:
    limits: SessionBrokerBudget
    connections: int = 0
    requests: int = 0
    state_files: int = 0

    def enter(self) -> bool:
        if self.connections >= self.limits.connections:
            return False
        self.connections += 1
        return True

    def leave(self) -> None:
        self.connections = max(0, self.connections - 1)

    def take_request(self) -> bool:
        if self.requests >= self.limits.requests:
            return False
        self.requests += 1
        return True

    def take_state_file(self) -> bool:
        if self.state_files >= self.limits.state_files:
            return False
        self.state_files += 1
        return True


class _BudgetExceeded(Exception):
    code = BROKER_BUDGET_EXCEEDED


def _legacy_platform(platform: Any, state: Any) -> dict[str, Any]:
    config = settings(platform)
    try:
        cookies = json.loads(state.cookie or "[]")
    except (TypeError, ValueError):
        raise PlatformAuthError("PLATFORM_SESSION_INVALID") from None
    if not isinstance(cookies, list) or not all(isinstance(cookie, dict) for cookie in cookies):
        raise PlatformAuthError("PLATFORM_SESSION_INVALID")
    profile: dict[str, Any] = {
        "baseUrl": str(platform.resolver_config.get("base_url", "")),
        "hostHeader": {"Host": config.host_header} if config.host_header else {},
        "csrf": [{"cookie": "csrf_token", "header": config.csrf_header}],
        "staticHeaders": {**config.business_headers, "Timezone": config.timezone},
        "traceHeader": None,
        "extraAllowed": False,
    }
    if config.referer:
        profile["referer"] = config.referer
    return {
        "platform": platform.key,
        "expiresAt": state.expires_at.isoformat() if state.expires_at else None,
        "cookies": cookies,
        "storageState": {"cookies": cookies, "origins": []},
        "requestProfile": profile,
    }


def _validate_sandbox_root(value: str) -> str:
    normalized = value.rstrip("/")
    parts = PurePosixPath(normalized).parts
    if not normalized.startswith("/") or ".." in parts or normalized == "":
        raise ValueError(f"invalid session sandbox root: {value!r}")
    if normalized == "/":
        raise ValueError("session sandbox root must not be /")
    return normalized


def _write_launcher(run_dir: Path, cli_path: str) -> None:
    launcher = run_dir / "session-manager"
    launcher.write_text(
        "#!/bin/sh\n"
        "if command -v python3 >/dev/null 2>&1; then\n"
        f'  exec python3 -I {shlex.quote(cli_path)} "$@"\n'
        "fi\n"
        f'exec python -I {shlex.quote(cli_path)} "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o700)


def _prepare_layout(
    root: Path, sandbox_root: str | None
) -> tuple[Path, Path, str, str, tuple[SessionMount, ...]]:
    """返回 ``(run_dir, state_dir, command_dir, state_path_prefix, mounts)``。"""
    run_dir, state_dir = root / "run", root / "state"
    run_dir.mkdir(mode=_DIRECTORY_MODE)
    state_dir.mkdir(mode=_DIRECTORY_MODE)
    cli_source = Path(__file__).with_name("session_cli.py")
    shutil.copyfile(cli_source, run_dir / "session_cli.py")
    if sandbox_root is None:
        command_dir = str(run_dir)
        state_prefix = str(state_dir)
        mounts: tuple[SessionMount, ...] = ()
    else:
        command_dir = _validate_sandbox_root(sandbox_root)
        state_prefix = f"{command_dir}/state"
        mounts = (
            SessionMount(source=run_dir, target=command_dir, readonly=False),
            SessionMount(source=state_dir, target=state_prefix, readonly=True),
        )
    _write_launcher(run_dir, f"{command_dir}/session_cli.py")
    return run_dir, state_dir, command_dir, state_prefix, mounts


async def _list_sessions(
    access: SkillPlatformAccess,
    workspace_sessions: Callable[[], Awaitable[PlatformSessionReport]] | None,
) -> dict[str, object]:
    if access.context.scope is PlatformScope.NONE and workspace_sessions is not None:
        report = await workspace_sessions()
        return {"version": 2, **report.payload()}
    catalog = await access.list_platforms()
    keys = tuple(dict.fromkeys(access.context.platform_keys))
    report = await access.collect_batch(keys, metadata={item["key"]: item for item in catalog})
    return {"version": 2, **report.payload(keys)}


async def _write_state(
    access: SkillPlatformAccess,
    state_dir: Path,
    state_prefix: str,
    skill_name: str,
    platform_key: str | None,
    refresh: bool,
    legacy_mode: bool,
    ledger: _BudgetLedger,
) -> dict[str, Any]:
    if access.context.scope is PlatformScope.NONE:
        raise PlatformAuthError("PLATFORM_ACCESS_UNAVAILABLE")
    if platform_key is not None and platform_key not in access.context.platform_keys:
        raise PlatformAuthError("PLATFORM_ACCESS_DENIED")
    requested = (
        (platform_key,) if platform_key is not None else tuple(dict.fromkeys(access.context.platform_keys))
    )
    report = await access.collect_batch(requested, refresh=refresh)
    if report.hard_error is not None:
        raise access.batch_error(requested)
    first = report.first_failure()
    if first is not None:
        raise PlatformAuthError(
            first.code or "PLATFORM_SESSION_REQUIRED",
            retryable=first.retryable,
            detail=first.detail,
            platform_sessions=report.payload(requested),
        )
    platforms: dict[str, dict[str, Any]] = {}
    for attempt in report.successes():
        if attempt.session is None:
            continue
        platform, _, _ = await access.resolve_platform(attempt.key)
        state_payload = _legacy_platform(platform, attempt.session)
        if state_payload["expiresAt"] is None:
            # stdout 的旧契约要求 expiresAt 必须存在；没有有效期的登录态不能交付。
            raise PlatformAuthError("PLATFORM_SESSION_INVALID")
        platforms[attempt.key] = state_payload
    if not platforms:
        raise PlatformAuthError("PLATFORM_SESSION_REQUIRED")
    if not ledger.take_state_file():
        raise _BudgetExceeded()
    return _publish_state(state_dir, state_prefix, skill_name, platform_key, refresh, legacy_mode, platforms)


def _publish_state(
    state_dir: Path,
    state_prefix: str,
    skill_name: str,
    platform_key: str | None,
    refresh: bool,
    legacy_mode: bool,
    platforms: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    filename = f"{state_prefix}/state-{uuid.uuid4().hex}.json"
    target = state_dir / Path(filename).name
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, STATE_FILE_MODE)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump({"version": 1, "skillName": skill_name, "platforms": platforms}, stream)
    return {
        "version": 1 if legacy_mode else 2,
        "status": "ready",
        "skillName": skill_name,
        "platform": platform_key,
        "sessionStateFile": filename,
        "authenticated": True,
        "resolution": "refreshed" if refresh else "authenticated",
        "refresh": {"requested": refresh, "performed": refresh},
        # 旧 Skill 从 stdout 读 list；state 文件内部仍是 dict。
        "platforms": [
            {"platform": key, "source": "session", "expiresAt": value["expiresAt"]}
            for key, value in platforms.items()
        ],
    }


def _broker_error(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, LocalRateLimitError):
        return {"error": str(exc)}
    if isinstance(exc, SharedLimitExceeded):
        return {"error": "LOCAL_BUDGET_EXHAUSTED" if exc.kind == "TOTAL" else "LOCAL_RATE_LIMITED",
                "detail": {"limit_kind": exc.kind, "scope": exc.scope, "rule_id": exc.rule_id},
                "retryable": False}
    if isinstance(exc, (_BudgetExceeded, PlatformAuthError)):
        result: dict[str, Any] = {"error": exc.code}
        # 非正常响应的可读原因（HTTP 非 2xx / 业务 code≠0）原样带给 Skill；
        # 成功路径与其它失败没有该字段。
        detail = getattr(exc, "detail", None)
        if isinstance(detail, dict) and detail:
            result["detail"] = detail
        platform_sessions = getattr(exc, "platform_sessions", None)
        if isinstance(platform_sessions, dict) and platform_sessions:
            result["platform_sessions"] = platform_sessions
        return result
    return {"error": BROKER_INTERNAL_ERROR}


async def _close_broker_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await writer.wait_closed()
    except (BrokenPipeError, ConnectionResetError):
        logger.debug("session_broker_peer_closed")


async def _dispatch_request(
    request: object, *, access: SkillPlatformAccess, state_dir: Path, state_prefix: str,
    skill_name: str, ledger: _BudgetLedger,
    workspace_sessions: Callable[[], Awaitable[PlatformSessionReport]] | None,
) -> dict[str, object]:
    if not isinstance(request, dict):
        return {"error": "invalid_context"}
    if not ledger.take_request():
        return {"error": BROKER_BUDGET_EXCEEDED}
    if "list" in request:
        if request["list"] is not True or {"platform", "refresh", "legacy"} & request.keys():
            return {"error": "invalid_arguments"}
        return await _list_sessions(access, workspace_sessions)
    if "http" in request:
        return await _http_request(access, request)
    legacy = request.get("legacy", False)
    refresh = request.get("refresh", False)
    platform = request.get("platform")
    if not isinstance(legacy, bool) or not isinstance(refresh, bool):
        return {"error": "invalid_arguments"}
    if legacy:
        if request.get("skillName") != skill_name or not skill_name:
            return {"error": "invalid_context"}
        if "platform" in request or "refresh" in request:
            return {"error": "invalid_arguments"}
    elif not isinstance(platform, str) or not platform:
        return {"error": "invalid_arguments"}
    return await _write_state(access, state_dir, state_prefix, skill_name, platform, refresh, legacy, ledger)


#: http 帧允许的字段：多写字段视为非法，避免技能侧把凭证一类的值夹带进来。
_HTTP_FRAME_FIELDS = frozenset({"http", "platform", "method", "path", "query", "body", "headers"})
#: 单帧（含 body）上限；请求体上限由 access.http_request 再收紧。
_MAX_BRIDGE_LINE = 2 * 1024 * 1024


async def _http_request(access: SkillPlatformAccess, request: dict[str, object]) -> dict[str, object]:
    """`{"http": true, ...}`：由平台代发一次业务请求，凭证不进沙箱。"""
    if request.get("http") is not True or set(request) - _HTTP_FRAME_FIELDS:
        return {"error": "invalid_arguments"}
    platform = request.get("platform")
    method = request.get("method")
    path = request.get("path")
    query = request.get("query")
    body = request.get("body")
    headers = request.get("headers")
    if not isinstance(platform, str) or not platform:
        return {"error": "invalid_arguments"}
    if not isinstance(method, str) or not isinstance(path, str):
        return {"error": "invalid_arguments"}
    if any(value is not None and not isinstance(value, dict) for value in (query, body, headers)):
        return {"error": "invalid_arguments"}
    return await access.http_request(
        key=platform,
        method=method,
        path=path,
        query=cast("dict[str, Any]", query) if query is not None else None,
        body=cast("dict[str, Any]", body) if body is not None else None,
        headers=cast("dict[str, Any]", headers) if headers is not None else None,
    )


@asynccontextmanager
async def _serve_broker(
    socket_path: Path, ledger: _BudgetLedger, dispatch: Callable[[object], Awaitable[dict[str, object]]],
) -> AsyncIterator[None]:
    active: set[asyncio.Task[None]] = set()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task:
            active.add(task)
        entered = ledger.enter()
        try:
            result: dict[str, object]
            if not entered:
                result = {"error": BROKER_BUDGET_EXCEEDED}
            else:
                try:
                    result = await dispatch(json.loads(await asyncio.wait_for(reader.readline(), 10)))
                except (ValueError, TypeError, TimeoutError):
                    result = {"error": "invalid_arguments"}
                except (RedisError, RedisClusterException):
                    result = {"error": "PLATFORM_SESSION_STORE_UNAVAILABLE"}
                except (_BudgetExceeded, PlatformAuthError, LocalRateLimitError, SharedLimitExceeded) as exc:
                    result = _broker_error(exc)
                except Exception as exc:  # noqa: BLE001 - 内部错误必须可见但不泄密
                    logger.warning("session_broker_internal_error type=%s", type(exc).__name__)
                    result = _broker_error(exc)
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("session_broker_peer_closed")
        finally:
            if entered:
                ledger.leave()
            try:
                await _close_broker_writer(writer)
            finally:
                if task:
                    active.discard(task)

    server = await asyncio.start_unix_server(handle, socket_path, limit=_MAX_BRIDGE_LINE)
    try:
        os.chmod(socket_path, 0o600)
        yield
    finally:
        server.close()
        for task in list(active):
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        await server.wait_closed()


@asynccontextmanager
async def skill_platform_environment(
    context: SkillPlatformContext | None,
    skill_name: str = "",
    *,
    sandbox_root: str | None = None,
    budget: SessionBrokerBudget | None = None,
    workspace_sessions: Callable[[], Awaitable[PlatformSessionReport]] | None = None,
) -> AsyncIterator[PlatformSessionEnvironment]:
    if context is None:
        yield PlatformSessionEnvironment()
        return
    access = SkillPlatformAccess(context)
    ledger = _BudgetLedger(budget or SessionBrokerBudget())
    root = Path(tempfile.mkdtemp(prefix="fx-session-", dir="/tmp"))
    try:
        if context.authorize_selection:
            # Explicit workspace selection is authorized before running: a key
            # outside the granted set cannot become usable later. Session login
            # stays lazy for every scope -- only `get-state`/`refresh` resolves
            # the platform the script actually names.
            await access.allowed_keys()
        run_dir, state_dir, command_dir, state_prefix, mounts = _prepare_layout(root, sandbox_root)

        dispatch = partial(
            _dispatch_request, access=access, state_dir=state_dir, state_prefix=state_prefix,
            skill_name=skill_name, ledger=ledger, workspace_sessions=workspace_sessions,
        )
        async with _serve_broker(run_dir / "session.sock", ledger, dispatch):
            yield PlatformSessionEnvironment(
                env={
                    "MUAD_SESSION_SOCKET": f"{command_dir}/session.sock",
                    "MUAD_SESSION_NAME": skill_name,
                    "PATH": command_dir + os.pathsep + os.environ.get("PATH", os.defpath),
                },
                mounts=mounts,
                report=access.report,
            )
    finally:
        await access.close()
        shutil.rmtree(root, ignore_errors=True)


__all__ = [
    "BROKER_BUDGET_EXCEEDED",
    "PlatformSessionEnvironment",
    "SessionBrokerBudget",
    "SessionMount",
    "skill_platform_environment",
]
