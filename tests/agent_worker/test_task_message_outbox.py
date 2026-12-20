"""TASK-004：Task 成功终态的 `task.message_outbox` 与 Runtime 受理面。

真实边界：真实 PostgreSQL（终态事务、唯一约束、Schedule/Revision/Route 行）、真实
`write_terminal`、真实 `TaskMessageOutboxLoop`。Runtime 一侧用两种真实程度覆盖：

- 端点契约：真实 Runtime ASGI + 真实 `message_delivery` 表（幂等、owner/附件/路由校验）；
- 消费循环：脚本化 Runtime 客户端，只替换 HTTP 传输，状态仍全部落真库。

失败/取消不写 outbox、NONE 不写、无附件保留既有文本投递、路由失效置
`NEEDS_ATTENTION`、重放幂等都在这里。
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from muad_agent_core.skill import OutputFile, SkillExecutionResult, SkillExecutionStatus
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    Conversation,
    MessageDelivery,
    RunRecord,
)
from muad_agent_worker.application.delivery_routes import upsert_delivery_route
from muad_agent_worker.application.task_message_outbox import _result_text
from muad_agent_worker.application.terminal_tasks import TerminalChange, write_terminal
from muad_agent_worker.delivery.message_outbox import (
    OUTBOX_FAILED,
    TaskMessageOutboxLoop,
)
from muad_agent_worker.delivery.message_outbox_client import (
    MessageOutboxReceipt,
    MessageOutboxRejected,
)
from muad_agent_worker.infrastructure.models.task import (
    DeliveryRoute,
    TaskDelivery,
    TaskEvent,
    TaskExecution,
    TaskMessageOutbox,
    TaskSchedule,
    TaskScheduleRevision,
)
from muad_agent_worker.infrastructure.task_artifact_client import TaskArtifactClient
from muad_agent_worker.worker.executor import SkillTaskExecutor
from muad_common import SharedSettings
from muad_contracts import (
    AttachmentRef,
    CompletionMode,
    DeliveryRouteInput,
    MessageDeliveryEnqueueBatchItem,
    MessageDeliveryEnqueueBatchReceipt,
    MessageDeliveryEnqueueReceipt,
    MessageDeliveryEnqueueRequest,
    RunStatus,
    TerminalStatus,
    delivery_target_key,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_worker.conftest import TenantContext
from agent_worker.helpers import fetch_task, internal_service_headers, persist_task

pytestmark = pytest.mark.integration

TZ = "Asia/Shanghai"
BOT_ID = "bot-task-outbox"
EXTERNAL_USER_ID = "wotv-task-outbox"


@dataclass(frozen=True, slots=True)
class _Tenant:
    context: TenantContext
    runtime_sessions: async_sessionmaker[AsyncSession]


@pytest.fixture
async def outbox_tenant(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[_Tenant]:
    monkeypatch.setenv("ARTIFACT_ROOT", str(tmp_path))
    await runtime_db.dispose_engine()
    try:
        yield _Tenant(context=tenant, runtime_sessions=runtime_db.get_session_factory())
    finally:
        await runtime_db.dispose_engine()


@pytest.fixture
async def runtime_client(outbox_tenant: _Tenant) -> AsyncIterator[AsyncClient]:
    from muad_agent_runtime.main import app as runtime_app

    async with AsyncClient(
        transport=ASGITransport(app=runtime_app), base_url="http://runtime"
    ) as http_client:
        yield http_client


def _batch_body(tenant_id: str, request: MessageDeliveryEnqueueRequest) -> dict:
    return {
        "tenant_id": tenant_id,
        "items": [request.model_dump(mode="json")],
    }


def _sample_route() -> DeliveryRouteInput:
    return DeliveryRouteInput(
        channel="WECOM",
        bot_id=BOT_ID,
        external_user_id=EXTERNAL_USER_ID,
    )


async def _seed_route(
    tenant: TenantContext,
    *,
    platform_user_id: uuid.UUID,
    status: str = "ACTIVE",
) -> uuid.UUID:
    async with tenant.session_factory() as session, session.begin():
        route_id = await upsert_delivery_route(
            session,
            tenant_id=tenant.tenant_id,
            platform_user_id=platform_user_id,
            route=_sample_route(),
        )
        if status != "ACTIVE":
            await session.execute(
                sa.update(DeliveryRoute)
                .where(DeliveryRoute.id == route_id)
                .values(status=status)
            )
    return route_id


async def _seed_schedule(
    tenant: TenantContext,
    *,
    owner: uuid.UUID,
    agent: uuid.UUID,
    intent: str = "PUSH",
    route_id: uuid.UUID | None = None,
    status: str = "ACTIVE",
) -> tuple[TaskSchedule, TaskScheduleRevision]:
    async with tenant.session_factory() as session, session.begin():
        schedule = TaskSchedule(
            id=uuid.uuid4(),
            tenant_id=tenant.tenant_id,
            owner_user_id=owner,
            agent_id=agent,
            name="多文件周报",
            status=status,
            config_version=1,
            next_fire_at=datetime.now(UTC) + timedelta(days=1),
            created_by=owner,
        )
        session.add(schedule)
        await session.flush()
        revision = TaskScheduleRevision(
            id=uuid.uuid4(),
            tenant_id=tenant.tenant_id,
            schedule_id=schedule.id,
            revision_no=1,
            mode="SKILL",
            instruction_raw="生成多文件周报",
            normalized_goal="生成周报",
            recurrence_kind="CRON",
            cron_expr="0 9 * * *",
            timezone=TZ,
            payload_kind="SKILL_PLAN",
            payload_json={
                "kind": "SKILL_PLAN",
                "skill_id": str(uuid.uuid4()),
                "input": {},
                "argv": [],
                "window": {"kind": "DAY", "offset": 0},
            },
            delivery_intent=intent,
            delivery_route_id=route_id,
            created_by=owner,
        )
        session.add(revision)
        await session.flush()
        schedule.current_revision_id = revision.id
    return schedule, revision


async def _seed_execution(
    tenant: TenantContext,
    schedule: TaskSchedule,
    revision: TaskScheduleRevision,
    *,
    owner: uuid.UUID,
    agent: uuid.UUID,
    status: str = "QUEUED",
) -> TaskExecution:
    return await persist_task(
        tenant,
        schedule_id=schedule.id,
        execution_snapshot_schema_version=3,
        schedule_revision_id=revision.id,
        trigger_type="SCHEDULED",
        agent_id=agent,
        actor_user_id=owner,
        status=status,
        result_json={"summary": "周报已生成"},
    )


async def _seed_artifact(
    tenant: _Tenant,
    task_id: uuid.UUID,
    *,
    filename: str,
    content: bytes,
    attempt: int = 0,
) -> AttachmentRef:
    checksum = "sha256:" + hashlib.sha256(content + filename.encode()).hexdigest()
    async with tenant.runtime_sessions() as session, session.begin():
        artifact = Artifact(
            id=uuid.uuid4(),
            tenant_id=tenant.context.tenant_id,
            run_id=None,
            task_id=task_id,
            artifact_type="OUTPUT",
            storage_key=f"tasks/{tenant.context.tenant_id}/{task_id}/{uuid.uuid4()}/{filename}",
            media_type="text/plain",
            size=len(content),
            checksum=checksum,
            metadata_json={
                "filename": filename,
                "kind": "DOCUMENT",
                "source": "task",
                "attempt": attempt,
            },
        )
        session.add(artifact)
        await session.flush()
        return AttachmentRef(
            storage_key=artifact.storage_key,
            kind="DOCUMENT",
            media_type=artifact.media_type,
            size=artifact.size,
            filename=filename,
            checksum=artifact.checksum,
            artifact_id=artifact.id,
        )


async def _finish(
    tenant: TenantContext, task_id: uuid.UUID, status: TerminalStatus
) -> bool:
    async with tenant.session_factory() as session, session.begin():
        row = await session.get(TaskExecution, task_id)
        assert row is not None
        return await write_terminal(
            session,
            row,
            TerminalChange(status=status, result={"summary": "周报已生成"}),
            datetime.now(UTC),
        )


async def _outbox_rows(
    tenant: TenantContext, task_id: uuid.UUID
) -> list[TaskMessageOutbox]:
    async with tenant.session_factory() as session, session.begin():
        rows = await session.scalars(
            select(TaskMessageOutbox).where(
                TaskMessageOutbox.tenant_id == tenant.tenant_id,
                TaskMessageOutbox.task_id == task_id,
            )
        )
    return list(rows)


async def _task_deliveries(tenant: TenantContext, task_id: uuid.UUID) -> list[TaskDelivery]:
    async with tenant.session_factory() as session, session.begin():
        rows = await session.scalars(
            select(TaskDelivery).where(
                TaskDelivery.tenant_id == tenant.tenant_id,
                TaskDelivery.execution_id == task_id,
            )
        )
    return list(rows)


async def _schedule_row(tenant: TenantContext, schedule_id: uuid.UUID) -> TaskSchedule:
    async with tenant.session_factory() as session, session.begin():
        row = await session.get(TaskSchedule, schedule_id)
    assert row is not None
    return row


async def _outbox_by_id(
    tenant: TenantContext, outbox_id: uuid.UUID
) -> TaskMessageOutbox:
    async with tenant.session_factory() as session, session.begin():
        row = await session.get(TaskMessageOutbox, outbox_id)
    assert row is not None
    return row


class _FakeRuntimeInbox:
    """Runtime 受理面的幂等替代：同 (message_key, target_key) 只保留一条。"""

    def __init__(self) -> None:
        self.requests: list[MessageDeliveryEnqueueRequest] = []
        self.by_key: dict[tuple[str, str], uuid.UUID] = {}

    async def enqueue(
        self, *, tenant_id: str, request: MessageDeliveryEnqueueRequest
    ) -> MessageOutboxReceipt:
        self.requests.append(request)
        key = (request.message_key, request.target_key)
        duplicate = key in self.by_key
        delivery_id = self.by_key.setdefault(key, uuid.uuid4())
        return MessageOutboxReceipt(
            delivery_id=delivery_id, status="PENDING", duplicate=duplicate
        )


class _RejectingRuntime:
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        self._code = code
        self._retryable = retryable

    async def enqueue(
        self, *, tenant_id: str, request: MessageDeliveryEnqueueRequest
    ) -> MessageOutboxReceipt:
        raise MessageOutboxRejected(self._code, retryable=self._retryable)


class _FlakySettings:
    def __init__(self) -> None:
        self.fail = True

    async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> Any:
        if self.fail:
            raise RuntimeError("settings unavailable")
        from muad_agent_worker.application.ports import PlatformSettingsSnapshot

        return PlatformSettingsSnapshot(revision=1, settings={})


def _outbox_loop(
    tenant: TenantContext, client: Any
) -> TaskMessageOutboxLoop:
    return TaskMessageOutboxLoop(
        tenant.session_factory,
        client,
        tenant.settings,
        lease_owner="test-outbox",
    )


async def test_completed_task_with_push_route_freezes_multi_attachment_message(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, route_id=route_id
    )
    execution = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent
    )
    attachment_a = await _seed_artifact(
        outbox_tenant, execution.id, filename="a.txt", content=b"a"
    )
    attachment_b = await _seed_artifact(
        outbox_tenant, execution.id, filename="b.txt", content=b"bb"
    )

    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True

    rows = await _outbox_rows(tenant, execution.id)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "PENDING"
    assert row.message_key == f"execution:{execution.id}:final"
    assert row.kind == "TASK_RESULT"
    assert row.target_key == delivery_target_key(_sample_route())
    assert row.payload_json["text"] == "周报已生成"
    assert [item["artifact_id"] for item in row.payload_json["attachments"]] == [
        str(attachment_a.artifact_id),
        str(attachment_b.artifact_id),
    ]
    assert await _task_deliveries(tenant, execution.id) == []
    assert (await fetch_task(tenant, execution.id)).status == "COMPLETED"


async def test_parent_delivers_current_report_without_async_skill_source(
    outbox_tenant: _Tenant, runtime_client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.main import app as runtime_app

    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(tenant, owner=owner, agent=agent, route_id=route_id)
    parent = await persist_task(
        tenant, agent_id=agent, actor_user_id=owner, task_type="AGENTIC", attempt=2,
        schedule_id=schedule.id, schedule_revision_id=revision.id, trigger_type="SCHEDULED",
    )
    child = await persist_task(
        tenant, agent_id=agent, actor_user_id=owner, parent_id=parent.id,
        source_operation_id=uuid.uuid4(), completion_mode=CompletionMode.JOIN,
        status="RUNNING", attempt=1,
    )
    await _seed_artifact(outbox_tenant, parent.id, filename="report.txt", content=b"old", attempt=1)
    latest = await _seed_artifact(
        outbox_tenant, parent.id, filename="report.txt", content=b"new", attempt=2
    )
    workspace = tmp_path / "workspaces"
    source = workspace / tenant.tenant_id / str(owner) / str(agent) / "outputs" / str(child.id)
    path = source / "attempt-1" / "source.txt"
    path.parent.mkdir(parents=True)
    data = b"skill source"
    path.write_bytes(data)
    monkeypatch.setattr(
        runtime_app.state,
        "settings",
        SharedSettings(workspace_root=str(workspace)),
        raising=False,
    )
    client = TaskArtifactClient(
        "http://runtime",
        runtime_client,
        service_token=internal_service_headers()["X-Internal-Service"],
    )
    executor = SkillTaskExecutor(object(), artifacts=client)  # type: ignore[arg-type]
    result = SkillExecutionResult(
        status=SkillExecutionStatus.SUCCEEDED,
        outputs=(OutputFile(path.name, len(data), "sha256:" + hashlib.sha256(data).hexdigest(), path),),
    )

    await executor._register_outputs(child, result)
    assert await _finish(tenant, parent.id, TerminalStatus.COMPLETED)

    async with outbox_tenant.runtime_sessions() as session:
        child_artifact = await session.scalar(select(Artifact).where(Artifact.task_id == child.id))
    assert child_artifact is not None and child_artifact.artifact_type == "TOOL_RESULT"
    [message] = await _outbox_rows(tenant, parent.id)
    assert [
        entry["artifact_id"] for entry in message.payload_json["attachments"]
    ] == [str(latest.artifact_id)]


async def test_scheduled_attachment_uses_only_the_configured_target(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, route_id=route_id
    )
    execution = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent
    )
    await _seed_artifact(
        outbox_tenant, execution.id, filename="a.txt", content=b"a"
    )
    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True

    rows = await _outbox_rows(tenant, execution.id)
    assert len(rows) == 1
    assert rows[0].target_key == delivery_target_key(_sample_route())
    assert {row.message_key for row in rows} == {f"execution:{execution.id}:final"}


async def test_failed_and_cancelled_terminals_write_prepare_only_text(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    for status in (TerminalStatus.FAILED, TerminalStatus.CANCELLED):
        owner, agent = uuid.uuid4(), uuid.uuid4()
        route_id = await _seed_route(tenant, platform_user_id=owner)
        schedule, revision = await _seed_schedule(
            tenant, owner=owner, agent=agent, route_id=route_id
        )
        execution = await _seed_execution(
            tenant, schedule, revision, owner=owner, agent=agent
        )
        await _seed_artifact(
            outbox_tenant, execution.id, filename=f"{status}.txt", content=b"x"
        )

        assert await _finish(tenant, execution.id, status) is True

        rows = await _outbox_rows(tenant, execution.id)
        assert [(row.kind, row.status) for row in rows] == [("TASK_RESULT", "PREPARING")]
        assert rows[0].payload_json == {}
        assert await _task_deliveries(tenant, execution.id) == []


async def test_none_intent_never_writes_outbox_and_keeps_web_pull(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, intent="NONE", route_id=None
    )
    execution = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent
    )
    await _seed_artifact(outbox_tenant, execution.id, filename="web.txt", content=b"x")

    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True

    assert await _outbox_rows(tenant, execution.id) == []
    assert (await fetch_task(tenant, execution.id)).status == "COMPLETED"


async def test_immediate_task_with_attachments_hands_over_to_outbox(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    execution = await persist_task(
        tenant,
        agent_id=agent,
        actor_user_id=owner,
        status="RUNNING",
        immediate_route_id=route_id,
        result_json={"summary": "立即任务完成"},
    )
    await _seed_artifact(
        outbox_tenant, execution.id, filename="immediate.txt", content=b"now"
    )

    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True

    rows = await _outbox_rows(tenant, execution.id)
    assert len(rows) == 1
    assert await _task_deliveries(tenant, execution.id) == []


async def test_partial_batch_with_files_keeps_a_text_summary(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    execution = await persist_task(
        tenant,
        agent_id=agent,
        actor_user_id=owner,
        task_type="BATCH",
        status="RUNNING",
        immediate_route_id=route_id,
        result_json={"mode": "BEST_EFFORT", "total": 3, "succeeded": 2, "failed": 1, "cancelled": 0},
    )
    await persist_task(
        tenant,
        parent_id=execution.id,
        root_id=execution.id,
        agent_id=agent,
        actor_user_id=owner,
        task_type="BATCH",
        status="FAILED",
        item_key="华南",
        result_json={"summary": "regional failure"},
    )
    await _seed_artifact(
        outbox_tenant, execution.id, filename="report-华东.csv", content=b"ok"
    )
    async with tenant.session_factory() as session, session.begin():
        row = await session.get(TaskExecution, execution.id)
        assert row is not None
        assert await write_terminal(
            session,
            row,
            TerminalChange(
                status=TerminalStatus.COMPLETED,
                result={"mode": "BEST_EFFORT", "total": 3, "succeeded": 2, "failed": 1, "cancelled": 0},
            ),
            datetime.now(UTC),
        ) is True

    stored = (await _outbox_rows(tenant, execution.id))[0]
    assert stored.status == "PREPARING"
    inbox = _FakeBatchRuntime()
    assert await _outbox_loop(tenant, inbox).run_batch()
    assert "共 3 项：成功 2，失败 1，取消 0" in inbox.batches[0][0].payload.text
    assert "失败项：华南" in inbox.batches[0][0].payload.text
    assert (await _outbox_by_id(tenant, stored.id)).status == "APPLIED"


async def test_task_without_attachments_freezes_text_outbox(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, route_id=route_id
    )
    execution = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent
    )

    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True

    rows = await _outbox_rows(tenant, execution.id)
    assert len(rows) == 1
    assert rows[0].status == "PENDING"
    assert rows[0].payload_json["text"] == "周报已生成"
    assert await _task_deliveries(tenant, execution.id) == []
    from muad_agent_worker.application.schedule_read import ScheduleReadService

    async with tenant.session_factory() as session:
        detail = await ScheduleReadService(session).execution_detail(
            execution=await fetch_task(tenant, execution.id)
        )
        assert detail.delivery_summary.status == "PENDING"


async def test_immediate_text_uses_only_the_original_target(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    execution = await persist_task(
        tenant,
        agent_id=agent,
        actor_user_id=owner,
        status="RUNNING",
        immediate_route_id=route_id,
        result_json={"summary": "纯文本结果"},
    )

    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True

    rows = await _outbox_rows(tenant, execution.id)
    assert len(rows) == 1
    assert rows[0].target_key == delivery_target_key(_sample_route())


async def test_immediate_attachment_uses_only_the_original_target(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    execution = await persist_task(
        tenant,
        agent_id=agent,
        actor_user_id=owner,
        status="RUNNING",
        immediate_route_id=route_id,
    )
    await _seed_artifact(outbox_tenant, execution.id, filename="a.txt", content=b"a")

    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True

    rows = await _outbox_rows(tenant, execution.id)
    assert len(rows) == 1
    assert rows[0].target_key == delivery_target_key(_sample_route())


async def test_child_task_never_writes_outbox_or_direct_delivery(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, route_id=route_id
    )
    parent = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent
    )
    child = await persist_task(
        tenant,
        parent_id=parent.id,
        root_id=parent.id,
        schedule_id=schedule.id,
        schedule_revision_id=revision.id,
        trigger_type="SCHEDULED",
        agent_id=agent,
        actor_user_id=owner,
        item_key="customer-a",
        result_json={"summary": "子任务完成"},
    )
    await _seed_artifact(
        outbox_tenant, child.id, filename="child.txt", content=b"child"
    )

    assert await _finish(tenant, child.id, TerminalStatus.COMPLETED) is True

    assert await _outbox_rows(tenant, child.id) == []
    assert await _task_deliveries(tenant, child.id) == []


async def test_outbox_consumer_applies_and_replay_keeps_one_message(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, route_id=route_id
    )
    execution = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent
    )
    await _seed_artifact(outbox_tenant, execution.id, filename="report.txt", content=b"ok")
    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True
    row = (await _outbox_rows(tenant, execution.id))[0]

    inbox = _FakeRuntimeInbox()
    loop = _outbox_loop(tenant, inbox)
    first = await loop.run_once()
    assert first is not None and first.applied is True
    assert (await _outbox_by_id(tenant, row.id)).status == "APPLIED"
    assert len(inbox.by_key) == 1

    # 模拟“Runtime 已受理、进程在 mark APPLIED 前崩溃”：行回到 PENDING 再消费一次。
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskMessageOutbox)
            .where(TaskMessageOutbox.id == row.id)
            .values(
                status="PENDING",
                lease_owner=None,
                lease_until=None,
                next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )

    second = await loop.run_once()
    assert second is not None and second.applied is True
    assert (await _outbox_by_id(tenant, row.id)).status == "APPLIED"
    assert len(inbox.by_key) == 1
    assert len(inbox.requests) == 2
    assert inbox.requests[0].message_key == inbox.requests[1].message_key
    assert inbox.requests[0].target_key == inbox.requests[1].target_key


async def test_route_failure_marks_outbox_failed_and_schedule_needs_attention(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, route_id=route_id
    )
    execution = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent
    )
    await _seed_artifact(outbox_tenant, execution.id, filename="report.txt", content=b"ok")
    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True
    row = (await _outbox_rows(tenant, execution.id))[0]

    loop = _outbox_loop(
        tenant, _RejectingRuntime("SCHEDULE_DELIVERY_UNSUPPORTED", retryable=False)
    )
    outcome = await loop.run_once()
    assert outcome is not None and outcome.applied is False
    stored = await _outbox_by_id(tenant, row.id)
    assert stored.status == OUTBOX_FAILED
    assert stored.last_error_code == "SCHEDULE_DELIVERY_UNSUPPORTED"

    refreshed = await _schedule_row(tenant, schedule.id)
    assert refreshed.status == "NEEDS_ATTENTION"
    assert refreshed.attention_reason == "SCHEDULE_DELIVERY_UNSUPPORTED"
    assert refreshed.next_fire_at is None
    async with tenant.session_factory() as session, session.begin():
        events = (
            await session.scalars(
                select(TaskEvent).where(
                    TaskEvent.tenant_id == tenant.tenant_id,
                    TaskEvent.entity_type == "SCHEDULE",
                    TaskEvent.entity_id == schedule.id,
                )
            )
        ).all()
    assert [event.event_type for event in events] == ["NEEDS_ATTENTION"]


async def test_transport_failure_backs_off_without_failing_outbox(
    outbox_tenant: _Tenant,
) -> None:
    from muad_agent_worker.delivery.message_outbox_client import MessageOutboxTransportError

    class _UnavailableRuntime:
        async def enqueue(self, *, tenant_id: str, request: Any) -> Any:
            raise MessageOutboxTransportError("connection reset")

    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, route_id=route_id
    )
    execution = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent
    )
    await _seed_artifact(outbox_tenant, execution.id, filename="report.txt", content=b"ok")
    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True
    row = (await _outbox_rows(tenant, execution.id))[0]

    loop = _outbox_loop(tenant, _UnavailableRuntime())
    outcome = await loop.run_once()
    assert outcome is not None and outcome.applied is False
    stored = await _outbox_by_id(tenant, row.id)
    assert stored.status == "PENDING"
    assert stored.last_error_code == "MESSAGE_DELIVERY_TRANSPORT_ERROR"
    assert stored.next_attempt_at > datetime.now(UTC)


async def test_settings_failures_do_not_consume_delivery_attempts(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, route_id=route_id
    )
    execution = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent
    )
    await _seed_artifact(outbox_tenant, execution.id, filename="report.txt", content=b"ok")
    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True
    row = (await _outbox_rows(tenant, execution.id))[0]

    settings = _FlakySettings()
    loop = TaskMessageOutboxLoop(
        tenant.session_factory,
        _FakeRuntimeInbox(),
        tenant.settings,
        settings_client=settings,  # type: ignore[arg-type]
        lease_owner="test-outbox",
    )
    base = datetime.now(UTC)
    for index in range(10):
        outcome = await loop.run_once(now=base + timedelta(seconds=31 * index))
        assert outcome is not None and outcome.applied is False

    stored = await _outbox_by_id(tenant, row.id)
    assert stored.status == "PENDING"
    assert stored.attempts == 0, "settings failures must not consume send attempts"
    assert stored.last_error_code == "PLATFORM_SETTINGS_UNAVAILABLE"

    settings.fail = False
    applied = await loop.run_once(now=base + timedelta(seconds=31 * 11))
    assert applied is not None and applied.applied is True
    stored = await _outbox_by_id(tenant, row.id)
    assert stored.status == "APPLIED"
    assert stored.attempts == 1


async def test_runtime_accepts_direct_child_artifact_for_parent_result(
    outbox_tenant: _Tenant, runtime_client: AsyncClient
) -> None:
    """BATCH 父任务的结果可以携带直接子任务的产物。"""
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    await _seed_route(tenant, platform_user_id=owner)
    parent = await persist_task(
        tenant,
        agent_id=agent,
        actor_user_id=owner,
        status="COMPLETED",
        trigger_type="SCHEDULED",
        result_json={"summary": "父任务完成"},
        finished_at=datetime.now(UTC),
    )
    child = await persist_task(
        tenant,
        agent_id=agent,
        actor_user_id=owner,
        parent_id=parent.id,
        root_id=parent.id,
        task_type="SKILL",
        status="COMPLETED",
        result_json={"summary": "子任务完成"},
        finished_at=datetime.now(UTC),
    )
    attachment = await _seed_artifact(
        outbox_tenant, child.id, filename="child.txt", content=b"child"
    )

    request = MessageDeliveryEnqueueRequest(
        tenant_id=tenant.tenant_id,
        owner_type="TASK",
        owner_id=parent.id,
        message_key=f"execution:{parent.id}:final",
        kind="TASK_RESULT",
        target_key=delivery_target_key(_sample_route()),
        route=_sample_route(),
        payload={"text": "父任务完成", "attachments": [attachment]},
    )
    response = await runtime_client.post(
        "/internal/message-deliveries",
        json=_batch_body(tenant.tenant_id, request),
        headers=internal_service_headers(tenant.tenant_id),
    )

    assert response.status_code == 200, response.text


async def test_runtime_message_delivery_endpoint_is_idempotent(
    outbox_tenant: _Tenant, runtime_client: AsyncClient
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    await _seed_route(tenant, platform_user_id=owner)
    # 直接种一条已完成执行（端点只认成功终态）。
    async with tenant.session_factory() as session, session.begin():
        execution = TaskExecution(
            id=uuid.uuid4(),
            tenant_id=tenant.tenant_id,
            agent_id=agent,
            actor_user_id=owner,
            trigger_type="SCHEDULED",
            task_type="SKILL",
            status="COMPLETED",
            input_json={},
            execution_snapshot_schema_version=4,
            execution_snapshot_json={"schema_version": 4},
            snapshot_hash="sha256:" + "b" * 64,
            idempotency_key=f"api-{uuid.uuid4()}",
            deadline_at=datetime.now(UTC) + timedelta(hours=1),
            finished_at=datetime.now(UTC),
        )
        session.add(execution)
        await session.flush()
        execution_id = execution.id
    attachment = await _seed_artifact(
        outbox_tenant, execution_id, filename="api.txt", content=b"api"
    )
    request = MessageDeliveryEnqueueRequest(
        tenant_id=tenant.tenant_id,
        owner_type="TASK",
        owner_id=execution_id,
        message_key=f"execution:{execution_id}:final",
        kind="TASK_RESULT",
        target_key=delivery_target_key(_sample_route()),
        route=_sample_route(),
        payload={"text": "完成", "attachments": [attachment]},
    )
    headers = internal_service_headers(tenant.tenant_id)

    first = await runtime_client.post(
        "/internal/message-deliveries",
        json=_batch_body(tenant.tenant_id, request),
        headers=headers,
    )
    second = await runtime_client.post(
        "/internal/message-deliveries",
        json=_batch_body(tenant.tenant_id, request),
        headers=headers,
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    first_item = first.json()["data"]["items"][0]
    second_item = second.json()["data"]["items"][0]
    assert first_item["receipt"]["delivery_id"] == second_item["receipt"]["delivery_id"]
    assert first_item["outcome"] == "ACCEPTED"
    assert second_item["outcome"] == "REPLAYED"
    async with outbox_tenant.runtime_sessions() as session:
        stored = (
            await session.scalars(
                select(MessageDelivery).where(
                    MessageDelivery.tenant_id == tenant.tenant_id,
                    MessageDelivery.message_key == request.message_key,
                )
            )
        ).all()
    assert len(stored) == 1
    assert stored[0].target_key == request.target_key
    assert stored[0].payload_json["attachments"][0]["artifact_id"] == str(
        attachment.artifact_id
    )


async def test_immediate_task_result_keeps_source_run_message_id(
    outbox_tenant: _Tenant, runtime_client: AsyncClient
) -> None:
    """立即任务结果必须带来源 Run 的入站消息身份，Connector 才能收尾原回复流。"""
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    async with outbox_tenant.runtime_sessions() as session, session.begin():
        conversation = Conversation(
            tenant_id=tenant.tenant_id, user_id=owner, agent_id=agent, last_seq=0
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=owner,
            agent_id=agent,
            status=RunStatus.COMPLETED,
            input_text="生成报表",
            input_message_id="source-message-1",
            trace_id=uuid.uuid4().hex,
        )
        session.add(run)
        await session.flush()
        run_id = run.id
    execution = await persist_task(
        tenant,
        agent_id=agent,
        actor_user_id=owner,
        status="COMPLETED",
        trigger_type="IMMEDIATE",
        source_run_id=run_id,
        immediate_route_id=route_id,
        result_json={"summary": "完成"},
    )
    request = MessageDeliveryEnqueueRequest(
        tenant_id=tenant.tenant_id,
        owner_type="TASK",
        owner_id=execution.id,
        message_key=f"execution:{execution.id}:final",
        kind="TASK_RESULT",
        target_key=delivery_target_key(_sample_route()),
        route=_sample_route(),
        payload={"text": "完成"},
    )

    response = await runtime_client.post(
        "/internal/message-deliveries",
        json=_batch_body(tenant.tenant_id, request),
        headers=internal_service_headers(tenant.tenant_id),
    )

    assert response.status_code == 200, response.text
    async with outbox_tenant.runtime_sessions() as session:
        stored = (
            await session.scalars(
                select(MessageDelivery).where(
                    MessageDelivery.tenant_id == tenant.tenant_id,
                    MessageDelivery.owner_id == execution.id,
                )
            )
        ).one()
    assert stored.message_id == "source-message-1"


async def test_runtime_message_delivery_endpoint_rejects_revoked_route(
    outbox_tenant: _Tenant, runtime_client: AsyncClient
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner, status="DISABLED")
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, route_id=route_id
    )
    execution = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent, status="COMPLETED"
    )
    attachment = await _seed_artifact(
        outbox_tenant, execution.id, filename="revoked.txt", content=b"x"
    )
    request = MessageDeliveryEnqueueRequest(
        tenant_id=tenant.tenant_id,
        owner_type="TASK",
        owner_id=execution.id,
        message_key=f"execution:{execution.id}:final",
        kind="TASK_RESULT",
        target_key=delivery_target_key(_sample_route()),
        route=_sample_route(),
        payload={"text": "完成", "attachments": [attachment]},
    )

    response = await runtime_client.post(
        "/internal/message-deliveries",
        json=_batch_body(tenant.tenant_id, request),
        headers=internal_service_headers(tenant.tenant_id),
    )

    assert response.status_code == 200
    item = response.json()["data"]["items"][0]
    assert item["outcome"] == "REJECTED"
    assert item["error_code"] == "SCHEDULE_DELIVERY_UNSUPPORTED"
    async with outbox_tenant.runtime_sessions() as session:
        count = await session.scalar(
            select(sa.func.count()).select_from(MessageDelivery).where(
                MessageDelivery.tenant_id == tenant.tenant_id
            )
        )
    assert count == 0


async def test_service_identity_is_required() -> None:
    """端点不接受匿名调用：没有服务身份时不进入业务校验。"""
    from muad_agent_runtime.main import app as runtime_app

    async with AsyncClient(
        transport=ASGITransport(app=runtime_app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/internal/message-deliveries",
            json={
                "tenant_id": "any",
                "items": [
                    {
                        "tenant_id": "any",
                        "owner_type": "TASK",
                        "owner_id": str(uuid.uuid4()),
                        "message_key": f"execution:{uuid.uuid4()}:final",
                        "kind": "TASK_RESULT",
                        "target_key": "WECOM:" + "a" * 48,
                        "route": _sample_route().model_dump(mode="json"),
                        "payload": {"text": "x", "attachments": []},
                    }
                ],
            },
        )
    assert response.status_code == 403


def test_result_text_uses_the_fresh_terminal_result() -> None:
    """终态 UPDATE 后 ORM 实例可能仍是旧 result_json；正文必须取本次结果。"""
    from types import SimpleNamespace

    task = SimpleNamespace(result_json={"status": "COMPLETED"})
    assert _result_text(task, {"text": "值守日报正文"}) == "值守日报正文"


@pytest.mark.parametrize("state", ["no_change", "blocked", "needs_attention"])
async def test_attachment_body_policy(outbox_tenant: _Tenant, state: str) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(tenant, owner=owner, agent=agent, route_id=route)
    task = await _seed_execution(tenant, schedule, revision, owner=owner, agent=agent)
    await _seed_artifact(outbox_tenant, task.id, filename="diagnostic.txt", content=b"x")
    async with tenant.session_factory() as session, session.begin():
        row = await session.get(TaskExecution, task.id)
        assert row is not None
        change = TerminalChange(
            status=TerminalStatus.COMPLETED, result={"result_status": state, "summary": "gap"}
        )
        await write_terminal(session, row, change, datetime.now(UTC))
    message, = await _outbox_rows(tenant, task.id)
    assert message.payload_json["text"] == ("" if state == "no_change" else "gap")
    assert message.payload_json["attachments"]


class _FakeBatchRuntime:
    """按三元组返回受理；记录每批请求，供拆批与关联断言。"""

    def __init__(self, *, wrong_target: bool = False) -> None:
        self.batches: list[list[MessageDeliveryEnqueueRequest]] = []
        self._wrong_target = wrong_target

    async def enqueue_batch(
        self, *, tenant_id: str, requests: list[MessageDeliveryEnqueueRequest]
    ) -> MessageDeliveryEnqueueBatchReceipt:
        self.batches.append(requests)
        items = [
            MessageDeliveryEnqueueBatchItem(
                owner_id=request.owner_id,
                message_key=request.message_key,
                target_key=(
                    "WECOM:" + "f" * 48 if self._wrong_target else request.target_key
                ),
                outcome="ACCEPTED",
                receipt=MessageDeliveryEnqueueReceipt(
                    delivery_id=uuid.uuid4(),
                    status="PENDING",
                    message_key=request.message_key,
                    target_key=request.target_key,
                ),
            )
            for request in requests
        ]
        return MessageDeliveryEnqueueBatchReceipt(items=items)

    async def enqueue(self, *, tenant_id: str, request: MessageDeliveryEnqueueRequest):
        raise AssertionError("batch loop must use enqueue_batch")


async def _seed_outbox_pair(
    outbox_tenant: _Tenant,
) -> tuple[TenantContext, list[TaskMessageOutbox]]:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    rows: list[TaskMessageOutbox] = []
    for index in range(2):
        schedule, revision = await _seed_schedule(
            tenant, owner=owner, agent=agent, route_id=route_id
        )
        execution = await _seed_execution(
            tenant, schedule, revision, owner=owner, agent=agent
        )
        await _seed_artifact(
            outbox_tenant,
            execution.id,
            filename=f"report-{index}.txt",
            content=f"ok-{index}".encode(),
        )
        assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True
        rows.extend(await _outbox_rows(tenant, execution.id))
    return tenant, rows


async def test_batch_hand_over_applies_whole_tenant_batch(
    outbox_tenant: _Tenant,
) -> None:
    tenant, rows = await _seed_outbox_pair(outbox_tenant)
    inbox = _FakeBatchRuntime()
    loop = _outbox_loop(tenant, inbox)

    outcomes = await loop.run_batch()
    assert len(outcomes) == 2 and all(item.applied for item in outcomes)
    assert len(inbox.batches) == 1 and len(inbox.batches[0]) == 2
    for row in rows:
        assert (await _outbox_by_id(tenant, row.id)).status == "APPLIED"
    assert await loop.run_batch() == []


async def test_batch_result_must_match_request_triplets(
    outbox_tenant: _Tenant,
) -> None:
    tenant, rows = await _seed_outbox_pair(outbox_tenant)
    loop = _outbox_loop(tenant, _FakeBatchRuntime(wrong_target=True))

    outcomes = await loop.run_batch()
    assert len(outcomes) == 2 and not any(item.applied for item in outcomes)
    for row in rows:
        stored = await _outbox_by_id(tenant, row.id)
        assert stored.status == "PENDING"
        assert stored.last_error_code == "MESSAGE_OUTBOX_RESULT_MISSING"
        assert stored.next_attempt_at > datetime.now(UTC)


async def test_batch_chunks_by_utf8_bytes(
    outbox_tenant: _Tenant,
) -> None:
    tenant, _ = await _seed_outbox_pair(outbox_tenant)
    inbox = _FakeBatchRuntime()
    loop = TaskMessageOutboxLoop(
        tenant.session_factory,
        inbox,
        SharedSettings(delivery_batch_max_bytes=1024),
        lease_owner="batch-byte-test",
    )

    outcomes = await loop.run_batch()
    assert len(outcomes) == 2 and all(item.applied for item in outcomes)
    assert len(inbox.batches) == 2
    assert all(len(batch) == 1 for batch in inbox.batches)


async def test_preparing_row_is_rebuilt_before_hand_over(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    route_id = await _seed_route(tenant, platform_user_id=owner)
    schedule, revision = await _seed_schedule(
        tenant, owner=owner, agent=agent, route_id=route_id
    )
    execution = await _seed_execution(
        tenant, schedule, revision, owner=owner, agent=agent
    )
    await _seed_artifact(outbox_tenant, execution.id, filename="prep.txt", content=b"prep")
    assert await _finish(tenant, execution.id, TerminalStatus.COMPLETED) is True
    row = (await _outbox_rows(tenant, execution.id))[0]
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskMessageOutbox)
            .where(TaskMessageOutbox.id == row.id)
            .values(status="PREPARING", payload_json={})
        )

    inbox = _FakeBatchRuntime()
    outcomes = await _outbox_loop(tenant, inbox).run_batch()
    assert len(outcomes) == 1 and outcomes[0].applied is True
    assert inbox.batches[0][0].payload.attachments
    stored = await _outbox_by_id(tenant, row.id)
    assert stored.status == "APPLIED"
    assert stored.payload_json["attachments"]


async def test_preparing_without_source_fails_without_retry(
    outbox_tenant: _Tenant,
) -> None:
    tenant = outbox_tenant.context
    owner = uuid.uuid4()
    await _seed_route(tenant, platform_user_id=owner)
    execution = await persist_task(
        tenant,
        agent_id=uuid.uuid4(),
        actor_user_id=owner,
        status="COMPLETED",
        trigger_type="SCHEDULED",
        result_json={"summary": "完成"},
        finished_at=datetime.now(UTC),
    )
    async with tenant.session_factory() as session, session.begin():
        row = TaskMessageOutbox(
            id=uuid.uuid4(),
            tenant_id=tenant.tenant_id,
            task_id=execution.id,
            message_key=f"execution:{execution.id}:final",
            kind="TASK_RESULT",
            target_key=delivery_target_key(_sample_route()),
            route_json=_sample_route().model_dump(mode="json"),
            payload_json={"text": "x", "attachments": []},
            status="PREPARING",
            attempts=0,
            prepare_attempts=0,
            next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        session.add(row)
        await session.execute(
            sa.update(TaskExecution)
            .where(TaskExecution.id == execution.id)
            .values(is_deleted=True)
        )
        await session.flush()
        outbox_id = row.id

    inbox = _FakeBatchRuntime()
    outcomes = await _outbox_loop(tenant, inbox).run_batch()
    assert len(outcomes) == 1 and outcomes[0].applied is False
    assert inbox.batches == []
    stored = await _outbox_by_id(tenant, outbox_id)
    assert stored.status == "FAILED"
    assert stored.last_error_code == "MESSAGE_OUTBOX_SOURCE_MISSING"


async def test_batch_mixed_items_accept_and_reject_independently(
    outbox_tenant: _Tenant, runtime_client: AsyncClient
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    await _seed_route(tenant, platform_user_id=owner)
    execution = await persist_task(
        tenant,
        agent_id=agent,
        actor_user_id=owner,
        status="COMPLETED",
        trigger_type="SCHEDULED",
        result_json={"summary": "完成"},
        finished_at=datetime.now(UTC),
    )
    valid = MessageDeliveryEnqueueRequest(
        tenant_id=tenant.tenant_id,
        owner_type="TASK",
        owner_id=execution.id,
        message_key=f"execution:{execution.id}:final",
        kind="TASK_RESULT",
        target_key=delivery_target_key(_sample_route()),
        route=_sample_route(),
        payload={"text": "完成", "attachments": []},
    )
    wrong_target = valid.model_copy(update={"target_key": "WECOM:" + "b" * 48})

    response = await runtime_client.post(
        "/internal/message-deliveries",
        json={
            "tenant_id": tenant.tenant_id,
            "items": [
                valid.model_dump(mode="json"),
                wrong_target.model_dump(mode="json"),
            ],
        },
        headers=internal_service_headers(tenant.tenant_id),
    )

    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert [item["outcome"] for item in items] == ["ACCEPTED", "REJECTED"]
    assert items[1]["error_code"] == "COMMON_VALIDATION_ERROR"
    async with outbox_tenant.runtime_sessions() as session:
        count = await session.scalar(
            select(sa.func.count()).select_from(MessageDelivery).where(
                MessageDelivery.tenant_id == tenant.tenant_id
            )
        )
    assert count == 1


async def test_batch_rejects_tenant_header_mismatch(
    outbox_tenant: _Tenant, runtime_client: AsyncClient
) -> None:
    tenant = outbox_tenant.context
    owner, agent = uuid.uuid4(), uuid.uuid4()
    await _seed_route(tenant, platform_user_id=owner)
    execution = await persist_task(
        tenant,
        agent_id=agent,
        actor_user_id=owner,
        status="COMPLETED",
        trigger_type="SCHEDULED",
        result_json={"summary": "完成"},
        finished_at=datetime.now(UTC),
    )
    request = MessageDeliveryEnqueueRequest(
        tenant_id=tenant.tenant_id,
        owner_type="TASK",
        owner_id=execution.id,
        message_key=f"execution:{execution.id}:final",
        kind="TASK_RESULT",
        target_key=delivery_target_key(_sample_route()),
        route=_sample_route(),
        payload={"text": "完成", "attachments": []},
    )
    response = await runtime_client.post(
        "/internal/message-deliveries",
        json=_batch_body(tenant.tenant_id, request),
        headers=internal_service_headers("other-tenant"),
    )
    assert response.status_code in {200, 403}, response.text
    if response.status_code == 200:
        assert response.json()["code"] == "COMMON_FORBIDDEN"
