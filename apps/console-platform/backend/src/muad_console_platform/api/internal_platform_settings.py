"""API-06 内部取设置快照（design §3.4；TASK-004）。

内部端点无用户会话：租户由调用方（Runtime/Worker/Gateway，已过服务身份门控）以
`X-Tenant-Id` 声明（`HeaderTenantId`），与 `resolve-definition` 同一条通道与鉴权。

**失败即失败**：读不到就抛错（统一错误码 500），绝不返回"最后一次已知值"（RULE-06），
并记 `platform_settings_fetch_total{caller=..., result="failed"}`。
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request
from muad_api import ApiResponse, inc_counter, ok
from muad_api.platform_settings import PLATFORM_SETTINGS_FETCH_METRIC
from muad_logging import get_logger
from sqlalchemy.ext.asyncio import AsyncSession

from ..application.platform_settings_service import PlatformSettingsService
from ..application.runtime_credentials import require_service_identity
from ..infrastructure.db import get_session
from .deps import HeaderTenantId, service_token

logger = get_logger(__name__)

TenantId = HeaderTenantId
Session = Annotated[AsyncSession, Depends(get_session)]

#: 允许的调用方标识；缺省按当前唯一消费方 Runtime 计。
CALLERS = frozenset({"runtime", "worker", "gateway"})

router = APIRouter(prefix="/internal/v1", tags=["internal-platform-settings"])


def _caller(value: str | None) -> str:
    return value if value in CALLERS else "runtime"


def _record(caller: str, result: str) -> None:
    inc_counter(PLATFORM_SETTINGS_FETCH_METRIC, 1, {"caller": caller, "result": result})


@router.get("/platform-settings")
async def internal_platform_settings(
    request: Request,
    tenant_id: TenantId,
    session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
    x_caller_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    require_service_identity(x_internal_service, service_token(request))
    caller = _caller(x_caller_service)
    try:
        snapshot = await PlatformSettingsService(session).read_current(tenant_id)
    except Exception:
        _record(caller, "failed")
        logger.warning("platform_settings_fetch_failed caller=%s", caller)
        raise
    _record(caller, "ok")
    data = {"revision": snapshot.revision, "settings": asdict(snapshot.settings)}
    return ok(request.app.state.message_catalog, data)


@router.get("/egress-policy")
async def internal_egress_policy(
    request: Request, tenant_id: TenantId, session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    from ..application.egress_policy import current_egress_policy

    require_service_identity(x_internal_service, service_token(request))
    policy = await current_egress_policy(session, tenant_id)
    return ok(request.app.state.message_catalog, policy.model_dump(mode="json"))


@router.get("/platform-trace-base-urls")
async def internal_platform_trace_base_urls(
    request: Request, tenant_id: TenantId, session: Session,
    x_internal_service: Annotated[str | None, Header()] = None,
) -> ApiResponse[Any]:
    from ..application.egress_policy import platform_trace_base_urls

    require_service_identity(x_internal_service, service_token(request))
    urls = await platform_trace_base_urls(session, tenant_id)
    return ok(request.app.state.message_catalog, {"base_urls": list(urls)})
