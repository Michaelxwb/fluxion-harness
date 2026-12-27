"""Real Redis PEL, ownership, priority, handover and cancellation boundaries."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import pytest
from fakes import FakeConsoleClient, FakeRuntimeClient, resolved_response
from muad_api.catalog import MessageCatalog
from muad_contracts.im import INBOUND_GROUP, inbound_stream_key_for_shard
from muad_im_core.ingress import InboundPublisher
from muad_im_gateway.application import inbound_streams
from muad_im_gateway.application.inbound_ownership import heartbeat_key, owner_key
from muad_im_gateway.application.inbound_streams import InboundStreamConsumer, _attempts_key
from redis.asyncio import Redis

from tests.gateway.test_inbound_stream_binding import _event, _gateway
from tests.gateway.test_inbound_stream_binding import redis_client as redis_client

pytestmark = pytest.mark.integration
STREAM = inbound_stream_key_for_shard(0)


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def _running(*consumers: InboundStreamConsumer) -> AsyncIterator[None]:
    tasks = [asyncio.create_task(c.run_forever()) for c in consumers]
    try:
        yield
    finally:
        for consumer in consumers:
            await consumer.stop()
        await asyncio.wait_for(asyncio.gather(*tasks), 4)


async def test_pending_predecessor_blocks_only_its_source_across_two_gateways(
    redis_client: Redis, catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    first, _ = _gateway(redis_client, console, catalog, "first", runtime, limit=24)
    second, _ = _gateway(redis_client, console, catalog, "second", runtime, limit=24)
    await first.ensure_groups()
    pub = InboundPublisher(redis_client, shards=1, stream_maxlen=40, lost_after_sec=1)
    for i in range(14):
        await pub.publish(_event().model_copy(update={"text": str(i), "external_user_id": str(i % 2)}))
    [(key, entries)] = await redis_client.xreadgroup(INBOUND_GROUP, "old", {STREAM: ">"}, count=12)
    await redis_client.xclaim(key, INBOUND_GROUP, "old", 0, [e[0] for e in entries[1:]], idle=90_000)
    monkeypatch.setattr(inbound_streams, "RECLAIM_INTERVAL_SEC", 0.10)
    async with _running(first, second):
        await _until(lambda: len(runtime.run_keys) >= 7)
        persisted = await redis_client.xrange(STREAM)
        keys = [fields["external_message_id"] for _, fields in persisted]
        assert runtime.run_keys == keys[1::2]
        await redis_client.xclaim(key, INBOUND_GROUP, "old", 0, [entries[0][0]], idle=90_000)
        await _until(lambda: len(runtime.run_keys) == len(keys))
        assert runtime.run_keys[7:] == keys[::2]
        await _until(lambda: not first._tasks and not second._tasks)
    assert not (await redis_client.xpending(STREAM, INBOUND_GROUP))["pending"]


async def test_lost_shard_cannot_ack_charge_or_delete_a_new_attempt(
    redis_client: Redis, catalog: MessageCatalog,
) -> None:
    consumer, _ = _gateway(redis_client, FakeConsoleClient(), catalog, "first")
    await consumer.ensure_groups()
    entry = await redis_client.xadd(STREAM, {"event": _event().model_dump_json()})
    await redis_client.xreadgroup(INBOUND_GROUP, "old", {STREAM: ">"})
    await redis_client.set(owner_key(STREAM), "new:2")
    await redis_client.set(heartbeat_key("new:2"), "1", ex=9)
    await redis_client.set(_attempts_key(STREAM, entry), "4")
    assert not await consumer._bump_attempts(STREAM, entry, "old:1")
    assert not await consumer._ack(STREAM, entry, "old:1")
    assert await redis_client.get(_attempts_key(STREAM, entry)) == "4"
    assert (await redis_client.xpending(STREAM, INBOUND_GROUP))["pending"] == 1
    await redis_client.delete(heartbeat_key("new:2"))
    assert not await consumer._ack(STREAM, entry, "new:2")
    await redis_client.set(heartbeat_key("new:2"), "1", ex=9)
    assert await consumer._ack(STREAM, entry, "new:2")
    assert not await redis_client.exists(_attempts_key(STREAM, entry))


async def test_ownership_loss_during_resolution_cant_launch_or_bill_old_reader(
    redis_client: Redis, catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    console, runtime = FakeConsoleClient(), FakeRuntimeClient()
    consumer, _ = _gateway(redis_client, console, catalog, "first", runtime)
    await consumer.ensure_groups()
    await consumer._leases.balance()
    pub = InboundPublisher(redis_client, shards=1, stream_maxlen=4, lost_after_sec=5)
    await pub.publish(_event().model_copy(update={"text": "question"}))
    [entry] = await consumer._leases.read([STREAM], 1)

    async def transfer(*args: object, **kwargs: object) -> object:
        await redis_client.set(owner_key(STREAM), "second:1")
        return resolved_response()

    monkeypatch.setattr(console, "resolve", AsyncMock(side_effect=transfer))
    assert not await consumer._process(inbound_streams._Delivery(entry))
    assert not runtime.run_keys
    assert not await redis_client.exists(_attempts_key(STREAM, entry.id))
    assert (await redis_client.xpending(STREAM, INBOUND_GROUP))["pending"] == 1
    await consumer.stop()
    assert await redis_client.get(owner_key(STREAM)) == "second:1"


async def test_ordinary_capacity_does_not_spend_stop_budget_and_shutdown_keeps_pel(
    redis_client: Redis, catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    console, runtime = FakeConsoleClient(), FakeRuntimeClient()
    gate, entered = asyncio.Event(), asyncio.Event()

    async def resolve(*args: object, **kwargs: object) -> object:
        if not entered.is_set():
            entered.set()
            await gate.wait()
        return resolved_response()

    monkeypatch.setattr(console, "resolve", AsyncMock(side_effect=resolve))
    consumer, _ = _gateway(redis_client, console, catalog, "only", runtime)
    pub = InboundPublisher(redis_client, shards=1, stream_maxlen=8, lost_after_sec=5)
    async with _running(consumer):
        for text in ("question", "next", "/stop later"):
            await pub.publish(_event().model_copy(update={"text": text}))
        await asyncio.wait_for(entered.wait(), 3)
        await pub.publish(_event().model_copy(update={"text": " /stop "}))
        await _until(lambda: bool(runtime.stop_commands))
        await _until(lambda: len(consumer._tasks) == 1)
        assert not runtime.run_keys and not runtime.stop_commands[0].verify_only
        assert len(consumer._queue) == 1
    assert not consumer._tasks and not consumer._queue and not consumer._leases.owned
    assert not await redis_client.exists(owner_key(STREAM))
    assert (await redis_client.xpending(STREAM, INBOUND_GROUP))["pending"] == 1


async def test_foreign_tenant_event_is_quarantined_before_resolve(
    redis_client: Redis, catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    consumer, _ = _gateway(redis_client, console, catalog, "only")
    await consumer.ensure_groups()
    await consumer._leases.balance()
    pub = InboundPublisher(redis_client, shards=1, stream_maxlen=3, lost_after_sec=5)
    await pub.publish(_event().model_copy(update={"tenant_id": "other", "text": "question"}))
    [entry] = await consumer._leases.read([STREAM], 1)
    assert await consumer._process(inbound_streams._Delivery(entry))
    assert not console.resolve_calls
    [(_, dead)] = await redis_client.xrange(inbound_streams.INBOUND_DEAD_STREAM)
    assert dead["error"] == "TENANT_MISMATCH"
    await consumer.stop()


async def test_ownership_checks_share_one_snapshot_only_until_request_is_sent(
    redis_client: Redis, catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    consumer, _ = _gateway(redis_client, FakeConsoleClient(), catalog, "first")
    await consumer.ensure_groups()
    await consumer._leases.balance()
    pub = InboundPublisher(redis_client, shards=1, stream_maxlen=4, lost_after_sec=5)
    await pub.publish(_event())
    await pub.publish(_event().model_copy(update={"text": "/stop"}))
    batch = await consumer._leases.read(list(consumer._stream_keys()), 2)
    assert len(batch) == 2
    calls = Mock(wraps=redis_client.mget)
    monkeypatch.setattr(redis_client, "mget", calls)
    assert all(await asyncio.gather(*(consumer._owns(item) for item in batch)))
    assert calls.call_count == 1
    await redis_client.delete(owner_key(batch[0].shard.key))
    assert await asyncio.gather(*(consumer._owns(item) for item in batch)) == [False, True]
    assert calls.call_count == 2
    await consumer.stop()
