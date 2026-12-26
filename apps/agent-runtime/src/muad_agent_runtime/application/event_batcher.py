"""进程级事件批量提交：跨 Run 合并锁/序号/INSERT/COMMIT。

背景（2026-10-27 Stage 1 复测）：每事件一次事务（`database_now` + 锁 + 分配 seq + INSERT +
COMMIT）把 PG 打到 90/100 连接、idle-in-tx 88、324 commits/s。这里把同一进程内多个 Run 的
事件在 **10ms / 32 条**窗口内合并成一批：

- 按 conversation_id / run_id 排序加锁（与单条 `lock_run_source` 同序，避免死锁）；
- 锁后取一次 PG 时间，逐 Run 校验 lease/epoch/deadline；
- **Plan B 故障隔离**：某个 Run 失效/会话缺失只失败它自己的 Future，其余事件照常提交；
- 每批一次更新各会话的 `last_seq` 并返回序号区间的上界；
- 一次 `INSERT` + 一次 `COMMIT`；数据库错误才整批回滚。

调用方仍是 `RunService._persist_event`：`await batcher.submit(entry)` 返回 canonical seq；
提交成功后才执行该条目的 `on_commit`（tail 唤醒），失败则把异常交给等待的 Run。
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from muad_agent_core.tools.outcome import visible_nul
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common.db_counters import db_stage_scope
from muad_contracts import canonical_json
from muad_logging import get_logger
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..infrastructure.db_clock import database_now
from ..infrastructure.models.async_tools import RunContinuation
from ..infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunRecord,
)
from ..metrics import (
    EVENT_BATCH_CLOCK_SECONDS,
    EVENT_BATCH_COMMIT_SECONDS,
    EVENT_BATCH_CONTINUATION_LOCK_SECONDS,
    EVENT_BATCH_CONVERSATION_BUCKET,
    EVENT_BATCH_CONVERSATION_LOCK_SECONDS,
    EVENT_BATCH_CONVERSATIONS,
    EVENT_BATCH_CONVERSATIONS_TOTAL,
    EVENT_BATCH_ENQUEUE_SECONDS,
    EVENT_BATCH_EVENTS_TOTAL,
    EVENT_BATCH_FLUSH_SECONDS,
    EVENT_BATCH_FLUSHES_TOTAL,
    EVENT_BATCH_INSERT_SECONDS,
    EVENT_BATCH_LOCK_SECONDS,
    EVENT_BATCH_QUEUE_DEPTH,
    EVENT_BATCH_QUEUE_SECONDS,
    EVENT_BATCH_RUN_BUCKET,
    EVENT_BATCH_RUN_LOCK_SECONDS,
    EVENT_BATCH_RUNS,
    EVENT_BATCH_RUNS_TOTAL,
    EVENT_BATCH_SEQ_SECONDS,
    EVENT_BATCH_SIZE,
    EVENT_BATCH_WAIT_SECONDS,
    EVENT_BATCH_WAKE_SECONDS,
    NUL_REPLACEMENTS_TOTAL,
    record_counter,
    record_gauge,
    record_latency,
)
from .async_tools.continuation_service import ExecutionIdentity, ExecutionLeaseLost
from .run_events import stored_event_payload

logger = get_logger(__name__)
_RUNNING_STATUS = "RUNNING"

#: 一批最多合并的事件数：过大让首事件等待变长，过小摊薄不了事务。
DEFAULT_MAX_BATCH = 32
#: 批窗口：后续事件最多等这么久；首事件/首 delta 走 flush_now 不受影响。
DEFAULT_FLUSH_INTERVAL_SEC = 0.010
#: 有界队列：满了让提交方等待（背压），绝不丢事件。
DEFAULT_QUEUE_SIZE = 2048


@dataclass(slots=True)
class EventBatchEntry:
    """一条待提交事件 + 它所属 Run 的预期执行身份。"""

    tenant_id: str
    conversation_id: uuid.UUID
    run_id: uuid.UUID
    identity: ExecutionIdentity
    event_type: str
    payload: dict[str, Any]
    submission_id: uuid.UUID | None = None
    stream_type: str | None = None
    artifact_id: uuid.UUID | None = None
    source_event_id: uuid.UUID | None = None
    event_id: uuid.UUID | None = None
    #: true = 入队后立刻结束当前批（首事件/首 delta 不等待窗口）。
    flush_now: bool = False
    #: 提交成功后执行（tail 唤醒）；失败不执行，且失败不影响事实写入。
    on_commit: Callable[[CanonicalEvent | None], Awaitable[None]] | None = None


def _batch_bucket(size: int) -> str:
    if size <= 1:
        return "1"
    if size <= 3:
        return "2-3"
    return "4+"


@dataclass(slots=True)
class _BatchGroup:
    """一次原子提交请求：同组事件共享事务、锁与提交结果。"""

    entries: tuple[EventBatchEntry, ...]
    future: asyncio.Future[tuple[int, ...]]
    enqueued_at: float = 0.0


@dataclass(slots=True)
class _Pending:
    entry: EventBatchEntry
    group: _BatchGroup
    index: int
    seq: int | None = None
    error: BaseException | None = None
    event_id: uuid.UUID = field(default_factory=uuid.uuid4)
    skip_insert: bool = False
    delta: CanonicalEvent | None = None


@dataclass(frozen=True, slots=True)
class _RunFence:
    id: uuid.UUID
    tenant_id: str
    conversation_id: uuid.UUID
    status: Any
    lease_owner: str | None
    execution_epoch: int
    lease_until: datetime | None
    deadline_at: datetime | None


def _safe_value(value: object, key: str = "") -> tuple[object, int]:
    if isinstance(value, str):
        count = value.count("\x00")
        if count and (key == "id" or key.endswith("_id")):
            raise ValueError("NUL in event identifier")
        return (visible_nul(value), count) if count else (value, 0)
    if isinstance(value, dict):
        return _safe_payload(value)
    if isinstance(value, (list, tuple)):
        items: list[object] = []
        total = 0
        for item in value:
            clean, count = _safe_value(item, key)
            items.append(clean)
            total += count
        if total:
            return (tuple(items) if isinstance(value, tuple) else items), total
    return value, 0


def _safe_payload(payload: dict[str, object]) -> tuple[dict[str, object], int]:
    """只复制受影响的分支。拒绝非法键，避免替换后覆盖用户已有的同名字段。"""
    result = payload
    total = 0
    for key, value in payload.items():
        if isinstance(key, str) and "\x00" in key:
            raise ValueError("NUL in event key")
        clean, count = _safe_value(value, key if isinstance(key, str) else "")
        if count:
            if result is payload:
                result = payload.copy()
            result[key] = clean
            total += count
    return result, total


def _prepare_entry(entry: EventBatchEntry) -> EventBatchEntry:
    context = {"run_id": str(entry.run_id), "event_type": entry.event_type}
    try:
        payload, count = _safe_payload(entry.payload)
    except ValueError as exc:
        logger.warning("event_nul_rejected", extra=context)
        raise AppError(
            ErrorCode.RUN_EVENT_PERSISTENCE_FAILED, data={"event_type": entry.event_type}
        ) from exc
    if not count:
        return entry
    record_counter(NUL_REPLACEMENTS_TOTAL, count, {"layer": "event"})
    logger.warning("event_nul_sanitized", extra={**context, "nul_count": count})
    return replace(entry, payload=payload)


def _failure_context(batch: Sequence[_Pending], exc: BaseException) -> dict[str, object]:
    """只记录驱动异常类型和 SQLSTATE，异常正文可能含整批 SQL 参数。"""
    original = getattr(exc, "orig", exc)
    driver = original.__cause__ or original
    return {
        "batch_size": len(batch),
        "error_type": type(exc).__name__,
        "driver_error_type": type(driver).__name__,
        "sqlstate": getattr(original, "sqlstate", None) or getattr(driver, "sqlstate", None),
        "run_ids": sorted({str(item.entry.run_id) for item in batch}),
        "event_types": sorted({item.entry.event_type for item in batch}),
    }


class EventBatcher:
    """进程/事件循环级的跨 Run 批量写入器；`submit_group` 的 Future 在 commit 后完成。"""

    def __init__(
        self,
        session_factory: Callable[[], async_sessionmaker[AsyncSession]],
        *,
        max_batch: int = DEFAULT_MAX_BATCH,
        flush_interval_sec: float = DEFAULT_FLUSH_INTERVAL_SEC,
        queue_size: int = DEFAULT_QUEUE_SIZE,
    ) -> None:
        if max_batch < 1:
            raise ValueError("max_batch must be positive")
        if flush_interval_sec <= 0:
            raise ValueError("flush_interval_sec must be positive")
        if queue_size < 1:
            raise ValueError("queue_size must be positive")
        self._session_factory = session_factory
        self._max_batch = max_batch
        self._flush_interval_sec = flush_interval_sec
        self._queue: asyncio.Queue[_BatchGroup] = asyncio.Queue(maxsize=queue_size)
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    async def submit(self, entry: EventBatchEntry) -> int:
        """单条提交（兼容入口）：按单事件组原子提交。"""
        seqs = await self.submit_group((entry,))
        return seqs[0]

    async def submit_group(self, entries: Sequence[EventBatchEntry]) -> tuple[int, ...]:
        """一次提交整个边界组；返回与 entries 一一对应的连续 seq。"""
        if self._closed:
            raise RuntimeError("event batcher is closed")
        items = tuple(_prepare_entry(entry) for entry in entries)
        if not items:
            return ()
        future: asyncio.Future[tuple[int, ...]] = asyncio.get_running_loop().create_future()
        group = _BatchGroup(entries=items, future=future)
        started = time.monotonic()
        status = "failed"
        try:
            try:
                await self._queue.put(group)
            finally:
                group.enqueued_at = time.monotonic()
                record_latency(EVENT_BATCH_ENQUEUE_SECONDS, group.enqueued_at - started)
            if self._closed:
                # A blocked producer can be released by aclose draining the queue.
                self._reject_queued()
            else:
                self._ensure_task()
            result = await future
            status = "ok"
            return result
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            record_latency(EVENT_BATCH_WAIT_SECONDS, time.monotonic() - started, {"status": status})

    def _ensure_task(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run(), name="event-batcher")

    async def _run(self) -> None:
        while True:
            first = await self._queue.get()
            groups = [first]
            total = len(first.entries)
            if not self._group_flush_now(first):
                while total < self._max_batch:
                    try:
                        nxt = self._queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    groups.append(nxt)
                    total += len(nxt.entries)
                    if self._group_flush_now(nxt):
                        break
            await self._flush(groups)

    @staticmethod
    def _group_flush_now(group: _BatchGroup) -> bool:
        return any(entry.flush_now for entry in group.entries)

    @db_stage_scope("event")
    async def _flush(self, groups: Sequence[_BatchGroup]) -> None:
        started = time.monotonic()
        grouped: list[tuple[_BatchGroup, list[_Pending]]] = []
        batch: list[_Pending] = []
        for group in groups:
            record_latency(EVENT_BATCH_QUEUE_SECONDS, started - group.enqueued_at)
            pendings = [
                _Pending(
                    entry=entry, group=group, index=index, event_id=entry.event_id or uuid.uuid4(),
                )
                for index, entry in enumerate(group.entries)
            ]
            grouped.append((group, pendings))
            batch.extend(pendings)
        self._record_batch_metrics(batch)
        committed: list[_Pending] = []
        try:
            async with self._session_factory()() as session:
                lock_started = time.monotonic()
                present, fences = await self._lock_sources(session, batch)
                record_latency(EVENT_BATCH_LOCK_SECONDS, time.monotonic() - lock_started)
                clock_started = time.monotonic()
                now = await database_now(session)
                record_latency(EVENT_BATCH_CLOCK_SECONDS, time.monotonic() - clock_started)
                ready = self._validate(batch, present, fences, now)
                ready = self._filter_group_errors(grouped, ready)
                ready = await self._resolve_idempotent(session, ready)
                ready = self._filter_group_errors(grouped, ready)
                seq_started = time.monotonic()
                await self._assign_sequences(session, ready)
                record_latency(EVENT_BATCH_SEQ_SECONDS, time.monotonic() - seq_started)
                ready = self._filter_group_errors(grouped, ready)
                await self._insert_and_commit(session, ready)
                committed = ready
        except asyncio.CancelledError:
            self._fail_all(grouped, RuntimeError("event batcher closed"))
            raise
        except BaseException as exc:  # noqa: BLE001 —— DB/连接错误整批失败，等待方显式收到
            self._fail_all(grouped, exc)
            logger.warning(
                "event_batch_flush_failed",
                extra=_failure_context(batch, exc),
            )
        finally:
            self._finish(grouped)
            record_latency(EVENT_BATCH_FLUSH_SECONDS, time.monotonic() - started)
        record_counter(EVENT_BATCH_EVENTS_TOTAL, len(committed))
        await self._wake(committed)

    @staticmethod
    async def _insert_and_commit(session: AsyncSession, ready: Sequence[_Pending]) -> None:
        for pending in ready:
            if pending.seq is None or pending.skip_insert:
                continue
            entry = pending.entry
            payload = stored_event_payload(entry.event_type, entry.payload, entry.artifact_id)
            # 只复用扁平正文，独立保存入库载荷，避免调用方后续修改或 JSONB 转换差异。
            local_delta = (
                entry.stream_type == "message.delta"
                and entry.event_type == "ASSISTANT_DELTA"
                and payload.keys() == {"delta", "reply_generation"}
                and isinstance(payload["delta"], str)
                and type(payload["reply_generation"]) is int
            )
            row = CanonicalEvent(
                id=pending.event_id,
                tenant_id=entry.tenant_id,
                conversation_id=entry.conversation_id,
                run_id=entry.run_id,
                seq=pending.seq,
                submission_id=entry.submission_id,
                stream_type=entry.stream_type,
                event_type=entry.event_type,
                payload_json=payload.copy() if local_delta else payload,
                artifact_id=entry.artifact_id,
                source_event_id=entry.source_event_id,
            )
            session.add(row)
            if local_delta and not session.sync_session.expire_on_commit:
                pending.delta = row
        insert_started = time.monotonic()
        try:
            await session.flush()
        finally:
            record_latency(EVENT_BATCH_INSERT_SECONDS, time.monotonic() - insert_started)
        commit_started = time.monotonic()
        try:
            await session.commit()
        finally:
            record_latency(EVENT_BATCH_COMMIT_SECONDS, time.monotonic() - commit_started)

    def _record_batch_metrics(self, batch: Sequence[_Pending]) -> None:
        if not batch:
            return
        run_count = len({p.entry.run_id for p in batch})
        conversation_count = len({p.entry.conversation_id for p in batch})
        record_gauge(EVENT_BATCH_SIZE, len(batch))
        record_gauge(EVENT_BATCH_RUNS, run_count)
        record_gauge(EVENT_BATCH_CONVERSATIONS, conversation_count)
        record_counter(EVENT_BATCH_FLUSHES_TOTAL)
        record_counter(EVENT_BATCH_RUNS_TOTAL, run_count)
        record_counter(EVENT_BATCH_CONVERSATIONS_TOTAL, conversation_count)
        record_counter(EVENT_BATCH_RUN_BUCKET, 1, {"bucket": _batch_bucket(run_count)})
        record_counter(
            EVENT_BATCH_CONVERSATION_BUCKET,
            1,
            {"bucket": _batch_bucket(conversation_count)},
        )
        record_gauge(EVENT_BATCH_QUEUE_DEPTH, self._queue.qsize())

    @staticmethod
    def _fail_all(
        grouped: Sequence[tuple[_BatchGroup, list[_Pending]]], error: BaseException
    ) -> None:
        for _group, pendings in grouped:
            for pending in pendings:
                if pending.error is None:
                    pending.error = error

    @staticmethod
    def _filter_group_errors(
        grouped: Sequence[tuple[_BatchGroup, list[_Pending]]], ready: list[_Pending]
    ) -> list[_Pending]:
        failed: set[int] = set()
        for group, pendings in grouped:
            error = next((p.error for p in pendings if p.error is not None), None)
            if error is None:
                continue
            failed.add(id(group))
            for pending in pendings:
                if pending.error is None:
                    pending.error = error
        return [pending for pending in ready if id(pending.group) not in failed]

    async def _lock_sources(
        self, session: AsyncSession, batch: Sequence[_Pending]
    ) -> tuple[set[tuple[str, uuid.UUID]], dict[uuid.UUID, _RunFence]]:
        """按 conversation → run → continuation 的固定顺序锁住本批全部来源 fence 列。"""
        conversation_ids = sorted({p.entry.conversation_id for p in batch})
        tenant_ids = sorted({p.entry.tenant_id for p in batch})
        run_ids = sorted({p.entry.run_id for p in batch})
        conversation_started = time.monotonic()
        conversation_rows = (
            await session.execute(
                sa.select(Conversation.tenant_id, Conversation.id)
                .where(
                    Conversation.id.in_(conversation_ids),
                    Conversation.tenant_id.in_(tenant_ids),
                    Conversation.is_deleted.is_(False),
                )
                .order_by(Conversation.id)
                .with_for_update()
            )
        ).all()
        record_latency(
            EVENT_BATCH_CONVERSATION_LOCK_SECONDS,
            time.monotonic() - conversation_started,
        )
        present = {
            (str(tenant_id), cast_uuid(conversation_id))
            for tenant_id, conversation_id in conversation_rows
        }
        run_started = time.monotonic()
        run_rows = (
            await session.execute(
                sa.select(
                    RunRecord.id,
                    RunRecord.tenant_id,
                    RunRecord.conversation_id,
                    RunRecord.status,
                    RunRecord.lease_owner,
                    RunRecord.execution_epoch,
                    RunRecord.lease_until,
                    RunRecord.deadline_at,
                )
                .where(RunRecord.id.in_(run_ids), RunRecord.is_deleted.is_(False))
                .order_by(RunRecord.id)
                .with_for_update()
            )
        ).all()
        record_latency(EVENT_BATCH_RUN_LOCK_SECONDS, time.monotonic() - run_started)
        fences = {
            cast_uuid(row.id): _RunFence(
                id=cast_uuid(row.id),
                tenant_id=str(row.tenant_id),
                conversation_id=cast_uuid(row.conversation_id),
                status=row.status,
                lease_owner=row.lease_owner,
                execution_epoch=int(row.execution_epoch),
                lease_until=row.lease_until,
                deadline_at=row.deadline_at,
            )
            for row in run_rows
        }
        continuation_started = time.monotonic()
        await session.execute(
            sa.select(RunContinuation.run_id)
            .where(
                RunContinuation.run_id.in_(run_ids),
                RunContinuation.is_deleted == sa.false(),
            )
            .order_by(RunContinuation.run_id)
            .with_for_update()
        )
        record_latency(
            EVENT_BATCH_CONTINUATION_LOCK_SECONDS,
            time.monotonic() - continuation_started,
        )
        return present, fences

    def _validate(
        self,
        batch: Sequence[_Pending],
        present: set[tuple[str, uuid.UUID]],
        fences: dict[uuid.UUID, _RunFence],
        now: datetime,
    ) -> list[_Pending]:
        """Plan B：失效 Run/缺失会话只失败它所在组；返回可提交条目。"""
        ready: list[_Pending] = []
        for pending in batch:
            entry = pending.entry
            fence = fences.get(entry.run_id)
            if fence is None or (entry.tenant_id, entry.conversation_id) not in present:
                pending.error = ExecutionLeaseLost("event source missing")
                continue
            if fence.tenant_id != entry.tenant_id or fence.conversation_id != entry.conversation_id:
                pending.error = ExecutionLeaseLost("event source mismatch")
                continue
            if (
                str(fence.status) != str(_RUNNING_STATUS)
                or fence.lease_owner != entry.identity.owner
                or fence.execution_epoch != entry.identity.epoch
                or fence.lease_until is None
                or fence.lease_until <= now
                or (fence.deadline_at is not None and fence.deadline_at <= now)
            ):
                pending.error = ExecutionLeaseLost(
                    "execution owner, epoch, lease or absolute deadline rejected"
                )
                continue
            ready.append(pending)
        return ready

    async def _resolve_idempotent(
        self, session: AsyncSession, ready: Sequence[_Pending]
    ) -> list[_Pending]:
        """`source_event_id` 去重：已存在且一致 → 复用 seq；不一致/批内重复 → 整组失败。"""
        source_keys = {
            (pending.entry.tenant_id, pending.entry.source_event_id)
            for pending in ready
            if pending.entry.source_event_id is not None
        }
        existing: dict[tuple[str, uuid.UUID], CanonicalEvent] = {}
        if source_keys:
            rows = (
                await session.execute(
                    sa.select(CanonicalEvent).where(
                        sa.tuple_(CanonicalEvent.tenant_id, CanonicalEvent.source_event_id).in_(source_keys),
                        CanonicalEvent.is_deleted == sa.false(),
                    )
                )
            ).scalars().all()
            existing = {
                (row.tenant_id, cast_uuid(row.source_event_id)): row
                for row in rows
                if row.source_event_id is not None
            }
        seen: set[tuple[str, uuid.UUID]] = set()
        remaining: list[_Pending] = []
        for pending in ready:
            source_id = pending.entry.source_event_id
            if source_id is None:
                remaining.append(pending)
                continue
            key = (pending.entry.tenant_id, source_id)
            row = existing.get(key)
            if row is not None:
                if (
                    row.run_id != pending.entry.run_id
                    or row.event_type != pending.entry.event_type
                    or canonical_json(row.payload_json) != canonical_json(pending.entry.payload)
                ):
                    pending.error = AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
                    continue
                pending.seq = int(row.seq)
                pending.skip_insert = True
                remaining.append(pending)
                continue
            if key in seen:
                pending.error = AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
                continue
            seen.add(key)
            remaining.append(pending)
        return remaining

    async def _assign_sequences(self, session: AsyncSession, ready: Sequence[_Pending]) -> None:
        grouped: dict[tuple[str, uuid.UUID], list[_Pending]] = {}
        for pending in ready:
            if pending.seq is not None:
                continue
            grouped.setdefault(
                (pending.entry.tenant_id, pending.entry.conversation_id), []
            ).append(pending)
        if not grouped:
            return

        allocations = (
            sa.func.unnest(
                sa.bindparam("tenant_ids", type_=sa.ARRAY(sa.String())),
                sa.bindparam("conversation_ids", type_=sa.ARRAY(sa.Uuid())),
                sa.bindparam("event_counts", type_=sa.ARRAY(sa.Integer())),
            )
            .table_valued("tenant_id", "conversation_id", "event_count")
            .render_derived(name="allocations")
        )
        rows = await session.execute(
            sa.update(Conversation)
            .where(
                Conversation.tenant_id == allocations.c.tenant_id,
                Conversation.id == allocations.c.conversation_id,
                Conversation.is_deleted.is_(False),
            )
            .values(last_seq=Conversation.last_seq + allocations.c.event_count, update_time=sa.func.now())
            .returning(Conversation.tenant_id, Conversation.id, Conversation.last_seq)
            .execution_options(synchronize_session=False),
            {
                "tenant_ids": [tenant_id for tenant_id, _ in grouped],
                "conversation_ids": [conversation_id for _, conversation_id in grouped],
                "event_counts": [len(group) for group in grouped.values()],
            },
        )
        last_by_conversation = {
            (tenant_id, conversation_id): last for tenant_id, conversation_id, last in rows.tuples()
        }
        for key, group in grouped.items():
            last = last_by_conversation.get(key)
            if last is None:
                for pending in group:
                    pending.error = ExecutionLeaseLost("conversation missing during allocate")
                continue
            start = int(last) - len(group) + 1
            for offset, pending in enumerate(group):
                pending.seq = start + offset

    @staticmethod
    def _finish(grouped: Sequence[tuple[_BatchGroup, list[_Pending]]]) -> None:
        for group, pendings in grouped:
            if group.future.done():
                continue
            error = next((p.error for p in pendings if p.error is not None), None)
            if error is not None:
                group.future.set_exception(error)
                continue
            if all(p.seq is not None for p in pendings):
                group.future.set_result(
                    tuple(int(p.seq) for p in pendings if p.seq is not None)
                )
            else:
                group.future.set_exception(RuntimeError("event batch produced no sequence"))

    async def _wake(self, committed: Sequence[_Pending]) -> None:
        groups: dict[tuple[str, uuid.UUID], list[_Pending]] = {}
        for pending in committed:
            entry = pending.entry
            groups.setdefault((entry.tenant_id, entry.conversation_id), []).append(pending)
        for key, group in groups.items():
            callback = next((p.entry.on_commit for p in group if p.entry.on_commit is not None), None)
            if callback is None:
                continue
            started = time.monotonic()
            status = "cancelled"
            try:
                # 同会话多行共用一次通知，整体从持久页重放。
                await callback(group[0].delta if len(group) == 1 else None)
                status = "ok"
            except Exception:  # noqa: BLE001 —— 唤醒只是加速，失败降级为 PG 补查
                status = "failed"
                logger.warning("event_batch_wake_failed", extra={"conversation_id": str(key[1])})
            finally:
                record_latency(EVENT_BATCH_WAKE_SECONDS, time.monotonic() - started, {"status": status})

    async def aclose(self) -> None:
        """测试/进程收尾：取消写入任务并让未完成提交显式失败。"""
        self._closed = True
        if self._task is not None:
            task, self._task = self._task, None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._reject_queued()

    def _reject_queued(self) -> None:
        while not self._queue.empty():
            group = self._queue.get_nowait()
            record_latency(EVENT_BATCH_QUEUE_SECONDS, time.monotonic() - group.enqueued_at)
            if not group.future.done():
                group.future.set_exception(RuntimeError("event batcher closed"))

    def cancel(self) -> None:
        """同步收尾（测试 fixture）：只取消任务，不等待；不用于生产 shutdown。"""
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            self._task = None


def cast_uuid(value: Any) -> uuid.UUID:
    """数据库驱动在部分查询形态下回传 str；统一成 UUID 再比较。"""
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


_batchers: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, EventBatcher] = (
    weakref.WeakKeyDictionary()
)


def get_event_batcher(
    session_factory: Callable[[], async_sessionmaker[AsyncSession]] | None = None,
) -> EventBatcher:
    """当前事件循环的进程级 batcher；`session_factory` 由装配根/测试注入。

    RunService 传入自己的模块级 `get_session_factory`（测试会 monkeypatch 它），
    不能在这里直接取 `infrastructure.db` 的全局工厂，否则测试注入的隔离库会被绕过。
    """
    loop = asyncio.get_running_loop()
    batcher = _batchers.get(loop)
    if batcher is None:
        if session_factory is None:
            from ..infrastructure.db import get_session_factory as session_factory
        assert session_factory is not None
        window_ms = float(os.environ.get("EVENT_BATCH_WINDOW_MS", "10"))
        batcher = EventBatcher(
            session_factory,
            flush_interval_sec=max(0.001, window_ms / 1000.0),
        )
        _batchers[loop] = batcher
    return batcher


async def close_event_batcher() -> None:
    """应用 shutdown：关闭当前循环的 batcher（不创建新实例），让未完成提交显式失败。"""
    loop = asyncio.get_running_loop()
    batcher = _batchers.pop(loop, None)
    if batcher is not None:
        await batcher.aclose()


def reset_event_batcher() -> None:
    """测试专用：取消并丢弃 batcher（不等待；sync fixture 里也能调用）。"""
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        batcher = _batchers.pop(loop, None)
        if batcher is not None:
            batcher.cancel()
        return
    for batcher in list(_batchers.values()):
        batcher.cancel()
    _batchers.clear()
