"""Scheduler：短事务选 due、锁外准入、锁内 CAS 写 Fire/Execution/进度（design §3.2.9）。

一轮 `run_due` 的形状固定：

1. 短事务扫描到期 Schedule、Revision 和冻结路由。
2. 事务外加载租户设置并计算 occurrence。
3. 短事务批量预检，仅在需要外部准入时领取租约，提交后调用准入服务。
4. **短事务**里 `SELECT ... FOR UPDATE` 复核 `status/current_revision_id/next_fire_at`（CAS），
   再交给 `scheduler.fire.write_fire` 写唯一 Fire、冻结 Execution 并推进进度。

锁外准入是硬约束：解析/授权/凭据是网络调用，持行锁做它们会把同一 Schedule 的生命周期动作
（暂停/取消/更新）钉在网络上。竞态里暂停/更新/取消赢 ⇒ 本轮的准入结果作废，不写半条事实。

单条失败只记日志并继续下一条：一个租户的解析故障不得让别的租户饿死（design §3.5.11 公平性）。
"""

from __future__ import annotations

import asyncio
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from muad_api.platform_settings import PLATFORM_SETTINGS_TIMEOUT_SEC
from muad_common import SharedSettings
from muad_common.leader_election import LeaderElector
from muad_contracts import (
    FireStatus,
    SchedulePolicy,
    ScheduleStatus,
    SkipReason,
    TerminalStatus,
)
from muad_contracts.platform_settings import (
    NullPlatformSettingsClient,
    PlatformSettings,
    PlatformSettingsClient,
)
from muad_logging import get_logger
from sqlalchemy import DateTime, Select, and_, false, func, literal, or_, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ..application.batch_fanin import settle_child
from ..application.platform_settings import resolve_platform_settings
from ..application.schedule_admission import (
    ADMISSION_REVISION_COLUMNS,
    AdmissionOutcome,
    AdmissionRejected,
    RevisionDelivery,
    ScheduleAdmissionService,
    admission_request_from_revision,
    delivery_error_for_revision,
)
from ..application.schedule_quota import (
    PrecheckCandidate,
    ScheduleQuota,
    precheck_fire_batch,
)
from ..application.task_events import EntityType, TaskEventSeed, TaskEventType, append_events
from ..application.terminal_tasks import TerminalChange, write_terminal
from ..infrastructure.db_clock import database_now
from ..infrastructure.models.task import (
    DeliveryRoute,
    TaskExecution,
    TaskSchedule,
    TaskScheduleRevision,
)
from ..infrastructure.wakeup_hint import (
    NullWakeupListener,
    Wakeup,
    WakeupListener,
    WakeupNotifier,
    publish_wakeup,
)
from ..metrics import (
    SCHEDULE_ADMISSION_DURATION_SECONDS,
    SCHEDULE_ADMISSION_FAILED_METRIC,
    SCHEDULE_ADMISSION_METRIC,
    SCHEDULE_DUE_LAG_SECONDS_METRIC,
    SCHEDULE_FIRE_CREATED_METRIC,
    SCHEDULE_FIRE_SKIPPED_METRIC,
    SCHEDULE_INVALID_STATE_METRIC,
    SCHEDULE_TIMEZONE_ERROR_METRIC,
    SCHEDULED_FIRE_METRIC,
    SCHEDULED_MISFIRE_METRIC,
    TASK_DEADLINE_EXCEEDED_METRIC,
    increment,
    mark_loop_progress,
    record_gauge,
    record_label,
    record_latency,
    record_loop_tick,
    record_outcome,
    structured_log_fields,
)
from ..worker.leader_fallback import run_maintenance_loop
from .client import ScheduleMaterialsProtocol
from .fire import (
    PRECHECK_RACED_ALLOW,
    WRITE_FIRE_LEASE_LOST,
    WRITE_FIRE_SUPERSEDED,
    FireConflict,
    FireOutcome,
    resolve_fire_conflict,
    write_fire,
)
from .recurrence import OccurrencePlan, build_rule, plan_occurrence

logger = get_logger(__name__)

TASK_DEADLINE_EXCEEDED = "TASK_DEADLINE_EXCEEDED"

_SCANNABLE = (
    TaskSchedule.status == literal("ACTIVE", literal_execute=True),
    TaskSchedule.is_deleted == false(),
    or_(TaskSchedule.fire_lease_until.is_(None), TaskSchedule.fire_lease_until < func.statement_timestamp()),
)
_NEXT_SCHEDULE = select(
    func.statement_timestamp(type_=DateTime(timezone=True)),
    select(TaskSchedule.next_fire_at)
    .where(*_SCANNABLE, TaskSchedule.current_revision_id.is_not(None), TaskSchedule.next_fire_at.is_not(None))
    .order_by(TaskSchedule.next_fire_at).limit(1).scalar_subquery(),
    select(1).where(*_SCANNABLE, TaskSchedule.current_revision_id.is_(None)).exists(),
)

_DUE_SCHEDULE_SELECT = (
    select(
        TaskSchedule.id,
        TaskSchedule.tenant_id,
        TaskSchedule.agent_id,
        TaskSchedule.owner_user_id,
        TaskSchedule.current_revision_id,
        TaskSchedule.next_fire_at,
        TaskSchedule.occurrence_count,
        TaskScheduleRevision,
        DeliveryRoute.channel,
    )
    .options(ADMISSION_REVISION_COLUMNS)
    .select_from(TaskSchedule)
    .outerjoin(
        TaskScheduleRevision,
        and_(
            TaskScheduleRevision.id == TaskSchedule.current_revision_id,
            TaskScheduleRevision.tenant_id == TaskSchedule.tenant_id,
            TaskScheduleRevision.schedule_id == TaskSchedule.id,
            TaskScheduleRevision.is_deleted.is_(False),
        ),
    )
    .outerjoin(
        DeliveryRoute,
        and_(
            DeliveryRoute.tenant_id == TaskScheduleRevision.tenant_id,
            DeliveryRoute.id == TaskScheduleRevision.delivery_route_id,
            DeliveryRoute.is_deleted.is_(False),
            DeliveryRoute.status == "ACTIVE",
        ),
    )
    .where(*_SCANNABLE)
)


def _scan_statement(
    moment: datetime,
    *,
    limit: int,
    after: DueSchedule | None = None,
) -> Select[tuple[
    uuid.UUID, str, uuid.UUID, uuid.UUID, uuid.UUID | None, datetime | None, int, TaskScheduleRevision, str
]]:
    """单语句只读扫描到期正常行与空 revision 坏行，不写 lease。"""
    invalid_condition = TaskSchedule.current_revision_id.is_(None)
    conditions = [
        or_(
            and_(
                TaskSchedule.current_revision_id.is_not(None),
                TaskSchedule.next_fire_at.is_not(None),
                TaskSchedule.next_fire_at <= moment,
            ),
            invalid_condition,
        ),
    ]
    # 空指针坏行单独排序，游标各列不得为 NULL。
    order = (
        invalid_condition,
        TaskSchedule.next_fire_at.is_not(None),
        func.coalesce(TaskSchedule.next_fire_at, moment),
        TaskSchedule.tenant_id,
        TaskSchedule.id,
    )
    if after is not None:
        conditions.append(
            tuple_(*order)
            > tuple_(
                literal(after.current_revision_id is None),
                literal(after.next_fire_at is not None),
                literal(after.next_fire_at or moment),
                literal(after.tenant_id),
                literal(after.id),
            )
        )
    return _DUE_SCHEDULE_SELECT.where(*conditions).order_by(*order).limit(limit)


# 领取只改租约，保留列表排序和 ix_task_schedule_owner 的索引键。
_CLAIM_BY_IDS = text("""
    WITH locked AS MATERIALIZED (
        SELECT s.tenant_id, s.id
        FROM task.task_schedule s
        JOIN unnest(CAST(:tenants AS varchar[]), CAST(:ids AS uuid[]),
                    CAST(:revisions AS uuid[]), CAST(:times AS timestamptz[]))
             AS v(tenant_id, id, revision_id, next_fire_at)
          ON s.tenant_id = v.tenant_id AND s.id = v.id
        WHERE s.status = 'ACTIVE' AND NOT s.is_deleted
          AND s.current_revision_id = v.revision_id AND s.next_fire_at = v.next_fire_at
          AND s.next_fire_at <= :moment
          AND (s.fire_lease_until IS NULL OR s.fire_lease_until < statement_timestamp())
        ORDER BY s.tenant_id, s.id
        FOR UPDATE OF s SKIP LOCKED
    )
    UPDATE task.task_schedule s
    SET fire_lease_owner = :token,
        fire_lease_until = clock_timestamp() + make_interval(secs => :lease_sec)
    FROM locked WHERE s.id = locked.id AND s.tenant_id = locked.tenant_id
    RETURNING s.id, s.tenant_id, s.agent_id, s.owner_user_id,
              s.current_revision_id, s.next_fire_at, s.occurrence_count
""")


def _lease_budget_invalid(settings: SharedSettings) -> str | None:
    required = settings.control_http_read_timeout_sec + PLATFORM_SETTINGS_TIMEOUT_SEC + 15.0
    if settings.scheduler_fire_lease_sec < required:
        return (
            f"scheduler_fire_lease_sec {settings.scheduler_fire_lease_sec} "
            f"< required budget {required:g}s "
            "(console+settings timeout plus write-lock margin)"
        )
    return None


NON_TERMINAL_TASK_STATUSES = (
    "QUEUED",
    "RUNNING",
    "WAITING_EXTERNAL",
    "WAITING_HUMAN",
)


class DeadlineSweeper:
    """独立于 Worker 串行执行的 deadline sweep（设计 §3.2.2）。

    被阻塞的 Skill 不阻塞本循环：sweep 只做有界 CAS 与事件写入，投递交给持久
    DeliveryLoop；过期 Child 终态后同事务触发 fan-in，Parent 不会被永久搁置。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: SharedSettings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or SharedSettings()

    async def sweep(self, *, now: datetime | None = None) -> int:
        """按绝对期限收尾过期 Task：候选与 CAS 都用 PG 时钟（`now` 仅测试注入）。"""
        async with self._session_factory() as session:
            moment = now if now is not None else await database_now(session)
            conditions = (
                TaskExecution.status.in_(NON_TERMINAL_TASK_STATUSES),
                TaskExecution.deadline_at < moment,
                TaskExecution.is_deleted.is_(False),
            )
            tasks = list(
                await session.scalars(
                    select(TaskExecution)
                    .where(*conditions)
                    .order_by(TaskExecution.deadline_at, TaskExecution.id)
                    .limit(128)
                )
            )
        affected = 0
        # One root tree per transaction: scans never retain locks across unrelated operations.
        for task in tasks:
            async with self._session_factory() as session, session.begin():
                written = await write_terminal(
                    session,
                    task,
                    TerminalChange(
                        status=TerminalStatus.FAILED,
                        error_code=TASK_DEADLINE_EXCEEDED,
                        error_message="task deadline exceeded",
                    ),
                    moment,
                    conditions=conditions,
                    event_type=TaskEventType.DEADLINE_EXCEEDED,
                )
                if written:
                    affected += 1
                    await settle_child(session, task, moment)
        if affected:
            increment(TASK_DEADLINE_EXCEEDED_METRIC, affected)
        return affected


@dataclass(frozen=True, slots=True)
class DueSchedule:
    """一期扫描的候选：只带锁内复核与锁外准入需要的事实，不持有 Row 对象。"""

    id: uuid.UUID
    tenant_id: str
    agent_id: uuid.UUID
    owner_user_id: uuid.UUID
    current_revision_id: uuid.UUID | None
    next_fire_at: datetime | None
    occurrence_count: int
    lease_token: str = ""
    scope: RevisionDelivery | None = None


@dataclass(frozen=True, slots=True)
class PreparedDue:
    """锁外读取完成、等待批次预检/准入/写事务的一条候选。"""

    due: DueSchedule
    revision: TaskScheduleRevision
    delivery_channel: str | None
    route_active: bool
    settings: PlatformSettings
    policy: SchedulePolicy
    plan: OccurrencePlan


class SchedulerLoop:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        materials: ScheduleMaterialsProtocol,
        settings: SharedSettings | None = None,
        deadline_sweeper: DeadlineSweeper | None = None,
        settings_client: PlatformSettingsClient | None = None,
        leader: LeaderElector | None = None,
        owner: str = "worker",
        fallback_engine: AsyncEngine | None = None,
        wakeup: WakeupListener | None = None,
        notifier: WakeupNotifier | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._materials = materials
        self._settings = settings or SharedSettings()
        lease_error = _lease_budget_invalid(self._settings)
        if lease_error is not None:
            raise ValueError(lease_error)
        self._settings_client: PlatformSettingsClient = settings_client or NullPlatformSettingsClient()
        self._deadline_sweeper = deadline_sweeper or DeadlineSweeper(session_factory, self._settings)
        self._last_sweep_at: datetime | None = None
        self._leader = leader
        self._owner = owner
        self._fallback_engine = fallback_engine
        self._wakeup = wakeup or NullWakeupListener()
        self._notifier = notifier
        #: Per-user write serialization only (never a process-wide DB lock).
        #: Entries are reference-counted for active holders/waiters and removed
        #: when the last one exits, so long-lived Workers retain no history.
        self._owner_write_locks: dict[tuple[str, uuid.UUID], tuple[asyncio.Lock, int]] = {}
        #: Bound concurrent write transactions; lock-outside admissions stay at
        #: scheduler_admission_concurrency while avoiding index/buffer contention.
        self._write_slots = asyncio.Semaphore(2)

    async def run_forever(self) -> None:
        """两个**互相独立**的循环：到期 Schedule 的执行，与 deadline sweep。

        串成一个循环时，一整轮 `run_due`（最多 `scheduler_batch_size` 条 Schedule，每条
        都要取一次设置并解析有效定义）会把 sweep 一直往后推——
        `task_deadline_sweep_interval_sec` 于是不是实际最大延迟，一次慢的外部解析就能让
        它迟到整轮（评审 #15 实测：阻塞 resolver 后 1.2s 仍未 sweep，`_last_sweep_at`
        还是 None）。deadline 是**用户承诺**，不能排在外部调用后面。
        """
        await asyncio.gather(self.run_fire_forever(), self.run_sweep_forever())

    async def run_fire_forever(self) -> None:
        """到期 Schedule 扫描与执行：独立循环（监督器按自己的心跳看停顿）。"""
        while True:
            signal = self._wakeup.arm(Wakeup.SCHEDULE)
            try:
                delay = await self._fire_tick()
            except Exception:
                logger.exception("scheduler_loop_tick_failed")
                record_loop_tick("worker.scheduler.fire", "failed")
                await asyncio.sleep(self._settings.scheduler_poll_interval_sec)
            else:
                record_loop_tick("worker.scheduler.fire", "ok")
                await self._wakeup.wait(delay, signal)

    async def _fire_tick(self) -> float:
        fallback = self._settings.scheduler_poll_interval_sec
        started = time.monotonic()
        nearest: datetime | None
        moment: datetime
        async with self._session_factory() as session:
            moment, nearest, invalid = (await session.execute(_NEXT_SCHEDULE)).one()
        if not invalid:
            if nearest is None:
                return fallback
            if nearest > moment:
                remaining = (nearest - moment).total_seconds() - (time.monotonic() - started)
                return min(fallback, max(0.0, remaining))
        cache: dict[str, PlatformSettings] = {}
        failures: set[str] = set()
        progressed = False
        while await self.run_due(now=moment, settings_cache=cache, settings_failures=failures):
            progressed = True
            record_loop_tick("worker.scheduler.fire", "ok")
        # Refresh the clock after draining. A lost race or locked head must not spin.
        return 0.0 if progressed else fallback

    async def run_sweep_forever(self) -> None:
        """deadline sweep：与到期扫描并列；Redis leader 优先，不可用时 PG 降级（FEAT-11）。"""

        async def tick() -> None:
            try:
                await self.sweep_deadlines_if_due()
            except Exception:
                logger.exception("deadline_sweep_tick_failed")
                record_loop_tick("worker.scheduler.deadline", "failed")
                raise
            else:
                record_loop_tick("worker.scheduler.deadline", "ok")

        await run_maintenance_loop(
            loop_name="worker.scheduler.deadline",
            owner=self._owner,
            interval_sec=self._settings.scheduler_poll_interval_sec,
            work=tick,
            leader=self._leader,
            fallback_engine=self._fallback_engine,
        )

    async def _pg_clock(self) -> datetime:
        """PG 服务端时钟：Schedule 触发、misfire 宽限与 Task 期限冻结的裁决时钟（B-235）。"""
        async with self._session_factory() as session:
            return await database_now(session)

    async def sweep_deadlines_if_due(self, *, now: datetime | None = None) -> int:
        """按独立节拍执行 sweep：与 Skill 串行执行解耦，被阻塞的 Skill 不拖住它。

        节拍与 sweep 时刻都取 PG 时钟（`now` 仅测试注入）：sweep 的期限判定不能被本机
        墙钟偏差提前或推迟。
        """
        moment = now if now is not None else await self._pg_clock()
        interval = timedelta(seconds=self._settings.task_deadline_sweep_interval_sec)
        if self._last_sweep_at is not None and moment - self._last_sweep_at < interval:
            return 0
        self._last_sweep_at = moment
        return await self._deadline_sweeper.sweep(now=moment)

    async def run_due(
        self,
        *,
        now: datetime | None = None,
        settings_cache: dict[str, PlatformSettings] | None = None,
        settings_failures: set[str] | None = None,
    ) -> int:
        """按空闲许可扫描，只有实际推进或已隔离的候选才触发继续清积压。"""
        moment = now if now is not None else await self._pg_clock()
        cache = settings_cache if settings_cache is not None else {}
        failed = settings_failures if settings_failures is not None else set()
        batch_limit = self._settings.scheduler_batch_size
        concurrency = max(1, self._settings.scheduler_admission_concurrency)
        processed = 0
        after: DueSchedule | None = None
        while processed < batch_limit:
            limit = min(concurrency, batch_limit - processed)
            batch = await self._scan_due_schedules(moment, limit=limit, after=after)
            if not batch:
                break
            after = batch[-1]
            items, failures, invalid = await self._prepare_batch(batch, moment, cache, failed)
            processed += invalid
            async with self._session_factory() as session, session.begin():
                precheck = await self._precheck_prepared(items, session=session)
                if failures:
                    isolated = await self._claim_due_candidates(failures, moment, session=session)
                    processed += len(isolated)
                claimed = await self._claim_required(items, precheck, moment, session=session)
            if claimed:
                results = await asyncio.gather(
                    *(self._try_process(item, moment, precheck.get(item.due.id)) for item in claimed)
                )
                processed += sum(advanced for advanced, _ in results)
                if any(created for _, created in results):
                    await publish_wakeup(self._notifier, Wakeup.CLAIM)
            mark_loop_progress("worker.scheduler.fire")
            if len(batch) < limit:
                break
        return processed

    async def _prepare_batch(
        self,
        batch: list[DueSchedule],
        moment: datetime,
        cache: dict[str, PlatformSettings],
        failed: set[str],
    ) -> tuple[list[PreparedDue], list[DueSchedule], int]:
        # 扫描事务已结束。每批候选数受准入并发上限约束。
        async def load(tenant_id: str) -> None:
            try:
                cache[tenant_id] = await self._task_settings(tenant_id)
            except Exception as exc:
                failed.add(tenant_id)
                logger.warning(
                    "schedule_settings_load_failed",
                    extra=structured_log_fields(tenant_id=tenant_id, error_type=type(exc).__name__),
                )

        needed = dict.fromkeys(
            d.tenant_id
            for d in batch
            if d.scope is not None and d.tenant_id not in cache and d.tenant_id not in failed
        )
        if len(needed) == 1:
            await load(next(iter(needed)))
        elif needed:
            await asyncio.gather(*(load(tenant) for tenant in needed))
        invalid = 0
        items: list[PreparedDue] = []
        failures: list[DueSchedule] = []
        for due in batch:
            if due.scope is not None and due.tenant_id in failed:
                failures.append(due)
                continue
            try:
                prepared = await self._prepare(due, moment, cache)
                if isinstance(prepared, str):
                    invalid += await self._flag_invalid_schedule(due, prepared, moment)
                else:
                    items.append(prepared)
            except Exception as exc:
                logger.warning(
                    "schedule_prepare_failed",
                    extra=structured_log_fields(
                        schedule_id=str(due.id), tenant_id=due.tenant_id, error_type=type(exc).__name__
                    ),
                )
                failures.append(due)
        return items, failures, invalid

    async def _try_process(
        self, item: PreparedDue, moment: datetime, skip: SkipReason | None,
    ) -> tuple[bool, bool]:
        try:
            outcome = await self._process_prepared(item, moment, precheck_skip=skip)
            return outcome is not None, outcome is not None and outcome.execution_id is not None
        except Exception:
            logger.exception(
                "schedule_trigger_failed",
                extra=structured_log_fields(schedule_id=str(item.due.id), tenant_id=item.due.tenant_id),
            )
            return bool(item.due.lease_token), False

    async def run_once(self, *, now: datetime | None = None) -> uuid.UUID | None:
        """处理一条到期 Schedule；返回本次新建的根 Execution id（无执行返回 None）。"""
        moment = now if now is not None else await self._pg_clock()
        scanned = await self._scan_due_schedules(moment, limit=1)
        if not scanned:
            return None
        prepared = await self._prepare(scanned[0], moment, {})
        if isinstance(prepared, str):
            await self._flag_invalid_schedule(scanned[0], prepared, moment)
            return None
        async with self._session_factory() as session, session.begin():
            precheck = await self._precheck_prepared([prepared], session=session)
            claimed = await self._claim_required([prepared], precheck, moment, session=session)
        if not claimed:
            return None
        prepared = claimed[0]
        outcome = await self._process_prepared(prepared, moment, precheck_skip=precheck.get(prepared.due.id))
        if outcome is not None and outcome.execution_id is not None:
            await publish_wakeup(self._notifier, Wakeup.CLAIM)
            return outcome.execution_id
        return None

    # ----------------------------------------------------------------- 锁外的读与准入

    def _batch_token(self) -> str:
        # 128 位随机批次标识编码后占 22 字符，为分隔符预留一位。
        return f"{self._owner[:105]}:{secrets.token_urlsafe(16)}"

    async def _scan_due_schedules(
        self,
        moment: datetime,
        *,
        limit: int,
        after: DueSchedule | None = None,
    ) -> list[DueSchedule]:
        """只读扫描到期正常行（同查 Revision/冻结路由）与空 revision 坏行，不写 lease。"""
        if limit <= 0:
            return []
        async with self._session_factory() as session:
            # 只读单语句不需要显式 BEGIN/COMMIT，写入仍使用独立事务。
            await session.connection(execution_options={"isolation_level": "AUTOCOMMIT"})
            rows = (await session.execute(_scan_statement(moment, limit=limit, after=after))).all()
        return [
            DueSchedule(
                id=schedule.id,
                tenant_id=schedule.tenant_id,
                agent_id=schedule.agent_id,
                owner_user_id=schedule.owner_user_id,
                current_revision_id=schedule.current_revision_id,
                next_fire_at=schedule.next_fire_at,
                occurrence_count=schedule.occurrence_count,
                scope=(
                    RevisionDelivery(
                        revision=schedule.TaskScheduleRevision,
                        delivery_channel=schedule.channel or None,
                        route_active=schedule.channel is not None,
                    )
                    if schedule.TaskScheduleRevision is not None
                    else None
                ),
            )
            for schedule in rows
        ]

    async def _claim_due_candidates(
        self,
        candidates: list[DueSchedule],
        moment: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> list[DueSchedule]:
        """CAS 批量领取已准备的候选 lease，不匹配/已被抢的候选直接丢弃。"""
        if not candidates:
            return []
        if session is None:
            async with self._session_factory() as own, own.begin():
                return await self._claim_due_candidates(candidates, moment, session=own)
        token = self._batch_token()
        rows = await session.execute(_CLAIM_BY_IDS, {
            "moment": moment, "token": token, "lease_sec": self._settings.scheduler_fire_lease_sec,
            "tenants": [item.tenant_id for item in candidates],
            "ids": [item.id for item in candidates],
            "revisions": [item.current_revision_id for item in candidates],
            "times": [item.next_fire_at for item in candidates],
        })
        return [
            DueSchedule(row.id, row.tenant_id, row.agent_id, row.owner_user_id,
                        row.current_revision_id, row.next_fire_at, row.occurrence_count, token)
            for row in rows
        ]

    @staticmethod
    def _needs_lease(prepared: PreparedDue, precheck_skip: SkipReason | None) -> bool:
        if prepared.plan.fire_entry is None:
            return False
        if (
            delivery_error_for_revision(
                prepared.revision,
                delivery_channel=prepared.delivery_channel,
                route_active=prepared.route_active,
            )
            is not None
        ):
            return False
        return precheck_skip is None

    async def _claim_required(
        self,
        prepared_items: list[PreparedDue],
        precheck: dict[uuid.UUID, SkipReason | None],
        moment: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> list[PreparedDue]:
        """只为需要外部准入的候选批量 CAS 领取 lease；其余无租约直接推进。"""
        to_claim = [item for item in prepared_items if self._needs_lease(item, precheck.get(item.due.id))]
        if not to_claim:
            return prepared_items
        claimed = await self._claim_due_candidates([item.due for item in to_claim], moment, session=session)
        by_id = {item.id: item for item in claimed}
        result: list[PreparedDue] = []
        for item in prepared_items:
            if self._needs_lease(item, precheck.get(item.due.id)):
                due = by_id.get(item.due.id)
                if due is not None:
                    result.append(replace(item, due=due))
            else:
                result.append(item)
        return result

    async def _task_settings(self, tenant_id: str) -> PlatformSettings:
        """任务默认的唯一来源：该租户当前平台设置（源不可读即明确失败，RULE-06）。"""
        snapshot = await self._settings_client.fetch_snapshot(tenant_id=tenant_id)
        return resolve_platform_settings(snapshot, batch_platform_limit=self._settings.batch_platform_limit)

    async def _admit(
        self,
        due: DueSchedule,
        revision: TaskScheduleRevision,
        *,
        deadline_at: datetime,
        scheduled_at: datetime | None,
        settings: PlatformSettings,
        delivery_channel: str | None,
    ) -> AdmissionOutcome:
        """锁外的一次性准入；ONCE 的有界重试只发生在这一次调用内。"""
        try:
            request = admission_request_from_revision(
                revision,
                tenant_id=due.tenant_id,
                agent_id=due.agent_id,
                actor_user_id=due.owner_user_id,
                deadline_at=deadline_at,
                scheduled_at=scheduled_at,
                workday_calendar=settings.locale.workday_calendar,
                delivery_channel=delivery_channel,
            )
        except AdmissionRejected as exc:
            return AdmissionOutcome(error=exc.error)
        service = ScheduleAdmissionService(self._materials, settings=settings)
        return await service.admit(request, retry_transient_once=revision.recurrence_kind == "ONCE")

    def _plan(
        self,
        due: DueSchedule,
        revision: TaskScheduleRevision,
        moment: datetime,
        grace_sec: int,
        policy: SchedulePolicy,
        workday_calendar: str,
    ) -> OccurrencePlan | None:
        """纯计算本次 occurrence（触发/错过/终态）；DST gap 以计划内的 `dst_events` 一起给出。"""
        rule = build_rule(
            kind=revision.recurrence_kind,
            timezone=revision.timezone,
            cron=revision.cron_expr,
            run_at=revision.run_at,
        )
        plan = plan_occurrence(
            rule=rule,
            policy=policy,
            next_fire_at=due.next_fire_at,
            now=moment,
            grace_sec=grace_sec,
            occurrence_count=due.occurrence_count,
            workday_calendar=workday_calendar,
        )
        return None if plan.is_idle else plan

    @staticmethod
    def _policy(revision: TaskScheduleRevision) -> SchedulePolicy:
        return SchedulePolicy.model_validate(revision.schedule_policy or {})

    # ----------------------------------------------------------------- 本次 occurrence

    async def _prepare(
        self,
        due: DueSchedule,
        moment: datetime,
        settings_cache: dict[str, PlatformSettings],
    ) -> PreparedDue | str:
        """从扫描结果读取 Revision 和冻结路由，计算本次 OccurrencePlan。"""
        scope = due.scope
        if due.current_revision_id is None or scope is None:
            return "REVISION_MISSING"
        revision = scope.revision
        settings = settings_cache.get(due.tenant_id)
        if settings is None:
            settings = await self._task_settings(due.tenant_id)
            settings_cache[due.tenant_id] = settings
        try:
            policy = self._policy(revision)
            plan = self._plan(
                due,
                revision,
                moment,
                settings.task.misfire_grace_sec,
                policy,
                settings.locale.workday_calendar,
            )
        except ValueError as exc:
            logger.warning(
                "schedule_invalid_recurrence",
                extra=structured_log_fields(
                    tenant_id=due.tenant_id,
                    schedule_id=str(due.id),
                    revision_id=str(revision.id),
                    reason=type(exc).__name__,
                ),
            )
            increment(SCHEDULE_TIMEZONE_ERROR_METRIC)
            return "RECURRENCE_INVALID"
        if plan is None:
            return "RECURRENCE_INVALID"
        return PreparedDue(
            due=due,
            revision=revision,
            delivery_channel=scope.delivery_channel,
            route_active=scope.route_active,
            settings=settings,
            policy=policy,
            plan=plan,
        )

    async def _precheck_prepared(
        self,
        prepared_list: list[PreparedDue],
        *,
        session: AsyncSession | None = None,
    ) -> dict[uuid.UUID, SkipReason | None]:
        """每批只读预检一次；没有到期 FIRE 或路由已无效的条目无需进入批次。"""
        candidates: list[PrecheckCandidate] = []
        for prepared in prepared_list:
            fire_entry = prepared.plan.fire_entry
            if fire_entry is None:
                continue
            delivery_error = delivery_error_for_revision(
                prepared.revision,
                delivery_channel=prepared.delivery_channel,
                route_active=prepared.route_active,
            )
            if delivery_error is not None:
                continue
            candidates.append(
                PrecheckCandidate(
                    schedule_id=prepared.due.id,
                    tenant_id=prepared.due.tenant_id,
                    owner_user_id=prepared.due.owner_user_id,
                    timezone=prepared.revision.timezone,
                    scheduled_at=fire_entry.scheduled_at,
                    mode=prepared.revision.mode,
                    concurrency_policy=prepared.policy.concurrency_policy,
                    quota=ScheduleQuota.from_settings(prepared.settings),
                )
            )
        if not candidates:
            return {}
        if session is not None:
            return await precheck_fire_batch(session, candidates)
        async with self._session_factory() as session:
            return await precheck_fire_batch(session, candidates)

    @asynccontextmanager
    async def _owner_write_guard(self, tenant_id: str, owner_user_id: uuid.UUID) -> AsyncIterator[None]:
        key = (tenant_id, owner_user_id)
        entry = self._owner_write_locks.get(key)
        if entry is None:
            lock, refs = asyncio.Lock(), 1
        else:
            lock, refs = entry
            refs += 1
        self._owner_write_locks[key] = (lock, refs)
        try:
            async with lock:
                yield
        finally:
            current = self._owner_write_locks.get(key)
            if current is not None:
                current_lock, current_refs = current
                if current_refs <= 1:
                    self._owner_write_locks.pop(key, None)
                else:
                    self._owner_write_locks[key] = (current_lock, current_refs - 1)

    async def _write_prepared(
        self,
        prepared: PreparedDue,
        moment: datetime,
        *,
        admission: AdmissionOutcome | None,
        deadline_at: datetime | None,
        precheck_reason: SkipReason | None,
    ) -> FireOutcome | None:
        due = prepared.due
        async with self._owner_write_guard(due.tenant_id, due.owner_user_id), self._write_slots:
            try:
                async with self._session_factory() as session, session.begin():
                    return await write_fire(
                        session,
                        schedule_id=due.id,
                        tenant_id=due.tenant_id,
                        revision=prepared.revision,
                        expected_next_fire_at=due.next_fire_at,
                        policy=prepared.policy,
                        plan=prepared.plan,
                        now=moment,
                        admission=admission,
                        quota=ScheduleQuota.from_settings(prepared.settings),
                        task_defaults=prepared.settings.task,
                        workday_calendar=prepared.settings.locale.workday_calendar,
                        deadline_at=deadline_at,
                        lease_token=due.lease_token,
                        precheck_reason=precheck_reason,
                        lease_sec=self._settings.scheduler_fire_lease_sec,
                        claim_token=(
                            self._batch_token()
                            if precheck_reason is not None and not due.lease_token
                            else None
                        ),
                    )
            except FireConflict:
                await resolve_fire_conflict(
                    self._session_factory,
                    tenant_id=due.tenant_id,
                    schedule_id=due.id,
                    revision_id=prepared.revision.id,
                    expected_next_fire_at=due.next_fire_at,
                    lease_token=due.lease_token,
                    now=moment,
                )
                return None

    async def _process_prepared(
        self,
        prepared: PreparedDue,
        moment: datetime,
        *,
        precheck_skip: SkipReason | None = None,
    ) -> FireOutcome | None:
        started = time.monotonic()
        entry = prepared.plan.fire_entry
        deadline = None
        admission = None
        if entry is None:
            precheck_skip = None
        else:
            deadline = moment + timedelta(hours=prepared.settings.task.default_deadline_hours)
            error = delivery_error_for_revision(
                prepared.revision, delivery_channel=prepared.delivery_channel,
                route_active=prepared.route_active,
            )
            if error is not None:
                admission, precheck_skip = AdmissionOutcome(error=error), None
        # A precheck may be overturned only once, after the authoritative transaction took the lease.
        while True:
            if deadline is not None and entry is not None and admission is None and precheck_skip is None:
                admission = await self._admit(
                    prepared.due, prepared.revision, deadline_at=deadline, scheduled_at=entry.scheduled_at,
                    settings=prepared.settings,
                    delivery_channel=prepared.delivery_channel if prepared.route_active else None,
                )
            outcome = await self._write_prepared(
                prepared, moment, admission=admission, deadline_at=deadline, precheck_reason=precheck_skip,
            )
            if outcome is None:
                return None
            if outcome.result != PRECHECK_RACED_ALLOW:
                break
            if precheck_skip is None:
                raise RuntimeError("unexpected repeated precheck reversal")
            precheck_skip = None
            if outcome.claimed_lease_token:
                due = replace(prepared.due, lease_token=outcome.claimed_lease_token)
                prepared = replace(prepared, due=due)
        if entry is not None:
            self._record_admission(outcome, admission, precheck_skip, started)
        if outcome.result in (WRITE_FIRE_SUPERSEDED, WRITE_FIRE_LEASE_LOST):
            return None
        self._record(outcome, prepared.plan, moment)
        return outcome

    @staticmethod
    def _record_admission(
        outcome: FireOutcome, admission: AdmissionOutcome | None, skip: SkipReason | None, started: float,
    ) -> None:
        if outcome.result == WRITE_FIRE_SUPERSEDED:
            status = "superseded"
        elif outcome.result == WRITE_FIRE_LEASE_LOST:
            status = "lease_lost"
        elif admission is not None and not admission.accepted:
            error = admission.error
            status = "failed_permanent" if error is not None and error.permanent else "failed_transient"
        elif skip is not None:
            status = "skipped_precheck"
        else:
            status = "ok"
        record_label(SCHEDULE_ADMISSION_METRIC, "status", status)
        record_latency(SCHEDULE_ADMISSION_DURATION_SECONDS, time.monotonic() - started)

    async def _flag_invalid_schedule(self, due: DueSchedule, reason: str, moment: datetime) -> bool:
        """Only quarantine the unleased revision seen in the scan. Skip busy rows."""
        async with self._session_factory() as session, session.begin():
            schedule = await session.scalar(
                select(TaskSchedule).where(
                    *_SCANNABLE,
                    TaskSchedule.id == due.id, TaskSchedule.tenant_id == due.tenant_id,
                    TaskSchedule.current_revision_id == due.current_revision_id,
                    TaskSchedule.next_fire_at == due.next_fire_at,
                ).with_for_update(skip_locked=True)
            )
            if schedule is None:
                return False
            schedule.status = ScheduleStatus.NEEDS_ATTENTION.value
            schedule.attention_reason = reason[:64]
            schedule.attention_since = moment
            schedule.next_fire_at = None
            schedule.fire_lease_owner = None
            schedule.fire_lease_until = None
            schedule.update_time = moment
            await append_events(
                session,
                [
                    TaskEventSeed(
                        tenant_id=due.tenant_id,
                        entity_type=EntityType.SCHEDULE,
                        entity_id=due.id,
                        event_type=TaskEventType.NEEDS_ATTENTION,
                        payload={"reason": reason},
                        occurred_at=moment,
                    )
                ],
            )
        record_label(SCHEDULE_INVALID_STATE_METRIC, "reason", reason)
        logger.warning(
            "schedule_invalid_state",
            extra=structured_log_fields(
                tenant_id=due.tenant_id,
                schedule_id=str(due.id),
                reason=reason,
            ),
        )

        return True

    @staticmethod
    def _record(outcome: FireOutcome, plan: OccurrencePlan, moment: datetime) -> None:
        if plan.entries:
            latest = max(item.scheduled_at for item in plan.entries)
            record_gauge(SCHEDULE_DUE_LAG_SECONDS_METRIC, max(0.0, (moment - latest).total_seconds()))
        for written in outcome.fires:
            record_outcome(SCHEDULED_FIRE_METRIC, str(written.status))
            if written.status is FireStatus.SKIPPED and written.skip_reason is SkipReason.MISFIRE:
                increment(SCHEDULED_MISFIRE_METRIC)
            if written.skip_reason is not None:
                record_label(SCHEDULE_FIRE_SKIPPED_METRIC, "reason", str(written.skip_reason))
            if written.status is FireStatus.EXECUTION_CREATED:
                increment(SCHEDULE_FIRE_CREATED_METRIC)
            if written.admission_error_code is not None:
                record_label(
                    SCHEDULE_ADMISSION_FAILED_METRIC,
                    "reason",
                    written.admission_error_code,
                )
