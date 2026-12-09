"""跨 Connector 副本的回复目标存储（design §3.3.1 `muad:im:reply:*`）。

为什么必须外置：reply_ref（企微 `req_id`）只在 Connector 的内存里时，owner 崩溃/接管后新
owner 会把它当成"没有会话上下文"→ 主动发送。那是合法降级，但**能在 TTL 内继续会话内回复**
时不该无谓降级。把 message/run/route/stream 四类目标放进 Redis 后，接管者可以继续用原回调；
超过 TTL 才降级，并且降级是**显式**的（调用方据 `ReplyTarget is None` 决定）。

值里没有正文、没有渠道取件凭据；只有不透明的 reply_ref、epoch 与过期时刻。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, cast

from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster

DEFAULT_MESSAGE_TTL_SEC = 3600
DEFAULT_RUN_TTL_SEC = 3600
DEFAULT_STREAM_TTL_SEC = 3600
#: 逻辑投递键（终态）回执的保留期：与 Gateway 的 delivery dedupe 同口径（7 天）。
DEFAULT_DELIVERY_TTL_SEC = 604800


@dataclass(frozen=True, slots=True)
class ReplyTarget:
    """一个仍然可用的会话内回复目标。"""

    reply_ref: str
    epoch: int
    expires_at: float
    ttl_sec: int = DEFAULT_MESSAGE_TTL_SEC


def _now() -> float:
    return time.time()


def _should_renew(stored_ttl: int, stored_expires: float, now: float) -> bool:
    """只在剩余 TTL 低于一半（或旧记录缺 TTL）时续期，避免每个 delta 都写 Redis。"""
    if stored_ttl <= 0 or stored_expires <= 0:
        return True
    return stored_expires - now <= stored_ttl / 2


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
    ) -> None:
        if not reply_ref:
            return
        effective = ttl_sec or self._message_ttl
        expires_at = _now() + effective
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hset(
                self.message_key(tenant_id, bot_id, message_id),
                mapping={
                    "reply_ref": reply_ref,
                    "epoch": epoch,
                    "expires_at": expires_at,
                    "ttl_sec": effective,
                },
            )
            pipe.expire(self.message_key(tenant_id, bot_id, message_id), effective)
            pipe.hset(
                self.ref_key(tenant_id, bot_id, reply_ref),
                mapping={
                    "epoch": epoch,
                    "expires_at": expires_at,
                    "message_id": message_id,
                    "ttl_sec": effective,
                },
            )
            pipe.expire(self.ref_key(tenant_id, bot_id, reply_ref), effective)
            await pipe.execute()

    async def mark_finished(
        self,
        *,
        tenant_id: str,
        bot_id: str,
        message_id: str,
        ttl_sec: int | None = None,
    ) -> None:
        """终态已收尾该消息的流：迟到的 delta/status 必须被拒绝，不能重新打开气泡。"""
        key = self.message_key(tenant_id, bot_id, message_id)
        raw_ttl = await cast(Awaitable[Any], self._redis.hget(key, "ttl_sec"))
        effective = ttl_sec or _int(raw_ttl) or self._message_ttl
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hset(
                key,
                mapping={
                    "finished": "1",
                    "expires_at": _now() + effective,
                    "ttl_sec": effective,
                },
            )
            pipe.expire(key, effective)
            await pipe.execute()

    async def is_finished(self, *, tenant_id: str, bot_id: str, message_id: str) -> bool:
        value = await cast(
            Awaitable[Any],
            self._redis.hget(self.message_key(tenant_id, bot_id, message_id), "finished"),
        )
        return value is not None

    @staticmethod
    def delivery_key(
        tenant_id: str, delivery_key: str, target_key: str | None = None
    ) -> str:
        """投递回执键：同一逻辑投递键对**不同目标**必须各自仲裁。

        `target_key` 是渠道中立的稳定目标身份（Gateway 用 `WECOM:<route-hash>` 区分
        bot/会话）。缺省时保留旧键形状——单目标旧调用与既有回执的语义不变。
        """
        base = f"muad:im:delivery:{tenant_id}:{delivery_key}"
        return base if target_key is None else f"{base}:{target_key}"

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
        decoded = {
            (key.decode() if isinstance(key, bytes) else key): (
                value.decode() if isinstance(value, bytes) else value
            )
            for key, value in raw.items()
        }
        return decoded

    async def remember_delivery(
        self,
        *,
        tenant_id: str,
        delivery_key: str,
        target_key: str | None = None,
        delivery_epoch: int,
        status: str,
        code: str = "",
        detail: str = "",
    ) -> None:
        key = self.delivery_key(tenant_id, delivery_key, target_key)
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hset(
                key,
                mapping={
                    "delivery_epoch": delivery_epoch,
                    "status": status,
                    "code": code,
                    "detail": detail,
                },
            )
            pipe.expire(key, DEFAULT_DELIVERY_TTL_SEC)
            await pipe.execute()

    async def remember_route(
        self,
        *,
        tenant_id: str,
        bot_id: str,
        external_user_id: str,
        external_conversation_id: str | None,
        reply_ref: str | None,
        epoch: int,
        ttl_sec: int | None = None,
    ) -> None:
        if not reply_ref:
            return
        effective = ttl_sec or self._message_ttl
        key = self.route_key(tenant_id, bot_id, external_user_id, external_conversation_id)
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hset(
                key,
                mapping={
                    "reply_ref": reply_ref,
                    "epoch": epoch,
                    "expires_at": _now() + effective,
                    "ttl_sec": effective,
                },
            )
            pipe.expire(key, effective)
            await pipe.execute()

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
        if not reply_ref:
            return None
        now = _now()
        stored_expires = _float(data.get("expires_at"))
        if stored_expires and stored_expires <= now:
            return None
        stored_ttl = _int(data.get("ttl_sec"))
        ttl = stored_ttl or default_ttl
        if not _should_renew(stored_ttl, stored_expires, now):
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
