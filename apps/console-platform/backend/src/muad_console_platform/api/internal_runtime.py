import asyncio
import uuid
from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from muad_api import ApiResponse, AppError, inc_counter, ok
from muad_api.context import current_locale
from muad_api.error_codes import ErrorCode
from muad_api.platform_settings import PLATFORM_SETTINGS_FETCH_METRIC
from muad_contracts import (
    AdmissionMaterialsRequest,
    ResolveCredentialsRequest,
    ResolveDefinitionRequest,
    ResolveMcpCredentialsRequest,
    ResolveModelRequest,
    RuntimeExecutionRef,
    ScheduleAdmissionRequest,
)
from muad_contracts.attachments import XLSX_MEDIA_TYPE
from sqlalchemy.ext.asyncio import AsyncSession

from ..application.execution_export_service import ExecutionExportService
from ..application.overview_query_service import OverviewQueryService
from ..application.platform_settings_service import PlatformSettingsService
from ..application.resolve_egress_service import list_platforms, resolve_egress_access
from ..application.resolve_service import ResolveService, ScheduleResolveService
from ..application.runtime_credentials import (
    require_service_identity,
    resolve_mcp_credentials,
    resolve_runtime_credentials,
)
from ..application.usage_export import ROW_LIMIT, export_window, make_usage_workbook
from ..infrastructure.db import get_session
from ..infrastructure.repositories.usage_query import export_rows
from ..metrics import (
    RESOLVE_DEFINITION_METRIC,
    count_outcome,
)
from .deps import HeaderTenantId, service_token
from .execution_export import execution_export_response

# 内部端点无用户会话，租户由调用方（Runtime/Worker，已有服务身份门控）显式声明。
TenantId = HeaderTenantId
Session = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix="/internal/runtime", tags=["internal-runtime"])


@router.get("/usage/export")
async def export_usage_internal(
    request: Request,
    tenant_id: TenantId,
    session: Session,
    start: Annotated[str, Query(min_length=10, max_length=40)],
    end: Annotated[str, Query(min_length=10, max_length=40)],
    timezone: Annotated[str, Query(max_length=64)] = "",
    x_internal_service: Annotated[str | None, Header()] = None,
) -> Response:
    require_service_identity(x_internal_service, service_token(request))
    zone = timezone or await OverviewQueryService(session, tenant_id=tenant_id)._display_timezone()
    since, until = export_window(start, end, zone)
    rows = await export_rows(
        session,
        {"tenant": tenant_id, "since": since, "until": until, "zone": zone,
         "agent": "", "status": "", "user_keyword": "", "agent_keyword": "", "q": ""},
        ROW_LIMIT + 1,
    )
    if len(rows) > ROW_LIMIT:
        raise AppError(ErrorCode.ATTACHMENT_TOO_LARGE)
    content = await asyncio.to_thread(make_usage_workbook, rows, since, until, zone)
    return Response(content, media_type=XLSX_MEDIA_TYPE, headers={"Cache-Control": "no-store"})


@router.post("/resolve-definition")
async def resolve_definition(
    payload: ResolveDefinitionRequest,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    """仅受信 Runtime/Worker 可调用：响应含模型明文 `api_key`，故与 API-08/09 同门控。"""
    require_service_identity(x_internal_service, service_token(request))
    with count_outcome(RESOLVE_DEFINITION_METRIC):
        resolved = await ResolveService(session).resolve_definition(tenant_id, payload)
    return ok(request.app.state.message_catalog, resolved.model_dump(mode="json"))


@router.post("/admission-materials")
async def admission_materials(
    payload: AdmissionMaterialsRequest,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    """受理边界一次取齐：定义 + 平台设置快照 + 当前认证值（API-06/API-09 合并）。

    与三个单点端点**同一实现**，只是合成一次请求：单 Console 进程时每个内部请求的固定
    开销（DB 会话、路由与响应校验）会按次数线性叠加到受理延迟上（800 并发实测每请求
    ~3.8ms）。响应含模型明文 `api_key`，与 API-08/09 同门控。
    """
    require_service_identity(x_internal_service, service_token(request))
    with count_outcome(RESOLVE_DEFINITION_METRIC):
        resolved, selected = await ResolveService(session).resolve_admission(
            tenant_id,
            ResolveDefinitionRequest(
                agent_id=payload.agent_id,
                actor_user_id=payload.actor_user_id,
                channel=payload.channel,
            ),
        )
    try:
        snapshot = await PlatformSettingsService(session).read_current(tenant_id)
    except Exception:
        inc_counter(PLATFORM_SETTINGS_FETCH_METRIC, 1, {"caller": "runtime", "result": "failed"})
        raise
    inc_counter(PLATFORM_SETTINGS_FETCH_METRIC, 1, {"caller": "runtime", "result": "ok"})
    credentials = await resolve_runtime_credentials(
        session,
        tenant_id,
        ResolveCredentialsRequest(
            execution_ref=RuntimeExecutionRef(id=payload.execution_id),
            actor_user_id=payload.actor_user_id,
            model_id=resolved.model.id,
            mcp_server_ids=[server.mcp_server_id for server in resolved.mcp_servers],
        ),
        selected=selected,
    )
    data = {
        "definition": resolved.model_dump(mode="json"),
        "settings_revision": snapshot.revision,
        "settings": asdict(snapshot.settings),
        "credentials": credentials,
    }
    return ok(request.app.state.message_catalog, data)


@router.post("/schedule-admission-materials")
async def schedule_admission_materials(
    payload: ScheduleAdmissionRequest,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    """每次 Fire 的受理材料：按模式取齐 Snapshot v4 依赖范围内的完整非密钥材料。

    只读且无副作用（不执行 Skill、不调用模型、不联网）。响应不含任何密钥明文：
    凭据只留 deployment/credential 引用，实际认证值在恢复时按 API-09 解析。
    """
    require_service_identity(x_internal_service, service_token(request))
    materials = await ScheduleResolveService(session).resolve(tenant_id, payload)
    return ok(request.app.state.message_catalog, materials.model_dump(mode="json"))


@router.post("/resolve-model")
async def resolve_model(
    payload: ResolveModelRequest,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    """按既有模型定义的主键解析单个模型（摘要模型）。

    响应含模型明文 `api_key`，故与 `resolve-definition` / API-09 同门控。摘要模型是 Run 快照
    的一部分（ADR-06），因此必须由 Runtime 在 Run 创建边界取一次、冻进去。
    """
    require_service_identity(x_internal_service, service_token(request))
    resolved = await ResolveService(session).resolve_model(tenant_id, payload)
    return ok(request.app.state.message_catalog, resolved.model_dump(mode="json"))


@router.post("/resolve-credentials")
async def resolve_credentials(
    payload: ResolveCredentialsRequest,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    """API-09：仅受信 Runtime 可调用；按冻结的成员/凭据引用读取当前认证值。"""
    require_service_identity(x_internal_service, service_token(request))
    data = await resolve_runtime_credentials(session, tenant_id, payload)
    return ok(request.app.state.message_catalog, data)


@router.post("/resolve-mcp-credentials")
async def resolve_mcp_credentials_endpoint(
    payload: ResolveMcpCredentialsRequest,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    """仅解析 MCP server 认证值，无需模型身份（SKILL/BATCH 审核官取钥；与 resolve-credentials 正交）。"""
    require_service_identity(x_internal_service, service_token(request))
    data = await resolve_mcp_credentials(session, tenant_id, payload.mcp_server_ids)
    return ok(request.app.state.message_catalog, data)


@router.post("/resolve-egress-access")
async def resolve_egress(
    payload: dict[str, Any],
    request: Request,
    tenant_id: TenantId,
    session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    """API-08：Egress Boundary 的平台解析、凭据选择与策略判定。"""
    require_service_identity(x_internal_service, service_token(request))
    data = await resolve_egress_access(session, tenant_id, payload)
    return ok(request.app.state.message_catalog, data)


@router.post("/list-platforms")
async def list_runtime_platforms(
    payload: dict[str, Any],
    request: Request,
    tenant_id: TenantId,
    session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    """Safe execution-scoped platform catalog; credentials are resolved only on get-state."""
    require_service_identity(x_internal_service, service_token(request))
    actor_user_id = payload.get("actor_user_id")
    if not actor_user_id:
        from muad_api import AppError
        from muad_api.error_codes import ErrorCode
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    data = await list_platforms(session, tenant_id, str(actor_user_id))
    return ok(request.app.state.message_catalog, data)


@router.get("/runs/{run_id}/export")
async def export_run_internal(
    run_id: uuid.UUID,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    export_format: str = Query(default="zip", alias="format"),
    x_internal_service: Annotated[str | None, Header()] = None,
) -> Response:
    """Runtime-only Run export; tenant comes from the trusted header, not a session."""
    require_service_identity(x_internal_service, service_token(request))
    result = await ExecutionExportService(session).export_run(
        tenant_id, run_id, export_format, locale=current_locale()
    )
    return execution_export_response(result)


@router.get("/tasks/{task_id}/export")
async def export_task_internal(
    task_id: uuid.UUID,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    export_format: str = Query(default="zip", alias="format"),
    x_internal_service: Annotated[str | None, Header()] = None,
) -> Response:
    """Runtime-only Task execution export; no Console admin session is required."""
    require_service_identity(x_internal_service, service_token(request))
    result = await ExecutionExportService(session).export_task(
        tenant_id, task_id, export_format, locale=current_locale()
    )
    return execution_export_response(result)
