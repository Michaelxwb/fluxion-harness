"""Shared interpretation of final-message evidence."""

from collections.abc import Mapping, Sequence
from typing import cast, get_args

from .enums import CHANNEL_DISPLAY_LABELS
from .scheduling import BusinessStatus, DeliveryItem, DeliverySummary, TargetStatus


def business_status(value: object) -> BusinessStatus | None:
    return cast(BusinessStatus, value) if value in get_args(BusinessStatus) else None


def target_status(value: object) -> TargetStatus:
    if value == "SENT":
        return "DELIVERED"
    if value == "DELIVERING":
        return "PENDING"
    return cast(TargetStatus, value) if value in get_args(TargetStatus) else "UNKNOWN"


def delivery_summary(
    rows: Sequence[Mapping[str, object]], *, has_outputs: bool
) -> DeliverySummary:
    items = [
        DeliveryItem(
            target_label=CHANNEL_DISPLAY_LABELS.get(str(row.get("channel"))),
            status=target_status(row["status"]),
        )
        for row in rows if row.get("status")
    ]
    first = rows[0] if rows else {}
    disabled = first.get("delivery_intent") == "NONE"
    if items:
        states = {item.status for item in items}
        return DeliverySummary(
            status=items[0].status if len(states) == 1 else "MIXED",
            items=items,
            intent_mismatch=disabled,
        )
    if disabled:
        return DeliverySummary(status="NOT_PUSHED")
    if first.get("result_status") == "no_change" and not has_outputs:
        return DeliverySummary(status="SUPPRESSED")
    return DeliverySummary(status="UNKNOWN")
