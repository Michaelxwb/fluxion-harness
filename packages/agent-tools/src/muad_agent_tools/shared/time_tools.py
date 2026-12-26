"""Shared ``current_time`` tool: trusted time + workday facts.

Runtime and Worker must publish the same time contract. The workday calendar is injected
(``WorkdayCalendar``); the tool never reads the wall clock in tests and never guesses
weekdays when the calendar is unavailable.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from muad_agent_core.calendar import CalendarUnavailable, WorkdayCalendar
from muad_agent_core.prompt.unattended import resolve_zone
from muad_agent_core.tools import ToolCall, ToolDefinition, ToolEffect, ToolError, ToolRegistry, ToolResult

CURRENT_TIME_TOOL = "current_time"
CALENDAR_SOURCE = "holidays"

CURRENT_TIME_DESCRIPTION = (
    "Get the current date/time in the run's IANA time zone plus workday facts: "
    "is_workday, previous_workday and next_workday. Call this before reasoning about "
    "'today', 'previous workday' or relative dates instead of guessing. "
    "To convert a timestamp, provide an ISO 8601 datetime with an offset and optionally "
    "an IANA timezone; otherwise the run's time zone is used. Conversion returns epoch_ms."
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
                input_schema={
                    "type": "object",
                    "properties": {"datetime": {"type": "string"}, "timezone": {"type": "string"}},
                    "additionalProperties": False,
                },
                effect=ToolEffect.READ,
                handler=self.current_time,
            )
        )

    async def current_time(self, arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        if "datetime" in arguments:
            return self._convert_time(arguments)
        if "timezone" in arguments:
            raise ToolError("COMMON_VALIDATION_ERROR", "datetime is required for timezone conversion")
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

    def _convert_time(self, arguments: Mapping[str, Any]) -> ToolResult:
        try:
            value = arguments["datetime"]
            if not isinstance(value, str):
                raise ValueError("datetime must be a string")
            instant = datetime.fromisoformat(value)
            if instant.utcoffset() is None:
                raise ValueError("datetime must include a UTC offset")
            timezone = arguments.get("timezone", self._zone.key)
            if not isinstance(timezone, str):
                raise ValueError("timezone must be a string")
            zone = resolve_zone(timezone)
            converted = instant.astimezone(zone)
        except (ValueError, OverflowError) as exc:
            raise ToolError("COMMON_VALIDATION_ERROR", str(exc)) from exc
        elapsed = instant.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
        return ToolResult(json.dumps({
            "datetime": converted.isoformat(), "timezone": zone.key,
            "epoch_ms": elapsed // timedelta(milliseconds=1),
        }))


__all__ = [
    "CALENDAR_SOURCE",
    "CURRENT_TIME_DESCRIPTION",
    "CURRENT_TIME_TOOL",
    "Clock",
    "TimeToolSet",
    "system_clock",
]
