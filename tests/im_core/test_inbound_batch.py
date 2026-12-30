"""Connector 入站批次：文字+多附件、超时、重复与数量上限。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from muad_contracts import AttachmentRef, InboundEvent
from muad_im_core.inbound_batch import (
    BATCH_STATE_PUBLISHED,
    BatchFrame,
    BatchLease,
    BatchSettings,
    InboundBatchCoordinator,
)
from muad_im_core.inbound_batch_journal import BatchRecord
from muad_im_core.ingress import InboundLeaseLost

pytestmark = pytest.mark.unit


def _lease(tenant_id: str, bot_id: str) -> BatchLease:
    return BatchLease("connector", 1)


class MemoryJournal:
    def __init__(self) -> None:
        self.batches: dict[str, BatchRecord] = {}
        self.members: dict[tuple[str, str, str], str] = {}
        self.writes = 0

    async def load(self, *, tenant_id: str, bot_id: str, batch_id: str) -> BatchRecord | None:
        return self.batches.get(batch_id)

    async def save(self, *, tenant_id: str, bot_id: str, lease: BatchLease, payload: BatchRecord) -> None:
        await asyncio.sleep(0)
        batch_id = payload.batch_id
        self.writes += 1
        self.batches[batch_id] = payload.model_copy(deep=True)
        for message_id in payload.bindings:
            self.members[(tenant_id, bot_id, message_id)] = batch_id

    async def member_batch(self, *, tenant_id: str, bot_id: str, message_id: str) -> str | None:
        return self.members.get((tenant_id, bot_id, message_id))

    async def unfinished(self, *, tenant_id: str, bot_id: str) -> list[BatchRecord]:
        return [r for r in self.batches.values() if r.state != BATCH_STATE_PUBLISHED]


class Publisher:
    def __init__(self) -> None:
        self.events: list[tuple[InboundEvent, tuple[str, ...]]] = []

    async def __call__(self, event: InboundEvent, member_ids: Any) -> None:
        self.events.append((event, tuple(member_ids)))


def _frame(message_id: str, *, text: str = "", media: bool = False) -> BatchFrame:
    return BatchFrame(
        channel="WECOM",
        tenant_id="tenant",
        bot_id="bot",
        external_user_id="user",
        external_conversation_id=None,
        message_id=message_id,
        kind="media" if media else "text",
        text=text,
        reply_ref=f"reply-{message_id}",
    )


def _event(message_id: str, *, text: str = "", attachments: tuple[AttachmentRef, ...] = ()) -> InboundEvent:
    return InboundEvent(
        event_id=__import__("uuid").uuid4(),
        channel="WECOM",
        tenant_id="tenant",
        bot_id="bot",
        external_message_id=message_id,
        external_user_id="user",
        text=text,
        attachments=attachments,
        received_at=datetime.now(UTC),
    )


def _ref(name: str) -> AttachmentRef:
    return AttachmentRef(
        storage_key=f"inbound/{name}",
        kind="DOCUMENT",
        media_type="application/pdf",
        size=1,
        filename=name,
        checksum="sha256:" + "a" * 64,
        source_channel="WECOM",
    )


async def _wait_published(publisher: Publisher, count: int = 1) -> None:
    for _ in range(100):
        if len(publisher.events) >= count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"expected {count} published events, got {len(publisher.events)}")


async def test_text_and_multiple_media_merge_into_one_event() -> None:
    journal, publisher = MemoryJournal(), Publisher()
    coordinator = InboundBatchCoordinator(
        lease=_lease,
        journal=journal,
        publish=publisher,
    )
    settings = BatchSettings(quiet_ms=20, max_wait_ms=500, max_attachments=5)
    assert await coordinator.register(_frame("t1", text="解析附件"), settings)
    assert await coordinator.register(_frame("f1", media=True), settings)
    await coordinator.complete(_event("f1", attachments=(_ref("a.pdf"),)))
    assert await coordinator.register(_frame("f2", media=True), settings)
    await coordinator.complete(_event("f2", attachments=(_ref("b.pdf"),)))

    await _wait_published(publisher)
    event, ids = publisher.events[0]
    assert event.external_message_id == "t1"
    assert event.text == "解析附件"
    assert [ref.filename for ref in event.attachments] == ["a.pdf", "b.pdf"]
    assert ids == ("t1", "f1", "f2")
    assert event.require_complete_attachments is True


async def test_pending_media_times_out_without_running_text_only() -> None:
    journal, publisher = MemoryJournal(), Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher)
    settings = BatchSettings(quiet_ms=10, max_wait_ms=40, max_attachments=5)
    await coordinator.register(_frame("t1", text="解析附件"), settings)
    await coordinator.register(_frame("f1", media=True), settings)
    # f1 never materializes.

    await _wait_published(publisher)
    event, ids = publisher.events[0]
    assert ids == ("t1", "f1")
    assert event.text == "解析附件"
    assert event.attachments == ()
    assert event.attachment_failures[0].code == "ATTACHMENT_FETCH_TIMEOUT"
    assert event.require_complete_attachments is True


async def test_media_caption_is_merged_with_previous_text() -> None:
    journal, publisher = MemoryJournal(), Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher)
    settings = BatchSettings(quiet_ms=20, max_wait_ms=500, max_attachments=5)
    assert await coordinator.register(_frame("t1", text="hello"), settings)
    assert await coordinator.register(_frame("m1", text="look at this", media=True), settings)
    await coordinator.complete(
        _event("m1", text="look at this", attachments=(_ref("a.png"),))
    )

    await _wait_published(publisher)
    event, ids = publisher.events[0]
    assert event.text == "hello\nlook at this"
    assert [ref.filename for ref in event.attachments] == ["a.png"]
    assert ids == ("t1", "m1")


async def test_second_text_flushes_previous_batch() -> None:
    journal, publisher = MemoryJournal(), Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher)
    settings = BatchSettings(quiet_ms=1000, max_wait_ms=2000, max_attachments=5)
    await coordinator.register(_frame("t1", text="第一句"), settings)
    await coordinator.register(_frame("t2", text="第二句"), settings)

    await _wait_published(publisher)
    assert [event.text for event, _ in publisher.events] == ["第一句"]
    # Second batch is still waiting for its quiet window; flush it explicitly.
    await coordinator.flush_route(_frame("t2"), "test")
    assert [event.text for event, _ in publisher.events] == ["第一句", "第二句"]


async def test_count_limit_rejects_whole_batch() -> None:
    journal, publisher = MemoryJournal(), Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher)
    settings = BatchSettings(quiet_ms=20, max_wait_ms=2000, max_attachments=1)
    await coordinator.register(_frame("t1", text="解析"), settings)
    await coordinator.register(_frame("f1", media=True), settings)
    await coordinator.complete(_event("f1", attachments=(_ref("a.pdf"),)))
    await coordinator.register(_frame("f2", media=True), settings)

    await _wait_published(publisher)
    event, ids = publisher.events[0]
    assert ids == ("t1", "f1", "f2")
    assert event.attachment_failures[0].code == "ATTACHMENT_COUNT_EXCEEDED"
    assert event.require_complete_attachments is True


async def test_published_member_is_not_registered_again() -> None:
    journal, publisher = MemoryJournal(), Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher)
    settings = BatchSettings(quiet_ms=10, max_wait_ms=200, max_attachments=5)
    await coordinator.register(_frame("t1", text="解析"), settings)
    await _wait_published(publisher)

    assert await coordinator.register(_frame("t1", text="解析"), settings) is False
    await asyncio.sleep(0.05)
    assert len(publisher.events) == 1
    assert journal.batches[next(iter(journal.batches))].state == BATCH_STATE_PUBLISHED


async def test_recover_and_new_message_on_same_route_both_publish() -> None:
    journal = MemoryJournal()
    old = InboundBatchCoordinator(lease=_lease, journal=journal, publish=Publisher())
    settings = BatchSettings(quiet_ms=1000, max_wait_ms=2000, max_attachments=5)
    await old.register(_frame("t1", text="old"), settings)
    await old.suspend_bot("tenant", "bot")

    gate = asyncio.Event()
    events: list[tuple[str, tuple[str, ...]]] = []

    async def publish(event: InboundEvent, members: Any) -> None:
        if event.external_message_id == "t1":
            await gate.wait()
        events.append((event.external_message_id, tuple(members)))

    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publish)
    await coordinator.recover("tenant", "bot")
    assert await coordinator.register(_frame("t1", text="old"), settings) is False
    incoming = asyncio.create_task(coordinator.register(_frame("t2", text="new"), settings))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(incoming), timeout=0.05)
        assert not incoming.done()
        assert not events
    finally:
        gate.set()
        assert await asyncio.wait_for(incoming, timeout=1)
    assert [member for member, _ in events] == ["t1"]
    assert coordinator.remaining(_frame("t2", text="new")) is not None
    await coordinator.flush_route(_frame("t2", text="new"), "test")
    assert sorted(member for member, _ in events) == ["t1", "t2"]
    await coordinator.flush_all()


async def test_late_registration_failure_preserves_recovered_batch_in_same_coordinator() -> None:
    old_writing, reject_old = asyncio.Event(), asyncio.Event()
    recovering, finish_recovery = asyncio.Event(), asyncio.Event()

    class DelayedJournal(MemoryJournal):
        async def save(self, *, tenant_id: str, bot_id: str, lease: BatchLease, payload: BatchRecord) -> None:
            if lease.epoch == 1 and len(payload.members) == 2:
                old_writing.set()
                await reject_old.wait()
                raise InboundLeaseLost
            if lease.epoch == 2 and payload.state == "PUBLISHING":
                recovering.set()
                await finish_recovery.wait()
            await super().save(tenant_id=tenant_id, bot_id=bot_id, lease=lease, payload=payload)

    current = BatchLease("connector", 1)
    journal, publisher = DelayedJournal(), Publisher()
    coordinator = InboundBatchCoordinator(
        lease=lambda tenant, bot: current, journal=journal, publish=publisher,
    )
    settings = BatchSettings(1000, 5000, 5)
    text = _frame("t", text="hello")
    assert await coordinator.register(text, settings, wait_for_media=True)
    delayed = asyncio.create_task(coordinator.register(_frame("f", media=True), settings))
    try:
        await asyncio.wait_for(old_writing.wait(), timeout=1)
        await coordinator.suspend_bot("tenant", "bot")
        current = BatchLease("connector", 2)
        await coordinator.recover("tenant", "bot")
        await asyncio.wait_for(recovering.wait(), timeout=1)
        reject_old.set()
        assert not await asyncio.wait_for(delayed, timeout=1)
        assert coordinator.pending_count == 1 and coordinator.healthy
        assert not await coordinator.register(text, settings)
        finish_recovery.set()
        await asyncio.wait_for(coordinator.flush_all(), timeout=1)
        assert [ids for _, ids in publisher.events] == [("t",)]
        assert not await journal.unfinished(tenant_id="tenant", bot_id="bot")
    finally:
        reject_old.set()
        finish_recovery.set()
        await asyncio.gather(delayed, return_exceptions=True)
        await coordinator.suspend_bot("tenant", "bot")


async def test_explicit_flush_is_owned_by_batch_task_and_suspend_unblocks_caller() -> None:
    journal = MemoryJournal()
    entered = asyncio.Event()
    publishing_tasks: list[str] = []

    async def blocked_publish(event, members) -> None:
        publishing_tasks.append(asyncio.current_task().get_name())
        entered.set()
        await asyncio.Event().wait()

    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=blocked_publish)
    frame = _frame("t1", text="hello")
    await coordinator.register(frame, BatchSettings(1000, 2000, 5))
    caller = asyncio.create_task(coordinator.flush_route(frame, "command"), name="incoming-command")
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert publishing_tasks[0].startswith("inbound.batch:")
        await coordinator.suspend_bot("tenant", "bot")
        await asyncio.wait_for(caller, timeout=1)
        assert coordinator.pending_count == 0
        assert next(iter(journal.batches.values())).state == "PUBLISHING"
    finally:
        await coordinator.suspend_bot("tenant", "bot")
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)


@pytest.mark.parametrize(
    ("arrival_ms", "fetch_ms"),
    [(1278, 3823), (1784, 1029), (1376, 1034), (1716, 877), (1982, 926)],
)
async def test_delayed_file_gets_one_fetch_window(arrival_ms: int, fetch_ms: int) -> None:
    """回放五次真实同发的相对时序，按登记时刻裁决首帧和取件期限。"""
    now = 0.0
    journal, publisher = MemoryJournal(), Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher, clock=lambda: now)
    settings = BatchSettings(300, 5000, 5)
    text, media = _frame("t", text="请读取本条消息附件"), _frame("f", media=True)
    await coordinator.register(text, settings, wait_for_media=True)
    now = arrival_ms / 1000
    assert not await coordinator.register(text, settings, wait_for_media=True)
    assert await coordinator.register(media, BatchSettings(100, 600, 1))
    assert coordinator.remaining(media) == pytest.approx(5.0)
    assert not publisher.events
    now += fetch_ms / 1000
    assert not await coordinator.register(media, settings)
    assert coordinator.remaining(media) == pytest.approx(5 - fetch_ms / 1000)
    await coordinator.complete(_event("f", attachments=(_ref("s31.pdf"),)))
    await coordinator.flush_all()
    assert len(publisher.events) == 1
    event, members = publisher.events[0]
    assert members == ("t", "f") and event.require_complete_attachments
    assert event.text == text.text and event.reply_ref == text.reply_ref
    assert event.attachments == (_ref("s31.pdf"),) and not event.attachment_failures
    assert journal.writes == 5


@pytest.mark.parametrize(("hint", "cutoff"), [(False, 0.3), (True, 5.0)])
@pytest.mark.parametrize("offset", [-0.001, 0.0, 0.001])
async def test_registration_decides_before_a_delayed_timer(hint: bool, cutoff: float, offset: float) -> None:
    now = 0.0
    publisher = Publisher()
    coordinator = InboundBatchCoordinator(
        lease=_lease, journal=MemoryJournal(), publish=publisher, clock=lambda: now,
    )
    settings = BatchSettings(300, 5000, 5)
    await coordinator.register(_frame("t", text="read"), settings, wait_for_media=hint)
    now = cutoff + offset
    assert await coordinator.register(_frame("f", media=True), settings)
    await coordinator.complete(_event("f", attachments=(_ref("a.pdf"),)))
    await coordinator.flush_all()
    expected = [("t", "f")] if offset < 0 else [("t",), ("f",)]
    assert [members for _, members in publisher.events] == expected
    assert all(not event.attachment_failures for event, _ in publisher.events)


@pytest.mark.parametrize("hint", [False, True])
async def test_first_media_gets_frozen_download_budget_after_short_text_window(hint: bool) -> None:
    now = 0.0
    publisher = Publisher()
    coordinator = InboundBatchCoordinator(
        lease=_lease, journal=MemoryJournal(), publish=publisher, clock=lambda: now,
    )
    text = _frame("t", text="读取附件" if hint else "你好")
    settings = BatchSettings(300, 18000, 5)
    await coordinator.register(text, settings, wait_for_media=hint, initial_wait_ms=5000)
    assert coordinator.remaining(text) == 5.0
    now = 4.999 if hint else 0.299
    changed = BatchSettings(100, 1000, 5)
    first, second = _frame("f1", media=True), _frame("f2", media=True)
    await coordinator.register(first, changed)
    assert coordinator.remaining(first) == pytest.approx(18.0)
    now += 7
    await coordinator.register(second, changed)
    assert coordinator.remaining(second) == pytest.approx(11.0)
    await coordinator.complete(_event("f1", attachments=(_ref("a.pdf"),)))
    await coordinator.complete(_event("f2", attachments=(_ref("b.pdf"),)))
    await coordinator.flush_all()
    (event, members), = publisher.events
    assert members == ("t", "f1", "f2") and not event.attachment_failures


@pytest.mark.parametrize("offset", [-0.001, 0.0, 0.001])
@pytest.mark.parametrize("success", [True, False])
async def test_fetch_result_at_deadline_cannot_reopen_batch(offset: float, success: bool) -> None:
    now = 0.0
    journal, publisher = MemoryJournal(), Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher, clock=lambda: now)
    settings = BatchSettings(300, 5000, 5)
    first, second = _frame("f1", media=True), _frame("f2", media=True)
    await coordinator.register(_frame("t", text="read"), settings, wait_for_media=True)
    now = 4.0
    await coordinator.register(first, settings)
    deadline = next(iter(journal.batches.values())).deadline_at
    now = 8.0
    await coordinator.register(second, settings)
    assert next(iter(journal.batches.values())).deadline_at == deadline
    assert coordinator.remaining(second) == 1.0
    await coordinator.complete(_event("f1", attachments=(_ref("a.pdf"),)))
    now = 9.0 + offset
    if success:
        await coordinator.complete(_event("f2", attachments=(_ref("b.pdf"),)))
    else:
        await coordinator.fail(second, "ATTACHMENT_FETCH_FAILED")
    await coordinator.complete(_event("f2", attachments=(_ref("duplicate.pdf"),)))
    await coordinator.flush_all()
    assert len(publisher.events) == 1
    event, members = publisher.events[0]
    assert members == ("t", "f1", "f2") and event.require_complete_attachments
    if success and offset < 0:
        assert event.attachments == (_ref("a.pdf"), _ref("b.pdf"))
        assert not event.attachment_failures
    else:
        assert event.attachments == (_ref("a.pdf"),)
        code = "ATTACHMENT_FETCH_FAILED" if offset < 0 else "ATTACHMENT_FETCH_TIMEOUT"
        assert [f.code for f in event.attachment_failures] == [code]


async def test_file_first_keeps_its_deadline_when_text_joins() -> None:
    now = 0.0
    publisher = Publisher()
    coordinator = InboundBatchCoordinator(
        lease=_lease, journal=MemoryJournal(), publish=publisher, clock=lambda: now,
    )
    settings = BatchSettings(300, 5000, 5)
    media = _frame("file", media=True, text="caption")
    await coordinator.register(media, settings, wait_for_media=True)
    now = 2.0
    await coordinator.register(_frame("t", text="read"), settings, wait_for_media=True)
    assert coordinator.remaining(media) == 3.0
    await coordinator.complete(_event("file", attachments=(_ref("a.pdf"),)))
    now = 2.3
    await coordinator.register(_frame("late", media=True), settings)
    assert [ids for _, ids in publisher.events] == [("file", "t")]
    await coordinator.flush_all()


@pytest.mark.parametrize("expected", [0, 2])
@pytest.mark.parametrize("other_route", [{"tenant_id": "other"}, {"external_user_id": "other"},
                                         {"bot_id": "other"}, {"external_conversation_id": "other"}])
async def test_hinted_text_only_joins_its_route(other_route: dict[str, str], expected: int) -> None:
    publisher = Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=MemoryJournal(), publish=publisher)
    settings = BatchSettings(300, 5000, 5)
    text = replace(_frame("t", text="read"), expected_media_count=expected)
    await coordinator.register(text, settings, wait_for_media=True)
    other = replace(_frame("other", media=True), **other_route)
    await coordinator.register(other, settings)
    await coordinator.complete(_event("other", attachments=(_ref("a.pdf"),)).model_copy(update=other_route))
    await coordinator.register(_frame("next", text="hello"), settings)
    assert [ids for _, ids in publisher.events] == [("t",)]
    assert len(publisher.events[0][0].attachment_failures) == expected
    await coordinator.flush_all()
    assert sorted(ids for _, ids in publisher.events) == [("next",), ("other",), ("t",)]
    assert all(not event.attachment_failures for event, ids in publisher.events if ids != ("t",))


async def test_text_without_media_uses_bounded_wait_and_keeps_original_request() -> None:
    publisher = Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=MemoryJournal(), publish=publisher)
    text = _frame("t", text="read")
    await coordinator.register(text, BatchSettings(10, 100, 5), wait_for_media=True)
    await _wait_published(publisher)
    await coordinator.flush_all()
    assert len(publisher.events) == 1
    event, members = publisher.events[0]
    assert members == ("t",) and event.text == text.text
    assert not event.attachment_failures and not event.require_complete_attachments


@pytest.mark.parametrize(("expected", "has_first", "codes"), [
    (1, False, ["ATTACHMENT_FETCH_TIMEOUT"]),
    (2, True, ["ATTACHMENT_FETCH_TIMEOUT"]),
    (2, False, ["ATTACHMENT_FETCH_TIMEOUT"] * 2),
    (6, True, ["ATTACHMENT_COUNT_EXCEEDED"]),
])
async def test_expected_files_missing_at_deadline_reject_entire_batch(
    expected: int, has_first: bool, codes: list[str],
) -> None:
    now = 0.0
    journal, publisher = MemoryJournal(), Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher, clock=lambda: now)
    settings = BatchSettings(300, 5000, 5)
    prompt = f"请列出{expected}份文件中的标记"
    text = replace(_frame("t", text=prompt), expected_media_count=expected)
    await coordinator.register(text, settings, wait_for_media=True)
    if has_first:
        now = 0.372
        first = _frame("a", media=True)
        await coordinator.register(first, settings)
        now = 0.651
        await coordinator.complete(_event("a", attachments=(_ref("a.pdf"),)))
        assert not await coordinator.register(first, settings)
    now = 5.372 if has_first else 5.0
    # 期限外的文件只能另开一批，不允许补回已经封口的请求。
    await coordinator.register(_frame("late", media=True), settings)
    ((event, members),) = publisher.events
    assert members == (("t", "a") if has_first else ("t",))
    assert event.require_complete_attachments and event.external_message_id == "t"
    assert [f.code for f in event.attachment_failures] == codes
    if expected > settings.max_attachments:
        assert event.attachment_failures[0].count_limit == settings.max_attachments
    else:
        assert all("count_limit" not in f.model_dump() for f in event.attachment_failures)
    assert len(set(event.attachment_keys)) == len(codes)
    await coordinator.complete(_event("late", attachments=(_ref("b.pdf"),)))
    await coordinator.flush_all()
    assert publisher.events[-1][1] == ("late",)


async def test_explicit_count_is_preserved_on_recovery_and_isolated_by_route() -> None:
    journal, publisher = MemoryJournal(), Publisher()
    first = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher)
    settings = BatchSettings(300, 5000, 5)
    text = replace(_frame("t", text="请列出两份文件中的标记"), expected_media_count=2)
    await first.register(text, settings, wait_for_media=True)
    await first.register(_frame("a", media=True), settings)
    await first.complete(_event("a", attachments=(_ref("a.pdf"),)))
    other = replace(_frame("b", media=True), external_user_id="other")
    await first.register(other, settings)
    remote = _event("b", attachments=(_ref("b.pdf"),))
    await first.complete(remote.model_copy(update={"external_user_id": "other"}))
    await first.suspend_bot("tenant", "bot")
    for key, record in journal.batches.items():
        journal.batches[key] = BatchRecord.model_validate_json(record.model_dump_json())
    second = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher)
    await second.recover("tenant", "bot")
    await second.flush_all()
    events = {members: event for event, members in publisher.events}
    assert events["t", "a"].require_complete_attachments
    assert [f.code for f in events["t", "a"].attachment_failures] == ["ATTACHMENT_FETCH_FAILED"]
    assert events[("b",)].attachments == (_ref("b.pdf"),) and not events[("b",)].attachment_failures


async def test_recover_text_saved_before_media_materialization() -> None:
    journal, publisher = MemoryJournal(), Publisher()
    first = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher)
    await first.register(_frame("t", text="hello"), BatchSettings(300, 5000, 5), wait_for_media=True)
    await first.suspend_bot("tenant", "bot")
    # 旧的登记快照只有文字，还未写入单独的完成事件。
    (batch_id,) = journal.batches
    raw = journal.batches[batch_id].model_dump(mode="json")
    member = raw["member_states"][0]
    member["frame"].pop("received_at")
    member["status"] = "PENDING"
    journal.batches[batch_id] = BatchRecord.model_validate(raw)

    second = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher)
    await second.recover("tenant", "bot")
    await second.flush_all()
    ((event, members),) = publisher.events
    assert members == ("t",) and event.text == "hello"
    assert not event.attachment_failures


@pytest.mark.parametrize("media_first", [True, False])
async def test_overflow_is_one_bounded_rejection_until_next_text(media_first: bool) -> None:
    now = 0.0
    journal, publisher = MemoryJournal(), Publisher()
    coordinator = InboundBatchCoordinator(lease=_lease, journal=journal, publish=publisher, clock=lambda: now)
    settings = BatchSettings(300, 5000, 2)
    text = _frame("t", text="逐个读取附件")
    if not media_first:
        await coordinator.register(text, settings)
    for index in range(20):
        now += 0.05
        frame = _frame(f"f{index}", media=True)
        if await coordinator.register(frame, settings):
            await coordinator.complete(_event(frame.message_id, attachments=(_ref(f"{index}.txt"),)))
        if not index and media_first:
            await coordinator.register(text, settings)
        assert not await coordinator.register(frame, settings)
    assert not publisher.events
    old, = journal.batches.values()
    assert len(old.members) <= settings.max_attachments + 2
    assert len(journal.members) == 21
    await coordinator.register(_frame("next", text="新的一批"), settings)
    await coordinator.register(_frame("ok", media=True), settings)
    await coordinator.complete(_event("ok", attachments=(_ref("ok.txt"),)))
    assert not await coordinator.register(_frame("f19", media=True), settings)
    await coordinator.flush_all()
    ((rejected, _), (accepted, members)) = publisher.events
    assert rejected.require_complete_attachments
    assert rejected.external_message_id == "t"
    assert len(rejected.attachments) == 2
    failure, = rejected.attachment_failures
    assert (failure.code, failure.count) == ("ATTACHMENT_COUNT_EXCEEDED", 18)
    assert members == ("next", "ok") and not accepted.attachment_failures


async def test_duplicate_tail_does_not_extend_rejection_window() -> None:
    now = 0.0
    publisher = Publisher()
    coordinator = InboundBatchCoordinator(
        lease=_lease, journal=MemoryJournal(), publish=publisher, clock=lambda: now,
    )
    settings = BatchSettings(300, 5000, 1)
    first = replace(_frame("f", media=True), media_count=2)
    tail = _frame("tail", media=True)
    assert not await coordinator.register(first, settings)
    assert await asyncio.gather(*(coordinator.register(tail, settings) for _ in range(2))) == [False, False]
    now = 0.299
    assert not await coordinator.register(tail, settings)
    now = 0.3
    assert await coordinator.register(_frame("new", media=True), settings)
    await coordinator.complete(_event("new", attachments=(_ref("new.txt"),)))
    await coordinator.flush_all()
    ((rejected, _), (accepted, members)) = publisher.events
    assert sum(f.count for f in rejected.attachment_failures) == 3
    assert members == ("new",) and not accepted.attachment_failures
