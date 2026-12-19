"""用户维度调度配额（scheduled-task-v2 design §3.5.4 / §3.5.5 / §3.5.11）。

边界分工：

- **Draft/创建边界**（静态）：Schedule 数量上限与最小间隔在创建前校验，超限抛
  `SCHEDULE_QUOTA_EXCEEDED`（429）；不写 ACTIVE，也不写半条 Schedule。
- **每次 Fire 的 admission 边界**（运行时）：日触发、日 Agentic 运行、并发 Agentic 执行
  在 Fire 事务内复检。超限不静默——同一事务写一条 `SKIPPED(skip_reason=QUOTA)` Fire。
  事件（FIRE `SKIPPED`）由共享实体事件写入方在调用方事务内追加，本模块只返回记录结果。
- **原子性**：用户维度用 `pg_advisory_xact_lock(hash(tenant,user,'quota'))` 串行化。只锁
  Schedule 行拦不住"同一用户的两个不同 Schedule 同时抢最后一个额度"；日计数必须在锁内、
  按 `(tenant_id, owner_user_id)` 查询（绝不使用全库 count）。
- **自然日**：按 Schedule Revision 的 IANA 时区切本地自然日，窗口作用在 occurrence 的
  `scheduled_at` 上——晚到/补发的 Fire 记在它所属的计划日，不按执行机器所在日重算。
- **设置只影响后续边界**：配额在调用边界由 `ScheduleQuota.from_settings` 冻结；已提交的
  Fire/Execution 不因设置变化回溯，计数也不"重取"设置。
- **等待与续接不是新触发**：日触发按 Fire 行计数；Human/External 等待与续接不新增 Fire，
  因此不消耗日触发额度。并发只统计占执行槽的 `QUEUED`/`RUNNING`（等待不占 Worker 槽）。

锁序：advisory 用户配额锁总是在 Schedule 行锁**之内**获取，任何调用方不得反向先取它。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.enums import (
    ConcurrencyPolicy,
    FireStatus,
    ScheduleMode,
    ScheduleStatus,
    SkipReason,
    TaskStatus,
    TaskType,
)
from muad_contracts.platform_settings import PlatformSettings
from muad_logging import get_logger
from sqlalchemy import (
    Boolean,
    DateTime,
    Integer,
    String,
    Uuid,
    and_,
    bindparam,
    case,
    column,
    func,
    literal,
    select,
    text,
    values,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement, Select

from ..infrastructure.models.task import ScheduleFire, TaskExecution, TaskSchedule, TaskScheduleRevision

logger = get_logger(__name__)

#: advisory 锁身份前缀：同集群内与其它业务锁隔离（键 = tenant + owner + 本语义）。
QUOTA_LOCK_NAMESPACE = "muad:schedule-quota"

#: 终态 Schedule 不再占用用户名额（ENDED/CANCELLED 只读历史）。
TERMINAL_SCHEDULE_STATUSES = (str(ScheduleStatus.ENDED), str(ScheduleStatus.CANCELLED))

#: 计入"业务触发"的 Fire 状态：SKIPPED/CANCELLED 不是一次真实尝试。
COUNTED_FIRE_STATUSES = (
    str(FireStatus.CREATED),
    str(FireStatus.EXECUTION_CREATED),
    str(FireStatus.FAILED_ADMISSION),
)

#: 占执行槽的执行状态；WAITING_* 等待中不占 Worker 槽。
OPEN_EXECUTION_STATUSES = (str(TaskStatus.QUEUED), str(TaskStatus.RUNNING))

#: SKIP_IF_RUNNING 的阻断集：同 Schedule 的全部非终态根执行（含 QUEUED）。
BLOCKING_ROOT_STATUSES = (
    str(TaskStatus.QUEUED),
    str(TaskStatus.RUNNING),
    str(TaskStatus.WAITING_EXTERNAL),
    str(TaskStatus.WAITING_HUMAN),
)

AGENTIC_MODE = str(ScheduleMode.AGENTIC)
AGENTIC_TASK_TYPE = str(TaskType.AGENTIC)


class QuotaLimit(StrEnum):
    """运行时配额拒绝的具体维度（事件/日志用；Fire 上统一记 `QUOTA`）。"""

    DAILY_FIRES = "DAILY_FIRES"
    AGENTIC_DAILY = "AGENTIC_DAILY"
    AGENTIC_CONCURRENCY = "AGENTIC_CONCURRENCY"


@dataclass(frozen=True, slots=True)
class ScheduleQuota:
    """一个操作边界冻结的用户调度配额（来自平台设置 `schedule` 分组）。"""

    max_schedules_per_user: int
    min_schedule_interval_sec: int
    max_fires_per_day_per_user: int
    max_agentic_runs_per_day_per_user: int
    max_concurrent_agentic_executions_per_user: int

    @classmethod
    def from_settings(cls, settings: PlatformSettings) -> ScheduleQuota:
        source = settings.schedule
        return cls(
            max_schedules_per_user=source.max_schedules_per_user,
            min_schedule_interval_sec=source.min_schedule_interval_sec,
            max_fires_per_day_per_user=source.max_fires_per_day_per_user,
            max_agentic_runs_per_day_per_user=source.max_agentic_runs_per_day_per_user,
            max_concurrent_agentic_executions_per_user=(source.max_concurrent_agentic_executions_per_user),
        )


@dataclass(frozen=True, slots=True)
class FireAdmission:
    """一次 Fire admission 的配额结论；拒绝时 `denied_by` 指出维度。"""

    allowed: bool
    denied_by: QuotaLimit | None = None
    used: int = 0
    limit: int = 0
    #: 配额锁等待后的权威查询取得的 PG 语句时间（用于最终租约复核）。
    checked_at: datetime | None = None
    #: `SKIP_IF_RUNNING` 重叠判定（与权威配额同一语句，避免额外往返）。
    overlap_blocked: bool = False


@dataclass(frozen=True, slots=True)
class PrecheckCandidate:
    """批次只读预检的一条候选（已解析的到期 FIRE 目标）。"""

    schedule_id: uuid.UUID
    tenant_id: str
    owner_user_id: uuid.UUID
    timezone: str
    scheduled_at: datetime
    mode: str
    concurrency_policy: ConcurrencyPolicy
    quota: ScheduleQuota


def _overlap(tenant: ColumnElement[str], schedule: ColumnElement[uuid.UUID]) -> ColumnElement[bool]:
    return (
        select(TaskExecution.id)
        .where(
            TaskExecution.tenant_id == tenant,
            TaskExecution.schedule_id == schedule,
            TaskExecution.parent_id.is_(None),
            TaskExecution.status.in_(BLOCKING_ROOT_STATUSES),
            TaskExecution.is_deleted.is_(False),
        )
        .exists()
    )


def _open_agentic(tenant: ColumnElement[str], owner: ColumnElement[uuid.UUID]) -> ColumnElement[int]:
    return (
        select(func.count())
        .select_from(TaskExecution)
        .where(
            TaskExecution.tenant_id == tenant,
            TaskExecution.actor_user_id == owner,
            TaskExecution.is_deleted.is_(False),
            TaskExecution.task_type == AGENTIC_TASK_TYPE,
            TaskExecution.status.in_(OPEN_EXECUTION_STATUSES),
        )
        .scalar_subquery()
    )


def _batch_statement(items: Sequence[PrecheckCandidate]) -> Select[Any]:
    # 同一租户、用户、日窗口只统计一次；只有重叠检查依赖具体 Schedule。
    groups: dict[tuple[str, uuid.UUID, datetime, datetime], int] = {}
    rows = []
    for item in items:
        key = (item.tenant_id, item.owner_user_id, *local_day_window(item.scheduled_at, item.timezone))
        index = groups.setdefault(key, len(groups))
        rows.append((index, item.schedule_id, item.concurrency_policy is ConcurrencyPolicy.SKIP_IF_RUNNING))
    candidates = values(
        column("idx", Integer),
        column("schedule_id", Uuid),
        column("check_overlap", Boolean),
        name="candidates",
    ).data(rows)
    groups_table = values(
        column("idx", Integer),
        column("tenant", String),
        column("owner", Uuid),
        column("start_at", DateTime(timezone=True)),
        column("end_at", DateTime(timezone=True)),
        name="quota_groups",
    ).data([(idx, *key) for key, idx in groups.items()])
    g = groups_table.c
    counts = (
        _daily_fire_counts_statement(g.tenant, g.owner, g.start_at, g.end_at)
        .correlate(groups_table)
        .lateral("daily")
    )
    open_count = (
        _open_agentic(g.tenant, g.owner) if any(item.mode == AGENTIC_MODE for item in items) else literal(0)
    )
    totals = (
        select(
            g.idx,
            g.tenant,
            counts.c.daily_total,
            counts.c.daily_agentic,
            open_count.label("open_agentic"),
        )
        .select_from(groups_table.join(counts, literal(True)))
        .cte("totals")
        .prefix_with("MATERIALIZED")
    )
    c = candidates.c
    overlap = case((c.check_overlap, _overlap(totals.c.tenant, c.schedule_id)), else_=False)
    return select(
        c.schedule_id,
        totals.c.daily_total,
        totals.c.daily_agentic,
        totals.c.open_agentic,
        overlap.label("overlap_blocked"),
    ).select_from(candidates.join(totals, c.idx == totals.c.idx))


async def precheck_fire_batch(
    session: AsyncSession,
    candidates: Sequence[PrecheckCandidate],
) -> dict[uuid.UUID, SkipReason | None]:
    """批次只读预检只决定是否需要外部准入，写事务仍在锁后复核。"""
    if not candidates:
        return {}
    if len(candidates) == 1:
        item = candidates[0]
        decision = await _read_admission(session, item)
        return {item.schedule_id: _skip_reason(decision)}
    by_id = {item.schedule_id: item for item in candidates}
    rows = await session.execute(_batch_statement(candidates))
    return {
        row.schedule_id: _skip_reason(
            _decision(
                by_id[row.schedule_id],
                row.daily_total,
                row.daily_agentic,
                row.open_agentic,
                row.overlap_blocked,
                None,
            )
        )
        for row in rows
    }


def _skip_reason(decision: FireAdmission) -> SkipReason | None:
    if not decision.allowed:
        return SkipReason.QUOTA
    return SkipReason.OVERLAP if decision.overlap_blocked else None


def local_day_window(moment: datetime, timezone: str) -> tuple[datetime, datetime]:
    """`moment` 所属本地自然日对应的 UTC 半开区间 `[start, end)`。"""
    if moment.tzinfo is None:
        raise ValueError("occurrence must be timezone-aware")
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"invalid IANA timezone: {timezone!r}") from exc
    local_date = moment.astimezone(zone).date()
    start = datetime.combine(local_date, time.min, tzinfo=zone).astimezone(UTC)
    end = datetime.combine(local_date + timedelta(days=1), time.min, tzinfo=zone).astimezone(UTC)
    return start, end


async def _lock_user_quota(session: AsyncSession, *, tenant_id: str, owner_user_id: uuid.UUID) -> None:
    """串行化同一用户的配额判定与计数提交（事务级 advisory 锁，事务结束自动释放）。"""
    identity = f"{QUOTA_LOCK_NAMESPACE}:{tenant_id}:{owner_user_id}"
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
        {"identity": identity},
    )


async def count_open_schedules(session: AsyncSession, *, tenant_id: str, owner_user_id: uuid.UUID) -> int:
    """该用户当前占名的 Schedule 数（同租户、未删除、非终态）。"""
    total = await session.scalar(
        select(func.count())
        .select_from(TaskSchedule)
        .where(
            TaskSchedule.tenant_id == tenant_id,
            TaskSchedule.owner_user_id == owner_user_id,
            TaskSchedule.is_deleted.is_(False),
            TaskSchedule.status.not_in(TERMINAL_SCHEDULE_STATUSES),
        )
    )
    return int(total or 0)


async def ensure_schedule_capacity(
    session: AsyncSession, *, tenant_id: str, owner_user_id: uuid.UUID, quota: ScheduleQuota
) -> int:
    """创建/确认边界占用一个名额；超限抛 `SCHEDULE_QUOTA_EXCEEDED`。返回占用前数量。"""
    await _lock_user_quota(session, tenant_id=tenant_id, owner_user_id=owner_user_id)
    used = await count_open_schedules(session, tenant_id=tenant_id, owner_user_id=owner_user_id)
    if used >= quota.max_schedules_per_user:
        raise AppError(ErrorCode.SCHEDULE_QUOTA_EXCEEDED, data={"limit": "SCHEDULES"})
    return used


def ensure_min_interval(occurrences: Sequence[datetime], *, quota: ScheduleQuota) -> None:
    """相邻本地计划槽间隔不得小于配置值；单次任务没有相邻槽。"""
    for previous, following in zip(occurrences, occurrences[1:], strict=False):
        if previous.tzinfo is None or following.tzinfo is None:
            raise ValueError("occurrences must be timezone-aware")
        if (following - previous).total_seconds() < quota.min_schedule_interval_sec:
            raise AppError(ErrorCode.SCHEDULE_QUOTA_EXCEEDED, data={"limit": "MIN_INTERVAL"})


def _daily_fire_counts_statement(
    tenant_id: ColumnElement[str],
    owner_user_id: ColumnElement[uuid.UUID],
    start: ColumnElement[datetime],
    end: ColumnElement[datetime],
) -> Select[Any]:
    return (
        select(
            func.count(ScheduleFire.id).label("daily_total"),
            func.count(ScheduleFire.id)
            .filter(TaskScheduleRevision.mode == AGENTIC_MODE)
            .label("daily_agentic"),
        )
        .select_from(TaskSchedule)
        .join(
            ScheduleFire,
            and_(
                ScheduleFire.tenant_id == TaskSchedule.tenant_id,
                ScheduleFire.schedule_id == TaskSchedule.id,
                ScheduleFire.is_deleted.is_(False),
                ScheduleFire.scheduled_at >= start,
                ScheduleFire.scheduled_at < end,
                ScheduleFire.status.in_(COUNTED_FIRE_STATUSES),
            ),
        )
        .outerjoin(
            TaskScheduleRevision,
            and_(
                TaskScheduleRevision.id == ScheduleFire.schedule_revision_id,
                TaskScheduleRevision.tenant_id == ScheduleFire.tenant_id,
            ),
        )
        .where(
            TaskSchedule.tenant_id == tenant_id,
            TaskSchedule.owner_user_id == owner_user_id,
            TaskSchedule.is_deleted.is_(False),
        )
    )


async def admit_fire(
    session: AsyncSession,
    *,
    schedule: TaskSchedule,
    revision: TaskScheduleRevision,
    scheduled_at: datetime,
    quota: ScheduleQuota,
    check_overlap: bool = False,
) -> FireAdmission:
    """Fire 事务内的用户配额复检；必须在写 Fire/Execution 的同一事务里调用。

    一次权威查询同时给出每日触发/Agentic 触发、并发执行与（按需）重叠阻断，
    并在同一语句取得锁等待后的 PG 时间用于最终租约复核。
    """
    # READ COMMITTED 在语句开始时取快照。等待锁后必须另起语句才能读到前一事务的提交。
    await _lock_user_quota(session, tenant_id=schedule.tenant_id, owner_user_id=schedule.owner_user_id)
    return await _read_admission(
        session,
        PrecheckCandidate(
            schedule_id=schedule.id,
            tenant_id=schedule.tenant_id,
            owner_user_id=schedule.owner_user_id,
            timezone=revision.timezone,
            scheduled_at=scheduled_at,
            mode=revision.mode,
            quota=quota,
            concurrency_policy=ConcurrencyPolicy.SKIP_IF_RUNNING
            if check_overlap
            else ConcurrencyPolicy.ALLOW_PARALLEL,
        ),
    )


@lru_cache(maxsize=4)
def _admission_statement(agentic: bool, check_overlap: bool) -> Select[Any]:
    # 只缓存四种 SQL 结构，用户、时间和配额始终按本次请求绑定。
    tenant = bindparam("tenant", type_=String)
    owner = bindparam("owner", type_=Uuid)
    daily = _daily_fire_counts_statement(
        tenant,
        owner,
        bindparam("start_at", type_=DateTime(timezone=True)),
        bindparam("end_at", type_=DateTime(timezone=True)),
    ).subquery()
    exhausted = daily.c.daily_total >= bindparam("daily_limit", type_=Integer)
    open_count: ColumnElement[int] = literal(0)
    if agentic:
        exhausted = exhausted | (daily.c.daily_agentic >= bindparam("agentic_limit", type_=Integer))
        open_count = case((exhausted, 0), else_=_open_agentic(tenant, owner))
    overlap: ColumnElement[bool] = literal(False)
    if check_overlap:
        overlap = case((exhausted, False), else_=_overlap(tenant, bindparam("schedule", type_=Uuid)))
    return select(daily.c.daily_total, daily.c.daily_agentic, open_count, overlap, func.statement_timestamp())


async def _read_admission(session: AsyncSession, item: PrecheckCandidate) -> FireAdmission:
    start, end = local_day_window(item.scheduled_at, item.timezone)
    statement = _admission_statement(
        item.mode == AGENTIC_MODE, item.concurrency_policy is ConcurrencyPolicy.SKIP_IF_RUNNING
    )
    row = (
        await session.execute(
            statement,
            {
                "tenant": item.tenant_id,
                "owner": item.owner_user_id,
                "schedule": item.schedule_id,
                "start_at": start,
                "end_at": end,
                "daily_limit": item.quota.max_fires_per_day_per_user,
                "agentic_limit": item.quota.max_agentic_runs_per_day_per_user,
            },
        )
    ).one()
    return _decision(item, *row)


def _decision(
    item: PrecheckCandidate,
    daily: int,
    agentic_daily: int,
    concurrent: int,
    overlap_blocked: bool,
    checked_at: datetime | None,
) -> FireAdmission:
    quota = item.quota
    if daily >= quota.max_fires_per_day_per_user:
        return _denied(
            QuotaLimit.DAILY_FIRES,
            used=daily,
            limit=quota.max_fires_per_day_per_user,
            checked_at=checked_at,
        )
    if item.mode == AGENTIC_MODE and agentic_daily >= quota.max_agentic_runs_per_day_per_user:
        return _denied(
            QuotaLimit.AGENTIC_DAILY,
            used=agentic_daily,
            limit=quota.max_agentic_runs_per_day_per_user,
            checked_at=checked_at,
        )
    if item.mode == AGENTIC_MODE and (concurrent >= quota.max_concurrent_agentic_executions_per_user):
        return _denied(
            QuotaLimit.AGENTIC_CONCURRENCY,
            used=concurrent,
            limit=quota.max_concurrent_agentic_executions_per_user,
            checked_at=checked_at,
        )
    return FireAdmission(
        allowed=True,
        used=daily,
        limit=quota.max_fires_per_day_per_user,
        checked_at=checked_at,
        overlap_blocked=overlap_blocked,
    )


def _denied(
    denied_by: QuotaLimit,
    *,
    used: int,
    limit: int,
    checked_at: datetime | None = None,
) -> FireAdmission:
    return FireAdmission(allowed=False, denied_by=denied_by, used=used, limit=limit, checked_at=checked_at)


async def record_quota_skip(
    session: AsyncSession,
    *,
    schedule: TaskSchedule,
    revision: TaskScheduleRevision,
    scheduled_at: datetime,
) -> bool:
    """写一条 `SKIPPED(QUOTA)` Fire（与 admission 同一事务；唯一键冲突视为已处理）。

    返回是否新插入。FIRE `SKIPPED` 审计事件由调用方用共享实体事件写入方在同事务追加；
    Fire 行本身即权限内的可见记录，不做静默丢弃。
    """
    fire_id = await session.scalar(
        pg_insert(ScheduleFire)
        .values(
            tenant_id=schedule.tenant_id,
            schedule_id=schedule.id,
            schedule_revision_id=revision.id,
            scheduled_at=scheduled_at,
            status=str(FireStatus.SKIPPED),
            skip_reason=str(SkipReason.QUOTA),
            missed_count=0,
        )
        .on_conflict_do_nothing(constraint="uq_schedule_fire_occurrence")
        .returning(ScheduleFire.id)
    )
    inserted = fire_id is not None
    if inserted:
        logger.warning(
            "schedule_fire_quota_skipped",
            extra={
                "tenant_id": schedule.tenant_id,
                "schedule_id": str(schedule.id),
                "scheduled_at": scheduled_at.isoformat(),
            },
        )
    return inserted
