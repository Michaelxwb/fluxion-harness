"""TASK-003: one table for delivery parts and strict envelope judgement."""

from __future__ import annotations

import pytest
from muad_contracts import DeliveryPart, DeliveryResponse
from muad_message_delivery import ReceiptError, aggregate_parts, judge_response, validate_parts


def part(kind: str, ordinal: int, status: str) -> DeliveryPart:
    return DeliveryPart(kind=kind, ordinal=ordinal, status=status)  # type: ignore[arg-type]


def response(
    *,
    accepted: bool = True,
    delivered: bool = True,
    outcome: str | None = None,
    parts: list[DeliveryPart] | None = None,
    error_code: str | None = None,
    fallback_url: str | None = None,
) -> DeliveryResponse:
    return DeliveryResponse.model_validate(
        {
            "accepted": accepted,
            "delivered": delivered,
            "deduplicated": False,
            "outcome": outcome,
            "parts": [item.model_dump(mode="json") for item in parts or []],
            "error_code": error_code,
            "fallback_url": fallback_url,
        }
    )


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        ([part("TEXT", 0, "DELIVERED")], "DELIVERED"),
        ([part("TEXT", 0, "DEGRADED")], "DEGRADED"),
        ([part("TEXT", 0, "DELIVERED"), part("ATTACHMENT", 1, "CANCELLED")], "FAILED"),
        ([part("TEXT", 0, "DEGRADED"), part("ATTACHMENT", 1, "CANCELLED")], "FAILED"),
        ([part("TEXT", 0, "CANCELLED"), part("ATTACHMENT", 1, "CANCELLED")], "CANCELLED"),
        ([part("TEXT", 0, "DELIVERED"), part("ATTACHMENT", 1, "UNKNOWN")], "UNKNOWN"),
        ([part("TEXT", 0, "DELIVERED"), part("ATTACHMENT", 1, "FAILED")], "FAILED"),
    ],
)
def test_aggregate_parts_table(parts: list[DeliveryPart], expected: str) -> None:
    assert aggregate_parts(parts) == expected
    assert aggregate_parts([]) is None


@pytest.mark.parametrize(
    "parts",
    [
        [part("TEXT", 1, "DELIVERED")],
        [part("ATTACHMENT", 2, "DELIVERED")],
        [part("ATTACHMENT", 1, "DELIVERED"), part("ATTACHMENT", 1, "FAILED")],
        [part("ATTACHMENT", 0, "FAILED"), part("TEXT", 1, "CANCELLED")],
        [part("ATTACHMENT", 0, "DELIVERED")],
    ],
)
def test_parts_must_be_contiguous_unique_and_bounded(parts: list[DeliveryPart]) -> None:
    with pytest.raises(ReceiptError):
        validate_parts(parts)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (response(), "DELIVERED"),
        (response(accepted=True, delivered=False), "UNKNOWN"),
        (response(accepted=False, delivered=True), "UNKNOWN"),
        (response(outcome="DELIVERED"), "DELIVERED"),
        (response(outcome="FAILED", accepted=False, delivered=False), "FAILED"),
        (response(outcome="NOT_SENT", accepted=False, delivered=False), "NOT_SENT"),
        (response(outcome="UNKNOWN", accepted=False, delivered=False), "UNKNOWN"),
        (response(outcome="CANCELLED", accepted=False, delivered=False), "CANCELLED"),
        (
            response(
                outcome="CANCELLED",
                accepted=False,
                delivered=False,
                parts=[part("TEXT", 0, "CANCELLED")],
            ),
            "CANCELLED",
        ),
        (
            response(
                outcome="DEGRADED",
                parts=[part("TEXT", 0, "DEGRADED"), part("ATTACHMENT", 1, "DELIVERED")],
            ),
            "DEGRADED",
        ),
        (
            response(outcome="DEGRADED", error_code="REPLY_REF_EXPIRED"),
            "DEGRADED",
        ),
        (
            response(
                outcome="DEGRADED",
                parts=[part("TEXT", 0, "DELIVERED"), part("ATTACHMENT", 1, "DEGRADED")],
            ),
            "UNKNOWN",
        ),
        (
            response(
                outcome="DEGRADED",
                parts=[part("TEXT", 0, "DELIVERED"), part("ATTACHMENT", 1, "DEGRADED")],
                fallback_url="https://example.invalid/file",
            ),
            "DEGRADED",
        ),
    ],
)
def test_judge_response_envelope(payload: DeliveryResponse, expected: str) -> None:
    assert judge_response(payload).outcome == expected


def test_partial_failure_is_not_retried_as_not_sent() -> None:
    partial = response(
        accepted=False,
        delivered=False,
        outcome="FAILED",
        parts=[part("TEXT", 0, "DELIVERED"), part("ATTACHMENT", 1, "FAILED")],
    )
    judgement = judge_response(partial)
    assert judgement.outcome == "FAILED"
    assert not judgement.not_sent
    assert [item.status for item in judgement.parts] == ["DELIVERED", "FAILED"]

    contradiction = response(
        accepted=False,
        delivered=False,
        outcome="FAILED",
        parts=[part("TEXT", 0, "DELIVERED")],
    )
    assert judge_response(contradiction).outcome == "UNKNOWN"


def test_not_sent_with_evidence_is_unknown() -> None:
    judgement = judge_response(
        response(
            accepted=False,
            delivered=False,
            outcome="NOT_SENT",
            parts=[part("TEXT", 0, "CANCELLED")],
        )
    )
    assert judgement.outcome == "UNKNOWN"


def test_malformed_parts_are_rejected() -> None:
    with pytest.raises(ReceiptError):
        judge_response(response(parts=[part("TEXT", 2, "DELIVERED")]))


@pytest.mark.parametrize(
    ("payload", "expected_attachments", "expected"),
    [
        (
            response(outcome="DEGRADED", error_code="REPLY_REF_EXPIRED"),
            1,
            "UNKNOWN",
        ),
        (
            response(
                outcome="DEGRADED",
                error_code="ARTIFACT_DEGRADED",
                fallback_url="https://example.invalid/file",
            ),
            1,
            "UNKNOWN",
        ),
        (
            response(
                outcome="DELIVERED",
                parts=[part("TEXT", 0, "DELIVERED")],
            ),
            2,
            "UNKNOWN",
        ),
        (
            response(
                outcome="DELIVERED",
                parts=[part("TEXT", 0, "DELIVERED"), part("ATTACHMENT", 1, "DELIVERED")],
            ),
            1,
            "DELIVERED",
        ),
        (
            response(outcome="DEGRADED", error_code="REPLY_REF_EXPIRED"),
            0,
            "DEGRADED",
        ),
    ],
)
def test_attachment_requests_need_matching_part_evidence(
    payload: DeliveryResponse, expected_attachments: int, expected: str
) -> None:
    judgement = judge_response(payload, expected_attachments=expected_attachments)
    assert judgement.outcome == expected


@pytest.mark.parametrize(
    "payload",
    [
        response(parts=[], outcome=None),
        response(outcome="DELIVERED", parts=[]),
        response(
            outcome="DEGRADED",
            parts=[],
            fallback_url="https://example.invalid/file",
        ),
    ],
)
def test_attachment_success_cannot_bypass_evidence_with_empty_parts(
    payload: DeliveryResponse,
) -> None:
    assert judge_response(payload, expected_attachments=2).outcome == "UNKNOWN"


def test_form_only_degraded_text_with_delivered_attachment_is_degraded() -> None:
    payload = response(
        outcome="DEGRADED",
        error_code="REPLY_REF_EXPIRED",
        parts=[part("ATTACHMENT", 1, "DELIVERED")],
    )
    assert judge_response(payload, expected_attachments=1).outcome == "DEGRADED"

@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (response(accepted=False, delivered=False, outcome="NOT_SENT"), "NOT_SENT"),
        (response(accepted=False, delivered=False, outcome="FAILED"), "FAILED"),
        (response(accepted=False, delivered=False, outcome="CANCELLED"), "CANCELLED"),
    ],
)
def test_attachment_definite_non_delivery_keeps_its_outcome(
    payload: DeliveryResponse, expected: str
) -> None:
    assert judge_response(payload, expected_attachments=1).outcome == expected


def test_missing_outcome_attachment_degraded_requires_fallback_url() -> None:
    payload = response(
        outcome=None,
        parts=[part("ATTACHMENT", 1, "DEGRADED")],
    )
    assert judge_response(payload, expected_attachments=1).outcome == "UNKNOWN"


def test_missing_outcome_attachment_degraded_with_fallback_is_degraded() -> None:
    payload = response(
        outcome=None,
        parts=[part("ATTACHMENT", 1, "DEGRADED")],
        fallback_url="https://example.invalid/file",
    )
    assert judge_response(payload, expected_attachments=1).outcome == "DEGRADED"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ([], ("UNKNOWN", "UNKNOWN")),
        ([part("ATTACHMENT", 2, "FAILED")], ("UNKNOWN", "FAILED")),
        ([part("ATTACHMENT", 2, "FAILED"), part("ATTACHMENT", 1, "DELIVERED")],
         ("DELIVERED", "FAILED")),
        ([part("ATTACHMENT", 1, "DELIVERED"), part("ATTACHMENT", 1, "FAILED"),
          part("ATTACHMENT", 2, "CANCELLED")], ("UNKNOWN", "CANCELLED")),
        ([part("ATTACHMENT", 1, "DELIVERED"), part("ATTACHMENT", 2, "DELIVERED"),
          part("ATTACHMENT", 3, "DELIVERED")], ("DELIVERED", "DELIVERED")),
        ([part("ATTACHMENT", 1, "DELIVERED"), {"ordinal": 2, "status": "DELIVERED"}],
         ("DELIVERED", "UNKNOWN")),
        ([part("ATTACHMENT", 1, "DELIVERED"), part("TEXT", 2, "DELIVERED")],
         ("DELIVERED", "UNKNOWN")),
        ([part("ATTACHMENT", 1, "DELIVERED"), part("ATTACHMENT", 2, "FAILED")],
         ("DELIVERED", "FAILED")),
        ([part("ATTACHMENT", 1, "DELIVERED"), part("ATTACHMENT", 2, "DEGRADED")],
         ("DELIVERED", "UNKNOWN")),
        ([part("ATTACHMENT", 1, "DELIVERED"),
          {"kind": "ATTACHMENT", "ordinal": "2", "status": "DELIVERED"}],
         ("DELIVERED", "UNKNOWN")),
    ],
)
def test_bad_receipt_keeps_only_trusted_ordinals(
    raw: list[object], expected: tuple[str, str]
) -> None:
    from muad_contracts import DeliveryRequest
    from muad_message_delivery.receipts import judge_receipt

    ref = {"storage_key": "test", "kind": "DOCUMENT", "media_type": "text/plain",
           "size": 1, "filename": "file", "checksum": "sha256:" + "a" * 64}
    message = DeliveryRequest.model_validate({
        "tenant_id": "test", "delivery_key": "run:00000000-0000-0000-0000-000000000001:terminal",
        "route": {"channel": "WECOM", "bot_id": "bot", "external_user_id": "test"},
        "message": {"type": "message", "attachments": [ref, ref]},
    })
    result = judge_receipt(message, status="DELIVERED", parts=raw)
    assert not result.accepted and not result.delivered and result.outcome == "UNKNOWN"
    assert [(p.ordinal, p.status) for p in result.parts] == list(enumerate(expected, start=1))
