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
    DeliveryRequest,
    DeliveryResponse,
)
from muad_contracts.im import DeliveryCommand, DeliveryKind
from pydantic import HttpUrl

from .identity import delivery_evidence, delivery_kind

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
        if part.kind == "TEXT" and part.ordinal != 0:
            raise ReceiptError("TEXT part must use ordinal 0")
        if part.kind == "ATTACHMENT" and part.ordinal < 1:
            raise ReceiptError("ATTACHMENT part must start at ordinal 1")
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
    return _aggregate(validate_parts(parts))


def _aggregate(normalized: tuple[DeliveryPart, ...]) -> DeliveryPartStatus | None:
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
    response: DeliveryResponse,
    *,
    expected_attachments: int = 0,
    expected_text: bool = False,
    require_complete: bool = False,
) -> DeliveryJudgement:
    """Interpret the strict envelope plus part evidence with one normalized decision table."""
    parts = validate_parts(response.parts)
    reason = response.error_code
    if response.accepted and not response.delivered:
        return DeliveryJudgement("UNKNOWN", parts, reason)
    if response.delivered and not response.accepted:
        return DeliveryJudgement("UNKNOWN", parts, reason)
    aggregated = _aggregate(parts)
    outcome = response.outcome
    if outcome is None and response.accepted and response.delivered:
        outcome = aggregated or "DELIVERED"
    if require_complete and not _complete_evidence_shape_ok(
        outcome, parts, expected_attachments, expected_text
    ):
        return DeliveryJudgement("UNKNOWN", parts, reason)
    if outcome in _SUCCESS_OUTCOMES:
        return _judge_success(
            response, outcome, parts, aggregated, expected_attachments, reason
        )
    if outcome in _FAILURE_OUTCOMES:
        return _judge_failure(
            response, outcome, parts, aggregated, expected_attachments, reason
        )
    return DeliveryJudgement("UNKNOWN", parts, reason)


def cancelled_attachments(count: int, start: int) -> list[DeliveryPart]:
    """Fill untouched slots after dispatch stops, without relabeling attempted files."""
    return [
        DeliveryPart(kind="ATTACHMENT", ordinal=n, status="CANCELLED", reason_code="NOT_ATTEMPTED")
        for n in range(start, count + 1)
    ]


def _unknown_part(ordinal: int) -> DeliveryPart:
    return DeliveryPart(
        kind="TEXT" if ordinal == 0 else "ATTACHMENT", ordinal=ordinal,
        status="UNKNOWN", reason_code="DELIVERY_PARTS_INVALID",
    )


def _align_parts(
    raw: object, count: int, text: bool, has_link: bool,
) -> tuple[list[DeliveryPart], bool]:
    """Retain only uniquely identifiable slots. Never infer an ordinal from array position."""
    expected = range(0 if text else 1, count + 1)
    if len(expected) > MAX_MESSAGE_DELIVERY_PARTS or not isinstance(raw, (list, tuple)):
        return [], False
    if not raw and not count:
        return [], True
    slots: dict[int, DeliveryPart | None] = {}
    valid = len(raw) == len(expected)
    for position, item in enumerate(raw, start=expected.start):
        try:
            part = DeliveryPart.model_validate(item, strict=True)
        except ValueError:
            valid = False
            if isinstance(item, dict) and type(ordinal := item.get("ordinal")) is int:
                slots[ordinal] = None
            continue
        ordinal = part.ordinal
        if ordinal not in expected:
            valid = False
            continue
        if ordinal != position:
            valid = False
        if (
            ordinal in slots or (part.kind == "TEXT") != (ordinal == 0)
            or (part.kind == "ATTACHMENT" and part.status == "DEGRADED" and not has_link)
        ):
            valid = False
            slots[ordinal] = None
        else:
            slots[ordinal] = part
    return [slots.get(n) or _unknown_part(n) for n in expected], valid


def _valid_link(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        HttpUrl(value)
    except ValueError:
        return None
    return value


def judge_receipt(
    item: DeliveryRequest | DeliveryCommand, *, status: object, parts: object,
    code: object = None, fallback_url: object = None,
) -> DeliveryResponse:
    """Judge an identity-checked local, stream or stored receipt against its frozen message."""
    count, text = delivery_evidence(item)
    valid_status = isinstance(status, str) and status in _PART_STATUSES
    outcome = cast(DeliveryPartStatus, status) if valid_status else "UNKNOWN"
    reason = code if isinstance(code, str) and 0 < len(code) <= 64 else None
    link = _valid_link(fallback_url)
    if (
        isinstance(parts, (list, tuple)) and not parts and count == 1
        and delivery_kind(item) == DeliveryKind.ARTIFACT
    ):
        # The standalone artifact response is itself evidence for its only part.
        parts = [DeliveryPart(kind="ATTACHMENT", ordinal=1, status=outcome, reason_code=reason)]
    aligned, valid = _align_parts(parts, count, text, link is not None)
    if not valid_status or (code not in (None, "") and not reason):
        valid = False
    if fallback_url not in (None, "") and (
        not link or not any(p.kind == "ATTACHMENT" and p.status == "DEGRADED" for p in aligned)
    ):
        valid = False
        link = None
    success = outcome in _SUCCESS_OUTCOMES
    response = DeliveryResponse(
        accepted=success, delivered=success, deduplicated=False, outcome=outcome,
        fallback_url=link, error_code=reason, parts=aligned,
    )
    judged = judge_response(
        response, expected_attachments=count, expected_text=text, require_complete=True,
    )
    if not valid or (judged.outcome == "UNKNOWN" and outcome != "UNKNOWN"):
        return DeliveryResponse(
            accepted=False, delivered=False, deduplicated=False, outcome="UNKNOWN",
            error_code="DELIVERY_PARTS_INVALID", fallback_url=link, parts=aligned,
        )
    if judged.outcome == outcome:
        return response
    return response.model_copy(update={"outcome": judged.outcome})


def _complete_evidence_shape_ok(
    outcome: DeliveryOutcome | None,
    parts: Sequence[DeliveryPart],
    expected_attachments: int,
    expected_text: bool,
) -> bool:
    if outcome == "UNKNOWN":
        return True
    if expected_attachments <= 0:
        if not parts:
            return True
        return _matches_expected_shape(parts, 0, expected_text)
    return bool(parts) and _matches_expected_shape(parts, expected_attachments, expected_text)


def _matches_expected_shape(
    parts: Sequence[DeliveryPart], expected_attachments: int, expected_text: bool
) -> bool:
    attachment_count = sum(1 for part in parts if part.kind == "ATTACHMENT")
    text_count = sum(1 for part in parts if part.kind == "TEXT")
    return attachment_count == expected_attachments and text_count == (1 if expected_text else 0)


def _attachment_evidence_matches(
    parts: Sequence[DeliveryPart], expected_attachments: int
) -> bool:
    if expected_attachments <= 0:
        return True
    return bool(parts) and sum(
        1 for part in parts if part.kind == "ATTACHMENT"
    ) == expected_attachments


def _judge_success(
    response: DeliveryResponse,
    outcome: DeliveryOutcome,
    parts: tuple[DeliveryPart, ...],
    aggregated: str | None,
    expected_attachments: int,
    reason: str | None,
) -> DeliveryJudgement:
    if not (response.accepted and response.delivered):
        return DeliveryJudgement("UNKNOWN", parts, reason)
    if not _attachment_evidence_matches(parts, expected_attachments):
        return DeliveryJudgement("UNKNOWN", parts, reason)
    attachment_degraded = any(
        part.kind == "ATTACHMENT" and part.status == "DEGRADED" for part in parts
    )
    if outcome == "DEGRADED" and attachment_degraded and not response.fallback_url:
        return DeliveryJudgement("UNKNOWN", parts, reason)
    if aggregated is not None and aggregated != outcome:
        form_only_degraded = (
            outcome == "DEGRADED"
            and aggregated == "DELIVERED"
            and not attachment_degraded
        )
        if not form_only_degraded:
            return DeliveryJudgement("UNKNOWN", parts, reason)
    return DeliveryJudgement(outcome, parts, reason)


def _judge_failure(
    response: DeliveryResponse,
    outcome: DeliveryOutcome,
    parts: tuple[DeliveryPart, ...],
    aggregated: str | None,
    expected_attachments: int,
    reason: str | None,
) -> DeliveryJudgement:
    if response.accepted or response.delivered:
        return DeliveryJudgement("UNKNOWN", parts, reason)
    if expected_attachments > 0 and parts and not _attachment_evidence_matches(
        parts, expected_attachments
    ):
        return DeliveryJudgement("UNKNOWN", parts, reason)
    if outcome == "NOT_SENT":
        return (
            DeliveryJudgement("NOT_SENT", parts, reason)
            if not parts
            else DeliveryJudgement("UNKNOWN", parts, reason)
        )
    if outcome == "CANCELLED":
        if aggregated in (None, "CANCELLED"):
            return DeliveryJudgement("CANCELLED", parts, reason)
        return DeliveryJudgement("UNKNOWN", parts, reason)
    if outcome == "UNKNOWN":
        return DeliveryJudgement("UNKNOWN", parts, reason)
    # FAILED: no parts is a definite rejection; partial evidence must agree.
    if aggregated is None:
        return DeliveryJudgement("FAILED", parts, reason)
    if aggregated in {"UNKNOWN", "DELIVERED", "DEGRADED"}:
        return DeliveryJudgement("UNKNOWN", parts, reason)
    if aggregated == "CANCELLED":
        return DeliveryJudgement("CANCELLED", parts, reason)
    return DeliveryJudgement("FAILED", parts, reason)


__all__ = [
    "DeliveryJudgement",
    "DeliveryOutcome",
    "ReceiptError",
    "aggregate_parts",
    "cancelled_attachments",
    "judge_response",
    "judge_receipt",
    "validate_parts",
]
