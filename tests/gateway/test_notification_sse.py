"""活动收件箱 SSE 交接、补页与计数。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast

import pytest
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.webchat_events import WebchatNotification, WebchatNotificationPage
from muad_im_gateway.api import webchat
from muad_im_gateway.application.chat_principal import (
    ChatIdentity,
    ChatPrincipalGate,
    ChatSessionCredentials,
    ChatStreamGuard,
)
from muad_im_gateway.application.notification_streams import (
    NotificationSignal,
    NotificationStreamHub,
    NotificationSubscription,
)
from muad_im_gateway.application.webchat_service import WebchatResourceService

USER = uuid.uuid4()
CHAT = cast(ChatIdentity, SimpleNamespace(principal=SimpleNamespace(tenant_id="t1", platform_user_id=USER)))
READY = "event: ready\ndata: {}\n\n"


def _item(seq: int, *, read: bool = False) -> WebchatNotification:
    return WebchatNotification(
        id=uuid.UUID(int=seq), seq=seq, entry_id=uuid.uuid4(), agent_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(), run_id=uuid.uuid4(), kind="RUN_COMPLETED",
        summary="会话有新结果", created_at=datetime.now(UTC), read_at=datetime.now(UTC) if read else None,
    )


def _signal(seq: int, *, read: bool = False) -> NotificationSignal:
    item = _item(seq, read=read)
    return NotificationSignal("t1", USER, item.id, seq, item.model_dump(mode="json"))


class _Fixture:
    def __init__(self, watermark: int | None, end: int) -> None:
        self.published = watermark
        self.end = end
        self.queue = NotificationSubscription(256)
        self.calls: list[tuple[int, int]] = []
        self.hidden: set[int] = set()
        self.registered = False
        self.stall = False
        self.invalidate = False

    @asynccontextmanager
    async def subscribe(self, tenant: str, user_id: uuid.UUID) -> AsyncIterator[NotificationSubscription]:
        assert (tenant, user_id) == ("t1", USER)
        self.registered = True
        try:
            yield self.queue
        finally:
            self.registered = False

    async def watermark(self, tenant_id: str, user_id: uuid.UUID) -> int | None:
        assert self.registered
        return self.published

    async def list_notifications(
        self, chat: ChatIdentity, *, after_seq: int, page: int, page_size: int,
    ) -> WebchatNotificationPage:
        assert self.registered and page == 1 and chat == CHAT
        self.calls.append((after_seq, page_size))
        visible = [i for i in range(after_seq + 1, self.end + 1) if i not in self.hidden]
        seqs = [] if self.stall else visible[:page_size]
        if self.invalidate:
            self.queue.close()
        return WebchatNotificationPage(
            items=[_item(i) for i in seqs], page=page, page_size=page_size, total=len(visible),
            through_seq=self.end, unread_count=self.end - len(self.hidden),
            next_seq=after_seq if self.stall else seqs[-1] if len(visible) > page_size else self.end,
        )

    def stream(self, cursor: int, **options: bool) -> AsyncGenerator[str]:
        return webchat._notification_frames(
            CHAT, cast(WebchatResourceService, self), cast(NotificationStreamHub, self),
            cursor, 0.005, **options,
        )


async def _expect(stream: AsyncIterator[str], seq: int, count: int) -> None:
    frame = await asyncio.wait_for(anext(stream), timeout=1)
    assert frame.startswith(f"id: {seq}\n") and f'"unread_count":{count}}}' in frame


async def test_resume_100_plus_one_before_live_even_when_last_item_equals_next() -> None:
    fixture = _Fixture(151, 151)
    stream = fixture.stream(50)
    await _expect(stream, 51, 151)
    fixture.queue.put_nowait(_signal(152))
    for seq in range(52, 152):
        await _expect(stream, seq, 151)
    await _expect(stream, 152, 152)
    assert fixture.calls == [(50, 100), (150, 100)]
    await stream.aclose()
    assert not fixture.registered


@pytest.mark.parametrize(("watermark", "snapshot"), [(151, False), (None, True)])
async def test_open_and_heartbeats_are_idle_then_count_once(watermark: int | None, snapshot: bool) -> None:
    fixture = _Fixture(watermark, 152)
    stream = fixture.stream(151, snapshot_ready=snapshot)
    assert await anext(stream) == ": heartbeat\n\n"
    assert fixture.calls == []
    for seq in (152, 152, 151, 153):
        fixture.queue.put_nowait(_signal(seq))
    await _expect(stream, 152, 152)
    await _expect(stream, 153, 153)
    fixture.queue.put_nowait(_signal(154, read=True))
    await _expect(stream, 154, 153)
    assert fixture.calls == [(151, 100)]
    await stream.aclose()


async def test_live_only_registers_before_ready_and_does_not_replay_rest_history() -> None:
    fixture = _Fixture(151, 152)
    stream = fixture.stream(0, live=True)
    assert await anext(stream) == READY
    assert await anext(stream) == ": heartbeat\n\n"
    assert fixture.calls == []
    fixture.queue.put_nowait(_signal(152))
    await _expect(stream, 152, 152)
    assert fixture.calls == [(151, 100)]
    await stream.aclose()


async def test_live_does_not_discard_signal_received_while_lookup_in_flight() -> None:
    class _Concurrent(_Fixture):
        async def watermark(self, tenant_id: str, user_id: uuid.UUID) -> int:
            self.queue.put_nowait(_signal(152))
            return 152

    fixture = _Concurrent(151, 152)
    stream = fixture.stream(151, live=True)
    assert await anext(stream) == READY
    await _expect(stream, 152, 152)
    await stream.aclose()


async def test_no_watermark_explicit_backfills_live_closes_if_gap_unproven() -> None:
    fixture = _Fixture(None, 2)
    stream = fixture.stream(0)
    await _expect(stream, 1, 2)
    await stream.aclose()
    fixture = _Fixture(None, 152)
    stream = fixture.stream(0, live=True)
    assert await anext(stream) == READY
    fixture.queue.put_nowait(_signal(152))
    assert await anext(stream, None) is None
    assert fixture.calls == []


async def test_hidden_gap_corrupt_payload_and_jump_restart_from_proven_cursor() -> None:
    fixture = _Fixture(2, 2)
    fixture.hidden.add(2)
    stream = fixture.stream(0)
    await _expect(stream, 1, 1)
    fixture.end = 5
    fixture.queue.put_nowait(_signal(5))
    for seq in (3, 4, 5):
        await _expect(stream, seq, 4)
    for seq, payload in enumerate((None, {}, _signal(11).notification, _signal(9).notification), start=6):
        fixture.end = seq
        fixture.queue.put_nowait(NotificationSignal("t1", USER, uuid.uuid4(), seq, payload))
        await _expect(stream, seq, seq - 1)
    assert [cursor for cursor, _ in fixture.calls] == [0, 2, 5, 6, 7, 8]
    await stream.aclose()


@pytest.mark.parametrize("mode", ["stall", "invalidate", "budget"])
async def test_partial_backfill_must_close_before_live(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webchat, "_NOTIFICATION_BACKFILL_PAGES", 1)
    fixture = _Fixture(101, 101)
    fixture.stall = mode == "stall"
    fixture.invalidate = mode == "invalidate"
    fixture.queue.put_nowait(_signal(102))
    stream = fixture.stream(0)
    if mode == "budget":
        for seq in range(1, 101):
            await _expect(stream, seq, 101)
    assert await anext(stream, None) is None
    assert fixture.calls == [(0, 100)] and not fixture.registered


async def test_snapshot_and_live_cannot_both_own_history() -> None:
    fixture = _Fixture(0, 0)
    with pytest.raises(AppError) as error:
        await webchat.stream_notifications(
            CHAT, cast(WebchatResourceService, fixture), cast(ChatStreamGuard, fixture),
            cast(NotificationStreamHub, fixture), 1.0, snapshot=True, live=True,
        )
    assert error.value.code == ErrorCode.COMMON_VALIDATION_ERROR and not fixture.registered


async def test_reconnect_checks_stale_watermark_and_closes_prefetched_frames() -> None:
    fixture = _Fixture(151, 153)
    identity = cast(ChatIdentity, SimpleNamespace(expires_at=datetime.now(UTC) + timedelta(hours=1)))
    guard = ChatStreamGuard(
        cast(ChatPrincipalGate, object()), cast(ChatSessionCredentials, object()), identity, recheck_sec=30,
    )
    response = await webchat.stream_notifications(
        CHAT, cast(WebchatResourceService, fixture), guard, cast(NotificationStreamHub, fixture),
        1.0, after_seq=151, last_event_id="151",
    )
    frames = cast(AsyncGenerator[str], response.body_iterator)
    await _expect(frames, 152, 153)
    await asyncio.sleep(0)  # 允许 guard 预取下一帧，模拟客户端在两帧之间断开。
    assert fixture.registered and fixture.calls == [(151, 100)]
    await frames.aclose()
    assert not fixture.registered
