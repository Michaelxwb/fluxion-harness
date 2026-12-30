import uuid
from dataclasses import dataclass
from typing import Any

from muad_contracts.enums import OUTBOUND_CHANNELS
from sqlalchemy import and_, false, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.channel import BotAccount, ChannelIdentity
from ..models.control import AgentAccessGrant, PlatformUser
from .agent_access_grant_repository import active_grant_query

PLATFORM_USER_STATUS_ACTIVE = "ACTIVE"


@dataclass(frozen=True, slots=True)
class ChannelResolution:
    entry_id: uuid.UUID
    agent_id: uuid.UUID
    platform_user_id: uuid.UUID | None
    authorized: bool


class ChannelIdentityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def resolve(
        self, tenant_id: str, channel: str, bot_id: str, external_user_id: str
    ) -> ChannelResolution | None:
        # 只有入口不可用时才缺行。授权失效仍返回原绑定，身份失效仍返回入口。
        authorized = (
            active_grant_query(tenant_id, ChannelIdentity.platform_user_id, BotAccount.agent_id)
            .join(PlatformUser, PlatformUser.id == AgentAccessGrant.user_id)
            .where(
                PlatformUser.tenant_id == tenant_id,
                PlatformUser.is_deleted.is_(False),
                PlatformUser.status == PLATFORM_USER_STATUS_ACTIVE,
            )
            .exists()
        )
        statement = (
            select(BotAccount.id, BotAccount.agent_id, ChannelIdentity.platform_user_id, authorized)
            .select_from(BotAccount)
            .outerjoin(
                ChannelIdentity,
                and_(
                    ChannelIdentity.bot_account_id == BotAccount.id,
                    ChannelIdentity.tenant_id == tenant_id,
                    ChannelIdentity.channel == channel,
                    ChannelIdentity.external_user_id == external_user_id,
                    ChannelIdentity.is_deleted == false(),
                ),
            )
            .where(
                BotAccount.tenant_id == tenant_id,
                BotAccount.bot_id == bot_id,
                BotAccount.enabled.is_(True),
                BotAccount.is_deleted == false(),
            )
            .limit(1)
        )
        row = (await self._session.execute(statement)).first()
        if row is None:
            return None
        entry_id, agent_id, user_id, allowed = row
        return ChannelResolution(entry_id, agent_id, user_id, allowed)

    async def find(
        self,
        tenant_id: str,
        channel: str,
        bot_account_id: uuid.UUID,
        external_user_id: str,
    ) -> ChannelIdentity | None:
        identity: ChannelIdentity | None = await self._session.scalar(
            select(ChannelIdentity).where(
                ChannelIdentity.tenant_id == tenant_id,
                ChannelIdentity.channel == channel,
                ChannelIdentity.bot_account_id == bot_account_id,
                ChannelIdentity.external_user_id == external_user_id,
                ChannelIdentity.is_deleted.is_(False),
            )
        )
        return identity

    async def add(self, identity: ChannelIdentity) -> ChannelIdentity:
        self._session.add(identity)
        await self._session.flush()
        return identity

    async def get_for_user(
        self,
        tenant_id: str,
        user_id: uuid.UUID,
        identity_id: uuid.UUID,
    ) -> ChannelIdentity | None:
        identity: ChannelIdentity | None = await self._session.scalar(
            select(ChannelIdentity).where(
                ChannelIdentity.id == identity_id,
                ChannelIdentity.tenant_id == tenant_id,
                ChannelIdentity.platform_user_id == user_id,
                ChannelIdentity.is_deleted.is_(False),
            )
        )
        return identity

    async def list_for_user(
        self,
        tenant_id: str,
        user_id: uuid.UUID,
        page: int,
        page_size: int,
        channel: str | None,
    ) -> tuple[list[dict[str, Any]], int]:
        conditions = [
            ChannelIdentity.tenant_id == tenant_id,
            ChannelIdentity.platform_user_id == user_id,
            ChannelIdentity.is_deleted.is_(False),
        ]
        if channel:
            conditions.append(ChannelIdentity.channel == channel)
        total = await self._session.scalar(
            select(func.count()).select_from(ChannelIdentity).where(*conditions)
        )
        rows = (
            await self._session.execute(
                select(
                    ChannelIdentity.id,
                    ChannelIdentity.channel,
                    ChannelIdentity.external_user_id,
                    BotAccount.bot_id,
                    ChannelIdentity.bound_at,
                    ChannelIdentity.last_active_at,
                    PlatformUser.status.label("user_status"),
                )
                .join(BotAccount, BotAccount.id == ChannelIdentity.bot_account_id)
                .join(PlatformUser, PlatformUser.id == ChannelIdentity.platform_user_id)
                .where(*conditions)
                .order_by(ChannelIdentity.bound_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).mappings()
        return [dict(row) for row in rows], int(total or 0)

    async def list_outbound_targets(
        self,
        tenant_id: str,
        user_id: uuid.UUID,
        *,
        agent_id: uuid.UUID | None = None,
    ) -> list[dict[str, Any]]:
        """该用户已绑定的出站通道目标（由 `OUTBOUND_CHANNELS` 决定，未来通道自动纳入）。

        目标来自 `channel_identity` + 启用的 `bot_account`，不读任务侧的
        `delivery_route` 快照：绑定关系才是用户“配置了某个 IM”的事实，旧路由
        可能只是历史测试数据。
        """
        conditions = [
            ChannelIdentity.tenant_id == tenant_id,
            ChannelIdentity.platform_user_id == user_id,
            ChannelIdentity.is_deleted.is_(False),
            ChannelIdentity.channel.in_(sorted(OUTBOUND_CHANNELS)),
            BotAccount.is_deleted.is_(False),
            BotAccount.enabled.is_(True),
        ]
        if agent_id is not None:
            conditions.append(BotAccount.agent_id == agent_id)
        rows = (
            await self._session.execute(
                select(
                    ChannelIdentity.id,
                    ChannelIdentity.channel,
                    ChannelIdentity.external_user_id,
                    BotAccount.bot_id,
                    BotAccount.agent_id,
                    ChannelIdentity.bound_at,
                    ChannelIdentity.last_active_at,
                )
                .join(BotAccount, BotAccount.id == ChannelIdentity.bot_account_id)
                .where(*conditions)
                .order_by(
                    func.coalesce(
                        ChannelIdentity.last_active_at, ChannelIdentity.bound_at
                    ).desc(),
                    ChannelIdentity.id,
                )
            )
        ).mappings()
        return [dict(row) for row in rows]

    async def soft_delete(self, identity: ChannelIdentity) -> None:
        identity.is_deleted = True
        await self._session.flush()
