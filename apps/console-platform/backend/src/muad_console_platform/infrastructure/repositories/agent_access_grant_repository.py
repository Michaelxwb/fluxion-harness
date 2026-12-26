import uuid
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from ..models.control import AgentAccessGrant, AgentDefinition, PlatformUser


def active_grant_query(
    tenant_id: str,
    user_id: uuid.UUID | InstrumentedAttribute[uuid.UUID],
    agent_id: uuid.UUID | InstrumentedAttribute[uuid.UUID],
) -> Select[tuple[uuid.UUID]]:
    """单独校验和渠道解析的关联子查询共用同一组授权条件。"""
    return (
        select(AgentAccessGrant.id)
        .join(AgentDefinition, AgentDefinition.id == AgentAccessGrant.agent_id)
        .where(
            AgentAccessGrant.user_id == user_id,
            AgentAccessGrant.agent_id == agent_id,
            AgentAccessGrant.is_deleted.is_(False),
            AgentDefinition.tenant_id == tenant_id,
            AgentDefinition.is_deleted.is_(False),
            AgentDefinition.enabled.is_(True),
        )
    )


class AgentAccessGrantRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_user_ids_for_agent(
        self, tenant_id: str, agent_id: uuid.UUID
    ) -> tuple[uuid.UUID, ...]:
        """该 Agent 当前被授权的全部有效用户（Agent 停用/删除后的认证缓存失效范围）。"""
        rows = await self._session.scalars(
            select(AgentAccessGrant.user_id)
            .join(AgentDefinition, AgentDefinition.id == AgentAccessGrant.agent_id)
            .join(PlatformUser, PlatformUser.id == AgentAccessGrant.user_id)
            .where(
                AgentAccessGrant.agent_id == agent_id,
                AgentAccessGrant.is_deleted.is_(False),
                AgentDefinition.tenant_id == tenant_id,
                PlatformUser.tenant_id == tenant_id,
                PlatformUser.is_deleted.is_(False),
            )
            .distinct()
        )
        return tuple(dict.fromkeys(rows))

    async def has_active_grant(
        self,
        tenant_id: str,
        user_id: uuid.UUID,
        agent_id: uuid.UUID,
    ) -> bool:
        grant_id: uuid.UUID | None = await self._session.scalar(
            active_grant_query(tenant_id, user_id, agent_id).limit(1)
        )
        return grant_id is not None

    async def find_active(
        self,
        tenant_id: str,
        user_id: uuid.UUID,
        agent_id: uuid.UUID,
    ) -> AgentAccessGrant | None:
        grant: AgentAccessGrant | None = await self._session.scalar(
            select(AgentAccessGrant).where(
                AgentAccessGrant.user_id == user_id,
                AgentAccessGrant.agent_id == agent_id,
                AgentAccessGrant.is_deleted.is_(False),
            )
        )
        return grant

    async def list_authorized_agents(
        self, tenant_id: str, user_id: uuid.UUID
    ) -> list[tuple[uuid.UUID, str, str]]:
        """当前可访问的 Agent `(agent_id, key, name)`——与 `has_active_grant` 同一组谓词。

        未授权/禁用/软删 Agent 不返回（不泄露存在性）；模型状态不在此层，由定义解析单独判定。
        """
        rows = await self._session.execute(
            select(AgentDefinition.id, AgentDefinition.key, AgentDefinition.name)
            .join(AgentAccessGrant, AgentAccessGrant.agent_id == AgentDefinition.id)
            .where(
                AgentAccessGrant.user_id == user_id,
                AgentAccessGrant.is_deleted.is_(False),
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.is_deleted.is_(False),
                AgentDefinition.enabled.is_(True),
            )
            .order_by(AgentAccessGrant.granted_at, AgentDefinition.key)
        )
        return [(row.id, row.key, row.name) for row in rows]

    async def find_any(
        self,
        user_id: uuid.UUID,
        agent_id: uuid.UUID,
    ) -> AgentAccessGrant | None:
        grant: AgentAccessGrant | None = await self._session.scalar(
            select(AgentAccessGrant).where(
                AgentAccessGrant.user_id == user_id,
                AgentAccessGrant.agent_id == agent_id,
            )
        )
        return grant

    async def list_by_user(
        self,
        tenant_id: str,
        user_id: uuid.UUID,
        page: int,
        page_size: int,
    ) -> tuple[list[dict[str, Any]], int]:
        conditions = (
            AgentAccessGrant.user_id == user_id,
            AgentAccessGrant.is_deleted.is_(False),
            AgentDefinition.is_deleted.is_(False),
            AgentDefinition.tenant_id == tenant_id,
        )
        total = await self._session.scalar(
            select(func.count())
            .select_from(AgentAccessGrant)
            .join(AgentDefinition, AgentDefinition.id == AgentAccessGrant.agent_id)
            .where(*conditions)
        )
        rows = (
            await self._session.execute(
                select(
                    AgentAccessGrant.agent_id,
                    AgentDefinition.key.label("agent_key"),
                    AgentDefinition.name.label("agent_name"),
                    AgentDefinition.enabled,
                    AgentAccessGrant.granted_at,
                    AgentAccessGrant.granted_by,
                )
                .join(AgentDefinition, AgentDefinition.id == AgentAccessGrant.agent_id)
                .where(*conditions)
                .order_by(AgentAccessGrant.granted_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).mappings()
        return [dict(row) for row in rows], int(total or 0)

    async def list_by_agent(
        self,
        tenant_id: str,
        agent_id: uuid.UUID,
        keyword: str | None,
        page: int,
        page_size: int,
    ) -> tuple[list[dict[str, Any]], int]:
        conditions = [
            AgentAccessGrant.agent_id == agent_id,
            AgentAccessGrant.is_deleted.is_(False),
            PlatformUser.is_deleted.is_(False),
        ]
        if keyword:
            like = f"%{keyword}%"
            conditions.append(
                PlatformUser.user_code.ilike(like) | PlatformUser.display_name.ilike(like)
            )
        total = await self._session.scalar(
            select(func.count())
            .select_from(AgentAccessGrant)
            .join(PlatformUser, PlatformUser.id == AgentAccessGrant.user_id)
            .where(*conditions)
        )
        rows = await self._session.execute(
            select(AgentAccessGrant, PlatformUser)
            .join(PlatformUser, PlatformUser.id == AgentAccessGrant.user_id)
            .where(*conditions)
            .order_by(AgentAccessGrant.create_time.desc(), AgentAccessGrant.user_id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        items = [
            {
                "user_id": user.id,
                "user_code": user.user_code,
                "display_name": user.display_name,
                "status": user.status,
                "granted_by": grant.granted_by,
                "granted_at": grant.granted_at,
                "create_time": grant.create_time,
            }
            for grant, user in rows.all()
        ]
        return items, int(total or 0)

    async def list_available_users(
        self,
        tenant_id: str,
        agent_id: uuid.UUID,
        keyword: str | None,
        page: int,
        page_size: int,
    ) -> tuple[list[PlatformUser], int]:
        """当前租户可授权但尚未授权给该 Agent 的用户。"""
        bound = (
            select(AgentAccessGrant.id)
            .where(
                AgentAccessGrant.agent_id == agent_id,
                AgentAccessGrant.user_id == PlatformUser.id,
                AgentAccessGrant.is_deleted.is_(False),
            )
            .exists()
        )
        conditions = [
            PlatformUser.tenant_id == tenant_id,
            PlatformUser.is_deleted.is_(False),
            ~bound,
        ]
        if keyword:
            pattern = f"%{keyword}%"
            conditions.append(
                PlatformUser.user_code.ilike(pattern)
                | PlatformUser.display_name.ilike(pattern)
            )
        total = await self._session.scalar(
            select(func.count()).select_from(PlatformUser).where(*conditions)
        )
        rows = await self._session.scalars(
            select(PlatformUser)
            .where(*conditions)
            .order_by(PlatformUser.create_time.desc(), PlatformUser.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(rows), int(total or 0)
