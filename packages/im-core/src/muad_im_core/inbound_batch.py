"""One lifetime task per batch, immutable publication and recoverable metadata."""
from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from muad_contracts import AttachmentFailure, InboundEvent
from muad_logging import get_logger

from .inbound_batch_journal import (
    BATCH_STATE_PENDING,
    BATCH_STATE_PUBLISHED,
    BATCH_STATE_PUBLISHING,
    FRAME_MEDIA,
    FRAME_TEXT,
    BatchConflict,
    BatchFrame,
    BatchJournal,
    BatchLease,
    BatchMember,
    BatchRecord,
    BatchSettings,
    RedisBatchJournal,
    record_batch_failure,
)
from .ingress import InboundLeaseLost

logger = get_logger(__name__)


@dataclass(slots=True)
class _Batch:
    id: str
    route: str
    settings: BatchSettings
    deadline: float
    deadline_at: datetime
    lease: BatchLease
    members: dict[str, BatchMember] = field(default_factory=dict)
    wait_for_media: bool = False
    quiet_until: float | None = None
    event: InboundEvent | None = None
    reason: str = "quiet"
    sealed: bool = False
    suspended: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    attempted: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    timer: asyncio.Task[None] | None = None

    async def wait_released(self, on_retry: asyncio.Event | None) -> None:
        if on_retry is not None:
            await self.attempted.wait()
            if not self.released.is_set():
                on_retry.set()
        await self.released.wait()

    def primary(self) -> BatchMember:
        return next((m for m in self.members.values() if m.frame.kind == FRAME_TEXT),
                    next(iter(self.members.values())))

    @property
    def close_at(self) -> float:
        return self.deadline if self.quiet_until is None else min(self.deadline, self.quiet_until)

    @property
    def media_count(self) -> int:
        return sum(m.failure.count if m.failure else m.frame.media_count
                   for m in self.members.values() if m.frame.kind == FRAME_MEDIA)

    @property
    def expected(self) -> int:
        return max(m.frame.expected_media_count for m in self.members.values())

    @property
    def over_limit(self) -> bool:
        return self.media_count > self.settings.max_attachments

    def update_quiet_window(self, now: float) -> None:
        if not self.over_limit and (self.wait_for_media or self.media_count < self.expected
                or any(m.status == "PENDING" for m in self.members.values())):
            self.quiet_until = None
        else:
            quiet_ms = self.settings.quiet_ms
            if any(m.frame.multiple_media for m in self.members.values()):
                quiet_ms = max(quiet_ms, self.settings.multi_quiet_ms)
            self.quiet_until = now + quiet_ms / 1000

    def extend_overflow(self, frame: BatchFrame) -> None:
        for member in self.members.values():
            failure = member.failure
            if failure and failure.code == "ATTACHMENT_COUNT_EXCEEDED":
                member.failure = failure.model_copy(update={"count": failure.count + frame.media_count})
                return
        raise ValueError("overflow batch lacks its count rejection")


class InboundBatchCoordinator:
    def __init__(
        self, *, journal: BatchJournal,
        publish: Callable[[InboundEvent, Sequence[str]], Awaitable[None]],
        clock: Callable[[], float] = time.monotonic,
        retry_sec: float = 1.0, capacity: int = 10_000,
        lease: Callable[[str, str], BatchLease | None],
    ) -> None:
        if retry_sec <= 0 or capacity < 1:
            raise ValueError("batch retry and capacity must be positive")
        self._journal, self._publish, self._clock = journal, publish, clock
        self._retry_sec, self._capacity = retry_sec, capacity
        self._lease = lease
        self._batches: dict[str, _Batch] = {}
        self._active: dict[str, _Batch] = {}
        self._member_index: dict[tuple[str, str, str], str] = {}
        self._registering: set[tuple[BatchLease, tuple[str, str, str]]] = set()
        self._stopped = False

    @property
    def healthy(self) -> bool:
        return all(b.timer is not None and not b.timer.done() for b in self._active.values())

    @property
    def pending_count(self) -> int:
        return len(self._active)

    def _open_batch(self, frame: BatchFrame) -> _Batch | None:
        batch = self._active.get(self._member_index.get(self._identity(frame), ""))
        if batch is None or batch.sealed or batch.over_limit or not self._current(frame, batch.lease):
            return None
        return batch

    def remaining(self, frame: BatchFrame) -> float | None:
        batch = self._open_batch(frame)
        return max(0.0, batch.deadline - self._clock()) if batch else None

    def attachment_limit(self, frame: BatchFrame) -> int | None:
        batch = self._open_batch(frame)
        return batch.settings.max_attachments if batch else None

    def _current(self, frame: BatchFrame, lease: BatchLease) -> bool:
        return self._lease(frame.tenant_id, frame.bot_id) == lease

    async def register(
        self, frame: BatchFrame, settings: BatchSettings, *, wait_for_media: bool = False,
        initial_wait_ms: int | None = None, on_retry: asyncio.Event | None = None,
    ) -> bool:
        lease = self._lease(frame.tenant_id, frame.bot_id)
        if self._stopped or lease is None:
            return False
        # 超限尾帧不驻留成员表。查询去重键至绑定成功之间，同一租约也只能登记一次。
        registration = (lease, self._identity(frame))
        if registration in self._registering:
            return False
        self._registering.add(registration)
        try:
            return await self._register(frame, settings, lease, wait_for_media, initial_wait_ms, on_retry)
        finally:
            self._registering.remove(registration)

    async def _register(
        self, frame: BatchFrame, settings: BatchSettings, lease: BatchLease, wait_for_media: bool,
        initial_wait_ms: int | None, on_retry: asyncio.Event | None,
    ) -> bool:
        if await self._duplicate(frame, lease):
            return False
        route = frame.route
        while not self._stopped:
            batch = self._batches.get(route)
            if batch is None:
                if len(self._active) >= self._capacity:
                    raise RuntimeError("inbound batch capacity exceeded")
                batch = self._new_batch(settings, route, lease, initial_wait_ms)
                batch.wait_for_media = wait_for_media and frame.kind == FRAME_TEXT
            async with batch.lock:
                if batch.lease != lease or not self._current(frame, lease):
                    return False
                if batch.suspended or self._identity(frame) in self._member_index:
                    return False
                now = self._clock()
                if batch.members:
                    self._seal_if_due(batch, now)
                    if not batch.sealed and frame.kind == FRAME_TEXT and any(
                        member.frame.kind == FRAME_TEXT for member in batch.members.values()
                    ):
                        self._seal(batch, "second_text")
                if batch.sealed:
                    batch.wake.set()
                else:
                    overflow_id = self._add_member(batch, frame, now)
                    if not await self._save(batch, overflow_id=overflow_id):
                        return False
                    return not batch.over_limit and not batch.suspended and self._current(frame, lease)
            # 旧批次由自己的定时器发布。释放锁后再等，下一次登记重新取当前路由。
            await batch.wait_released(on_retry)
            if batch.suspended or frame.message_id in batch.members:
                return False
        return False

    def _add_member(self, batch: _Batch, frame: BatchFrame, now: float) -> str | None:
        if frame.kind == FRAME_MEDIA and batch.over_limit:
            batch.extend_overflow(frame)
            batch.update_quiet_window(now)
            batch.wake.set()
            return frame.message_id
        if frame.kind == FRAME_MEDIA and batch.members and not batch.media_count:
            # 仅首个媒体可以切换一次期限。新截止点随本次登记写入 journal。
            batch.wait_for_media = False
            batch.deadline = now + batch.settings.max_wait_ms / 1000
            batch.deadline_at = datetime.now(UTC) + timedelta(milliseconds=batch.settings.max_wait_ms)
        # 文字随帧登记即就绪，只有需要取件的媒体才有第二次写入。
        member = BatchMember(frame=frame, status="READY" if frame.kind == FRAME_TEXT else "PENDING")
        batch.members[frame.message_id] = member
        self._batches[batch.route] = batch
        self._active[batch.id] = batch
        self._member_index[self._identity(frame)] = batch.id
        if frame.kind == FRAME_MEDIA and batch.over_limit:
            member.failure = AttachmentFailure(
                key=f"{frame.message_id}#overflow", code="ATTACHMENT_COUNT_EXCEEDED", count=frame.media_count,
                count_limit=batch.settings.max_attachments,
            )
            member.status = "FAILED"
        batch.update_quiet_window(now)
        self._arm(batch)
        return None

    async def complete(self, event: InboundEvent) -> None:
        identity = (event.tenant_id, event.bot_id, event.external_message_id)
        await self._settle(identity, event)

    async def fail(self, frame: BatchFrame, code: str) -> None:
        failure = AttachmentFailure(key=f"{frame.message_id}#0", code=code, count=frame.media_count)
        await self._settle(self._identity(frame), failure)

    async def _settle(
        self, identity: tuple[str, str, str], result: InboundEvent | AttachmentFailure,
    ) -> None:
        batch = self._active.get(self._member_index.get(identity, ""))
        if batch is None:
            return
        async with batch.lock:
            now = self._clock()
            if batch.suspended or batch.sealed:
                return
            if self._seal_if_due(batch, now):
                batch.wake.set()
                return
            member = batch.members[identity[2]]
            if member.status != "PENDING" or not self._current(member.frame, batch.lease):
                return
            if isinstance(result, AttachmentFailure):
                member.failure = result
                member.status = "FAILED"
            else:
                member.event = result
                member.status = "FAILED" if result.attachment_failures else "READY"
            if not batch.over_limit:
                batch.update_quiet_window(now)
            batch.wake.set()
            await self._save(batch)

    async def defer(self, frame: BatchFrame, event: InboundEvent) -> None:
        """A failed direct send uses the same fenced journal and retry timer as a sealed batch."""
        lease = self._lease(frame.tenant_id, frame.bot_id)
        if self._stopped or lease is None:
            raise InboundLeaseLost
        if len(self._active) >= self._capacity:
            raise RuntimeError("inbound batch capacity exceeded")
        batch = self._new_batch(BatchSettings(0, 0, frame.media_count), frame.publication_route, lease)
        self._add_member(batch, frame, self._clock())
        batch.event, batch.sealed, batch.reason = event, True, "backpressure"
        batch.attempted.set()
        await batch.released.wait()

    async def flush_route(
        self, frame: BatchFrame, reason: str, *, on_retry: asyncio.Event | None = None,
    ) -> None:
        route = frame.publication_route
        if route != frame.route:
            # A stop waits for the preceding ordinary publication attempt, never for its retries.
            await self._flush(frame.route, reason, first_only=True)
        await self._flush(route, reason, first_only=False, on_retry=on_retry)

    async def _flush(
        self, route: str, reason: str, *, first_only: bool, on_retry: asyncio.Event | None = None,
    ) -> None:
        batch = self._batches.get(route)
        if batch is not None:
            async with batch.lock:
                if not self._seal_if_due(batch, self._clock()):
                    self._seal(batch, reason)
                batch.wake.set()
            if first_only:
                await batch.attempted.wait()
            else:
                await batch.wait_released(on_retry)

    async def flush_all(self) -> None:
        self._stopped = True
        batches = list(self._active.values())
        for batch in batches:
            async with batch.lock:
                self._seal(batch, "shutdown")
                batch.wake.set()
        tasks = [b.timer for b in batches if b.timer is not None]
        if tasks:
            await asyncio.gather(*tasks)

    async def suspend_bot(self, tenant_id: str, bot_id: str) -> None:
        batches = [b for b in self._active.values()
                   if (b.primary().frame.tenant_id, b.primary().frame.bot_id) == (tenant_id, bot_id)]
        tasks = [b.timer for b in batches if b.timer is not None]
        for batch in batches:
            batch.suspended = True
            batch.attempted.set()
            batch.released.set()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for batch in batches:
            self._forget(batch)

    async def recover(self, tenant_id: str, bot_id: str) -> None:
        lease = self._lease(tenant_id, bot_id)
        if lease is None:
            return
        for record in await self._journal.unfinished(tenant_id=tenant_id, bot_id=bot_id):
            self._resume(record, lease)

    def _resume(self, record: BatchRecord, lease: BatchLease) -> None:
        if record.batch_id in self._active or self._stopped:
            return
        try:
            batch = self._restore(record, lease)
        except ValueError:
            record_batch_failure("incomplete_journal")
            return
        if not self._current(batch.primary().frame, lease):
            return
        if len(self._active) >= self._capacity:
            raise RuntimeError("batch recovery capacity exceeded")
        self._active[batch.id] = batch
        # Recovery seals pending members too. Keep their place ahead of new publications.
        self._batches[batch.route] = batch
        for member in batch.members.values():
            self._member_index[self._identity(member.frame)] = batch.id
        self._arm(batch)

    def _restore(self, record: BatchRecord, lease: BatchLease) -> _Batch:
        if not record.member_states or record.settings is None or record.deadline_at is None:
            raise ValueError("journal lacks recoverable input")
        batch = _Batch(
            id=record.batch_id, route=record.member_states[0].frame.publication_route,
            settings=record.settings, lease=lease, deadline_at=record.deadline_at,
            deadline=self._clock() + max(0.0, (record.deadline_at - datetime.now(UTC)).total_seconds()),
            members={m.frame.message_id: m.model_copy(deep=True) for m in record.member_states},
        )
        if record.state == BATCH_STATE_PUBLISHING and record.event is not None:
            batch.event, batch.sealed = record.event, True
        else:
            self._seal(batch, "recovery")
        return batch

    async def _duplicate(self, frame: BatchFrame, lease: BatchLease) -> bool:
        if self._identity(frame) in self._member_index:
            return True
        batch_id = await self._journal.member_batch(
            tenant_id=frame.tenant_id, bot_id=frame.bot_id, message_id=frame.message_id)
        if batch_id is None:
            return False
        record = await self._journal.load(tenant_id=frame.tenant_id, bot_id=frame.bot_id, batch_id=batch_id)
        if record is None:
            raise ValueError("batch member binding has no journal")
        if record.state != BATCH_STATE_PUBLISHED:
            self._resume(record, lease)
        return True

    def _new_batch(
        self, settings: BatchSettings, route: str, lease: BatchLease, initial_wait_ms: int | None = None,
    ) -> _Batch:
        wait_ms = settings.max_wait_ms if initial_wait_ms is None else initial_wait_ms
        return _Batch(id=uuid.uuid4().hex, settings=settings, route=route, lease=lease,
                      deadline=self._clock() + wait_ms / 1000,
                      deadline_at=datetime.now(UTC) + timedelta(milliseconds=wait_ms))

    @staticmethod
    def _identity(frame: BatchFrame) -> tuple[str, str, str]:
        return frame.tenant_id, frame.bot_id, frame.message_id

    def _seal_if_due(self, batch: _Batch, now: float) -> bool:
        if not batch.sealed and now >= batch.close_at:
            self._seal(batch, "max_wait" if now >= batch.deadline else "quiet")
        return batch.sealed

    def _seal(self, batch: _Batch, reason: str) -> None:
        if batch.sealed:
            return
        code = "ATTACHMENT_FETCH_TIMEOUT" if reason == "max_wait" else "ATTACHMENT_FETCH_FAILED"
        for member in batch.members.values():
            if member.status == "PENDING":
                if member.frame.kind == FRAME_TEXT:
                    # 文字已随登记持久化，接管时无需取件。
                    member.status = "READY"
                    continue
                member.failure = AttachmentFailure(
                    key=f"{member.frame.message_id}#0", code=code, count=member.frame.media_count,
                )
                member.status = "FAILED"
        batch.sealed, batch.reason = True, reason
        batch.event = self._merge(batch, code)

    @staticmethod
    def _merge(batch: _Batch, missing_code: str) -> InboundEvent:
        primary = batch.primary()
        events = [m.event for m in batch.members.values() if m.event is not None]
        failures = [f for event in events for f in event.attachment_failures]
        failures.extend(m.failure for m in batch.members.values() if m.failure is not None)
        failures = list({f.key: f for f in failures}.values())
        attachments = tuple(ref for event in events for ref in event.attachments)
        expected = max(batch.expected, batch.media_count)
        received = len(attachments) + sum(f.count for f in failures)
        if expected > batch.settings.max_attachments and not failures:
            failures.append(AttachmentFailure(
                key=f"{primary.frame.message_id}#overflow", code="ATTACHMENT_COUNT_EXCEEDED",
                count=expected - received, count_limit=batch.settings.max_attachments,
            ))
        elif received < expected <= batch.settings.max_attachments:
            failures.extend(
                AttachmentFailure(key=f"{primary.frame.message_id}#{i}", code=missing_code)
                for i in range(received, expected)
            )
        text = "\n".join(
            member.frame.text
            for member in batch.members.values()
            if member.frame.text
        )
        return InboundEvent(
            event_id=uuid.uuid4(), channel=primary.frame.channel, tenant_id=primary.frame.tenant_id,
            bot_id=primary.frame.bot_id, external_message_id=primary.frame.message_id,
            external_conversation_id=primary.frame.external_conversation_id,
            external_user_id=primary.frame.external_user_id, text=text,
            attachments=attachments,
            attachment_keys=tuple(f.key for f in failures), attachment_failures=tuple(failures),
            reply_ref=primary.frame.reply_ref,
            received_at=primary.event.received_at if primary.event is not None else primary.frame.received_at,
            require_complete_attachments=expected > 1 or (expected > 0 and bool(text.strip())),
        )

    async def _save(
        self, batch: _Batch, *, published: bool = False, overflow_id: str | None = None,
    ) -> bool:
        frame = batch.primary().frame
        if batch.suspended or not self._current(frame, batch.lease):
            self._suspend(batch, "lease_changed")
            return False
        record = BatchRecord(
            batch_id=batch.id,
            state="PUBLISHED" if published else ("PUBLISHING" if batch.sealed else "PENDING"),
            primary_message_id=frame.message_id, members=tuple(batch.members),
            member_states=tuple(batch.members.values()), settings=batch.settings,
            deadline_at=batch.deadline_at, event=batch.event, overflow_id=overflow_id)
        try:
            await self._journal.save(tenant_id=frame.tenant_id, bot_id=frame.bot_id,
                                     lease=batch.lease, payload=record)
        except (InboundLeaseLost, BatchConflict) as exc:
            self._suspend(batch, type(exc).__name__)
            return False
        return True

    def _suspend(self, batch: _Batch, reason: str) -> None:
        record_batch_failure(reason)
        batch.suspended = True
        batch.attempted.set()
        batch.released.set()
        batch.wake.set()
        self._forget(batch)

    def _arm(self, batch: _Batch) -> None:
        if batch.timer is None:
            batch.timer = asyncio.create_task(self._run(batch), name=f"inbound.batch:{batch.id}")
            batch.timer.add_done_callback(lambda task: self._batch_done(batch, task))
        batch.wake.set()

    def _batch_done(self, batch: _Batch, task: asyncio.Task[None]) -> None:
        error = None if task.cancelled() else task.exception()
        if self._active.get(batch.id) is batch and not batch.suspended and not self._stopped:
            record_batch_failure(type(error).__name__ if error else "unexpected_batch_exit")
            logger.error("inbound_batch_task_stopped batch_id=%s", batch.id)

    async def _run(self, batch: _Batch) -> None:
        try:
            while self._active.get(batch.id) is batch:
                batch.wake.clear()
                delay = self._remaining(batch)
                if delay <= 0:
                    await self._attempt(batch)
                    delay = self._retry_sec if batch.sealed else self._remaining(batch)
                if self._active.get(batch.id) is batch:
                    try:
                        await asyncio.wait_for(batch.wake.wait(), timeout=delay)
                    except TimeoutError:
                        continue
        except asyncio.CancelledError:
            logger.warning("inbound_batch_suspended batch_id=%s", batch.id)
            raise

    def _remaining(self, batch: _Batch) -> float:
        return 0.0 if batch.sealed else max(0.0, batch.close_at - self._clock())

    async def _attempt(self, batch: _Batch) -> None:
        try:
            async with batch.lock:
                frame = batch.primary().frame
                if batch.suspended or not self._seal_if_due(batch, self._clock()):
                    return
                if not await self._save(batch):
                    return
            if batch.suspended or not self._current(frame, batch.lease):
                raise InboundLeaseLost
            if batch.event is None:
                raise ValueError("sealed batch has no event")
            await self._publish(batch.event, tuple(batch.members))
            if not await self._save(batch, published=True):
                return
        except InboundLeaseLost:
            self._suspend(batch, "lease_changed")
            return
        except Exception as exc:  # noqa: BLE001 - retry the same immutable event
            record_batch_failure(type(exc).__name__)
            logger.error("inbound_batch_publish_failed batch_id=%s reason=%s", batch.id, batch.reason)
            return
        finally:
            if batch.sealed:
                batch.attempted.set()
        batch.released.set()
        self._forget(batch)
        logger.info("inbound_batch_flush batch_id=%s primary=%s members=%s reason=%s",
                    batch.id, batch.event.external_message_id, len(batch.members), batch.reason)

    def _forget(self, batch: _Batch) -> None:
        # A late journal reply may arrive after another lease restored the same batch ID.
        if self._active.get(batch.id) is not batch:
            return
        del self._active[batch.id]
        if self._batches.get(batch.route) is batch:
            self._batches.pop(batch.route)
        for member in batch.members.values():
            identity = self._identity(member.frame)
            if self._member_index.get(identity) == batch.id:
                del self._member_index[identity]


__all__ = ["BATCH_STATE_PENDING", "BATCH_STATE_PUBLISHED", "BATCH_STATE_PUBLISHING", "BatchFrame",
           "BatchJournal", "BatchLease", "BatchSettings", "InboundBatchCoordinator", "RedisBatchJournal",
           "FRAME_MEDIA", "FRAME_TEXT"]
