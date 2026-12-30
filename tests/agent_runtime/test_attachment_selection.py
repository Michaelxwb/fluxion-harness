"""Exercise selection guidance and execution targets at the actual model boundary."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from muad_agent_core.agent import AgentRunner
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.model.provider import ModelRequest, ModelRole, text_of
from muad_agent_core.tools import ToolCall, ToolError
from muad_agent_runtime.application.async_tools.continuation_service import ExecutionIdentity
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.context_builder import DbBackedContextBuilder, LoadedHistory
from muad_agent_runtime.application.executor import (
    AgentRunnerExecutor,
    ExecutorRequest,
    ExecutorRunContext,
    _registry_workspace,
)
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_artifact_store import NfsArtifactStore
from muad_contracts.platform_settings import NullPlatformSettingsClient

from .conftest import FakeResolveClient, TenantContext
from .test_runner_executor import StaticProvider
from .test_workspace_attachment_execution import _registry
from .test_workspace_attachment_execution import interactive as interactive_fixture
from .test_workspace_attachment_report import _receive

interactive = interactive_fixture


async def _first_request(tmp_path: Path, request: ExecutorRequest) -> ModelRequest:
    provider = StaticProvider(content="ok")
    runner = AgentRunner(provider=provider, registry=_registry(tmp_path, request))
    executor = AgentRunnerExecutor(runner=runner, request=request)

    async def on_delta(_: str) -> None:
        pass

    await runner.run(executor._build_run_request(), on_delta=on_delta)
    (outbound,) = provider.requests
    return outbound


def _system(outbound: ModelRequest) -> str:
    return "\n".join(text_of(m.content) for m in outbound.messages if m.role == ModelRole.SYSTEM)


@pytest.mark.parametrize("text", ["分析一下底表", "用较小的那份", "用刚发的和上次的同名底表对账"])
async def test_selection_is_guided_before_the_first_model_call_without_guessing_intent(
    interactive: ExecutorRequest, tmp_path: Path, text: str,
) -> None:
    request = replace(interactive, input_text=text, has_inbound_attachments=True)
    outbound = await _first_request(tmp_path, request)
    instructions = _system(outbound)
    assert "metadata alone" in instructions and "size or upload order" in instructions
    assert "explicit selection or comparison" in instructions
    assert "without probing other files" in instructions
    assert "read_attachment first" in instructions and "search_attachment first" in instructions
    assert "cannot give scripts access" not in instructions
    assert text_of(outbound.messages[-1].content) == text
    tool = next(t for t in outbound.tools if t.name == "execute")
    assert "attachment_ids" in tool.input_schema["properties"]
    assert "search_attachment(limit=N)" in tool.description
    assert "<output>.progress.json" in instructions


async def test_status_guidance_reaches_the_model_before_any_tool_call(
    interactive: ExecutorRequest, tmp_path: Path,
) -> None:
    request = replace(
        interactive, input_text="上次处理到了哪里，有没有可确认的结果？", has_inbound_attachments=True,
    )
    instructions = _system(await _first_request(tmp_path, request))
    assert "reuse verified results without rerunning or resending" in instructions
    assert "read_workspace_file on saved progress only" in instructions
    assert "Never guess why evidence is missing" in instructions
    assert "Omit internal IDs (even shortened), paths and raw logs" in instructions


async def test_only_authorized_copy_failure_identifies_the_unreadable_selection(
    tenant: TenantContext, interactive: ExecutorRequest, tmp_path: Path,
) -> None:
    store = NfsArtifactStore(tmp_path / "artifacts")
    run, ids = await _receive(tenant, store, b"workbook")
    request = replace(
        interactive, has_inbound_attachments=True, execution_identity=ExecutionIdentity.of(run),
        run_context=ExecutorRunContext(run.tenant_id, run.id, run.conversation_id, run.user_id),
    )
    inputs = _registry_workspace(request).inputs
    assert inputs is not None
    with pytest.raises(ToolError) as denied:
        await inputs.prepare((UUID(ids[1]), uuid4()))
    assert "attachment_ids[" not in denied.value.message
    prepare = await inputs.prepare((UUID(ids[1]), UUID(ids[0])))
    (workbook,) = [p for p in store.root.rglob("*") if p.is_file() and p.read_bytes() == b"workbook"]
    workbook.unlink()
    with pytest.raises(ToolError) as missing:
        async with prepare():
            pytest.fail("Incomplete input reached the command")
    assert missing.value.code == denied.value.code == "ATTACHMENT_NOT_FOUND"
    assert "attachment_ids[1]" in missing.value.message and "only that upload" in missing.value.message
    assert str(tmp_path) not in missing.value.message and ids[0] not in missing.value.message


async def test_unsafe_host_blocks_both_shells_and_keeps_previews_and_skills(
    interactive: ExecutorRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "dev-unsafe")
    request = replace(interactive, has_inbound_attachments=True)
    outbound = await _first_request(tmp_path, request)
    assert "cannot give scripts access" in _system(outbound)
    assert "re-upload a valid file" in _system(outbound)
    registry = _registry(tmp_path, request)
    tool = registry.get("execute")
    assert tool.input_schema["properties"]["target"]["enum"] == ["skill"]
    assert tool.handler is not None
    for target in ("workspace", "draft"):
        args = {"target": target, "command": "true"}
        with pytest.raises(ToolError, match="Available execution targets: skill"):
            await tool.handler(args, call=ToolCall(call_id=target, name="execute", arguments=args))
    no_skills = _registry(tmp_path, replace(request, skills=()))
    assert no_skills.find("execute") is None
    assert all(no_skills.find(t) for t in ("read_attachment", "search_attachment", "skill_draft"))
    ordinary = await _first_request(tmp_path, replace(interactive, input_text="[用户发来的附件]"))
    assert "metadata alone" not in _system(ordinary)
    execute = next(t for t in ordinary.tools if t.name == "execute")
    assert set(execute.input_schema["properties"]["target"]["enum"]) == {"workspace", "draft", "skill"}


async def test_history_uses_upload_metadata_and_retains_host_guard_after_trimming(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    fake_resolve: FakeResolveClient, supervisor: ExecutionSupervisor,
) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "dev-unsafe")
    run, ids = await _receive(tenant, NfsArtifactStore(tmp_path), b"data")
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    async with get_session_factory()() as session:
        service = RunService(
            session, fake_resolve, "local", NullPlatformSettingsClient(), supervisor=supervisor,
        )
        trimmed = LoadedHistory(covered_seq=10)
        restored = await service._restored_history(run, trimmed, RunnerCheckpoint(), None, ())
        assert restored == replace(trimmed, has_inbound_attachments=True)
        original = run.conversation_id
        run.conversation_id = uuid4()
        assert await service._restored_history(run, trimmed, RunnerCheckpoint(), None, ()) is trimmed
        run.conversation_id = original
        await EventWriter(session).append(
            tenant_id=run.tenant_id, conversation_id=original, run_id=run.id, event_type="USER_MESSAGE",
            payload={"text": "先收下", "attachments": [{"artifact_id": ids[1], "filename": "底表.csv"}]},
        )
        await session.commit()
    loaded = await builder.load_history(
        tenant_id=run.tenant_id, conversation_id=original, user_id=run.user_id, budget_tokens=5000,
    )
    assert loaded.has_inbound_attachments and ids[1] in text_of(loaded.messages[0].content)
