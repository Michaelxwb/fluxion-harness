"""显式文件交付：先登记，再与后台泵争同一租约立即尝试。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from muad_agent_core.tools import ToolCall
from muad_agent_runtime.application.attachments import tools
from muad_agent_runtime.application.attachments.tools import AttachmentToolSet
from muad_agent_runtime.application.message_delivery_pump import MessageSendOutcome
from muad_agent_tools.ports import DeliveryOutcome, ExportArtifactSource
from muad_contracts import DeliveryRouteInput


def _row(*, conversation_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        version=1,
        task_id=None,
        artifact_type="OUTPUT",
        conversation_id=conversation_id,
        media_type="application/zip",
        metadata_json={"filename": "run.zip"},
        storage_key="outbound/run.zip",
        size=3,
        checksum="sha256:" + "a" * 64,
    )


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    def begin(self):
        return self


class _SessionFactory:
    def __call__(self) -> _Session:
        return _Session()


def _toolset(
    *,
    conversation_id: uuid.UUID,
    route: DeliveryRouteInput,
    delivery_client: object | None = None,
) -> AttachmentToolSet:
    return AttachmentToolSet(
        session_factory=lambda: _SessionFactory(),  # type: ignore[arg-type]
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


def _patch_delivery(
    monkeypatch: pytest.MonkeyPatch, outcome: MessageSendOutcome
) -> dict:
    captured: dict = {}

    async def fake_enqueue(session, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(id=uuid.uuid4(), target_key="WECOM:target")

    async def fake_deliver_now(*, intent, **kwargs):
        captured["intent"] = intent
        return outcome

    monkeypatch.setattr(tools, "enqueue_message_delivery", fake_enqueue)
    monkeypatch.setattr(tools, "deliver_registered_now", fake_deliver_now)
    return captured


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
async def test_local_stream_lost_commit_returns_unconfirmed_receipt(monkeypatch) -> None:
    async def fake_publish(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(tools, "publish_artifact_to_conversation", fake_publish)
    conversation_id = uuid.uuid4()
    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WEBCHAT", bot_id="web", external_user_id="u"),
    )

    receipt = await toolset.deliver_registered(_row(conversation_id=conversation_id))

    assert receipt.outcome is DeliveryOutcome.UNCONFIRMED
    assert "暂时未知" in receipt.text


@pytest.mark.asyncio
async def test_explicit_delivery_too_small_returns_a_clear_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_delivery(
        monkeypatch,
        MessageSendOutcome(outcome="FAILED", result={"code": "ARTIFACT_TOO_SMALL"}),
    )
    conversation_id = uuid.uuid4()
    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="u"),
        delivery_client=SimpleNamespace(),
    )

    receipt = await toolset.deliver_registered(_row(conversation_id=conversation_id))

    assert receipt.outcome is DeliveryOutcome.FAILED
    assert "文件太小" in receipt.text
    assert "ARTIFACT_TOO_SMALL" not in receipt.text


@pytest.mark.asyncio
async def test_explicit_delivery_degrades_to_a_real_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(tools, "publish_artifact_to_conversation", fake_publish)
    captured = _patch_delivery(
        monkeypatch,
        MessageSendOutcome(
            outcome="DEGRADED", result={"fallback_url": "https://x"}
        ),
    )
    conversation_id = uuid.uuid4()
    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="u"),
        delivery_client=SimpleNamespace(),
    )

    receipt = await toolset.deliver_registered(_row(conversation_id=conversation_id))

    assert receipt.outcome is DeliveryOutcome.DEGRADED
    assert receipt.fallback_url == "https://x"
    assert captured["payload"].single_type == "artifact"
    assert captured["payload"].file_only is False


@pytest.mark.parametrize("source", list(ExportArtifactSource))
@pytest.mark.asyncio
async def test_generic_export_redelivery_is_file_only(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    conversation_id = uuid.uuid4()
    row = _row(conversation_id=conversation_id)
    row.metadata_json["source"] = source
    captured = _patch_delivery(
        monkeypatch,
        MessageSendOutcome(outcome="UNKNOWN", result={"reason": "refused"}),
    )

    async def load(_artifact_id: str):
        return row, None

    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="u"),
        delivery_client=SimpleNamespace(),
    )
    monkeypatch.setattr(toolset, "_delivery_input", load)
    call = ToolCall(call_id="redelivery", name="deliver_artifact", arguments={})
    result = await toolset.deliver_artifact(
        {"artifact_id": str(row.id)}, call=call
    )
    assert captured["payload"].file_only is True
    assert str(row.id) in result.content


@pytest.mark.asyncio
async def test_unknown_result_returns_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_delivery(
        monkeypatch, MessageSendOutcome(outcome="UNKNOWN", result={"reason": "timeout"})
    )
    conversation_id = uuid.uuid4()
    toolset = _toolset(
        conversation_id=conversation_id,
        route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="u"),
        delivery_client=SimpleNamespace(),
    )

    receipt = await toolset.deliver_registered(_row(conversation_id=conversation_id))

    assert receipt.outcome is DeliveryOutcome.UNCONFIRMED
