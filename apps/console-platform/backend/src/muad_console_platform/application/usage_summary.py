from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ..infrastructure.repositories.usage_query import BOUNDS

Bucket = dict[str, object]
MAX_DENSE_CALENDAR_DAYS = 366


def calendar(days: Iterable[date], zone: ZoneInfo) -> dict[str, Bucket]:
    cells: dict[str, Bucket] = {}
    for day in days:
        for hour in range(24):
            local = datetime.combine(day, time(hour))
            ranges = []
            for fold in (0, 1):
                instant = local.replace(tzinfo=zone, fold=fold).astimezone(UTC)
                actual = instant.astimezone(zone)
                if actual.replace(tzinfo=None) == local and actual.fold == fold:
                    ranges.append([instant.isoformat(), (instant + timedelta(hours=1)).isoformat()])
            key = local.isoformat(sep=" ", timespec="hours")
            cells[key] = {"slot": key, "ranges": ranges, "requests": 0}
    return cells


def accumulate(target: Bucket, source: Bucket) -> None:
    for key, value in source.items():
        if key != "band" and isinstance(value, int):
            previous = target.get(key)
            target[key] = value + (previous if isinstance(previous, int) else 0)


def summarize(rows: list[Bucket], params: Bucket) -> Bucket:
    start, end = params["since"], params["until"]
    assert isinstance(start, datetime) and isinstance(end, datetime)
    first_day = start.date()
    day_count = (end.date() - first_day).days
    sparse_days = day_count > MAX_DENSE_CALENDAR_DAYS
    if sparse_days:
        days = sorted({date.fromisoformat(str(row["slot"])[:10]) for row in rows})
    else:
        days = [first_day + timedelta(days=offset) for offset in range(day_count)]
    cells = calendar(days, ZoneInfo(str(params["zone"])))
    daily = day_count > 1
    trend: dict[str, Bucket] = {}
    for slot in cells:
        key = slot[:10] if daily else slot
        trend[key] = {"slot": key, "requests": 0}
    bands: list[Bucket] = [{"lower": lower, "requests": 0} for lower in BOUNDS]
    for row in rows:
        slot = str(row["slot"])
        band = row["band"]
        selected = not params["slot"] or params["slot"] == slot
        if selected and isinstance(band, int):
            accumulate(bands[band], row)
        accumulate(cells[slot], row)
        if selected:
            accumulate(trend[slot[:10] if daily else slot], row)
    return {
        "timezone": params["zone"],
        "generated_at": datetime.now(UTC).isoformat(),
        "start": start.date().isoformat(),
        "end": (end.date() - timedelta(days=1)).isoformat(),
        "sparse_days": sparse_days,
        "bands": bands,
        "cells": list(cells.values()),
        "trend": list(trend.values()),
    }
