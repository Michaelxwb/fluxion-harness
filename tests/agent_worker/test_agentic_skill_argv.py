"""Skill tools carry stdin input and CLI argv as two separate contracts."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from muad_agent_core.skill import SkillExecutionRequest, SkillExecutionResult, SkillExecutionStatus
from muad_agent_core.tools import ToolCall, ToolError, ToolExecutionPipeline, ToolResult
from muad_agent_worker.application.agentic.snapshot import load_frozen_execution
from muad_agent_worker.application.agentic.suspension import AgenticSuspension
from muad_agent_worker.application.agentic.tools import build_registry
from muad_agent_worker.worker.agentic_skills import AgenticSkillTools
from muad_agent_worker.worker.executor import TaskExecutionError
from muad_contracts import (
    CompletionMode,
    OperationStatus,
    SnapshotSkill,
    TaskToolOperationOwner,
    TaskToolOperationRecoveryView,
    TaskToolOperationView,
)
from muad_skill_sdk.skill_resources import MAX_RESOURCE_PAGE_LINES

from agent_worker.conftest import TenantContext
from agent_worker.test_scheduled_v2_agentic_adapter import (
    ARTIFACT_ID,
    CHECKSUM,
    SKILL_ID,
    STAGING_TOOL,
    agentic_snapshot,
    insert_task,
)

pytestmark = pytest.mark.integration


def _skill(channel: str, *, execution_mode: str = "SYNC") -> SnapshotSkill:
    return SnapshotSkill(
        skill_id=SKILL_ID,
        key="report",
        artifact_id=ARTIFACT_ID,
        version="1.0.0",
        checksum=CHECKSUM,
        storage_key="skills/report.zip",
        source="ADMIN",
        risk_level="normal",
        execution_mode=execution_mode,
        frontmatter={
            "key": "report", "name": "报告", "description": "生成报告",
            "invocation_contract": {
                "version": 1,
                "invocation": channel,
                "schema": {
                    "type": "object",
                    "properties": {"date": {"type": "string"}},
                    "required": ["date"],
                    "additionalProperties": False,
                },
            },
        },
    )


class _RecordingRunner:
    args_hash: str | None = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], tuple[str, ...], str]] = []

    async def call(
        self,
        skill: SnapshotSkill,
        tool_name: str,
        input: dict[str, Any],
        argv: tuple[str, ...],
        *,
        call_id: str,
        args_hash: str | None = None,
    ) -> str:
        self.args_hash = args_hash
        self.calls.append((tool_name, dict(input), tuple(argv), call_id))
        return "ok"


async def test_skill_tool_schema_separates_input_from_argv(tenant: TenantContext) -> None:
    snapshot = agentic_snapshot()
    snapshot["skills"][0]["execution_mode"] = "SYNC"
    snapshot["tools"][0]["execution_mode"] = "SYNC"
    task = await insert_task(tenant, snapshot)
    frozen = load_frozen_execution(task)
    runner = _RecordingRunner()

    registry = build_registry(frozen, mcp=None, skills=runner)  # type: ignore[arg-type]
    definition = registry.registry.get("execute")
    schema = dict(definition.input_schema)

    assert schema["additionalProperties"] is False
    assert schema["properties"]["input"] == {"type": "object"}
    assert schema["properties"]["argv"]["items"] == {"type": "string"}
    assert definition.handler is not None
    result = await definition.handler(
        {
            "target": "skill",
            "skill_key": "deliver",
            "tool": "deliver_report",
            "input": {"q": "本周"},
            "argv": ["--date", "2026-03-07"],
        },
        call=ToolCall(call_id="call-1", name=definition.name),
    )

    assert result.content == "ok"
    assert runner.calls == [
        (STAGING_TOOL, {"q": "本周"}, ("--date", "2026-03-07"), "call-1")
    ]


class _ReadSkills:
    async def load_skill(self, key: str) -> str:
        return "{}"

    async def read_skill_resource(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("over-limit read must not reach the skill")

    async def search_skills(self, query: str) -> str:
        return "{}"


async def test_read_skill_resource_rejects_limit_over_max(tenant: TenantContext) -> None:
    snapshot = agentic_snapshot()
    task = await insert_task(tenant, snapshot)
    frozen = load_frozen_execution(task)
    definition = build_registry(frozen, mcp=None, skills=_ReadSkills()).registry.get(
        "read_skill_resource"
    )
    assert definition is not None and definition.handler is not None

    with pytest.raises(ToolError) as excinfo:
        await definition.handler(
            {
                "skill_key": "deliver",
                "path": "references/guide.md",
                "limit_lines": MAX_RESOURCE_PAGE_LINES + 1,
            },
            call=ToolCall(call_id="call-read", name=definition.name),
        )

    assert excinfo.value.code == "COMMON_VALIDATION_ERROR"


async def test_invalid_argv_or_input_never_reaches_the_skill(tenant: TenantContext) -> None:
    snapshot = agentic_snapshot()
    snapshot["skills"][0]["execution_mode"] = "SYNC"
    snapshot["tools"][0]["execution_mode"] = "SYNC"
    task = await insert_task(tenant, snapshot)
    frozen = load_frozen_execution(task)
    runner = _RecordingRunner()
    definition = build_registry(frozen, mcp=None, skills=runner).registry.get("execute")  # type: ignore[arg-type]
    assert definition.handler is not None

    with pytest.raises(ToolError) as bad_argv:
        await definition.handler(
            {"target": "skill", "skill_key": "deliver", "tool": "deliver_report", "input": {}, "argv": [1]},
            call=ToolCall(call_id="call-1", name=definition.name),
        )
    assert bad_argv.value.code == "SKILL_ARGUMENTS_INVALID"
    with pytest.raises(ToolError) as bad_input:
        await definition.handler(
            {"target": "skill", "skill_key": "deliver", "tool": "deliver_report", "input": "not-an-object"},
            call=ToolCall(call_id="call-2", name=definition.name),
        )
    assert bad_input.value.code == "SKILL_ARGUMENTS_INVALID"
    assert runner.calls == []


@dataclass
class _CapturingExecutor:
    request: SkillExecutionRequest | None = None

    async def execute(self, request: SkillExecutionRequest) -> SkillExecutionResult:
        self.request = request
        return SkillExecutionResult(status=SkillExecutionStatus.SUCCEEDED, stdout="ok")


@dataclass
class _Resolver:
    root: Path

    async def ensure(self, *, artifact_id: str, storage_key: str, checksum: str) -> Path:
        return self.root


_CHANNELS = pytest.mark.parametrize(
    ("channel", "payload", "argv"),
    [("stdin", {"date": "2026-03-07"}, ()), ("argv", {}, ("--date", "2026-03-07"))],
)


@_CHANNELS
async def test_sync_skill_request_passes_input_and_argv_separately(
    channel: str, payload: dict[str, str], argv: tuple[str, ...],
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_worker.worker import agentic_skills

    async def passthrough(executor: Any, request: SkillExecutionRequest, **_: Any) -> Any:
        return await executor.execute(request)

    monkeypatch.setattr(agentic_skills, "execute_task_skill_with_egress", passthrough)
    task = await insert_task(tenant, agentic_snapshot())
    executor = _CapturingExecutor()
    tools = AgenticSkillTools(
        task=task,
        resolver=_Resolver(tmp_path),  # type: ignore[arg-type]
        executor=executor,  # type: ignore[arg-type]
        settings=tenant.settings,
        sessions=None,
        suspension=AgenticSuspension(execution_id=task.id),
        operations=None,
        workspace_store=None,
        create_async_child=False,
    )

    (tmp_path / "scripts").mkdir()
    selected = tmp_path / "scripts/report.mjs"
    selected.touch()
    skill = _skill(channel)
    skill.frontmatter["entrypoint"] = "scripts/report.mjs"
    with pytest.raises(TaskExecutionError) as mixed:
        await tools.call(skill, "run", {"company_id": "22921947"}, ("--date", "2026-03-07"), call_id="bad")
    assert mixed.value.detail and mixed.value.detail["reason"] == "CHANNEL_MISMATCH"
    assert executor.request is None
    result = await tools.call(skill, "run", payload, argv, call_id="call-1")

    assert isinstance(result, ToolResult)
    assert result.content == "ok"
    assert not result.outcome.is_failure
    assert executor.request is not None
    assert executor.request.script == selected
    assert executor.request.input == payload
    assert executor.request.argv == argv
    assert "argv" not in executor.request.input


@dataclass
class _RecordingOperations:
    submits: list[dict[str, Any]] = field(default_factory=list)
    operation_id: uuid.UUID = field(default_factory=uuid.uuid4)
    _last: dict[str, Any] = field(default_factory=dict)

    async def submit(self, **kwargs: Any) -> TaskToolOperationView:
        self.submits.append(kwargs)
        self._last = kwargs
        return self._view()

    async def get(self, **_: Any) -> TaskToolOperationView:
        return self._view()

    async def get_recovery(self, **_: Any) -> TaskToolOperationRecoveryView:
        view = self._view()
        return TaskToolOperationRecoveryView(
            operation_id=view.operation_id,
            status=view.status,
            task_id=view.task_id,
            tool_name=view.tool_name,
            arguments=dict(self._last.get("arguments") or {}),
            input_hash="sha256:test",
        )

    def _view(self) -> TaskToolOperationView:
        return TaskToolOperationView(
            operation_id=self.operation_id,
            owner=TaskToolOperationOwner(task_execution_id=self._last["execution_id"]),
            source_tool_call_id=self._last["call_id"],
            tool_name=self._last["tool_name"],
            completion_mode=CompletionMode.JOIN,
            status=OperationStatus.SUBMITTED,
            cancel_requested=False,
            result=None,
        )


@_CHANNELS
async def test_async_child_task_keeps_input_in_stdin_and_argv_in_snapshot(
    channel: str, payload: dict[str, str], argv: tuple[str, ...],
    tenant: TenantContext, tmp_path: Path
) -> None:
    from muad_agent_worker.infrastructure.models.task import TaskExecution
    from sqlalchemy import select

    task = await insert_task(tenant, agentic_snapshot())
    operations = _RecordingOperations()
    skill = _skill(channel, execution_mode="ASYNC")
    tools = AgenticSkillTools(
        task=task,
        resolver=_Resolver(tmp_path),  # type: ignore[arg-type]
        executor=object(),  # type: ignore[arg-type]
        settings=tenant.settings,
        sessions=tenant.session_factory,
        suspension=AgenticSuspension(execution_id=task.id),
        operations=operations,  # type: ignore[arg-type]
        workspace_store=None,
        create_async_child=True,
        skills={skill.skill_id: skill},
    )

    await tools.call(
        skill,
        f"skill::{skill.skill_id}::run",
        payload,
        argv,
        call_id="call-1",
    )

    assert operations.submits[0]["arguments"] == {
        "input": payload,
        "argv": list(argv),
    }
    async with tenant.session_factory() as session:
        child = await session.scalar(
            select(TaskExecution).where(
                TaskExecution.source_operation_id == operations.operation_id
            )
        )
    assert child is not None
    assert child.task_type == "SKILL"
    assert child.input_json == payload
    assert child.execution_snapshot_json["argv"] == list(argv)


@pytest.mark.parametrize("loss", ["cancel_requested", "lease_epoch", "deadline_at", "lease_until"])
async def test_async_child_creation_and_batch_fanout_require_original_live_parent(
    tenant: TenantContext, tmp_path: Path, loss: str,
) -> None:
    from datetime import timedelta

    from muad_agent_worker.application.batch_fanout import BatchFanoutService, BatchFanoutStaleError
    from muad_agent_worker.application.execution_lease import AgenticLeaseLost
    from muad_agent_worker.infrastructure.models.task import TaskExecution
    from sqlalchemy import func, select, update

    from agent_worker.test_batch_fanout import _plan

    task = await insert_task(tenant, agentic_snapshot())
    skill = _skill("stdin", execution_mode="ASYNC")
    tools = AgenticSkillTools(
        task=task, resolver=_Resolver(tmp_path), executor=_CapturingExecutor(),
        settings=tenant.settings, sessions=tenant.session_factory, operations=None,
        suspension=AgenticSuspension(execution_id=task.id), skills={skill.skill_id: skill},
    )
    async with tenant.session_factory() as session, session.begin():
        past = func.statement_timestamp() - timedelta(seconds=1)
        changed = {
            "cancel_requested": True, "lease_epoch": task.lease_epoch + 1,
            "deadline_at": past, "lease_until": past,
        }
        await session.execute(update(TaskExecution).where(TaskExecution.id == task.id).values(
            {loss: changed[loss]}
        ))
    with pytest.raises(AgenticLeaseLost):
        await tools.ensure_child(
            call_id="call-1", operation_id=uuid.uuid4(), tool_name=f"skill::{skill.skill_id}::run",
            arguments={"input": {"date": "2026-12-27"}},
        )
    with pytest.raises(BatchFanoutStaleError):
        await BatchFanoutService(tenant.session_factory, tenant.settings).fan_out(task, _plan())
    async with tenant.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(TaskExecution).where(
            TaskExecution.tenant_id == tenant.tenant_id, TaskExecution.parent_id == task.id,
        )) == 0


async def test_execute_skill_keeps_prepared_hash_when_routing_strips_spaces(tenant: TenantContext) -> None:
    task = await insert_task(tenant, agentic_snapshot())
    runner = _RecordingRunner()
    tools = build_registry(load_frozen_execution(task), mcp=None, skills=runner)
    pipeline = ToolExecutionPipeline(registry=tools.registry)
    prepared = pipeline.prepare(
        call_id="call-1", tool_name="execute",
        arguments={"target": "skill", "skill_key": " deliver ", "input": {"q": "report"}},
    )
    result = await pipeline.execute(prepared)
    assert result.status == "SUCCEEDED"
    assert runner.args_hash == prepared.args_hash
