"""Task 消息发件箱（design §3.2/§4.6）：冻结“目标 + 正文/产物引用 + 稳定身份”。

只在**终态事务或问题创建事务**里调用。纪律：

1. 外部目标只来自创建时冻结的路由（立即）或所属修订的显式 PUSH（定时），不重新发现收件人；
2. `payload_json` 冻结有界快照；需要本地化文案的终态先写 `PREPARING`，由同一消费者按
   首次准备的租户语言生成后转 `PENDING`；
3. 附件按 `logical_file_id` 取最新版本，按 `artifact_id + checksum` 引用，任务中心与
   push 读同一份事实；
4. 构造失败仍保留可恢复的准备事实；连目标都无法确定时记录失败，不猜替代会话。

Worker 消费者在 `delivery/message_outbox.py`；本模块只写，不发送。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

import sqlalchemy as sa
from muad_contracts import (
    MAX_MESSAGE_DELIVERY_ATTACHMENTS,
    AttachmentRef,
    DeliveryIntent,
    DeliveryRouteInput,
    MessageDeliveryPayloadInput,
    TerminalStatus,
    delivery_target_key,
)
from muad_contracts.enums import OUTBOUND_CHANNELS
from muad_logging import get_logger
from muad_message_delivery import execution_final_key, human_question_key
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.task import (
    DeliveryRoute,
    TaskExecution,
    TaskHumanInteraction,
    TaskMessageOutbox,
    TaskSchedule,
    TaskScheduleRevision,
)
from .task_outputs import load_task_outputs

logger = get_logger(__name__)

MESSAGE_KIND_TASK_RESULT = "TASK_RESULT"
MESSAGE_KIND_HUMAN_QUESTION = "HUMAN_QUESTION"
OUTBOX_PREPARING = "PREPARING"
OUTBOX_PENDING = "PENDING"
DELIVERY_INTENT_PUSH = str(DeliveryIntent.PUSH)
MAX_OUTBOX_TEXT_CHARS = 1500
MAX_OUTBOX_ATTACHMENTS = MAX_MESSAGE_DELIVERY_ATTACHMENTS
SUMMARY_KEYS = ("summary", "text", "message", "answer")
KNOWN_KINDS = ("IMAGE", "DOCUMENT", "OTHER")
NO_CHANGE_STATUS = "no_change"
CODE_PREPARE_SOURCE_MISSING = "MESSAGE_OUTBOX_SOURCE_MISSING"
CODE_PREPARE_ROUTE_INVALID = "MESSAGE_OUTBOX_ROUTE_INVALID"
CODE_PREPARE_ROUTE_CONFLICT = "MESSAGE_OUTBOX_ROUTE_CONFLICT"
CODE_PREPARE_EMPTY = "MESSAGE_OUTBOX_EMPTY"
CODE_PREPARE_NOT_TERMINAL = "MESSAGE_OUTBOX_NOT_TERMINAL"
CODE_PREPARE_QUESTION_CLOSED = "MESSAGE_OUTBOX_QUESTION_CLOSED"


class OutboxPrepareError(Exception):
    """准备失败：`retryable=False` 时 outbox 直接 FAILED，不无限重试。"""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


async def enqueue_task_message_outbox(
    session: AsyncSession,
    task: TaskExecution,
    moment: datetime,
    *,
    status: TerminalStatus | None = None,
    result: Mapping[str, Any] | None = None,
) -> bool:
    """按目标写终态消息；返回该任务是否已有 outbox（供调用方跳过旧文本投递）。"""
    if task.parent_id is not None:
        return False
    terminal = status or TerminalStatus(task.status)
    pushes = await _push_routes(session, task)
    if not pushes:
        return False
    try:
        prepared = await _terminal_payload(session, task, terminal, result)
    except Exception:  # noqa: BLE001 - 构造失败保留可恢复准备事实
        logger.warning(
            "task_outbox_prepare_deferred",
            extra={"task_id": str(task.id)},
            exc_info=True,
        )
        prepared = ({}, OUTBOX_PREPARING)
    if prepared is None:
        return False
    payload, row_status = prepared
    written = False
    for push in pushes:
        written = await _insert_outbox(
            session,
            tenant_id=task.tenant_id,
            task_id=task.id,
            message_key=execution_final_key(task.id),
            kind=MESSAGE_KIND_TASK_RESULT,
            push=push,
            payload=payload,
            status=row_status,
            moment=moment,
        ) or written
    return written


async def enqueue_human_question_outbox(
    session: AsyncSession,
    task: TaskExecution,
    interaction: TaskHumanInteraction,
    moment: datetime,
) -> bool:
    """问题创建事务内登记 `human:{interaction_id}`；没有外部目标时不写。"""
    push = await _question_push(session, task)
    if push is None:
        return False
    return await _insert_outbox(
        session,
        tenant_id=task.tenant_id,
        task_id=task.id,
        message_key=human_question_key(interaction.id),
        kind=MESSAGE_KIND_HUMAN_QUESTION,
        push=push,
        payload={},
        status=OUTBOX_PREPARING,
        moment=moment,
    )


async def _insert_outbox(
    session: AsyncSession,
    *,
    tenant_id: str,
    task_id: uuid.UUID,
    message_key: str,
    kind: str,
    push: _PushRoute,
    payload: dict[str, Any],
    status: str,
    moment: datetime,
) -> bool:
    values = {
        "tenant_id": tenant_id,
        "task_id": task_id,
        "message_key": message_key,
        "kind": kind,
        "target_key": push.target_key,
        "route_json": push.route.model_dump(mode="json"),
        "payload_json": payload,
        "status": status,
        "attempts": 0,
        "next_attempt_at": moment,
    }
    await session.execute(
        pg_insert(TaskMessageOutbox)
        .values(id=uuid.uuid4(), **values)
        .on_conflict_do_nothing(
            index_elements=[
                TaskMessageOutbox.tenant_id,
                TaskMessageOutbox.task_id,
                TaskMessageOutbox.message_key,
                TaskMessageOutbox.target_key,
            ]
        )
    )
    return True


async def _terminal_payload(
    session: AsyncSession,
    task: TaskExecution,
    status: TerminalStatus,
    result: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], str] | None:
    """成功且有内容即冻结；需要本地化文案的终态留给准备阶段。`None` 表示明确静默。"""
    if status is TerminalStatus.FAILED or status is TerminalStatus.CANCELLED:
        return {}, OUTBOX_PREPARING
    attachments = await _output_attachments(session, task)
    no_change = _result_status(result) == NO_CHANGE_STATUS
    text = "" if no_change else _result_text(task, result)
    if not attachments and not text:
        return None if no_change else ({}, OUTBOX_PREPARING)
    needs_summary = not no_change and _needs_completion_text(result)
    row_status = OUTBOX_PREPARING if needs_summary and not text else OUTBOX_PENDING
    single = _single_type(attachments) if not text else None
    payload = MessageDeliveryPayloadInput(
        text=text,
        attachments=attachments,
        single_type=single,
    )
    return payload.model_dump(mode="json"), row_status


def _needs_completion_text(result: Mapping[str, Any] | None) -> bool:
    """Batch/汇总结果即使带文件也要有文字结论；纯文件样本保持只发文件。"""
    if not isinstance(result, Mapping):
        return False
    return any(key in result for key in ("total", "succeeded", "failed", "cancelled"))


def _single_type(attachments: list[AttachmentRef]) -> Literal["image", "artifact"] | None:
    if len(attachments) != 1:
        return None
    return "image" if attachments[0].kind == "IMAGE" else "artifact"


async def _push_routes(session: AsyncSession, task: TaskExecution) -> list[_PushRoute]:
    """定时用修订目标；立即任务只回创建时冻结的原目标，不重新发现收件人。"""
    if task.schedule_revision_id is not None:
        route_id = await scheduled_push_route_id(session, task)
        target = await _route_row_to_push(session, task, route_id) if route_id else None
        return [target] if target is not None else []
    if task.immediate_route_id is None:
        return []
    original = await _route_row_to_push(session, task, task.immediate_route_id)
    return [original] if original is not None else []


async def _question_push(
    session: AsyncSession, task: TaskExecution
) -> _PushRoute | None:
    if task.schedule_revision_id is not None:
        route_id = await scheduled_push_route_id(session, task)
        return await _route_row_to_push(session, task, route_id) if route_id else None
    if task.immediate_route_id is None:
        return None
    return await _route_row_to_push(session, task, task.immediate_route_id)


async def scheduled_push_route_id(session: AsyncSession, task: TaskExecution) -> uuid.UUID | None:
    """Read only the explicit PUSH destination of the frozen revision for this execution."""
    return await session.scalar(
        sa.select(TaskScheduleRevision.delivery_route_id).where(
            TaskScheduleRevision.id == task.schedule_revision_id,
            TaskScheduleRevision.tenant_id == task.tenant_id,
            TaskScheduleRevision.is_deleted.is_(False),
            TaskScheduleRevision.delivery_intent == DELIVERY_INTENT_PUSH,
        )
    )


async def _route_row_to_push(
    session: AsyncSession, task: TaskExecution, route_id: uuid.UUID
) -> _PushRoute | None:
    route_row = await session.scalar(
        sa.select(DeliveryRoute).where(
            DeliveryRoute.id == route_id,
            DeliveryRoute.tenant_id == task.tenant_id,
        )
    )
    if route_row is None:
        logger.warning(
            "task_outbox_route_missing",
            extra={"task_id": str(task.id), "route_id": str(route_id)},
        )
        return None
    try:
        route = DeliveryRouteInput.model_validate(route_row.route_json or {})
    except ValueError:
        logger.warning(
            "task_outbox_route_invalid",
            extra={"task_id": str(task.id), "route_id": str(route_row.id)},
        )
        return None
    if route.channel not in OUTBOUND_CHANNELS:
        return None
    return _PushRoute(
        route=route,
        target_key=delivery_target_key(route),
        route_id=route_row.id,
    )


async def _output_attachments(
    session: AsyncSession, task: TaskExecution
) -> list[AttachmentRef]:
    """本执行与直接子任务的 `OUTPUT` 最新版本；有界，截断事实可见。"""
    rows = await load_task_outputs(
        session,
        tenant_id=task.tenant_id,
        task_id=task.id,
        limit=MAX_OUTBOX_ATTACHMENTS + 1,
        include_children=True,
    )
    if len(rows) > MAX_OUTBOX_ATTACHMENTS:
        logger.warning(
            "task_outbox_attachments_truncated",
            extra={
                "task_id": str(task.id),
                "kept": MAX_OUTBOX_ATTACHMENTS,
                "seen": len(rows),
            },
        )
        rows = rows[:MAX_OUTBOX_ATTACHMENTS]
    attachments: list[AttachmentRef] = []
    for row in rows:
        kind = row.metadata.get("kind")
        attachments.append(
            AttachmentRef(
                storage_key=row.storage_key,
                kind=kind if kind in KNOWN_KINDS else "OTHER",
                media_type=row.media_type,
                size=row.size,
                filename=row.metadata.get("filename") or None,
                checksum=row.checksum,
                artifact_id=row.artifact_id,
            )
        )
    return attachments


async def _failed_child_items(
    session: AsyncSession, task: TaskExecution
) -> tuple[str, ...]:
    """聚合结果点名失败项；只读直接子任务，避免跨层猜测。"""
    if task.task_type != "BATCH":
        return ()
    rows = await session.scalars(
        sa.select(TaskExecution.item_key)
        .where(
            TaskExecution.tenant_id == task.tenant_id,
            TaskExecution.parent_id == task.id,
            TaskExecution.status == str(TerminalStatus.FAILED),
            TaskExecution.is_deleted.is_(False),
            TaskExecution.item_key.is_not(None),
        )
        .order_by(TaskExecution.create_time, TaskExecution.item_key)
    )
    return tuple(key for key in rows if key)


def _result_text(task: TaskExecution, fresh: Mapping[str, Any] | None = None) -> str:
    """冻结用户可见的正文摘要；没有摘要就留给准备阶段生成本地化完成文案。"""
    result: Mapping[str, Any] = (
        fresh
        if isinstance(fresh, Mapping)
        else task.result_json
        if isinstance(task.result_json, Mapping)
        else {}
    )
    if result.get("result_status") == NO_CHANGE_STATUS:
        return ""
    for key in SUMMARY_KEYS:
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:MAX_OUTBOX_TEXT_CHARS]
    return ""


def _result_status(result: Mapping[str, Any] | None) -> str | None:
    if not isinstance(result, Mapping):
        return None
    value = result.get("result_status")
    return value if isinstance(value, str) and value else None


class _PushRoute:
    __slots__ = ("route", "target_key", "route_id")

    def __init__(
        self,
        *,
        route: DeliveryRouteInput,
        target_key: str,
        route_id: uuid.UUID | None = None,
    ) -> None:
        self.route = route
        self.target_key = target_key
        self.route_id = route_id


async def rebuild_outbox_payload(
    session: AsyncSession, row: TaskMessageOutbox, *, locale: str = "zh-CN"
) -> dict[str, Any]:
    """用原任务、尝试、目标与冻结引用重建 PREPARING 行；不重新发现收件人。"""
    task = await session.scalar(
        sa.select(TaskExecution).where(
            TaskExecution.id == row.task_id,
            TaskExecution.tenant_id == row.tenant_id,
            TaskExecution.is_deleted.is_(False),
        )
    )
    if task is None:
        raise OutboxPrepareError(CODE_PREPARE_SOURCE_MISSING, retryable=False)
    try:
        route = DeliveryRouteInput.model_validate(row.route_json or {})
    except ValueError as exc:
        raise OutboxPrepareError(CODE_PREPARE_ROUTE_INVALID, retryable=False) from exc
    if delivery_target_key(route) != row.target_key:
        raise OutboxPrepareError(CODE_PREPARE_ROUTE_CONFLICT, retryable=False)
    if row.kind == MESSAGE_KIND_HUMAN_QUESTION:
        return await _rebuild_question_payload(session, row, locale=locale)
    if task.status == str(TerminalStatus.COMPLETED):
        return await _rebuild_completed_payload(session, task, locale=locale)
    if task.status in {str(TerminalStatus.FAILED), str(TerminalStatus.CANCELLED)}:
        return await _rebuild_terminal_text(session, task, locale=locale)
    raise OutboxPrepareError(CODE_PREPARE_NOT_TERMINAL, retryable=True)


async def _rebuild_completed_payload(
    session: AsyncSession, task: TaskExecution, *, locale: str
) -> dict[str, Any]:
    attachments = await _output_attachments(session, task)
    text = _result_text(task)
    if not text:
        # 没有冻结摘要时统一走本地化完成文案（含批量计数、失败项和结构化结果兜底）。
        failed_items = (
            await _failed_child_items(session, task)
            if _needs_completion_text(task.result_json)
            else ()
        )
        text = await _localized_text(session, task, locale, failed_items=failed_items)
    if not text and not attachments:
        raise OutboxPrepareError(CODE_PREPARE_EMPTY, retryable=False)
    single = _single_type(attachments) if not text else None
    return MessageDeliveryPayloadInput(
        text=text, attachments=attachments, single_type=single
    ).model_dump(mode="json")


async def _rebuild_terminal_text(
    session: AsyncSession, task: TaskExecution, *, locale: str
) -> dict[str, Any]:
    text = await _localized_text(session, task, locale)
    if not text:
        raise OutboxPrepareError(CODE_PREPARE_EMPTY, retryable=False)
    return {"text": text, "attachments": []}


async def _rebuild_question_payload(
    session: AsyncSession, row: TaskMessageOutbox, *, locale: str
) -> dict[str, Any]:
    interaction_id = row.message_key.removeprefix("human:")
    try:
        interaction = uuid.UUID(interaction_id)
    except ValueError as exc:
        raise OutboxPrepareError(CODE_PREPARE_SOURCE_MISSING, retryable=False) from exc
    found = await session.scalar(
        sa.select(TaskHumanInteraction.id).where(
            TaskHumanInteraction.id == interaction,
            TaskHumanInteraction.tenant_id == row.tenant_id,
            TaskHumanInteraction.execution_id == row.task_id,
            TaskHumanInteraction.status == "OPEN",
            TaskHumanInteraction.is_deleted.is_(False),
            TaskHumanInteraction.deadline_at > sa.func.now(),
        )
    )
    if found is None:
        raise OutboxPrepareError(CODE_PREPARE_QUESTION_CLOSED, retryable=False)
    task = await session.get(TaskExecution, row.task_id)
    if task is None:
        raise OutboxPrepareError(CODE_PREPARE_SOURCE_MISSING, retryable=False)
    from ..delivery.messages import build_human_question_message

    schedule_name = await _schedule_name(session, task)
    text = build_human_question_message(
        title=_title(task, schedule_name, locale), locale=locale
    ).text
    return {"text": text, "attachments": []}


async def _localized_text(
    session: AsyncSession,
    task: TaskExecution,
    locale: str,
    *,
    failed_items: tuple[str, ...] = (),
) -> str:
    from ..delivery.messages import build_delivery_message

    schedule_name = await _schedule_name(session, task)
    return build_delivery_message(
        task,
        locale,
        title=_title(task, schedule_name, locale),
        failed_items=failed_items,
    ).text


def _title(task: TaskExecution, schedule_name: str | None, locale: str) -> str:
    from ..delivery.messages import task_title

    return str(task_title(task, schedule_name, locale))


async def _schedule_name(session: AsyncSession, task: TaskExecution) -> str | None:
    if task.schedule_id is None:
        return None
    value = await session.scalar(
        sa.select(TaskSchedule.name).where(
            TaskSchedule.id == task.schedule_id,
            TaskSchedule.tenant_id == task.tenant_id,
            TaskSchedule.is_deleted.is_(False),
        )
    )
    return value


__all__ = [
    "MESSAGE_KIND_HUMAN_QUESTION",
    "MESSAGE_KIND_TASK_RESULT",
    "OUTBOX_PENDING",
    "OUTBOX_PREPARING",
    "OutboxPrepareError",
    "enqueue_human_question_outbox",
    "enqueue_task_message_outbox",
    "rebuild_outbox_payload",
    "scheduled_push_route_id",
]
