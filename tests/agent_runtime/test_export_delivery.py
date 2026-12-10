from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from muad_agent_core.tools import ToolCall
from muad_agent_runtime.application.attachments import tools
from muad_agent_runtime.application.attachments.tools import AttachmentToolSet
from muad_agent_runtime.infrastructure.gateway_delivery_client import (
    DeliveryNotSentError,
    DeliveryUnavailableError,
)
from muad_agent_tools.ports import DeliveryOutcome, ExportArtifactSource
from muad_contracts import DeliveryRouteInput


def _row(*, conversation_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        artifact_type="OUTPUT",
        conversation_id=conversation_id,
        media_type="application/zip",
        metadata_json={"filename": "run.zip"},
        storage_key="outbound/run.zip",
        size=3,
        checksum="sha256:" + "a" * 64,
    )


def _toolset(
    *,
    conversation_id: uuid.UUID,
    route: DeliveryRouteInput,
    delivery_client: object | None = None,
) -> AttachmentToolSet:
    return AttachmentToolSet(
        session_factory=lambda: None,  # type: ignore[arg-type]
        artifact_root="/tmp/does-not-matter",
        tenant_id="tenant",
        run_id=uuid.uuid4(),
        conversation_id=conversation_id,
        user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        has_delivery_route=True,
        delivery_route=route,
        delivery_client=delivery_client,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_local_stream_delivery_returns_delivered_receipt(monkeypatch) -> None:
    async def fake_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(tools, "publish_artifact_to_conversation", fake_publish)
    conversation_id = uuid.uuid4()
    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WEBCHAT", bot_id="web", external_user_id="u"),
    )

    receipt = await toolset.deliver_registered(_row(conversation_id=conversation_id))

    assert receipt.outcome is DeliveryOutcome.DELIVERED
    assert "run.zip" in receipt.text


@pytest.mark.asyncio
async def test_local_stream_publication_failure_returns_failed_receipt(monkeypatch) -> None:
    async def fake_publish(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(tools, "publish_artifact_to_conversation", fake_publish)
    conversation_id = uuid.uuid4()
    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WEBCHAT", bot_id="web", external_user_id="u"),
    )

    receipt = await toolset.deliver_registered(_row(conversation_id=conversation_id))

    assert receipt.outcome is DeliveryOutcome.FAILED
    assert "可重试" in receipt.text


@pytest.mark.asyncio
async def test_gateway_delivery_returns_degraded_receipt(monkeypatch) -> None:
    async def fake_publish(*args, **kwargs):
        return None

    class FakeClient:
        async def deliver(self, request):
            assert request.file_only is False
            return SimpleNamespace(delivered=True, outcome="DEGRADED", fallback_url="https://x")

    monkeypatch.setattr(tools, "publish_artifact_to_conversation", fake_publish)
    conversation_id = uuid.uuid4()
    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="u"),
        delivery_client=FakeClient(),
    )

    receipt = await toolset.deliver_registered(_row(conversation_id=conversation_id))

    assert receipt.outcome is DeliveryOutcome.DEGRADED
    assert receipt.fallback_url == "https://x"


@pytest.mark.parametrize("source", list(ExportArtifactSource))
async def test_generic_redelivery_of_export_remains_file_only(monkeypatch, source: str) -> None:
    conversation_id = uuid.uuid4()
    row = _row(conversation_id=conversation_id)
    row.metadata_json["source"] = source

    class FakeClient:
        async def deliver(self, request):
            assert request.file_only is True
            raise DeliveryNotSentError("refused")

    async def load(_artifact_id: str):
        return row

    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="u"),
        delivery_client=FakeClient(),
    )
    monkeypatch.setattr(toolset, "_load", load)
    arguments = {"artifact_id": str(row.id)}
    call = ToolCall(call_id="redelivery", name="deliver_artifact", arguments=arguments)
    result = await toolset.deliver_artifact(arguments, call=call)
    assert str(row.id) in result.content


@pytest.mark.asyncio
async def test_gateway_unavailable_returns_unconfirmed_receipt() -> None:
    class FakeClient:
        async def deliver(self, request):
            raise DeliveryUnavailableError("timeout")

    conversation_id = uuid.uuid4()
    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="u"),
        delivery_client=FakeClient(),
    )

    receipt = await toolset.deliver_registered(_row(conversation_id=conversation_id))

    assert receipt.outcome is DeliveryOutcome.UNCONFIRMED


@pytest.mark.asyncio
async def test_gateway_not_sent_returns_failed_receipt() -> None:
    class FakeClient:
        async def deliver(self, request):
            raise DeliveryNotSentError("refused")

    conversation_id = uuid.uuid4()
    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="u"),
        delivery_client=FakeClient(),
    )

    receipt = await toolset.deliver_registered(_row(conversation_id=conversation_id))

    assert receipt.outcome is DeliveryOutcome.FAILED
