"""Worker 循环：有界任务池、独立回收与 PG 时钟裁决的租约/期限。

**时钟口径（design §3.5 时间，B-235）**：Task 租约、绝对期限与回收判定一律取 PG 服务端时钟
（`database_now`）；进程墙钟只用于计时、退避与展示。各方法的 `now` 参数是显式的测试注入点，
生产调用（`run_forever`）一律不传 ⇒ 默认走 PG 时钟。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, cast

import sqlalchemy as sa
from muad_agent_core.adjudication.metrics import install_recorder as _install_adjudication_recorder
from muad_api.context import context_scope
from muad_common.tick_batcher import RenewalBatch, drain_renewals
from muad_common import SharedSettings, TickBatcher, TickEntry
from muad_common.leader_election import LeaderElector
from muad_contracts import (
    MAX_TOOL_RESULT_BYTES,
    HumanInteractionStatus,
    TaskStatus,
    TerminalStatus,
    ToolRetrySafety,
    WaitKind,
    task_retry_safety,
)
from muad_logging import get_logger
from pydantic import JsonValue
from sqlalchemy import CursorResult, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ..application.agentic.artifacts import preview_head_tail
from ..application.agentic.async_results import (
    OperationReader,
    advance_watermarks,
    all_settled,
    payload_from_watermarks,
    read_operations,
    watermarks_from_payload,
)
from ..application.agentic.checkpoints import (
    AgenticLeaseLost,
    ExecutionIdentity,
    TaskCheckpointStore,
    checkpoint_from_state,
)
from ..application.agentic.mcp import SnapshotMcpAdjudicatorFactory
from ..application.batch_fanin import settle_child
from ..application.batch_fanout import TASK_TYPE_BATCH
from ..application.ports import NullPlatformSettingsClient, PlatformSettingsClient
from ..application.skill_command_adjudication import SkillCommandAdjudicator
from ..application.task_cancel import cancel_children
from ..application.task_events import (
    EntityType,
    TaskEventSeed,
    TaskEventType,
    append_event,
    append_events,
)
from ..application.task_message_outbox import enqueue_human_question_outbox
from ..application.terminal_tasks import (
    LeaseFence,
    TerminalChange,
    lock_task_tree,
    write_terminal,
)
from ..infrastructure.cancel_hint import CancelHintStore, NullCancelHintStore
from ..infrastructure.db_clock import database_now
from ..infrastructure.models.task import (
    TaskExecution,
    TaskExecutionCheckpoint,
    TaskHumanInteraction,
)
from ..infrastructure.task_artifact_client import TaskArtifactClient, TaskArtifactError
from ..infrastructure.task_operation_client import TaskOperationError
from ..infrastructure.tool_call_audit import DatabaseToolCallAudit
from ..infrastructure.wakeup_hint import NullWakeupListener, WakeupListener
from ..metrics import (
    MAINTENANCE_METRIC,
    TASK_BATCH_ENTRIES_METRIC,
    TASK_BATCH_OPS_METRIC,
    TASK_BATCH_TICK_METRIC,
    TASK_LEASE_EXPIRED_METRIC,
    TASK_RECLAIM_METRIC,
    increment,
    record_counter,
    record_loop_tick,
    record_outcome,
)
from ..metrics import record_counter as _record_adjudication_counter
from ..scheduler.service import TASK_DEADLINE_EXCEEDED
from .async_sweep import AsyncResultSweeper
from .claimer import TaskClaimer
from .dispatch import TaskTypeExecutor
from .execution_outcomes import (
    DEFAULT_WAIT_SEC,
    TASK_RESULT_UNVERIFIED,
    FailureDisposition,
    FailureOutcome,
    OutcomeKind,
    TaskOutcome,
    classify_failure,
    interpret_execution,
)
from .executor import SkillTaskExecutor, TaskExecutionError, TaskExecutorProtocol
from .leader_fallback import run_maintenance_loop
from .reminder import ReminderExecutor


def _record_adjudication_metric(name: str, amount: float, labels: dict[str, str]) -> None:
    _record_adjudication_counter(name, amount, labels)


# TASK-011：任务通道审核决策指标接入 worker /metrics 注册表（消除共享包 no-op 缺口）。
_install_adjudication_recorder(_record_adjudication_metric)

logger = get_logger(__name__)

RETRY_BACKOFF_BASE_SEC = 5
#: 回收时重试预算已耗尽（`attempt >= max_attempts`）：终态失败，不再置回 QUEUED。
TASK_ATTEMPTS_EXHAUSTED = "TASK_ATTEMPTS_EXHAUSTED"
#: 心跳彻底失联（续租连续失败/失约）时执行器的收尾码——可重试，但本地执行必须先停。
HEARTBEAT_LOST_CODE = "WORKER_HEARTBEAT_LOST"
#: 续租是瞬时故障（DB 抖动）还是真失约，要分得开：前者有界重试，后者立刻停。
HEARTBEAT_RENEW_ATTEMPTS = 3
HEARTBEAT_RENEW_RETRY_SEC = 1.0
#: Human 提问的交互类型（design §3.3.8：`INPUT` / `CONFIRM`；Agentic 只产生 INPUT）。
HUMAN_INTERACTION_TYPE = "INPUT"


def default_instance_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def _platform_summary(report: dict[str, object]) -> str:
    platforms = report.get("platforms")
    parts: list[str] = []
    for item in platforms if isinstance(platforms, list) else []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "")
        available = item.get("available")
        if available is True:
            parts.append(f"{key}=ok")
            continue
        if available is False:
            error = item.get("error")
            err = error if isinstance(error, dict) else {}
            detail = err.get("detail")
            det = detail if isinstance(detail, dict) else {}
            status = det.get("http_status")
            message = det.get("message")
            suffix = f"(http={status})" if status is not None else ""
            if isinstance(message, str) and message:
                suffix += f" {message[:80]}"
            parts.append(f"{key}={err.get('code') or 'ERROR'}{suffix}")
            continue
        reason = item.get("reason")
        parts.append(f"{key}=not_checked" + (f"({reason})" if reason else ""))
    return ("platform_sessions: " + "; ".join(parts))[:300]


def _describe_error(exc: Exception) -> tuple[str, str, bool]:
    if isinstance(exc, TaskExecutionError):
        message = str(exc)
        if exc.platform_sessions:
            message = f"{message}; {_platform_summary(exc.platform_sessions)}"
        return exc.code, message, exc.retryable
    return type(exc).__name__, str(exc), True


def _reclaim_backoff() -> Any:
    """`RETRY_BACKOFF_BASE_SEC * 2**(attempt-1)`，与 `_schedule_retry` 同一口径。

    批量 UPDATE 里 attempt 是**行内值**，只能在 SQL 里算；`make_interval(secs => …)`
    的写法与投递退避（`delivery/service.py`）一致。
    """
    return sa.func.make_interval(
        0, 0, 0, 0, 0, 0, RETRY_BACKOFF_BASE_SEC * sa.func.power(2, TaskExecution.attempt - 1)
    )


def _reclaim_terminal_change(task: TaskExecution, moment: datetime) -> TerminalChange | None:
    """崩溃回收的终态裁决；`None` 表示可按退避重排（TASK-033 的回收语义）。

    取消请求、绝对期限与重试预算耗尽维持原语义：回收是"重新取得执行权"，已过 deadline 的
    执行绝不能被重排成可执行（RULE-worker-001）。批量父任务的执行是 `_batch_envelope` 的
    幂等停放（扇出按 `(parent_id, item_key)` 唯一键去重，重排不重跑 Skill、不承载外部副作用）；
    其余按**冻结** retry_safety 分流：非重试安全（含未声明/未知，见 `task_retry_safety`）
    的崩溃尝试无法确认外部副作用是否发生，落 `TASK_RESULT_UNVERIFIED` 待核实——回收不得把
    「待核实」重排成自动重做。
    """
    if task.cancel_requested:
        return TerminalChange(status=TerminalStatus.CANCELLED, cancel_requested=True)
    if task.deadline_at <= moment:
        return TerminalChange(
            status=TerminalStatus.FAILED,
            error_code=TASK_DEADLINE_EXCEEDED,
            error_message="task deadline exceeded before crash reclaim",
        )
    if task.attempt >= task.max_attempts:
        return TerminalChange(
            status=TerminalStatus.FAILED,
            error_code=TASK_ATTEMPTS_EXHAUSTED,
            error_message="attempts exhausted by crash reclaim",
        )
    if task.task_type == TASK_TYPE_BATCH:
        return None
    if task_retry_safety(task.execution_snapshot_json) is ToolRetrySafety.NON_RETRYABLE:
        return TerminalChange(
            status=TerminalStatus.FAILED,
            error_code=TASK_RESULT_UNVERIFIED,
            error_message=(
                "crash recovery cannot confirm the external effect; result requires verification"
            ),
        )
    return None


class TaskSlotSupervisor:
    """有界任务槽：本地有槽才 PG claim；单任务卡死/异常/取消只释放自己的槽。

    并发上限来自每进程启动配置（§3.7 `WORKER_EXECUTION_CONCURRENCY`，1～64），装配根注入。
    每个槽是一条独立 `asyncio` 任务 + 独立完成回调：单槽卡死只占自己的槽，不阻塞其它槽，
    也不阻塞心跳/回收/调度各自的循环；完成回调保证成功、异常、取消三条路径都释放槽。
    """

    def __init__(self, *, max_concurrency: int, close_timeout_sec: float = 10) -> None:
        if isinstance(max_concurrency, bool) or not 1 <= max_concurrency <= 64:
            raise ValueError("invalid worker task slot budget")
        if close_timeout_sec <= 0:
            raise ValueError("invalid task slot close budget")
        self._limit = max_concurrency
        self._close_timeout = close_timeout_sec
        self._lock = asyncio.Lock()
        self._closing = False
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        #: 本地槽位释放信号：完成/异常/取消都唤醒领取循环；多个释放合并为一个事件。
        self._released = asyncio.Event()

    @property
    def slot_limit(self) -> int:
        return self._limit

    @property
    def execution_count(self) -> int:
        return len(self._tasks)

    async def claim_and_start(
        self,
        claim: Callable[[], Awaitable[TaskExecution | None]],
        supervise: Callable[[TaskExecution], Coroutine[Any, Any, None]],
    ) -> TaskExecution | None:
        """本地有槽才 claim：没有空闲槽时 `claim` 一次都不会被调用（§3.2）。"""
        async with self._lock:
            if self._closing or len(self._tasks) >= self._limit:
                return None
            task = await claim()
            if task is None:
                return None
            self._start(task.id, supervise(task))
            return task

    def _start(self, task_id: uuid.UUID, supervised: Coroutine[Any, Any, None]) -> None:
        slot: asyncio.Task[None] = asyncio.create_task(supervised, name=f"task:{task_id}")
        self._tasks[task_id] = slot
        slot.add_done_callback(lambda completed: self._finished(task_id, completed))

    def _finished(self, task_id: uuid.UUID, slot: asyncio.Task[None]) -> None:
        """单槽独立回收：成功/异常/取消都只释放本槽，不触碰其它槽。"""
        self._tasks.pop(task_id, None)
        # 释放后立即通知领取循环；合并多个释放，只保留“有槽空出来”这一事实。
        self._released.set()
        if slot.cancelled():
            return
        error = slot.exception()
        if error is not None:
            logger.error(
                "worker_task_slot_failed",
                extra={"task_id": str(task_id), "error_type": type(error).__name__},
            )

    def consume_release(self) -> None:
        """在尝试领取前消费既有释放信号；检查期间的新释放会保留到下一轮。"""
        self._released.clear()

    async def wait_release(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._released.wait(), timeout)
        except TimeoutError:
            pass

    async def wait_completion(self, task_id: uuid.UUID) -> None:
        """等待单个槽收尾（`run_once` 语义）；不取消、不影响其它槽。"""
        slot = self._tasks.get(task_id)
        if slot is not None:
            await asyncio.shield(slot)

    async def close(self) -> None:
        """取消全部本地片段并等待收尾；超时不静默成功，显式 `TimeoutError`。"""
        async with self._lock:
            self._closing = True
            slots = tuple(self._tasks.values())
            for slot in slots:
                slot.cancel()
        if not slots:
            return
        _, pending = await asyncio.wait(slots, timeout=self._close_timeout)
        if pending:
            logger.error("task_slot_close_timeout", extra={"pending_count": len(pending)})
            raise TimeoutError("worker task slots did not stop within close budget")
        self._tasks.clear()


@dataclass(frozen=True, slots=True)
class LeaseRenewal:
    """一次续租的结论：是否仍持有租约、是否已请求取消、是否已过绝对期限（同一次行读取）。"""

    owned: bool
    cancel_requested: bool
    expired: bool


# 高频续租复用参数化语句。只在取得行锁后读取 PG 时钟，返回失约与超期的区别。
_RENEW_LEASE = text("""
    WITH locked AS MATERIALIZED (
        SELECT id, lease_until, deadline_at, cancel_requested
        FROM task.task_execution
        WHERE id = :task_id AND status = 'RUNNING' AND NOT is_deleted
          AND lease_owner = :owner AND lease_epoch = :epoch
        FOR UPDATE
    ), renewed AS (
        UPDATE task.task_execution AS task
        SET heartbeat_at = clock_timestamp(),
            lease_until = clock_timestamp() + make_interval(secs => :lease_sec),
            update_time = clock_timestamp()
        FROM locked
        WHERE task.id = locked.id AND locked.lease_until > clock_timestamp()
          AND locked.deadline_at > clock_timestamp()
        RETURNING task.id
    )
    SELECT EXISTS (SELECT 1 FROM renewed) AS owned, cancel_requested,
           deadline_at <= clock_timestamp() AS expired
    FROM locked
""")


#: FEAT-19：Worker 心跳批量节拍/分块（不新增平台配置）。
TASK_HEARTBEAT_TICK_INTERVAL_SEC = 0.25
TASK_RENEW_BATCH_SIZE = 64
TASK_RENEW_TICK_BUDGET_SEC = 1.0
TASK_CANCEL_HINT_TIMEOUT_SEC = 0.2
TASK_RENEW_QUERY_TIMEOUT_SEC = 1.0
TASK_RENEW_FALLBACK_CONCURRENCY = 8
TASK_RENEW_FALLBACK_RESERVE_SEC = 0.25


@dataclass(slots=True)
class _TaskBatchEntry:
    task_id: uuid.UUID
    lease_epoch: int
    hint_store: CancelHintStore
    hint: bool = False
    last_hint_at: float = 0.0


@dataclass(slots=True)
class _TaskRenewRequest:
    task_id: uuid.UUID
    lease_epoch: int
    lease_sec: float
    fallback: Callable[[], Awaitable[LeaseRenewal]]
    future: asyncio.Future[LeaseRenewal]
    deadline: float | None = None


_TASK_RENEW_BATCH_SQL = text(
    """
    WITH requested AS (
        SELECT (item ->> 'task_id')::uuid AS task_id,
               (item ->> 'lease_epoch')::bigint AS lease_epoch,
               (item ->> 'lease_sec')::double precision AS lease_sec
        FROM jsonb_array_elements(CAST(:payload AS jsonb)) AS item
    ), locked AS MATERIALIZED (
        SELECT task.id, task.tenant_id, task.lease_epoch, task.lease_owner,
               task.lease_until, task.deadline_at, task.cancel_requested,
               req.lease_epoch AS expected_epoch, req.lease_sec
        FROM requested req
        JOIN task.task_execution task ON task.id = req.task_id
        WHERE task.status = 'RUNNING'
          AND NOT task.is_deleted
          AND task.lease_owner = :owner
          AND task.lease_epoch = req.lease_epoch
        ORDER BY task.tenant_id, task.id
        FOR UPDATE OF task
    ), renewed AS (
        UPDATE task.task_execution AS task
        SET heartbeat_at = clock_timestamp(),
            lease_until = clock_timestamp() + make_interval(secs => l.lease_sec),
            update_time = clock_timestamp()
        FROM locked l
        WHERE task.id = l.id
          AND l.lease_until > clock_timestamp()
          AND l.deadline_at > clock_timestamp()
        RETURNING task.id
    )
    SELECT l.id AS task_id, l.expected_epoch AS lease_epoch,
           (rn.id IS NOT NULL) AS owned,
           l.cancel_requested AS cancel_requested,
           (l.deadline_at <= clock_timestamp()) AS expired
    FROM locked l
    LEFT JOIN renewed rn ON rn.id = l.id
    ORDER BY l.tenant_id, l.id
    """
)


async def renew_tasks_batch(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    owner: str,
    requests: Sequence[tuple[uuid.UUID, int, float]],
) -> dict[tuple[uuid.UUID, int], LeaseRenewal]:
    """Renew active task leases in one deterministic-order statement (PG clock)."""
    if not requests:
        return {}
    payload = json.dumps(
        [
            {"task_id": str(task_id), "lease_epoch": epoch, "lease_sec": lease_sec}
            for task_id, epoch, lease_sec in requests
        ]
    )
    async with session_factory.begin() as session:
        rows = (
            await session.execute(
                _TASK_RENEW_BATCH_SQL,
                {"owner": owner, "payload": payload},
            )
        ).all()
    results: dict[tuple[uuid.UUID, int], LeaseRenewal] = {
        (task_id, epoch): LeaseRenewal(
            owned=False, cancel_requested=False, expired=False
        )
        for task_id, epoch, _lease_sec in requests
    }
    for row in rows:
        key = (row.task_id, int(row.lease_epoch))
        if key in results:
            results[key] = LeaseRenewal(
                owned=bool(row.owned),
                cancel_requested=bool(row.cancel_requested),
                expired=bool(row.expired),
            )
    return results


class TaskHeartbeatBatcher:
    """Worker process-local heartbeat batch: Redis hint MGET + chunked PG lease renewal."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        owner: str,
        *,
        hint_interval_sec: float | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._hint_interval_sec = hint_interval_sec or TASK_HEARTBEAT_TICK_INTERVAL_SEC
        self._owner = owner
        self._entries: dict[uuid.UUID, _TaskBatchEntry] = {}
        self._pending_renewals: list[_TaskRenewRequest] = []
        self._batcher: TickBatcher[_TaskBatchEntry] = TickBatcher(
            interval_sec=TASK_HEARTBEAT_TICK_INTERVAL_SEC,
            tick=self._on_tick,
            name="worker-task-heartbeat",
        )
        self.redis_operations = 0
        self.pg_operations = 0
        self._closed = False

    def register(
        self,
        task_id: uuid.UUID,
        lease_epoch: int,
        hint_store: CancelHintStore,
    ) -> None:
        entry = _TaskBatchEntry(
            task_id=task_id, lease_epoch=lease_epoch, hint_store=hint_store
        )
        self._entries[task_id] = entry
        self._batcher.register(task_id, entry)

    def unregister(self, task_id: uuid.UUID) -> None:
        self._entries.pop(task_id, None)
        self._batcher.unregister(task_id)

    def hinted(self, task_id: uuid.UUID) -> bool:
        entry = self._entries.get(task_id)
        return bool(entry is not None and entry.hint)

    async def renew(
        self,
        task_id: uuid.UUID,
        *,
        lease_epoch: int,
        lease_sec: float,
        fallback: Callable[[], Awaitable[LeaseRenewal]],
        deadline: float | None = None,
    ) -> LeaseRenewal:
        if self._closed:
            raise RuntimeError("task heartbeat batcher is closed")
        future: asyncio.Future[LeaseRenewal] = asyncio.get_running_loop().create_future()
        async with asyncio.timeout_at(deadline):
            if deadline is not None and deadline <= asyncio.get_running_loop().time():
                raise TimeoutError("renewal deadline expired")
            self._pending_renewals.append(
                _TaskRenewRequest(
                    task_id=task_id,
                    lease_epoch=lease_epoch,
                    lease_sec=lease_sec,
                    fallback=fallback,
                    future=future,
                    deadline=deadline,
                )
            )
            self._batcher.wake()
            return await future

    async def _on_tick(self, entries: tuple[TickEntry[_TaskBatchEntry], ...]) -> None:
        active = [
            item.value
            for item in entries
            if self._entries.get(item.key) is item.value
        ]
        now = time.monotonic()
        due = [
            item
            for item in active
            if item.last_hint_at == 0.0
            or now - item.last_hint_at >= self._hint_interval_sec
        ]
        if due:
            await self._tick_hints(due, started_at=now)
        await self._tick_renewals()

    async def _tick_hints(
        self, active: list[_TaskBatchEntry], *, started_at: float | None = None
    ) -> None:
        probe_started = time.monotonic() if started_at is None else started_at
        for item in active:
            item.last_hint_at = probe_started
        groups: dict[int, tuple[CancelHintStore, list[_TaskBatchEntry]]] = {}
        for entry in active:
            key = id(entry.hint_store)
            if key not in groups:
                groups[key] = (entry.hint_store, [])
            groups[key][1].append(entry)
        redis_ops = 0
        failed = False
        for store, items in groups.values():
            ids = [item.task_id for item in items]
            hits: set[uuid.UUID] = set()
            try:
                async def _fetch_hits(ids=ids, store=store):
                    many = getattr(store, "is_marked_many", None)
                    if many is not None:
                        if isinstance(store, NullCancelHintStore):
                            return set(), 0
                        return await many(ids), 1
                    verdicts = await asyncio.gather(*(store.is_marked(item_id) for item_id in ids))
                    return {item_id for item_id, hit in zip(ids, verdicts, strict=True) if hit}, len(ids)

                hits, ops = await asyncio.wait_for(
                    _fetch_hits(), timeout=TASK_CANCEL_HINT_TIMEOUT_SEC
                )
                redis_ops += ops
            except Exception as exc:  # noqa: BLE001 - hint failure degrades to PG heartbeat
                failed = True
                hits = set()
                logger.warning(
                    "task_cancel_hint_batch_failed",
                    extra={"error_type": type(exc).__name__, "batch": len(items)},
                )
            for item in items:
                item.hint = item.task_id in hits
        if redis_ops:
            self.redis_operations += redis_ops
            record_counter(TASK_BATCH_OPS_METRIC, redis_ops, {"mode": "cancel_hint", "kind": "redis"})
        record_counter(TASK_BATCH_ENTRIES_METRIC, len(active), {"mode": "cancel_hint"})
        record_counter(
            TASK_BATCH_TICK_METRIC,
            1,
            {"mode": "cancel_hint", "status": "failed" if failed else "ok"},
        )

    async def _tick_renewals(self) -> None:
        if self._pending_renewals:
            await drain_renewals(
                self._pending_renewals, TASK_RENEW_BATCH_SIZE, TASK_RENEW_TICK_BUDGET_SEC,
                self._renew_chunk, self._batcher.wake,
            )

    async def _renew_chunk(self, chunk: list[_TaskRenewRequest]) -> None:
        async def batch(items: list[_TaskRenewRequest]) -> dict[tuple[uuid.UUID, int], LeaseRenewal]:
            return await renew_tasks_batch(
                self._session_factory, owner=self._owner,
                requests=[(r.task_id, r.lease_epoch, r.lease_sec) for r in items],
            )

        policy = RenewalBatch(
            key=lambda r: (r.task_id, r.lease_epoch),
            batch=batch,
            single=lambda r: r.fallback(),
            missing=LeaseRenewal(owned=False, cancel_requested=False, expired=False),
            budget=TASK_RENEW_TICK_BUDGET_SEC,
            query_timeout=TASK_RENEW_QUERY_TIMEOUT_SEC,
            reserve=TASK_RENEW_FALLBACK_RESERVE_SEC,
            concurrency=TASK_RENEW_FALLBACK_CONCURRENCY,
        )
        operations, count, ok = await policy.run(chunk, self._pending_renewals)
        self.pg_operations += operations
        record_counter(TASK_BATCH_OPS_METRIC, operations, {"mode": "renew", "kind": "pg"})
        record_counter(TASK_BATCH_ENTRIES_METRIC, count, {"mode": "renew"})
        record_counter(
            TASK_BATCH_TICK_METRIC, 1, {"mode": "renew", "status": "ok" if ok else "failed"},
        )

    async def aclose(self) -> None:
        self._closed = True
        for request in self._pending_renewals:
            if not request.future.done():
                request.future.cancel()
        self._pending_renewals.clear()
        await self._batcher.aclose()


class WorkerLoop:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: SharedSettings | None = None,
        executor: TaskExecutorProtocol | None = None,
        claimer: TaskClaimer | None = None,
        instance_id: str | None = None,
        cancel_hints: CancelHintStore | None = None,
        wakeup: WakeupListener | None = None,
        settings_client: PlatformSettingsClient | None = None,
        agentic: TaskExecutorProtocol | None = None,
        operations: OperationReader | None = None,
        artifacts: TaskArtifactClient | None = None,
        leader: LeaderElector | None = None,
        fallback_engine: AsyncEngine | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or SharedSettings()
        self._executor = executor
        self._agentic = agentic
        #: 大结果外置端口：Skill 路径也在终态事务前写内部 TOOL_RESULT Artifact（可缺席）。
        self._artifacts = artifacts
        self._leader = leader
        self._fallback_engine = fallback_engine
        self._claimer = claimer or TaskClaimer(session_factory, self._settings)
        self._instance_id = instance_id or default_instance_id()
        self._cancel_hints: CancelHintStore = cancel_hints or NullCancelHintStore()
        self._wakeup: WakeupListener = wakeup or NullWakeupListener()
        self._settings_client: PlatformSettingsClient = settings_client or NullPlatformSettingsClient()
        self._heartbeat_batcher = TaskHeartbeatBatcher(
            self._session_factory, self._instance_id,
            hint_interval_sec=self._settings.task_cancel_check_sec,
        )
        #: Task-owned 结果收件箱的只读面：等待前的 ready-check 与周期补扫共用（可缺席）。
        self._operations = operations
        self._async_sweeper = (
            AsyncResultSweeper(
                session_factory,
                operations,
                interval_sec=self._settings.worker_poll_interval_sec,
                wakeup=self._wakeup,
            )
            if operations is not None
            else None
        )
        # 有界任务槽：上限是每进程启动配置（§3.7 WORKER_EXECUTION_CONCURRENCY），一处来源。
        self._slots = TaskSlotSupervisor(max_concurrency=self._settings.worker_execution_concurrency)

    def _resolve_executor(self) -> TaskExecutorProtocol:
        if self._executor is None:
            # 延迟到真正执行时才构造：bootstrap 在导入时创建 artifact/cache 目录，
            # 只做 claim/reclaim 的 WorkerLoop 不该有文件系统副作用。
            from ..application.batch_fanout import BatchFanoutService
            from ..bootstrap.artifacts import skill_artifact_cache
            from .assembly import build_workspace_store

            workspace_store = build_workspace_store(self._settings, self._session_factory)
            self._executor = TaskTypeExecutor(
                reminder=ReminderExecutor(),
                skill=SkillTaskExecutor(
                    skill_artifact_cache,
                    fanout=BatchFanoutService(
                        self._session_factory,
                        self._settings,
                        settings_client=self._settings_client,
                    ),
                    workspace_store=workspace_store,
                    sessions=self._session_factory,
                    settings=self._settings,
                    artifacts=self._artifacts,
                    command_adjudicator=self._skill_command_adjudicator(),
                ),
                agentic=self._agentic,
            )
        return self._executor

    def _skill_command_adjudicator(self) -> SkillCommandAdjudicator:
        """技能 argv 送审器（TASK-012）：复用 agentic 的凭据与 MCP 客户端装 MCP 审核官。

        受冻结设置（域档位/风险/后端）约束，旧 kill-switch 已合并为域档位；
        后端不可用时技能侧按无人值守收敛为拒。
        """
        deps = getattr(self._agentic, "deps", None)
        sessions = getattr(deps, "sessions", None)

        def _audit_writer_factory(task: Any, *, _sessions: Any = sessions) -> Any:
            tenant_id = getattr(task, "tenant_id", None)
            task_id = getattr(task, "id", None)
            if _sessions is None or tenant_id is None or task_id is None:
                return None
            return DatabaseToolCallAudit(_sessions, tenant_id=tenant_id, task_id=task_id)

        return SkillCommandAdjudicator(
            mcp_backend_factory=SnapshotMcpAdjudicatorFactory(
                credential_resolver=getattr(deps, "credentials", None),
                mcp_http=getattr(deps, "mcp_http", None),
            ),
            audit_writer_factory=_audit_writer_factory,
        )

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def slot_limit(self) -> int:
        """本进程任务槽上限（启动配置固定，只限制本进程）。"""
        return self._slots.slot_limit

    @property
    def execution_count(self) -> int:
        return self._slots.execution_count

    async def _pg_clock(self) -> datetime:
        """PG 服务端时钟：期限/租约裁决的唯一时间权威（进程钟只用于计时与展示）。"""
        async with self._session_factory() as session:
            return await database_now(session)

    async def run_forever(self) -> None:
        """领取循环：有界任务池，本地有槽才领取；执行独立监督。

        每拍只做一件快事：把空闲槽填满（`run_pending` 不等待任何执行收尾）；空闲时按 poll
        间隔等待，`muad:task:wakeup` hint 可提前唤醒。长跑/卡死的片段因此不会把领取排在自己后面；
        回收由**独立**的 `run_maintenance_forever` 按自己的节拍驱动（design §3.2
        「reclaim/调度/投递独立循环」）。
        """
        logger.info("execution_slots_configured", extra={"slots": self._slots.slot_limit})
        try:
            while True:
                self._slots.consume_release()
                started = 0
                try:
                    started = await self.run_pending()
                except Exception:
                    logger.exception("worker_loop_tick_failed")
                    record_loop_tick("worker.claim", "failed")
                else:
                    record_loop_tick("worker.claim", "ok")
                if started == 0:
                    await self._wait_for_work()
        except asyncio.CancelledError:
            # 退出时叫停全部本地片段（执行器自己收尾整组子进程）；终止超时显式失败。
            await self.aclose()
            raise

    async def _wait_for_work(self) -> None:
        """等待本地槽位释放、Redis 提交 hint 或轮询兜底，三者任一即可。"""
        timeout = self._settings.worker_poll_interval_sec
        hint = asyncio.create_task(self._wakeup.wait(timeout))
        released = asyncio.create_task(self._slots.wait_release(timeout))
        try:
            await asyncio.wait({hint, released}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (hint, released):
                if not task.done():
                    task.cancel()
            await asyncio.gather(hint, released, return_exceptions=True)

    async def run_queue_depth_forever(self) -> None:
        """周期采样可领取队列深度；与领取事务独立，失败保留上次成功值。"""
        while True:
            try:
                await self._claimer.sample_queue_depth()
            except Exception:
                logger.exception("worker_queue_depth_sample_failed")
                record_loop_tick("worker.queue_depth", "failed")
            else:
                record_loop_tick("worker.queue_depth", "ok")
            await asyncio.sleep(self._settings.worker_poll_interval_sec)

    async def run_maintenance_forever(self) -> None:
        """纯维护回收循环：Redis leader 优先，不可用时 PG 降级跨周期持有（FEAT-11）。"""
        async def tick() -> None:
            try:
                await self.reclaim_expired()
            except Exception:
                logger.exception("worker_maintenance_reclaim_failed")
                record_outcome(MAINTENANCE_METRIC, "failed")
                record_loop_tick("worker.maintenance", "failed")
                raise
            else:
                record_outcome(MAINTENANCE_METRIC, "ok")
                record_loop_tick("worker.maintenance", "ok")

        await run_maintenance_loop(
            loop_name="worker.maintenance",
            owner=self._instance_id,
            interval_sec=self._settings.run_reaper_interval_sec,
            work=tick,
            leader=self._leader,
            fallback_engine=self._fallback_engine,
        )

    async def run_async_sweep_forever(self) -> None:
        """异步结果的周期补扫：与领取/维护/调度各自独立的节拍（design §3.1.5 第 4 条）。

        没有它，"结果到了"就只依赖一次性的就绪检查与可能丢失的 hint：检查之后才到的结果
        永远唤不醒执行。补扫只推进等待行上的水位，状态迁移仍由 claim 完成
        （`AsyncResultSweeper` 的模块文档列出四条口径）。
        """
        if self._async_sweeper is None:
            logger.info("async_result_sweep_disabled")
            # 空闲但**仍心跳**：装配缺少 operations 不是故障，也不能让监督器按"已退出"重启。
            while True:
                record_loop_tick("worker.async_sweep", "ok")
                await asyncio.sleep(self._settings.worker_poll_interval_sec)
            return
        await self._async_sweeper.run_forever()

    async def run_pending(self, *, now: datetime | None = None) -> int:
        """把空闲槽填满：本地有槽才 claim，**不等待任何执行收尾**。

        每个槽拿到任务后立即成为独立监督任务（执行 + 心跳），本循环只负责"领到槽满"。
        返回本次新占用的槽数。
        """
        started = 0
        while await self._claim_into_slot(now=now) is not None:
            started += 1
        return started

    async def _claim_into_slot(self, *, now: datetime | None) -> TaskExecution | None:
        return await self._slots.claim_and_start(
            lambda: self._claimer.claim_one(self._instance_id, now=now),
            lambda claimed: self._supervise_task(claimed, now=now),
        )

    async def run_once(self, *, now: datetime | None = None) -> uuid.UUID | None:
        """领取一条任务并**等它收尾**（单槽路径）；没有空闲槽时不领取。"""
        task = await self._claim_into_slot(now=now)
        if task is None:
            return None
        await self._slots.wait_completion(task.id)
        return task.id

    async def aclose(self) -> None:
        """停止任务池：取消全部本地片段并等待收尾（超时显式失败，不静默）。"""
        try:
            await self._slots.close()
        finally:
            await self._heartbeat_batcher.aclose()

    async def _supervise_task(self, task: TaskExecution, *, now: datetime | None) -> None:
        """单个槽的完整生命周期：执行与心跳共同监督，收尾只写本任务的结论。

        就绪的异步结果**在同一租约里继续**：`_wait` 的进入前就绪检查发现结果已全到，就不写
        `WAITING_EXTERNAL`、不释放租约，落一条 checkpoint 后直接跑下一段执行
        （design §3.1.5 第 2 条「ready → CONTINUE」）。这里因此没有第二个等待写入方，也不经过
        claim/续接——attempt、resume_count、Fire、Run 都不动。
        """
        with context_scope(
            tenant_id=task.tenant_id, caller_service="agent-worker", trace_id=task.trace_id,
            task_id=task.id, agent_id=task.agent_id, platform_user_id=task.actor_user_id,
            schedule_id=task.schedule_id, skill_artifact_id=task.skill_artifact_id,
            request_id="", run_id="", conversation_id="", snapshot_id="", tool_call_id="",
        ):
            logger.info("task_execution_started")
            while True:
                if not await self._supervise_segment(task, now=now):
                    return
                refreshed = await self._reload_task(task.id)
                if refreshed is None:
                    return
                task = refreshed

    async def _reload_task(self, task_id: uuid.UUID) -> TaskExecution | None:
        """继续同一租约前重读执行行：checkpoint/状态以库里的为准，不用本地旧副本。"""
        async with self._session_factory() as session:
            return await session.get(TaskExecution, task_id)

    async def _supervise_segment(self, task: TaskExecution, *, now: datetime | None) -> bool:
        """跑一段执行；返回 True 表示等待前结果已到、应在同一租约里继续。"""
        moment = now if now is not None else await self._pg_clock()
        cancelled = asyncio.Event()
        expired = asyncio.Event()
        execution = asyncio.create_task(self._resolve_executor().execute(task))
        heartbeat = asyncio.create_task(
            self._heartbeat(
                task.id, execution, cancelled, expired, lease_epoch=task.lease_epoch
            )
        )
        try:
            await self._supervise(execution, heartbeat)
            if not execution.done():
                # 心跳先退出：本地执行已脱离租约监控，先叫停它再谈结局（评审 #3）。
                await self._abort_execution(execution)
                if await self._stop_outcome(task, cancelled=cancelled, expired=expired, now=now):
                    return False
                raise TaskExecutionError(
                    HEARTBEAT_LOST_CODE, "lease heartbeat stopped before the skill finished"
                )
            if execution.cancelled():
                # 心跳检查点已经叫停本地执行（取消/过期/失约）：按停止原因收尾，不再解析结果。
                if await self._stop_outcome(task, cancelled=cancelled, expired=expired, now=now):
                    return False
                raise TaskExecutionError(
                    HEARTBEAT_LOST_CODE, "local execution was cancelled without a lease decision"
                )
            result = execution.result()
            # 结果解析放在 try 内（评审 #14）：违反 Skill 协议的结果是**确定性**失败，必须
            # 和别的执行异常走同一条收尾（FAILED），而不是原地冒泡让任务卡在无心跳的 RUNNING。
            outcome = interpret_execution(result, now=moment)
        except asyncio.CancelledError:
            # 池关闭/进程退出：停止心跳并叫停整组本地执行，再让取消继续传播。
            await self._stop_heartbeat(heartbeat)
            await self._abort_execution(execution)
            # 取消继续传播（池关闭/进程退出），但已发生的停止原因仍要落库。
            await self._stop_outcome(task, cancelled=cancelled, expired=expired, now=now)
            raise
        except Exception as exc:
            await self._stop_heartbeat(heartbeat)
            # 执行器在失败前产出的部分结果（如审核拒绝前的报告正文）随错误一起收尾，不整单丢弃。
            partial = exc.result if isinstance(exc, TaskExecutionError) else None
            await self._handle_failure(task, exc, now=now, result=partial)
            return False
        await self._stop_heartbeat(heartbeat)
        # 截止判定用**执行真正结束的时刻**，不是本轮 tick 的起点——Skill 可能跑了五分钟。
        # 该时刻取 PG 服务端时钟（B-235）：进程钟偏差不得让超期结果写成 COMPLETED。
        finished_at = now if now is not None else await self._pg_clock()
        if finished_at >= task.deadline_at:
            # 结果产出时已过 deadline：不写 COMPLETED（评审 #8）。已有的副作用收不回，
            # 但「成功」这个结论不能落库。
            await self._mark_deadline_exceeded(task, now=finished_at)
            return False
        return await self._handle_outcome(task, outcome, now=now)

    async def _supervise(
        self,
        execution: asyncio.Task[dict[str, Any]],
        heartbeat: asyncio.Task[None],
    ) -> None:
        """等到「执行结束」与「租约维护退出」中的**先者**。

        两者必须共同受监督：心跳一旦退出，执行器就再没有租约可依，而终态 CAS 只能拦住
        写库、拦不住已经产生的外部副作用（评审 #3 实测：心跳被一次 DB 错误打死，回收后
        旧执行仍然活着并继续建任务）。
        """
        await asyncio.wait({execution, heartbeat}, return_when=asyncio.FIRST_COMPLETED)

    async def _abort_execution(self, execution: asyncio.Task[dict[str, Any]]) -> None:
        """叫停本地执行并等它真的结束（Skill 子进程组由执行器自己收尾）。

        执行器在这条路径上的返回值一律丢弃：**拿不出租约就没有资格写任何结论**，任务由
        回收者或新持有者推进。执行器抬起的异常同理只记日志，不改变这个判断。
        """
        execution.cancel()
        try:
            await execution
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.warning("worker_execution_aborted_with_error", exc_info=True)

    async def _stop_outcome(
        self,
        task: TaskExecution,
        *,
        cancelled: asyncio.Event,
        expired: asyncio.Event,
        now: datetime | None,
    ) -> bool:
        """心跳叫停本地执行后的结论：显式取消优先于期限（两者都不许写成 COMPLETED）。"""
        if cancelled.is_set():
            await self._mark_cancelled_outcome(task, now=now)
            return True
        if expired.is_set():
            await self._mark_deadline_exceeded(task, now=now)
            return True
        return False

    async def _handle_outcome(
        self,
        task: TaskExecution,
        outcome: TaskOutcome,
        *,
        now: datetime | None,
    ) -> bool:
        """把一个执行结局落库；返回 True 表示等待前结果已到、应在同一租约继续。"""
        if outcome.kind is OutcomeKind.COMPLETED:
            result = outcome.result or {}
            outbox_result = await self._bounded_outbox_result(task, result)
            await self._handle_success(
                task,
                result,
                now=now,
                result_artifact_id=outcome.result_artifact_id,
                outbox_result=outbox_result,
            )
            return False
        if outcome.kind is OutcomeKind.WAITING:
            return await self._wait(task, outcome, now=now)
        if outcome.kind is OutcomeKind.WAITING_HUMAN:
            await self._wait_human(task, outcome, now=now)
            return False
        if outcome.kind is OutcomeKind.CANCELLED:
            moment = now if now is not None else await self._pg_clock()
            async with self._session_factory() as session:
                async with session.begin():
                    await self._mark_cancelled(session, task, moment)
            return False
        await self._handle_failure(
            task,
            TaskExecutionError(
                outcome.error_code or "SKILL_EXECUTION_FAILED",
                outcome.error_message,
                retryable=outcome.retryable,
                evidence_preview=outcome.evidence_preview,
                output_truncated=outcome.output_truncated,
                failure_layer=outcome.failure_layer,
                exit_code=outcome.exit_code,
                diagnostic=outcome.diagnostic,
            ),
            now=now,
            result=outcome.result,
            execution_started=outcome.execution_started,
        )
        return False

    async def _wait(
        self,
        task: TaskExecution,
        outcome: TaskOutcome,
        *,
        now: datetime | None,
    ) -> bool:
        """外部等待：**进入等待前先做就绪检查**，再落 `wait_kind`/载荷并释放 lease。

        为什么就绪检查必须在这一次收尾里：结果可能在"提交时那次检查"之后、本段收尾之前到达。
        那一刻若直接写 `WAITING_EXTERNAL`，就没有唤醒源了（Runtime 没有到 Worker 的入站回调，
        claim 只看已落库的水位）。所以进入等待前再读一次 Task-owned 收件箱：

        - **全部终态** → 不写等待、不释放租约，落一条 checkpoint 后在同一租约继续执行；
        - **仍有未终态** → 用刚读到的水位落等待。检查之后才到的结果由**持久补扫**兜底
          （`AsyncResultSweeper` 推进水位 → claim 按 `wait_kind` 续接），丢 hint 不影响正确性。

        三类等待的载荷不同（`external_ref` / `operations[]` / `batch`），`wait_kind` 是唯一
        判别器：没有它，claim 只能把三种等待混成"等到 not_before 就叫醒"。HTTP 只在事务外读
        ——行锁内不做网络调用。

        Returns:
            True 表示已在本租约内就地续接（调用方不得再收尾）。
        """
        wait_kind = outcome.wait_kind or WaitKind.EXTERNAL_POLL
        wait_payload = dict(outcome.wait_payload or {})
        if wait_kind is WaitKind.ASYNC_OPERATION:
            settled, wait_payload = await self._async_ready_payload(task, wait_payload)
            if settled and await self._continue_in_lease(task, outcome):
                return True
        async with self._session_factory() as session:
            async with session.begin():
                moment = now if now is not None else await database_now(session)
                not_before = outcome.not_before or moment + timedelta(seconds=DEFAULT_WAIT_SEC)
                await self._lock_parent(session, task)
                rowcount = await self._cas(
                    session,
                    task.id,
                    {
                        "status": str(TaskStatus.WAITING_EXTERNAL),
                        "wait_kind": wait_kind.value,
                        "wait_payload_json": wait_payload,
                        "not_before": not_before,
                        "lease_owner": None,
                        "lease_until": None,
                        "update_time": moment,
                    },
                    moment=moment,
                    lease_epoch=task.lease_epoch,
                    require_not_cancelled=True,
                )
                if rowcount != 1:
                    await self._resolve_cas_miss(session, task)
                    return False
                await self._persist_wait_checkpoint(session, task, outcome)
                await append_events(
                    session,
                    [
                        TaskEventSeed(
                            tenant_id=task.tenant_id,
                            entity_type=EntityType.EXECUTION,
                            entity_id=task.id,
                            event_type=TaskEventType.WAITING_EXTERNAL,
                            occurred_at=moment,
                            payload={
                                "wait_kind": wait_kind.value,
                                "wait_payload": wait_payload,
                                "not_before": not_before.isoformat(),
                                "attempt": task.attempt,
                            },
                        )
                    ],
                )
        return False

    async def _async_ready_payload(
        self, task: TaskExecution, payload: dict[str, Any]
    ) -> tuple[bool, dict[str, Any]]:
        """进入等待前的就绪检查：读 Task-owned 收件箱并按 `call_id` 推进各自水位。

        读不到（Runtime 不可达/超时）按"仍有未终态"处理——等待仍会写入，补扫随后推进；
        绝不因为一次读失败就把执行判成失败或提前恢复。
        """
        watermarks = watermarks_from_payload(payload)
        if not watermarks or self._operations is None:
            return False, payload
        try:
            views = await read_operations(
                self._operations,
                tenant_id=task.tenant_id,
                actor_user_id=task.actor_user_id,
                execution_id=task.id,
            )
        except TaskOperationError as exc:
            logger.warning(
                "agentic_ready_check_unavailable",
                extra={"execution_id": str(task.id), "code": exc.code},
            )
            return False, payload
        refreshed = advance_watermarks(watermarks, views)
        return all_settled(refreshed), payload_from_watermarks(refreshed)

    async def _continue_in_lease(self, task: TaskExecution, outcome: TaskOutcome) -> bool:
        """结果已全到：落 checkpoint（受租约栅栏保护）后在同一租约里继续执行。

        checkpoint 是恢复的唯一依据：下一段执行按它重建历史、把已就绪结果替换进对应
        `call_id` 的 tool 消息。栅栏拒绝（失约/取消/过期）时不写任何结论，交回收/配置裁决。
        """
        if outcome.checkpoint_state is None or not task.lease_owner:
            return False
        identity = ExecutionIdentity(
            task.tenant_id, task.id, task.lease_owner, task.lease_epoch
        )
        try:
            await TaskCheckpointStore(self._session_factory, identity).persist(
                checkpoint_from_state(outcome.checkpoint_state)
            )
        except AgenticLeaseLost as exc:
            logger.warning(
                "agentic_ready_continue_without_lease",
                extra={"execution_id": str(task.id), "reason": str(exc)},
            )
            return False
        return True

    async def _wait_human(
        self,
        task: TaskExecution,
        outcome: TaskOutcome,
        *,
        now: datetime | None,
    ) -> None:
        """Human 挂起：**同一事务**写 checkpoint、OPEN 提问、WAITING_HUMAN、释放租约与事件。

        design §3.5.8 的口径逐条落在这里：问题 deadline 不晚于 Execution deadline；同 Execution
        最多一个 OPEN（部分唯一索引兜底）；等待状态与打开的问题要么一起生效、要么一起回滚。
        """
        human = outcome.human
        if human is None:
            raise TaskExecutionError(
                "SKILL_RESULT_INVALID", "human wait outcome carries no question", retryable=False
            )
        deadline = min(human.deadline_at, task.deadline_at)
        async with self._session_factory() as session:
            async with session.begin():
                moment = now if now is not None else await database_now(session)
                await self._lock_parent(session, task)
                rowcount = await self._cas(
                    session,
                    task.id,
                    {
                        "status": str(TaskStatus.WAITING_HUMAN),
                        # 契约只在 WAITING_EXTERNAL 上允许 wait_kind/wait_payload。
                        "wait_kind": None,
                        "wait_payload_json": None,
                        "not_before": deadline,
                        "lease_owner": None,
                        "lease_until": None,
                        "update_time": moment,
                    },
                    moment=moment,
                    lease_epoch=task.lease_epoch,
                    require_not_cancelled=True,
                )
                if rowcount != 1:
                    await self._resolve_cas_miss(session, task)
                    return
                interaction = TaskHumanInteraction(
                    tenant_id=task.tenant_id,
                    execution_id=task.id,
                    owner_user_id=task.actor_user_id,
                    agent_id=task.agent_id,
                    interaction_type=HUMAN_INTERACTION_TYPE,
                    status=str(HumanInteractionStatus.OPEN),
                    question=human.question,
                    input_schema=dict(human.input_schema) or None,
                    deadline_at=deadline,
                )
                session.add(interaction)
                await session.flush()
                try:
                    async with session.begin_nested():
                        await enqueue_human_question_outbox(
                            session, task, interaction, moment
                        )
                except Exception:  # noqa: BLE001 - 登记失败不得回滚已确认的等待
                    logger.warning(
                        "task_question_outbox_failed",
                        extra={"task_id": str(task.id)},
                        exc_info=True,
                    )
                await self._persist_wait_checkpoint(session, task, outcome)
                await append_events(
                    session,
                    [
                        TaskEventSeed(
                            tenant_id=task.tenant_id,
                            entity_type=EntityType.EXECUTION,
                            entity_id=task.id,
                            event_type=TaskEventType.WAITING_HUMAN,
                            occurred_at=moment,
                            payload={
                                "interaction_id": str(interaction.id),
                                "question": human.question,
                                "deadline_at": deadline.isoformat(),
                                "attempt": task.attempt,
                            },
                        ),
                        TaskEventSeed(
                            tenant_id=task.tenant_id,
                            entity_type=EntityType.HUMAN,
                            entity_id=interaction.id,
                            event_type=TaskEventType.REQUESTED,
                            occurred_at=moment,
                            payload={
                                "execution_id": str(task.id),
                                "question": human.question,
                                "deadline_at": deadline.isoformat(),
                            },
                        ),
                    ],
                )

    async def _persist_wait_checkpoint(
        self, session: AsyncSession, task: TaskExecution, outcome: TaskOutcome
    ) -> None:
        """挂起边界上的 Kernel checkpoint：与等待状态同一事务（恢复的唯一依据）。"""
        if outcome.checkpoint_state is None:
            return
        next_no = (
            select(func.coalesce(func.max(TaskExecutionCheckpoint.checkpoint_no), 0) + 1)
            .where(
                TaskExecutionCheckpoint.tenant_id == task.tenant_id,
                TaskExecutionCheckpoint.execution_id == task.id,
            )
            .scalar_subquery()
        )
        await session.execute(
            insert(TaskExecutionCheckpoint).values(
                tenant_id=task.tenant_id,
                execution_id=task.id,
                checkpoint_no=next_no,
                state_json=dict(outcome.checkpoint_state),
            )
        )

    async def reclaim_expired(self, *, now: datetime | None = None) -> int:
        """Bounded PG scan; each root tree is settled in its own ordered transaction."""
        async with self._session_factory() as session:
            moment = now if now is not None else await database_now(session)
            tasks = list(
                await session.scalars(
                    select(TaskExecution)
                    .where(
                        TaskExecution.status == str(TaskStatus.RUNNING),
                        TaskExecution.lease_until < moment,
                        TaskExecution.is_deleted.is_(False),
                    )
                    .order_by(
                        TaskExecution.parent_id.is_not(None), TaskExecution.lease_until, TaskExecution.id
                    )
                    .limit(128)
                )
            )
        requeued, expired = 0, 0
        for task in tasks:
            async with self._session_factory() as session, session.begin():
                added, observed = await self._reclaim_task(session, task, moment)
                requeued += added
                expired += observed
        if requeued:
            increment(TASK_RECLAIM_METRIC, requeued)
        if expired:
            increment(TASK_LEASE_EXPIRED_METRIC, expired)
        return requeued

    async def _reclaim_task(
        self, session: AsyncSession, task: TaskExecution, moment: datetime
    ) -> tuple[int, int]:
        await lock_task_tree(session, task)
        locked = await session.scalar(
            select(TaskExecution)
            .where(
                TaskExecution.id == task.id,
                TaskExecution.tenant_id == task.tenant_id,
                TaskExecution.status == str(TaskStatus.RUNNING),
                TaskExecution.lease_until < moment,
                TaskExecution.is_deleted.is_(False),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None:
            return 0, 0
        conditions = (TaskExecution.status == str(TaskStatus.RUNNING), TaskExecution.lease_until < moment)
        change = _reclaim_terminal_change(locked, moment)
        if change is not None:
            event_type = (
                TaskEventType.DEADLINE_EXCEEDED
                if change.error_code == TASK_DEADLINE_EXCEEDED
                else None
            )
            if await write_terminal(
                session, locked, change, moment, conditions=conditions, event_type=event_type
            ):
                if locked.cancel_requested:
                    await cancel_children(session, locked, moment)
                await settle_child(session, locked, moment)
                return 0, 1
            return 0, 0
        await session.execute(
            update(TaskExecution)
            .where(TaskExecution.id == locked.id, TaskExecution.tenant_id == locked.tenant_id, *conditions)
            .values(
                status=str(TaskStatus.QUEUED),
                lease_owner=None,
                lease_until=None,
                not_before=moment + _reclaim_backoff(),
                update_time=moment,
            )
        )
        await append_event(
            session,
            tenant_id=locked.tenant_id,
            entity_type=EntityType.EXECUTION,
            entity_id=locked.id,
            event_type=TaskEventType.RECLAIMED,
            occurred_at=moment,
        )
        return 1, 1

    async def _bounded_outbox_result(
        self, task: TaskExecution, result: dict[str, Any]
    ) -> dict[str, JsonValue] | None:
        """大结果在终态事务前写入内部 TOOL_RESULT Artifact；outbox 只带引用/预览。"""
        text = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        data = text.encode("utf-8")
        if len(data) <= MAX_TOOL_RESULT_BYTES:
            return None
        preview = preview_head_tail(text, head_bytes=2048, tail_bytes=2048)
        reference: dict[str, JsonValue] = {
            "truncated": True,
            "original_bytes": len(data),
            "preview": preview,
        }
        if self._artifacts is None:
            logger.warning(
                "task_result_externalization_unavailable",
                extra={"task_id": str(task.id), "original_bytes": len(data)},
            )
            return reference
        try:
            response = await self._artifacts.write(
                tenant_id=task.tenant_id,
                execution_id=task.id,
                filename=f"tool-result-{task.id}.json",
                media_type="application/json",
                content=data,
                checksum="sha256:" + sha256(data).hexdigest(),
                purpose="TOOL_RESULT",
            )
        except TaskArtifactError as exc:
            logger.warning(
                "task_result_externalization_failed",
                extra={
                    "task_id": str(task.id),
                    "original_bytes": len(data),
                    "error_code": exc.code,
                },
            )
            return reference
        return {
            "artifact": {
                "artifact_id": str(response.artifact_id),
                "size": len(data),
                "checksum": response.checksum,
                "preview": preview,
            }
        }

    async def _handle_success(
        self,
        task: TaskExecution,
        result: dict[str, Any],
        *,
        now: datetime | None,
        result_artifact_id: uuid.UUID | None = None,
        outbox_result: dict[str, JsonValue] | None = None,
    ) -> None:
        change = TerminalChange(
            status=TerminalStatus.COMPLETED,
            result=cast(dict[str, JsonValue], result),
            outbox_result=outbox_result,
            result_artifact_id=result_artifact_id,
        )
        async with self._session_factory() as session, session.begin():
            moment = now if now is not None else await database_now(session)
            if await self._terminal(session, task, change, moment, require_not_cancelled=True):
                return
            # CAS 落败有三种原因，结论各不相同：显式取消 → CANCELLED（即使已过期限）；
            # 过期 → `FAILED(TASK_DEADLINE_EXCEEDED)`；失约 → 无权写任何结论。
            if await self._terminal(
                session,
                task,
                TerminalChange(status=TerminalStatus.CANCELLED, cancel_requested=True),
                moment,
                require_cancel_requested=True,
            ):
                return
            if moment >= task.deadline_at:
                await self._deadline_terminal(session, task, moment)

    async def _handle_failure(
        self,
        task: TaskExecution,
        exc: Exception,
        *,
        now: datetime | None,
        result: dict[str, Any] | None = None,
        execution_started: bool | None = None,
    ) -> None:
        """失败的收尾裁决：确定性错误直接终态；可重试形状按**冻结** retry_safety 分流。"""
        error_code, error_message, retryable = _describe_error(exc)
        outcome = classify_failure(
            retry_safety=task_retry_safety(task.execution_snapshot_json),
            error_code=error_code,
            error_message=error_message,
            retryable=retryable,
            execution_started=execution_started,
        )
        evidence_error = exc if isinstance(exc, TaskExecutionError) else None
        source_error_code = error_code if outcome.error_code != error_code else None
        async with self._session_factory() as session:
            async with session.begin():
                moment = now if now is not None else await database_now(session)
                await self._lock_parent(session, task)
                await self._apply_failure_disposition(
                    session,
                    task,
                    outcome,
                    moment=moment,
                    result=result,
                    source_error_code=source_error_code,
                    evidence_error=evidence_error,
                )

    async def _apply_failure_disposition(
        self,
        session: AsyncSession,
        task: TaskExecution,
        outcome: FailureOutcome,
        *,
        moment: datetime,
        result: dict[str, Any] | None,
        source_error_code: str | None,
        evidence_error: TaskExecutionError | None,
    ) -> None:
        if (
            outcome.disposition is FailureDisposition.RETRY
            and task.attempt < task.max_attempts
        ):
            if await self._schedule_retry(
                session, task, outcome.error_code, outcome.error_message, moment
            ):
                return
        elif await self._mark_failed(
            session,
            task,
            outcome.error_code,
            outcome.error_message,
            moment,
            result=result,
            source_error_code=source_error_code,
            evidence_preview=evidence_error.evidence_preview if evidence_error else "",
            output_truncated=evidence_error.output_truncated if evidence_error else None,
            failure_layer=evidence_error.failure_layer if evidence_error else None,
            exit_code=evidence_error.exit_code if evidence_error else None,
            diagnostic=evidence_error.diagnostic if evidence_error else None,
        ):
            return
        await self._resolve_cas_miss(session, task)

    async def _resolve_cas_miss(self, session: AsyncSession, task: TaskExecution) -> None:
        """仅在写入被拒时取锁后时间。失约不写，明确取消优先于超期。"""
        moment = await database_now(session)
        if await self._terminal(
            session, task,
            TerminalChange(status=TerminalStatus.CANCELLED, cancel_requested=True),
            moment, require_cancel_requested=True,
        ):
            return
        if moment >= task.deadline_at:
            await self._deadline_terminal(session, task, moment)

    async def _mark_deadline_exceeded(self, task: TaskExecution, *, now: datetime | None) -> None:
        async with self._session_factory() as session, session.begin():
            moment = now if now is not None else await database_now(session)
            await self._deadline_terminal(session, task, moment)

    async def _deadline_terminal(
        self, session: AsyncSession, task: TaskExecution, moment: datetime
    ) -> bool:
        """绝对期限的终态口径，领取侧/心跳侧/收尾侧共用：`FAILED(TASK_DEADLINE_EXCEEDED)`。"""
        return await self._terminal(
            session,
            task,
            TerminalChange(
                status=TerminalStatus.FAILED,
                error_code=TASK_DEADLINE_EXCEEDED,
                error_message="task deadline exceeded",
            ),
            moment,
            require_not_cancelled=True,
            event_type=TaskEventType.DEADLINE_EXCEEDED,
        )

    async def _lock_parent(self, session: AsyncSession, task: TaskExecution) -> None:
        await lock_task_tree(session, task)

    async def _schedule_retry(
        self,
        session: AsyncSession,
        task: TaskExecution,
        error_code: str,
        error_message: str,
        moment: datetime,
    ) -> bool:
        not_before = moment + timedelta(seconds=RETRY_BACKOFF_BASE_SEC * 2 ** (task.attempt - 1))
        rowcount = await self._cas(
            session,
            task.id,
            {
                "status": str(TaskStatus.QUEUED),
                "lease_owner": None,
                "lease_until": None,
                "not_before": not_before,
                "error_code": error_code,
                "error_message": error_message,
                "update_time": moment,
            },
            moment=moment,
            lease_epoch=task.lease_epoch,
            require_not_cancelled=True,
        )
        if rowcount != 1:
            return False
        await append_events(
            session,
            [
                TaskEventSeed(
                    tenant_id=task.tenant_id,
                    entity_type=EntityType.EXECUTION,
                    entity_id=task.id,
                    event_type=TaskEventType.QUEUED,
                    occurred_at=moment,
                    payload={
                        "attempt": task.attempt,
                        "not_before": not_before.isoformat(),
                        "error_code": error_code,
                    },
                )
            ],
        )
        return True

    async def _mark_failed(
        self,
        session: AsyncSession,
        task: TaskExecution,
        error_code: str,
        error_message: str,
        moment: datetime,
        *,
        result: dict[str, Any] | None = None,
        evidence_preview: str = "",
        output_truncated: bool | None = None,
        failure_layer: str | None = None,
        exit_code: int | None = None,
        source_error_code: str | None = None,
        diagnostic: Mapping[str, Any] | None = None,
    ) -> bool:
        return await self._terminal(
            session,
            task,
            TerminalChange(
                status=TerminalStatus.FAILED,
                error_code=error_code,
                error_message=error_message,
                result=result,
                evidence_preview=evidence_preview,
                output_truncated=output_truncated,
                failure_layer=failure_layer,
                exit_code=exit_code,
                source_error_code=source_error_code,
                diagnostic=diagnostic,
            ),
            moment,
            require_not_cancelled=True,
        )

    async def _mark_cancelled(self, session: AsyncSession, task: TaskExecution, moment: datetime) -> bool:
        return await self._terminal(
            session, task, TerminalChange(status=TerminalStatus.CANCELLED, cancel_requested=True), moment
        )

    async def _terminal(
        self,
        session: AsyncSession,
        task: TaskExecution,
        change: TerminalChange,
        moment: datetime,
        *,
        require_not_cancelled: bool = False,
        require_cancel_requested: bool = False,
        event_type: TaskEventType | None = None,
    ) -> bool:
        written = await write_terminal(
            session,
            task,
            change,
            moment,
            lease_fence=LeaseFence(
                owner=self._instance_id,
                epoch=task.lease_epoch,
                require_not_cancelled=require_not_cancelled,
                require_cancel_requested=require_cancel_requested,
                # 收尾侧的硬 deadline（RULE-worker-001）：跑过期限的执行不得提交成功结论。
                require_deadline=change.status is TerminalStatus.COMPLETED,
            ),
            event_type=event_type,
            event_payload={"attempt": task.attempt, "error_code": change.error_code},
        )
        if written:
            if change.status is TerminalStatus.CANCELLED:
                await cancel_children(session, task, moment)
            await settle_child(session, task, moment)
        return written

    async def _cas(
        self,
        session: AsyncSession,
        task_id: uuid.UUID,
        values: dict[str, Any],
        *,
        moment: datetime,
        lease_epoch: int,
        require_not_cancelled: bool = False,
    ) -> int:
        now_expr = func.clock_timestamp()
        locked = (
            select(
                TaskExecution.id,
                TaskExecution.lease_until,
                TaskExecution.deadline_at,
                TaskExecution.cancel_requested,
            )
            .where(
                TaskExecution.id == task_id,
                TaskExecution.status == str(TaskStatus.RUNNING),
                TaskExecution.lease_owner == self._instance_id,
                TaskExecution.lease_epoch == lease_epoch,
                TaskExecution.is_deleted.is_(False),
            )
            .with_for_update()
            .cte("locked")
            .prefix_with("MATERIALIZED")
        )
        conditions: list[sa.ColumnElement[bool]] = [
            TaskExecution.id == locked.c.id,
            # 租约失效即失约：即使还没被 reclaim，持有者也不能再写状态，
            # 否则一个卡住后恢复的 Worker 会用过期结果覆盖别人的执行。
            locked.c.lease_until > now_expr,
            locked.c.deadline_at > now_expr,
        ]
        if require_not_cancelled:
            conditions.append(locked.c.cancel_requested.is_(False))
        result = await session.execute(update(TaskExecution).where(*conditions).values(**values))
        return int(cast(CursorResult[Any], result).rowcount)

    async def _mark_cancelled_outcome(self, task: TaskExecution, *, now: datetime | None) -> None:
        async with self._session_factory() as session:
            async with session.begin():
                moment = now if now is not None else await database_now(session)
                await self._mark_cancelled(session, task, moment)

    async def _heartbeat(
        self,
        task_id: uuid.UUID,
        execution: asyncio.Task[dict[str, Any]] | None = None,
        cancelled: asyncio.Event | None = None,
        expired: asyncio.Event | None = None,
        *, lease_epoch: int,
    ) -> None:
        """续租并检查取消标记与绝对期限。

        每 `task_heartbeat_sec` 续租一次并读 PG 取消标记/期限（权威源，Redis 不可用时照常
        生效）；两次续租之间每 `task_cancel_check_sec` 看一眼 `muad:task:cancel:{id}` hint，
        命中就立即读 PG 确认。一旦用户已请求取消、租约已不属于本实例（被回收/已终态），或
        执行跨过了绝对期限，立即叫停本地执行——这就是「检查点停止」。
        """
        step = max(1, min(self._settings.task_cancel_check_sec, self._settings.task_heartbeat_sec))
        batcher = self._heartbeat_batcher
        batcher.register(task_id, lease_epoch, self._cancel_hints)
        try:
            elapsed = 0
            while True:
                await asyncio.sleep(step)
                elapsed += step
                if not batcher.hinted(task_id) and elapsed < self._settings.task_heartbeat_sec:
                    continue
                elapsed = 0
                renewal = await self._renew_with_retry_batch(
                    task_id,
                    lease_epoch=lease_epoch,
                    batcher=batcher,
                )
                if renewal is None:
                    # 有界重试也没拿到续租结论：**退出本任务**（异常交给 run_once 的监督者），
                    # 让「执行器脱离租约监控」这件事不可能发生。
                    raise TaskExecutionError(
                        HEARTBEAT_LOST_CODE, "lease renewal failed and could not be confirmed"
                    )
                if execution is None:
                    continue
                if renewal.cancel_requested:
                    if cancelled is not None:
                        cancelled.set()
                    execution.cancel()
                    return
                if renewal.expired:
                    if expired is not None:
                        expired.set()
                    execution.cancel()
                    return
                if not renewal.owned:
                    if cancelled is not None:
                        cancelled.set()
                    execution.cancel()
                    return
        finally:
            batcher.unregister(task_id)

    async def _renew_with_retry_batch(
        self,
        task_id: uuid.UUID,
        *,
        lease_epoch: int,
        batcher: TaskHeartbeatBatcher,
    ) -> LeaseRenewal | None:
        for attempt in range(HEARTBEAT_RENEW_ATTEMPTS):
            try:
                deadline = asyncio.get_running_loop().time() + TASK_RENEW_TICK_BUDGET_SEC
                return await batcher.renew(
                    task_id,
                    lease_epoch=lease_epoch,
                    lease_sec=float(self._settings.task_lease_sec),
                    fallback=lambda: self._renew_lease(task_id, lease_epoch=lease_epoch),
                    deadline=deadline,
                )
            except Exception:  # noqa: BLE001 - bounded retry matches single-task heartbeat
                logger.warning(
                    "worker_heartbeat_renew_failed",
                    extra={"instance_id": self._instance_id, "attempt": attempt + 1},
                    exc_info=True,
                )
                if attempt + 1 < HEARTBEAT_RENEW_ATTEMPTS:
                    await asyncio.sleep(HEARTBEAT_RENEW_RETRY_SEC)
        return None

    async def _renew_lease(self, task_id: uuid.UUID, *, lease_epoch: int) -> LeaseRenewal:
        """续租并回读取消标记与绝对期限：单条 SQL 锁后按实际时间给出 `LeaseRenewal`。"""
        async with self._session_factory.begin() as session:
            observed = (await session.execute(_RENEW_LEASE, {
                "task_id": task_id,
                "owner": self._instance_id,
                "epoch": lease_epoch,
                "lease_sec": float(self._settings.task_lease_sec),
            })).one_or_none()
        if observed is None:
            return LeaseRenewal(owned=False, cancel_requested=False, expired=False)
        return LeaseRenewal(
            owned=observed.owned,
            cancel_requested=observed.cancel_requested,
            expired=observed.expired,
        )

    async def _stop_heartbeat(self, heartbeat: asyncio.Task[None]) -> None:
        heartbeat.cancel()
        try:
            await heartbeat
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("worker_heartbeat_failed", extra={"instance_id": self._instance_id})
