"""Binding rejection through the real Redis consumer group and dedupe store."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fakes import FakeConsoleClient, FakeRuntimeClient
from muad_api import AppError
from muad_api.catalog import MessageCatalog
from muad_api.error_codes import ErrorCode
from muad_contracts.im import InboundEvent, inbound_stream_key_for_shard
from muad_im_gateway.application.inbound import InboundPipeline
from muad_im_gateway.application.inbound_streams import (
    ENTRY_ATTEMPTS_PREFIX,
    INBOUND_DEAD_STREAM,
    INBOUND_GROUP,
    InboundStreamConsumer,
)
from muad_im_gateway.channels.base import ChannelRegistry
from muad_im_gateway.channels.fake import FakeChannelAdapter
from muad_im_gateway.infrastructure.dedupe import RedisDedupeStore
from redis.asyncio import Redis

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
) -> tuple[InboundStreamConsumer, FakeChannelAdapter]:
    adapter = FakeChannelAdapter()
    registry = ChannelRegistry()
    registry.register(adapter)
    pipeline = InboundPipeline(
        dedupe=RedisDedupeStore(redis),
        console=console,
        runtime=FakeRuntimeClient(),
        catalog=catalog,
        tenant_id="tenant-1",
    )
    return InboundStreamConsumer(
        redis,
        registry=registry,
        pipeline=pipeline,
        shards=1,
        max_inflight=1,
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
    await consumer._process(stream, read_id, fields)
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
    assert not await redis_client.exists(f"{ENTRY_ATTEMPTS_PREFIX}{entry_id}")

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
    assert await redis_client.get(f"{ENTRY_ATTEMPTS_PREFIX}{entry_id}") == "1"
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
    await second._process(_STREAM, claimed_id, fields)

    assert (await redis_client.xpending(_STREAM, INBOUND_GROUP))["pending"] == 0
    assert not await redis_client.exists(f"{ENTRY_ATTEMPTS_PREFIX}{entry_id}")
    assert console.bind_keys == [event.external_message_id] * 2
    assert [message.text for _, message in second_adapter.sent] == ["绑定成功"]
