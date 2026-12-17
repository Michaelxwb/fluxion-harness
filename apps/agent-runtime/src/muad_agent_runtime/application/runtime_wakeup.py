"""Runtime 进程级轻量 wake hint：按封闭 topic 定向本地 event + Redis Pub/Sub。

只在业务 durable 写入所属的外层事务成功提交后发布对应 topic；提示不含业务事实、
不持久化，订阅失败或丢失由各泵有界慢轮询兜底。不建持久 token 队列/通用 WakeupBus。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from muad_common.redis_client import create_pubsub_client_sync
from muad_logging import get_logger
from redis.exceptions import RedisClusterException, RedisError
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from ..metrics import WakeupTopic, record_wakeup_hint

logger = get_logger(__name__)

RUNTIME_WAKEUP_CHANNEL = "muad:runtime:wakeup"
LISTEN_RETRY_SEC = 5.0
WAKEUP_TOPICS: frozenset[str] = frozenset(
    {"continuation", "late_results", "control", "delivery", "memory"}
)


def _require_topic(topic: str) -> str:
    if topic not in WAKEUP_TOPICS:
        raise ValueError(f"unknown runtime wake topic: {topic!r}")
    return topic


def _require_topics(topics: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_require_topic(topic) for topic in topics))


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
    """按 topic 的本地广播 + 可选 Redis Pub/Sub；`wait` 超时即有界慢兜底节拍。"""

    def __init__(
        self,
        client: _RedisClientLike | None = None,
        *,
        channel: str = RUNTIME_WAKEUP_CHANNEL,
    ) -> None:
        self._client = client
        self._channel = channel
        self._waiters: dict[str, set[asyncio.Event]] = {
            topic: set() for topic in WAKEUP_TOPICS
        }
        self._pending_topics: set[str] = set()
        self._listener: asyncio.Task[None] | None = None
        self._publish_task: asyncio.Task[None] | None = None
        self.degraded = False
        if client is not None:
            self._listener = asyncio.create_task(self._listen(), name="runtime-wakeup-listen")

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def wake_local(self, topic: str) -> None:
        for waiter in tuple(self._waiters[_require_topic(topic)]):
            waiter.set()

    async def notify(self, topic: str) -> None:
        """显式发布单个 topic 提示；发布失败只降级为本地/PG 兜底。"""
        self._require_topics((topic,))
        record_wakeup_hint(cast(WakeupTopic, topic), "notify")
        self.wake_local(topic)
        if self._client is None:
            return
        try:
            await self._client.publish(self._channel, json.dumps([topic]))
        except (RedisError, RedisClusterException, OSError) as exc:
            self.degraded = True
            logger.warning(
                "runtime_wakeup_publish_failed", extra={"error_type": type(exc).__name__}
            )

    def notify_from_commit(self, topics: Iterable[str]) -> None:
        """事务最外层提交后的同步入口：本地按 topic 唤醒并合并一次跨进程发布。"""
        validated = self._require_topics(topics)
        if not validated:
            return
        for topic in validated:
            record_wakeup_hint(cast(WakeupTopic, topic), "notify")
            self.wake_local(topic)
        if self._client is None:
            return
        self._pending_topics.update(validated)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._publish_task is None or self._publish_task.done():
            self._publish_task = loop.create_task(
                self._publish_remote(), name="runtime-wakeup-publish"
            )

    @staticmethod
    def _require_topics(topics: Iterable[str]) -> tuple[str, ...]:
        values = tuple(dict.fromkeys(_require_topic(topic) for topic in topics))
        return values

    async def _publish_remote(self) -> None:
        if self._client is None:
            return
        while self._pending_topics:
            topics = sorted(self._pending_topics)
            self._pending_topics.clear()
            try:
                await self._client.publish(self._channel, json.dumps(topics))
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
                        if message.get("type") != "message":
                            continue
                        topics = self._decode_topics(message.get("data"))
                        for topic in topics:
                            record_wakeup_hint(cast(WakeupTopic, topic), "remote")
                            self.wake_local(topic)
            except asyncio.CancelledError:
                raise
            except (RedisError, RedisClusterException, OSError) as exc:
                self.degraded = True
                logger.warning(
                    "runtime_wakeup_listen_failed",
                    extra={"error_type": type(exc).__name__},
                )
            await asyncio.sleep(LISTEN_RETRY_SEC)

    @staticmethod
    def _decode_topics(raw: object) -> tuple[str, ...]:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        if not isinstance(raw, str):
            return ()
        try:
            decoded = json.loads(raw)
        except ValueError:
            return ()
        if not isinstance(decoded, list) or not all(isinstance(item, str) for item in decoded):
            return ()
        result = []
        for item in decoded:
            if item in WAKEUP_TOPICS and item not in result:
                result.append(item)
        return tuple(result)

    async def wait(self, timeout: float, *, topic: str) -> None:
        """等待指定 topic 提示或超时；每个泵只在自己的 topic waiter 上等待。"""
        waiter = asyncio.Event()
        waiters = self._waiters[_require_topic(topic)]
        waiters.add(waiter)
        try:
            try:
                await asyncio.wait_for(waiter.wait(), timeout)
            except TimeoutError:
                record_wakeup_hint(cast(WakeupTopic, topic), "timeout")
            else:
                record_wakeup_hint(cast(WakeupTopic, topic), "woken")
        finally:
            waiters.discard(waiter)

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


_WAKEUP_STATE_KEY = "runtime_wakeup_commit_state"
_RUNTIME_WAKEUP: RuntimeWakeupHint | None = None


@dataclass(slots=True)
class _PendingCommit:
    topics: dict[SessionTransaction, set[str]] = field(default_factory=dict)
    callbacks: dict[SessionTransaction, dict[str, Callable[[], None]]] = field(
        default_factory=dict
    )
    committed: set[SessionTransaction] = field(default_factory=set)

    def did_commit(self, session: Session) -> None:
        transaction = session.get_nested_transaction() or session.get_transaction()
        if transaction is not None:
            self.committed.add(transaction)

    def ended(self, session: Session, transaction: SessionTransaction) -> None:
        topics = self.topics.pop(transaction, set())
        callbacks = self.callbacks.pop(transaction, {})
        committed = transaction in self.committed
        self.committed.discard(transaction)
        if not committed:
            return
        if transaction.parent is not None:
            if topics:
                self.topics.setdefault(transaction.parent, set()).update(topics)
            if callbacks:
                self.callbacks.setdefault(transaction.parent, {}).update(callbacks)
            return
        for callback in callbacks.values():
            try:
                callback()
            except Exception as exc:  # noqa: BLE001 - hint failure must not fail commit
                logger.warning(
                    "runtime_wakeup_commit_callback_failed",
                    extra={"error_type": type(exc).__name__},
                )
        hub = _RUNTIME_WAKEUP
        if hub is not None and topics:
            hub.notify_from_commit(topics)


def _current_transaction(session: AsyncSession) -> SessionTransaction:
    sync = session.sync_session
    transaction = sync.get_nested_transaction() or sync.get_transaction()
    if transaction is None:
        raise RuntimeError("runtime wake hint requires a caller-owned transaction")
    return transaction


def _commit_state(sync: Session) -> _PendingCommit:
    state = sync.info.get(_WAKEUP_STATE_KEY)
    if not isinstance(state, _PendingCommit):
        state = _PendingCommit()
        sync.info[_WAKEUP_STATE_KEY] = state
        event.listen(sync, "after_commit", state.did_commit)
        event.listen(sync, "after_transaction_end", state.ended)
    return state


def configure_runtime_wakeup(hint: RuntimeWakeupHint | None) -> None:
    """装配根注册进程级 hint；测试可传入自建实例或 None 清理。"""
    global _RUNTIME_WAKEUP
    _RUNTIME_WAKEUP = hint


def runtime_wakeup_hint() -> RuntimeWakeupHint | None:
    return _RUNTIME_WAKEUP


def notify_runtime_wakeup_local(topic: str) -> None:
    if _RUNTIME_WAKEUP is not None:
        _RUNTIME_WAKEUP.wake_local(topic)


def arm_runtime_wakeup_on_commit(session: AsyncSession, *topics: str) -> None:
    """在会话最外层事务成功提交后发布指定 topic（嵌套 SAVEPOINT 不提前发布）。"""
    values = _require_topics(topics)
    if not values:
        raise ValueError("at least one runtime wake topic is required")
    sync = session.sync_session
    transaction = _current_transaction(session)
    state = _commit_state(sync)
    state.topics.setdefault(transaction, set()).update(values)


def arm_runtime_commit_callback(
    session: AsyncSession, *, key: str, callback: Callable[[], None]
) -> None:
    """最外层事务成功提交后执行本地回调（仅用于进程内 wake hub 等提示）。"""
    if not key:
        raise ValueError("callback key required")
    sync = session.sync_session
    transaction = _current_transaction(session)
    state = _commit_state(sync)
    state.callbacks.setdefault(transaction, {})[key] = callback


__all__ = [
    "RUNTIME_WAKEUP_CHANNEL",
    "WAKEUP_TOPICS",
    "RuntimeWakeupHint",
    "arm_runtime_commit_callback",
    "arm_runtime_wakeup_on_commit",
    "configure_runtime_wakeup",
    "create_runtime_wakeup_hint",
    "notify_runtime_wakeup_local",
    "runtime_wakeup_hint",
]
