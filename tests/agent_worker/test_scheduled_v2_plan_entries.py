"""FEAT-06/07：统一 OccurrencePlan 的槽分区、枚举截断、工作日与 DST 恒等式。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from muad_agent_worker.scheduler.recurrence import (
    PlanEntry,
    PlanOutcome,
    build_rule,
    iter_plan_slots,
    plan_occurrence,
)
from muad_contracts import ScheduleEndReason, SchedulePolicy

pytestmark = pytest.mark.unit

SHANGHAI = "Asia/Shanghai"
NEW_YORK = "America/New_York"


def _cron(expr: str, timezone: str = "UTC"):
    return build_rule(kind="CRON", timezone=timezone, cron=expr)


def _plan(
    *,
    rule=None,
    pointer: datetime,
    now: datetime,
    grace_sec: int = 60,
    policy: SchedulePolicy | None = None,
    occurrence_count: int = 0,
    workday_calendar: str = "CN",
):
    plan = plan_occurrence(
        rule=rule or _cron("0 * * * *"),
        policy=policy,
        next_fire_at=pointer,
        now=now,
        grace_sec=grace_sec,
        occurrence_count=occurrence_count,
        workday_calendar=workday_calendar,
    )
    assert len([e for e in plan.entries if e.outcome is PlanOutcome.FIRE]) <= 1
    assert list(plan.entries) == sorted(plan.entries, key=lambda entry: entry.scheduled_at)
    assert plan.slots_consumed == (
        sum(entry.slots_count for entry in plan.entries) + plan.dst_gap_slots
    )
    return plan


def test_stale_and_recent_partition_into_misfire_plus_latest_fire() -> None:
    pointer = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    now = pointer + timedelta(hours=4, minutes=2)
    plan = _plan(pointer=pointer, now=now, grace_sec=180)

    assert [(e.outcome, e.scheduled_at, e.missed_count) for e in plan.entries] == [
        (PlanOutcome.MISFIRE, pointer, 3),
        (PlanOutcome.FIRE, pointer + timedelta(hours=4), 0),
    ]
    assert plan.slots_consumed == 5
    assert plan.dst_gap_slots == 0
    assert plan.next_fire_at == pointer + timedelta(hours=5)
    assert plan.end_reason is None


def test_only_recent_slots_still_fire_latest_and_aggregate_earlier_within_grace() -> None:
    pointer = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    plan = _plan(pointer=pointer, now=pointer + timedelta(hours=2), grace_sec=1000)

    assert [(e.outcome, e.scheduled_at, e.missed_count) for e in plan.entries] == [
        (PlanOutcome.MISFIRE, pointer, 1),
        (PlanOutcome.FIRE, pointer + timedelta(hours=2), 0),
    ]
    assert plan.slots_consumed == 3


def test_grace_boundary_slot_is_recent_and_fires() -> None:
    pointer = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    now = pointer + timedelta(hours=1, minutes=5)
    plan = _plan(pointer=pointer, now=now, grace_sec=300)

    assert plan.fire_entry is not None
    assert plan.fire_entry.scheduled_at == pointer + timedelta(hours=1)
    assert [(e.outcome, e.missed_count) for e in plan.entries] == [
        (PlanOutcome.MISFIRE, 0),
        (PlanOutcome.FIRE, 0),
    ]
    assert plan.slots_consumed == 2


def test_only_stale_slots_become_one_misfire_entry() -> None:
    pointer = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    now = pointer + timedelta(hours=3, minutes=30)
    plan = _plan(pointer=pointer, now=now, grace_sec=60)

    assert [(e.outcome, e.scheduled_at, e.missed_count) for e in plan.entries] == [
        (PlanOutcome.MISFIRE, pointer, 3)
    ]
    assert plan.fire_entry is None
    assert plan.slots_consumed == 4
    assert plan.next_fire_at == pointer + timedelta(hours=4)


def test_short_interval_cron_aggregates_multiple_due_slots() -> None:
    pointer = datetime(2026, 3, 8, 9, 0, tzinfo=UTC)
    now = datetime(2026, 3, 8, 9, 14, 45, tzinfo=UTC)
    plan = _plan(rule=_cron("*/5 * * * *"), pointer=pointer, now=now, grace_sec=300)

    assert [(e.outcome, e.scheduled_at, e.missed_count) for e in plan.entries] == [
        (PlanOutcome.MISFIRE, pointer, 1),
        (
            PlanOutcome.FIRE,
            datetime(2026, 3, 8, 9, 10, tzinfo=UTC),
            0,
        ),
    ]
    assert plan.slots_consumed == 3
    assert plan.next_fire_at == datetime(2026, 3, 8, 9, 15, tzinfo=UTC)


def test_workday_only_does_not_consume_future_nonworkday_slot() -> None:
    friday = datetime(2026, 3, 6, 1, 0, tzinfo=UTC)  # 2026-03-06 09:00 Asia/Shanghai
    plan = _plan(
        rule=_cron("0 9 * * *", SHANGHAI),
        pointer=friday,
        now=friday + timedelta(seconds=1),
        policy=SchedulePolicy(workday_only=True),
    )

    assert [entry.outcome for entry in plan.entries] == [PlanOutcome.FIRE]
    assert plan.entries[0].scheduled_at == friday
    assert plan.next_fire_at == datetime(2026, 3, 7, 1, 0, tzinfo=UTC)
    assert plan.slots_consumed == 1


def test_workday_mixed_window_aggregates_nonworkdays_and_keeps_recent_workday() -> None:
    saturday = datetime(2026, 3, 7, 1, 0, tzinfo=UTC)
    monday = datetime(2026, 3, 9, 1, 0, tzinfo=UTC)
    plan = _plan(
        rule=_cron("0 9 * * *", SHANGHAI),
        pointer=saturday,
        now=monday,
        grace_sec=60,
        policy=SchedulePolicy(workday_only=True),
    )

    assert [(e.outcome, e.scheduled_at, e.missed_count) for e in plan.entries] == [
        (PlanOutcome.NON_WORKDAY, saturday, 1),
        (PlanOutcome.FIRE, monday, 0),
    ]
    assert plan.slots_consumed == 3


def test_calendar_unavailable_is_fail_closed_and_aggregated() -> None:
    pointer = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    plan = _plan(
        pointer=pointer,
        now=pointer + timedelta(hours=2),
        policy=SchedulePolicy(workday_only=True),
        workday_calendar="ZZ",
    )

    assert [(e.outcome, e.scheduled_at, e.missed_count) for e in plan.entries] == [
        (PlanOutcome.CALENDAR_UNAVAILABLE, pointer, 2)
    ]
    assert plan.fire_entry is None
    assert plan.next_fire_at == pointer + timedelta(hours=3)


def test_max_occurrences_truncates_before_classifying_all_due_slots() -> None:
    pointer = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    now = pointer + timedelta(hours=5, minutes=30)
    rule = _cron("0 * * * *")
    policy = SchedulePolicy(max_occurrences=2)

    enumerated = list(iter_plan_slots(rule, policy, pointer, now, occurrence_count=0))
    assert len(enumerated) == 2

    plan = _plan(
        rule=rule,
        pointer=pointer,
        now=now,
        grace_sec=60,
        policy=policy,
    )
    assert [(e.outcome, e.scheduled_at, e.missed_count) for e in plan.entries] == [
        (PlanOutcome.MISFIRE, pointer, 1)
    ]
    assert plan.slots_consumed == 2
    assert plan.end_reason is ScheduleEndReason.EXHAUSTED
    assert plan.next_fire_at is None


def test_until_truncates_enumeration_and_ends_completed() -> None:
    pointer = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    now = pointer + timedelta(hours=5, minutes=30)
    plan = _plan(
        pointer=pointer,
        now=now,
        grace_sec=0,
        policy=SchedulePolicy(until=datetime(2026, 3, 8, 3, 30, tzinfo=UTC)),
    )

    assert [(e.outcome, e.scheduled_at, e.missed_count) for e in plan.entries] == [
        (PlanOutcome.MISFIRE, pointer, 3)
    ]
    assert plan.slots_consumed == 4
    assert plan.end_reason is ScheduleEndReason.COMPLETED
    assert plan.next_fire_at is None


def test_dst_gap_is_counted_separately_and_never_in_missed_count() -> None:
    pointer = datetime(2026, 3, 6, 7, 30, tzinfo=UTC)  # 03-06 02:30 EST
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    plan = _plan(
        rule=_cron("30 2 * * *", NEW_YORK),
        pointer=pointer,
        now=now,
        grace_sec=0,
    )

    assert len(plan.entries) == 1
    assert plan.entries[0].outcome is PlanOutcome.MISFIRE
    assert plan.entries[0].missed_count == 3
    assert plan.dst_gap_slots == 1
    assert plan.slots_consumed == 5
    assert [event.local_date for event in plan.dst_events] == ["2026-03-08"]


def test_future_gap_before_next_pointer_is_recorded_and_counted_once() -> None:
    pointer = datetime(2026, 3, 7, 7, 30, tzinfo=UTC)  # 03-07 02:30 EST
    plan = _plan(
        rule=_cron("30 2 * * *", NEW_YORK),
        pointer=pointer,
        now=pointer + timedelta(seconds=1),
    )

    assert [entry.outcome for entry in plan.entries] == [PlanOutcome.FIRE]
    assert plan.dst_gap_slots == 1
    assert plan.slots_consumed == 2
    assert plan.next_fire_at == datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    assert [event.local_date for event in plan.dst_events] == ["2026-03-08"]


def test_entries_slots_count_property_is_one_plus_missed_count() -> None:
    entry = PlanEntry(
        outcome=PlanOutcome.MISFIRE,
        scheduled_at=datetime(2026, 3, 8, 0, 0, tzinfo=UTC),
        missed_count=4,
    )
    assert entry.slots_count == 5
