"""Batch lifecycle against real, isolated Redis; no journal or publisher mocks."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import replace

import pytest
from muad_common import process_settings
from muad_common.redis_client import RedisClient, create_redis_client
from muad_contracts import AttachmentFailure, InboundEvent
from muad_contracts.im import (
    inbound_batch_key,
    inbound_batch_member_key,
    inbound_batch_pending_key,
    inbound_stream_key,
    lease_key,
)
from muad_im_connector.lease import RedisLeaseManager
from muad_im_core import inbound_batch_journal
from muad_im_core.inbound_batch import (
    BatchLease,
    BatchSettings,
    InboundBatchCoordinator,
    RedisBatchJournal,
)
from muad_im_core.inbound_batch_journal import (
    BATCH_JOURNAL_TTL_SEC,
    BATCH_SCAN_LIMIT,
    BatchConflict,
    BatchMember,
    BatchRecord,
)
from muad_im_core.ingress import InboundLeaseLost, InboundPublisher

from tests.acceptance.datastores import _release_redis_db, isolated_redis_url
from tests.im_core.test_inbound_batch import _event, _frame, _lease, _ref

pytestmark = [pytest.mark.integration, pytest.mark.own_datastore]
LEASE = BatchLease("connector", 1)


@pytest.fixture
async def batch_redis() -> AsyncIterator[RedisClient]:
    settings = process_settings()
    assert settings.redis_url is not None
    owner = f"im-batch-{uuid.uuid4().hex}"
    url = await asyncio.to_thread(isolated_redis_url, settings.redis_url, owner)
    client = create_redis_client(url, decode_responses=True)
    try:
        lease = await RedisLeaseManager(client, owner_id="connector", ttl_sec=60).acquire("tenant", "bot")
        assert lease is not None and lease.epoch == 1
        yield client
    finally:
        await client.aclose()
        await asyncio.to_thread(_release_redis_db, settings.redis_url, owner)


async def _wait_until(check: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(2):
        while not await check():
            await asyncio.sleep(0.01)


def _coordinator(redis: RedisClient, lease: BatchLease = LEASE) -> InboundBatchCoordinator:
    publisher = InboundPublisher(redis, shards=1, stream_maxlen=100, lost_after_sec=60)

    async def publish(event: InboundEvent, members: Sequence[str]) -> None:
        await publisher.publish(event, dedupe_ids=members)

    return InboundBatchCoordinator(journal=RedisBatchJournal(redis), publish=publish,
                                   lease=lambda tenant, bot: lease)


async def _save(
    journal: RedisBatchJournal, record: BatchRecord, lease: BatchLease = LEASE,
) -> None:
    await journal.save(tenant_id="tenant", bot_id="bot", lease=lease, payload=record)


async def test_quiet_window_publishes_without_another_message(batch_redis: RedisClient) -> None:
    coordinator = _coordinator(batch_redis)
    frame, event = _frame("natural", text="hello"), _event("natural", text="hello")
    try:
        await coordinator.register(frame, BatchSettings(quiet_ms=10, max_wait_ms=100, max_attachments=5))

        async def published() -> bool:
            return await batch_redis.xlen(inbound_stream_key(event, shards=1)) == 1

        await _wait_until(published)
        batch_id = await RedisBatchJournal(batch_redis).member_batch(
            tenant_id="tenant", bot_id="bot", message_id="natural"
        )

        async def confirmed() -> bool:
            assert batch_id is not None
            raw = await batch_redis.get(inbound_batch_key("tenant", "bot", batch_id))
            return raw is not None and json.loads(raw)["state"] == "PUBLISHED"

        await _wait_until(confirmed)
    finally:
        await coordinator.flush_all()


async def test_merge_keeps_materialization_failure(batch_redis: RedisClient) -> None:
    coordinator = _coordinator(batch_redis)
    settings = BatchSettings(quiet_ms=1000, max_wait_ms=2000, max_attachments=5)
    try:
        await coordinator.register(_frame("t1", text="read"), settings)
        await coordinator.register(_frame("f1", media=True), settings)
        failed = _event("f1").model_copy(update={
            "attachment_keys": ("f1#0",),
            "attachment_failures": (AttachmentFailure(key="f1#0", code="ATTACHMENT_FETCH_FAILED"),),
        })
        await coordinator.complete(failed)
        await coordinator.flush_route(_frame("t1"), "command")
        entries = await batch_redis.xrange(inbound_stream_key(failed, shards=1))
        merged = json.loads(entries[0][1]["event"])
        assert merged["require_complete_attachments"] is True
        assert merged["attachment_failures"] == [
            {"key": "f1#0", "code": "ATTACHMENT_FETCH_FAILED", "media_type": None}
        ]
    finally:
        await coordinator.flush_all()


@pytest.mark.parametrize("phase", ["waiting", "downloading", "ready", "one_of_two"])
async def test_restart_keeps_original_primary_and_failure_boundary(
    batch_redis: RedisClient, phase: str,
) -> None:
    first = _coordinator(batch_redis)
    settings = BatchSettings(quiet_ms=1000, max_wait_ms=2000, max_attachments=5)
    text = _frame("t1", text="read this")
    if phase == "one_of_two":
        text = replace(text, expected_media_count=2)
    await first.register(text, settings, wait_for_media=True)
    if phase != "waiting":
        await first.register(_frame("f1", media=True), settings)
    if phase in {"ready", "one_of_two"}:
        await first.complete(_event("f1", attachments=(_ref("resume.pdf"),)))
    await first.suspend_bot("tenant", "bot")

    second = _coordinator(batch_redis)
    try:
        await second.recover("tenant", "bot")
        await second.flush_all()
        entries = await batch_redis.xrange(inbound_stream_key(_event("t1"), shards=1))
        assert len(entries) == 1
        event = InboundEvent.model_validate_json(entries[0][1]["event"])
        assert event.external_message_id == "t1"
        assert event.text == "read this"
        assert event.received_at == text.received_at
        assert bool(event.attachment_failures) == (phase in {"downloading", "one_of_two"})
        assert event.attachments == ((_ref("resume.pdf"),) if phase in {"ready", "one_of_two"} else ())
        assert event.require_complete_attachments == (phase != "waiting")
        assert not await second.register(_frame("t1", text="read this"), settings, wait_for_media=True)
        if phase != "waiting":
            assert not await second.register(_frame("f1", media=True), settings)
    finally:
        await second.flush_all()


@pytest.mark.parametrize("already_sent", [False, True])
@pytest.mark.parametrize("overflow", [False, True])
async def test_takeover_replays_sealed_snapshot_without_media_count_once(
    batch_redis: RedisClient, already_sent: bool, overflow: bool,
) -> None:
    journal = RedisBatchJournal(batch_redis)
    frame, event = _frame("m", text="hello"), _event("m", text="hello")
    member = BatchMember(frame=frame, status="READY")
    if overflow:
        failure = AttachmentFailure(key="m#overflow", code="ATTACHMENT_COUNT_EXCEEDED", count=7)
        member = BatchMember(
            frame=replace(frame, kind="media", media_count=7), status="FAILED", failure=failure,
        )
        event = event.model_copy(update={
            "attachment_failures": (failure,), "attachment_keys": (failure.key,),
            "require_complete_attachments": True,
        })
    record = BatchRecord(
        batch_id="sealed", state="PUBLISHING", primary_message_id="m", members=("m",),
        member_states=(member,), event=event,
        settings=BatchSettings(1000, 2000, 5), deadline_at=frame.received_at,
    )
    await _save(journal, record)
    snapshot = record.model_dump_json(
        exclude={"member_states": {"__all__": {"frame": {"expected_media_count"}}}},
    )
    assert "count_limit" not in snapshot
    assert await batch_redis.get(inbound_batch_key("tenant", "bot", "sealed")) == snapshot
    if already_sent:
        publisher = InboundPublisher(batch_redis, shards=1, stream_maxlen=100, lost_after_sec=60)
        await publisher.publish(event, dedupe_ids=record.members)

    manager = RedisLeaseManager(batch_redis, owner_id="connector", ttl_sec=60)
    lease = await manager.acquire("tenant", "bot")
    assert lease and lease.epoch == 2
    with pytest.raises(InboundLeaseLost):
        await _save(journal, record)
    fresh = _coordinator(batch_redis, BatchLease(lease.owner_id, lease.epoch))
    await fresh.recover("tenant", "bot")
    await fresh.flush_all()
    [(_, fields)] = await batch_redis.xrange(inbound_stream_key(event, shards=1))
    assert InboundEvent.model_validate_json(fields["event"]) == event
    assert not await journal.unfinished(tenant_id="tenant", bot_id="bot")


async def test_publish_confirmation_failure_replays_same_event(batch_redis: RedisClient) -> None:
    class FailingConfirmation(RedisBatchJournal):
        async def save(self, *, tenant_id: str, bot_id: str, lease: BatchLease, payload: BatchRecord) -> None:
            if payload.state == "PUBLISHED":
                raise OSError("confirmation interrupted")
            await super().save(tenant_id=tenant_id, bot_id=bot_id, lease=lease, payload=payload)

    publisher = InboundPublisher(batch_redis, shards=1, stream_maxlen=100, lost_after_sec=60)

    async def publish(event: InboundEvent, members: Sequence[str]) -> None:
        await publisher.publish(event, dedupe_ids=members)

    first = InboundBatchCoordinator(journal=FailingConfirmation(batch_redis), publish=publish, lease=_lease)
    settings = BatchSettings(100, 2000, 5)
    await first.register(_frame("t1", text="hello"), settings, wait_for_media=True)
    await first.register(_frame("f1", media=True), settings)
    await first.complete(_event("f1", attachments=(_ref("replay.pdf"),)))

    async def reached_stream() -> bool:
        return await batch_redis.xlen(inbound_stream_key(_event("t1"), shards=1)) == 1

    await _wait_until(reached_stream)
    await first.suspend_bot("tenant", "bot")
    journal = RedisBatchJournal(batch_redis)
    (interrupted,) = await journal.unfinished(tenant_id="tenant", bot_id="bot")
    assert interrupted.state == "PUBLISHING" and interrupted.members == ("t1", "f1")
    second = _coordinator(batch_redis)
    await second.recover("tenant", "bot")
    await second.flush_all()
    assert await reached_stream()
    confirmed = await journal.load(tenant_id="tenant", bot_id="bot", batch_id=interrupted.batch_id)
    assert confirmed is not None and confirmed.state == "PUBLISHED"
    assert confirmed.event is None and not confirmed.member_states and confirmed.deadline_at is None
    assert confirmed.members == interrupted.members
    [(entry_id, fields)] = await batch_redis.xrange(inbound_stream_key(_event("t1"), shards=1))
    assert entry_id and InboundEvent.model_validate_json(fields["event"]) == interrupted.event
    assert not await journal.unfinished(tenant_id="tenant", bot_id="bot")


async def test_recovery_skips_full_history_and_preserves_published_dedupe(batch_redis: RedisClient) -> None:
    journal = RedisBatchJournal(batch_redis)
    previous = BatchRecord(batch_id="done", state="PUBLISHING", primary_message_id="old",
                           members=("old",), event=_event("old"))
    await _save(journal, previous)
    await _save(journal, previous.model_copy(update={"state": "PUBLISHED"}))
    pipe = batch_redis.pipeline(transaction=False)
    for i in range(BATCH_SCAN_LIMIT):
        mid = str(i)
        record = BatchRecord(batch_id=mid, state="PUBLISHED", primary_message_id=mid, members=(mid,))
        pipe.set(inbound_batch_key("tenant", "bot", mid), record.model_dump_json(), ex=BATCH_JOURNAL_TTL_SEC)
    await pipe.execute()
    settings = BatchSettings(1000, 5000, 5)
    first = _coordinator(batch_redis)
    await first.register(_frame("pending", text="hello"), settings, wait_for_media=True)
    await first.suspend_bot("tenant", "bot")
    second = _coordinator(batch_redis)
    with pytest.MonkeyPatch.context() as patch:
        reads: list[int] = []
        mget = batch_redis.mget

        async def counted(keys: list[str]) -> list[str | None]:
            reads.append(len(keys))
            return await mget(keys)

        patch.setattr(batch_redis, "mget", counted)
        patch.setattr(batch_redis, "scan_iter", lambda **kwargs: pytest.fail("unexpected history scan"))
        assert len(await journal.unfinished(tenant_id="tenant", bot_id="bot")) == 1
        assert reads == [1]
    try:
        await second.recover("tenant", "bot")
        assert not await second.register(_frame("old"), settings)
    finally:
        await second.flush_all()
    entries = await batch_redis.xrange(inbound_stream_key(_event("pending"), shards=1))
    assert [fields["external_message_id"] for _, fields in entries] == ["pending"]
    assert 0 < await batch_redis.ttl(inbound_batch_key("tenant", "bot", "done")) <= BATCH_JOURNAL_TTL_SEC
    member_key = inbound_batch_member_key("tenant", "bot", "old")
    assert 0 < await batch_redis.ttl(member_key) <= BATCH_JOURNAL_TTL_SEC


async def test_unfinished_limit_still_applies_across_pages(
    batch_redis: RedisClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(inbound_batch_journal, "BATCH_SCAN_PAGE", 1)
    monkeypatch.setattr(inbound_batch_journal, "BATCH_SCAN_LIMIT", 1)
    journal = RedisBatchJournal(batch_redis)
    for mid in ("first", "second"):
        record = BatchRecord(batch_id=mid, state="PENDING", primary_message_id=mid, members=(mid,))
        await _save(journal, record)
    with pytest.raises(RuntimeError, match="batch journal recovery capacity"):
        await journal.unfinished(tenant_id="tenant", bot_id="bot")


async def test_late_old_write_cannot_survive_takeover(batch_redis: RedisClient) -> None:
    entered, resume = asyncio.Event(), asyncio.Event()

    class DelayedJournal(RedisBatchJournal):
        async def save(self, *, tenant_id: str, bot_id: str, lease: BatchLease, payload: BatchRecord) -> None:
            entered.set()
            await resume.wait()
            await super().save(tenant_id=tenant_id, bot_id=bot_id, lease=lease, payload=payload)

    async def reject_publish(event: InboundEvent, members: Sequence[str]) -> None:
        pytest.fail("the previous owner must not publish")

    journal = DelayedJournal(batch_redis)
    old = InboundBatchCoordinator(journal=journal, publish=reject_publish, lease=_lease)
    settings = BatchSettings(1000, 5000, 5)
    delayed = asyncio.create_task(old.register(_frame("msg", text="stale"), settings))
    await asyncio.wait_for(entered.wait(), timeout=1)
    manager = RedisLeaseManager(batch_redis, owner_id="connector", ttl_sec=60)
    new = await manager.acquire("tenant", "bot")
    assert new and new.epoch == 2
    fresh = _coordinator(batch_redis, BatchLease(new.owner_id, new.epoch))
    try:
        await fresh.recover("tenant", "bot")
        assert await fresh.register(_frame("msg", text="fresh"), settings)
        resume.set()
        assert not await asyncio.wait_for(delayed, timeout=1)
        assert old.pending_count == 0
        (pending,) = await journal.unfinished(tenant_id="tenant", bot_id="bot")
        assert pending.member_states[0].frame.text == "fresh"
        bound = await journal.member_batch(tenant_id="tenant", bot_id="bot", message_id="msg")
        assert bound == pending.batch_id
    finally:
        resume.set()
        await old.suspend_bot("tenant", "bot")
        await fresh.flush_all()
    assert not await journal.unfinished(tenant_id="tenant", bot_id="bot")
    assert await batch_redis.xlen(inbound_stream_key(_event("msg"), shards=1)) == 1


async def test_journal_rejects_wrong_owner_expiry_and_regression(batch_redis: RedisClient) -> None:
    journal = RedisBatchJournal(batch_redis)
    record = BatchRecord(batch_id="a", members=("m",), primary_message_id="m", state="PENDING")
    with pytest.raises(InboundLeaseLost):
        await _save(journal, record, BatchLease("wrong", 1))
    await _save(journal, record)
    other = BatchRecord(batch_id="b", members=("free", "m"), primary_message_id="free", state="PENDING")
    with pytest.raises(BatchConflict):
        await _save(journal, other)
    assert not await batch_redis.exists(inbound_batch_member_key("tenant", "bot", "free"))
    assert not await batch_redis.exists(inbound_batch_key("tenant", "bot", "b"))
    publishing = record.model_copy(update={"state": "PUBLISHING", "event": _event("m")})
    with pytest.raises(BatchConflict):
        await _save(journal, publishing.model_copy(update={"state": "PUBLISHED"}))
    await _save(journal, publishing)
    with pytest.raises(BatchConflict):
        await _save(journal, record)
    with pytest.raises(BatchConflict):
        await _save(journal, publishing.model_copy(update={"event": _event("m")}))
    assert await journal.unfinished(tenant_id="tenant", bot_id="bot") == [publishing]
    await _save(journal, publishing.model_copy(update={"state": "PUBLISHED"}))
    with pytest.raises(BatchConflict):
        await _save(journal, publishing)
    assert not await batch_redis.exists(inbound_batch_pending_key("tenant", "bot"))
    key = lease_key("tenant", "bot")
    await batch_redis.set(key, json.dumps({"owner_id": "connector", "epoch": 1, "expires_at": 1}), ex=60)
    with pytest.raises(InboundLeaseLost):
        await _save(journal, other)
    manager = RedisLeaseManager(batch_redis, owner_id="connector", ttl_sec=60)
    expired = await manager.read("tenant", "bot")
    assert expired and await manager.renew(expired) is None
    await batch_redis.delete(key)
    with pytest.raises(InboundLeaseLost):
        await _save(journal, other)


async def test_offline_index_preserves_live_pre_upgrade_journals(batch_redis: RedisClient) -> None:
    from scripts.reindex_inbound_batches import reindex

    journal = RedisBatchJournal(batch_redis)
    keys = []
    for state in ("PENDING", "PUBLISHING", "PUBLISHED"):
        mid = state.lower()
        record = BatchRecord(batch_id=mid, primary_message_id=mid, members=(mid,), state=state,
                             event=_event(mid) if state != "PENDING" else None)
        keys.append(inbound_batch_key("tenant", "bot", mid))
        await batch_redis.set(keys[-1], record.model_dump_json(), ex=60)
    before = await batch_redis.mget(keys)
    with pytest.raises(RuntimeError, match="stop the Connector"):
        await reindex(batch_redis, "tenant", "bot")
    await batch_redis.delete(lease_key("tenant", "bot"))
    assert await reindex(batch_redis, "tenant", "bot") == 2
    assert await reindex(batch_redis, "tenant", "bot") == 0
    pending = await journal.unfinished(tenant_id="tenant", bot_id="bot")
    assert {r.state for r in pending} == {"PENDING", "PUBLISHING"}
    assert await batch_redis.mget(keys) == before
    assert 0 < await batch_redis.ttl(keys[0]) <= 60


async def test_settled_member_and_sealed_event_are_immutable(batch_redis: RedisClient) -> None:
    journal = RedisBatchJournal(batch_redis)
    ready = BatchMember(frame=_frame("m", text="ok"), status="READY")
    record = BatchRecord(batch_id="batch", members=("m", "other"), primary_message_id="m",
                         state="PENDING", member_states=(ready, BatchMember(frame=_frame("other"))))
    await _save(journal, record)
    with pytest.raises(BatchConflict):
        await _save(journal, record.model_copy(update={
            "member_states": (BatchMember(frame=ready.frame), record.member_states[1]),
        }))
    event = _event("m", text="ok")
    sealed = record.model_copy(update={"state": "PUBLISHING", "event": event})
    await _save(journal, sealed)
    (recovered,) = await journal.unfinished(tenant_id="tenant", bot_id="bot")
    await _save(journal, recovered)
    with pytest.raises(BatchConflict):
        changed = event.model_copy(update={"text": "changed"})
        await _save(journal, sealed.model_copy(update={"event": changed}))
    with pytest.raises(BatchConflict):
        await _save(journal, sealed.model_copy(update={"state": "PUBLISHED", "primary_message_id": "other"}))
    assert await journal.unfinished(tenant_id="tenant", bot_id="bot") == [sealed]


async def test_full_direct_publication_survives_takeover_before_later_messages(
    batch_redis: RedisClient,
) -> None:
    event = _event("a", text="/new")
    stream = inbound_stream_key(event, shards=1)
    await batch_redis.xadd(stream, {"event": "unread"})
    journal = RedisBatchJournal(batch_redis)
    publisher = InboundPublisher(batch_redis, shards=1, stream_maxlen=1, lost_after_sec=60)
    attempted = asyncio.Event()

    async def publish(item: InboundEvent, members: Sequence[str]) -> None:
        attempted.set()
        await publisher.publish(item, dedupe_ids=members)

    first = InboundBatchCoordinator(journal=journal, publish=publish, lease=_lease)
    waiting = asyncio.create_task(first.defer(_frame("a", text="/new"), event))
    try:
        await asyncio.wait_for(attempted.wait(), 2)
        assert not waiting.done()
        (saved,) = await journal.unfinished(tenant_id="tenant", bot_id="bot")
        assert saved.event == event
    finally:
        await first.suspend_bot("tenant", "bot")
        await asyncio.wait_for(waiting, 2)

    recovered = _coordinator(batch_redis)
    await recovered.recover("tenant", "bot")
    await asyncio.wait_for(recovered.flush_route(_frame("b"), "command"), 2)
    await recovered.flush_all()
    [(old, original), (_, published)] = await batch_redis.xrange(stream)
    assert old and original == {"event": "unread"}
    assert InboundEvent.model_validate_json(published["event"]) == event
    assert not await journal.unfinished(tenant_id="tenant", bot_id="bot")


async def test_recovery_preserves_overflow_count_and_tail_bindings(batch_redis: RedisClient) -> None:
    first = _coordinator(batch_redis)
    settings = BatchSettings(1000, 5000, 1)
    await first.register(_frame("text", text="read"), settings)
    await first.register(_frame("one", media=True), settings)
    await first.complete(_event("one", attachments=(_ref("a.pdf"),)))
    await first.register(_frame("two", media=True), settings)
    tail = replace(_frame("tail", media=True), media_count=2)
    assert not await first.register(tail, settings)
    assert not await first.register(tail, settings)
    await first.suspend_bot("tenant", "bot")
    journal = RedisBatchJournal(batch_redis)
    pending, = await journal.unfinished(tenant_id="tenant", bot_id="bot")
    assert pending.members == ("text", "one", "two")
    assert await journal.member_batch(tenant_id="tenant", bot_id="bot", message_id="tail") == pending.batch_id

    second = _coordinator(batch_redis)
    await second.recover("tenant", "bot")
    await second.flush_route(tail, "command")
    assert not await second.register(tail, settings)
    await second.flush_all()
    [(_, fields)] = await batch_redis.xrange(inbound_stream_key(_event("text"), shards=1))
    event = InboundEvent.model_validate_json(fields["event"])
    assert event.require_complete_attachments and len(event.attachments) == 1
    failure, = event.attachment_failures
    assert (failure.code, failure.count) == ("ATTACHMENT_COUNT_EXCEEDED", 3)
    assert failure.count_limit == settings.max_attachments
