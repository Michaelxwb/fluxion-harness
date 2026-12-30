"""Stable delivery identities shared by every delivery caller.

Wire formats are frozen: changing any of these strings changes persisted idempotency
keys. `muad_contracts.delivery` owns the regex validation; this module owns construction
and the human-question parse.
"""

from __future__ import annotations

import hashlib
import re
import uuid

from muad_contracts import AttachmentRef, DeliveryRequest, canonical_json
from muad_contracts.im import DeliveryCommand, DeliveryKind

HUMAN_KEY_PREFIX = "human:"


def delivery_kind(item: DeliveryRequest | DeliveryCommand) -> DeliveryKind:
    if isinstance(item, DeliveryCommand):
        return item.kind
    if item.message.type in ("terminal", "question"):
        return DeliveryKind.TERMINAL
    return DeliveryKind.ARTIFACT if item.message.artifact is not None else DeliveryKind.TEXT


def delivery_evidence(item: DeliveryRequest | DeliveryCommand) -> tuple[int, bool]:
    """Frozen attachment count and presence of a separately delivered body."""
    message = item.message if isinstance(item, DeliveryRequest) else item
    kind = delivery_kind(item)
    if kind == DeliveryKind.ARTIFACT and not message.attachments:
        return 1, False
    return len(message.attachments), bool(message.text.strip()) or kind == DeliveryKind.TERMINAL


def _artifact(ref: AttachmentRef | None) -> list[str | None] | None:
    if ref is None:
        return None
    return [str(ref.artifact_id) if ref.artifact_id else None, ref.storage_key, ref.checksum]


def delivery_fingerprint(item: DeliveryRequest | DeliveryCommand) -> str:
    """Match the frozen destination and ordered parts across renderings and lease changes."""
    route = item.route if isinstance(item, DeliveryRequest) else item
    message = item.message if isinstance(item, DeliveryRequest) else item
    question = (
        item.message.type == "question" if isinstance(item, DeliveryRequest)
        else item.payload.get("question") is True
    )
    identity = {
        "tenant_id": item.tenant_id,
        "delivery_key": item.delivery_key,
        "target_key": item.target_key,
        "channel": route.channel,
        "bot_id": route.bot_id,
        "external_user_id": route.external_user_id,
        "external_conversation_id": route.external_conversation_id,
        "message_id": item.message_id,
        "run_id": str(item.run_id) if item.run_id else None,
        "kind": delivery_kind(item).value,
        "question": question,
        "text": delivery_evidence(item)[1],
        "file_only": item.file_only,
        "artifact": _artifact(message.artifact),
        "ordered_attachments": [_artifact(ref) for ref in message.attachments],
    }
    return hashlib.sha256(canonical_json(identity).encode()).hexdigest()


def is_delivery_fingerprint(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def run_terminal_key(run_id: uuid.UUID) -> str:
    """One Run has one terminal delivery key."""
    return f"run:{run_id}:terminal"


def run_message_key(run_id: uuid.UUID, message_id: uuid.UUID | str) -> str:
    """One independently addressable Run message; a new id allows a new send."""
    return f"run:{run_id}:message:{message_id}"


def run_waiting_message_key(run_id: uuid.UUID, interrupt_id: uuid.UUID) -> str:
    """Waiting-input message key: one interrupt, one message."""
    return run_message_key(run_id, interrupt_id)


def run_waiting_delivery_key(run_id: uuid.UUID, interrupt_id: uuid.UUID) -> str:
    """Channel-notification delivery key for a waiting interrupt."""
    return f"run:{run_id}:waiting-input:{interrupt_id}"


def run_artifact_key(run_id: uuid.UUID, artifact_id: uuid.UUID) -> str:
    """One artifact explicitly delivered inside a Run."""
    return f"run:{run_id}:{artifact_id}"


def execution_final_key(task_id: uuid.UUID) -> str:
    """One Task execution has one final result."""
    return f"execution:{task_id}:final"


def execution_message_key(task_id: uuid.UUID, message_id: uuid.UUID | str) -> str:
    """One independently addressable Task message."""
    return f"execution:{task_id}:message:{message_id}"


def human_question_key(interaction_id: uuid.UUID) -> str:
    """One human interaction has one question delivery."""
    return f"{HUMAN_KEY_PREFIX}{interaction_id}"


def interaction_id_from_key(delivery_key: str) -> uuid.UUID | None:
    """Parse a human-question key; return None for every other identity."""
    if not delivery_key.startswith(HUMAN_KEY_PREFIX):
        return None
    try:
        return uuid.UUID(delivery_key.removeprefix(HUMAN_KEY_PREFIX))
    except ValueError:
        return None


def task_result_key(task_id: uuid.UUID) -> str:
    """Task-result inbox key (channel_notification.delivery_key)."""
    return f"task:{task_id}:final"


__all__ = [
    "HUMAN_KEY_PREFIX",
    "delivery_evidence",
    "delivery_fingerprint",
    "delivery_kind",
    "is_delivery_fingerprint",
    "execution_final_key",
    "execution_message_key",
    "human_question_key",
    "interaction_id_from_key",
    "run_artifact_key",
    "run_message_key",
    "run_terminal_key",
    "run_waiting_delivery_key",
    "run_waiting_message_key",
    "task_result_key",
]
