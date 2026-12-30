from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

import httpx
from muad_api import AppError
from muad_api.context import current_request_id
from muad_api.error_codes import ErrorCode
from muad_api.response import decode_json_or_none, nested_or_top_error_code
from muad_api.security import INTERNAL_SERVICE_HEADER, agent_scope_query
from muad_common import SharedSettings
from muad_contracts import (
    CancelSource,
    ChannelContext,
    RunRequest,
    RunStatus,
)
from muad_contracts.im import StopCommand
from muad_contracts.webchat import (
    ADMISSION_CONVERSATION_ID_HEADER,
    ADMISSION_EXECUTION_STATUS_HEADER,
    ADMISSION_RESUMED_HEADER,
    ADMISSION_RUN_ID_HEADER,
    ADMISSION_RUN_STATUS_HEADER,
    WebchatExecutionStatus,
    WebchatUploadRegistration,
)
from muad_logging import get_logger

from .envelope import (
    decode_error_payload,
    error_data_from_payload,
    rendered_message_from_payload,
    require_data_dict,
)

# SSE 类型的规范归属是 `.sse`；此处显式再导出，既有消费者（inbound/测试）导入路径不变
from .sse import SseEvent as SseEvent
from .sse import iter_sse_events as iter_sse_events

if TYPE_CHECKING:  # 目录模块 import 了本模块：只在类型检查期导入，运行时按需导入（见 _transport_failure）
    from ..metrics import GatewayPool

logger = get_logger(__name__)

RUNS_PATH = "/v1/runs"
RUN_PATH = "/v1/runs/{run_id}"
RUN_CANCEL_PATH = "/v1/runs/{run_id}/cancel"
RUN_EVENTS_PATH = "/v1/runs/{run_id}/events"
#: 打开公开流的一次归属解析（Run + 会话入口/Agent）：与 `RUN_PATH` + `INTERNAL_SCOPE_PATH` 同义。
RUN_SCOPE_PATH = "/v1/runs/{run_id}/scope"
CONVERSATIONS_PATH = "/v1/conversations"
#: 受信内部历史面（TASK-050）：入口显式的列表/详情/消息 + 公共路径的归属解析（TASK-052）。
INTERNAL_CONVERSATIONS_PATH = "/internal/webchat/entries/{entry_id}/conversations"
INTERNAL_CONVERSATION_PATH = "/internal/webchat/conversations/{conversation_id}"
INTERNAL_MESSAGES_PATH = "/internal/webchat/conversations/{conversation_id}/messages"
INTERNAL_SCOPE_PATH = "/internal/webchat/conversations/{conversation_id}/scope"
#: 会话级执行轨迹聚合（TASK-004 / FX-01）：入口显式核属后的四段式只读视图。
INTERNAL_TRAJECTORY_PATH = "/internal/webchat/conversations/{conversation_id}/trajectory"
#: 受信暂存上传登记端口（TASK-058）：共享字节已写好，只登记权威元信息。
INTERNAL_UPLOADS_PATH = "/internal/webchat/uploads"
#: 受信附件解析端口（TASK-055）：`artifact_id` → 本主体名下会话的归属 + 渠道中立引用。
INTERNAL_ARTIFACT_PATH = "/internal/webchat/artifacts/{artifact_id}"
#: 受信任务产物版本解析（TASK-008）：按任务 owner+agent 读取指定的不可变版本。
TASK_ARTIFACT_VERSION_PATH = "/internal/artifacts/{artifact_id}/versions/{version}"
#: 受信活动收件箱端口（TASK-064/070）：按用户 feed seq 增量读取 + 显式已读。
INTERNAL_NOTIFICATIONS_PATH = "/internal/webchat/notifications"
INTERNAL_NOTIFICATION_READ_PATH = "/internal/webchat/notifications/{notification_id}/read"
#: 会话级已读（≤ 该水位的通知）：MsswWeb 面没有通知中心，靠这条路径清红点。
INTERNAL_CONVERSATION_READ_PATH = "/internal/webchat/conversations/{conversation_id}/read"
CANCEL_ACTIVE_PATH = "/v1/runs/cancel-active"
#: 受信聊天路由端口（TASK-025）：入站文本先判「是不是 Human 回答」，NONE 才继续建 Run。
#: 受信 API-18 协调端口（TASK-067）：Run 终态交付按稳定 delivery_key 的 reserve/ack。
REQUEST_TIMEOUT_SEC = 10.0
CALLER_SERVICE = "muad-im-gateway"


@dataclass(frozen=True, slots=True)
class RunAdmission:
    """一次提交的**受理裁决**（Owner 响应头）：Run 身份 + 会话 + 状态/阶段投影。

    长流不在这里等待终态（RULE-01/02）：拿到它就是"已持久受理"，网关据此返回 202/回执。
    新 Run、幂等重放与自动续跑都返回同一套完整投影，调用方**不再**为回执回读 Run。
    """

    run_id: UUID
    conversation_id: UUID
    resumed: bool
    status: RunStatus
    #: 受理事务里同批提交的 `run.stage` 投影（重放时为 Run 行的当前投影）。
    execution_status: WebchatExecutionStatus


def _transport_failure(exc: httpx.HTTPError, pool: GatewayPool) -> AppError:
    """传输失败的统一分类：等池超时单独计数（连接预算压力可见），错误语义不变。

    `record_pool_wait` 在函数内导入：目录模块 import 了 `api.delivery` → `api.deps` →
    本模块，模块级导入会形成环（真实运行路径与静态类型不受影响）。
    """
    if isinstance(exc, httpx.PoolTimeout):
        from ..metrics import record_pool_wait

        record_pool_wait(pool)
    # 传输失败只计数不记日志会让 5xx 无法归因（等池超时之外还有读超时/连接失败）。
    logger.warning(
        "gateway_transport_failure",
        extra={"pool": pool, "error": type(exc).__name__},
    )
    # 过载/超时是**显式容量拒绝**，不是内部错误：Runtime/Gateway 的流/业务池等待超时
    # 统一映射 429，调用方可重试；控制池超时仍按内部错误（可能是 Console 故障）。
    if isinstance(exc, (httpx.TimeoutException, httpx.PoolTimeout)) and pool in (
        "stream",
        "egress",
    ):
        return AppError(ErrorCode.RUN_CAPACITY_EXCEEDED)
    return AppError(ErrorCode.COMMON_INTERNAL_ERROR)


class AdmissionUnknown(AppError):
    """POST 可能已生效，只能核对原提交。"""

    def __init__(self) -> None:
        super().__init__(ErrorCode.COMMON_INTERNAL_ERROR)


async def _stream_admission(response: httpx.Response) -> RunAdmission:
    if response.status_code >= 400:
        payload = await decode_error_payload(response)
        code = nested_or_top_error_code(payload)
        if response.status_code >= 500 or code == str(ErrorCode.COMMON_INTERNAL_ERROR):
            raise AdmissionUnknown
        raise AppError(
            code, data=error_data_from_payload(payload),
            rendered_message=rendered_message_from_payload(payload),
        )
    admission = _admission_from_headers(response.headers)
    if response.status_code != 200 or admission is None:
        raise AdmissionUnknown
    return admission


class RuntimeClientPort(Protocol):
    def create_run(
        self,
        request: RunRequest,
        *,
        tenant_id: str,
        trace_id: str = "",
        idempotency_key: str | None = None,
        on_admitted: Callable[[str], Awaitable[None]] | None = None,
        replay_only: bool = False,
        on_sending: Callable[[], None] | None = None,
    ) -> AsyncIterator[SseEvent]:
        """提交 Run 并订阅它的 SSE。

        **幂等身份**：`idempotency_key` 缺省就是 `request.message.id`——Gateway 的重投沿用**同一条
        消息的身份**（不另造键），Runtime 才能按幂等键回放原 Run（RULE-02）。
        """
        ...

    def open_events(
        self,
        run_id: str,
        *,
        tenant_id: str,
        after_seq: int = 0,
        trace_id: str = "",
    ) -> AsyncIterator[SseEvent]:
        """API-04 断流重连：按已确认 canonical seq tail 现有 Run，不重复 POST 创建。"""
        ...

    async def create_conversation(
        self,
        agent_id: UUID,
        platform_user_id: UUID,
        *,
        tenant_id: str = "",
        trace_id: str = "",
        idempotency_key: str | None = None,
        channel: ChannelContext,
        client_ref: str | None = None,
    ) -> dict[str, Any]: ...

    async def cancel_active(
        self,
        agent_id: UUID,
        platform_user_id: UUID,
        *,
        tenant_id: str = "",
        trace_id: str = "",
        source: CancelSource,
        command: StopCommand,
    ) -> dict[str, Any]: ...


def build_headers(
    tenant_id: str,
    trace_id: str,
    *,
    idempotency_key: str | None = None,
    service_token: str | None = None,
) -> dict[str, str]:
    """链路头 + 稳定幂等键（设计 API-06：Gateway 传 channel message id）。

    服务 Token 只按**目标请求**注入：本函数从空白映射构造，不承接浏览器传入的任何头；
    即使共享连接池里残留同名默认头，这里的请求级值也会覆盖它。
    """
    headers = {"X-Caller-Service": CALLER_SERVICE}
    if tenant_id:
        headers["X-Tenant-Id"] = tenant_id
    if trace_id:
        headers["X-Trace-Id"] = trace_id
    request_id = current_request_id()
    if request_id:
        headers["X-Request-Id"] = request_id
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    if service_token:
        headers[INTERNAL_SERVICE_HEADER] = service_token
    return headers


def _read_scope(user_id: UUID, agent_ids: tuple[UUID, ...]) -> dict[str, str]:
    """按 user + Agent 集合核属（详情/消息内部端点）。

    与 Runtime 侧 `parse_agent_scope` 同形：多 Agent 授权是安全升级，单 Agent 调用方传一元组。
    """
    return {"user_id": str(user_id), **agent_scope_query(agent_ids, allow_empty=True)}


def _entry_read_scope(
    user_id: UUID,
    agent_id: UUID,
    entry_id: UUID,
    *,
    entry_agnostic: bool = False,
    channel_types: Sequence[str] | None = None,
    include_internal: bool = False,
) -> dict[str, str]:
    """入口显式读取的核属维度（与轨迹内部端点的查询参数同形）。

    `entry_agnostic=True` 时按 user + Agent 核属/聚合（跨入口共享会话），入口只作来源；
    `channel_types` 是来源通道 allowlist（逗号分隔），Web 面只共享 WEBCHAT/MSSWWEB。
    """
    params = {
        "user_id": str(user_id),
        "agent_id": str(agent_id),
        "entry_id": str(entry_id),
    }
    if entry_agnostic:
        params["entry_agnostic"] = "true"
    if channel_types:
        params["channel_types"] = ",".join(channel_types)
    # 显式下发：内部端点默认返回明细，对外入口必须显式关闭，避免把原始参数带出去。
    params["include_internal"] = "true" if include_internal else "false"
    return params


def _admission_from_headers(headers: httpx.Headers) -> RunAdmission | None:
    """受理响应头里的完整受理裁决；缺失/坏值返回 None（调用方显式失败，不猜）。"""
    raw_run_id = headers.get(ADMISSION_RUN_ID_HEADER)
    raw_conversation = headers.get(ADMISSION_CONVERSATION_ID_HEADER)
    raw_status = headers.get(ADMISSION_RUN_STATUS_HEADER)
    raw_execution = headers.get(ADMISSION_EXECUTION_STATUS_HEADER)
    if headers.get(ADMISSION_RESUMED_HEADER) not in {"0", "1"}:
        return None
    if not (raw_run_id and raw_conversation and raw_status and raw_execution):
        return None
    try:
        run_id = UUID(raw_run_id)
        conversation_id = UUID(raw_conversation)
        status = RunStatus(raw_status)
        execution_status = WebchatExecutionStatus.model_validate_json(raw_execution)
    except (ValueError, TypeError):
        logger.warning("gateway_admission_header_invalid")
        return None
    return RunAdmission(
        run_id=run_id,
        conversation_id=conversation_id,
        resumed=headers.get(ADMISSION_RESUMED_HEADER) == "1",
        status=status,
        execution_status=execution_status,
    )



class RuntimeClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_sec: float = REQUEST_TIMEOUT_SEC,
        transport: httpx.AsyncBaseTransport | None = None,
        service_token: str | None = None,
        client: httpx.AsyncClient | None = None,
        stream_client: httpx.AsyncClient | None = None,
        upload_client: httpx.AsyncClient | None = None,
    ) -> None:
        # 请求用绝对 URL 组装：注入的共享池客户端没有 base_url（一个池服务多个目标）。
        self._base_url = base_url.rstrip("/")
        # 装配根注入的分池由**装配根拥有并关闭**（本实例只借用）：业务出站（历史/资源/交付/
        # 产物解析）走 egress；SSE 长流独立池，不挤占控制/业务请求；上传登记走上传池。
        # 未注入时三类调用共用本实例自建自关的一个客户端（直构调用点语义不变）。
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_sec, transport=transport)
        self._stream_client = stream_client or self._client
        self._upload_client = upload_client or self._client
        # 内部服务身份：受信内部历史面（`/internal/webchat/...`）要求携带；缺省取启动设置
        # （与 `ConsoleClient` 同一口径），调用方也可显式注入。
        self._service_token = (
            service_token if service_token is not None else SharedSettings().internal_service_token
        )

    def _url(self, path: str) -> str:
        return f"{self._base_url}{path}"

    async def create_run(
        self,
        request: RunRequest,
        *,
        tenant_id: str,
        trace_id: str = "",
        idempotency_key: str | None = None,
        on_admitted: Callable[[str], Awaitable[None]] | None = None,
        replay_only: bool = False,
        on_sending: Callable[[], None] | None = None,
    ) -> AsyncIterator[SseEvent]:
        headers = build_headers(
            tenant_id, trace_id, idempotency_key=idempotency_key or request.message.id,
            service_token=self._service_token,
        )
        headers["Accept"] = "text/event-stream"
        if replay_only:
            headers["Prefer"] = "replay-only"

        async def trace(name: str, info: dict[str, object]) -> None:
            # Both HTTP/1.1 and HTTP/2 report this after the pool and connection waits.
            if on_sending is not None and name.endswith(".send_request_headers.started"):
                on_sending()

        admitted = False
        try:
            async with self._stream_client.stream(
                "POST", self._url(RUNS_PATH),
                json=request.model_dump(mode="json"), headers=headers, extensions={"trace": trace},
            ) as response:
                decision = await _stream_admission(response)
                admitted = True
                if on_admitted is not None:
                    await on_admitted(str(decision.run_id))
                async for event in iter_sse_events(response.aiter_text()):
                    yield event
        except httpx.HTTPError as exc:
            unsent = isinstance(exc, (httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError))
            if not admitted and not unsent:
                logger.warning("gateway_admission_unknown error=%s", type(exc).__name__)
                raise AdmissionUnknown from exc
            raise _transport_failure(exc, "stream") from exc

    async def open_events(
        self,
        run_id: str,
        *,
        tenant_id: str,
        after_seq: int = 0,
        trace_id: str = "",
    ) -> AsyncIterator[SseEvent]:
        """按已确认 seq 重连既有 Run，与公开订阅共用连接和游标校验。"""
        async with self.open_event_stream(
            run_id, tenant_id=tenant_id, after_seq=after_seq, trace_id=trace_id
        ) as events:
            async for event in events:
                yield event

    @asynccontextmanager
    async def open_event_stream(
        self,
        run_id: UUID | str,
        *,
        tenant_id: str,
        after_seq: int = 0,
        trace_id: str = "",
    ) -> AsyncIterator[AsyncIterator[SseEvent]]:
        """**急切打开**的持久事件流：进入上下文时就完成请求并裁决状态码。

        公开 SSE（API-07）必须在响应头下发**之前**拿到游标分型（`CURSOR_EXPIRED`/`CURSOR_AHEAD`
        是 HTTP 错误封套，不能塞进已开始的流）；因此这里在 `__aenter__` 阶段就完成请求与状态码
        裁决，错误码连同 Owner 的游标窗口数据原样上抛，绝不夹取、不补造窗口字段。
        """
        headers = build_headers(tenant_id, trace_id, service_token=self._service_token)
        headers["Accept"] = "text/event-stream"
        try:
            async with self._stream_client.stream(
                "GET",
                self._url(RUN_EVENTS_PATH.format(run_id=run_id)),
                params={"after_seq": str(max(0, after_seq))},
                headers=headers,
            ) as response:
                if response.status_code >= 400:
                    payload = await decode_error_payload(response)
                    code = nested_or_top_error_code(payload)
                    logger.warning(
                        "gateway_owner_events_error",
                        extra={
                            "status": response.status_code,
                            "content_type": response.headers.get("content-type", ""),
                            "code": code,
                        },
                    )
                    raise AppError(
                        code,
                        data=error_data_from_payload(payload),
                        rendered_message=rendered_message_from_payload(payload),
                    )
                yield iter_sse_events(response.aiter_text())
        except httpx.HTTPError as exc:
            raise _transport_failure(exc, "stream") from exc

    async def create_conversation(
        self,
        agent_id: UUID,
        platform_user_id: UUID,
        *,
        tenant_id: str = "",
        trace_id: str = "",
        idempotency_key: str | None = None,
        channel: ChannelContext,
        client_ref: str | None = None,
    ) -> dict[str, Any]:
        """新建会话（API-08）：渠道身份随会话冻结入口归属并登记当前指针。

        `channel` 必须携带入口 UUID；外线线程由 Runtime 从同一份渠道身份派生，
        调用方不重复计算（消息、`/new`、`/stop` 同一条口径）。`client_ref` 只在调用方
        携带时进入请求体（Owner 端可选字段，旧调用保持原契约）。
        """
        payload: dict[str, Any] = {
            "agent_id": str(agent_id),
            "platform_user_id": str(platform_user_id),
            "channel": channel.model_dump(mode="json"),
        }
        if client_ref is not None:
            payload["client_ref"] = client_ref
        return await self._post_json(
            CONVERSATIONS_PATH, payload, tenant_id, trace_id, idempotency_key=idempotency_key
        )

    async def submit_run(
        self,
        request: RunRequest,
        *,
        tenant_id: str,
        idempotency_key: str,
    ) -> RunAdmission:
        """API-06 只取受理响应头。执行由 Runtime 监督，正文由 API-07 按 Run 另订。"""
        headers = build_headers(
            tenant_id, "", idempotency_key=idempotency_key, service_token=self._service_token
        )
        headers["Prefer"] = "return=minimal"
        try:
            async with self._stream_client.stream(
                "POST",
                self._url(RUNS_PATH),
                json=request.model_dump(mode="json"),
                headers=headers,
            ) as response:
                if response.status_code >= 400:
                    error_payload = await decode_error_payload(response)
                    raise AppError(
                        nested_or_top_error_code(error_payload),
                        rendered_message=rendered_message_from_payload(error_payload),
                    )
                if response.status_code == 202:
                    # 读完空响应，连接才能归还池中复用。
                    await response.aread()
                admission = _admission_from_headers(response.headers)
                if admission is None:
                    # 受理裁决必须完整（Run/会话/状态/阶段）：缺失就是坏封套，显式失败——
                    # 不读首帧兜底、不为一枚 202 再发 get_run（部署同版本，无兼容层）。
                    logger.warning("gateway_admission_header_missing")
                    raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
                return admission
        except httpx.HTTPError as exc:
            raise _transport_failure(exc, "stream") from exc

    async def get_run(self, run_id: UUID, *, tenant_id: str) -> dict[str, Any]:
        """Run 详情（状态 + 持久阶段投影 + 归属）：取消/恢复的归属核验与受理回执共用。"""
        return await self._get_json(RUN_PATH.format(run_id=run_id), tenant_id)

    async def get_run_scope(
        self, run_id: UUID, *, tenant_id: str, user_id: UUID
    ) -> dict[str, Any]:
        """打开公开流的一次归属解析：Run + 会话入口/Agent（**流生命周期**，走 stream 池）。

        `user_id` 必须与 Run 的归属主体一致；会话入口/Agent 由 Owner 从 Run 行的会话导出，
        网关不能拿任意 `conversation_id` 做入口解析。
        """
        return await self._get_json(
            RUN_SCOPE_PATH.format(run_id=run_id),
            tenant_id,
            params={"user_id": str(user_id)},
            client=self._stream_client,
        )

    async def cancel_run(self, run_id: UUID, *, tenant_id: str) -> dict[str, Any]:
        """API-08 精确取消：按原 Run 定位（可重放），不猜"最新 Run"。"""
        return await self._post_json(
            RUN_CANCEL_PATH.format(run_id=run_id), {}, tenant_id, ""
        )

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
    ) -> dict[str, Any]:
        """API-14 入口会话列表（内部受信面；入口显式，跨入口时按 user + Agent 聚合）。"""
        params = {
            "user_id": str(user_id),
            "agent_id": str(agent_id),
            "page": str(page),
        }
        if page_size is not None:
            params["page_size"] = str(page_size)
        if entry_agnostic:
            params["entry_agnostic"] = "true"
        if channel_types:
            params["channel_types"] = ",".join(channel_types)
        return await self._get_internal_json(
            INTERNAL_CONVERSATIONS_PATH.format(entry_id=entry_id), tenant_id, params
        )

    async def get_conversation(
        self,
        conversation_id: UUID,
        *,
        tenant_id: str,
        user_id: UUID,
        agent_ids: tuple[UUID, ...],
    ) -> dict[str, Any]:
        """API-15 会话详情（由 Runtime 在可见来源范围内核属）。"""
        return await self._get_internal_json(
            INTERNAL_CONVERSATION_PATH.format(conversation_id=conversation_id),
            tenant_id,
            _read_scope(user_id, agent_ids),
        )

    async def get_conversation_trajectory(
        self,
        conversation_id: UUID,
        *,
        tenant_id: str,
        user_id: UUID,
        agent_id: UUID,
        entry_id: UUID,
        entry_agnostic: bool = False,
        channel_types: Sequence[str] | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        """API-13 / FX-01 会话级执行轨迹聚合（入口显式；跨入口按 user + Agent）。

        `include_internal=False`（对外默认）：只回安全预览与审核诊断，原始参数/存储键
        仅对持有服务令牌的审计方可见。
        """
        return await self._get_internal_json(
            INTERNAL_TRAJECTORY_PATH.format(conversation_id=conversation_id),
            tenant_id,
            _entry_read_scope(
                user_id,
                agent_id,
                entry_id,
                entry_agnostic=entry_agnostic,
                channel_types=channel_types,
                include_internal=include_internal,
            ),
        )

    async def list_messages(
        self,
        conversation_id: UUID,
        *,
        tenant_id: str,
        user_id: UUID,
        agent_ids: tuple[UUID, ...],
        page: int,
        page_size: int | None,
        through_seq: int | None,
        include_task_results: bool = False,
    ) -> dict[str, Any]:
        """API-09 固定水位分页（首屏冻结、后页沿用；游标语义由 Owner 裁决，跨入口按 user + Agent）。"""
        params = {
            **_read_scope(user_id, agent_ids),
            "page": str(page),
        }
        if page_size is not None:
            params["page_size"] = str(page_size)
        if through_seq is not None:
            params["through_seq"] = str(through_seq)
        if include_task_results:
            params["include_task_results"] = "true"
        return await self._get_internal_json(
            INTERNAL_MESSAGES_PATH.format(conversation_id=conversation_id), tenant_id, params
        )

    async def resolve_conversation_scope(
        self, conversation_id: UUID, *, tenant_id: str, user_id: UUID
    ) -> dict[str, Any]:
        """标记已读等独立操作的归属解析：只带受信主体，入口/Agent 由 Owner 从行导出。"""
        return await self._get_internal_json(
            INTERNAL_SCOPE_PATH.format(conversation_id=conversation_id),
            tenant_id,
            {"user_id": str(user_id)},
        )

    async def delete_conversation(
        self, conversation_id: UUID, *, tenant_id: str, user_id: UUID
    ) -> dict[str, Any]:
        """API-16 会话删除：只带受信主体，归属由 Owner 按 (tenant, user) 核。"""
        return await self._delete_internal_json(
            INTERNAL_CONVERSATION_PATH.format(conversation_id=conversation_id),
            tenant_id,
            {"user_id": str(user_id)},
        )

    async def register_upload(
        self, registration: WebchatUploadRegistration, *, tenant_id: str
    ) -> dict[str, Any]:
        """API-10/API-12 暂存上传登记：共享字节已写好，受信端口只登记权威元信息。

        身份三件套（user/agent/entry）由受验证主体与入口解析填入，浏览器自报字段没有位置；
        响应只回 `upload_id` 与权威元信息（无存储键、无预造制品引用）。
        """
        return await self._post_internal_json(
            INTERNAL_UPLOADS_PATH,
            registration.model_dump(mode="json"),
            tenant_id,
            client=self._upload_client,
        )

    async def resolve_webchat_artifact(
        self,
        artifact_id: UUID,
        *,
        tenant_id: str,
        user_id: UUID,
        conversation_id: UUID,
        checksum: str,
    ) -> dict[str, Any]:
        """API-10 下载/预览的归属解析（TASK-055）：受信主体 + 目标会话 + 版本三件。

        入口/Agent 由 Owner 从**目标会话**行导出；跨租户/他主体/未发布的跨会话产物由 Owner
        判为 404。`checksum` 选择同一产物发布过的那一个版本。
        """
        return await self._get_internal_json(
            INTERNAL_ARTIFACT_PATH.format(artifact_id=artifact_id),
            tenant_id,
            {
                "user_id": str(user_id),
                "conversation_id": str(conversation_id),
                "checksum": checksum,
            },
        )

    async def resolve_task_artifact_version(
        self,
        artifact_id: UUID,
        *,
        tenant_id: str,
        user_id: UUID,
        agent_ids: tuple[UUID, ...],
        version: str,
        checksum: str,
    ) -> dict[str, Any]:
        """API-25 的 Owner 侧（TASK-008）：解析任务产物的**指定**不可变版本，不要求会话。

        归属由 Runtime 从 `artifact.task_id → task_execution` 复核（tenant/actor/agent）；
        版本或校验值不匹配是 `ARTIFACT_VERSION_CONFLICT`，拿不到是 `TASK_ARTIFACT_NOT_FOUND`
        ——网关原样上抛，绝不退化成"给最新版"。
        """
        return await self._get_internal_json(
            TASK_ARTIFACT_VERSION_PATH.format(artifact_id=artifact_id, version=version),
            tenant_id,
            {"user_id": str(user_id), **agent_scope_query(agent_ids), "checksum": checksum},
        )

    async def list_notifications(
        self,
        user_id: UUID,
        *,
        tenant_id: str,
        after_seq: int,
        page: int,
        page_size: int | None,
    ) -> dict[str, Any]:
        """API-11 增量读取（TASK-070）：主体由已验证 CHAT 身份显式携带，游标原样交 Owner 裁决。

        `CURSOR_AHEAD` 连同 Owner 的真实 feed 水位原样上抛（不静默夹取成空页）；页大小缺省时
        由 Owner 从平台设置派生，网关不硬编码第二份默认。
        """
        params = {
            "user_id": str(user_id),
            "after_seq": str(after_seq),
            "page": str(page),
        }
        if page_size is not None:
            params["page_size"] = str(page_size)
        return await self._get_internal_json(
            INTERNAL_NOTIFICATIONS_PATH, tenant_id, params, with_error_data=True
        )

    async def mark_notification_read(
        self, notification_id: UUID, *, tenant_id: str, user_id: UUID
    ) -> dict[str, Any]:
        """API-11 显式已读（TASK-070）：幂等；只标记明确读过且属于受信主体的行（他主体 404）。"""
        return await self._post_internal_json(
            INTERNAL_NOTIFICATION_READ_PATH.format(notification_id=notification_id),
            {},
            tenant_id,
            params={"user_id": str(user_id)},
        )

    async def mark_conversation_read(
        self, conversation_id: UUID, through_seq: int, *, tenant_id: str, user_id: UUID
    ) -> dict[str, Any]:
        """会话级已读：把 ≤ `through_seq` 的通知标记为已读（BFF 清红点）。

        通知中心本身只挂在 WebChat 面，但 MsswWeb 面同样返回 `has_unread`；没有这条路径，
        红点只增不减。水位合法性（不超前于最新 seq）由 Owner 判定，这里只做转发与归属。
        """
        return await self._post_internal_json(
            INTERNAL_CONVERSATION_READ_PATH.format(conversation_id=conversation_id),
            {"notification_through_seq": through_seq},
            tenant_id,
            params={"user_id": str(user_id)},
        )

    async def _get_json(
        self,
        path: str,
        tenant_id: str,
        *,
        params: dict[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        headers = build_headers(tenant_id, "", service_token=self._service_token)
        pool: GatewayPool = "stream" if client is self._stream_client else "egress"
        try:
            response = await (client or self._client).get(
                self._url(path), params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            raise _transport_failure(exc, pool) from exc
        body = decode_json_or_none(response)
        if response.status_code >= 400:
            code = nested_or_top_error_code(body)
            logger.warning(
                "gateway_owner_http_error",
                extra={"path": path, "status": response.status_code, "code": code},
            )
            raise AppError(code, rendered_message=rendered_message_from_payload(body))
        return require_data_dict(body)

    async def _get_internal_json(
        self,
        path: str,
        tenant_id: str,
        params: dict[str, str],
        *,
        with_error_data: bool = False,
    ) -> dict[str, Any]:
        """受信内部面：服务身份 + 部署租户（与 Console 内部端点同一门控口径）。

        `with_error_data`：游标类错误（`CURSOR_AHEAD` 等）必须携带 Owner 的真实窗口/水位数据
        原样上抛（公开面据此显式返回，不补造、不夹取）；普通读取错误不带数据。
        """
        headers = build_headers(tenant_id, "", service_token=self._service_token)
        try:
            response = await self._client.get(
                self._url(path), params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            raise _transport_failure(exc, "egress") from exc
        body = decode_json_or_none(response)
        if response.status_code >= 400:
            data = error_data_from_payload(body) if with_error_data else None
            raise AppError(
                nested_or_top_error_code(body),
                data=data,
                rendered_message=rendered_message_from_payload(body),
            )
        return require_data_dict(body)

    async def _delete_internal_json(
        self, path: str, tenant_id: str, params: dict[str, str]
    ) -> dict[str, Any]:
        """受信内部面删除调用：与读取面同一门控（服务身份 + 部署租户）。"""
        headers = build_headers(tenant_id, "", service_token=self._service_token)
        try:
            response = await self._client.delete(self._url(path), params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise _transport_failure(exc, "egress") from exc
        body = decode_json_or_none(response)
        if response.status_code >= 400:
            code = nested_or_top_error_code(body)
            logger.warning(
                "gateway_runtime_http_error",
                extra={"path": path, "status": response.status_code, "code": code},
            )
            raise AppError(code, rendered_message=rendered_message_from_payload(body))
        return require_data_dict(body)

    async def _post_internal_json(
        self,
        path: str,
        payload: dict[str, Any],
        tenant_id: str,
        *,
        client: httpx.AsyncClient | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """受信内部面写调用：与读取面同一门控（服务身份 + 部署租户）。"""
        headers = build_headers(tenant_id, "", service_token=self._service_token)
        try:
            response = await (client or self._client).post(
                self._url(path), json=payload, params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            raise _transport_failure(exc, "egress") from exc
        body = decode_json_or_none(response)
        if response.status_code >= 400:
            raise AppError(
                nested_or_top_error_code(body),
                rendered_message=rendered_message_from_payload(body),
            )
        return require_data_dict(body)

    async def cancel_active(
        self,
        agent_id: UUID,
        platform_user_id: UUID,
        *,
        tenant_id: str = "",
        trace_id: str = "",
        source: CancelSource,
        command: StopCommand,
    ) -> dict[str, Any]:
        payload = {
            "agent_id": str(agent_id),
            "platform_user_id": str(platform_user_id),
            "source": source.model_dump(mode="json"),
            "command": command.model_dump(mode="json"),
        }
        return await self._post_json(
            CANCEL_ACTIVE_PATH, payload, tenant_id, trace_id, idempotency_key=command.key(tenant_id)
        )

    async def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        tenant_id: str,
        trace_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = build_headers(
            tenant_id, trace_id, idempotency_key=idempotency_key, service_token=self._service_token
        )
        try:
            response = await self._client.post(self._url(path), json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise _transport_failure(exc, "egress") from exc
        if path == CANCEL_ACTIVE_PATH and response.status_code == 204:
            raise AdmissionUnknown
        body = decode_json_or_none(response)
        if response.status_code >= 400:
            raise AppError(
                nested_or_top_error_code(body),
                rendered_message=rendered_message_from_payload(body),
            )
        return require_data_dict(body)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
