"""定时任务读面（scheduled-task-v2 TASK-023 / API-07/08/09 + 任务中心读面）。

真实边界：真实 ASGI HTTP → 真实 PostgreSQL。断言只关心"读出来的事实"：
可见范围、Revision 投影、Fire 与 DST 事件分开、等待载荷的可见性、产物版本与分页。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from muad_agent_worker.infrastructure.db import get_session_factory
from muad_agent_worker.infrastructure.models.task import (
    ScheduleFire,
    TaskExecution,
    TaskHumanInteraction,
    TaskSchedule,
    TaskScheduleRevision,
)

from agent_worker.conftest import TenantContext
from agent_worker.helpers import internal_service_headers

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
HASH = "sha256:" + "a" * 64
OWNER = uuid.uuid4()
AGENT = uuid.uuid4()


def headers(
    tenant: TenantContext,
    *,
    actor: uuid.UUID = OWNER,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    return internal_service_headers(
        tenant.tenant_id, **{"X-Actor-User-Id": str(actor), **(extra or {})}
    )


async def seed_schedule(
    tenant: TenantContext,
    *,
    status: str = "ACTIVE",
    mode: str = "AGENTIC",
    delivery_intent: str = "NONE",
    owner: uuid.UUID = OWNER,
    agent: uuid.UUID = AGENT,
    attention_reason: str | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    schedule_id, revision_id = uuid.uuid4(), uuid.uuid4()
    payload: dict[str, Any] = {
        "kind": "AGENT_TURN",
        "prompt": "汇总客户数据",
        "tools_allow": ["MCP:crm:customer.report"],
        "budget_ref": "platform",
    }
    if mode == "REMINDER":
        payload = {"kind": "REMINDER", "text": "开会"}
    elif mode == "SKILL":
        payload = {
            "kind": "SKILL_PLAN",
            "skill_id": str(uuid.uuid4()),
            "input": {},
            "argv": [],
            "window": {"kind": "DAY", "offset": 0},
        }
    async with tenant.session_factory() as session, session.begin():
        schedule = TaskSchedule(
            id=schedule_id,
            tenant_id=tenant.tenant_id,
            owner_user_id=owner,
            agent_id=agent,
            name="A 客户周报",
            status=status,
            config_version=3,
            next_fire_at=NOW + timedelta(days=1),
            attention_reason=attention_reason,
            attention_since=NOW if attention_reason else None,
            created_by=owner,
        )
        session.add(schedule)
        await session.flush()
        session.add(
            TaskScheduleRevision(
                id=revision_id,
                tenant_id=tenant.tenant_id,
                schedule_id=schedule_id,
                revision_no=2,
                mode=mode,
                instruction_raw="每周一给 A 客户发周报",
                normalized_goal="汇总 A 客户上周数据",
                recurrence_kind="CRON",
                cron_expr="0 9 * * 1",
                timezone="Asia/Shanghai",
                schedule_policy={"concurrency_policy": "QUEUE"},
                context_json={"parameters": {"customer": "A"}, "output": {"format": "markdown"}},
                payload_kind={"REMINDER": "REMINDER", "SKILL": "SKILL_PLAN", "AGENTIC": "AGENT_TURN"}[mode],
                payload_json=payload,
                session_target="isolated",
                tools_policy_json={
                    "tools_allow": payload.get("tools_allow", []) if mode == "AGENTIC" else []
                },
                delivery_intent=delivery_intent,
                preflight_json={},
                created_by=owner,
            )
        )
        await session.flush()
        schedule.current_revision_id = revision_id
    return schedule_id, revision_id


async def seed_fire(
    tenant: TenantContext,
    schedule_id: uuid.UUID,
    revision_id: uuid.UUID,
    *,
    at: datetime,
    status: str = "SKIPPED",
    skip_reason: str | None = "MISFIRE",
    missed_count: int = 2,
    execution_id: uuid.UUID | None = None,
) -> uuid.UUID:
    fire_id = uuid.uuid4()
    async with tenant.session_factory() as session, session.begin():
        session.add(
            ScheduleFire(
                id=fire_id,
                tenant_id=tenant.tenant_id,
                schedule_id=schedule_id,
                schedule_revision_id=revision_id,
                scheduled_at=at,
                status=status,
                skip_reason=skip_reason,
                missed_count=missed_count,
                execution_id=execution_id,
            )
        )
    return fire_id


async def seed_execution(
    tenant: TenantContext,
    schedule_id: uuid.UUID,
    revision_id: uuid.UUID,
    *,
    status: str = "QUEUED",
    wait_kind: str | None = None,
    wait_payload: dict[str, Any] | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> uuid.UUID:
    execution_id = uuid.uuid4()
    async with tenant.session_factory() as session, session.begin():
        session.add(
            TaskExecution(
                id=execution_id,
                tenant_id=tenant.tenant_id,
                schedule_id=schedule_id,
                schedule_revision_id=revision_id,
                scheduled_at=NOW,
                agent_id=AGENT,
                actor_user_id=OWNER,
                task_type="AGENTIC",
                trigger_type="SCHEDULED",
                status=status,
                wait_kind=wait_kind,
                wait_payload_json=wait_payload,
                input_json={},
                execution_snapshot_json={"schema_version": 4},
                snapshot_hash=HASH,
                snapshot_bytes=2048,
                idempotency_key=f"k-{execution_id}",
                started_at=started_at,
                finished_at=finished_at,
            )
        )
    return execution_id


async def seed_interaction(
    tenant: TenantContext, execution_id: uuid.UUID, *, status: str = "OPEN"
) -> uuid.UUID:
    interaction_id = uuid.uuid4()
    async with tenant.session_factory() as session, session.begin():
        session.add(
            TaskHumanInteraction(
                id=interaction_id,
                tenant_id=tenant.tenant_id,
                execution_id=execution_id,
                owner_user_id=OWNER,
                agent_id=AGENT,
                interaction_type="INPUT",
                status=status,
                question="请选择客户",
                input_schema={"type": "object"},
                deadline_at=NOW + timedelta(hours=1),
            )
        )
    return interaction_id


async def seed_delivery(
    tenant: TenantContext,
    execution_id: uuid.UUID,
    *,
    target_key: str,
    delivered_at: datetime | None,
    status: str = "DELIVERED",
    tenant_id: str | None = None,
) -> uuid.UUID:
    delivery_id = uuid.uuid4()
    message_key = f"execution:{execution_id}:final"
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO runtime.message_delivery "
                "(id, tenant_id, owner_type, owner_id, message_key, kind, target_key, "
                " route_json, payload_json, status, delivered_at, is_deleted) "
                "VALUES (:id, :tenant, 'TASK', :execution, :message_key, 'TASK_RESULT', "
                " :target_key, CAST('{}' AS jsonb), CAST('{}' AS jsonb), :status, "
                " :delivered_at, false)"
            ),
            {
                "id": delivery_id,
                "tenant": tenant_id or tenant.tenant_id,
                "execution": execution_id,
                "message_key": message_key,
                "target_key": target_key,
                "status": status,
                "delivered_at": delivered_at,
            },
        )
    return delivery_id


async def seed_artifact(
    tenant: TenantContext,
    execution_id: uuid.UUID,
    *,
    logical_file_id: uuid.UUID,
    version: int = 1,
    tenant_id: str | None = None,
    attempt: int = 0,
) -> uuid.UUID:
    artifact_id = uuid.uuid4()
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO runtime.artifact "
                "(id, tenant_id, run_id, task_id, artifact_type, storage_key, media_type, "
                " size, checksum, metadata_json, logical_file_id, version, is_deleted) "
                "VALUES (:id, :tenant, NULL, :task, 'OUTPUT', :key, 'text/markdown', 12, "
                " :checksum, jsonb_build_object('attempt', CAST(:attempt AS int)), :logical, :version, false)"
            ),
            {
                "id": artifact_id,
                "tenant": tenant_id or tenant.tenant_id,
                "task": execution_id,
                "key": f"tasks/{tenant_id or tenant.tenant_id}/{execution_id}/{artifact_id}/v{version}",
                "checksum": HASH,
                "logical": logical_file_id,
                "version": version,
                "attempt": attempt,
            },
        )
    return artifact_id


async def test_detail_projects_the_current_revision(tenant: TenantContext, client: AsyncClient) -> None:
    schedule_id, _ = await seed_schedule(tenant)

    response = await client.get(f"/internal/schedules/{schedule_id}", headers=headers(tenant))

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["revision_no"] == 2
    assert data["mode"] == "AGENTIC"
    assert data["timezone"] == "Asia/Shanghai"
    assert data["config_version"] == 3
    assert data["dependencies"] == ["MCP:crm:customer.report"]
    assert data["payload"]["kind"] == "AGENT_TURN"
    assert data["session_target"] == "isolated"
    assert data["tools_allow"] == ["MCP:crm:customer.report"]
    assert data["budget_source"] == "PLATFORM"
    assert data["budget"] is None, "预算数值来自平台设置，不在 Revision 里复制"
    assert data["memory_mode"] == "READ_ONLY"
    assert data["delivery_intent"] == "NONE"
    assert data["policy"]["concurrency_policy"] == "QUEUE"
    assert data["context"]["parameters"] == {"customer": "A"}


async def test_list_reports_mode_last_fire_and_pending_human(
    tenant: TenantContext, client: AsyncClient
) -> None:
    schedule_id, revision_id = await seed_schedule(tenant)
    await seed_fire(tenant, schedule_id, revision_id, at=NOW)
    execution_id = await seed_execution(
        tenant, schedule_id, revision_id, status="WAITING_HUMAN", wait_kind=None
    )
    await seed_interaction(tenant, execution_id)

    response = await client.get("/internal/schedules", headers=headers(tenant))

    assert response.status_code == 200, response.text
    item = response.json()["data"]["items"][0]
    assert item["mode"] == "AGENTIC"
    assert item["timezone"] == "Asia/Shanghai"
    assert item["last_fire"]["status"] == "SKIPPED"
    assert item["last_fire"]["missed_count"] == 2
    assert item["pending_human"] is True
    assert item["needs_attention"] is False


async def test_fire_history_keeps_dst_events_apart_from_fires(
    tenant: TenantContext, client: AsyncClient
) -> None:
    schedule_id, revision_id = await seed_schedule(tenant)
    await seed_fire(tenant, schedule_id, revision_id, at=NOW)
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO task.task_event "
                "(tenant_id, entity_type, entity_id, seq, event_type, payload_json, occurred_at) "
                "VALUES (:tenant, 'SCHEDULE', :schedule, 1, 'DST_GAP_SKIPPED', "
                "CAST(:payload AS jsonb), :at)"
            ),
            {
                "tenant": tenant.tenant_id,
                "schedule": schedule_id,
                "payload": '{"local_date": "2026-03-08", "local_time": "02:30:00"}',
                "at": NOW,
            },
        )

    response = await client.get(
        f"/internal/schedules/{schedule_id}/fires", headers=headers(tenant)
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert [item["status"] for item in data["items"]] == ["SKIPPED"]
    assert data["items"][0]["duration_ms"] is None
    assert data["items"][0]["artifact_count"] == 0
    assert [event["event_type"] for event in data["dst_events"]] == ["DST_GAP_SKIPPED"]
    assert data["dst_events"][0]["local_date"] == "2026-03-08"


async def test_fire_history_returns_end_to_end_duration_and_artifact_count(
    tenant: TenantContext, client: AsyncClient
) -> None:
    schedule_id, revision_id = await seed_schedule(tenant)
    execution_id = await seed_execution(
        tenant,
        schedule_id,
        revision_id,
        status="COMPLETED",
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=2),
    )
    await seed_fire(
        tenant,
        schedule_id,
        revision_id,
        at=NOW,
        status="EXECUTION_CREATED",
        skip_reason=None,
        missed_count=0,
        execution_id=execution_id,
    )
    await seed_delivery(
        tenant,
        execution_id,
        target_key="WECOM:first",
        delivered_at=NOW + timedelta(seconds=12),
    )
    await seed_delivery(
        tenant,
        execution_id,
        target_key="WECOM:second",
        delivered_at=NOW + timedelta(seconds=10),
    )
    await seed_delivery(
        tenant,
        execution_id,
        target_key="WECOM:pending",
        delivered_at=None,
        status="PENDING",
    )
    await seed_delivery(
        tenant,
        execution_id,
        target_key="WECOM:other-tenant",
        delivered_at=NOW + timedelta(seconds=60),
        tenant_id="other-tenant",
    )

    logical_file_id = uuid.uuid4()
    await seed_artifact(tenant, execution_id, logical_file_id=logical_file_id, version=1)
    await seed_artifact(tenant, execution_id, logical_file_id=logical_file_id, version=2)
    await seed_artifact(tenant, execution_id, logical_file_id=uuid.uuid4(), version=1)
    await seed_artifact(tenant, execution_id, logical_file_id=uuid.uuid4(), attempt=1)
    await seed_artifact(
        tenant,
        execution_id,
        logical_file_id=uuid.uuid4(),
        tenant_id="other-tenant",
    )

    response = await client.get(
        f"/internal/schedules/{schedule_id}/fires", headers=headers(tenant)
    )

    assert response.status_code == 200, response.text
    item = response.json()["data"]["items"][0]
    assert item["execution_status"] == "COMPLETED"
    summary = item["delivery_summary"]
    assert summary["status"] == "MIXED"
    assert summary["intent_mismatch"] is True
    assert sorted(entry["status"] for entry in summary["items"]) == [
        "DELIVERED",
        "DELIVERED",
        "PENDING",
    ]
    assert "target_key" not in str(summary)
    assert item["duration_ms"] == 12_000, "取最后一个目标的 delivered_at，忽略 pending/其他租户"
    assert item["artifact_count"] == 2, "同一 logical_file_id 的多版本只算一个文件"

    detail = await client.get(f"/internal/schedules/{schedule_id}", headers=headers(tenant))
    last_fire = detail.json()["data"]["last_fire"]
    assert last_fire["execution_id"] == str(execution_id)
    assert last_fire["duration_ms"] == 12_000
    assert last_fire["artifact_count"] == 2


async def test_fire_duration_falls_back_to_finished_at_and_is_null_while_running(
    tenant: TenantContext, client: AsyncClient
) -> None:
    schedule_id, revision_id = await seed_schedule(tenant)
    completed = await seed_execution(
        tenant,
        schedule_id,
        revision_id,
        status="COMPLETED",
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=3),
    )
    await seed_fire(
        tenant,
        schedule_id,
        revision_id,
        at=NOW,
        status="EXECUTION_CREATED",
        skip_reason=None,
        missed_count=0,
        execution_id=completed,
    )
    running = await seed_execution(
        tenant,
        schedule_id,
        revision_id,
        status="RUNNING",
        started_at=NOW + timedelta(seconds=10),
        finished_at=None,
    )
    await seed_fire(
        tenant,
        schedule_id,
        revision_id,
        at=NOW + timedelta(seconds=10),
        status="EXECUTION_CREATED",
        skip_reason=None,
        missed_count=0,
        execution_id=running,
    )

    response = await client.get(
        f"/internal/schedules/{schedule_id}/fires", headers=headers(tenant)
    )

    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert [item["execution_status"] for item in items] == ["RUNNING", "COMPLETED"]
    assert items[0]["duration_ms"] is None, "运行中不能伪造耗时"
    assert items[0]["artifact_count"] == 0
    assert items[1]["duration_ms"] == 3_000, "无投递时回退到执行结束时间"


async def test_execution_detail_hides_wait_payload_outside_the_wait(
    tenant: TenantContext, client: AsyncClient
) -> None:
    schedule_id, revision_id = await seed_schedule(tenant)
    waiting = await seed_execution(
        tenant,
        schedule_id,
        revision_id,
        status="WAITING_EXTERNAL",
        wait_kind="ASYNC_OPERATION",
        wait_payload={
            "operations": [
                {"operation_id": str(uuid.uuid4()), "call_id": "c1", "status": "SUBMITTED"}
            ]
        },
    )
    resumed = await seed_execution(
        tenant,
        schedule_id,
        revision_id,
        status="QUEUED",
        wait_kind=None,
        wait_payload={"human_interaction_id": str(uuid.uuid4())},
    )

    shown = await client.get(f"/internal/executions/{waiting}", headers=headers(tenant))
    masked = await client.get(f"/internal/executions/{resumed}", headers=headers(tenant))

    assert shown.status_code == 200, shown.text
    assert shown.json()["data"]["wait_kind"] == "ASYNC_OPERATION"
    assert shown.json()["data"]["wait_payload"]["operations"]
    assert masked.status_code == 200, masked.text
    assert masked.json()["data"]["delivery_summary"]["status"] == "NOT_PUSHED"
    assert masked.json()["data"]["wait_kind"] is None
    assert masked.json()["data"]["wait_payload"] is None


async def test_execution_detail_lists_output_artifacts_with_version_and_checksum(
    tenant: TenantContext, client: AsyncClient
) -> None:
    schedule_id, revision_id = await seed_schedule(tenant)
    execution_id = await seed_execution(tenant, schedule_id, revision_id, status="COMPLETED")
    artifact_id = uuid.uuid4()
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO runtime.artifact "
                "(id, tenant_id, run_id, task_id, artifact_type, storage_key, media_type, size, "
                " checksum, metadata_json) "
                "VALUES (:id, :tenant, NULL, :task, 'OUTPUT', :key, 'text/markdown', 12, "
                " :checksum, CAST(:metadata AS jsonb))"
            ),
            {
                "id": artifact_id,
                "tenant": tenant.tenant_id,
                "task": execution_id,
                "key": f"tasks/{tenant.tenant_id}/{execution_id}/{artifact_id}/v1",
                "checksum": HASH,
                "metadata": '{"filename": "report.md", "attempt": 0}',
            },
        )

    response = await client.get(f"/internal/executions/{execution_id}", headers=headers(tenant))

    assert response.status_code == 200, response.text
    artifacts = response.json()["data"]["result_artifacts"]
    assert [(item["name"], item["version"], item["checksum"]) for item in artifacts] == [
        ("report.md", "1", HASH)
    ]


async def test_pending_mixes_human_and_attention_with_paging(
    tenant: TenantContext, client: AsyncClient
) -> None:
    schedule_id, revision_id = await seed_schedule(
        tenant, status="NEEDS_ATTENTION", attention_reason="TOOL_MISSING"
    )
    execution_id = await seed_execution(tenant, schedule_id, revision_id, status="WAITING_HUMAN")
    await seed_interaction(tenant, execution_id)

    response = await client.get(
        "/internal/task-center/pending", headers=headers(tenant), params={"page_size": 10}
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    kinds = sorted(item["kind"] for item in data["items"])
    assert kinds == ["HUMAN", "NEEDS_ATTENTION"]
    assert data["total"] == 2

    humans_only = await client.get(
        "/internal/task-center/pending", headers=headers(tenant), params={"kind": "HUMAN"}
    )
    assert [item["kind"] for item in humans_only.json()["data"]["items"]] == ["HUMAN"]

    badges = await client.get("/internal/task-center/badges", headers=headers(tenant))
    assert badges.json()["data"] == {"pending_human": 1, "needs_attention": 1}


async def test_read_surface_is_tenant_and_owner_scoped(
    tenant: TenantContext, client: AsyncClient
) -> None:
    schedule_id, _ = await seed_schedule(tenant)

    other_actor = await client.get(
        f"/internal/schedules/{schedule_id}", headers=headers(tenant, actor=uuid.uuid4())
    )
    other_tenant = await client.get(
        f"/internal/schedules/{schedule_id}", headers=headers(tenant, extra={"X-Tenant-Id": "other"})
    )

    assert other_actor.status_code == 404
    assert other_tenant.status_code in (400, 404)


async def test_page_size_above_the_cap_is_rejected(tenant: TenantContext, client: AsyncClient) -> None:
    over = await client.get(
        "/internal/schedules", headers=headers(tenant), params={"page_size": 101}
    )
    assert over.status_code == 422


@pytest.mark.parametrize(("raw", "expected"), [
    ("APPLIED", "UNKNOWN"), ("CANCELLED", "CANCELLED"), ("DELIVERING", "PENDING"),
    ("SENT", "DELIVERED"), ("DEGRADED", "DEGRADED"), (None, "UNKNOWN"),
])
async def test_delivery_evidence(raw: str | None, expected: str) -> None:
    from muad_common.task_delivery import delivery_summary

    rows = [{"delivery_intent": "PUSH", "status": raw}]
    assert delivery_summary(rows, has_outputs=False).status == expected
    silent = [{"delivery_intent": "PUSH", "result_status": "no_change"}]
    assert delivery_summary(silent, has_outputs=False).status == "SUPPRESSED"
    assert delivery_summary(silent, has_outputs=True).status == "UNKNOWN"
