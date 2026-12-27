"""入站持久化（Connector 与 Gateway Webhook 共用）：先写去重/崩溃标记，再 XADD `im.inbound`。

诚实边界（E-03/E-07）：

- Stream 是 **at-least-once**；消费端必须按 `external_message_id` 幂等。
- 收到消息后、XADD 前崩溃：标记停在 `RECEIVED`。平台**重投**时允许再次发布（最终一个 Run）；
  平台**不重投**时，启动扫描把过期标记置 `LOST` 并记 ERROR + 指标——不假装成功，也不补造 Run。
- `PUBLISHED` 的标记才表示"已经进过 Stream"；重复回调直接跳过。

本次实现刻意不用 Redis Stream consumer group 做入站去重：去重必须在 **XADD 之前**发生，
否则重复回调已经变成两条 Stream 记录，消费端只能靠 Runtime 幂等兜底；入口标记把窗口前移。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import cast

from muad_contracts.im import (
    INBOUND_GROUP,
    STOP_RETENTION_SEC,
    InboundEvent,
    inbound_dedupe_key,
    inbound_stream_key,
)
from muad_logging import get_logger
from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster

logger = get_logger(__name__)

STATE_RECEIVED = "RECEIVED"
STATE_PUBLISHED = "PUBLISHED"
STATE_LOST = "LOST"
DEDUPE_TTL_SEC = STOP_RETENTION_SEC
SWEEP_SCAN_LIMIT = 10_000

# Trim only the delivered prefix. No group means every entry is unread.
_APPEND = """
local key, group, cap = KEYS[1], ARGV[1], tonumber(ARGV[2])
if redis.call('XLEN', key) >= cap then
    for _, info in ipairs(redis.call('XINFO', 'GROUPS', key)) do
        local meta = {}
        for i = 1, #info, 2 do meta[info[i]] = info[i+1] end
        if meta.name == group then
            local pending = redis.call('XPENDING', key, group)
            local limit = pending[2]
            if not limit then
                local ms, seq = string.match(meta['last-delivered-id'], '^(%d+)%-(%d+)$')
                limit = ms .. '-' .. (tonumber(seq) + 1)
            end
            redis.call('XTRIM', key, 'MINID', limit)
            break
        end
    end
    if redis.call('XLEN', key) >= cap then return redis.error_reply('INBOUND_FULL') end
end
return redis.call('XADD', key, '*', unpack(ARGV, 3))
"""

_MARK_LOST = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'XX', 'KEEPTTL')
return 1
"""


class PublishOutcome(StrEnum):
    PUBLISHED = "PUBLISHED"
    DUPLICATE = "DUPLICATE"


class InboundLeaseLost(RuntimeError):
    """The connector no longer owns this inbound attempt."""


@dataclass(frozen=True, slots=True)
class SweepResult:
    scanned: int
    lost: int


class InboundPublisher:
    def __init__(
        self,
        redis: Redis | RedisCluster,
        *,
        shards: int,
        stream_maxlen: int,
        lost_after_sec: int,
        pause_before_xadd_sec: float = 0.0,
    ) -> None:
        if shards < 1:
            raise ValueError("shards must be positive")
        if stream_maxlen < 1:
            raise ValueError("stream_maxlen must be positive")
        if lost_after_sec < 1:
            raise ValueError("lost_after_sec must be positive")
        self._redis = redis
        self._shards = shards
        self._maxlen = stream_maxlen
        self._lost_after_sec = lost_after_sec
        self._pause = pause_before_xadd_sec

    async def publish(
        self,
        event: InboundEvent,
        *,
        dedupe_id: str | None = None,
        dedupe_ids: Sequence[str] | None = None,
        lease_valid: Callable[[], bool] | None = None,
    ) -> PublishOutcome:
        """发布一条入站事实；支持一次标记多个成员身份。

        Webhook 提供方的重试身份是 **event_id**（同一条消息可能被不同 event 包装），
        Connector 的重试身份是平台 `message_id`：两者都在 **XADD 之前**收敛，Stream 里
        因此不会出现同一次重试的第二条记录。批次合并时传 `dedupe_ids`，任一成员重投
        都会看到同一条 `PUBLISHED` 标记。
        """
        if lease_valid is not None and not lease_valid():
            raise InboundLeaseLost
        identities = tuple(dict.fromkeys(dedupe_ids or ((dedupe_id or event.external_message_id),)))
        keys = [
            inbound_dedupe_key(event.tenant_id, event.bot_id, identity)
            for identity in identities
        ]
        for key in keys:
            published = await self._begin(key)
            if lease_valid is not None and not lease_valid():
                raise InboundLeaseLost
            if published is not None:
                await self._mark_published(keys, published)
                return PublishOutcome.DUPLICATE
        if self._pause > 0:
            # 确定性故障注入：测试在标记写入后、XADD 前 kill 进程（生产默认 0）。
            await asyncio.sleep(self._pause)
            if lease_valid is not None and not lease_valid():
                raise InboundLeaseLost
        # XADD 发出后结果可能未知，已收到确认时仍按原身份补齐去重标记。
        published = await self._xadd(event)
        await self._mark_published(keys, published)
        return PublishOutcome.PUBLISHED

    async def _xadd(self, event: InboundEvent) -> str:
        stream = inbound_stream_key(event, shards=self._shards)
        result = self._redis.eval(
            _APPEND, 1, stream, INBOUND_GROUP, str(self._maxlen),
            "event_id", str(event.event_id), "channel", event.channel, "tenant_id", event.tenant_id,
            "bot_id", event.bot_id, "external_message_id", event.external_message_id,
            "event", event.model_dump_json(),
        )
        entry_id = await cast(Awaitable[str | bytes], result)
        return f"{STATE_PUBLISHED}:{_text(entry_id)}"

    async def _mark_published(self, keys: Sequence[str], published: str) -> None:
        if len(keys) == 1:
            await self._redis.set(keys[0], published, ex=DEDUPE_TTL_SEC)
        else:
            pipe = self._redis.pipeline(transaction=False)
            for key in keys:
                pipe.set(key, published, ex=DEDUPE_TTL_SEC)
            await pipe.execute()

    async def is_published(self, *, tenant_id: str, bot_id: str, message_id: str) -> bool:
        """只读判断某成员是否已经发布；Redis 故障沿用现有失败语义，由调用方降级。"""
        key = inbound_dedupe_key(tenant_id, bot_id, message_id)
        return _text(await self._redis.get(key)).startswith(f"{STATE_PUBLISHED}:")

    async def _begin(self, key: str) -> str | None:
        """写/读入口标记；返回是否继续发布。

        - 已有 `PUBLISHED` ⇒ 重复回调，跳过；
        - 已有 `RECEIVED`/`LOST` ⇒ 上次发布未完成/已判丢失，本次重投继续发布（at-least-once）；
        - 没有标记 ⇒ `SET NX` 抢占；抢占失败重新读一次，按上面规则裁决。
        """
        now = time.time()
        if await self._redis.set(
            key, f"{STATE_RECEIVED}:{now}", nx=True, ex=DEDUPE_TTL_SEC
        ):
            return None
        current = _text(await self._redis.get(key))
        if current.startswith(f"{STATE_PUBLISHED}:"):
            return current
        if current.startswith(STATE_RECEIVED) or current.startswith(STATE_LOST):
            return None
        # 值不可识别（损坏/被外部改写）：不静默覆盖，交给调用方显式失败。
        raise ValueError(f"inbound dedupe state is corrupt: {key}")

    async def sweep_lost(self) -> SweepResult:
        """启动扫描：把超时仍停在 `RECEIVED` 的入站标记显式判 LOST。"""
        cutoff = time.time() - self._lost_after_sec
        scanned = 0
        lost = 0
        async for raw_key in self._redis.scan_iter(
            match="muad:connector:inbound:*", count=500
        ):
            scanned += 1
            if scanned > SWEEP_SCAN_LIMIT:
                logger.warning("connector_inbound_sweep_truncated scanned=%s", scanned)
                break
            key = _text(raw_key)
            value = _text(await self._redis.get(key))
            if not value.startswith(f"{STATE_RECEIVED}:"):
                continue
            try:
                received_at = float(value.split(":", 1)[1])
            except (IndexError, ValueError):
                continue
            if received_at > cutoff:
                continue
            # Another owner may have published or the marker may have expired since GET.
            marked = await cast(
                Awaitable[int], self._redis.eval(_MARK_LOST, 1, key, value, f"{STATE_LOST}:{time.time()}")
            )
            if not marked:
                continue
            lost += 1
            logger.error(
                "connector_inbound_lost key=%s received_at=%.0f threshold_sec=%s",
                key,
                received_at,
                self._lost_after_sec,
            )
        return SweepResult(scanned=scanned, lost=lost)


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)
