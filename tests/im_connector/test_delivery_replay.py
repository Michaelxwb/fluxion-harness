"""Delivery receipt state machine: intent -> final, abort retains fencing, owner/epoch scoped."""

from __future__ import annotations

import json
import os
import uuid

import pytest
from muad_common import SharedSettings
from muad_contracts import DeliveryPart
from muad_im_connector.outbound import CommandResult, CommandStatus
from muad_im_connector.reply_store import ReplyStore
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


def _key() -> str:
    return f"execution:{uuid.uuid4()}:final"


async def test_start_writes_intent_and_never_overwrites_existing(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", _key()
    owner_a, owner_b = uuid.uuid4().hex, uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_a,
        delivery_epoch=2, command_id="cmd-a", bot_lease_epoch=7,
    ) is True
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None
    assert receipt["phase"] == "intent"
    assert receipt["ordered_fingerprint"] == "a" * 64
    assert not await store.renew_delivery_intent(
        tenant_id=tenant, delivery_key=key, owner=owner_a, delivery_epoch=2, fingerprint="b" * 64
    )
    assert not await store.finish_delivery_attempt(
        tenant_id=tenant, delivery_key=key, owner=owner_a, delivery_epoch=2, fingerprint="b" * 64,
        status="DELIVERED", dispatched=True,
    )
    assert not await store.abort_delivery_attempt(
        tenant_id=tenant, delivery_key=key, owner=owner_a, delivery_epoch=2, fingerprint="b" * 64
    )
    assert receipt["status"] == "UNKNOWN"
    assert receipt["delivery_epoch"] == "2"
    assert receipt["delivery_owner"] == owner_a
    assert receipt["delivery_command_id"] == "cmd-a"
    assert int(receipt["intent_deadline_ms"]) > 0

    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_b,
        delivery_epoch=3, command_id="cmd-b", bot_lease_epoch=7,
    ) is False

    # Expired intent is still not replaceable: unknown outcome must not auto-resend.
    await redis.hset(store.delivery_key(tenant, key), "intent_deadline_ms", "1")
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_b,
        delivery_epoch=3, command_id="cmd-b", bot_lease_epoch=7,
    ) is False
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None and receipt["delivery_owner"] == owner_a


async def test_finish_is_owner_and_epoch_scoped_and_idempotent(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", _key()
    owner_a, owner_b = uuid.uuid4().hex, uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_a,
        delivery_epoch=2, command_id="cmd-a", bot_lease_epoch=7,
    ) is True
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_b,
        delivery_epoch=2, status="UNKNOWN", dispatched=True,
    ) is False
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_a,
        delivery_epoch=1, status="UNKNOWN", dispatched=True,
    ) is False

    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_a,
        delivery_epoch=2, status="DELIVERED", code="OK", detail="first", route_key="sent-route",
        dispatched=True,
    ) is True
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_a,
        delivery_epoch=2, status="DELIVERED", code="CHANGED", detail="second", route_key="changed",
        dispatched=True,
    ) is True
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None
    assert receipt["phase"] == "final"
    assert receipt["status"] == "DELIVERED"
    assert receipt["detail"] == "first"
    assert receipt["route_key"] == "sent-route"
    assert receipt["dispatched"] == "1"
    assert "intent_deadline_ms" not in receipt

    # Different final status from the same owner/epoch is rejected.
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_a,
        delivery_epoch=2, status="FAILED", dispatched=True,
    ) is False


async def test_final_write_cannot_bump_epoch_or_overwrite_another_owner(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", _key()
    owner = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=1, command_id="cmd-1", bot_lease_epoch=7,
    ) is True
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=1, status="UNKNOWN", dispatched=True,
    ) is True
    # No open intent: higher-epoch finish cannot overwrite a final fact.
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=5, status="DELIVERED", dispatched=True,
    ) is False
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=uuid.uuid4().hex,
        delivery_epoch=1, status="UNKNOWN", dispatched=True,
    ) is False
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None and receipt["delivery_epoch"] == "1"
    assert receipt["status"] == "UNKNOWN"


async def test_abort_retains_epoch_floor_and_allows_same_command_reclaim(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", _key()
    owner_a = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_a,
        delivery_epoch=5, command_id="cmd-5", bot_lease_epoch=7,
    ) is True
    assert await store.abort_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_a,
        delivery_epoch=5, code="LEASE_LOST", detail="fenced before send",
    ) is True
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None
    assert receipt["phase"] == "aborted"
    assert receipt["status"] == "FAILED"
    assert receipt["blocking"] == "0"
    assert receipt["dispatched"] == "0"
    assert receipt["delivery_epoch"] == "5"
    assert receipt["delivery_command_id"] == "cmd-5"

    # Same command + same epoch may re-claim via CAS; a lower epoch never can.
    owner_b = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_b,
        delivery_epoch=3, command_id="cmd-3", bot_lease_epoch=7,
    ) is False
    assert await store.start_delivery_attempt(
        fingerprint="b" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_b,
        delivery_epoch=5, command_id="cmd-5", bot_lease_epoch=7,
        expected_epoch="5", expected_command_id="cmd-5",
    ) is False
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner_b,
        delivery_epoch=5, command_id="cmd-5", bot_lease_epoch=7,
        expected_epoch="5", expected_command_id="cmd-5",
    ) is True
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None and receipt["phase"] == "intent"
    assert receipt["delivery_owner"] == owner_b
    assert receipt["delivery_epoch"] == "5"


async def test_renew_extends_live_intent_and_never_resurrects_expired(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", _key()
    owner = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=1, command_id="cmd-1", bot_lease_epoch=7,
    ) is True
    first = int((await store.delivery_receipt(tenant_id=tenant, delivery_key=key))["intent_deadline_ms"])  # type: ignore[index]
    assert await store.renew_delivery_intent(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner, delivery_epoch=1, intent_ttl_sec=600,
    ) is True
    second = int((await store.delivery_receipt(tenant_id=tenant, delivery_key=key))["intent_deadline_ms"])  # type: ignore[index]
    assert second >= first
    assert await store.renew_delivery_intent(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=uuid.uuid4().hex,
        delivery_epoch=1, intent_ttl_sec=600,
    ) is False
    await redis.hset(store.delivery_key(tenant, key), "intent_deadline_ms", "1")
    assert await store.renew_delivery_intent(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner, delivery_epoch=1,
    ) is False


async def test_failed_dispatched_record_retries_only_by_new_higher_epoch_command(
    redis: Redis,
) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", _key()
    owner = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=1, command_id="cmd-1", bot_lease_epoch=7,
    ) is True
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=1, status="FAILED", code="40008", parts=(),
        dispatched=True,
    ) is True
    # Same command cannot re-claim a dispatched failure (only settlement replay).
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=uuid.uuid4().hex,
        delivery_epoch=1, command_id="cmd-1", bot_lease_epoch=7,
        expected_epoch="1", expected_command_id="cmd-1",
    ) is False
    # Higher-epoch new command CAS-replaces after validation.
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=uuid.uuid4().hex,
        delivery_epoch=2, command_id="cmd-2", bot_lease_epoch=7,
        expected_epoch="1", expected_command_id="cmd-1",
    ) is True


async def test_successful_receipt_replays_without_a_new_send(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", _key()
    owner = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=2, command_id="cmd-1", bot_lease_epoch=7,
    ) is True
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=2, status="DELIVERED", code="OK", detail="first",
        dispatched=True,
    ) is True
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None
    assert receipt["status"] == "DELIVERED"
    assert receipt["delivery_epoch"] == "2"
    assert receipt["blocking"] == "1"
    assert json.loads(receipt["parts"]) == []


async def test_final_parts_and_blocking_flags(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", _key()
    owner = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=1, command_id="cmd-1", bot_lease_epoch=7,
    ) is True
    parts = (
        DeliveryPart(kind="TEXT", ordinal=0, status="DELIVERED"),
        DeliveryPart(kind="ATTACHMENT", ordinal=1, status="FAILED", reason_code="X"),
        DeliveryPart(kind="ATTACHMENT", ordinal=2, status="CANCELLED", reason_code="NOT_ATTEMPTED"),
    )
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=1, status="FAILED", parts=parts, dispatched=True,
    ) is True
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None
    assert receipt["blocking"] == "1"
    assert [p["status"] for p in json.loads(receipt["parts"])] == [
        "DELIVERED", "FAILED", "CANCELLED",
    ]


async def test_final_failure_never_reclaims_same_command(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", _key()
    owner = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=1, command_id="cmd-1", bot_lease_epoch=7,
    ) is True
    assert await store.finish_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=owner,
        delivery_epoch=1, status="FAILED", code="ARTIFACT_TOO_SMALL",
        dispatched=False,
    ) is True
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=uuid.uuid4().hex,
        delivery_epoch=1, command_id="cmd-1", bot_lease_epoch=7,
        expected_epoch="1", expected_command_id="cmd-1",
    ) is False
    # A new command at a higher epoch may still retry a definite pre-dispatch failure.
    assert await store.start_delivery_attempt(
        fingerprint="a" * 64,
        tenant_id=tenant, delivery_key=key, owner=uuid.uuid4().hex,
        delivery_epoch=2, command_id="cmd-2", bot_lease_epoch=7,
        expected_epoch="1", expected_command_id="cmd-1",
    ) is True


def test_command_result_payload_keeps_parts_for_redis_replay() -> None:
    result = CommandResult(
        command_id="cmd-1",
        status=CommandStatus.FAILED,
        code="COMMAND_EXECUTION_FAILED",
        parts=(
            DeliveryPart(kind="TEXT", ordinal=0, status="DELIVERED"),
            DeliveryPart(kind="ATTACHMENT", ordinal=1, status="FAILED", reason_code="X"),
            DeliveryPart(kind="ATTACHMENT", ordinal=2, status="CANCELLED", reason_code="NOT_ATTEMPTED"),
        ),
    )
    payload = result.payload()
    assert [part["status"] for part in payload["parts"]] == [
        "DELIVERED",
        "FAILED",
        "CANCELLED",
    ]
    assert payload["status"] == "FAILED"


@pytest.mark.parametrize("damage", ["reorder", "missing", "conflict", "no_route"])
async def test_replay_recovers_credible_slots_without_rebuilding_route(
    redis: Redis, damage: str,
) -> None:
    from muad_contracts.im import DeliveryKind
    from muad_im_connector.lease import RedisLeaseManager
    from muad_im_connector.outbound import CommandExecutor

    from tests.acceptance.im_gateway.test_connector_primitives import (
        RecordingChannel,
        _artifact_ref,
        _command,
    )

    key, bot = _key(), uuid.uuid4().hex
    command = _command(
        DeliveryKind.TEXT, delivery_key=key, bot_id=bot, delivery_epoch=1, text="",
        attachments=(_artifact_ref("a"), _artifact_ref("b")),
    )
    manager = RedisLeaseManager(redis, owner_id=uuid.uuid4().hex, ttl_sec=10.0)
    lease = await manager.acquire(command.tenant_id, bot)
    assert lease
    adapter, store = RecordingChannel(bot=bot), ReplyStore(redis)
    executor = CommandExecutor(
        adapter=adapter, leases=manager, replies=store, owner_id=manager.owner_id,
    )
    record = store.delivery_key(command.tenant_id, key)
    try:
        first = await executor.execute(command)
        parts = [p.model_dump(mode="json") for p in first.parts]
        if damage == "no_route":
            await redis.hdel(record, "route_key")
        else:
            corrupt = {
                "reorder": parts[::-1], "missing": parts[:1],
                "conflict": [*parts, {**parts[1], "status": "FAILED"}],
            }[damage]
            await redis.hset(record, "parts", json.dumps(corrupt))
        retry = command.model_copy(update={"command_id": uuid.uuid4(), "delivery_epoch": 2})
        for replay in (await executor.execute(retry), await executor.replay_expired(retry)):
            assert replay is not None
            assert replay.status.value == ("DELIVERED" if damage == "no_route" else "UNKNOWN")
            assert replay.route_key == ("" if damage == "no_route" else first.route_key)
            second = "UNKNOWN" if damage in {"missing", "conflict"} else "DELIVERED"
            assert [part.status for part in replay.parts] == ["DELIVERED", second]
        assert len(adapter.artifacts or ()) == 2
    finally:
        await manager.release(lease)
        await redis.delete(record)
