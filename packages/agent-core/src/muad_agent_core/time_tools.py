"""Shared ``current_time`` tool: trusted time + workday facts.

Runtime and Worker must publish the same time contract. The workday calendar is injected
(``WorkdayCalendar``); the tool never reads the wall clock in tests and never guesses
weekdays when the calendar is unavailable.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from .calendar import CalendarUnavailable, WorkdayCalendar
from .prompt.unattended import resolve_zone
from .tools import ToolCall, ToolDefinition, ToolEffect, ToolRegistry, ToolResult

CURRENT_TIME_TOOL = "current_time"
CALENDAR_SOURCE = "holidays"

CURRENT_TIME_DESCRIPTION = (
    "Get the current date/time in the run's IANA time zone plus workday facts: "
    "is_workday, previous_workday and next_workday. Call this before reasoning about "
    "'today', 'previous workday' or relative dates instead of guessing."
)

Clock = Callable[[], datetime]
_WEEKDAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")


def system_clock() -> datetime:
    return datetime.now(UTC)


class TimeToolSet:
    """Register ``current_time``; no arguments, no side effects (READ)."""

    def __init__(
        self,
        *,
        zone: ZoneInfo,
        clock: Clock = system_clock,
        workday_calendar: WorkdayCalendar | None = None,
    ) -> None:
        self._zone = zone
        self._clock = clock
        self._calendar = workday_calendar or WorkdayCalendar("CN")

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolDefinition(
                name=CURRENT_TIME_TOOL,
                description=CURRENT_TIME_DESCRIPTION,
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                effect=ToolEffect.READ,
                handler=self.current_time,
            )
        )

    async def current_time(self, arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        now = self._clock().astimezone(self._zone)
        today = now.date()
        payload: dict[str, Any] = {
            "now": now.isoformat(timespec="seconds"),
            "timezone": self._zone.key,
            "local_date": today.isoformat(),
            "weekday": _WEEKDAYS[today.weekday()],
            "calendar_region": self._calendar.region,
            "calendar_source": CALENDAR_SOURCE,
            "calendar_available": True,
            "is_workday": None,
            "previous_workday": None,
            "next_workday": None,
        }
        try:
            payload["is_workday"] = self._calendar.is_workday(today)
            payload["previous_workday"] = self._calendar.previous_workday(today).isoformat()
            payload["next_workday"] = self._calendar.next_workday(today).isoformat()
        except CalendarUnavailable as exc:
            payload["calendar_available"] = False
            payload["calendar_error"] = str(exc)
        return ToolResult(json.dumps(payload, ensure_ascii=False))


__all__ = [
    "CALENDAR_SOURCE",
    "CURRENT_TIME_DESCRIPTION",
    "CURRENT_TIME_TOOL",
    "Clock",
    "TimeToolSet",
    "resolve_zone",
    "system_clock",
]
