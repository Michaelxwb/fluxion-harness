"""API-30 Console 管理员入口：UNKNOWN 管理结算（鉴权/租户/参数校验→授权审计→Runtime→结果审计）。

路由挂在 `api/router.py` 的 admin 组（`require_admin` + `require_csrf`）；租户取自登录账号，
不信任请求头 `X-Tenant-Id`。无 UI 新页面、无后台队列。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from muad_api import ApiResponse, AppError, ok
from muad_api.error_codes import ErrorCode
from muad_contracts.model_control import ModelControlAdminSettlement
from muad_logging import get_logger
from sqlalchemy.ext.asyncio import AsyncSession

from ..application.audit_service import AuditActor
from ..application.model_control_admin_service import (
    ModelControlAdminService,
    RuntimeModelControlAdminClient,
)
from ..infrastructure.db import get_session
from .deps import (
    AccountTenantId,
    AdminAccount,
    SettingsDep,
    get_source_ip,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/model-control", tags=["model-control"])

Session = Annotated[AsyncSession, Depends(get_session)]


async def get_model_control_admin_client(
    request: Request, settings: SettingsDep
) -> AsyncIterator[RuntimeModelControlAdminClient]:
    injected = getattr(request.app.state, "model_control_admin_client", None)
    if injected is not None:
        yield injected
        return
    if not settings.agent_runtime_url or not settings.internal_service_token:
        logger.warning("model_control_admin_client_unconfigured")
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    client = RuntimeModelControlAdminClient(
        settings.agent_runtime_url, service_token=settings.internal_service_token
    )
    try:
        yield client
    finally:
        await client.aclose()


RuntimeClientDep = Annotated[
    RuntimeModelControlAdminClient, Depends(get_model_control_admin_client)
]


@router.post("/unknown/{call_attempt_id}/settle")
async def settle_unknown_admin(
    call_attempt_id: uuid.UUID,
    body: ModelControlAdminSettlement,
    request: Request,
    account: AdminAccount,
    tenant_id: AccountTenantId,
    session: Session,
    runtime: RuntimeClientDep,
) -> ApiResponse[Any]:
    actor = AuditActor(account_id=account.id, source_ip=get_source_ip(request))
    result = await ModelControlAdminService(session, runtime).settle_unknown(
        tenant_id=tenant_id,
        actor=actor,
        call_attempt_id=call_attempt_id,
        body=body,
    )
    return ok(request.app.state.message_catalog, result.model_dump(mode="json"))


__all__ = ["get_model_control_admin_client", "router"]
