"""消息级投递泵：领取 `runtime.message_delivery` 到期意图并发往 Gateway（design §4.5/§5.6）。

边界：

- **唯一 Run push 发送者**：Run 终态/等待消息在终态事务里写 `message_delivery`，本泵按租约
  经既有 Gateway `/internal/deliveries` 发送；不再有第二条 channel push 泵。
- **到期领取**：只认 `PENDING` + `next_attempt_at <= now` + `attempt_count < max_attempts`；
  谓词与 `ix_message_delivery_due` 同形。领取本身不授租约，状态转换在 `reserve` 行锁内完成。
- **诚实结局**：`DELIVERED` 是直发成功；`DEGRADED` 是降级成功（带取件链接）；`NOT_SENT`
  回 `PENDING` 退避；没拿到结论 `UNKNOWN`（保留核实，不自动重发）；显式路由失效 `FAILED`；
  冻结载荷永久无效的单行直接 `FAILED`，不重试，也不阻塞同批其它投递。
- **失约即停手**：续租失败即取消本地发送且不 ack；旧 epoch 的回执由状态机拒绝。
- Task 侧 outbox → Runtime 的迁移是 TASK-004；本泵不读 `task_delivery`，也不写它。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from time import monotonic as _monotonic
from typing import Any, Literal, Protocol, cast

import sqlalchemy as sa
from muad_api import AppError, inc_counter
from muad_api.error_codes import ErrorCode
from muad_common import SharedSettings
from muad_common.db_counters import db_stage_scope
from muad_contracts import (
    DeliveryMessage,
    DeliveryRequest,
    DeliveryResponse,
    DeliveryRouteInput,
)
from muad_logging import get_logger
from muad_message_delivery import delivery_evidence, judge_response
from pydantic import JsonValue

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.gateway_delivery_client import (
    DeliveryNotSentError,
    DeliveryUnavailableError,
)
from ..infrastructure.models.runtime import (
    MessageDelivery,
    RunInterrupt,
    RunRecord,
)
from ..metrics import (
    CHANNEL_DELIVERY_FAILURE_METRIC,
    CHANNEL_DELIVERY_METRIC,
    MESSAGE_DELIVERY_ATTEMPTS_EXHAUSTED_METRIC,
    RUNTIME_MAINTENANCE_METRIC,
    record_outcome,
    record_reason,
)
from .delivery_lease import DeliveryReceipt
from .message_delivery import (
    MESSAGE_CANCELLED,
    MESSAGE_DEGRADED,
    MESSAGE_DELIVERED,
    MESSAGE_FAILED,
    MESSAGE_KIND_ASSISTANT,
    MESSAGE_KIND_HUMAN_QUESTION,
    MESSAGE_NOT_SENT,
    MESSAGE_PENDING,
    MESSAGE_UNKNOWN,
    MessageDeliveryConfirmation,
    MessageDeliveryLease,
    MessageDeliveryPayload,
    MessageDeliveryService,
    confirm_unknown_delivery,
    delivery_payload_of,
    delivery_route_of_row,
    message_delivery_due_statement,
    settle_exhausted_deliveries,
    settle_expired_deliveries,
)
from .message_delivery_wake import message_delivery_wake_hub

logger = get_logger(__name__)

#: 耗尽结算只是维护动作，不需要跟领取同频；避免每 tick 扫全部 PENDING。
SETTLE_INTERVAL_SEC = 30
RECEIPT_LOOKBACK = timedelta(hours=1)

#: 投递泵的单次 ACK 结局。NOT_SENT 经状态机转为 PENDING。
MessageDeliveryOutcome = Literal[
    "DELIVERED", "DEGRADED", "UNKNOWN", "FAILED", "NOT_SENT", "CANCELLED"
]


@dataclass(frozen=True, slots=True)
class DeliveryPumpPolicy:
    """交付泵的每进程启动预算（来源 `SharedSettings`；重启生效）。"""

    concurrency: int
    timeout_sec: float
    lease_sec: int
    poll_sec: float
    batch_size: int
    retry_base_sec: float
    retry_cap_sec: float
    max_attempts: int

    def __post_init__(self) -> None:
        if self.concurrency < 1 or self.batch_size < 1 or self.max_attempts < 1:
            raise ValueError("delivery pump budgets must be positive")
        if self.timeout_sec <= 0 or self.poll_sec <= 0:
            raise ValueError("delivery pump timings must be positive")
        if not 5 <= self.lease_sec <= 3600:
            raise ValueError("delivery pump lease must stay inside the protocol bounds")
        if self.timeout_sec >= self.lease_sec:
            raise ValueError("delivery pump timeout must be shorter than the lease")
        if not 0 < self.retry_base_sec <= self.retry_cap_sec:
            raise ValueError("delivery pump retry backoff must satisfy 0 < base <= cap")

    @classmethod
    def from_settings(cls, settings: SharedSettings) -> DeliveryPumpPolicy:
        lease = settings.channel_delivery_lease_sec
        if not float(lease).is_integer():
            raise ValueError("channel delivery lease must be whole seconds")
        return cls(
            concurrency=settings.channel_delivery_concurrency,
            timeout_sec=settings.channel_delivery_timeout_sec,
            lease_sec=int(lease),
            poll_sec=settings.channel_delivery_poll_sec,
            batch_size=settings.channel_delivery_batch_size,
            retry_base_sec=settings.channel_delivery_retry_base_sec,
            retry_cap_sec=settings.channel_delivery_retry_cap_sec,
            max_attempts=settings.channel_delivery_max_attempts,
        )
#: 冻结载荷永久无效：不重试，直接终态；由 `claim_due` 在领取时隔离。
DELIVERY_PAYLOAD_INVALID = "DELIVERY_PAYLOAD_INVALID"


@dataclass(frozen=True, slots=True)
class MessageDeliveryIntent:
    """一条到期消息意图（行事实 + 已冻结载荷）。"""

    delivery_id: uuid.UUID
    tenant_id: str
    message_key: str
    target_key: str
    kind: str
    owner_type: str
    owner_id: uuid.UUID
    route: DeliveryRouteInput | None
    payload: MessageDeliveryPayload
    attempt: int
    message_id: str | None
    agent_id: uuid.UUID | None
    platform_user_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class MessageSendOutcome:
    """一次真实发送的结局；`result` 冻结在 attempt 回执与消息回执里。"""

    outcome: MessageDeliveryOutcome
    result: dict[str, JsonValue] | None = None


class MessageDeliveryProtocolPort(Protocol):
    async def reserve(
        self,
        *,
        tenant_id: str,
        message_key: str,
        target_key: str,
        attempt_id: uuid.UUID,
        lease_sec: int | None = None,
    ) -> MessageDeliveryLease: ...

    async def renew(
        self,
        *,
        tenant_id: str,
        delivery_id: uuid.UUID,
        message_key: str,
        target_key: str,
        attempt_id: uuid.UUID,
        epoch: int,
        lease_sec: int | None = None,
    ) -> MessageDeliveryLease: ...

    async def ack(
        self,
        *,
        tenant_id: str,
        delivery_id: uuid.UUID,
        message_key: str,
        target_key: str,
        attempt_id: uuid.UUID,
        epoch: int,
        outcome: str,
        result: Mapping[str, JsonValue] | None = None,
    ) -> MessageDeliveryConfirmation: ...


class MessageDeliverySenderPort(Protocol):
    async def receipt(
        self, intent: MessageDeliveryIntent, original: DeliveryReceipt,
    ) -> MessageSendOutcome: ...

    async def send(
        self,
        intent: MessageDeliveryIntent,
        *,
        attempt_id: uuid.UUID,
        lease_epoch: int,
    ) -> MessageSendOutcome: ...


class MessageDeliveryTransportPort(Protocol):
    async def receipt(self, request: DeliveryRequest) -> DeliveryResponse: ...

    async def deliver(
        self, request: DeliveryRequest, *, trace_id: str = ""
    ) -> DeliveryResponse: ...


class MessageDeliveryPump:
    """按启动预算自主领取/投递的消息级泵。"""

    def __init__(
        self,
        sessions: SessionFactoryProvider,
        protocol: MessageDeliveryProtocolPort,
        sender: MessageDeliverySenderPort,
        policy: DeliveryPumpPolicy,
        wakeup: Any = None,
    ) -> None:
        self._sessions = sessions
        self._protocol = protocol
        self._sender = sender
        self._policy = policy
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._wake = message_delivery_wake_hub().register()
        self._wakeup = wakeup
        self._last_settle_at: float | None = None
        self._next_receipt_scan = 0.0
        self._receipt_cursor: tuple[datetime, uuid.UUID] | None = None

    @property
    def policy(self) -> DeliveryPumpPolicy:
        return self._policy

    @property
    def inflight(self) -> int:
        return len(self._tasks)

    @property
    def free_slots(self) -> int:
        return max(self._policy.concurrency - len(self._tasks), 0)

    async def claim_due(self, *, limit: int) -> list[MessageDeliveryIntent]:
        if limit < 1:
            return []
        async with self._sessions()() as session:
            now_monotonic = _monotonic()
            settled = 0
            if (
                self._last_settle_at is None
                or now_monotonic - self._last_settle_at >= SETTLE_INTERVAL_SEC
            ):
                expired = await settle_expired_deliveries(session, limit=limit)
                settled = await settle_exhausted_deliveries(
                    session, max_attempts=self._policy.max_attempts
                )
                self._last_settle_at = now_monotonic
            else:
                expired = 0
            if expired or settled:
                await session.commit()
                if expired:
                    record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "lease_expired")
                    logger.warning("message_delivery_leases_expired count=%d", expired)
                if settled:
                    inc_counter(MESSAGE_DELIVERY_ATTEMPTS_EXHAUSTED_METRIC, settled)
                    logger.warning(
                        "message_delivery_attempts_exhausted count=%d max_attempts=%d",
                        settled,
                        self._policy.max_attempts,
                    )
            rows = list(
                (
                    await session.execute(
                        message_delivery_due_statement(
                            max_attempts=self._policy.max_attempts,
                            limit=limit,
                        )
                    )
                ).scalars()
            )
            intents: list[MessageDeliveryIntent] = []
            invalid: list[MessageDelivery] = []
            for row in rows:
                try:
                    intents.append(_intent(row))
                except AppError:
                    invalid.append(row)
                    logger.warning(
                        "message_delivery_payload_invalid",
                        extra={"delivery_id": str(row.id), "tenant_id": row.tenant_id},
                    )
                    record_outcome(CHANNEL_DELIVERY_METRIC, MESSAGE_FAILED)
                    record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "payload_invalid")
            if invalid:
                await session.execute(
                    sa.update(MessageDelivery)
                    .where(
                        MessageDelivery.id.in_([row.id for row in invalid]),
                        MessageDelivery.status == MESSAGE_PENDING,
                    )
                    .values(
                        status=MESSAGE_FAILED,
                        last_error_code=DELIVERY_PAYLOAD_INVALID,
                        last_error_message=(
                            "delivery payload must carry text, attachments or terminal status"
                        ),
                        update_time=sa.func.statement_timestamp(),
                    )
                )
                await session.commit()
            return intents

    async def run_once(self) -> int:
        limit = min(self._policy.batch_size, self.free_slots)
        started = 0
        for intent in await self.claim_due(limit=limit):
            if intent.delivery_id in self._tasks:
                continue
            task = asyncio.create_task(
                self._deliver(intent), name=f"message-delivery:{intent.delivery_id}"
            )
            self._tasks[intent.delivery_id] = task
            task.add_done_callback(partial(self._finished, intent.delivery_id))
            started += 1
        if self.free_slots and _monotonic() >= self._next_receipt_scan:
            await self._check_unknown(min(self._policy.batch_size, self.free_slots))
        return started

    async def _check_unknown(self, limit: int) -> None:
        """只用空闲槽按页核实近期回执。缺少证据的旧行不能挡住后续消息。"""
        order = (MessageDelivery.update_time, MessageDelivery.id)
        query = sa.select(MessageDelivery).where(
            MessageDelivery.status == MESSAGE_UNKNOWN,
            MessageDelivery.is_deleted.is_(False),
            MessageDelivery.delivery_result.is_not(None),
            MessageDelivery.update_time >= sa.func.statement_timestamp() - RECEIPT_LOOKBACK,
        ).order_by(*order).limit(limit + 1)
        if self._receipt_cursor is not None:
            query = query.where(sa.tuple_(*order) > self._receipt_cursor)
        async with self._sessions()() as session:
            rows = list(await session.scalars(query))
        if len(rows) > limit:
            last = rows[limit - 1]
            self._receipt_cursor = (last.update_time, last.id)
        else:
            self._receipt_cursor = None
            self._next_receipt_scan = _monotonic() + SETTLE_INTERVAL_SEC
        for row in rows[:limit]:
            if row.id in self._tasks:
                continue
            task = asyncio.create_task(self._check_receipt(row), name=f"message-receipt:{row.id}")
            self._tasks[row.id] = task
            task.add_done_callback(partial(self._finished, row.id))

    async def _check_receipt(self, row: MessageDelivery) -> None:
        try:
            if row.delivery_result is None:
                return
            receipt = DeliveryReceipt.from_json(row.delivery_result)
            if (receipt.outcome != MESSAGE_UNKNOWN or receipt.attempt != row.attempt_count
                    or receipt.lease_epoch != row.lease_epoch):
                return
            async with asyncio.timeout(self._policy.timeout_sec):
                outcome = await self._sender.receipt(_intent(row), receipt)
            if outcome.outcome not in (MESSAGE_DELIVERED, MESSAGE_DEGRADED):
                return
            async with self._sessions()() as session, session.begin():
                confirmed = await confirm_unknown_delivery(
                    session, row, receipt, outcome=outcome.outcome, result=outcome.result,
                )
            if confirmed:
                record_outcome(CHANNEL_DELIVERY_METRIC, outcome.outcome)
                logger.info("message_delivery_receipt_confirmed delivery_id=%s", row.id)
        except (AppError, ValueError, DeliveryUnavailableError, TimeoutError) as exc:
            record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "receipt_unavailable")
            logger.warning("message_delivery_receipt_unavailable delivery_id=%s error=%s",
                           row.id, type(exc).__name__)

    @db_stage_scope("bg:delivery")
    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "delivery"})
                record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "pump_failed")
                logger.exception("message_delivery_pump_failed")
            else:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "ok", {"loop": "delivery"})
            await self._wait_for_wake()

    async def _wait_for_wake(self) -> None:
        """Sleep until the poll interval or a committed delivery hint, whichever comes first."""
        if self._wakeup is None:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._policy.poll_sec)
            except TimeoutError:
                pass
            finally:
                self._wake.clear()
            return
        local = asyncio.create_task(self._wake.wait())
        remote = asyncio.create_task(self._wakeup.wait(self._policy.poll_sec, topic="delivery"))
        try:
            await asyncio.wait({local, remote}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (local, remote):
                if not task.done():
                    task.cancel()
            await asyncio.gather(local, remote, return_exceptions=True)
            self._wake.clear()

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*tuple(self._tasks.values()), return_exceptions=True)

    async def close(self) -> None:
        tasks = tuple(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def _finished(self, key: uuid.UUID, task: asyncio.Task[None]) -> None:
        self._tasks.pop(key, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "crashed")
            logger.error(
                "message_delivery_crashed",
                extra={"delivery_id": str(key), "error_type": type(error).__name__},
            )

    async def _deliver(self, intent: MessageDeliveryIntent) -> None:
        """一次领取只发送一次，确定未发送时由数据库排期重试。"""
        attempt_id = uuid.uuid4()
        try:
            await self._deliver_once(intent, attempt_id)
        except AppError as exc:
            if exc.code in (
                ErrorCode.DELIVERY_LEASE_LOST,
                ErrorCode.COMMON_NOT_FOUND,
                ErrorCode.COMMON_CONFLICT,
            ):
                return
            record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "attempt_failed")
            logger.warning(
                "message_delivery_attempt_failed",
                extra={"delivery_id": str(intent.delivery_id), "code": str(exc.code)},
            )
        except Exception:
            record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "attempt_failed")
            logger.exception(
                "message_delivery_attempt_failed",
                extra={"delivery_id": str(intent.delivery_id)},
            )

    async def _deliver_once(
        self, intent: MessageDeliveryIntent, attempt_id: uuid.UUID
    ) -> None:
        lease = await self._protocol.reserve(
            tenant_id=intent.tenant_id,
            message_key=intent.message_key,
            target_key=intent.target_key,
            attempt_id=attempt_id,
            lease_sec=self._policy.lease_sec,
        )
        if lease.lease_until is None:
            record_outcome(CHANNEL_DELIVERY_METRIC, "SKIPPED")
            return
        if intent.kind == MESSAGE_KIND_HUMAN_QUESTION and not await self._human_question_open(intent):
            outcome = MessageSendOutcome(
                outcome=MESSAGE_FAILED,
                result={"reason": "HUMAN_QUESTION_CLOSED"},
            )
            record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "human_question_closed")
        else:
            outcome = await self._send_with_lease(intent, attempt_id, lease.lease_epoch)
        await self._protocol.ack(
            tenant_id=intent.tenant_id,
            delivery_id=intent.delivery_id,
            message_key=intent.message_key,
            target_key=intent.target_key,
            attempt_id=attempt_id,
            epoch=lease.lease_epoch,
            outcome=outcome.outcome,
            result=outcome.result,
        )
        record_outcome(CHANNEL_DELIVERY_METRIC, outcome.outcome)

    async def _send_with_lease(
        self, intent: MessageDeliveryIntent, attempt_id: uuid.UUID, epoch: int
    ) -> MessageSendOutcome:
        send = asyncio.create_task(
            self._send_within_budget(
                intent, attempt_id=attempt_id, lease_epoch=epoch
            )
        )
        keep = asyncio.create_task(
            self._keep_lease(intent, attempt_id, epoch)
        )
        try:
            done, _ = await asyncio.wait(
                {send, keep}, return_when=asyncio.FIRST_COMPLETED
            )
            if keep in done:
                send.cancel()
                await _settle(send)
                keep.result()
            return await send
        finally:
            await _cancel(keep)
    async def _send_within_budget(
        self,
        intent: MessageDeliveryIntent,
        *,
        attempt_id: uuid.UUID,
        lease_epoch: int,
    ) -> MessageSendOutcome:
        try:
            return await asyncio.wait_for(
                self._sender.send(
                    intent, attempt_id=attempt_id, lease_epoch=lease_epoch
                ),
                timeout=self._policy.timeout_sec,
            )
        except TimeoutError:
            return MessageSendOutcome(
                outcome=MESSAGE_UNKNOWN, result={"reason": "timeout"}
            )
        except Exception as exc:
            # 未分类异常可能发生在发送之后，保留核实，禁止自动重发。
            logger.warning(
                "message_delivery_send_raised",
                extra={
                    "delivery_id": str(intent.delivery_id),
                    "error_type": type(exc).__name__,
                },
            )
            return MessageSendOutcome(
                outcome=MESSAGE_UNKNOWN,
                result={"reason": "send_error", "error_type": type(exc).__name__},
            )

    async def _human_question_open(self, intent: MessageDeliveryIntent) -> bool:
        if intent.owner_type == "TASK":
            return await self._task_question_open(intent)
        if intent.owner_type != "RUN":
            return False
        interrupt_id = _waiting_interrupt_id(intent)
        if interrupt_id is None:
            return False
        async with self._sessions()() as session:
            now_expr = sa.func.statement_timestamp()
            found = await session.scalar(
                sa.select(RunInterrupt.id)
                .join(RunRecord, RunRecord.id == RunInterrupt.run_id)
                .where(
                    RunInterrupt.id == interrupt_id,
                    RunInterrupt.tenant_id == intent.tenant_id,
                    RunInterrupt.run_id == intent.owner_id,
                    RunInterrupt.status == "WAITING",
                    RunInterrupt.is_deleted.is_(False),
                    RunRecord.tenant_id == intent.tenant_id,
                    RunRecord.status == "WAITING_INPUT",
                    RunRecord.cancel_requested.is_(False),
                    RunRecord.is_deleted.is_(False),
                    RunRecord.deadline_at > now_expr,
                    RunInterrupt.expires_at > now_expr,
                )
            )
        return found is not None

    async def _task_question_open(self, intent: MessageDeliveryIntent) -> bool:
        """发送前复核 Task 问题仍 OPEN、执行未取消、未超期。"""
        interaction_id = _task_interaction_id(intent.message_key)
        if interaction_id is None:
            return False
        async with self._sessions()() as session:
            found = await session.scalar(
                sa.text(
                    "SELECT 1 FROM task.task_human_interaction i "
                    "JOIN task.task_execution e ON e.id = i.execution_id "
                    "WHERE i.id = :interaction_id AND i.tenant_id = :tenant_id "
                    "AND i.execution_id = :execution_id AND i.status = 'OPEN' "
                    "AND NOT i.is_deleted AND i.deadline_at > statement_timestamp() "
                    "AND e.tenant_id = :tenant_id AND NOT e.is_deleted "
                    "AND e.status IN ('RUNNING','WAITING_EXTERNAL') "
                    "AND NOT e.cancel_requested "
                    "AND e.deadline_at > statement_timestamp()"
                ),
                {
                    "interaction_id": interaction_id,
                    "tenant_id": intent.tenant_id,
                    "execution_id": intent.owner_id,
                },
            )
        return found is not None

    async def _keep_lease(
        self, intent: MessageDeliveryIntent, attempt_id: uuid.UUID, epoch: int
    ) -> None:
        period = max(self._policy.lease_sec / 3, 0.5)
        while True:
            await asyncio.sleep(period)
            await self._protocol.renew(
                tenant_id=intent.tenant_id,
                delivery_id=intent.delivery_id,
                message_key=intent.message_key,
                target_key=intent.target_key,
                attempt_id=attempt_id,
                epoch=epoch,
                lease_sec=self._policy.lease_sec,
            )


class GatewayMessageDeliverySender:
    """经既有 Gateway `/internal/deliveries` 发送冻结消息（正文 + 多附件）。"""

    def __init__(self, client: MessageDeliveryTransportPort) -> None:
        self._client = client

    async def send(
        self,
        intent: MessageDeliveryIntent,
        *,
        attempt_id: uuid.UUID,
        lease_epoch: int,
    ) -> MessageSendOutcome:
        if intent.route is None:
            return MessageSendOutcome(
                outcome=MESSAGE_FAILED, result={"code": "DELIVERY_ROUTE_INVALID"}
            )
        payload = intent.payload
        message = _delivery_message(intent, payload)
        if message is None:
            return MessageSendOutcome(
                outcome=MESSAGE_FAILED, result={"reason": "text_missing"}
            )
        request = _delivery_request(intent, intent.route, message, attempt_id, lease_epoch)
        try:
            response = await self._client.deliver(request)
        except DeliveryNotSentError as exc:
            return MessageSendOutcome(
                outcome=MESSAGE_NOT_SENT, result={"reason": str(exc)}
            )
        except DeliveryUnavailableError as exc:
            return MessageSendOutcome(
                outcome=MESSAGE_UNKNOWN, result={"reason": str(exc)}
            )
        return _send_outcome(request, response)

    async def receipt(
        self, intent: MessageDeliveryIntent, original: DeliveryReceipt,
    ) -> MessageSendOutcome:
        message = _delivery_message(intent, intent.payload)
        if intent.route is None or message is None:
            return MessageSendOutcome(MESSAGE_UNKNOWN)
        request = _delivery_request(intent, intent.route, message, original.attempt_id, original.lease_epoch)
        return _send_outcome(request, await self._client.receipt(request), require_complete=True)


def _delivery_request(
    intent: MessageDeliveryIntent, route: DeliveryRouteInput, message: DeliveryMessage,
    attempt_id: uuid.UUID, lease_epoch: int,
) -> DeliveryRequest:
    return DeliveryRequest(
        tenant_id=intent.tenant_id,
        task_id=intent.owner_id if intent.owner_type == "TASK" else None,
        delivery_key=intent.message_key,
        route=route,
        message=message,
        artifact_ids=[
            attachment.artifact_id
            for attachment in intent.payload.attachments
            if attachment.artifact_id is not None
        ],
        # A human question is addressed to the original message stream: the connector
        # finishes that stream with the question, replacing the transient status bubble.
        message_id=intent.message_id,
        delivery_attempt_id=attempt_id,
        delivery_epoch=lease_epoch,
        target_key=intent.target_key,
        agent_id=intent.agent_id,
        platform_user_id=intent.platform_user_id,
        file_only=intent.payload.file_only,
    )


def _send_outcome(
    request: DeliveryRequest, response: DeliveryResponse, *, require_complete: bool = False,
) -> MessageSendOutcome:
    count, text = delivery_evidence(request)
    judgement = judge_response(
        response, expected_attachments=count, expected_text=text, require_complete=require_complete,
    )
    result: dict[str, JsonValue] = {
        "parts": [part.model_dump(mode="json") for part in judgement.parts],
        "deduplicated": response.deduplicated,
    }
    if judgement.reason_code is not None:
        result["code"] = judgement.reason_code
    if judgement.outcome == "DEGRADED":
        result["fallback_url"] = response.fallback_url
    return MessageSendOutcome(outcome=judgement.outcome, result=result)


async def deliver_registered_now(
    *,
    sessions: SessionFactoryProvider,
    protocol: MessageDeliveryProtocolPort,
    sender: MessageDeliverySenderPort,
    intent: MessageDeliveryIntent,
    wait_sec: float,
) -> MessageSendOutcome:
    """登记后的同步尝试：与后台泵争同一租约；未获租只等已有结果到期限。"""
    attempt_id = uuid.uuid4()
    lease = await protocol.reserve(
        tenant_id=intent.tenant_id,
        message_key=intent.message_key,
        target_key=intent.target_key,
        attempt_id=attempt_id,
    )
    if not lease.reused:
        outcome = await sender.send(
            intent, attempt_id=attempt_id, lease_epoch=lease.lease_epoch
        )
        confirmation = await protocol.ack(
            tenant_id=intent.tenant_id,
            delivery_id=lease.delivery_id,
            message_key=intent.message_key,
            target_key=intent.target_key,
            attempt_id=attempt_id,
            epoch=lease.lease_epoch,
            outcome=outcome.outcome,
            result=outcome.result,
        )
        return MessageSendOutcome(
            outcome=_confirmed_outcome(confirmation.state, outcome), result=outcome.result
        )
    if lease.receipt is not None:
        return MessageSendOutcome(
            outcome=_receipt_outcome(lease.state, lease.receipt), result=None
        )
    return await wait_for_receipt(
        sessions, tenant_id=intent.tenant_id, message_key=intent.message_key,
        target_key=intent.target_key, wait_sec=wait_sec,
    )


async def wait_for_receipt(
    sessions: SessionFactoryProvider, *, tenant_id: str, message_key: str, target_key: str,
    wait_sec: float,
) -> MessageSendOutcome:
    """Observe the original sender. Never reserve another lease for a pending replay."""
    deadline = asyncio.get_running_loop().time() + wait_sec
    while asyncio.get_running_loop().time() < deadline:
        state, result = await _current_receipt(
            sessions, tenant_id=tenant_id, message_key=message_key, target_key=target_key,
        )
        if state in {MESSAGE_DELIVERED, MESSAGE_DEGRADED, MESSAGE_FAILED, MESSAGE_CANCELLED, MESSAGE_UNKNOWN}:
            return MessageSendOutcome(
                outcome=cast(MessageDeliveryOutcome, state),
                result=result,
            )
        await asyncio.sleep(0.2)
    return MessageSendOutcome(outcome=MESSAGE_UNKNOWN)


async def _current_receipt(
    sessions: SessionFactoryProvider,
    *,
    tenant_id: str,
    message_key: str,
    target_key: str,
) -> tuple[str, dict[str, JsonValue] | None]:
    async with sessions()() as session:
        row = (await session.execute(
            sa.select(MessageDelivery.status, MessageDelivery.delivery_result["result"]).where(
                MessageDelivery.tenant_id == tenant_id,
                MessageDelivery.message_key == message_key,
                MessageDelivery.target_key == target_key,
                MessageDelivery.is_deleted.is_(False),
            )
        )).one_or_none()
    if row is None:
        return MESSAGE_UNKNOWN, None
    return row.status, row[1] if isinstance(row[1], dict) else None


def _confirmed_outcome(state: str, outcome: MessageSendOutcome) -> MessageDeliveryOutcome:
    if state in {MESSAGE_DELIVERED, MESSAGE_DEGRADED, MESSAGE_FAILED, MESSAGE_CANCELLED, MESSAGE_UNKNOWN}:
        return cast(MessageDeliveryOutcome, state)
    return outcome.outcome


def _receipt_outcome(state: str, receipt: Any) -> MessageDeliveryOutcome:
    if state in {MESSAGE_DELIVERED, MESSAGE_DEGRADED, MESSAGE_FAILED, MESSAGE_CANCELLED, MESSAGE_UNKNOWN}:
        return cast(MessageDeliveryOutcome, state)
    if receipt.outcome in {"DELIVERED", "DEGRADED", "FAILED", "CANCELLED", "UNKNOWN"}:
        return cast(MessageDeliveryOutcome, receipt.outcome)
    return MESSAGE_UNKNOWN


def _intent(row: MessageDelivery) -> MessageDeliveryIntent:
    try:
        route: DeliveryRouteInput | None = delivery_route_of_row(row)
    except Exception:
        logger.warning(
            "message_delivery_route_invalid", extra={"delivery_id": str(row.id)}
        )
        route = None
    return MessageDeliveryIntent(
        delivery_id=row.id,
        tenant_id=row.tenant_id,
        message_key=row.message_key,
        target_key=row.target_key,
        kind=row.kind,
        owner_type=row.owner_type,
        owner_id=row.owner_id,
        route=route,
        payload=delivery_payload_of(row),
        attempt=int(row.attempt_count),
        message_id=row.message_id,
        agent_id=row.agent_id,
        platform_user_id=row.platform_user_id,
    )


def _delivery_message(
    intent: MessageDeliveryIntent, payload: MessageDeliveryPayload
) -> DeliveryMessage | None:
    if intent.kind == "TERMINAL":
        return DeliveryMessage(
            type="terminal",
            text=payload.text,
            attachments=list(payload.attachments),
            status=payload.status,
            error_code=payload.error_code,
        )
    if not payload.text and not payload.attachments:
        return None
    if payload.single_type is not None:
        return DeliveryMessage(
            type=payload.single_type,
            artifact=payload.attachments[0],
        )
    if payload.attachments:
        return DeliveryMessage(
            type="message",
            text=payload.text,
            attachments=list(payload.attachments),
        )
    if intent.kind == MESSAGE_KIND_HUMAN_QUESTION or (
        intent.kind == MESSAGE_KIND_ASSISTANT and intent.message_id is not None
    ):
        return DeliveryMessage(type="question", text=payload.text)
    return DeliveryMessage(type="text", text=payload.text)


def _waiting_interrupt_id(intent: MessageDeliveryIntent) -> uuid.UUID | None:
    """等待提示所属的中断：优先冻结载荷；既有行仍按稳定键末段导出。"""
    if intent.payload.interrupt_id:
        try:
            return uuid.UUID(intent.payload.interrupt_id)
        except ValueError:
            return None
    parts = intent.message_key.split(":")
    if len(parts) < 2 or parts[0] != "run":
        return None
    try:
        return uuid.UUID(parts[-1])
    except ValueError:
        return None


def _task_interaction_id(message_key: str) -> uuid.UUID | None:
    if not message_key.startswith("human:"):
        return None
    try:
        return uuid.UUID(message_key.removeprefix("human:"))
    except ValueError:
        return None


async def _cancel(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    await _settle(task)


async def _settle(task: asyncio.Task[Any]) -> None:
    try:
        await task
    except (asyncio.CancelledError, Exception):
        return


#: 显式导出，供任务/测试装配直接引用（避免再从 state 字段推断）。
__all__ = [
    "GatewayMessageDeliverySender",
    "deliver_registered_now",
    "MessageDeliveryIntent",
    "MessageDeliveryPump",
    "MessageDeliveryService",
    "MessageSendOutcome",
]
