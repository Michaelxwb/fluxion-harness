"""Workday calendar: weekend + public holidays, no China make-up workdays."""

from __future__ import annotations

from datetime import date

import pytest
from muad_agent_core.calendar import CalendarUnavailable, WorkdayCalendar


def test_cn_workday_skips_weekends_and_public_holidays() -> None:
    calendar = WorkdayCalendar("CN")

    assert calendar.is_workday(date(2026, 10, 1)) is False  # National Day
    assert calendar.is_workday(date(2026, 10, 10)) is False  # Saturday make-up day is still weekend
    assert calendar.is_workday(date(2026, 12, 11)) is True
    assert calendar.is_workday(date(2026, 12, 12)) is False


def test_previous_and_next_workday_cross_weekend() -> None:
    calendar = WorkdayCalendar("CN")

    assert calendar.previous_workday(date(2026, 12, 14)) == date(2026, 12, 11)
    assert calendar.next_workday(date(2026, 12, 11)) == date(2026, 12, 14)


def test_overseas_calendar_uses_local_holidays() -> None:
    calendar = WorkdayCalendar("US")

    assert calendar.is_workday(date(2026, 7, 2)) is True
    assert calendar.is_workday(date(2026, 7, 3)) is False  # observed Independence Day
    assert calendar.is_workday(date(2026, 7, 6)) is True


def test_unknown_region_is_rejected() -> None:
    with pytest.raises(CalendarUnavailable):
        WorkdayCalendar("ZZ")
