"""Draft 确认/拒绝的授权绑定：受理事实一次决定动作、消息与预览。

确认工具只能作用于**用户刚刚看到的那一条**预览：动作来自当前提交的持久文本，目标来自
当前用户消息之前最近的一条 `draft_id` 助手消息。消息与预览之间可以隔着一轮记忆确认
（S-12：第一次“确认”只处理记忆，第二次才确认 Draft），因此不设“上一轮用户消息”下界；
预览自身的状态、过期与 hash 由执行期复核。

出站预览须在消息到达前确认送达，且没有另一条预览可能在它之后展示给用户。

`RUN_CREATED.resumed` 不是 `False`（本次消息不是一条新 Run 的入站消息）时一律不授权。
授权在执行器构建前解析一次，工具注册与执行都只消费这一份结果；执行期不再读“最近一条
预览”，因此不会出现“注册时看的是 A、执行时确认的是 B”的双重推断。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from muad_contracts import OUTBOUND_CHANNELS, DeliveryRouteInput, delivery_target_key
from muad_logging import get_logger
from sqlalchemy import and_, literal, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import Exists

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.models.runtime import (
    CanonicalEvent,
    MessageDelivery,
    MessageDeliveryAttempt,
    RunSubmission,
)
from .memory_proposals import CONFIRM_VERB, REJECT_VERB
from .message_delivery import (
    MESSAGE_DEGRADED,
    MESSAGE_DELIVERED,
    MESSAGE_DELIVERING,
    MESSAGE_KIND_ASSISTANT,
    MESSAGE_UNKNOWN,
    run_message_key,
)

logger = get_logger(__name__)

DraftAction = Literal["CONFIRM", "REJECT"]

_SUCCESS = (MESSAGE_DELIVERED, MESSAGE_DEGRADED)
_UNCERTAIN = (MESSAGE_DELIVERING, MESSAGE_UNKNOWN)


@dataclass(frozen=True, slots=True)
class DraftActionAuthorization:
    """一条用户消息对一条 Draft 预览的确认/拒绝授权。"""

    action: DraftAction
    draft_id: uuid.UUID
    draft_hash: str
    confirmation_ref: str
    preview_seq: int


@dataclass(frozen=True, slots=True)
class DraftActionResolution:
    """一次确认/拒绝消息的裁决：绑定预览，或说明它没有送达。"""

    authorization: DraftActionAuthorization | None = None
    preview_blocked: bool = False


def draft_action_hint(action: DraftAction) -> str:
    """绑定成功后给模型的系统提示：动作已由受理事实决定，模型不能凭对话印象跳过工具。"""
    tool = "confirm_schedule_draft" if action == "CONFIRM" else "reject_schedule_draft"
    return (
        "用户当前这条消息正是定时任务预览的确认/拒绝词，服务端已把它绑定到本会话最近展示的"
        f"那条预览。先调用一次 {tool}，再根据工具回执回复；不要凭对话印象回答“没有待确认的"
        "预览”。如果回执说明预览已被拒绝、已过期或已确认，按回执的说明处理，不要自行创建或"
        "修改定时任务。"
    )


def draft_action_intent(text: str) -> DraftAction | None:
    """当前用户消息是否恰是 Draft 的确认/拒绝词（允许句末标点）。"""
    normalized = text.strip().rstrip("。.!！")
    if normalized == CONFIRM_VERB:
        return "CONFIRM"
    if normalized == REJECT_VERB:
        return "REJECT"
    return None


async def resolve_draft_action(
    factory: SessionFactoryProvider,
    *,
    tenant_id: str,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    submission_id: uuid.UUID | None,
    input_text: str,
    input_message_id: str | None,
    channel: str | None,
    route: DeliveryRouteInput | None,
) -> DraftActionResolution:
    """按持久事实解析授权；任何一项不成立都 fail closed。"""
    action = draft_action_intent(input_text)
    if action is None or not input_message_id or submission_id is None:
        return DraftActionResolution()
    async with factory()() as session:
        user = await _admitted_user(session, tenant_id, conversation_id, run_id, submission_id)
        if user is None or user.payload_json.get("message_id") != input_message_id:
            return DraftActionResolution()
        if user.payload_json.get("text") != input_text:
            return DraftActionResolution()
        preview = await _latest_preview(session, user)
        if preview is None or preview.run_id is None or preview.run_id == run_id:
            return DraftActionResolution()
        if channel in OUTBOUND_CHANNELS:
            cutoff = _received_before(user)
            if route is None or cutoff is None or not await _preview_was_delivered(
                session, preview, route, cutoff
            ):
                return DraftActionResolution(preview_blocked=True)
        payload = preview.payload_json if isinstance(preview.payload_json, dict) else {}
        try:
            draft_id = uuid.UUID(str(payload["draft_id"]))
            draft_hash = str(payload["draft_hash"])
        except (KeyError, TypeError, ValueError):
            logger.warning("draft_authorization_unreadable seq=%s", preview.seq)
            return DraftActionResolution()
        if not draft_hash:
            return DraftActionResolution()
        return DraftActionResolution(
            authorization=DraftActionAuthorization(
                action=action,
                draft_id=draft_id,
                draft_hash=draft_hash,
                confirmation_ref=input_message_id,
                preview_seq=int(preview.seq),
            )
        )


async def _latest_preview(session: AsyncSession, user: CanonicalEvent) -> CanonicalEvent | None:
    row: CanonicalEvent | None = await session.scalar(
        select(CanonicalEvent)
        .where(
            CanonicalEvent.tenant_id == user.tenant_id,
            CanonicalEvent.conversation_id == user.conversation_id,
            CanonicalEvent.event_type == "ASSISTANT_MESSAGE",
            CanonicalEvent.seq < user.seq,
            CanonicalEvent.payload_json["draft_id"].astext.isnot(None),
            CanonicalEvent.is_deleted.is_(False),
        )
        .order_by(CanonicalEvent.seq.desc())
        .limit(1)
    )
    return row


async def _admitted_user(
    session: AsyncSession,
    tenant_id: str,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    submission_id: uuid.UUID,
) -> CanonicalEvent | None:
    start = aliased(CanonicalEvent)
    row = (await session.execute(
        select(CanonicalEvent, start.payload_json)
        .select_from(RunSubmission)
        .join(start, and_(
            start.tenant_id == tenant_id,
            start.run_id == run_id,
            start.submission_id == submission_id,
            start.event_type == "RUN_CREATED",
            start.is_deleted.is_(False),
        ))
        .join(CanonicalEvent, and_(
            CanonicalEvent.tenant_id == tenant_id,
            CanonicalEvent.conversation_id == conversation_id,
            CanonicalEvent.run_id == run_id,
            CanonicalEvent.seq == RunSubmission.first_seq,
            CanonicalEvent.event_type == "USER_MESSAGE",
            CanonicalEvent.is_deleted.is_(False),
        ))
        .where(
            RunSubmission.id == submission_id,
            RunSubmission.tenant_id == tenant_id,
            RunSubmission.run_id == run_id,
            RunSubmission.conversation_id == conversation_id,
            RunSubmission.is_deleted.is_(False),
        )
        .order_by(start.seq)
        .limit(1)
    )).first()
    if row is None:
        return None
    user, payload = row
    if not isinstance(payload, dict) or payload.get("resumed") is not False:
        return None
    return user if isinstance(user.payload_json, dict) else None


def _received_before(user: CanonicalEvent) -> datetime | None:
    raw = user.payload_json.get("received_at")
    if not isinstance(raw, str):
        return None
    try:
        received_at = datetime.fromisoformat(raw)
    except ValueError:
        logger.warning("draft_confirmation_invalid_ingress_time seq=%s", user.seq)
        return None
    if received_at.utcoffset() is None:
        return None
    # An ingress clock ahead of PostgreSQL cannot extend the confirmation window.
    return min(received_at, user.create_time)


def _competing_preview_exists(
    selected: type[MessageDelivery], sent: type[MessageDeliveryAttempt], cutoff: datetime
) -> Exists:
    other = aliased(MessageDelivery)
    attempt = aliased(MessageDeliveryAttempt)
    assistant_kind = literal(MESSAGE_KIND_ASSISTANT, literal_execute=True)
    # An unknown transport result can still be delivered after the wait ends.
    overlaps = (
        select(true())
        .where(
            attempt.tenant_id == other.tenant_id,
            attempt.delivery_id == other.id,
            attempt.attempt_no == other.attempt_count,
            attempt.is_deleted.is_(False),
            attempt.started_at < cutoff,
            or_(
                other.status == MESSAGE_UNKNOWN,
                attempt.finished_at.is_(None),
                attempt.finished_at >= sent.started_at,
            ),
        )
        .correlate(other, sent)
        .scalar_subquery()
    )
    competing = (
        select(other.id)
        .where(
            other.tenant_id == selected.tenant_id,
            other.target_key == selected.target_key,
            other.kind == assistant_kind,
            other.is_deleted.is_(False),
            other.id != selected.id,
            overlaps.is_(True),
        )
        .correlate(selected, sent)
    )
    # Separate the time range from NULL receipts so both can use the partial index.
    return competing.where(other.delivered_at >= sent.started_at).union_all(
        competing.where(
            other.delivered_at.is_(None),
            other.status.in_([literal(state, literal_execute=True) for state in _UNCERTAIN]),
        )
    ).exists()


async def _preview_was_delivered(
    session: AsyncSession, preview: CanonicalEvent, route: DeliveryRouteInput, cutoff: datetime
) -> bool:
    if preview.source_event_id is None or preview.run_id is None:
        return False
    selected = aliased(MessageDelivery)
    sent = aliased(MessageDeliveryAttempt)
    return await session.scalar(
        select(selected.id)
        .join(sent, and_(
            sent.tenant_id == selected.tenant_id,
            sent.delivery_id == selected.id,
            sent.attempt_no == selected.attempt_count,
        ))
        .where(
            selected.tenant_id == preview.tenant_id,
            selected.target_key == delivery_target_key(route),
            selected.message_key == run_message_key(preview.run_id, preview.source_event_id),
            selected.kind == MESSAGE_KIND_ASSISTANT,
            selected.is_deleted.is_(False),
            selected.status.in_(_SUCCESS),
            selected.delivered_at < cutoff,
            sent.is_deleted.is_(False),
            sent.status.in_(_SUCCESS),
            sent.result_json["delivered"].as_boolean().is_(True),
            ~_competing_preview_exists(selected, sent, cutoff),
        )
    ) is not None
