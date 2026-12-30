from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from enum import StrEnum
from typing import Protocol, cast

from muad_common.redis_client import create_pubsub_client_sync
from muad_contracts import WAKEUP_CHANNEL_TASK
from muad_logging import get_logger
from redis.asyncio import Redis
from redis.exceptions import RedisClusterException, RedisError

from ..metrics import record_outcome

PUBLISH_TIMEOUT_SEC = 0.1
LISTEN_RETRY_SEC = 5.0

logger = get_logger(__name__)


class AsyncRedisLike(Protocol):
    async def publish(self, channel: str, message: str) -> int: ...

    async def ping(self) -> bool: ...

    async def aclose(self) -> None: ...


class Wakeup(StrEnum):
    SUBMITTED = "1"
    SCHEDULE = "schedule"
    CLAIM = "claim"


class WakeupNotifier(Protocol):
    async def notify(self, purpose: Wakeup = Wakeup.SUBMITTED) -> None: ...

    async def aclose(self) -> None: ...


class NullWakeupNotifier:
    """未配置 Redis 时的空实现：任务仍由 PG 扫描推进。"""

    async def notify(self, purpose: Wakeup = Wakeup.SUBMITTED) -> None:
        return None

    async def aclose(self) -> None:
        return None


class RedisWakeupNotifier:
    def __init__(self, client: AsyncRedisLike) -> None:
        self._client = client

    async def notify(self, purpose: Wakeup = Wakeup.SUBMITTED) -> None:
        await self._client.publish(WAKEUP_CHANNEL_TASK, purpose.value)

    async def aclose(self) -> None:
        await self._client.aclose()


async def publish_wakeup(notifier: WakeupNotifier | None, purpose: Wakeup) -> None:
    """Only after commit. A failed or stalled hint cannot fail the caller's durable action."""
    if notifier is None:
        return
    try:
        async with asyncio.timeout(PUBLISH_TIMEOUT_SEC):
            await notifier.notify(purpose)
    except Exception as exc:
        logger.warning(
            "task_wakeup_hint_failed", extra={"purpose": purpose, "error_type": type(exc).__name__}
        )
        record_outcome("task_hint_degraded_total", "TASK_WAKEUP_HINT_FAILED")


def _build_client(
    redis_url: str, *, mode: str = "standalone", seeds: list[str] | None = None
) -> AsyncRedisLike:
    return cast(
        AsyncRedisLike,
        create_pubsub_client_sync(redis_url, mode=mode, seeds=seeds, decode_responses=True),
    )


async def create_wakeup_notifier(
    redis_url: str | None,
    *,
    mode: str = "standalone",
    seeds: list[str] | None = None,
    client_factory: Callable[[str], AsyncRedisLike] | None = None,
) -> WakeupNotifier:
    if not redis_url:
        return NullWakeupNotifier()
    factory = client_factory or (lambda url: _build_client(url, mode=mode, seeds=seeds))
    client = factory(redis_url)
    try:
        await client.ping()
    except (RedisError, RedisClusterException):
        logger.warning("task_wakeup_redis_unavailable")
        record_outcome("task_hint_degraded_total", "TASK_WAKEUP_REDIS_UNAVAILABLE")
        await client.aclose()
        return NullWakeupNotifier()
    return RedisWakeupNotifier(client)


class WakeupListener(Protocol):
    def arm(self, purpose: Wakeup) -> asyncio.Event: ...

    async def wait(self, timeout: float, signal: asyncio.Event | None = None) -> None:
        signal = signal or self.arm(Wakeup.SUBMITTED)
        if timeout > 0:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(timeout):
                    await signal.wait()

    async def aclose(self) -> None: ...


class NullWakeupListener(WakeupListener):
    def arm(self, purpose: Wakeup) -> asyncio.Event:
        return asyncio.Event()

    async def aclose(self) -> None:
        return None


class RedisWakeupListener(WakeupListener):
    """Each purpose shares a signal until the next hint. Arm before reading PG."""

    def __init__(self, client: Redis) -> None:
        self._client = client
        self._signals: dict[Wakeup, asyncio.Event] = {}
        self._task: asyncio.Task[None] | None = None

    def arm(self, purpose: Wakeup) -> asyncio.Event:
        if purpose not in self._signals:
            self._signals[purpose] = asyncio.Event()
        return self._signals[purpose]

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._listen())

    async def _listen(self) -> None:
        while True:
            try:
                async with self._client.pubsub() as pubsub:
                    await pubsub.subscribe(WAKEUP_CHANNEL_TASK)
                    async for message in pubsub.listen():
                        if message.get("type") == "message":
                            try:
                                self.notify(Wakeup(message.get("data")))
                            except ValueError:
                                logger.warning("task_wakeup_unknown_purpose")
            except (RedisError, RedisClusterException):
                logger.warning("task_wakeup_listen_failed")
            await asyncio.sleep(LISTEN_RETRY_SEC)

    def notify(self, purpose: Wakeup = Wakeup.SUBMITTED) -> None:
        if signal := self._signals.pop(purpose, None):
            signal.set()
        if purpose is Wakeup.SUBMITTED:
            self.notify(Wakeup.CLAIM)

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self._client.aclose()


async def create_wakeup_listener(
    redis_url: str | None,
    *,
    mode: str = "standalone",
    seeds: list[str] | None = None,
) -> WakeupListener:
    if not redis_url:
        return NullWakeupListener()
    client = create_pubsub_client_sync(
        redis_url, mode=mode, seeds=seeds, decode_responses=True
    )
    try:
        await client.ping()
    except (RedisError, RedisClusterException):
        logger.warning("task_wakeup_redis_unavailable")
        record_outcome("task_hint_degraded_total", "TASK_WAKEUP_REDIS_UNAVAILABLE")
        await client.aclose()
        return NullWakeupListener()
    listener = RedisWakeupListener(client)
    listener.start()
    return listener
