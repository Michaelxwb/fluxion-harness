"""消息级投递受理端点（design §3.4/§4.6）：Worker 把 `task.message_outbox` 交给 Runtime。

只对受信服务身份开放；租户随请求体与 `X-Tenant-Id` 一致。请求是同租户有界批次：外层
`{tenant_id, items}`，每个 item 是一条已冻结的消息事实。端点只做边界校验与幂等入队，
真实发送仍由 `MessageDeliveryPump` 按租约完成——outbox 是**受理**回执，不是送达回执。

非法外层、空批、重复三元组、条数或 UTF-8 字节超限都在这里整批拒绝，绝不截断。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from muad_api import ApiResponse, AppError, ok
from muad_api.error_codes import ErrorCode
from muad_api.security import require_internal_service
from muad_common import SharedSettings
from muad_contracts import MessageDeliveryEnqueueBatchRequest
from muad_contracts.canonical import canonical_json

from ..application.message_delivery_registration import (
    enqueue_task_message_delivery_batch,
)
from .deps import SessionDep, TenantDep

router = APIRouter(
    prefix="/internal/message-deliveries",
    tags=["message-deliveries"],
    dependencies=[Depends(require_internal_service)],
)


@router.post("")
async def enqueue_message_deliveries(
    body: MessageDeliveryEnqueueBatchRequest,
    request: Request,
    tenant_id: TenantDep,
    session: SessionDep,
) -> ApiResponse[Any]:
    """受理同租户一批消息：按三元组逐项返回受理/重放/拒绝。"""
    settings = getattr(request.app.state, "settings", None) or SharedSettings()
    if len(body.items) > settings.delivery_batch_size:
        raise AppError(
            ErrorCode.COMMON_VALIDATION_ERROR,
            data={"reason": "DELIVERY_BATCH_TOO_LARGE"},
        )
    encoded = canonical_json(body.model_dump(mode="json")).encode("utf-8")
    if len(encoded) > settings.delivery_batch_max_bytes:
        raise AppError(
            ErrorCode.COMMON_VALIDATION_ERROR,
            data={"reason": "DELIVERY_BATCH_TOO_MANY_BYTES"},
        )
    receipt = await enqueue_task_message_delivery_batch(
        session, tenant_id=tenant_id, request=body
    )
    await session.commit()
    return ok(request.app.state.message_catalog, receipt.model_dump(mode="json"))
