"""入站 Stream 消费组（API-05 的 Gateway 侧；design §3.2 IM ASYNC 路径）。

Connector（以及 Generic Webhook 路由）把规范化事件 XADD 到 `muad:im.inbound:{shard}`；Gateway 用
消费组 `im-ingress` 读取，按事件里的 `channel` 选适配器，交给统一入站管线建 Run。

诚实边界：

- **at-least-once**：处理成功才 XACK；处理异常保留 pending，由 `XAUTOCLAIM` 在空闲阈值后重试；
- 重试有上界：超过 `MAX_ATTEMPTS` 写 `muad:im:inbound:dead`（原事件 + 错误）后 ACK，不无限重试；
- 未知通道**不静默丢**：同样进 dead stream，日志与指标可见；
- 读循环不阻塞在长流上：每条事件一个任务，用 `max_inflight` 封顶（与 WebChat backlog 同口径）。
"""

from __future__ import annotations

import asyncio
import os
import socket
import time
from collections import Counter
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field, replace
from typing import cast
from uuid import uuid4

import redis.asyncio
from muad_api import metrics
from muad_contracts import ChannelEnvelope, UnsupportedMedia
from muad_contracts.im import INBOUND_GROUP, InboundEvent
from muad_im_core.streams import stream_text
from muad_logging import get_logger
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster
from redis.exceptions import RedisClusterException
from redis.typing import EncodableT, KeyT, StreamIdT

from ..channels.base import ChannelAdapter, ChannelRegistry, UnknownChannelAdapterError
from .inbound import InboundPipeline, RouteKey, _Backlog, _is_command, _route_key
from .inbound_ownership import (
    LEASE_SECONDS,
    PAGE_SIZE,
    Entry,
    InboundOwnership,
    Shard,
    heartbeat_key,
    owner_key,
    parse_stream_id,
    stream_id_less,
)

logger = get_logger(__name__)

INBOUND_DEAD_STREAM = "muad:im:inbound:dead"
DEAD_STREAM_MAXLEN = 10_000
ENTRY_ATTEMPTS_PREFIX = "muad:im:inbound:attempts:"
ENTRY_ATTEMPTS_TTL_SEC = 86_400
MAX_ATTEMPTS = 5
RECLAIM_IDLE_MS = 60_000
RECLAIM_INTERVAL_SEC = 30.0
STREAM_FAILURES_METRIC = "im_inbound_stream_failures_total"


_RETRY = """
local fence = redis.call('MGET',KEYS[2],KEYS[3])
if fence[1] ~= ARGV[2] or not fence[2] then return 0 end
local attempts = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[1])
return attempts
"""
_ACK = """
local fence = redis.call('MGET',KEYS[3],KEYS[4])
if fence[1] ~= ARGV[1] or not fence[2] then return 0 end
local acked = redis.call('XACK', KEYS[1], ARGV[2], ARGV[3])
if acked == 1 then redis.call('DEL', KEYS[2]) end
return acked
"""


def _attempts_key(stream: str, entry_id: str) -> str:
    return f"{ENTRY_ATTEMPTS_PREFIX}{stream}:{entry_id}"


@dataclass(slots=True)
class _Delivery:
    entry: Entry
    event: InboundEvent | None = field(init=False, default=None)
    route: RouteKey = field(init=False, default=("", "", "", ""))
    command: bool = field(init=False, default=False)
    admitted: bool = False
    running: bool = False

    def __post_init__(self) -> None:
        try:
            event = InboundEvent.model_validate_json(self.entry.fields.get("event", ""))
        except ValidationError:
            return  # _process persists a dead letter before acknowledging this entry.
        self.event = event
        self.route = _route_key(event)
        self.command = _is_command(event.text)


class InboundStreamConsumer:
    def __init__(
        self,
        redis: Redis | RedisCluster,
        *,
        registry: ChannelRegistry,
        pipeline: InboundPipeline,
        shards: int,
        max_inflight: int,
        retention_sec: int = 600,
        stream_maxlen: int = 5_000,
        trim_interval_sec: float = 30.0,
        consumer_name: str | None = None,
    ) -> None:
        if shards < 1 or max_inflight < 1:
            raise ValueError("shards and max_inflight must be positive")
        if retention_sec < 1 or stream_maxlen < 1 or trim_interval_sec < 0:
            raise ValueError("retention window, maxlen and trim interval must be positive")
        self._redis = redis
        self._registry = registry
        self._pipeline = pipeline
        self._backlog = pipeline.stream_backlog(max_inflight)
        self._fresh_stops = _Backlog(self._backlog.limits)
        name = consumer_name or f"gateway:{socket.gethostname()}:{os.getpid()}"
        self._leases = InboundOwnership(redis, f"{name}:{uuid4().hex}", shards)
        self._queue: dict[tuple[str, str], _Delivery] = {}
        self._signalled: set[str] = set()
        self._last_read: dict[bool, str] = {}
        self._readable = {True, False}
        self._changed = asyncio.Event()
        self._checks: dict[str, None] = {}
        self._check: asyncio.Task[dict[str, str]] | None = None
        self._balanced = False
        self._renew_at = 0.0
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopped = asyncio.Event()
        self._last_reclaim = 0.0
        self._retention_ms = retention_sec * 1000
        self._stream_maxlen = stream_maxlen
        self._trim_interval_sec = trim_interval_sec
        self._last_trim = time.monotonic() - min(0.5, trim_interval_sec)

    async def ensure_groups(self) -> None:
        async def ensure(key: str) -> None:
            try:
                await self._redis.xgroup_create(key, INBOUND_GROUP, id="0", mkstream=True)
            except (redis.RedisError, RedisClusterException) as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
        keys = self._stream_keys()
        for i in range(0, len(keys), 8):
            await asyncio.gather(*(ensure(k) for k in keys[i:i+8]))

    async def run_forever(self) -> None:
        ready = False
        while not self._stopped.is_set():
            try:
                if not ready:
                    await self._leases.join()
                    await self.ensure_groups()
                    ready = True
                await self._step()
            except (redis.RedisError, RedisClusterException, OSError, ValueError) as exc:
                logger.warning("inbound_stream_read_failed error=%s", type(exc).__name__)
                # A lost read response may have added unseen PEL entries.
                self._leases.owned.clear()
                self._renew_at = 0
                ready = False
                await self._sleep(1.0)

    async def _step(self) -> None:
        self._changed.clear()
        now = time.monotonic()
        if now >= self._renew_at:
            await self._leases.balance()
            for key, item in list(self._queue.items()):
                if self._leases.owned.get(key[0]) is not item.entry.shard:
                    self._queue.pop(key)
            self._renew_at = now + (LEASE_SECONDS / 3 if self._balanced else 0.5)
            self._balanced = True
            self._readable.update((True, False))
        if now - self._last_reclaim >= RECLAIM_INTERVAL_SEC:
            self._last_reclaim = now
            await self._retry_pending()
        await self._trim_due()
        progress = await self._read_lane(True)
        progress |= await self._read_lane(False)
        self._dispatch_ready()
        if not progress and not self._changed.is_set() and not self._stopped.is_set():
            await self._wait_for_input()
        else:
            await asyncio.sleep(0)

    def _room(self, stop: bool, *, reclaimed: bool = False) -> int:
        limits = self._backlog.limits
        if not stop:
            return limits.max_pending - sum(not item.entry.shard.stop for item in self._queue.values())
        return limits.max_commands - sum(
            item.entry.shard.stop and item.entry.reclaimed == reclaimed for item in self._queue.values()
        )

    async def _retry_pending(self) -> None:
        for lane in self._leases.owned.values():
            if lane.retry_stop and not lane.upper:
                lane.upper = lane.last
                lane.retry_stop = False
        retry: dict[str, list[str]] = {}
        for item in self._queue.values():
            if not item.running and not item.entry.ready:
                retry.setdefault(item.entry.shard.key, []).append(item.entry.id)
        for key, ids in retry.items():
            shard = self._leases.owned.get(key)
            if shard is None:
                continue
            for offset in range(0, len(ids), PAGE_SIZE):
                entries, gone = await self._leases.retry(shard, ids[offset:offset+PAGE_SIZE], RECLAIM_IDLE_MS)
                if self._stopped.is_set() or self._leases.owned.get(key) is not shard:
                    return
                for entry_id in gone:
                    self._queue.pop((key, entry_id), None)
                for entry in entries:
                    if pending := self._queue.get((key, entry.id)):
                        pending.entry = entry

    def _enqueue(self, entries: list[Entry], counts: Counter[RouteKey]) -> int:
        if self._stopped.is_set():
            return 0
        added = 0
        for entry in entries:
            shard = entry.shard
            key = shard.key, entry.id
            if key in self._queue:
                continue
            if shard.stop and not entry.ready:
                shard.retry_stop = True
                continue
            item = _Delivery(entry)
            if not shard.stop:
                if item.route in shard.deferred or counts[item.route] >= self._backlog.limits.max_per_route:
                    # Leave excess payloads in the PEL. Remember just the first ID per saturated route.
                    shard.deferred.setdefault(item.route, entry.id)
                    if shard.revisiting:
                        shard.revisiting.discard(item.route)
                        if not shard.revisiting:
                            # Every paused source has a new cursor. Avoid rescanning the entire PEL.
                            shard.cursor, shard.upper = "0-0", ""
                    continue
                counts[item.route] += 1
            self._queue[key] = item
            added += 1
        return added

    def _resume_deferred(self, shard: Shard, counts: Counter[RouteKey]) -> None:
        if shard.upper or not shard.deferred:
            return
        if any(counts[route] < self._backlog.limits.max_per_route for route in shard.deferred):
            # Revisit the ordered suffix before accepting any new entry on this shard.
            shard.cursor = next(iter(shard.deferred.values()))
            shard.upper = shard.last
            shard.revisiting.update(shard.deferred)
            shard.deferred.clear()

    async def _read_fresh(self, keys: list[str], room: int, stop: bool) -> list[Entry]:
        if not keys or stop not in self._readable:
            return []
        if len(keys) > room:
            last = self._last_read.get(stop)
            if last and last in keys:
                offset = keys.index(last) + 1
                keys = keys[offset:] + keys[:offset]
            keys.sort(key=lambda key: key not in self._signalled)
        selected = keys[:room]
        self._last_read[stop] = selected[-1]
        batch = await self._leases.read(selected, room)
        self._signalled.difference_update(selected)
        if not batch:
            self._readable.discard(stop)
        return batch

    async def _read_lane(self, stop: bool) -> bool:
        room = self._room(stop)
        if room <= 0:
            return False
        shards = [s for s in self._leases.owned.values() if s.stop == stop]
        counts: Counter[RouteKey] = Counter()
        progress = False
        if stop:
            # Check for new commands before spending any remaining slots on old decisions.
            if any(s.upper for s in shards):
                self._readable.add(True)
            fresh = await self._read_fresh([s.key for s in shards], room, True)
            room -= self._enqueue(fresh, counts)
            room = min(room, self._room(True, reclaimed=True))
            if not room:
                return bool(fresh)
            progress = bool(fresh)
        else:
            counts.update(item.route for item in self._queue.values() if not item.entry.shard.stop)
        for shard in shards:
            self._resume_deferred(shard, counts)
            if shard.upper:
                # The PEL snapshot can include a delivery that finishes XACK before the reply arrives.
                queued = {item.entry.id for item in self._queue.values() if item.entry.shard is shard}
                batch = await self._leases.pending(shard, room, RECLAIM_IDLE_MS)
                progress |= bool(batch)
                if queued:
                    batch = [entry for entry in batch if entry.id not in queued]
                room -= self._enqueue(batch, counts)
                if not room:
                    return True
        if not stop:
            fresh = await self._read_fresh([s.key for s in shards if not s.upper], room, False)
            self._enqueue(fresh, counts)
            progress |= bool(fresh)
        return progress

    async def _wait_for_input(self) -> None:
        # Only XREAD blocks. After waking, lease validation and XREADGROUP are atomic.
        self._signalled.clear()
        room = {stop: self._room(stop) for stop in (True, False)}
        streams: dict[KeyT, StreamIdT] = {
            s.key: s.last for s in self._leases.owned.values() if room[s.stop] > 0 and (not s.upper or s.stop)
        }
        delay = max(0.01, min(1.0, self._renew_at - time.monotonic(), RECLAIM_INTERVAL_SEC))
        if not streams:
            try:
                await asyncio.wait_for(self._changed.wait(), delay)
            except TimeoutError:
                return
            return
        changed = asyncio.create_task(self._changed.wait())
        read = asyncio.ensure_future(self._redis.xread(streams, count=1, block=int(delay * 1000)))
        try:
            done, _ = await asyncio.wait((changed, read), return_when=asyncio.FIRST_COMPLETED)
            if read in done:
                self._signalled.update(stream_text(k) for k, _ in read.result() or ())
                self._readable.update(
                    self._leases.owned[k].stop for k in self._signalled if k in self._leases.owned
                )
        finally:
            for task in (changed, read):
                task.cancel()
            await asyncio.gather(changed, read, return_exceptions=True)

    async def stop(self) -> None:
        self._stopped.set()
        self._changed.set()
        for task in tuple(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._queue.clear()
        try:
            await self._leases.balance(release=True)
        except (redis.RedisError, RedisClusterException, OSError) as exc:
            logger.warning("inbound_shard_release_failed error=%s", type(exc).__name__)

    def _budget(self, entry: Entry) -> _Backlog:
        # Ordinary commands and verification attempts cannot spend the fresh stop allowance.
        return self._fresh_stops if entry.shard.stop and not entry.reclaimed else self._backlog

    def _dispatch_ready(self) -> None:
        blocked: set[RouteKey] = set()
        for item in self._queue.values():
            key, command = item.route, item.command
            if not command and not item.admitted:
                if key in blocked:
                    continue
                blocked.add(key)
            if item.running or not item.entry.ready or self._stopped.is_set():
                continue
            budget = self._budget(item.entry)
            if not budget.admits(key, command=command):
                continue
            budget.take(key, command=command)
            item.running = True
            task = asyncio.create_task(self._dispatch(item))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _dispatch(self, item: _Delivery) -> None:
        entry = item.entry
        key = entry.shard.key, entry.id
        try:
            if await self._process(item) and self._queue.get(key) is item:
                del self._queue[key]
        except Exception:
            logger.exception("inbound_dispatch_failed")
        finally:
            if entry.shard.stop and self._queue.get(key) is item:
                # Verification-only retries have no ordering dependency on new stop commands.
                entry.shard.retry_stop = True
                del self._queue[key]
            item.running = False
            item.entry = replace(entry, ready=False)
            self._budget(entry).release(item.route, command=item.command)
            self._changed.set()

    async def _owns(self, entry: Entry) -> bool:
        shard = entry.shard
        owner, live = owner_key(shard.key), heartbeat_key(shard.token)
        self._checks[owner] = self._checks[live] = None
        if self._check is None:
            self._check = asyncio.create_task(self._read_owners())
        result = await asyncio.shield(self._check)
        return not self._stopped.is_set() and bool(result[live]) and result[owner] == shard.token

    async def _read_owners(self) -> dict[str, str]:
        # Only callers already waiting share the same MGET. Never cache a lease across I/O.
        keys, self._checks, self._check = list(self._checks), {}, None
        values = await self._redis.mget(keys)
        return dict(zip(keys, map(stream_text, values), strict=True))

    async def _process(self, item: _Delivery) -> bool:
        entry, event = item.entry, item.event
        stream, entry_id, token = entry.shard.key, entry.id, entry.shard.token
        if not await self._owns(entry):
            return False
        if event is None:
            _count("bad_payload")
            return await self._dead_letter(entry, "BAD_PAYLOAD: ValidationError")
        if event.tenant_id != self._pipeline.tenant_id:
            _count("tenant_mismatch")
            return await self._dead_letter(entry, "TENANT_MISMATCH")
        try:
            adapter = self._registry.get(event.channel)
        except UnknownChannelAdapterError:
            _count("unknown_channel")
            return await self._dead_letter(entry, f"UNKNOWN_CHANNEL: {event.channel}")

        def admitted() -> None:
            item.admitted = True
            self._changed.set()

        try:
            accepted = await self._pipeline.handle_stream_event(
                adapter, _envelope(event, adapter), reclaimed=entry.reclaimed,
                on_admitted=admitted, owns=lambda: self._owns(entry),
            )
        except Exception as exc:
            _count("handle_failed")
            reason = f"HANDLE_FAILED: {type(exc).__name__}"
        else:
            if accepted is None:
                _count("admission_pending")
                return False
            if accepted:
                return await self._ack(stream, entry_id, token)
            _count("not_accepted")
            reason = "NOT_ACCEPTED"
        attempts = await self._bump_attempts(stream, entry_id, token)
        logger.warning(
            "inbound_stream_handle_failed stream=%s entry=%s attempt=%s reason=%s",
            stream, entry_id, attempts, reason,
        )
        return attempts >= MAX_ATTEMPTS and await self._dead_letter(entry, reason)

    async def _bump_attempts(self, stream: str, entry_id: str, token: str) -> int:
        try:
            result = self._redis.eval(
                _RETRY,
                3,
                _attempts_key(stream, entry_id),
                owner_key(stream),
                heartbeat_key(token),
                str(ENTRY_ATTEMPTS_TTL_SEC),
                token,
            )
            return await cast(Awaitable[int], result)
        except (redis.RedisError, RedisClusterException, OSError) as exc:
            _count("attempts_failed")
            logger.warning(
                "inbound_stream_attempts_failed stream=%s entry=%s error=%s",
                stream, entry_id, type(exc).__name__,
            )
            return 0

    async def _ack(self, stream: str, entry_id: str, token: str) -> bool:
        try:
            result = self._redis.eval(
                _ACK, 4, stream, _attempts_key(stream, entry_id), owner_key(stream), heartbeat_key(token),
                token, INBOUND_GROUP, entry_id,
            )
            if await cast(Awaitable[int], result):
                return True
            else:
                _count("ack_missing")
                logger.warning("inbound_stream_ack_missing stream=%s entry=%s", stream, entry_id)
        except (redis.RedisError, RedisClusterException, OSError) as exc:
            _count("ack_failed")
            logger.warning(
                "inbound_stream_ack_failed stream=%s entry=%s error=%s",
                stream, entry_id, type(exc).__name__,
            )

        return False

    async def _dead_letter(self, entry: Entry, error: str) -> bool:
        stream, entry_id = entry.shard.key, entry.id
        if not await self._owns(entry):
            return False
        logger.error("inbound_stream_dead stream=%s entry=%s error=%s", stream, entry_id, error)
        try:
            record: dict[EncodableT, EncodableT] = dict(entry.fields.items())
            record.update(error=error, stream=stream, entry_id=entry_id)
            await self._redis.xadd(
                INBOUND_DEAD_STREAM, record,
                maxlen=DEAD_STREAM_MAXLEN,
                approximate=True,
            )
        except (redis.RedisError, RedisClusterException, OSError) as exc:
            _count("dead_letter_failed")
            logger.error(
                "inbound_dead_letter_failed stream=%s entry=%s error=%s",
                stream, entry_id, type(exc).__name__,
            )
            return False
        return await self._ack(stream, entry_id, entry.shard.token)

    async def _trim_due(self) -> None:
        """按时间窗口裁剪已投递历史；不越过 last-delivered-id 与最早 pending。"""
        now = asyncio.get_running_loop().time()
        if now - self._last_trim < self._trim_interval_sec:
            return
        self._last_trim = now
        for key in self._leases.owned:
            try:
                await self._trim_stream(key)
            except (redis.RedisError, RedisClusterException, OSError) as exc:
                logger.warning(
                    "inbound_stream_trim_failed stream=%s error=%s",
                    key,
                    type(exc).__name__,
                )

    async def _trim_stream(self, key: str) -> None:
        groups = await self._redis.xinfo_groups(key)
        last_delivered = "0-0"
        for group in groups or ():
            if stream_text(group.get("name")) == INBOUND_GROUP:
                last_delivered = stream_text(group.get("last-delivered-id")) or "0-0"
                break
        else:
            return
        if _stream_id_le(last_delivered, "0-0"):
            return
        pending = await self._redis.xpending(key, INBOUND_GROUP)
        pending_min = ""
        if isinstance(pending, Mapping) and pending.get("min"):
            pending_min = stream_text(pending.get("min"))
        # 上限：有 pending 时停在 pending 之前；否则可以裁到 last-delivered 的后继。
        limit = pending_min or _stream_id_next(last_delivered)
        time_cutoff = f"{int(time.time() * 1000) - self._retention_ms}-0"
        cutoff = time_cutoff if stream_id_less(time_cutoff, limit) else limit
        if _stream_id_le(cutoff, "0-0"):
            return
        await self._redis.xtrim(key, minid=cutoff, approximate=False)
        if await self._redis.xlen(key) >= self._stream_maxlen:
            metrics.inc_counter(
                "inbound_stream_backlog_overflow_total", 1, {},
                help="inbound streams at capacity after trimming acknowledged history",
            )
            logger.warning("inbound_stream_backlog_overflow stream=%s", key)

    def _stream_keys(self) -> tuple[str, ...]:
        return tuple(self._leases.streams)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stopped.wait(), timeout=seconds)
        except TimeoutError:
            return


def _envelope(event: InboundEvent, adapter: ChannelAdapter) -> ChannelEnvelope:
    """统一入站事实 → 管线认识的渠道信封；渠道身份由**适配器**给出（不猜）。"""
    return ChannelEnvelope(
        channel=adapter.name,
        bot_id=event.bot_id,
        external_user_id=event.external_user_id,
        external_conversation_id=event.external_conversation_id,
        message_id=event.external_message_id,
        received_at=event.received_at,
        text=event.text,
        attachments=list(event.attachments),
        attachment_failures=list(event.attachment_failures),
        unsupported_media=(
            cast(UnsupportedMedia, event.unsupported_media) if event.unsupported_media else None
        ),
        require_complete_attachments=event.require_complete_attachments,
    )


def _stream_id_le(left: str, right: str) -> bool:
    left_id, right_id = parse_stream_id(left), parse_stream_id(right)
    return left_id is not None and right_id is not None and left_id <= right_id


def _stream_id_next(value: str) -> str:
    parsed = parse_stream_id(value)
    if parsed is None:
        return value
    return f"{parsed[0]}-{parsed[1] + 1}"


def _count(reason: str) -> None:
    metrics.inc_counter(
        STREAM_FAILURES_METRIC, 1, {"reason": reason}, help="IM inbound stream failures"
    )


__all__ = ["INBOUND_GROUP", "InboundStreamConsumer"]
