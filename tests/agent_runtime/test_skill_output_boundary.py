"""Runtime Skill output boundary (FEAT-17 / TASK-019)."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from muad_agent_core.agent import AgentPolicy
from muad_agent_core.failures import failure_hint
from muad_agent_core.skill import (
    OutputFile,
    SkillExecutionResult,
    SkillExecutionStatus,
    checksum_file,
)
from muad_agent_core.tools import ToolCall, ToolResult
from muad_agent_runtime.application.attachments.output_service import (
    SkillOutputArtifactRegistrar,
)
from muad_agent_runtime.application.attachments.tools import (
    AttachmentToolError,
    AttachmentToolSet,
)
from muad_agent_runtime.application.skill_tools import (
    EXECUTE_TOOL,
    SkillToolSet,
    _skill_tool_result,
    build_skill_registry,
)
from muad_agent_tools.ports import DeliveryOutcome, DeliveryReceipt
from muad_contracts import DeliveryRouteInput

from tests.agent_runtime.test_skill_tools import (
    SKILL_KEY,
    _dev_executor,
    _env_for,
)

pytestmark = pytest.mark.unit


class _RecordingRegistrar:
    def __init__(self) -> None:
        self.registered: list[OutputFile] = []
        self.rejected: dict[str, str] = {}

    async def register(self, output: OutputFile) -> str:
        self.registered.append(output)
        return f"art-{len(self.registered)}"

    def record_rejected(self, relative_path: str, reason: str) -> None:
        self.rejected[relative_path] = reason

    def rejected_reason(self, relative_path: str) -> str | None:
        return self.rejected.get(relative_path)


def _skill_md() -> str:
    return (
        "---\nname: demo-skill\ndescription: demo skill for runtime tests\n"
        "execution: sync\nplatform_label: Demo\n---\n\n# Demo Skill\n\nRun scripts/main.py.\n"
    )


def _registry(
    tmp_path: Path,
    script: str,
    registrar: _RecordingRegistrar,
    *,
    deadline_ms: int = 30_000,
) -> object:
    env = _env_for(
        tmp_path,
        {"SKILL.md": _skill_md(), "scripts/main.py": script},
        contract={
            "version": 1,
            "invocation": "stdin",
            "schema": {
                "type": "object",
                "properties": {"question": {"type": "string"}},
                "additionalProperties": False,
            },
        },
    )
    return build_skill_registry(
        cache=env.cache,
        skills=(env.skill,),
        policy=AgentPolicy(deadline_ms=deadline_ms),
        executor=_dev_executor(),
        workspace_dir=tmp_path / "workspace",
        execution_id="exec-boundary",
        output_registrar=registrar,
    )


@pytest.mark.asyncio
async def test_stdout_limit_natural_completion_registers_outputs_and_returns_refs(
    tmp_path: Path,
) -> None:
    registrar = _RecordingRegistrar()
    script = (
        "import os, pathlib, sys\n"
        "out = pathlib.Path(os.environ['SKILL_OUTPUT_DIR'])\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "(out / 'report.txt').write_text('complete', encoding='utf-8')\n"
        "sys.stdout.write('x' * 100000)\n"
        "sys.stdout.flush()\n"
    )
    registry = _registry(tmp_path, script, registrar)
    definition = registry.get(EXECUTE_TOOL)
    assert definition is not None and definition.handler is not None
    arguments = {
        "target": "skill",
        "skill_key": SKILL_KEY,
        "input": {"question": "hi"},
    }
    call = ToolCall(call_id="call-stdout", name=EXECUTE_TOOL, arguments=arguments)

    result = await definition.handler(arguments, call=call)
    payload = json.loads(result.content)

    assert len(registrar.registered) == 1
    assert result.outcome.error_code == "SKILL_STDOUT_LIMIT"
    assert result.outcome.business_status.value == "FAILED"
    assert result.outcome.failure_layer.value == "CONTENT"
    assert result.outcome.exit_code == 0
    assert result.outcome.evidence.output_truncated is True
    assert result.outcome.evidence.diagnostic["output_notice"] == "SKILL_STDOUT_LIMIT"
    assert result.outcome.evidence.diagnostic["output_truncated"] is True
    assert result.outcome.required_count == 1
    assert result.outcome.all_required_registered is True
    assert result.outcome.artifact_refs[0].artifact_id == "art-1"
    assert result.outcome.artifact_refs[0].tool_call_id == "call-stdout"
    assert payload["error"]["code"] == "SKILL_STDOUT_LIMIT"
    assert "standard output or error output" in payload["error"]["message"]
    assert payload["error_code"] == "SKILL_STDOUT_LIMIT"
    assert payload["output_notice"] == "SKILL_STDOUT_LIMIT"
    assert payload["output_truncated"] is True
    assert payload["required_count"] == 1
    assert payload["all_required_registered"] is True
    assert payload["registration_failures"] == []
    assert payload["outputs"][0]["artifact_id"] == "art-1"
    assert payload["outputs"][0]["version"] == 1
    assert payload["artifact_refs"][0]["artifact_id"] == "art-1"


@pytest.mark.asyncio
async def test_stdout_limit_forced_termination_is_diagnostic_only_and_blocks_path_delivery(
    tmp_path: Path,
) -> None:
    registrar = _RecordingRegistrar()
    script = (
        "import os, pathlib, sys, time\n"
        "out = pathlib.Path(os.environ['SKILL_OUTPUT_DIR'])\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "(out / 'partial.txt').write_text('partial', encoding='utf-8')\n"
        "sys.stdout.write('x' * 100000)\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    workspace = tmp_path / "workspace"
    registry = _registry(tmp_path, script, registrar, deadline_ms=900)
    definition = registry.get(EXECUTE_TOOL)
    assert definition is not None and definition.handler is not None
    arguments = {"target": "skill", "skill_key": SKILL_KEY, "input": {"question": "hi"}}
    call = ToolCall(call_id="call-forced", name=EXECUTE_TOOL, arguments=arguments)

    result = await definition.handler(arguments, call=call)
    payload = json.loads(result.content)

    assert registrar.registered == []
    assert result.outcome.error_code == "SKILL_STDOUT_LIMIT"
    assert result.outcome.artifact_refs == ()
    assert result.outcome.all_required_registered is False
    assert result.outcome.registration_failures == (
        {"relative_path": "partial.txt", "error_code": "SKILL_STDOUT_LIMIT"},
    )
    assert "partial.txt" in registrar.rejected
    assert payload["outputs"] == []
    assert payload["required_count"] == 1
    assert payload["all_required_registered"] is False
    assert payload["registration_failures"] == [
        {"relative_path": "partial.txt", "error_code": "SKILL_STDOUT_LIMIT"}
    ]
    rejected_workspace_path = next(
        path for path in registrar.rejected if path.startswith("outputs/")
    )
    assert (workspace / rejected_workspace_path).is_file()

    output_file = OutputFile(
        relative_path="partial.txt",
        size=7,
        checksum=checksum_file(workspace / rejected_workspace_path),
        path=workspace / rejected_workspace_path,
    )
    tool_set = AttachmentToolSet(
        session_factory=lambda: None,  # type: ignore[arg-type,return-value]
        artifact_root=str(tmp_path / "artifacts"),
        tenant_id="tenant",
        run_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        has_delivery_route=True,
        delivery_route=DeliveryRouteInput(
            channel="WECOM", bot_id="bot-1", external_user_id="ext-1"
        ),
        workspace_dir=workspace,
        output_registrar=SkillOutputArtifactRegistrar(object()),  # type: ignore[arg-type]
    )
    assert output_file.relative_path == "partial.txt"
    tool_set._output_registrar.record_rejected(  # type: ignore[union-attr]
        rejected_workspace_path, "SKILL_STDOUT_LIMIT"
    )
    with pytest.raises(AttachmentToolError) as caught:
        await tool_set.deliver_artifact(
            {"path": rejected_workspace_path},
            call=ToolCall(
                call_id="call-deliver-rejected",
                name="deliver_artifact",
                arguments={"path": rejected_workspace_path},
            ),
        )
    assert caught.value.code == "ATTACHMENT_WRITE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_directory_limit_never_registers_outputs_even_when_status_is_succeeded() -> None:
    registrar = _RecordingRegistrar()
    tool_set = object.__new__(SkillToolSet)
    tool_set._output_registrar = registrar
    path = Path("/tmp/out")
    result = SkillExecutionResult(
        status=SkillExecutionStatus.SUCCEEDED,
        output_notice="SANDBOX_OUTPUT_LIMIT",
        outputs=(OutputFile("a.txt", 1, "sha256:" + "a" * 64, path),),
    )

    entries = await tool_set._register_outputs(result)

    assert registrar.registered == []
    assert entries[0]["artifact_id"] is None
    assert entries[0]["error"] == "SANDBOX_OUTPUT_LIMIT"


@pytest.mark.asyncio
async def test_partial_registration_failure_keeps_required_count_and_failure_diagnostic() -> None:
    class _FailingRegistrar(_RecordingRegistrar):
        async def register(self, output: OutputFile) -> str:
            if output.relative_path == "b.txt":
                raise OSError("disk full")
            return await super().register(output)

    registrar = _FailingRegistrar()
    tool_set = object.__new__(SkillToolSet)
    tool_set._output_registrar = registrar
    result = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED,
        output_notice="SKILL_STDOUT_LIMIT",
        output_truncated=True,
        process_completed=True,
        completion_proven=True,
        exit_code=0,
        outputs=(
            OutputFile("a.txt", 1, "sha256:" + "a" * 64, Path("/tmp/a.txt")),
            OutputFile("b.txt", 1, "sha256:" + "b" * 64, Path("/tmp/b.txt")),
        ),
    )
    entries = await tool_set._register_outputs(result)
    tool_result = _skill_tool_result(result, entries, call_id="call-partial")
    payload = json.loads(tool_result.content)

    assert [entry.get("artifact_id") for entry in entries] == ["art-1", None]
    assert tool_result.outcome.required_count == 2
    assert tool_result.outcome.all_required_registered is False
    assert tool_result.outcome.artifact_refs == ()
    assert payload["outputs"] == [entry for entry in payload["outputs"] if entry["artifact_id"]]
    assert payload["required_count"] == 2
    assert payload["all_required_registered"] is False
    assert payload["registration_failures"] == [
        {"relative_path": "b.txt", "error_code": "OSError"}
    ]


def test_delivery_fact_is_neutral_and_marks_only_confirmed_delivery() -> None:
    row = SimpleNamespace(id=uuid.uuid4(), version=2, checksum="sha256:" + "a" * 64)
    delivered = AttachmentToolSet._delivery_tool_result(
        DeliveryReceipt(outcome=DeliveryOutcome.DELIVERED, artifact_id=str(row.id), text="ok"),
        row=row,  # type: ignore[arg-type]
        call_id="call-deliver",
    )
    assert delivered.outcome.delivery_fact is not None
    assert delivered.outcome.delivery_fact.confirmed is True
    assert delivered.outcome.delivery_fact.artifact_id == str(row.id)
    assert delivered.outcome.delivery_fact.version == "2"
    assert delivered.outcome.delivery_fact.checksum == row.checksum

    unconfirmed = AttachmentToolSet._delivery_tool_result(
        DeliveryReceipt(outcome=DeliveryOutcome.UNCONFIRMED, artifact_id=str(row.id), text="?")
        ,
        row=row,  # type: ignore[arg-type]
        call_id="call-deliver-unconfirmed",
    )
    assert unconfirmed.outcome.delivery_fact is not None
    assert unconfirmed.outcome.delivery_fact.confirmed is False
    assert unconfirmed.outcome.control.outcome_known is False


def test_output_limit_hints_are_specific_and_actionable() -> None:
    zh = failure_hint("SKILL_STDOUT_LIMIT", locale="zh-CN")
    en = failure_hint("SKILL_STDOUT_LIMIT", locale="en-US")
    directory = failure_hint("SANDBOX_OUTPUT_LIMIT", locale="zh-CN")
    assert zh.known is True and "标准输出" in zh.title
    assert "写入输出" in zh.next_step or "输出文件" in zh.next_step
    assert "standard output or error output" in en.title
    assert "联系管理员" not in zh.title + zh.next_step
    assert directory.known is True and "输出目录" in directory.title
    assert "联系管理员" not in directory.title + directory.next_step


@pytest.mark.asyncio
async def test_runner_confirmed_delivery_clears_pending_and_keeps_failure_evidence() -> None:
    from muad_agent_core.agent import AgentRunner, AgentRunRequest, AgentRunStatus
    from muad_agent_core.model import ModelMessage, ModelResponse, ModelRole, ModelToolCall
    from muad_agent_core.tools import (
        BusinessStatus,
        ExecutionOutcome,
        FailureControl,
        FailureLayer,
        RetryDisposition,
        ToolDefinition,
        ToolEffect,
        ToolRegistry,
    )
    from muad_agent_core.tools.outcome import (
        DeliveryFact,
        FailureArtifactRef,
        not_applicable_outcome,
    )

    checksum = "sha256:" + "a" * 64

    class _Provider:
        def __init__(self) -> None:
            self.script = [
                ModelResponse(
                    content="",
                    finish_reason="tool_calls",
                    tool_calls=(
                        ModelToolCall(id="c-skill", name="execute", arguments={}),
                    ),
                ),
                ModelResponse(
                    content="",
                    finish_reason="tool_calls",
                    tool_calls=(
                        ModelToolCall(
                            id="c-deliver", name="deliver_artifact", arguments={}
                        ),
                    ),
                ),
                ModelResponse(content="已交付", finish_reason="stop"),
            ]
            self.requests = []

        async def complete(self, request):  # noqa: ANN001, ANN202
            self.requests.append(request)
            return self.script.pop(0)

    registry = ToolRegistry()

    async def execute_tool(arguments, *, call):  # noqa: ANN001, ANN202
        return ToolResult(
            "failed",
            call_id=call.call_id,
            outcome=ExecutionOutcome(
                business_status=BusinessStatus.FAILED,
                failure_layer=FailureLayer.CONTENT,
                error_code="SKILL_STDOUT_LIMIT",
                error_message="output exceeded",
                artifact_refs=(
                    FailureArtifactRef("art-1", "1", checksum, call.call_id),
                ),
                required_count=1,
                all_required_registered=True,
                control=FailureControl(
                    retry_disposition=RetryDisposition.BLOCK,
                    outcome_known=False,
                ),
            ),
        )

    async def deliver_tool(arguments, *, call):  # noqa: ANN001, ANN202
        return ToolResult(
            "delivered",
            call_id=call.call_id,
            outcome=replace(
                not_applicable_outcome(),
                delivery_fact=DeliveryFact(
                    tool_call_id=call.call_id,
                    artifact_id="art-1",
                    version="1",
                    checksum=checksum,
                    confirmed=True,
                    outcome="DELIVERED",
                ),
            ),
        )

    registry.register(
        ToolDefinition("execute", "execute", {"type": "object"}, ToolEffect.READ, execute_tool)
    )
    registry.register(
        ToolDefinition(
            "deliver_artifact",
            "deliver_artifact",
            {"type": "object"},
            ToolEffect.WRITE,
            deliver_tool,
        )
    )
    result = await AgentRunner(provider=_Provider(), registry=registry).run(
        AgentRunRequest(
            model_id="test",
            instructions="be helpful",
            messages=(ModelMessage(role=ModelRole.USER, content="hi"),),
        )
    )

    assert result.status is AgentRunStatus.COMPLETED
    assert result.termination is not None
    failure_state = result.termination.failure_state
    assert failure_state.failure_pending is False
    assert failure_state.last_failure is not None
    assert failure_state.last_failure.code == "SKILL_STDOUT_LIMIT"
    assert failure_state.last_failure.artifact_refs[0].artifact_id == "art-1"
    assert len(failure_state.confirmed_deliveries) == 1
    assert failure_state.blocked_attempts
