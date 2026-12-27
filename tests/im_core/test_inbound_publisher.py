"""InboundPublisher：批次多成员去重。"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

import pytest
from muad_contracts import InboundEvent
from muad_contracts.im import inbound_dedupe_key
from muad_im_core.ingress import InboundLeaseLost, InboundPublisher, PublishOutcome
from muad_im_core.streams import stream_text
from redis.asyncio import Redis


def test_stream_text_preserves_missing_values_and_strict_decoding() -> None:
    assert [stream_text(value) for value in (None, 0, "消息", "消息".encode())] == ["", "0", "消息", "消息"]
    with pytest.raises(UnicodeDecodeError):
        stream_text(b"\xff")


class _FakePipeline:
    def __init__(self, redis: _FakeRedis) -> None:
        self._redis = redis
        self._ops: list[tuple[str, str, str | None]] = []

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self._ops.append((key, value, ex))

    async def execute(self) -> list[bool]:
        for key, value, _ex in self._ops:
            self._redis.values[key] = value
        return [True for _ in self._ops]


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.xadds: list[tuple[str, dict[str, str]]] = []

    async def set(
        self, key: str, value: str, *, nx: bool = False, ex: int | None = None, **_: object
    ) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def eval(self, script: str, count: int, stream: str, *args: str) -> str:
        assert count == 1 and "INBOUND_FULL" in script
        self.xadds.append((stream, dict(zip(args[2::2], args[3::2], strict=True))))
        return "1-0"

    def pipeline(self, transaction: bool = False) -> _FakePipeline:
        return _FakePipeline(self)


def _event(message_id: str = "m1") -> InboundEvent:
    return InboundEvent(
        event_id=uuid.uuid4(),
        channel="WECOM",
        tenant_id="t",
        bot_id="b",
        external_message_id=message_id,
        external_user_id="u",
        text="x",
        received_at=datetime.now(UTC),
    )


@pytest.mark.unit
async def test_multi_identity_publish_marks_every_member() -> None:
    redis = _FakeRedis()
    publisher = InboundPublisher(redis, shards=1, stream_maxlen=100, lost_after_sec=60)

    outcome = await publisher.publish(_event("t1"), dedupe_ids=("t1", "f1", "f2"))
    assert outcome is PublishOutcome.PUBLISHED
    assert len(redis.xadds) == 1
    for message_id in ("t1", "f1", "f2"):
        assert await publisher.is_published(
            tenant_id="t", bot_id="b", message_id=message_id
        )

    assert (
        await publisher.publish(_event("f1"), dedupe_ids=("t1", "f1", "f2"))
        is PublishOutcome.DUPLICATE
    )
    assert len(redis.xadds) == 1


@pytest.mark.unit
async def test_single_identity_publish_keeps_existing_shape() -> None:
    redis = _FakeRedis()
    publisher = InboundPublisher(redis, shards=1, stream_maxlen=100, lost_after_sec=60)
    assert await publisher.publish(_event("m1")) is PublishOutcome.PUBLISHED
    assert await publisher.is_published(
        tenant_id="t", bot_id="b", message_id="m1"
    )
    assert await publisher.is_published(
        tenant_id="t", bot_id="b", message_id="other"
    ) is False


@pytest.mark.unit
async def test_partial_member_marks_are_repaired_on_retry() -> None:
    redis = _FakeRedis()
    publisher = InboundPublisher(redis, shards=1, stream_maxlen=100, lost_after_sec=60)
    await publisher.publish(_event("t1"), dedupe_ids=("t1", "f1"))
    redis.values.pop(inbound_dedupe_key("t", "b", "f1"))
    assert await publisher.publish(_event("t1"), dedupe_ids=("t1", "f1")) is PublishOutcome.DUPLICATE
    assert await publisher.is_published(tenant_id="t", bot_id="b", message_id="f1")
    assert len(redis.xadds) == 1


@pytest.mark.unit
async def test_lease_lost_during_dedupe_stops_before_xadd_and_allows_takeover() -> None:
    redis = _FakeRedis()
    publisher = InboundPublisher(redis, shards=1, stream_maxlen=100, lost_after_sec=60)
    event = _event()
    key = inbound_dedupe_key("t", "b", "m1")
    with pytest.raises(InboundLeaseLost):
        await publisher.publish(event, lease_valid=lambda: key not in redis.values)
    assert not redis.xadds
    assert redis.values[key].startswith("RECEIVED:")
    assert await publisher.publish(event, lease_valid=lambda: True) is PublishOutcome.PUBLISHED
    assert await publisher.publish(event) is PublishOutcome.DUPLICATE
    assert len(redis.xadds) == 1


@pytest.mark.integration
async def test_sweep_only_marks_unchanged_received_keys(
    isolated_datastore: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if isolated_datastore is None:
        pytest.skip("requires isolated Redis")
    async with Redis.from_url(os.environ["REDIS_URL"], decode_responses=True) as redis:
        publisher = InboundPublisher(redis, shards=1, stream_maxlen=100, lost_after_sec=60)
        published, expired, stale = [inbound_dedupe_key("t", "b", mid) for mid in ("m1", "m2", "m3")]
        for key in (published, expired, stale):
            await redis.set(key, "RECEIVED:1", ex=60)
        get = redis.get

        async def change_after_read(key: str) -> str | None:
            value = await get(key)
            if key == published:
                await redis.set(key, "PUBLISHED:1-0", ex=60)
            elif key == expired:
                await redis.delete(key)
            return value

        monkeypatch.setattr(redis, "get", change_after_read)
        result = await publisher.sweep_lost()
        assert result.lost == 1
        assert await get(published) == "PUBLISHED:1-0"
        assert await get(expired) is None
        assert (await get(stale)).startswith("LOST:")
        assert 0 < await redis.ttl(stale) <= 60


@pytest.mark.integration
async def test_capacity_protects_unread_and_pending_and_is_separate_for_stop(
    isolated_datastore: object,
) -> None:
    from muad_contracts.im import INBOUND_GROUP, inbound_stream_key
    from redis.exceptions import ResponseError

    assert isolated_datastore is not None
    async with Redis.from_url(os.environ["REDIS_URL"], decode_responses=True) as redis:
        p = InboundPublisher(redis, shards=1, stream_maxlen=2, lost_after_sec=60)
        a, b, c = _event(), _event("b"), _event("c")
        key = inbound_stream_key(a, shards=1)
        for event in (a, b):
            assert await p.publish(event) == PublishOutcome.PUBLISHED
        with pytest.raises(ResponseError, match="INBOUND_FULL"):
            await p.publish(c)
        await redis.xgroup_create(key, INBOUND_GROUP, id="0")
        [(stream, [(oldest, fields)])] = await redis.xreadgroup(INBOUND_GROUP, "g", {key: ">"}, count=1)
        with pytest.raises(ResponseError, match="INBOUND_FULL"):
            await p.publish(c)
        stop = _event("stop").model_copy(update={"text": " /stop "})
        assert await p.publish(stop) == PublishOutcome.PUBLISHED
        assert await redis.xlen(inbound_stream_key(stop, shards=1)) == 1
        assert (await redis.xrange(key))[0] == (oldest, fields)
        assert await redis.xack(stream, INBOUND_GROUP, oldest) == 1
        assert await p.publish(c) == PublishOutcome.PUBLISHED
        assert [item["external_message_id"] for _, item in await redis.xrange(key)] == ["b", "c"]
