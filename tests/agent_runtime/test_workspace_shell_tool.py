"""workspace_shell Runtime 工具：全 Agent 注册、无 skill_key、真实子进程执行。"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import create_autospec

import httpx
import pytest
from muad_agent_core.sandbox import (
    DevUnsafeRunner,
    SandboxPolicy,
    SandboxProfile,
    SandboxResult,
    SandboxTimeout,
    SandboxUnavailable,
    WorkspaceLayout,
    WorkspaceLeaseRecord,
    WorkspaceShellRequest,
    WorkspaceShellResult,
    WorkspaceShellRunner,
    WorkspaceStore,
)
from muad_agent_core.sandbox.workspace_shell import (
    _redact_session_output,
    _scan_deliverables,
)
from muad_agent_core.tools import ToolCall, ToolEffect, ToolError
from muad_agent_runtime.application.skill_tools import (
    EXECUTE_TOOL,
    SkillToolSet,
    WorkspaceShellContext,
    _workspace_execution_id,
)
from muad_artifact_store import NfsArtifactStore, SkillArtifactCache
from muad_contracts.egress_identity import egress_operation_key
from muad_contracts.shared_egress import TrustedInvocation
from muad_platform_sdk.adapter.mss_config import PlatformAuthError
from muad_platform_sdk.host_egress_execution import HostEgressExecution
from muad_platform_sdk.skill_access import SkillPlatformContext


class _MemoryMetadata:
    """仅用于工具层测试的租约记录；数据库/目录契约由 test_workspace_store.py 覆盖。"""

    def __init__(self) -> None:
        self.records: list[WorkspaceLeaseRecord] = []
        self.released: list[uuid.UUID] = []

    async def acquire(
        self,
        *,
        tenant_id: str,
        user_id: str,
        agent_id: str,
        execution_id: str,
        run_id: str,
        task_id: str,
        lease_sec: float,
    ) -> WorkspaceLeaseRecord:
        record = WorkspaceLeaseRecord(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            execution_id=execution_id,
            lease_until=datetime.now(UTC) + timedelta(seconds=lease_sec),
        )
        self.records.append(record)
        return record

    async def release(self, lease_id: uuid.UUID) -> None:
        self.released.append(lease_id)


def test_platform_shell_redacts_literal_cookies_from_output(tmp_path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "state-test.json").write_text(json.dumps({
        "platforms": {"mssp": {"cookies": [{"value": "secret-cookie-value"}]}}
    }))
    result = _redact_session_output(
        SandboxResult(0, "secret-cookie-value", "err secret-cookie-value", 1),
        {"MUAD_SESSION_SOCKET": str(tmp_path / "run" / "session.sock")}, (),
    )
    assert result.stdout == "***"
    assert result.stderr == "err ***"


class _RejectingPlatformRunner:
    """模拟 `execute platforms` 在 shell 启动前预登录失败。"""

    async def run(self, request):
        raise PlatformAuthError(
            "PLATFORM_AUTH_REJECTED",
            detail={"http_status": 401, "message": "denied"},
            platform_sessions={
                "platforms": [
                    {"key": "mssp", "available": True, "expiresAt": "2026-11-20T10:00:00+00:00"},
                    {
                        "key": "mssw",
                        "available": False,
                        "error": {"code": "PLATFORM_AUTH_REJECTED"},
                    },
                ]
            },
        )


def _context() -> WorkspaceShellContext:
    return WorkspaceShellContext(
        tenant_id="tenant-shell",
        user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        run_id=str(uuid.uuid4()),
    )


def _tool_set(
    tmp_path, metadata: _MemoryMetadata, context: WorkspaceShellContext | None = None
) -> tuple[SkillToolSet, WorkspaceShellContext]:
    active = context or _context()
    layout = WorkspaceLayout(
        root=tmp_path / "workspaces",
        quota_bytes=500 * 1024 * 1024,
        user_quota_bytes=500 * 1024 * 1024,
        file_limit=5000,
        data_ttl_seconds=30 * 24 * 60 * 60,
    )
    store = WorkspaceStore(layout=layout, metadata=metadata, sandbox_mount=None)
    runner = WorkspaceShellRunner(
        store=store,
        runner_factory=lambda: DevUnsafeRunner(),
        policy=SandboxPolicy(profile=SandboxProfile.UNTRUSTED, dev_unsafe=True),
        sandbox_mount=None,
    )
    return (
        SkillToolSet(
            cache=SkillArtifactCache(NfsArtifactStore(tmp_path / "artifacts"), tmp_path / "cache"),
            skills=(),
            timeout_sec=30,
            workspace_shell=runner,
            workspace_shell_context=active,
        ),
        active,
    )


def test_workspace_shell_is_registered_for_agent_without_skills(tmp_path) -> None:
    """没有 Skill 的 Agent 也拿到 workspace_shell；schema 不接受 skill_key。"""
    tool_set, _ = _tool_set(tmp_path, _MemoryMetadata())
    registry = tool_set.registry()

    assert [definition.name for definition in registry.list()] == [EXECUTE_TOOL]
    definition = registry.get(EXECUTE_TOOL)
    assert definition.effect is ToolEffect.EXTERNAL
    assert definition.input_schema["additionalProperties"] is False
    assert definition.input_schema["required"] == ["target"]
    properties = definition.input_schema["properties"]
    assert set(properties) == {"target", "command", "cwd", "timeout_sec"}
    assert properties["target"]["enum"] == ["workspace"]


class _FailingRunner:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def run(self, _request):
        raise self._error


class _CapturingRunner:
    def __init__(self) -> None:
        self.requests: list[WorkspaceShellRequest] = []

    async def run(self, request):
        self.requests.append(request)
        return WorkspaceShellResult(
            stdout="", stderr="", exit_code=0, duration_ms=0, changed_files=(),
            output_dir="", execution_id=request.execution_id,
        )


async def test_workspace_shell_context_passes_maintenance_flag(tmp_path) -> None:
    context = replace(_context(), quota_exempt=True, locale="en-US")
    tool_set, _ = _tool_set(tmp_path, _MemoryMetadata(), context)
    capture = _CapturingRunner()
    tool_set._workspace_shell = capture  # type: ignore[assignment]

    await _invoke_execute(
        tool_set, {"target": "workspace", "command": "true"}, "call-maintenance"
    )

    assert capture.requests[-1].quota_exempt is True


@pytest.mark.parametrize(
    ("error", "known"),
    [
        (SandboxTimeout("timeout", result=SandboxResult(None, "partial", "timeout", 10)), False),
        (SandboxUnavailable("termination not confirmed", started=True), False),
        (SandboxUnavailable("runner missing"), True),
    ],
)
async def test_workspace_shell_propagates_execution_boundary_facts(
    tmp_path, error: Exception, known: bool
) -> None:
    tool_set, _ = _tool_set(tmp_path, _MemoryMetadata())
    tool_set._workspace_shell = _FailingRunner(error)  # type: ignore[assignment]

    payload = await _invoke_execute(
        tool_set, {"target": "workspace", "command": "true"}, "call-boundary"
    )

    assert payload["error"].get("outcome_known", True) is known


async def _invoke_execute(tool_set, arguments, call_id):
    call = ToolCall(call_id=call_id, name="execute", arguments=arguments)
    try:
        handler = tool_set.registry().get("execute").handler
        assert handler is not None
        result = await handler(arguments, call=call)
    except ToolError as exc:
        return json.loads(exc.content())
    return json.loads(result.content)


async def test_workspace_shell_tool_runs_real_process_and_reports_output_files(tmp_path) -> None:
    """工具 → WorkspaceShellRunner → 真实子进程；租约释放且 output 文件被登记。"""
    metadata = _MemoryMetadata()
    tool_set, context = _tool_set(tmp_path, metadata)
    payload = await _invoke_execute(
        tool_set, {"target": "workspace", "command": "printf 'hello'"}, "call-1"
    )
    assert payload["exit_code"] == 0
    assert payload["stdout"] == "hello"
    assert payload["changed_files"] == []
    assert metadata.released

    written = await _invoke_execute(
        tool_set,
        {"target": "workspace", "command": "printf 'artifact' > \"$SKILL_OUTPUT_DIR/result.txt\""},
        "call-2",
    )
    assert written["exit_code"] == 0
    assert written["changed_files"] == ["result.txt"]
    record = metadata.records[-1]
    output = (
        tmp_path
        / "workspaces"
        / context.tenant_id
        / context.user_id
        / context.agent_id
        / "deliverables"
        / record.execution_id
    )
    assert (output / "result.txt").read_text(encoding="utf-8") == "artifact"


@pytest.mark.integration
async def test_platform_prelogin_failure_keeps_the_platform_report(tmp_path) -> None:
    tool_set, _ = _tool_set(tmp_path, _MemoryMetadata())
    tool_set._workspace_shell = _RejectingPlatformRunner()
    tool_set._platform_context = SkillPlatformContext(
        tenant_id="tenant-shell",
        actor_user_id=str(uuid.uuid4()),
        execution_id=str(uuid.uuid4()),
        execution_type="RUN",
        platform_keys=("mssp", "mssw"),
        console_url="http://127.0.0.1:1",
        redis_url=None,
        service_token="token",
    )

    payload = await _invoke_execute(
        tool_set,
        {
            "target": "workspace",
            "platforms": ["mssp", "mssw"],
            "command": "session-manager list-platforms",
        },
        "prelogin",
    )

    assert payload["error"]["code"] == "PLATFORM_AUTH_REJECTED"
    assert payload["error"]["message"] == "platform session unavailable: mssw"
    assert payload["platform_sessions"]["platforms"][0]["available"] is True
    assert payload["platform_sessions"]["platforms"][1]["available"] is False


async def test_platform_shell_reuses_workspace_and_cleans_session(tmp_path) -> None:
    from tests.acceptance.user_skill_sandbox.session_support import open_session_chain

    async with open_session_chain() as chain:
        tool_set, context = _tool_set(tmp_path, _MemoryMetadata())
        tool_set._platform_context = replace(
            chain.context, tenant_id=context.tenant_id, actor_user_id=context.user_id,
        )
        chain.console.tenant_id = context.tenant_id
        chain.console.actor_user_id = context.user_id
        assert [item.name for item in tool_set.registry().list()] == [EXECUTE_TOOL]
        first = await _invoke_execute(
            tool_set, {"target": "workspace", "command": "printf ready > marker.txt"}, "write"
        )
        assert first["exit_code"] == 0
        result = await _invoke_execute(
            tool_set,
            {"target": "workspace", "platforms": [chain.platform_key], "command":
             "cat marker.txt; session-manager get-state --skill-name workspace"},
            "platform",
        )
        assert result["exit_code"] == 0, result
        assert result["stdout"].startswith("ready")
        state = json.loads(result["stdout"][len("ready"):])
        assert not Path(state["sessionStateFile"]).exists()
        denied = await _invoke_execute(
            tool_set,
            {"target": "workspace", "platforms": [chain.platform_key, "not-authorized"],
             "command": "touch should-not-run"},
            "denied",
        )
        assert denied["error"]["code"] == "PLATFORM_SESSION_REQUIRED"


async def test_workspace_lists_authorized_sessions_with_lazy_host_transport(tmp_path: Path) -> None:
    from tests.acceptance.user_skill_sandbox.session_support import open_session_chain

    async with open_session_chain() as chain:
        context = replace(_context(), tenant_id=chain.tenant_id, user_id=chain.actor_user_id)
        tool_set, _ = _tool_set(tmp_path, _MemoryMetadata(), context)
        tool_set._platform_context = replace(
            chain.context, execution_id=context.run_id, platform_keys=(),
        )
        host = create_autospec(HostEgressExecution, instance=True)
        invocation = TrustedInvocation(context.run_id, str(uuid.uuid4()), str(uuid.uuid4()))
        host.host_invocation.return_value = invocation
        host.transport.side_effect = lambda _invocation, *, verify: httpx.AsyncHTTPTransport(verify=verify)
        tool_set._egress = host

        initial = await _invoke_execute(tool_set, {"target": "workspace", "command": "true"}, "plain")
        assert initial["exit_code"] == 0
        host.host_invocation.assert_not_called()
        tool = tool_set.registry().get(EXECUTE_TOOL)
        assert 'target=workspace and command="session-manager list-platforms"' in tool.description
        assert "Omit platforms to check all authorized sessions" in tool.description

        result = await _invoke_execute(
            tool_set, {"target": "workspace", "command": "session-manager list-platforms"}, "sessions",
        )
        assert result["exit_code"] == 0, result
        platform, = json.loads(result["stdout"])["platforms"]
        assert platform["key"] == chain.platform_key
        assert platform["available"] is True
        assert platform["expiresAt"]
        host.host_invocation.assert_awaited_once_with(
            operation_key=egress_operation_key("TOOL_CALL", "sessions"), skill_key="workspace_shell",
        )
        assert host.transport.call_count > 0
        assert all(call.args == (invocation,) for call in host.transport.call_args_list)
        denied = await _invoke_execute(
            tool_set, {"target": "workspace", "command": "session-manager get-state --platform mssp"},
            "state",
        )
        assert json.loads(denied["stderr"])["error"]["code"] == "PLATFORM_ACCESS_UNAVAILABLE"


async def test_workspace_shell_tool_maps_invalid_cwd_to_validation_error(tmp_path) -> None:
    """cwd 越出 /workspace 时返回明确错误，不执行命令。"""
    metadata = _MemoryMetadata()
    tool_set, _ = _tool_set(tmp_path, metadata)
    payload = await _invoke_execute(
        tool_set, {"target": "workspace", "command": "pwd", "cwd": "/etc"}, "call-cwd"
    )
    assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"
    assert metadata.records == []


@pytest.mark.parametrize("command", ["", "   "])
async def test_workspace_shell_tool_rejects_empty_command(tmp_path, command: str) -> None:
    """空命令在工具边界拒绝。"""
    tool_set, _ = _tool_set(tmp_path, _MemoryMetadata())
    payload = await _invoke_execute(
        tool_set, {"target": "workspace", "command": command}, "call-empty"
    )
    assert payload["error"]["code"] == "COMMON_VALIDATION_ERROR"

async def test_workspace_shell_does_not_register_pre_existing_output_files(tmp_path) -> None:
    """Skill 预先产出的文件不是本次命令的交付物，changed_files 只报新写入。"""
    tool_set, context = _tool_set(tmp_path, _MemoryMetadata())
    execution_id = _workspace_execution_id(context.run_id, "call-existing")
    output = (
        tmp_path
        / "workspaces"
        / context.tenant_id
        / context.user_id
        / context.agent_id
        / "outputs"
        / execution_id
    )
    output.mkdir(parents=True)
    (output / "source.xlsx").write_bytes(b"skill-source")

    payload = await _invoke_execute(
        tool_set, {"target": "workspace", "command": "true"}, "call-existing"
    )

    assert payload["changed_files"] == []


async def test_workspace_shell_rejects_symlinked_deliver_directory(tmp_path) -> None:
    """扫描根 deliverables/<execution_id> 是 symlink 时必须 fail closed。"""
    tool_set, context = _tool_set(tmp_path, _MemoryMetadata())
    execution_id = _workspace_execution_id(context.run_id, "call-deliver-link")
    base = (
        tmp_path
        / "workspaces"
        / context.tenant_id
        / context.user_id
        / context.agent_id
        / "deliverables"
    )
    base.mkdir(parents=True)
    output = base / execution_id
    outside = tmp_path / "outside"
    outside.mkdir()
    output.symlink_to(outside, target_is_directory=True)

    payload = await _invoke_execute(
        tool_set, {"target": "workspace", "command": "true"}, "call-deliver-link"
    )

    assert payload["error"]["code"] == "WORKSPACE_UNAVAILABLE"


def _open_fd_count() -> int:
    for candidate in ("/proc/self/fd", "/dev/fd"):
        if Path(candidate).is_dir():
            return len(os.listdir(candidate))
    pytest.skip("platform exposes no fd directory")


def test_deliver_scan_is_bounded_and_does_not_leak_fds(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    deliver = root / "deliverables" / "exec-1"
    deliver.mkdir(parents=True)
    for index in range(5):
        (deliver / f"{index}.txt").write_text("x", encoding="utf-8")

    before = _open_fd_count()
    for _ in range(20):
        assert len(_scan_deliverables(root, ("deliverables", "exec-1"), 2)) == 2
    assert _open_fd_count() <= before + 1
