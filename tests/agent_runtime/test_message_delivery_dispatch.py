"""TASK-006: Runtime dispatch consumes the strict Gateway envelope and keeps parts."""

from __future__ import annotations

import uuid

import pytest
from muad_agent_runtime.application.message_delivery import (
    MESSAGE_FAILED,
    MESSAGE_UNKNOWN,
    MessageDeliveryPayload,
)
from muad_agent_runtime.application.message_delivery_pump import (
    GatewayMessageDeliverySender,
    MessageDeliveryIntent,
)
from muad_contracts import DeliveryResponse, DeliveryRouteInput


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
