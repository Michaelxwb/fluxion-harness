"""Task outbox 的消息受理面（design §3.4/§4.6）：校验所有者/路由/附件后写 `message_delivery`。

Worker 只提交**已经冻结**的消息事实（message key、目标、正文与附件），Runtime 是
`message_delivery` 的 Owner：

- `TASK_RESULT` owner 必须是本租户的 Task，终态规则决定允许的载荷（失败/取消只收纯文本）；
- `HUMAN_QUESTION` 绑定同租户、同执行、同 owner/agent、OPEN 且未超期的交互；
- 路由必须属于同一个用户-Agent，且通道在 `OUTBOUND_CHANNELS`、绑定仍为 ACTIVE；
- 附件必须属于该 Task（`artifact.task_id`，含直接子任务），快照按**数据库行**重建；
- `target_key` 必须与 `delivery_target_key(route)` 一致，否则同一条消息可能记成两个目标。

本模块不发送、不读 outbox；发送仍由 MessageDeliveryPump 统一完成。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    OUTBOUND_CHANNELS,
    AttachmentRef,
    DeliveryRouteInput,
    MessageDeliveryEnqueueBatchItem,
    MessageDeliveryEnqueueBatchReceipt,
    MessageDeliveryEnqueueBatchRequest,
    MessageDeliveryEnqueueReceipt,
    MessageDeliveryEnqueueRequest,
    delivery_target_key,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db_clock import database_now
from ..infrastructure.models.runtime import Artifact
from .attachments.reference import attachment_ref
from .message_delivery import (
    MESSAGE_KIND_HUMAN_QUESTION,
    MESSAGE_KIND_TASK_RESULT,
    MessageDeliveryPayload,
    enqueue_message_delivery,
)

TASK_COMPLETED = "COMPLETED"
TASK_TERMINAL = frozenset({"COMPLETED", "FAILED", "CANCELLED"})
ROUTE_ACTIVE = "ACTIVE"
INTERACTION_OPEN = "OPEN"

#: 单个 Task 消息的既有形状；三元组在契约层排重，这里只做库内身份解析。
#: 立即任务的结果要沿用来源 Run 的入站消息身份，Connector 才能收尾原回复流。
_TASK_OWNER_QUERY = sa.text(
    "SELECT t.actor_user_id, t.agent_id, t.status, t.attempt, "
    "r.input_message_id AS source_message_id "
    "FROM task.task_execution t "
    "LEFT JOIN runtime.run_record r "
    "ON r.id = t.source_run_id AND r.tenant_id = t.tenant_id "
    "WHERE t.id = :owner_id AND t.tenant_id = :tenant_id AND t.is_deleted = false"
)
_ROUTE_QUERY = sa.text(
    "SELECT 1 FROM task.delivery_route "
    "WHERE tenant_id = :tenant_id AND platform_user_id = :platform_user_id "
    "AND channel = :channel AND bot_id = :bot_id AND external_user_id = :external_user_id "
    "AND external_conversation_id IS NOT DISTINCT FROM :external_conversation_id "
    "AND status = :active AND is_deleted = false "
    "LIMIT 1"
)
_TASK_EXECUTION = sa.table(
    "task_execution",
    sa.column("id", sa.Uuid()),
    sa.column("tenant_id", sa.String()),
    sa.column("actor_user_id", sa.Uuid()),
    sa.column("agent_id", sa.Uuid()),
    sa.column("status", sa.String()),
    sa.column("attempt", sa.Integer()),
    sa.column("source_run_id", sa.Uuid()),
    sa.column("is_deleted", sa.Boolean()),
    schema="task",
)
_RUN_RECORD = sa.table(
    "run_record",
    sa.column("id", sa.Uuid()),
    sa.column("tenant_id", sa.String()),
    sa.column("input_message_id", sa.String()),
    schema="runtime",
)
#: 根任务允许携带直接子任务产出的附件（BATCH 聚合结果）。
_TASK_CHILD = sa.table(
    "task_execution",
    sa.column("id", sa.Uuid()),
    sa.column("parent_id", sa.Uuid()),
    sa.column("tenant_id", sa.String()),
    sa.column("attempt", sa.Integer()),
    sa.column("is_deleted", sa.Boolean()),
    schema="task",
)
_HUMAN_INTERACTION = sa.table(
    "task_human_interaction",
    sa.column("id", sa.Uuid()),
    sa.column("tenant_id", sa.String()),
    sa.column("execution_id", sa.Uuid()),
    sa.column("owner_user_id", sa.Uuid()),
    sa.column("agent_id", sa.Uuid()),
    sa.column("status", sa.String()),
    sa.column("delivery_route_id", sa.Uuid()),
    sa.column("source_message_id", sa.String()),
    sa.column("deadline_at", sa.DateTime(timezone=True)),
    sa.column("is_deleted", sa.Boolean()),
    schema="task",
)
_DELIVERY_ROUTE = sa.table(
    "delivery_route",
    sa.column("id", sa.Uuid()),
    sa.column("tenant_id", sa.String()),
    sa.column("route_json", sa.JSON()),
    sa.column("status", sa.String()),
    sa.column("is_deleted", sa.Boolean()),
    schema="task",
)


@dataclass(frozen=True, slots=True)
class _TaskOwner:
    actor_user_id: uuid.UUID
    agent_id: uuid.UUID
    status: str
    attempt: int = 0
    source_message_id: str | None = None


@dataclass(frozen=True, slots=True)
class _Question:
    interaction_id: uuid.UUID
    execution_id: uuid.UUID
    owner_user_id: uuid.UUID
    agent_id: uuid.UUID
    status: str
    deadline_at: datetime
    route_id: uuid.UUID | None
    source_message_id: str | None


async def enqueue_task_message_delivery(
    session: AsyncSession,
    *,
    tenant_id: str,
    request: MessageDeliveryEnqueueRequest,
    owner: _TaskOwner | None = None,
    question: _Question | None = None,
) -> MessageDeliveryEnqueueReceipt:
    """校验并幂等受理一条 Task 消息；同 `(message_key, target_key)` 返回首次结果。"""
    if request.tenant_id != tenant_id:
        raise AppError(ErrorCode.FORBIDDEN)
    if request.kind == "HUMAN_QUESTION":
        question = question or await _question(session, tenant_id=tenant_id, request=request)
        owner = owner or await _task_owner(
            session, tenant_id=tenant_id, task_id=request.owner_id
        )
        _validate_question(
            owner=owner,
            question=question,
            request=request,
            now=await database_now(session),
        )
    else:
        owner = owner or await _task_owner(
            session, tenant_id=tenant_id, task_id=request.owner_id
        )
        _validate_task_result(owner=owner, request=request)
    await _assert_route_owner(
        session,
        tenant_id=tenant_id,
        platform_user_id=owner.actor_user_id,
        request=request,
    )
    if question is not None and question.route_id is not None:
        await _assert_question_route(
            session, tenant_id=tenant_id, route_id=question.route_id, route=request.route
        )
    attachments = (
        await _owned_attachments(
            session,
            tenant_id=tenant_id,
            task_id=request.owner_id,
            owner_attempt=owner.attempt,
            requested=request.payload.attachments,
        )
        if request.kind == "TASK_RESULT" and owner.status == TASK_COMPLETED
        else []
    )
    expected_target = delivery_target_key(request.route)
    if request.target_key != expected_target:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    payload = MessageDeliveryPayload(
        text=request.payload.text,
        attachments=tuple(attachments),
        single_type=request.payload.single_type,
        file_only=request.payload.file_only,
    )
    receipt = await enqueue_message_delivery(
        session,
        tenant_id=tenant_id,
        owner_type="TASK",
        owner_id=request.owner_id,
        message_key=request.message_key,
        kind=(
            MESSAGE_KIND_HUMAN_QUESTION
            if request.kind == "HUMAN_QUESTION"
            else MESSAGE_KIND_TASK_RESULT
        ),
        route=request.route,
        payload=payload,
        message_id=(
            question.source_message_id if question is not None else owner.source_message_id
        ),
        agent_id=owner.agent_id,
        platform_user_id=owner.actor_user_id,
    )
    return MessageDeliveryEnqueueReceipt(
        delivery_id=receipt.id,
        status=receipt.status,  # type: ignore[arg-type]
        message_key=receipt.message_key,
        target_key=receipt.target_key,
        duplicate=not receipt.created,
    )


def _validate_task_result(
    *, owner: _TaskOwner, request: MessageDeliveryEnqueueRequest
) -> None:
    if owner.status not in TASK_TERMINAL | {"WAITING_EXTERNAL", "RUNNING"}:
        raise AppError(ErrorCode.COMMON_CONFLICT, data={"reason": "TASK_NOT_DELIVERABLE"})
    if owner.status in {"FAILED", "CANCELLED"}:
        if (
            request.payload.attachments
            or request.payload.single_type is not None
            or request.payload.file_only
        ):
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    elif owner.status != TASK_COMPLETED:
        raise AppError(ErrorCode.COMMON_CONFLICT, data={"reason": "TASK_NOT_COMPLETED"})


def _validate_question(
    *,
    owner: _TaskOwner,
    question: _Question,
    request: MessageDeliveryEnqueueRequest,
    now: datetime,
) -> None:
    if owner.status in TASK_TERMINAL:
        raise AppError(ErrorCode.COMMON_CONFLICT, data={"reason": "TASK_TERMINAL"})
    if (
        question.execution_id != request.owner_id
        or question.owner_user_id != owner.actor_user_id
        or question.agent_id != owner.agent_id
    ):
        raise AppError(ErrorCode.FORBIDDEN)
    if question.status != INTERACTION_OPEN or question.deadline_at <= now:
        raise AppError(ErrorCode.COMMON_CONFLICT, data={"reason": "HUMAN_QUESTION_CLOSED"})
    if (
        not request.payload.text
        or request.payload.attachments
        or request.payload.single_type is not None
        or request.payload.file_only
    ):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)


async def enqueue_task_message_delivery_batch(
    session: AsyncSession,
    *,
    tenant_id: str,
    request: MessageDeliveryEnqueueBatchRequest,
) -> MessageDeliveryEnqueueBatchReceipt:
    """同租户批量受理：预读任务与问题，逐项 savepoint，按三元组返回结论。"""
    if request.tenant_id != tenant_id:
        raise AppError(ErrorCode.FORBIDDEN)
    owners = await _task_owners(
        session,
        tenant_id=tenant_id,
        task_ids={item.owner_id for item in request.items},
    )
    questions = await _questions(
        session, tenant_id=tenant_id, requests=request.items
    )
    items: list[MessageDeliveryEnqueueBatchItem] = []
    for item in request.items:
        try:
            async with session.begin_nested():
                receipt = await enqueue_task_message_delivery(
                    session,
                    tenant_id=tenant_id,
                    request=item,
                    owner=owners.get(item.owner_id),
                    question=questions.get(item.message_key),
                )
        except AppError as exc:
            items.append(
                MessageDeliveryEnqueueBatchItem(
                    owner_id=item.owner_id,
                    message_key=item.message_key,
                    target_key=item.target_key,
                    outcome="REJECTED",
                    error_code=str(exc.code),
                )
            )
        else:
            items.append(
                MessageDeliveryEnqueueBatchItem(
                    owner_id=item.owner_id,
                    message_key=item.message_key,
                    target_key=item.target_key,
                    outcome="REPLAYED" if receipt.duplicate else "ACCEPTED",
                    receipt=receipt,
                )
            )
    return MessageDeliveryEnqueueBatchReceipt(items=items)


async def _task_owner(
    session: AsyncSession, *, tenant_id: str, task_id: uuid.UUID
) -> _TaskOwner:
    row = (
        await session.execute(
            _TASK_OWNER_QUERY, {"owner_id": task_id, "tenant_id": tenant_id}
        )
    ).one_or_none()
    if row is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    return _TaskOwner(
        actor_user_id=row.actor_user_id,
        agent_id=row.agent_id,
        status=str(row.status),
        attempt=int(row.attempt),
        source_message_id=row.source_message_id,
    )


async def _task_owners(
    session: AsyncSession, *, tenant_id: str, task_ids: set[uuid.UUID]
) -> dict[uuid.UUID, _TaskOwner]:
    if not task_ids:
        return {}
    rows = (
        await session.execute(
            sa.select(
                _TASK_EXECUTION.c.id,
                _TASK_EXECUTION.c.actor_user_id,
                _TASK_EXECUTION.c.agent_id,
                _TASK_EXECUTION.c.status,
                _TASK_EXECUTION.c.attempt,
                _RUN_RECORD.c.input_message_id,
            )
            .select_from(
                _TASK_EXECUTION.outerjoin(
                    _RUN_RECORD,
                    sa.and_(
                        _RUN_RECORD.c.id == _TASK_EXECUTION.c.source_run_id,
                        _RUN_RECORD.c.tenant_id == _TASK_EXECUTION.c.tenant_id,
                    ),
                )
            )
            .where(
                _TASK_EXECUTION.c.tenant_id == tenant_id,
                _TASK_EXECUTION.c.id.in_(task_ids),
                _TASK_EXECUTION.c.is_deleted.is_(False),
            )
        )
    ).all()
    return {
        row.id: _TaskOwner(
            actor_user_id=row.actor_user_id,
            agent_id=row.agent_id,
            status=str(row.status),
            attempt=int(row.attempt),
            source_message_id=row.input_message_id,
        )
        for row in rows
    }


async def _question(
    session: AsyncSession,
    *,
    tenant_id: str,
    request: MessageDeliveryEnqueueRequest,
) -> _Question:
    interaction_id = uuid.UUID(request.message_key.removeprefix("human:"))
    found = (
        await _questions(
            session,
            tenant_id=tenant_id,
            requests=[request],
            interaction_ids={interaction_id},
        )
    ).get(request.message_key)
    if found is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    return found


async def _questions(
    session: AsyncSession,
    *,
    tenant_id: str,
    requests: list[MessageDeliveryEnqueueRequest],
    interaction_ids: set[uuid.UUID] | None = None,
) -> dict[str, _Question]:
    """按 `human:{interaction_id}` 预读 OPEN 交互；键匹配不在 SQL 里放宽。"""
    keys = [
        item.message_key for item in requests if item.kind == "HUMAN_QUESTION"
    ]
    if not keys:
        return {}
    ids = interaction_ids or {
        uuid.UUID(key.removeprefix("human:")) for key in keys
    }
    rows = (
        await session.execute(
            sa.select(
                _HUMAN_INTERACTION.c.id,
                _HUMAN_INTERACTION.c.execution_id,
                _HUMAN_INTERACTION.c.owner_user_id,
                _HUMAN_INTERACTION.c.agent_id,
                _HUMAN_INTERACTION.c.status,
                _HUMAN_INTERACTION.c.deadline_at,
                _HUMAN_INTERACTION.c.delivery_route_id,
                _HUMAN_INTERACTION.c.source_message_id,
            )
            .select_from(_HUMAN_INTERACTION)
            .where(
                _HUMAN_INTERACTION.c.tenant_id == tenant_id,
                _HUMAN_INTERACTION.c.id.in_(ids),
                _HUMAN_INTERACTION.c.is_deleted.is_(False),
            )
        )
    ).all()
    return {
        f"human:{row.id}": _Question(
            interaction_id=row.id,
            execution_id=row.execution_id,
            owner_user_id=row.owner_user_id,
            agent_id=row.agent_id,
            status=str(row.status),
            deadline_at=row.deadline_at,
            route_id=row.delivery_route_id,
            source_message_id=row.source_message_id,
        )
        for row in rows
    }


async def _assert_route_owner(
    session: AsyncSession,
    *,
    tenant_id: str,
    platform_user_id: uuid.UUID,
    request: MessageDeliveryEnqueueRequest,
) -> None:
    route = request.route
    if route.channel not in OUTBOUND_CHANNELS:
        raise AppError(
            ErrorCode.SCHEDULE_DELIVERY_UNSUPPORTED,
            data={"reason": "DELIVERY_ROUTE_UNAVAILABLE"},
        )
    found = await session.scalar(
        _ROUTE_QUERY,
        {
            "tenant_id": tenant_id,
            "platform_user_id": platform_user_id,
            "channel": route.channel,
            "bot_id": route.bot_id,
            "external_user_id": route.external_user_id,
            "external_conversation_id": route.external_conversation_id,
            "active": ROUTE_ACTIVE,
        },
    )
    if found is None:
        raise AppError(
            ErrorCode.SCHEDULE_DELIVERY_UNSUPPORTED,
            data={"reason": "DELIVERY_ROUTE_UNAVAILABLE"},
        )


async def _assert_question_route(
    session: AsyncSession,
    *,
    tenant_id: str,
    route_id: uuid.UUID,
    route: DeliveryRouteInput,
) -> None:
    """问题绑定的 PUSH 路由必须就是请求声明的那个，不能借问题换目标。"""
    row = (
        await session.execute(
            sa.select(
                _DELIVERY_ROUTE.c.route_json,
                _DELIVERY_ROUTE.c.status,
                _DELIVERY_ROUTE.c.is_deleted,
            ).where(
                _DELIVERY_ROUTE.c.tenant_id == tenant_id,
                _DELIVERY_ROUTE.c.id == route_id,
            )
        )
    ).one_or_none()
    if (
        row is None
        or row.status != ROUTE_ACTIVE
        or row.is_deleted
    ):
        raise AppError(
            ErrorCode.SCHEDULE_DELIVERY_UNSUPPORTED,
            data={"reason": "DELIVERY_ROUTE_UNAVAILABLE"},
        )
    try:
        bound = DeliveryRouteInput.model_validate(row.route_json or {})
    except ValueError as exc:
        raise AppError(
            ErrorCode.SCHEDULE_DELIVERY_UNSUPPORTED,
            data={"reason": "DELIVERY_ROUTE_UNAVAILABLE"},
        ) from exc
    if bound != route:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)


async def _owned_attachments(
    session: AsyncSession,
    *,
    tenant_id: str,
    task_id: uuid.UUID,
    owner_attempt: int,
    requested: list[AttachmentRef],
) -> list[AttachmentRef]:
    """按 artifact 行重建快照：只认当前尝试的 Task OUTPUT，不信任调用方元信息。"""
    if not requested:
        return []
    artifact_ids = [attachment.artifact_id for attachment in requested]
    children = (
        await session.execute(
            sa.select(_TASK_CHILD.c.id, _TASK_CHILD.c.attempt).where(
                _TASK_CHILD.c.tenant_id == tenant_id,
                _TASK_CHILD.c.parent_id == task_id,
                _TASK_CHILD.c.is_deleted.is_(False),
            )
        )
    ).all()
    child_attempts = {row.id: int(row.attempt) for row in children}
    rows = (
        await session.scalars(
            sa.select(Artifact).where(
                Artifact.tenant_id == tenant_id,
                sa.or_(
                    Artifact.task_id == task_id,
                    Artifact.task_id.in_(child_attempts),
                ),
                Artifact.id.in_(artifact_ids),
                Artifact.is_deleted.is_(False),
            )
        )
    ).all()
    by_id = {row.id: row for row in rows}
    attachments: list[AttachmentRef] = []
    for attachment in requested:
        artifact_id = attachment.artifact_id
        if artifact_id is None:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        row = by_id.get(artifact_id)
        if row is None or row.checksum != attachment.checksum:
            raise AppError(ErrorCode.TASK_ARTIFACT_NOT_FOUND)
        metadata = row.metadata_json or {}
        expected_attempt = (
            owner_attempt if row.task_id == task_id else child_attempts.get(row.task_id)
        )
        if (
            row.artifact_type != "OUTPUT"
            or metadata.get("source") != "task"
            or metadata.get("attempt") != expected_attempt
        ):
            raise AppError(ErrorCode.TASK_ARTIFACT_NOT_FOUND)
        attachments.append(attachment_ref(row))
    return attachments


__all__ = ["enqueue_task_message_delivery"]
