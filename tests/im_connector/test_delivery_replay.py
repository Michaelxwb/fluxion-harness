"""TASK-005: Connector send-side placement is atomic and owner-scoped."""

from __future__ import annotations

import asyncio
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


async def test_atomic_placement_allows_only_one_sender(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", f"execution:{uuid.uuid4()}:final"
    first, second = uuid.uuid4().hex, uuid.uuid4().hex

    assert await store.reserve_delivery(
        tenant_id=tenant, delivery_key=key, owner=first
    ) is True
    assert await store.reserve_delivery(
        tenant_id=tenant, delivery_key=key, owner=second
    ) is False, "an in-flight command must not get a second sender"
    assert await store.release_delivery(
        tenant_id=tenant, delivery_key=key, owner=second
    ) is False, "only the owner may release"
    assert await store.release_delivery(
        tenant_id=tenant, delivery_key=key, owner=first
    ) is True
    assert await store.reserve_delivery(
        tenant_id=tenant, delivery_key=key, owner=second
    ) is True, "released placement may be retried"


async def test_placement_expires_and_keeps_target_scope(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", f"execution:{uuid.uuid4()}:final"
    first, second = uuid.uuid4().hex, uuid.uuid4().hex

    assert await store.reserve_delivery(
        tenant_id=tenant,
        delivery_key=key,
        target_key="WECOM:a",
        owner=first,
        ttl_sec=1,
    )
    assert await store.reserve_delivery(
        tenant_id=tenant,
        delivery_key=key,
        target_key="WECOM:b",
        owner=second,
        ttl_sec=1,
    ), "different targets must not share a placement"
    await asyncio.sleep(1.1)
    assert await store.reserve_delivery(
        tenant_id=tenant,
        delivery_key=key,
        target_key="WECOM:a",
        owner=second,
        ttl_sec=30,
    ), "expired placement must be reclaimable"


async def test_successful_receipt_replays_without_a_new_send(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", f"execution:{uuid.uuid4()}:final"
    await store.remember_delivery(
        tenant_id=tenant,
        delivery_key=key,
        delivery_epoch=2,
        status="DELIVERED",
        code="OK",
        detail="first",
    )
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None
    assert receipt["status"] == "DELIVERED"
    assert receipt["delivery_epoch"] == "2"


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


async def test_receipt_epoch_is_monotonic_on_write(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant, key = f"t-{uuid.uuid4()}", f"execution:{uuid.uuid4()}:final"
    await store.remember_delivery(
        tenant_id=tenant,
        delivery_key=key,
        delivery_epoch=5,
        status="DELIVERED",
        detail="latest",
    )
    await store.remember_delivery(
        tenant_id=tenant,
        delivery_key=key,
        delivery_epoch=2,
        status="FAILED",
        detail="stale",
        parts=(DeliveryPart(kind="ATTACHMENT", ordinal=1, status="FAILED"),),
    )
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None
    assert receipt["delivery_epoch"] == "5"
    assert receipt["status"] == "DELIVERED"
    assert receipt["detail"] == "latest"
    await store.remember_delivery(
        tenant_id=tenant,
        delivery_key=key,
        delivery_epoch=5,
        status="DELIVERED",
        detail="same epoch final",
    )
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None and receipt["detail"] == "same epoch final"


async def test_start_attempt_atomically_checks_placement_and_receipt(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant = f"t-{uuid.uuid4()}"
    key = f"execution:{uuid.uuid4()}:final"
    owner_a = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        tenant_id=tenant,
        delivery_key=key,
        owner=owner_a,
        delivery_epoch=2,
        code="X",
        detail="attempt",
    ) is True
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None
    assert receipt["status"] == "UNKNOWN"
    assert receipt["delivery_epoch"] == "2"
    assert receipt["delivery_owner"] == owner_a

    # Placement expired / taken over: another owner cannot overwrite UNKNOWN intent.
    await redis.delete(store.delivery_inflight_key(tenant, key))
    owner_b = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        tenant_id=tenant,
        delivery_key=key,
        owner=owner_b,
        delivery_epoch=3,
        code="X",
        detail="stale",
    ) is False
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None and receipt["delivery_epoch"] == "2"
    assert receipt["delivery_owner"] == owner_a

    assert await store.remember_delivery(
        tenant_id=tenant,
        delivery_key=key,
        delivery_epoch=2,
        status="DELIVERED",
        detail="done",
        delivery_owner=owner_a,
    ) is True
    owner_c = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        tenant_id=tenant,
        delivery_key=key,
        owner=owner_c,
        delivery_epoch=4,
        code="X",
        detail="too late",
    ) is False


async def test_progress_parts_are_incremental_and_finalized(redis: Redis) -> None:
    store = ReplyStore(redis)
    tenant = f"t-{uuid.uuid4()}"
    key = f"execution:{uuid.uuid4()}:final"
    owner = uuid.uuid4().hex
    assert await store.start_delivery_attempt(
        tenant_id=tenant,
        delivery_key=key,
        owner=owner,
        delivery_epoch=1,
    ) is True
    first = DeliveryPart(kind="TEXT", ordinal=0, status="DELIVERED")
    second = DeliveryPart(kind="ATTACHMENT", ordinal=1, status="DELIVERED")
    assert await store.record_delivery_part(
        tenant_id=tenant, delivery_key=key, owner=owner, delivery_epoch=1, part=first
    ) is True
    assert await store.record_delivery_part(
        tenant_id=tenant, delivery_key=key, owner=owner, delivery_epoch=1, part=second
    ) is True
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None
    import json

    assert [item["ordinal"] for item in json.loads(receipt["parts"])] == [0, 1]
    assert "part:0" not in receipt

    assert await store.remember_delivery(
        tenant_id=tenant,
        delivery_key=key,
        delivery_epoch=1,
        status="DELIVERED",
        parts=(first, second),
        delivery_owner=owner,
    ) is True
    raw = await redis.hgetall(store.delivery_key(tenant, key))
    assert not any(name.startswith("part:") for name in raw)
    receipt = await store.delivery_receipt(tenant_id=tenant, delivery_key=key)
    assert receipt is not None and receipt["status"] == "DELIVERED"
