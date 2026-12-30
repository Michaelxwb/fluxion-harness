"""Webchat 公开资源路由（design §3.4 API-05/06/07/08/09/10/11/14/15/19；TASK-052/054/057/061/070）。

- **主体门控**：读写面统一经 `ChatIdentityDep`（TASK-044）收口——CHAT Cookie + `X-Chat-Context`
  只经 Console 核验，跨部署租户/上下文不符/撤销在这里就被拒；本层不做第二套认证。
- **完整转 Owner**：入口/会话/消息/取消/恢复/通知全部经 `WebchatResourceService` 走 Console/Runtime
  的受信接口；API-19 的有效设置经 Console 受信接口取快照后投影白名单。网关不持库（架构守卫
  机检零数据库依赖）。
- **活动收件箱**（API-11）：用户级事实（无入口维度），受信调用只携带已验证主体；增量游标由
  Owner 裁决（`CURSOR_AHEAD` 连同真实水位显式上抛），已读回执只有 `{id, read_at}`。
- **公开 SSE**（API-07）：持久事件流经 `WebchatStreamService` 打开（归属/当前授权先核），
  游标分型由 Owner 裁决、公开投影/分片/心跳/缓冲回压由流层收口（`application/webchat_streams.py`）；
  长流经 `ChatStreamGuard` 定时复核会话与来源 Token。
- **契约形状**：请求体/查询参数用 `muad_contracts.webchat` 的公开契约解析（多余字段显式拒绝），
  响应 data 就是契约的 JSON 投影；202/201 是**受理事实**的真实状态码。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from muad_api import ApiResponse, AppError, ok
from muad_api.error_codes import ErrorCode
from muad_contracts import MAX_PAGE_SIZE, web_surface_channels
from muad_contracts.webchat import (
    WebchatConversationCreate,
    WebchatHistoryQuery,
    WebchatMarkReadRequest,
    WebchatMessageRequest,
)
from muad_contracts.webchat_events import WebchatNotification
from muad_im_core import BotSnapshotCache
from muad_logging import get_logger
from pydantic import ValidationError

from ..application.notification_streams import (
    NotificationSignal,
    NotificationStreamHub,
    NotificationSubscription,
)
from ..application.platform_settings import resolve_platform_settings
from ..application.reply_locale import ReplyLocaleSettings
from ..application.runtime_client import RuntimeClient
from ..application.webchat_artifacts import (
    NOSNIFF_HEADER,
    ArtifactDownload,
    WebchatArtifactService,
    content_disposition_header,
)
from ..application.webchat_config import (
    WebchatClientConfigService,
    WebchatTransportBudget,
)
from ..application.webchat_core import ChatSurface
from ..application.webchat_service import WebchatResourceService
from ..application.webchat_streams import (
    HEARTBEAT_FRAME,
    SSE_MEDIA_TYPE,
    SSE_STREAM_HEADERS,
    SseBufferLedger,
    WebchatStreamBudget,
    WebchatStreamService,
)
from ..application.webchat_surfaces import get_webchat_surface
from ..application.webchat_uploads import WebchatUploadService
from ..channels.registry import parse_external_platform_surfaces
from .deps import (
    ChatCredentialsDep,
    ChatIdentityDep,
    ChatPrincipalGateDep,
    ChatStreamGuardDep,
)

logger = get_logger(__name__)

#: 聊天资源是私有数据（design §3.4）：显式 no-store，不依赖任何默认缓存头。
NO_STORE_CACHE_CONTROL = "no-store"


async def no_store(response: Response) -> None:
    response.headers["Cache-Control"] = NO_STORE_CACHE_CONTROL


#: 路由自身不带 prefix：装配根按 surface 逐个 `include_router(router, prefix=...)` 多挂载，
#: 同一套 handler 服务 WEBCHAT 与 MSSWWEB（设计 §ChatSurface / RULE-im-006）。
router = APIRouter(tags=["webchat"], dependencies=[Depends(no_store)])

#: 通知中心（列表/已读/SSE）只属于 WEBCHAT 面：MSSWWEB 不暴露通知中心（设计 §I4），
#: 装配根只把 `notification_router` 挂到 WEBCHAT 前缀。
notification_router = APIRouter(tags=["webchat-notifications"], dependencies=[Depends(no_store)])

#: surface 解析搬到独立模块 `application.webchat_surfaces`，`api/webchat.py` 与
#: `api/deps.py` 共用，避免相互 import 成环。
WebchatSurfaceDep = Annotated[ChatSurface, Depends(get_webchat_surface)]

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1)]
PageNumber = Annotated[int, Query(ge=1)]
PageSize = Annotated[int | None, Query(ge=1, le=MAX_PAGE_SIZE)]
ThroughSeq = Annotated[int | None, Query(ge=0)]
AfterSeq = Annotated[int | None, Query(ge=0)]
NotificationAfterSeq = Annotated[int, Query(ge=0)]
LastEventId = Annotated[str | None, Header(alias="Last-Event-ID")]
#: 客户端在打开流之前刚做过一次权威 REST 快照（条目/未读/游标已对齐）。
SnapshotReady = Annotated[bool, Query()]


async def get_webchat_service(request: Request, surface: WebchatSurfaceDep) -> WebchatResourceService:
    """资源服务：Owner 客户端 + 入口快照 + 部署租户 + 当前 surface（网关不持库）。"""
    runtime: RuntimeClient = request.app.state.runtime_client
    entries: BotSnapshotCache = request.app.state.bot_snapshot
    tenant_id: str = request.app.state.tenant_id
    # 读取面通道 allowlist = 内建 Web 面 + 当前启用的全部外部 JWT 平台通道（按 Secret 动态合成），
    # 否则新平台（如 MSSPWEB）的会话能写入却读不出。settings 缺失（如精简测试装配）时回退内建基线。
    settings = getattr(request.app.state, "settings", None)
    external_channels = (
        tuple(
            channel
            for channel, _header in parse_external_platform_surfaces(settings).values()
        )
        if settings is not None
        else ()
    )
    return WebchatResourceService(
        runtime=runtime,
        entries=entries,
        tenant_id=tenant_id,
        surface=surface,
        web_surface_channels=web_surface_channels(external_channels),
    )


WebchatServiceDep = Annotated[WebchatResourceService, Depends(get_webchat_service)]


def get_webchat_upload_service(request: Request, surface: WebchatSurfaceDep) -> WebchatUploadService:
    """上传服务：Owner 客户端 + 入口快照 + 设置源 + 共享存储 + 启动硬预算 + 当前 surface。"""
    runtime: RuntimeClient = request.app.state.runtime_client
    entries: BotSnapshotCache = request.app.state.bot_snapshot
    return WebchatUploadService(
        runtime=runtime,
        entries=entries,
        settings=request.app.state.settings_client,
        store=request.app.state.artifact_store,
        tenant_id=request.app.state.tenant_id,
        hard_max_bytes=request.app.state.chat_upload_hard_max_bytes,
        surface=surface,
    )


WebchatUploadServiceDep = Annotated[WebchatUploadService, Depends(get_webchat_upload_service)]


def get_webchat_artifact_service(request: Request) -> WebchatArtifactService:
    """下载/预览服务：Owner 客户端 + 入口快照 + 共享存储 + 部署租户（网关不持库）。"""
    runtime: RuntimeClient = request.app.state.runtime_client
    entries: BotSnapshotCache = request.app.state.bot_snapshot
    return WebchatArtifactService(
        runtime=runtime,
        entries=entries,
        store=request.app.state.artifact_store,
        tenant_id=request.app.state.tenant_id,
    )


WebchatArtifactServiceDep = Annotated[WebchatArtifactService, Depends(get_webchat_artifact_service)]


def get_webchat_config_service(request: Request) -> WebchatClientConfigService:
    """客户端配置服务：设置源 + 启动传输预算 + 部署硬上限（装配根发布的状态值，网关不持库）。"""
    return WebchatClientConfigService(
        settings=request.app.state.settings_client,
        tenant_id=request.app.state.tenant_id,
        transport=WebchatTransportBudget(
            sse_event_max_bytes=request.app.state.sse_event_max_bytes,
            sse_heartbeat_sec=request.app.state.run_event_heartbeat_sec,
        ),
        chat_message_hard_max_bytes=request.app.state.chat_message_hard_max_bytes,
        chat_upload_hard_max_bytes=request.app.state.chat_upload_hard_max_bytes,
    )


WebchatConfigServiceDep = Annotated[WebchatClientConfigService, Depends(get_webchat_config_service)]


def get_webchat_sse_ledger(request: Request) -> SseBufferLedger:
    """进程级公开流缓冲账本：装配根发布共享实例；未发布时按同一预算就地建立。

    单订阅、进程总缓冲与订阅者数量上限必须**全进程同一本账**（否则每个请求各算一份），
    所以这里优先用装配根发布的对象，并在首次使用时固定下来（预算字段不再各读一遍）。
    """
    ledger = getattr(request.app.state, "webchat_sse_ledger", None)
    if ledger is None:
        ledger = SseBufferLedger(
            total_bytes=request.app.state.sse_total_buffer_bytes,
            max_subscribers=request.app.state.gateway_max_sse_subscribers,
        )
        request.app.state.webchat_sse_ledger = ledger
    return ledger


WebchatSseLedgerDep = Annotated[SseBufferLedger, Depends(get_webchat_sse_ledger)]


def get_webchat_stream_service(request: Request, ledger: WebchatSseLedgerDep) -> WebchatStreamService:
    """公开 SSE 服务：Owner 客户端 + 部署租户 + 传输预算 + 进程缓冲账本（网关不持库）。"""
    return WebchatStreamService(
        runtime=request.app.state.runtime_client,
        tenant_id=request.app.state.tenant_id,
        budget=WebchatStreamBudget(
            sse_event_max_bytes=request.app.state.sse_event_max_bytes,
            sse_heartbeat_sec=request.app.state.run_event_heartbeat_sec,
            sse_subscriber_buffer_bytes=request.app.state.sse_subscriber_buffer_bytes,
            sse_total_buffer_bytes=request.app.state.sse_total_buffer_bytes,
        ),
        ledger=ledger,
    )


WebchatStreamServiceDep = Annotated[WebchatStreamService, Depends(get_webchat_stream_service)]


async def get_notification_hub(request: Request) -> NotificationStreamHub:
    hub: NotificationStreamHub | None = getattr(request.app.state, "notification_hub", None)
    if hub is None:
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    return hub


NotificationHubDep = Annotated[NotificationStreamHub, Depends(get_notification_hub)]


async def get_notification_heartbeat(request: Request) -> float:
    return float(request.app.state.run_event_heartbeat_sec)


NotificationHeartbeatDep = Annotated[float, Depends(get_notification_heartbeat)]


def _resume_cursor(after_seq: int | None, last_event_id: str | None) -> int:
    """断线重连游标：显式 `after_seq` 与 `Last-Event-ID` 都是"已应用水位"，取更靠前者。

    绝不回退重投（那会把已应用的事件再发一遍）；坏 `Last-Event-ID` 显式拒绝，不猜测意图。
    """
    cursor = after_seq or 0
    if last_event_id is None:
        return cursor
    value = last_event_id.strip()
    if not (value.isascii() and value.isdigit()):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    return max(cursor, int(value))


def download_response(download: ArtifactDownload) -> FileResponse:
    """取件响应：`no-store`/`nosniff` + 服务端裁决的 `Content-Disposition`。

    存储路径与 `storage_key` 一步都不出现在响应里；HTML/SVG 等可执行内容按附件下载
    （禁止同源脚本执行），只有白名单栅格图片 `inline` 预览。
    """
    return FileResponse(
        path=download.path,
        media_type=download.media_type,
        stat_result=download.stat,
        headers={
            "Cache-Control": NO_STORE_CACHE_CONTROL,
            "X-Content-Type-Options": NOSNIFF_HEADER,
            "Content-Disposition": content_disposition_header(
                media_type=download.media_type, filename=download.filename
            ),
        },
    )


@router.get("/client-config")
async def get_client_config(
    request: Request, chat: ChatIdentityDep, service: WebchatConfigServiceDep
) -> ApiResponse[Any]:
    """API-19：CHAT 认证后的非敏感白名单投影（页面初始化保存 settings/transport revision）。

    只回浏览器需要的输入/分页/轮询/重连/帧上限；内部地址、连接池、模型额度、密钥与启动硬预算
    没有字段位置。设置源坏/文档非法/超硬预算明确失败，不回退默认（`chat` 即主体门控）。
    """
    config = await service.load()
    return ok(request.app.state.message_catalog, config.model_dump(mode="json"))


@router.get("/entries")
async def list_entries(
    request: Request, chat: ChatIdentityDep, service: WebchatServiceDep
) -> ApiResponse[Any]:
    """API-05：仅列已启用且当前用户获 Agent 授权的入口。"""
    page = service.list_entries(chat)
    if page.items:
        settings_client = request.app.state.settings_client
        try:
            snapshot = await settings_client.fetch_snapshot(tenant_id=chat.principal.tenant_id)
            locale = resolve_platform_settings(snapshot).locale.default_locale
        except AppError:
            # 入口列表不能因平台设置短时不可读而整体失败；与固定回执使用同一回落。
            logger.warning("webchat_entry_locale_fallback tenant=%s", chat.principal.tenant_id)
            locale = (
                await settings_client.fallback(
                    chat.principal.tenant_id, request.app.state.message_catalog.default_locale
                )
                if isinstance(settings_client, ReplyLocaleSettings)
                else request.app.state.message_catalog.default_locale
            )
        page = page.model_copy(update={"items": [
            entry.model_copy(update={"reply_locale": locale}) for entry in page.items
        ]})
    return ok(request.app.state.message_catalog, page.model_dump(mode="json"))


@router.get("/identity")
async def describe_identity(
    request: Request,
    credentials: ChatCredentialsDep,
    gate: ChatPrincipalGateDep,
    surface: WebchatSurfaceDep,
    entry_id: uuid.UUID | None = None,
) -> ApiResponse[Any]:
    """API-01：外部平台的权限查询——此人能否使用本平台机器人。

    与 `/entries` 的分工必须分清：`/entries` 是资源接口（拒绝走 401/403），本接口是**查询**
    （未通过是正常结论，恒 200 + `allowed=false` + `reason`）。外部平台据此决定「不展示功能」
    还是「展示但提示无权限」。

    三类「断言不可信」仍属无效请求，不是权限结论：无 `soc-token` → 401；
    签名/算法/因子/时效不合法 → 401；平台未配置 → 503。
    """
    assertion = credentials.assertion
    if assertion is None:
        # WebChat 的会话凭据在断言面不构成凭据（RULE-01），也不该被当成「有权限」回答。
        raise AppError(ErrorCode.UNAUTHORIZED)
    if surface.platform_key is None:
        raise AppError(ErrorCode.EXTERNAL_PLATFORM_UNAVAILABLE)
    view = await gate.describe_external(
        assertion,
        platform_key=surface.platform_key,
        channel=surface.channel,
        entry_id=entry_id,
    )
    return ok(request.app.state.message_catalog, view.model_dump(mode="json"))


@router.post("/entries/{entry_id}/messages", status_code=202)
async def submit_message(
    entry_id: uuid.UUID,
    payload: WebchatMessageRequest,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
    idempotency_key: IdempotencyKey,
) -> ApiResponse[Any]:
    """API-06：显式会话提交；受理持久化后才返回 202，长流不占本处理器。"""
    started = time.monotonic()
    accepted = await service.submit_message(chat, entry_id, payload, idempotency_key=idempotency_key)
    elapsed = time.monotonic() - started
    if elapsed > 1.0:
        logger.warning("webchat_submit_slow", extra={"elapsed_ms": int(elapsed * 1000)})
    return ok(request.app.state.message_catalog, accepted.model_dump(mode="json"))


@router.post("/entries/{entry_id}/conversations", status_code=201)
async def create_conversation(
    entry_id: uuid.UUID,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
    idempotency_key: IdempotencyKey,
    payload: WebchatConversationCreate | None = None,
) -> ApiResponse[Any]:
    """API-08：新建会话（201）；身份与标题由服务端持有，幂等键由调用方沿用。

    可选 body 携带 `client_ref`（调用方本地会话 id）；无 body 的既有调用保持不变。
    """
    created = await service.create_conversation(
        chat,
        entry_id,
        idempotency_key=idempotency_key,
        client_ref=payload.client_ref if payload is not None else None,
    )
    return ok(request.app.state.message_catalog, created.model_dump(mode="json"))


@router.post("/entries/{entry_id}/attachments", status_code=201)
async def upload_attachment(
    entry_id: uuid.UUID,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatUploadServiceDep,
) -> ApiResponse[Any]:
    """API-10：流式接收上传字节写共享存储后转 Runtime 登记（201 = 真实创建事实）。

    限额/MIME/数量门控来自平台设置与既有附件词表（不硬编码）；超限在写完之前中止并清理；
    响应只含 `upload_id` 与权威元信息，不伪造提前存在的 artifact_id。
    """
    upload = await service.upload(
        chat, entry_id, stream=request.stream(), content_type=request.headers.get("content-type")
    )
    return ok(request.app.state.message_catalog, upload.model_dump(mode="json"))


@router.get("/entries/{entry_id}/conversations")
async def list_conversations(
    entry_id: uuid.UUID,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
    page: PageNumber = 1,
    page_size: PageSize = None,
) -> ApiResponse[Any]:
    """API-14：入口内会话索引（按最近活动倒序由 Owner 保证）。"""
    view = await service.list_conversations(chat, entry_id, page=page, page_size=page_size)
    return ok(request.app.state.message_catalog, view.model_dump(mode="json"))


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: uuid.UUID,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
) -> ApiResponse[Any]:
    """API-15：核属后读取会话与活跃 Run（公共路径不带入口，由 Owner 解析归属）。"""
    detail = await service.get_conversation(chat, conversation_id)
    return ok(request.app.state.message_catalog, detail.model_dump(mode="json"))


@router.get("/conversations/{conversation_id}/trajectory")
async def get_conversation_trajectory(
    conversation_id: uuid.UUID,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
) -> ApiResponse[Any]:
    """API-13 / FX-01：核属后读取会话执行轨迹（四段式；工具事件不含 argv 掩码）。"""
    trajectory = await service.get_trajectory(chat, conversation_id)
    return ok(request.app.state.message_catalog, trajectory.model_dump(mode="json"))


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: uuid.UUID,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
) -> ApiResponse[Any]:
    """API-16：删除自己的会话（软删；活跃 Run 在同一请求内按既有取消语义处理）。"""
    deletion = await service.delete_conversation(chat, conversation_id)
    return ok(request.app.state.message_catalog, deletion.model_dump(mode="json"))


@router.post("/conversations/{conversation_id}/read")
async def mark_conversation_read(
    conversation_id: uuid.UUID,
    payload: WebchatMarkReadRequest,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
) -> ApiResponse[Any]:
    """会话级已读（幂等）：把 ≤ `notification_through_seq` 的通知标记为已读。

    为什么需要它：会话列表与详情都返回 `has_unread`，但 MsswWeb 面不挂通知中心
    （`/notifications/*` 只在 WebChat 面），没有这条路径红点只增不减。水位超前由 Owner
    判 `CURSOR_AHEAD`，他主体/未知会话先判 404（不泄露存在性）。
    """
    receipt = await service.mark_conversation_read(chat, conversation_id, payload.notification_through_seq)
    return ok(request.app.state.message_catalog, receipt.model_dump(mode="json"))


@router.get("/conversations/{conversation_id}/messages")
async def list_messages(
    conversation_id: uuid.UUID,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
    page: PageNumber = 1,
    page_size: PageSize = None,
    through_seq: ThroughSeq = None,
) -> ApiResponse[Any]:
    """API-09：固定水位分页（首屏冻结，后页沿用；page>1 必须带 through_seq）。"""
    try:
        WebchatHistoryQuery(page=page, page_size=page_size, through_seq=through_seq)
    except ValidationError as exc:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc
    view = await service.list_messages(
        chat,
        conversation_id,
        page=page,
        page_size=page_size,
        through_seq=through_seq,
    )
    return ok(request.app.state.message_catalog, view.model_dump(mode="json"))


@notification_router.get("/notifications")
async def list_notifications(
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
    after_seq: NotificationAfterSeq = 0,
    page: PageNumber = 1,
    page_size: PageSize = None,
) -> ApiResponse[Any]:
    """API-11：用户活动收件箱增量读取（CHAT 主体门控；游标由 Owner 裁决原样返回）。

    通知是用户级事实：受信调用只携带本次 Console 核验的 `platform_user_id`；`CURSOR_AHEAD`
    连同真实 feed 水位显式上抛（不静默夹取成空页）；页大小缺省由 Owner 从平台设置派生。
    """
    page_view = await service.list_notifications(chat, after_seq=after_seq, page=page, page_size=page_size)
    return ok(request.app.state.message_catalog, page_view.model_dump(mode="json"))


@notification_router.post("/notifications/{notification_id}/read")
async def mark_notification_read(
    notification_id: uuid.UUID,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
) -> ApiResponse[Any]:
    """API-11：显式已读（幂等；回执只有通知身份与持久 `read_at`，与送达状态独立）。

    只标记明确读过且属于本主体的行：他主体/未知通知由 Owner 判 404（不泄露存在性）。
    """
    receipt = await service.mark_notification_read(chat, notification_id)
    return ok(request.app.state.message_catalog, receipt.model_dump(mode="json"))


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: uuid.UUID,
    request: Request,
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
) -> ApiResponse[Any]:
    """API-08：精确取消原 Run（可重放；终态重放不再产生副作用）。"""
    result = await service.cancel_run(chat, run_id)
    return ok(request.app.state.message_catalog, result.model_dump(mode="json"))


@router.get("/runs/{run_id}/events")
async def stream_run_events(
    run_id: uuid.UUID,
    chat: ChatIdentityDep,
    service: WebchatStreamServiceDep,
    guard: ChatStreamGuardDep,
    after_seq: AfterSeq = None,
    last_event_id: LastEventId = None,
) -> StreamingResponse:
    """API-07：公开白名单 SSE（`id:seq`/`event:type` + 安全 DTO；过滤跳号合法）。

    游标分型（过期/超前）在**响应开始之前**由 Owner 裁决并原样返回；长流由 `ChatStreamGuard`
    定时复核会话与来源 Token（空闲也复核）。心跳、分片与缓冲回压都在流层收口。
    """
    stream = await service.open(chat, run_id, after_seq=_resume_cursor(after_seq, last_event_id))
    return StreamingResponse(
        guard.rechecked(stream.frames()), media_type=SSE_MEDIA_TYPE, headers=SSE_STREAM_HEADERS
    )


#: 通知回填上限：正常一次重连只扫 1–2 页；超过上限显式结束，由客户端带游标重连。
_NOTIFICATION_BACKFILL_PAGES = 20


def _notification_frame(item: WebchatNotification, unread_count: int) -> str:
    data = {
        "notification": item.model_dump(mode="json"),
        "unread_count": int(unread_count),
    }
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"id: {item.seq}\nevent: notification\ndata: {payload}\n\n"


@dataclass(slots=True)
class _NotificationCursor:
    delivered: int
    counted_through: int | None = None
    unread: int = 0

    def contiguous(self, signal: NotificationSignal) -> str | None:
        """仅在已有权威计数时顺推一条。序号跳跃、信封与内容不符都从已交付位置补。"""
        if signal.seq != self.delivered + 1 or self.counted_through is None:
            return None
        try:
            item = WebchatNotification.model_validate(signal.notification)
        except ValidationError:
            return None
        if item.seq != signal.seq or item.id != signal.notification_id:
            return None
        self.delivered = item.seq
        if item.seq > self.counted_through:
            self.unread += int(item.read_at is None)
            self.counted_through = item.seq
        return _notification_frame(item, self.unread)

    async def backfill(
        self, chat: ChatIdentityDep, service: WebchatResourceService, queue: NotificationSubscription,
        required: int,
    ) -> AsyncIterator[str]:
        for _ in range(_NOTIFICATION_BACKFILL_PAGES):
            if queue.closed:
                return
            requested = self.delivered
            page = await service.list_notifications(
                chat, after_seq=requested, page=1, page_size=MAX_PAGE_SIZE,
            )
            if queue.closed:
                return
            if page.through_seq < required or page.next_seq < requested or (
                page.next_seq == requested < page.through_seq
            ):
                logger.warning("notification_stream_incomplete_page")
                queue.close()
                return
            self.counted_through = page.through_seq
            self.unread = page.unread_count
            for item in page.items:
                if queue.closed:
                    return
                if item.seq > self.delivered:
                    self.delivered = item.seq
                    yield _notification_frame(item, self.unread)
            # 只让 Owner 已扫描的窗口越过隐藏行，进度与发请求前的游标比较。
            self.delivered = page.next_seq
            if self.delivered == page.through_seq:
                return
            required = page.through_seq
        logger.warning("notification_stream_backfill_budget_exhausted")
        queue.close()


async def _notification_frames(
    chat: ChatIdentityDep,
    service: WebchatResourceService,
    hub: NotificationStreamHub,
    after_seq: int,
    heartbeat: float,
    *,
    snapshot_ready: bool = False,
    reconnect: bool = False,
    live: bool = False,
) -> AsyncGenerator[str, None]:
    """先注册再核对水位。live 的历史由本代 ready 后的 REST 请求独占。"""
    key = (chat.principal.tenant_id, chat.principal.platform_user_id)
    async with hub.subscribe(*key) as queue:
        if queue.closed:
            return
        watermark = await hub.watermark(*key)
        if queue.closed:
            return
        cursor = _NotificationCursor(after_seq)
        if live:
            if watermark is not None:
                # 读水位时可能正好有发布，已入队的区间仍须交付。
                floor = watermark if queue.first_seq is None else min(watermark, queue.first_seq - 1)
                cursor.delivered = max(after_seq, floor)
            yield "event: ready\ndata: {}\n\n"
        elif ((reconnect or watermark is None) and not snapshot_ready) or (watermark or 0) > after_seq:
            async for frame in cursor.backfill(chat, service, queue, watermark or after_seq):
                yield frame
        while not queue.closed:
            try:
                signal = await asyncio.wait_for(queue.get(), timeout=heartbeat)
            except TimeoutError:
                signal = None
            if queue.closed:
                return
            if signal is None:
                yield HEARTBEAT_FRAME
                continue
            if signal.seq <= cursor.delivered:
                continue
            if live and watermark is None and cursor.counted_through is None and signal.seq > after_seq + 1:
                # 无订阅水位且第一条就跳号，无法区分历史与增量。交回客户端重核。
                return
            immediate = cursor.contiguous(signal)
            if immediate is not None:
                yield immediate
                continue
            async for recovered in cursor.backfill(chat, service, queue, signal.seq):
                yield recovered


async def _guard_notifications(
    guard: ChatStreamGuardDep, frames: AsyncGenerator[str, None],
) -> AsyncIterator[str]:
    # 断流时先撤销 guard 的预取，再释放即使暂停在 yield 处的用户订阅。
    checked = cast(AsyncGenerator[str, None], guard.rechecked(frames))
    async with aclosing(frames), aclosing(checked):
        async for frame in checked:
            yield frame


@notification_router.get("/notifications/stream")
async def stream_notifications(
    chat: ChatIdentityDep,
    service: WebchatServiceDep,
    guard: ChatStreamGuardDep,
    hub: NotificationHubDep,
    heartbeat: NotificationHeartbeatDep,
    after_seq: AfterSeq = None,
    last_event_id: LastEventId = None,
    snapshot: SnapshotReady = False,
    live: Annotated[bool, Query()] = False,
) -> StreamingResponse:
    """显式游标由网关续读，live=1 等注册就绪后由浏览器校准。snapshot 仅用于省去建流回填。"""
    if live and snapshot:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    cursor = _resume_cursor(after_seq, last_event_id)
    # 末条提交后发布可能失败。携带 Last-Event-ID 且未经 REST 校准的续流必须复核旧水位。
    frames = _notification_frames(
        chat, service, hub, cursor, heartbeat, snapshot_ready=snapshot,
        reconnect=last_event_id is not None, live=live,
    )
    return StreamingResponse(
        _guard_notifications(guard, frames), media_type=SSE_MEDIA_TYPE, headers=SSE_STREAM_HEADERS,
    )


@router.get("/artifacts/{artifact_id}/content")
async def download_artifact(
    artifact_id: uuid.UUID,
    chat: ChatIdentityDep,
    service: WebchatArtifactServiceDep,
    conversation_id: Annotated[uuid.UUID, Query()],
    checksum: Annotated[str, Query(min_length=1)],
) -> FileResponse:
    """API-10：附件下载/图片预览（逐请求复核**目标会话**归属与当前入口/Agent 授权）。

    客户端只给引用：`artifact_id` + 当前会话 `conversation_id` + 卡片上的版本 `checksum`。
    存储键由 Owner 解析、由网关从共享存储读取（不凭客户端取件键取件）；未授权/他主体/未发布
    的跨会话产物/已失效一律 404、授权撤销 403，都不泄露存在性。
    """
    download = await service.open_download(
        chat, artifact_id, conversation_id=conversation_id, checksum=checksum
    )
    return download_response(download)
