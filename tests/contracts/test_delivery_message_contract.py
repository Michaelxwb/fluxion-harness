"""DeliveryMessage 的消息附件契约：多附件一条消息，text/attachments 至少一个非空。"""

from __future__ import annotations

import uuid
from typing import get_args

import pytest
from muad_contracts import DeliveryAuditOutcome, DeliveryMessage, DeliveryPartStatus
from muad_contracts.channel import AttachmentRef
from pydantic import ValidationError


def _ref() -> AttachmentRef:
    return AttachmentRef(
        storage_key="tenant/a/file",
        kind="DOCUMENT",
        media_type="text/markdown",
        size=3,
        filename="report.md",
        checksum="sha256:" + "a" * 64,
        artifact_id="00000000-0000-0000-0000-000000000001",
    )


def test_message_accepts_text_and_multiple_attachments() -> None:
    message = DeliveryMessage(type="message", text="报告已生成", attachments=[_ref(), _ref()])
    assert message.type == "message"
    assert len(message.attachments) == 2


def test_message_accepts_attachments_without_text() -> None:
    message = DeliveryMessage(type="message", attachments=[_ref()])
    assert message.text == ""
    assert len(message.attachments) == 1


def test_message_requires_text_or_attachment() -> None:
    with pytest.raises(ValidationError):
        DeliveryMessage(type="message")


def test_terminal_keeps_status_and_can_carry_attachments() -> None:
    message = DeliveryMessage(type="terminal", status="COMPLETED", attachments=[_ref()])
    assert message.status == "COMPLETED"
    assert len(message.attachments) == 1


def test_single_artifact_payload_roundtrips_file_only_and_shape() -> None:
    from muad_agent_runtime.application.message_delivery import MessageDeliveryPayload
    from muad_contracts import MessageDeliveryPayloadInput

    contract = MessageDeliveryPayloadInput(
        attachments=[_ref()], single_type="artifact", file_only=True
    )
    assert contract.single_type == "artifact"
    assert contract.file_only is True

    snapshot = MessageDeliveryPayload(
        attachments=(_ref(),), single_type="artifact", file_only=True
    )
    restored = MessageDeliveryPayload.from_json(snapshot.to_json())
    assert restored.single_type == "artifact"
    assert restored.file_only is True
    assert len(restored.attachments) == 1


def test_single_artifact_payload_rejects_combined_or_empty_shapes() -> None:
    from muad_agent_runtime.application.message_delivery import MessageDeliveryPayload
    from muad_contracts import MessageDeliveryPayloadInput

    with pytest.raises(ValidationError):
        MessageDeliveryPayloadInput(text="x", attachments=[_ref()], single_type="artifact")
    with pytest.raises(ValidationError):
        MessageDeliveryPayloadInput(attachments=[_ref(), _ref()], single_type="artifact")
    with pytest.raises(ValidationError):
        MessageDeliveryPayloadInput(attachments=[_ref()], file_only=True)
    with pytest.raises(ValueError):
        MessageDeliveryPayload(attachments=(), single_type="artifact")
    with pytest.raises(ValueError):
        MessageDeliveryPayload(attachments=(_ref(),), file_only=True)


def test_enqueue_request_kind_and_human_key_shape() -> None:
    task = uuid.uuid4()
    interaction = uuid.uuid4()
    common = {
        "tenant_id": "tenant-1",
        "owner_type": "TASK",
        "owner_id": str(task),
        "target_key": "WECOM:target",
        "route": {"channel": "WECOM", "bot_id": "bot", "external_user_id": "user"},
        "payload": {"text": "正文"},
    }
    from muad_contracts import MessageDeliveryEnqueueRequest

    result = MessageDeliveryEnqueueRequest.model_validate(
        {**common, "message_key": f"execution:{task}:final", "kind": "TASK_RESULT"}
    )
    assert result.kind == "TASK_RESULT"
    question = MessageDeliveryEnqueueRequest.model_validate(
        {**common, "message_key": f"human:{interaction}", "kind": "HUMAN_QUESTION"}
    )
    assert question.kind == "HUMAN_QUESTION"
    with pytest.raises(ValidationError):
        MessageDeliveryEnqueueRequest.model_validate(
            {**common, "message_key": f"execution:{task}:final", "kind": "HUMAN_QUESTION"}
        )
    with pytest.raises(ValidationError):
        MessageDeliveryEnqueueRequest.model_validate(
            {**common, "message_key": f"human:{task}", "kind": "TASK_RESULT"}
        )


def test_batch_request_requires_one_tenant_and_items() -> None:
    from muad_contracts import MessageDeliveryEnqueueBatchRequest

    with pytest.raises(ValidationError):
        MessageDeliveryEnqueueBatchRequest(tenant_id="tenant-1", items=[])


def test_batch_request_rejects_duplicate_triplets() -> None:
    from muad_contracts import (
        MessageDeliveryEnqueueBatchRequest,
        MessageDeliveryEnqueueRequest,
    )

    task = uuid.uuid4()
    item = MessageDeliveryEnqueueRequest.model_validate(
        {
            "tenant_id": "tenant-1",
            "owner_type": "TASK",
            "owner_id": str(task),
            "message_key": f"execution:{task}:final",
            "kind": "TASK_RESULT",
            "target_key": "WECOM:target",
            "route": {"channel": "WECOM", "bot_id": "bot", "external_user_id": "user"},
            "payload": {"text": "正文"},
        }
    )
    with pytest.raises(ValidationError):
        MessageDeliveryEnqueueBatchRequest(tenant_id="tenant-1", items=[item, item])


def test_audit_records_each_delivery_part_status() -> None:
    assert set(get_args(DeliveryAuditOutcome)) == set(get_args(DeliveryPartStatus)) == {
        "DELIVERED", "DEGRADED", "FAILED", "UNKNOWN", "CANCELLED",
    }
