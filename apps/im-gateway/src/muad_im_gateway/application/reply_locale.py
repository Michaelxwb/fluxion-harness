"""Last validated reply language for a tenant, used only for error feedback."""

from __future__ import annotations

import asyncio

from muad_api import AppError
from muad_common.redis_client import RedisClient
from muad_contracts.platform_settings import PlatformSettingsClient, PlatformSettingsSnapshot
from muad_logging import get_logger
from redis.exceptions import RedisClusterException, RedisError

from .platform_settings import resolve_platform_settings

logger = get_logger(__name__)

_UPDATE = """
local old = redis.call('HGET', KEYS[1], 'revision')
if not old or tonumber(old) <= tonumber(ARGV[1]) then
  redis.call('HSET', KEYS[1], 'revision', ARGV[1], 'locale', ARGV[2])
end
"""


class ReplyLocaleSettings:
    def __init__(self, source: PlatformSettingsClient, redis: RedisClient | None = None):
        self.source = source
        self.redis = redis
        self._busy_lock = asyncio.Lock()
        self._synced: dict[str, tuple[int, str]] = {}
        self.recent: dict[str, tuple[int, str]] = {}

    async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
        snapshot = await self.source.fetch_snapshot(tenant_id=tenant_id, trace_id=trace_id)
        locale = resolve_platform_settings(snapshot).locale.default_locale
        current = (snapshot.revision, locale)
        previous = self.recent.get(tenant_id)
        if previous is None or current[0] >= previous[0]:
            self.recent[tenant_id] = current
        if self.redis is not None and self._synced.get(tenant_id) != current:
            try:
                await self.redis.execute_command(
                    "EVAL", _UPDATE, 1, self._key(tenant_id), snapshot.revision, locale
                )
                self._synced[tenant_id] = current
            except (RedisClusterException, RedisError, OSError):
                logger.warning("reply_locale_write_failed tenant=%s", tenant_id)
        return snapshot

    @staticmethod
    def _key(tenant_id: str) -> str:
        return f"muad:im.reply-locale:{tenant_id}"

    async def fallback(self, tenant_id: str, default: str) -> str:
        latest = self.recent.get(tenant_id)
        if self.redis is not None:
            try:
                revision, locale = await self.redis.execute_command(
                    "HMGET", self._key(tenant_id), "revision", "locale"
                )
                if isinstance(locale, bytes):
                    locale = locale.decode("ascii")
                if locale in ("en-US", "zh-CN") and revision is not None:
                    if latest is None or int(revision) >= latest[0]:
                        latest = self.recent[tenant_id] = (int(revision), locale)
            except (RedisClusterException, RedisError, OSError, ValueError):
                logger.warning("reply_locale_read_failed tenant=%s", tenant_id)
        return latest[1] if latest else default

    async def busy_locale(self, tenant_id: str, default: str) -> str:
        if tenant_id in self.recent:
            return self.recent[tenant_id][1]
        async with self._busy_lock:
            if tenant_id not in self.recent:
                try:
                    await self.fetch_snapshot(tenant_id=tenant_id)
                except AppError:
                    logger.warning("busy_reply_settings_unavailable tenant=%s", tenant_id)
                    return await self.fallback(tenant_id, default)
            return self.recent[tenant_id][1]
