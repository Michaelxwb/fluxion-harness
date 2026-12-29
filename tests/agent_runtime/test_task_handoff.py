"""B-123：Runtime Tool → Worker HTTP → PostgreSQL 的后台任务/定时任务交接（API-01/02/05）。

真实边界：真实 Runtime 工具入口（ToolRegistry handler）→ 真实 Worker HTTP（ASGI）
→ 真实 PostgreSQL；Runtime 不直接写 task schema。
"""

from __future__ import annotations

import json
import tempfile
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from muad_agent_core.tools import ToolCall, ToolError, ToolRegistry
from muad_agent_runtime.application.async_tools.control_dispatcher import (
    ControlDispatcher,
    ControlDispatchPolicy,
)
from muad_agent_runtime.application.async_tools.operations import DurableTaskSubmitter, reserve_operation
from muad_agent_runtime.application.run_service import delivery_route_of
from muad_agent_runtime.application.skill_tools import EXECUTE_SKILL_TOOL, EXECUTE_TOOL, SkillToolSet
from muad_agent_runtime.application.task_client import TaskSubmissionContext, WorkerTaskClient
from muad_agent_runtime.application.task_tools import BackgroundTaskToolSet
from muad_agent_runtime.infrastructure.models.async_tools import (
    RunContinuation,
    ToolControlOutbox,
    ToolOperation,
)
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent
from muad_agent_tools.runtime.tasks import (
    DRAFT_SCHEDULE_TOOL,
    GET_TASK_TOOL,
    LIST_SCHEDULES_TOOL,
    PAUSE_SCHEDULE_TOOL,
)
from muad_agent_worker.infrastructure.db import get_session_factory as worker_session_factory
from muad_agent_worker.infrastructure.models.task import (
    DeliveryRoute,
    TaskDelivery,
    TaskExecution,
    TaskSchedule,
    TaskScheduleDraft,
)
from muad_agent_worker.infrastructure.models.task_submission import TaskSubmission
from muad_agent_worker.main import app as worker_app
from muad_artifact_store import NfsArtifactStore, SkillArtifactCache
from muad_contracts import (
    CompletionMode,
    ControlCommand,
    DeliveryRouteInput,
    ResolvedAgent,
    ResolvedModel,
    ResolvedSkill,
    ScheduleAdmissionMaterials,
    ScheduleAdmissionRequest,
    ScheduleGrantMaterials,
    ScheduleMode,
    ScheduleModelMaterials,
    SkillExecutionMode,
)
from muad_contracts.platform_settings import PlatformSettingsSnapshot
from sqlalchemy import Connection, event, func, select, text
from sqlalchemy.orm import Mapper

from tests.agent_runtime.http_server import serve_bound
from tests.async_tool_submissions import seed_submission

TOKEN = "runtime-worker-token"
TENANT = "test-runtime-handoff"


@pytest.fixture(autouse=True)
def internal_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", TOKEN)


#: 清理顺按 FK：提交台账引用 Draft/Schedule，Draft 引用 Revision 的目标 Schedule。
TASK_TENANT_CLEANUP = (
    "DELETE FROM task.runtime_result_outbox WHERE tenant_id = :t",
    "DELETE FROM task.runtime_operation WHERE tenant_id = :t",
    "DELETE FROM task.task_event WHERE tenant_id = :t",
    "DELETE FROM task.task_delivery WHERE tenant_id = :t",
    "DELETE FROM task.task_submission WHERE tenant_id = :t",
    "UPDATE task.task_schedule SET current_revision_id = NULL WHERE tenant_id = :t",
    "DELETE FROM task.task_schedule_draft WHERE tenant_id = :t",
    "DELETE FROM task.task_schedule_revision WHERE tenant_id = :t",
    "DELETE FROM task.task_execution WHERE tenant_id = :t",
    "DELETE FROM task.task_schedule WHERE tenant_id = :t",
    "DELETE FROM task.delivery_route WHERE tenant_id = :t",
)


async def _purge_task_tenant() -> None:
    session_factory = worker_session_factory()
    for statement in TASK_TENANT_CLEANUP:
        async with session_factory() as session:
            await session.execute(text(statement), {"t": TENANT})
            await session.commit()


@pytest.fixture(autouse=True)
async def clean_task_schema(database_guard: None) -> AsyncGenerator[None, None]:
    await _purge_task_tenant()
    yield
    await _purge_task_tenant()


async def _pending_control(scope: str = "own") -> ToolOperation:
    factory = worker_session_factory()
    context, skill, run = await seed_submission(factory, tenant=TENANT)
    op = await reserve_operation(
        factory,
        context,
        skill=skill,
        input_data={},
        call_id="handoff",
        completion_mode=CompletionMode.JOIN,
    )
    if scope != "missing":
        async with factory.begin() as session:
            session.add(
                RunContinuation(
                    tenant_id=TENANT if scope != "foreign" else str(uuid.uuid4()),
                    run_id=run.id,
                    snapshot_id=run.snapshot_id,
                    is_deleted=scope == "deleted",
                    context_upto_seq=0,
                    runner_state_json={},
                )
            )
    return op


async def _check_control_result(
    op: ToolOperation,
    error: str | None,
    *,
    ready: bool | None,
    cancelled: bool = False,
) -> None:
    async with worker_session_factory()() as session:
        stored = await session.get(ToolOperation, op.id)
        assert stored is not None and stored.error_code == error
        assert stored.status == ("FAILED" if error else "SUBMIT_PENDING")
        events = await session.scalars(
            select(CanonicalEvent.payload_json).where(
                CanonicalEvent.tenant_id == TENANT,
                CanonicalEvent.run_id == op.run_id,
                CanonicalEvent.event_type == "TOOL_SUBMISSION_FAILED",
            )
        )
        assert [event["operation_id"] for event in events] == ([str(op.id)] if error else [])
        resumes = await session.scalars(
            select(RunContinuation.ready).where(RunContinuation.run_id == op.run_id)
        )
        assert resumes.all() == ([] if ready is None else [ready])
        commands = await session.execute(
            select(ToolControlOutbox.command, ToolControlOutbox.status).where(
                ToolControlOutbox.operation_id == op.id,
            )
        )
        expected = [(ControlCommand.SUBMIT, "FAILED" if error else "PENDING")]
        if error == "SUBMISSION_UNCONFIRMED":
            expected.append((ControlCommand.CANCEL_OPERATION, "SENT" if cancelled else "PENDING"))
        assert sorted(commands.tuples().all()) == sorted(expected)


@pytest.mark.parametrize("interrupted", [False, True])
async def test_immediate_submission_reserves_first_attempt_before_other_runtime(
    interrupted: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """另一实例先于同步派发扫描，只有首发进程中断且租约到期时才能接管。"""
    factory = worker_session_factory()
    context, skill, run = await seed_submission(factory, tenant=TENANT)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=worker_app)) as client:
        first = ControlDispatcher(factory, client, "http://worker", service_token=TOKEN)
        other = ControlDispatcher(factory, client, "http://worker", service_token=TOKEN)
        dispatch = first.dispatch_operation

        async def race(operation_id: uuid.UUID, *, claim: ToolControlOutbox | None = None) -> None:
            assert await other.claim(operation_id=operation_id) == []
            assert claim is not None and claim.attempts == 1 and claim.lease_until is not None
            async with factory() as session:
                stored = await session.get(ToolControlOutbox, claim.id)
                assert stored is not None and stored.lease_until == claim.lease_until
            if interrupted:
                raise TimeoutError
            await dispatch(operation_id, claim=claim)

        monkeypatch.setattr(first, "dispatch_operation", race)
        receipt = await DurableTaskSubmitter(factory, first).submit_task(
            context, skill=skill, input_data={}, call_id="first", completion_mode=CompletionMode.DETACH,
        )
        operation_id = uuid.UUID(str(receipt["operation_id"]))
        if interrupted:
            assert receipt["status"] == "SUBMISSION_PENDING" and receipt["task_id"] is None
            async with factory() as session:
                expiry = await session.scalar(select(ToolControlOutbox.lease_until).where(
                    ToolControlOutbox.operation_id == operation_id,
                ))
            assert expiry is not None
            (recovered,) = await other.claim(now=expiry, operation_id=operation_id)
            assert recovered.attempts == 2
            await other._dispatch(recovered, expiry)
        else:
            assert receipt["status"] == "SUBMITTED" and receipt["task_id"]
    async with factory() as session:
        tasks = await session.scalars(select(TaskExecution.id).where(
            TaskExecution.tenant_id == TENANT, TaskExecution.source_run_id == run.id,
        ))
        (task_id,) = tasks.all()
        stored_operation = await session.get(ToolOperation, operation_id)
        assert stored_operation is not None and stored_operation.task_id == task_id


async def test_worker_committed_before_response_loss_only_cancel_is_retried() -> None:
    op = await _pending_control()
    seen: list[str] = []

    async def drop_response(response: httpx.Response) -> None:
        response.raise_for_status()
        seen.append(response.request.headers["Idempotency-Key"])
        if response.request.url.path == "/internal/tasks":
            # Worker 已提交，丢弃响应而不让 dispatcher 取到任务编号。
            await response.aclose()
            raise httpx.ReadError("reply lost", request=response.request)

    factory = worker_session_factory()
    async with (
        serve_bound(worker_app) as url,
        httpx.AsyncClient(
            event_hooks={"response": [drop_response]},
            trust_env=False,
        ) as client,
    ):
        dispatcher = ControlDispatcher(
            factory,
            client,
            url,
            service_token=TOKEN,
            policy=ControlDispatchPolicy(max_attempts=1),
        )
        await dispatcher.dispatch_operation(op.id)
        await _check_control_result(op, "SUBMISSION_UNCONFIRMED", ready=True)
        restarted = ControlDispatcher(factory, client, url, service_token=TOKEN)
        await restarted.dispatch_operation(op.id)
        await restarted.dispatch_operation(op.id)
    assert seen == [f"runtime-op:{op.id}:{action}" for action in ("submit", "cancel")]
    await _check_control_result(op, "SUBMISSION_UNCONFIRMED", ready=True, cancelled=True)
    async with factory() as session:
        tasks = await session.scalars(
            select(TaskExecution.id).where(
                TaskExecution.tenant_id == TENANT,
                TaskExecution.source_operation_id == op.id,
            )
        )
        (task_id,) = tasks.all()
        receipts = await session.scalars(
            select(TaskSubmission.task_id).where(
                TaskSubmission.tenant_id == TENANT,
                TaskSubmission.idempotency_key == seen[0],
            )
        )
        assert receipts.all() == [task_id]


@pytest.mark.parametrize("scope", ["own", "missing", "foreign", "deleted"])
async def test_control_failure_only_wakes_existing_live_continuation(scope: str) -> None:
    op = await _pending_control(scope)
    async with httpx.AsyncClient() as client:
        dispatcher = ControlDispatcher(worker_session_factory(), client, "http://worker")
        (claim,) = await dispatcher.claim(operation_id=op.id)
        await dispatcher._complete(claim, None, "FORBIDDEN", "rejected", None)
        await dispatcher._complete(claim, None, "FORBIDDEN", "rejected", None)
    await _check_control_result(op, "FORBIDDEN", ready=None if scope == "missing" else scope == "own")


async def test_control_failure_rolls_back_before_reclaim_and_fences_stale_lease() -> None:
    op = await _pending_control()
    factory = worker_session_factory()

    def interrupt(_mapper: Mapper[RunContinuation], _connection: Connection, row: RunContinuation) -> None:
        if row.run_id == op.run_id and row.ready:
            raise RuntimeError("injected continuation failure")

    async with httpx.AsyncClient() as client:
        first = ControlDispatcher(factory, client, "http://worker")
        (old,) = await first.claim(operation_id=op.id)
        event.listen(RunContinuation, "after_update", interrupt)
        try:
            with pytest.raises(RuntimeError, match="injected continuation failure"):
                await first._complete(old, None, "CONTROL_HTTP_400", "stop", None)
        finally:
            event.remove(RunContinuation, "after_update", interrupt)
        await _check_control_result(op, None, ready=False)
        assert old.lease_until is not None
        await first._complete(old, None, "FORBIDDEN", "rejected", old.lease_until)
        await _check_control_result(op, None, ready=False)
        second = ControlDispatcher(factory, client, "http://worker")
        (new,) = await second.claim(now=old.lease_until, operation_id=op.id)
        assert new.id == old.id and new.lease_owner != old.lease_owner
        await first._complete(old, None, "FORBIDDEN", "rejected", None)
        await _check_control_result(op, None, ready=False)
        await second._complete(new, None, "CONTROL_HTTP_400", "stop", old.lease_until)
    await _check_control_result(op, "SUBMISSION_UNCONFIRMED", ready=True)


def _client() -> WorkerTaskClient:
    return WorkerTaskClient(
        "http://worker",
        service_token=TOKEN,
        transport=httpx.ASGITransport(app=worker_app),
    )


def _async_skill() -> ResolvedSkill:
    return ResolvedSkill(
        skill_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        key="policy_check",
        name="Policy Check",
        description="checks policy",
        version="1.0.0",
        checksum="sha256:" + "c" * 64,
        storage_key="skills/policy_check.zip",
        execution_mode=SkillExecutionMode.ASYNC,
        risk_level="normal",
        frontmatter={
            "invocation_contract": {
                "version": 1,
                "invocation": "stdin",
                "schema": {
                    "type": "object",
                    "properties": {
                        "day": {"type": "string", "format": "date"},
                        "customers": {"type": "array", "items": {"type": "string"}},
                        "actor_user_id": {"type": "string"},
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            }
        },
        source="ADMIN",
    )


def _submission_context(
    *,
    actor_user_id: uuid.UUID,
    skill: ResolvedSkill,
    delivery_route: DeliveryRouteInput | None,
) -> TaskSubmissionContext:
    return TaskSubmissionContext(
        tenant_id=TENANT,
        actor_user_id=actor_user_id,
        agent=ResolvedAgent(id=uuid.uuid4(), key="agent", revision=1, instructions="hi", runtime_config={}),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="http://model-gateway.internal/v1",
            params={},
        ),
        skills=(skill,),
        mcp_servers=(),
        source_run_id=uuid.uuid4(),
        delivery_route=delivery_route,
    )


def _tool_set(
    *,
    skill: ResolvedSkill,
    client: WorkerTaskClient,
    context: TaskSubmissionContext,
    extra_skills: tuple[ResolvedSkill, ...] = (),
) -> SkillToolSet:
    tmp = Path(tempfile.mkdtemp())
    store = NfsArtifactStore(tmp / "nfs")
    store.root.mkdir(parents=True, exist_ok=True)
    cache = SkillArtifactCache(store, tmp / "cache")
    return SkillToolSet(
        cache=cache,
        skills=[*extra_skills, skill],
        timeout_sec=10.0,
        task_client=_durable_client(client),
        task_context=context,
    )


def _durable_client(client):
    return DurableTaskSubmitter(
        worker_session_factory(),
        ControlDispatcher(worker_session_factory(), client._client, "http://worker", service_token=TOKEN),
    )


async def _call_tool(
    tool_set: SkillToolSet, name: str, arguments: dict[str, object], *, call_id=None
) -> dict[str, Any]:
    from muad_agent_runtime.infrastructure.models.runtime import RunRecord
    from muad_contracts import ResolveDefinitionResponse

    context = tool_set._task_context
    async with worker_session_factory()() as session:
        exists = await session.get(RunRecord, context.source_run_id)
    if exists is None:
        await seed_submission(
            worker_session_factory(),
            resolved=ResolveDefinitionResponse(
                agent=context.agent,
                model=context.model,
                skills=list(context.skills),
                mcp_servers=list(context.mcp_servers),
            ),
            tenant=context.tenant_id,
            actor=context.actor_user_id,
            run_id=context.source_run_id,
            pending_limit=4,
        )
    if name == EXECUTE_SKILL_TOOL:
        name = EXECUTE_TOOL
        arguments = {"target": "skill", **arguments}
    definition = tool_set.registry().get(name)
    assert definition.handler is not None
    call = ToolCall(
        call_id=call_id or f"call-{uuid.uuid4()}",
        name=name,
        arguments=arguments,
    )
    try:
        result = await definition.handler(arguments, call=call)
    except ToolError as exc:
        return cast(dict[str, Any], json.loads(exc.content()))
    return cast(dict[str, Any], json.loads(result.content))


async def _task_row(task_id: uuid.UUID) -> TaskExecution:
    async with worker_session_factory()() as session:
        row = await session.get(TaskExecution, task_id)
    assert row is not None
    return row


async def test_b123_async_skill_tool_submits_task_with_frozen_snapshot() -> None:
    skill = _async_skill()
    actor = uuid.uuid4()
    client = _client()
    context = _submission_context(
        actor_user_id=actor,
        skill=skill,
        delivery_route=DeliveryRouteInput(channel="WECOM", bot_id="bot-1", external_user_id="wotv-1"),
    )
    tool_set = _tool_set(skill=skill, client=client, context=context)
    try:
        payload = await _call_tool(
            tool_set, EXECUTE_SKILL_TOOL, {"skill_key": skill.key, "input": {"customers": ["A"]}}
        )
    finally:
        await client.aclose()

    assert payload["status"] == "SUBMITTED"
    task = await _task_row(uuid.UUID(payload["task_id"]))
    assert task.status == "QUEUED"
    assert task.tenant_id == TENANT
    assert task.actor_user_id == actor, "actor 必须来自已认证 Run 上下文"
    assert task.trigger_type == "IMMEDIATE"
    assert task.task_type == "SKILL"
    assert task.source_run_id == context.source_run_id
    assert task.skill_id == skill.skill_id
    assert task.skill_artifact_id == skill.artifact_id
    assert task.snapshot_hash.startswith("sha256:")
    assert task.execution_snapshot_json["skills"][0]["artifact_id"] == str(skill.artifact_id)
    assert task.skill_execution_mode == str(skill.execution_mode)
    assert task.completion_mode == str(CompletionMode.DETACH), "Run 侧 ASYNC 恒为后台任务"
    assert task.immediate_route_id is not None, "后台任务冻结 Run 的 delivery route"
    async with worker_session_factory()() as session:
        route = await session.get(DeliveryRoute, task.immediate_route_id)
        deliveries = list(
            await session.scalars(
                select(TaskDelivery).where(TaskDelivery.execution_id == task.id)
            )
        )
    assert route is not None
    assert (route.channel, route.bot_id, route.external_user_id) == (
        "WECOM", "bot-1", "wotv-1",
    )
    assert deliveries == [], "外部目标由终态 task_message_outbox 交接，不在提交时建 task_delivery"
    assert task.max_attempts == 1
    assert task.deadline_at > datetime.now(UTC), "后台任务按 Task deadline 收尾，不再依赖 Run 期限"


async def test_b123_multi_skill_agent_freezes_only_submitted_skill() -> None:
    """Agent 绑定多个 Skill 时，快照只冻结本次提交的 Skill（防止 Worker 执行错对象）。"""
    first = _async_skill().model_copy(update={"key": "first_skill"})
    target = _async_skill().model_copy(update={"key": "target_skill"})
    client = _client()
    context = replace(
        _submission_context(actor_user_id=uuid.uuid4(), skill=target, delivery_route=None),
        skills=(first, target),
    )
    tool_set = _tool_set(skill=target, client=client, context=context, extra_skills=(first,))
    try:
        payload = await _call_tool(tool_set, EXECUTE_SKILL_TOOL, {"skill_key": target.key, "input": {}})
    finally:
        await client.aclose()

    task = await _task_row(uuid.UUID(payload["task_id"]))
    assert task.skill_artifact_id == target.artifact_id
    assert [entry["artifact_id"] for entry in task.execution_snapshot_json["skills"]] == [
        str(target.artifact_id)
    ]


async def test_b123_equal_inputs_have_distinct_calls_and_retry_reuses_operation() -> None:
    skill = _async_skill()
    client = _client()
    context = _submission_context(actor_user_id=uuid.uuid4(), skill=skill, delivery_route=None)
    tool_set = _tool_set(skill=skill, client=client, context=context)
    try:
        first = await _call_tool(
            tool_set,
            EXECUTE_SKILL_TOOL,
            {"skill_key": skill.key, "input": {"customers": ["A"]}},
            call_id="first",
        )
        second = await _call_tool(
            tool_set,
            EXECUTE_SKILL_TOOL,
            {"skill_key": skill.key, "input": {"customers": ["A"]}},
            call_id="second",
        )
        replay = await _call_tool(
            tool_set,
            EXECUTE_SKILL_TOOL,
            {"skill_key": skill.key, "input": {"customers": ["A"]}},
            call_id="first",
        )
    finally:
        await client.aclose()

    assert first["task_id"] != second["task_id"]
    assert replay["operation_id"] == first["operation_id"] and replay["task_id"] == first["task_id"]
    async with worker_session_factory()() as session:
        total = (
            await session.execute(
                select(func.count()).select_from(TaskExecution).where(TaskExecution.tenant_id == TENANT)
            )
        ).scalar_one()
    assert total == 2


async def test_b123_query_and_cancel_read_back_through_worker_http() -> None:
    skill = _async_skill()
    client = _client()
    context = _submission_context(actor_user_id=uuid.uuid4(), skill=skill, delivery_route=None)
    tool_set = _tool_set(skill=skill, client=client, context=context)
    try:
        submitted = await _call_tool(tool_set, EXECUTE_SKILL_TOOL, {"skill_key": skill.key, "input": {}})
        task_id = uuid.UUID(submitted["task_id"])

        detail = await client.get_task(tenant_id=TENANT, task_id=task_id)
        assert detail["task_id"] == str(task_id)
        assert detail["status"] == "QUEUED"

        cancelled = await client.cancel_task(tenant_id=TENANT, task_id=task_id)
        assert cancelled["status"] == "CANCELLED"
        assert "CANCELLING" not in json.dumps(cancelled)

        refreshed = await client.get_task(tenant_id=TENANT, task_id=task_id)
        assert refreshed["status"] == "CANCELLED"
    finally:
        await client.aclose()


@dataclass
class _FakeMaterials:
    """只读依赖解析桩（Console 侧的解析由 TASK-010 覆盖）。"""

    materials: ScheduleAdmissionMaterials | None = None

    async def resolve_schedule_materials(
        self, tenant_id: str, payload: ScheduleAdmissionRequest
    ) -> ScheduleAdmissionMaterials:
        assert self.materials is not None, "test did not install schedule materials"
        return self.materials


@dataclass(frozen=True)
class _FakeSettings:
    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        return PlatformSettingsSnapshot(revision=1, settings={})


def _skill_materials(skill: ResolvedSkill) -> ScheduleAdmissionMaterials:
    return ScheduleAdmissionMaterials(
        mode=ScheduleMode.SKILL,
        agent=ResolvedAgent(id=uuid.uuid4(), key="agent", revision=1, instructions="be brief"),
        model=ScheduleModelMaterials(
            id=uuid.uuid4(), revision=1, model_id="gpt-4o-mini", protocol="OPENAI"
        ),
        skills=[skill],
        grants=ScheduleGrantMaterials(agent_access=True, skill_ids=[skill.skill_id]),
        settings_revision=1,
    )


@pytest.fixture(autouse=True)
def schedule_materials(monkeypatch: pytest.MonkeyPatch) -> _FakeMaterials:
    holder = _FakeMaterials()
    monkeypatch.setattr(worker_app.state, "schedule_materials_client", holder, raising=False)
    monkeypatch.setattr(worker_app.state, "platform_settings_client", _FakeSettings(), raising=False)
    return holder


async def _owner_draft(actor: uuid.UUID) -> TaskScheduleDraft:
    async with worker_session_factory()() as session:
        rows = await session.scalars(select(TaskScheduleDraft).where(
            TaskScheduleDraft.tenant_id == TENANT, TaskScheduleDraft.owner_user_id == actor,
        ))
        return rows.one()


async def _confirm_draft(
    client: WorkerTaskClient, *, actor: uuid.UUID, draft: dict[str, Any]
) -> dict[str, Any]:
    """surface 在用户显式动作后调 API-27；Runtime 侧没有这条通路。"""
    response = await client._client.post(
        f"/internal/schedule-drafts/{draft['draft_id']}/confirm",
        json={"draft_hash": draft["draft_hash"]},
        headers={
            "X-Internal-Service": TOKEN,
            "X-Tenant-Id": TENANT,
            "X-Actor-User-Id": str(actor),
            "X-Confirmation-Surface": "WECOM",
            "X-Confirmation-Ref": str(uuid.uuid4()),
            "Idempotency-Key": f"confirm-{uuid.uuid4()}",
        },
    )
    assert response.status_code == 200, response.text
    return cast(dict[str, Any], response.json()["data"])


async def test_b123_actor_cannot_be_forged_through_tool_arguments() -> None:
    skill = _async_skill()
    actor = uuid.uuid4()
    forged = uuid.uuid4()
    client = _client()
    context = _submission_context(actor_user_id=actor, skill=skill, delivery_route=None)
    tool_set = _tool_set(skill=skill, client=client, context=context)
    try:
        definition = tool_set.registry().get(EXECUTE_TOOL)
        schema = definition.input_schema
        assert {"target", "skill_key", "input", "argv"} <= set(schema["properties"])
        assert "completion_mode" not in schema["properties"], "Run 侧 ASYNC 恒为后台任务"
        for forged_field in ("actor_user_id", "tenant_id", "agent_id", "user_id"):
            assert forged_field not in json.dumps(schema)

        payload = await _call_tool(
            tool_set,
            EXECUTE_SKILL_TOOL,
            {"skill_key": skill.key, "input": {"actor_user_id": str(forged)}},
        )
    finally:
        await client.aclose()

    task = await _task_row(uuid.UUID(payload["task_id"]))
    assert task.actor_user_id == actor
    assert task.actor_user_id != forged


async def test_b123_runtime_task_client_does_not_touch_task_schema() -> None:
    source = Path("apps/agent-runtime/src/muad_agent_runtime/application/task_client.py").read_text()
    assert "muad_agent_worker" not in source
    assert "get_session" not in source
    assert "infrastructure.models" not in source


@pytest.mark.parametrize(
    ("locale", "expected"),
    [("zh-CN", "批量任务"), ("en-US", "Batch task")],
)
def test_task_summary_localizes_task_type_instead_of_raw_enum(
    locale: str, expected: str
) -> None:
    from muad_agent_runtime.application.task_tools import _task_summary
    from muad_api.activity_messages import activity_messages

    summary = _task_summary(
        {"task_id": "task-1", "status": "COMPLETED", "task_type": "BATCH"},
        activity_messages(locale),
    )

    assert summary["task_type_label"] == expected
    assert "task_type" not in summary


def test_b125_get_task_contract_relays_result_verbatim() -> None:
    """转发任务结果默认全文：这条提示是模型行为契约，不能被后续改描述时悄悄删掉。"""
    registry = ToolRegistry()
    BackgroundTaskToolSet(
        client=cast(Any, object()), context=cast(Any, object()), skills=[]
    ).register(registry)

    description = registry.get(GET_TASK_TOOL).description
    assert "verbatim" in description
    assert "do not summarize" in description
    assert "list_attachments(scope=task" in description


ROUTE = DeliveryRouteInput(channel="WECOM", bot_id="bot-1", external_user_id="wotv-1")


def _task_tools(
    client: WorkerTaskClient, context: TaskSubmissionContext, skill: ResolvedSkill
) -> ToolRegistry:
    registry = ToolRegistry()
    BackgroundTaskToolSet(client=client, context=context, skills=[skill]).register(registry)
    return registry


async def _invoke(registry: ToolRegistry, name: str, arguments: dict[str, object]) -> dict[str, Any]:
    handler = registry.get(name).handler
    assert handler is not None
    call = ToolCall(call_id=f"call-{uuid.uuid4()}", name=name, arguments=arguments)
    try:
        result = await handler(arguments, call=call)
    except ToolError as exc:
        return cast(dict[str, Any], json.loads(exc.content()))
    return cast(dict[str, Any], json.loads(result.content))


async def test_b123_draft_tool_uses_run_actor_and_never_creates_a_schedule(
    schedule_materials: _FakeMaterials,
) -> None:
    """Draft 工具：actor/agent/入口取自 Run 上下文；Draft 不生效，确认前 list 仍为空。"""
    skill = _async_skill()
    schedule_materials.materials = _skill_materials(skill)
    actor = uuid.uuid4()
    client = _client()
    context = _submission_context(actor_user_id=actor, skill=skill, delivery_route=ROUTE)
    registry = _task_tools(client, context, skill)
    arguments: dict[str, Any] = {
        "instruction": "每天 9 点用策略检查 Skill 跑一次",
        "timezone": "Asia/Shanghai",
        "recurrence": {"kind": "CRON", "cron": "0 9 * * 1"},
        "payload": {
            "kind": "SKILL_PLAN",
            "skill_key": skill.key,
            "input": {"day": "{{previous_day}}"},
            "argv": [],
        },
    }
    try:
        first = await _invoke(registry, DRAFT_SCHEDULE_TOOL, arguments)
        replay = await _invoke(registry, DRAFT_SCHEDULE_TOOL, arguments)
        listed = await _invoke(registry, LIST_SCHEDULES_TOOL, {})
    finally:
        await client.aclose()

    assert first == replay
    assert "draft_id" not in first and "draft_hash" not in first
    assert first["preview_publication"] == "UNPUBLISHED", "没有会话事件 sink 时必须显式降级"
    assert listed["items"] == [], "Draft 不生效：确认前不得出现 Schedule"
    draft = await _owner_draft(actor)
    assert draft.owner_user_id == actor
    assert draft.agent_id == context.agent.id
    assert draft.payload_json["payload"]["skill_id"] == str(skill.skill_id)
async def test_b123_draft_tool_asks_for_the_user_timezone_when_no_default_exists() -> None:
    """直构路径没有平台设置源/冻结值时仍问用户，不自造服务端本地时区。"""
    skill = _async_skill()
    client = _client()
    context = _submission_context(actor_user_id=uuid.uuid4(), skill=skill, delivery_route=None)
    try:
        result = await _invoke(
            _task_tools(client, context, skill),
            DRAFT_SCHEDULE_TOOL,
            {
                "instruction": "每天 9 点提醒我开会",
                "recurrence": {"kind": "CRON", "cron": "0 9 * * *"},
                "payload": {"kind": "REMINDER", "text": "开会"},
            },
        )
    finally:
        await client.aclose()
    assert result["error"]["code"] == "SCHEDULE_TIMEZONE_REQUIRED"
async def test_b123_tools_cannot_touch_other_users_schedule(
    schedule_materials: _FakeMaterials,
) -> None:
    """别人的 Schedule 生命周期一律 404（不暴露存在性）。

    Task 侧的越权断言落在立即任务链上；该链的 create-task 端点正由 TASK-016 迁移，
    届时随它一起恢复（这里不重复一份会跟着 500 的断言）。
    """
    skill = _async_skill()
    schedule_materials.materials = _skill_materials(skill)
    owner, intruder = uuid.uuid4(), uuid.uuid4()
    client = _client()
    owner_ctx = _submission_context(actor_user_id=owner, skill=skill, delivery_route=ROUTE)
    intruder_tools = _task_tools(
        client, _submission_context(actor_user_id=intruder, skill=skill, delivery_route=ROUTE), skill
    )
    try:
        draft = await _invoke(
            _task_tools(client, owner_ctx, skill),
            DRAFT_SCHEDULE_TOOL,
            {
                "instruction": "每天 9 点用策略检查 Skill 跑一次",
                "timezone": "Asia/Shanghai",
                "recurrence": {"kind": "CRON", "cron": "0 9 * * *"},
                "payload": {"kind": "SKILL_PLAN", "skill_key": skill.key, "input": {}, "argv": []},
            },
        )
        assert draft["preview_publication"] == "UNPUBLISHED"
        stored = await _owner_draft(owner)
        schedule = await _confirm_draft(
            client, actor=owner, draft={"draft_id": str(stored.id), "draft_hash": stored.draft_hash}
        )
        paused = await _invoke(
            intruder_tools, PAUSE_SCHEDULE_TOOL, {"schedule_id": schedule["schedule_id"]}
        )
        listed = await _invoke(intruder_tools, LIST_SCHEDULES_TOOL, {})
    finally:
        await client.aclose()

    # 跨用户一律「不存在」（不暴露存在性）：生命周期面用 SCHEDULE_NOT_FOUND。
    assert paused["error"]["code"] == "SCHEDULE_NOT_FOUND"
    assert listed["items"] == [], "别人的 Schedule 不出现在列表里"
    async with worker_session_factory()() as session:
        row = await session.get(TaskSchedule, uuid.UUID(schedule["schedule_id"]))
    assert row is not None and row.status == "ACTIVE", "越权动作不能改动对方的状态"


async def test_b123_run_channel_builds_delivery_route_for_background_tasks() -> None:
    """Run 持久化的入站渠道 → DeliveryRoute；缺接收方时不投递。"""
    route = delivery_route_of(
        {
            "type": "WECOM",
            "entry_id": str(uuid.uuid4()),
            "bot_id": "bot-1",
            "external_user_id": "wotv-1",
            "external_conversation_id": "c1",
        }
    )
    assert route == DeliveryRouteInput(
        channel="WECOM", bot_id="bot-1", external_user_id="wotv-1", external_conversation_id="c1"
    )
    assert delivery_route_of({"type": "WECOM", "entry_id": str(uuid.uuid4()), "bot_id": "bot-1"}) is None
    assert delivery_route_of(None) is None
