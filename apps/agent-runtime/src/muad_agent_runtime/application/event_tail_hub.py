"""共享事件追尾、提交后唤醒与有界补查（ADR-02；design §3.2 / §3.6；TASK-060）。

设计要点（每条都有对应验收断言）：

- **同会话共享上游追尾**：同进程内同一 `(tenant, conversation)` 的多个订阅者共享同一轮上游
  读取（水位 + 分页），观察者数量不线性放大查询（ADR-02「减少随观察者数量线性重复的查询」）；
  订阅者各自持有游标，从共享窗口按 `seq > 游标` 取行。
- **注册唤醒→读水位→按页追到水位→等待或批量补查**（design §3.2）：订阅者**先注册唤醒再读
  水位**，提交后的唤醒不会掉进"读取之后、等待之前"的缝隙；进程级补查任务每
  `run_event_fallback_poll_sec` 按租户**一条 SQL**补查活跃会话水位和 Run 状态，唤醒丢失只退化为
  低频补查，不丢事件，也不随会话数线性增加查询。
- **提交后唤醒**：写入方在**事务提交之后**调用 `publish`（仅本进程复用已提交的连续正文）；Redis
  Pub/Sub 只作跨进程通知，连不上即降级为 PG 补查（`degraded` 可见，绝不抛回写入路径）。
- **补查**：断线重连按水位补拉缺失区间；共享窗口淘汰（慢消费者）后按持久水位分页重建，
  每次重建计数可见（`lagged_rebuilds`）。
- **退出事务才 yield**：所有行在交付前物化为 `CanonicalEventView`，会话关闭后才交给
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
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Iterable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol, cast

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common.db_counters import db_stage, db_stage_scope
from muad_common.redis_client import create_pubsub_client_sync, split_cluster_seeds
from muad_contracts.enums import RunStatus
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
    first_rows: tuple[CanonicalEventView, ...] = ()


@dataclass(slots=True)
class _Channel:
    """一个会话的共享追尾状态：共享窗口 + 上游读位 + 订阅者集合。"""

    tenant_id: str
    conversation_id: uuid.UUID
    rows: deque[CanonicalEventView] = field(default_factory=deque)
    floor_seq: int = 0
    read_seq: int = 0
    through_seq: int = 0
    refresh_watermark: bool = False
    subscribers: list[_Subscriber] = field(default_factory=list)
    initialized: bool = False
    deleted: bool = False
    inflight: asyncio.Task[None] | None = None
    backfills: dict[int, asyncio.Task[tuple[CanonicalEventView, ...]]] = field(default_factory=dict)
    gaps: set[int] = field(default_factory=set)
    revision: int = 0


MISSING_RUN_STATUS = "MISSING_RUN_STATUS"
TERMINAL_RUN_STATUSES = (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED)


def _default_session_factory() -> async_sessionmaker[AsyncSession]:
    """进程内真实会话工厂（延迟导入：测试与重装配会重建 engine 缓存）。"""
    from ..infrastructure.db import get_session_factory

    return get_session_factory()


def _consume_task_exception[T](task: asyncio.Task[T]) -> None:
    """共享读取任务的异常由 await 方负责上抛；无等待者时在此取回，不留未处理告警。"""
    if not task.cancelled():
        task.exception()


def _hint_payload(
    tenant_id: str, conversation_id: uuid.UUID, *, state_change: bool, origin: uuid.UUID
) -> str:
    return f"{tenant_id}|{conversation_id}|{int(state_change)}|{origin.hex}"


def _parse_remote_hint(payload: str, local_origin: uuid.UUID) -> tuple[str, uuid.UUID, bool] | None:
    """本 Hub 已在发布前唤醒本地订阅者和状态等待者，忽略 Redis 回传。"""
    try:
        tenant_id, raw, flag, origin = payload.rsplit("|", 3)
        if not tenant_id or flag not in ("0", "1") or uuid.UUID(origin) == local_origin:
            return None
        return tenant_id, uuid.UUID(raw), flag == "1"
    except ValueError:
        return None


def _poll_queries() -> tuple[
    sa.Select[tuple[uuid.UUID, int | None, str | None]],
    sa.CompoundSelect[tuple[uuid.UUID, int | None, str | None]],
]:
    """共享一个语句快照，两组主键独立查找，不按会话展开其下的 Run。"""
    tenant = sa.bindparam("tenant_id", type_=sa.String())
    watermarks = sa.select(
        Conversation.id,
        sa.Nullable(Conversation.last_seq),
        sa.Nullable(sa.type_coerce(sa.null(), sa.String())),
    ).where(
        Conversation.tenant_id == tenant,
        Conversation.id.in_(sa.bindparam("conversation_ids", expanding=True)),
        Conversation.is_deleted.is_(False),
    )
    states = sa.select(
        RunRecord.id,
        sa.Nullable(sa.type_coerce(sa.null(), sa.BigInteger())),
        sa.Nullable(sa.type_coerce(RunRecord.status, sa.String())),
    ).where(
        RunRecord.tenant_id == tenant,
        RunRecord.id.in_(sa.bindparam("run_ids", expanding=True)),
        RunRecord.is_deleted.is_(False),
    )
    return watermarks, watermarks.union_all(states)


def _cursor_queries() -> tuple[
    sa.Select[tuple[int]],
    sa.Select[tuple[int, int | None]],
    sa.Select[tuple[uuid.UUID, RunStatus, int, int | None]],
]:
    tenant = sa.bindparam("tenant_id", type_=sa.String())
    events = sa.select(CanonicalEvent.seq).where(
        CanonicalEvent.tenant_id == tenant,
        CanonicalEvent.conversation_id == Conversation.id,
        CanonicalEvent.is_deleted.is_(False),
    )
    # 计数器可能落后于已持久行，游标上下界均覆盖整个会话（含其它 Run 和内部事件）。
    last = events.with_only_columns(sa.func.max(CanonicalEvent.seq)).scalar_subquery()
    floor = sa.Nullable(events.with_only_columns(sa.func.min(CanonicalEvent.seq)).scalar_subquery())
    through = sa.func.greatest(Conversation.last_seq, sa.func.coalesce(last, 0), type_=sa.BigInteger())
    scope = (Conversation.tenant_id == tenant, Conversation.is_deleted.is_(False))
    by_id = Conversation.id == sa.bindparam("conversation_id", type_=sa.Uuid())
    bounds = sa.select(through.label("through_seq"), floor.label("floor")).where(*scope)
    # 先固定唯一 Run。直接 JOIN 在统计信息不足时会按租户的每个会话重扫 Run。
    run_bounds = bounds.where(Conversation.id == RunRecord.conversation_id).limit(1).lateral()
    run_cursor = (
        sa.select(RunRecord.conversation_id, RunRecord.status, run_bounds.c.through_seq, run_bounds.c.floor)
        .join_from(RunRecord, run_bounds, sa.true())
        .where(
            RunRecord.id == sa.bindparam("run_id", type_=sa.Uuid()),
            RunRecord.tenant_id == tenant,
            RunRecord.is_deleted.is_(False),
        )
    )
    return (
        sa.select(through).where(*scope, by_id),
        bounds.where(by_id),
        run_cursor,
    )


def _page_queries(
    page_size: int,
) -> tuple[
    sa.Select[tuple[CanonicalEvent]],
    sa.Select[tuple[int | None, CanonicalEvent]],
    sa.Select[tuple[int | None, CanonicalEvent]],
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
    scope = (Conversation.tenant_id == tenant, Conversation.id == conversation)
    visible = Conversation.is_deleted.is_(False)
    after = sa.bindparam("after_seq", type_=sa.BigInteger())
    page = events.where(CanonicalEvent.seq > after).order_by(CanonicalEvent.seq).limit(page_size)

    def snapshot(
        statement: sa.Select[tuple[CanonicalEvent]] | sa.CompoundSelect[tuple[CanonicalEvent]],
        *, mixed: bool = False,
    ) -> sa.Select[tuple[int | None, CanonicalEvent]]:
        event_page = statement.subquery("event_page")
        row = sa.orm.aliased(CanonicalEvent, event_page)
        # 短尾页已含游标后全部行。满页或游标超过计数器时，同快照核对全会话最大序号。
        count = sa.func.count(row.seq)
        tail_count = count.filter(row.seq > after).over() if mixed else count.over()
        need_max = sa.or_(Conversation.last_seq < after, tail_count >= page_size)
        last = sa.case((need_max, persisted_seq), else_=sa.func.max(row.seq).over())
        through = sa.func.greatest(Conversation.last_seq, sa.func.coalesce(last, 0), type_=sa.BigInteger())
        # 同租户已软删的会话只返回空水位，不带事件。未找到会话仍返回零行。
        return (
            sa.select(sa.Nullable(sa.case((visible, through))), row)
            .select_from(Conversation).outerjoin(event_page, visible)
            .where(*scope).order_by(row.seq)
        )

    # 首尾跨度超过一页时，两次有界索引读取共用同一快照及一次往返。
    low = sa.bindparam("low_seq", type_=sa.BigInteger())
    earlier = events.where(CanonicalEvent.seq > low, CanonicalEvent.seq <= after)
    combined = page.union_all(earlier.order_by(CanonicalEvent.seq).limit(page_size))
    return page, snapshot(page), snapshot(combined, mixed=True)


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
        self._poll_watermarks, self._poll_with_runs = _poll_queries()
        self._watermark_query, self._cursor_query, self._run_cursor_query = _cursor_queries()
        self._page_query, self._page_with_watermark_query, self._distant_query = _page_queries(page_size)
        self._page_size = page_size
        self._window_rows = window_rows
        self._hint: WakeupHint = hint or NullWakeupHint()
        self._origin = uuid.uuid4()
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
        committed_delta: CanonicalEvent | None = None,
    ) -> None:
        """提交后唤醒（调用点必须在事务提交之后）：先本地唤醒，再尽力发跨进程提示。

        `state_change` 只唤醒受理边界的状态等待者；普通流事件只唤醒 SSE 订阅者，
        避免逐条增量都把准入复核放大成一次 Run 状态查询。

        提示是可选加速：失败只计数并降级为 PG 有界补查（`hint_failures`/`hint_degraded`），
        绝不把失败抛回写入路径，也不改写任何事实。
        """
        channel = self._channels.get((tenant_id, conversation_id))
        if channel is not None:
            appended = self._append_committed_delta(channel, committed_delta)
            self._wake(channel, refresh_watermark=not appended)
        if state_change:
            self._wake_waiters((tenant_id, conversation_id))
        if not self._hint.enabled:
            return
        try:
            await self._hint.publish(
                _hint_payload(
                    tenant_id, conversation_id, state_change=state_change, origin=self._origin
                )
            )
        except Exception:  # noqa: BLE001 —— hint 只影响唤醒时延，不影响事实与结果
            self._stats.hint_failures += 1
            record_tail_outcome("hint_failure")
            logger.warning(
                "event_tail_hint_publish_failed", extra={"conversation_id": str(conversation_id)}
            )

    def _append_committed_delta(self, channel: _Channel, delta: CanonicalEvent | None) -> bool:
        """只复用刚提交且紧接已读窗口的本地行，其他情况仍按 PG 快照追尾。"""
        if (
            delta is None
            or delta.tenant_id != channel.tenant_id
            or delta.conversation_id != channel.conversation_id
            or delta.stream_type != "message.delta"
            or not channel.initialized
            or channel.inflight is None
            or not channel.inflight.done()
            or channel.inflight.cancelled()
            or channel.inflight.exception() is not None
            or channel.refresh_watermark
            or channel.read_seq != channel.through_seq
            or delta.seq != channel.read_seq + 1
        ):
            return False
        self._append_window(channel, [event_view(delta)])
        return True

    def _wake(
        self, channel: _Channel, *, refresh_watermark: bool = False, retry_gaps: bool = True,
    ) -> None:
        # 发布提示不带序号。补历史时也要在下一次共享读取中核对最新水位。
        channel.refresh_watermark |= refresh_watermark
        if retry_gaps:
            channel.revision += 1
            channel.gaps.clear()
        self._stats.wakeups += 1
        record_tail_outcome("wakeup")
        for subscriber in channel.subscribers:
            subscriber.waiter.set()

    def advance_watermark(self, tenant_id: str, conversation_id: uuid.UUID, through_seq: int) -> None:
        """读到已提交新序号后唤醒当前频道，不重建已经关闭的订阅。"""
        channel = self._channels.get((tenant_id, conversation_id))
        if channel is not None and through_seq > channel.through_seq:
            channel.through_seq = through_seq
            self._wake(channel)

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
    ) -> AsyncGenerator[TailBatch]:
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
                if channel.deleted:  # 慢读者补页期间，另一个订阅者已观察到软删。
                    return
                yield batch
        finally:
            channel.subscribers.remove(subscriber)
            if not channel.subscribers:
                self._channels.pop((tenant_id, conversation_id), None)
            self._release_run_watch(tenant_id, subscriber.run_id)

    async def _follow(self, channel: _Channel, subscriber: _Subscriber) -> AsyncIterator[TailBatch]:
        """唤醒或批量补查才重试无进展的位置。超时空批只报告已实际追平的订阅者。"""
        first = True
        while not channel.deleted:
            subscriber.waiter.clear()
            cursor = subscriber.cursor
            if (
                not channel.initialized
                or channel.refresh_watermark
                or (channel.inflight is not None and not channel.inflight.done())
                or (cursor == channel.read_seq < channel.through_seq and cursor not in channel.gaps)
            ):
                await self._shared_read(channel)
            if first and not channel.deleted and cursor > channel.through_seq and channel.refresh_watermark:
                # 加入旧快照的读取时，新游标可能来自刚提交的一页。
                await self._shared_read(channel)
            if channel.deleted:
                return
            if first:
                self._validate_cursor(cursor, channel.through_seq, None)
                first = False
            async for batch in self._drain(channel, subscriber):
                yield batch
            if subscriber.cursor in channel.gaps:
                # Run 可在末段软删后结束，交由调用方按已消费位置复核终态。
                yield TailBatch(rows=(), through_seq=channel.through_seq, caught_up=False)
            while not channel.refresh_watermark and (
                subscriber.cursor >= channel.through_seq or subscriber.cursor in channel.gaps
            ):
                if await self._wait(subscriber):
                    break
                if subscriber.cursor >= channel.through_seq:
                    yield TailBatch(rows=(), through_seq=channel.through_seq, caught_up=True)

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

    def _initial_cursor(self, channel: _Channel, ceiling: int | None = None) -> int:
        """邻近订阅者共用一页。跨度更大时先满足尾端，过远的读者按自己的进度补页。"""
        cursors = [s.cursor for s in channel.subscribers if ceiling is None or s.cursor <= ceiling]
        highest = max(cursors, default=0)
        return min((c for c in cursors if highest - c <= self._page_size), default=highest)

    @db_stage_scope("bg:tail")
    async def _read_round(self, channel: _Channel) -> None:
        """先核实真实水位再建立共享窗口。空页不能替任何订阅者确认消费。"""
        self._stats.upstream_rounds += 1
        revision = channel.revision
        cold = not channel.initialized
        after = self._initial_cursor(channel) if cold else channel.read_seq
        async with self._session_factory()() as session:
            if cold or channel.refresh_watermark or after >= channel.through_seq:
                channel.refresh_watermark = False
                snapshot = await self._page_with_watermark_in(session, channel, after_seq=after)
                if snapshot is None:
                    channel.deleted = True
                    self._wake(channel, refresh_watermark=True)
                    return
                through, page = snapshot
                if cold and after > through:
                    channel.through_seq = max(channel.through_seq, through)
                    if not any(s.cursor <= through for s in channel.subscribers):
                        return
                    after = self._initial_cursor(channel, through)
                    page = await self._page_in(session, channel, after_seq=after) if after < through else []
            else:
                through = channel.through_seq
                page = await self._page_in(session, channel, after_seq=after)
        if cold:
            channel.floor_seq = channel.read_seq = after
            channel.initialized = True
        channel.through_seq = max(channel.through_seq, through)
        if after < through or page:
            self._stats.pages_read += 1
        self._append_window(channel, page)
        self._record_gap(channel, revision, channel.read_seq, through, len(page))

    def _record_gap(self, channel: _Channel, revision: int, cursor: int, through: int, count: int) -> None:
        # 查询期间的唤醒不能被较早的快照覆盖。短页已证明同快照内没有下一条可见行。
        if count < self._page_size and cursor < through and revision == channel.revision:
            channel.gaps.add(cursor)

    def _append_window(self, channel: _Channel, page: list[CanonicalEventView]) -> None:
        channel.rows.extend(page)
        if page:
            channel.read_seq = page[-1].seq
            channel.through_seq = max(channel.through_seq, channel.read_seq)
        while len(channel.rows) > self._window_rows:
            channel.floor_seq = channel.rows.popleft().seq

    async def _drain(self, channel: _Channel, subscriber: _Subscriber) -> AsyncIterator[TailBatch]:
        if subscriber.cursor < channel.floor_seq:
            async for batch in self._rebuild(channel, subscriber):
                yield batch
            if subscriber.cursor < channel.floor_seq or subscriber.cursor >= channel.through_seq:
                return
        if subscriber.cursor in channel.gaps:
            return
        if channel.read_seq < subscriber.cursor < channel.through_seq:
            # 高游标晚于首读注册，独读已核实范围，不推动共享窗口。
            rows = await self._backfill(channel, subscriber.cursor)
        else:
            # 无等待地截取实时窗口并记录批末位置。
            rows = tuple(row for row in channel.rows if row.seq > subscriber.cursor)
        if rows:
            subscriber.cursor = rows[-1].seq
        if rows or subscriber.cursor >= channel.through_seq:
            yield TailBatch(rows, channel.through_seq, subscriber.cursor >= channel.through_seq)

    async def _rebuild(self, channel: _Channel, subscriber: _Subscriber) -> AsyncIterator[TailBatch]:
        """每次交付后复查实时下界。空页停在原地，不能越过窗口已淘汰的事实。"""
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
        while subscriber.cursor < channel.floor_seq and subscriber.cursor not in channel.gaps:
            rows, subscriber.first_rows = subscriber.first_rows, ()
            if not rows:
                rows = await self._backfill(channel, subscriber.cursor)
            if not rows:
                return
            subscriber.cursor = rows[-1].seq
            yield TailBatch(rows, channel.through_seq, subscriber.cursor >= channel.through_seq, lagged=True)

    async def _backfill(
        self, channel: _Channel, cursor: int,
    ) -> tuple[CanonicalEventView, ...]:
        """同一位置共享在途页。断连只解除等待，任务完成即释放页引用。"""
        task = channel.backfills.get(cursor)
        if task is None:
            # 共享窗口边界可能正好被软删。允许读取其后已提交的行，仍只按实际末行前进。
            task = asyncio.create_task(self._read_backfill(channel, cursor, channel.through_seq))
            task.add_done_callback(_consume_task_exception)
            channel.backfills[cursor] = task
        return await asyncio.shield(task)

    async def _read_backfill(
        self, channel: _Channel, cursor: int, through: int,
    ) -> tuple[CanonicalEventView, ...]:
        revision = channel.revision
        try:
            with db_stage("bg:tail"):
                async with self._session_factory()() as session:
                    page = await self._page_in(session, channel, after_seq=cursor, through_seq=through)
            self._stats.pages_read += 1
            last = page[-1].seq if page else cursor
            self._record_gap(channel, revision, last, through, len(page))
            return tuple(page)
        finally:
            channel.backfills.pop(cursor, None)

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
        """与冷填充串行，避免旧查询结果覆盖后一次刷新。每租户一个快照。"""
        async with self._run_state_lock:
            revision = self._watch_revision
            by_tenant: dict[str, list[_Channel]] = {}
            for channel in self._channels.values():
                if channel.subscribers:
                    by_tenant.setdefault(channel.tenant_id, []).append(channel)
            watched = self._watched_runs()
            for tenant_id, group in by_tenant.items():
                await self._poll_tenant(tenant_id, group, watched.get(tenant_id, set()))
            self._last_refresh_revision = revision

    async def _poll_tenant(
        self, tenant_id: str, channels: list[_Channel], run_ids: set[uuid.UUID]
    ) -> None:
        params: dict[str, object] = {
            "tenant_id": tenant_id,
            "conversation_ids": [channel.conversation_id for channel in channels],
        }
        if run_ids:
            params["run_ids"] = tuple(run_ids)
        self._stats.fallback_polls += 1
        query = self._poll_with_runs if run_ids else self._poll_watermarks
        async with self._session_factory()() as session:
            rows = (await session.execute(query, params)).tuples().all()
        if run_ids:
            self._stats.run_state_queries += 1
        watermarks: dict[uuid.UUID, int] = {}
        observed = {(tenant_id, run_id): MISSING_RUN_STATUS for run_id in run_ids}
        for row_id, last_seq, status in rows:
            if last_seq is not None:
                watermarks[row_id] = last_seq
            elif status is not None:
                observed[tenant_id, row_id] = status
        self._apply_run_states(observed, channels, watermarks)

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
            self._apply_run_states(observed, self._channels.values())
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

    def _apply_run_states(
        self,
        observed: dict[tuple[str, uuid.UUID], str],
        channels: Iterable[_Channel],
        watermarks: dict[uuid.UUID, int] | None = None,
    ) -> None:
        changed: set[tuple[str, uuid.UUID]] = set()
        for key, status in observed.items():
            if key not in self._run_watch_counts:
                continue  # 订阅在查询期间关闭：不回填已无人观察的状态
            if self._run_states.get(key) != status and (
                watermarks is None or status == MISSING_RUN_STATUS or status in TERMINAL_RUN_STATUSES
            ):
                changed.add(key)
            self._run_states[key] = status
        if not changed and watermarks is None:
            return
        # 周期补查水位和终态同时变化只唤醒一次。独立刷新未查水位，保留状态变化唤醒。
        for channel in channels:
            if not channel.subscribers:
                continue
            if watermarks is not None and channel.conversation_id not in watermarks:
                self._wake(channel, refresh_watermark=True)
                continue
            through = watermarks.get(channel.conversation_id, 0) if watermarks else 0
            if through > channel.through_seq:
                self.advance_watermark(channel.tenant_id, channel.conversation_id, through)
            elif watermarks is not None and channel.gaps:
                self._wake(channel)
            elif changed and any(
                sub.run_id is not None and (channel.tenant_id, sub.run_id) in changed
                for sub in channel.subscribers
            ):
                self._wake(channel, retry_gaps=False)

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

    async def check_run_cursor(
        self, *, tenant_id: str, run_id: uuid.UUID, after_seq: int
    ) -> tuple[uuid.UUID, RunStatus]:
        """开流前在同一 PG 快照读取 Run 和会话游标边界，返回后已归还连接。"""
        async with self._session_factory()() as session:
            result = await session.execute(
                self._run_cursor_query, {"tenant_id": tenant_id, "run_id": run_id}
            )
            row = result.tuples().one_or_none()
        if row is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        conversation_id, status, through, floor = row
        self._validate_cursor(after_seq, through, floor)
        self.advance_watermark(tenant_id, conversation_id, through)
        return conversation_id, status

    async def check_cursor(
        self, *, tenant_id: str, conversation_id: uuid.UUID, after_seq: int
    ) -> int:
        """游标分型：超前（`CURSOR_AHEAD`）与已过期（`CURSOR_EXPIRED`）显式失败，返回真实水位。

        保留期内的普通跳号（内部事件被过滤）不是过期：过期只看最早可用行是否已被淘汰。
        """
        async with self._session_factory()() as session:
            result = await session.execute(
                self._cursor_query, {"tenant_id": tenant_id, "conversation_id": conversation_id}
            )
            row = result.tuples().one_or_none()
        if row is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        through, floor = row
        self._validate_cursor(after_seq, through, floor)
        return through

    def _validate_cursor(self, after_seq: int, through: int, floor: int | None) -> None:
        if after_seq > through:
            self._stats.cursor_ahead += 1
            record_tail_outcome("cursor_ahead")
            raise AppError(
                ErrorCode.CURSOR_AHEAD, data={"after_seq": after_seq, "through_seq": through}
            )
        if floor is not None and after_seq + 1 < floor:
            self._stats.cursor_expired += 1
            record_tail_outcome("cursor_expired")
            raise AppError(
                ErrorCode.CURSOR_EXPIRED, data={"after_seq": after_seq, "earliest_seq": floor}
            )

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
        self, session: AsyncSession, channel: _Channel, *, after_seq: int
    ) -> tuple[int, list[CanonicalEventView]] | None:
        """同一 PG 快照内读水位和有界事件页，空页也返回会话水位。"""
        params: dict[str, object] = {
            "tenant_id": channel.tenant_id,
            "conversation_id": channel.conversation_id,
            "after_seq": min(after_seq, (1 << 63) - 1),
        }
        query = self._page_with_watermark_query
        low = after_seq
        if not channel.initialized and len(channel.subscribers) > 1:
            low = min(s.cursor for s in channel.subscribers)
            if low < after_seq:
                query = self._distant_query
                params["low_seq"] = min(low, (1 << 63) - 1)
        revision = channel.revision
        result = await session.execute(query, params)
        rows = result.tuples().all()
        if not rows:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        through = rows[0][0]
        if through is None:
            return None
        page = [event_view(row) for _, row in rows if row is not None]
        if low < after_seq:
            if after_seq <= through:
                # 低位区间被部分清理时，可接续同一快照的尾行，空缺口仍只查一次。
                prefix = tuple(page[:self._page_size])
                self._stats.pages_read += 1
                last = prefix[-1].seq if prefix else low
                self._record_gap(channel, revision, last, through, len(prefix))
                for subscriber in channel.subscribers:
                    if subscriber.cursor == low:
                        subscriber.first_rows = prefix
            page = [row for row in page if row.seq > after_seq]
        return through, page

    async def _page_in(
        self, session: AsyncSession, channel: _Channel, *, after_seq: int, through_seq: int | None = None
    ) -> list[CanonicalEventView]:
        """按 seq 升序读一页已提交行：退出会话后才由调用方 yield（不占数据库连接）。"""
        query = self._page_query
        if through_seq is not None:
            query = query.where(CanonicalEvent.seq <= through_seq)
        rows = await session.execute(
            query,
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
                    parsed = _parse_remote_hint(payload, self._origin)
                    if parsed is None:
                        continue
                    tenant_id, conversation_id, state_change = parsed
                    key = (tenant_id, conversation_id)
                    channel = self._channels.get(key)
                    if channel is not None:
                        self._wake(channel, refresh_watermark=True)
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
            seeds=split_cluster_seeds(getattr(settings, "redis_cluster_seeds", "")),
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
