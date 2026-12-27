"""跨 Connector 副本的回复目标存储（design §3.3.1 `muad:im:reply:*`）。

为什么必须外置：reply_ref（企微 `req_id`）只在 Connector 的内存里时，owner 崩溃/接管后新
owner 会把它当成"没有会话上下文"→ 主动发送。那是合法降级，但**能在 TTL 内继续会话内回复**
时不该无谓降级。把 message/run/route/stream 四类目标放进 Redis 后，接管者可以继续用原回调；
超过 TTL 才降级，并且降级是**显式**的（调用方据 `ReplyTarget is None` 决定）。

原回调记录保存不透明的 reply_ref、epoch 和过期时刻。已打开的企微流还保留最近确认送达的正文，
用于到期提示收尾。频道取件凭据不进入此存储。
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast

from muad_contracts import DeliveryPart
from muad_contracts.im import DeliveryCommand, reply_handoff_index_key
from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster


class RedisScript(Protocol):
    def __call__(
        self, *, keys: list[str], args: list[str]
    ) -> Awaitable[object]: ...


def register_redis_script(redis: Redis | RedisCluster, source: str) -> RedisScript:
    """Register a Lua script once; EVALSHA is used with SCRIPT LOAD fallback."""
    # redis-py's RedisCluster stub reuses Redis.register_script's self type.
    return cast(RedisScript, cast(Any, redis).register_script(source))


async def run_redis_script(
    script: RedisScript, *, keys: list[str], args: list[str]
) -> int:
    result = await script(keys=keys, args=args)
    if isinstance(result, bool):
        return int(result)
    if isinstance(result, (int, bytes, str)):
        return int(result)
    raise TypeError(f"redis script returned unexpected result: {type(result).__name__}")


DEFAULT_MESSAGE_TTL_SEC = 3600
DEFAULT_RUN_TTL_SEC = 3600
DEFAULT_STREAM_TTL_SEC = 3600
#: 逻辑投递键（终态）回执的保留期：与 Gateway 的 delivery dedupe 同口径（7 天）。
DEFAULT_DELIVERY_TTL_SEC = 604800
#: 意图（派发中）的存活期；失去续租或进程崩溃后由它判定原执行者失效。
DEFAULT_DELIVERY_INTENT_TTL_SEC = 300

# Claim a fresh delivery intent. Without expected identity only an absent record is claimed;
# with expected identity a validated retryable FAILED record is CAS-replaced atomically.
_START_DELIVERY_ATTEMPT = """
local expected_epoch = ARGV[6]
local expected_command = ARGV[7]
local exists = redis.call('EXISTS', KEYS[1])
if expected_epoch == '' then
  if exists == 1 then
    return 0
  end
else
  if exists == 0 then
    return 0
  end
  local phase = redis.call('HGET', KEYS[1], 'phase')
  local status = redis.call('HGET', KEYS[1], 'status')
  local blocking = redis.call('HGET', KEYS[1], 'blocking')
  local dispatched = redis.call('HGET', KEYS[1], 'dispatched')
  local epoch = redis.call('HGET', KEYS[1], 'delivery_epoch')
  local command = redis.call('HGET', KEYS[1], 'delivery_command_id')
  if (phase ~= 'final' and phase ~= 'aborted')
      or status ~= 'FAILED' or blocking ~= '0' then
    return 0
  end
  if epoch ~= expected_epoch or command ~= expected_command
      or redis.call('HGET', KEYS[1], 'ordered_fingerprint') ~= ARGV[9] then
    return 0
  end
  local cur_epoch = tonumber(epoch)
  local new_epoch = tonumber(ARGV[2])
  if cur_epoch == nil or new_epoch == nil then
    return 0
  end
  if command == ARGV[3] then
    if phase ~= 'aborted' or dispatched ~= '0' or cur_epoch ~= new_epoch then
      return 0
    end
  elseif not (cur_epoch < new_epoch or (cur_epoch == 0 and new_epoch == 0)) then
    return 0
  end
  redis.call('DEL', KEYS[1])
end
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('HSET', KEYS[1],
  'phase', 'intent',
  'ordered_fingerprint', ARGV[9],
  'delivery_epoch', ARGV[2],
  'delivery_owner', ARGV[1],
  'delivery_command_id', ARGV[3],
  'status', 'UNKNOWN',
  'bot_lease_epoch', ARGV[8],
  'intent_deadline_ms', tostring(now_ms + tonumber(ARGV[4]) * 1000))
redis.call('EXPIRE', KEYS[1], ARGV[5])
return 1
"""

# Extend only a still-live intent owned by this attempt; an expired intent never resurrects.
_RENEW_DELIVERY_INTENT = """
if redis.call('HGET', KEYS[1], 'ordered_fingerprint') ~= ARGV[4] then return 0 end
if redis.call('HGET', KEYS[1], 'phase') ~= 'intent'
    or redis.call('HGET', KEYS[1], 'delivery_owner') ~= ARGV[1]
    or redis.call('HGET', KEYS[1], 'delivery_epoch') ~= ARGV[2] then
  return 0
end
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local deadline = tonumber(redis.call('HGET', KEYS[1], 'intent_deadline_ms') or '0')
if deadline <= now_ms then
  return 0
end
redis.call('HSET', KEYS[1], 'intent_deadline_ms', tostring(now_ms + tonumber(ARGV[3]) * 1000))
return 1
"""

# Finish only our own open intent; an identical final replay is a no-op success.
_FINISH_DELIVERY_ATTEMPT = """
if redis.call('HGET', KEYS[1], 'ordered_fingerprint') ~= ARGV[11] then return 0 end
local phase = redis.call('HGET', KEYS[1], 'phase')
local status = redis.call('HGET', KEYS[1], 'status')
local epoch = redis.call('HGET', KEYS[1], 'delivery_epoch') or ''
local owner = redis.call('HGET', KEYS[1], 'delivery_owner') or ''
if phase ~= 'intent' then
  if phase == 'final' and epoch == ARGV[2] and owner == ARGV[1] and status == ARGV[3] then
    return 1
  end
  return 0
end
if owner ~= ARGV[1] or epoch ~= ARGV[2] then
  return 0
end
redis.call('HSET', KEYS[1],
  'phase', 'final',
  'status', ARGV[3],
  'code', ARGV[4],
  'detail', ARGV[5],
  'fallback_url', ARGV[6],
  'parts', ARGV[7],
  'blocking', ARGV[9],
  'dispatched', ARGV[10],
  'route_key', ARGV[12])
redis.call('HDEL', KEYS[1], 'intent_deadline_ms')
redis.call('EXPIRE', KEYS[1], ARGV[8])
return 1
"""

# End our own open intent with proof that nothing user-visible was dispatched. The record is
# retained so the observed epoch and command identity keep fencing older commands.
_ABORT_DELIVERY_ATTEMPT = """
if redis.call('HGET', KEYS[1], 'ordered_fingerprint') ~= ARGV[6] then return 0 end
if redis.call('HGET', KEYS[1], 'phase') ~= 'intent'
    or redis.call('HGET', KEYS[1], 'delivery_owner') ~= ARGV[1]
    or redis.call('HGET', KEYS[1], 'delivery_epoch') ~= ARGV[2] then
  return 0
end
redis.call('HSET', KEYS[1],
  'phase', 'aborted',
  'status', 'FAILED',
  'code', ARGV[3],
  'detail', ARGV[4],
  'fallback_url', '',
  'parts', '[]',
  'blocking', '0',
  'dispatched', '0')
redis.call('HDEL', KEYS[1], 'intent_deadline_ms')
redis.call('EXPIRE', KEYS[1], ARGV[5])
return 1
"""

# Keep the original target after a stream has started, including on redelivery.
_REMEMBER_MESSAGE = """
if tonumber(redis.call('HGET', KEYS[1], 'epoch') or 0) > tonumber(ARGV[2]) then return -1 end
if redis.call('HEXISTS', KEYS[1], 'stream_started_ms') == 1
    or redis.call('HEXISTS', KEYS[1], 'finished') == 1
    or redis.call('HEXISTS', KEYS[1], 'reply_unavailable') == 1 then
    return 0
end
redis.call('HSET', KEYS[1], 'reply_ref', ARGV[1], 'epoch', ARGV[2],
    'expires_at', ARGV[3], 'ttl_sec', ARGV[4])
redis.call('EXPIRE', KEYS[1], ARGV[4])
return 1
"""

# Targets can be in separate cluster slots. Fence each write against a newer owner.
_REMEMBER_TARGET = """
if tonumber(redis.call('HGET', KEYS[1], 'epoch') or 0) > tonumber(ARGV[1]) then return 0 end
redis.call('HSET', KEYS[1], 'epoch', ARGV[1], 'expires_at', ARGV[2], 'ttl_sec', ARGV[3], ARGV[4], ARGV[5])
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 1
"""

# Fence late frames independently of final delivery when the reply target is gone.
_MARK_REPLY_UNAVAILABLE = """
redis.call('HSET', KEYS[1], 'reply_unavailable', '1')
if redis.call('TTL', KEYS[1]) < 0 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return 1
"""

# Record the earliest attempt before the remote side effect. Redis TIME keeps
# the deadline anchored when the owner or its local clock changes.
_START_STREAM_WINDOW = """
if redis.call('HGET', KEYS[1], 'reply_ref') ~= ARGV[1]
    or redis.call('HGET', KEYS[1], 'epoch') ~= ARGV[2]
    or redis.call('HEXISTS', KEYS[1], 'reply_unavailable') == 1
    or redis.call('HEXISTS', KEYS[1], 'finished') == 1 then
    return 0
end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local expires = tonumber(redis.call('HGET', KEYS[1], 'expires_at') or '0') * 1000
if expires <= now then return 0 end
local existing = redis.call('HGET', KEYS[1], 'stream_started_ms')
if existing then
    local deadline = tonumber(redis.call('HGET', KEYS[1], 'stream_deadline_ms') or '0')
    if deadline <= now then return 0 end
    return tonumber(existing)
end
local deadline = now + tonumber(ARGV[3]) * 1000
local retention = math.max(expires, deadline + tonumber(ARGV[4]) * 1000)
redis.call('HSET', KEYS[1], 'stream_started_ms', now, 'stream_deadline_ms', deadline,
    'expires_at', string.format('%.3f', retention / 1000))
redis.call('PEXPIREAT', KEYS[1], math.floor(retention))
return now
"""

_ACK_STREAM_WINDOW = """
if redis.call('HGET', KEYS[1], 'stream_started_ms') ~= ARGV[1]
    or redis.call('HGET', KEYS[1], 'epoch') ~= ARGV[2] then return 0 end
if redis.call('HEXISTS', KEYS[1], 'stream_acknowledged') == 0 then
    redis.call('HSET', KEYS[1], 'stream_acknowledged', '1')
end
if ARGV[3] ~= (redis.call('HGET', KEYS[1], 'displayed_body') or '') then
    redis.call('HSET', KEYS[1], 'displayed_body', ARGV[3])
end
if redis.call('HEXISTS', KEYS[1], 'handoff_binding') == 1
    and redis.call('HEXISTS', KEYS[1], 'handoff_indexed') == 0 then
    return tonumber(ARGV[1])
end
return 0
"""

_BIND_HANDOFF = """
if redis.call('HGET', KEYS[1], 'epoch') ~= ARGV[1]
    or redis.call('HEXISTS', KEYS[1], 'finished') == 1 then
    return 0
end
redis.call('HSETNX', KEYS[1], 'handoff_binding', ARGV[2])
if redis.call('HEXISTS', KEYS[1], 'stream_acknowledged') == 1
    and redis.call('HEXISTS', KEYS[1], 'handoff_indexed') == 0 then
    return tonumber(redis.call('HGET', KEYS[1], 'stream_started_ms'))
end
return 0
"""

_SET_HANDOFF_INDEXED = """
if redis.call('HGET', KEYS[1], 'stream_started_ms') == ARGV[1] then
    return redis.call('HSET', KEYS[1], 'handoff_indexed', '1')
end
return 0
"""

_RESERVE_HANDOFF = """
if redis.call('HGET', KEYS[1], 'epoch') ~= ARGV[1]
    or redis.call('HEXISTS', KEYS[1], 'finished') == 1
    or redis.call('HEXISTS', KEYS[1], 'handoff_state') == 1
    or redis.call('HEXISTS', KEYS[1], 'stream_acknowledged') == 0 then
    return 0
end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local left = tonumber(redis.call('HGET', KEYS[1], 'stream_deadline_ms') or '0') - now
if left <= 0 then return 0 end
redis.call('HSET', KEYS[1], 'handoff_state', 'pending')
return left
"""

_SETTLE_HANDOFF = """
if redis.call('HGET', KEYS[1], 'epoch') ~= ARGV[1]
    or redis.call('HGET', KEYS[1], 'handoff_state') ~= 'pending' then
    return 0
end
return redis.call('HSET', KEYS[1], 'handoff_state', ARGV[2])
"""


@dataclass(frozen=True, slots=True)
class ReplyTarget:
    """一个仍然可用的会话内回复目标。"""

    reply_ref: str
    epoch: int
    expires_at: float
    ttl_sec: int = DEFAULT_MESSAGE_TTL_SEC


@dataclass(frozen=True, slots=True)
class ReplyHandoff:
    command: DeliveryCommand
    displayed_body: str
    epoch: int


def _now() -> float:
    return time.time()


def _should_renew(stored_ttl: int, stored_expires: float, now: float) -> bool:
    """只在剩余 TTL 低于一半（或旧记录缺 TTL）时续期，避免每个 delta 都写 Redis。"""
    if stored_ttl <= 0 or stored_expires <= 0:
        return True
    return stored_expires - now <= stored_ttl / 2


def delivery_blocks_retry(status: str, parts: Sequence[DeliveryPart]) -> bool:
    blocking = {"DELIVERED", "DEGRADED", "UNKNOWN"}
    return status in blocking or any(part.status in blocking for part in parts)


class ReplyStore:
    def __init__(
        self,
        redis: Redis | RedisCluster,
        *,
        message_ttl_sec: int = DEFAULT_MESSAGE_TTL_SEC,
        run_ttl_sec: int = DEFAULT_RUN_TTL_SEC,
        stream_ttl_sec: int = DEFAULT_STREAM_TTL_SEC,
    ) -> None:
        if min(message_ttl_sec, run_ttl_sec, stream_ttl_sec) < 1:
            raise ValueError("reply TTLs must be positive")
        self._redis = redis
        self._message_ttl = message_ttl_sec
        self._run_ttl = run_ttl_sec
        self._stream_ttl = stream_ttl_sec
        self._start_delivery_script = register_redis_script(redis, _START_DELIVERY_ATTEMPT)
        self._renew_delivery_script = register_redis_script(redis, _RENEW_DELIVERY_INTENT)
        self._finish_delivery_script = register_redis_script(redis, _FINISH_DELIVERY_ATTEMPT)
        self._abort_delivery_script = register_redis_script(redis, _ABORT_DELIVERY_ATTEMPT)

    # ---- keys -----------------------------------------------------------------
    @staticmethod
    def message_key(tenant_id: str, bot_id: str, message_id: str) -> str:
        return f"muad:im:reply:message:{tenant_id}:{bot_id}:{message_id}"

    @staticmethod
    def run_key(tenant_id: str, run_id: str) -> str:
        return f"muad:im:reply:run:{tenant_id}:{run_id}"

    @staticmethod
    def route_key(
        tenant_id: str,
        bot_id: str,
        external_user_id: str,
        external_conversation_id: str | None,
    ) -> str:
        return (
            "muad:im:reply:route:"
            f"{tenant_id}:{bot_id}:{external_user_id}:{external_conversation_id or ''}"
        )

    @staticmethod
    def stream_key(tenant_id: str, run_id: str) -> str:
        return f"muad:im:reply:stream:{tenant_id}:{run_id}"

    @staticmethod
    def ref_key(tenant_id: str, bot_id: str, reply_ref: str) -> str:
        return f"muad:im:reply:ref:{tenant_id}:{bot_id}:{reply_ref}"

    # ---- writes ---------------------------------------------------------------
    async def remember_message(
        self,
        *,
        tenant_id: str,
        bot_id: str,
        message_id: str,
        reply_ref: str | None,
        epoch: int,
        ttl_sec: int | None = None,
        external_user_id: str | None = None,
        external_conversation_id: str | None = None,
    ) -> None:
        if not reply_ref:
            return
        effective = ttl_sec or self._message_ttl
        expires_at = _now() + effective
        stored = await self._eval(
            _REMEMBER_MESSAGE, self.message_key(tenant_id, bot_id, message_id),
            reply_ref, epoch, expires_at, effective,
        )
        if stored < 0 or (not stored and external_user_id is None):
            return
        # The reverse lookup depends on message admission. Send it and the route together.
        args = (str(epoch), str(expires_at), str(effective))
        async with self._redis.pipeline(transaction=False) as pipe:
            if stored:
                key = self.ref_key(tenant_id, bot_id, reply_ref)
                pipe.execute_command("EVAL", _REMEMBER_TARGET, 1, key, *args, "message_id", message_id)
            if external_user_id is not None:
                key = self.route_key(tenant_id, bot_id, external_user_id, external_conversation_id)
                pipe.execute_command("EVAL", _REMEMBER_TARGET, 1, key, *args, "reply_ref", reply_ref)
            await pipe.execute()

    async def mark_reply_unavailable(self, *, tenant_id: str, bot_id: str, message_id: str) -> None:
        await self._eval(
            _MARK_REPLY_UNAVAILABLE, self.message_key(tenant_id, bot_id, message_id),
            self._message_ttl,
        )

    async def _eval(self, script: str, key: str, *args: str | int | float) -> int:
        result = await cast(Awaitable[Any], self._redis.eval(script, 1, key, *(str(arg) for arg in args)))
        return int(result)

    async def start_stream_window(
        self, *, tenant_id: str, bot_id: str, message_id: str,
        reply_ref: str, epoch: int, window_sec: int,
    ) -> int | None:
        started = await self._eval(
            _START_STREAM_WINDOW, self.message_key(tenant_id, bot_id, message_id),
            reply_ref, epoch, window_sec, self._stream_ttl,
        )
        return started or None

    async def acknowledge_stream(
        self, *, tenant_id: str, bot_id: str, message_id: str, started_ms: int, epoch: int,
        body: str = "",
    ) -> int:
        return await self._eval(
            _ACK_STREAM_WINDOW, self.message_key(tenant_id, bot_id, message_id),
            started_ms, epoch, body,
        )

    async def bind_handoff(self, command: DeliveryCommand, epoch: int) -> int:
        if command.message_id is None:
            return 0
        return await self._eval(
            _BIND_HANDOFF, self.message_key(command.tenant_id, command.bot_id, command.message_id),
            epoch, command.model_dump_json(),
        )

    async def index_handoff(
        self, *, tenant_id: str, bot_id: str, message_id: str, started_ms: int, due_ms: int,
    ) -> None:
        await self._redis.zadd(reply_handoff_index_key(tenant_id, bot_id), {message_id: due_ms}, nx=True)
        await self._eval(_SET_HANDOFF_INDEXED, self.message_key(tenant_id, bot_id, message_id), started_ms)

    async def due_handoffs(
        self, tenant_id: str, bot_id: str, *, now_ms: int, limit: int,
    ) -> tuple[str, ...]:
        entries = await self._redis.zrangebyscore(
            reply_handoff_index_key(tenant_id, bot_id), "-inf", now_ms, start=0, num=limit,
        )
        return tuple(_text(entry) for entry in entries)

    async def server_time_ms(self) -> int:
        seconds, micros = await self._redis.time()
        return int(seconds) * 1000 + int(micros) // 1000

    async def forget_handoff(self, tenant_id: str, bot_id: str, message_id: str) -> None:
        await self._redis.zrem(reply_handoff_index_key(tenant_id, bot_id), message_id)

    async def load_handoff(self, tenant_id: str, bot_id: str, message_id: str) -> ReplyHandoff | None:
        raw = await cast(
            Awaitable[Any], self._redis.hgetall(self.message_key(tenant_id, bot_id, message_id)),
        )
        data = {_text(key): _text(value) for key, value in raw.items()}
        binding = data.get("handoff_binding")
        if (
            not binding or not data.get("stream_acknowledged") or data.get("finished")
            or data.get("handoff_state")
            or _float(data.get("expires_at")) <= (await self.server_time_ms()) / 1000
        ):
            return None
        command = DeliveryCommand.model_validate_json(binding)
        if (command.tenant_id, command.bot_id, command.message_id) != (tenant_id, bot_id, message_id):
            raise ValueError("reply handoff target mismatch")
        return ReplyHandoff(command, data.get("displayed_body", ""), _int(data.get("epoch")))

    async def reserve_handoff(self, command: DeliveryCommand, epoch: int) -> int:
        if command.message_id is None:
            return 0
        return await self._eval(
            _RESERVE_HANDOFF, self.message_key(command.tenant_id, command.bot_id, command.message_id), epoch,
        )

    async def settle_handoff(
        self, command: DeliveryCommand, epoch: int, outcome: Literal["closed", "rejected", "unknown"],
    ) -> None:
        if command.message_id:
            await self._eval(
                _SETTLE_HANDOFF, self.message_key(command.tenant_id, command.bot_id, command.message_id),
                epoch, outcome,
            )

    async def mark_finished(
        self, *, tenant_id: str, bot_id: str, message_id: str,
        question: bool = False, ttl_sec: int | None = None,
    ) -> None:
        """终态已收尾该消息的流：迟到的 delta/status 必须被拒绝，不能重新打开气泡。"""
        key = self.message_key(tenant_id, bot_id, message_id)
        raw_ttl = await cast(Awaitable[Any], self._redis.hget(key, "ttl_sec"))
        effective = ttl_sec or _int(raw_ttl) or self._message_ttl
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hset(
                key,
                mapping={
                    "finished": "question" if question else "terminal",
                    "expires_at": _now() + effective,
                    "ttl_sec": effective,
                },
            )
            pipe.expire(key, effective)
            await pipe.execute()

    async def handoff_state(self, *, tenant_id: str, bot_id: str, message_id: str) -> str:
        raw = await cast(
            Awaitable[Any],
            self._redis.hget(self.message_key(tenant_id, bot_id, message_id), "handoff_state"),
        )
        return _text(raw) if raw is not None else ""

    async def finished_kind(self, *, tenant_id: str, bot_id: str, message_id: str) -> str | None:
        value = await cast(
            Awaitable[Any],
            self._redis.hget(self.message_key(tenant_id, bot_id, message_id), "finished"),
        )
        return _text(value) if value is not None else None

    @staticmethod
    def delivery_key(
        tenant_id: str, delivery_key: str, target_key: str | None = None
    ) -> str:
        """投递回执键：同一逻辑投递键对**不同目标**必须各自仲裁。

        单个 key 同时承载占位、续租、释放与确认；Hash tag 让所有操作落在同一 Redis Cluster slot。
        """
        identity = f"{tenant_id}:{delivery_key}"
        if target_key is not None:
            identity = f"{identity}:{target_key}"
        return f"muad:im:delivery:{{{identity}}}"

    async def delivery_receipt(
        self, *, tenant_id: str, delivery_key: str, target_key: str | None = None
    ) -> dict[str, Any] | None:
        raw = await cast(
            Awaitable[Any],
            self._redis.hgetall(
                self.delivery_key(tenant_id, delivery_key, target_key)
            ),
        )
        if not raw:
            return None
        return {_text(key): _text(value) for key, value in raw.items()}

    async def start_delivery_attempt(
        self,
        *,
        tenant_id: str,
        delivery_key: str,
        target_key: str | None = None,
        owner: str,
        fingerprint: str,
        delivery_epoch: int,
        command_id: str,
        bot_lease_epoch: int,
        expected_epoch: str | None = None,
        expected_command_id: str | None = None,
        receipt_ttl_sec: int = DEFAULT_DELIVERY_TTL_SEC,
        intent_ttl_sec: int = DEFAULT_DELIVERY_INTENT_TTL_SEC,
    ) -> bool:
        """Claim an absent identity, or CAS-replace a validated retryable record."""
        key = self.delivery_key(tenant_id, delivery_key, target_key)
        return await run_redis_script(
            self._start_delivery_script,
            keys=[key],
            args=[
                owner,
                str(delivery_epoch),
                str(command_id),
                str(intent_ttl_sec),
                str(receipt_ttl_sec),
                expected_epoch or "",
                expected_command_id or "",
                str(bot_lease_epoch),
                fingerprint,
            ],
        ) == 1

    async def renew_delivery_intent(
        self,
        *,
        tenant_id: str,
        delivery_key: str,
        target_key: str | None = None,
        owner: str,
        fingerprint: str,
        delivery_epoch: int,
        intent_ttl_sec: int = DEFAULT_DELIVERY_INTENT_TTL_SEC,
    ) -> bool:
        key = self.delivery_key(tenant_id, delivery_key, target_key)
        return await run_redis_script(
            self._renew_delivery_script,
            keys=[key],
            args=[owner, str(delivery_epoch), str(intent_ttl_sec), fingerprint],
        ) == 1

    async def finish_delivery_attempt(
        self,
        *,
        tenant_id: str,
        delivery_key: str,
        target_key: str | None = None,
        owner: str,
        fingerprint: str,
        delivery_epoch: int,
        status: str,
        code: str = "",
        detail: str = "",
        fallback_url: str | None = None,
        route_key: str = "",
        parts: Sequence[DeliveryPart] = (),
        dispatched: bool,
        receipt_ttl_sec: int = DEFAULT_DELIVERY_TTL_SEC,
    ) -> bool:
        """Finish our own open intent; an identical final replay is a no-op success."""
        key = self.delivery_key(tenant_id, delivery_key, target_key)
        parts_json = json.dumps(
            [part.model_dump(mode="json") for part in parts],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        blocking = delivery_blocks_retry(status, parts)
        return await run_redis_script(
            self._finish_delivery_script,
            keys=[key],
            args=[
                owner,
                str(delivery_epoch),
                status,
                code,
                detail,
                fallback_url or "",
                parts_json,
                str(receipt_ttl_sec),
                "1" if blocking else "0",
                "1" if dispatched else "0",
                fingerprint,
                route_key,
            ],
        ) == 1

    async def abort_delivery_attempt(
        self,
        *,
        tenant_id: str,
        delivery_key: str,
        target_key: str | None = None,
        owner: str,
        fingerprint: str,
        delivery_epoch: int,
        code: str = "",
        detail: str = "",
        receipt_ttl_sec: int = DEFAULT_DELIVERY_TTL_SEC,
    ) -> bool:
        """End our own open intent with proof that nothing user-visible was dispatched."""
        key = self.delivery_key(tenant_id, delivery_key, target_key)
        return await run_redis_script(
            self._abort_delivery_script,
            keys=[key],
            args=[owner, str(delivery_epoch), code, detail, str(receipt_ttl_sec), fingerprint],
        ) == 1

    async def bind_run(
        self,
        *,
        tenant_id: str,
        run_id: str,
        reply_ref: str | None,
        epoch: int,
        bot_id: str,
        external_user_id: str,
        external_conversation_id: str | None,
        ttl_sec: int | None = None,
    ) -> None:
        if not reply_ref:
            return
        effective = ttl_sec or self._run_ttl
        key = self.run_key(tenant_id, run_id)
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hset(
                key,
                mapping={
                    "reply_target": reply_ref,
                    "epoch": epoch,
                    "bot_id": bot_id,
                    "external_user_id": external_user_id,
                    "external_conversation_id": external_conversation_id or "",
                    "expires_at": _now() + effective,
                    "ttl_sec": effective,
                },
            )
            pipe.expire(key, effective)
            await pipe.execute()

    async def remember_stream(
        self,
        *,
        tenant_id: str,
        run_id: str,
        stream_id: str,
        last_text: str,
        epoch: int,
        ttl_sec: int | None = None,
    ) -> None:
        effective = ttl_sec or self._stream_ttl
        key = self.stream_key(tenant_id, run_id)
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hset(
                key,
                mapping={
                    "stream_id": stream_id,
                    "last_text": last_text,
                    "epoch": epoch,
                    "expires_at": _now() + effective,
                    "ttl_sec": effective,
                },
            )
            pipe.expire(key, effective)
            await pipe.execute()

    # ---- reads ----------------------------------------------------------------
    async def resolve_message(
        self, *, tenant_id: str, bot_id: str, message_id: str
    ) -> ReplyTarget | None:
        return await self._resolve_hash(
            self.message_key(tenant_id, bot_id, message_id),
            field="reply_ref",
            default_ttl=self._message_ttl,
        )

    async def resolve_run(self, *, tenant_id: str, run_id: str) -> ReplyTarget | None:
        return await self._resolve_hash(
            self.run_key(tenant_id, run_id),
            field="reply_target",
            default_ttl=self._run_ttl,
        )

    async def resolve_route(
        self,
        *,
        tenant_id: str,
        bot_id: str,
        external_user_id: str,
        external_conversation_id: str | None,
    ) -> ReplyTarget | None:
        key = self.route_key(tenant_id, bot_id, external_user_id, external_conversation_id)
        return await self._resolve_hash(
            key, field="reply_ref", default_ttl=self._message_ttl
        )

    async def resolve_ref(
        self, *, tenant_id: str, bot_id: str, reply_ref: str
    ) -> ReplyTarget | None:
        return await self._resolve_hash(
            self.ref_key(tenant_id, bot_id, reply_ref),
            field="reply_ref",
            fallback=reply_ref,
            default_ttl=self._message_ttl,
        )

    async def resolve_stream(self, *, tenant_id: str, run_id: str) -> dict[str, str]:
        key = self.stream_key(tenant_id, run_id)
        raw = await cast(Awaitable[Any], self._redis.hgetall(key))
        if not raw:
            return {}
        data = {_text(name): _text(value) for name, value in raw.items()}
        now = _now()
        stored_expires = _float(data.get("expires_at"))
        if stored_expires and stored_expires <= now:
            return {}
        stored_ttl = _int(data.get("ttl_sec"))
        ttl = stored_ttl or self._stream_ttl
        if not _should_renew(stored_ttl, stored_expires, now):
            return data
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hset(
                key,
                mapping={"expires_at": now + ttl, "ttl_sec": ttl},
            )
            pipe.expire(key, ttl)
            await pipe.execute()
        data["expires_at"] = _text(now + ttl)
        data["ttl_sec"] = _text(ttl)
        return data

    async def _resolve_hash(
        self,
        key: str,
        *,
        field: str,
        fallback: str | None = None,
        default_ttl: int = DEFAULT_MESSAGE_TTL_SEC,
    ) -> ReplyTarget | None:
        raw = await cast(Awaitable[Any], self._redis.hgetall(key))
        if not raw:
            return None
        data = {_text(name): _text(value) for name, value in raw.items()}
        reply_ref = data.get(field) or fallback
        if not reply_ref or "reply_unavailable" in data:
            return None
        deadline_ms = _int(data.get("stream_deadline_ms"))
        now = (await self.server_time_ms()) / 1000 if deadline_ms else _now()
        if deadline_ms and deadline_ms <= now * 1000:
            return None
        stored_expires = _float(data.get("expires_at"))
        if stored_expires and stored_expires <= now:
            return None
        stored_ttl = _int(data.get("ttl_sec"))
        ttl = stored_ttl or default_ttl
        if deadline_ms or not _should_renew(stored_ttl, stored_expires, now):
            return ReplyTarget(
                reply_ref=reply_ref,
                epoch=_int(data.get("epoch")),
                expires_at=stored_expires,
                ttl_sec=ttl,
            )
        expires_at = now + ttl
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hset(key, mapping={"expires_at": expires_at, "ttl_sec": ttl})
            pipe.expire(key, ttl)
            await pipe.execute()
        return ReplyTarget(
            reply_ref=reply_ref,
            epoch=_int(data.get("epoch")),
            expires_at=expires_at,
            ttl_sec=ttl,
        )


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _int(value: object) -> int:
    try:
        return int(float(_text(value)))
    except (TypeError, ValueError):
        return 0


def _float(value: object) -> float:
    try:
        return float(_text(value))
    except (TypeError, ValueError):
        return 0.0
