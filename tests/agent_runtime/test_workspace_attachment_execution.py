"""Exercise the effective tool registry, pipeline and workspace request, including disabled hosts."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from muad_agent_core.sandbox import WorkspaceShellRequest, WorkspaceShellResult, WorkspaceShellRunner
from muad_agent_core.tools import ToolCall, ToolEffect, ToolError, ToolExecutionPipeline, ToolRegistry
from muad_agent_core.tools.pipeline import RunnableToolCall, compute_args_hash
from muad_agent_runtime.application.async_tools.continuation_service import ExecutionIdentity
from muad_agent_runtime.application.attachments.workspace_inputs import WorkspaceInputPolicy
from muad_agent_runtime.application.executor import (
    ExecutionDefaults,
    ExecutorRequest,
    ExecutorRunContext,
    _ExecutorEventEmitter,
    _preview_args,
    _registry_workspace,
    build_registry,
)
from muad_agent_runtime.application.run_events import DeltaWindow
from muad_agent_runtime.application.run_service import execution_defaults_of, snapshot_policy
from muad_agent_tools.shared.execute import execute_definition
from muad_artifact_store import NfsArtifactStore, SkillArtifactCache
from muad_contracts import ResolveDefinitionResponse

from .conftest import TenantContext
from .test_workspace_attachment_report import _receive


@pytest.fixture
def interactive(
    tmp_path: Path, tenant: TenantContext, resolved: ResolveDefinitionResponse,
    monkeypatch: pytest.MonkeyPatch,
) -> ExecutorRequest:
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("SANDBOX_MODE", "bwrap")
    monkeypatch.setenv("ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    context = ExecutorRunContext(tenant.tenant_id, uuid4(), uuid4(), tenant.platform_user_id)
    policy = WorkspaceInputPolicy(max_files=2)
    return ExecutorRequest(
        agent=resolved.agent, model=resolved.model, skills=tuple(resolved.skills), input_text="compare",
        is_cancel_requested=lambda: asyncio.sleep(0, result=False), run_context=context,
        execution_identity=ExecutionIdentity(context.tenant_id, context.run_id, "test", 1),
        execution=execution_defaults_of(snapshot_policy(execution=ExecutionDefaults(workspace_inputs=policy))),
    )


def _registry(tmp_path: Path, request: ExecutorRequest) -> ToolRegistry:
    cache = SkillArtifactCache(NfsArtifactStore(tmp_path / "artifacts"), tmp_path / "cache")
    return build_registry(request=request, cache=cache, mcp_adapter=None, audit_writer=None)


async def test_schema_and_approval_arguments_are_bound_before_dispatch(
    tmp_path: Path, interactive: ExecutorRequest,
) -> None:
    registry = _registry(tmp_path, interactive)
    tool = registry.get("execute")
    schema = tool.input_schema["properties"]["attachment_ids"]
    assert tool.effect is ToolEffect.EXTERNAL
    assert schema["minItems"] == 1 and schema["maxItems"] == 2 and schema["uniqueItems"]
    assert schema["items"]["format"] == "uuid"
    assert "/inputs/0.xlsx" in tool.description and "deliver_artifact" in tool.description
    for name in ("read_attachment", "search_attachment"):
        assert "attachment_ids" in registry.get(name).description
    first, second = str(uuid4()), str(uuid4())
    base = {"target": "workspace", "command": "true", "platforms": ["mssp"]}
    assert tool.write_targets is not None
    args = {**base, "attachment_ids": [second, first]}
    assert tool.write_targets(base) == tool.write_targets(args)
    assert "platform:mssp" in tool.write_targets(args)
    pipeline = ToolExecutionPipeline(registry=registry)
    call = pipeline.prepare(call_id="input", tool_name="execute", arguments=args)
    action = await pipeline.prepare_execution(call)
    assert isinstance(action, RunnableToolCall)
    assert action.dispatch.call.arguments == args
    assert action.dispatch.args_hash != compute_args_hash({**base, "attachment_ids": [first, second]})
    for bad in (None, False, first, [], [""], [1], [True], ["../x"], [first.replace("-", "")],
                [first, first.upper()], [first, second, str(uuid4())]):
        invalid = {**base, "attachment_ids": bad}
        outcome = await pipeline.prepare_execution(
            pipeline.prepare(call_id="rejected", tool_name="execute", arguments=invalid)
        )
        assert not isinstance(outcome, RunnableToolCall)
        assert outcome.result.outcome.error_code in {"SCHEMA_INVALID", "COMMON_VALIDATION_ERROR"}
    assert tool.handler is not None
    for extra in ({"target": "draft"}, {"target": "skill"}, {"mounts": ["/tmp"]}, {"path": "/etc"}):
        with pytest.raises(ToolError) as error:
            await tool.handler({**args, **extra}, call=action.dispatch.call)
        assert error.value.code == "COMMON_VALIDATION_ERROR"


async def test_old_damaged_maintenance_unattended_and_unsafe_runs_cannot_attach(
    tmp_path: Path, interactive: ExecutorRequest, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    damaged = snapshot_policy()
    damaged["artifact"]["workspace_inputs"] = {"max_files": 99}
    invalid = execution_defaults_of(damaged)
    assert invalid.workspace_inputs is None and "invalid_frozen_workspace_inputs" in caplog.text
    assert interactive.execution_identity is not None
    wrong_run = replace(
        interactive, execution_identity=replace(interactive.execution_identity, run_id=uuid4()),
    )
    assert _registry_workspace(wrong_run).inputs is None
    requests = (
        replace(interactive, execution=execution_defaults_of(snapshot_policy())),
        replace(interactive, execution=invalid), replace(interactive, execution=None),
        replace(interactive, workspace_maintenance=True), replace(interactive, unattended=True),
        replace(interactive, execution_identity=None),
        interactive,
    )
    for request in requests:
        if request is interactive:
            monkeypatch.setenv("SANDBOX_MODE", "dev-unsafe")
        registry = _registry(tmp_path, request)
        tool = registry.get("execute")
        assert "attachment_ids" not in tool.input_schema["properties"]
        for name in ("execute", "read_attachment", "search_attachment"):
            assert "attachment_ids" not in registry.get(name).description
        assert tool.handler is not None
        args = {"target": "workspace", "command": "true", "attachment_ids": [str(uuid4())]}
        with pytest.raises(ToolError) as error:
            await tool.handler(args, call=ToolCall(call_id="denied", name="execute", arguments=args))
        assert error.value.code == "COMMON_VALIDATION_ERROR"
    worker = execute_definition(
        skill=None, workspace=tool.handler, multi_tool=True, manifests={}, platforms=True,
        workspace_target="workspace",
    )
    assert "attachment_ids" not in worker.input_schema["properties"]
    assert worker.handler is not None
    with pytest.raises(ToolError, match="cannot use attachment_ids"):
        await worker.handler(args, call=ToolCall(call_id="worker", name="execute", arguments=args))


async def test_both_platform_paths_reauthorize_and_no_selection_does_not_inherit(
    tenant: TenantContext, interactive: ExecutorRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = NfsArtifactStore(tmp_path / "artifacts")
    run, ids = await _receive(tenant, store, b"workbook")
    request = replace(
        interactive, execution_identity=ExecutionIdentity.of(run),
        run_context=ExecutorRunContext(run.tenant_id, run.id, run.conversation_id, run.user_id),
    )
    calls: list[WorkspaceShellRequest] = []
    staged: list[Path] = []

    async def capture(self: WorkspaceShellRunner, request: WorkspaceShellRequest) -> WorkspaceShellResult:
        calls.append(request)
        if request.input_directory is not None:
            async with request.input_directory() as folder:
                staged.append(folder)
                assert (folder / "0.xlsx").read_bytes() == b"workbook"
                assert (folder / "1.csv").read_bytes().startswith("客户".encode())
        return WorkspaceShellResult(
            stdout="", stderr="", exit_code=0, duration_ms=1, changed_files=(),
            output_dir="", execution_id=request.execution_id,
        )

    monkeypatch.setattr(WorkspaceShellRunner, "run", capture)
    pipeline = ToolExecutionPipeline(registry=_registry(tmp_path, request))
    base = {"target": "workspace", "command": "true"}
    selected = {**base, "attachment_ids": ids}
    for n, args in enumerate((selected, {**selected, "platforms": ["mssp"]}, base)):
        result = await pipeline.execute(pipeline.prepare(call_id=str(n), tool_name="execute", arguments=args))
        assert result.status == "SUCCEEDED", result.result.content
    implicit, explicit, plain = calls
    assert implicit.workspace_sessions is not None and explicit.workspace_sessions is None
    assert explicit.platform_context is not None and explicit.platform_context.platform_keys == ("mssp",)
    assert plain.input_directory is None
    assert len(set(staged)) == 2 and not any(path.exists() for path in staged)
    invalid = {**base, "attachment_ids": [ids[0], str(uuid4())], "platforms": ["mssp"]}
    result = await pipeline.execute(pipeline.prepare(call_id="stale", tool_name="execute", arguments=invalid))
    assert result.result.outcome.error_code == "ATTACHMENT_NOT_FOUND" and len(calls) == 3


async def test_started_event_and_audit_only_preview_input_count(
    tmp_path: Path, interactive: ExecutorRequest,
) -> None:
    registry = _registry(tmp_path, interactive)
    pipeline = ToolExecutionPipeline(registry=registry)
    args = {"attachment_ids": [str(uuid4())], "target": "workspace", "command": "echo " + "x" * 3000}
    prepared = pipeline.prepare(call_id="bounded", tool_name="execute", arguments=args)
    action = await pipeline.prepare_execution(prepared)
    assert isinstance(action, RunnableToolCall)
    queue = asyncio.Queue()
    emitter = _ExecutorEventEmitter(
        queue=queue, request=interactive, model_trace=None,
        window=DeltaWindow(flush_interval_sec=5, flush_bytes=65536, flush_first=True),
    )
    async with asyncio.timeout(5):
        task = asyncio.create_task(emitter.on_tool_prepared(action.dispatch))
        group = await queue.get()
        group.committed.set_result(None)
        await task
    data = group.events[0].data
    assert data["args_hash"] == compute_args_hash(args)
    assert data["args_preview"] == _preview_args(args, tool_name="execute") == {"attachment_count": 1}
    assert args["attachment_ids"][0] not in json.dumps(data)
