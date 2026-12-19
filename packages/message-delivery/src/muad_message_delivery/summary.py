"""Shared final-message summary: one interpretation for Worker, Console and export.

Rows come from the parameterized target facts query; this module performs no IO. A target's
overall status prefers recorded part evidence and falls back to the row status only when no
parts were recorded.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast, get_args

from muad_contracts.delivery import DeliveryPart, DeliveryPartStatus
from muad_contracts.enums import CHANNEL_DISPLAY_LABELS
from muad_contracts.scheduling import (
    BusinessStatus,
    DeliveryItem,
    DeliveryItemPart,
    DeliverySummary,
    TargetStatus,
)

from .receipts import aggregate_parts

_PENDING_STATUSES = frozenset({"PREPARING", "DELIVERING"})
_APPLIED = "APPLIED"
_TARGET_STATUSES = frozenset(get_args(TargetStatus))


def business_status(value: object) -> BusinessStatus | None:
    return cast(BusinessStatus, value) if value in get_args(BusinessStatus) else None


def target_status(value: object) -> TargetStatus:
    """Map row status to the public target vocabulary; unknown evidence stays UNKNOWN."""
    if value in {"SENT", "SUCCEEDED"}:
        return "DELIVERED"
    if value in _PENDING_STATUSES or value == "PENDING":
        return "PENDING"
    if value == _APPLIED:
        # Outbox applied without a Runtime row is not proof of delivery.
        return "UNKNOWN"
    return cast(TargetStatus, value) if value in _TARGET_STATUSES else "UNKNOWN"


def delivery_summary(
    rows: Sequence[Mapping[str, Any]], *, has_outputs: bool
) -> DeliverySummary:
    ordered = sorted(
        rows,
        key=lambda row: (
            str(row.get("target_key") or ""),
            str(row.get("channel") or ""),
            str(row.get("message_key") or ""),
        ),
    )
    items: list[DeliveryItem] = []
    for row in ordered:
        raw_status = row.get("status")
        if not raw_status:
            continue
        parts = _parts(row.get("parts_json"))
        status = _aggregate(parts) if parts else target_status(raw_status)
        items.append(
            DeliveryItem(
                target_label=CHANNEL_DISPLAY_LABELS.get(str(row.get("channel"))),
                status=status,
                parts=parts,
            )
        )
    first = ordered[0] if ordered else {}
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


def _parts(raw: object) -> list[DeliveryItemPart]:
    if not isinstance(raw, list):
        return []
    parts: list[DeliveryItemPart] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return []
        kind = item.get("kind")
        ordinal = item.get("ordinal")
        status = item.get("status")
        if kind not in {"TEXT", "ATTACHMENT"} or not isinstance(ordinal, int):
            return []
        mapped = target_status(status)
        if mapped not in {"DELIVERED", "DEGRADED", "FAILED", "UNKNOWN", "CANCELLED"}:
            return []
        parts.append(
            DeliveryItemPart(
                kind=kind, ordinal=ordinal, status=cast(DeliveryPartStatus, mapped)
            )
        )
    return parts


def _aggregate(parts: Sequence[DeliveryItemPart]) -> TargetStatus:
    try:
        result = aggregate_parts(
            [
                DeliveryPart(
                    kind=part.kind,
                    ordinal=part.ordinal,
                    status=cast(DeliveryPartStatus, part.status),
                )
                for part in parts
            ]
        )
    except ValueError:
        return "UNKNOWN"
    return cast(TargetStatus, result) if result is not None else "UNKNOWN"


__all__ = ["business_status", "delivery_summary", "target_status"]
