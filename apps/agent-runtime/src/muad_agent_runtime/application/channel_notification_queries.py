"""活动收件箱：按 feed seq 增量读取、显式已读与受信 Task 结果入箱（design §3.4 API-11、§3.6）。

职责与边界：

- **增量读取**：按 `(tenant,user)` feed 的 seq 水位分页 —— `after_seq` 是客户端已应用的水位，
  `through_seq` 是本次扫描的权威 feed 水位，`next_seq` 是下一次增量读取的起点（本页已追平水位
  时等于 `through_seq`）；游标超前（超过 feed 水位，例如跨用户/跨流的游标）显式
  `CURSOR_AHEAD`，不静默夹取成空页。
- **已读与送达是两条独立事实**（design §3.6）：`read_at` 只由显式已读改变；`delivery_state`/
  租约/投递结果由交付路径（TASK-065/066）改变。标记已读不碰投递回执，送达不代替已读，已读不
  要求送达；重复标记幂等（返回原 `read_at`）；只标记明确读过的行，其他会话/其他行不受影响。
- **受信 Task 结果入箱**：核真实 `ToolResultInbox`/`ToolOperation`/Run/用户/会话入口归属与
  artifact 的 Task 来源（跨用户/伪造来源/无入口归属一律拒绝）；写入走 `write_run_notification`
  同一接缝（feed 锁内分配 seq、稳定 `delivery_key` 重投命中原回执）；调用方提交后才返回
  `persisted=True`（"持久入箱后才回 persisted"）。
- **安全投影**：DTO 只含安全摘要/引用；`delivery_state`/`delivery_key`/租约/投递结果/
  `storage_key`/载荷永不进入。附件复用历史/SSE 的同一安全投影（`project_attachment`）。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import MAX_PAGE_SIZE
from muad_contracts.webchat import WebchatAttachment, WebchatMarkReadReceipt
from muad_contracts.webchat_events import (
    WebchatNotification,
    WebchatNotificationPage,
    WebchatNotificationReadReceipt,
    WebchatTaskResultReceipt,
    WebchatTaskResultRegistration,
)
from muad_message_delivery import task_result_key
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..infrastructure.db_clock import database_now
from ..infrastructure.models.async_tools import ToolOperation, ToolResultInbox
from ..infrastructure.models.runtime import (
    Artifact,
    ChannelNotification,
    ChannelNotificationFeed,
    Conversation,
    RunRecord,
)
from .channel_notifications import (
    KIND_RUN_COMPLETED,
    KIND_RUN_WAITING_INPUT,
    KIND_TASK_RESULT,
    NotificationKind,
    RunNotificationReceipt,
    invalidate_after_commit,
    write_run_notification,
)
from .public_events import project_attachment

#: kind → 面向用户的安全摘要（读取层投影，不落列：行内事实不承载文案）。
KIND_SUMMARIES: dict[NotificationKind, str] = {
    KIND_RUN_COMPLETED: "会话有新结果",
    KIND_RUN_WAITING_INPUT: "有新的待确认",
    KIND_TASK_RESULT: "后台任务已完成",
}


@dataclass(frozen=True, slots=True)
class NotificationScope:
    """活动收件箱的核属维度：feed 与通知都是**用户级**事实（跨会话/入口，不按会话切分）。"""

    tenant_id: str
    user_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class VerifiedTaskSource:
    """核验通过的 Task 结果来源：真实 Run 行 + 受理时留下的 canonical 回执事件。"""

    run: RunRecord
    receipt_event_id: uuid.UUID


def _validate_page(page: int, page_size: int) -> None:
    if page < 1 or not 1 <= page_size <= MAX_PAGE_SIZE:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)


def _projected_kind(raw: str) -> NotificationKind:
    """行内 kind → 契约字面量；未知值显式失败（不把未知通知当普通文案暴露）。"""
    if raw not in KIND_SUMMARIES:
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    return raw


def _visible(
    tenant_id: str | sa.ColumnElement[str], user_id: uuid.UUID | sa.ColumnElement[uuid.UUID],
) -> sa.ColumnElement[bool]:
    return sa.and_(
        ChannelNotification.tenant_id == tenant_id,
        ChannelNotification.user_id == user_id,
        ChannelNotification.is_deleted.is_(False),
    )


@cache
def _notification_page(
    *, first: bool, initial: bool,
) -> sa.Select[tuple[int, int | None, int | None, ChannelNotification | None]]:
    """只复用查询结构。水位、可见页、窗口总数和未读数来自同一条语句快照。"""
    tenant_id = sa.bindparam("tenant_id", type_=sa.String())
    user_id = sa.bindparam("user_id", type_=sa.Uuid())
    after_seq = sa.bindparam("after_seq", type_=sa.BigInteger())
    page_size = sa.bindparam("page_size", type_=sa.Integer())
    offset = sa.bindparam("page_offset", type_=sa.Integer())
    feed = ChannelNotificationFeed
    n = ChannelNotification
    count = sa.func.count(n.tenant_id)
    unread = count.filter(n.read_at.is_(None))
    visible = _visible(tenant_id, user_id)
    newer = sa.and_(visible, n.seq > after_seq)
    # 普通首屏从同一窗口取计数。增量页的未读范围还包括游标之前，偏移空页也须保留总数。
    window = sa.select(
        n.id, n.seq, n.entry_id, n.conversation_id, n.run_id, n.task_id, n.event_id, n.kind,
        n.artifact_ids, n.create_time, n.read_at,
        count.over().label("total"), unread.over().label("unread"),
    ).where(newer, feed.last_seq > after_seq).correlate(feed).order_by(n.seq)
    batch = window.limit(page_size).offset(offset).lateral()
    total_rows = batch.c.total if first else sa.select(count).where(newer).scalar_subquery()
    unread_rows = batch.c.unread if initial else (
        sa.select(count).where(visible, n.read_at.is_(None)).scalar_subquery()
    )
    return (
        sa.select(feed.last_seq, total_rows, unread_rows, aliased(n, batch))
        .select_from(feed).outerjoin(batch, sa.true())
        .where(feed.tenant_id == tenant_id, feed.user_id == user_id)
        .order_by(batch.c.seq)
    )


class ChannelNotificationQueryService:
    """活动收件箱读取与已读（读取路径只写 `read_at`）+ 受信 Task 结果入箱。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ----------------------------------------------------------------------------------
    # 增量读取
    # ----------------------------------------------------------------------------------

    async def list_notifications(
        self,
        scope: NotificationScope,
        *,
        after_seq: int,
        page: int,
        page_size: int,
    ) -> WebchatNotificationPage:
        """API-11：按用户 feed seq 增量分页（无跳过；游标超前显式失败）。"""
        _validate_page(page, page_size)
        statement = _notification_page(first=page == 1, initial=page == 1 and after_seq == 0)
        params = {
            "tenant_id": scope.tenant_id, "user_id": scope.user_id, "after_seq": after_seq,
            "page_size": page_size, "page_offset": (page - 1) * page_size,
        }
        rows = (await self._session.execute(statement, params)).all()
        through_seq, total, unread_count = rows[0][:3] if rows else (0, 0, 0)
        if after_seq > through_seq:
            raise AppError(
                ErrorCode.CURSOR_AHEAD,
                data={"after_seq": after_seq, "through_seq": through_seq},
            )
        items = await self._project(scope, [row for _, _, _, row in rows if row is not None])
        more = (page - 1) * page_size + len(items) < (total or 0)
        return WebchatNotificationPage(
            items=items, page=page, page_size=page_size, total=total or 0, through_seq=through_seq,
            next_seq=items[-1].seq if items and more else through_seq, unread_count=unread_count or 0,
        )

    async def _project(
        self, scope: NotificationScope, rows: Sequence[ChannelNotification],
    ) -> list[WebchatNotification]:
        if not rows:
            return []
        # 先限页再批量查去重的会话，避免按通知行重复访问同一个会话索引。
        result = await self._session.execute(
            sa.select(Conversation.id, Conversation.agent_id).where(
                Conversation.tenant_id == scope.tenant_id,
                Conversation.user_id == scope.user_id,
                Conversation.id.in_({row.conversation_id for row in rows}),
            )
        )
        agents = dict(result.tuples().all())
        artifacts = await self._artifacts(scope, rows)
        items: list[WebchatNotification] = []
        for row in rows:
            agent_id = agents.get(row.conversation_id)
            if agent_id is None:
                raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
            kind = _projected_kind(row.kind)
            items.append(WebchatNotification(
                id=row.id, seq=int(row.seq), entry_id=row.entry_id, agent_id=agent_id,
                conversation_id=row.conversation_id, run_id=row.run_id, task_id=row.task_id,
                event_id=row.event_id, kind=kind, summary=KIND_SUMMARIES[kind],
                attachments=self._attachments(row.artifact_ids, artifacts),
                created_at=row.create_time, read_at=row.read_at,
            ))
        return items

    async def _artifacts(
        self, scope: NotificationScope, rows: Sequence[ChannelNotification]
    ) -> dict[uuid.UUID, Artifact]:
        ids = {artifact_id for row in rows for artifact_id in row.artifact_ids}
        if not ids:
            return {}
        found = await self._session.scalars(
            sa.select(Artifact).where(
                Artifact.tenant_id == scope.tenant_id, Artifact.id.in_(ids)
            )
        )
        return {artifact.id: artifact for artifact in found}

    @staticmethod
    def _attachments(
        artifact_ids: Sequence[uuid.UUID], artifacts: dict[uuid.UUID, Artifact]
    ) -> list[WebchatAttachment]:
        projected: list[WebchatAttachment] = []
        for artifact_id in artifact_ids:
            attachment = project_attachment(artifact_id, artifacts)
            if attachment is not None:
                projected.append(attachment)
        return projected

    # ----------------------------------------------------------------------------------
    # 显式已读
    # ----------------------------------------------------------------------------------

    async def mark_read(
        self, scope: NotificationScope, notification_id: uuid.UUID
    ) -> WebchatNotificationReadReceipt:
        """显式标记一条通知已读：幂等、只影响明确读过的行，不碰投递状态/feed 水位。"""
        n = ChannelNotification
        target = sa.and_(_visible(scope.tenant_id, scope.user_id), n.id == notification_id)
        # UPDATE 在 PG 行锁内复核未读条件。并发落败者重读已提交回执，不再写或发送提示。
        now = sa.func.statement_timestamp()
        timestamp = await self._session.scalar(
            sa.update(n).where(target, n.read_at.is_(None))
            .values(read_at=now, update_time=now)
            .returning(n.read_at)
        )
        if timestamp is None:
            timestamp = await self._session.scalar(sa.select(n.read_at).where(target))
            if timestamp is None:
                raise AppError(ErrorCode.COMMON_NOT_FOUND)
        else:
            invalidate_after_commit(self._session, scope.tenant_id, scope.user_id)
        return WebchatNotificationReadReceipt(id=notification_id, read_at=timestamp)

    async def mark_conversation_read(
        self,
        scope: NotificationScope,
        conversation_id: uuid.UUID,
        notification_through_seq: int,
    ) -> WebchatMarkReadReceipt:
        """会话级已读水位：只标记本会话通知序号不高于水位者，超大水位 `CURSOR_AHEAD` 不做部分标记。

        核属按 user（会话必须属于本用户且未删）；水位超过本会话当前最大通知序号即视作游标超前，
        整体拒绝（`CURSOR_AHEAD`），避免客户端用陈旧/错误的订阅游标把新通知误标已读。
        """
        conversation = await self._session.scalar(
            sa.select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.tenant_id == scope.tenant_id,
                Conversation.user_id == scope.user_id,
            )
        )
        if conversation is None or conversation.is_deleted:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        visible = sa.and_(
            _visible(scope.tenant_id, scope.user_id), ChannelNotification.conversation_id == conversation_id,
        )
        max_seq = await self._session.scalar(sa.select(sa.func.max(ChannelNotification.seq)).where(visible))
        current_seq = int(max_seq or 0)
        if notification_through_seq > current_seq:
            # 超前水位：客户端游标超过当前最大通知序号，拒绝整体标记，提示刷新。
            raise AppError(ErrorCode.CURSOR_AHEAD)
        predicate = sa.and_(visible, ChannelNotification.read_at.is_(None))
        now = await database_now(self._session)
        changed = await self._session.execute(
            sa.update(ChannelNotification)
            .where(predicate, ChannelNotification.seq <= notification_through_seq)
            .values(read_at=now, update_time=now)
            .returning(ChannelNotification.id)
        )
        if changed.first() is not None:
            invalidate_after_commit(self._session, scope.tenant_id, scope.user_id)
        unread = await self._session.scalar(sa.select(sa.exists().where(predicate)))
        return WebchatMarkReadReceipt(
            conversation_id=conversation_id,
            notification_through_seq=notification_through_seq,
            has_unread=bool(unread),
        )

    # ----------------------------------------------------------------------------------
    # 受信 Task 结果入箱
    # ----------------------------------------------------------------------------------

    async def register_task_result(
        self,
        *,
        tenant_id: str,
        registration: WebchatTaskResultRegistration,
    ) -> WebchatTaskResultReceipt:
        """受信 Task 结果入箱：核真实来源 → 持久写入 → 回 `persisted` 回执（调用方提交）。

        重投（同 Task）命中 `(tenant,delivery_key)` 唯一回执：不新占 seq、不新增未读。
        """
        source = await self._verified_task_source(tenant_id, registration)
        artifact_ids = await self._verified_artifacts(tenant_id, registration)
        receipt = await write_run_notification(
            self._session,
            run=source.run,
            kind=KIND_TASK_RESULT,
            delivery_key=task_result_key(registration.task_id),
            event_id=source.receipt_event_id,
            task_id=registration.task_id,
            artifact_ids=artifact_ids,
        )
        if receipt is None:
            # 无入口归属的会话不进网页收件箱（不编造入口身份）。
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return self._receipt(registration.task_id, receipt)

    @staticmethod
    def _receipt(task_id: uuid.UUID, receipt: RunNotificationReceipt) -> WebchatTaskResultReceipt:
        return WebchatTaskResultReceipt(
            task_id=task_id,
            notification_id=receipt.id,
            seq=receipt.seq,
            persisted=True,
            duplicate=not receipt.created,
        )

    async def _verified_task_source(
        self, tenant_id: str, registration: WebchatTaskResultRegistration
    ) -> VerifiedTaskSource:
        """核真实 Task/Run/用户/入口来源：受理结果、操作、Run、会话入口归属同时成立。

        `ToolResultInbox` 是结果已受理的持久证据（结果先经既有受信入口落库，才可能有入箱请求）；
        它同时给出 canonical 回执事件作为通知的 `event_id` 引用。任一步不成立即显式
        `TOOL_RESULT_BINDING_MISMATCH`（跨用户/伪造来源不得注入他人收件箱）。
        """
        inbox = await self._accepted_result(tenant_id, registration.task_id)
        await self._verify_operation(tenant_id, inbox, registration)
        run = await self._verify_run(tenant_id, inbox, registration)
        return VerifiedTaskSource(run=run, receipt_event_id=inbox.receipt_event_id)

    async def _accepted_result(self, tenant_id: str, task_id: uuid.UUID) -> ToolResultInbox:
        inbox = await self._session.scalar(
            sa.select(ToolResultInbox).where(
                ToolResultInbox.tenant_id == tenant_id,
                ToolResultInbox.task_id == task_id,
                ToolResultInbox.is_deleted.is_(False),
            )
        )
        if inbox is None:
            raise AppError(ErrorCode.TOOL_RESULT_BINDING_MISMATCH)
        return inbox

    async def _verify_operation(
        self,
        tenant_id: str,
        inbox: ToolResultInbox,
        registration: WebchatTaskResultRegistration,
    ) -> None:
        operation = await self._session.scalar(
            sa.select(ToolOperation).where(
                ToolOperation.id == inbox.operation_id,
                ToolOperation.tenant_id == tenant_id,
                ToolOperation.is_deleted.is_(False),
            )
        )
        if (
            operation is None
            or operation.task_id != registration.task_id
            or operation.run_id != inbox.run_id
            or operation.actor_user_id != registration.user_id
        ):
            raise AppError(ErrorCode.TOOL_RESULT_BINDING_MISMATCH)

    async def _verify_run(
        self,
        tenant_id: str,
        inbox: ToolResultInbox,
        registration: WebchatTaskResultRegistration,
    ) -> RunRecord:
        if inbox.run_id != registration.run_id:
            raise AppError(ErrorCode.TOOL_RESULT_BINDING_MISMATCH)
        # 与 Run 收尾同序，先取得通知外键需要的锁，再分配 feed 序号。
        conversation = (
            await self._session.execute(
                sa.select(Conversation.id, Conversation.channel_account_id)
                .join(RunRecord, RunRecord.conversation_id == Conversation.id)
                .where(
                    RunRecord.id == inbox.run_id,
                    RunRecord.tenant_id == tenant_id,
                    RunRecord.user_id == registration.user_id,
                    RunRecord.is_deleted.is_(False),
                    Conversation.tenant_id == tenant_id,
                    Conversation.user_id == registration.user_id,
                    Conversation.is_deleted.is_(False),
                )
                .with_for_update(read=True, key_share=True, of=Conversation)
            )
        ).one_or_none()
        if conversation is None:
            raise AppError(ErrorCode.TOOL_RESULT_BINDING_MISMATCH)
        if conversation.channel_account_id is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        run = await self._session.scalar(
            sa.select(RunRecord)
            .where(
                RunRecord.id == inbox.run_id,
                RunRecord.conversation_id == conversation.id,
                RunRecord.tenant_id == tenant_id,
                RunRecord.user_id == registration.user_id,
                RunRecord.is_deleted.is_(False),
            )
            .with_for_update(read=True, key_share=True)
        )
        if run is None:
            raise AppError(ErrorCode.TOOL_RESULT_BINDING_MISMATCH)
        return run

    async def _verified_artifacts(
        self, tenant_id: str, registration: WebchatTaskResultRegistration
    ) -> list[uuid.UUID]:
        """每个附件必须是该 Task 的真实产物（`artifact.task_id` 是唯一来源事实）。"""
        if not registration.artifact_ids:
            return []
        rows = await self._session.scalars(
            sa.select(Artifact.id).where(
                Artifact.tenant_id == tenant_id,
                Artifact.id.in_(registration.artifact_ids),
                Artifact.task_id == registration.task_id,
                Artifact.is_deleted.is_(False),
            )
        )
        found = {artifact_id for artifact_id in rows}
        if found != set(registration.artifact_ids):
            raise AppError(ErrorCode.TOOL_RESULT_BINDING_MISMATCH)
        return list(registration.artifact_ids)
