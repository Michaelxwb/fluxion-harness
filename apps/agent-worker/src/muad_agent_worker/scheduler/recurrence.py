"""纯计算的 recurrence：本地计划槽、DST 决策与错过区间聚合（设计 §2.3.7 / §3.5.2 / §3.5.11）。

本模块不写库、不联网、不读系统时钟：调用方把 `now`、`next_fire_at` 与 `occurrence_count`
交给它，拿回“这一次该做什么”。这样 DST、misfire 与计数口径可以被可控时钟逐个钉住。

三条不变量：

- **按本地壁钟推进**：规则在 Revision 的 IANA 时区上解释，绝不用服务器本地时区兜底；
- **`next_fire_at` 只是扫描指针**：只有 FIRE 计划产生 Fire；gap/second-fold 只写事件；
- **`occurrence_count` 计本地计划槽**：正常 Fire 与 gap 各 +1，错过区间 +1+missed_count，
  fold 的第二次不计（同一个槽）。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from croniter import CroniterBadCronError, croniter
from muad_agent_core.calendar import CalendarUnavailable, WorkdayCalendar
from muad_contracts import (
    DstEventType,
    DstResolution,
    RecurrenceKind,
    ScheduleEndReason,
    SchedulePolicy,
    validate_cron_expression,
)

#: 一次计划槽在 Python 里无法表达的极小偏移量，用于“严格在其之后”。
_TICK = timedelta(microseconds=1)


class SlotKind(StrEnum):
    """本地计划槽在时区上的形态。"""

    NORMAL = "NORMAL"
    #: 本地壁钟不存在的时刻（DST 春季跳变）。
    GAP = "GAP"
    #: 本地壁钟出现两次的时刻（DST 秋季重复）。
    FOLD = "FOLD"


class PlanOutcome(StrEnum):
    """一个计划条目的处理结局（至多一个 FIRE）。"""

    FIRE = "FIRE"
    MISFIRE = "MISFIRE"
    NON_WORKDAY = "NON_WORKDAY"
    CALENDAR_UNAVAILABLE = "CALENDAR_UNAVAILABLE"


@dataclass(frozen=True)
class RecurrenceRule:
    kind: RecurrenceKind
    timezone: ZoneInfo
    cron: str | None = None
    run_at: datetime | None = None

    @property
    def timezone_name(self) -> str:
        return str(self.timezone)


@dataclass(frozen=True)
class LocalSlot:
    """一个本地计划槽：本地日期/时刻 + 它在时区上的形态 + 解析出的 UTC。"""

    local: datetime
    kind: SlotKind
    #: GAP 槽没有真实 UTC；这里的值是**扫描指针**，不会成为 Fire。
    utc: datetime

    @property
    def local_date(self) -> str:
        return self.local.date().isoformat()

    @property
    def local_time(self) -> str:
        return self.local.strftime("%H:%M:%S")


@dataclass(frozen=True)
class DstEventRecord:
    """不产生 Fire 的 DST 事实（持久化为 SCHEDULE 事件）。"""

    type: DstEventType
    local_date: str
    local_time: str


@dataclass(frozen=True)
class Advance:
    """推进结果：下一个可触发指针 + 途中被跳过的计划槽。"""

    next_fire_at: datetime | None
    gap_events: tuple[DstEventRecord, ...] = ()
    slots_consumed: int = 0


@dataclass(frozen=True)
class PlanEntry:
    """一次计划中的一类结局；同组到期槽以首槽 `scheduled_at` + `missed_count` 聚合。"""

    outcome: PlanOutcome
    scheduled_at: datetime
    missed_count: int = 0
    #: 仅 FIRE 且该槽是 fold 的第一次时给出。
    dst_resolution: DstResolution | None = None

    @property
    def slots_count(self) -> int:
        return 1 + self.missed_count


@dataclass(frozen=True)
class OccurrencePlan:
    """本次发生的完整计划事实：entries + DST gap + 下一指针/终点。"""

    entries: tuple[PlanEntry, ...] = ()
    #: 本次消费的 DST 事件（due gap / fold-second 与推进下一指针时跳过的未来 gap）。
    dst_events: tuple[DstEventRecord, ...] = ()
    #: 本次消费的 DST gap 计划槽数量（不计入任何 Fire 的 missed_count）。
    dst_gap_slots: int = 0
    next_fire_at: datetime | None = None
    end_reason: ScheduleEndReason | None = None

    @property
    def slots_consumed(self) -> int:
        """恒等式：entries 覆盖槽数 + missed_count 总和 + DST gap 槽数。"""
        return sum(entry.slots_count for entry in self.entries) + self.dst_gap_slots

    @property
    def is_idle(self) -> bool:
        return (
            not self.entries
            and not self.dst_events
            and self.dst_gap_slots == 0
            and self.next_fire_at is None
            and self.end_reason is None
        )

    @property
    def fire_entry(self) -> PlanEntry | None:
        return next(
            (entry for entry in self.entries if entry.outcome is PlanOutcome.FIRE), None
        )


def build_rule(
    *,
    kind: str,
    timezone: str,
    cron: str | None = None,
    run_at: datetime | None = None,
) -> RecurrenceRule:
    """构造规则；非法表达式/时区直接失败，不做静默兜底。"""
    try:
        zone = ZoneInfo(timezone)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"unknown IANA timezone: {timezone}") from exc
    if kind == RecurrenceKind.CRON:
        if not cron or run_at is not None:
            raise ValueError("CRON recurrence requires cron and forbids run_at")
        try:
            normalized = validate_cron_expression(cron)
        except ValueError as exc:
            raise ValueError(f"invalid cron expression: {cron}") from exc
        return RecurrenceRule(kind=RecurrenceKind.CRON, timezone=zone, cron=normalized)
    if kind == RecurrenceKind.ONCE:
        if run_at is None or cron is not None:
            raise ValueError("ONCE recurrence requires run_at and forbids cron")
        if run_at.tzinfo is None:
            raise ValueError("run_at must be timezone-aware")
        return RecurrenceRule(
            kind=RecurrenceKind.ONCE, timezone=zone, run_at=run_at.astimezone(UTC)
        )
    raise ValueError(f"unsupported recurrence kind: {kind}")


def classify_local(local: datetime, zone: ZoneInfo) -> SlotKind:
    """判断一个本地壁钟时刻在该时区是否存在、是否重复。"""
    first = local.replace(tzinfo=zone, fold=0)
    round_trip = first.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
    if round_trip != local:
        return SlotKind.GAP
    second = local.replace(tzinfo=zone, fold=1)
    if first.utcoffset() != second.utcoffset():
        return SlotKind.FOLD
    return SlotKind.NORMAL


def slot_for_local(local: datetime, zone: ZoneInfo) -> LocalSlot:
    """本地壁钟 → 计划槽。fold 按 FIRST 取第一次映射；gap 用指针值（不是 Fire 时刻）。"""
    kind = classify_local(local, zone)
    resolved = local.replace(tzinfo=zone, fold=0).astimezone(UTC)
    return LocalSlot(local=local, kind=kind, utc=resolved)


def next_slot(rule: RecurrenceRule, after: datetime) -> LocalSlot | None:
    """严格晚于 `after` 的下一个本地计划槽；ONCE 只在未来时给一次。"""
    after_local = after.astimezone(rule.timezone).replace(tzinfo=None)
    local = _next_local(rule, after_local)
    return None if local is None else slot_for_local(local, rule.timezone)


def slot_for_pointer(rule: RecurrenceRule, pointer: datetime) -> LocalSlot:
    """把 `next_fire_at` 指针还原成它代表的本地槽。

    指针是上次推进时算出的 UTC；还原后重新判定 gap/fold，避免“按旧结论直接触发”。
    """
    local = pointer.astimezone(rule.timezone).replace(tzinfo=None)
    return slot_for_local(local, rule.timezone)


def _next_local(rule: RecurrenceRule, after_local: datetime) -> datetime | None:
    if rule.kind is RecurrenceKind.ONCE:
        assert rule.run_at is not None
        local = rule.run_at.astimezone(rule.timezone).replace(tzinfo=None)
        return local if local > after_local else None
    assert rule.cron is not None
    try:
        return croniter(rule.cron, after_local).get_next(datetime)
    except (CroniterBadCronError, ValueError):  # pragma: no cover - 构造时已校验
        return None


def _next_local_slot(rule: RecurrenceRule, after_local: datetime) -> LocalSlot | None:
    local = _next_local(rule, after_local)
    return None if local is None else slot_for_local(local, rule.timezone)


def initial_fire_at(rule: RecurrenceRule, now: datetime) -> Advance:
    """新建/恢复后的第一个指针：从 now 起算，不补暂停期。"""
    return _next_fireable(rule, now)


def _next_fireable(rule: RecurrenceRule, after: datetime) -> Advance:
    """严格晚于 `after` 的下一个**可触发**指针，以及途中被跳过的 gap 槽。"""
    cursor_local = after.astimezone(rule.timezone).replace(tzinfo=None)
    gaps: list[LocalSlot] = []
    while True:
        slot = _next_local_slot(rule, cursor_local)
        if slot is None:
            return Advance(None, tuple(_gap_event(item) for item in gaps), len(gaps))
        if slot.kind is SlotKind.GAP:
            # gap 没有真实 UTC：按本地壁钟继续，绝不把映射值当作游标。
            gaps.append(slot)
            cursor_local = slot.local
            continue
        if slot.utc <= after:
            # DST 回拨后重复墙钟的 FIRST 映射可能早于/等于当前 UTC；真实触发指针
            # 必须严格晚于 after，否则会把指针倒退成已经消费过的槽。
            cursor_local = slot.local
            continue
        return Advance(slot.utc, tuple(_gap_event(item) for item in gaps), len(gaps))


def _is_due(slot: LocalSlot, now: datetime, now_local: datetime) -> bool:
    # gap 没有真实 UTC，按本地计划壁钟判定是否已到期；真实槽严格按 UTC 到期。
    if slot.kind is SlotKind.GAP:
        return slot.local <= now_local
    return slot.utc <= now


def _enumerate_due_slots(
    rule: RecurrenceRule,
    policy: SchedulePolicy,
    start_pointer: datetime,
    now: datetime,
    *,
    occurrence_count: int = 0,
) -> tuple[list[LocalSlot], ScheduleEndReason | None]:
    """枚举到期本地计划槽（含 gap）；在 until/max_occurrences 边界截断。"""
    remaining: int | None = None
    if policy.max_occurrences is not None:
        remaining = policy.max_occurrences - occurrence_count
        if remaining <= 0:
            return [], ScheduleEndReason.EXHAUSTED
    first = slot_for_pointer(rule, start_pointer)
    if first.kind is SlotKind.GAP:  # pragma: no cover - 指针由 _next_fireable 保证
        raise ValueError("gap slots are never trigger pointers")
    now_local = now.astimezone(rule.timezone).replace(tzinfo=None)
    slots: list[LocalSlot] = []
    used = 0
    cursor: LocalSlot | None = first
    while cursor is not None:
        if not _is_due(cursor, now, now_local):
            return slots, None
        if policy.until is not None and cursor.utc > policy.until:
            return slots, ScheduleEndReason.COMPLETED
        if remaining is not None and used >= remaining:
            return slots, ScheduleEndReason.EXHAUSTED
        slots.append(cursor)
        used += 1
        if remaining is not None and used >= remaining:
            return slots, ScheduleEndReason.EXHAUSTED
        cursor = _next_local_slot(rule, cursor.local)
    return slots, None


def iter_plan_slots(
    rule: RecurrenceRule,
    policy: SchedulePolicy,
    start_pointer: datetime,
    now: datetime,
    *,
    occurrence_count: int = 0,
) -> Iterator[LocalSlot]:
    """本次应消费的到期本地计划槽（含 gap）；未来槽只用于推进 next_fire_at。"""
    slots, _cutoff = _enumerate_due_slots(
        rule, policy, start_pointer, now, occurrence_count=occurrence_count
    )
    yield from slots


def plan_occurrence(
    *,
    rule: RecurrenceRule,
    policy: SchedulePolicy | None = None,
    next_fire_at: datetime | None,
    now: datetime,
    grace_sec: int,
    occurrence_count: int,
    workday_calendar: str = "CN",
) -> OccurrencePlan:
    """统一 OccurrencePlan：到期槽按 Fire/MISFIRE/工作日/DST gap 分组并计槽。"""
    if next_fire_at is None:
        return OccurrencePlan()
    if next_fire_at.tzinfo is None or now.tzinfo is None:
        raise ValueError("next_fire_at and now must be timezone-aware")
    policy = policy or SchedulePolicy()
    first = slot_for_pointer(rule, next_fire_at)
    if first.kind is SlotKind.GAP:  # pragma: no cover - 指针由 _next_fireable 保证
        raise ValueError("gap slots are never trigger pointers")
    if first.utc > now:
        if policy.max_occurrences is not None and occurrence_count >= policy.max_occurrences:
            return OccurrencePlan(end_reason=ScheduleEndReason.EXHAUSTED)
        if policy.until is not None and first.utc > policy.until:
            return OccurrencePlan(end_reason=ScheduleEndReason.COMPLETED)
        return OccurrencePlan(next_fire_at=first.utc)

    due_slots, cutoff = _enumerate_due_slots(
        rule,
        policy,
        next_fire_at,
        now,
        occurrence_count=occurrence_count,
    )

    gap_events: list[DstEventRecord] = []
    fold_events: list[DstEventRecord] = []
    gap_slots = 0
    for slot in due_slots:
        if slot.kind is SlotKind.GAP:
            gap_slots += 1
            gap_events.append(_gap_event(slot))
        elif slot.kind is SlotKind.FOLD:
            fold_events.append(_fold_event(slot))

    next_pointer: datetime | None = None
    if cutoff is None:
        advance = _next_fireable(rule, now)
        if advance.next_fire_at is None:
            if rule.kind is not RecurrenceKind.ONCE:
                cutoff = ScheduleEndReason.COMPLETED
        elif policy.until is not None and advance.next_fire_at > policy.until:
            cutoff = ScheduleEndReason.COMPLETED
        else:
            remaining_after = (
                None
                if policy.max_occurrences is None
                else policy.max_occurrences - occurrence_count - len(due_slots)
            )
            if remaining_after is not None and advance.slots_consumed >= remaining_after:
                if remaining_after > 0:
                    gap_events.extend(advance.gap_events[:remaining_after])
                    gap_slots += min(remaining_after, len(advance.gap_events))
                cutoff = ScheduleEndReason.EXHAUSTED
            else:
                next_pointer = advance.next_fire_at
                gap_events.extend(advance.gap_events)
                gap_slots += advance.slots_consumed

    raw_entries: list[PlanEntry] = []

    def aggregate(outcome: PlanOutcome, slots: list[LocalSlot]) -> None:
        if slots:
            raw_entries.append(
                PlanEntry(
                    outcome=outcome,
                    scheduled_at=to_utc(slots[0].utc),
                    missed_count=len(slots) - 1,
                )
            )

    executable: list[LocalSlot] = []
    non_workday: list[LocalSlot] = []
    unavailable: list[LocalSlot] = []
    calendar: WorkdayCalendar | None = None
    if policy.workday_only:
        try:
            calendar = WorkdayCalendar(workday_calendar)
        except CalendarUnavailable:
            calendar = None

    for slot in due_slots:
        if slot.kind is SlotKind.GAP:
            continue
        if not policy.workday_only:
            executable.append(slot)
            continue
        if calendar is None:
            unavailable.append(slot)
            continue
        try:
            workday = calendar.is_workday(slot.local.date())
        except CalendarUnavailable:
            workday = None
        if workday is True:
            executable.append(slot)
        elif workday is False:
            non_workday.append(slot)
        else:
            unavailable.append(slot)

    aggregate(PlanOutcome.NON_WORKDAY, non_workday)
    aggregate(PlanOutcome.CALENDAR_UNAVAILABLE, unavailable)

    if executable:
        stale_before = now - timedelta(seconds=grace_sec)
        recent = [slot for slot in executable if slot.utc >= stale_before]
        if recent:
            fire_slot = recent[-1]
            prior = [slot for slot in executable if slot is not fire_slot]
            aggregate(PlanOutcome.MISFIRE, prior)
            raw_entries.append(
                PlanEntry(
                    outcome=PlanOutcome.FIRE,
                    scheduled_at=to_utc(fire_slot.utc),
                    dst_resolution=(
                        DstResolution.FOLD_FIRST
                        if fire_slot.kind is SlotKind.FOLD
                        else None
                    ),
                )
            )
        else:
            aggregate(PlanOutcome.MISFIRE, executable)

    entries = tuple(sorted(raw_entries, key=lambda entry: entry.scheduled_at))
    if cutoff is not None:
        end_reason = cutoff
    elif rule.kind is RecurrenceKind.ONCE:
        missed = any(entry.outcome is PlanOutcome.MISFIRE for entry in entries)
        end_reason = ScheduleEndReason.MISSED if missed else ScheduleEndReason.COMPLETED
    elif next_pointer is None:
        end_reason = ScheduleEndReason.COMPLETED
    else:
        end_reason = None
    if end_reason is not None:
        next_pointer = None
    return OccurrencePlan(
        entries=entries,
        dst_events=(*gap_events, *fold_events),
        dst_gap_slots=gap_slots,
        next_fire_at=next_pointer,
        end_reason=end_reason,
    )


def _gap_event(slot: LocalSlot) -> DstEventRecord:
    return DstEventRecord(
        type=DstEventType.DST_GAP_SKIPPED,
        local_date=slot.local_date,
        local_time=slot.local_time,
    )


def _fold_event(slot: LocalSlot) -> DstEventRecord:
    return DstEventRecord(
        type=DstEventType.DST_FOLD_SECOND_SKIPPED,
        local_date=slot.local_date,
        local_time=slot.local_time,
    )


def occurrence_key(schedule_id: uuid.UUID, scheduled_at: datetime) -> tuple[uuid.UUID, datetime]:
    """`(schedule_id, scheduled_at)` 是 occurrence 身份；revision 不进 key。"""
    return schedule_id, to_utc(scheduled_at)


def execution_key(schedule_id: uuid.UUID, scheduled_at: datetime) -> str:
    """Execution 幂等键：固定 UTC、微秒精度、Z 结尾，等价 offset 收敛到同一串。"""
    return f"schedule:{schedule_id}:{format_rfc3339_us(scheduled_at)}"


def format_rfc3339_us(moment: datetime) -> str:
    return to_utc(moment).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def to_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("scheduled_at must be timezone-aware")
    return moment.astimezone(UTC)


__all__ = [
    "Advance",
    "DstEventRecord",
    "LocalSlot",
    "OccurrencePlan",
    "PlanEntry",
    "PlanOutcome",
    "RecurrenceRule",
    "SlotKind",
    "build_rule",
    "classify_local",
    "execution_key",
    "format_rfc3339_us",
    "initial_fire_at",
    "iter_plan_slots",
    "next_slot",
    "occurrence_key",
    "plan_occurrence",
    "slot_for_local",
    "slot_for_pointer",
    "to_utc",
]
