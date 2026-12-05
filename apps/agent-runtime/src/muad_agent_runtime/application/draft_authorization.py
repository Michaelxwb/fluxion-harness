"""Draft 确认/拒绝的授权绑定：受理事实一次决定动作、消息与预览。

确认工具只能作用于**用户刚刚看到的那一条**预览：动作来自当前提交的持久文本，目标来自
当前用户消息之前最近的一条 `draft_id` 助手消息。消息与预览之间可以隔着一轮记忆确认
（S-12：第一次“确认”只处理记忆，第二次才确认 Draft），因此不设“上一轮用户消息”下界；
预览自身的状态、过期与 hash 由执行期复核。

出站渠道（企微）还要求那条预览**已经成功送达**当前会话的同一目标：用户看不到的预览
不能被他的“确认”消费。缺回执时返回 `preview_undelivered`，执行器据此给模型一条系统
提示，让用户得到可见说明而不是伪确认。

`RUN_CREATED.resumed` 不是 `False`（本次消息不是一条新 Run 的入站消息）时一律不授权。
授权在执行器构建前解析一次，工具注册与执行都只消费这一份结果；执行期不再读“最近一条
预览”，因此不会出现“注册时看的是 A、执行时确认的是 B”的双重推断。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal

from muad_contracts import OUTBOUND_CHANNELS, DeliveryRouteInput, delivery_target_key
from muad_logging import get_logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.models.runtime import CanonicalEvent, MessageDelivery, RunSubmission
from .memory_proposals import CONFIRM_VERB, REJECT_VERB
from .message_delivery import (
    MESSAGE_DEGRADED,
    MESSAGE_DELIVERED,
    run_message_key,
)

logger = get_logger(__name__)

DraftAction = Literal["CONFIRM", "REJECT"]

#: 出站渠道缺回执时的模型提示：只陈述事实，不代替用户确认，也不替用户重新生成。
UNDELIVERED_PREVIEW_HINT = (
    "用户这条消息像是在确认或拒绝上一条定时任务草稿，但那条预览没有成功送达当前渠道，"
    "用户看不到它。不要声称已经确认或拒绝，也不要创建或修改定时任务；"
    "请简短告诉用户预览未送达，可以让用户重新生成草稿，或在 WebChat 里查看预览后再确认。"
)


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
    preview_undelivered: bool = False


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
    route: DeliveryRouteInput | None = None,
) -> DraftActionResolution:
    """按持久事实解析授权；任何一项不成立都 fail closed。"""
    action = draft_action_intent(input_text)
    if action is None or not input_message_id or submission_id is None:
        return DraftActionResolution()
    async with factory()() as session:
        submission = await session.scalar(
            select(RunSubmission).where(
                RunSubmission.id == submission_id,
                RunSubmission.tenant_id == tenant_id,
                RunSubmission.run_id == run_id,
                RunSubmission.is_deleted.is_(False),
            )
        )
        if submission is None or submission.first_seq is None:
            return DraftActionResolution()
        first_seq = int(submission.first_seq)
        start_payload = await session.scalar(
            select(CanonicalEvent.payload_json)
            .where(
                CanonicalEvent.tenant_id == tenant_id,
                CanonicalEvent.run_id == run_id,
                CanonicalEvent.submission_id == submission_id,
                CanonicalEvent.event_type == "RUN_CREATED",
                CanonicalEvent.is_deleted.is_(False),
            )
            .order_by(CanonicalEvent.seq)
            .limit(1)
        )
        if not isinstance(start_payload, dict) or start_payload.get("resumed") is not False:
            return DraftActionResolution()
        user_payload = await session.scalar(
            select(CanonicalEvent.payload_json).where(
                CanonicalEvent.tenant_id == tenant_id,
                CanonicalEvent.conversation_id == conversation_id,
                CanonicalEvent.seq == first_seq,
                CanonicalEvent.event_type == "USER_MESSAGE",
                CanonicalEvent.is_deleted.is_(False),
            )
        )
        if not isinstance(user_payload, dict):
            return DraftActionResolution()
        if str(user_payload.get("message_id") or "") != input_message_id:
            return DraftActionResolution()
        if str(user_payload.get("text") or "") != input_text:
            return DraftActionResolution()
        preview = await session.scalar(
            select(CanonicalEvent)
            .where(
                CanonicalEvent.tenant_id == tenant_id,
                CanonicalEvent.conversation_id == conversation_id,
                CanonicalEvent.event_type == "ASSISTANT_MESSAGE",
                CanonicalEvent.seq < first_seq,
                CanonicalEvent.payload_json["draft_id"].astext.isnot(None),
                CanonicalEvent.is_deleted.is_(False),
            )
            .order_by(CanonicalEvent.seq.desc())
            .limit(1)
        )
        if preview is None or preview.run_id is None or preview.run_id == run_id:
            return DraftActionResolution()
        if route is not None and route.channel in OUTBOUND_CHANNELS:
            delivered = await _preview_was_delivered(
                session,
                tenant_id=tenant_id,
                preview_run_id=preview.run_id,
                source_event_id=preview.source_event_id,
                preview_seq=int(preview.seq),
                route=route,
            )
            if not delivered:
                return DraftActionResolution(preview_undelivered=True)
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


async def _preview_was_delivered(
    session: AsyncSession,
    *,
    tenant_id: str,
    preview_run_id: uuid.UUID,
    source_event_id: uuid.UUID | None,
    preview_seq: int,
    route: DeliveryRouteInput,
) -> bool:
    """出站预览必须已有成功回执；投递身份缺失同样按未送达处理。"""
    if source_event_id is None:
        logger.warning(
            "draft_authorization_preview_without_delivery_identity seq=%s", preview_seq
        )
        return False
    receipt = await session.scalar(
        select(MessageDelivery.id).where(
            MessageDelivery.tenant_id == tenant_id,
            MessageDelivery.message_key == run_message_key(preview_run_id, source_event_id),
            MessageDelivery.target_key == delivery_target_key(route),
            MessageDelivery.status.in_((MESSAGE_DELIVERED, MESSAGE_DEGRADED)),
            MessageDelivery.is_deleted.is_(False),
        )
    )
    return receipt is not None
