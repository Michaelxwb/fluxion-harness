"""`task.message_outbox` 消费者（design §4.6）：把 Task 终态消息交给 Runtime。

- 领取只动 **PENDING + 到期 + 租约空闲** 的行；`attempts` 在预留时自增，崩溃不丢退避预算。
- Runtime 明确受理（含幂等重放）→ `APPLIED`；明确终态拒绝 → `FAILED`；没有结论 → 退避重试。
- 路由永久失效时同事务把来源 Schedule 置 `NEEDS_ATTENTION` 并写审计事件。
- 发送是 Runtime `message_delivery` 的事：本循环只负责“交出去”，不判断用户是否收到。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from muad_api import inc_counter
from muad_common import SharedSettings
from muad_contracts import MessageDeliveryEnqueueRequest
from muad_contracts.platform_settings import PlatformSettings
from muad_logging import get_logger
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..application.ports import NullPlatformSettingsClient, PlatformSettingsClient
from ..application.schedule_attention import flag_schedule_attention
from ..application.task_message_outbox import (
    OUTBOX_PENDING,
    OUTBOX_PREPARING,
    OutboxPrepareError,
    rebuild_outbox_payload,
)
from ..infrastructure.models.task import TaskMessageOutbox
from ..infrastructure.wakeup_hint import WakeupListener
from ..metrics import MESSAGE_OUTBOX_SETTINGS_FAILURES_METRIC, record_loop_tick
from .message_outbox_client import (
    MessageOutboxClientProtocol,
    MessageOutboxRejected,
    MessageOutboxTransportError,
)

logger = get_logger(__name__)

OUTBOX_APPLIED = "APPLIED"
OUTBOX_FAILED = "FAILED"
#: 预留租约：远大于一次 HTTP 受理；进程崩溃后由租约过期接管。
OUTBOX_LEASE_SEC = 300
#: 没有结论时的退避上限；设置不可读时也用这个固定值，不猜租户策略。
MAX_BACKOFF_SEC = 3600
SETTINGS_RETRY_SEC = 30
SETTINGS_FAILURE_WARN_THRESHOLD = 5
CODE_SETTINGS_UNAVAILABLE = "PLATFORM_SETTINGS_UNAVAILABLE"
CODE_PAYLOAD_INVALID = "MESSAGE_OUTBOX_PAYLOAD_INVALID"
CODE_ATTEMPTS_EXHAUSTED = "MESSAGE_OUTBOX_ATTEMPTS_EXHAUSTED"
CODE_PREPARE_EXHAUSTED = "MESSAGE_OUTBOX_PREPARE_EXHAUSTED"
CODE_BATCH_ITEM_TOO_LARGE = "MESSAGE_OUTBOX_ITEM_TOO_LARGE"
CODE_RESULT_MISSING = "MESSAGE_OUTBOX_RESULT_MISSING"
CODE_LEASE_LOST = "MESSAGE_OUTBOX_LEASE_LOST"
CODE_TRANSPORT = "MESSAGE_DELIVERY_TRANSPORT_ERROR"
#: 路由失效的业务码：终态失败并把来源 Schedule 置 NEEDS_ATTENTION。
ROUTE_UNAVAILABLE_CODES = frozenset(
    {"SCHEDULE_DELIVERY_UNSUPPORTED", "BOT_NOT_FOUND", "FORBIDDEN", "DELIVERY_ROUTE_UNAVAILABLE"}
)


@dataclass(frozen=True, slots=True)
class OutboxOutcome:
    outbox_id: uuid.UUID
    task_id: uuid.UUID
    applied: bool
    error_code: str | None


@dataclass(frozen=True, slots=True)
class _ClaimedOutbox:
    outbox_id: uuid.UUID
    tenant_id: str
    task_id: uuid.UUID
    message_key: str
    kind: str
    target_key: str
    route_json: dict[str, Any]
    payload_json: dict[str, Any]
    attempts: int
    attempts_before: int
    status: str = OUTBOX_PENDING
    prepare_attempts: int = 0
    prepare_before: int = 0


class TaskMessageOutboxLoop:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: MessageOutboxClientProtocol,
        settings: SharedSettings | None = None,
        *,
        settings_client: PlatformSettingsClient | None = None,
        lease_owner: str | None = None,
        wakeup: WakeupListener | None = None,
    ) -> None:
        self._sessions = session_factory
        self._client = client
        self._settings = settings or SharedSettings()
        self._settings_client: PlatformSettingsClient = (
            settings_client or NullPlatformSettingsClient()
        )
        self._owner = lease_owner or f"message-outbox-{uuid.uuid4()}"
        #: 进程内连续设置失败计数；成功即清零，不跨进程持久化。
        self._settings_failures: dict[str, int] = {}
        #: 租户轮转游标：每轮只推进一个租户，慢租户不能饿死其它租户。
        self._tenant_cursor: str | None = None
        self._wakeup = wakeup

    async def run_forever(self) -> None:
        while True:
            try:
                outcomes = await self.run_batch()
                if outcomes:
                    # 每批完成即心跳：慢批次不能等整轮结束才证明循环还活着。
                    record_loop_tick("worker.message_outbox", "ok")
            except Exception:
                record_loop_tick("worker.message_outbox", "failed")
                logger.exception("message_outbox_loop_tick_failed")
            else:
                record_loop_tick("worker.message_outbox", "ok")
            if self._wakeup is None:
                await asyncio.sleep(self._settings.delivery_poll_interval_sec)
            else:
                await self._wakeup.wait(self._settings.delivery_poll_interval_sec)

    async def run_once(self, *, now: datetime | None = None) -> OutboxOutcome | None:
        moment = now or datetime.now(UTC)
        claimed = await self._claim(moment)
        if claimed is None:
            return None
        platform = await self._platform_for(claimed.tenant_id)
        if platform is None:
            await self._schedule_settings_retry(
                claimed,
                moment=moment,
                code=CODE_SETTINGS_UNAVAILABLE,
                delay_sec=SETTINGS_RETRY_SEC,
            )
            return OutboxOutcome(
                outbox_id=claimed.outbox_id,
                task_id=claimed.task_id,
                applied=False,
                error_code=CODE_SETTINGS_UNAVAILABLE,
            )
        task_settings = platform.task
        if claimed.attempts > task_settings.delivery_max_attempts:
            return await self._mark_failed(
                claimed, moment=moment, code=CODE_ATTEMPTS_EXHAUSTED
            )
        try:
            request = MessageDeliveryEnqueueRequest.model_validate(
                {
                    "tenant_id": claimed.tenant_id,
                    "owner_type": "TASK",
                    "owner_id": claimed.task_id,
                    "message_key": claimed.message_key,
                    "kind": claimed.kind,
                    "target_key": claimed.target_key,
                    "route": claimed.route_json,
                    "payload": claimed.payload_json,
                }
            )
        except ValueError:
            return await self._mark_failed(
                claimed, moment=moment, code=CODE_PAYLOAD_INVALID
            )
        try:
            await self._client.enqueue(
                tenant_id=claimed.tenant_id, request=request
            )
        except MessageOutboxTransportError:
            return await self._retry_or_fail(
                claimed,
                moment=moment,
                code=CODE_TRANSPORT,
                base_sec=task_settings.delivery_backoff_base_sec,
                max_attempts=task_settings.delivery_max_attempts,
            )
        except MessageOutboxRejected as exc:
            if exc.retryable:
                return await self._retry_or_fail(
                    claimed,
                    moment=moment,
                    code=exc.code,
                    base_sec=task_settings.delivery_backoff_base_sec,
                    max_attempts=task_settings.delivery_max_attempts,
                )
            return await self._mark_failed(claimed, moment=moment, code=exc.code)
        await self._mark_applied(claimed, moment)
        return OutboxOutcome(
            outbox_id=claimed.outbox_id,
            task_id=claimed.task_id,
            applied=True,
            error_code=None,
        )

    async def run_batch(self, *, now: datetime | None = None) -> list[OutboxOutcome]:
        """按租户轮转领取一批：一次设置、锁外联网、按三元组逐项结算。"""
        moment = now or datetime.now(UTC)
        tenant_id = await self._next_tenant(moment)
        if tenant_id is None:
            return []
        claimed = await self._claim_batch(
            tenant_id, moment, limit=self._settings.delivery_batch_size
        )
        if not claimed:
            return []
        platform = await self._platform_for(tenant_id)
        if platform is None:
            for row in claimed:
                await self._schedule_settings_retry(
                    row,
                    moment=moment,
                    code=CODE_SETTINGS_UNAVAILABLE,
                    delay_sec=SETTINGS_RETRY_SEC,
                )
            return [_outcome(row, applied=False, code=CODE_SETTINGS_UNAVAILABLE) for row in claimed]
        task_settings = platform.task
        outcomes: list[OutboxOutcome] = []
        pending: list[_ClaimedOutbox] = []
        for row in claimed:
            if row.status != OUTBOX_PREPARING:
                pending.append(row)
                continue
            prepared, outcome = await self._prepare(
                row,
                moment=moment,
                max_attempts=task_settings.delivery_max_attempts,
                base_sec=task_settings.delivery_backoff_base_sec,
                locale=platform.locale.default_locale,
            )
            if outcome is not None:
                outcomes.append(outcome)
            if prepared is not None:
                pending.append(prepared)
        ready: list[tuple[_ClaimedOutbox, MessageDeliveryEnqueueRequest]] = []
        for row in pending:
            if row.attempts > task_settings.delivery_max_attempts:
                outcomes.append(
                    await self._mark_failed(row, moment=moment, code=CODE_ATTEMPTS_EXHAUSTED)
                )
                continue
            try:
                request = MessageDeliveryEnqueueRequest.model_validate(
                    {
                        "tenant_id": row.tenant_id,
                        "owner_type": "TASK",
                        "owner_id": row.task_id,
                        "message_key": row.message_key,
                        "kind": row.kind,
                        "target_key": row.target_key,
                        "route": row.route_json,
                        "payload": row.payload_json,
                    }
                )
            except ValueError:
                outcomes.append(
                    await self._mark_failed(row, moment=moment, code=CODE_PAYLOAD_INVALID)
                )
                continue
            ready.append((row, request))
        outcomes.extend(
            await self._hand_over(
                tenant_id,
                ready,
                moment=moment,
                base_sec=task_settings.delivery_backoff_base_sec,
                max_attempts=task_settings.delivery_max_attempts,
            )
        )
        return outcomes

    async def _next_tenant(self, moment: datetime) -> str | None:
        async with self._sessions() as session:
            tenants = list(
                await session.scalars(
                    select(TaskMessageOutbox.tenant_id)
                    .where(*self._due_conditions(moment))
                    .distinct()
                    .order_by(TaskMessageOutbox.tenant_id)
                )
            )
        if not tenants:
            self._tenant_cursor = None
            return None
        cursor = self._tenant_cursor
        tenant = next((item for item in tenants if cursor is None or item > cursor), tenants[0])
        self._tenant_cursor = tenant
        return tenant

    async def _claim_batch(
        self, tenant_id: str, moment: datetime, *, limit: int
    ) -> list[_ClaimedOutbox]:
        async with self._sessions() as session, session.begin():
            rows = list(
                await session.scalars(
                    select(TaskMessageOutbox)
                    .where(
                        TaskMessageOutbox.tenant_id == tenant_id,
                        *self._due_conditions(moment),
                    )
                    .order_by(
                        TaskMessageOutbox.next_attempt_at,
                        TaskMessageOutbox.create_time,
                        TaskMessageOutbox.id,
                    )
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            claimed: list[_ClaimedOutbox] = []
            for row in rows:
                attempts_before = int(row.attempts)
                prepare_before = int(row.prepare_attempts)
                if row.status == OUTBOX_PREPARING:
                    row.prepare_attempts += 1
                else:
                    row.attempts += 1
                row.lease_owner = self._owner
                row.lease_until = moment + timedelta(seconds=OUTBOX_LEASE_SEC)
                row.update_time = moment
                claimed.append(
                    _ClaimedOutbox(
                        outbox_id=row.id,
                        tenant_id=row.tenant_id,
                        task_id=row.task_id,
                        message_key=row.message_key,
                        kind=row.kind,
                        target_key=row.target_key,
                        route_json=dict(row.route_json or {}),
                        payload_json=dict(row.payload_json or {}),
                        attempts=int(row.attempts),
                        attempts_before=attempts_before,
                        status=row.status,
                        prepare_attempts=int(row.prepare_attempts),
                        prepare_before=prepare_before,
                    )
                )
            return claimed

    def _due_conditions(self, moment: datetime) -> tuple[Any, ...]:
        return (
            TaskMessageOutbox.status.in_((OUTBOX_PREPARING, OUTBOX_PENDING)),
            TaskMessageOutbox.next_attempt_at <= moment,
            TaskMessageOutbox.is_deleted.is_(False),
            or_(
                TaskMessageOutbox.lease_until.is_(None),
                TaskMessageOutbox.lease_until < moment,
            ),
        )

    async def _prepare(
        self,
        claimed: _ClaimedOutbox,
        *,
        moment: datetime,
        max_attempts: int,
        base_sec: int,
        locale: str,
    ) -> tuple[_ClaimedOutbox | None, OutboxOutcome | None]:
        """租约内用原任务与冻结引用重建；成功原行转 PENDING。"""
        async with self._sessions() as session, session.begin():
            row = await session.scalar(
                select(TaskMessageOutbox)
                .where(
                    TaskMessageOutbox.id == claimed.outbox_id,
                    TaskMessageOutbox.tenant_id == claimed.tenant_id,
                    TaskMessageOutbox.status == OUTBOX_PREPARING,
                    TaskMessageOutbox.lease_owner == self._owner,
                    TaskMessageOutbox.prepare_attempts == claimed.prepare_attempts,
                )
                .with_for_update()
            )
            if row is None:
                return None, _outcome(claimed, applied=False, code=CODE_LEASE_LOST)
            try:
                payload = await rebuild_outbox_payload(session, row, locale=locale)
            except OutboxPrepareError as exc:
                return None, await self._settle_prepare_failure(
                    session,
                    row,
                    claimed,
                    exc,
                    moment=moment,
                    max_attempts=max_attempts,
                    base_sec=base_sec,
                )
            row.status = OUTBOX_PENDING
            row.payload_json = payload
            row.next_attempt_at = moment
            row.lease_until = moment + timedelta(seconds=OUTBOX_LEASE_SEC)
            row.last_error_code = None
            row.update_time = moment
            prepared = _ClaimedOutbox(
                outbox_id=row.id,
                tenant_id=row.tenant_id,
                task_id=row.task_id,
                message_key=row.message_key,
                kind=row.kind,
                target_key=row.target_key,
                route_json=dict(row.route_json or {}),
                payload_json=payload,
                attempts=int(row.attempts),
                attempts_before=int(row.attempts),
                status=OUTBOX_PENDING,
            )
        return prepared, None

    async def _settle_prepare_failure(
        self,
        session: AsyncSession,
        row: TaskMessageOutbox,
        claimed: _ClaimedOutbox,
        error: OutboxPrepareError,
        *,
        moment: datetime,
        max_attempts: int,
        base_sec: int,
    ) -> OutboxOutcome:
        if error.retryable and claimed.prepare_attempts < max_attempts:
            delay = min(base_sec * (2 ** max(claimed.prepare_attempts - 1, 0)), MAX_BACKOFF_SEC)
            row.next_attempt_at = moment + timedelta(seconds=delay)
            row.lease_owner = None
            row.lease_until = None
            row.last_error_code = error.code[:64]
            row.update_time = moment
            return _outcome(claimed, applied=False, code=error.code)
        row.status = OUTBOX_FAILED
        row.lease_owner = None
        row.lease_until = None
        row.last_error_code = error.code[:64]
        row.update_time = moment
        if error.code in ROUTE_UNAVAILABLE_CODES:
            await flag_schedule_attention(
                session,
                tenant_id=claimed.tenant_id,
                execution_id=claimed.task_id,
                code=error.code,
                now=moment,
            )
        return _outcome(claimed, applied=False, code=error.code)

    async def _hand_over(
        self,
        tenant_id: str,
        ready: list[tuple[_ClaimedOutbox, MessageDeliveryEnqueueRequest]],
        *,
        moment: datetime,
        base_sec: int,
        max_attempts: int,
    ) -> list[OutboxOutcome]:
        outcomes: list[OutboxOutcome] = []
        chunks, oversized = self._chunk(tenant_id, ready)
        for row in oversized:
            outcomes.append(
                await self._mark_failed(
                    row, moment=moment, code=CODE_BATCH_ITEM_TOO_LARGE
                )
            )
        for chunk in chunks:
            try:
                receipt = await self._client.enqueue_batch(
                    tenant_id=tenant_id, requests=[request for _, request in chunk]
                )
            except MessageOutboxTransportError:
                outcomes.extend(
                    [
                        await self._retry_or_fail(
                            row,
                            moment=moment,
                            code=CODE_TRANSPORT,
                            base_sec=base_sec,
                            max_attempts=max_attempts,
                        )
                        for row, _ in chunk
                    ]
                )
                continue
            except MessageOutboxRejected as exc:
                if exc.retryable:
                    outcomes.extend(
                        [
                            await self._retry_or_fail(
                                row,
                                moment=moment,
                                code=exc.code,
                                base_sec=base_sec,
                                max_attempts=max_attempts,
                            )
                            for row, _ in chunk
                        ]
                    )
                else:
                    outcomes.extend(
                        [
                            await self._mark_failed(row, moment=moment, code=exc.code)
                            for row, _ in chunk
                        ]
                    )
                continue
            requested = {
                (request.owner_id, request.message_key, request.target_key)
                for _, request in chunk
            }
            returned = [
                (item.owner_id, item.message_key, item.target_key)
                for item in receipt.items
            ]
            if len(returned) != len(set(returned)) or set(returned) != requested:
                outcomes.extend(
                    [
                        await self._retry_or_fail(
                            row,
                            moment=moment,
                            code=CODE_RESULT_MISSING,
                            base_sec=base_sec,
                            max_attempts=max_attempts,
                        )
                        for row, _ in chunk
                    ]
                )
                continue
            by_key = {
                (item.owner_id, item.message_key, item.target_key): item
                for item in receipt.items
            }
            for row, request in chunk:
                item = by_key[(request.owner_id, request.message_key, request.target_key)]
                if item.outcome == "REJECTED":
                    outcomes.append(
                        await self._mark_failed(
                            row,
                            moment=moment,
                            code=item.error_code or CODE_PAYLOAD_INVALID,
                        )
                    )
                else:
                    await self._mark_applied(row, moment=moment)
                    outcomes.append(_outcome(row, applied=True, code=None))
        return outcomes

    def _chunk(
        self,
        tenant_id: str,
        ready: list[tuple[_ClaimedOutbox, MessageDeliveryEnqueueRequest]],
    ) -> tuple[
        list[list[tuple[_ClaimedOutbox, MessageDeliveryEnqueueRequest]]], list[_ClaimedOutbox]
    ]:
        """按实际 UTF-8 JSON 字节拆批；单项超限明确失败，不静默截断。"""
        chunks: list[list[tuple[_ClaimedOutbox, MessageDeliveryEnqueueRequest]]] = []
        oversized: list[_ClaimedOutbox] = []
        current: list[tuple[_ClaimedOutbox, MessageDeliveryEnqueueRequest]] = []
        for item in ready:
            candidate = [*current, item]
            if self._body_bytes(tenant_id, candidate) <= self._settings.delivery_batch_max_bytes:
                current = candidate
                continue
            if not current:
                oversized.append(item[0])
                continue
            chunks.append(current)
            current = [item]
            if self._body_bytes(tenant_id, current) > self._settings.delivery_batch_max_bytes:
                oversized.append(item[0])
                current = []
        if current:
            chunks.append(current)
        return chunks, oversized

    @staticmethod
    def _body_bytes(
        tenant_id: str,
        ready: list[tuple[_ClaimedOutbox, MessageDeliveryEnqueueRequest]],
    ) -> int:
        body = {
            "tenant_id": tenant_id,
            "items": [request.model_dump(mode="json") for _, request in ready],
        }
        return len(
            json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )

    async def _claim(self, moment: datetime) -> _ClaimedOutbox | None:
        async with self._sessions() as session, session.begin():
            outbox_id = await session.scalar(
                select(TaskMessageOutbox.id)
                .where(
                    TaskMessageOutbox.status == OUTBOX_PENDING,
                    TaskMessageOutbox.next_attempt_at <= moment,
                    TaskMessageOutbox.is_deleted.is_(False),
                    or_(
                        TaskMessageOutbox.lease_until.is_(None),
                        TaskMessageOutbox.lease_until < moment,
                    ),
                )
                .order_by(
                    TaskMessageOutbox.next_attempt_at,
                    TaskMessageOutbox.create_time,
                    TaskMessageOutbox.id,
                )
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if outbox_id is None:
                return None
            row = await session.scalar(
                select(TaskMessageOutbox)
                .where(TaskMessageOutbox.id == outbox_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if row is None:
                return None
            attempts_before = int(row.attempts)
            row.attempts += 1
            row.lease_owner = self._owner
            row.lease_until = moment + timedelta(seconds=OUTBOX_LEASE_SEC)
            row.update_time = moment
            return _ClaimedOutbox(
                outbox_id=row.id,
                tenant_id=row.tenant_id,
                task_id=row.task_id,
                message_key=row.message_key,
                kind=row.kind,
                target_key=row.target_key,
                route_json=dict(row.route_json or {}),
                payload_json=dict(row.payload_json or {}),
                attempts=int(row.attempts),
                attempts_before=attempts_before,
                status=row.status,
                prepare_attempts=int(row.prepare_attempts),
                prepare_before=int(row.prepare_attempts),
            )

    async def _platform_for(self, tenant_id: str) -> PlatformSettings | None:
        from ..application.platform_settings import resolve_platform_settings

        try:
            snapshot = await self._settings_client.fetch_snapshot(tenant_id=tenant_id)
            resolved = resolve_platform_settings(
                snapshot, batch_platform_limit=self._settings.batch_platform_limit
            )
        except Exception:
            consecutive = self._settings_failures.get(tenant_id, 0) + 1
            self._settings_failures[tenant_id] = consecutive
            inc_counter(MESSAGE_OUTBOX_SETTINGS_FAILURES_METRIC, 1)
            logger.warning(
                "message_outbox_platform_settings_unavailable tenant_id=%s consecutive=%s",
                tenant_id,
                consecutive,
                exc_info=True,
            )
            if consecutive == SETTINGS_FAILURE_WARN_THRESHOLD:
                logger.warning(
                    "message_outbox_platform_settings_repeated_failure tenant_id=%s consecutive=%s",
                    tenant_id,
                    consecutive,
                )
            return None
        self._settings_failures.pop(tenant_id, None)
        return resolved

    async def _mark_applied(self, claimed: _ClaimedOutbox, moment: datetime) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(TaskMessageOutbox)
                .where(
                    TaskMessageOutbox.id == claimed.outbox_id,
                    TaskMessageOutbox.status == OUTBOX_PENDING,
                    TaskMessageOutbox.lease_owner == self._owner,
                    TaskMessageOutbox.attempts == claimed.attempts,
                )
                .values(
                    status=OUTBOX_APPLIED,
                    lease_owner=None,
                    lease_until=None,
                    last_error_code=None,
                    update_time=moment,
                )
                .execution_options(synchronize_session=False)
            )

    async def _retry_or_fail(
        self,
        claimed: _ClaimedOutbox,
        *,
        moment: datetime,
        code: str,
        base_sec: int,
        max_attempts: int,
    ) -> OutboxOutcome:
        if claimed.attempts >= max_attempts:
            return await self._mark_failed(claimed, moment=moment, code=code)
        delay = min(base_sec * (2 ** (claimed.attempts - 1)), MAX_BACKOFF_SEC)
        await self._schedule_retry(claimed, moment=moment, code=code, delay_sec=delay)
        return OutboxOutcome(
            outbox_id=claimed.outbox_id,
            task_id=claimed.task_id,
            applied=False,
            error_code=code,
        )

    async def _schedule_retry(
        self,
        claimed: _ClaimedOutbox,
        *,
        moment: datetime,
        code: str,
        delay_sec: int,
    ) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(TaskMessageOutbox)
                .where(
                    TaskMessageOutbox.id == claimed.outbox_id,
                    TaskMessageOutbox.status == OUTBOX_PENDING,
                    TaskMessageOutbox.lease_owner == self._owner,
                    TaskMessageOutbox.attempts == claimed.attempts,
                )
                .values(
                    lease_owner=None,
                    lease_until=None,
                    next_attempt_at=moment + timedelta(seconds=delay_sec),
                    last_error_code=code[:64],
                    update_time=moment,
                )
                .execution_options(synchronize_session=False)
            )

    async def _schedule_settings_retry(
        self,
        claimed: _ClaimedOutbox,
        *,
        moment: datetime,
        code: str,
        delay_sec: int,
    ) -> None:
        """设置故障不消耗发送预算：CAS 把 attempts 恢复为领取前的值。"""
        async with self._sessions() as session, session.begin():
            updated = await session.scalar(
                update(TaskMessageOutbox)
                .where(
                    TaskMessageOutbox.id == claimed.outbox_id,
                    TaskMessageOutbox.status == OUTBOX_PENDING,
                    TaskMessageOutbox.lease_owner == self._owner,
                    TaskMessageOutbox.attempts == claimed.attempts,
                )
                .values(
                    attempts=claimed.attempts_before,
                    lease_owner=None,
                    lease_until=None,
                    next_attempt_at=moment + timedelta(seconds=delay_sec),
                    last_error_code=code[:64],
                    update_time=moment,
                )
                .returning(TaskMessageOutbox.id)
                .execution_options(synchronize_session=False)
            )
        if updated is None:
            logger.warning(
                "message_outbox_settings_retry_lost",
                extra={"outbox_id": str(claimed.outbox_id), "tenant_id": claimed.tenant_id},
            )

    async def _mark_failed(
        self, claimed: _ClaimedOutbox, *, moment: datetime, code: str
    ) -> OutboxOutcome:
        async with self._sessions() as session, session.begin():
            updated = await session.scalar(
                update(TaskMessageOutbox)
                .where(
                    TaskMessageOutbox.id == claimed.outbox_id,
                    TaskMessageOutbox.status == OUTBOX_PENDING,
                    TaskMessageOutbox.lease_owner == self._owner,
                    TaskMessageOutbox.attempts == claimed.attempts,
                )
                .values(
                    status=OUTBOX_FAILED,
                    lease_owner=None,
                    lease_until=None,
                    last_error_code=code[:64],
                    update_time=moment,
                )
                .returning(TaskMessageOutbox.id)
                .execution_options(synchronize_session=False)
            )
            if updated is not None and code in ROUTE_UNAVAILABLE_CODES:
                await flag_schedule_attention(
                    session,
                    tenant_id=claimed.tenant_id,
                    execution_id=claimed.task_id,
                    code=code,
                    now=moment,
                )
        return OutboxOutcome(
            outbox_id=claimed.outbox_id,
            task_id=claimed.task_id,
            applied=False,
            error_code=code,
        )


__all__ = ["OutboxOutcome", "TaskMessageOutboxLoop"]


def _outcome(claimed: _ClaimedOutbox, *, applied: bool, code: str | None) -> OutboxOutcome:
    return OutboxOutcome(
        outbox_id=claimed.outbox_id,
        task_id=claimed.task_id,
        applied=applied,
        error_code=code,
    )
