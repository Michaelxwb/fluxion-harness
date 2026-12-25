"""Connector 入站循环：命令/文本都走真实的批次入口，坏消息不能停掉循环。"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from muad_contracts import InboundEvent
from muad_im_connector.channels.wecom.sdk_port import WeComInboundMessage
from muad_im_connector.platform_settings import ConnectorBatchSettings
from muad_im_connector.runtime import ConnectorRuntime
from muad_im_core.ingress import PublishOutcome

from tests.im_core.test_inbound_batch import MemoryJournal as _MemoryJournal

pytestmark = pytest.mark.unit

TENANT = "tenant"
BOT = "bot"




class _Replies:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.routes: list[dict[str, Any]] = []

    async def remember_message(self, **kwargs: Any) -> None:
        self.messages.append(kwargs)

    async def remember_route(self, **kwargs: Any) -> None:
        self.routes.append(kwargs)


class _Publisher:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def publish(
        self,
        event: Any,
        *,
        dedupe_id: str | None = None,
        dedupe_ids: Any = None,
    ) -> PublishOutcome:
        self.events.append(event)
        return PublishOutcome.PUBLISHED


class _PlatformSettings:
    async def batch(self, tenant_id: str) -> ConnectorBatchSettings:
        return ConnectorBatchSettings(
            quiet_ms=1, max_wait_ms=20, max_attachments=5, reply_target_ttl_sec=600
        )


class _Adapter:
    name = "WECOM"


def _runtime(
    *, batch_journal: _MemoryJournal | None = None,
    attachment_concurrency: int = 8, inbound_queue_size: int = 10_000,
) -> tuple[ConnectorRuntime, _Replies, _Publisher]:
    replies = _Replies()
    publisher = _Publisher()
    runtime = ConnectorRuntime(
        tenant_id=TENANT,
        handled_channels=frozenset({"WECOM"}),
        adapter=_Adapter(),  # type: ignore[arg-type]
        leases=object(),  # type: ignore[arg-type]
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
    runtime._owned[(TENANT, BOT)] = SimpleNamespace(lease=SimpleNamespace(epoch=1))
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


async def test_command_message_publishes_without_a_coroutine_frame() -> None:
    runtime, replies, publisher = _runtime(batch_journal=_MemoryJournal())

    await runtime._publish_inbound(_message("command-1", "/new"))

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

    async def blocked(event: InboundEvent, *, dedupe_ids: Sequence[str] | None) -> PublishOutcome:
        if event.external_message_id == "first":
            entered.set()
            await release.wait()
        return await publish(event, dedupe_ids=dedupe_ids)

    monkeypatch.setattr(publisher, "publish", blocked)
    await runtime._publish_inbound(_message("first", "hello"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    stop = asyncio.create_task(runtime._publish_inbound(_message("next", "/stop")))
    try:
        await asyncio.sleep(0)
        assert not stop.done() and not publisher.events
        if lost_lease:
            runtime._owned[(TENANT, BOT)] = SimpleNamespace(lease=SimpleNamespace(epoch=2))
            await runtime._drop_inbound_bot(TENANT, BOT)
        release.set()
        await asyncio.wait_for(stop, timeout=1)
        expected = [] if lost_lease else ["first", "next"]
        assert [event.external_message_id for event in publisher.events] == expected
    finally:
        release.set()
        await runtime._cancel_tasks((stop,))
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
    runtime._owned[(TENANT, other)] = SimpleNamespace(lease=SimpleNamespace(epoch=2))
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
    runtime._owned[(TENANT, other)] = SimpleNamespace(lease=SimpleNamespace(epoch=2))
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

    runtime._owned[(TENANT, BOT)] = SimpleNamespace(lease=SimpleNamespace(epoch=2))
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
    runtime._owned[(TENANT, BOT)] = SimpleNamespace(lease=SimpleNamespace(epoch=2))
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
        runtime._owned[(TENANT, BOT)] = SimpleNamespace(lease=SimpleNamespace(epoch=2))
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
