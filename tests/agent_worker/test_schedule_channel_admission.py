"""TASK-011 FEAT-08：冻结路由渠道能力校验（调度 + 生命周期恢复共用）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_worker.application.schedule_admission import (
    AdmissionOutcome,
    admission_request_from_revision,
    delivery_capability_error,
    load_revision_delivery,
)
from muad_agent_worker.application.schedule_lifecycle import ScheduleService
from muad_agent_worker.infrastructure.db import get_engine
from muad_agent_worker.infrastructure.models.task import DeliveryRoute
from muad_api import AppError
from muad_contracts.platform_settings import default_platform_settings

from agent_worker.conftest import TenantContext
from agent_worker.test_scheduled_v2_fire import (
    SLOT,
    MaterialsClient,
    executions,
    fetch_schedule,
    fires,
    loop_for,
    materials_for,
    seed,
)

pytestmark = pytest.mark.integration


async def _route(
    tenant: TenantContext,
    owner: uuid.UUID,
    *,
    channel: str = "WECOM",
    status: str = "ACTIVE",
    is_deleted: bool = False,
) -> uuid.UUID:
    route = DeliveryRoute(
        id=uuid.uuid4(),
        tenant_id=tenant.tenant_id,
        channel=channel,
        bot_id=f"bot-{uuid.uuid4().hex}",
        platform_user_id=owner,
        external_user_id=f"ext-{uuid.uuid4().hex}",
        route_json={},
        route_hash=f"route-{uuid.uuid4().hex}",
        status=status,
        is_deleted=is_deleted,
    )
    async with tenant.session_factory() as session, session.begin():
        session.add(route)
    return route.id


@pytest.mark.parametrize("mode", ["REMINDER", "SKILL", "AGENTIC"])
@pytest.mark.parametrize("intent", ["NONE", "PUSH"])
async def test_fire_and_resume_load_only_admission_columns_once(
    tenant: TenantContext, mode: str, intent: str,
) -> None:
    owner = uuid.uuid4()
    route = await _route(tenant, owner) if intent == "PUSH" else None
    seeded = await seed(
        tenant, owner=owner, mode=mode, next_fire_at=SLOT, context={"label": "test"},
        delivery_intent=intent, delivery_route_id=route,
    )
    loop = loop_for(tenant, MaterialsClient())
    statements: list[str] = []

    def capture(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        statements.append(statement)

    engine = get_engine().sync_engine
    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        rows = await loop._scan_due_schedules(SLOT, limit=32)
        scan = next(row.scope for row in rows if row.id == seeded.schedule_id)
        async with tenant.session_factory() as session:
            resume = await load_revision_delivery(
                session, tenant_id=tenant.tenant_id, schedule_id=seeded.schedule_id,
                revision_id=seeded.revision_id,
            )
            assert resume is not None
            with pytest.raises(sa.exc.InvalidRequestError, match="raiseload"):
                _ = resume.revision.preflight_json
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)
    assert len(statements) == 2
    for sql, scope in zip(statements, (scan, resume), strict=True):
        assert "normalized_goal" not in sql and "preflight_json" not in sql
        assert scope is not None and scope.route_active == (route is not None)
        revision = scope.revision
        assert sa.inspect(revision).detached
        assert set(sa.inspect(revision).mapper.column_attrs.keys()) - sa.inspect(revision).unloaded == {
            "id", "mode", "recurrence_kind", "cron_expr", "run_at", "timezone", "schedule_policy",
            "payload_kind", "payload_json", "context_json", "session_target", "delivery_intent",
        }
        request = admission_request_from_revision(
            revision, tenant_id=tenant.tenant_id, agent_id=seeded.agent_id, actor_user_id=owner,
            delivery_channel=scope.delivery_channel,
        )
        assert request.mode.value == mode and request.delivery_intent == intent
        assert revision.context_json == {"label": "test"}


async def test_push_valid_active_route_admits_with_channel_once(
    tenant: TenantContext,
) -> None:
    owner = uuid.uuid4()
    route_id = await _route(tenant, owner, channel="WECOM")
    seeded = await seed(
        tenant,
        owner=owner,
        next_fire_at=SLOT,
        delivery_intent="PUSH",
        delivery_route_id=route_id,
    )
    client = MaterialsClient(materials_for())
    loop = loop_for(tenant, client)

    assert await loop.run_once(now=SLOT + timedelta(seconds=1)) is not None

    assert len(client.calls) == 1
    assert len(await executions(tenant, seeded.schedule_id)) == 1
    [fire] = await fires(tenant, seeded.schedule_id)
    assert fire.status == "EXECUTION_CREATED"

    async with tenant.session_factory() as session:
        scope = await load_revision_delivery(
            session,
            tenant_id=tenant.tenant_id,
            schedule_id=seeded.schedule_id,
            revision_id=seeded.revision_id,
        )
    assert scope is not None and scope.route_active and scope.delivery_channel == "WECOM"
    request = admission_request_from_revision(
        scope.revision,
        tenant_id=tenant.tenant_id,
        agent_id=seeded.agent_id,
        actor_user_id=seeded.owner_user_id,
        delivery_channel=scope.delivery_channel,
    )
    assert request.delivery_intent == "PUSH"
    assert request.delivery_channel == "WECOM"
    assert delivery_capability_error(request.delivery_intent, request.delivery_channel) is None


@pytest.mark.parametrize(
    ("channel", "status", "is_deleted"),
    [
        ("WECOM", "ACTIVE", True),  # 路由已删除（逻辑缺失）
        ("WECOM", "INACTIVE", False),  # 非 ACTIVE
        ("WEBCHAT", "ACTIVE", False),  # 非出站通道词表
    ],
)
async def test_push_invalid_route_fails_admission_without_console_call(
    tenant: TenantContext,
    channel: str,
    status: str,
    is_deleted: bool,
) -> None:
    owner = uuid.uuid4()
    route_id = await _route(
        tenant, owner, channel=channel, status=status, is_deleted=is_deleted
    )
    seeded = await seed(
        tenant,
        owner=owner,
        next_fire_at=SLOT,
        delivery_intent="PUSH",
        delivery_route_id=route_id,
    )
    client = MaterialsClient(materials_for())
    loop = loop_for(tenant, client)

    assert await loop.run_once(now=SLOT + timedelta(seconds=1)) is None

    assert client.calls == [], "路由能力无效不得调用 Console 材料准入"
    [fire] = await fires(tenant, seeded.schedule_id)
    assert fire.status == "FAILED_ADMISSION"
    assert fire.admission_error_code == "SCHEDULE_DELIVERY_UNSUPPORTED"
    assert fire.execution_id is None
    assert await executions(tenant, seeded.schedule_id) == []
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "NEEDS_ATTENTION"
    assert refreshed.attention_reason == "SCHEDULE_DELIVERY_UNSUPPORTED"
    assert refreshed.fire_lease_owner is None


async def test_none_intent_ignores_delivery_route_capability(
    tenant: TenantContext,
) -> None:
    seeded = await seed(tenant, next_fire_at=SLOT, delivery_intent="NONE")
    client = MaterialsClient(materials_for())
    loop = loop_for(tenant, client)

    assert await loop.run_once(now=SLOT + timedelta(seconds=1)) is not None
    assert len(client.calls) == 1
    [fire] = await fires(tenant, seeded.schedule_id)
    assert fire.status == "EXECUTION_CREATED"


async def test_resume_checks_frozen_route_channel_before_admission(
    tenant: TenantContext,
) -> None:
    owner = uuid.uuid4()
    route_id = await _route(tenant, owner, channel="WECOM")
    seeded = await seed(
        tenant,
        owner=owner,
        status="PAUSED",
        next_fire_at=None,
        delivery_intent="PUSH",
        delivery_route_id=route_id,
    )

    class _Admission:
        settings = default_platform_settings()

        def __init__(self) -> None:
            self.requests: list[object] = []

        async def admit(self, request: object, *, retry_transient_once: bool = False):
            self.requests.append(request)
            return AdmissionOutcome()

    admission = _Admission()
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    async with tenant.session_factory() as session, session.begin():
        outcome = await ScheduleService(session, now=now).resume(
            seeded.schedule_id,
            tenant_id=tenant.tenant_id,
            actor_user_id=owner,
            admission=admission,
            reason="resume",
        )
        resumed = outcome.schedule
    assert resumed is not None and resumed.status == "ACTIVE"
    assert len(admission.requests) == 1
    assert admission.requests[0].delivery_channel == "WECOM"
    assert resumed.next_fire_at is not None and resumed.next_fire_at > now


async def test_resume_invalid_route_fails_without_console_admission(
    tenant: TenantContext,
) -> None:
    owner = uuid.uuid4()
    route_id = await _route(tenant, owner, channel="WECOM", status="INACTIVE")
    seeded = await seed(
        tenant,
        owner=owner,
        status="PAUSED",
        next_fire_at=None,
        delivery_intent="PUSH",
        delivery_route_id=route_id,
    )

    class _Admission:
        settings = default_platform_settings()

        def __init__(self) -> None:
            self.calls = 0

        async def admit(self, _request: object, *, retry_transient_once: bool = False):
            self.calls += 1
            return AdmissionOutcome()

    admission = _Admission()
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    with pytest.raises(AppError) as caught:
        async with tenant.session_factory() as session, session.begin():
            await ScheduleService(session, now=now).resume(
                seeded.schedule_id,
                tenant_id=tenant.tenant_id,
                actor_user_id=owner,
                admission=admission,
                reason="resume",
            )
    assert caught.value.code == "SCHEDULE_ADMISSION_FAILED"
    assert caught.value.data["admission_code"] == "SCHEDULE_DELIVERY_UNSUPPORTED"
    assert admission.calls == 0
    refreshed = await fetch_schedule(tenant, seeded.schedule_id)
    assert refreshed.status == "PAUSED"
