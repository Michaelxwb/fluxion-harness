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
from muad_im_gateway.application.inbound import _BacklogLimits
from muad_im_gateway.application.inbound_ownership import Entry, Shard, heartbeat_key, owner_key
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


@pytest.mark.parametrize("committed", [True, False])
async def test_lost_ack_releases_only_entries_no_longer_pending(
    redis_client: Redis, catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch, committed: bool,
) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    consumer, _ = _gateway(redis_client, FakeConsoleClient(), catalog, "ack")
    await consumer.ensure_groups()
    await consumer._leases.balance()
    entry = await redis_client.xadd(STREAM, {"event": "malformed"})
    assert await consumer._read_lane(False)
    execute = redis_client.eval

    async def disconnect(script: str, *args: str) -> object:
        if script == inbound_streams._ACK:
            if committed:
                assert await execute(script, *args) == 1
            raise RedisConnectionError("ack lost")
        return await execute(script, *args)

    monkeypatch.setattr(redis_client, "eval", disconnect)
    consumer._dispatch_ready()
    await asyncio.gather(*consumer._tasks)
    assert (await redis_client.xpending(STREAM, INBOUND_GROUP))["pending"] == int(not committed)
    await consumer._retry_pending()
    assert consumer._room(False) == int(committed)
    if not committed:
        assert not consumer._queue[STREAM, entry].entry.ready
        await redis_client.xclaim(STREAM, INBOUND_GROUP, "old", 0, [entry], idle=90_000)
        await consumer._retry_pending()
        assert consumer._queue[STREAM, entry].entry.ready
    await consumer.stop()


async def test_prefetch_respects_route_limit_and_drains_in_order(
    redis_client: Redis, catalog: MessageCatalog,
) -> None:
    from muad_im_gateway.application.inbound_ownership import InboundOwnership

    console, runtime = FakeConsoleClient(), FakeRuntimeClient()
    console.resolve_response = resolved_response()
    consumer, _ = _gateway(redis_client, console, catalog, "fair", runtime, limit=4)
    consumer._leases = InboundOwnership(redis_client, "fair", 2)
    consumer._backlog.limits = _BacklogLimits(4, 1, 1)
    await consumer.ensure_groups()
    await consumer._leases.balance()
    keys = []
    for i in range(4):
        event = _event().model_copy(update={"text": f"q{i}"})
        keys.append(event.external_message_id)
        await redis_client.xadd(STREAM, {"event": event.model_dump_json()})
    for _ in range(4):
        await consumer._read_lane(False)
    assert len(consumer._queue) == 1
    other = _event().model_copy(update={"text": "B", "external_user_id": "other"})
    await redis_client.xadd(inbound_stream_key_for_shard(1), {"event": other.model_dump_json()})
    consumer._readable.add(False)
    assert await consumer._read_lane(False)
    assert len(consumer._queue) == 2
    async with _running(consumer):
        await _until(lambda: len(runtime.run_keys) == 5 and not consumer._tasks)
    assert runtime.run_keys.index(other.external_message_id) < 4
    assert [key for key in runtime.run_keys if key in keys] == keys
    assert not (await redis_client.xpending(STREAM, INBOUND_GROUP))["pending"]


async def test_reclaimed_stop_with_no_decision_does_not_consume_fresh_budget(
    redis_client: Redis, catalog: MessageCatalog,
) -> None:
    import json

    import httpx
    from muad_im_gateway.application.runtime_client import RuntimeClient

    calls: list[bool] = []

    def decide(request: httpx.Request) -> httpx.Response:
        verify = json.loads(request.content)["command"]["verify_only"]
        calls.append(verify)
        if verify:
            return httpx.Response(204)
        return httpx.Response(200, json={"data": {"status": "CANCELLED"}})

    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    client = RuntimeClient("http://runtime", transport=httpx.MockTransport(decide))
    consumer, _ = _gateway(redis_client, console, catalog, "stop", client)
    consumer._backlog.limits = _BacklogLimits(4, 1, 1)
    await consumer.ensure_groups()
    stream = inbound_stream_key_for_shard(0, stop=True)
    old, more, new = (_event().model_copy(update={"text": "/stop"}) for _ in range(3))
    ids = [await redis_client.xadd(stream, {"event": item.model_dump_json()}) for item in (old, more)]
    await redis_client.xreadgroup(INBOUND_GROUP, "old", {stream: ">"})
    await redis_client.xclaim(stream, INBOUND_GROUP, "old", 0, ids, idle=90_000)
    await consumer._leases.balance()
    await consumer._read_lane(True)
    consumer._dispatch_ready()
    await asyncio.gather(*consumer._tasks)
    await redis_client.xadd(stream, {"event": new.model_dump_json()})
    consumer._readable.add(True)
    assert await consumer._read_lane(True)
    consumer._dispatch_ready()
    await asyncio.gather(*consumer._tasks)
    assert calls == [True, False]
    assert (await redis_client.xpending(stream, INBOUND_GROUP))["pending"] == 2
    assert await consumer._read_lane(True)
    consumer._dispatch_ready()
    await asyncio.gather(*consumer._tasks)
    assert calls == [True, False, True]
    await consumer.stop()
    await client.aclose()


async def test_hot_route_spans_multiple_pages_without_hiding_its_neighbour(
    redis_client: Redis, catalog: MessageCatalog,
) -> None:
    console, runtime = FakeConsoleClient(), FakeRuntimeClient()
    console.resolve_response = resolved_response()
    consumer, _ = _gateway(redis_client, console, catalog, "fair", runtime, limit=4)
    consumer._backlog.limits = _BacklogLimits(4, 1, 1)
    await consumer.ensure_groups()
    await consumer._leases.balance()
    events = [_event().model_copy(update={"text": str(i)}) for i in range(36)]
    events[-1] = events[-1].model_copy(update={"external_user_id": "B"})
    pipe = redis_client.pipeline(transaction=False)
    for event in events:
        pipe.xadd(STREAM, {"event": event.model_dump_json()})
    await pipe.execute()
    for _ in range(len(events)):
        if not await consumer._read_lane(False):
            break
    assert len(consumer._queue) == 2
    async with _running(consumer):
        await _until(lambda: len(runtime.run_keys) == len(events) and not consumer._tasks)
    assert runtime.run_keys[1] == events[-1].external_message_id
    assert runtime.run_keys[:1] + runtime.run_keys[2:] == [e.external_message_id for e in events[:-1]]
    assert not (await redis_client.xpending(STREAM, INBOUND_GROUP))["pending"]


async def test_one_free_slot_rotates_over_all_busy_shards(
    redis_client: Redis, catalog: MessageCatalog,
) -> None:
    from muad_im_gateway.application.inbound_ownership import InboundOwnership

    consumer, _ = _gateway(redis_client, FakeConsoleClient(), catalog, "fair")
    consumer._leases = InboundOwnership(redis_client, "rotate", 3)
    await consumer.ensure_groups()
    await consumer._leases.balance()
    for i in range(3):
        for _ in range(4):
            await redis_client.xadd(inbound_stream_key_for_shard(i), {"event": "invalid"})
    received = []
    for _ in range(6):
        assert await consumer._read_lane(False)
        received.extend(stream for stream, _ in consumer._queue)
        consumer._dispatch_ready()
        await asyncio.gather(*consumer._tasks)
    assert received == [inbound_stream_key_for_shard(i) for i in range(3)] * 2
    await consumer.stop()


async def test_deferred_rescan_does_not_requeue_a_concurrently_acked_delivery(
    redis_client: Redis, catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    consumer, _ = _gateway(redis_client, console, catalog, "race", limit=8)
    consumer._backlog.limits = _BacklogLimits(8, 2, 1)
    await consumer.ensure_groups()
    await consumer._leases.balance()
    ids = []
    for user in ("a", "a", "a", "b"):
        event = _event().model_copy(update={"text": "hello", "external_user_id": user})
        ids.append(await redis_client.xadd(STREAM, {"event": event.model_dump_json()}))
    assert await consumer._read_lane(False)
    ack, pending = consumer._ack, consumer._leases.pending
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_ack(stream: str, entry_id: str, token: str) -> bool:
        if entry_id == ids[-1]:
            entered.set()
            await release.wait()
        return await ack(stream, entry_id, token)

    async def delayed(shard: Shard, room: int, idle_ms: int) -> list[Entry]:
        rows = await pending(shard, room, idle_ms)
        assert [row.id for row in rows] == ids[2:]
        release.set()
        await asyncio.wait_for(asyncio.gather(*consumer._tasks), 2)
        return rows

    monkeypatch.setattr(consumer, "_ack", hold_ack)
    monkeypatch.setattr(consumer._leases, "pending", delayed)
    try:
        consumer._dispatch_ready()
        await asyncio.wait_for(entered.wait(), 2)
        await _until(lambda: (STREAM, ids[0]) not in consumer._queue)
        assert await consumer._read_lane(False)
        assert [key[1] for key in consumer._queue] == ids[1:3]
        assert consumer._queue[STREAM, ids[2]].entry.ready
    finally:
        await consumer.stop()


async def test_deferred_same_reader_old_lease_still_needs_idle_claim(
    redis_client: Redis, catalog: MessageCatalog,
) -> None:
    consumer, _ = _gateway(redis_client, FakeConsoleClient(), catalog, "rejoin", limit=4)
    consumer._backlog.limits = _BacklogLimits(4, 1, 1)
    await consumer.ensure_groups()
    for _ in range(2):
        await redis_client.xadd(STREAM, {"event": _event().model_dump_json()})
    [(stream, [(first, _), (second, _)])] = await redis_client.xreadgroup(
        INBOUND_GROUP, consumer._leases.reader, {STREAM: ">"}
    )
    await consumer._leases.balance()
    assert await consumer._read_lane(False)
    assert not consumer._queue[stream, first].entry.ready
    assert await redis_client.xack(stream, INBOUND_GROUP, first) == 1
    await consumer._retry_pending()
    assert await consumer._read_lane(False)
    assert not consumer._queue[stream, second].entry.ready
    await redis_client.xclaim(stream, INBOUND_GROUP, "old", 0, [second], idle=90_000)
    await consumer._retry_pending()
    assert consumer._queue[stream, second].entry.ready
    await consumer.stop()


@pytest.mark.parametrize("previous", ["/new", "/stop"])
async def test_fresh_stop_bypasses_an_inflight_command_or_verification(
    redis_client: Redis, catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch, previous: str,
) -> None:
    from unittest.mock import AsyncMock

    console, runtime = FakeConsoleClient(), FakeRuntimeClient()
    consumer, _ = _gateway(redis_client, console, catalog, "stop", runtime)
    consumer._backlog.limits = _BacklogLimits(1, 1, 1)
    entered = asyncio.Event()

    async def resolve(*args: object, **kwargs: object) -> object:
        if not entered.is_set():
            entered.set()
            await asyncio.Event().wait()
        return resolved_response()

    monkeypatch.setattr(console, "resolve", AsyncMock(side_effect=resolve))
    await consumer.ensure_groups()
    stop = inbound_stream_key_for_shard(0, stop=True)
    old = _event().model_copy(update={"text": previous})
    key = stop if previous == "/stop" else STREAM
    entry = await redis_client.xadd(key, {"event": old.model_dump_json()})
    if key == stop:
        await redis_client.xreadgroup(INBOUND_GROUP, "old", {key: ">"})
        await redis_client.xclaim(key, INBOUND_GROUP, "old", 0, [entry], idle=90_000)
    await consumer._leases.balance()
    try:
        assert await consumer._read_lane(key == stop)
        consumer._dispatch_ready()
        await asyncio.wait_for(entered.wait(), 2)
        new = _event().model_copy(update={"text": "/stop"})
        await redis_client.xadd(stop, {"event": new.model_dump_json()})
        consumer._readable.add(True)
        assert await consumer._read_lane(True)
        consumer._dispatch_ready()
        assert len(consumer._tasks) == 2
        await _until(lambda: bool(runtime.stop_commands))
        assert runtime.stop_commands[0].message_id == new.external_message_id
        assert not runtime.stop_commands[0].verify_only
    finally:
        await consumer.stop()


@pytest.mark.parametrize("acked", [True, False])
async def test_shutdown_during_pending_retry_does_not_revive_or_delete_stale_queue(
    redis_client: Redis, catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch, acked: bool,
) -> None:
    consumer, _ = _gateway(redis_client, FakeConsoleClient(), catalog, "shutdown")
    await consumer.ensure_groups()
    entry = await redis_client.xadd(STREAM, {"event": "broken"})
    await redis_client.xreadgroup(INBOUND_GROUP, "old", {STREAM: ">"})
    await consumer._leases.balance()
    assert await consumer._read_lane(False)
    if acked:
        await redis_client.xack(STREAM, INBOUND_GROUP, entry)
    else:
        await redis_client.xclaim(STREAM, INBOUND_GROUP, "old", 0, [entry], idle=90_000)
    retry = consumer._leases.retry

    async def delayed(shard: Shard, ids: list[str], idle_ms: int) -> tuple[list[Entry], list[str]]:
        result = await retry(shard, ids, idle_ms)
        await consumer.stop()
        return result

    monkeypatch.setattr(consumer._leases, "retry", delayed)
    await consumer._retry_pending()
    assert not consumer._queue
    assert (await redis_client.xpending(STREAM, INBOUND_GROUP))["pending"] == int(not acked)
