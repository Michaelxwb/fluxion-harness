from __future__ import annotations

import hashlib
import uuid
from typing import Any

from muad_contracts import ChannelName, DeliveryRouteInput, canonical_json
from muad_contracts.enums import OUTBOUND_CHANNELS
from sqlalchemy import false, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.task import DeliveryRoute

ROUTE_HASH_PREFIX = "sha256:"
#: WEBCHAT 稳定入口的通道名（TASK-068）：worker 侧唯一的通道判别来源——网页"送达"是进
#: Runtime 的持久用户收件箱，企微仍走 Gateway 出站（design §3.5 可靠性、§3.6 后台会话活动）。
WEBCHAT_CHANNEL: ChannelName = "WEBCHAT"


def canonical_route_tuple(
    tenant_id: str, platform_user_id: uuid.UUID, route: DeliveryRouteInput
) -> str:
    return canonical_json(
        {
            "tenant_id": tenant_id,
            "platform_user_id": str(platform_user_id),
            "channel": route.channel,
            "bot_id": route.bot_id,
            "external_user_id": route.external_user_id,
            "external_conversation_id": route.external_conversation_id,
        }
    )


def compute_route_hash(
    tenant_id: str, platform_user_id: uuid.UUID, route: DeliveryRouteInput
) -> str:
    digest = hashlib.sha256(
        canonical_route_tuple(tenant_id, platform_user_id, route).encode("utf-8")
    ).hexdigest()
    return f"{ROUTE_HASH_PREFIX}{digest}"


async def upsert_delivery_route(
    session: AsyncSession,
    *,
    tenant_id: str,
    platform_user_id: uuid.UUID,
    route: DeliveryRouteInput,
) -> uuid.UUID:
    digest = compute_route_hash(tenant_id, platform_user_id, route)
    statement = (
        pg_insert(DeliveryRoute)
        .values(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            channel=route.channel,
            bot_id=route.bot_id,
            platform_user_id=platform_user_id,
            external_user_id=route.external_user_id,
            external_conversation_id=route.external_conversation_id,
            route_json=_route_json(route),
            route_hash=digest,
            status="ACTIVE",
        )
        .on_conflict_do_nothing(
            index_elements=[DeliveryRoute.route_hash],
            index_where=DeliveryRoute.is_deleted == false(),
        )
        .returning(DeliveryRoute.id)
    )
    inserted_id = (await session.execute(statement)).scalar_one_or_none()
    if inserted_id is not None:
        return inserted_id
    existing = await session.execute(
        select(DeliveryRoute.id).where(
            DeliveryRoute.route_hash == digest,
            DeliveryRoute.is_deleted.is_(False),
        )
    )
    route_id = existing.scalar_one()
    active = await session.scalar(select(DeliveryRoute.status).where(
        DeliveryRoute.id == route_id, DeliveryRoute.tenant_id == tenant_id,
        DeliveryRoute.platform_user_id == platform_user_id,
    ).with_for_update())
    if active != "ACTIVE":
        from muad_api import AppError
        from muad_api.error_codes import ErrorCode

        raise AppError(ErrorCode.SCHEDULE_DELIVERY_UNSUPPORTED)
    return route_id


def _route_json(route: DeliveryRouteInput) -> dict[str, Any]:
    return route.model_dump(mode="json")


async def list_active_delivery_routes(
    session: AsyncSession,
    *,
    tenant_id: str,
    platform_user_id: uuid.UUID,
) -> list[DeliveryRoute]:
    """当前用户的有效出站路由；只返回安全投影，调用方不得据此读取外部会话 ID。"""
    rows = await session.scalars(
        select(DeliveryRoute)
        .where(
            DeliveryRoute.tenant_id == tenant_id,
            DeliveryRoute.platform_user_id == platform_user_id,
            DeliveryRoute.status == "ACTIVE",
            DeliveryRoute.is_deleted.is_(False),
            DeliveryRoute.channel.in_(sorted(OUTBOUND_CHANNELS)),
        )
        .order_by(DeliveryRoute.create_time.desc(), DeliveryRoute.id)
    )
    return list(rows)
