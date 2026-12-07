"""One Run-level slot for complete-round human suspensions."""

from __future__ import annotations

import asyncio

from muad_api import AppError
from muad_api.error_codes import ErrorCode


class SuspensionSlot:
    """Prevent memory confirmation and `ask_user` from both waiting in one Run."""

    def __init__(self) -> None:
        self._owner: str | None = None
        self._lock = asyncio.Lock()

    async def claim(self, owner: str) -> None:
        async with self._lock:
            if self._owner is not None:
                raise AppError(ErrorCode.COMMON_CONFLICT)
            self._owner = owner

    async def release(self, owner: str) -> None:
        async with self._lock:
            if self._owner == owner:
                self._owner = None


__all__ = ["SuspensionSlot"]
