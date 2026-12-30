"""Binding rejection through the real Redis consumer group and dedupe store."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fakes import FakeConsoleClient, FakeRuntimeClient, admission_headers, resolved_response
from muad_api import AppError
from muad_api.catalog import MessageCatalog
from muad_api.error_codes import ErrorCode
from muad_contracts.im import InboundEvent, inbound_stream_key_for_shard
from muad_contracts.webchat import ADMISSION_RUN_ID_HEADER
from muad_im_gateway.application.inbound import InboundPipeline
from muad_im_gateway.application.inbound_ownership import Entry, Shard, heartbeat_key, owner_key
from muad_im_gateway.application.inbound_streams import (
    ENTRY_ATTEMPTS_PREFIX,
    INBOUND_DEAD_STREAM,
    INBOUND_GROUP,
    InboundStreamConsumer,
    _Delivery,
    _envelope,
)
from muad_im_gateway.application.runtime_client import RuntimeClient
from muad_im_gateway.channels.base import ChannelRegistry
from muad_im_gateway.channels.fake import FakeChannelAdapter
from muad_im_gateway.infrastructure.dedupe import RedisDedupeStore
from redis.asyncio import Redis
from redis.exceptions import RedisError

pytestmark = pytest.mark.integration

_STREAM = inbound_stream_key_for_shard(0)


@pytest.fixture
async def redis_client(isolated_datastore: object) -> AsyncIterator[Redis]:
    url = os.environ.get("REDIS_URL")
    if isolated_datastore is None or not url:
        pytest.skip("requires isolated Redis")
    async with Redis.from_url(url, decode_responses=True) as client:
        yield client


def _gateway(
    redis: Redis,
    console: FakeConsoleClient,
    catalog: MessageCatalog,
    name: str,
    runtime: RuntimeClient | FakeRuntimeClient | None = None, *, limit: int = 1,
) -> tuple[InboundStreamConsumer, FakeChannelAdapter]:
    adapter = FakeChannelAdapter()
    registry = ChannelRegistry()
    registry.register(adapter)
    pipeline = InboundPipeline(
        dedupe=RedisDedupeStore(redis),
        console=console,
        runtime=runtime or FakeRuntimeClient(),
        max_concurrent_handlers=1, runtime_reconnect_delay_sec=0,
        catalog=catalog,
        tenant_id="tenant-1",
    )
    return InboundStreamConsumer(
        redis,
        registry=registry,
        pipeline=pipeline,
        shards=1,
        max_inflight=limit,
        consumer_name=name,
    ), adapter


def _event() -> InboundEvent:
    return InboundEvent(
        event_id=uuid4(),
        channel="WECOM",
        tenant_id="tenant-1",
        bot_id="bot-1",
        external_message_id=uuid4().hex,
        external_user_id="user-1",
        text="/bind TEST",
        received_at=datetime.now(UTC),
    )


async def _drive(
    consumer: InboundStreamConsumer, stream: str, entry_id: str, fields: dict[str, str],
) -> bool:
    token = consumer._leases.reader + ":1"
    await consumer._redis.set(owner_key(stream), token, ex=60)
    await consumer._redis.set(heartbeat_key(token), "1", ex=60)
    shard = Shard(stream, token, entry_id, "", False)
    return await consumer._process(_Delivery(Entry(shard, entry_id, fields, False)))


async def _consume(
    redis: Redis,
    consumer: InboundStreamConsumer,
    name: str,
    event: InboundEvent,
) -> str:
    entry_id = await redis.xadd(_STREAM, {"event": event.model_dump_json()})
    [(stream, [(read_id, fields)])] = await redis.xreadgroup(
        INBOUND_GROUP,
        name,
        {_STREAM: ">"},
        count=1,
    )
    assert read_id == entry_id
    await _drive(consumer, stream, read_id, fields)
    return entry_id


@pytest.mark.parametrize(
    "code",
    [
        ErrorCode.BIND_CODE_INVALID,
        ErrorCode.BIND_CODE_EXPIRED,
        ErrorCode.IDENTITY_ALREADY_BOUND,
    ],
)
async def test_terminal_bind_rejection_acked_and_deduped_across_gateways(
    redis_client: Redis,
    catalog: MessageCatalog,
    code: ErrorCode,
) -> None:
    console = FakeConsoleClient()
    console.bind_error = AppError(code)
    first, first_adapter = _gateway(redis_client, console, catalog, "first")
    second, second_adapter = _gateway(redis_client, console, catalog, "second")
    await first.ensure_groups()
    event = _event()

    entry_id = await _consume(redis_client, first, "first", event)
    assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 0
    assert not await redis_client.exists(f"{ENTRY_ATTEMPTS_PREFIX}{_STREAM}:{entry_id}")

    await _consume(redis_client, second, "second", event)
    assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 0
    assert await redis_client.xlen(INBOUND_DEAD_STREAM) == 0
    assert console.bind_keys == [event.external_message_id]
    assert [message.text for _, message in first_adapter.sent] == [catalog.message(code, "zh-CN")]
    assert not second_adapter.sent


async def test_temporary_bind_failure_is_reclaimed_with_same_idempotency_key(
    redis_client: Redis,
    catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    console.bind_error = AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    first, first_adapter = _gateway(redis_client, console, catalog, "first")
    second, second_adapter = _gateway(redis_client, console, catalog, "second")
    await first.ensure_groups()
    event = _event()

    entry_id = await _consume(redis_client, first, "first", event)
    assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 1
    assert await redis_client.get(f"{ENTRY_ATTEMPTS_PREFIX}{_STREAM}:{entry_id}") == "1"
    assert not first_adapter.sent

    console.bind_error = None
    _, [(claimed_id, fields)], *_ = await redis_client.xautoclaim(
        _STREAM,
        INBOUND_GROUP,
        "second",
        min_idle_time=0,
        start_id="0-0",
        count=1,
    )
    assert claimed_id == entry_id
    await _drive(second, _STREAM, claimed_id, fields)

    assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 0
    assert not await redis_client.exists(f"{ENTRY_ATTEMPTS_PREFIX}{_STREAM}:{entry_id}")
    assert console.bind_keys == [event.external_message_id] * 2
    assert [message.text for _, message in second_adapter.sent] == ["绑定成功"]


async def _claim(redis: Redis, stream: str) -> tuple[str, dict[str, str]]:
    _, [entry], *_ = await redis.xautoclaim(
        stream, INBOUND_GROUP, "new", min_idle_time=0, start_id="0-0"
    )
    return entry


async def test_attempts_and_ack_are_scoped_to_the_original_stream(
    redis_client: Redis, catalog: MessageCatalog,
) -> None:
    other = inbound_stream_key_for_shard(1)
    console = FakeConsoleClient()
    console.bind_error = AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    first, _ = _gateway(redis_client, console, catalog, "first")
    second, _ = _gateway(redis_client, console, catalog, "new")
    counts = []
    for stream in (_STREAM, other):
        await redis_client.xgroup_create(stream, INBOUND_GROUP, id="0", mkstream=True)
        await redis_client.xadd(stream, {"event": _event().model_dump_json()}, id="5000-0")
        [(_, [(entry_id, fields)])] = await redis_client.xreadgroup(INBOUND_GROUP, "first", {stream: ">"})
        await _drive(first, stream, entry_id, fields)
        counts.append(await redis_client.get(f"{ENTRY_ATTEMPTS_PREFIX}{stream}:{entry_id}"))
    await first.stop()
    entry_id, fields = await _claim(redis_client, _STREAM)
    await _drive(second, _STREAM, entry_id, fields)
    counts.append(await redis_client.get(f"{ENTRY_ATTEMPTS_PREFIX}{_STREAM}:{entry_id}"))
    assert counts == ["1", "1", "2"]
    console.bind_error = None
    await _drive(second, _STREAM, *await _claim(redis_client, _STREAM))
    assert not await redis_client.exists(f"{ENTRY_ATTEMPTS_PREFIX}{_STREAM}:{entry_id}")
    assert await redis_client.get(f"{ENTRY_ATTEMPTS_PREFIX}{other}:{entry_id}") == "1"
    assert await redis_client.ttl(f"{ENTRY_ATTEMPTS_PREFIX}{other}:{entry_id}") > 0
    assert (await redis_client.xpending(other, INBOUND_GROUP))["pending"] == 1
    assert len(console.bind_keys) == 4


async def test_dead_records_are_reconcilable_after_ack_failure(
    redis_client: Redis, catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    consumer, _ = _gateway(redis_client, FakeConsoleClient(), catalog, "first")
    await consumer.ensure_groups()
    entry_id = await redis_client.xadd(_STREAM, {"event": "malformed"})
    await redis_client.xreadgroup(INBOUND_GROUP, "first", {_STREAM: ">"})
    with monkeypatch.context() as patch:
        patch.setattr(redis_client, "eval", AsyncMock(side_effect=RedisError("unavailable")))
        await _drive(consumer, _STREAM, entry_id, {"event": "malformed"})
        assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 1
    await _drive(consumer, _STREAM, *await _claim(redis_client, _STREAM))
    records = await redis_client.xrange(INBOUND_DEAD_STREAM)
    assert len(records) == 2
    assert {(r["stream"], r["entry_id"]) for _, r in records} == {(_STREAM, entry_id)}
    assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 0


@pytest.mark.parametrize("failure", ["missing", "malformed", "read_timeout", "proxy_502"])
async def test_uncertain_request_is_only_verified_and_never_charged(
    redis_client: Redis, catalog: MessageCatalog, failure: str,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            if failure == "read_timeout":
                raise httpx.ReadTimeout("unknown")
            if failure == "proxy_502":
                return httpx.Response(502)
            headers = admission_headers() if failure == "malformed" else {}
            if headers:
                headers[ADMISSION_RUN_ID_HEADER] = "corrupt"
            return httpx.Response(200, headers=headers, text="event: run.completed\ndata: {}\n\n")
        if len(requests) == 2:
            raise httpx.PoolTimeout("unsent")
        if len(requests) == 3:
            return httpx.Response(204)
        return httpx.Response(200, headers=admission_headers(), text="event: run.completed\ndata: {}\n\n")

    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    client = RuntimeClient("http://runtime", transport=httpx.MockTransport(respond))
    first, adapter = _gateway(redis_client, console, catalog, "first", client)
    second, other = _gateway(redis_client, console, catalog, "new", client)
    await first.ensure_groups()
    event = _event().model_copy(update={"text": "hello"})
    entry_id = await _consume(redis_client, first, "first", event)
    await first.stop()
    assert await redis_client.ttl(f"muad:im:dedupe:WECOM:{event.external_message_id}") == -1
    for _ in range(3):
        assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 1
        assert not await redis_client.exists(f"{ENTRY_ATTEMPTS_PREFIX}{_STREAM}:{entry_id}")
        await _drive(second, _STREAM, *await _claim(redis_client, _STREAM))
    await client.aclose()
    assert len(requests) == 4
    assert {r.headers["idempotency-key"] for r in requests} == {event.external_message_id}
    assert {r.headers["x-tenant-id"] for r in requests} == {"tenant-1"}
    assert {r.headers["prefer"] for r in requests[1:]} == {"replay-only"}
    assert len({r.content for r in requests}) == 1
    assert not adapter.sent and not other.sent
    assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 0
    assert await redis_client.xlen(INBOUND_DEAD_STREAM) == 0


@pytest.mark.parametrize("timeout", [True, False])
async def test_accepted_before_first_frame_reopens_only_the_original_run(
    redis_client: Redis, catalog: MessageCatalog, timeout: bool,
) -> None:
    blocked, resume = asyncio.Event(), asyncio.Event()
    requests: list[httpx.Request] = []
    headers = admission_headers()
    closed = asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            blocked.set()
            await resume.wait()
            if timeout:
                raise httpx.ReadTimeout("lost first event")
            yield b""

        async def aclose(self) -> None:
            closed.set()

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, headers=headers, stream=Body())
        assert closed.is_set()
        return httpx.Response(200, text="event: run.completed\ndata: {}\n\n")

    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    client = RuntimeClient("http://runtime", transport=httpx.MockTransport(respond))
    consumer, adapter = _gateway(redis_client, console, catalog, "first", client)
    await consumer.ensure_groups()
    event = _event().model_copy(update={"text": "hello"})
    task = asyncio.create_task(_consume(redis_client, consumer, "first", event))
    try:
        await asyncio.wait_for(blocked.wait(), timeout=2)
        assert not consumer._pipeline._handlers.locked()
        assert not any(lock.locked() for lock in consumer._pipeline._route_locks.values())
        assert await redis_client.get(f"muad:im:dedupe:WECOM:{event.external_message_id}") == "1"
    finally:
        resume.set()
        entry_id = await task
        await client.aclose()
    assert [r.method for r in requests] == ["POST", "GET"]
    assert requests[1].url.path == f"/v1/runs/{headers[ADMISSION_RUN_ID_HEADER]}/events"
    assert requests[1].url.params["after_seq"] == "0"
    assert not adapter.sent
    assert not await redis_client.exists(f"{ENTRY_ATTEMPTS_PREFIX}{_STREAM}:{entry_id}")
    assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 0
    assert await redis_client.xlen(INBOUND_DEAD_STREAM) == 0


@pytest.mark.parametrize("failure", ["pool", "busy"])
async def test_unsent_costs_one_attempt_and_definitive_rejection_requires_receipt(
    redis_client: Redis, catalog: MessageCatalog, failure: str,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if failure == "pool":
            raise httpx.PoolTimeout("not sent")
        return httpx.Response(409, json={"code": "RUN_BUSY"})

    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    client = RuntimeClient("http://runtime", transport=httpx.MockTransport(respond))
    consumer, adapter = _gateway(redis_client, console, catalog, "first", client)
    await consumer.ensure_groups()
    event = _event().model_copy(update={"text": "hello"})
    entry_id = await _consume(redis_client, consumer, "first", event)
    await client.aclose()
    expected = "1" if failure == "pool" else None
    assert await redis_client.get(f"{ENTRY_ATTEMPTS_PREFIX}{_STREAM}:{entry_id}") == expected
    assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == int(failure == "pool")
    assert await redis_client.xlen(INBOUND_DEAD_STREAM) == 0
    assert len(adapter.sent) == 1


async def test_counter_failure_keeps_pending_without_dead_letter(
    redis_client: Redis, catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = FakeConsoleClient()
    console.bind_error = AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    consumer, _ = _gateway(redis_client, console, catalog, "first")
    await consumer.ensure_groups()
    with monkeypatch.context() as patch:
        patch.setattr(redis_client, "eval", AsyncMock(side_effect=RedisError("outage")))
        entry_id = await _consume(redis_client, consumer, "first", _event())
    assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 1
    assert not await redis_client.exists(f"{ENTRY_ATTEMPTS_PREFIX}{_STREAM}:{entry_id}")
    assert await redis_client.xlen(INBOUND_DEAD_STREAM) == 0


async def test_cancel_at_reader_check_releases_unsent_message(
    redis_client: Redis, catalog: MessageCatalog,
) -> None:
    runtime, console = FakeRuntimeClient(), FakeConsoleClient()
    console.resolve_response = resolved_response()
    consumer, adapter = _gateway(redis_client, console, catalog, "first", runtime)
    envelope = _envelope(_event().model_copy(update={"text": "test"}), adapter)
    entered = asyncio.Event()

    async def checking() -> bool:
        entered.set()
        await asyncio.Event().wait()
        return True

    pipeline = consumer._pipeline
    task = asyncio.create_task(pipeline.handle_stream_event(adapter, envelope, owns=checking))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not runtime.run_keys
    assert not await redis_client.exists(f"muad:im:dedupe:WECOM:{envelope.message_id}")
    assert await pipeline.handle_stream_event(adapter, envelope, reclaimed=True)
    assert runtime.run_keys == [envelope.message_id]


@pytest.mark.parametrize("pool_busy", [True, False])
async def test_cancel_before_or_after_sending_http_request(
    redis_client: Redis, catalog: MessageCatalog, pool_busy: bool,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    connected, submitted, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    methods: list[bytes] = []

    async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        methods.append((await reader.readuntil(b"\r\n\r\n")).split(b" ", 1)[0])
        connected.set()
        await reader.read()
        writer.close()
        await writer.wait_closed()
        closed.set()

    async def submitting(request: httpx.Request) -> None:
        if request.method == "POST":
            submitted.set()

    async with await asyncio.start_server(receive, "127.0.0.1", 0) as server, httpx.AsyncClient(
        limits=httpx.Limits(max_connections=1), event_hooks={"request": [submitting]}, trust_env=False,
    ) as http:
        base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        client = RuntimeClient(base, client=http)
        consumer, adapter = _gateway(redis_client, console, catalog, "first", client)
        envelope = _envelope(_event().model_copy(update={"text": "test"}), adapter)
        holder = asyncio.create_task(http.get(base)) if pool_busy else None
        if holder:
            await asyncio.wait_for(connected.wait(), 2)
        task = asyncio.create_task(consumer._pipeline.handle_stream_event(adapter, envelope))
        await asyncio.wait_for(asyncio.gather(submitted.wait(), connected.wait()), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if holder:
            holder.cancel()
            with pytest.raises(asyncio.CancelledError):
                await holder
        await asyncio.wait_for(closed.wait(), 2)
        assert methods == ([b"GET"] if pool_busy else [b"POST"])
        ttl = await redis_client.ttl(f"muad:im:dedupe:WECOM:{envelope.message_id}")
        assert ttl == (-2 if pool_busy else -1)
