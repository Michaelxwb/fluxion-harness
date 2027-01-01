"""Webchat 历史读取：列表、详情与固定水位分页（design §3.4 API-09/14/15、§3.5 历史读取；B-250/B-04）。

职责与边界：

- **列表**：按 (tenant, user, agent, 入口) 索引查询，`last_message_at DESC NULLS LAST, id DESC`；
  list/count **同一语句同一快照**（同一 WHERE 的 total 子查询与分页子查询 LEFT JOIN），
  活跃 Run 状态按页**一次批量**关联（无逐会话 N+1）。
- **详情**：按租户、用户、可见 Web 来源和删除状态核属，再校验本次助手授权。
  返回活跃 Run 的恢复身份与持久水位，不暴露快照、输入原文或内部事件。
- **消息**：**固定水位分页** —— 首屏冻结 `through_seq=conversation.last_seq`，后页沿用同一水位；
  分页期间新消息不移动已固定水位；`through_seq` 超过会话持久水位显式 `CURSOR_AHEAD`；
  page 1 是最新窗口、页内正序、向前加载旧页；总量不被 200 条截断。
- **安全公开投影**（与 SSE 侧**唯一实现**，见 `application/public_events.py`）：只投影
  用户消息、助手消息与记忆确认结果及安全附件引用；工具参数/结果、SYSTEM、
  原始推理、未知事件、存储键与 `TRANSCRIPT` 一律不公开；`through_seq` 是**会话持久水位**
  （含活跃 Run 已落库的增量事件），不是"已渲染正文"的证明 —— 活跃 Run 的恢复必须走该 Run
  自己的游标/安全快照。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import MAX_PAGE_SIZE, CompletionMode, RunStatus
from muad_contracts.webchat import (
    ActiveRunStatus,
    ConversationStatus,
    WebchatActiveRun,
    WebchatAttachment,
    WebchatConversationDetail,
    WebchatConversationItem,
    WebchatConversationPage,
    WebchatConversationScope,
    WebchatHistoryMessage,
    WebchatMessagePage,
)
from muad_logging import get_logger
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from ..infrastructure.db_clock import database_now
from ..infrastructure.models.async_tools import ToolOperation
from ..infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    ChannelNotification,
    Conversation,
    RunInterrupt,
    RunRecord,
    ToolCallAudit,
)
from .attachments.publication import PUBLISH_EVENT_TYPE
from .attachments.transcripts import TRANSCRIPT_ARTIFACT_TYPE
from .channel_conversations import (
    ConversationScope,
    channel_types_condition,
    display_title,
    load_explicit_conversation,
    process_web_surface_channels,
)
from .conversation_deletion import ConversationDeletionService, RunCancelPort
from .conversation_policy import ConversationPolicy, assert_conversation_live
from .execution_status import project_execution_status
from .public_events import PUBLIC_MESSAGE_EVENT_TYPES, project_public_fact, visible_attachment_ids
from .trajectory import OUTLINE_EVENT_TYPES, build_trajectory

logger = get_logger(__name__)

#: 活跃 Run 状态（与 `uq_run_record_active_conversation` partial unique 谓词同源）。
ACTIVE_RUN_STATUSES: tuple[RunStatus, ...] = (
    RunStatus.CREATED,
    RunStatus.RUNNING,
    RunStatus.WAITING_TOOL,
    RunStatus.WAITING_INPUT,
)
#: 活跃 Run 状态 → 契约字面量（字面量与查询谓词同源，避免两处漂移）。
ACTIVE_RUN_STATUS_BY_RUN: dict[RunStatus, ActiveRunStatus] = {
    RunStatus.CREATED: "CREATED",
    RunStatus.RUNNING: "RUNNING",
    RunStatus.WAITING_TOOL: "WAITING_TOOL",
    RunStatus.WAITING_INPUT: "WAITING_INPUT",
}
#: 会话状态取值（`conversation.status` 既有词表，仅允许两值）。
CONVERSATION_STATUSES: tuple[ConversationStatus, ...] = ("ACTIVE", "ARCHIVED")

_TRAJECTORY_EVENTS = sa.select(CanonicalEvent).where(CanonicalEvent.event_type.in_(OUTLINE_EVENT_TYPES))
_TRAJECTORY_INTERRUPTS = sa.select(RunInterrupt).options(
    defer(RunInterrupt.options_json, raiseload=True),
    defer(RunInterrupt.resolution_json, raiseload=True),
)
_TRAJECTORY_ARTIFACTS = sa.select(Artifact).where(Artifact.artifact_type != TRANSCRIPT_ARTIFACT_TYPE)
_PUBLIC_EVENT = defer(CanonicalEvent.payload_json, raiseload=True)
_PUBLIC_AUDIT = defer(ToolCallAudit.error_message, raiseload=True)
_PUBLIC_ARTIFACT = defer(Artifact.storage_key, raiseload=True).defer(Artifact.metadata_json, raiseload=True)


@dataclass(frozen=True, slots=True)
class HistoryScope:
    """入口列表的用户、助手与来源范围。"""

    tenant_id: str
    user_id: uuid.UUID
    agent_id: uuid.UUID
    entry_id: uuid.UUID
    entry_agnostic: bool = False
    #: 跨入口共享的通道 allowlist（同 `ConversationScope.channel_types`）。
    channel_types: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class HistoryReader:
    tenant_id: str
    user_id: uuid.UUID
    agent_ids: tuple[uuid.UUID, ...]


def _conversation_scope(scope: HistoryScope) -> ConversationScope:
    """复用 TASK-049 的核属维度（读取与外线线程无关，不重写归属校验）。"""
    return ConversationScope(
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        agent_id=scope.agent_id,
        entry_id=scope.entry_id,
        external_thread_id="",
        entry_agnostic=scope.entry_agnostic,
        channel_types=scope.channel_types,
    )


def _owned_conversation(
    tenant_id: str, user_id: uuid.UUID, conversation_id: uuid.UUID
) -> sa.Select[tuple[Conversation]]:
    return sa.select(Conversation).where(
        Conversation.id == conversation_id,
        Conversation.tenant_id == tenant_id,
        Conversation.user_id == user_id,
        Conversation.is_deleted.is_(False),
        Conversation.channel_account_id.is_not(None),
    )


def _validate_page(page: int, page_size: int) -> None:
    if page < 1 or not 1 <= page_size <= MAX_PAGE_SIZE:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)


def _conversation_conditions(
    scope: HistoryScope, *, cutoff: datetime | None = None
) -> list[Any]:
    conditions: list[Any] = [
        Conversation.tenant_id == scope.tenant_id,
        Conversation.user_id == scope.user_id,
        Conversation.agent_id == scope.agent_id,
        ((Conversation.is_deleted) == sa.false()),
    ]
    if not scope.entry_agnostic:
        # 严格模式仍按入口过滤；跨入口共享会话时按 user + Agent 聚合，入口只作来源。
        conditions.append(Conversation.channel_account_id == scope.entry_id)
    else:
        channel_condition = channel_types_condition(
            scope.tenant_id, scope.entry_id, scope.channel_types
        )
        if channel_condition is not None:
            conditions.append(channel_condition)
    if cutoff is not None:
        # 保留期以最近一次真实可见活动为准；NULL 回落创建时间（与本列表的排序口径一致）。
        conditions.append(
            sa.func.coalesce(Conversation.last_message_at, Conversation.create_time) >= cutoff
        )
    return conditions


async def _retention_cutoff(
    session: AsyncSession, policy: ConversationPolicy | None
) -> datetime | None:
    """读取边界只取一次 PG 时钟；0 天是显式「永不过期」，不额外查时钟。"""
    if policy is None or policy.conversation_retention_days == 0:
        return None
    return policy.retention_cutoff(await database_now(session))


async def _assert_conversation_live(
    session: AsyncSession,
    conversation: Conversation,
    policy: ConversationPolicy | None,
) -> None:
    """详情/消息/续聊共用的保留期裁决；超期一律稳定码 `CONVERSATION_EXPIRED`。"""
    if policy is None or policy.conversation_retention_days == 0:
        return
    assert_conversation_live(
        policy,
        last_message_at=conversation.last_message_at,
        create_time=conversation.create_time,
        now=await database_now(session),
    )


def _message_conditions(
    scope: HistoryReader, conversation_id: uuid.UUID, watermark: int
) -> list[Any]:
    return [
        CanonicalEvent.tenant_id == scope.tenant_id,
        CanonicalEvent.conversation_id == conversation_id,
        # 发布事实是可见条目（承载文件）：它们参加分页与总量，总水位因此自洽。
        CanonicalEvent.event_type.in_((*PUBLIC_MESSAGE_EVENT_TYPES, PUBLISH_EVENT_TYPE)),
        ~_hidden_confirmation_receipt(watermark),
        # 无 Run 归属的历史事件无法证实来源，不冒认成网页历史（与「无法证实归属保留审计」同口径）。
        CanonicalEvent.run_id.is_not(None),
        CanonicalEvent.seq <= watermark,
        ((CanonicalEvent.is_deleted) == sa.false()),
    ]


def _hidden_confirmation_receipt(watermark: int) -> sa.ColumnElement[bool]:
    """可见性只由固定水位内的事实决定，避免后页随 Run 状态变化而偏移。"""
    later_event = sa.alias(CanonicalEvent.__table__, "receipt_progress")
    same_run = (
        later_event.c.tenant_id == CanonicalEvent.tenant_id,
        later_event.c.conversation_id == CanonicalEvent.conversation_id,
        later_event.c.run_id == CanonicalEvent.run_id,
        later_event.c.seq > CanonicalEvent.seq,
        later_event.c.seq <= watermark,
        ((later_event.c.is_deleted) == sa.false()),
    )
    answer_exists = sa.exists().where(*same_run, later_event.c.event_type == "ASSISTANT_MESSAGE")
    # 取消与正常完成都写 RUN_COMPLETED；失败（含 deadline/reaper）写 RUN_FAILED。
    terminal_exists = sa.exists().where(
        *same_run, later_event.c.event_type.in_(("RUN_COMPLETED", "RUN_FAILED"))
    )
    return sa.and_(
        CanonicalEvent.event_type == "MEMORY_CONFIRMATION_RESOLVED",
        sa.or_(answer_exists, ~terminal_exists),
    )


async def _paged_rows(
    session: AsyncSession, *, page_stmt: sa.Select[Any], total_stmt: sa.Select[Any]
) -> tuple[list[Any], int]:
    """同谓词**同快照**：total 子查询（恒 1 行）与分页子查询在一条语句里 LEFT JOIN。

    分页越界（page 子查询为空）时 total 仍然正确 —— 这正是"list/count 同条件"的可验证含义。
    """
    page_sub = page_stmt.subquery("page_rows")
    total_sub = total_stmt.subquery("total_row")
    stmt = (
        sa.select(total_sub.c.total, *page_sub.c)
        .select_from(total_sub)
        .outerjoin(page_sub, sa.true())
    )
    rows = (await session.execute(stmt)).all()
    if not rows:
        return [], 0
    return [row for row in rows if row.id is not None], int(rows[0].total)


def _active_run_status(status: RunStatus) -> ActiveRunStatus:
    """RunStatus → 活跃状态字面量；非活跃状态是数据异常，显式失败不静默投影。"""
    mapped = ACTIVE_RUN_STATUS_BY_RUN.get(status)
    if mapped is None:
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    return mapped


def _conversation_status(raw: str) -> ConversationStatus:
    """会话状态字面量；未知值显式失败（不把未知状态当活跃历史暴露）。"""
    if raw not in CONVERSATION_STATUSES:
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    return raw


def _conversation_item(
    row: Any,
    active_status: ActiveRunStatus | None,
    *,
    has_unread: bool,
) -> WebchatConversationItem:
    """列表项投影：标题用读取层占位，最近活动缺失回落 `create_time`（不返回 NULL 时间）。

    `entry_id` 是来源元数据（会话创建入口），`has_unread` 由 EXISTS 判定后注入。
    """
    return WebchatConversationItem(
        conversation_id=row.id,
        title=display_title(row.title),
        create_time=row.create_time,
        last_message_at=row.last_message_at or row.create_time,
        last_run_id=row.last_run_id,
        status=_conversation_status(row.status),
        active_run_status=active_status,
        entry_id=row.channel_account_id,
        has_unread=has_unread,
    )


def _visible_message(
    row: Any, artifacts: Mapping[uuid.UUID, Artifact]
) -> WebchatHistoryMessage | None:
    """canonical 行 → 可见消息（共用投影的唯一入口；非消息/不可证实归属返回 None）。"""
    fact = project_public_fact(row, artifacts)
    return fact if isinstance(fact, WebchatHistoryMessage) else None


def _publication_message(
    row: Any, artifacts: Mapping[uuid.UUID, Artifact]
) -> WebchatHistoryMessage:
    """发布事实 → 一条承载附件的助手条目（用事件自己的 identity/seq/时间，不另造事实）。

    坏载荷是已知公开事件的内部错误：显式失败，不静默当过滤。
    """
    try:
        attachment = WebchatAttachment.model_validate(row.payload_json)
    except ValidationError as exc:
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc
    stored = artifacts.get(attachment.artifact_id)
    return WebchatHistoryMessage(
        event_id=row.id,
        seq=row.seq,
        run_id=row.run_id,
        role="ASSISTANT",
        text="",
        attachments=[
            attachment.model_copy(
                update={"available": stored is not None and not stored.is_deleted}
            )
        ],
        created_at=row.create_time,
    )


class WebchatHistoryService:
    """历史读取服务：真实 PG 查询 + 安全公开投影（读取路径不做任何写入）。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_conversations(
        self,
        scope: HistoryScope,
        *,
        page: int,
        page_size: int,
        policy: ConversationPolicy | None = None,
    ) -> WebchatConversationPage:
        """API-14：入口会话列表（仅本主体/入口/Agent，按 last_message_at/id 倒序）。"""
        _validate_page(page, page_size)
        cutoff = await _retention_cutoff(self._session, policy)
        rows, total = await self._conversation_page(
            scope, page=page, page_size=page_size, cutoff=cutoff
        )
        conversation_ids = [row.id for row in rows]
        active = await self._active_run_statuses(scope, conversation_ids)
        unread = await self._unread_conversation_ids(scope, conversation_ids)
        items = [
            _conversation_item(row, active.get(row.id), has_unread=row.id in unread)
            for row in rows
        ]
        return WebchatConversationPage(items=items, page=page, page_size=page_size, total=total)

    async def _read_conversation(
        self, scope: HistoryReader, conversation_id: uuid.UUID, policy: ConversationPolicy | None
    ) -> Conversation:
        source = channel_types_condition(scope.tenant_id, None, process_web_surface_channels())
        if source is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        query = _owned_conversation(scope.tenant_id, scope.user_id, conversation_id)
        conversation = await self._session.scalar(query.where(source))
        if conversation is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        if conversation.agent_id not in scope.agent_ids:
            raise AppError(ErrorCode.FORBIDDEN)
        await _assert_conversation_live(self._session, conversation, policy)
        return conversation

    async def get_conversation(
        self,
        scope: HistoryReader,
        conversation_id: uuid.UUID,
        *,
        policy: ConversationPolicy | None = None,
    ) -> WebchatConversationDetail:
        """API-15：核属后的会话详情（活跃 Run 只给状态与阶段，不暴露内部快照）。

        题干/预览/回执都是普通历史消息；`active_run.status == WAITING_INPUT` 只表示等待回答，
        客户端用普通消息接口回答，不再有确认卡或恢复身份。
        """
        conversation = await self._read_conversation(scope, conversation_id, policy)
        entry_id = conversation.channel_account_id
        if entry_id is None:
            # 核属已保证入口归属；这里防御式显式失败，不返回不可归属的网页历史。
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        has_unread, through_seq = await self._notification_snapshot(scope, conversation.id)
        return WebchatConversationDetail(
            conversation_id=conversation.id,
            entry_id=entry_id,
            agent_id=conversation.agent_id,
            title=display_title(conversation.title),
            status=_conversation_status(conversation.status),
            last_seq=conversation.last_seq,
            last_run_id=conversation.last_run_id,
            active_run=await self._active_run_view(conversation),
            has_unread=has_unread,
            notification_through_seq=through_seq,
        )

    async def get_trajectory(
        self,
        scope: HistoryScope,
        conversation_id: uuid.UUID,
        *,
        policy: ConversationPolicy | None = None,
        include_internal: bool = True,
    ) -> dict[str, Any]:
        """核属后读取轨迹，审核明细仅在内部视图加载。"""
        conversation = await load_explicit_conversation(
            self._session, _conversation_scope(scope), conversation_id
        )
        await _assert_conversation_live(self._session, conversation, policy)
        cid = conversation.id

        # 投影层统一排序。查询只读取轮廓事件，避免加载无关流水和大字段。
        events = _TRAJECTORY_EVENTS.where(
            CanonicalEvent.tenant_id == scope.tenant_id, CanonicalEvent.conversation_id == cid,
            CanonicalEvent.is_deleted.is_(False),
        )
        audits = sa.select(ToolCallAudit).where(
            ToolCallAudit.tenant_id == scope.tenant_id, ToolCallAudit.conversation_id == cid,
            ToolCallAudit.is_deleted.is_(False),
        )
        interrupts = _TRAJECTORY_INTERRUPTS.where(
            RunInterrupt.tenant_id == scope.tenant_id, RunInterrupt.conversation_id == cid,
            RunInterrupt.is_deleted.is_(False),
        )
        artifacts = _TRAJECTORY_ARTIFACTS.where(
            Artifact.tenant_id == scope.tenant_id, Artifact.conversation_id == cid,
            Artifact.is_deleted.is_(False),
        )
        if not include_internal:
            events = events.options(_PUBLIC_EVENT)
            audits = audits.options(_PUBLIC_AUDIT)
            artifacts = artifacts.options(_PUBLIC_ARTIFACT)
        return build_trajectory(
            conversation_id=cid, last_seq=conversation.last_seq, through_seq=conversation.last_seq,
            events=(await self._session.scalars(events)).all(),
            tool_audits=(await self._session.scalars(audits)).all(),
            interrupts=(await self._session.scalars(interrupts)).all(),
            artifacts=(await self._session.scalars(artifacts)).all(),
            include_internal=include_internal,
        )

    async def resolve_conversation_scope(
        self, *, tenant_id: str, user_id: uuid.UUID, conversation_id: uuid.UUID
    ) -> WebchatConversationScope:
        """标记已读等独立操作仍需要只按主体解析归属。"""
        conversation = await self._session.scalar(_owned_conversation(tenant_id, user_id, conversation_id))
        if conversation is None or conversation.channel_account_id is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return WebchatConversationScope(
            conversation_id=conversation.id,
            entry_id=conversation.channel_account_id,
            agent_id=conversation.agent_id,
        )

    async def find_conversation_by_client_ref(
        self,
        *,
        tenant_id: str,
        user_id: uuid.UUID,
        client_ref: str,
        include_deleted: bool = False,
    ) -> Conversation | None:
        """按上游本地会话 id 定位本主体会话（client_ref 在租户内活跃唯一）。

        供上游崩溃孤儿会话清理：默认只看活跃行；`include_deleted=True` 时返回最近一次
        tombstone，用于删除幂等回执。多次软删复用同一 client_ref 时取 `create_time` 最新一行。
        """
        conditions = [
            Conversation.tenant_id == tenant_id,
            Conversation.user_id == user_id,
            Conversation.client_ref == client_ref,
        ]
        if not include_deleted:
            conditions.append(Conversation.is_deleted == sa.false())
        return cast(
            "Conversation | None",
            await self._session.scalar(
                sa.select(Conversation)
                .where(*conditions)
                .order_by(Conversation.create_time.desc(), Conversation.id.desc())
                .limit(1)
            ),
        )

    async def get_conversation_scope_by_client_ref(
        self, *, tenant_id: str, user_id: uuid.UUID, client_ref: str
    ) -> WebchatConversationScope:
        """按 client_ref 解析入口会话（不存在/他主体/不可归属一律 `COMMON_NOT_FOUND`）。"""
        conversation = await self.find_conversation_by_client_ref(
            tenant_id=tenant_id, user_id=user_id, client_ref=client_ref
        )
        if conversation is None or conversation.channel_account_id is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return WebchatConversationScope(
            conversation_id=conversation.id,
            entry_id=conversation.channel_account_id,
            agent_id=conversation.agent_id,
        )

    async def delete_conversation_by_client_ref(
        self,
        *,
        tenant_id: str,
        user_id: uuid.UUID,
        client_ref: str,
        runs: RunCancelPort,
    ) -> dict[str, Any]:
        """按 client_ref 软删会话：复用既有删除编排（先取消活跃 Run，再软删会话/指针/通知）。

        不存在时按**已达成删除**返回（上游清理重试幂等）；已软删时复用 tombstone 回执。
        """
        conversation = await self.find_conversation_by_client_ref(
            tenant_id=tenant_id, user_id=user_id, client_ref=client_ref, include_deleted=True
        )
        if conversation is None:
            return {"client_ref": client_ref, "conversation_id": None, "deleted": True}
        receipt = await ConversationDeletionService(self._session, runs).delete(
            tenant_id=tenant_id, user_id=user_id, conversation_id=conversation.id
        )
        return {"client_ref": client_ref, **receipt}

    async def list_messages(
        self,
        scope: HistoryReader,
        conversation_id: uuid.UUID,
        *,
        page: int,
        page_size: int,
        through_seq: int | None,
        include_task_results: bool = False,
        policy: ConversationPolicy | None = None,
    ) -> WebchatMessagePage:
        """API-09：固定水位分页（首屏冻结、后页沿用；越界游标显式失败）。"""
        _validate_page(page, page_size)
        if page > 1 and through_seq is None:
            # 契约 `WebchatHistoryQuery` 同源：后页必须沿用首屏冻结的水位。
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        conversation = await self._read_conversation(scope, conversation_id, policy)
        watermark = conversation.last_seq if through_seq is None else through_seq
        if watermark > conversation.last_seq:
            raise AppError(ErrorCode.CURSOR_AHEAD)
        rows, total = await self._message_page(
            scope, conversation.id, watermark, page=page, page_size=page_size
        )
        artifacts = await self._artifacts_for(scope, rows)
        items = self._message_items(rows, artifacts)
        results = (
            await self._task_results(scope, conversation, items) if include_task_results and items else {}
        )
        return WebchatMessagePage(
            items=items, page=page, page_size=page_size, total=total, through_seq=watermark,
            task_results=results,
        )

    async def _task_results(
        self, scope: HistoryReader, conversation: Conversation, items: Sequence[WebchatHistoryMessage],
    ) -> dict[uuid.UUID, list[uuid.UUID]]:
        """按页读取已核实的后台回执。通知有独立保留期，不能用它决定历史入口是否存在。"""
        op = ToolOperation
        rows = await self._session.execute(
            sa.select(op.run_id, op.task_id)
            .join(RunRecord, RunRecord.id == op.run_id)
            .where(
                RunRecord.tenant_id == scope.tenant_id,
                RunRecord.user_id == scope.user_id,
                RunRecord.agent_id == conversation.agent_id,
                RunRecord.conversation_id == conversation.id,
                RunRecord.is_deleted == sa.false(),
                op.tenant_id == scope.tenant_id,
                op.actor_user_id == scope.user_id,
                op.run_id.in_({item.run_id for item in items}),
                op.completion_mode == CompletionMode.DETACH,
                op.terminal_event_id.is_not(None),
                op.task_id.is_not(None),
                op.is_deleted == sa.false(),
            )
            .order_by(op.create_time, op.id)
        )
        results: dict[uuid.UUID, list[uuid.UUID]] = {}
        for run_id, task_id in rows:
            results.setdefault(run_id, []).append(task_id)
        return results

    async def _conversation_page(
        self,
        scope: HistoryScope,
        *,
        page: int,
        page_size: int,
        cutoff: datetime | None = None,
    ) -> tuple[list[Any], int]:
        conditions = _conversation_conditions(scope, cutoff=cutoff)
        page_stmt = (
            sa.select(
                Conversation.id,
                Conversation.title,
                Conversation.create_time,
                Conversation.last_message_at,
                Conversation.last_run_id,
                Conversation.status,
                Conversation.channel_account_id,
            )
            .where(*conditions)
            .order_by(Conversation.last_message_at.desc().nullslast(), Conversation.id.desc())
            .limit(page_size)
            .offset((page - 1) * page_size)
        )
        total_stmt = (
            sa.select(sa.func.count().label("total")).select_from(Conversation).where(*conditions)
        )
        return await _paged_rows(self._session, page_stmt=page_stmt, total_stmt=total_stmt)

    async def _unread_conversation_ids(
        self, scope: HistoryScope, conversation_ids: Sequence[uuid.UUID]
    ) -> set[uuid.UUID]:
        """会话级未读：一页一条 EXISTS 查询（先分页再判未读，未读不是分页条件）。

        未读口径与通知收件箱一致：本用户、未读（`read_at IS NULL`）、未删除。
        """
        if not conversation_ids:
            return set()
        rows = await self._session.execute(
            sa.select(ChannelNotification.conversation_id)
            .where(
                ChannelNotification.tenant_id == scope.tenant_id,
                ChannelNotification.user_id == scope.user_id,
                ChannelNotification.conversation_id.in_(conversation_ids),
                ChannelNotification.read_at.is_(None),
                ((ChannelNotification.is_deleted) == sa.false()),
            )
            .distinct()
        )
        return {row.conversation_id for row in rows}

    async def _notification_snapshot(
        self, scope: HistoryScope | HistoryReader, conversation_id: uuid.UUID
    ) -> tuple[bool, int]:
        """会话详情的未读与通知水位：一次快照取齐（不得从 canocical/SSE 序号推）。

        `through_seq` 是本会话通知序号的最大值（已读水位以此为上限）；`has_unread` 同口径判定。
        """
        row = (
            await self._session.execute(
                sa.select(
                    sa.func.max(ChannelNotification.seq).label("through_seq"),
                    sa.func.count()
                    .filter(ChannelNotification.read_at.is_(None))
                    .label("unread"),
                ).where(
                    ChannelNotification.tenant_id == scope.tenant_id,
                    ChannelNotification.user_id == scope.user_id,
                    ChannelNotification.conversation_id == conversation_id,
                    ((ChannelNotification.is_deleted) == sa.false()),
                )
            )
        ).one()
        return bool(row.unread), int(row.through_seq or 0)

    async def _active_run_statuses(
        self, scope: HistoryScope, conversation_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, ActiveRunStatus]:
        """活跃状态批量关联：一页一条查询（同会话至多一个活跃 Run 由 partial unique 保证）。"""
        if not conversation_ids:
            return {}
        rows = await self._session.execute(
            sa.select(RunRecord.conversation_id, RunRecord.status).where(
                RunRecord.tenant_id == scope.tenant_id,
                RunRecord.conversation_id.in_(conversation_ids),
                RunRecord.status.in_(ACTIVE_RUN_STATUSES),
                ((RunRecord.is_deleted) == sa.false()),
            )
        )
        return {row.conversation_id: _active_run_status(row.status) for row in rows}

    async def _active_run_view(self, conversation: Conversation) -> WebchatActiveRun | None:
        row = (
            await self._session.execute(
                sa.select(
                    RunRecord.id,
                    RunRecord.tenant_id,
                    RunRecord.status,
                    RunRecord.queue_stage,
                    RunRecord.queue_reason,
                    RunRecord.queued_at,
                    RunRecord.queue_deadline_at,
                    RunRecord.start_time,
                    RunRecord.deadline_at,
                ).where(
                    RunRecord.tenant_id == conversation.tenant_id,
                    RunRecord.conversation_id == conversation.id,
                    RunRecord.status.in_(ACTIVE_RUN_STATUSES),
                    ((RunRecord.is_deleted) == sa.false()),
                )
            )
        ).mappings().first()
        if row is None:
            return None
        run = RunRecord(**dict(row))
        if conversation.last_run_id != run.id:
            # 活跃 Run 必是最近一轮（`_create_run` 同事务写指针）；不一致是数据异常，显式失败。
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        return WebchatActiveRun(
            id=run.id,
            status=_active_run_status(run.status),
            execution_status=project_execution_status(run),
        )

    async def _message_page(
        self,
        scope: HistoryReader,
        conversation_id: uuid.UUID,
        watermark: int,
        *,
        page: int,
        page_size: int,
    ) -> tuple[list[Any], int]:
        conditions = _message_conditions(scope, conversation_id, watermark)
        page_stmt = (
            sa.select(
                CanonicalEvent.id,
                CanonicalEvent.conversation_id,
                CanonicalEvent.seq,
                CanonicalEvent.run_id,
                CanonicalEvent.event_type,
                CanonicalEvent.stream_type,
                CanonicalEvent.payload_json,
                CanonicalEvent.artifact_id,
                CanonicalEvent.create_time,
            )
            .where(*conditions)
            .order_by(CanonicalEvent.seq.desc())
            .limit(page_size)
            .offset((page - 1) * page_size)
        )
        total_stmt = (
            sa.select(sa.func.count().label("total")).select_from(CanonicalEvent).where(*conditions)
        )
        return await _paged_rows(self._session, page_stmt=page_stmt, total_stmt=total_stmt)

    def _message_items(
        self,
        rows: Sequence[Any],
        artifacts: Mapping[uuid.UUID, Artifact],
    ) -> list[WebchatHistoryMessage]:
        """页内条目：可见消息 + 发布事实。

        发布事实是**真实 canonical 行**（它参加分页与总量）。同一轮既有正文又有发布时，卡片
        挂到该 Run 的助手消息上（用户看到的是"回复带文件"），不再重复列出独立条目；Run 没有
        正文（失败/取消）时它就作为一条空正文助手条目出现 —— 已发布的文件不会因此消失。
        """
        publications: dict[uuid.UUID, list[WebchatHistoryMessage]] = {}
        entries: list[tuple[int, WebchatHistoryMessage]] = []
        answer_index: dict[uuid.UUID, int] = {}
        for row in reversed(rows):
            if row.event_type == PUBLISH_EVENT_TYPE:
                published = _publication_message(row, artifacts)
                publications.setdefault(published.run_id, []).append(published)
                continue
            item = _visible_message(row, artifacts)
            if item is not None:
                if row.event_type == "ASSISTANT_MESSAGE":
                    # 只合入同页**最后一条**后续助手答复；更早的回复保持原样。
                    answer_index[item.run_id] = len(entries)
                entries.append((item.seq, item))
        merged: set[uuid.UUID] = set()
        for run_id, messages in publications.items():
            index = answer_index.get(run_id)
            if index is None:
                entries.extend((message.seq, message) for message in messages)
                continue
            seq, item = entries[index]
            ordered = {attachment.artifact_id: attachment for attachment in item.attachments}
            for message in messages:
                for attachment in message.attachments:
                    ordered.setdefault(attachment.artifact_id, attachment)
            entries[index] = (
                seq,
                item.model_copy(update={"attachments": list(ordered.values())}),
            )
            merged.add(run_id)
        entries.sort(key=lambda pair: pair[0])
        return [item for _, item in entries]

    async def _artifacts_for(
        self, scope: HistoryReader, rows: Sequence[Any]
    ) -> dict[uuid.UUID, Artifact]:
        """按页批量取附件权威行（含软删 tombstone：失效附件要投影 `available=false`）。"""
        artifact_ids = list(visible_attachment_ids(rows))
        for row in rows:
            if row.event_type == PUBLISH_EVENT_TYPE and row.artifact_id is not None:
                artifact_ids.append(row.artifact_id)
        if not artifact_ids:
            return {}
        artifacts = await self._session.scalars(
            sa.select(Artifact).where(
                Artifact.tenant_id == scope.tenant_id, Artifact.id.in_(artifact_ids)
            )
        )
        return {artifact.id: artifact for artifact in artifacts}
