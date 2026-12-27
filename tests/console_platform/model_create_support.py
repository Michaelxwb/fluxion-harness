"""凭据与额度组在两条 API 上共用的回执、审计与 PostgreSQL 锁证据。"""

import asyncio
import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping

from httpx import Response
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.infrastructure.models.auth import ConsoleAccount
from muad_console_platform.infrastructure.models.control import (
    ConfigAuditLog,
    ModelCredential,
    ModelQuotaGroup,
    SkillImportIdempotency,
)
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession


def model_data(response: Response) -> dict[str, object]:
    assert response.status_code == 200
    data = response.json()["data"]
    assert isinstance(data, dict)
    return data


async def assert_creation(
    tenant: str,
    key: str,
    endpoint: str,
    model: type[ModelCredential] | type[ModelQuotaGroup],
    resource_type: str,
    resource_id: str,
    fields: Mapping[str, object],
) -> None:
    async with get_session_factory()() as session:
        actor = await session.scalar(
            select(ConsoleAccount.id)
            .where(ConsoleAccount.tenant_id == tenant, ConsoleAccount.role == "ADMIN")
            .order_by(ConsoleAccount.create_time)
            .limit(1)
        )
        assert actor is not None
        receipt = (
            await session.scalars(
                select(SkillImportIdempotency).filter_by(tenant_id=tenant, idempotency_key=key)
            )
        ).one()
        assert await session.scalar(select(func.count(model.id)).where(model.tenant_id == tenant)) == 1
        actions = await session.scalars(
            select(ConfigAuditLog.action).filter_by(tenant_id=tenant, resource_type=resource_type)
        )
        assert list(actions) == ["CREATE"]
    canonical = json.dumps(
        {"endpoint": endpoint, "tenant_id": tenant, "actor": str(actor), **fields},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    assert receipt.endpoint == endpoint
    assert receipt.request_fingerprint == "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()
    assert receipt.response_json == {"id": resource_id}


async def concurrent_create(create: Callable[[AsyncSession], Awaitable[uuid.UUID]]) -> uuid.UUID:
    """第一条事务不提交，等 PostgreSQL 确认第二条确实阻塞在它的 advisory 锁上。"""
    factory = get_session_factory()
    async with asyncio.timeout(10), factory() as first, factory() as second:
        resource_id = await create(first)
        waiter = await second.scalar(select(func.pg_backend_pid()))
        waiting = text(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = :waiter AND locktype = 'advisory' "
            "AND NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
        )
        async with asyncio.TaskGroup() as tasks:
            replay = tasks.create_task(_commit_create(second, create))
            while not await first.scalar(waiting, {"waiter": waiter}):
                assert not replay.done(), "后到请求未等待前一事务释放锁"
                await asyncio.sleep(0.02)
            await first.commit()
        assert replay.result() == resource_id
        return resource_id


async def _commit_create(
    session: AsyncSession, create: Callable[[AsyncSession], Awaitable[uuid.UUID]]
) -> uuid.UUID:
    result = await create(session)
    await session.commit()
    return result
