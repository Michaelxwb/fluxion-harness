"""Trusted per-Skill context; credentials stay in the parent Runtime/Worker."""

from __future__ import annotations

import hashlib
import json
import ssl
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, cast

import httpx
from muad_common.redis_client import create_redis_client, split_cluster_seeds
from redis.exceptions import RedisClusterException, RedisError

from .adapter import MSSAdapter, MSSServerAdapter, PlatformAdapterRegistry
from .adapter.mss_config import PlatformAuthError
from .platform_transport import PlatformBudgetScope, PlatformHttpSender
from .request_budget import LocalRateLimitError
from .session.manager import SessionRequest
from .session.redis_manager import RedisPlatformSessionManager
from .shared_host_transport import HostResponseTooLarge, HostTargetDenied
from .shared_redis import MeteringUnavailable, SharedLimitExceeded
from .types import (
    PlatformConfig,
    PlatformRequest,
    PlatformSession,
    PlatformTarget,
    SecretValue,
    SessionMode,
)

#: Console 拒绝（无权限/无凭据）只收敛该平台，不把整个执行判为失败；其余错误原样上抛。
_AUTHORIZATION_DENIALS = frozenset(
    {"PLATFORM_ACCESS_DENIED", "PLATFORM_ACCESS_UNAVAILABLE", "CREDENTIAL_MISSING"}
)
#: 这些错误说明执行级基础设施不可用，不能降级成某个平台的结果条目。
_HARD_RESOLUTION_CODES = frozenset(
    {"PLATFORM_ACCESS_UNAVAILABLE", "PLATFORM_RESOLVE_FAILED", "PLATFORM_RESOLVE_INVALID"}
)

#: 技能可透传的请求头白名单：只允许人工签发的 ticket；Authorization/Cookie 由适配器生成。
PASSTHROUGH_HEADERS = frozenset({"X-Mss-Session-Ticket"})
_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_QUERY_METHODS = frozenset({"GET"})
_MAX_REQUEST_BYTES = 1024 * 1024
_MAX_RESPONSE_BYTES = 256 * 1024
_DEFAULT_TIMEOUT_SECONDS = 20.0


def _platform_target_path(path: str) -> str:
    """代理路径只接受原样可发送的绝对路径：不信任何会被重新解释的写法。"""
    text = (path or "").strip()
    if (
        not text.startswith("/")
        or text.startswith("//")
        or "://" in text
        or "\\" in text
        or "//" in text
        or "?" in text
        or "#" in text
        or "%" in text
        or any(part in {"..", "."} for part in text.split("/"))
        or any(ch.isspace() for ch in text)
    ):
        raise PlatformAuthError("PLATFORM_HTTP_TARGET_REQUIRED")
    return text


def _platform_timeout(platform: PlatformConfig) -> float:
    raw = platform.adapter_config.get("timeout_seconds", _DEFAULT_TIMEOUT_SECONDS)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT_SECONDS
    return min(max(value, 1.0), 120.0)


def _interrupt_reason(exc: BaseException) -> str:
    if isinstance(exc, LocalRateLimitError):
        return "budget_exhausted"
    if isinstance(exc, SharedLimitExceeded):
        return "rate_limited"
    if isinstance(exc, (RedisError, RedisClusterException)):
        return "store_unavailable"
    if isinstance(exc, MeteringUnavailable):
        return "metering_unavailable"
    return "check_interrupted"


@dataclass(frozen=True, slots=True)
class PlatformAttempt:
    """一个平台在本批次中的最近一次结果；只投影安全字段。"""

    key: str
    name: str
    authentication: str
    available: bool | None
    expires_at: datetime | None = None
    code: str | None = None
    detail: dict[str, object] | None = None
    retryable: bool = False
    reason: str | None = None
    session: PlatformSession | None = field(default=None, repr=False, compare=False)

    def payload(self) -> dict[str, object]:
        item: dict[str, object] = {
            "key": self.key,
            "name": self.name,
            "authentication": self.authentication,
        }
        if self.available is None:
            item["available"] = None
            if self.reason:
                item["reason"] = self.reason
            return item
        if self.available:
            item["available"] = True
            item["expiresAt"] = self.expires_at.isoformat() if self.expires_at else None
            if self.reason:
                # 可用也要带出来源：调用方据此区分「会话复用」与「凭据注入」。
                item["reason"] = self.reason
            return item
        item["available"] = False
        error: dict[str, object] = {"code": self.code or "PLATFORM_SESSION_REQUIRED"}
        if self.detail:
            error["detail"] = self.detail
        if self.retryable:
            error["retryable"] = True
        item["error"] = error
        return item


@dataclass(slots=True)
class PlatformSessionReport:
    """执行级最后报告：按请求顺序保存每个平台最近一次结果。

    不持久化、不跨执行共享；每次采集覆盖同一平台，顺序按首次出现。
    """

    _order: list[str] = field(default_factory=list)
    _attempts: dict[str, PlatformAttempt] = field(default_factory=dict)
    #: 基础设施/预算中断的分类器；由调用方决定是 hard failure 还是“报告已知项”。
    hard_error: BaseException | None = field(default=None, repr=False, compare=False)

    def record(self, attempt: PlatformAttempt) -> None:
        if attempt.key not in self._attempts:
            self._order.append(attempt.key)
        self._attempts[attempt.key] = attempt

    def payload(self, keys: Sequence[str] | None = None) -> dict[str, object]:
        order = list(keys) if keys is not None else list(self._order)
        return {
            "platforms": [
                self._attempts[key].payload() for key in order if key in self._attempts
            ]
        }

    @property
    def has_failures(self) -> bool:
        return any(attempt.available is False for attempt in self._attempts.values())

    @property
    def has_success(self) -> bool:
        return any(attempt.available is True for attempt in self._attempts.values())

    def attempts(self) -> tuple[PlatformAttempt, ...]:
        return tuple(self._attempts[key] for key in self._order if key in self._attempts)

    def failures(self) -> tuple[PlatformAttempt, ...]:
        return tuple(
            attempt
            for key in self._order
            if (attempt := self._attempts.get(key)) is not None and attempt.available is False
        )

    def first_failure(self) -> PlatformAttempt | None:
        failures = self.failures()
        return failures[0] if failures else None

    def successes(self) -> tuple[PlatformAttempt, ...]:
        return tuple(
            attempt
            for key in self._order
            if (attempt := self._attempts.get(key)) is not None and attempt.available is True
        )


def failed_platform_keys(report: Mapping[str, object] | None) -> tuple[str, ...]:
    """按报告顺序返回明确失败的平台，未检查和部分缺失都不推定为失败。"""
    platforms = report.get("platforms") if isinstance(report, Mapping) else None
    if not isinstance(platforms, list):
        return ()
    failed: dict[str, None] = {}
    for item in platforms:
        if isinstance(item, Mapping) and item.get("available") is False:
            key = item.get("key")
            if isinstance(key, str) and key:
                failed[key] = None
    return tuple(failed)


class PlatformScope(StrEnum):
    SELECTED = "SELECTED"
    NONE = "NONE"


@dataclass(frozen=True, slots=True)
class SkillPlatformContext:
    tenant_id: str
    actor_user_id: str
    execution_id: str
    execution_type: str
    platform_keys: tuple[str, ...]
    console_url: str
    redis_url: str | None = field(repr=False)
    service_token: str | None = field(repr=False)
    redis_mode: str = "standalone"
    redis_cluster_seeds: str = ""
    authorize_selection: bool = False
    budget_scope: PlatformBudgetScope | None = field(default=None, repr=False)
    transport_factory: Callable[[ssl.SSLContext], httpx.AsyncBaseTransport] | None = field(
        default=None, repr=False,
    )
    scope: PlatformScope = PlatformScope.NONE

    def __post_init__(self) -> None:
        # 平台范围只由 manifest 声明的 keys 决定；不信任传入的 scope。
        object.__setattr__(
            self,
            "scope",
            PlatformScope.SELECTED if self.platform_keys else PlatformScope.NONE,
        )
        if self.budget_scope is not None and self.transport_factory is not None:
            raise ValueError("shared transport and local budget cannot be combined")


class SkillPlatformAccess:
    def __init__(self, context: SkillPlatformContext) -> None:
        self.context = context
        self.redis = (
            create_redis_client(
                context.redis_url,
                mode=context.redis_mode,
                seeds=split_cluster_seeds(context.redis_cluster_seeds),
            )
            if context.redis_url
            else None
        )
        self.registry = PlatformAdapterRegistry()
        adapter = MSSAdapter(budget=context.budget_scope, transport_factory=context.transport_factory)
        self.registry.register(adapter)
        self.registry.register(MSSServerAdapter())
        #: 同一执行内 Console 解析结果复用：broker 的授权计算、会话续期与 state 写入
        #: 都读同一份平台/凭据快照，避免每次 get-state 重复出网。
        self._resolved_bindings: dict[
            str, tuple[PlatformConfig, SessionRequest, RedisPlatformSessionManager]
        ] = {}
        #: 执行级最后报告：只保存在 broker 生命周期内，供 list/start/get-state 共用。
        self.report = PlatformSessionReport()

    async def close(self) -> None:
        if self.redis:
            await self.redis.aclose()

    async def resolve(
        self, key: str, method: str, path: str
    ) -> tuple[PlatformConfig, SessionRequest, RedisPlatformSessionManager]:
        ctx = self.context
        if (
            ctx.scope is PlatformScope.NONE
            or key not in ctx.platform_keys
            or not ctx.service_token
            or self.redis is None
        ):
            raise PlatformAuthError("PLATFORM_ACCESS_UNAVAILABLE")
        data = await self._resolve_http(key, method)
        return self._resolved(key, data)

    async def resolve_platform(
        self, key: str
    ) -> tuple[PlatformConfig, SessionRequest, RedisPlatformSessionManager]:
        """同一执行内复用 Console 解析结果（平台只读配置 + 凭据版本）。"""
        cached = self._resolved_bindings.get(key)
        if cached is None:
            cached = await self.resolve(key, "GET", "/")
            self._resolved_bindings[key] = cached
        return cached

    async def http_request(
        self,
        *,
        key: str,
        method: str,
        path: str,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
        headers: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """代技能执行一次平台业务请求：Console 授权 → 适配器补凭证 → 平台侧发送。

        技能进程只给出方法/路径/参数和人工 ticket，凭证值不进入沙箱；逐请求解析
        保证 Console 的授权与吊销即时生效。非 2xx 不抛错，原样交回技能判定。
        """
        if key not in self.context.platform_keys:
            raise PlatformAuthError("PLATFORM_ACCESS_DENIED")
        verb = (method or "").upper()
        target = _platform_target_path(path)
        if verb not in _HTTP_METHODS:
            raise PlatformAuthError("PLATFORM_HTTP_TARGET_REQUIRED")
        payload = dict(query or {}) if verb in _QUERY_METHODS else dict(body or {})
        if len(json.dumps(payload, ensure_ascii=False).encode()) > _MAX_REQUEST_BYTES:
            raise PlatformAuthError("PLATFORM_HTTP_ERROR", detail={"reason": "request_too_large"})
        platform, request, manager = await self.resolve(key, verb, target)
        adapter = self.registry.get(platform.adapter_key)
        session = None
        if adapter.session_mode is SessionMode.SESSION:
            session = await manager.acquire(request)
        prepared = await adapter.prepare_request(
            platform,
            session,
            PlatformRequest(target=PlatformTarget(method=verb, path=target), payload=payload),
            request.credential,
        )
        for name, value in (headers or {}).items():
            if name in PASSTHROUGH_HEADERS and isinstance(value, str) and value.strip():
                prepared.headers[name] = value.strip()
        ssl_context = ssl.create_default_context()
        transport = self.context.transport_factory(ssl_context) if self.context.transport_factory else None
        async with httpx.AsyncClient(
            transport=transport, timeout=_platform_timeout(platform), trust_env=False
        ) as client:
            sender = PlatformHttpSender(platform, client, budget=self.context.budget_scope)
            try:
                response = await sender.send(prepared)
            except httpx.HTTPError as exc:
                raise PlatformAuthError(
                    "PLATFORM_NETWORK_ERROR", retryable=True, detail={"error": type(exc).__name__}
                ) from exc
        content = response.content
        return {
            "status": response.status_code,
            "headers": {"content-type": response.headers.get("content-type", "")},
            "body": content[:_MAX_RESPONSE_BYTES].decode(response.encoding or "utf-8", errors="replace"),
            "truncated": len(content) > _MAX_RESPONSE_BYTES,
        }

    async def allowed_keys(self) -> tuple[str, ...]:
        """受信 Run/Task 上下文内、Console 实际放行的平台集合。

        Skill 声明的 ``platforms`` 只是候选上界；凭据模式与平台权限由 Console 判定。
        全部被拒绝时按契约返回 ``PLATFORM_SESSION_REQUIRED``，部分拒绝只收敛该平台。
        空声明不获得任何平台会话。
        """
        if self.context.scope is PlatformScope.NONE:
            raise PlatformAuthError("PLATFORM_ACCESS_UNAVAILABLE")
        keys = tuple(dict.fromkeys(self.context.platform_keys))
        allowed: list[str] = []
        for key in keys:
            try:
                await self.resolve_platform(key)
            except PlatformAuthError as exc:
                if exc.code in _AUTHORIZATION_DENIALS:
                    if self.context.authorize_selection:
                        raise PlatformAuthError("PLATFORM_SESSION_REQUIRED") from None
                    continue
                raise
            allowed.append(key)
        if not allowed:
            raise PlatformAuthError("PLATFORM_SESSION_REQUIRED")
        return tuple(allowed)

    def _mark_not_checked(
        self,
        keys: Sequence[str],
        metadata: Mapping[str, Mapping[str, Any]],
        exc: Exception,
    ) -> None:
        reason = _interrupt_reason(exc)
        for key in keys:
            item = metadata.get(key, {})
            self.report.record(
                PlatformAttempt(
                    key=key,
                    name=str(item.get("name") or key),
                    authentication=str(item.get("authentication") or "session"),
                    available=None,
                    reason=reason,
                )
            )
        self.report.hard_error = exc

    def batch_error(self, keys: Sequence[str]) -> PlatformAuthError:
        exc = self.report.hard_error
        detail: dict[str, object] | None = None
        if isinstance(exc, LocalRateLimitError):
            code, retryable = exc.code, exc.retryable
        elif isinstance(exc, SharedLimitExceeded):
            code = "LOCAL_BUDGET_EXHAUSTED" if exc.kind == "TOTAL" else "LOCAL_RATE_LIMITED"
            retryable = False
            detail = {
                "limit_kind": exc.kind,
                "scope": str(exc.scope),
                "rule_id": exc.rule_id,
            }
        elif isinstance(exc, (RedisError, RedisClusterException)):
            code, retryable = "PLATFORM_SESSION_STORE_UNAVAILABLE", True
        elif isinstance(exc, MeteringUnavailable):
            code, retryable = "EGRESS_METERING_UNAVAILABLE", False
        elif isinstance(exc, PlatformAuthError):
            code, retryable, detail = exc.code, exc.retryable, exc.detail
        else:
            code, retryable = "PLATFORM_RESOLVE_FAILED", True
        return PlatformAuthError(
            code,
            retryable=retryable,
            detail=detail,
            platform_sessions=self.report.payload(keys),
        )

    async def collect_batch(
        self,
        keys: Sequence[str],
        *,
        metadata: Mapping[str, Mapping[str, Any]] | None = None,
        refresh: bool = False,
    ) -> PlatformSessionReport:
        """按请求顺序逐平台解析/获取，记录最后报告；不抛出平台级失败。

        基础设施/预算/限流中断时保留已知结果，并把当前及剩余平台标成未检查；
        调用方用 ``hard_error``/``batch_error()`` 决定是硬失败还是返回报告。
        缺凭据、授权拒绝、认证失败和各平台自身错误只进入报告。
        """
        meta = metadata or {}
        for index, key in enumerate(keys):
            try:
                attempt = await self._check_session(key, meta.get(key, {}), refresh=refresh)
            except (
                PlatformAuthError, LocalRateLimitError, SharedLimitExceeded,
                RedisError, RedisClusterException, MeteringUnavailable,
            ) as exc:
                self._mark_not_checked(keys[index:], meta, exc)
                break
            self.report.record(attempt)
        return self.report

    async def _check_session(
        self, key: str, metadata: Mapping[str, Any], *, refresh: bool,
    ) -> PlatformAttempt:
        try:
            platform, request, manager = await self.resolve_platform(key)
        except PlatformAuthError as exc:
            if exc.code in _HARD_RESOLUTION_CODES:
                raise
            return PlatformAttempt(
                key=key, name=str(metadata.get("name") or key),
                authentication=str(metadata.get("authentication") or "session"),
                available=False, code=exc.code, detail=exc.detail, retryable=exc.retryable,
            )
        attempt = PlatformAttempt(
            key=key, name=str(metadata.get("name") or platform.name or key),
            authentication=str(metadata.get("authentication") or (
                "none" if platform.credential_mode == "NONE" else "session"
            )),
            available=None,
        )
        if self.registry.get(platform.adapter_key).session_mode is not SessionMode.SESSION:
            # 非会话型平台靠平台注入凭证，不存在"登录态"：不能说成 session_not_applicable，
            # 否则技能侧会误判成"需要登录"从而向用户索要账号口令。
            return replace(
                attempt,
                authentication="credential",
                available=True,
                reason="credentials_injected",
            )
        try:
            state = await manager.renew(request) if refresh else await manager.acquire(request)
        except PlatformAuthError as exc:
            return replace(
                attempt, available=False, code=exc.code, detail=exc.detail, retryable=exc.retryable,
            )
        except HostTargetDenied:
            return replace(attempt, available=False, code="PLATFORM_EGRESS_DENIED")
        except HostResponseTooLarge:
            return replace(attempt, available=False, code="PLATFORM_RESPONSE_TOO_LARGE")
        if state is None:
            return replace(attempt, reason="session_not_available")
        return replace(attempt, available=True, expires_at=state.expires_at, session=state)

    async def list_platforms(self) -> list[dict[str, Any]]:
        ctx = self.context
        if ctx.scope is PlatformScope.NONE:
            raise PlatformAuthError("PLATFORM_ACCESS_UNAVAILABLE")
        declared = frozenset(ctx.platform_keys)
        return [item for item in await _load_platform_catalog(ctx) if item["key"] in declared]

    async def _resolve_http(self, key: str, method: str) -> dict[str, Any]:
        ctx = self.context
        if not ctx.service_token:
            raise PlatformAuthError("PLATFORM_ACCESS_UNAVAILABLE")
        payload = {
            "execution_ref": {"type": ctx.execution_type, "id": ctx.execution_id},
            "actor_user_id": ctx.actor_user_id,
            "platform_key": key,
            "target": {"type": "PLATFORM_SERVICE", "service": "http", "operation": method},
        }
        headers = {"X-Tenant-Id": ctx.tenant_id, "X-Internal-Service": ctx.service_token}
        try:
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                response = await client.post(
                    ctx.console_url.rstrip("/") + "/internal/runtime/resolve-egress-access",
                    json=payload,
                    headers=headers,
                )
            if response.status_code >= 500:
                raise PlatformAuthError("PLATFORM_RESOLVE_FAILED", retryable=True)
            body = response.json()
        except (httpx.HTTPError, ValueError):
            raise PlatformAuthError("PLATFORM_RESOLVE_FAILED", retryable=True) from None
        if not isinstance(body, dict):
            raise PlatformAuthError("PLATFORM_RESOLVE_INVALID")
        if response.status_code >= 400 or body.get("code") not in ("0", 0):
            raise PlatformAuthError("PLATFORM_ACCESS_DENIED")
        data = body.get("data")
        if not isinstance(data, dict):
            raise PlatformAuthError("PLATFORM_RESOLVE_INVALID")
        if data.get("decision") != "ALLOW":
            raise PlatformAuthError("PLATFORM_ACCESS_DENIED")
        return cast(dict[str, Any], data)

    def _resolved(
        self, key: str, data: dict[str, Any]
    ) -> tuple[PlatformConfig, SessionRequest, RedisPlatformSessionManager]:
        ctx = self.context
        if self.redis is None:
            raise PlatformAuthError("PLATFORM_SESSION_STORE_UNAVAILABLE")
        platform = PlatformConfig(
            name=key, enabled=True, **{k: v for k, v in data["platform"].items() if k != "id"}
        )
        credential = data.get("credential")
        if not credential or not credential.get("ref_id"):
            raise PlatformAuthError("CREDENTIAL_MISSING")
        value = json.dumps(credential["credential_json"], sort_keys=True)
        version = hashlib.sha256(value.encode()).hexdigest()
        request = SessionRequest(
            platform,
            credential.get("actor_scope", "credential:" + credential["ref_id"]),
            version,
            credential["ref_id"],
            SecretValue(value=value, version=version),
        )
        manager = RedisPlatformSessionManager(
            self.redis, self.registry, tenant_id=ctx.tenant_id, platform_id=data["platform"]["id"]
        )
        return platform, request, manager


async def _load_platform_catalog(context: SkillPlatformContext) -> list[dict[str, Any]]:
    if not context.service_token:
        raise PlatformAuthError("PLATFORM_ACCESS_UNAVAILABLE")
    payload = {
        "execution_ref": {"type": context.execution_type, "id": context.execution_id},
        "actor_user_id": context.actor_user_id,
    }
    headers = {"X-Tenant-Id": context.tenant_id, "X-Internal-Service": context.service_token}
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.post(
                context.console_url.rstrip("/") + "/internal/runtime/list-platforms",
                json=payload,
                headers=headers,
            )
        if response.status_code >= 500:
            raise PlatformAuthError("PLATFORM_RESOLVE_FAILED", retryable=True)
        body = response.json()
    except (httpx.HTTPError, ValueError):
        raise PlatformAuthError("PLATFORM_RESOLVE_FAILED", retryable=True) from None
    if response.status_code >= 400 or not isinstance(body, dict) or body.get("code") not in ("0", 0):
        raise PlatformAuthError("PLATFORM_ACCESS_DENIED")
    data = body.get("data")
    platforms = data.get("platforms") if isinstance(data, dict) else None
    if not isinstance(platforms, list):
        raise PlatformAuthError("PLATFORM_RESOLVE_INVALID")
    return [
        item for item in platforms
        if isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"].strip()
    ]


async def collect_workspace_platform_sessions(context: SkillPlatformContext) -> PlatformSessionReport:
    """Check sessions for a trusted workspace query without granting access to state files."""
    metadata = {
        item["key"]: item
        for item in await _load_platform_catalog(context)
        if item.get("authentication") == "session" and item.get("available") is True
    }
    visible = PlatformSessionReport()
    if not metadata:
        return visible
    access = SkillPlatformAccess(replace(context, platform_keys=tuple(metadata)))
    try:
        report = await access.collect_batch(tuple(metadata), metadata=metadata)
    finally:
        await access.close()
    for attempt in report.attempts():
        if attempt.code not in _AUTHORIZATION_DENIALS:
            visible.record(replace(attempt, session=None))
    return visible
