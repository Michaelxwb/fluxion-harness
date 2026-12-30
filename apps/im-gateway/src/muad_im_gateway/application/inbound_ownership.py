"""Shard leases and fenced group reads. All keys are in the inbound slot."""

from __future__ import annotations

from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from muad_contracts.im import INBOUND_GROUP, inbound_stream_key_for_shard
from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster

if TYPE_CHECKING:
    from .inbound import RouteKey

LEASE_SECONDS = 9
PAGE_SIZE = 32
_MEMBERS = "muad:im:{inbound}:members"
_EPOCH = "muad:im:{inbound}:epoch"

# Use Redis time for membership and monotonic epochs for ownership. A new reader
# waits for voluntary release or expiration. A late renewal never revives its token.
_BALANCE = """
local members, epoch, me, lifetime = KEYS[1], KEYS[2], ARGV[1], tonumber(ARGV[2])
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', members, '-inf', now)
if lifetime > 0 then
    redis.call('ZADD', members, now+lifetime, me)
    redis.call('PEXPIRE', members, lifetime*2)
else
    redis.call('ZREM', members, me)
end
local alive = redis.call('ZRANGE', members, 0, -1)
table.sort(alive)
if #KEYS == 2 then return {} end
local result, owners, active = {}, {}, {}
for _,reader in ipairs(alive) do active[reader] = true end
for i = 4,#KEYS-1,2 do table.insert(owners,KEYS[i]) end
local tokens = redis.call('MGET',unpack(owners))
local held = redis.call('GET',KEYS[#KEYS])
if lifetime > 0 then
    redis.call('SET',KEYS[#KEYS],1,'PX',lifetime)
else
    redis.call('DEL',KEYS[#KEYS])
end
for i = 3,#KEYS-1,2 do
    local owner = KEYS[i+1]
    local token = tokens[1+(i-3)/2]
    local reader = token and string.match(token,'^(.+):%d+$')
    local mine = reader == me
    local wanted = lifetime > 0 and alive[1 + (i-3)/2 % #alive] == me
    if wanted and (mine or not active[reader]) then
        if not mine or not held or token ~= ARGV[3+(i-3)/2] then
            token = me..':'..redis.call('INCR',epoch)
            redis.call('SET',owner,token)
        end
        local last, pending = '', ''
        if token ~= ARGV[3+(i-3)/2] then
            for _, info in ipairs(redis.call('XINFO', 'GROUPS', KEYS[i])) do
                local meta = {}
                for j = 1,#info,2 do meta[info[j]] = info[j+1] end
                if meta.name == ARGV[#ARGV] then
                    last = meta['last-delivered-id']
                    if meta.pending > 0 then pending = last end
                end
            end
        end
        table.insert(result,{KEYS[i],token,last,pending})
    elseif mine then
        redis.call('DEL', owner)
    end
end
return result
"""

_READ = """
local n, keys, ids = (#KEYS-1)/2, {}, {}
local owners = redis.call('MGET', unpack(KEYS, n+1))
if not owners[n+1] then return redis.error_reply('INBOUND_LEASE_LOST') end
for i=1,n do
    if owners[i] ~= ARGV[i+3] then return redis.error_reply('INBOUND_LEASE_LOST') end
    table.insert(keys,KEYS[i])
    table.insert(ids,'>')
end
if #keys == 0 then return {} end
for _,v in ipairs(ids) do table.insert(keys,v) end
return redis.call('XREADGROUP','GROUP',ARGV[1],ARGV[2],'COUNT',ARGV[3],'STREAMS',unpack(keys)) or {}
"""

# On takeover, inspect young entries too. XAUTOCLAIM alone skips them, so a
# later request could overtake its predecessor. Never claim past the bounded page.
_PENDING = """
local fence = redis.call('MGET',KEYS[2],KEYS[3])
if fence[1] ~= ARGV[1] or not fence[2] then return {} end
local key, group, reader = KEYS[1], ARGV[2], ARGV[3]
local cursor, upper, size, idle = ARGV[4], ARGV[5], tonumber(ARGV[6]), tonumber(ARGV[7])
local page = redis.call('XPENDING', key, group, cursor, upper, size+1)
local ready, eligible, next_id = {}, 0, ''
if #page > size then next_id = table.remove(page)[1] end
for _,p in ipairs(page) do
    if ARGV[8] == '1' then
        ready[p[1]] = p[2] == reader
    elseif p[3] >= idle then eligible = eligible+1 end
end
if eligible > 0 then
    local result = redis.call('XAUTOCLAIM',key,group,reader,idle,cursor,'COUNT',eligible,'JUSTID')
    for _,id in ipairs(result[2]) do ready[id] = true end
    if result[1] ~= '0-0' then next_id = result[1] end
end
local rows = {}
for _,p in ipairs(page) do
    if p[1] == next_id then break end
    local entry = redis.call('XRANGE',key,p[1],p[1])
    if #entry == 0 then return redis.error_reply('INBOUND_MISSING_PENDING') end
    table.insert(rows,{p[1],entry[1][2],ready[p[1]] and 1 or 0})
end
return {next_id,rows}
"""


_RETRY_PENDING = """
local fence = redis.call('MGET',KEYS[2],KEYS[3])
if fence[1] ~= ARGV[1] or not fence[2] then return {} end
local rows = redis.call('XCLAIM',KEYS[1],ARGV[2],ARGV[3],ARGV[4],unpack(ARGV,5)) or {}
local claimed, gone = {}, {}
for _,row in ipairs(rows) do claimed[row[1]] = true end
for i=5,#ARGV do
    local id = ARGV[i]
    if not claimed[id] and #redis.call('XPENDING',KEYS[1],ARGV[2],id,id,1) == 0 then
        table.insert(gone,id)
    end
end
return {rows,gone}
"""


def heartbeat_key(token: str) -> str:
    return "muad:im:{inbound}:heartbeat:" + token.rsplit(":", 1)[0]


def owner_key(stream: str) -> str:
    return stream + ":owner"


def text(raw: object) -> str:
    return raw.decode() if isinstance(raw, bytes) else str(raw)


def parse_stream_id(value: str) -> tuple[int, int] | None:
    head, _, tail = (value or "").partition("-")
    if not head.isdigit() or not tail.isdigit():
        return None
    return int(head), int(tail)


def stream_id_less(left: str, right: str) -> bool:
    left_id, right_id = parse_stream_id(left), parse_stream_id(right)
    return left_id is not None and right_id is not None and left_id < right_id


def _fields(raw: Sequence[bytes | str]) -> dict[str, str]:
    return {text(k): text(v) for k, v in zip(raw[::2], raw[1::2], strict=True)}


@dataclass(slots=True)
class Shard:
    key: str
    token: str
    last: str
    upper: str
    stop: bool
    cursor: str = "0-0"
    deferred: dict[RouteKey, str] = field(default_factory=dict)
    revisiting: set[RouteKey] = field(default_factory=set)
    retry_stop: bool = False
    takeover: str = field(init=False)

    def __post_init__(self) -> None:
        # A consumer name can outlive a lease. Only later IDs were read under this token.
        self.takeover = self.last


@dataclass(frozen=True, slots=True)
class Entry:
    shard: Shard
    id: str
    fields: dict[str, str]
    reclaimed: bool
    ready: bool = True


class InboundOwnership:
    def __init__(self, redis: Redis | RedisCluster, reader: str, shards: int) -> None:
        self.redis = redis
        self.reader = reader
        self._heartbeat = heartbeat_key(f"{reader}:0")
        self.streams = {
            inbound_stream_key_for_shard(i, stop=stop): stop
            for stop in (True, False) for i in range(shards)
        }
        self.owned: dict[str, Shard] = {}

    async def join(self) -> None:
        result = self.redis.eval(_BALANCE, 2, _MEMBERS, _EPOCH, self.reader, str(LEASE_SECONDS * 1000))
        await cast(Awaitable[object], result)

    async def balance(self, *, release: bool = False) -> None:
        keys = [key for stream in self.streams for key in (stream, owner_key(stream))]
        tokens = [self.owned[k].token if k in self.owned else "" for k in self.streams]
        result = self.redis.eval(
            _BALANCE, len(keys) + 3, _MEMBERS, _EPOCH, *keys, self._heartbeat, self.reader,
            str(0 if release else LEASE_SECONDS * 1000), *tokens, INBOUND_GROUP,
        )
        current = {}
        for row in await cast(Awaitable[list[list[bytes | str]]], result):
            key, token, last, pending = map(text, row)
            shard = self.owned.get(key)
            if shard is None or shard.token != token:
                if not last:
                    raise ValueError("inbound group missing on acquired shard")
                shard = Shard(key, token, last, pending, self.streams[key])
            current[key] = shard
        self.owned = current

    async def read(self, keys: list[str], room: int) -> list[Entry]:
        count = min(PAGE_SIZE, room // len(keys))
        if count < 1:
            raise ValueError("read exceeds inbound capacity")
        result = self.redis.eval(
            _READ, len(keys)*2+1, *keys, *map(owner_key, keys), self._heartbeat,
            INBOUND_GROUP, self.reader, str(count),
            *(self.owned[k].token for k in keys),
        )
        batch = []
        for raw, items in await cast(
            Awaitable[list[tuple[bytes | str, list[tuple[str, list[str]]]]]], result
        ):
            shard = self.owned[text(raw)]
            for entry_id, fields in items:
                shard.last = text(entry_id)
                batch.append(Entry(shard, shard.last, _fields(fields), False))
        return batch

    async def pending(self, shard: Shard, room: int, idle_ms: int) -> list[Entry]:
        revisiting = bool(shard.revisiting)
        result = self.redis.eval(
            _PENDING,
            3,
            shard.key,
            owner_key(shard.key),
            self._heartbeat,
            shard.token,
            INBOUND_GROUP,
            self.reader,
            shard.cursor,
            shard.upper,
            str(min(PAGE_SIZE, room)),
            str(idle_ms),
            "1" if revisiting else "0",
        )
        response = await cast(Awaitable[tuple[str, list[tuple[str, list[str], int]]]], result)
        if not response:
            return []
        cursor, rows = response
        shard.cursor = text(cursor) or "0-0"
        if not cursor:
            shard.upper = ""
            shard.revisiting.clear()
        batch = []
        for entry, fields, ready in rows:
            entry_id = text(entry)
            local = revisiting and bool(ready) and stream_id_less(shard.takeover, entry_id)
            eligible = local if revisiting else bool(ready)
            batch.append(Entry(shard, entry_id, _fields(fields), reclaimed=not local, ready=eligible))
        return batch

    async def retry(
        self, shard: Shard, ids: Sequence[str], idle_ms: int,
    ) -> tuple[list[Entry], list[str]]:
        result = self.redis.eval(
            _RETRY_PENDING, 3, shard.key, owner_key(shard.key), self._heartbeat, shard.token, INBOUND_GROUP,
            self.reader, str(idle_ms), *ids,
        )
        response = await cast(Awaitable[tuple[list[tuple[str, list[str]]], list[str]]], result)
        if not response:  # Lost ownership cannot prove acknowledgement.
            return [], []
        rows, gone = response
        entries = [Entry(shard, text(entry), _fields(fields), True) for entry, fields in rows]
        return entries, list(map(text, gone))
