"""Project a frozen route without exposing external identity fields."""

from uuid import UUID

from muad_contracts import DeliveryRouteInput
from muad_contracts.scheduling import ScheduleDestination
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def destination_for(
    session: AsyncSession, tenant_id: str, owner: UUID, agent: UUID,
    route: DeliveryRouteInput | None, *, current: bool = False,
) -> ScheduleDestination:
    if route is None:
        return ScheduleDestination(kind="NONE")
    if current:
        return ScheduleDestination(kind="CURRENT_IM", channel=route.channel)
    if not route.external_conversation_id and await is_bound(session, tenant_id, owner, agent, route):
        return ScheduleDestination(kind="BOUND_IM", channel=route.channel)
    return ScheduleDestination(kind="OTHER", channel=route.channel)


async def is_bound(
    session: AsyncSession, tenant_id: str, owner: UUID, agent: UUID, route: DeliveryRouteInput,
    *, lock: bool = False,
) -> bool:
    statement = """
        SELECT 1 FROM control.channel_identity i
        JOIN control.bot_account b ON b.id=i.bot_account_id AND b.tenant_id=i.tenant_id
        WHERE i.tenant_id=:tenant AND i.platform_user_id=:owner AND b.agent_id=:agent
          AND b.bot_id=:bot AND b.channel=i.channel AND i.channel=:channel
          AND i.external_user_id=:recipient AND b.enabled AND NOT b.is_deleted AND NOT i.is_deleted
        LIMIT 1
    """
    if lock:
        statement += " FOR SHARE OF i, b"
    return bool(await session.scalar(text(statement), {
        "tenant": tenant_id, "owner": owner, "agent": agent, "bot": route.bot_id,
        "channel": route.channel, "recipient": route.external_user_id,
    }))
