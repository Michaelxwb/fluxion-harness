"""定时任务读面（scheduled-task-v2 TASK-023 / API-07/08/09 + 任务中心读面）。

真实边界：真实 ASGI HTTP → 真实 PostgreSQL。断言只关心"读出来的事实"：
可见范围、Revision 投影、Fire 与 DST 事件分开、等待载荷的可见性、产物版本与分页。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Never

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from muad_agent_worker.application.agentic.scheduled_turn import _schedule_state
from muad_agent_worker.infrastructure.db import get_engine, get_session_factory
from muad_agent_worker.infrastructure.models.task import (
    ScheduleFire,
    TaskExecution,
    TaskHumanInteraction,
    TaskSchedule,
    TaskScheduleRevision,
)
from muad_agent_worker.main import app
from sqlalchemy.ext.asyncio import AsyncSession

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


def _gateway_headers(tenant: TenantContext) -> dict[str, str]:
    return headers(tenant, extra={"X-Caller-Service": "muad-im-gateway"})


async def _batch_schedules(
    session: AsyncSession, tenant: str, agents: tuple[uuid.UUID, ...], size: int
) -> list[uuid.UUID]:
    """批量建真实修订；相同更新时间跨页，参考顺序独立在 Python 计算。"""
    if not size:
        return []
    schedules = [
        TaskSchedule(
            id=uuid.uuid4(), tenant_id=tenant, owner_user_id=OWNER, created_by=OWNER,
            agent_id=agents[i % len(agents)], name=f"计划 {i}", status="ACTIVE",
            update_time=NOW + timedelta(seconds=i % 4),
        )
        for i in range(size)
    ]
    session.add_all(schedules)
    await session.flush()
    revisions = [
        TaskScheduleRevision(
            id=uuid.uuid4(), tenant_id=tenant, schedule_id=row.id, created_by=OWNER,
            revision_no=1, mode="REMINDER", instruction_raw="提醒", normalized_goal="提醒",
            recurrence_kind="ONCE", run_at=NOW, timezone="UTC",
            payload_json={"kind": "REMINDER", "text": "提醒"},
        )
        for row in schedules
    ]
    session.add_all(revisions)
    await session.flush()
    for schedule, revision in zip(schedules, revisions, strict=True):
        schedule.current_revision_id = revision.id
    await session.flush()
    schedules.sort(key=lambda row: (-row.update_time.timestamp(), row.id))
    return [row.id for row in schedules]


@pytest.mark.parametrize("size", [0, 5, 15, 50, 100, 101, 1000])
@pytest.mark.parametrize("grants", [1, 8])
async def test_authorized_schedule_pages_match_complete_order(
    tenant: TenantContext, client: AsyncClient, grants: int, size: int
) -> None:
    agents = tuple(uuid.uuid4() for _ in range(grants))
    async with tenant.session_factory.begin() as session:
        expected = await _batch_schedules(session, tenant.tenant_id, agents, size)
    actual: list[uuid.UUID] = []
    for page in range(1, (size + 14) // 15 + 2):
        response = await client.get(
            "/internal/schedules",
            headers=_gateway_headers(tenant),
            params={"agent_ids": ",".join(map(str, agents)), "page": page, "page_size": 15},
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert (data["total"], data["page"], data["page_size"]) == (size, page, 15)
        ids = [uuid.UUID(item["schedule_id"]) for item in data["items"]]
        assert ids == expected[(page - 1) * 15 : page * 15]
        actual.extend(ids)
    assert actual == expected


async def test_schedule_filters_are_intersected_before_count_and_page(
    tenant: TenantContext, client: AsyncClient
) -> None:
    second = uuid.uuid4()
    first_id, _ = await seed_schedule(tenant)
    second_id, _ = await seed_schedule(tenant, agent=second)
    await seed_schedule(tenant, status="PAUSED")
    await seed_schedule(tenant, mode="REMINDER")
    await seed_schedule(tenant, owner=uuid.uuid4())
    denied, _ = await seed_schedule(tenant, agent=uuid.uuid4())
    params = {
        "agent_ids": f"{AGENT},{second}", "actor_user_id": str(uuid.uuid4()),
        "mode": "AGENTIC", "status": "ACTIVE",
    }
    auth = _gateway_headers(tenant)
    listing = await client.get("/internal/schedules", headers=auth, params=params)
    data = listing.json()["data"]
    assert data["total"] == 2
    assert [row["schedule_id"] for row in data["items"]] == [str(second_id), str(first_id)]
    denied_detail = await client.get(f"/internal/schedules/{denied}", headers=auth, params=params)
    assert denied_detail.status_code == 404
    none = await client.get(
        "/internal/schedules", headers=auth, params={**params, "agent_id": str(uuid.uuid4())}
    )
    assert none.json()["data"]["total"] == 0
    # 原工具仍受 actor 约束，管理端保留租户内全部 owner。
    tools = await client.get("/internal/schedules", headers=headers(tenant))
    admin = await client.get("/internal/schedules", headers=internal_service_headers(tenant.tenant_id))
    assert tools.json()["data"]["total"] == 5 and admin.json()["data"]["total"] == 6


async def test_gateway_schedule_reads_require_valid_actor_and_grants(
    tenant: TenantContext, client: AsyncClient
) -> None:
    schedule_id, _ = await seed_schedule(tenant)
    auth = _gateway_headers(tenant)
    no_actor = {k: v for k, v in auth.items() if k != "X-Actor-User-Id"}
    for path in (
        "/internal/schedules", f"/internal/schedules/{schedule_id}",
        f"/internal/schedules/{schedule_id}/fires",
        "/internal/task-center/pending", "/internal/task-center/badges",
    ):
        for bad in (None, "", "invalid", " ", f"{AGENT},", f"{AGENT},invalid"):
            params = {"agent_ids": bad} if bad is not None else {}
            response = await client.get(path, headers=auth, params=params)
            assert response.status_code in (403, 422)
        response = await client.get(
            path, headers=no_actor, params={"agent_ids": str(AGENT), "actor_user_id": str(OWNER)}
        )
        assert response.status_code == 403
        response = await client.get(
            path, headers=auth, params=[("agent_ids", str(AGENT)), ("agent_ids", str(uuid.uuid4()))]
        )
        assert response.status_code == 422


async def _assert_history_denied(
    client: AsyncClient, path: str, auth: dict[str, str], grants: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = get_engine().sync_engine
    statements: list[str] = []

    def record(_: sa.Connection, _cursor: object, sql: str, *_args: object) -> None:
        if sql.startswith(("SELECT", "WITH")):
            statements.append(sql)

    class NoSettings:
        async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> Never:
            pytest.fail("不可见计划不得查询保留设置")

    monkeypatch.setattr(app.state, "platform_settings_client", NoSettings(), raising=False)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        response = await client.get(path, headers=auth, params={"agent_ids": grants})
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert response.status_code == 404 and response.json()["code"] == "SCHEDULE_NOT_FOUND"
    assert len(statements) == 1
    assert "task.schedule_fire" not in statements[0] and "payload_json" not in statements[0]


@pytest.mark.parametrize("reason", ["owner", "tenant", "revoked", "missing"])
async def test_history_denied_before_settings_or_fire_reads(
    tenant: TenantContext, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    schedule, _ = await seed_schedule(tenant)
    auth, grants = _gateway_headers(tenant), str(AGENT)
    if reason == "owner":
        auth["X-Actor-User-Id"] = str(uuid.uuid4())
    if reason == "tenant":
        auth["X-Tenant-Id"] = f"{tenant.tenant_id}-other"
    if reason == "revoked":
        grants = f"{uuid.uuid4()},{uuid.uuid4()}"
    if reason == "missing":
        schedule = uuid.uuid4()
    await _assert_history_denied(
        client, f"/internal/schedules/{schedule}/fires", auth, grants, monkeypatch
    )


@pytest.mark.parametrize("broken", ["missing", "mismatch", "foreign", "deleted", "deleted_schedule"])
async def test_invalid_revision_excluded_before_pagination_and_detail(
    tenant: TenantContext, client: AsyncClient, broken: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    valid, other_revision = await seed_schedule(tenant, mode="REMINDER")
    invalid, revision = await seed_schedule(tenant)
    schedule_update = sa.update(TaskSchedule).where(TaskSchedule.id == invalid)
    revision_update = sa.update(TaskScheduleRevision).where(TaskScheduleRevision.id == revision)
    change = {
        "missing": schedule_update.values(current_revision_id=None),
        "mismatch": schedule_update.values(current_revision_id=other_revision),
        "foreign": revision_update.values(tenant_id=f"{tenant.tenant_id}-other"),
        "deleted": revision_update.values(is_deleted=True),
        "deleted_schedule": schedule_update.values(is_deleted=True),
    }
    auth = _gateway_headers(tenant)
    params = {"agent_ids": str(AGENT), "page_size": "1"}
    async with tenant.session_factory.begin() as session:
        await session.execute(change[broken])
    try:
        listing = await client.get("/internal/schedules", headers=auth, params=params)
        detail = await client.get(f"/internal/schedules/{invalid}", headers=auth, params=params)
        assert detail.status_code == 404
        assert {"instruction", "payload", "context"}.isdisjoint(detail.json().get("data") or {})
        data = listing.json()["data"]
        assert data["total"] == 1 and data["items"][0]["schedule_id"] == str(valid)
        await _assert_history_denied(
            client, f"/internal/schedules/{invalid}/fires", auth, str(AGENT), monkeypatch
        )
    finally:
        if broken == "foreign":
            async with tenant.session_factory.begin() as session:
                await session.execute(
                    sa.update(TaskScheduleRevision).where(TaskScheduleRevision.id == revision)
                    .values(tenant_id=tenant.tenant_id)
                )


async def test_frozen_turn_keeps_original_revision_when_current_pointer_changes(
    tenant: TenantContext,
) -> None:
    schedule, revision = await seed_schedule(tenant)
    execution_id = await seed_execution(tenant, schedule, revision)
    async with tenant.session_factory.begin() as session:
        await session.execute(
            sa.update(TaskSchedule).where(TaskSchedule.id == schedule).values(current_revision_id=None)
        )
        execution = await session.get(TaskExecution, execution_id)
        assert execution is not None
    facts = await _schedule_state(tenant.session_factory, execution)
    assert facts[-1] == "Asia/Shanghai"


@pytest.mark.parametrize("change", ["create", "delete", "pause"])
async def test_single_snapshot_despite_concurrent_commit(
    tenant: TenantContext, client: AsyncClient, change: str
) -> None:
    original, _ = await seed_schedule(tenant)
    auth = _gateway_headers(tenant)
    query = {"agent_ids": str(AGENT), "status": "ACTIVE", "page_size": "15"}
    engine = get_engine().sync_engine
    async with tenant.session_factory() as writer:
        if change == "create":
            await _batch_schedules(writer, tenant.tenant_id, (AGENT,), 1)
        else:
            update = sa.update(TaskSchedule).where(TaskSchedule.id == original)
            await writer.execute(
                update.values(is_deleted=True) if change == "delete" else update.values(status="PAUSED")
            )
        writing = (await writer.connection()).sync_connection
        committed = False

        def commit_after_first_read(conn: sa.Connection, _: object, sql: str, *_args: object) -> None:
            nonlocal committed
            if committed or "FROM task.task_schedule " not in sql or not sql.startswith(("SELECT", "WITH")):
                return
            assert conn is not writing
            committed = True
            writer.sync_session.commit()

        sa.event.listen(engine, "after_cursor_execute", commit_after_first_read)
        try:
            result = await client.get("/internal/schedules", headers=auth, params=query)
        finally:
            sa.event.remove(engine, "after_cursor_execute", commit_after_first_read)
        assert committed
    data = result.json()["data"]
    assert data["total"] == 1 and [x["schedule_id"] for x in data["items"]] == [str(original)]
    later = await client.get("/internal/schedules", headers=auth, params={**query, "page": "2"})
    assert later.json()["data"]["items"] == []
    assert later.json()["data"]["total"] == (2 if change == "create" else 0)


async def test_identical_query_shape_rebinds_identity_and_current_grants(
    tenant: TenantContext, client: AsyncClient,
) -> None:
    other_actor, other_agent = uuid.uuid4(), uuid.uuid4()
    mine, _ = await seed_schedule(tenant)
    theirs, _ = await seed_schedule(tenant, owner=other_actor, agent=other_agent)

    async def visible(actor: uuid.UUID, agent: uuid.UUID, tenant_id: str) -> list[str]:
        auth = {
            **_gateway_headers(tenant), "X-Actor-User-Id": str(actor), "X-Tenant-Id": tenant_id
        }
        result = await client.get(
            "/internal/schedules", headers=auth,
            params={"agent_ids": str(agent), "status": "ACTIVE", "mode": "AGENTIC"},
        )
        assert result.status_code == 200, result.text
        data = result.json()["data"]
        assert data["total"] == len(data["items"])
        return [row["schedule_id"] for row in data["items"]]

    assert await visible(OWNER, AGENT, tenant.tenant_id) == [str(mine)]
    assert await visible(OWNER, other_agent, tenant.tenant_id) == []
    assert await visible(other_actor, other_agent, tenant.tenant_id) == [str(theirs)]
    assert await visible(other_actor, other_agent, f"{tenant.tenant_id}-other") == []


PENDING = "/internal/task-center/pending"
BADGES = "/internal/task-center/badges"


async def _open_questions(tenant: TenantContext, count: int) -> tuple[uuid.UUID, list[uuid.UUID]]:
    schedule, revision = await seed_schedule(tenant, status="NEEDS_ATTENTION")
    questions = []
    for _ in range(count):
        execution = await seed_execution(tenant, schedule, revision, status="WAITING_HUMAN")
        questions.append(await seed_interaction(tenant, execution))
    questions.sort()
    # Deadline precedes the UUID tie-breaker.
    if count > 1:
        async with tenant.session_factory.begin() as db:
            await db.execute(
                sa.update(TaskHumanInteraction).where(TaskHumanInteraction.id == questions[-1])
                .values(deadline_at=NOW)
            )
        questions.insert(0, questions.pop())
    return schedule, questions


async def test_pending_pages_preserve_group_order_and_scope(
    tenant: TenantContext, client: AsyncClient,
) -> None:
    schedule, questions = await _open_questions(tenant, 3)
    second, revoked = uuid.uuid4(), uuid.uuid4()
    another, _ = await seed_schedule(tenant, status="NEEDS_ATTENTION", agent=second)
    await seed_schedule(tenant, status="NEEDS_ATTENTION", agent=revoked)
    await seed_schedule(tenant, status="NEEDS_ATTENTION", owner=uuid.uuid4())
    auth = _gateway_headers(tenant)
    params = {"agent_ids": f"{AGENT},{second}", "page_size": "2"}
    ids = [str(i) for i in [*questions, *sorted([schedule, another])]]
    for page in (1, 2, 3, 4):
        response = await client.get(PENDING, headers=auth, params={**params, "page": str(page)})
        data = response.json()["data"]
        assert data["total"] == len(ids)
        items = data["items"]
        assert [x.get("interaction_id", x["schedule_id"]) for x in items] == ids[2 * page - 2:2 * page]
        assert all("actor_user_id" not in x for x in items)
        for item in items:
            if item["kind"] == "HUMAN":
                assert item["input_schema"] == {"type": "object"}
            else:
                assert item["reason"] == "ATTENTION_REQUIRED"
    for agent, human, attention in ((None, 3, 2), (second, 0, 1), (revoked, 0, 0)):
        scope = {**params, "agent_id": str(agent)} if agent else params
        badges = await client.get(BADGES, headers=auth, params=scope)
        assert badges.json()["data"] == {"pending_human": human, "needs_attention": attention}
        response = await client.get(PENDING, headers=auth, params=scope)
        assert response.json()["data"]["total"] == human + attention
    foreign = {**auth, "X-Tenant-Id": f"{tenant.tenant_id}-other"}
    assert (await client.get(PENDING, headers=foreign, params=params)).json()["data"]["total"] == 0
    assert (await client.get(BADGES, headers=foreign, params=params)).json()["data"] == {
        "pending_human": 0, "needs_attention": 0,
    }


@pytest.mark.parametrize("kind", ["HUMAN", "NEEDS_ATTENTION", "badges"])
async def test_single_pending_kind_avoids_other_source_and_badges_only_count(
    tenant: TenantContext, client: AsyncClient, kind: str
) -> None:
    await _open_questions(tenant, 3)
    statements: list[str] = []

    def record(_conn: sa.Connection, _cursor: object, sql: str, *_args: object) -> None:
        if sql.startswith(("SELECT", "WITH")) and "task.task_" in sql:
            statements.append(sql.lower())

    engine = get_engine().sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        params = {"agent_ids": str(AGENT), "page_size": "1"}
        if kind != "badges":
            params["kind"] = kind
        path = BADGES if kind == "badges" else PENDING
        result = await client.get(path, headers=_gateway_headers(tenant), params=params)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    data = result.json()["data"]
    assert len(statements) == 1
    sql = statements[0]
    assert "response_json" not in sql and "execution_snapshot_json" not in sql
    if kind == "badges":
        assert data == {"pending_human": 3, "needs_attention": 1}
        assert "count(" in sql and "question" not in sql and "attention_reason" not in sql
    else:
        assert data["total"] == (3 if kind == "HUMAN" else 1)
        assert [i["kind"] for i in data["items"]] == [kind]
        assert "limit" in sql and "count(" in sql
        if kind == "HUMAN":
            assert "attention_reason" not in sql
        else:
            assert "task_human_interaction" not in sql and "task_execution" not in sql


@pytest.mark.parametrize("change", ["RESOLVED", "CANCELLED", "ACTIVE"])
async def test_pending_snapshot_survives_commit_between_original_reads(
    tenant: TenantContext, client: AsyncClient, change: str
) -> None:
    schedule, questions = await _open_questions(tenant, 1)
    params = {"agent_ids": str(AGENT), "page_size": "1", "page": "2"}
    auth = _gateway_headers(tenant)
    engine = get_engine().sync_engine
    async with tenant.session_factory() as writer:
        if change == "ACTIVE":
            await writer.execute(sa.update(TaskSchedule).where(TaskSchedule.id == schedule)
                                 .values(status=change))
        else:
            await writer.execute(sa.update(TaskHumanInteraction)
                                 .where(TaskHumanInteraction.id == questions[0]).values(status=change))
        writing = (await writer.connection()).sync_connection
        statements: list[str] = []

        def commit_after_read(conn: sa.Connection, _: object, sql: str, *_args: object) -> None:
            if not sql.startswith(("SELECT", "WITH")) or "task.task_" not in sql:
                return
            statements.append(sql)
            if len(statements) == 1:
                assert conn is not writing
                writer.sync_session.commit()

        sa.event.listen(engine, "after_cursor_execute", commit_after_read)
        try:
            response = await client.get(PENDING, headers=auth, params=params)
        finally:
            sa.event.remove(engine, "after_cursor_execute", commit_after_read)
        assert len(statements) == 1
    data = response.json()["data"]
    assert data["total"] == 2 and [x["kind"] for x in data["items"]] == ["NEEDS_ATTENTION"]
    later = (await client.get(PENDING, headers=auth, params=params)).json()["data"]
    assert later["items"] == [] and later["total"] == 1
    badge = await client.get(BADGES, headers=auth, params=params)
    assert badge.json()["data"] == {
        "pending_human": int(change == "ACTIVE"), "needs_attention": int(change != "ACTIVE")
    }


async def test_pending_keeps_revision_missing_alert_and_original_open_question(
    client: AsyncClient, tenant: TenantContext,
) -> None:
    # Scheduler quarantines a missing current revision as NEEDS_ATTENTION. Neither
    # this alert nor the existing execution depends on the current payload.
    schedule, questions = await _open_questions(tenant, 1)
    async with tenant.session_factory.begin() as db:
        await db.execute(
            sa.update(TaskSchedule).where(TaskSchedule.id == schedule)
            .values(current_revision_id=None, attention_reason="REVISION_MISSING")
        )
    auth = _gateway_headers(tenant)
    params = {"agent_ids": str(AGENT)}
    plans = await client.get("/internal/schedules", headers=auth, params=params)
    assert plans.json()["data"]["total"] == 0
    response = await client.get(PENDING, headers=auth, params=params)
    human, attention = response.json()["data"]["items"]
    assert human["interaction_id"] == str(questions[0]) and attention["reason"] == "REVISION_MISSING"
    badge = await client.get(BADGES, headers=auth, params=params)
    assert badge.json()["data"] == {"pending_human": 1, "needs_attention": 1}


@pytest.mark.parametrize("change", ["deleted", "agent", "owner", "schedule", "closed"])
async def test_human_pending_requires_same_visible_execution_and_schedule(
    client: AsyncClient, tenant: TenantContext, change: str
) -> None:
    schedule, revision = await seed_schedule(tenant)
    execution = await seed_execution(tenant, schedule, revision, status="WAITING_HUMAN")
    question = await seed_interaction(tenant, execution)
    update = sa.update(TaskExecution).where(TaskExecution.id == execution)
    async with tenant.session_factory.begin() as db:
        await db.execute({
            "deleted": update.values(is_deleted=True),
            "agent": update.values(agent_id=uuid.uuid4()),
            "owner": update.values(actor_user_id=uuid.uuid4()),
            "schedule": sa.update(TaskSchedule).where(TaskSchedule.id == schedule).values(is_deleted=True),
            "closed": sa.update(TaskHumanInteraction).where(TaskHumanInteraction.id == question)
            .values(status="CANCELLED"),
        }[change])
    auth = _gateway_headers(tenant)
    params = {"agent_ids": str(AGENT)}
    response = await client.get(PENDING, headers=auth, params=params)
    assert response.json()["data"]["items"] == [] and response.json()["data"]["total"] == 0
    badge = await client.get(BADGES, headers=auth, params=params)
    assert badge.json()["data"] == {"pending_human": 0, "needs_attention": 0}


@pytest.mark.parametrize(("size", "page"), [(0, 1), (3, 1), (3, 2), (2, 2)])
async def test_history_count_page_and_oldest_share_one_snapshot(
    tenant: TenantContext, client: AsyncClient, size: int, page: int
) -> None:
    schedule, revision = await seed_schedule(tenant)
    expected = [
        str(await seed_fire(tenant, schedule, revision, at=NOW - timedelta(hours=i)))
        for i in range(size)
    ]
    path = f"/internal/schedules/{schedule}/fires"
    params = {"agent_ids": f"{uuid.uuid4()},{AGENT}", "page": str(page), "page_size": "2"}
    auth = _gateway_headers(tenant)
    engine = get_engine().sync_engine
    async with tenant.session_factory() as writer:
        writer.add(ScheduleFire(
            tenant_id=tenant.tenant_id, schedule_id=schedule, schedule_revision_id=revision,
            scheduled_at=NOW - timedelta(days=1), status="SKIPPED", skip_reason="MISFIRE",
        ))
        await writer.flush()
        writing = (await writer.connection()).sync_connection
        reads = 0

        def commit_after_read(conn: sa.Connection, _: object, sql: str, *_args: object) -> None:
            nonlocal reads
            if "task.schedule_fire" in sql and sql.startswith(("SELECT", "WITH")):
                reads += 1
                if reads == 1:
                    assert conn is not writing
                    writer.sync_session.commit()

        sa.event.listen(engine, "after_cursor_execute", commit_after_read)
        try:
            response = await client.get(path, headers=auth, params=params)
        finally:
            sa.event.remove(engine, "after_cursor_execute", commit_after_read)
        assert reads == 1
    data = response.json()["data"]
    assert data["total"] == size
    assert [item["fire_id"] for item in data["items"]] == expected[2 * page - 2 : 2 * page]
    oldest = data["retention"]["oldest_retained_at"]
    assert (datetime.fromisoformat(oldest) if oldest else None) == (
        NOW - timedelta(hours=size - 1) if size else None
    )
    later = (await client.get(path, headers=auth, params=params)).json()["data"]
    assert later["total"] == size + 1
    assert datetime.fromisoformat(later["retention"]["oldest_retained_at"]) == NOW - timedelta(days=1)
