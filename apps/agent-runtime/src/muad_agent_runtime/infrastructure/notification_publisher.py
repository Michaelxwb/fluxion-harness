"""通知先落库再实时发布。失败只补发控制信号，不重播旧内容、不回写持久事实。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable
from typing import Final, cast

import redis.asyncio
from muad_common import process_settings
from muad_common.notification_keys import (
    NOTIFICATION_WATERMARK_TTL_SEC,
    notification_watermark_key,
)
from muad_common.redis_client import create_redis_client
from muad_logging import get_logger
from redis.asyncio.cluster import RedisCluster
from redis.exceptions import RedisClusterException, RedisError

logger = get_logger(__name__)

#: 全局通知频道：gateway 每个 Pod 订阅一次，按 tenant/user 路由到本 Pod 的 SSE 流。
NOTIFICATION_CHANNEL: Final = "muad:webchat.notifications"
_MAX_PENDING: Final = 1024
_RETRY_CAP_SEC: Final = 1.0
_REDIS_ERRORS = (RedisError, RedisClusterException, OSError)


class NullNotificationPublisher:
    """未配置 Redis / 测试装配：显式空实现（客户端仍有持久回填）。"""

    async def publish(
        self,
        *,
        tenant_id: str,
        user_id: uuid.UUID,
        notification_id: uuid.UUID,
        seq: int,
        notification: dict[str, object],
    ) -> None:
        return None

    async def aclose(self) -> None:
        return None


#: 单次 EVAL 往返内顺序执行 SET(水位) → PUBLISH；cluster 下 keyed 客户端按 key slot 路由，
#: Redis Cluster 自身会把 PUBLISH 广播到其余节点，因此不需要第二条 pub/sub 连接。
_PUBLISH_SCRIPT = """
local prior = redis.call('GET', KEYS[1])
if not prior or #prior < #ARGV[1] or (#prior == #ARGV[1] and prior < ARGV[1]) then
    redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
end
return redis.call('PUBLISH', ARGV[3], ARGV[4])
"""


class NotificationPublisher:
    """Redis Pub/Sub 发布器；`publish` 永不上抛（事实已在 PG 提交）。"""

    def __init__(
        self,
        client: redis.asyncio.Redis | RedisCluster,
        *,
        pubsub_client: redis.asyncio.Redis | None = None,
        channel: str = NOTIFICATION_CHANNEL,
    ) -> None:
        self._keyed: redis.asyncio.Redis | RedisCluster = client
        self._extra_client = pubsub_client
        self._channel = channel
        self._pending: set[tuple[str, uuid.UUID | None]] = set()
        self._restart = False
        self._worker: asyncio.Task[None] | None = None

    async def publish(
        self,
        *,
        tenant_id: str,
        user_id: uuid.UUID,
        notification_id: uuid.UUID,
        seq: int,
        notification: dict[str, object],
    ) -> None:
        payload = json.dumps(
            {
                "tenant_id": tenant_id,
                "user_id": str(user_id),
                "notification_id": str(notification_id),
                "seq": int(seq),
                "notification": notification,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        try:
            result = self._keyed.eval(
                _PUBLISH_SCRIPT,
                1,
                notification_watermark_key(tenant_id, user_id),
                str(int(seq)),
                str(NOTIFICATION_WATERMARK_TTL_SEC),
                self._channel,
                payload,
            )
            await cast(Awaitable[object], result)
        except _REDIS_ERRORS as exc:
            self.invalidate(tenant_id, user_id)
            logger.warning(
                "webchat_notification_publish_failed",
                extra={"error_type": type(exc).__name__},
            )

    def invalidate(self, tenant_id: str, user_id: uuid.UUID) -> None:
        self._merge(tenant_id, user_id)
        self._schedule()

    def recover(self) -> None:
        """重启后内存里已没有可恢复的用户清单。"""
        self._restart = True
        self._pending.clear()
        self._schedule()

    def _merge(self, tenant: str, user: uuid.UUID | None) -> None:
        if self._restart or (tenant, None) in self._pending or (tenant, user) in self._pending:
            return
        if user is None or len(self._pending) >= _MAX_PENDING:
            self._pending = {key for key in self._pending if key[0] != tenant}
            user = None
        if len(self._pending) >= _MAX_PENDING:
            # 所有槽都是其它租户，连租户级提示也放不下，按重启语义恢复。
            logger.warning("webchat_notification_tenant_overflow")
            self.recover()
            return
        self._pending.add((tenant, user))

    def _schedule(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._drain(), name="notification-invalidations")

    async def _control(self, body: str) -> None:
        client = self._extra_client or self._keyed
        if isinstance(client, RedisCluster):
            await client.execute_command(
                "PUBLISH", self._channel, body, target_nodes=RedisCluster.DEFAULT_NODE,
            )
        else:
            await cast(Awaitable[object], client.publish(self._channel, body))

    async def _drain(self) -> None:
        delay = 0.1
        while self._pending or self._restart:
            batch, self._pending = self._pending, set()
            restart, self._restart = self._restart, False
            body = json.dumps({"restart": True} if restart else {"invalidate": list(batch)}, default=str)
            try:
                async with asyncio.timeout(_RETRY_CAP_SEC):
                    await self._control(body)
            except _REDIS_ERRORS as exc:
                logger.warning(
                    "webchat_invalidation_publish_failed", extra={"error_type": type(exc).__name__},
                )
                if restart:
                    self.recover()
                for scope in batch:
                    self._merge(*scope)
                await asyncio.sleep(delay)
                delay = min(_RETRY_CAP_SEC, delay * 2)
            else:
                delay = 0.1

    async def aclose(self) -> None:
        if self._worker is not None:
            try:
                await asyncio.wait_for(self._worker, _RETRY_CAP_SEC)
            except TimeoutError:
                logger.warning("webchat_invalidation_shutdown_timeout")
        if self._extra_client is not None and self._extra_client is not self._keyed:
            await self._extra_client.aclose()
        await self._keyed.aclose()


_publisher: NotificationPublisher | NullNotificationPublisher | None = None


def get_notification_publisher() -> NotificationPublisher | NullNotificationPublisher:
    """进程级发布器：Redis 未配置时显式空实现，不静默伪造发布。"""
    global _publisher
    if _publisher is None:
        settings = process_settings()
        if not settings.redis_url:
            _publisher = NullNotificationPublisher()
        else:
            seeds = [
                item.strip()
                for item in (settings.redis_cluster_seeds or "").split(",")
                if item.strip()
            ]
            mode = settings.redis_mode
            _publisher = NotificationPublisher(
                create_redis_client(
                    settings.redis_url, mode=mode, seeds=seeds, decode_responses=True
                )
            )
    return _publisher


def start_notification_publisher() -> None:
    publisher = get_notification_publisher()
    if isinstance(publisher, NotificationPublisher):
        publisher.recover()


def invalidate_notifications(tenant_id: str, user_id: uuid.UUID) -> None:
    """由进程装配根持有发布器。提交回调只合并本地提示，绝不等待网络。"""
    if isinstance(_publisher, NotificationPublisher):
        _publisher.invalidate(tenant_id, user_id)


async def close_notification_publisher() -> None:
    global _publisher
    if _publisher is not None:
        publisher, _publisher = _publisher, None
        await publisher.aclose()


def reset_notification_publisher() -> None:
    """测试专用：丢弃进程级实例（不等待 Redis 关闭）。"""
    global _publisher
    _publisher = None
