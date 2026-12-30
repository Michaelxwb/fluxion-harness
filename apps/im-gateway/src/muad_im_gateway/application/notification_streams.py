"""每个 Gateway 进程共享一条 Redis 订阅，按租户、用户分发提交后的通知和失效提示。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Final

import redis.asyncio
from muad_common.notification_keys import notification_watermark_key
from muad_logging import get_logger
from redis.asyncio.cluster import RedisCluster
from redis.exceptions import RedisClusterException, RedisError

logger = get_logger(__name__)

NOTIFICATION_CHANNEL: Final = "muad:webchat.notifications"
DEFAULT_QUEUE_SIZE: Final = 256
_SUBSCRIBE_TIMEOUT_SEC: Final = 1.0


@dataclass(frozen=True, slots=True)
class NotificationSignal:
    tenant_id: str
    user_id: uuid.UUID
    notification_id: uuid.UUID
    seq: int
    notification: dict[str, object] | None = None


class NotificationSubscription(asyncio.Queue[NotificationSignal | None]):
    """关闭同时撤销在途查询和未交付帧，结束哨兵唤醒正在等待的消费者。"""

    def __init__(self, maxsize: int) -> None:
        super().__init__(maxsize)
        self.closed = False
        self.first_seq: int | None = None
        self.restart = False

    def put_nowait(self, item: NotificationSignal | None) -> None:
        if self.closed:
            return
        if item is not None and (self.first_seq is None or item.seq < self.first_seq):
            self.first_seq = item.seq
        if self.full():
            logger.warning("notification_stream_slow_subscriber")
            self.close()
        else:
            super().put_nowait(item)

    def close(self, *, restart: bool = False) -> None:
        if self.closed:
            return
        self.closed = True
        self.restart = restart
        while not self.empty():
            self.get_nowait()
        super().put_nowait(None)


class NotificationStreamHub:
    """确认上游订阅后开放注册。上游中断或隐式重订都会结束上一代。"""

    def __init__(
        self,
        client: redis.asyncio.Redis,
        *,
        key_client: redis.asyncio.Redis | RedisCluster | None = None,
        channel: str = NOTIFICATION_CHANNEL,
        queue_size: int = DEFAULT_QUEUE_SIZE,
    ) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be positive")
        self._pubsub = client
        self._keyed = key_client or client
        self._channel = channel
        self._queue_size = queue_size
        self._ready = asyncio.Event()
        self._subscribers: dict[tuple[str, uuid.UUID], set[NotificationSubscription]] = {}

    @asynccontextmanager
    async def subscribe(
        self, tenant_id: str, user_id: uuid.UUID
    ) -> AsyncIterator[NotificationSubscription]:
        queue = NotificationSubscription(self._queue_size)
        try:
            async with asyncio.timeout(_SUBSCRIBE_TIMEOUT_SEC):
                await self._ready.wait()
        except TimeoutError:
            logger.warning("notification_stream_redis_not_ready")
        if not self._ready.is_set():
            queue.close()
            yield queue
            return
        key = (tenant_id, user_id)
        queues = self._subscribers.setdefault(key, set())
        queues.add(queue)
        try:
            yield queue
        finally:
            queues.discard(queue)
            if not queues:
                self._subscribers.pop(key, None)
            if queue.restart:
                # 同一批进程重启只让旧订阅结束一次，按用户错峰放行重连。
                await asyncio.sleep(0.25 + (hash(key) % 500) / 1000)

    async def run_forever(self) -> None:
        """subscribe() 只写命令，收到 listen() 返回的确认帧才完成交接。"""
        while True:
            pubsub = self._pubsub.pubsub()
            try:
                await pubsub.subscribe(self._channel)
                async for message in pubsub.listen():
                    if message.get("type") == "subscribe":
                        if self._ready.is_set():
                            self._disconnect()
                        self._ready.set()
                    elif message.get("type") == "message":
                        self._dispatch(message.get("data"))
            except (RedisError, OSError) as exc:
                logger.warning("notification_stream_redis_failed", extra={"error_type": type(exc).__name__})
            finally:
                self._disconnect()
                await pubsub.aclose()  # type: ignore[no-untyped-call]
            await asyncio.sleep(_SUBSCRIBE_TIMEOUT_SEC)

    def _disconnect(self) -> None:
        self._ready.clear()
        for queues in self._subscribers.values():
            for queue in queues:
                queue.close()

    async def watermark(self, tenant_id: str, user_id: uuid.UUID) -> int | None:
        """Redis 水位仅用于避免重复回填，不能充当未读数或授权。"""
        try:
            async with asyncio.timeout(_SUBSCRIBE_TIMEOUT_SEC):
                raw = await self._keyed.get(notification_watermark_key(tenant_id, user_id))
            if raw is not None:
                value = int(raw)
                if value >= 0:
                    return value
                logger.warning("notification_stream_watermark_invalid")
        except (RedisError, RedisClusterException, OSError, TypeError, ValueError) as exc:
            logger.warning("notification_stream_watermark_failed", extra={"error_type": type(exc).__name__})
        return None

    def _dispatch(self, raw: object) -> None:
        try:
            if not isinstance(raw, str):
                raise TypeError
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise TypeError
            if data == {"restart": True}:
                for queues in self._subscribers.values():
                    for queue in queues:
                        queue.close(restart=True)
                return
            if "invalidate" in data:
                for tenant, user in data["invalidate"]:
                    self._invalidate(tenant, uuid.UUID(user) if user is not None else None)
                return
            signal = NotificationSignal(
                tenant_id=str(data["tenant_id"]),
                user_id=uuid.UUID(str(data["user_id"])),
                notification_id=uuid.UUID(str(data["notification_id"])),
                seq=int(data["seq"]),
                notification=data.get("notification") if isinstance(data.get("notification"), dict) else None,
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            logger.warning("notification_stream_bad_payload")
            return
        for queue in self._subscribers.get((signal.tenant_id, signal.user_id), ()):
            queue.put_nowait(signal)

    def _invalidate(self, tenant: str, user: uuid.UUID | None) -> None:
        if user is not None:
            for queue in self._subscribers.get((tenant, user), ()):
                queue.close()
            return
        for (owner, _), queues in self._subscribers.items():
            if tenant == owner:
                for queue in queues:
                    queue.close(restart=True)

    async def aclose(self) -> None:
        self._disconnect()
        self._subscribers.clear()
