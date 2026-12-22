"""投递正文（design §3.5.9 / FEAT-04）：最终结果与 Human 问题各一套模板。

渠道适配器只发送文本，因此正文必须自带用户能读懂的事实：

- COMPLETED：优先用结果里的 `summary/text/message/answer` 字段；BATCH 聚合结果给出
  成功/失败/取消计数；其它结构化结果给截断后的紧凑 JSON；大结果附 Artifact 引用；
- FAILED：错误码 + 截断后的错误摘要（deadline 命中给明确说明）；
- CANCELLED：说明已取消；
- HUMAN_QUESTION：任务名、问题、截止时间与回复方式。

文案按 `default_locale` 取 zh-CN / en-US 两套模板（RULE-i18n-001），不含任何密钥、内部栈
或 UUID——任务名由 Schedule 名称（立即任务取提醒正文）表达，执行行本身没有可读名称。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from muad_api.activity_messages import ActivityMessages, activity_messages
from muad_contracts import AttachmentRef, DeliveryMessage, TaskStatus

from ..infrastructure.models.task import TaskExecution

MAX_RESULT_CHARS = 1500
MAX_TITLE_CHARS = 120
SUMMARY_KEYS = ("summary", "text", "message", "answer")
BATCH_KEYS = ("total", "succeeded", "failed", "cancelled")
DEADLINE_CODE = "TASK_DEADLINE_EXCEEDED"
REMINDER_TEXT_KEY = "reminder_text"
MAX_ERROR_CHARS = 4096


def _texts(locale: str) -> ActivityMessages:
    return activity_messages(locale if locale in ("en-US", "zh-CN") else "zh-CN")


def _failure_reason(task: TaskExecution, texts: ActivityMessages) -> str:
    if task.error_code == "ARTIFACT_TOO_SMALL":
        return texts.fixed("artifact_too_small")
    if task.error_code == "SKILL_OUTPUT_CONTRACT_VIOLATION":
        return texts.fixed("task_delivery_contract_failed")
    if task.error_code == "SKILL_EXECUTION_FAILED":
        detail = (task.error_message or "")[:MAX_ERROR_CHARS + 1].strip().rstrip("。.")
        if detail:
            return texts.fixed("task_delivery_skill_detail", detail=_truncate(detail, MAX_ERROR_CHARS))
        return texts.fixed("task_delivery_skill_failed")
    if task.error_code == "COMMAND_BLOCKED":
        return texts.fixed("task_delivery_command_blocked")
    if task.error_code == "SANDBOX_UNAVAILABLE":
        return texts.fixed("task_delivery_sandbox_unavailable")
    if task.error_code == "TASK_COMMAND_BLOCKED":
        return texts.fixed("task_delivery_task_command_blocked")
    return texts.fixed("task_delivery_failure_fallback")


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _result_summary(result: Mapping[str, Any] | None, texts: ActivityMessages) -> str | None:
    if not result:
        return None
    for key in SUMMARY_KEYS:
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return _truncate(value.strip(), MAX_RESULT_CHARS)
    if all(isinstance(result.get(key), int) for key in BATCH_KEYS):
        return texts.fixed("task_delivery_batch", **{key: result[key] for key in BATCH_KEYS})
    compact = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _truncate(compact, MAX_RESULT_CHARS)


def task_title(task: TaskExecution, schedule_name: str | None, locale: str) -> str:
    """投递正文里的任务名：Schedule 名称优先，立即任务退回冻结的提醒正文。"""
    if schedule_name and schedule_name.strip():
        return _truncate(schedule_name.strip(), MAX_TITLE_CHARS)
    payload = task.input_json if isinstance(task.input_json, Mapping) else {}
    reminder = payload.get(REMINDER_TEXT_KEY)
    if isinstance(reminder, str) and reminder.strip():
        return _truncate(reminder.strip(), MAX_TITLE_CHARS)
    return _texts(locale).fixed("task_delivery_fallback_title")


def _completed_text(
    task: TaskExecution,
    title: str,
    texts: ActivityMessages,
    failed_items: tuple[str, ...] = (),
) -> str:
    lines = [texts.fixed("task_delivery_completed", title=title)]
    summary = _result_summary(task.result_json, texts)
    if summary:
        lines.append(summary)
    if failed_items:
        lines.append(texts.fixed("task_delivery_batch_failed_items", items=", ".join(failed_items)))
    if task.result_artifact_id is not None:
        lines.append(texts.fixed("task_delivery_artifact", artifact_id=task.result_artifact_id))
    return "\n".join(lines)


def build_delivery_message(
    task: TaskExecution,
    locale: str,
    *,
    title: str,
    artifact: AttachmentRef | None = None,
    failed_items: tuple[str, ...] = (),
) -> DeliveryMessage:
    texts = _texts(locale)
    if task.status == str(TaskStatus.COMPLETED):
        if artifact is not None:
            # 有产物就**发产物**，不再给用户一串 UUID（FEAT-09 的硬要求）。
            # 形态由渠道中立的 `kind` 决定，渠道怎么发是适配器的事。
            return DeliveryMessage(
                type="image" if artifact.kind == "IMAGE" else "artifact",
                artifact=artifact,
            )
        return DeliveryMessage(text=_completed_text(task, title, texts, failed_items))
    if task.status == str(TaskStatus.FAILED):
        if task.error_code == DEADLINE_CODE:
            return DeliveryMessage(text=texts.fixed("task_delivery_deadline", title=title))
        text = texts.fixed(
            "task_delivery_failed", title=title, reason=_failure_reason(task, texts),
            code=task.error_code or "UNKNOWN",
        )
        partial = task.result_json if isinstance(task.result_json, Mapping) else None
        if partial is not None and partial.get("partial") is True:
            # 失败前已产出的部分结果不只留在库里：投递正文也给用户看到摘要。
            summary = _result_summary(partial, texts)
            if summary:
                text = "\n".join([text, texts.fixed("task_delivery_partial", summary=summary)])
        return DeliveryMessage(text=text)
    return DeliveryMessage(text=texts.fixed("task_delivery_cancelled", title=title))


def build_human_question_message(
    *,
    title: str,
    locale: str,
) -> DeliveryMessage:
    """IM 短提醒：完整问题只留任务中心，渠道不投问题正文（design §3.7）。"""
    return DeliveryMessage(text=_texts(locale).fixed("task_delivery_question_short", title=title))


__all__ = ["build_delivery_message", "build_human_question_message", "task_title"]
