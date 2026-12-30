"""消息级 push 投递：`runtime.message_delivery` 的写入与租约状态机（design §4.5/§5.6）。

**一个消息对一个目标一条意图**：`(tenant_id, message_key, target_key)` 是完整唯一事实。
`message_key` 跨自动重试/崩溃恢复稳定；用户显式"再发一次"使用新的 `message_id` 生成新键，
因此允许再次发送。`UNKNOWN` 保留核实、不自动重发；`DEGRADED` 是降级成功（带取件链接），
不是 `DELIVERED`。

租约决策复用 `delivery_lease.DeliveryLeaseProtocol`（与 `channel_notification` 同一套），
本模块只做行锁、列映射与 `message_delivery_attempt` 回执。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final, Literal

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    AttachmentRef,
    DeliveryRouteInput,
)
from muad_contracts import delivery_target_key as delivery_target_key
from muad_contracts.canonical import canonical_json, ensure_strict_json
from pydantic import JsonValue, ValidationError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.db_clock import database_now
from ..infrastructure.models.runtime import (
    MessageDelivery,
    MessageDeliveryAttempt,
)
from .delivery_lease import (
    DeliveryLeaseProtocol,
    DeliveryPolicy,
    DeliveryReceipt,
    DeliveryStates,
    LeaseGrant,
    LeaseSnapshot,
    validate_delivery_result,
)
from .message_delivery_wake import notify_message_delivery_on_commit

#: `message_delivery.status` 词表（数据库 CHECK 是权威）。
MESSAGE_PENDING = "PENDING"
MESSAGE_DELIVERING = "DELIVERING"
MESSAGE_DELIVERED: Final = "DELIVERED"
MESSAGE_DEGRADED: Final = "DEGRADED"
MESSAGE_UNKNOWN: Final = "UNKNOWN"
MESSAGE_FAILED: Final = "FAILED"
MESSAGE_CANCELLED: Final = "CANCELLED"
#: 发送未发生/连接失败：回库 PENDING，按退避重新领取。
MESSAGE_NOT_SENT: Final = "NOT_SENT"
MESSAGE_DELIVERY_STATES = (
    MESSAGE_PENDING,
    MESSAGE_DELIVERING,
    MESSAGE_DELIVERED,
    MESSAGE_DEGRADED,
    MESSAGE_UNKNOWN,
    MESSAGE_FAILED,
    MESSAGE_CANCELLED,
)

MessageOwnerType = Literal["RUN", "TASK"]
MessageKind = Literal["TERMINAL", "ARTIFACT", "HUMAN_QUESTION", "TASK_RESULT", "ASSISTANT"]
MESSAGE_KIND_TERMINAL: MessageKind = "TERMINAL"
MESSAGE_KIND_ARTIFACT: MessageKind = "ARTIFACT"
MESSAGE_KIND_HUMAN_QUESTION: MessageKind = "HUMAN_QUESTION"
MESSAGE_KIND_TASK_RESULT: MessageKind = "TASK_RESULT"
#: Run 自己产生的一条普通助手消息（例如 Schedule Draft 预览）。
MESSAGE_KIND_ASSISTANT: MessageKind = "ASSISTANT"

#: 消息级回执语义：DEGRADED 是降级成功，可重放；UNKNOWN/FAILED 保留，不再授租约。
_MESSAGE_STATES = DeliveryStates(
    pending=MESSAGE_PENDING,
    delivering=MESSAGE_DELIVERING,
    delivered=MESSAGE_DELIVERED,
    unknown=MESSAGE_UNKNOWN,
    not_required=None,
    ack_states={
        "DELIVERED": MESSAGE_DELIVERED,
        "DEGRADED": MESSAGE_DEGRADED,
        MESSAGE_NOT_SENT: MESSAGE_PENDING,
        "UNKNOWN": MESSAGE_UNKNOWN,
        "FAILED": MESSAGE_FAILED,
        "CANCELLED": MESSAGE_CANCELLED,
    },
    replay_states=frozenset({MESSAGE_DELIVERED, MESSAGE_DEGRADED}),
    no_lease_states=frozenset({MESSAGE_UNKNOWN, MESSAGE_FAILED, MESSAGE_CANCELLED}),
)
#: 快照上限：正文与附件是**有界**载荷，重试只读快照，不随产出增长。
MAX_DELIVERY_TEXT_CHARS = 20_000
MAX_DELIVERY_ATTACHMENTS = 20



@dataclass(frozen=True, slots=True)
class MessageDeliveryPayload:
    """`payload_json` 的有界快照：正文 + 附件引用 + 终态渲染事实。"""

    text: str = ""
    attachments: tuple[AttachmentRef, ...] = field(default_factory=tuple)
    status: str = ""
    error_code: str | None = None
    #: 等待提示所属的中断：投递前据此复核中断仍在等待（普通消息为空）。
    interrupt_id: str | None = None
    #: 显式单件形态；组合消息为空。
    single_type: Literal["image", "artifact"] | None = None
    #: 仅直传（导出产物）；组合消息为 False。
    file_only: bool = False

    def __post_init__(self) -> None:
        if len(self.text) > MAX_DELIVERY_TEXT_CHARS:
            raise ValueError("delivery text exceeds the snapshot bound")
        if len(self.attachments) > MAX_DELIVERY_ATTACHMENTS:
            raise ValueError("delivery attachments exceed the snapshot bound")
        if self.single_type is not None:
            if self.text:
                raise ValueError("single artifact delivery cannot carry text")
            if len(self.attachments) != 1:
                raise ValueError("single artifact delivery requires exactly one attachment")
        if self.file_only and self.single_type is None:
            raise ValueError("file_only requires single_type")
        if not self.text and not self.attachments and not self.status:
            raise ValueError("delivery payload must carry text, attachments or terminal status")

    def to_json(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "text": self.text,
            "attachments": [
                attachment.model_dump(mode="json") for attachment in self.attachments
            ],
        }
        if self.status:
            payload["status"] = self.status
        if self.error_code:
            payload["error_code"] = self.error_code
        if self.interrupt_id:
            payload["interrupt_id"] = self.interrupt_id
        if self.single_type:
            payload["single_type"] = self.single_type
        if self.file_only:
            payload["file_only"] = True
        return ensure_strict_json(payload)

    @classmethod
    def from_json(cls, payload: Mapping[str, Any] | None) -> MessageDeliveryPayload:
        """严格解析已冻结快照；坏载荷显式失败，不静默当空消息。"""
        value = payload or {}
        try:
            text = str(value.get("text") or "")
            status = str(value.get("status") or "")
            error_code = value.get("error_code")
            if error_code is not None and not isinstance(error_code, str):
                raise ValueError("error_code must be a string")
            interrupt_id = value.get("interrupt_id")
            if interrupt_id is not None and not isinstance(interrupt_id, str):
                raise ValueError("interrupt_id must be a string")
            single_type = value.get("single_type")
            if single_type is not None and single_type not in ("image", "artifact"):
                raise ValueError("single_type must be image or artifact")
            file_only = value.get("file_only", False)
            if not isinstance(file_only, bool):
                raise ValueError("file_only must be a boolean")
            raw_attachments = value.get("attachments") or []
            if not isinstance(raw_attachments, list):
                raise ValueError("attachments must be a list")
            attachments = tuple(
                AttachmentRef.model_validate(item) for item in raw_attachments
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc
        try:
            return cls(
                text=text,
                attachments=attachments,
                status=status,
                error_code=error_code,
                interrupt_id=interrupt_id,
                single_type=single_type,
                file_only=file_only,
            )
        except ValueError as exc:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc


@dataclass(frozen=True, slots=True)
class MessageDeliveryReceipt:
    id: uuid.UUID
    created: bool
    status: str
    message_key: str
    target_key: str


@dataclass(frozen=True, slots=True)
class MessageDeliveryLease:
    delivery_id: uuid.UUID
    message_key: str
    target_key: str
    state: str
    lease_epoch: int
    lease_until: datetime | None
    attempt: int
    reused: bool
    receipt: DeliveryReceipt | None = None


@dataclass(frozen=True, slots=True)
class MessageDeliveryConfirmation:
    delivery_id: uuid.UUID
    message_key: str
    target_key: str
    state: str
    attempt: int
    reused: bool
    receipt: DeliveryReceipt | None = None


async def enqueue_message_delivery(
    session: AsyncSession, *, tenant_id: str, owner_type: MessageOwnerType, owner_id: uuid.UUID,
    message_key: str, kind: MessageKind, route: DeliveryRouteInput, target_key: str | None = None,
    payload: MessageDeliveryPayload, message_id: str | None = None,
    agent_id: uuid.UUID | None = None, platform_user_id: uuid.UUID | None = None,
) -> MessageDeliveryReceipt:
    """同一事务内写一条消息级意图；目标身份只由受信 route 派生。"""
    expected_target = delivery_target_key(route)
    if target_key is not None and target_key != expected_target:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    inserted = await session.scalar(
        pg_insert(MessageDelivery)
        .values(
            tenant_id=tenant_id, owner_type=owner_type, owner_id=owner_id,
            message_key=message_key, kind=kind, target_key=expected_target,
            route_json=route.model_dump(mode="json"), payload_json=payload.to_json(),
            message_id=message_id, agent_id=agent_id, platform_user_id=platform_user_id,
            status=MESSAGE_PENDING,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "message_key", "target_key"])
        .returning(MessageDelivery.id)
    )
    if inserted is not None:
        notify_message_delivery_on_commit(session)
        return MessageDeliveryReceipt(
            id=inserted, created=True, status=MESSAGE_PENDING,
            message_key=message_key, target_key=expected_target,
        )
    row = await session.scalar(
        sa.select(MessageDelivery).where(
            MessageDelivery.tenant_id == tenant_id,
            MessageDelivery.message_key == message_key,
            MessageDelivery.target_key == expected_target,
        )
    )
    if row is None:
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    _assert_same_delivery(
        row, owner_type=owner_type, owner_id=owner_id, kind=kind, route=route, payload=payload,
        message_id=message_id, agent_id=agent_id, platform_user_id=platform_user_id,
    )
    return MessageDeliveryReceipt(
        id=row.id, created=False, status=row.status,
        message_key=row.message_key, target_key=row.target_key,
    )


def _assert_same_delivery(
    row: MessageDelivery,
    *,
    owner_type: MessageOwnerType,
    owner_id: uuid.UUID,
    kind: MessageKind,
    route: DeliveryRouteInput,
    payload: MessageDeliveryPayload,
    message_id: str | None,
    agent_id: uuid.UUID | None,
    platform_user_id: uuid.UUID | None,
) -> None:
    """同 `(message_key, target_key)` 必须是同一条事实；任何差异都不得覆盖原行。"""
    expected_route = canonical_json(route.model_dump(mode="json"))
    actual_route = canonical_json(dict(row.route_json or {}))
    expected_payload = canonical_json(payload.to_json())
    actual_payload = canonical_json(dict(row.payload_json or {}))
    if (
        row.owner_type != owner_type
        or row.owner_id != owner_id
        or row.kind != kind
        or actual_route != expected_route
        or actual_payload != expected_payload
        or row.message_id != message_id
        or row.agent_id != agent_id
        or row.platform_user_id != platform_user_id
    ):
        raise AppError(
            ErrorCode.COMMON_CONFLICT,
            data={"reason": "MESSAGE_DELIVERY_IDENTITY_CONFLICT"},
        )


class TenantMessageDelivery:
    """按租户的 message_delivery 门面：每次操作取一次设置快照（事务外）。"""

    def __init__(
        self,
        session_factory_provider: SessionFactoryProvider,
        settings_client: Any,
    ) -> None:
        self._sessions = session_factory_provider
        self._settings = settings_client

    async def reserve(
        self,
        *,
        tenant_id: str,
        message_key: str,
        target_key: str,
        attempt_id: uuid.UUID,
        lease_sec: int | None = None,
    ) -> MessageDeliveryLease:
        service = await self._service(tenant_id)
        return await service.reserve(
            tenant_id=tenant_id,
            message_key=message_key,
            target_key=target_key,
            attempt_id=attempt_id,
            lease_sec=lease_sec,
        )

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
    ) -> MessageDeliveryLease:
        service = await self._service(tenant_id)
        return await service.renew(
            tenant_id=tenant_id,
            delivery_id=delivery_id,
            message_key=message_key,
            target_key=target_key,
            attempt_id=attempt_id,
            epoch=epoch,
            lease_sec=lease_sec,
        )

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
    ) -> MessageDeliveryConfirmation:
        service = await self._service(tenant_id)
        return await service.ack(
            tenant_id=tenant_id,
            delivery_id=delivery_id,
            message_key=message_key,
            target_key=target_key,
            attempt_id=attempt_id,
            epoch=epoch,
            outcome=outcome,
            result=result,
        )

    async def _service(self, tenant_id: str) -> MessageDeliveryService:
        from .delivery_lease import delivery_policy_from_settings

        snapshot = await self._settings.fetch_snapshot(tenant_id=tenant_id)
        return MessageDeliveryService(
            self._sessions, delivery_policy_from_settings(snapshot.settings)
        )


class MessageDeliveryService:
    """message_delivery 的持久状态机：每个方法一个短事务，行锁内推进事实。"""

    def __init__(
        self,
        session_factory_provider: SessionFactoryProvider,
        policy: DeliveryPolicy,
    ) -> None:
        self._sessions = session_factory_provider
        self._protocol = DeliveryLeaseProtocol(policy, _MESSAGE_STATES)

    async def reserve(
        self,
        *,
        tenant_id: str,
        message_key: str,
        target_key: str,
        attempt_id: uuid.UUID,
        lease_sec: int | None = None,
    ) -> MessageDeliveryLease:
        lease_seconds = self._protocol.lease_seconds(lease_sec)
        async with self._sessions()() as session, session.begin():
            row = await _lock_by_key(
                session,
                tenant_id=tenant_id,
                message_key=message_key,
                target_key=target_key,
            )
            now = await database_now(session)
            decision = self._protocol.reserve(
                _snapshot(row),
                now=now,
                attempt_id=attempt_id,
                lease_seconds=lease_seconds,
            )
            if decision.action == "grant" and decision.grant is not None:
                _apply_grant(row, decision.grant, now=now, attempt_id=attempt_id)
                await _open_attempt(
                    session, row, grant=decision.grant, now=now
                )
                await session.flush()
                return _lease_view(row, reused=False)
            if decision.action == "reuse" and decision.grant is not None:
                return _lease_view(row, reused=True, receipt=decision.receipt)
            return _no_lease_view(row, reused=True, receipt=decision.receipt)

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
    ) -> MessageDeliveryLease:
        lease_seconds = self._protocol.lease_seconds(lease_sec)
        async with self._sessions()() as session, session.begin():
            row = await _lock_by_id(
                session,
                tenant_id=tenant_id,
                delivery_id=delivery_id,
                message_key=message_key,
                target_key=target_key,
            )
            now = await database_now(session)
            grant = self._protocol.renew(
                _snapshot(row),
                now=now,
                attempt_id=attempt_id,
                epoch=epoch,
                lease_seconds=lease_seconds,
            )
            row.lease_until = grant.lease_until
            row.update_time = now
            await session.flush()
            return _lease_view(row, reused=False)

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
    ) -> MessageDeliveryConfirmation:
        async with self._sessions()() as session, session.begin():
            row = await _lock_by_id(
                session,
                tenant_id=tenant_id,
                delivery_id=delivery_id,
                message_key=message_key,
                target_key=target_key,
            )
            now = await database_now(session)
            decision = self._protocol.ack(
                _snapshot(row),
                now=now,
                attempt_id=attempt_id,
                epoch=epoch,
                outcome=outcome,
                result=result,
            )
            if decision.reused:
                return _confirmation(row, decision.receipt, reused=True)
            receipt = decision.receipt
            if receipt is None:
                raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
            _apply_ack(
                row,
                decision.state,
                receipt=receipt,
                now=now,
                next_attempt_at=decision.next_attempt_at,
            )
            await _close_attempt(
                session, row, receipt=receipt, now=now, state=decision.state
            )
            await session.flush()
            return _confirmation(row, receipt, reused=False)


def _delivery_now(now: datetime | None) -> Any:
    return sa.func.statement_timestamp() if now is None else now


def message_delivery_due_statement(
    *, now: datetime | None = None, max_attempts: int, limit: int
) -> sa.Select[Any]:
    """到期消息的领取谓词：与 `ix_message_delivery_due` 同形。"""
    now_expr = _delivery_now(now)
    return (
        sa.select(MessageDelivery)
        .where(
            MessageDelivery.status == MESSAGE_PENDING,
            MessageDelivery.next_attempt_at <= now_expr,
            MessageDelivery.attempt_count < max_attempts,
        )
        .order_by(
            MessageDelivery.tenant_id,
            MessageDelivery.next_attempt_at,
            MessageDelivery.id,
        )
        .limit(limit)
    )


DELIVERY_ATTEMPTS_EXHAUSTED = "DELIVERY_ATTEMPTS_EXHAUSTED"
DELIVERY_LEASE_EXPIRED = "DELIVERY_LEASE_EXPIRED"


async def settle_exhausted_deliveries(
    session: AsyncSession, *, now: datetime | None = None, max_attempts: int
) -> int:
    """把无租约或租约已过期的耗尽 PENDING 结算为 FAILED；有活动租约的不动。"""
    now_expr = _delivery_now(now)
    settled = list(
        await session.scalars(
            sa.update(MessageDelivery)
            .where(
                MessageDelivery.status == MESSAGE_PENDING,
                MessageDelivery.attempt_count >= max_attempts,
                sa.or_(
                    MessageDelivery.lease_until.is_(None),
                    MessageDelivery.lease_until < now_expr,
                ),
            )
            .values(
                status=MESSAGE_FAILED,
                last_error_code=DELIVERY_ATTEMPTS_EXHAUSTED,
                last_error_message="delivery attempts exhausted",
                lease_owner=None,
                lease_until=None,
                update_time=now_expr,
            )
            .returning(MessageDelivery.id)
            .execution_options(synchronize_session=False)
        )
    )
    return len(settled)


async def settle_expired_deliveries(
    session: AsyncSession, *, now: datetime | None = None, limit: int
) -> int:
    """Expired DELIVERING has no trusted receipt: settle it as UNKNOWN, never auto-resend."""
    now_expr = _delivery_now(now)
    rows = list(
        await session.scalars(
            sa.select(MessageDelivery)
            .where(
                MessageDelivery.status == MESSAGE_DELIVERING,
                MessageDelivery.lease_until.is_not(None),
                MessageDelivery.lease_until < now_expr,
            )
            .order_by(MessageDelivery.tenant_id, MessageDelivery.lease_until, MessageDelivery.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    if not rows:
        return 0
    settled_at = now or await database_now(session)
    reason = "delivery lease expired without a trusted receipt"
    result = {"code": DELIVERY_LEASE_EXPIRED, "reason": reason}
    for row in rows:
        # 清租约前保留本次身份，尤其不能沿用上次 NOT_SENT 的回执。
        row.delivery_result = {
            "outcome": MESSAGE_UNKNOWN, "attempt": row.attempt_count, "attempt_id": row.lease_owner,
            "lease_epoch": row.lease_epoch, "acked_at": settled_at.isoformat(),
            "result": result,
        } if row.lease_owner else None
        row.status = MESSAGE_UNKNOWN
        row.last_error_code, row.last_error_message = DELIVERY_LEASE_EXPIRED, reason
        row.lease_owner, row.lease_until = None, None
        row.update_time = settled_at
    await session.execute(
        sa.update(MessageDeliveryAttempt)
        .where(
            MessageDeliveryAttempt.delivery_id.in_([row.id for row in rows]),
            MessageDeliveryAttempt.status == MESSAGE_DELIVERING,
        )
        .values(
            status=MESSAGE_UNKNOWN, error_code=DELIVERY_LEASE_EXPIRED, error_message=reason,
            result_json=result, finished_at=settled_at, update_time=settled_at,
        )
        .execution_options(synchronize_session=False)
    )
    return len(rows)


async def confirm_unknown_delivery(
    session: AsyncSession, original: MessageDelivery, receipt: DeliveryReceipt,
    *, outcome: Literal["DELIVERED", "DEGRADED"], result: Mapping[str, JsonValue] | None,
) -> bool:
    """核实期间不持锁。只推进查询前的同一份 UNKNOWN 和同一尝试，保留首次回执。"""
    row = await _lock_by_id(
        session, tenant_id=original.tenant_id, delivery_id=original.id,
        message_key=original.message_key, target_key=original.target_key,
    )
    if (
        outcome not in (MESSAGE_DELIVERED, MESSAGE_DEGRADED)
        or row.status != MESSAGE_UNKNOWN or row.is_deleted or row.delivered_at is not None
        or row.lease_owner is not None or row.lease_until is not None
        or row.update_time != original.update_time or row.delivery_result != original.delivery_result
        or row.route_json != original.route_json or row.payload_json != original.payload_json
        or row.attempt_count != receipt.attempt or row.lease_epoch != receipt.lease_epoch
        or receipt.outcome != MESSAGE_UNKNOWN or _snapshot(row).receipt != receipt
    ):
        return False
    attempt = await session.scalar(
        sa.select(MessageDeliveryAttempt).where(
            MessageDeliveryAttempt.tenant_id == row.tenant_id,
            MessageDeliveryAttempt.delivery_id == row.id,
            MessageDeliveryAttempt.attempt_no == receipt.attempt,
            MessageDeliveryAttempt.lease_epoch == receipt.lease_epoch,
            MessageDeliveryAttempt.status == MESSAGE_UNKNOWN,
            MessageDeliveryAttempt.is_deleted.is_(False),
        ).with_for_update()
    )
    if attempt is None or attempt.result_json != (receipt.result or {}):
        return False
    now = await database_now(session)
    confirmed = replace(receipt, outcome=outcome, acked_at=now, result=validate_delivery_result(result))
    _apply_ack(row, outcome, receipt=confirmed, now=now, next_attempt_at=None)
    _finish_attempt(attempt, receipt=confirmed, now=now, state=outcome)
    attempt.result_json = {**(confirmed.result or {}), "initial_receipt": receipt.to_json()}
    return True


def delivery_payload_of(row: MessageDelivery) -> MessageDeliveryPayload:
    return MessageDeliveryPayload.from_json(row.payload_json)


def delivery_route_of_row(row: MessageDelivery) -> DeliveryRouteInput:
    return DeliveryRouteInput.model_validate(row.route_json or {})


async def _lock_by_key(
    session: AsyncSession,
    *,
    tenant_id: str,
    message_key: str,
    target_key: str,
) -> MessageDelivery:
    row = await session.scalar(
        sa.select(MessageDelivery)
        .where(
            MessageDelivery.tenant_id == tenant_id,
            MessageDelivery.message_key == message_key,
            MessageDelivery.target_key == target_key,
        )
        .with_for_update()
    )
    if row is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    return row


async def _lock_by_id(
    session: AsyncSession,
    *,
    tenant_id: str,
    delivery_id: uuid.UUID,
    message_key: str,
    target_key: str,
) -> MessageDelivery:
    row = await session.scalar(
        sa.select(MessageDelivery)
        .where(
            MessageDelivery.tenant_id == tenant_id,
            MessageDelivery.id == delivery_id,
        )
        .with_for_update()
    )
    if row is None or (row.message_key, row.target_key) != (message_key, target_key):
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    return row


def _snapshot(row: MessageDelivery) -> LeaseSnapshot:
    payload = row.delivery_result
    return LeaseSnapshot(
        state=row.status,
        attempt=int(row.attempt_count),
        lease_owner=row.lease_owner,
        lease_epoch=int(row.lease_epoch),
        lease_until=row.lease_until,
        receipt=None if payload is None else DeliveryReceipt.from_json(payload),
    )


def _apply_grant(
    row: MessageDelivery,
    grant: LeaseGrant,
    *,
    now: datetime,
    attempt_id: uuid.UUID,
) -> None:
    row.status = grant.state
    row.attempt_count = grant.attempt
    row.lease_owner = str(attempt_id)
    row.lease_epoch = grant.lease_epoch
    row.lease_until = grant.lease_until
    row.update_time = now


def _apply_ack(
    row: MessageDelivery,
    state: str,
    *,
    receipt: DeliveryReceipt,
    now: datetime,
    next_attempt_at: datetime | None,
) -> None:
    result = receipt.result or {}
    row.delivery_result = receipt.to_json()
    row.status = state
    row.lease_owner, row.lease_until = None, None
    row.update_time = now
    if state in (MESSAGE_DELIVERED, MESSAGE_DEGRADED):
        row.delivered_at = now
    if state == MESSAGE_DEGRADED:
        fallback = result.get("fallback_url")
        row.fallback_url = fallback if isinstance(fallback, str) else None
        row.last_error_code = "DEGRADED"
        row.last_error_message = None
    elif state == MESSAGE_PENDING:
        row.last_error_code = _error_code(result, "NOT_SENT")
        row.last_error_message = _error_message(result)
        if next_attempt_at is not None:
            row.next_attempt_at = next_attempt_at
    elif state == MESSAGE_UNKNOWN:
        row.last_error_code = _error_code(result, "UNKNOWN")
        row.last_error_message = _error_message(result)
    elif state == MESSAGE_FAILED:
        row.last_error_code = _error_code(result, "FAILED")
        row.last_error_message = _error_message(result)
    else:
        row.last_error_code = None
        row.last_error_message = None


def _error_code(result: Mapping[str, JsonValue], fallback: str) -> str:
    value = result.get("code") or result.get("reason")
    return value if isinstance(value, str) and value else fallback


def _error_message(result: Mapping[str, JsonValue]) -> str | None:
    value = result.get("message") or result.get("reason")
    return value if isinstance(value, str) and value else None


async def _open_attempt(
    session: AsyncSession,
    row: MessageDelivery,
    *,
    grant: LeaseGrant,
    now: datetime,
) -> None:
    session.add(
        MessageDeliveryAttempt(
            tenant_id=row.tenant_id,
            delivery_id=row.id,
            attempt_no=grant.attempt,
            lease_epoch=grant.lease_epoch,
            status=MESSAGE_DELIVERING,
            started_at=now,
        )
    )


async def _close_attempt(
    session: AsyncSession,
    row: MessageDelivery,
    *,
    receipt: DeliveryReceipt,
    now: datetime,
    state: str,
) -> None:
    attempt = await session.scalar(
        sa.select(MessageDeliveryAttempt)
        .where(
            MessageDeliveryAttempt.tenant_id == row.tenant_id,
            MessageDeliveryAttempt.delivery_id == row.id,
            MessageDeliveryAttempt.attempt_no == receipt.attempt,
        )
        .with_for_update()
    )
    if attempt is None:
        attempt = MessageDeliveryAttempt(
            tenant_id=row.tenant_id, delivery_id=row.id, attempt_no=receipt.attempt,
            lease_epoch=receipt.lease_epoch, started_at=receipt.acked_at,
        )
        session.add(attempt)
    _finish_attempt(attempt, receipt=receipt, now=now, state=state)


def _finish_attempt(
    attempt: MessageDeliveryAttempt, *, receipt: DeliveryReceipt, now: datetime, state: str,
) -> None:
    result = receipt.result or {}
    attempt.update_time = now
    attempt.status = state
    attempt.result_json = dict(result)
    attempt.error_code = _error_code(result, state) if state != MESSAGE_DELIVERED else None
    attempt.error_message = _error_message(result)
    attempt.finished_at = now


def _lease_view(
    row: MessageDelivery, *, reused: bool, receipt: DeliveryReceipt | None = None
) -> MessageDeliveryLease:
    return MessageDeliveryLease(
        delivery_id=row.id,
        message_key=row.message_key,
        target_key=row.target_key,
        state=row.status,
        lease_epoch=int(row.lease_epoch),
        lease_until=row.lease_until,
        attempt=int(row.attempt_count),
        reused=reused,
        receipt=receipt,
    )


def _no_lease_view(
    row: MessageDelivery, *, reused: bool, receipt: DeliveryReceipt | None
) -> MessageDeliveryLease:
    """没有授出租约：调用方不得发送（已送达/已降级重放、UNKNOWN/FAILED 保留）。"""
    return MessageDeliveryLease(
        delivery_id=row.id,
        message_key=row.message_key,
        target_key=row.target_key,
        state=row.status,
        lease_epoch=0,
        lease_until=None,
        attempt=int(row.attempt_count),
        reused=reused,
        receipt=receipt,
    )


def _confirmation(
    row: MessageDelivery, receipt: DeliveryReceipt | None, *, reused: bool
) -> MessageDeliveryConfirmation:
    return MessageDeliveryConfirmation(
        delivery_id=row.id,
        message_key=row.message_key,
        target_key=row.target_key,
        state=row.status,
        attempt=int(row.attempt_count),
        reused=reused,
        receipt=receipt,
    )
