"""Delivery kinds and states owned by `task_delivery`.

Stable message identities live in `muad_message_delivery`; this module keeps only the
persisted row vocabulary.
"""

from __future__ import annotations

from enum import StrEnum


class DeliveryKind(StrEnum):
    """`task_delivery.delivery_kind`：最终结果与人工问题分开记账。"""

    PUSH = "PUSH"
    HUMAN_QUESTION = "HUMAN_QUESTION"


class DeliveryState(StrEnum):
    """`task_delivery.status`：PENDING 可被投递；SENT 只在接收方明确确认后写入。"""

    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


__all__ = ["DeliveryKind", "DeliveryState"]
