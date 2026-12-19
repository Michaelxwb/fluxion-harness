"""Scheduler：短事务选 due、锁外准入、锁内 CAS 写 Fire/Execution/进度（design §3.2.9）。

一轮 `run_due` 的形状固定：

1. **短事务**按 `(next_fire_at, tenant_id)` 选出到期的 ACTIVE Schedule，只拿 id/身份/指针，
   事务结束即释放锁；
2. 读当前 Revision，用 `recurrence` 纯计算本次 occurrence（先判 DST gap，再判 misfire）；
3. **事务外**取平台设置并做 Admission（`resolve-definition` 类的网络调用）；
4. **短事务**里 `SELECT ... FOR UPDATE` 复核 `status/current_revision_id/next_fire_at`（CAS），
   再交给 `scheduler.fire.write_fire` 写唯一 Fire、冻结 Execution 并推进进度。

锁外准入是硬约束：解析/授权/凭据是网络调用，持行锁做它们会把同一 Schedule 的生命周期动作
（暂停/取消/更新）钉在网络上。竞态里暂停/更新/取消赢 ⇒ 本轮的准入结果作废，不写半条事实。

单条失败只记日志并继续下一条：一个租户的解析故障不得让别的租户饿死（design §3.5.11 公平性）。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from muad_common import SharedSettings
from muad_common.leader_election import LeaderElector
from muad_contracts import (
    FireStatus,
    SchedulePolicy,
    ScheduleStatus,
    SkipReason,
    TerminalStatus,
)
from muad_contracts.platform_settings import PlatformSettings
from muad_logging import get_logger
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ..application.batch_fanin import settle_child
from ..application.platform_settings import resolve_platform_settings
from ..application.ports import NullPlatformSettingsClient, PlatformSettingsClient
from ..application.schedule_admission import (
    AdmissionOutcome,
    AdmissionRejected,
    RevisionDelivery,
    ScheduleAdmissionService,
    admission_request_from_revision,
    delivery_error_for_revision,
    load_revision_deliveries,
    load_revision_delivery,
)
from ..application.schedule_quota import (
    PrecheckCandidate,
    ScheduleQuota,
    precheck_fire_batch,
)
from ..application.task_events import EntityType, TaskEventSeed, TaskEventType, append_events
from ..application.terminal_tasks import TerminalChange, write_terminal
from ..infrastructure.db_clock import database_now
from ..infrastructure.models.task import TaskExecution, TaskSchedule, TaskScheduleRevision
from ..infrastructure.platform_settings_client import PLATFORM_SETTINGS_TIMEOUT_SEC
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
_CLAIM_TAIL = """
    UPDATE task.task_schedule s
    SET fire_lease_owner = :token,
        fire_lease_until = statement_timestamp()
            + (CAST(:lease_sec AS bigint) * interval '1 second'),
        update_time = statement_timestamp()
    FROM candidates c
    WHERE s.id = c.id
    RETURNING s.id, s.tenant_id, s.agent_id, s.owner_user_id,
              s.current_revision_id, s.next_fire_at, s.occurrence_count
"""
_CLAIM_DUE_SQL = text(
    """
    WITH due AS (
        SELECT id
        FROM task.task_schedule
        WHERE status = 'ACTIVE'
          AND is_deleted = false
          AND current_revision_id IS NOT NULL
          AND next_fire_at IS NOT NULL
          AND next_fire_at <= :moment
          AND (fire_lease_until IS NULL OR fire_lease_until < statement_timestamp())
        ORDER BY next_fire_at ASC, tenant_id ASC, id ASC
        FOR UPDATE SKIP LOCKED
        LIMIT :limit
    ),
    invalid AS (
        SELECT id
        FROM task.task_schedule
        WHERE status = 'ACTIVE'
          AND is_deleted = false
          AND current_revision_id IS NULL
          AND (fire_lease_until IS NULL OR fire_lease_until < statement_timestamp())
        ORDER BY next_fire_at ASC NULLS FIRST, tenant_id ASC, id ASC
        FOR UPDATE SKIP LOCKED
        LIMIT GREATEST(:limit - (SELECT count(*) FROM due), 0)
    ),
    candidates AS (
        SELECT id FROM due
        UNION ALL
        SELECT id FROM invalid
    )
    UPDATE task.task_schedule s
    SET fire_lease_owner = :token,
        fire_lease_until = statement_timestamp()
            + (CAST(:lease_sec AS bigint) * interval '1 second'),
        update_time = statement_timestamp()
    FROM candidates c
    WHERE s.id = c.id
    RETURNING s.id, s.tenant_id, s.agent_id, s.owner_user_id,
              s.current_revision_id, s.next_fire_at, s.occurrence_count
    """
)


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
        #: Per-user write serialization only (never a process-wide DB lock).
        #: Entries are reference-counted for active holders/waiters and removed
        #: when the last one exits, so long-lived Workers retain no history.
        self._owner_write_locks: dict[tuple[str, uuid.UUID], tuple[asyncio.Lock, int]] = {}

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
            try:
                moment = await self._pg_clock()
                settings_cache: dict[str, PlatformSettings] = {}
                settings_failures: set[str] = set()
                while True:
                    processed = await self.run_due(
                        now=moment,
                        settings_cache=settings_cache,
                        settings_failures=settings_failures,
                    )
                    if processed == 0:
                        break
                    # 同一 moment 继续清积压；每批仍是独立短事务，不长时间占用。
                    record_loop_tick("worker.scheduler.fire", "ok")
            except Exception:
                logger.exception("scheduler_loop_tick_failed")
                record_loop_tick("worker.scheduler.fire", "failed")
            else:
                record_loop_tick("worker.scheduler.fire", "ok")
            await asyncio.sleep(self._settings.scheduler_poll_interval_sec)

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
        """一轮内有界并行处理到期 Schedule（上限 `scheduler_batch_size`），返回本轮领取数。

        每批领取量 `min(scheduler_batch_size, scheduler_admission_concurrency)`，且只补当前
        空闲许可；领取即开始处理，不让已领取任务排队耗租约。单条失败只记日志，不影响同批。
        """
        moment = now if now is not None else await self._pg_clock()
        cache = settings_cache if settings_cache is not None else {}
        failed_tenants = settings_failures if settings_failures is not None else set()
        batch_limit = self._settings.scheduler_batch_size
        concurrency = max(1, self._settings.scheduler_admission_concurrency)
        claimed_total = 0
        pending: set[asyncio.Task[Any]] = set()

        async def process_one(
            prepared: PreparedDue, precheck_skip: SkipReason | None
        ) -> None:
            try:
                await self._process_prepared(
                    prepared, moment, precheck_skip=precheck_skip
                )
            except Exception:
                logger.exception(
                    "schedule_trigger_failed",
                    extra=structured_log_fields(
                        schedule_id=str(prepared.due.id),
                        tenant_id=prepared.due.tenant_id,
                    ),
                )

        while claimed_total < batch_limit:
            free = min(concurrency - len(pending), batch_limit - claimed_total)
            if free <= 0:
                _done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                continue
            batch = await self._claim_due_schedules(moment, limit=free)
            if not batch:
                if pending:
                    await asyncio.gather(*pending)
                break
            needed_tenants = list(
                dict.fromkeys(
                    item.tenant_id
                    for item in batch
                    if item.tenant_id not in cache
                    and item.tenant_id not in failed_tenants
                )
            )
            if needed_tenants:
                if len(needed_tenants) == 1:
                    tenant_id = needed_tenants[0]
                    try:
                        cache[tenant_id] = await self._task_settings(tenant_id)
                    except Exception as exc:  # noqa: BLE001 - isolate tenant failures
                        failed_tenants.add(tenant_id)
                        logger.warning(
                            "schedule_settings_load_failed",
                            extra=structured_log_fields(
                                tenant_id=tenant_id,
                                error_type=type(exc).__name__,
                            ),
                        )
                else:
                    settings_sem = asyncio.Semaphore(concurrency)

                    async def load_settings(
                        tenant_id: str,
                    ) -> tuple[str, PlatformSettings | None, Exception | None]:
                        async with settings_sem:
                            try:
                                return tenant_id, await self._task_settings(tenant_id), None
                            except Exception as exc:  # noqa: BLE001 - isolate tenant failures
                                return tenant_id, None, exc

                    loaded_settings = await asyncio.gather(
                        *(load_settings(tenant_id) for tenant_id in needed_tenants)
                    )
                    for tenant_id, settings_value, error in loaded_settings:
                        if settings_value is not None:
                            cache[tenant_id] = settings_value
                        elif error is not None:
                            failed_tenants.add(tenant_id)
                            logger.warning(
                                "schedule_settings_load_failed",
                                extra=structured_log_fields(
                                    tenant_id=tenant_id,
                                    error_type=type(error).__name__,
                                ),
                            )
            items = [
                (due.tenant_id, due.id, due.current_revision_id)
                for due in batch
                if due.current_revision_id is not None
            ]
            async with self._session_factory() as session:
                revisions = (
                    await load_revision_deliveries(session, items=items)
                    if items
                    else {}
                )

                async def prepare_one(
                    due: DueSchedule,
                    batch_revisions: dict[tuple[str, uuid.UUID, uuid.UUID], RevisionDelivery] = revisions,
                ) -> tuple[PreparedDue | None, SkipReason | None]:
                    if due.tenant_id in failed_tenants:
                        return None, None
                    try:
                        prepared = await self._prepare(
                            due, moment, cache, revisions=batch_revisions
                        )
                        return prepared, None
                    except Exception as exc:
                        logger.warning(
                            "schedule_prepare_failed",
                            extra=structured_log_fields(
                                schedule_id=str(due.id),
                                tenant_id=due.tenant_id,
                                error_type=type(exc).__name__,
                            ),
                        )
                        return None, None

                if len(batch) == 1:
                    prepared_one, _error = await prepare_one(batch[0])
                    prepared_items = [prepared_one] if prepared_one is not None else []
                else:
                    prepared_batch = await asyncio.gather(
                        *(prepare_one(due) for due in batch)
                    )
                    prepared_items = [
                        item for item, _error in prepared_batch if item is not None
                    ]
                precheck = await self._precheck_prepared(
                    prepared_items, session=session
                )
            if len(prepared_items) == 1 and not pending:
                await process_one(
                    prepared_items[0], precheck.get(prepared_items[0].due.id)
                )
            else:
                for prepared in prepared_items:
                    pending.add(
                        asyncio.create_task(
                            process_one(prepared, precheck.get(prepared.due.id))
                        )
                    )
            claimed_total += len(batch)
            if len(batch) < free:
                # This claim exhausted the currently available due rows; do not
                # spend another empty claim transaction in the same tick.
                break
        if pending:
            await asyncio.gather(*pending)
        return claimed_total

    async def run_once(self, *, now: datetime | None = None) -> uuid.UUID | None:
        """处理一条到期 Schedule；返回本次新建的根 Execution id（无执行返回 None）。"""
        moment = now if now is not None else await self._pg_clock()
        claimed = await self._claim_due_schedules(moment, limit=1)
        if not claimed:
            return None
        prepared = await self._prepare(claimed[0], moment, {})
        if prepared is None:
            return None
        precheck = await self._precheck_prepared([prepared])
        return await self._process_prepared(
            prepared, moment, precheck_skip=precheck.get(prepared.due.id)
        )

    # ----------------------------------------------------------------- 锁外的读与准入

    def _batch_token(self) -> str:
        token = f"{self._owner[:96]}:{uuid.uuid4().hex}"
        if len(token) > 128:  # pragma: no cover - owner slice keeps it bounded
            raise ValueError("schedule fire lease token exceeds 128 chars")
        return token

    async def _claim_due_schedules(
        self, moment: datetime, *, limit: int
    ) -> list[DueSchedule]:
        """按拆分 SQL 批量领取：到期正常行与空 revision 坏行分开，避免坏行索引拖累正常路径。"""
        if limit <= 0:
            return []
        token = self._batch_token()
        params = {
            "moment": moment,
            "limit": limit,
            "token": token,
            "lease_sec": self._settings.scheduler_fire_lease_sec,
        }
        async with self._session_factory() as session, session.begin():
            rows = list((await session.execute(_CLAIM_DUE_SQL, params)).all())
        return [
            DueSchedule(
                id=row.id,
                tenant_id=row.tenant_id,
                agent_id=row.agent_id,
                owner_user_id=row.owner_user_id,
                current_revision_id=row.current_revision_id,
                next_fire_at=row.next_fire_at,
                occurrence_count=row.occurrence_count,
                lease_token=token,
            )
            for row in rows
        ]

    async def _revision(self, due: DueSchedule) -> RevisionDelivery | None:
        if due.current_revision_id is None:
            return None
        async with self._session_factory() as session:
            return await load_revision_delivery(
                session,
                tenant_id=due.tenant_id,
                schedule_id=due.id,
                revision_id=due.current_revision_id,
            )

    async def _revisions(
        self, batch: list[DueSchedule]
    ) -> dict[tuple[str, uuid.UUID, uuid.UUID], RevisionDelivery]:
        items = [
            (due.tenant_id, due.id, due.current_revision_id)
            for due in batch
            if due.current_revision_id is not None
        ]
        if not items:
            return {}
        async with self._session_factory() as session:
            return await load_revision_deliveries(session, items=items)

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
        return await service.admit(
            request, retry_transient_once=revision.recurrence_kind == "ONCE"
        )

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
        *,
        revisions: dict[tuple[str, uuid.UUID, uuid.UUID], RevisionDelivery] | None = None,
    ) -> PreparedDue | None:
        """锁外读取 Revision（含冻结路由渠道）、设置与本次 OccurrencePlan。"""
        if due.current_revision_id is None:
            await self._flag_invalid_schedule(due, "REVISION_MISSING", moment)
            return None
        if revisions is not None:
            scope = revisions.get((due.tenant_id, due.id, due.current_revision_id))
        else:
            scope = await self._revision(due)
        if scope is None:
            await self._flag_invalid_schedule(due, "REVISION_MISSING", moment)
            return None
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
            await self._flag_invalid_schedule(due, "RECURRENCE_INVALID", moment)
            return None
        if plan is None:
            await self._flag_invalid_schedule(due, "RECURRENCE_INVALID", moment)
            return None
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
    async def _owner_write_guard(
        self, tenant_id: str, owner_user_id: uuid.UUID
    ) -> AsyncIterator[None]:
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
        async with self._owner_write_guard(due.tenant_id, due.owner_user_id):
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
    ) -> uuid.UUID | None:
        started = time.monotonic()
        due = prepared.due
        revision = prepared.revision
        settings = prepared.settings
        plan = prepared.plan
        fire_entry = plan.fire_entry
        admission: AdmissionOutcome | None = None
        deadline_at: datetime | None = None
        precheck_used = False
        delivery_error = None
        if fire_entry is not None:
            deadline_at = moment + timedelta(hours=settings.task.default_deadline_hours)
            delivery_error = delivery_error_for_revision(
                revision,
                delivery_channel=prepared.delivery_channel,
                route_active=prepared.route_active,
            )
            if delivery_error is not None:
                admission = AdmissionOutcome(error=delivery_error)
                precheck_skip = None
            elif precheck_skip is not None:
                precheck_used = True
            else:
                admission = await self._admit(
                    due,
                    revision,
                    deadline_at=deadline_at,
                    scheduled_at=fire_entry.scheduled_at,
                    settings=settings,
                    delivery_channel=(
                        prepared.delivery_channel if prepared.route_active else None
                    ),
                )
        outcome = await self._write_prepared(
            prepared,
            moment,
            admission=admission,
            deadline_at=deadline_at,
            precheck_reason=precheck_skip if precheck_used else None,
        )
        if (
            precheck_used
            and outcome is not None
            and outcome.result == PRECHECK_RACED_ALLOW
        ):
            # 同一 claim/lease 下重新做正式准入，再进入权威写事务。
            precheck_used = False
            assert fire_entry is not None and deadline_at is not None
            admission = await self._admit(
                due,
                revision,
                deadline_at=deadline_at,
                scheduled_at=fire_entry.scheduled_at,
                settings=settings,
                delivery_channel=(
                    prepared.delivery_channel if prepared.route_active else None
                ),
            )
            outcome = await self._write_prepared(
                prepared,
                moment,
                admission=admission,
                deadline_at=deadline_at,
                precheck_reason=None,
            )
        if outcome is None:
            return None
        if outcome.result == WRITE_FIRE_SUPERSEDED:
            status = "superseded"
        elif outcome.result == WRITE_FIRE_LEASE_LOST:
            status = "lease_lost"
        elif admission is not None and not admission.accepted:
            error = admission.error
            status = (
                "failed_permanent"
                if error is not None and error.permanent
                else "failed_transient"
            )
        elif precheck_used:
            status = "skipped_precheck"
        else:
            status = "ok"
        if fire_entry is not None:
            record_label(SCHEDULE_ADMISSION_METRIC, "status", status)
            record_latency(
                SCHEDULE_ADMISSION_DURATION_SECONDS, time.monotonic() - started
            )
        if outcome.result in (WRITE_FIRE_SUPERSEDED, WRITE_FIRE_LEASE_LOST):
            return None
        if plan.entries:
            latest = max(entry.scheduled_at for entry in plan.entries)
            record_gauge(
                SCHEDULE_DUE_LAG_SECONDS_METRIC,
                max(0.0, (moment - latest).total_seconds()),
            )
        self._record(outcome)
        return outcome.execution_id

    async def _flag_invalid_schedule(
        self, due: DueSchedule, reason: str, moment: datetime
    ) -> None:
        """锁内复核租约栅栏后，把坏 Schedule 转 NEEDS_ATTENTION 并清理指针/租约。"""
        async with self._session_factory() as session, session.begin():
            schedule = await session.scalar(
                select(TaskSchedule)
                .where(
                    TaskSchedule.id == due.id,
                    TaskSchedule.tenant_id == due.tenant_id,
                )
                .with_for_update()
            )
            if schedule is None:
                return
            checked_at = await database_now(session)
            if not (
                schedule.status == ScheduleStatus.ACTIVE.value
                and not schedule.is_deleted
                and schedule.current_revision_id == due.current_revision_id
                and schedule.next_fire_at == due.next_fire_at
                and schedule.fire_lease_owner == due.lease_token
                and schedule.fire_lease_until is not None
                and schedule.fire_lease_until > checked_at
            ):
                return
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

    @staticmethod
    def _record(outcome: FireOutcome) -> None:
        for written in outcome.fires:
            record_outcome(SCHEDULED_FIRE_METRIC, str(written.status))
            if (
                written.status is FireStatus.SKIPPED
                and written.skip_reason is SkipReason.MISFIRE
            ):
                increment(SCHEDULED_MISFIRE_METRIC)
            if written.skip_reason is not None:
                record_label(
                    SCHEDULE_FIRE_SKIPPED_METRIC, "reason", str(written.skip_reason)
                )
            if written.status is FireStatus.EXECUTION_CREATED:
                increment(SCHEDULE_FIRE_CREATED_METRIC)
            if written.admission_error_code is not None:
                record_label(
                    SCHEDULE_ADMISSION_FAILED_METRIC,
                    "reason",
                    written.admission_error_code,
                )
