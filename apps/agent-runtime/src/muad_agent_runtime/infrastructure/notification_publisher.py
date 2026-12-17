"""Webchat 通知的实时发布（Redis Pub/Sub，SSE 通知流的源）。

通知事实先落 PG（`ChannelNotification`，与终态同事务）；**提交后**再 best-effort 发布一个
轻量事件（tenant/user/notification_id/seq）。发布失败只告警：客户端重连时按持久 seq 回填，
实时通道故障不能回滚业务事实，也不能伪造通知。
"""

from __future__ import annotations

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
from redis.exceptions import RedisError

logger = get_logger(__name__)

#: 全局通知频道：gateway 每个 Pod 订阅一次，按 tenant/user 路由到本 Pod 的 SSE 流。
NOTIFICATION_CHANNEL: Final = "muad:webchat.notifications"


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
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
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
        except (RedisError, OSError) as exc:
            logger.warning(
                "webchat_notification_publish_failed",
                extra={"error_type": type(exc).__name__},
            )

    async def aclose(self) -> None:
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


async def close_notification_publisher() -> None:
    global _publisher
    if _publisher is not None:
        publisher, _publisher = _publisher, None
        await publisher.aclose()


def reset_notification_publisher() -> None:
    """测试专用：丢弃进程级实例（不等待 Redis 关闭）。"""
    global _publisher
    _publisher = None
