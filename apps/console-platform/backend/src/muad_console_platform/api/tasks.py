"""API-24：Console Task 列表/详情与取消。

Console Platform 只做认证/租户过滤（租户取自登录账号）并转调 Worker Admin API，不直连 task schema；
时刻统一换成带 offset 的展示格式，快照压成白名单摘要（`application/task_view.py`）。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from muad_api import ApiResponse, ok
from muad_api.context import current_locale, current_trace_id
from muad_contracts import TaskStatus, TriggerType
from sqlalchemy.ext.asyncio import AsyncSession

from ..application import task_view
from ..application.entity_name_service import EntityNameService
from ..application.execution_export_service import ExecutionExportService
from ..infrastructure.db import get_session
from .deps import AccountTenantId as TenantId
from .deps import AdminAccount, WorkerClient
from .execution_export import execution_export_response

router = APIRouter(prefix="/api/v1/tasks", tags=["tasks"])

Session = Annotated[AsyncSession, Depends(get_session)]


@router.get("")
async def list_tasks(
    request: Request,
    tenant_id: TenantId,
    worker: WorkerClient,
    session: Session,
    status: Annotated[TaskStatus | None, Query()] = None,
    trigger_type: Annotated[TriggerType | None, Query()] = None,
    agent_id: Annotated[uuid.UUID | None, Query()] = None,
    actor_user_id: Annotated[uuid.UUID | None, Query()] = None,
    skill_id: Annotated[uuid.UUID | None, Query()] = None,
    schedule_id: Annotated[uuid.UUID | None, Query()] = None,
    keyword: Annotated[str | None, Query(max_length=64)] = None,
    start_time: Annotated[datetime | None, Query()] = None,
    end_time: Annotated[datetime | None, Query()] = None,
    deadline_from: Annotated[datetime | None, Query()] = None,
    deadline_to: Annotated[datetime | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ApiResponse[Any]:
    data = await worker.list_tasks(
        tenant_id=tenant_id,
        trace_id=current_trace_id(),
        status=status,
        trigger_type=trigger_type,
        agent_id=agent_id,
        actor_user_id=actor_user_id,
        skill_id=skill_id,
        schedule_id=schedule_id,
        keyword=keyword,
        start_time=start_time,
        end_time=end_time,
        deadline_from=deadline_from,
        deadline_to=deadline_to,
        page=page,
        page_size=page_size,
    )
    data = {
        **data,
        "items": [task_view.task_item(item) for item in data.get("items") or []],
    }
    data = await EntityNameService(session).enrich(tenant_id, data)
    return ok(request.app.state.message_catalog, data)


@router.get("/{task_id}/export")
async def export_task(
    task_id: uuid.UUID,
    tenant_id: TenantId,
    _account: AdminAccount,
    session: Session,
    export_format: str = Query(default="zip", alias="format"),
) -> Response:
    result = await ExecutionExportService(session).export_task(
        tenant_id, task_id, export_format, locale=current_locale()
    )
    return execution_export_response(result)


@router.get("/{task_id}")
async def get_task(
    task_id: uuid.UUID,
    request: Request,
    tenant_id: TenantId,
    worker: WorkerClient,
    session: Session,
    include_names: bool = True,
) -> ApiResponse[Any]:
    data = await worker.get_task(tenant_id=tenant_id, task_id=task_id, trace_id=current_trace_id())
    detail = task_view.task_detail(data)
    if include_names:
        await EntityNameService(session).enrich_task(tenant_id, detail)
    return ok(request.app.state.message_catalog, detail)


@router.post("/{task_id}/cancel")
async def cancel_task(
    task_id: uuid.UUID,
    request: Request,
    tenant_id: TenantId,
    worker: WorkerClient,
) -> ApiResponse[Any]:
    data = await worker.cancel_task(tenant_id=tenant_id, task_id=task_id, trace_id=current_trace_id())
    return ok(request.app.state.message_catalog, data)
