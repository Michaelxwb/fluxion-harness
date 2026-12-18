"""Connector outbound readiness: pre-send not-ready is retryable, never terminal."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from muad_contracts import DeliveryRouteInput
from muad_contracts.im import DeliveryCommand, DeliveryKind
from muad_im_connector.channels.outcomes import (
    ChannelNotReady,
    SendOutcomeUnknown,
    SendRejected,
)
from muad_im_connector.outbound import CommandExecutor, CommandStatus

pytestmark = pytest.mark.unit

TENANT = "tenant-readiness"
BOT = "bot-readiness"


@dataclass(frozen=True)
class _Lease:
    owner_id: str
    epoch: int


class _Leases:
    async def read(self, tenant_id: str, bot_id: str) -> _Lease:
        return _Lease(owner_id="owner-1", epoch=1)


@dataclass(frozen=True)
class _Target:
    reply_ref: str = "req-1"
    epoch: int = 1
    expires_at: float = 0.0


class _Replies:
    async def resolve_message(self, **_: object) -> _Target:
        return _Target()

    async def delivery_receipt(self, **_: object) -> None:
        return None

    async def start_delivery_attempt(self, **_: object) -> bool:
        return True

    async def renew_delivery_intent(self, **_: object) -> bool:
        return True

    async def finish_delivery_attempt(self, **_: object) -> bool:
        return True

    async def abort_delivery_attempt(self, **_: object) -> bool:
        return True

    async def finished_kind(self, **_: object) -> str | None:
        return None

    async def mark_finished(self, **_: object) -> None:
        return None

    async def remember_stream(self, **_: object) -> None:
        return None


class _Channel:
    def __init__(
        self,
        *,
        ready: bool = True,
        reply_error: Exception | None = None,
        active_error: Exception | None = None,
    ) -> None:
        self.ready = ready
        self.reply_error = reply_error
        self.active_error = active_error
        self.replies: list[str] = []
        self.actives: list[str] = []

    def has_bot(self, bot_id: str) -> bool:
        return self.ready

    def route_key(self, route: DeliveryRouteInput) -> str:
        return f"{route.bot_id}:{route.external_user_id}"

    async def send_reply_text(
        self, route: DeliveryRouteInput, reply_ref: str, text: str,
        *, before_send: object = None,
    ) -> None:
        if self.reply_error is not None:
            raise self.reply_error
        if callable(before_send):
            await before_send()
        self.replies.append(text)

    async def send_active(
        self, route: DeliveryRouteInput, message: object, *, before_send: object = None
    ) -> None:
        if self.active_error is not None:
            raise self.active_error
        if callable(before_send):
            await before_send()
        self.actives.append(getattr(message, "text", ""))


def _command() -> DeliveryCommand:
    return DeliveryCommand(
        command_id=uuid.uuid4(),
        channel="WECOM",
        tenant_id=TENANT,
        bot_id=BOT,
        run_id=uuid.uuid4(),
        message_id="message-1",
        external_user_id="user-1",
        external_conversation_id="chat-1",
        kind=DeliveryKind.TEXT,
        text="hello",
        created_at=datetime.now(UTC),
    )


def _executor(channel: _Channel) -> CommandExecutor:
    return CommandExecutor(
        adapter=channel,  # type: ignore[arg-type]
        leases=_Leases(),  # type: ignore[arg-type]
        replies=_Replies(),  # type: ignore[arg-type]
        owner_id="owner-1",
    )


async def test_connecting_bot_is_retry_not_terminal() -> None:
    channel = _Channel(ready=False)
    result = await _executor(channel).execute(_command())

    assert result.status is CommandStatus.RETRY
    assert channel.replies == [] and channel.actives == []


async def test_channel_not_ready_during_send_is_retry() -> None:
    channel = _Channel(reply_error=ChannelNotReady("connecting"))
    result = await _executor(channel).execute(_command())

    assert result.status is CommandStatus.RETRY
    assert channel.actives == [], "not-ready reply must not fall through to active send"


async def test_rejected_send_is_failed() -> None:
    channel = _Channel(reply_error=SendRejected("40008"), active_error=SendRejected("40008"))
    result = await _executor(channel).execute(_command())

    assert result.status is CommandStatus.FAILED
    assert result.code == "40008"


async def test_unknown_send_is_unknown_and_is_not_retried_as_active() -> None:
    channel = _Channel(reply_error=SendOutcomeUnknown("no ack"))
    result = await _executor(channel).execute(_command())

    assert result.status is CommandStatus.UNKNOWN
    assert channel.actives == [], "an uncertain reply cannot trigger a duplicate active send"


async def test_not_ready_active_send_is_retry() -> None:
    channel = _Channel(reply_error=ChannelNotReady("expired"), active_error=ChannelNotReady("down"))
    command = _command().model_copy(update={"message_id": None, "reply_ref": None})
    result = await _executor(channel).execute(command)

    assert result.status is CommandStatus.RETRY


async def test_rejected_active_send_is_failed() -> None:
    channel = _Channel(active_error=SendRejected("40008"))
    command = _command().model_copy(update={"message_id": None, "reply_ref": None})
    result = await _executor(channel).execute(command)

    assert result.status is CommandStatus.FAILED
    assert result.code == "40008"


async def test_unknown_active_send_is_unknown() -> None:
    channel = _Channel(active_error=SendOutcomeUnknown("no ack"))
    command = _command().model_copy(update={"message_id": None, "reply_ref": None})
    result = await _executor(channel).execute(command)

    assert result.status is CommandStatus.UNKNOWN


async def test_probe_adapter_has_bot_only_while_started_and_configured() -> None:
    from muad_contracts import BotSnapshotItem
    from muad_im_connector.channels.probe import HttpProbeChannelAdapter

    adapter = HttpProbeChannelAdapter("http://127.0.0.1:1")
    bot = BotSnapshotItem(
        bot_account_id=uuid.uuid4(),
        bot_id=BOT,
        secret="secret",
        agent_id=uuid.uuid4(),
    )
    assert adapter.has_bot(BOT) is False
    await adapter.apply_snapshot([bot])
    assert adapter.has_bot(BOT) is False
    await adapter.start()
    assert adapter.has_bot(BOT) is True
    await adapter.apply_snapshot([])
    assert adapter.has_bot(BOT) is False
    await adapter.stop()
