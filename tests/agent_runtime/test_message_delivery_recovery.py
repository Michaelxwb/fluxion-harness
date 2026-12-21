"""TASK-006: real expired-lease recovery for message_delivery."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.delivery_lease import DeliveryPolicy
from muad_agent_runtime.application.message_delivery import (
    MESSAGE_UNKNOWN,
    MessageDeliveryPayload,
    MessageDeliveryService,
    delivery_target_key,
    enqueue_message_delivery,
    settle_expired_deliveries,
)
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.models.runtime import MessageDelivery, MessageDeliveryAttempt
from muad_contracts import DeliveryRouteInput

pytestmark = pytest.mark.integration


@pytest.fixture
async def runtime(
    async_tool_datastore: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    monkeypatch.setenv("DATABASE_URL", async_tool_datastore["database_url"])
    await runtime_db.dispose_engine()
    try:
        yield
    finally:
        await runtime_db.dispose_engine()


async def test_expired_lease_settles_unknown_without_a_send(runtime: None) -> None:
    tenant = f"recovery-{uuid.uuid4().hex[:8]}"
    route = DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="user")
    key = f"execution:{uuid.uuid4()}:final"
    factory = runtime_db.get_session_factory()
    async with factory() as session, session.begin():
        await enqueue_message_delivery(
            session,
            tenant_id=tenant,
            owner_type="TASK",
            owner_id=uuid.uuid4(),
            message_key=key,
            kind="TASK_RESULT",
            target_key=delivery_target_key(route),
            route=route,
            payload=MessageDeliveryPayload(text="正文"),
        )
    service = MessageDeliveryService(
        lambda: runtime_db.get_session_factory(),
        DeliveryPolicy(backoff_base_sec=1, replay_retention_days=30),
    )
    await service.reserve(
        tenant_id=tenant,
        message_key=key,
        target_key=delivery_target_key(route),
        attempt_id=uuid.uuid4(),
        lease_sec=5,
    )
    async with factory() as session, session.begin():
        await session.execute(
            sa.update(MessageDelivery)
            .where(MessageDelivery.tenant_id == tenant, MessageDelivery.message_key == key)
            .values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
        )
    async with factory() as session, session.begin():
        now = datetime.now(UTC)
        assert await settle_expired_deliveries(session, now=now, limit=10) == 1
    async with factory() as session:
        row = await session.scalar(
            sa.select(MessageDelivery).where(
                MessageDelivery.tenant_id == tenant, MessageDelivery.message_key == key
            )
        )
        assert row is not None and row.status == MESSAGE_UNKNOWN
        attempts = list(
            await session.scalars(
                sa.select(MessageDeliveryAttempt).where(
                    MessageDeliveryAttempt.tenant_id == tenant,
                    MessageDeliveryAttempt.delivery_id == row.id,
                )
            )
        )
    assert [(item.status, item.error_code) for item in attempts] == [
        (MESSAGE_UNKNOWN, "DELIVERY_LEASE_EXPIRED")
    ]
