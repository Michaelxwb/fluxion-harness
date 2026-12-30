"""Typed batch snapshots and the existing Redis journal; no media credentials."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Final, Literal, NamedTuple, Protocol, cast

from muad_api import inc_counter
from muad_contracts import AttachmentFailure, InboundEvent
from muad_contracts.im import (
    inbound_batch_key,
    inbound_batch_member_key,
    inbound_batch_pending_key,
    is_stop_command,
    lease_key,
    route_key,
)
from muad_logging import get_logger
from pydantic import BaseModel, Field, ValidationError, model_validator
from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster

from .ingress import InboundLeaseLost

logger = get_logger(__name__)
BATCH_JOURNAL_TTL_SEC = 86_400
BATCH_SCAN_LIMIT = 10_000
BATCH_SCAN_PAGE = 500
BATCH_STATE_PENDING = "PENDING"
BATCH_STATE_PUBLISHING = "PUBLISHING"
BATCH_STATE_PUBLISHED = "PUBLISHED"
FRAME_TEXT: Final = "text"
FRAME_MEDIA: Final = "media"


@dataclass(frozen=True, slots=True)
class BatchSettings:
    quiet_ms: int
    max_wait_ms: int
    max_attachments: int
    multi_quiet_ms: Annotated[int, Field(exclude_if=lambda value: value == 0)] = 0


@dataclass(frozen=True, slots=True)
class BatchFrame:
    channel: str
    tenant_id: str
    bot_id: str
    external_user_id: str
    external_conversation_id: str | None
    message_id: str
    kind: Literal["text", "media"]
    text: str = ""
    reply_ref: str | None = None
    media_count: int = 1
    received_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    # 未指定件数时省略字段，保证已封存的 PUBLISHING 快照重放时逐字节不变。
    expected_media_count: Annotated[int, Field(exclude_if=lambda value: value == 0)] = 0
    multiple_media: Annotated[bool, Field(exclude_if=lambda value: not value)] = False

    @property
    def route(self) -> str:
        return route_key(channel=self.channel, tenant_id=self.tenant_id, bot_id=self.bot_id,
                         external_user_id=self.external_user_id,
                         external_conversation_id=self.external_conversation_id)

    @property
    def publication_route(self) -> str:
        return f"stop:{self.route}" if is_stop_command(self.text) else self.route


class BatchMember(BaseModel):
    frame: BatchFrame
    event: InboundEvent | None = None
    failure: AttachmentFailure | None = None
    status: Literal["PENDING", "READY", "FAILED"] = "PENDING"


class BatchRecord(BaseModel):
    batch_id: str
    state: Literal["PENDING", "PUBLISHING", "PUBLISHED"]
    primary_message_id: str
    members: tuple[str, ...]
    member_states: tuple[BatchMember, ...] = ()
    settings: BatchSettings | None = None
    deadline_at: datetime | None = None
    event: InboundEvent | None = None
    # 尾帧随本次保存原子绑定去重键。快照只保留首个超限成员及累计件数。
    overflow_id: str | None = Field(default=None, exclude=True)

    @property
    def bindings(self) -> tuple[str, ...]:
        return self.members if self.overflow_id is None else (*self.members, self.overflow_id)

    @model_validator(mode="after")
    def consistent_identity(self) -> BatchRecord:
        if not self.members or self.primary_message_id not in self.members:
            raise ValueError("batch primary must be a member")
        if len(set(self.members)) != len(self.members):
            raise ValueError("batch contains duplicate identities")
        if self.member_states and tuple(m.frame.message_id for m in self.member_states) != self.members:
            raise ValueError("batch member state order differs from identities")
        if self.state == "PUBLISHING" and (
            self.event is None or self.event.external_message_id != self.primary_message_id
        ):
            raise ValueError("publishing batch must preserve its primary event")
        return self


class BatchLease(NamedTuple):
    owner_id: str
    epoch: int


class BatchConflict(RuntimeError):
    """The batch is no longer writable under this identity."""


class BatchJournal(Protocol):
    async def load(self, *, tenant_id: str, bot_id: str, batch_id: str) -> BatchRecord | None: ...
    async def save(self, *, tenant_id: str, bot_id: str, lease: BatchLease, payload: BatchRecord) -> None: ...
    async def member_batch(self, *, tenant_id: str, bot_id: str, message_id: str) -> str | None: ...
    async def unfinished(self, *, tenant_id: str, bot_id: str) -> Sequence[BatchRecord]: ...


def record_batch_failure(reason: str) -> None:
    inc_counter("connector_inbound_total", 1, {"outcome": "failed"},
                help="Connector inbound publish outcomes")
    logger.warning("inbound_batch_failed reason=%s", reason)


# Check all preconditions before writing. Redis does not roll back a failed script.
_SAVE_BATCH = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local lease = cjson.decode(raw)
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
if lease.owner_id ~= ARGV[1] or lease.epoch ~= tonumber(ARGV[2]) or lease.expires_at <= now then
    return 0
end
local ttl, id, state = tonumber(ARGV[3]), ARGV[4], ARGV[5]
local previous = redis.call('GET', KEYS[2])
if previous then
    local old = cjson.decode(previous)
    if old.batch_id ~= id or old.state == 'PUBLISHED' then return -1 end
    if old.state == 'PUBLISHING' then
        if state == 'PENDING' or old.event.event_id ~= ARGV[6] or #old.members ~= #KEYS - 3
            or old.primary_message_id ~= ARGV[8] or (state == 'PUBLISHING' and previous ~= ARGV[7]) then
            return -1
        end
    elseif old.state ~= 'PENDING' or state == 'PUBLISHED' then
        return -1
    elseif state == 'PENDING' and #old.member_states > 0 then
        local members = cjson.decode(ARGV[7]).member_states
        for i, member in ipairs(old.member_states) do
            if member.status ~= 'PENDING' and (not members[i] or member.status ~= members[i].status) then
                return -1
            end
        end
    end
    for i, member in ipairs(old.members) do
        if member ~= ARGV[8 + i] then return -1 end
    end
elseif state == 'PUBLISHED' then
    return -1
end
for i = 4, #KEYS do
    local other = redis.call('GET', KEYS[i])
    if other and other ~= id then return -1 end
end
if state == 'PUBLISHED' then
    redis.call('ZREM', KEYS[3], id)
else
    redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now)
    redis.call('ZADD', KEYS[3], now + ttl, id)
    redis.call('EXPIRE', KEYS[3], ttl)
end
redis.call('SET', KEYS[2], ARGV[7], 'EX', ttl)
for i = 4, #KEYS do
    redis.call('SET', KEYS[i], id, 'EX', ttl)
end
return 1
"""

_PENDING_BATCHES = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
return redis.call('ZRANGE', KEYS[1], 0, ARGV[1])
"""


class RedisBatchJournal:
    def __init__(self, redis: Redis | RedisCluster) -> None:
        self._redis = redis
        # The async cluster client shares Redis.register_script at runtime.
        self._write = cast(Redis, redis).register_script(_SAVE_BATCH)
        self._pending = cast(Redis, redis).register_script(_PENDING_BATCHES)

    async def load(self, *, tenant_id: str, bot_id: str, batch_id: str) -> BatchRecord | None:
        raw = await self._redis.get(inbound_batch_key(tenant_id, bot_id, batch_id))
        return BatchRecord.model_validate_json(raw) if raw is not None else None

    async def save(self, *, tenant_id: str, bot_id: str, lease: BatchLease, payload: BatchRecord) -> None:
        keys = [
            lease_key(tenant_id, bot_id),
            inbound_batch_key(tenant_id, bot_id, payload.batch_id),
            inbound_batch_pending_key(tenant_id, bot_id),
            *(inbound_batch_member_key(tenant_id, bot_id, mid) for mid in payload.bindings),
        ]
        # Published records need only the identity and member bindings for redelivery.
        record = payload.model_dump_json(
            exclude={"member_states", "event", "settings", "deadline_at"}
            if payload.state == BATCH_STATE_PUBLISHED else None
        )
        result = await self._write(keys=keys, args=[
            lease.owner_id, str(lease.epoch), str(BATCH_JOURNAL_TTL_SEC), payload.batch_id,
            payload.state, str(payload.event.event_id) if payload.event else "", record,
            payload.primary_message_id, *payload.members,
        ])
        if result == 0:
            raise InboundLeaseLost
        if result != 1:
            raise BatchConflict("batch state or member binding changed")

    async def member_batch(self, *, tenant_id: str, bot_id: str, message_id: str) -> str | None:
        raw = await self._redis.get(inbound_batch_member_key(tenant_id, bot_id, message_id))
        return raw.decode() if isinstance(raw, bytes) else raw

    async def unfinished(self, *, tenant_id: str, bot_id: str) -> Sequence[BatchRecord]:
        ids = await self._pending(
            keys=[inbound_batch_pending_key(tenant_id, bot_id)], args=[str(BATCH_SCAN_LIMIT)]
        )
        if len(ids) > BATCH_SCAN_LIMIT:
            raise RuntimeError("batch journal recovery capacity exceeded")
        records: list[BatchRecord] = []
        for offset in range(0, len(ids), BATCH_SCAN_PAGE):
            keys = [
                inbound_batch_key(tenant_id, bot_id, mid.decode() if isinstance(mid, bytes) else mid)
                for mid in ids[offset:offset + BATCH_SCAN_PAGE]
            ]
            for raw in await self._redis.mget(keys):
                if raw is None:
                    continue
                try:
                    record = BatchRecord.model_validate_json(raw)
                except ValidationError:
                    record_batch_failure("invalid_journal")
                    continue
                if record.state != BATCH_STATE_PUBLISHED:
                    records.append(record)
        return records
