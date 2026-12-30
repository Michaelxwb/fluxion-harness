"""按轮初 PG 时间有界轮转等待项。网络读取在锁外，仅推进新水位或修复缺失回传。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from muad_contracts import TaskStatus, TaskToolOperationView, WaitKind
from muad_logging import get_logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from ..application.agentic.async_results import (
    OperationReader,
    advance_watermarks,
    all_settled,
    payload_from_watermarks,
    read_operations,
    watermarks_from_payload,
)
from ..application.result_repair import repair_result, waiting_candidates
from ..application.task_events import (
    EntityType,
    TaskEventSeed,
    TaskEventType,
    append_events,
)
from ..application.task_service import TERMINAL_STATUSES
from ..infrastructure.models.task import TaskEvent, TaskExecution
from ..infrastructure.task_operation_client import TaskOperationError
from ..infrastructure.wakeup_hint import Wakeup, WakeupListener, WakeupNotifier, publish_wakeup
from ..metrics import mark_loop_progress, record_loop_tick

logger = get_logger("muad_agent_worker.worker.async_sweep")


class AsyncResultSweeper:
    """把 Task-owned 收件箱里的就绪结果推进到等待水位上。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        operations: OperationReader,
        *,
        interval_sec: float,
        batch_size: int = 32,
        wakeup: WakeupListener | None = None,
        notifier: WakeupNotifier | None = None,
    ) -> None:
        if isinstance(batch_size, bool) or batch_size < 1:
            raise ValueError("invalid async result sweep batch size")
        if interval_sec <= 0:
            raise ValueError("invalid async result sweep interval")
        self._session_factory = session_factory
        self._operations = operations
        self._interval_sec = float(interval_sec)
        self._batch_size = batch_size
        self._wakeup = wakeup
        self._notifier = notifier
        self._after: tuple[datetime, UUID] | None = None
        self._until: datetime | None = None

    async def run_forever(self) -> None:
        """独立节拍：单次失败记日志与指标后继续，不杀死循环（同维护循环口径）。"""
        while True:
            try:
                await self.sweep()
            except Exception:
                logger.exception("async_result_sweep_tick_failed")
                record_loop_tick("worker.async_sweep", "failed")
            else:
                record_loop_tick("worker.async_sweep", "ok")
            if self._wakeup is None:
                await asyncio.sleep(self._interval_sec)
            else:
                await self._wakeup.wait(self._interval_sec)

    async def sweep(self, *, now: datetime | None = None) -> int:
        """扫一批等待中的执行；返回推进了水位的行数。"""
        async with self._session_factory() as session:
            query = waiting_candidates(self._batch_size, self._after, self._until)
            candidates = (await session.execute(query)).all()
        if candidates and candidates[-1].has_more:
            last, _, timestamp, _ = candidates[-1]
            self._after = last.update_time, last.id
            self._until = self._until or timestamp
        else:
            self._after = self._until = None
        advanced = 0
        ready = False
        for task, missing, moment, _ in candidates:
            try:
                if missing:
                    await self._repair_missing(task, missing)
                changed, settled = await self._sweep_one(task, now or moment)
                advanced += changed
                ready |= settled
            except TaskOperationError as exc:
                record_loop_tick("worker.async_sweep", "failed")
                logger.warning(
                    "async_result_sweep_read_failed",
                    extra={"execution_id": str(task.id), "tenant_id": task.tenant_id, "code": exc.code},
                )
            except Exception:
                record_loop_tick("worker.async_sweep", "failed")
                logger.warning(
                    "async_result_sweep_row_failed",
                    extra={"execution_id": str(task.id), "tenant_id": task.tenant_id},
                    exc_info=True,
                )
            else:
                mark_loop_progress("worker.async_sweep")
        if ready:
            await publish_wakeup(self._notifier, Wakeup.CLAIM)
        if advanced:
            logger.info("async_result_sweep_advanced", extra={"executions": advanced})
        return advanced

    async def _repair_missing(self, task: TaskExecution, missing: list[UUID | None]) -> None:
        for event_id in missing:
            details = {"execution_id": str(task.id), "tenant_id": task.tenant_id}
            if event_id is None:
                logger.warning("async_result_terminal_missing", extra=details)
                continue
            details["task_event_id"] = str(event_id)
            try:
                async with self._session_factory() as repair, repair.begin():
                    status = await repair_result(
                        repair, tenant_id=task.tenant_id, event_id=event_id, waiting_parent=task.id,
                    )
            except Exception:
                logger.warning("async_result_repair_failed", extra=details, exc_info=True)
                continue
            if status == "UNVERIFIED":
                logger.warning("async_result_unverified", extra=details)

    async def _sweep_one(self, task: TaskExecution, moment: datetime) -> tuple[bool, bool]:
        watermarks = watermarks_from_payload(task.wait_payload_json)
        if not watermarks:
            return False, False
        views = await read_operations(
            self._operations, tenant_id=task.tenant_id, actor_user_id=task.actor_user_id,
            execution_id=task.id, waiting=watermarks,
            on_page=lambda: mark_loop_progress("worker.async_sweep"),
        )
        changed = advance_watermarks(watermarks, views) != watermarks
        if not changed and not any(view.result and view.result.late for view in views.values()):
            return False, False
        return await self._advance(task, views, moment, changed)

    async def _advance(
        self, task: TaskExecution, views: Mapping[str, TaskToolOperationView],
        moment: datetime, changed: bool,
    ) -> tuple[bool, bool]:
        query = select(TaskExecution).options(load_only(
            TaskExecution.id, TaskExecution.tenant_id, TaskExecution.status, TaskExecution.wait_kind,
            TaskExecution.wait_payload_json, TaskExecution.cancel_requested, TaskExecution.update_time,
        )).where(
            TaskExecution.id == task.id, TaskExecution.tenant_id == task.tenant_id,
            TaskExecution.actor_user_id == task.actor_user_id, TaskExecution.is_deleted.is_(False),
        )
        if not changed:
            query = query.where(TaskExecution.status.in_(TERMINAL_STATUSES))
        async with self._session_factory() as session, session.begin():
            row = await session.scalar(query.with_for_update())
            if row is None:
                return False, False
            if (
                row.status != str(TaskStatus.WAITING_EXTERNAL)
                or row.cancel_requested or row.wait_kind != WaitKind.ASYNC_OPERATION.value
            ):
                await self._record_late(session, row, views, moment)
                return False, False
            current = watermarks_from_payload(row.wait_payload_json)
            merged = advance_watermarks(current, views)
            if merged == current:
                return False, False
            row.update_time = max(row.update_time, moment)
            row.wait_payload_json = payload_from_watermarks(merged)
            logger.info(
                "async_result_watermark_advanced",
                extra={
                    "execution_id": str(row.id),
                    "tenant_id": row.tenant_id,
                    "all_settled": all_settled(merged),
                },
            )
            return True, all_settled(merged)

    async def _record_late(
        self,
        session: AsyncSession,
        row: TaskExecution,
        views: Mapping[str, TaskToolOperationView],
        moment: datetime,
    ) -> None:
        """终态执行上迟到的结果只留审计事实：不改状态、不回到 QUEUED、不消耗重试。"""
        if row.status not in TERMINAL_STATUSES:
            return
        seen = set(await session.scalars(
            select(TaskEvent.payload_json["event_id"].as_string()).where(
                TaskEvent.tenant_id == row.tenant_id, TaskEvent.entity_type == EntityType.ASYNC.value,
                TaskEvent.entity_id.in_([view.operation_id for view in views.values()]),
                TaskEvent.event_type == TaskEventType.RESULT_RECEIVED.value,
                TaskEvent.is_deleted.is_(False),
            )
        ))
        seeds = []
        for mark in watermarks_from_payload(row.wait_payload_json):
            view = views.get(mark.call_id)
            if view is None or view.operation_id != mark.operation_id or view.result is None:
                continue
            event = str(view.result.event_id)
            if event in seen or view.result.event_id == mark.consumed_event_id:
                continue
            seeds.append(TaskEventSeed(
                tenant_id=row.tenant_id, entity_type=EntityType.ASYNC, entity_id=view.operation_id,
                event_type=TaskEventType.RESULT_RECEIVED, occurred_at=moment,
                payload={
                    "execution_id": str(row.id), "call_id": mark.call_id, "execution_status": row.status,
                    "terminal_status": view.result.terminal_status.value, "event_id": event, "late": True,
                },
            ))
        if seeds:
            await append_events(session, seeds)
            logger.info(
                "async_result_late_recorded",
                extra={"execution_id": str(row.id), "tenant_id": row.tenant_id, "count": len(seeds)},
            )


__all__ = ["AsyncResultSweeper"]
