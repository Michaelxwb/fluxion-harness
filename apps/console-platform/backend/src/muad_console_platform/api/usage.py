from datetime import datetime, time, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Request
from muad_api import ApiResponse, AppError, ok
from muad_api.error_codes import ErrorCode
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..application.overview_query_service import OverviewQueryService
from ..application.usage_summary import summarize
from ..infrastructure.db import get_session
from ..infrastructure.repositories.usage_query import BOUNDS, buckets, usage_results
from .deps import AccountTenantId

router = APIRouter(prefix="/api/v1/usage", tags=["usage"])
Session = Annotated[AsyncSession, Depends(get_session)]


class Filters(BaseModel):
    days: int = Field(7, ge=1)
    start: str = ""
    end: str = ""
    q: str = Field("", max_length=128)
    user_keyword: str = Field("", max_length=128)
    agent_keyword: str = Field("", max_length=128)
    agent: str = Field("", max_length=64)
    status: str = Field("", max_length=32)
    band: int = Field(-1, ge=-1, lt=len(BOUNDS))
    slot: str = Field("", max_length=13)


async def parameters(session: AsyncSession, tenant: str, filters: Filters) -> dict[str, object]:
    service = OverviewQueryService(session, tenant_id=tenant)
    zone = ZoneInfo(await service._display_timezone())
    today = datetime.now(zone).date()
    try:
        end = datetime.strptime(filters.end, "%Y-%m-%d").date() if filters.end else today
        start = (
            datetime.strptime(filters.start, "%Y-%m-%d").date()
            if filters.start
            else end - timedelta(days=filters.days - 1)
        )
        if end < start:
            raise ValueError("usage window")
        if filters.slot:
            datetime.strptime(filters.slot, "%Y-%m-%d %H")
        until = datetime.combine(end + timedelta(days=1), time.min, zone)
    except (ValueError, OverflowError) as error:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from error
    return dict(
        filters.model_dump(),
        tenant=tenant,
        q=filters.q.strip(),
        user_keyword=filters.user_keyword.strip(),
        agent_keyword=filters.agent_keyword.strip(),
        zone=zone.key,
        since=datetime.combine(start, time.min, zone),
        until=until,
    )


@router.get("/results")
async def results(
    request: Request,
    tenant: AccountTenantId,
    session: Session,
    filters: Annotated[Filters, Depends()],
    dimension: Literal["run", "user", "agent", "skill"] = "run",
    group: Literal["", "user", "agent", "skill"] = "",
    group_id: str = Query("", max_length=64),
    page: int = Query(1, ge=1, le=2147483647),
    page_size: int = Query(50, ge=1, le=100),
) -> ApiResponse[dict[str, object]]:
    if bool(group) != bool(group_id) or (group and dimension != "run"):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    params = await parameters(session, tenant, filters)
    data = await usage_results(session, dict(params, group_id=group_id), dimension, group, page, page_size)
    return ok(request.app.state.message_catalog, data)


@router.get("/summary")
async def summary(
    request: Request,
    tenant: AccountTenantId,
    session: Session,
    filters: Annotated[Filters, Depends()],
) -> ApiResponse[dict[str, object]]:
    params = await parameters(session, tenant, filters)
    return ok(request.app.state.message_catalog, summarize(await buckets(session, params), params))
