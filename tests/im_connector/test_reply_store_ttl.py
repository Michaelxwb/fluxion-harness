"""TASK-010: reply target TTL follows Run/Task limits and refreshes on use."""

from __future__ import annotations

import os
import time
import uuid

import pytest
from muad_common import SharedSettings
from muad_im_connector.reply_store import DEFAULT_MESSAGE_TTL_SEC, ReplyStore
from redis.asyncio import Redis

pytestmark = pytest.mark.integration


@pytest.fixture
async def redis() -> Redis:
    url = SharedSettings().redis_url or os.environ.get("REDIS_URL")
    assert url, "REDIS_URL must be configured"
    client = Redis.from_url(url, decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


async def test_message_ttl_is_stored_and_refreshed_on_resolve(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, bot, message = f"t-{uuid.uuid4()}", "bot", "m-1"
    await store.remember_message(
        tenant_id=tenant,
        bot_id=bot,
        message_id=message,
        reply_ref="req-1",
        epoch=7,
        ttl_sec=600,
    )
    key = ReplyStore.message_key(tenant, bot, message)
    assert 500 < await redis.ttl(key) <= 600

    await redis.expire(key, 5)
    await redis.hset(key, mapping={"expires_at": str(time.time() + 5)})
    target = await store.resolve_message(tenant_id=tenant, bot_id=bot, message_id=message)

    assert target is not None
    assert target.ttl_sec == 600
    assert await redis.ttl(key) > 500


async def test_route_ttl_is_stored_and_refreshed_on_resolve(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, bot, user = f"t-{uuid.uuid4()}", "bot", "user"
    await store.remember_message(
        message_id="m-2",
        tenant_id=tenant,
        bot_id=bot,
        external_user_id=user,
        external_conversation_id="chat",
        reply_ref="req-2",
        epoch=3,
        ttl_sec=900,
    )
    key = ReplyStore.route_key(tenant, bot, user, "chat")
    await redis.expire(key, 5)
    await redis.hset(key, mapping={"expires_at": str(time.time() + 5)})

    target = await store.resolve_route(
        tenant_id=tenant,
        bot_id=bot,
        external_user_id=user,
        external_conversation_id="chat",
    )

    assert target is not None and target.reply_ref == "req-2"
    assert target.ttl_sec == 900
    assert await redis.ttl(key) > 800


async def test_stream_ttl_is_stored_and_refreshed_on_resolve(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, run = f"t-{uuid.uuid4()}", "run-1"
    await store.remember_stream(
        tenant_id=tenant,
        run_id=run,
        stream_id="s-1",
        last_text="hello",
        epoch=4,
        ttl_sec=1200,
    )
    key = ReplyStore.stream_key(tenant, run)
    await redis.expire(key, 5)
    await redis.hset(key, mapping={"expires_at": str(time.time() + 5)})

    state = await store.resolve_stream(tenant_id=tenant, run_id=run)

    assert state["stream_id"] == "s-1"
    assert state["last_text"] == "hello"
    assert int(state["ttl_sec"]) == 1200
    assert await redis.ttl(key) > 1100


async def test_target_is_not_renewed_when_remaining_ttl_is_above_half(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, bot, message = f"t-{uuid.uuid4()}", "bot", "hot-path"
    await store.remember_message(
        tenant_id=tenant,
        bot_id=bot,
        message_id=message,
        reply_ref="req-hot",
        epoch=1,
        ttl_sec=600,
    )
    key = ReplyStore.message_key(tenant, bot, message)
    await redis.expire(key, 500)

    target = await store.resolve_message(tenant_id=tenant, bot_id=bot, message_id=message)

    assert target is not None and target.reply_ref == "req-hot"
    assert await redis.ttl(key) <= 501


async def test_six_minute_run_target_survives_and_refreshes(
    redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_im_connector import reply_store as reply_store_module

    clock = [1000.0]
    monkeypatch.setattr(reply_store_module, "_now", lambda: clock[0])
    store = ReplyStore(redis)
    tenant, bot, message = f"t-{uuid.uuid4()}", "bot", "long-run"
    await store.remember_message(
        tenant_id=tenant,
        bot_id=bot,
        message_id=message,
        reply_ref="req-long",
        epoch=1,
        ttl_sec=600,
    )

    clock[0] += 360
    first = await store.resolve_message(tenant_id=tenant, bot_id=bot, message_id=message)
    clock[0] += 300
    second = await store.resolve_message(tenant_id=tenant, bot_id=bot, message_id=message)

    assert first is not None and first.ttl_sec == 600
    assert second is not None and second.reply_ref == "req-long"
    assert second.expires_at == clock[0] + 600


async def test_old_target_without_ttl_uses_safe_default(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, bot, message = f"t-{uuid.uuid4()}", "bot", "old"
    key = ReplyStore.message_key(tenant, bot, message)
    await redis.hset(
        key,
        mapping={"reply_ref": "req-old", "epoch": 1, "expires_at": "9999999999"},
    )

    target = await store.resolve_message(tenant_id=tenant, bot_id=bot, message_id=message)

    assert target is not None and target.reply_ref == "req-old"
    assert target.ttl_sec == DEFAULT_MESSAGE_TTL_SEC
    assert 0 < await redis.ttl(key) <= DEFAULT_MESSAGE_TTL_SEC


async def test_mark_finished_keeps_message_closed_on_late_delta(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, bot, message = f"t-{uuid.uuid4()}", "bot", "finished"

    await store.mark_finished(tenant_id=tenant, bot_id=bot, message_id=message)

    assert await store.finished_kind(tenant_id=tenant, bot_id=bot, message_id=message)
    key = ReplyStore.message_key(tenant, bot, message)
    assert 0 < await redis.ttl(key) <= DEFAULT_MESSAGE_TTL_SEC


async def test_late_reply_cannot_overwrite_new_owner_targets(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant = f"t-{uuid.uuid4()}"
    for epoch, ref, message in ((2, "current", "m1"), (1, "late", "m1"), (1, "other", "m2")):
        await store.remember_message(
            tenant_id=tenant, bot_id="bot", message_id=message, external_user_id="user",
            reply_ref=ref, epoch=epoch, ttl_sec=600,
        )
    target = await store.resolve_message(tenant_id=tenant, bot_id="bot", message_id="m1")
    route = await store.resolve_route(
        tenant_id=tenant, bot_id="bot", external_user_id="user", external_conversation_id=None,
    )
    assert target and route and target.reply_ref == route.reply_ref == "current"
    assert await store.resolve_ref(tenant_id=tenant, bot_id="bot", reply_ref="late") is None
    ref_target = await store.resolve_ref(tenant_id=tenant, bot_id="bot", reply_ref="current")
    assert ref_target and ref_target.epoch == 2
