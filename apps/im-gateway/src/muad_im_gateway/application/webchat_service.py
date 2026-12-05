"""Webchat 公开资源服务（design §3.4 API-05/06/08/09/11/14/15；TASK-052/070）。

职责与边界：

- **完整转 Owner**：入口/会话/消息/取消/恢复的每个事实都只从 Owner 取得 —— 主体与授权集合
  来自 Console（由 `ChatIdentityDep` 注入），Run/会话/历史/受理来自 Runtime 的受信内部端点。
  网关**不持库**（`tests/architecture/test_im_gateway_boundaries.py` 机检零数据库依赖），
  也不自建第二份状态：本服务只做授权判定、请求组装与公开投影校验。
- **门控先于幂等回执**：调用方（路由）先经 CHAT 主体门控，本服务再核**入口/Agent 当前授权**
  （`ChatIdentity.agents` 是 Console 每次核验的当前授权集合），之后才把 `Idempotency-Key`
  交给 Runtime —— 撤销/越权/上下文不符的请求在触达 Owner 的幂等面之前就被拒（E-05/E-12）。
- **受理与订阅解耦**：消息提交只等到 Owner 的**受理裁决**（首帧），长流不占 HTTP 处理器
  （RULE-01：HTTP 断开不取消执行；正文/阶段由公开 SSE 按 Run 身份另订）。
- **不编造事实**：202 的状态/阶段取自 Owner 的**受理裁决**（Run 状态 + 持久阶段投影，
  新 Run/幂等重放都一次带回，不再为回执回读 Run）；201 的创建时不变式
  （`last_seq=0`/`active_run=None`）由 Owner 行事实校验；Owner 的坏封套/不可投影事实一律
  显式 `COMMON_INTERNAL_ERROR`，不回显内部内容。
- **凭据卫生**：本服务不接触 CHAT 会话原文；响应里没有主体、凭据或 Console 角色字段。

入口解析（API-09/15 的接线）：公共路径不带入口，服务先经 Runtime 的
`/internal/webchat/conversations/{id}/scope` 按 (tenant, user) 解析归属，再走**入口显式**的
读取端点（TASK-050 的核属语义不在网关侧重写）。
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID, uuid4

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    WEB_SURFACE_CHANNELS,
    BotSnapshotItem,
    ChannelContext,
    ChannelName,
    RunRequest,
)
from muad_contracts.im import InboundEvent
from muad_contracts.webchat import (
    ExternalIdentityGrant,
    WebchatConversationCreated,
    WebchatConversationDeletion,
    WebchatConversationDetail,
    WebchatConversationPage,
    WebchatConversationScope,
    WebchatEntry,
    WebchatEntryPage,
    WebchatMarkReadReceipt,
    WebchatMessageAccepted,
    WebchatMessagePage,
    WebchatMessageRequest,
    WebchatResumeReceipt,
    WebchatResumeRequest,
    WebchatRunCancelResult,
)
from muad_contracts.webchat_events import (
    WebchatNotificationPage,
    WebchatNotificationReadReceipt,
)
from muad_im_core import SyncPrincipal
from muad_logging import get_logger
from pydantic import BaseModel, ValidationError

from .chat_principal import ChatIdentity
from .runtime_client import RunAdmission
from .webchat_core import (
    WEBCHAT_CHANNEL,
    ChatSurface,
    build_webchat_message_gateway,
)

logger = get_logger(__name__)

#: 入口列表的页大小：条目数本身就是"当前授权入口"的完整集合（`WebchatPage` 要求 items≤page_size）。
MAX_ENTRIES = 100


class WebchatOwnerPort(Protocol):
    """资源接口要的 Owner 能力（Runtime 是唯一实现；结构替身只需实现同一动词面）。"""

    async def submit_run(
        self, request: RunRequest, *, tenant_id: str, idempotency_key: str
    ) -> RunAdmission: ...

    async def resume_run(
        self,
        run_id: UUID,
        payload: dict[str, Any],
        *,
        tenant_id: str,
        idempotency_key: str,
    ) -> RunAdmission: ...

    async def get_run(self, run_id: UUID, *, tenant_id: str) -> dict[str, Any]: ...

    async def cancel_run(self, run_id: UUID, *, tenant_id: str) -> dict[str, Any]: ...

    async def create_conversation(
        self,
        agent_id: UUID,
        platform_user_id: UUID,
        *,
        tenant_id: str = "",
        trace_id: str = "",
        idempotency_key: str | None = None,
        channel: ChannelContext,
    ) -> dict[str, Any]: ...

    async def list_conversations(
        self,
        entry_id: UUID,
        *,
        tenant_id: str,
        user_id: UUID,
        agent_id: UUID,
        page: int,
        page_size: int | None,
        entry_agnostic: bool = False,
        channel_types: Sequence[str] | None = None,
    ) -> dict[str, Any]: ...

    async def delete_conversation(
        self, conversation_id: UUID, *, tenant_id: str, user_id: UUID
    ) -> dict[str, Any]: ...

    async def get_conversation(
        self,
        conversation_id: UUID,
        *,
        tenant_id: str,
        user_id: UUID,
        agent_id: UUID,
        entry_id: UUID,
        entry_agnostic: bool = False,
        channel_types: Sequence[str] | None = None,
    ) -> dict[str, Any]: ...

    async def list_messages(
        self,
        conversation_id: UUID,
        *,
        tenant_id: str,
        user_id: UUID,
        agent_id: UUID,
        entry_id: UUID,
        page: int,
        page_size: int | None,
        through_seq: int | None,
        entry_agnostic: bool = False,
        channel_types: Sequence[str] | None = None,
    ) -> dict[str, Any]: ...

    async def resolve_conversation_scope(
        self, conversation_id: UUID, *, tenant_id: str, user_id: UUID
    ) -> dict[str, Any]: ...

    async def list_notifications(
        self,
        user_id: UUID,
        *,
        tenant_id: str,
        after_seq: int,
        page: int,
        page_size: int | None,
    ) -> dict[str, Any]: ...

    async def mark_notification_read(
        self, notification_id: UUID, *, tenant_id: str, user_id: UUID
    ) -> dict[str, Any]: ...

    async def mark_conversation_read(
        self, conversation_id: UUID, through_seq: int, *, tenant_id: str, user_id: UUID
    ) -> dict[str, Any]: ...


class WebchatEntrySource(Protocol):
    """入口快照的只读面（生产实现是 `BotSnapshotCache`，装配根按同形发布）。"""

    @property
    def items(self) -> tuple[BotSnapshotItem, ...]: ...


def _project[ContractT: BaseModel](model: type[ContractT], data: dict[str, Any]) -> ContractT:
    """Owner 封套 → 公开契约；字段不符显式失败（不回显内部内容）。"""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        logger.warning("webchat_owner_projection_failed model=%s", model.__name__)
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc


def required_uuid(data: dict[str, Any], field: str) -> UUID:
    """Owner 封套里的必填 UUID：坏值显式失败（不回显内部内容）。"""
    raw = data.get(field)
    try:
        return UUID(str(raw))
    except (ValueError, TypeError) as exc:
        logger.warning("webchat_owner_field_invalid field=%s", field)
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc


def owned_run_state(identity: ChatIdentity, state: dict[str, Any]) -> dict[str, Any]:
    """Run 归属核验：他主体的 Run 视同不存在（404 不泄露存在性；资源面/SSE 同口径）。"""
    if str(state.get("user_id")) != str(identity.principal.platform_user_id):
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    return state


class WebchatResourceService:
    """API-05/06/08/09/14/15 的应用服务：授权判定 + 请求组装 + 公开投影校验。"""

    def __init__(
        self,
        *,
        runtime: WebchatOwnerPort,
        entries: WebchatEntrySource,
        tenant_id: str,
        surface: ChatSurface | None = None,
        web_surface_channels: tuple[str, ...] = WEB_SURFACE_CHANNELS,
    ) -> None:
        self._runtime = runtime
        self._entries = entries
        self._tenant_id = tenant_id
        # 读取面（列表/详情/消息）的通道 allowlist：内建 Web 面 + 当前启用的外部 JWT 平台通道。
        # 由装配根经 `muad_contracts.web_surface_channels` 动态合成后注入，避免 mssp 等新平台
        # 会话写入后读不出。默认仅内建基线，兼容单平台/测试场景。
        self._web_surface_channels = web_surface_channels
        # 同一套 SYNC 逻辑按 surface 挂载：WEBCHAT 与 MSSWWEB 仅 `channel` 不同。
        self._surface = surface or ChatSurface(channel=WEBCHAT_CHANNEL)
        # 本地流式提交走统一消息核心的 SYNC 入口（API-08）：渠道校验在核心，端口只做映射。
        self._messages = build_webchat_message_gateway(
            runtime, channel=self._surface.channel
        )

    # --- API-05 ---------------------------------------------------------------------
    def list_entries(self, identity: ChatIdentity) -> WebchatEntryPage:
        """列当前用户获授权的入口；授权来自本次 Console 核验。

        断言面（`identity.grants` 非空）与 WebChat 面口径不同，这不是实现分歧而是产品差异：

        - **断言面**：返回**全部已授权入口**，逐项标 `allowed` / `reason`。已授权但不可用的
          入口（机器人停用、Agent 被删）也出现，`allowed=false` —— BFF 据此「展示但置灰」
          （BFF 对接文档 §4.3）。
        - **WebChat 面**：`grants` 为空，退回旧口径——只列「快照里启用且已授权」的入口，
          `allowed` 恒为 true。该面由 Console 前端驱动，没有「置灰不可用入口」的需求。
        """
        if identity.grants:
            items = self._entries_from_grants(identity.grants)
        else:
            authorized = {agent.agent_id: agent.name for agent in identity.agents}
            items = [
                WebchatEntry(
                    entry_id=item.bot_account_id,
                    agent_id=item.agent_id,
                    display_name=authorized[item.agent_id],
                )
                for item in self._entries.items
                if item.enabled
                and item.channel == self._surface.channel
                and item.agent_id in authorized
            ]
        if len(items) > MAX_ENTRIES:
            # 入口数是"当前授权入口"的完整集合，不允许静默截断（截断=看不见的入口）。
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        return WebchatEntryPage(
            items=items, page=1, page_size=max(len(items), 1), total=len(items)
        )

    def _entries_from_grants(
        self, grants: tuple[ExternalIdentityGrant, ...]
    ) -> list[WebchatEntry]:
        """把逐入口裁决投影成入口项（断言面口径：不可用的也列出并标原因）。

        按 `channel` 过滤：同一身份可能在别的通道也有授权（如已迁到 MSSWWEB 的旧企微
        入口），那些与本面无关，不能混进列表。
        """
        return [
            WebchatEntry(
                entry_id=grant.entry_id,
                agent_id=grant.agent_id,
                display_name=grant.entry_name,
                allowed=grant.allowed,
                reason=grant.reason,
            )
            for grant in grants
            if grant.channel == self._surface.channel
        ]

    # --- API-06 ---------------------------------------------------------------------
    async def submit_message(
        self,
        identity: ChatIdentity,
        entry_id: UUID,
        request: WebchatMessageRequest,
        *,
        idempotency_key: str,
    ) -> WebchatMessageAccepted:
        """提交消息（202）：统一核心 SYNC 受理；状态/阶段直接用受理裁决，不再回读 Run。"""
        ref = self._resolve_entry(identity, entry_id)
        principal = identity.principal
        event = InboundEvent(
            event_id=uuid4(),
            channel=self._surface.channel,
            tenant_id=self._tenant_id,
            # `bot_id` 只保留平台标识；入口身份由 `SyncPrincipal.entry_id` 显式携带。
            bot_id=ref.bot_id,
            external_message_id=request.message_id,
            external_conversation_id=str(request.conversation_id),
            external_user_id=str(principal.platform_user_id),
            text=request.text,
            received_at=datetime.now(UTC),
        )
        context = SyncPrincipal(
            tenant_id=self._tenant_id,
            platform_user_id=principal.platform_user_id,
            agent_id=ref.agent_id,
            idempotency_key=idempotency_key,
            entry_id=ref.entry_id,
            upload_ids=tuple(request.upload_ids),
        )
        started = time.monotonic()
        admission = await self._messages.admit_sync(
            event, adapter=self._surface.identity, principal_context=context
        )
        admission_ms = (time.monotonic() - started) * 1000
        if admission_ms > 1000:
            logger.warning(
                "webchat_submit_slow",
                extra={"elapsed_ms": int(admission_ms), "run_id": str(admission.run_id)},
            )
        # 受理事务已给出状态与阶段投影：202/幂等重放/自动续跑都走这一条，不再 get_run。
        return WebchatMessageAccepted(
            conversation_id=admission.conversation_id,
            run_id=admission.run_id,
            status=admission.status,
            execution_status=admission.execution_status,
        )

    # --- API-08 ---------------------------------------------------------------------
    async def create_conversation(
        self, identity: ChatIdentity, entry_id: UUID, *, idempotency_key: str
    ) -> WebchatConversationCreated:
        """新建会话（201）：入口/主体由服务端持有，创建时不变式由 Owner 行事实校验。"""
        ref = self._resolve_entry(identity, entry_id)
        principal = identity.principal
        data = await self._runtime.create_conversation(
            ref.agent_id,
            principal.platform_user_id,
            tenant_id=self._tenant_id,
            idempotency_key=idempotency_key,
            channel=ChannelContext(
                type=self._surface.channel,
                entry_id=ref.entry_id,
                bot_id=ref.bot_id,
                external_user_id=str(principal.platform_user_id),
            ),
        )
        if data.get("status") != "ACTIVE" or data.get("last_seq") != 0:
            # 创建回执只描述创建时事实；与行事实不符是坏封套，显式失败不伪造。
            logger.warning("webchat_conversation_create_shape_invalid")
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        return WebchatConversationCreated(
            conversation_id=required_uuid(data, "conversation_id"),
            entry_id=required_uuid(data, "entry_id"),
            title=str(data.get("title") or ""),
            status="ACTIVE",
            last_seq=0,
            active_run=None,
        )

    async def cancel_run(self, identity: ChatIdentity, run_id: UUID) -> WebchatRunCancelResult:
        """精确取消（可重放）：先核原 Run 归属，再按原 Run 转 Owner。"""
        await self._owned_run(identity, run_id)
        data = await self._runtime.cancel_run(run_id, tenant_id=self._tenant_id)
        return _project(WebchatRunCancelResult, data)

    async def resume_run(
        self, identity: ChatIdentity, run_id: UUID, request: WebchatResumeRequest
    ) -> WebchatResumeReceipt:
        """待确认恢复：显式绑定原 Run/submission/source；回执取恢复后的**受理投影**。

        恢复要求原用户仍有该 Run 所属 Agent 的**当前**授权（撤权后不可续跑）；Run 归属按 user
        核验，用户是否可用由签发身份的认证层保证（停用用户拿不到可用身份）。
        """
        state = await self._owned_run(identity, run_id)
        authorized = {agent.agent_id for agent in identity.agents}
        if UUID(str(state.get("agent_id"))) not in authorized:
            raise AppError(ErrorCode.FORBIDDEN)
        principal = identity.principal
        admission = await self._runtime.resume_run(
            run_id,
            {
                "platform_user_id": str(principal.platform_user_id),
                "input": {
                    "id": request.message_id,
                    "type": "text",
                    "text": request.selection or "",
                },
                "submission_id": str(request.submission_id),
                "source_event_id": str(request.source_event_id),
                "answer_kind": request.answer_kind,
                "option_ids": list(request.option_ids),
                "custom_text": request.custom_text,
            },
            tenant_id=self._tenant_id,
            idempotency_key=request.message_id,
        )
        return WebchatResumeReceipt(
            run_id=admission.run_id,
            submission_id=request.submission_id,
            status=admission.status,
            execution_status=admission.execution_status,
        )

    # --- API-09/14/15 ---------------------------------------------------------------
    async def list_conversations(
        self, identity: ChatIdentity, entry_id: UUID, *, page: int, page_size: int | None
    ) -> WebchatConversationPage:
        """API-14：入口会话列表（Owner 的公开投影原样校验，不重排/不补字段）。

        `entry_agnostic=True` 是设计意图（§API-05 / RULE-08 / S-11）：会话按 user+Agent 聚合，
        WebChat 与 MSSWWEB 互相可见；`entry_id` 只用于鉴权与来源，**不是过滤条件**。
        `channel_types` 把共享限制在 Web 面：企微来源不进入 Web 会话列表。
        """
        ref = self._resolve_entry(identity, entry_id)
        data = await self._runtime.list_conversations(
            ref.entry_id,
            tenant_id=self._tenant_id,
            user_id=identity.principal.platform_user_id,
            agent_id=ref.agent_id,
            page=page,
            page_size=page_size,
            # 跨 Web 入口共享：同一 user+Agent 的 Web 会话不按入口切分（设计 §API-05）。
            entry_agnostic=True,
            channel_types=self._web_surface_channels,
        )
        return _project(WebchatConversationPage, data)

    async def get_conversation(
        self, identity: ChatIdentity, conversation_id: UUID
    ) -> WebchatConversationDetail:
        """API-15：解析归属（含当前授权）后走入口显式详情端点。

        `entry_agnostic=True`：详情读取恒按 user+Agent 聚合（§API-05），入口仅作来源；
        真正的安全边界是 `_resolve_scope` 的当前 Agent 授权复核，而非入口核属。
        """
        scope = await self._resolve_scope(identity, conversation_id)
        data = await self._runtime.get_conversation(
            conversation_id,
            tenant_id=self._tenant_id,
            user_id=identity.principal.platform_user_id,
            agent_id=scope.agent_id,
            entry_id=scope.entry_id,
            # 入口显式只用于把 entry_id 交给 Owner 做归属记录，隔离交给 user+Agent；
            # 来源通道 allowlist 阻止 Web 面通过 URL 直达企微会话。
            entry_agnostic=True,
            channel_types=self._web_surface_channels,
        )
        return _project(WebchatConversationDetail, data)

    async def delete_conversation(
        self, identity: ChatIdentity, conversation_id: UUID
    ) -> WebchatConversationDeletion:
        """API-16：删除自己的会话；入口/Agent 由 Owner 从会话行核，调用方不自报。

        **删除不要求 Agent 当前授权**（与 `get_conversation`/`list_messages` 不同）：这里不调
        `_resolve_scope` 复核授权，是与 `conversation_deletion.py` docstring 一致的**有意设计**
        ——撤权后用户仍应能清理自己的历史。越权边界由 Owner 按 `(tenant, user, conversation_id)`
        核属承担，不会删到别人或别的用户的会话。
        """
        data = await self._runtime.delete_conversation(
            conversation_id,
            tenant_id=self._tenant_id,
            user_id=identity.principal.platform_user_id,
        )
        return _project(WebchatConversationDeletion, data)

    async def list_messages(
        self,
        identity: ChatIdentity,
        conversation_id: UUID,
        *,
        page: int,
        page_size: int | None,
        through_seq: int | None,
    ) -> WebchatMessagePage:
        """API-09：解析归属后走入口显式消息端点（固定水位分页由 Owner 裁决）。

        `entry_agnostic=True`：历史消息同样按 user+Agent 聚合（§API-05），入口仅来源；
        授权边界仍是 `_resolve_scope` 的当前 Agent 授权复核。
        """
        scope = await self._resolve_scope(identity, conversation_id)
        data = await self._runtime.list_messages(
            conversation_id,
            tenant_id=self._tenant_id,
            user_id=identity.principal.platform_user_id,
            agent_id=scope.agent_id,
            entry_id=scope.entry_id,
            page=page,
            page_size=page_size,
            through_seq=through_seq,
            # 跨 Web 入口共享历史：不按入口切分（设计 §API-05 / RULE-08），企微来源仍隔离。
            entry_agnostic=True,
            channel_types=self._web_surface_channels,
        )
        return _project(WebchatMessagePage, data)

    # --- API-11 ---------------------------------------------------------------------
    async def list_notifications(
        self,
        identity: ChatIdentity,
        *,
        after_seq: int,
        page: int,
        page_size: int | None,
    ) -> WebchatNotificationPage:
        """API-11：按用户 feed seq 增量分页（主体就是本次 Console 核验的用户）。

        通知是**用户级**事实（跨会话/入口），所以没有入口/Agent 维度：受信调用只携带已验证
        `platform_user_id`，浏览器自报字段没有位置；游标（含 `CURSOR_AHEAD` 的真实水位）由
        Owner 裁决、原样投影，网关不在内存里建第二份通知权威。
        """
        data = await self._runtime.list_notifications(
            identity.principal.platform_user_id,
            tenant_id=self._tenant_id,
            after_seq=after_seq,
            page=page,
            page_size=page_size,
        )
        return _project(WebchatNotificationPage, data)

    async def mark_notification_read(
        self, identity: ChatIdentity, notification_id: UUID
    ) -> WebchatNotificationReadReceipt:
        """API-11：显式已读（幂等；只标记明确读过且属于本主体的行，他主体 404 不泄露存在性）。

        已读与送达是两条独立事实：本服务不触碰投递状态，回执只有身份与持久 `read_at`。
        """
        data = await self._runtime.mark_notification_read(
            notification_id,
            tenant_id=self._tenant_id,
            user_id=identity.principal.platform_user_id,
        )
        return _project(WebchatNotificationReadReceipt, data)

    async def mark_conversation_read(
        self, identity: ChatIdentity, conversation_id: UUID, through_seq: int
    ) -> WebchatMarkReadReceipt:
        """会话级已读：把 ≤ `through_seq` 的通知标为已读（BFF 清红点用）。

        与 `mark_notification_read` 的分工：那条按「单条通知」标读，只挂在 WebChat 面；
        MsswWeb 面没有通知中心，BFF 拿着会话列表的 `has_unread` 却无从下手，因此这里提供
        会话级入口。**归属先于标读**：先按会话解析作用域（他主体/不存在即 404，不泄露存在性），
        再把水位交给 Owner 校验——超前水位由 Owner 回 `CURSOR_AHEAD`，本地不预先截断。
        """
        await self._resolve_scope(identity, conversation_id)
        data = await self._runtime.mark_conversation_read(
            conversation_id,
            through_seq,
            tenant_id=self._tenant_id,
            user_id=identity.principal.platform_user_id,
        )
        return _project(WebchatMarkReadReceipt, data)

    # --- 内部：授权与归属 -------------------------------------------------------------
    def _resolve_entry(self, identity: ChatIdentity, entry_id: UUID) -> ResolvedEntry:
        return resolve_authorized_entry(
            self._entries, identity, entry_id, channel=self._surface.channel
        )

    async def _resolve_scope(
        self, identity: ChatIdentity, conversation_id: UUID
    ) -> WebchatConversationScope:
        """公共路径 → 会话归属；会话的 Agent 必须在**当前**授权集合内（撤销影响后续访问）。"""
        data = await self._runtime.resolve_conversation_scope(
            conversation_id,
            tenant_id=self._tenant_id,
            user_id=identity.principal.platform_user_id,
        )
        scope = _project(WebchatConversationScope, data)
        if scope.agent_id not in {agent.agent_id for agent in identity.agents}:
            raise AppError(ErrorCode.FORBIDDEN)
        return scope

    async def _owned_run(self, identity: ChatIdentity, run_id: UUID) -> dict[str, Any]:
        """Run 归属核验（共用口径）：他主体的 Run 视同不存在（404 不泄露存在性）。"""
        return owned_run_state(
            identity, await self._runtime.get_run(run_id, tenant_id=self._tenant_id)
        )


@dataclass(frozen=True, slots=True)
class ResolvedEntry:
    """入口解析结论：`entry_id` 是 Runtime 可归属的入口账号 UUID，`bot_id` 是平台标识。"""

    entry_id: UUID
    bot_id: str
    agent_id: UUID


def resolve_authorized_entry(
    entries: WebchatEntrySource,
    identity: ChatIdentity,
    entry_id: UUID,
    *,
    channel: ChannelName | None = WEBCHAT_CHANNEL,
) -> ResolvedEntry:
    """入口 → (agent, entry)：未启用/非本通道/未知一律 404，未授权 Agent 越权 403。

    入口事实只来自入口快照、授权只来自本次 Console 核验的授权集合：入口显式读写面与上传面
    共用这一条裁决，不复制第二份判定。

    `channel=None` 表示**不做通道断言**：产物下载按 user + Agent 归属（设计 API-15），入口只作
    来源标识，跨入口共享的产物不因调用方通道不同而拒绝。
    """
    item = next(
        (
            candidate
            for candidate in entries.items
            if candidate.bot_account_id == entry_id
            and candidate.enabled
            and (channel is None or candidate.channel == channel)
        ),
        None,
    )
    if item is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    if item.agent_id not in {agent.agent_id for agent in identity.agents}:
        raise AppError(ErrorCode.FORBIDDEN)
    return ResolvedEntry(entry_id=entry_id, bot_id=item.bot_id, agent_id=item.agent_id)
