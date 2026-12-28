from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from muad_agent_worker.application.task_service import TaskService
from muad_agent_worker.infrastructure.db import get_engine
from muad_agent_worker.infrastructure.models.task import (
    DeliveryRoute,
    TaskDelivery,
    TaskExecution,
)
from muad_agent_worker.main import app
from muad_agent_worker.worker.claimer import TaskClaimer
from muad_api import AppError
from muad_contracts import CompletionMode, DeliveryRouteInput, RuntimeOperationInput
from muad_contracts.platform_settings import (
    TASK_EXECUTION_TIMEOUT_MAX_SEC,
    default_platform_settings,
)
from sqlalchemy import func, select

from agent_worker.conftest import TenantContext
from agent_worker.helpers import (
    create_task_payload,
    fetch_events,
    fetch_task,
    internal_service_headers,
    persist_task,
    sample_route,
)
from tests.sql_capture import capture_sql


async def _delivery_row(tenant: TenantContext, task_id: uuid.UUID) -> TaskDelivery | None:
    async with tenant.session_factory() as session:
        return await session.scalar(
            select(TaskDelivery).where(TaskDelivery.execution_id == task_id)
        )


async def _delivery_status(tenant: TenantContext, task_id: uuid.UUID) -> str | None:
    row = await _delivery_row(tenant, task_id)
    return row.status if row is not None else None


async def _delivery_route_id(tenant: TenantContext, task_id: uuid.UUID) -> uuid.UUID | None:
    row = await _delivery_row(tenant, task_id)
    return row.delivery_route_id if row is not None else None


async def test_create_dedupes_by_idempotency_key(tenant: TenantContext) -> None:
    payload = create_task_payload(tenant, idempotency_key="dedupe-key")
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        first = await service.create(payload)
        second = await service.create(payload)
        await session.commit()
    assert first.id == second.id
    assert await _task_count(tenant, tenant.tenant_id) == 1
    events = await fetch_events(tenant, first.id)
    assert [event.event_type for event in events] == ["QUEUED"]


@pytest.mark.parametrize("with_route", [False, True])
async def test_execution_lookup_respects_committed_soft_delete(
    tenant: TenantContext, with_route: bool,
) -> None:
    payload = create_task_payload(tenant, with_route=with_route)
    async with tenant.session_factory() as writer, tenant.session_factory() as reader:
        original = await TaskService(writer, tenant.settings).create(payload)
        await writer.commit()
        original_id = original.id
        original.is_deleted = True
        await writer.flush()
        service = TaskService(reader, tenant.settings)
        with capture_sql(get_engine(), "FROM task.task_execution") as reads:
            visible = await service.create(payload)
            assert visible.id == original_id
            await writer.commit()
            replacement = await service.create(payload)
            assert replacement.id != original_id
            assert (await service.create(payload)).id == replacement.id
        lookups = [sql.lower() for sql in reads if "task_execution.idempotency_key =" in sql]
        assert len(lookups) == 3
        assert all("task_execution.is_deleted = false" in sql for sql in lookups)
        await reader.commit()
    assert await _task_count(tenant, tenant.tenant_id) == 2
    assert [event.event_type for event in await fetch_events(tenant, replacement.id)] == ["QUEUED"]


async def test_create_reuses_delivery_route(tenant: TenantContext) -> None:
    route = sample_route()
    actor = uuid.uuid4()
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        first = await service.create(
            create_task_payload(
                tenant, idempotency_key="route-1", delivery_route=route, actor_user_id=actor
            )
        )
        second = await service.create(
            create_task_payload(
                tenant, idempotency_key="route-2", delivery_route=route, actor_user_id=actor
            )
        )
        await session.commit()
    assert first.immediate_route_id == second.immediate_route_id
    assert first.immediate_route_id is not None
    assert await _delivery_row(tenant, first.id) is None
    async with tenant.session_factory() as session, session.begin():
        routes = (
            (await session.execute(select(DeliveryRoute).where(DeliveryRoute.tenant_id == tenant.tenant_id)))
            .scalars()
            .all()
        )
    assert len(routes) == 1
    assert routes[0].route_hash.startswith("sha256:")
    assert routes[0].platform_user_id is not None


async def test_create_initial_fields(tenant: TenantContext) -> None:
    before = datetime.now(UTC)
    payload = create_task_payload(tenant, idempotency_key="initial-fields")
    async with tenant.session_factory() as session:
        task = await TaskService(session, tenant.settings).create(payload)
        await session.commit()
    assert task.status == "QUEUED"
    assert task.trigger_type == "IMMEDIATE"
    assert task.skill_execution_mode == "ASYNC"
    assert task.task_type == "SKILL"
    assert task.attempt == 0
    assert task.max_attempts == default_platform_settings().task.max_attempts
    assert task.immediate_route_id is not None
    assert await _delivery_row(tenant, task.id) is None
    assert task.cancel_requested is False
    assert task.not_before >= before - timedelta(seconds=5)
    deadline = task.deadline_at
    expected_deadline = before + timedelta(
        hours=default_platform_settings().task.default_deadline_hours
    )
    assert abs((deadline - expected_deadline).total_seconds()) < 30
    assert task.execution_snapshot_json == payload.execution_snapshot
    assert task.snapshot_hash == payload.snapshot_hash


async def test_create_without_route_creates_no_delivery_intent(
    tenant: TenantContext,
) -> None:
    """没有 route 的立即任务不建投递意图（结果只在任务中心可见）。"""
    payload = create_task_payload(tenant, idempotency_key="no-route", with_route=False)
    async with tenant.session_factory() as session:
        task = await TaskService(session, tenant.settings).create(payload)
        await session.commit()
    assert await _delivery_status(tenant, task.id) is None


async def test_cancel_queued_task(tenant: TenantContext) -> None:
    payload = create_task_payload(tenant, idempotency_key="cancel-queued")
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        task = await service.create(payload)
        status, _cancel_requested = await service.cancel(tenant.tenant_id, task.id)
        await session.commit()
    assert status == "CANCELLED"
    refreshed = await fetch_task(tenant, task.id)
    assert refreshed.status == "CANCELLED"
    assert refreshed.cancel_requested is True
    assert refreshed.finished_at is not None
    events = await fetch_events(tenant, task.id)
    assert [event.event_type for event in events] == ["QUEUED", "CANCELLED"]

    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        repeated, _ = await service.cancel(tenant.tenant_id, task.id)
        await session.commit()
    assert repeated == "CANCELLED"
    events = await fetch_events(tenant, task.id)
    assert [event.event_type for event in events] == ["QUEUED", "CANCELLED"]


async def test_cancel_running_task_is_cooperative(tenant: TenantContext) -> None:
    now = datetime.now(UTC)
    task = await persist_task(
        tenant,
        status="RUNNING",
        lease_owner="other:1",
        lease_until=now + timedelta(seconds=60),
    )
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        status, cancel_requested = await service.cancel(tenant.tenant_id, task.id)
        await session.commit()
    assert status == "RUNNING"
    assert cancel_requested is True
    refreshed = await fetch_task(tenant, task.id)
    assert refreshed.status == "RUNNING"
    assert refreshed.cancel_requested is True
    events = await fetch_events(tenant, task.id)
    assert events == [], "v2 的 RUNNING 协作取消只落 cancel_requested，不写取消请求事件"


async def test_cancel_terminal_task_conflicts(tenant: TenantContext) -> None:
    """终态取消返回 REVISION_CONFLICT，不再静默返回当前状态。"""
    task = await persist_task(tenant, status="COMPLETED", finished_at=datetime.now(UTC))
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        with pytest.raises(AppError) as exc_info:
            await service.cancel(tenant.tenant_id, task.id)
    assert exc_info.value.code == "REVISION_CONFLICT"
    assert await fetch_events(tenant, task.id) == []


async def test_get_unknown_task_raises(tenant: TenantContext) -> None:
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        with pytest.raises(AppError) as exc_info:
            await service.get(tenant.tenant_id, uuid.uuid4())
    assert exc_info.value.code == "COMMON_NOT_FOUND"


async def test_list_filters_and_pagination(tenant: TenantContext) -> None:
    agent_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    now = datetime.now(UTC)
    await persist_task(
        tenant,
        agent_id=agent_id,
        actor_user_id=actor_id,
        status="QUEUED",
        trigger_type="IMMEDIATE",
        now=now - timedelta(minutes=3),
        create_time=now - timedelta(minutes=3),
    )
    await persist_task(
        tenant,
        agent_id=agent_id,
        actor_user_id=uuid.uuid4(),
        status="FAILED",
        trigger_type="SCHEDULED",
        now=now - timedelta(minutes=2),
        create_time=now - timedelta(minutes=2),
    )
    await persist_task(
        tenant,
        agent_id=uuid.uuid4(),
        actor_user_id=actor_id,
        status="COMPLETED",
        trigger_type="SCHEDULED",
        now=now - timedelta(minutes=1),
        create_time=now - timedelta(minutes=1),
    )
    async with tenant.session_factory() as session, session.begin():
        service = TaskService(session, tenant.settings)
        items, total = await service.list(tenant.tenant_id)
        assert total == 3
        assert len(items) == 3

        filtered, filtered_total = await service.list(tenant.tenant_id, agent_id=agent_id)
        assert filtered_total == 2
        assert all(task.agent_id == agent_id for task in filtered)

        by_status, by_status_total = await service.list(tenant.tenant_id, status="FAILED")
        assert by_status_total == 1
        assert by_status[0].status == "FAILED"

        by_trigger, by_trigger_total = await service.list(tenant.tenant_id, trigger_type="SCHEDULED")
        assert by_trigger_total == 2

        by_actor, by_actor_total = await service.list(tenant.tenant_id, actor_user_id=actor_id)
        assert by_actor_total == 2

        ranged, ranged_total = await service.list(
            tenant.tenant_id,
            start_time=now - timedelta(minutes=2, seconds=30),
            end_time=now,
        )
        assert ranged_total == 2

        paginated, paginated_total = await service.list(tenant.tenant_id, page=1, page_size=2)
        assert paginated_total == 3
        assert len(paginated) == 2
        assert paginated[0].create_time >= paginated[1].create_time

        second_page, _ = await service.list(tenant.tenant_id, page=2, page_size=2)
        assert len(second_page) == 1


async def test_list_scopes_both_page_and_count_before_offset(tenant: TenantContext) -> None:
    end = datetime.now(UTC)
    start, deadline = end - timedelta(minutes=1), end + timedelta(hours=1)
    oldest = await persist_task(tenant, create_time=start, deadline_at=deadline)
    await persist_task(tenant, create_time=end, deadline_at=deadline, skill_id=oldest.skill_id)
    await persist_task(tenant, create_time=end, deadline_at=deadline)
    await persist_task(tenant, create_time=end, deadline_at=deadline + timedelta(seconds=1),
                       skill_id=oldest.skill_id)
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        items, total = await service.list(
            tenant.tenant_id, skill_id=oldest.skill_id, start_time=start, end_time=end,
            deadline_from=deadline, deadline_to=deadline, page=2, page_size=1,
        )
        assert total == 2 and [row.id for row in items] == [oldest.id]
        fragment = str(oldest.id)[:13].upper()
        with capture_sql(get_engine()) as reads:
            found, count = await service.list(tenant.tenant_id, keyword=f"  {fragment}_%  ")
        assert count == 1 and [row.id for row in found] == [oldest.id]
        assert len(reads) == 2 and all("ILIKE" in sql and fragment not in sql for sql in reads)
        assert await service.list(
            tenant.tenant_id, agent_id=oldest.agent_id, agent_ids=(uuid.uuid4(),)
        ) == ([], 0)


async def test_page_template_rebinds_tenant_actor_and_grants(tenant: TenantContext) -> None:
    first = await persist_task(tenant)
    second = await persist_task(tenant)
    foreign = f"other-{uuid.uuid4()}"
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        for scope, actor, agents, expected in (
            (tenant.tenant_id, first.actor_user_id, (first.agent_id,), [first.id]),
            (foreign, first.actor_user_id, (first.agent_id,), []),
            (tenant.tenant_id, second.actor_user_id, (first.agent_id,), []),
            (tenant.tenant_id, second.actor_user_id, (first.agent_id, second.agent_id), [second.id]),
            (tenant.tenant_id, first.actor_user_id, (), []),
            (tenant.tenant_id, first.actor_user_id, (first.agent_id,), [first.id]),
        ):
            items, total = await service.list(scope, actor_user_id=actor, agent_ids=agents)
            assert total == len(expected) and [row.id for row in items] == expected


async def test_snapshot_required_keys_are_enforced(tenant: TenantContext) -> None:
    """快照缺少必需版本键时拒绝创建（设计 §3.3.3）。"""
    payload = create_task_payload(tenant, idempotency_key="snap-missing")
    incomplete = payload.model_copy(
        update={"execution_snapshot": {"schema_version": 1, "agent": {"key": "agent"}}}
    )
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        with pytest.raises(AppError) as excinfo:
            await service.create(incomplete)
    assert excinfo.value.code == "COMMON_VALIDATION_ERROR"
    assert await _task_count(tenant, tenant.tenant_id) == 0


async def test_snapshot_with_out_of_range_execution_timeout_is_rejected(
    tenant: TenantContext,
) -> None:
    """快照冻结的单次执行超时必须在 schema 范围内（越界不落库）。"""
    payload = create_task_payload(tenant, idempotency_key="snap-timeout-range")
    tainted = {
        **payload.execution_snapshot,
        "budget": {
            **payload.execution_snapshot["budget"],
            "execution_timeout_sec": TASK_EXECUTION_TIMEOUT_MAX_SEC + 1,
        },
    }
    invalid = payload.model_copy(update={"execution_snapshot": tainted})
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        with pytest.raises(AppError) as excinfo:
            await service.create(invalid)
    assert excinfo.value.code == "COMMON_VALIDATION_ERROR"
    assert await _task_count(tenant, tenant.tenant_id) == 0


async def test_snapshot_with_secret_is_rejected(tenant: TenantContext) -> None:
    """快照不得携带密钥。"""
    payload = create_task_payload(tenant, idempotency_key="snap-secret")
    tainted = {
        **payload.execution_snapshot,
        "model": {"key": "model", "api_key": "sk-live-123"},
    }
    leaking = payload.model_copy(update={"execution_snapshot": tainted})
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        with pytest.raises(AppError) as excinfo:
            await service.create(leaking)
    assert excinfo.value.code == "COMMON_VALIDATION_ERROR"
    assert await _task_count(tenant, tenant.tenant_id) == 0


async def test_snapshot_is_stored_verbatim(tenant: TenantContext) -> None:
    """合法快照按原样冻结落库，不被改写。"""
    payload = create_task_payload(tenant, idempotency_key="snap-frozen")
    async with tenant.session_factory() as session:
        service = TaskService(session, tenant.settings)
        created = await service.create(payload)
        await session.commit()
    task = await fetch_task(tenant, created.id)
    assert task.execution_snapshot_json == payload.execution_snapshot
    assert task.snapshot_hash == payload.snapshot_hash
    assert task.execution_snapshot_schema_version == payload.execution_snapshot_schema_version


@pytest.mark.parametrize("egress_enabled", [True, False])
async def test_runtime_operation_preserves_the_frozen_egress_snapshot(
    tenant: TenantContext, egress_enabled: bool,
) -> None:
    from muad_contracts.platform_settings import PlatformSettingsSnapshot

    class SettingsClient:
        async def fetch_snapshot(self, **kwargs):
            return PlatformSettingsSnapshot(
                1, {"egress": {"enabled": not egress_enabled, "rules_json": "[]"}},
            )

    run_id = uuid.uuid4()
    base = create_task_payload(tenant, with_route=False)
    payload = create_task_payload(
        tenant, with_route=False, source_run_id=run_id,
        runtime_operation=RuntimeOperationInput(
            operation_id=uuid.uuid4(), source_run_id=run_id, source_tool_call_id="test-call",
            completion_mode=CompletionMode.DETACH,
        ),
        execution_snapshot={**base.execution_snapshot, "egress_enabled": egress_enabled},
    )
    async with tenant.session_factory() as session:
        task = await TaskService(session, tenant.settings, settings_client=SettingsClient()).create(payload)
        await session.commit()
    stored = await fetch_task(tenant, task.id)
    assert stored.execution_snapshot_json == payload.execution_snapshot
    assert stored.snapshot_hash == payload.snapshot_hash


class _FailingNotifier:
    def __init__(self) -> None:
        self.calls = 0

    async def notify(self, purpose: str) -> None:
        assert purpose == "1"
        self.calls += 1
        raise RuntimeError("redis unavailable")


async def test_wakeup_hint_failure_does_not_lose_task(
    client: AsyncClient, tenant: TenantContext
) -> None:
    """wakeup hint 失败不影响提交：任务仍然落库，可由 PG 扫描推进。"""
    notifier = _FailingNotifier()
    app.state.wakeup_notifier = notifier
    try:
        payload = create_task_payload(tenant, idempotency_key="hint-fail").model_dump(mode="json")
        response = await client.post(
            "/internal/tasks", json=payload, headers=internal_service_headers(tenant.tenant_id)
        )
        assert response.status_code == 200, response.text
        task = await TaskClaimer(tenant.session_factory, tenant.settings).claim_one("poller")
        assert task is not None and str(task.id) == response.json()["data"]["task_id"]
        replay = await client.post(
            "/internal/tasks", json=payload, headers=internal_service_headers(tenant.tenant_id),
        )
        assert replay.status_code == 200 and replay.json()["data"] == response.json()["data"]
        assert notifier.calls == 1, "提示失败也只允许首次提交尝试唤醒"
        assert await _task_count(tenant, tenant.tenant_id) == 1
    finally:
        app.state.wakeup_notifier = None


async def _task_count(tenant: TenantContext, tenant_id: str) -> int:
    async with tenant.session_factory() as session, session.begin():
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(TaskExecution)
                    .where(TaskExecution.tenant_id == tenant_id)
                )
            ).scalar_one()
        )


async def test_task_creation_freezes_egress_activation_from_trusted_settings(tenant: TenantContext):
    from muad_contracts.platform_settings import PlatformSettingsSnapshot
    class SettingsClient:
        calls = 0
        async def fetch_snapshot(self, **kwargs):
            self.calls += 1
            return PlatformSettingsSnapshot(1, {'egress': {'enabled': True, 'rules_json': '[]'}})
    source = SettingsClient()
    async with tenant.session_factory() as session:
        task = await TaskService(session, tenant.settings, settings_client=source).create(
            create_task_payload(tenant, idempotency_key='egress-frozen'))
        await session.commit()
    assert source.calls == 1
    assert task.execution_snapshot_json['egress_enabled'] is True
    from muad_contracts.snapshot import snapshot_hash
    assert task.snapshot_hash == snapshot_hash(task.execution_snapshot_json)


async def test_webchat_route_keeps_one_local_inbox_row(
    tenant: TenantContext,
) -> None:
    route = DeliveryRouteInput(
        channel="WEBCHAT", bot_id="web-bot", external_user_id="web-user"
    )
    async with tenant.session_factory() as session:
        task = await TaskService(session, tenant.settings).create(
            create_task_payload(
                tenant, idempotency_key="web-inbox", delivery_route=route
            )
        )
        await session.commit()
    row = await _delivery_row(tenant, task.id)
    assert row is not None and row.status == "PENDING"
    assert row.delivery_route_id == task.immediate_route_id
    assert [event.event_type for event in await fetch_events(tenant, task.id)] == ["QUEUED"]
