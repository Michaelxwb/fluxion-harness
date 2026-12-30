"""A stalled stream must not monopolize the connector or release unacknowledged messages."""

import asyncio
import os
from dataclasses import replace

import pytest
from muad_contracts.im import INBOUND_GROUP, inbound_stream_key
from muad_im_core.ingress import InboundPublisher
from redis.asyncio import Redis

from tests.im_connector.test_runtime_inbound import TENANT, _MemoryJournal, _message, _owned, _runtime

pytestmark = pytest.mark.integration


async def test_full_stream_preserves_order_while_other_bot_publishes(isolated_datastore: object) -> None:
    assert isolated_datastore is not None
    runtime, _, _ = _runtime(batch_journal=_MemoryJournal(), inbound_queue_size=4)
    first = _message("a1", "/new")
    stream = inbound_stream_key(await runtime._event_for(first), shards=2)
    for i in range(32):
        other = replace(_message("b", "/new"), bot_id=f"bot{i}")
        healthy = inbound_stream_key(await runtime._event_for(other), shards=2)
        if healthy != stream:
            break
    assert healthy != stream
    runtime._owned[TENANT, other.bot_id] = _owned(1, other.bot_id)
    async with Redis.from_url(os.environ["REDIS_URL"], decode_responses=True) as redis:
        runtime._publisher = InboundPublisher(redis, shards=2, stream_maxlen=2, lost_after_sec=60)
        await redis.xgroup_create(stream, INBOUND_GROUP, id="0", mkstream=True)
        old = [await redis.xadd(stream, {"event": "old"}) for _ in range(2)]
        await redis.xreadgroup(INBOUND_GROUP, "old", {stream: ">"}, count=2)
        task = asyncio.create_task(runtime._inbound_loop())
        try:
            for message in (first, _message("a2", "/new"), other):
                runtime.raw_sink(message)
            async with asyncio.timeout(2):
                while not await redis.xlen(healthy):
                    await asyncio.sleep(0.025)
            assert [key for key, _ in await redis.xrange(stream)] == old
            assert await redis.xack(stream, INBOUND_GROUP, *old) == 2
            async with asyncio.timeout(4):
                await runtime._queue.join()
                while await redis.xlen(stream) != 2 or (await redis.xrange(stream))[0][0] == old[0]:
                    await asyncio.sleep(0.025)
            assert [row["external_message_id"] for _, row in await redis.xrange(stream)] == ["a1", "a2"]
            assert await redis.xlen(healthy) == 1
        finally:
            await runtime._cancel_tasks((task,))
            await runtime._drop_inbound_bot(TENANT, first.bot_id)


async def test_same_source_stop_stays_available_while_normal_stream_is_full(
    isolated_datastore: object,
) -> None:
    assert isolated_datastore is not None
    journal = _MemoryJournal()
    runtime, _, _ = _runtime(batch_journal=journal, inbound_queue_size=4)
    first, stop = _message("first", "/new"), _message("stop", "/stop")
    normal = inbound_stream_key(await runtime._event_for(first), shards=1)
    commands = inbound_stream_key(await runtime._event_for(stop), shards=1)
    async with Redis.from_url(os.environ["REDIS_URL"], decode_responses=True) as redis:
        runtime._publisher = InboundPublisher(redis, shards=1, stream_maxlen=1, lost_after_sec=60)
        await redis.xadd(normal, {"event": "unread"})
        task = asyncio.create_task(runtime._inbound_loop())
        try:
            runtime.raw_sink(first)
            async with asyncio.timeout(2):
                while not journal.batches:
                    await asyncio.sleep(0.01)
            runtime.raw_sink(stop)
            async with asyncio.timeout(2):
                while not await redis.xlen(commands):
                    await asyncio.sleep(0.01)
            assert [row["external_message_id"] for _, row in await redis.xrange(commands)] == ["stop"]
            assert [row["event"] for _, row in await redis.xrange(normal)] == ["unread"]
        finally:
            await runtime._cancel_tasks((task,))
            await runtime._drop_inbound_bot(TENANT, first.bot_id)


async def test_many_users_on_full_shard_cannot_use_last_slot(isolated_datastore: object) -> None:
    assert isolated_datastore is not None
    runtime, _, _ = _runtime(batch_journal=_MemoryJournal(), inbound_queue_size=4)
    async with Redis.from_url(os.environ["REDIS_URL"], decode_responses=True) as redis:
        runtime._publisher = InboundPublisher(redis, shards=2, stream_maxlen=1, lost_after_sec=60)
        first = _message("a", "/new")
        stream = inbound_stream_key(await runtime._event_for(first), shards=2)
        await redis.xadd(stream, {"event": "unread"})
        hot = [first]
        other = None
        for i in range(32):
            message = replace(_message(str(i), "/new"), external_user_id=f"user-{i}")
            key = inbound_stream_key(await runtime._event_for(message), shards=2)
            if key == stream:
                hot.append(message)
            else:
                other, healthy = message, key
        assert len(hot) >= 4 and other is not None
        task = asyncio.create_task(runtime._inbound_loop())
        try:
            for message in (*hot[:4], other):
                runtime.raw_sink(message)
            async with asyncio.timeout(2):
                while not await redis.xlen(healthy):
                    await asyncio.sleep(0.01)
            assert [row["event"] for _, row in await redis.xrange(stream)] == ["unread"]
            assert runtime._queued <= 3
        finally:
            await runtime._cancel_tasks((task,))
            await runtime._drop_inbound_bot(TENANT, first.bot_id)
