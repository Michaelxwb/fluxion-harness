"""One Run-level slot for complete-round human suspensions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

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


class HumanReservation:
    def __init__(
        self, owner: str, slot: SuspensionSlot | None,
        reserve: Callable[[str], bool] | None, release: Callable[[str], None] | None,
    ) -> None:
        self._owner = owner
        self._slot = slot
        self._reserve = reserve
        self._release = release
        self._held = False

    async def claim(self) -> None:
        if self._held:
            raise AppError(ErrorCode.COMMON_CONFLICT)
        if self._slot is not None:
            await self._slot.claim(self._owner)
        try:
            if self._reserve is not None and not self._reserve(self._owner):
                raise AppError(ErrorCode.COMMON_CONFLICT)
            self._held = True
        except BaseException:
            if self._slot is not None:
                await self._slot.release(self._owner)
            raise

    async def release(self) -> None:
        if not self._held:
            return
        self._held = False
        try:
            if self._reserve is not None and self._release is not None:
                self._release(self._owner)
        finally:
            if self._slot is not None:
                await self._slot.release(self._owner)
