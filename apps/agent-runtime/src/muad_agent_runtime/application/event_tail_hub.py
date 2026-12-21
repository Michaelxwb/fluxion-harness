"""共享事件追尾、提交后唤醒与有界补查（ADR-02；design §3.2 / §3.6；TASK-060）。

设计要点（每条都有对应验收断言）：

- **同会话共享上游追尾**：同进程内同一 `(tenant, conversation)` 的多个订阅者共享同一轮上游
  读取（水位 + 分页），观察者数量不线性放大查询（ADR-02「减少随观察者数量线性重复的查询」）；
  订阅者各自持有游标，从共享窗口按 `seq > 游标` 取行。
- **注册唤醒→读水位→按页追到水位→等待或批量补查**（design §3.2）：订阅者**先注册唤醒再读
  水位**，提交后的唤醒不会掉进"读取之后、等待之前"的缝隙；进程级补查任务每
  `run_event_fallback_poll_sec` 用**一条批量水位查询**覆盖全部活跃会话，唤醒丢失只退化为
  低频补查，不丢事件，也不随会话数线性增加查询。
- **提交后唤醒**：写入方在**事务提交之后**调用 `publish`（轻量提示，不携带事实）；Redis
  Pub/Sub 只作跨进程通知，连不上即降级为 PG 补查（`degraded` 可见，绝不抛回写入路径）。
- **补查**：断线重连按水位补拉缺失区间；共享窗口淘汰（慢消费者）后按持久水位分页重建，
  每次重建计数可见（`lagged_rebuilds`）。
- **退出事务才 yield**：所有行在读取会话内物化为 `CanonicalEventView`，会话关闭后才交给
  订阅者（慢 SSE 不占数据库连接；design §3.6）。
- **去重与合法跳号**：`seq <= 游标` 一律不再产出（重复 seq 不重复投递）；内部事件被过滤造成
  的 canonical 跳号是合法事实，不判丢包、不触发补拉循环。
- **水位与游标分型**：`watermark` 是真实持久水位（会话行 `last_seq` 与已持久行的最大 seq
  取大者）；`checkpoint` 只回真实水位，**不另分配 canonical seq**；`check_cursor` 对超前游标
  （`CURSOR_AHEAD`）与已过期游标（`CURSOR_EXPIRED`，最早可用行已被保留策略淘汰）分别显式失败。
- **心跳不推进业务游标**：本模块不产出心跳帧（由 HTTP 层产出）；等待轮次不移动游标，
  游标只在真正产出已提交行时前进。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol, cast

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common.db_counters import db_stage_scope
from muad_common.redis_client import create_pubsub_client_sync
from muad_logging import get_logger
from redis.exceptions import RedisClusterException, RedisError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..infrastructure.models.runtime import CanonicalEvent, Conversation, RunRecord
from ..metrics import (
    EVENT_STREAM_HINT_METRIC,
    record_outcome,
    record_tail_outcome,
)

logger = get_logger(__name__)

#: 跨进程轻量唤醒通道（Redis Pub/Sub 只通知，不承载事实；见 ADR-02）。
WAKEUP_CHANNEL = "muad:runtime:events"
#: 单轮上游读取的页大小：水位内分页追平，不一次读全量（有界内存）。
PAGE_ROWS = 200
#: 共享窗口行数上限：超出即从窗口前部淘汰，落后订阅者按持久水位补查重建。
WINDOW_ROWS = 512
#: hint 不可达/断开后的重连退避；期间只按 PG 补查（降级可见）。
HINT_RETRY_SEC = 30.0


class HintUnavailable(RuntimeError):
    """唤醒提示不可用（Redis 连不上/未就绪）：只影响唤醒时延，不影响事实。"""


class WakeupHint(Protocol):
    """提交后唤醒的跨进程提示端口：只通知，不携带事实，失败即降级为 PG 补查。"""

    enabled: bool
    degraded: bool

    async def publish(self, payload: str) -> None: ...

    def listen(self) -> AsyncIterator[str]: ...

    async def aclose(self) -> None: ...


class NullWakeupHint:
    """无 Redis 装配：只在本进程内唤醒，跨进程靠 PG 有界补查（不伪装成已送达）。"""

    enabled = False
    degraded = False

    async def publish(self, payload: str) -> None:
        return None

    async def listen(self) -> AsyncIterator[str]:
        return
        yield  # pragma: no cover —— 空异步生成器（协议形状）

    async def aclose(self) -> None:
        return None


class RedisHintClient(Protocol):
    async def ping(self) -> bool: ...

    async def publish(self, channel: str, message: str) -> int: ...

    def pubsub(self) -> RedisHintPubSub: ...

    async def aclose(self) -> None: ...


class RedisHintPubSub(Protocol):
    async def subscribe(self, *channels: str) -> Any: ...

    def listen(self) -> AsyncIterator[dict[str, Any]]: ...

    async def aclose(self) -> None: ...


def _build_redis_client(
    redis_url: str,
    max_connections: int,
    *,
    mode: str = "standalone",
    seeds: Sequence[str] | None = None,
) -> RedisHintClient:
    return cast(
        RedisHintClient,
        create_pubsub_client_sync(
            redis_url,
            mode=mode,
            seeds=seeds,
            decode_responses=True,
            max_connections=max_connections,
        ),
    )


class RedisWakeupHint:
    """真实 Redis Pub/Sub 提示：连不上/断开即显式降级（`degraded`），退避后重试。"""

    def __init__(
        self,
        redis_url: str,
        *,
        max_connections: int = 50,
        mode: str = "standalone",
        seeds: Sequence[str] | None = None,
        client_factory: Callable[[str, int], RedisHintClient] | None = None,
    ) -> None:
        self.enabled = True
        self.degraded = False
        self._redis_url = redis_url
        self._max_connections = max_connections
        self._client_factory = client_factory or (
            lambda url, connections: _build_redis_client(
                url, connections, mode=mode, seeds=seeds
            )
        )
        self._client: RedisHintClient | None = None
        self._retry_at = 0.0

    async def _connected(self) -> RedisHintClient | None:
        if self._client is not None:
            return self._client
        now = time.monotonic()
        if self.degraded and now < self._retry_at:
            return None
        client = self._client_factory(self._redis_url, self._max_connections)
        was_degraded = self.degraded
        try:
            await client.ping()
        except (RedisError, RedisClusterException):
            self.degraded = True
            record_outcome(EVENT_STREAM_HINT_METRIC, "degraded")
            self._retry_at = now + HINT_RETRY_SEC
            logger.warning("event_tail_hint_unavailable", extra={"retry_in_sec": HINT_RETRY_SEC})
            with suppress(Exception):
                await client.aclose()
            return None
        self.degraded = False
        self._client = client
        if was_degraded:
            # 降级恢复必须可见：Redis 只影响唤醒时延，恢复后不该继续背着"降级中"。
            record_outcome(EVENT_STREAM_HINT_METRIC, "ok")
        return client

    async def publish(self, payload: str) -> None:
        client = await self._connected()
        if client is None:
            raise HintUnavailable("wakeup hint unavailable")
        try:
            await client.publish(WAKEUP_CHANNEL, payload)
        except RedisError as exc:
            self._mark_degraded("event_tail_hint_publish_failed")
            raise HintUnavailable("wakeup hint publish failed") from exc

    async def listen(self) -> AsyncIterator[str]:
        client = await self._connected()
        if client is None:
            raise HintUnavailable("wakeup hint unavailable")
        pubsub = client.pubsub()
        try:
            await pubsub.subscribe(WAKEUP_CHANNEL)
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                data = message.get("data")
                if isinstance(data, str):
                    yield data
        except RedisError as exc:
            self._mark_degraded("event_tail_hint_listen_failed")
            raise HintUnavailable("wakeup hint listen failed") from exc
        finally:
            with suppress(Exception):
                await pubsub.aclose()

    def _mark_degraded(self, event: str) -> None:
        self.degraded = True
        record_outcome(EVENT_STREAM_HINT_METRIC, "degraded")
        self._retry_at = time.monotonic() + HINT_RETRY_SEC
        logger.warning(event, extra={"retry_in_sec": HINT_RETRY_SEC})
        client, self._client = self._client, None
        if client is not None:
            asyncio.get_running_loop().create_task(_close_quietly(client))

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await _close_quietly(client)


async def _close_quietly(client: RedisHintClient) -> None:
    with suppress(Exception):
        await client.aclose()


def _cluster_seeds(raw: str | None) -> list[str]:
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


def build_wakeup_hint(
    redis_url: str | None,
    *,
    max_connections: int = 50,
    mode: str = "standalone",
    seeds: Sequence[str] | None = None,
) -> WakeupHint:
    """装配根注入：无 `REDIS_URL` 即进程内唤醒（跨进程只靠 PG 有界补查）。"""
    if not redis_url:
        return NullWakeupHint()
    return RedisWakeupHint(
        redis_url, max_connections=max_connections, mode=mode, seeds=seeds
    )


@dataclass(frozen=True, slots=True)
class CanonicalEventView:
    """已提交 canonical 行的事实形状；满足 `public_events.CanonicalRow` 投影协议。"""

    id: uuid.UUID
    tenant_id: str
    conversation_id: uuid.UUID
    run_id: uuid.UUID | None
    seq: int
    event_type: str
    stream_type: str | None
    payload_json: dict[str, Any]
    artifact_id: uuid.UUID | None
    create_time: datetime


def event_view(row: CanonicalEvent) -> CanonicalEventView:
    return CanonicalEventView(
        id=row.id,
        tenant_id=row.tenant_id,
        conversation_id=row.conversation_id,
        run_id=row.run_id,
        seq=int(row.seq),
        event_type=row.event_type,
        stream_type=row.stream_type,
        payload_json=dict(row.payload_json or {}),
        artifact_id=row.artifact_id,
        create_time=row.create_time,
    )


@dataclass(frozen=True, slots=True)
class TailBatch:
    """一轮追尾产出：已提交行 + 本轮真实持久水位 + 是否追平（追平时水位可作安全 checkpoint）。"""

    rows: tuple[CanonicalEventView, ...]
    through_seq: int
    caught_up: bool
    lagged: bool = False


@dataclass(slots=True)
class TailHubStats:
    """可观测结果（进程内快照）：共享读取、唤醒、补查与降级都留痕，不静默。"""

    upstream_rounds: int = 0
    pages_read: int = 0
    wakeups: int = 0
    #: 进程级批量补查的**轮次**（不是每会话次数；一次查询覆盖当前全部活跃会话）。
    fallback_polls: int = 0
    lagged_rebuilds: int = 0
    hint_failures: int = 0
    cursor_ahead: int = 0
    cursor_expired: int = 0
    active_channels: int = 0
    #: 进程级批量 Run 终态查询次数（覆盖当前全部受观察活跃 Run，不随订阅者数增长）。
    run_state_queries: int = 0
    hint_degraded: bool = False


@dataclass(slots=True)
class _Subscriber:
    cursor: int
    waiter: asyncio.Event
    run_id: uuid.UUID | None = None


@dataclass(slots=True)
class _Channel:
    """一个会话的共享追尾状态：共享窗口 + 上游读位 + 订阅者集合。"""

    tenant_id: str
    conversation_id: uuid.UUID
    rows: deque[CanonicalEventView] = field(default_factory=deque)
    floor_seq: int = 0
    read_seq: int = 0
    through_seq: int = 0
    idle: bool = True
    subscribers: list[_Subscriber] = field(default_factory=list)
    inflight: asyncio.Task[None] | None = None


MISSING_RUN_STATUS = "MISSING_RUN_STATUS"


def _default_session_factory() -> async_sessionmaker[AsyncSession]:
    """进程内真实会话工厂（延迟导入：测试与重装配会重建 engine 缓存）。"""
    from ..infrastructure.db import get_session_factory

    return get_session_factory()


def _consume_task_exception(task: asyncio.Task[None]) -> None:
    """共享读取任务的异常由 await 方负责上抛；无等待者时在此取回，不留未处理告警。"""
    if not task.cancelled():
        task.exception()


def _hint_payload(
    tenant_id: str, conversation_id: uuid.UUID, *, state_change: bool
) -> str:
    return f"{tenant_id}|{conversation_id}|{'1' if state_change else '0'}"


def _parse_hint(payload: str) -> tuple[str, uuid.UUID, bool] | None:
    """解析提示；缺失状态标记的旧发布方按“状态变化”处理（宁可多唤醒，不丢终态）。"""
    tenant_id, _, rest = payload.partition("|")
    if not tenant_id or not rest:
        return None
    raw, _, flag = rest.rpartition("|")
    if not raw:
        raw, flag = rest, ""
    try:
        conversation_id = uuid.UUID(raw)
    except ValueError:
        return None
    return tenant_id, conversation_id, flag != "0"


def _tail_queries(
    page_size: int,
) -> tuple[
    sa.Select[tuple[int]],
    sa.Select[tuple[CanonicalEvent]],
    sa.Select[tuple[int, CanonicalEvent]],
]:
    tenant = sa.bindparam("tenant_id", type_=sa.String())
    conversation = sa.bindparam("conversation_id", type_=sa.Uuid())
    events = sa.select(CanonicalEvent).where(
        CanonicalEvent.tenant_id == tenant,
        CanonicalEvent.conversation_id == conversation,
        CanonicalEvent.is_deleted.is_(False),
    )
    # 持久行可能由其他写入方直接追加，水位同时考虑会话计数器和实际事件。
    persisted_seq = events.with_only_columns(sa.func.max(CanonicalEvent.seq)).scalar_subquery()
    watermark = sa.select(
        sa.func.greatest(
            Conversation.last_seq, sa.func.coalesce(persisted_seq, 0), type_=sa.BigInteger()
        ).label("through_seq")
    ).where(
        Conversation.tenant_id == tenant,
        Conversation.id == conversation,
        Conversation.is_deleted.is_(False),
    )
    page = (
        events.where(CanonicalEvent.seq > sa.bindparam("after_seq", type_=sa.BigInteger()))
        .order_by(CanonicalEvent.seq)
        .limit(page_size)
    )
    watermark_row = watermark.subquery("watermark")
    event_page = page.subquery("event_page")
    event_row = sa.orm.aliased(CanonicalEvent, event_page)
    page_with_watermark = (
        sa.select(watermark_row.c.through_seq, event_row)
        .select_from(watermark_row)
        .outerjoin(event_page, sa.true())
        .order_by(event_row.seq)
    )
    return watermark, page, page_with_watermark


@dataclass(eq=False)
class ChangeWaiter:
    """受理边界的一次性等待者：先登记再读状态，读与等待之间到的提示不会丢。"""

    _event: asyncio.Event = field(default_factory=asyncio.Event)

    def wake(self) -> None:
        self._event.set()

    def reset(self) -> None:
        self._event.clear()

    async def wait(self, timeout_sec: float) -> bool:
        if self._event.is_set():
            return True
        try:
            await asyncio.wait_for(self._event.wait(), timeout=max(0.0, timeout_sec))
            return True
        except TimeoutError:
            return False


class EventTailHub:
    """进程内共享追尾协调器：按会话共享上游读取，提交后唤醒，超时按 PG 有界补查。"""

    def __init__(
        self,
        *,
        session_factory: Callable[[], async_sessionmaker[AsyncSession]] | None = None,
        fallback_poll_sec: float = 5.0,
        page_size: int = PAGE_ROWS,
        window_rows: int = WINDOW_ROWS,
        hint: WakeupHint | None = None,
    ) -> None:
        if fallback_poll_sec <= 0:
            raise ValueError("fallback poll interval must be positive")
        if page_size < 1 or window_rows < page_size:
            raise ValueError("shared window must hold at least one page")
        self._session_factory = session_factory or _default_session_factory
        self._fallback_poll_sec = fallback_poll_sec
        self._watermark_query, self._page_query, self._page_with_watermark_query = _tail_queries(page_size)
        self._window_rows = window_rows
        self._hint: WakeupHint = hint or NullWakeupHint()
        self._channels: dict[tuple[str, uuid.UUID], _Channel] = {}
        #: 一次性状态等待者（受理边界等终态）：只等状态变化提示，不建立 SSE 订阅。
        self._waiters: dict[tuple[str, uuid.UUID], set[ChangeWaiter]] = {}
        self._stats = TailHubStats()
        self._listener: asyncio.Task[None] | None = None
        #: 进程级补查调度：一次批量水位查询覆盖所有活跃会话，避免每流一个超时查询。
        self._scheduler: asyncio.Task[None] | None = None
        #: 受观察 Run 的终态批量缓存：`(tenant_id, run_id) -> status | MISSING`。
        self._run_states: dict[tuple[str, uuid.UUID], str] = {}
        #: 每个受观察 Run 的订阅引用数：订阅关闭 O(1) 回收，不扫描全部订阅者。
        self._run_watch_counts: dict[tuple[str, uuid.UUID], int] = {}
        self._run_state_lock = asyncio.Lock()
        self._watch_revision = 0
        self._last_refresh_revision = -1

    def bind_session_factory(
        self, session_factory: Callable[[], async_sessionmaker[AsyncSession]]
    ) -> None:
        """装配根注入：绑定本进程的真实会话工厂（测试与重装配可再次绑定）。"""
        self._session_factory = session_factory

    # ---------------------------------------------------------------- 提交后唤醒

    async def publish(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        state_change: bool = False,
    ) -> None:
        """提交后唤醒（调用点必须在事务提交之后）：先本地唤醒，再尽力发跨进程提示。

        `state_change` 只唤醒受理边界的状态等待者；普通流事件只唤醒 SSE 订阅者，
        避免逐条增量都把准入复核放大成一次 Run 状态查询。

        提示是可选加速：失败只计数并降级为 PG 有界补查（`hint_failures`/`hint_degraded`），
        绝不把失败抛回写入路径，也不改写任何事实。
        """
        channel = self._channels.get((tenant_id, conversation_id))
        if channel is not None:
            self._wake(channel)
        if state_change:
            self._wake_waiters((tenant_id, conversation_id))
        if not self._hint.enabled:
            return
        try:
            await self._hint.publish(
                _hint_payload(
                    tenant_id, conversation_id, state_change=state_change
                )
            )
        except Exception:  # noqa: BLE001 —— hint 只影响唤醒时延，不影响事实与结果
            self._stats.hint_failures += 1
            record_tail_outcome("hint_failure")
            logger.warning(
                "event_tail_hint_publish_failed", extra={"conversation_id": str(conversation_id)}
            )

    def _wake(self, channel: _Channel) -> None:
        self._stats.wakeups += 1
        record_tail_outcome("wakeup")
        for subscriber in channel.subscribers:
            subscriber.waiter.set()

    def _wake_waiters(self, key: tuple[str, uuid.UUID]) -> None:
        for waiter in self._waiters.get(key, ()):
            waiter.wake()

    @asynccontextmanager
    async def change_waiter(
        self, *, tenant_id: str, conversation_id: uuid.UUID
    ) -> AsyncIterator[ChangeWaiter]:
        """登记状态等待者；调用方在登记**之后**才读状态，再等这个 waiter。"""
        self._ensure_listener()
        key = (tenant_id, conversation_id)
        waiter = ChangeWaiter()
        self._waiters.setdefault(key, set()).add(waiter)
        try:
            yield waiter
        finally:
            waiters = self._waiters.get(key)
            if waiters is not None:
                waiters.discard(waiter)
                if not waiters:
                    self._waiters.pop(key, None)

    # ------------------------------------------------------------------- 追尾

    async def tail(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        after_seq: int = 0,
        run_id: uuid.UUID | None = None,
    ) -> AsyncIterator[TailBatch]:
        """共享追尾一个会话的 canonical 流；退出读取事务后才向调用方 yield。

        传入 `run_id` 时把该 Run 纳入进程级批量终态观察（共享一次批量查询，空闲轮不再
        每订阅者各查 RunRecord）。
        """
        channel = self._channel(tenant_id, conversation_id)
        subscriber = _Subscriber(
            cursor=max(0, after_seq), waiter=asyncio.Event(), run_id=run_id
        )
        channel.subscribers.append(subscriber)
        if run_id is not None:
            key = (tenant_id, run_id)
            previous = self._run_watch_counts.get(key, 0)
            self._run_watch_counts[key] = previous + 1
            if previous == 0:
                self._watch_revision += 1
        self._ensure_listener()
        self._ensure_scheduler()
        try:
            async for batch in self._follow(channel, subscriber):
                yield batch
        finally:
            channel.subscribers.remove(subscriber)
            if not channel.subscribers:
                self._channels.pop((tenant_id, conversation_id), None)
            self._release_run_watch(tenant_id, subscriber.run_id)

    async def _follow(self, channel: _Channel, subscriber: _Subscriber) -> AsyncIterator[TailBatch]:
        """注册唤醒 → 读水位 → 按页追到水位 → 等待（补查由进程级批量任务负责）。

        等待超时只产出一个**空 caught_up 批**给调用方评估终态，不再触发每会话 DB 查询；
        下一次真正的水位变化由 `_poll_channels` 批量发现后 set waiter。
        """
        first_round = True
        skip_read = False
        while True:
            # ① 先注册：读取期间到达的唤醒留在 waiter 上，不会掉进读取/等待之间的缝隙。
            woken = subscriber.waiter.is_set()
            subscriber.waiter.clear()
            if not skip_read or woken:
                await self._shared_read(channel)  # ② 读水位 + 至多一页（同会话共享）
                if first_round:
                    self._assert_cursor_in_range(channel, subscriber.cursor)
                    first_round = False
                skip_read = False
                async for batch in self._drain(channel, subscriber):
                    yield batch
            if channel.read_seq < channel.through_seq or subscriber.cursor < channel.read_seq:
                continue  # 上游还有未读页，或本订阅者还落后于已读入的行：立刻继续追（不等待）
            if not await self._wait(subscriber):
                # 补查节拍到点但没有新水位：给调用方一个空批评估终态，绝不在这里查库。
                yield TailBatch(
                    rows=(),
                    through_seq=channel.through_seq,
                    caught_up=True,
                )
                skip_read = True

    def _assert_cursor_in_range(self, channel: _Channel, cursor: int) -> None:
        if cursor > channel.through_seq:
            self._stats.cursor_ahead += 1
            raise AppError(
                ErrorCode.CURSOR_AHEAD,
                data={"after_seq": cursor, "through_seq": channel.through_seq},
            )

    async def _shared_read(self, channel: _Channel) -> None:
        """同一会话同一轮只做一次上游读取；并发订阅者共享同一次结果（single-flight）。"""
        task = channel.inflight
        if task is None or task.done():
            task = asyncio.create_task(
                cast(Coroutine[Any, Any, None], self._read_round(channel))
            )
            task.add_done_callback(_consume_task_exception)
            channel.inflight = task
        await asyncio.shield(task)

    @db_stage_scope("bg:tail")
    async def _read_round(self, channel: _Channel) -> None:
        """已知水位内读后续页，追平后用同一查询读取水位和新一页。"""
        self._stats.upstream_rounds += 1
        async with self._session_factory()() as session:
            if channel.read_seq >= channel.through_seq:
                through_seq, page = await self._page_with_watermark_in(session, channel)
                channel.through_seq = max(channel.through_seq, through_seq)
            else:
                page = await self._page_in(session, channel, after_seq=channel.read_seq)
            if channel.read_seq < channel.through_seq:
                self._stats.pages_read += 1
        channel.idle = not page
        self._append_window(channel, page)

    def _append_window(self, channel: _Channel, page: list[CanonicalEventView]) -> None:
        channel.rows.extend(page)
        if page:
            channel.read_seq = page[-1].seq
        while len(channel.rows) > self._window_rows:
            channel.floor_seq = channel.rows.popleft().seq

    async def _drain(self, channel: _Channel, subscriber: _Subscriber) -> AsyncIterator[TailBatch]:
        if subscriber.cursor < channel.floor_seq:
            async for batch in self._rebuild(channel, subscriber):
                yield batch
        rows = tuple(row for row in channel.rows if row.seq > subscriber.cursor)
        if rows:
            subscriber.cursor = rows[-1].seq
            yield TailBatch(
                rows=rows,
                through_seq=channel.through_seq,
                caught_up=subscriber.cursor >= channel.through_seq,
            )
            return
        if channel.idle and subscriber.cursor >= channel.through_seq:
            # 追平水位且本轮无新行：交给调用方判定终态/等待（心跳不经过这里，不推进游标）。
            yield TailBatch(rows=(), through_seq=channel.through_seq, caught_up=True)

    async def _rebuild(self, channel: _Channel, subscriber: _Subscriber) -> AsyncIterator[TailBatch]:
        """慢消费者：共享窗口已淘汰其游标之前的行，按持久水位分页补查重建（计数可见）。"""
        self._stats.lagged_rebuilds += 1
        record_tail_outcome("lagged_rebuild")
        logger.warning(
            "event_tail_lagged_rebuild",
            extra={
                "conversation_id": str(channel.conversation_id),
                "cursor": subscriber.cursor,
                "floor_seq": channel.floor_seq,
            },
        )
        target = channel.floor_seq
        while subscriber.cursor < target:
            async with self._session_factory()() as session:
                page = await self._page_in(session, channel, after_seq=subscriber.cursor)
                self._stats.pages_read += 1
            if not page:
                # 缺失区间的行已不在（保留策略淘汰）：游标推进到窗口地板，绝不空转重查。
                subscriber.cursor = target
                return
            subscriber.cursor = page[-1].seq
            yield TailBatch(
                rows=tuple(page),
                through_seq=channel.through_seq,
                caught_up=subscriber.cursor >= channel.through_seq,
                lagged=True,
            )

    async def _wait(self, subscriber: _Subscriber) -> bool:
        """等待唤醒；超时返回 False（补查节拍只产出空批，不查库）。"""
        try:
            await asyncio.wait_for(subscriber.waiter.wait(), timeout=self._fallback_poll_sec)
            return True
        except TimeoutError:
            return False

    def _ensure_scheduler(self) -> None:
        """启动进程级补查任务：没有活跃订阅时自然退出，下一条流再启动。"""
        if self._scheduler is not None and not self._scheduler.done():
            return
        self._scheduler = asyncio.create_task(self._poll_loop())
        self._scheduler.add_done_callback(_consume_task_exception)

    async def _poll_loop(self) -> None:
        """进程级补查：一次批量水位+Run 终态查询覆盖所有活跃会话，逐会话唤醒订阅者。"""
        while any(channel.subscribers for channel in self._channels.values()):
            await asyncio.sleep(self._fallback_poll_sec)
            try:
                await self._poll_channels()
                record_tail_outcome("fallback_poll")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 —— 补查只是恢复路径，失败要可见但不杀订阅者
                self._stats.hint_failures += 1
                record_tail_outcome("fallback_failure")
                logger.warning("event_tail_fallback_poll_failed")

    @db_stage_scope("bg:tail")
    async def _poll_channels(self) -> None:
        """批量补查水位：按租户一次 `IN (...)` 查询，不为每个会话各发一条语句。"""
        channels = [channel for channel in self._channels.values() if channel.subscribers]
        if not channels:
            return
        by_tenant: dict[str, list[_Channel]] = {}
        for channel in channels:
            by_tenant.setdefault(channel.tenant_id, []).append(channel)
        for tenant_id, group in by_tenant.items():
            self._stats.fallback_polls += 1
            by_id = {channel.conversation_id: channel for channel in group}
            async with self._session_factory()() as session:
                rows = (
                    await session.execute(
                        sa.select(Conversation.id, Conversation.last_seq).where(
                            Conversation.tenant_id == tenant_id,
                            Conversation.id.in_(tuple(by_id)),
                            Conversation.is_deleted.is_(False),
                        )
                    )
                ).all()
            for conversation_id, last_seq in rows:
                target = by_id.get(conversation_id)
                if target is None:
                    continue
                if int(last_seq) > target.through_seq:
                    target.through_seq = int(last_seq)
                    self._wake(target)
        await self.refresh_run_states()

    def _release_run_watch(self, tenant_id: str, run_id: uuid.UUID | None) -> None:
        if run_id is None:
            return
        key = (tenant_id, run_id)
        remaining = self._run_watch_counts.get(key, 0) - 1
        if remaining > 0:
            self._run_watch_counts[key] = remaining
            return
        self._run_watch_counts.pop(key, None)
        self._run_states.pop(key, None)
        self._watch_revision += 1

    def _watched_runs(self) -> dict[str, set[uuid.UUID]]:
        watched: dict[str, set[uuid.UUID]] = {}
        for (tenant_id, run_id), count in self._run_watch_counts.items():
            if count > 0:
                watched.setdefault(tenant_id, set()).add(run_id)
        return watched

    def cached_run_status(self, tenant_id: str, run_id: uuid.UUID) -> str | None:
        """返回进程级批量缓存中的 Run 状态；未观察/未刷新返回 None。"""
        return self._run_states.get((tenant_id, run_id))

    async def refresh_run_states(
        self,
        *,
        force: bool = True,
        tenant_id: str | None = None,
        run_id: uuid.UUID | None = None,
    ) -> None:
        """按租户一次 `ANY(ids)` 批量刷新活跃订阅 Run 的终态；订阅为空零查询。

        `force=False` 只补缺失缓存；冷缓存调用方可传 `(tenant_id, run_id)`，锁外/锁内
        均 O(1) 命中即返回，只有仍缺失的调用者才批量刷新全部活跃缺失 Run。
        """
        targeted = tenant_id is not None and run_id is not None
        if not force and targeted and (tenant_id, run_id) in self._run_states:
            return
        revision = self._watch_revision
        async with self._run_state_lock:
            if not force and targeted and (tenant_id, run_id) in self._run_states:
                return
            if not force and not targeted and self._last_refresh_revision >= revision:
                return
            watched = self._watched_runs()
            if not watched:
                return
            if not force:
                watched = self._missing_runs(watched)
                if not watched:
                    return
            observed = await self._query_run_states(watched)
            self._apply_run_states(observed)
            self._last_refresh_revision = revision

    async def _query_run_states(
        self, watched: dict[str, set[uuid.UUID]]
    ) -> dict[tuple[str, uuid.UUID], str]:
        observed: dict[tuple[str, uuid.UUID], str] = {}
        for tenant_id, run_ids in watched.items():
            async with self._session_factory()() as session:
                rows = (
                    await session.execute(
                        sa.select(RunRecord.id, RunRecord.status).where(
                            RunRecord.tenant_id == tenant_id,
                            RunRecord.id.in_(tuple(run_ids)),
                            RunRecord.is_deleted.is_(False),
                        )
                    )
                ).all()
            self._stats.run_state_queries += 1
            found = {run_id: str(status) for run_id, status in rows}
            for run_id in run_ids:
                observed[(tenant_id, run_id)] = found.get(run_id, MISSING_RUN_STATUS)
        return observed

    def _apply_run_states(self, observed: dict[tuple[str, uuid.UUID], str]) -> None:
        changed: set[tuple[str, uuid.UUID]] = set()
        for key, status in observed.items():
            if key not in self._run_watch_counts:
                continue  # 订阅在查询期间关闭：不回填已无人观察的状态
            if self._run_states.get(key) != status:
                changed.add(key)
            self._run_states[key] = status
        if changed:
            for channel in self._channels.values():
                for subscriber in channel.subscribers:
                    if (
                        subscriber.run_id is not None
                        and (channel.tenant_id, subscriber.run_id) in changed
                    ):
                        self._wake(channel)
                        break

    def _missing_runs(
        self, watched: dict[str, set[uuid.UUID]]
    ) -> dict[str, set[uuid.UUID]]:
        missing: dict[str, set[uuid.UUID]] = {}
        for tenant_id, run_ids in watched.items():
            absent = {run_id for run_id in run_ids if (tenant_id, run_id) not in self._run_states}
            if absent:
                missing[tenant_id] = absent
        return missing

    def _channel(self, tenant_id: str, conversation_id: uuid.UUID) -> _Channel:
        key = (tenant_id, conversation_id)
        channel = self._channels.get(key)
        if channel is None:
            channel = _Channel(tenant_id=tenant_id, conversation_id=conversation_id)
            self._channels[key] = channel
        return channel

    # --------------------------------------------------------------- 水位与游标

    async def watermark(self, *, tenant_id: str, conversation_id: uuid.UUID) -> int:
        async with self._session_factory()() as session:
            return await self._watermark_in(
                session, tenant_id=tenant_id, conversation_id=conversation_id
            )

    async def earliest_available(self, *, tenant_id: str, conversation_id: uuid.UUID) -> int | None:
        """最早可用行 seq（保留策略淘汰后前移）；无行返回 None。"""
        async with self._session_factory()() as session:
            value = await session.scalar(
                sa.select(sa.func.min(CanonicalEvent.seq)).where(
                    CanonicalEvent.tenant_id == tenant_id,
                    CanonicalEvent.conversation_id == conversation_id,
                    CanonicalEvent.is_deleted.is_(False),
                )
            )
        return int(value) if value is not None else None

    async def check_cursor(
        self, *, tenant_id: str, conversation_id: uuid.UUID, after_seq: int
    ) -> int:
        """游标分型：超前（`CURSOR_AHEAD`）与已过期（`CURSOR_EXPIRED`）显式失败，返回真实水位。

        保留期内的普通跳号（内部事件被过滤）不是过期：过期只看最早可用行是否已被淘汰。
        """
        through = await self.watermark(tenant_id=tenant_id, conversation_id=conversation_id)
        if after_seq > through:
            self._stats.cursor_ahead += 1
            record_tail_outcome("cursor_ahead")
            raise AppError(
                ErrorCode.CURSOR_AHEAD, data={"after_seq": after_seq, "through_seq": through}
            )
        floor = await self.earliest_available(
            tenant_id=tenant_id, conversation_id=conversation_id
        )
        if floor is not None and after_seq + 1 < floor:
            self._stats.cursor_expired += 1
            record_tail_outcome("cursor_expired")
            raise AppError(
                ErrorCode.CURSOR_EXPIRED, data={"after_seq": after_seq, "earliest_seq": floor}
            )
        return through

    async def checkpoint(self, *, tenant_id: str, conversation_id: uuid.UUID) -> int:
        """安全 checkpoint：只回真实持久水位，不另分配 canonical seq（design §3.6）。"""
        return await self.watermark(tenant_id=tenant_id, conversation_id=conversation_id)

    # ------------------------------------------------------------------- 读取

    async def _watermark_in(
        self, session: AsyncSession, *, tenant_id: str, conversation_id: uuid.UUID
    ) -> int:
        through_seq = await session.scalar(
            self._watermark_query,
            {"tenant_id": tenant_id, "conversation_id": conversation_id},
        )
        if through_seq is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return through_seq

    async def _page_with_watermark_in(
        self, session: AsyncSession, channel: _Channel
    ) -> tuple[int, list[CanonicalEventView]]:
        """同一 PG 快照内读水位和有界事件页，空页也返回会话水位。"""
        result = await session.execute(
            self._page_with_watermark_query,
            {
                "tenant_id": channel.tenant_id,
                "conversation_id": channel.conversation_id,
                "after_seq": channel.read_seq,
            },
        )
        rows = result.tuples().all()
        if not rows:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return rows[0][0], [event_view(row) for _, row in rows if row is not None]

    async def _page_in(
        self, session: AsyncSession, channel: _Channel, *, after_seq: int
    ) -> list[CanonicalEventView]:
        """按 seq 升序读一页已提交行：退出会话后才由调用方 yield（不占数据库连接）。"""
        rows = await session.execute(
            self._page_query,
            {
                "tenant_id": channel.tenant_id,
                "conversation_id": channel.conversation_id,
                "after_seq": after_seq,
            },
        )
        return [event_view(row) for row in rows.scalars().all()]

    # ------------------------------------------------------------------- 监听

    def _ensure_listener(self) -> None:
        if self._listener is not None or not self._hint.enabled:
            return
        self._listener = asyncio.create_task(self._listen())

    async def _listen(self) -> None:
        """跨进程唤醒监听：断开即退避重连；只唤醒本进程确实在追的会话。"""
        while True:
            try:
                async for payload in self._hint.listen():
                    parsed = _parse_hint(payload)
                    if parsed is None:
                        continue
                    tenant_id, conversation_id, state_change = parsed
                    key = (tenant_id, conversation_id)
                    channel = self._channels.get(key)
                    if channel is not None:
                        self._wake(channel)
                    if state_change:
                        self._wake_waiters(key)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 —— hint 只影响时延，退避后重试
                self._stats.hint_failures += 1
                logger.warning("event_tail_hint_listen_failed", extra={"retry_in_sec": HINT_RETRY_SEC})
                await asyncio.sleep(HINT_RETRY_SEC)

    def stats(self) -> TailHubStats:
        """可观测快照：共享读取/唤醒/补查/降级计数 + 活跃会话数。"""
        return replace(
            self._stats,
            active_channels=len(self._channels),
            hint_degraded=self._hint.degraded,
        )

    async def aclose(self) -> None:
        if self._scheduler is not None:
            scheduler, self._scheduler = self._scheduler, None
            scheduler.cancel()
            with suppress(asyncio.CancelledError):
                await scheduler
        if self._listener is not None:
            listener, self._listener = self._listener, None
            listener.cancel()
            with suppress(asyncio.CancelledError):
                await listener
        await self._hint.aclose()


_hub: EventTailHub | None = None


def build_event_tail_hub(
    settings: Any = None,
    *,
    session_factory: Callable[[], async_sessionmaker[AsyncSession]] | None = None,
) -> EventTailHub:
    """装配根注入：补查周期与唤醒通道只来自启动设置（design §3.7 的唯一来源）。"""
    if settings is None:
        from muad_common import process_settings

        settings = process_settings()
    return EventTailHub(
        session_factory=session_factory,
        fallback_poll_sec=float(settings.run_event_fallback_poll_sec),
        hint=build_wakeup_hint(
            settings.redis_url,
            max_connections=int(settings.redis_max_connections),
            mode=getattr(settings, "redis_mode", "standalone"),
            seeds=_cluster_seeds(getattr(settings, "redis_cluster_seeds", "")),
        ),
    )


def get_event_tail_hub(
    session_factory: Callable[[], async_sessionmaker[AsyncSession]] | None = None,
) -> EventTailHub:
    """进程级单例：写入方与追尾方共用同一份唤醒状态（ADR-02「同进程按会话共享追尾」）。

    传入 `session_factory` 即把它绑定为该进程的真实会话工厂（测试与重装配可再次绑定，
    保证单例始终读到当前 engine 缓存而不是某个旧实例）。
    """
    global _hub
    if _hub is None:
        _hub = build_event_tail_hub(session_factory=session_factory)
    elif session_factory is not None:
        _hub.bind_session_factory(session_factory)
    return _hub


def reset_event_tail_hub() -> None:
    """测试与重装配用：丢弃进程单例（不负责关闭；调用方自行 `aclose`）。"""
    global _hub
    _hub = None
