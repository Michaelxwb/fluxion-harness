"""Connector 入站批次设置的读取与租户级缓存。

设置权威在 Console 平台设置快照（`im.inbound_batch_*`）；Connector 不能把窗口写死。
读取失败时按“最近一次成功快照 → 代码默认值”降级，并留下 WARNING——入站消息不能因为
设置面抖动被阻断。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from muad_api import AppError
from muad_contracts.platform_settings import (
    PlatformSettings,
    PlatformSettingsClient,
    PlatformSettingsError,
    default_platform_settings,
    parse_platform_settings,
)
from muad_logging import get_logger

logger = get_logger(__name__)

PLATFORM_SETTINGS_CACHE_TTL_SEC = 60.0
#: 回复目标比 Run/Task 最大期限多留的余量；只覆盖投递/收尾窗口，不是新配置项。
REPLY_TARGET_TTL_MARGIN_SEC = 300


@dataclass(frozen=True, slots=True)
class ConnectorBatchSettings:
    quiet_ms: int
    max_wait_ms: int
    media_wait_ms: int
    multi_quiet_ms: int
    max_attachments: int
    reply_target_ttl_sec: int

    @classmethod
    def from_settings(cls, settings: PlatformSettings) -> ConnectorBatchSettings:
        return cls(
            quiet_ms=settings.im.inbound_batch_quiet_ms,
            max_wait_ms=settings.im.inbound_batch_max_wait_ms,
            media_wait_ms=settings.im.inbound_batch_media_wait_ms,
            multi_quiet_ms=settings.im.inbound_batch_multi_quiet_ms,
            max_attachments=settings.im.inbound_batch_max_attachments,
            reply_target_ttl_sec=reply_target_ttl_sec(settings),
        )


def reply_target_ttl_sec(settings: PlatformSettings) -> int:
    """回复目标保留期覆盖 Run/Task 最大期限；复用既有执行期限，不新增配置。"""
    deadline_sec = max(
        settings.agent.deadline_ms / 1000,
        settings.task.execution_timeout_sec,
        settings.task.default_deadline_hours * 3600,
    )
    return int(deadline_sec) + REPLY_TARGET_TTL_MARGIN_SEC


def default_batch_settings() -> ConnectorBatchSettings:
    return ConnectorBatchSettings.from_settings(default_platform_settings())


class ConnectorPlatformSettings:
    """按租户缓存平台设置，只投影批次需要的值。"""

    def __init__(
        self,
        client: PlatformSettingsClient,
        *,
        ttl_sec: float = PLATFORM_SETTINGS_CACHE_TTL_SEC,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive")
        self._client = client
        self._ttl_sec = ttl_sec
        self._clock = clock
        self._cache: dict[str, tuple[float, ConnectorBatchSettings]] = {}
        self._defaults = default_batch_settings()

    async def batch(self, tenant_id: str) -> ConnectorBatchSettings:
        cached = self._cache.get(tenant_id)
        if cached is not None and self._clock() - cached[0] < self._ttl_sec:
            return cached[1]
        try:
            snapshot = await self._client.fetch_snapshot(tenant_id=tenant_id)
            settings = parse_platform_settings(snapshot.settings)
            resolved = ConnectorBatchSettings.from_settings(settings)
        except (AppError, PlatformSettingsError) as exc:
            if cached is not None:
                logger.warning(
                    "connector_platform_settings_fallback tenant_id=%s error=%s using=last-known",
                    tenant_id,
                    type(exc).__name__,
                )
                return cached[1]
            logger.warning(
                "connector_platform_settings_fallback tenant_id=%s error=%s using=defaults",
                tenant_id,
                type(exc).__name__,
            )
            return self._defaults
        self._cache[tenant_id] = (self._clock(), resolved)
        return resolved

    async def aclose(self) -> None:
        close = getattr(self._client, "aclose", None)
        if close is not None:
            await close()


__all__ = [
    "ConnectorBatchSettings",
    "ConnectorPlatformSettings",
    "PLATFORM_SETTINGS_CACHE_TTL_SEC",
    "REPLY_TARGET_TTL_MARGIN_SEC",
    "default_batch_settings",
    "reply_target_ttl_sec",
]
