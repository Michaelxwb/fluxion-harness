"""Draft 确认/拒绝的授权绑定：受理事实一次决定动作、消息与预览。

确认工具只能作用于**用户刚刚看到的那一条**预览：动作来自当前提交的持久文本，目标来自
当前用户消息之前、上一轮用户消息之后的那条 `draft_id` 助手消息。`RUN_CREATED.resumed`
不是 `False`（本次消息不是一条新 Run 的入站消息）时一律不授权。

授权在执行器构建前解析一次，工具注册与执行都只消费这一份结果；执行期不再读“最近一条
预览”，因此不会出现“注册时看的是 A、执行时确认的是 B”的双重推断。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal

from muad_logging import get_logger
from sqlalchemy import func, select

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.models.runtime import CanonicalEvent, RunSubmission
from .memory_proposals import CONFIRM_VERB, REJECT_VERB

logger = get_logger(__name__)

DraftAction = Literal["CONFIRM", "REJECT"]


@dataclass(frozen=True, slots=True)
class DraftActionAuthorization:
    """一条用户消息对一条 Draft 预览的确认/拒绝授权。"""

    action: DraftAction
    draft_id: uuid.UUID
    draft_hash: str
    confirmation_ref: str
    preview_seq: int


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
) -> DraftActionAuthorization | None:
    """按持久事实解析授权；任何一项不成立都返回 None（fail closed）。"""
    action = draft_action_intent(input_text)
    if action is None or not input_message_id or submission_id is None:
        return None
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
            return None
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
            return None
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
            return None
        if str(user_payload.get("message_id") or "") != input_message_id:
            return None
        if str(user_payload.get("text") or "") != input_text:
            return None
        previous_seq = await session.scalar(
            select(func.max(CanonicalEvent.seq)).where(
                CanonicalEvent.tenant_id == tenant_id,
                CanonicalEvent.conversation_id == conversation_id,
                CanonicalEvent.event_type == "USER_MESSAGE",
                CanonicalEvent.seq < first_seq,
                CanonicalEvent.is_deleted.is_(False),
            )
        )
        preview = await session.scalar(
            select(CanonicalEvent)
            .where(
                CanonicalEvent.tenant_id == tenant_id,
                CanonicalEvent.conversation_id == conversation_id,
                CanonicalEvent.event_type == "ASSISTANT_MESSAGE",
                CanonicalEvent.seq > (previous_seq or 0),
                CanonicalEvent.seq < first_seq,
                CanonicalEvent.payload_json["draft_id"].astext.isnot(None),
                CanonicalEvent.is_deleted.is_(False),
            )
            .order_by(CanonicalEvent.seq.desc())
            .limit(1)
        )
    if preview is None or preview.run_id == run_id:
        return None
    payload = preview.payload_json if isinstance(preview.payload_json, dict) else {}
    try:
        draft_id = uuid.UUID(str(payload["draft_id"]))
        draft_hash = str(payload["draft_hash"])
    except (KeyError, TypeError, ValueError):
        logger.warning("draft_authorization_unreadable seq=%s", preview.seq)
        return None
    if not draft_hash:
        return None
    return DraftActionAuthorization(
        action=action,
        draft_id=draft_id,
        draft_hash=draft_hash,
        confirmation_ref=input_message_id,
        preview_seq=int(preview.seq),
    )
