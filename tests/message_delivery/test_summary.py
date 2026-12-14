"""Shared delivery summary: one interpretation for Worker, Console and export."""

from __future__ import annotations

from muad_message_delivery.summary import delivery_summary, target_status


def _parts(*statuses: str) -> list[dict[str, object]]:
    return [
        {"kind": "TEXT" if index == 0 else "ATTACHMENT", "ordinal": index, "status": status}
        for index, status in enumerate(statuses)
    ]


def test_delivered_plus_cancelled_is_failed() -> None:
    summary = delivery_summary(
        [
            {
                "channel": "WECOM",
                "status": "DELIVERED",
                "target_key": "WECOM:a",
                "parts_json": _parts("DELIVERED", "CANCELLED"),
            }
        ],
        has_outputs=True,
    )
    assert summary.status == "FAILED"
    assert [part.status for part in summary.items[0].parts] == ["DELIVERED", "CANCELLED"]


def test_degraded_plus_cancelled_is_failed_and_all_cancelled_is_cancelled() -> None:
    mixed = delivery_summary(
        [
            {
                "channel": "WECOM",
                "status": "DEGRADED",
                "target_key": "WECOM:a",
                "parts_json": _parts("DEGRADED", "CANCELLED"),
            }
        ],
        has_outputs=True,
    )
    assert mixed.status == "FAILED"
    cancelled = delivery_summary(
        [
            {
                "channel": "WECOM",
                "status": "CANCELLED",
                "target_key": "WECOM:a",
                "parts_json": _parts("CANCELLED", "CANCELLED"),
            }
        ],
        has_outputs=True,
    )
    assert cancelled.status == "CANCELLED"


def test_target_labels_and_unknown_channel() -> None:
    summary = delivery_summary(
        [
            {"channel": "MSSWWEB", "status": "DELIVERED", "target_key": "MSSWWEB:a"},
            {"channel": "OTHER", "status": "DELIVERED", "target_key": "OTHER:b"},
        ],
        has_outputs=True,
    )
    labels = {item.target_label for item in summary.items}
    assert labels == {"MSSWWeb", None}
    assert summary.status == "DELIVERED"


def test_pending_handover_and_applied_without_runtime() -> None:
    assert target_status("PREPARING") == "PENDING"
    assert target_status("DELIVERING") == "PENDING"
    assert target_status("PENDING") == "PENDING"
    assert target_status("APPLIED") == "UNKNOWN"
    assert target_status("SENT") == "DELIVERED"
    assert target_status("nonsense") == "UNKNOWN"


def test_intent_and_suppression() -> None:
    assert delivery_summary([], has_outputs=False).status == "UNKNOWN"
    assert (
        delivery_summary(
            [{"delivery_intent": "NONE", "result_status": None}], has_outputs=False
        ).status
        == "NOT_PUSHED"
    )
    mismatch = delivery_summary(
        [
            {
                "channel": "WECOM",
                "status": "DELIVERED",
                "target_key": "WECOM:a",
                "delivery_intent": "NONE",
            }
        ],
        has_outputs=False,
    )
    assert mismatch.status == "DELIVERED" and mismatch.intent_mismatch is True
    assert (
        delivery_summary(
            [{"delivery_intent": "PUSH", "result_status": "no_change"}],
            has_outputs=False,
        ).status
        == "SUPPRESSED"
    )


def test_mixed_targets_keep_per_target_status() -> None:
    summary = delivery_summary(
        [
            {"channel": "WECOM", "status": "FAILED", "target_key": "WECOM:b"},
            {"channel": "WECOM", "status": "DELIVERED", "target_key": "WECOM:a"},
        ],
        has_outputs=True,
    )
    assert summary.status == "MIXED"
    assert [item.status for item in summary.items] == ["DELIVERED", "FAILED"]
