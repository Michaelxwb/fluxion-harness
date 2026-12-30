"""Outbound retry safety: partial sends and stream buffers must not duplicate or vanish."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from muad_contracts import AttachmentRef, DeliveryRouteInput
from muad_contracts.im import DeliveryCommand, DeliveryKind
from muad_im_connector.channels.outcomes import (
    ChannelNotReady,
    SendOutcomeUnknown,
    SendRejected,
)
from muad_im_connector.outbound import CommandExecutor, CommandStatus

pytestmark = pytest.mark.unit

TENANT = "tenant-retry"
BOT = "bot-retry"
RUN = uuid.uuid4()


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

    async def resolve_ref(self, **_: object) -> None:
        return None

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
    def __init__(self) -> None:
        self.reply_texts: list[str] = []
        self.actives: list[str] = []
        self.frames: list[tuple[str, bool]] = []
        self.artifacts: list[str] = []
        self.artifact_errors: dict[str, Exception] = {}
        self.stream_error: Exception | None = None

    def has_bot(self, bot_id: str) -> bool:
        return True

    def route_key(self, route: DeliveryRouteInput) -> str:
        return f"{route.bot_id}:{route.external_user_id}"

    async def send_reply_text(
        self, route: DeliveryRouteInput, reply_ref: str, text: str,
        *, before_send: object = None,
    ) -> None:
        if callable(before_send):
            await before_send()
        self.reply_texts.append(text)

    async def send_active(
        self, route: DeliveryRouteInput, message: object, *, before_send: object = None
    ) -> None:
        if callable(before_send):
            await before_send()
        self.actives.append(getattr(message, "text", ""))

    async def send_reply_stream(
        self,
        route: DeliveryRouteInput,
        reply_ref: str,
        stream_id: str,
        text: str,
        *,
        finish: bool,
        before_send: object = None,
    ) -> None:
        error, self.stream_error = self.stream_error, None
        if error is not None:
            raise error
        self.frames.append((text, finish))

    async def deliver_artifact_with_target(
        self,
        route: DeliveryRouteInput,
        artifact: AttachmentRef,
        *,
        tenant_id: str,
        run_id: str | None,
        reply_ref: str | None,
        file_only: bool = False,
        before_send: object = None,
    ) -> tuple[str, str | None]:
        self.artifacts.append(artifact.storage_key)
        error = self.artifact_errors.get(artifact.storage_key)
        if error is not None:
            raise error
        return "DELIVERED", None


def _attachment(name: str) -> AttachmentRef:
    return AttachmentRef(
        storage_key=f"out/{name}",
        kind="DOCUMENT",
        media_type="application/pdf",
        size=1,
        filename=name,
        checksum="sha256:" + "a" * 64,
        artifact_id=uuid.uuid4(),
    )


def _command(kind: DeliveryKind, *, text: str = "hello", **overrides: object) -> DeliveryCommand:
    values: dict[str, object] = {
        "command_id": uuid.uuid4(),
        "channel": "WECOM",
        "tenant_id": TENANT,
        "bot_id": BOT,
        "run_id": RUN,
        "message_id": "m-1",
        "external_user_id": "user-1",
        "external_conversation_id": "chat-1",
        "kind": kind,
        "text": text,
        "stream_id": "stream-1",
        "created_at": datetime.now(UTC),
    }
    values.update(overrides)
    return DeliveryCommand(**values)  # type: ignore[arg-type]


def _executor(channel: _Channel) -> CommandExecutor:
    return CommandExecutor(
        adapter=channel,  # type: ignore[arg-type]
        leases=_Leases(),  # type: ignore[arg-type]
        replies=_Replies(),  # type: ignore[arg-type]
        owner_id="owner-1",
    )


async def test_text_success_then_first_attachment_not_ready_is_terminal_failed() -> None:
    channel = _Channel()
    first, second = _attachment("a.pdf"), _attachment("b.pdf")
    channel.artifact_errors[first.storage_key] = ChannelNotReady("connecting")
    command = _command(DeliveryKind.TEXT, attachments=(first, second))

    result = await _executor(channel).execute(command)

    assert result.status is CommandStatus.FAILED
    assert result.code == "CHANNEL_UNAVAILABLE"
    assert channel.reply_texts == ["hello"]
    assert channel.artifacts == [first.storage_key]
    assert [(part.kind, part.ordinal, part.status) for part in result.parts] == [
        ("TEXT", 0, "DELIVERED"),
        ("ATTACHMENT", 1, "CANCELLED"),
        ("ATTACHMENT", 2, "CANCELLED"),
    ]


async def test_second_attachment_not_ready_keeps_first_attachment_evidence() -> None:
    channel = _Channel()
    first, second = _attachment("a.pdf"), _attachment("b.pdf")
    channel.artifact_errors[second.storage_key] = ChannelNotReady("connecting")
    command = _command(DeliveryKind.TEXT, attachments=(first, second))

    result = await _executor(channel).execute(command)

    assert result.status is CommandStatus.FAILED
    assert channel.reply_texts == ["hello"]
    assert channel.artifacts == [first.storage_key, second.storage_key]
    assert [(part.kind, part.ordinal, part.status) for part in result.parts] == [
        ("TEXT", 0, "DELIVERED"),
        ("ATTACHMENT", 1, "DELIVERED"),
        ("ATTACHMENT", 2, "CANCELLED"),
    ]


async def test_attachment_unknown_keeps_prior_parts_and_is_terminal() -> None:
    channel = _Channel()
    first, second = _attachment("a.pdf"), _attachment("b.pdf")
    channel.artifact_errors[second.storage_key] = SendOutcomeUnknown("no ack")
    command = _command(DeliveryKind.TEXT, attachments=(first, second))

    result = await _executor(channel).execute(command)

    assert result.status is CommandStatus.UNKNOWN
    assert channel.reply_texts == ["hello"]
    assert [part.status for part in result.parts] == ["DELIVERED", "DELIVERED", "UNKNOWN"]


async def test_attachment_rejected_keeps_prior_parts_and_is_failed() -> None:
    channel = _Channel()
    first, second = _attachment("a.pdf"), _attachment("b.pdf")
    channel.artifact_errors[second.storage_key] = SendRejected("40008")
    command = _command(DeliveryKind.TEXT, attachments=(first, second))

    result = await _executor(channel).execute(command)

    assert result.status is CommandStatus.FAILED
    assert result.code == "40008"
    assert [part.status for part in result.parts] == ["DELIVERED", "DELIVERED", "FAILED"]


async def test_delta_not_ready_retry_does_not_duplicate_body() -> None:
    channel = _Channel()
    channel.stream_error = ChannelNotReady("connecting")
    executor = _executor(channel)
    command = _command(DeliveryKind.DELTA, text="hello")

    first = await executor.execute(command)
    second = await executor.execute(command)

    assert first.status is CommandStatus.RETRY
    assert second.status is CommandStatus.DELIVERED
    assert channel.frames == [("hello", False)]


async def test_terminal_not_ready_retry_keeps_buffered_body() -> None:
    channel = _Channel()
    executor = _executor(channel)
    delta = _command(DeliveryKind.DELTA, text="hello")
    assert (await executor.execute(delta)).status is CommandStatus.DELIVERED

    channel.stream_error = ChannelNotReady("connecting")
    terminal = _command(DeliveryKind.TERMINAL, text="!")
    first = await executor.execute(terminal)
    second = await executor.execute(terminal)

    assert first.status is CommandStatus.RETRY
    assert second.status is CommandStatus.DELIVERED
    assert channel.frames == [("hello", False), ("hello!", True)]


async def test_expired_reply_active_file_has_delivered_attachment_part() -> None:
    channel = _Channel()
    executor = _executor(channel)
    attachment = _attachment("a.pdf")
    command = _command(
        DeliveryKind.TEXT,
        text="hello",
        attachments=(attachment,),
        message_id=None,
        reply_ref="expired-ref",
    )

    result = await executor.execute(command)

    assert result.status is CommandStatus.DEGRADED
    assert channel.reply_texts == []
    assert channel.actives == ["hello"]
    assert [(part.kind, part.ordinal, part.status) for part in result.parts] == [
        ("TEXT", 0, "DEGRADED"),
        ("ATTACHMENT", 1, "DELIVERED"),
    ]


async def test_single_artifact_command_returns_attachment_part() -> None:
    channel = _Channel()
    executor = _executor(channel)
    attachment = _attachment("a.pdf")
    command = _command(
        DeliveryKind.ARTIFACT,
        text="",
        artifact=attachment,
        attachments=(),
        message_id=None,
        reply_ref=None,
    )

    result = await executor.execute(command)

    assert result.status is CommandStatus.DELIVERED
    assert [(part.kind, part.ordinal, part.status) for part in result.parts] == [
        ("ATTACHMENT", 1, "DELIVERED")
    ]

@pytest.mark.parametrize(
    ("error", "expected_status", "expected_part"),
    [
        (SendRejected("40008"), CommandStatus.FAILED, "FAILED"),
        (SendOutcomeUnknown("no ack"), CommandStatus.UNKNOWN, "UNKNOWN"),
    ],
)
async def test_single_artifact_failure_keeps_attachment_part(
    error: Exception, expected_status: CommandStatus, expected_part: str
) -> None:
    channel = _Channel()
    attachment = _attachment("a.pdf")
    channel.artifact_errors[attachment.storage_key] = error
    command = _command(
        DeliveryKind.ARTIFACT,
        text="",
        artifact=attachment,
        attachments=(),
        message_id=None,
        reply_ref=None,
    )

    result = await _executor(channel).execute(command)

    assert result.status is expected_status
    assert [(part.kind, part.ordinal, part.status) for part in result.parts] == [
        ("ATTACHMENT", 1, expected_part)
    ]


async def test_partial_failure_retains_a_preceding_degraded_file_receipt() -> None:
    class LinkFirst(_Channel):
        async def deliver_artifact_with_target(
            self, route: DeliveryRouteInput, artifact: AttachmentRef, *, tenant_id: str,
            run_id: str | None, reply_ref: str | None, file_only: bool = False,
            before_send: object = None,
        ) -> tuple[str, str | None]:
            self.artifacts.append(artifact.storage_key)
            if len(self.artifacts) == 2:
                raise SendRejected("BAD_FILE")
            return "DEGRADED", "https://example.invalid/fetch"

    channel = LinkFirst()
    command = _command(
        DeliveryKind.TEXT, text="", attachments=(_attachment("a.pdf"), _attachment("b.pdf")),
    )
    result = await _executor(channel).execute(command)
    assert result.status is CommandStatus.FAILED
    assert [p.status for p in result.parts] == ["DEGRADED", "FAILED"]
    assert result.fallback_url == "https://example.invalid/fetch"
