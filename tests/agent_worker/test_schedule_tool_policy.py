"""TASK-018：per-job 工具面只收紧，不越权；平台只读工具按策略注册。"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import httpx
import pytest
from muad_agent_core.agent import AgentRunner, AgentRunRequest, AgentRunStatus
from muad_agent_core.model.openai_provider import OpenAICompatibleProvider
from muad_agent_core.tools import ToolCall, ToolError, ToolExecutionPipeline
from muad_agent_tools.shared.attachments import AttachmentReadTools
from muad_agent_worker.application.agentic.mcp import McpToolBox
from muad_agent_worker.application.agentic.output_tools import ListOutputsTool
from muad_agent_worker.application.agentic.run import agent_policy, prompt_skills
from muad_agent_worker.application.agentic.scheduled_turn import base_messages, task_run_input
from muad_agent_worker.application.agentic.snapshot import FrozenAgenticExecution
from muad_agent_worker.application.agentic.suspension import AgenticSuspension
from muad_agent_worker.application.agentic.tools import ScheduledPlatformTools, build_registry
from muad_agent_worker.application.agentic.turn_result import ResultRecorder
from muad_agent_worker.application.agentic.workspace import WorkspaceShellTool
from muad_agent_worker.infrastructure.models.task import TaskExecution
from muad_agent_worker.worker.agentic_skills import AgenticSkillTools
from muad_contracts import SnapshotAgent, SnapshotGrants, SnapshotModel
from muad_contracts.scheduling import TaskExecutionSnapshotV4
from sqlalchemy.ext.asyncio import async_sessionmaker


def _frozen(
    *, tools_allow: tuple[str, ...] = (), scheduled: bool = True, agent_access: bool = True,
) -> FrozenAgenticExecution:
    snapshot = TaskExecutionSnapshotV4(
        mode="AGENTIC",
        agent=SnapshotAgent(id=uuid.uuid4(), key="agent", revision=1, instructions="hi"),
        model=SnapshotModel(id=uuid.uuid4(), revision=1),
        grants=SnapshotGrants(agent_access=agent_access),
        allowlist=[],
        budget={},
    )
    task = TaskExecution(
        id=uuid.uuid4(),
        trigger_type="SCHEDULED" if scheduled else "IMMEDIATE",
        input_json={"tools_allow": list(tools_allow)} if tools_allow else {},
        deadline_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    return FrozenAgenticExecution(task, snapshot, "整理本周客户报告", {}, {})


class _FakeTaskQuery:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def list_tasks(self, *, limit: int):
        self.calls.append(("list", limit))
        return [{"task_id": "t-1", "status": "COMPLETED", "summary": "ok"}]

    async def get_task(self, task_id):
        self.calls.append(("get", task_id))
        return {"task_id": str(task_id), "status": "COMPLETED", "summary": "ok"}


def _registry(tools_allow: tuple[str, ...] = (), *, task_query=None):
    platform = ScheduledPlatformTools(
        zone=ZoneInfo("Asia/Shanghai"),
        result_recorder=ResultRecorder(),
        task_query=task_query,
    )
    return build_registry(_frozen(tools_allow=tools_allow), mcp=None, skills=None, platform=platform)


def test_default_tool_policy_follows_owner_and_registers_read_only_tools() -> None:
    names = {definition.name for definition in _registry().registry.list()}

    assert "current_time" in names
    assert "record_result" in names
    assert "ask_user" not in names


async def test_record_result_is_bound_only_to_this_execution() -> None:
    recorder, other = ResultRecorder(), ResultRecorder()
    platform = ScheduledPlatformTools(zone=ZoneInfo("Asia/Shanghai"), result_recorder=recorder)
    built = build_registry(_frozen(), mcp=None, skills=None, platform=platform)
    handler = built.registry.get("record_result").handler
    assert handler is not None
    call = ToolCall(call_id="result", name="record_result")
    invalid = await handler({"status": "unknown"}, call=call)
    assert json.loads(invalid.content)["status"] == "INVALID"
    assert recorder.status is None
    await handler({"status": "done"}, call=call)
    assert recorder.status == "done"
    assert other.status is None


async def test_scheduled_provider_receives_only_frozen_tools_in_order() -> None:
    from agent_worker.test_scheduled_v2_agentic_adapter import agentic_snapshot

    frozen = replace(_frozen(), snapshot=TaskExecutionSnapshotV4.model_validate(agentic_snapshot()))
    platform = ScheduledPlatformTools(
        zone=ZoneInfo("Asia/Shanghai"), result_recorder=ResultRecorder(), task_query=_FakeTaskQuery(),
    )
    registry = build_registry(
        frozen, mcp=Mock(spec=McpToolBox), skills=Mock(spec=AgenticSkillTools), platform=platform,
        workspace=WorkspaceShellTool(runner=Mock(), artifacts=None, task=frozen.task),
        attachments=AttachmentReadTools(AsyncMock()),
        outputs=ListOutputsTool(async_sessionmaker(), frozen.task),
    ).registry
    bodies: list[bytes] = []

    def capture(post: httpx.Request) -> httpx.Response:
        bodies.append(post.content)
        choice = {"message": {"content": "ok"}, "finish_reason": "stop"}
        return httpx.Response(200, json={"choices": [choice]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
        provider = OpenAICompatibleProvider(
            base_url="https://llm.test/v1", model="gpt-test", api_key=None, client=client,
        )
        runner = AgentRunner(provider=provider, registry=registry)
        result = await runner.run(AgentRunRequest(
            "gpt-test", frozen.instructions, base_messages(frozen, None),
            run_input=task_run_input(frozen, None), reply_timezone="Asia/Shanghai",
            skills=prompt_skills(frozen), policy=agent_policy(frozen),
        ))
    assert result.status is AgentRunStatus.COMPLETED
    (body,) = bodies
    names = [tool["function"]["name"] for tool in json.loads(body)["tools"]]
    assert names == [
        "mcp__crm__customer_report", "execute", "load_skill", "read_skill_resource", "search_skills",
        "current_time", "list_tasks", "get_task", "record_result", "read_attachment", "view_image",
        "list_outputs",
    ]
    assert [tool.name for tool in registry.list()] == ["mcp::crm::customer.report", *names[1:]]
    assert [tool.name for tool in registry.list() if not tool.externalizable_result] == [
        "load_skill", "read_skill_resource", "read_attachment", "list_outputs",
    ]
    assert b"attachment_ids" not in body
    assert hashlib.sha256(body).hexdigest() == (
        "706c592ffc4cd2953800c7a18eef234cc21a59713106cc50452ed384c4387d0e"
    )


def test_no_agent_access_exposes_no_scheduled_tools() -> None:
    frozen = _frozen(agent_access=False)
    platform = ScheduledPlatformTools(
        zone=ZoneInfo("Asia/Shanghai"), result_recorder=ResultRecorder(), task_query=_FakeTaskQuery(),
    )
    built = build_registry(
        frozen, mcp=None, skills=None, platform=platform,
        outputs=ListOutputsTool(async_sessionmaker(), frozen.task),
    )
    assert built.registry.model_tools() == ()
    assert not built.allowed


async def test_internal_non_scheduled_ask_user_stages_only_a_valid_question() -> None:
    """仅构造内部非定时 AGENTIC 分支，不代表创建接口向用户开放。"""
    frozen = _frozen(scheduled=False)
    suspension = AgenticSuspension(execution_id=frozen.execution_id)
    built = build_registry(frozen, mcp=None, skills=None, human=suspension)
    (ask,) = built.registry.model_tools()
    assert ask.name == "ask_user"
    assert list(ask.input_schema["properties"]) == ["question", "input_schema"]
    assert ask.handler is not None
    call = ToolCall(call_id="ask", name=ask.name)
    invalid = await ask.handler({"question": "确认？", "input_schema": []}, call=call)
    assert json.loads(invalid.content) == {"status": "INVALID", "error": "input_schema must be an object"}
    assert suspension.suspend_request is None
    schema = {"type": "boolean"}
    pending = await ask.handler({"question": " 确认？ ", "input_schema": schema}, call=call)
    assert json.loads(pending.content) == {"status": "QUESTION_PENDING"}
    staged = suspension.suspend_request
    assert staged is not None and staged.text_prompt == "确认？"
    assert staged.input_schema == schema
    assert staged.deadline_at == frozen.deadline_at


def test_explicit_policy_cannot_add_current_time_when_omitted() -> None:
    names = {
        definition.name
        for definition in _registry(("SKILL:" + str(uuid.uuid4()) + ":run",)).registry.list()
    }

    assert "current_time" not in names
    assert "record_result" in names
    assert "ask_user" not in names


async def test_task_query_tools_are_owner_scoped_and_bounded() -> None:
    query = _FakeTaskQuery()
    registry = _registry(task_query=query)
    names = {definition.name for definition in registry.registry.list()}

    assert {"list_tasks", "get_task"} <= names
    listed = registry.registry.get("list_tasks")
    fetched = registry.registry.get("get_task")
    assert listed.handler is not None and fetched.handler is not None
    payload = json.loads(
        (await listed.handler(
            {"limit": 99}, call=ToolCall(call_id="call-list", name="list_tasks")
        )).content
    )
    assert payload["tasks"][0]["task_id"] == "t-1"
    assert query.calls[-1] == ("list", 20)

    task_id = uuid.uuid4()
    found = json.loads(
        (await fetched.handler(
            {"task_id": str(task_id)},
            call=ToolCall(call_id="call-get", name="get_task"),
        )).content
    )
    assert found["status"] == "FOUND"
    assert query.calls[-1] == ("get", task_id)


@pytest.mark.parametrize(("tools_allow", "expected"), [
    ((), {"list_tasks", "get_task"}),
    (("*",), {"list_tasks", "get_task"}),
    (("PLATFORM:list_tasks",), {"list_tasks"}),
    (("PLATFORM:get_task",), {"get_task"}),
    (("PLATFORM:get_task", "PLATFORM:list_tasks"), {"list_tasks", "get_task"}),
    (("PLATFORM:current_time",), set()),
    (("MCP:crm:list_tasks",), set()),
])
async def test_task_query_registration_and_execution_use_each_frozen_name(
    tools_allow: tuple[str, ...], expected: set[str],
) -> None:
    query = _FakeTaskQuery()
    built = _registry(tools_allow, task_query=query)
    pipeline = ToolExecutionPipeline(registry=built.registry, policy=built.policy)
    visible = {tool.name for tool in built.registry.model_tools()}
    assert visible == set(built.allowed)
    assert visible & {"list_tasks", "get_task"} == expected
    task_id = uuid.uuid4()
    for name, arguments in (("list_tasks", {"limit": 3}), ("get_task", {"task_id": str(task_id)})):
        call = pipeline.prepare(call_id=name, tool_name=name, arguments=arguments)
        assert built.allowlist_decision(call).allowed == (name in expected)
        execution = await pipeline.execute(call)
        if name in expected:
            assert execution.status == "SUCCEEDED"
            assert built.allowed[name].allowlist_key == f"PLATFORM:{name}"
        else:
            assert execution.status == "NOT_FOUND"
            assert execution.result.outcome.error_code == "TOOL_NOT_FOUND"
    assert query.calls == [
        request for name, request in (("list_tasks", ("list", 3)), ("get_task", ("get", task_id)))
        if name in expected
    ]


@pytest.mark.parametrize(("name", "arguments", "error"), [
    ("list_tasks", {"limit": True}, "limit must be an integer"),
    ("get_task", {"task_id": "bad-id"}, "task_id must be a UUID"),
])
async def test_invalid_task_queries_do_not_read(
    name: str, arguments: dict[str, object], error: str,
) -> None:
    query = _FakeTaskQuery()
    definition = _registry(task_query=query).registry.get(name)
    assert definition.handler is not None
    result = await definition.handler(arguments, call=ToolCall(call_id="invalid", name=name))
    assert json.loads(result.content) == {"status": "INVALID", "error": error}
    assert query.calls == []


async def test_workspace_is_baseline_for_agent_turn_even_with_explicit_mcp_only() -> None:
    """workspace 是 AGENT_TURN 基线能力，不属于 tools_allow 的外部工具白名单。"""
    class Workspace:
        supports_platforms = False

        async def execute(self, arguments, *, call):
            from muad_agent_core.tools import ToolResult

            return ToolResult("workspace-ok")

    platform = ScheduledPlatformTools(
        zone=ZoneInfo("Asia/Shanghai"),
        result_recorder=ResultRecorder(),
    )
    frozen = _frozen(tools_allow=("MCP:crm:read",))
    registry = build_registry(
        frozen,
        mcp=None,
        skills=None,
        platform=platform,
        workspace=Workspace(),  # type: ignore[arg-type]
    )
    definition = registry.registry.get("execute")
    assert definition is not None and definition.handler is not None
    assert "Call execute directly" in definition.description
    assert "required approvals" in definition.description
    assert "$SKILL_OUTPUT_DIR" in definition.description
    assert "Nobody is available" not in definition.description
    assert "target=draft" not in definition.description

    assert definition.write_targets is not None
    targets = definition.write_targets(
        {"target": "workspace", "command": "pwd", "skill_key": "ignored"}
    )
    assert targets == frozenset({f"workspace:{frozen.task.id}"})

    with pytest.raises(ToolError) as caught:
        await definition.handler(
            {"target": "workspace", "command": "pwd", "skill_key": "crm"},
            call=ToolCall(call_id="call-workspace", name="execute"),
        )
    assert caught.value.code == "COMMON_VALIDATION_ERROR"
