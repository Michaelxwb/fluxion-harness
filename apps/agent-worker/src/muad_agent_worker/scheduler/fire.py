"""按统一 OccurrencePlan 原子写入全部 Fire/Execution/事件并推进调度进度。

固定事务顺序（design §3.6 FEAT-06/07）：

1. 锁定 Schedule 行（`FOR UPDATE`）；
2. 用新 SQL 语句取得锁后 PG 时间并复核现有栅栏（status/revision/原指针；租约列由后续任务叠加）；
3. 涉及 FIRE 条目时，在任何业务写入前完成权威配额（含用户 advisory 锁）与重叠判定；
4. 预检拒绝但锁内已允许时，零业务写入退出并返回 `PRECHECK_RACED_ALLOW`（保留 claim 给调用方）；
5. 确定结果后统一写全部 Fire/Execution/事件，一次更新 `occurrence_count`/指针；
6. Fire 或 Execution 的非预期唯一键冲突整计划回滚；调用方在短事务中重读权威状态，
   仅原状态全部匹配才标记 `NEEDS_ATTENTION(FIRE_CONFLICT)`，否则按 superseded 丢弃。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final
from zoneinfo import ZoneInfo

from muad_contracts import (
    AgentTurnPayload,
    ConcurrencyPolicy,
    FireStatus,
    RecurrenceKind,
    ReminderPayload,
    ScheduleEndReason,
    SchedulePolicy,
    ScheduleStatus,
    SkillPlanPayload,
    SkipReason,
    TaskStatus,
    TaskType,
    TriggerType,
    derive_schedule_mode,
    parse_schedule_payload,
)
from muad_contracts.platform_settings import TaskSettings
from muad_logging import get_logger
from sqlalchemy import insert, select, text, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..application.schedule_admission import AdmissionError, AdmissionOutcome, execution_snapshot_columns
from ..application.schedule_quota import (
    ScheduleQuota,
    admit_fire,
)
from ..application.task_events import EntityType, TaskEventSeed, TaskEventType, append_events
from ..application.task_service import INITIAL_PRIORITY
from ..infrastructure.db_clock import database_now
from ..infrastructure.models.task import (
    ScheduleFire,
    TaskExecution,
    TaskSchedule,
    TaskScheduleRevision,
)
from ..metrics import (
    SCHEDULE_FIRE_DUPLICATE_METRIC,
    SCHEDULE_FIRE_LEASE_LOST_METRIC,
    SCHEDULE_INVALID_STATE_METRIC,
    SCHEDULE_PRECHECK_RACED_METRIC,
    increment,
    record_label,
    structured_log_fields,
)
from .recurrence import (
    OccurrencePlan,
    PlanEntry,
    PlanOutcome,
    execution_key,
    to_utc,
)

logger = get_logger(__name__)

#: 连续多少次临时准入失败才把 CRON 升级到 `NEEDS_ATTENTION`（design §3.5.5 的「连续 N 次」）。
#: 永久错误立即升级；这里防的是网络抖动把用户任务直接判死。
TRANSIENT_FAILURES_BEFORE_ATTENTION: Final = 5

#: 写事务结果：正常落库 / 预检竞争恢复允许（零写入退出）/ 权威状态已变化 / 租约失效。
WRITE_FIRE_WRITTEN: Final = "WRITTEN"
PRECHECK_RACED_ALLOW: Final = "PRECHECK_RACED_ALLOW"
WRITE_FIRE_SUPERSEDED: Final = "SUPERSEDED"
WRITE_FIRE_LEASE_LOST: Final = "LEASE_LOST"

FIRE_CONFLICT_REASON: Final = "FIRE_CONFLICT"


class FireConflict(RuntimeError):
    """Fire 或 Execution 非预期唯一键冲突：整计划必须回滚后重读权威状态。"""

    def __init__(self, target: str) -> None:
        self.target = target
        super().__init__(f"{target} uniqueness conflict")


@dataclass(frozen=True, slots=True)
class WrittenFire:
    """一条已写入的 Fire 台账结果。"""

    entry: PlanEntry
    fire_id: uuid.UUID
    status: FireStatus
    execution_id: uuid.UUID | None = None
    skip_reason: SkipReason | None = None
    admission_error_code: str | None = None


@dataclass(frozen=True, slots=True)
class FireOutcome:
    """一次 write_fire 的汇总结果（计划最多含一个 FIRE 执行）。"""

    result: str = WRITE_FIRE_WRITTEN
    fires: tuple[WrittenFire, ...] = ()
    execution_id: uuid.UUID | None = None
    claimed_lease_token: str | None = None


def _entry_skip_reason(entry: PlanEntry) -> SkipReason:
    if entry.outcome is PlanOutcome.MISFIRE:
        return SkipReason.MISFIRE
    if entry.outcome is PlanOutcome.NON_WORKDAY:
        return SkipReason.NON_WORKDAY
    if entry.outcome is PlanOutcome.CALENDAR_UNAVAILABLE:
        return SkipReason.CALENDAR_UNAVAILABLE
    raise ValueError(f"FIRE entry has no fixed skip reason: {entry.outcome}")


def _checked_lease_lost(
    schedule: TaskSchedule, *, revision_id: uuid.UUID, lease_token: str, checked_at: datetime
) -> bool:
    if _lease_matches(schedule, lease_token=lease_token, at=checked_at):
        return False
    _record_lease_lost(
        schedule,
        revision_id=revision_id,
        lease_token=lease_token,
        reason="AUTHORITY_RECHECK",
    )
    return True


async def _authoritative_skip(
    session: AsyncSession,
    *,
    schedule: TaskSchedule,
    revision: TaskScheduleRevision,
    entry: PlanEntry,
    policy: SchedulePolicy,
    quota: ScheduleQuota,
) -> tuple[SkipReason | None, datetime | None]:
    """任何业务写入前完成权威配额（含 advisory 锁）与重叠判定；返回 PG 检查时间。"""
    decision = await admit_fire(
        session,
        schedule=schedule,
        revision=revision,
        scheduled_at=to_utc(entry.scheduled_at),
        quota=quota,
        check_overlap=policy.concurrency_policy is ConcurrencyPolicy.SKIP_IF_RUNNING,
    )
    checked_at = decision.checked_at
    if not decision.allowed:
        return SkipReason.QUOTA, checked_at
    if decision.overlap_blocked:
        return SkipReason.OVERLAP, checked_at
    return None, checked_at


async def write_fire(
    session: AsyncSession,
    *,
    schedule_id: uuid.UUID,
    tenant_id: str,
    revision: TaskScheduleRevision,
    expected_next_fire_at: datetime | None,
    policy: SchedulePolicy,
    plan: OccurrencePlan,
    now: datetime,
    admission: AdmissionOutcome | None = None,
    quota: ScheduleQuota,
    task_defaults: TaskSettings,
    workday_calendar: str = "CN",
    deadline_at: datetime | None = None,
    lease_token: str,
    precheck_reason: SkipReason | None = None,
    lease_sec: int = 0,
    claim_token: str | None = None,
) -> FireOutcome:
    """在一个事务里写入整份计划；调用方负责提交/回滚。"""
    schedule = await session.scalar(
        select(TaskSchedule)
        .where(
            TaskSchedule.id == schedule_id,
            TaskSchedule.tenant_id == tenant_id,
        )
        .with_for_update()
    )
    if schedule is None:
        logger.info(
            "schedule_fire_superseded",
            extra=structured_log_fields(schedule_id=str(schedule_id), tenant_id=tenant_id),
        )
        return FireOutcome(result=WRITE_FIRE_SUPERSEDED)
    if not _base_fence_matches(
        schedule,
        revision_id=revision.id,
        expected_next_fire_at=expected_next_fire_at,
    ):
        logger.info(
            "schedule_fire_superseded",
            extra=structured_log_fields(
                schedule_id=str(schedule.id),
                tenant_id=schedule.tenant_id,
                revision_id=str(revision.id),
                reason="FENCE_MISMATCH",
            ),
        )
        return FireOutcome(result=WRITE_FIRE_SUPERSEDED)

    fire_entry = plan.fire_entry
    fire_skip_reason: SkipReason | None = None
    admission_error: AdmissionError | None = None
    checked_at: datetime | None = None
    if fire_entry is not None and precheck_reason is not None:
        denied, checked_at = await _authoritative_skip(
            session,
            schedule=schedule,
            revision=revision,
            entry=fire_entry,
            policy=policy,
            quota=quota,
        )
        if checked_at is not None:
            if lease_token:
                if _checked_lease_lost(
                    schedule,
                    revision_id=revision.id,
                    lease_token=lease_token,
                    checked_at=checked_at,
                ):
                    return FireOutcome(result=WRITE_FIRE_LEASE_LOST)
            elif _active_lease_held(schedule, checked_at):
                return FireOutcome(result=WRITE_FIRE_SUPERSEDED)
        if denied is None:
            increment(SCHEDULE_PRECHECK_RACED_METRIC)
            logger.info(
                "schedule_precheck_raced",
                extra=structured_log_fields(
                    tenant_id=schedule.tenant_id,
                    schedule_id=str(schedule.id),
                    reason=str(precheck_reason),
                ),
            )
            if lease_token:
                return FireOutcome(result=PRECHECK_RACED_ALLOW)
            if not claim_token or lease_sec <= 0:
                raise ValueError(
                    "precheck raced allow needs a claim token and lease budget"
                )
            await session.execute(
                text(
                    "UPDATE task.task_schedule "
                    "SET fire_lease_owner = :token, "
                    "fire_lease_until = statement_timestamp() + "
                    "(CAST(:lease_sec AS bigint) * interval '1 second') "
                    "WHERE id = :schedule_id AND tenant_id = :tenant_id"
                ),
                {
                    "token": claim_token,
                    "lease_sec": lease_sec,
                    "schedule_id": schedule.id,
                    "tenant_id": schedule.tenant_id,
                },
            )
            return FireOutcome(
                result=PRECHECK_RACED_ALLOW, claimed_lease_token=claim_token
            )
        fire_skip_reason = denied
    elif fire_entry is not None and admission is not None and admission.accepted:
        denied, checked_at = await _authoritative_skip(
            session,
            schedule=schedule,
            revision=revision,
            entry=fire_entry,
            policy=policy,
            quota=quota,
        )
        if checked_at is not None:
            if lease_token:
                if _checked_lease_lost(
                    schedule,
                    revision_id=revision.id,
                    lease_token=lease_token,
                    checked_at=checked_at,
                ):
                    return FireOutcome(result=WRITE_FIRE_LEASE_LOST)
            elif _active_lease_held(schedule, checked_at):
                return FireOutcome(result=WRITE_FIRE_SUPERSEDED)
        if denied is not None:
            fire_skip_reason = denied
    else:
        # 非 FIRE 计划或准入失败没有权威配额查询：单独取锁后 PG 时间复核租约。
        lock_checked_at = await database_now(session)
        if lease_token:
            if not _lease_matches(
                schedule, lease_token=lease_token, at=lock_checked_at
            ):
                _record_lease_lost(
                    schedule,
                    revision_id=revision.id,
                    lease_token=lease_token,
                    reason="LOCK_FENCE",
                )
                return FireOutcome(result=WRITE_FIRE_LEASE_LOST)
        elif _active_lease_held(schedule, lock_checked_at):
            return FireOutcome(result=WRITE_FIRE_SUPERSEDED)
        if fire_entry is not None:
            if admission is None:
                raise ValueError("a FIRE plan requires an admission outcome or precheck reason")
            admission_error = admission.error
            if admission_error is None:  # pragma: no cover
                raise ValueError("an admission failure requires an error")

    event_seeds: list[TaskEventSeed] = []
    for event in plan.dst_events:
        event_seeds.append(
            _schedule_event(
                schedule,
                TaskEventType(event.type.value),
                {"local_date": event.local_date, "local_time": event.local_time},
                now,
            )
        )

    prepared: list[
        tuple[
            PlanEntry,
            uuid.UUID,
            ScheduleFire | None,
            FireStatus,
            SkipReason | None,
            AdmissionError | None,
        ]
    ] = []
    for entry in plan.entries:
        if entry.outcome is PlanOutcome.FIRE:
            if admission_error is not None:
                status = FireStatus.FAILED_ADMISSION
                skip_reason: SkipReason | None = None
                error: AdmissionError | None = admission_error
            elif fire_skip_reason is not None:
                status = FireStatus.SKIPPED
                skip_reason = fire_skip_reason
                error = None
            else:
                status = FireStatus.CREATED
                skip_reason = None
                error = None
        else:
            status = FireStatus.SKIPPED
            skip_reason = _entry_skip_reason(entry)
            error = None
        if status is FireStatus.CREATED:
            prepared.append((entry, uuid.uuid4(), None, status, skip_reason, error))
            continue
        fire = await _insert_fire(
            session,
            schedule=schedule,
            revision_id=revision.id,
            entry=entry,
            status=status,
            now=now,
            skip_reason=skip_reason,
            admission_error_code=None if error is None else error.code,
        )
        prepared.append((entry, fire.id, fire, status, skip_reason, error))

    written: list[WrittenFire] = []
    execution_id: uuid.UUID | None = None
    new_entities: set[tuple[str, EntityType, uuid.UUID]] = set()
    for entry, fire_id, fire_row, status, skip_reason, error in prepared:
        if status is FireStatus.CREATED:
            assert admission is not None
            inserted_execution_id, execution_trace_id = await _insert_execution(
                session,
                schedule=schedule,
                revision=revision,
                entry=entry,
                fire_id=fire_id,
                now=now,
                admission=admission,
                task_defaults=task_defaults,
                deadline_at=deadline_at,
            )
            execution_id = inserted_execution_id
            new_entities.add((schedule.tenant_id, EntityType.FIRE, fire_id))
            new_entities.add(
                (schedule.tenant_id, EntityType.EXECUTION, inserted_execution_id)
            )
            event_seeds.extend(
                [
                    TaskEventSeed(
                        tenant_id=schedule.tenant_id,
                        entity_type=EntityType.FIRE,
                        entity_id=fire_id,
                        event_type=TaskEventType.EXECUTION_CREATED,
                        payload={
                            "execution_id": str(inserted_execution_id),
                            "scheduled_at": _iso(entry.scheduled_at),
                            "schedule_revision_id": str(revision.id),
                        },
                        occurred_at=now,
                    ),
                    TaskEventSeed(
                        tenant_id=schedule.tenant_id,
                        entity_type=EntityType.EXECUTION,
                        entity_id=inserted_execution_id,
                        event_type=TaskEventType.QUEUED,
                        payload={
                            "schedule_id": str(schedule.id),
                            "scheduled_at": _iso(entry.scheduled_at),
                        },
                        trace_id=execution_trace_id,
                        occurred_at=now,
                    ),
                ]
            )
            written.append(
                WrittenFire(
                    entry=entry,
                    fire_id=fire_id,
                    status=FireStatus.EXECUTION_CREATED,
                    execution_id=inserted_execution_id,
                )
            )
        elif status is FireStatus.FAILED_ADMISSION:
            assert error is not None and fire_row is not None
            new_entities.add((schedule.tenant_id, EntityType.FIRE, fire_row.id))
            event_seeds.append(
                TaskEventSeed(
                    tenant_id=schedule.tenant_id,
                    entity_type=EntityType.FIRE,
                    entity_id=fire_row.id,
                    event_type=TaskEventType.FAILED_ADMISSION,
                    payload={
                        "admission_error_code": error.code,
                        "permanent": error.permanent,
                        "repair": error.repair,
                        "scheduled_at": _iso(entry.scheduled_at),
                    },
                    occurred_at=now,
                )
            )
            written.append(
                WrittenFire(
                    entry=entry,
                    fire_id=fire_row.id,
                    status=FireStatus.FAILED_ADMISSION,
                    admission_error_code=error.code,
                )
            )
        else:
            assert skip_reason is not None and fire_row is not None
            new_entities.add((schedule.tenant_id, EntityType.FIRE, fire_row.id))
            payload: dict[str, Any] = {
                "skip_reason": str(skip_reason),
                "scheduled_at": _iso(entry.scheduled_at),
                "missed_count": entry.missed_count,
            }
            if entry.outcome in (
                PlanOutcome.NON_WORKDAY,
                PlanOutcome.CALENDAR_UNAVAILABLE,
            ):
                payload["local_date"] = (
                    entry.scheduled_at.astimezone(ZoneInfo(revision.timezone))
                    .date()
                    .isoformat()
                )
            event_seeds.append(
                TaskEventSeed(
                    tenant_id=schedule.tenant_id,
                    entity_type=EntityType.FIRE,
                    entity_id=fire_row.id,
                    event_type=TaskEventType.SKIPPED,
                    payload=payload,
                    occurred_at=now,
                )
            )
            written.append(
                WrittenFire(
                    entry=entry,
                    fire_id=fire_row.id,
                    status=FireStatus.SKIPPED,
                    skip_reason=skip_reason,
                )
            )

    if admission_error is not None:
        await _apply_admission_failure(
            session,
            schedule=schedule,
            revision=revision,
            plan=plan,
            error=admission_error,
            fire_entry=fire_entry,
            event_seeds=event_seeds,
            now=now,
        )
    else:
        _apply_success_progress(
            schedule,
            plan=plan,
            execution_entry=next(
                (
                    entry
                    for entry, _fire_id, _fire, status, _skip, _error in prepared
                    if status is FireStatus.CREATED
                ),
                None,
            ),
            now=now,
        )

    await _log_plan_entries(schedule, plan, revision, now)
    await append_events(session, event_seeds, new_entities=tuple(new_entities))
    return FireOutcome(
        result=WRITE_FIRE_WRITTEN,
        fires=tuple(written),
        execution_id=execution_id,
    )


def _base_fence_matches(
    schedule: TaskSchedule,
    *,
    revision_id: uuid.UUID,
    expected_next_fire_at: datetime | None,
) -> bool:
    return bool(
        schedule.status == str(ScheduleStatus.ACTIVE)
        and not schedule.is_deleted
        and schedule.current_revision_id == revision_id
        and schedule.next_fire_at == expected_next_fire_at
    )


def _active_lease_held(schedule: TaskSchedule, at: datetime) -> bool:
    return bool(
        schedule.fire_lease_owner
        and schedule.fire_lease_until is not None
        and schedule.fire_lease_until > at
    )


def _lease_matches(schedule: TaskSchedule, *, lease_token: str, at: datetime) -> bool:
    return bool(
        schedule.fire_lease_owner == lease_token
        and schedule.fire_lease_until is not None
        and schedule.fire_lease_until > at
    )


def _record_lease_lost(
    schedule: TaskSchedule, *, revision_id: uuid.UUID, lease_token: str, reason: str
) -> None:
    increment(SCHEDULE_FIRE_LEASE_LOST_METRIC)
    logger.warning(
        "schedule_fire_lease_lost",
        extra=structured_log_fields(
            tenant_id=schedule.tenant_id,
            schedule_id=str(schedule.id),
            revision_id=str(revision_id),
            reason=reason,
        ),
    )


def _clear_lease(schedule: TaskSchedule) -> None:
    schedule.fire_lease_owner = None
    schedule.fire_lease_until = None


def _apply_success_progress(
    schedule: TaskSchedule,
    *,
    plan: OccurrencePlan,
    execution_entry: PlanEntry | None,
    now: datetime,
) -> None:
    schedule.occurrence_count += plan.slots_consumed
    schedule.update_time = now
    _clear_lease(schedule)
    if execution_entry is not None:
        schedule.last_fire_at = to_utc(execution_entry.scheduled_at)
    if plan.end_reason is not None:
        schedule.status = str(ScheduleStatus.ENDED)
        schedule.end_reason = str(plan.end_reason)
        schedule.ended_at = now
        schedule.next_fire_at = None
        return
    if plan.next_fire_at is None:
        raise ValueError("an occurrence plan without a next pointer must carry an end reason")
    schedule.next_fire_at = plan.next_fire_at


async def _apply_admission_failure(
    session: AsyncSession,
    *,
    schedule: TaskSchedule,
    revision: TaskScheduleRevision,
    plan: OccurrencePlan,
    error: AdmissionError,
    fire_entry: PlanEntry | None,
    event_seeds: list[TaskEventSeed],
    now: datetime,
) -> None:
    is_once = revision.recurrence_kind == RecurrenceKind.ONCE.value
    schedule.occurrence_count += plan.slots_consumed
    schedule.update_time = now
    _clear_lease(schedule)
    scheduled_at = _iso(fire_entry.scheduled_at if fire_entry is not None else None)
    if is_once:
        schedule.status = str(ScheduleStatus.ENDED)
        schedule.end_reason = str(ScheduleEndReason.ADMISSION_FAILED)
        schedule.ended_at = now
        schedule.next_fire_at = None
        schedule.attention_reason = None
        schedule.attention_since = None
        event_seeds.append(
            _schedule_event(
                schedule,
                TaskEventType.ENDED,
                {
                    "reason": str(ScheduleEndReason.ADMISSION_FAILED),
                    "admission_error_code": error.code,
                },
                now,
            )
        )
    elif error.permanent:
        schedule.status = str(ScheduleStatus.NEEDS_ATTENTION)
        schedule.attention_reason = error.code[:64]
        schedule.attention_since = now
        schedule.next_fire_at = None
        event_seeds.append(
            _schedule_event(
                schedule,
                TaskEventType.NEEDS_ATTENTION,
                {"reason": error.code, "scheduled_at": scheduled_at},
                now,
            )
        )
    elif await _transient_streak(session, schedule) >= TRANSIENT_FAILURES_BEFORE_ATTENTION:
        schedule.status = str(ScheduleStatus.NEEDS_ATTENTION)
        schedule.attention_reason = error.code[:64]
        schedule.attention_since = now
        schedule.next_fire_at = None
        event_seeds.append(
            _schedule_event(
                schedule,
                TaskEventType.NEEDS_ATTENTION,
                {
                    "reason": error.code,
                    "consecutive_failures": TRANSIENT_FAILURES_BEFORE_ATTENTION,
                },
                now,
            )
        )
    elif plan.end_reason is not None:
        schedule.status = str(ScheduleStatus.ENDED)
        schedule.end_reason = str(plan.end_reason)
        schedule.ended_at = now
        schedule.next_fire_at = None
        event_seeds.append(
            _schedule_event(
                schedule, TaskEventType.ENDED, {"reason": str(plan.end_reason)}, now
            )
        )
    else:
        schedule.next_fire_at = plan.next_fire_at
    logger.warning(
        "schedule_admission_failed",
        extra=structured_log_fields(
            tenant_id=schedule.tenant_id,
            schedule_id=str(schedule.id),
            admission_error_code=error.code,
            permanent=error.permanent,
            status=schedule.status,
        ),
    )


async def _transient_streak(session: AsyncSession, schedule: TaskSchedule) -> int:
    """最近连续多少次 Fire 是 `FAILED_ADMISSION`（含本事务刚写入的那一条）。"""
    statuses = (
        await session.execute(
            select(ScheduleFire.status)
            .where(
                ScheduleFire.tenant_id == schedule.tenant_id,
                ScheduleFire.schedule_id == schedule.id,
                ScheduleFire.is_deleted.is_(False),
            )
            .order_by(ScheduleFire.scheduled_at.desc())
            .limit(TRANSIENT_FAILURES_BEFORE_ATTENTION)
        )
    ).scalars().all()
    streak = 0
    for status in statuses:
        if status != str(FireStatus.FAILED_ADMISSION):
            break
        streak += 1
    return streak


async def _insert_fire(
    session: AsyncSession,
    *,
    schedule: TaskSchedule,
    revision_id: uuid.UUID,
    entry: PlanEntry,
    status: FireStatus,
    now: datetime,
    skip_reason: SkipReason | None = None,
    admission_error_code: str | None = None,
) -> ScheduleFire:
    """普通 INSERT：非预期唯一键冲突向上抛，整计划回滚（不做静默关联）。"""
    try:
        fire = (
            await session.execute(
                insert(ScheduleFire)
                .values(
                    id=uuid.uuid4(),
                    tenant_id=schedule.tenant_id,
                    schedule_id=schedule.id,
                    schedule_revision_id=revision_id,
                    scheduled_at=to_utc(entry.scheduled_at),
                    status=str(status),
                    skip_reason=None if skip_reason is None else str(skip_reason),
                    missed_count=entry.missed_count,
                    dst_resolution=(
                        None
                        if entry.dst_resolution is None
                        else str(entry.dst_resolution)
                    ),
                    admission_error_code=admission_error_code,
                )
                .returning(ScheduleFire)
            )
        ).scalar_one()
    except IntegrityError as exc:
        raise FireConflict("FIRE") from exc
    return fire


async def _insert_execution(
    session: AsyncSession,
    *,
    schedule: TaskSchedule,
    revision: TaskScheduleRevision,
    entry: PlanEntry,
    fire_id: uuid.UUID,
    now: datetime,
    admission: AdmissionOutcome,
    task_defaults: TaskSettings,
    deadline_at: datetime | None,
) -> tuple[uuid.UUID, str | None]:
    """同一语句插入终态 Fire 与 Execution（循环 FK 在语句末检查）。"""
    scheduled_at = to_utc(entry.scheduled_at)
    execution_values = _execution_values(
        schedule=schedule,
        revision=revision,
        scheduled_at=scheduled_at,
        fire_id=fire_id,
        now=now,
        admission=admission,
        task_defaults=task_defaults,
        deadline_at=deadline_at,
    )
    execution_id = execution_values["id"]
    fire_values = {
        "id": fire_id,
        "tenant_id": schedule.tenant_id,
        "schedule_id": schedule.id,
        "schedule_revision_id": revision.id,
        "scheduled_at": scheduled_at,
        "status": str(FireStatus.EXECUTION_CREATED),
        "skip_reason": None,
        "missed_count": entry.missed_count,
        "dst_resolution": (
            None if entry.dst_resolution is None else str(entry.dst_resolution)
        ),
        "admission_error_code": None,
        "execution_id": execution_id,
    }
    try:
        fire_cte = (
            insert(ScheduleFire)
            .values(**fire_values)
            .returning(ScheduleFire.id)
            .cte("inserted_fire")
        )
        execution_cte = (
            insert(TaskExecution)
            .values(**execution_values)
            .returning(TaskExecution.id, TaskExecution.trace_id)
            .cte("inserted_execution")
        )
        row = (
            await session.execute(
                select(fire_cte.c.id, execution_cte.c.id, execution_cte.c.trace_id).select_from(
                    fire_cte.join(execution_cte, true())
                )
            )
        ).one()
    except IntegrityError as exc:
        raise FireConflict("FIRE_EXECUTION") from exc
    if row[0] != fire_id or row[1] != execution_id:
        raise RuntimeError("fire/execution insert returned unexpected identities")
    return execution_id, row[2]


def _execution_values(
    *,
    schedule: TaskSchedule,
    revision: TaskScheduleRevision,
    scheduled_at: datetime,
    fire_id: uuid.UUID,
    now: datetime,
    admission: AdmissionOutcome,
    task_defaults: TaskSettings,
    deadline_at: datetime | None,
) -> dict[str, Any]:
    snapshot = execution_snapshot_columns(admission)
    skill = _skill_columns(revision.mode, snapshot["execution_snapshot_json"])
    deadline = deadline_at or now
    return {
        "id": uuid.uuid4(),
        "tenant_id": schedule.tenant_id,
        "schedule_id": schedule.id,
        "schedule_fire_id": fire_id,
        "schedule_revision_id": revision.id,
        "scheduled_at": scheduled_at,
        "agent_id": schedule.agent_id,
        "actor_user_id": schedule.owner_user_id,
        "trigger_type": str(TriggerType.SCHEDULED),
        "task_type": str(TaskType(revision.mode)),
        "skill_id": skill["skill_id"],
        "skill_artifact_id": skill["artifact_id"],
        "skill_execution_mode": skill["execution_mode"],
        "status": str(TaskStatus.QUEUED),
        "input_json": _fire_input(revision, scheduled_at, rendered=admission.snapshot),
        **snapshot,
        "idempotency_key": execution_key(schedule.id, scheduled_at),
        "priority": INITIAL_PRIORITY,
        "attempt": 0,
        "max_attempts": task_defaults.max_attempts,
        "not_before": now,
        "deadline_at": deadline,
    }


def _fire_input(
    revision: TaskScheduleRevision,
    scheduled_at: datetime,
    *,
    rendered: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """本次执行的冻结输入：只读准入快照，事务内不再渲染任何模板。"""
    payload = parse_schedule_payload(revision.payload_json)
    context = dict(revision.context_json or {})
    base: dict[str, Any] = {
        "kind": str(payload.kind),
        "mode": str(derive_schedule_mode(payload)),
        "session_target": revision.session_target,
        "context": context,
    }
    if isinstance(payload, ReminderPayload):
        return {**base, "text": payload.text}
    if isinstance(payload, SkillPlanPayload):
        plan_input = rendered.get("input") if rendered is not None else None
        plan_argv = rendered.get("argv") if rendered is not None else None
        if not isinstance(plan_input, Mapping) or not isinstance(plan_argv, list | tuple):
            raise ValueError("admission snapshot missing rendered skill input")
        return {
            **base,
            "skill_id": str(payload.skill_id),
            "input": dict(plan_input),
            "argv": list(plan_argv),
            "window": payload.window.model_dump(mode="json"),
        }
    assert isinstance(payload, AgentTurnPayload)
    frozen_context = rendered.get("context") if rendered is not None else None
    rendered_prompt = (
        frozen_context.get("prompt") if isinstance(frozen_context, Mapping) else None
    )
    if not isinstance(rendered_prompt, str) or not rendered_prompt:
        raise ValueError("admission snapshot missing rendered prompt")
    frozen_window = rendered.get("window") if rendered is not None else None
    if isinstance(frozen_window, Mapping):
        context.setdefault("window", dict(frozen_window))
    return {
        **base,
        "prompt": rendered_prompt,
        "model_ref": payload.model_ref,
        "tools_allow": list(payload.tools_allow),
        "budget_ref": payload.budget_ref,
        "output_contract": {},
    }


def _skill_columns(mode: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    """SKILL 的 Execution 绑定本次冻结的 artifact；REMINDER/AGENTIC 不填 Skill 列。"""
    skills = snapshot.get("skills") or []
    if mode != str(TaskType.SKILL) or not skills:
        return {"skill_id": None, "artifact_id": None, "execution_mode": None}
    first = skills[0]
    return {
        "skill_id": first["skill_id"],
        "artifact_id": first["artifact_id"],
        "execution_mode": first.get("execution_mode"),
    }


def _schedule_event(
    schedule: TaskSchedule, event_type: TaskEventType, payload: dict[str, Any], now: datetime
) -> TaskEventSeed:
    return TaskEventSeed(
        tenant_id=schedule.tenant_id,
        entity_type=EntityType.SCHEDULE,
        entity_id=schedule.id,
        event_type=event_type,
        payload=payload,
        occurred_at=now,
    )


async def _log_plan_entries(
    schedule: TaskSchedule,
    plan: OccurrencePlan,
    revision: TaskScheduleRevision,
    now: datetime,
) -> None:
    for entry in plan.entries:
        if entry.outcome is PlanOutcome.MISFIRE:
            logger.warning(
                "schedule_fire_misfire",
                extra=structured_log_fields(
                    tenant_id=schedule.tenant_id,
                    schedule_id=str(schedule.id),
                    missed_count=entry.missed_count,
                    slots_consumed=plan.slots_consumed,
                    entry_count=len(plan.entries),
                ),
            )
        elif entry.outcome is PlanOutcome.CALENDAR_UNAVAILABLE:
            logger.warning(
                "schedule_calendar_unavailable",
                extra=structured_log_fields(
                    tenant_id=schedule.tenant_id,
                    schedule_id=str(schedule.id),
                    reason="CALENDAR_UNAVAILABLE",
                ),
            )
        elif entry.outcome is PlanOutcome.NON_WORKDAY:
            logger.info(
                "schedule_fire_skipped_workday",
                extra=structured_log_fields(
                    tenant_id=schedule.tenant_id,
                    schedule_id=str(schedule.id),
                    reason=str(SkipReason.NON_WORKDAY),
                ),
            )


async def resolve_fire_conflict(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    schedule_id: uuid.UUID,
    revision_id: uuid.UUID,
    expected_next_fire_at: datetime | None,
    lease_token: str,
    now: datetime,
) -> str:
    """冲突回滚后重读权威状态：原状态与有效租约仍匹配才 FIRE_CONFLICT。"""
    async with session_factory() as session, session.begin():
        schedule = await session.scalar(
            select(TaskSchedule)
            .where(
                TaskSchedule.id == schedule_id,
                TaskSchedule.tenant_id == tenant_id,
            )
            .with_for_update()
        )
        if schedule is None:
            return WRITE_FIRE_SUPERSEDED
        if (
            schedule.status == str(ScheduleStatus.NEEDS_ATTENTION)
            and schedule.attention_reason == FIRE_CONFLICT_REASON
        ):
            return WRITE_FIRE_SUPERSEDED
        checked_at = await database_now(session)
        lease_ok = (
            _lease_matches(schedule, lease_token=lease_token, at=checked_at)
            if lease_token
            else not _active_lease_held(schedule, checked_at)
        )
        if not (
            schedule.status == str(ScheduleStatus.ACTIVE)
            and not schedule.is_deleted
            and schedule.current_revision_id == revision_id
            and schedule.next_fire_at == expected_next_fire_at
            and lease_ok
        ):
            return WRITE_FIRE_SUPERSEDED
        schedule.status = str(ScheduleStatus.NEEDS_ATTENTION)
        schedule.attention_reason = FIRE_CONFLICT_REASON
        schedule.attention_since = now
        schedule.next_fire_at = None
        _clear_lease(schedule)
        schedule.update_time = now
        await append_events(
            session,
            [
                _schedule_event(
                    schedule,
                    TaskEventType.NEEDS_ATTENTION,
                    {"reason": FIRE_CONFLICT_REASON},
                    now,
                )
            ],
        )
    increment(SCHEDULE_FIRE_DUPLICATE_METRIC)
    record_label(SCHEDULE_INVALID_STATE_METRIC, "reason", FIRE_CONFLICT_REASON)
    logger.error(
        "schedule_fire_conflict",
        extra=structured_log_fields(
            tenant_id=tenant_id,
            schedule_id=str(schedule_id),
            revision_id=str(revision_id),
            reason=FIRE_CONFLICT_REASON,
        ),
    )
    return str(ScheduleStatus.NEEDS_ATTENTION)



def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else to_utc(moment).isoformat()
