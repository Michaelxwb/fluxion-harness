"""Process-local wake hints for the durable message-delivery pump.

The database row is the durable fact; this hub only shortens the polling delay.
Hints are merged (an event is either set or not) and never carry payloads.
"""

from __future__ import annotations

import asyncio
import weakref

from sqlalchemy.ext.asyncio import AsyncSession

from .runtime_wakeup import arm_runtime_commit_callback, arm_runtime_wakeup_on_commit


class MessageDeliveryWakeHub:
    def __init__(self) -> None:
        self._events: weakref.WeakSet[asyncio.Event] = weakref.WeakSet()

    def register(self) -> asyncio.Event:
        event = asyncio.Event()
        self._events.add(event)
        return event

    def notify(self) -> None:
        for pending in list(self._events):
            pending.set()


_WAKE_HUB = MessageDeliveryWakeHub()


def message_delivery_wake_hub() -> MessageDeliveryWakeHub:
    return _WAKE_HUB


def notify_message_delivery_on_commit(session: AsyncSession) -> None:
    """Wake the pump after the outermost transaction commits a new delivery row."""
    arm_runtime_wakeup_on_commit(session, "delivery")
    arm_runtime_commit_callback(
        session, key="message_delivery_local", callback=_WAKE_HUB.notify
    )


__all__ = [
    "MessageDeliveryWakeHub",
    "message_delivery_wake_hub",
    "notify_message_delivery_on_commit",
]
