"""Worker workspace 装配：dev-unsafe 使用宿主路径，生产行为仍只暴露 /workspace。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from muad_agent_core.sandbox import WorkspaceShellRequest
from muad_agent_core.tools import ToolCall, ToolDefinition, ToolError
from muad_agent_tools.shared.execute import execute_definition
from muad_agent_worker.application.agentic.workspace import WorkspaceAccess, WorkspaceShellTool
from muad_agent_worker.infrastructure.models.task import TaskExecution
from muad_agent_worker.worker.assembly import build_workspace_shell_runner, build_workspace_store
from muad_common import SharedSettings

from agent_worker.conftest import TenantContext
from tests.acceptance.user_skill_sandbox.session_support import open_session_chain


def test_worker_workspace_store_uses_host_paths_in_dev_unsafe(tmp_path: Path) -> None:
    settings = SharedSettings(
        env="dev", sandbox_mode="dev-unsafe", workspace_root=str(tmp_path)
    )
    store = build_workspace_store(settings, None)  # type: ignore[arg-type]
    assert store._mount is None  # noqa: SLF001 - 装配结果的唯一可观测事实


def test_worker_workspace_store_keeps_sandbox_mount_in_production(tmp_path: Path) -> None:
    settings = SharedSettings(
        env="prod", sandbox_mode="bwrap", workspace_root=str(tmp_path)
    )
    store = build_workspace_store(settings, None)  # type: ignore[arg-type]
    assert store._mount == "/workspace"  # noqa: SLF001


async def test_workspace_outputs_survive_resume_but_are_isolated_on_retry(
    tmp_path: Path, tenant: TenantContext
) -> None:
    settings = SharedSettings(env="dev", sandbox_mode="dev-unsafe", workspace_root=str(tmp_path))
    store = build_workspace_store(settings, tenant.session_factory)
    runner = build_workspace_shell_runner(settings, store)
    request = WorkspaceShellRequest(
        tenant_id=tenant.tenant_id, user_id=str(uuid4()), agent_id=str(uuid4()),
        execution_id=str(uuid4()), task_attempt=1,
        command='printf report > "$SKILL_OUTPUT_DIR/report.txt"',
    )

    first = await runner.run(request)
    resumed = await runner.run(replace(request, command="true"))
    retried = await runner.run(replace(request, command="true", task_attempt=2))

    assert first.changed_files == resumed.changed_files == ("report.txt",)
    assert retried.changed_files == ()
    assert Path(first.output_dir).name == "attempt-1"
    assert Path(retried.output_dir).name == "attempt-2"


def _session_tool(
    settings: SharedSettings, tenant: TenantContext, actor: UUID,
) -> tuple[WorkspaceShellTool, ToolDefinition]:
    store = build_workspace_store(settings, tenant.session_factory)
    task = TaskExecution(
        tenant_id=tenant.tenant_id,
        id=uuid4(),
        agent_id=uuid4(),
        attempt=1,
        actor_user_id=actor,
        deadline_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    workspace = WorkspaceShellTool(
        task=task, artifacts=None, runner=build_workspace_shell_runner(settings, store),
        access=WorkspaceAccess(settings, tenant.session_factory, None),
    )
    return workspace, execute_definition(
        workspace=workspace.execute, skill=None, platforms=workspace.supports_platforms,
        multi_tool=True, manifests={}, workspace_target="workspace",
    )


async def test_worker_authorized_platform_and_denial(tmp_path: Path, tenant: TenantContext) -> None:
    async with open_session_chain(tenant_id=tenant.tenant_id) as chain:
        assert chain.manager.tenant_id == chain.context.tenant_id == tenant.tenant_id
        settings = SharedSettings(
            env="dev", sandbox_mode="dev-unsafe", workspace_root=str(tmp_path),
            console_platform_url=chain.console_url, internal_service_token=chain.service_token,
        )
        workspace, definition = _session_tool(settings, tenant, UUID(chain.context.actor_user_id))
        assert workspace.supports_platforms is True
        assert definition.input_schema["properties"]["target"]["enum"] == ["workspace"]
        handler = definition.handler
        assert handler is not None
        args = {"target": "workspace", "platforms": ["mssp", " mssp "],
                "command": "session-manager get-state --platform mssp"}
        result = await handler(args, call=ToolCall(call_id="ok", name="execute", arguments=args))
        assert "sessionStateFile" in result.content
        assert definition.write_targets is not None
        assert definition.write_targets(args) == {"workspace", "platform:mssp"}
        bad = {**args, "platforms": ["mssp", "unauthorized"]}
        with pytest.raises(ToolError, match="platform session unavailable"):
            await handler(bad, call=ToolCall(call_id="denied", name="execute", arguments=bad))


async def test_shell_failure_preserves_exit_without_treating_it_as_business_failure() -> None:
    from unittest.mock import AsyncMock

    from muad_agent_core.sandbox import WorkspaceShellResult

    task = TaskExecution(
        id=uuid4(), actor_user_id=uuid4(), agent_id=uuid4(), tenant_id="test", attempt=1,
        deadline_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    runner = AsyncMock()
    runner.run.return_value = WorkspaceShellResult(
        stdout="", stderr="command not found", exit_code=127, duration_ms=5,
        changed_files=(), output_dir="", execution_id=str(task.id), output_truncated=True,
    )
    tool = WorkspaceShellTool(runner=runner, artifacts=None, task=task)
    args = {"command": "missing"}
    result = await tool.execute(args, call=ToolCall(call_id="shell", name="execute", arguments=args))
    assert result.outcome.exit_code == 127
    assert result.outcome.business_status.value == "NOT_APPLICABLE"
    assert not result.outcome.control.outcome_known


async def test_worker_workspace_without_service_token_does_not_expose_platforms(
    tmp_path: Path, tenant: TenantContext
) -> None:
    settings = SharedSettings(
        env="dev",
        sandbox_mode="dev-unsafe",
        workspace_root=str(tmp_path),
        internal_service_token=None,
    )
    workspace, definition = _session_tool(settings, tenant, uuid4())
    assert workspace.supports_platforms is False
    assert "platforms" not in definition.input_schema["properties"]
    with pytest.raises(ToolError) as excinfo:
        await workspace.execute(
            {"command": "true", "platforms": ["mssp"]},
            call=ToolCall(call_id="missing-token", name="execute", arguments={}),
        )
    assert excinfo.value.code == "WORKSPACE_UNAVAILABLE"


async def test_worker_workspace_omitted_platforms_lists_sessions_and_denies_state(
    tmp_path: Path, tenant: TenantContext
) -> None:
    async with open_session_chain(tenant_id=tenant.tenant_id) as chain:
        assert chain.manager.tenant_id == chain.context.tenant_id == tenant.tenant_id
        settings = SharedSettings(
            env="dev",
            sandbox_mode="dev-unsafe",
            workspace_root=str(tmp_path),
            console_platform_url=chain.console_url,
            internal_service_token=chain.service_token,
            redis_url=chain.context.redis_url,
        )
        workspace, definition = _session_tool(settings, tenant, UUID(chain.context.actor_user_id))
        assert workspace.supports_platforms is True
        assert "platforms" in definition.input_schema["properties"]
        handler = definition.handler
        assert handler is not None

        listed = await handler(
            {"target": "workspace", "command": "session-manager list-platforms"},
            call=ToolCall(call_id="list", name="execute", arguments={}),
        )
        payload = json.loads(listed.content)
        stdout = json.loads(payload["stdout"])
        assert any(item["key"] == chain.platform_key for item in stdout["platforms"])

        denied = await handler(
            {
                "target": "workspace",
                "command": f"session-manager get-state --platform {chain.platform_key}",
            },
            call=ToolCall(call_id="state", name="execute", arguments={}),
        )
        denied_payload = json.loads(denied.content)
        assert "PLATFORM_ACCESS_UNAVAILABLE" in denied_payload["stderr"]
