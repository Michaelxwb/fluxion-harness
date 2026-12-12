"""统一工作日日历：周末 + 法定节假日。

数据来自离线 `holidays` 包（501 个国家/地区）。中国调休上班日不做特殊处理：
周六/周日一律按周末算非工作日。调用方（``current_time`` / 调度器 / 模板变量）只依赖
本模块，不直接 import 数据包。
"""

from __future__ import annotations

from datetime import date, timedelta

import holidays

CALENDAR_SOURCE = "holidays"
MAX_WORKDAY_LOOKBACK_DAYS = 366


class CalendarUnavailable(ValueError):
    """地区不支持、年份无数据或日历库不可用。调用方必须显式降级，不得猜 Mon-Fri。"""


class WorkdayCalendar:
    def __init__(self, region: str) -> None:
        normalized = str(region or "").strip().upper()
        if len(normalized) != 2 or normalized not in holidays.list_supported_countries():
            raise CalendarUnavailable(f"unsupported workday calendar region: {region!r}")
        self.region = normalized
        self._cache: dict[int, holidays.HolidayBase] = {}

    def _calendar(self, year: int) -> holidays.HolidayBase:
        cached = self._cache.get(year)
        if cached is not None:
            return cached
        try:
            calendar = holidays.country_holidays(self.region, years=[year])
        except (KeyError, NotImplementedError, ValueError) as exc:
            raise CalendarUnavailable(
                f"workday calendar unavailable for {self.region}/{year}"
            ) from exc
        self._cache[year] = calendar
        return calendar

    def weekend_days(self, year: int | None = None) -> frozenset[int]:
        calendar = self._calendar(year or date.today().year)
        return frozenset(int(day) for day in calendar.weekend)

    def is_workday(self, day: date) -> bool:
        calendar = self._calendar(day.year)
        return day.weekday() not in calendar.weekend and day not in calendar

    def previous_workday(self, day: date) -> date:
        cursor = day - timedelta(days=1)
        for _ in range(MAX_WORKDAY_LOOKBACK_DAYS):
            if self.is_workday(cursor):
                return cursor
            cursor -= timedelta(days=1)
        raise CalendarUnavailable(f"no previous workday within lookback from {day.isoformat()}")

    def next_workday(self, day: date) -> date:
        cursor = day + timedelta(days=1)
        for _ in range(MAX_WORKDAY_LOOKBACK_DAYS):
            if self.is_workday(cursor):
                return cursor
            cursor += timedelta(days=1)
        raise CalendarUnavailable(f"no next workday within lookahead from {day.isoformat()}")


__all__ = [
    "CALENDAR_SOURCE",
    "CalendarUnavailable",
    "WorkdayCalendar",
]
