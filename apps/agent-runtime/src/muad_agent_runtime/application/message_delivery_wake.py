"""Process-local wake hints for the durable message-delivery pump.

The database row is the durable fact; this hub only shortens the polling delay.
Hints are merged (an event is either set or not) and never carry payloads.
"""

from __future__ import annotations

import asyncio
import weakref

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from .runtime_wakeup import arm_runtime_wakeup_on_commit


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
#: One listener per SQLAlchemy Session; additional notifications on the same session are redundant.
_WAKE_REGISTERED = "message_delivery_wake_registered"


def message_delivery_wake_hub() -> MessageDeliveryWakeHub:
    return _WAKE_HUB


def notify_message_delivery_on_commit(session: AsyncSession) -> None:
    """Wake the pump after this Session commits a new due delivery row."""
    arm_runtime_wakeup_on_commit(session)
    sync: Session = session.sync_session
    if sync.info.get(_WAKE_REGISTERED):
        return
    sync.info[_WAKE_REGISTERED] = True

    def _notify(_session: Session) -> None:
        _WAKE_HUB.notify()

    event.listen(sync, "after_commit", _notify)


__all__ = [
    "MessageDeliveryWakeHub",
    "message_delivery_wake_hub",
    "notify_message_delivery_on_commit",
]
