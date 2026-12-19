"""Worker `task_delivery`：只服务本地流站内入箱；外部目标由 outbox 交给 Runtime。

不得 mock 的真实边界：真实 PostgreSQL（唯一键、`FOR UPDATE SKIP LOCKED`、租约 CAS）。
本文件只验证“遗留外部行不再外发”的收口事实；站内入箱的完整路径在
`test_capacity_webchat_worker_notifications.py`。
"""

from __future__ import annotations

import uuid
from dataclasses import asdict
from datetime import UTC, datetime

import sqlalchemy as sa
from muad_agent_worker.application.delivery_routes import upsert_delivery_route
from muad_agent_worker.application.ports import PlatformSettingsSnapshot
from muad_agent_worker.delivery.records import DeliveryKind, DeliveryState
from muad_agent_worker.delivery.service import DeliveryLoop
from muad_agent_worker.infrastructure.models.task import (
    DeliveryRoute,
    TaskDelivery,
    TaskExecution,
)
from muad_contracts.platform_settings import parse_platform_settings
from muad_message_delivery import execution_final_key
from sqlalchemy import select

from agent_worker.conftest import TenantContext
from agent_worker.helpers import persist_task, sample_route


class _TaskSettingsClient:
    def __init__(self) -> None:
        self._snapshot = PlatformSettingsSnapshot(
            revision=1, settings=asdict(parse_platform_settings({"task": {}}))
        )

    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        return self._snapshot


async def _seed_legacy_external_delivery(
    tenant: TenantContext,
) -> tuple[TaskExecution, TaskDelivery]:
    task = await persist_task(tenant, status="COMPLETED", finished_at=datetime.now(UTC))
    async with tenant.session_factory() as session, session.begin():
        route_id = await upsert_delivery_route(
            session,
            tenant_id=tenant.tenant_id,
            platform_user_id=task.actor_user_id,
            route=sample_route(),
        )
        delivery = TaskDelivery(
            id=uuid.uuid4(),
            tenant_id=tenant.tenant_id,
            execution_id=task.id,
            delivery_route_id=route_id,
            delivery_kind=str(DeliveryKind.PUSH),
            delivery_key=execution_final_key(task.id),
            status=str(DeliveryState.PENDING),
            attempt_count=0,
            update_time=datetime.now(UTC),
        )
        session.add(delivery)
    return task, delivery


async def _fetch_delivery(tenant: TenantContext, delivery_id: uuid.UUID) -> TaskDelivery:
    async with tenant.session_factory() as session:
        row = await session.get(TaskDelivery, delivery_id)
    assert row is not None
    return row


async def test_legacy_external_delivery_fails_without_sending(
    tenant: TenantContext,
) -> None:
    _, delivery = await _seed_legacy_external_delivery(tenant)
    loop = DeliveryLoop(
        tenant.session_factory,
        tenant.settings,
        settings_client=_TaskSettingsClient(),
    )

    outcome = await loop.run_once()

    assert outcome is not None and outcome.sent is False
    stored = await _fetch_delivery(tenant, delivery.id)
    assert stored.status == str(DeliveryState.FAILED)
    assert stored.last_error_code == "DELIVERY_CHANNEL_UNSUPPORTED"


async def test_route_rows_are_never_rediscovered(
    tenant: TenantContext,
) -> None:
    """软删路由只终止遗留行，不猜替代会话，也不新建投递行。"""
    _, delivery = await _seed_legacy_external_delivery(tenant)
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(DeliveryRoute)
            .where(DeliveryRoute.id == delivery.delivery_route_id)
            .values(status="DISABLED")
        )
    loop = DeliveryLoop(
        tenant.session_factory,
        tenant.settings,
        settings_client=_TaskSettingsClient(),
    )
    outcome = await loop.run_once()
    assert outcome is not None and outcome.sent is False
    async with tenant.session_factory() as session:
        count = await session.scalar(
            select(sa.func.count())
            .select_from(TaskDelivery)
            .where(TaskDelivery.tenant_id == tenant.tenant_id)
        )
    assert count == 1
    stored = await _fetch_delivery(tenant, delivery.id)
    assert stored.last_error_code == "DELIVERY_ROUTE_UNAVAILABLE"
