"""Schedule Draft 预览的 canonical 写入：预览是**普通助手消息**。

三条硬边界（design §3.3 / §4.1 / §4.3）：

- **普通消息**：预览正文由 Runtime 从 Draft DTO 渲染，写成 `ASSISTANT_MESSAGE` +
  `message.completed`；公开流与历史都只看到这段正文，卡片协议不再存在。
- **持久且可重建**：canonical payload 额外保存 `draft_id`/`draft_hash`/`expires_at`，
  历史/SSE 的公开投影只取 `text`；刷新后确认门禁仍按这条持久事实定位「最近预览」。
- **幂等**：`source_event_id` 由 (Run, Draft, hash) 派生 —— 同一工具调用的重试拿回原 seq，
  不会在同一会话里长出第二条预览。

事务里只有一条事件写入；提交后才唤醒追尾订阅者（唤醒失败只降级为有界补查）。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from muad_contracts import OUTBOUND_CHANNELS, DeliveryRouteInput, delivery_target_key
from muad_contracts.scheduling import SchedulePreview
from muad_logging import get_logger

from ..infrastructure.db import SessionFactoryProvider
from ..metrics import CHANNEL_DELIVERY_FAILURE_METRIC, record_reason
from .activity_messages import activity_messages
from .event_tail_hub import get_event_tail_hub
from .message_delivery import (
    MAX_DELIVERY_TEXT_CHARS,
    MESSAGE_KIND_ASSISTANT,
    MessageDeliveryPayload,
    enqueue_message_delivery,
    run_message_key,
)
from .run_events import EventWriter

logger = get_logger(__name__)

#: 预览是普通助手消息：canonical 身份与公开流词表都不再引入新事件类型。
SCHEDULE_DRAFT_PREVIEW_EVENT = "ASSISTANT_MESSAGE"
SCHEDULE_DRAFT_PREVIEW_STREAM_TYPE = "message.completed"

#: `source_event_id` 的命名空间（固定值：换命名空间等于换一套幂等身份）。
DRAFT_PREVIEW_NAMESPACE = uuid.UUID("0c8f5d2e-76b4-4a19-9e63-1f9a7c2d5b08")

@dataclass(frozen=True, slots=True)
class ScheduleDraftPreview:
    """预览渲染所需的 Draft 事实（不是公开卡片 DTO）。"""

    draft_id: uuid.UUID
    draft_hash: str
    kind: str
    expires_at: datetime
    preview: SchedulePreview


#: UPDATE 差异的字段 → 文案 key；未知字段回落原键名（不隐藏差异）。
DIFF_LABEL_KEYS: dict[str, str] = {
    "name": "schedule_draft_diff_name",
    "payload": "schedule_draft_diff_payload",
    "recurrence": "schedule_draft_diff_recurrence",
    "delivery_intent": "schedule_draft_diff_delivery",
    "tools": "schedule_draft_diff_tools",
    "session_target": "schedule_draft_diff_session_target",
    "context": "schedule_draft_diff_context",
    "policy.workday_only": "schedule_draft_diff_policy_workday_only",
}


def draft_preview_source_event_id(
    *, run_id: uuid.UUID, draft_id: uuid.UUID, draft_hash: str
) -> uuid.UUID:
    """同一 Run 内同一 Draft（同 hash）的重试必须映射到同一行。"""
    return uuid.uuid5(
        DRAFT_PREVIEW_NAMESPACE, f"schedule-draft:{run_id}:{draft_id}:{draft_hash}"
    )


def _short(value: Any, *, limit: int = 120) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _display_diff_value(value: Any, field: str, locale: str) -> str:
    if field == "policy.workday_only" and isinstance(value, bool):
        activity = activity_messages(locale)
        return activity.fixed(
            "schedule_draft_diff_yes" if value else "schedule_draft_diff_no"
        )
    return _short(value)


def _format_moment(value: datetime, timezone_name: str) -> str:
    """按调度时区展示墙钟时间；时区名与 `when` 行一致，避免 UTC 误读。"""
    local = value.astimezone(ZoneInfo(timezone_name))
    return f"{local.strftime('%Y-%m-%d %H:%M')} ({timezone_name})"


def _delivery_text(card: ScheduleDraftPreview, locale: str) -> str:
    activity = activity_messages(locale)
    preview = card.preview
    if str(preview.delivery) != "PUSH":
        return activity.fixed("schedule_draft_delivery_none")
    if preview.push_target_label:
        return activity.fixed("schedule_draft_delivery_push", target=preview.push_target_label)
    return activity.fixed("schedule_draft_delivery_push_current")


def _budget_text(card: ScheduleDraftPreview, locale: str) -> str:
    activity = activity_messages(locale)
    if card.preview.budget_source == "PLATFORM":
        return activity.fixed("schedule_draft_budget_platform")
    return activity.fixed("schedule_draft_budget_none")


def render_schedule_draft_preview(
    card: ScheduleDraftPreview, *, locale: str
) -> str:
    """Draft DTO → 普通消息正文：做什么/何时/首次触发/结果去哪看/依赖/预算/UPDATE 差异。"""
    activity = activity_messages(locale)
    preview = card.preview
    title_key = (
        "schedule_draft_preview_title_update"
        if str(card.kind) == "UPDATE"
        else "schedule_draft_preview_title"
    )
    lines = [
        activity.fixed(title_key),
        "",
        activity.fixed("schedule_draft_what", value=preview.what),
        activity.fixed("schedule_draft_when", value=preview.when),
        activity.fixed(
            "schedule_draft_first_fire",
            value=_format_moment(preview.first_fire_at, preview.timezone),
        ),
        activity.fixed("schedule_draft_delivery", value=_delivery_text(card, locale)),
    ]
    if preview.dependencies:
        lines.append(
            activity.fixed(
                "schedule_draft_dependencies", value="、".join(preview.dependencies)
            )
        )
    lines.append(activity.fixed("schedule_draft_budget", value=_budget_text(card, locale)))
    if preview.diff:
        lines.append("")
        lines.append(activity.fixed("schedule_draft_diff_header"))
        for entry in preview.diff:
            label_key = DIFF_LABEL_KEYS.get(entry.field)
            label = (
                activity.fixed(label_key, field=entry.field)
                if label_key is not None
                else entry.field
            )
            lines.append(
                activity.fixed(
                    "schedule_draft_diff_line",
                    field=label,
                    before=_display_diff_value(entry.before, entry.field, locale),
                    after=_display_diff_value(entry.after, entry.field, locale),
                )
            )
    lines.extend(["", activity.fixed("schedule_draft_preview_footer")])
    return "\n".join(lines)


async def publish_schedule_draft_preview(
    session_factory: SessionFactoryProvider,
    *,
    tenant_id: str,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    card: ScheduleDraftPreview,
    locale: str,
    route: DeliveryRouteInput | None = None,
    agent_id: uuid.UUID | None = None,
    platform_user_id: uuid.UUID | None = None,
) -> int:
    """写入 Draft 预览消息并返回持久 `seq`；同一 (Run, Draft, hash) 重放原行。

    有出站路由时，预览正文在同一事务里写进统一的 `message_delivery`（kind=ASSISTANT），
    由既有投递泵发往该会话的 IM 通道；没有出站路由（WebChat）时只留 canonical 消息。
    投递入队失败只降级（日志 + 指标），不回滚已经写好的预览。
    """
    text = render_schedule_draft_preview(card, locale=locale)
    payload = {
        "text": text,
        "draft_id": str(card.draft_id),
        "draft_hash": card.draft_hash,
        "expires_at": card.expires_at.isoformat(),
    }
    source_event_id = draft_preview_source_event_id(
        run_id=run_id, draft_id=card.draft_id, draft_hash=card.draft_hash
    )
    async with session_factory()() as session, session.begin():
        seq = await EventWriter(session).append(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            run_id=run_id,
            event_type=SCHEDULE_DRAFT_PREVIEW_EVENT,
            stream_type=SCHEDULE_DRAFT_PREVIEW_STREAM_TYPE,
            payload=payload,
            source_event_id=source_event_id,
        )
        if route is not None and route.channel in OUTBOUND_CHANNELS:
            delivery_text = text
            if len(delivery_text) > MAX_DELIVERY_TEXT_CHARS:
                logger.warning(
                    "schedule_draft_preview_delivery_truncated draft_id=%s", card.draft_id
                )
                delivery_text = delivery_text[:MAX_DELIVERY_TEXT_CHARS]
            try:
                async with session.begin_nested():
                    await enqueue_message_delivery(
                        session,
                        tenant_id=tenant_id,
                        owner_type="RUN",
                        owner_id=run_id,
                        message_key=run_message_key(run_id, source_event_id),
                        kind=MESSAGE_KIND_ASSISTANT,
                        target_key=delivery_target_key(route),
                        route=route,
                        payload=MessageDeliveryPayload(text=delivery_text),
                        agent_id=agent_id,
                        platform_user_id=platform_user_id,
                    )
            except Exception as exc:  # noqa: BLE001 - 入队失败不能丢已写好的预览
                record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "draft_preview_enqueue_failed")
                logger.warning(
                    "schedule_draft_preview_delivery_failed draft_id=%s error=%s",
                    card.draft_id,
                    type(exc).__name__,
                )
    await _wake(tenant_id=tenant_id, conversation_id=conversation_id)
    return seq


async def _wake(*, tenant_id: str, conversation_id: uuid.UUID) -> None:
    """提交后唤醒追尾订阅者：失败只降级为 PG 有界补查，不影响已提交的事件。"""
    try:
        await get_event_tail_hub().publish(tenant_id=tenant_id, conversation_id=conversation_id)
    except Exception as exc:  # noqa: BLE001 - 唤醒是提示，绝不允许回滚已提交的事实
        logger.warning(
            "schedule_draft_preview_wake_failed conversation_id=%s error=%s",
            conversation_id,
            type(exc).__name__,
        )


__all__ = [
    "SCHEDULE_DRAFT_PREVIEW_EVENT",
    "SCHEDULE_DRAFT_PREVIEW_STREAM_TYPE",
    "draft_preview_source_event_id",
    "publish_schedule_draft_preview",
    "render_schedule_draft_preview",
]
