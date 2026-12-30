"""Connector 入站循环：命令/文本都走真实的批次入口，坏消息不能停掉循环。"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from muad_contracts import BotSnapshotItem, InboundEvent
from muad_im_connector.channels.wecom.sdk_port import WeComInboundMessage
from muad_im_connector.lease import BotLease
from muad_im_connector.platform_settings import ConnectorBatchSettings
from muad_im_connector.runtime import ConnectorRuntime, OwnedBot
from muad_im_core.inbound_batch_journal import BatchLease, BatchRecord
from muad_im_core.ingress import PublishOutcome

from tests.im_core.test_inbound_batch import MemoryJournal as _MemoryJournal

pytestmark = pytest.mark.unit

TENANT = "tenant"
BOT = "bot"


def _owned(epoch: int, bot_id: str = BOT, *, ttl: float = 60) -> OwnedBot:
    return OwnedBot(
        TENANT, BotSnapshotItem(bot_account_id=uuid.uuid4(), bot_id=bot_id, agent_id=uuid.uuid4()),
        BotLease(TENANT, bot_id, "connector", epoch, time.time() + ttl), time.monotonic() + ttl,
    )


class _Replies:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def remember_message(self, **kwargs: Any) -> None:
        self.messages.append(kwargs)


class _Publisher:
    shards = 32

    def __init__(self) -> None:
        self.events: list[Any] = []

    async def publish(
        self,
        event: Any,
        *,
        dedupe_id: str | None = None,
        dedupe_ids: Any = None,
        lease_valid: Callable[[], bool] | None = None,
    ) -> PublishOutcome:
        assert lease_valid is not None and lease_valid()
        self.events.append(event)
        return PublishOutcome.PUBLISHED


class _PlatformSettings:
    async def batch(self, tenant_id: str) -> ConnectorBatchSettings:
        return ConnectorBatchSettings(
            quiet_ms=1, max_wait_ms=20, media_wait_ms=20, multi_quiet_ms=5,
            max_attachments=5, reply_target_ttl_sec=600,
        )


class _Adapter:
    name = "WECOM"


def _runtime(
    *, batch_journal: _MemoryJournal | None = None,
    attachment_concurrency: int = 8, inbound_queue_size: int = 10_000,
) -> tuple[ConnectorRuntime, _Replies, _Publisher]:
    replies = _Replies()
    publisher = _Publisher()
    class Leases:
        owner_id = "connector"

        async def read(self, tenant_id: str, bot_id: str) -> BotLease | None:
            owned = runtime._owned.get((tenant_id, bot_id))
            return owned.lease if owned else None

    runtime = ConnectorRuntime(
        tenant_id=TENANT,
        handled_channels=frozenset({"WECOM"}),
        adapter=_Adapter(),  # type: ignore[arg-type]
        leases=Leases(),  # type: ignore[arg-type]
        replies=replies,  # type: ignore[arg-type]
        publisher=publisher,  # type: ignore[arg-type]
        outbound=object(),  # type: ignore[arg-type]
        snapshot=object(),  # type: ignore[arg-type]
        renew_sec=1.0,
        platform_settings=_PlatformSettings(),  # type: ignore[arg-type]
        batch_journal=batch_journal,  # type: ignore[arg-type]
        attachment_concurrency=attachment_concurrency,
        inbound_queue_size=inbound_queue_size,
    )
    runtime._owned[(TENANT, BOT)] = _owned(1)
    return runtime, replies, publisher


def _message(message_id: str, text: str) -> WeComInboundMessage:
    return WeComInboundMessage(
        bot_id=BOT,
        message_id=message_id,
        external_user_id="user",
        external_conversation_id=None,
        message_type="text",
        text=text,
        reply_id=f"reply-{message_id}",
    )


@pytest.mark.parametrize("text", ["/new", "/new arg", "/confirm"])
async def test_command_message_publishes_without_a_coroutine_frame(text: str) -> None:
    runtime, replies, publisher = _runtime(batch_journal=_MemoryJournal())

    await runtime._publish_inbound(_message("command-1", text))

    assert [event.external_message_id for event in publisher.events] == ["command-1"]
    assert replies.messages[-1]["message_id"] == "command-1"


async def test_text_message_is_batched_then_published() -> None:
    journal = _MemoryJournal()
    runtime, _replies, publisher = _runtime(batch_journal=journal)

    message = _message("text-1", "你好")
    await runtime._publish_inbound(message)
    async with asyncio.timeout(1):
        while journal.writes < 3:
            await asyncio.sleep(0.001)

    assert journal.writes == 3
    assert next(iter(journal.batches.values())).state == "PUBLISHED"
    assert [event.external_message_id for event in publisher.events] == ["text-1"]
    assert publisher.events[0].received_at == message.received_at


@pytest.mark.parametrize("lost_lease", [False, True])
async def test_stop_waits_for_first_publication_under_its_lease(
    monkeypatch: pytest.MonkeyPatch, lost_lease: bool,
) -> None:
    runtime, _, publisher = _runtime(batch_journal=_MemoryJournal())
    entered, release = asyncio.Event(), asyncio.Event()
    publish = publisher.publish

    async def blocked(
        event: InboundEvent, *, dedupe_ids: Sequence[str] | None, lease_valid: Callable[[], bool],
    ) -> PublishOutcome:
        if event.external_message_id == "first":
            entered.set()
            await release.wait()
        return await publish(event, dedupe_ids=dedupe_ids, lease_valid=lease_valid)

    monkeypatch.setattr(publisher, "publish", blocked)
    await runtime._publish_inbound(_message("first", "hello"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    stop = asyncio.create_task(runtime._publish_inbound(_message("next", "/stop")))
    try:
        await asyncio.sleep(0)
        assert not stop.done() and not publisher.events
        if lost_lease:
            runtime._owned[(TENANT, BOT)] = _owned(2)
            await runtime._drop_inbound_bot(TENANT, BOT)
        release.set()
        await asyncio.wait_for(stop, timeout=1)
        expected = [] if lost_lease else ["first", "next"]
        assert [event.external_message_id for event in publisher.events] == expected
    finally:
        release.set()
        await runtime._cancel_tasks((stop,))
        await runtime._drop_inbound_bot(TENANT, BOT)


@pytest.mark.parametrize("replace_lease", [False, True])
async def test_inbound_lease_change_during_lookup_drops_old_frame_and_queue(
    replace_lease: bool,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedLookup(_MemoryJournal):
        async def member_batch(self, *, tenant_id: str, bot_id: str, message_id: str) -> str | None:
            entered.set()
            await release.wait()
            return await super().member_batch(tenant_id=tenant_id, bot_id=bot_id, message_id=message_id)

    journal = DelayedLookup()
    runtime, replies, publisher = _runtime(batch_journal=journal)
    consumer = asyncio.create_task(runtime._inbound_loop())
    try:
        runtime.raw_sink(_message("blocked", "hello"))
        runtime.raw_sink(_message("queued", "/new"))
        await asyncio.wait_for(entered.wait(), timeout=1)
        runtime._owned.pop((TENANT, BOT))
        await runtime._drop_inbound_bot(TENANT, BOT)
        if replace_lease:
            runtime._owned[(TENANT, BOT)] = _owned(2)
            runtime.raw_sink(_message("fresh", "/new"))
        release.set()
        await asyncio.wait_for(runtime._queue.join(), timeout=1)
        assert not consumer.done()
        assert not journal.writes and not journal.members
        assert [e.external_message_id for e in publisher.events] == (["fresh"] if replace_lease else [])
        assert all(m["message_id"] != "queued" for m in replies.messages)
    finally:
        release.set()
        await runtime._cancel_tasks((consumer,))
        await runtime._drop_inbound_bot(TENANT, BOT)


async def test_changed_epoch_after_journal_write_leaves_batch_for_new_owner() -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedSave(_MemoryJournal):
        async def save(self, *, tenant_id: str, bot_id: str, lease: BatchLease, payload: BatchRecord) -> None:
            await super().save(tenant_id=tenant_id, bot_id=bot_id, lease=lease, payload=payload)
            if payload.state == "PUBLISHING":
                entered.set()
                await release.wait()

    journal = PausedSave()
    runtime, _, publisher = _runtime(batch_journal=journal)
    coordinator = runtime._batch_coordinator
    assert coordinator is not None
    try:
        await runtime._publish_inbound(_message("stale", "hello"))
        await asyncio.wait_for(entered.wait(), timeout=1)
        runtime._owned[(TENANT, BOT)] = _owned(2)
        release.set()
        async with asyncio.timeout(1):
            while coordinator.pending_count:
                await asyncio.sleep(0)
        assert not publisher.events
        (record,) = journal.batches.values()
        assert record.state == "PUBLISHING"
        await runtime._recover_batches()
        await asyncio.wait_for(coordinator.flush_all(), timeout=1)
        assert publisher.events == [record.event]
        assert journal.batches[record.batch_id].state == "PUBLISHED"
    finally:
        release.set()
        await runtime._drop_inbound_bot(TENANT, BOT)


class _OrderAdapter:
    name = "WECOM"

    def __init__(self) -> None:
        self.events: list[Any] = []

    async def apply_snapshot(self, items: Any) -> None:
        self.events.append(("apply", tuple(item.bot_id for item in items)))


class _RecordingCoordinator:
    def __init__(self) -> None:
        self.recovered: list[tuple[str, str]] = []
        self.suspended: list[tuple[str, str]] = []

    async def recover(self, tenant_id: str, bot_id: str) -> None:
        self.recovered.append((tenant_id, bot_id))

    async def suspend_bot(self, tenant_id: str, bot_id: str) -> None:
        self.suspended.append((tenant_id, bot_id))


async def test_apply_loop_recovers_selected_bots_before_applying_snapshot() -> None:
    runtime, _replies, _publisher = _runtime(batch_journal=_MemoryJournal())
    adapter = _OrderAdapter()
    runtime._adapter = adapter  # type: ignore[assignment]
    runtime._desired_items = (SimpleNamespace(bot_id=BOT, enabled=True),)  # type: ignore[assignment]
    coordinator = _RecordingCoordinator()
    runtime._batch_coordinator = coordinator  # type: ignore[assignment]
    task = asyncio.create_task(runtime._apply_loop())
    runtime._apply_event.set()
    async with asyncio.timeout(1):
        while len(adapter.events) < 1 or not coordinator.recovered:
            await asyncio.sleep(0.005)
    assert coordinator.recovered == [(TENANT, BOT)]
    assert adapter.events == [("apply", (BOT,))]
    runtime._stopped.set()
    runtime._apply_event.set()
    await asyncio.wait_for(task, timeout=1)


async def test_recover_batches_uses_only_the_selected_lease_keys() -> None:
    runtime, _replies, _publisher = _runtime(batch_journal=_MemoryJournal())
    other = "bot-other"
    runtime._owned[(TENANT, other)] = _owned(2, other)
    coordinator = _RecordingCoordinator()
    runtime._batch_coordinator = coordinator  # type: ignore[assignment]

    await runtime._recover_batches([(TENANT, BOT)])
    await runtime._recover_batches([(TENANT, BOT)])
    await runtime._recover_batches([(TENANT, BOT), (TENANT, other)])

    assert coordinator.recovered == [(TENANT, BOT), (TENANT, other)]
    assert coordinator.suspended == []


async def test_apply_loop_does_not_gate_recovery_on_other_bot_connection() -> None:
    runtime, _replies, _publisher = _runtime(batch_journal=_MemoryJournal())
    other = "bot-backoff"
    runtime._owned[(TENANT, other)] = _owned(2, other)
    runtime._desired_items = (  # type: ignore[assignment]
        SimpleNamespace(bot_id=BOT, enabled=True),
        SimpleNamespace(bot_id=other, enabled=True),
    )

    class BackoffAdapter:
        name = "WECOM"

        def __init__(self) -> None:
            self.applied: list[tuple[str, ...]] = []
            self.connection_states = {
                BOT: "BACKOFF",
                other: "BACKOFF",
            }

        async def apply_snapshot(self, items: Any) -> None:
            self.applied.append(tuple(item.bot_id for item in items))

    adapter = BackoffAdapter()
    runtime._adapter = adapter  # type: ignore[assignment]
    coordinator = _RecordingCoordinator()
    runtime._batch_coordinator = coordinator  # type: ignore[assignment]
    task = asyncio.create_task(runtime._apply_loop())
    runtime._apply_event.set()
    try:
        async with asyncio.timeout(0.5):
            while not adapter.applied:
                await asyncio.sleep(0.005)
        assert coordinator.recovered == [(TENANT, BOT), (TENANT, other)]
    finally:
        runtime._stopped.set()
        runtime._apply_event.set()
        await asyncio.wait_for(task, timeout=1)


async def test_recover_batches_retries_under_new_lease_epoch() -> None:
    runtime, _replies, _publisher = _runtime(batch_journal=_MemoryJournal())
    coordinator = _RecordingCoordinator()
    runtime._batch_coordinator = coordinator  # type: ignore[assignment]
    await runtime._recover_batches([(TENANT, BOT)])
    assert coordinator.recovered == [(TENANT, BOT)]

    runtime._owned[(TENANT, BOT)] = _owned(2)
    await runtime._recover_batches([(TENANT, BOT)])
    assert coordinator.recovered == [(TENANT, BOT), (TENANT, BOT)]


async def test_recover_batches_suspends_if_lease_changes_during_recovery() -> None:
    runtime, _replies, _publisher = _runtime(batch_journal=_MemoryJournal())
    entered = asyncio.Event()
    release = asyncio.Event()

    class RacingCoordinator(_RecordingCoordinator):
        async def recover(self, tenant_id: str, bot_id: str) -> None:
            entered.set()
            await release.wait()
            await super().recover(tenant_id, bot_id)

    coordinator = RacingCoordinator()
    runtime._batch_coordinator = coordinator  # type: ignore[assignment]
    task = asyncio.create_task(runtime._recover_batches([(TENANT, BOT)]))
    await asyncio.wait_for(entered.wait(), timeout=1)
    runtime._owned[(TENANT, BOT)] = _owned(2)
    release.set()
    await asyncio.wait_for(task, timeout=1)

    assert coordinator.recovered == [(TENANT, BOT)]
    assert coordinator.suspended == [(TENANT, BOT)]
    assert runtime._recovered == {}


async def test_apply_loop_skips_bot_lost_during_recovery() -> None:
    runtime, _replies, _publisher = _runtime(batch_journal=_MemoryJournal())
    adapter = _OrderAdapter()
    runtime._adapter = adapter  # type: ignore[assignment]
    runtime._desired_items = (SimpleNamespace(bot_id=BOT, enabled=True),)  # type: ignore[assignment]
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingCoordinator(_RecordingCoordinator):
        async def recover(self, tenant_id: str, bot_id: str) -> None:
            entered.set()
            await release.wait()
            await super().recover(tenant_id, bot_id)

    coordinator = BlockingCoordinator()
    runtime._batch_coordinator = coordinator  # type: ignore[assignment]
    task = asyncio.create_task(runtime._apply_loop())
    runtime._apply_event.set()
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        runtime._owned.pop((TENANT, BOT))
        release.set()
        async with asyncio.timeout(1):
            while not adapter.events:
                await asyncio.sleep(0.005)
        assert adapter.events == [("apply", ())]
        assert coordinator.suspended == [(TENANT, BOT)]
    finally:
        runtime._stopped.set()
        runtime._apply_event.set()
        await asyncio.wait_for(task, timeout=1)


async def test_apply_loop_skips_bot_whose_epoch_changed_during_recovery() -> None:
    runtime, _replies, _publisher = _runtime(batch_journal=_MemoryJournal())
    adapter = _OrderAdapter()
    runtime._adapter = adapter  # type: ignore[assignment]
    runtime._desired_items = (SimpleNamespace(bot_id=BOT, enabled=True),)  # type: ignore[assignment]
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingCoordinator(_RecordingCoordinator):
        async def recover(self, tenant_id: str, bot_id: str) -> None:
            entered.set()
            await release.wait()
            await super().recover(tenant_id, bot_id)

    coordinator = BlockingCoordinator()
    runtime._batch_coordinator = coordinator  # type: ignore[assignment]
    task = asyncio.create_task(runtime._apply_loop())
    runtime._apply_event.set()
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        runtime._owned[(TENANT, BOT)] = _owned(2)
        release.set()
        async with asyncio.timeout(1):
            while not adapter.events:
                await asyncio.sleep(0.005)
        assert adapter.events == [("apply", ())]
        assert coordinator.suspended == [(TENANT, BOT)]
    finally:
        runtime._stopped.set()
        runtime._apply_event.set()
        await asyncio.wait_for(task, timeout=1)


async def test_inbound_loop_keeps_consuming_after_one_bad_message() -> None:
    runtime, _replies, _publisher = _runtime()
    handled: list[str] = []

    async def flaky(message: WeComInboundMessage) -> None:
        handled.append(message.message_id)
        if len(handled) == 1:
            raise RuntimeError("boom")

    runtime._publish_inbound = flaky  # type: ignore[method-assign]
    task = asyncio.create_task(runtime._inbound_loop())
    runtime.raw_sink(_message("bad-1", "first"))
    runtime.raw_sink(_message("good-1", "second"))

    await asyncio.sleep(0.05)

    assert handled == ["bad-1", "good-1"]
    runtime._stopped.set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("action", ["lost", "release"])
async def test_revoke_before_another_redis_await(action: str) -> None:
    runtime, replies, publisher = _runtime(batch_journal=_MemoryJournal())
    entered, unblock = asyncio.Event(), asyncio.Event()
    runtime._owned[(TENANT, "other")] = _owned(2, "other")

    class BlockedLeases:
        ttl_sec = 60

        async def renew(self, lease: BotLease) -> BotLease | None:
            if lease.bot_id == BOT:
                return None
            entered.set()
            await unblock.wait()
            return lease

        async def release(self, lease: BotLease) -> bool:
            entered.set()
            await unblock.wait()
            return True

    runtime._leases = BlockedLeases()  # type: ignore[assignment]
    runtime._renew_sec = 0
    task = asyncio.create_task(runtime._lease_loop() if action == "lost" else runtime.on_snapshot(()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert (TENANT, BOT) not in runtime.owned_bots
        if action == "release":
            assert not runtime.owned_bots
        runtime.raw_sink(_message("late", "/new"))
        await runtime._publish_inbound(_message("late", "text"))
        assert runtime._queue.empty() and not publisher.events and not replies.messages
    finally:
        await runtime._cancel_tasks((task,))
        unblock.set()


async def test_local_expiry_blocks_queued_commands_and_recovery_until_renewed() -> None:
    runtime, replies, publisher = _runtime(batch_journal=_MemoryJournal())
    runtime._owned[(TENANT, BOT)] = _owned(1, ttl=-1)
    runtime.raw_sink(_message("late", "/stop"))
    await runtime._publish_inbound(_message("late", "text"))
    await runtime._recover_batches()
    assert runtime._queue.empty() and not replies.messages and not publisher.events
    assert not runtime._recovered


async def test_command_rechecks_redis_when_local_lease_still_looks_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _, publisher = _runtime(batch_journal=_MemoryJournal())

    async def read(tenant_id: str, bot_id: str) -> BotLease:
        return _owned(2).lease

    monkeypatch.setattr(runtime._leases, "read", read)
    await runtime._publish_inbound(_message("late", "/new"))
    assert not publisher.events


async def test_snapshot_cannot_reacquire_during_old_connection_cleanup() -> None:
    runtime, _, _ = _runtime(batch_journal=_MemoryJournal())
    item = runtime._owned.pop((TENANT, BOT)).item
    entered, resume = asyncio.Event(), asyncio.Event()

    class Leases:
        ttl_sec = 60
        owner_id = "connector"

        async def acquire(self, tenant_id: str, bot_id: str) -> BotLease:
            assert bot_id != BOT or resume.is_set()
            return _owned(2, bot_id).lease

    class Adapter:
        async def drop_bot(self, bot_id: str) -> None:
            entered.set()
            await resume.wait()

    runtime._adapter = Adapter()  # type: ignore[assignment]
    runtime._leases = Leases()  # type: ignore[assignment]
    runtime._outbound = SimpleNamespace(set_bots=lambda bots: None)
    retiring = asyncio.create_task(runtime._retire({(TENANT, BOT)}, disconnect=True))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        await runtime.on_snapshot((item, _owned(1, "other").item))
        assert runtime.owned_bots == ((TENANT, "other"),)
    finally:
        resume.set()
        await retiring
    await runtime._reconcile()
    assert runtime._inbound_epoch(TENANT, BOT) == 2


async def test_connector_unwinds_before_start_when_adapter_build_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, Mock

    from muad_im_connector import main

    redis = AsyncMock()
    create = Mock(return_value=redis)
    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setenv("CONSOLE_PLATFORM_URL", "http://console.invalid")
    monkeypatch.setenv("REDIS_CLUSTER_SEEDS", " , one:1, two:2, one:1")
    monkeypatch.setattr(main, "create_redis_client", create)
    monkeypatch.setattr(main, "_build_adapter", Mock(side_effect=ValueError("invalid adapter")))
    with pytest.raises(ValueError, match="invalid adapter"):
        async with main.lifespan(main.app):
            pytest.fail("startup must fail")
    assert create.call_args.kwargs["seeds"] == ["one:1", "two:2", "one:1"]
    redis.aclose.assert_awaited_once_with()


async def test_queue_budget_includes_active_frames_and_preserves_room_for_other_sources() -> None:
    runtime, _, _ = _runtime(inbound_queue_size=3)
    started, release, healthy = asyncio.Event(), asyncio.Event(), asyncio.Event()
    handled: list[str] = []

    async def publish(message: WeComInboundMessage) -> None:
        handled.append(message.message_id)
        if message.message_id == "a":
            started.set()
            await release.wait()
        if message.message_id == "b":
            healthy.set()

    runtime._publish_inbound = publish  # type: ignore[method-assign]
    task = asyncio.create_task(runtime._inbound_loop())
    try:
        runtime.raw_sink(_message("a", "slow"))
        await asyncio.wait_for(started.wait(), 1)
        runtime.raw_sink(_message("next", "wait"))
        runtime.raw_sink(_message("over", "busy"))
        runtime.raw_sink(replace(_message("b", "ok"), external_user_id="another"))
        await asyncio.wait_for(healthy.wait(), 1)
        release.set()
        await asyncio.wait_for(runtime._queue.join(), 1)
        assert handled == ["a", "b", "next"]
        assert not runtime._streams and runtime._queued == 0
    finally:
        await runtime._cancel_tasks((task,))


async def test_stop_cannot_overtake_unregistered_reply_target(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, replies, publisher = _runtime(batch_journal=_MemoryJournal())
    entered, release = asyncio.Event(), asyncio.Event()
    remember = replies.remember_message

    async def blocked(**values: object) -> None:
        if values["message_id"] == "old":
            entered.set()
            await release.wait()
        await remember(**values)

    monkeypatch.setattr(replies, "remember_message", blocked)
    task = asyncio.create_task(runtime._inbound_loop())
    try:
        runtime.raw_sink(_message("old", "hello"))
        await asyncio.wait_for(entered.wait(), 1)
        runtime.raw_sink(_message("stop", "/stop"))
        async with asyncio.timeout(1):
            while not runtime._queue.empty():
                await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not publisher.events
        release.set()
        await asyncio.wait_for(runtime._queue.join(), 2)
        assert [event.external_message_id for event in publisher.events] == ["old", "stop"]
    finally:
        release.set()
        await runtime._cancel_tasks((task,))
        await runtime._drop_inbound_bot(TENANT, BOT)


@pytest.mark.parametrize("next_text", ["hello", "/new"])
async def test_stop_can_pass_an_ordinary_frame_waiting_for_retries(
    monkeypatch: pytest.MonkeyPatch, next_text: str,
) -> None:
    from redis.exceptions import ResponseError

    runtime, _, publisher = _runtime(batch_journal=_MemoryJournal())
    rejected, stopped = asyncio.Event(), asyncio.Event()

    async def publish(
        event: InboundEvent, *, dedupe_ids: Sequence[str] | None, lease_valid: Callable[[], bool],
    ) -> PublishOutcome:
        if event.external_message_id == "stop":
            stopped.set()
            return PublishOutcome.PUBLISHED
        assert event.external_message_id == "first"
        rejected.set()
        raise ResponseError("INBOUND_FULL")

    monkeypatch.setattr(publisher, "publish", publish)
    task = asyncio.create_task(runtime._inbound_loop())
    try:
        runtime.raw_sink(_message("first", "earlier"))
        runtime.raw_sink(_message("next", next_text))
        await asyncio.wait_for(rejected.wait(), 1)
        runtime.raw_sink(_message("stop", "/stop"))
        await asyncio.wait_for(stopped.wait(), 0.5)
    finally:
        await runtime._cancel_tasks((task,))
        await runtime._drop_inbound_bot(TENANT, BOT)
