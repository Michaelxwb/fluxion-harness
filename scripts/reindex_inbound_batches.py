"""One-time index build for unfinished journals written before indexed recovery.

Stop old Connectors and wait for the bot lease to disappear. For each bot, run
`uv run python scripts/reindex_inbound_batches.py TENANT BOT` before starting
new Connectors. Safe to rerun. The journal, dedupe bindings and TTLs are untouched.
"""

import argparse
import asyncio
import re
from typing import cast

from muad_common import process_settings
from muad_common.redis_client import RedisClient, create_redis_client
from muad_contracts.im import inbound_batch_key, inbound_batch_pending_key, lease_key
from muad_im_core.inbound_batch_journal import BATCH_JOURNAL_TTL_SEC, BATCH_SCAN_PAGE
from redis.asyncio import Redis

_INDEX_PAGE = """
if redis.call('EXISTS', KEYS[1]) == 1 then return -1 end
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local added = 0
for i = 3, #KEYS do
    local ttl = redis.call('PTTL', KEYS[i])
    if ttl > 0 then
        local record = cjson.decode(redis.call('GET', KEYS[i]))
        if record.batch_id ~= ARGV[i - 1] then return redis.error_reply('invalid batch identity') end
        if record.state == 'PENDING' or record.state == 'PUBLISHING' then
            added = added + redis.call('ZADD', KEYS[2], now + ttl / 1000, record.batch_id)
            redis.call('EXPIRE', KEYS[2], ARGV[1])
        end
    end
end
return added
"""


async def reindex(redis: RedisClient, tenant: str, bot: str) -> int:
    fixed = [lease_key(tenant, bot), inbound_batch_pending_key(tenant, bot)]
    prefix = inbound_batch_key(tenant, bot, "")
    pattern = re.sub(r"([\\*?\[\]])", r"\\\1", prefix) + "*"
    write = cast(Redis, redis).register_script(_INDEX_PAGE)

    async def flush(page: list[str]) -> int:
        count = await write(
            keys=[*fixed, *page],
            args=[str(BATCH_JOURNAL_TTL_SEC), *(key.removeprefix(prefix) for key in page)],
        )
        if count < 0:
            raise RuntimeError("stop the Connector before indexing this bot")
        return int(count)

    added = 0
    page: list[str] = []
    async for raw in redis.scan_iter(match=pattern, count=BATCH_SCAN_PAGE):
        page.append(raw.decode() if isinstance(raw, bytes) else raw)
        if len(page) == BATCH_SCAN_PAGE:
            added += await flush(page)
            page.clear()
    return added + await flush(page)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant")
    parser.add_argument("bot")
    args = parser.parse_args()
    settings = process_settings()
    seeds = [s.strip() for s in (settings.redis_cluster_seeds or "").split(",") if s.strip()]
    client = create_redis_client(settings.require_redis_url(), mode=settings.redis_mode, seeds=seeds)
    try:
        print(f"Indexed {await reindex(client, args.tenant, args.bot)} unfinished batches")
    finally:
        await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
