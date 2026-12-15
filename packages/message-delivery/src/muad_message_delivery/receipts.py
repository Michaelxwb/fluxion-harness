"""Single receipt interpretation shared by Runtime, Gateway and Connector.

The caller supplies structured evidence only; this module never performs IO. An empty
parts list carries no evidence and must never be read as success.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, cast, get_args

from muad_contracts.delivery import (
    MAX_MESSAGE_DELIVERY_PARTS,
    DeliveryPart,
    DeliveryPartKind,
    DeliveryPartStatus,
    DeliveryResponse,
)

DeliveryOutcome = Literal[
    "DELIVERED", "DEGRADED", "NOT_SENT", "CANCELLED", "FAILED", "UNKNOWN"
]
_PART_STATUSES = frozenset(get_args(DeliveryPartStatus))
_FAILURE_OUTCOMES = frozenset({"NOT_SENT", "CANCELLED", "FAILED", "UNKNOWN"})
_SUCCESS_OUTCOMES = frozenset({"DELIVERED", "DEGRADED"})


class ReceiptError(ValueError):
    """Malformed evidence: callers must escalate to UNKNOWN, never retry blindly."""


@dataclass(frozen=True, slots=True)
class DeliveryJudgement:
    outcome: DeliveryOutcome
    parts: tuple[DeliveryPart, ...] = ()
    reason_code: str | None = None

    @property
    def delivered(self) -> bool:
        return self.outcome in _SUCCESS_OUTCOMES

    @property
    def not_sent(self) -> bool:
        return self.outcome == "NOT_SENT"


def validate_parts(parts: Sequence[DeliveryPart]) -> tuple[DeliveryPart, ...]:
    """Validate bounded, contiguous, unique part evidence in frozen order."""
    if len(parts) > MAX_MESSAGE_DELIVERY_PARTS:
        raise ReceiptError("too many delivery parts")
    if not parts:
        return ()
    kinds = {part.kind for part in parts}
    if not kinds <= set(get_args(DeliveryPartKind)):
        raise ReceiptError("unknown delivery part kind")
    for part in parts:
        if part.status not in _PART_STATUSES:
            raise ReceiptError("unknown delivery part status")
    ordinals = [part.ordinal for part in parts]
    if len(set(ordinals)) != len(ordinals):
        raise ReceiptError("duplicate delivery part ordinal")
    has_text = "TEXT" in kinds
    expected = list(range(0 if has_text else 1, len(parts) + (0 if has_text else 1)))
    if ordinals != expected:
        raise ReceiptError("delivery parts must be contiguous in frozen order")
    if has_text and sum(1 for part in parts if part.kind == "TEXT") != 1:
        raise ReceiptError("at most one text part is allowed")
    return tuple(parts)


def aggregate_parts(parts: Sequence[DeliveryPart]) -> DeliveryPartStatus | None:
    """Apply the single receipt table; ``None`` means no evidence was supplied."""
    normalized = validate_parts(parts)
    if not normalized:
        return None
    statuses = [part.status for part in normalized]
    if "UNKNOWN" in statuses:
        return "UNKNOWN"
    if "FAILED" in statuses:
        return "FAILED"
    if all(status == "CANCELLED" for status in statuses):
        return "CANCELLED"
    if "CANCELLED" in statuses:
        return "FAILED"
    if all(status == "DELIVERED" for status in statuses):
        return "DELIVERED"
    if all(status in {"DELIVERED", "DEGRADED"} for status in statuses):
        return "DEGRADED" if "DEGRADED" in statuses else "DELIVERED"
    return "UNKNOWN"


def judge_response(
    response: DeliveryResponse, *, expected_attachments: int = 0
) -> DeliveryJudgement:
    """Interpret the strict HTTP envelope plus part evidence.

    Contradictory envelopes and missing/partial evidence are UNKNOWN, never a reason to
    replay the whole message. Attachment requests must prove every attachment part; pure
    text may still succeed without attachment evidence.
    """
    parts = validate_parts(response.parts)
    outcome = response.outcome
    aggregated = aggregate_parts(parts)
    reason = response.error_code
    if response.accepted and not response.delivered:
        return DeliveryJudgement("UNKNOWN", parts, reason)
    if response.delivered and not response.accepted:
        return DeliveryJudgement("UNKNOWN", parts, reason)
    attachment_parts = [part for part in parts if part.kind == "ATTACHMENT"]
    if expected_attachments > 0 and len(attachment_parts) != expected_attachments:
        return DeliveryJudgement("UNKNOWN", parts, reason)
    if outcome in _SUCCESS_OUTCOMES:
        if not (response.accepted and response.delivered):
            return DeliveryJudgement("UNKNOWN", parts, reason)
        if expected_attachments > 0 and not parts:
            return DeliveryJudgement("UNKNOWN", parts, reason)
        if outcome == "DEGRADED":
            attachment_degraded = any(
                part.kind == "ATTACHMENT" and part.status == "DEGRADED"
                for part in parts
            )
            if attachment_degraded and not response.fallback_url:
                return DeliveryJudgement("UNKNOWN", parts, reason)
        if aggregated is not None and aggregated != outcome:
            form_only_degraded = (
                outcome == "DEGRADED"
                and aggregated == "DELIVERED"
                and not any(part.status == "DEGRADED" for part in attachment_parts)
            )
            if not form_only_degraded:
                return DeliveryJudgement("UNKNOWN", parts, reason)
        return DeliveryJudgement(outcome, parts, reason)
    if outcome in _FAILURE_OUTCOMES:
        if response.accepted or response.delivered:
            return DeliveryJudgement("UNKNOWN", parts, reason)
        if outcome == "NOT_SENT":
            if not parts:
                return DeliveryJudgement("NOT_SENT", parts, reason)
            return DeliveryJudgement("UNKNOWN", parts, reason)
        if outcome == "CANCELLED":
            if aggregated in (None, "CANCELLED"):
                return DeliveryJudgement("CANCELLED", parts, reason)
            return DeliveryJudgement("UNKNOWN", parts, reason)
        if outcome == "UNKNOWN":
            return DeliveryJudgement("UNKNOWN", parts, reason)
        # FAILED: no parts is a definite rejection; parts must agree.
        if aggregated is None:
            return DeliveryJudgement("FAILED", parts, reason)
        if aggregated == "UNKNOWN":
            return DeliveryJudgement("UNKNOWN", parts, reason)
        if aggregated == "CANCELLED":
            return DeliveryJudgement("CANCELLED", parts, reason)
        if aggregated in _SUCCESS_OUTCOMES:
            return DeliveryJudgement("UNKNOWN", parts, reason)
        return DeliveryJudgement("FAILED", parts, reason)
    # Text success may omit outcome; attachment success still requires complete parts.
    if outcome is None and response.accepted and response.delivered:
        if expected_attachments > 0 and not parts:
            return DeliveryJudgement("UNKNOWN", parts, reason)
        if aggregated is None:
            return DeliveryJudgement("DELIVERED", parts, reason)
        return DeliveryJudgement(cast(DeliveryOutcome, aggregated), parts, reason)
    return DeliveryJudgement("UNKNOWN", parts, reason)


__all__ = [
    "DeliveryJudgement",
    "DeliveryOutcome",
    "ReceiptError",
    "aggregate_parts",
    "judge_response",
    "validate_parts",
]
