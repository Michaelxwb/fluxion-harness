"""Connector 进程入口：只暴露 `/healthz`、`/readyz`、`/metrics`。

没有公开业务路由：终端用户的 HTTP 只打到 Gateway，Connector 只持有渠道长连接并消费
Redis Stream。探针/指标端口是运维面，不是业务面（design §4.1「不暴露公开 HTTP」）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI
from muad_api import install_health_probes
from muad_artifact_store import NfsArtifactStore
from muad_common import SharedSettings
from muad_common.redis_client import (
    RedisClient,
    RedisTopologyMismatch,
    create_redis_client,
    verify_redis_topology,
)
from muad_im_core import BotSnapshotCache, InboundPublisher, RedisBatchJournal
from muad_im_gateway.application.inbound_attachments import InboundAttachmentStore
from muad_im_gateway.application.runtime_client import RuntimeClient
from muad_im_gateway.channels.base import ArtifactLinkIssuer
from muad_logging import configure_logging, get_logger
from redis.exceptions import RedisError as RedisErrorType

from .channels.probe import HttpProbeChannelAdapter
from .channels.wecom.adapter import WeComAdapter
from .lease import RedisLeaseManager
from .metrics import install_connector_metrics
from .outbound import CommandExecutor, OutboundRunner
from .platform_settings import ConnectorPlatformSettings
from .reply_store import ReplyStore
from .runtime import ConnectorAdapterPort, ConnectorRuntime
from .settings import connector_settings

logger = get_logger(__name__)

SERVICE_NAME = "muad-im-connector"


@dataclass
class ConnectorResources:
    redis: RedisClient
    console: object
    platform_settings: ConnectorPlatformSettings
    adapter: ConnectorAdapterPort
    runtime: ConnectorRuntime
    run_reader: RuntimeClient


def _cluster_seeds(settings: SharedSettings) -> list[str]:
    raw = (settings.redis_cluster_seeds or "").strip()
    return [item.strip() for item in raw.split(",") if item.strip()]


def _require(value: str | None, name: str) -> str:
    if not value:
        raise RuntimeError(f"{name} is required but not configured")
    return value


def _build_adapter(
    settings: SharedSettings,
    *,
    artifact_store: NfsArtifactStore,
    fetch_links: ArtifactLinkIssuer,
) -> ConnectorAdapterPort:
    """通道适配器的装配点：`CHANNEL_PROBE_URL` 有值 → HTTP 探针，否则真实企微长连接。

    两条路都是 Connector 的**通道适配器表面**；切换只影响协议实现，不影响租约/回复/媒体编排。
    """
    if settings.channel_probe_url:
        return HttpProbeChannelAdapter(settings.channel_probe_url)
    return WeComAdapter(
        artifact_store=artifact_store,
        fetch_links=fetch_links,
        status_updates_per_second=settings.im_progress_updates_per_second,
    )


def _build_resources(settings: SharedSettings) -> ConnectorResources:
    from muad_im_gateway.application.console_client import ConsoleClient
    from muad_im_gateway.infrastructure.platform_settings_client import (
        ConsolePlatformSettingsClient,
    )

    connector = connector_settings()
    redis = create_redis_client(
        _require(settings.redis_url, "REDIS_URL"),
        mode=settings.redis_mode,
        seeds=_cluster_seeds(settings),
        decode_responses=True,
        max_connections=64,
    )
    logger.info(
        "connector_redis_configured mode=%s owner=%s",
        settings.redis_mode,
        connector.owner_id,
    )
    console = ConsoleClient(
        _require(settings.console_platform_url, "CONSOLE_PLATFORM_URL"),
        service_token=settings.internal_service_token,
    )
    platform_settings = ConnectorPlatformSettings(
        ConsolePlatformSettingsClient(
            _require(settings.console_platform_url, "CONSOLE_PLATFORM_URL"),
            service_token=settings.internal_service_token,
            caller="connector",
        )
    )
    artifact_store = NfsArtifactStore(settings.artifact_root)
    adapter = _build_adapter(settings, artifact_store=artifact_store, fetch_links=console)
    leases = RedisLeaseManager(
        redis, owner_id=connector.owner_id, ttl_sec=connector.connector_lease_ttl_sec
    )
    replies = ReplyStore(redis)
    publisher = InboundPublisher(
        redis,
        shards=settings.inbound_stream_shards,
        stream_maxlen=settings.inbound_stream_maxlen,
        lost_after_sec=connector.connector_inbound_lost_after_sec,
        pause_before_xadd_sec=connector.connector_test_pause_before_xadd_sec,
    )
    run_reader = RuntimeClient(settings.agent_runtime_url, service_token=settings.internal_service_token)
    executor = CommandExecutor(
        adapter=adapter, leases=leases, replies=replies, owner_id=connector.owner_id, run_reader=run_reader,
    )
    outbound = OutboundRunner(
        redis,
        executor=executor,
        leases=leases,
        batch=connector.connector_outbound_batch,
        max_age_sec=connector.connector_command_max_age_sec,
        max_attempts=connector.connector_command_max_attempts,
    )
    holder: dict[str, ConnectorRuntime] = {}
    snapshot = BotSnapshotCache(
        console,
        tenant_id=settings.default_tenant_id,
        # 只取本角色接管的通道：企微 secret 不流向 Gateway，反之亦然（NFR-SEC-01）。
        channels=connector.handled_channels,
        interval_sec=settings.bot_snapshot_poll_sec,
        on_snapshot_changed=lambda items: holder["runtime"].on_snapshot(items),
    )
    runtime = ConnectorRuntime(
        tenant_id=settings.default_tenant_id,
        handled_channels=connector.handled_channels,
        adapter=adapter,
        leases=leases,
        replies=replies,
        publisher=publisher,
        outbound=outbound,
        snapshot=snapshot,
        renew_sec=connector.connector_lease_renew_sec,
        platform_settings=platform_settings,
        batch_journal=RedisBatchJournal(redis),
        attachment_concurrency=connector.connector_attachment_concurrency,
        # 入站附件：字节只在本进程取（渠道凭据不出适配器），落共享存储后上行只给引用。
        attachment_store=InboundAttachmentStore(artifact_store),
    )
    holder["runtime"] = runtime
    # 适配器的原始消息回调必须在 runtime 建好之后绑定（runtime 持有有界队列）。
    adapter.set_raw_sink(runtime.raw_sink)
    return ConnectorResources(
        redis=redis,
        console=console,
        platform_settings=platform_settings,
        adapter=adapter,
        runtime=runtime,
        run_reader=run_reader,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = SharedSettings()
    resources = _build_resources(settings)
    try:
        await verify_redis_topology(resources.redis, mode=settings.redis_mode)
    except RedisTopologyMismatch:
        await resources.run_reader.aclose()
        await resources.redis.aclose()
        raise
    except (RedisErrorType, OSError) as exc:
        # 不可达属于可用性问题：租约/入站在循环里降级重试，不阻断进程启动。
        logger.warning(
            "connector_redis_topology_unverified mode=%s error=%s",
            settings.redis_mode,
            type(exc).__name__,
        )
    app.state.resources = resources
    await resources.runtime.start()
    try:
        yield
    finally:
        await resources.runtime.stop()
        await resources.platform_settings.aclose()
        await resources.run_reader.aclose()
        await resources.console.aclose()  # type: ignore[attr-defined]
        await resources.redis.aclose()


configure_logging(SERVICE_NAME)
app = FastAPI(title=SERVICE_NAME, lifespan=lifespan)


async def _redis_check() -> bool:
    resources: ConnectorResources | None = getattr(app.state, "resources", None)
    if resources is None:
        return False
    try:
        return bool(await resources.redis.ping())
    except Exception:  # noqa: BLE001 - 探针只回答"就绪/不就绪"
        return False


def _snapshot_check() -> bool:
    resources: ConnectorResources | None = getattr(app.state, "resources", None)
    return bool(resources and resources.runtime.ready)


def _detail() -> dict[str, object]:
    resources: ConnectorResources | None = getattr(app.state, "resources", None)
    return resources.runtime.readiness_detail() if resources else {}


install_health_probes(
    app,
    {"redis": _redis_check, "snapshot": lambda: _snapshot_check()},
    detail=_detail,
)
install_connector_metrics(app)
