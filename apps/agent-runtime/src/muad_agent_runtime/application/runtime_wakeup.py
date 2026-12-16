"""Runtime 进程级轻量 wake hint：本地 event + Redis Pub/Sub（不含事实/不持久化）。

工作泵（continuation/late result/memory/control/delivery）在 PG durable 提交后通过
`after_commit` 收到唤醒；跨进程只发一条无载荷提示，订阅失败或丢失由各泵有界慢轮询兜底。
不建持久 token 队列，也不由 hint 决定状态、权限或是否执行。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from typing import Any, Protocol, cast

from muad_common.redis_client import create_pubsub_client_sync
from muad_logging import get_logger
from redis.exceptions import RedisClusterException, RedisError
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

logger = get_logger(__name__)

RUNTIME_WAKEUP_CHANNEL = "muad:runtime:wakeup"
LISTEN_RETRY_SEC = 5.0


class _RedisPubSubLike(Protocol):
    async def subscribe(self, *channels: str) -> Any: ...

    def listen(self) -> Any: ...

    async def __aenter__(self) -> _RedisPubSubLike: ...

    async def __aexit__(self, *args: object) -> None: ...


class _RedisClientLike(Protocol):
    async def ping(self) -> Any: ...

    async def publish(self, channel: str, message: str) -> int: ...

    def pubsub(self) -> _RedisPubSubLike: ...

    async def aclose(self) -> None: ...


class RuntimeWakeupHint:
    """进程内广播 + 可选 Redis Pub/Sub 提示；`wait` 超时即有界慢兜底节拍。"""

    def __init__(
        self,
        client: _RedisClientLike | None = None,
        *,
        channel: str = RUNTIME_WAKEUP_CHANNEL,
    ) -> None:
        self._client = client
        self._channel = channel
        self._waiters: set[asyncio.Event] = set()
        self._listener: asyncio.Task[None] | None = None
        self._publish_task: asyncio.Task[None] | None = None
        self.degraded = False
        if client is not None:
            self._listener = asyncio.create_task(self._listen(), name="runtime-wakeup-listen")

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def wake_local(self) -> None:
        for waiter in tuple(self._waiters):
            waiter.set()

    async def notify(self) -> None:
        """发布一条轻量提示；发布失败只降级为本地/PG 兜底，不抛回写入路径。"""
        self.wake_local()
        if self._client is None:
            return
        try:
            await self._client.publish(self._channel, "1")
        except (RedisError, RedisClusterException, OSError) as exc:
            self.degraded = True
            logger.warning(
                "runtime_wakeup_publish_failed", extra={"error_type": type(exc).__name__}
            )

    def notify_from_commit(self) -> None:
        """事务提交后的同步入口：立即唤醒本进程等待者，并合并一次跨进程发布。"""
        self.wake_local()
        if self._client is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._publish_task is None or self._publish_task.done():
            self._publish_task = loop.create_task(
                self._publish_remote(), name="runtime-wakeup-publish"
            )

    async def _publish_remote(self) -> None:
        if self._client is None:
            return
        try:
            await self._client.publish(self._channel, "1")
        except (RedisError, RedisClusterException, OSError) as exc:
            self.degraded = True
            logger.warning(
                "runtime_wakeup_publish_failed", extra={"error_type": type(exc).__name__}
            )

    async def _listen(self) -> None:
        assert self._client is not None
        while True:
            try:
                async with self._client.pubsub() as pubsub:
                    await pubsub.subscribe(self._channel)
                    async for message in pubsub.listen():
                        if message.get("type") == "message":
                            self.wake_local()
            except asyncio.CancelledError:
                raise
            except (RedisError, RedisClusterException, OSError) as exc:
                self.degraded = True
                logger.warning(
                    "runtime_wakeup_listen_failed",
                    extra={"error_type": type(exc).__name__},
                )
            await asyncio.sleep(LISTEN_RETRY_SEC)

    async def wait(self, timeout: float) -> None:
        """等待提示或超时；多个泵各自持独立 waiter，广播不互相吞掉唤醒。"""
        waiter = asyncio.Event()
        self._waiters.add(waiter)
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(waiter.wait(), timeout)
        finally:
            self._waiters.discard(waiter)

    async def aclose(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listener
            self._listener = None
        if self._publish_task is not None:
            self._publish_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._publish_task
            self._publish_task = None
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(RedisError, RedisClusterException, OSError):
                await client.aclose()


async def create_runtime_wakeup_hint(
    redis_url: str | None,
    *,
    mode: str = "standalone",
    seeds: Sequence[str] | None = None,
) -> RuntimeWakeupHint:
    if not redis_url:
        return RuntimeWakeupHint()
    client = cast(
        _RedisClientLike,
        create_pubsub_client_sync(
            redis_url, mode=mode, seeds=seeds, decode_responses=True
        ),
    )
    try:
        await client.ping()
    except (RedisError, RedisClusterException, OSError) as exc:
        logger.warning(
            "runtime_wakeup_redis_unavailable", extra={"error_type": type(exc).__name__}
        )
        with contextlib.suppress(RedisError, RedisClusterException, OSError):
            await client.aclose()
        return RuntimeWakeupHint()
    return RuntimeWakeupHint(client)


_WAKEUP_KEY = "runtime_wakeup_registered"
_RUNTIME_WAKEUP: RuntimeWakeupHint | None = None


def configure_runtime_wakeup(hint: RuntimeWakeupHint | None) -> None:
    """装配根注册进程级 hint；测试可传入自建实例或 None 清理。"""
    global _RUNTIME_WAKEUP
    _RUNTIME_WAKEUP = hint


def runtime_wakeup_hint() -> RuntimeWakeupHint | None:
    return _RUNTIME_WAKEUP


def notify_runtime_wakeup_local() -> None:
    if _RUNTIME_WAKEUP is not None:
        _RUNTIME_WAKEUP.wake_local()


def arm_runtime_wakeup_on_commit(session: AsyncSession) -> None:
    """在会话首次提交成功后唤醒 runtime 工作泵（幂等：每个 Session 只挂一次）。"""
    if _RUNTIME_WAKEUP is None:
        return
    sync: Session = session.sync_session
    if sync.info.get(_WAKEUP_KEY):
        return
    sync.info[_WAKEUP_KEY] = True

    def _on_commit(_session: Session) -> None:
        hub = _RUNTIME_WAKEUP
        if hub is not None:
            hub.notify_from_commit()

    event.listen(sync, "after_commit", _on_commit)


__all__ = [
    "RUNTIME_WAKEUP_CHANNEL",
    "RuntimeWakeupHint",
    "arm_runtime_wakeup_on_commit",
    "configure_runtime_wakeup",
    "create_runtime_wakeup_hint",
    "notify_runtime_wakeup_local",
    "runtime_wakeup_hint",
]
