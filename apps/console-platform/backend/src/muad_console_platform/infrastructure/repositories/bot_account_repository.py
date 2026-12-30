from collections.abc import Collection
from functools import lru_cache

from muad_contracts import BotSnapshotItem
from sqlalchemy import Boolean, Select, String, bindparam, case, cast, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.channel import BotAccount


class BotAccountRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_enabled(self, tenant_id: str, bot_id: str) -> BotAccount | None:
        account: BotAccount | None = await self._session.scalar(
            select(BotAccount).where(
                BotAccount.tenant_id == tenant_id,
                BotAccount.bot_id == bot_id,
                BotAccount.enabled.is_(True),
                BotAccount.is_deleted.is_(False),
            )
        )
        return account

    async def enabled_snapshot(
        self, tenant_id: str, *, channels: Collection[str] | None,
        include_secret: bool, limit: int, offset: int,
    ) -> tuple[str, int, list[BotSnapshotItem]]:
        params = {
            "tenant": tenant_id, "channels": sorted(channels or ()),
            "secrets": include_secret, "size": limit, "offset": offset,
        }
        rows = (await self._session.execute(_snapshot_query(channels is not None), params)).mappings().all()
        items = [
            BotSnapshotItem(
                bot_account_id=row["id"], bot_id=row["bot_id"], channel=row["channel"],
                secret=row["secret"], agent_id=row["agent_id"], enabled=True,
            )
            for row in rows if row["id"] is not None
        ]
        return rows[0]["digest"], rows[0]["total"], items


@lru_cache(maxsize=2)
def _snapshot_query(filtered: bool) -> Select[tuple[object, ...]]:
    """同一语句复用启用集合。聚合行保留空页元数据，缓存只包含 SQL 结构。"""
    bot = BotAccount
    query = select(bot.id, bot.bot_id, bot.channel, bot.agent_id, bot.secret).where(
        bot.tenant_id == bindparam("tenant"), bot.enabled.is_(True), bot.is_deleted.is_(False),
    )
    if filtered:
        query = query.where(bot.channel.in_(bindparam("channels", expanding=True)))
    enabled = query.cte("enabled")
    c = enabled.c
    fields = func.concat_ws("|", cast(c.id, String), c.bot_id, c.channel, cast(c.agent_id, String), c.secret)
    hashes = func.sum(func.hashtextextended(fields, 0)).cast(String)
    digest = func.sha256(func.convert_to(func.coalesce(hashes, ""), "UTF8"))
    summary = select(func.encode(digest, "hex").label("digest"), func.count().label("total")).subquery()
    page = (
        select(c.id, c.bot_id, c.channel, c.agent_id,
               case((bindparam("secrets", type_=Boolean), c.secret)).label("secret"))
        .order_by(c.bot_id, c.id).limit(bindparam("size")).offset(bindparam("offset")).subquery()
    )
    return (
        select(summary, page)
        .select_from(summary.outerjoin(page, true()))
        .order_by(page.c.bot_id, page.c.id)
    )
