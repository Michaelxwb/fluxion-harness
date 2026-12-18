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

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from muad_api.activity_messages import ActivityMessages, activity_messages
from muad_contracts import OUTBOUND_CHANNELS, DeliveryRouteInput
from muad_contracts.scheduling import ScheduleDestination, SchedulePreview
from muad_logging import get_logger
from muad_message_delivery import run_message_key
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactoryProvider
from ..metrics import CHANNEL_DELIVERY_FAILURE_METRIC, record_reason
from .event_tail_hub import get_event_tail_hub
from .message_delivery import (
    MAX_DELIVERY_TEXT_CHARS,
    MESSAGE_KIND_ASSISTANT,
    MessageDeliveryPayload,
    enqueue_message_delivery,
)
from .run_events import EventWriter

logger = get_logger(__name__)

#: 预览是普通助手消息：canonical 身份与公开流词表都不再引入新事件类型。
SCHEDULE_DRAFT_PREVIEW_EVENT = "ASSISTANT_MESSAGE"
SCHEDULE_DRAFT_PREVIEW_STREAM_TYPE = "message.completed"

#: `source_event_id` 的命名空间（固定值：换命名空间等于换一套幂等身份）。
DRAFT_PREVIEW_NAMESPACE = uuid.UUID("0c8f5d2e-76b4-4a19-9e63-1f9a7c2d5b08")

@dataclass(slots=True)
class DraftReply:
    """仅本执行段的独立草稿回合可以用预览结束原回复流。"""

    standalone: bool = False
    published: bool = False


@dataclass(frozen=True, slots=True)
class ScheduleDraftPreview:
    """预览渲染所需的 Draft 事实（不是公开卡片 DTO）。"""

    draft_id: uuid.UUID
    draft_hash: str
    kind: str
    expires_at: datetime
    preview: SchedulePreview


DIFF_LABEL_KEYS = {
    "name": "schedule_draft_diff_name",
    "recurrence": "schedule_draft_diff_recurrence",
    "delivery_intent": "schedule_draft_diff_delivery",
    "policy.workday_only": "schedule_draft_diff_policy_workday_only",
}

#: 预览文本的固定上限：超长指令/依赖名称截断后仍保留确认所需信息。
PREVIEW_WHAT_MAX_CHARS = 240
PREVIEW_DEPENDENCY_LABEL_MAX_CHARS = 120
PREVIEW_DEPENDENCIES_MAX_CHARS = 240
MODE_LABEL_KEYS = {
    "REMINDER": "schedule_draft_mode_reminder",
    "SKILL": "schedule_draft_mode_skill",
    "AGENTIC": "schedule_draft_mode_agentic",
}
_UUID_TEXT = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_INTERNAL_TOOL_LABELS = frozenset({"execute_skill"})


def draft_preview_source_event_id(
    *, run_id: uuid.UUID, draft_id: uuid.UUID, draft_hash: str
) -> uuid.UUID:
    """同一 Run 内同一 Draft（同 hash）的重试必须映射到同一行。"""
    return uuid.uuid5(
        DRAFT_PREVIEW_NAMESPACE, f"schedule-draft:{run_id}:{draft_id}:{draft_hash}"
    )


def _display_diff_value(value: Any, field: str, locale: str) -> str:
    activity = activity_messages(locale)
    if field == "policy.workday_only" and isinstance(value, bool):
        return activity.fixed("schedule_draft_diff_yes" if value else "schedule_draft_diff_no")
    if field == "name" and isinstance(value, str):
        return _escape_markdown(value)
    if field == "delivery_intent":
        return activity.fixed("schedule_draft_delivery_none" if value == "NONE" else "schedule_target_other")
    if field == "recurrence" and isinstance(value, dict):
        cron = value.get("cron")
        zone = value.get("timezone")
        if isinstance(cron, str):
            return f"{cron} ({zone})" if zone else cron
        if isinstance(value.get("run_at"), str) and isinstance(zone, str):
            return _format_moment(datetime.fromisoformat(value["run_at"]), zone)
    return "—"


def _format_moment(value: datetime, timezone_name: str) -> str:
    """按调度时区展示墙钟时间；时区名与 `when` 行一致，避免 UTC 误读。"""
    local = value.astimezone(ZoneInfo(timezone_name))
    return f"{local.strftime('%Y-%m-%d %H:%M')} ({timezone_name})"


_MARKDOWN_DYNAMIC = re.compile(r"([\\*_~`\[\]|])")
_MARKDOWN_BLOCK = re.compile(r"^([ \t]*)(?:([#>+-])|(\d+)([.)]))", re.MULTILINE)


def _escape_markdown(value: str) -> str:
    """任务名与差异值按字面展示，包括行首标题、列表和引用。"""
    inline = _MARKDOWN_DYNAMIC.sub(r"\\\1", value)
    return _MARKDOWN_BLOCK.sub(r"\1\3\\\2\4", inline)


def _one_line(value: str) -> str:
    return " ".join(value.split())


def _bounded(value: str, limit: int) -> str:
    text = _one_line(value)
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


def _escaped_bounded(value: str, limit: int) -> str:
    """先按字面转义再限制最终展示长度；截断不留下半个反斜杠转义。"""
    escaped = _escape_markdown(_one_line(value))
    if len(escaped) <= limit:
        return escaped
    cut = escaped[: max(1, limit - 1)]
    trailing = len(cut) - len(cut.rstrip("\\"))
    if trailing % 2 == 1:
        cut = cut[:-1]
    return cut + "…"


def _mode_text(mode: object, activity: ActivityMessages) -> str:
    key = MODE_LABEL_KEYS.get(str(mode))
    if key is not None:
        return activity.fixed(key)
    return activity.fixed("schedule_label_unknown")


def _safe_dependency_labels(preview: SchedulePreview) -> tuple[list[str], int]:
    """返回可安全展示的业务名称与依赖总数；内部 key/UUID 绝不进入正文。"""
    dependencies = [str(item) for item in preview.dependencies]
    dependency_keys = set(dependencies)
    labels: list[str] = []
    for raw in preview.dependency_labels:
        if not isinstance(raw, str):
            continue
        label = _one_line(raw)
        if (
            not label
            or label in dependency_keys
            or label in _INTERNAL_TOOL_LABELS
            or label.startswith(("SKILL:", "MCP:"))
            or _UUID_TEXT.search(label)
        ):
            continue
        labels.append(_bounded(label, PREVIEW_DEPENDENCY_LABEL_MAX_CHARS))
    if dependencies and len(labels) != len(dependencies):
        return [], len(dependencies)
    return labels, len(dependencies)


def destination_text(destination: ScheduleDestination, locale: str) -> str:
    activity = activity_messages(locale)
    if destination.kind == "NONE":
        return activity.fixed("schedule_draft_delivery_none")
    if destination.kind == "CURRENT_IM":
        return activity.fixed("schedule_draft_delivery_push_current")
    if destination.kind == "BOUND_IM":
        display_key = {
            "WECOM": "schedule_target_display_wecom",
            "WEBCHAT": "schedule_target_display_webchat",
        }.get(destination.channel or "", "schedule_target_display_other")
        return activity.fixed(
            "schedule_draft_delivery_push",
            target=activity.fixed(display_key),
        )
    return activity.fixed("schedule_target_other")


def _changes(preview: SchedulePreview, locale: str) -> list[str]:
    activity = activity_messages(locale)
    lines: list[str] = []
    for entry in preview.diff or []:
        label = DIFF_LABEL_KEYS.get(entry.field)
        if label:
            lines.append(activity.fixed(
                "schedule_draft_diff_line", field=activity.fixed(label),
                before=_display_diff_value(entry.before, entry.field, locale),
                after=_display_diff_value(entry.after, entry.field, locale),
            ))
        elif entry.field == "delivery_target":
            lines.append(activity.fixed("schedule_target_changed"))
        elif entry.field in ("payload", "context"):
            lines.append(activity.fixed("schedule_content_changed"))
        else:
            lines.append(activity.fixed("schedule_settings_changed"))
    return list(dict.fromkeys(lines))


def render_schedule_draft_preview(card: ScheduleDraftPreview, *, locale: str) -> str:
    activity = activity_messages(locale)
    preview = card.preview
    title = (
        "schedule_draft_preview_title_update"
        if str(card.kind) == "UPDATE"
        else "schedule_draft_preview_title"
    )
    lines = [
        activity.fixed(title),
        _escape_markdown(preview.effective_name),
        activity.fixed("schedule_draft_mode", value=_mode_text(preview.mode, activity)),
        activity.fixed(
            "schedule_draft_what",
            value=_escaped_bounded(preview.what, PREVIEW_WHAT_MAX_CHARS),
        ),
    ]
    rule = preview.recurrence
    first = _format_moment(preview.first_fire_at, rule.timezone)
    if rule.cron:
        lines.append(activity.fixed("schedule_draft_when", value=f"CRON {rule.cron} ({rule.timezone})"))
        lines.append(activity.fixed("schedule_draft_first_fire", value=first))
        workdays = _display_diff_value(preview.policy.workday_only, "policy.workday_only", locale)
        lines.append(activity.fixed("schedule_workdays", value=workdays))
    else:
        lines.append(activity.fixed("schedule_once", value=first))
    labels, dependency_count = _safe_dependency_labels(preview)
    if labels:
        separator = "、" if locale.startswith("zh") else ", "
        lines.append(
            activity.fixed(
                "schedule_draft_dependencies",
                value=_escaped_bounded(
                    separator.join(labels), PREVIEW_DEPENDENCIES_MAX_CHARS
                ),
            )
        )
    elif dependency_count:
        lines.append(
            activity.fixed("schedule_draft_dependencies_count", count=dependency_count)
        )
    budget_key = (
        "schedule_draft_budget_platform"
        if preview.budget_source == "PLATFORM"
        else "schedule_draft_budget_none"
    )
    lines.append(
        activity.fixed("schedule_draft_budget", value=activity.fixed(budget_key))
    )
    lines.append(
        activity.fixed(
            "schedule_draft_delivery",
            value=destination_text(preview.destination, locale),
        )
    )
    lines.extend(_changes(preview, locale))
    lines.append(activity.fixed("schedule_draft_preview_footer"))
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
    message_id: str | None = None,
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
    published = True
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
            published = await _enqueue_preview(
                session, tenant_id=tenant_id, run_id=run_id, source_event_id=source_event_id,
                draft_id=card.draft_id, text=text, route=route, message_id=message_id,
                agent_id=agent_id, platform_user_id=platform_user_id,
            )
    await _wake(tenant_id=tenant_id, conversation_id=conversation_id)
    if not published:
        raise RuntimeError("Draft delivery enqueue failed")
    return seq


async def _enqueue_preview(
    session: AsyncSession, *, tenant_id: str, run_id: uuid.UUID, source_event_id: uuid.UUID,
    draft_id: uuid.UUID, text: str, route: DeliveryRouteInput, message_id: str | None,
    agent_id: uuid.UUID | None, platform_user_id: uuid.UUID | None,
) -> bool:
    delivery_text = text
    if len(delivery_text) > MAX_DELIVERY_TEXT_CHARS:
        logger.warning(
            "schedule_draft_preview_delivery_truncated draft_id=%s", draft_id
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
                route=route,
                message_id=message_id,
                payload=MessageDeliveryPayload(text=delivery_text),
                agent_id=agent_id,
                platform_user_id=platform_user_id,
            )
    except Exception as exc:  # noqa: BLE001 - 入队失败不能丢已写好的预览
        record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "draft_preview_enqueue_failed")
        logger.warning(
            "schedule_draft_preview_delivery_failed draft_id=%s error=%s",
            draft_id,
            type(exc).__name__,
        )
        return False
    return True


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
