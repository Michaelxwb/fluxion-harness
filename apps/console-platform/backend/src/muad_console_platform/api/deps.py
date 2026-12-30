from collections.abc import Callable
from typing import Annotated, Any, cast

import httpx
from fastapi import Depends, Request
from muad_api import AppError, require_roles, require_session
from muad_api.context import current_tenant_id
from muad_api.error_codes import ErrorCode
from muad_artifact_store import NfsArtifactStore
from muad_common import SharedSettings
from muad_common.redis_client import RedisClient, create_redis_client, split_cluster_seeds
from muad_logging import get_logger
from muad_platform_sdk import PlatformAdapterRegistry, RedisPlatformSessionInvalidator

from ..application.artifact_fetch_service import ArtifactFetchService, ArtifactResolvePort
from ..application.artifact_fetch_tokens import (
    ArtifactFetchTokens,
    FetchGrantStore,
    InMemoryFetchGrantStore,
    RedisFetchGrantStore,
    configured_ttl_sec,
)
from ..application.auth_service import AuthService, ResolvedConsoleSession
from ..application.mcp_ports import McpCatalogCache, NullMcpCatalogCache
from ..application.model_probe_service import ProbeBudget, ProbeCapacityClient
from ..application.platform_adapter_service import build_default_registry
from ..application.platform_ports import NullPlatformSessionInvalidator, PlatformSessionInvalidator
from ..infrastructure.db import get_session_factory
from ..infrastructure.http_clients import (
    ProbeCapacityUnconfigured,
    build_probe_capacity_client,
    build_probe_http_client,
    probe_budget,
)
from ..infrastructure.mcp_catalog_cache import RedisMcpCatalogCache
from ..infrastructure.models.auth import ROLE_ADMIN, ConsoleAccount
from ..infrastructure.runtime_learning_client import RuntimeLearningClient
from ..infrastructure.runtime_memory_client import RuntimeMemoryClient
from ..infrastructure.settings import process_settings
from ..infrastructure.worker_client import WorkerAdminClient
from ..metrics import CONFIG_FAILURE_METRIC, record_reason

logger = get_logger(__name__)


class ConsoleSessionVerifier:
    """把 api-kit 的 `SessionVerifier` 协议适配到 Console 的账号/会话业务。

    会话校验原语（取 token、UNAUTHORIZED/FORBIDDEN 语义）由 api-kit 提供；
    本类返回账号与续期结果，并持有自己的短事务提交滑动续期。

    `settings_provider` 由装配根注入 `app.state.settings`；未跑 lifespan 的 ASGI 测试
    回落到进程级缓存，避免每个已认证请求都构造一次 `SharedSettings`。
    """

    def __init__(self, settings_provider: Callable[[], SharedSettings] = process_settings) -> None:
        self._settings_provider = settings_provider

    async def verify(self, session_token: str) -> ResolvedConsoleSession | None:
        tenant_id = current_tenant_id() or self._settings_provider().default_tenant_id
        try:
            async with get_session_factory()() as session:
                account = await AuthService(session, tenant_id=tenant_id).resolve_session(session_token)
                await session.commit()
        except AppError:
            return None
        return account


class ConsoleRoleResolver:
    """把 Console 的单一 `role` 字段适配成 api-kit 需要的角色集合。"""

    async def roles_for(self, principal: Any) -> tuple[str, ...]:
        return (principal.account.role,) if isinstance(principal, ResolvedConsoleSession) else ()


def build_console_redis_client(settings: SharedSettings) -> RedisClient:
    seeds = split_cluster_seeds(settings.redis_cluster_seeds)
    return create_redis_client(
        settings.redis_url or "",
        mode=settings.redis_mode,
        seeds=seeds,
        decode_responses=True,
    )


def get_header_tenant_id(request: Request) -> str:
    """请求头派生的租户——**只给内部服务与公开入口用**，不要在用户态路由上使用。

    租户是**已认证主体**的属性，不是客户端可声明的属性：用户态路由一律用 `AccountTenantId`。
    保留本依赖只覆盖两处无主体可依的场景：`/internal/*`（另有服务身份门控）与公开登录
    （无会话，只能靠头按租户定位账号）。见 `HeaderTenantId`。
    """
    return current_tenant_id() or get_settings(request).default_tenant_id


def get_settings(request: Request) -> SharedSettings:
    """装配根注入的设置优先；未跑 lifespan 的 ASGI 测试回落到进程级缓存。"""
    settings: SharedSettings | None = getattr(request.app.state, "settings", None)
    return settings if settings is not None else process_settings()


SettingsDep = Annotated[SharedSettings, Depends(get_settings)]


def service_token(request: Request) -> str | None:
    """内部服务身份的期望值：装配根在 lifespan 建一次 settings，请求路径复用。"""
    return get_settings(request).internal_service_token


def get_source_ip(request: Request) -> str | None:
    client = request.client
    return client.host if client is not None else None


async def get_current_account(principal: Annotated[Any, Depends(require_session)]) -> ConsoleAccount:
    if not isinstance(principal, ResolvedConsoleSession):
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    return principal.account


CurrentAccount = Annotated[ConsoleAccount, Depends(get_current_account)]


def get_account_tenant_id(account: CurrentAccount) -> str:
    """以登录账号所属租户为准，不信任浏览器可改写的 `X-Tenant-Id` 请求头。"""
    return account.tenant_id


AccountTenantId = Annotated[str, Depends(get_account_tenant_id)]

# 用户态/管理态路由的**默认**租户依赖就是账号租户：默认安全，用错需要显式 opt-in。
# 头派生版本另起名（`HeaderTenantId`），只允许内部服务与公开入口导入。
TenantId = AccountTenantId
HeaderTenantId = Annotated[str, Depends(get_header_tenant_id)]


async def require_admin(
    principal: Annotated[Any, Depends(require_roles(ROLE_ADMIN))],
) -> ConsoleAccount:
    if not isinstance(principal, ResolvedConsoleSession):
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    return principal.account


AdminAccount = Annotated[ConsoleAccount, Depends(require_admin)]


def get_worker_client(request: Request) -> WorkerAdminClient:
    """Console → Worker Admin API 的共享客户端（按进程缓存，测试可覆盖）。"""
    client = getattr(request.app.state, "worker_client", None)
    if client is None:
        settings = get_settings(request)
        client = WorkerAdminClient(
            settings.agent_worker_url, service_token=settings.internal_service_token
        )
        request.app.state.worker_client = client
    return client


WorkerClient = Annotated[WorkerAdminClient, Depends(get_worker_client)]


def get_runtime_memory_client(request: Request) -> RuntimeMemoryClient:
    """Console → Runtime 记忆管理写入口的共享客户端（按进程缓存，测试可覆盖）。

    Runtime 是唯一记忆写所有者（design §3.2.1）；配置不齐时在这里**明确报错**并留下指名日志，
    不放行一个必然被 403 拒绝的裸请求——那看起来像权限问题，实际是部署缺配置。
    """
    client: RuntimeMemoryClient | None = getattr(request.app.state, "runtime_memory_client", None)
    if client is None:
        settings = get_settings(request)
        missing = [
            name
            for name, value in (
                ("AGENT_RUNTIME_URL", settings.agent_runtime_url),
                ("INTERNAL_SERVICE_TOKEN", settings.internal_service_token),
            )
            if not value
        ]
        if missing:
            logger.warning("runtime_memory_client_unconfigured missing=%s", ",".join(missing))
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        client = RuntimeMemoryClient(
            settings.agent_runtime_url,
            service_token=settings.internal_service_token,
        )
        request.app.state.runtime_memory_client = client
    return client


def get_runtime_learning_client(request: Request) -> RuntimeLearningClient:
    client: RuntimeLearningClient | None = getattr(request.app.state, "runtime_learning_client", None)
    if client is None:
        settings = get_settings(request)
        if not settings.agent_runtime_url or not settings.internal_service_token:
            logger.warning("runtime_learning_client_unconfigured")
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        client = RuntimeLearningClient(
            settings.agent_runtime_url,
            service_token=settings.internal_service_token,
        )
        request.app.state.runtime_learning_client = client
    return client


RuntimeLearningClientDep = Annotated[
    RuntimeLearningClient, Depends(get_runtime_learning_client)
]

RuntimeMemoryClientDep = Annotated[RuntimeMemoryClient, Depends(get_runtime_memory_client)]


def get_probe_capacity_client(request: Request) -> ProbeCapacityClient:
    """Console → Runtime 受信容量端口（API-17）的共享客户端（按进程缓存，测试可覆盖）。

    探测必须先占额再发 HTTP；装配根（`main.lifespan`）按 typed 设置建池并注入，未注入时用
    同一工厂现建（未跑 lifespan 的 ASGI 测试）；配置不齐时在这里**明确报错**并留下指名日志，
    不放行一个必然被 403 拒绝的裸请求——那看起来像权限问题，实际是部署缺配置。
    """
    client: ProbeCapacityClient | None = getattr(request.app.state, "probe_capacity_client", None)
    if client is None:
        try:
            client = build_probe_capacity_client(get_settings(request))
        except ProbeCapacityUnconfigured as exc:
            logger.warning("probe_capacity_client_unconfigured missing=%s", ",".join(exc.missing))
            record_reason(
                CONFIG_FAILURE_METRIC, "missing_service_identity", {"component": "probe_capacity"}
            )
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from None
        request.app.state.probe_capacity_client = client
    return client


ProbeCapacityClientDep = Annotated[ProbeCapacityClient, Depends(get_probe_capacity_client)]


def get_probe_http_client(request: Request) -> httpx.AsyncClient:
    """探针的模型池客户端（按进程缓存）：装配根注入的实例优先，未注入时用同一工厂现建。

    模型探测与容量端口**各建各的池**（design §3.7）：探测突发不挤占短控制请求。
    """
    client: httpx.AsyncClient | None = getattr(request.app.state, "probe_http_client", None)
    if client is None:
        client = build_probe_http_client(get_settings(request))
        request.app.state.probe_http_client = client
    return client


ProbeHttpClientDep = Annotated[httpx.AsyncClient, Depends(get_probe_http_client)]


def get_probe_budget(request: Request) -> ProbeBudget:
    """探针执行预算（按进程缓存）：装配根注入的契约常量，请求路径不重抄默认值。"""
    budget: ProbeBudget | None = getattr(request.app.state, "probe_budget", None)
    if budget is None:
        budget = probe_budget(get_settings(request))
        request.app.state.probe_budget = budget
    return budget


ProbeBudgetDep = Annotated[ProbeBudget, Depends(get_probe_budget)]


def get_adapter_registry(request: Request) -> "PlatformAdapterRegistry":
    registry = getattr(request.app.state, "platform_adapters", None)
    if registry is None:
        registry = build_default_registry()
        request.app.state.platform_adapters = registry
    return registry


def get_platform_sessions(request: Request) -> PlatformSessionInvalidator:
    sessions = getattr(request.app.state, "platform_sessions", None)
    if sessions is not None:
        return cast(PlatformSessionInvalidator, sessions)
    redis_url = get_settings(request).redis_url
    if not redis_url:
        invalidator: PlatformSessionInvalidator = NullPlatformSessionInvalidator()
    else:
        client = build_console_redis_client(get_settings(request))
        request.app.state.platform_sessions_client = client
        invalidator = RedisPlatformSessionInvalidator(client)
    request.app.state.platform_sessions = invalidator
    return invalidator


def get_mcp_catalog_cache(request: Request) -> McpCatalogCache:
    cache = getattr(request.app.state, "mcp_catalog_cache", None)
    if cache is not None:
        return cast(McpCatalogCache, cache)
    redis_url = get_settings(request).redis_url
    if not redis_url:
        resolved: McpCatalogCache = NullMcpCatalogCache()
    else:
        client = build_console_redis_client(get_settings(request))
        request.app.state.mcp_catalog_cache_client = client
        resolved = RedisMcpCatalogCache(client)
    request.app.state.mcp_catalog_cache = resolved
    return resolved


def get_artifact_fetch_tokens(request: Request) -> ArtifactFetchTokens:
    """取件令牌的签发/兑换器（按进程缓存，测试可覆盖）。

    存储按部署形态选择：有 `REDIS_URL` ⇒ 共享存储（多 worker 下 A 签的链接 B 也能兑换，
    可撤销靠 DEL）；没有 Redis ⇒ 进程内存储，只适用于单进程开发。
    """
    tokens = getattr(request.app.state, "artifact_fetch_tokens", None)
    if tokens is None:
        redis_url = get_settings(request).redis_url
        store: FetchGrantStore
        if redis_url:
            client = build_console_redis_client(get_settings(request))
            # 生命周期收尾要能关掉这个连接（与 platform_sessions_client 同口径）。
            request.app.state.artifact_fetch_tokens_client = client
            store = RedisFetchGrantStore(client)
        else:
            store = InMemoryFetchGrantStore()
        tokens = ArtifactFetchTokens(ttl_sec=configured_ttl_sec(), store=store)
        request.app.state.artifact_fetch_tokens = tokens
    return tokens


def get_artifact_fetch_service(request: Request) -> ArtifactFetchService:
    """取件服务（按进程缓存）：真实共享 store + 指向 runtime 的**解析单点**。

    归属与元信息一律问 runtime 的 `/internal/artifacts/{id}`，而不是自己查 `runtime.artifact`。

    **理由不是"console 从不跨 schema 读"**（那不是真的：`audit_query_repository` 就 JOIN 了
    `runtime.run_record`），而是**口径只能有一处**：`artifact` 行 → `AttachmentRef` 的映射
    （`kind` 归什么、文件名缺省怎么填、`is_deleted` 怎么算）在 runtime 侧已经是权威定义，
    worker 的后台投递也走它。console 再抄一份，两边迟早分叉，而分叉的表现是**同一份产物在
    两条路径上被判成不同形态**——不报错，只是发出去的东西不对。
    """
    service = getattr(request.app.state, "artifact_fetch_service", None)
    if service is None:
        settings = get_settings(request)
        service = ArtifactFetchService(
            store=NfsArtifactStore(settings.artifact_root),
            resolver=ArtifactResolvePort(
                settings.agent_runtime_url,
                service_token=settings.internal_service_token,
            ),
        )
        request.app.state.artifact_fetch_service = service
    return service


FetchTokensDep = Annotated[ArtifactFetchTokens, Depends(get_artifact_fetch_tokens)]
FetchServiceDep = Annotated[ArtifactFetchService, Depends(get_artifact_fetch_service)]
