"""TASK-006: Runtime dispatch consumes the strict Gateway envelope and keeps parts."""

from __future__ import annotations

import uuid
from dataclasses import replace

import pytest
from muad_agent_runtime.application.message_delivery import (
    MESSAGE_DEGRADED,
    MESSAGE_FAILED,
    MESSAGE_UNKNOWN,
    MessageDeliveryPayload,
)
from muad_agent_runtime.application.message_delivery_pump import (
    GatewayMessageDeliverySender,
    MessageDeliveryIntent,
    _delivery_message,
)
from muad_contracts import AttachmentRef, DeliveryResponse, DeliveryRouteInput


class _Transport:
    def __init__(self, response: DeliveryResponse) -> None:
        self.response = response

    async def deliver(self, request: object, *, trace_id: str = "") -> DeliveryResponse:
        return self.response


def _intent() -> MessageDeliveryIntent:
    owner_id = uuid.uuid4()
    return MessageDeliveryIntent(
        delivery_id=uuid.uuid4(),
        tenant_id="tenant-dispatch",
        message_key=f"execution:{owner_id}:final",
        target_key="WECOM:target",
        kind="TASK_RESULT",
        owner_type="TASK",
        owner_id=owner_id,
        route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="user"),
        payload=MessageDeliveryPayload(text="正文"),
        attempt=1,
        message_id=None,
        agent_id=None,
        platform_user_id=None,
    )


@pytest.mark.parametrize(("source", "kind"), [("msg-1", "question"), (None, "text")])
def test_only_standalone_preview_closes_original_reply(source: str | None, kind: str) -> None:
    intent = replace(_intent(), owner_type="RUN", kind="ASSISTANT", message_id=source)
    message = _delivery_message(intent, intent.payload)
    assert message is not None and message.type == kind and message.text == "正文"


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            DeliveryResponse(
                accepted=False,
                delivered=False,
                deduplicated=False,
                outcome="FAILED",
                error_code="COMMAND_EXECUTION_FAILED",
                parts=[{"kind": "TEXT", "ordinal": 0, "status": "FAILED"}],
            ),
            MESSAGE_FAILED,
        ),
        (
            DeliveryResponse(
                accepted=True,
                delivered=False,
                deduplicated=False,
                outcome=None,
            ),
            MESSAGE_UNKNOWN,
        ),
    ],
)
async def test_gateway_envelope_maps_to_runtime_outcome_with_parts(
    response: DeliveryResponse, expected: str
) -> None:
    sender = GatewayMessageDeliverySender(_Transport(response))
    outcome = await sender.send(_intent(), attempt_id=uuid.uuid4(), lease_epoch=1)
    assert outcome.outcome == expected
    assert outcome.result is not None
    assert "parts" in outcome.result


def _attachment_intent() -> MessageDeliveryIntent:
    attachment = AttachmentRef(
        storage_key="out/report.pdf",
        kind="DOCUMENT",
        media_type="application/pdf",
        size=1,
        filename="report.pdf",
        checksum="sha256:" + "a" * 64,
        artifact_id=uuid.uuid4(),
    )
    return replace(
        _intent(),
        payload=MessageDeliveryPayload(attachments=(attachment,)),
    )


async def test_attachment_degraded_without_evidence_is_unknown() -> None:
    response = DeliveryResponse(
        accepted=True,
        delivered=True,
        deduplicated=False,
        outcome="DEGRADED",
        error_code="REPLY_REF_EXPIRED",
    )
    sender = GatewayMessageDeliverySender(_Transport(response))
    outcome = await sender.send(_attachment_intent(), attempt_id=uuid.uuid4(), lease_epoch=1)
    assert outcome.outcome == MESSAGE_UNKNOWN


async def test_attachment_degraded_with_fallback_link_is_degraded() -> None:
    response = DeliveryResponse(
        accepted=True,
        delivered=True,
        deduplicated=False,
        outcome="DEGRADED",
        fallback_url="https://example.invalid/file",
        parts=[{"kind": "ATTACHMENT", "ordinal": 1, "status": "DEGRADED"}],
    )
    sender = GatewayMessageDeliverySender(_Transport(response))
    outcome = await sender.send(_attachment_intent(), attempt_id=uuid.uuid4(), lease_epoch=1)
    assert outcome.outcome == MESSAGE_DEGRADED
