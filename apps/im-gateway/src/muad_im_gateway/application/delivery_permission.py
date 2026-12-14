"""Delivery-time receiver and Agent re-authorization.

Kept independent of the deleted active-delivery path: `/internal/deliveries` still needs
to re-check the original entry before any outbound send.
"""

from __future__ import annotations

from uuid import UUID

from muad_api import AppError
from muad_contracts import ChannelResolveRequest, ChannelResolveResponse, DeliveryRouteInput
from muad_logging import get_logger

from .console_client import ConsoleClientPort

logger = get_logger(__name__)


class ConsoleDeliveryPermission:
    """按**原入口**复核接收者与 Agent：解析不到、未授权或身份已变一律不放行。"""

    def __init__(self, console: ConsoleClientPort) -> None:
        self._console = console

    async def may_deliver(
        self,
        route: DeliveryRouteInput,
        *,
        tenant_id: str,
        agent_id: UUID | None,
        platform_user_id: UUID | None,
    ) -> bool:
        request = ChannelResolveRequest(
            channel=route.channel,
            bot_id=route.bot_id,
            external_user_id=route.external_user_id,
            external_conversation_id=route.external_conversation_id,
        )
        try:
            resolved = await self._console.resolve(request, tenant_id)
        except AppError as exc:
            logger.warning(
                "channel_delivery_resolve_failed channel=%s code=%s", route.channel, exc.code
            )
            return False
        return _same_receiver(
            route, resolved, agent_id=agent_id, platform_user_id=platform_user_id
        )


def _same_receiver(
    route: DeliveryRouteInput,
    resolved: ChannelResolveResponse,
    *,
    agent_id: UUID | None,
    platform_user_id: UUID | None,
) -> bool:
    """复核裁决：授权 + 接收者/Agent 与受理时**同一个**（变了就不发给别人）。"""
    if not resolved.authorized:
        logger.warning("channel_delivery_permission_denied channel=%s", route.channel)
        return False
    if agent_id is not None and resolved.agent_id != agent_id:
        logger.warning("channel_delivery_agent_changed channel=%s", route.channel)
        return False
    if platform_user_id is not None and resolved.platform_user_id != platform_user_id:
        logger.warning("channel_delivery_receiver_changed channel=%s", route.channel)
        return False
    return True


__all__ = ["ConsoleDeliveryPermission"]
