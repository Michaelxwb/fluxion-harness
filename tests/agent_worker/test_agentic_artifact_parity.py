"""Agentic 定时任务：Skill 产物回投、workspace 生成与 OUTPUT 登记。"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from muad_agent_core.sandbox import (
    WorkspaceQuotaPolicy,
    WorkspaceQuotaWarning,
    WorkspaceShellResult,
    WorkspaceUsage,
)
from muad_agent_core.skill import (
    OutputFile,
    SkillExecutionResult,
    SkillExecutionStatus,
    collect_outputs,
)
from muad_agent_core.tools import ToolCall, ToolResult
from muad_agent_worker.application.agentic.outputs import RegisteredSkillOutput
from muad_agent_worker.application.agentic.snapshot import load_frozen_execution
from muad_agent_worker.application.agentic.tools import build_registry
from muad_agent_worker.application.agentic.workspace import (
    WorkspaceShellTool,
    _checksum_or_cached,
)
from muad_agent_worker.infrastructure.task_artifact_client import TaskArtifactClient
from muad_agent_worker.worker.agentic_skills import _result_text
from muad_agent_worker.worker.skill_outputs import register_skill_outputs
from muad_contracts import TaskArtifactWriteResponse

from agent_worker.conftest import TenantContext
from agent_worker.test_scheduled_v2_agentic_adapter import (
    agentic_snapshot,
    insert_task,
)

pytestmark = pytest.mark.integration


@dataclass
class _Task:
    id: uuid.UUID
    tenant_id: str
    actor_user_id: uuid.UUID
    agent_id: uuid.UUID
    attempt: int = 1
    lease_epoch: int = 1
    source_run_id: uuid.UUID | None = None
    deadline_at: datetime = datetime.now(UTC) + timedelta(hours=1)


class _Artifacts:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.versions: dict[str, int] = {}

    async def write_from_workspace(self, **kwargs: Any) -> TaskArtifactWriteResponse:
        self.calls.append(kwargs)
        version = self.versions.get(kwargs["relative_path"], 0) + 1
        self.versions[kwargs["relative_path"]] = version
        return TaskArtifactWriteResponse(
            artifact_id=uuid.uuid4(),
            version=str(version),
            checksum=kwargs["checksum"],
        )


async def test_skill_outputs_are_registered_as_tool_results(tmp_path: Path) -> None:
    path = tmp_path / "outputs" / "report.xlsx"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"xlsx-bytes")
    checksum = "sha256:" + "a" * 64
    task = _Task(
        id=uuid.uuid4(),
        tenant_id="default",
        actor_user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
    )
    artifacts = _Artifacts()
    result = SkillExecutionResult(
        status=SkillExecutionStatus.SUCCEEDED,
        outputs=(
            OutputFile(
                relative_path="outputs/report.xlsx",
                size=path.stat().st_size,
                checksum=checksum,
                path=path,
            ),
        ),
    )

    registered = await register_skill_outputs(
        artifacts, task, result, purpose="TOOL_RESULT"  # type: ignore[arg-type]
    )

    assert artifacts.calls[0]["purpose"] == "TOOL_RESULT"
    assert artifacts.calls[0]["origin"] == "SKILL"
    assert artifacts.calls[0]["relative_path"] == "outputs/report.xlsx"
    assert registered[0].filename == "report.xlsx"
    assert registered[0].artifact_id


async def test_workspace_shell_registers_output_dir_files(tmp_path: Path) -> None:
    task = _Task(
        id=uuid.uuid4(),
        tenant_id="default",
        actor_user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
    )
    output_dir = tmp_path / "deliverables" / str(task.id) / "attempt-1"
    output_dir.mkdir(parents=True)
    (output_dir / "tracking.xlsx").write_bytes(b"xlsx")

    class Runner:
        async def run(self, request: Any) -> WorkspaceShellResult:
            return WorkspaceShellResult(
                stdout="ok",
                stderr="",
                exit_code=0,
                duration_ms=5,
                changed_files=("tracking.xlsx",),
                workspace_dir=str(tmp_path),
                output_dir=str(output_dir),
                execution_id=str(task.id),
            )

    artifacts = _Artifacts()
    tool = WorkspaceShellTool(
        runner=Runner(),  # type: ignore[arg-type]
        artifacts=artifacts,  # type: ignore[arg-type]
        task=task,  # type: ignore[arg-type]
    )

    result = await tool.execute(
        {"target": "workspace", "command": "python make.py"},
        call=ToolCall(call_id="call-1", name="execute"),
    )
    payload = json.loads(result.content)
    second = await tool.execute(
        {"target": "workspace", "command": "ls"},
        call=ToolCall(call_id="call-2", name="execute"),
    )

    assert artifacts.calls[0]["purpose"] == "OUTPUT"
    assert artifacts.calls[0]["origin"] == "WORKSPACE"
    assert artifacts.calls[0]["relative_path"] == "tracking.xlsx"
    assert "base_version" not in artifacts.calls[0]
    assert payload["outputs"][0]["filename"] == "tracking.xlsx"
    assert len(artifacts.calls) == 1, "未变化文件不得重复登记"
    assert json.loads(second.content)["outputs"][0]["filename"] == "tracking.xlsx"


async def test_empty_workspace_file_does_not_block_valid_report(tmp_path: Path) -> None:
    task = _Task(uuid.uuid4(), "default", uuid.uuid4(), uuid.uuid4())
    output_dir = tmp_path / "deliverables" / str(task.id) / "attempt-1"
    output_dir.mkdir(parents=True)
    (output_dir / "a-empty.txt").touch()
    (output_dir / "b-report.txt").write_text("report", encoding="utf-8")

    class Runner:
        async def run(self, request: Any) -> WorkspaceShellResult:
            return WorkspaceShellResult(
                stdout="", stderr="", exit_code=0, duration_ms=1,
                changed_files=("a-empty.txt", "b-report.txt"), output_dir=str(output_dir),
                execution_id=request.execution_id, workspace_dir=str(tmp_path),
            )

    def write(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["relative_path"] == "b-report.txt"
        return httpx.Response(200, json={"code": "0", "data": {
            "artifact_id": str(uuid.uuid4()), "version": "1", "checksum": body["checksum"],
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(write)) as http:
        tool = WorkspaceShellTool(
            runner=Runner(),  # type: ignore[arg-type]
            artifacts=TaskArtifactClient("http://runtime", http),
            task=task,  # type: ignore[arg-type]
        )
        result = await tool.execute({"command": "true"}, call=ToolCall(call_id="call", name="execute"))

    assert [item["filename"] for item in json.loads(result.content)["outputs"]] == ["b-report.txt"]


async def test_execute_registry_supports_workspace_target(tenant: TenantContext) -> None:
    task = await insert_task(tenant, agentic_snapshot())
    frozen = load_frozen_execution(task)
    seen: list[str] = []

    class Workspace:
        supports_platforms = False

        async def execute(self, arguments: dict[str, Any], *, call: ToolCall) -> Any:
            seen.append(arguments["command"])
            from muad_agent_core.tools import ToolResult

            return ToolResult("workspace-ok")

    registry = build_registry(
        frozen,
        mcp=None,
        skills=None,
        workspace=Workspace(),  # type: ignore[arg-type]
    )
    definition = registry.registry.get("execute")
    assert definition is not None and definition.handler is not None

    result = await definition.handler(
        {"target": "workspace", "command": "pwd"},
        call=ToolCall(call_id="call-1", name="execute"),
    )

    assert result.content == "workspace-ok"
    assert seen == ["pwd"]


def test_result_text_exposes_registered_outputs() -> None:
    output = RegisteredSkillOutput(
        artifact_id=uuid.uuid4(),
        relative_path="outputs/report.xlsx",
        filename="report.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        size=10,
        checksum="sha256:" + "b" * 64,
    )
    rendered = _result_text(
        SkillExecutionResult(status=SkillExecutionStatus.SUCCEEDED, stdout="ok"),
        outputs=(output,),
    )
    assert rendered.outcome is not None and not rendered.outcome.control.outcome_known
    payload = json.loads(rendered.content)

    assert payload["stdout"] == "ok"
    assert payload["outputs"][0]["artifact_id"] == str(output.artifact_id)

async def test_workspace_shell_same_name_rewrite_appends_version(tmp_path: Path) -> None:
    """同名文件内容变化：用上一版 version 追加，模型看到的也是新版本。"""
    task = _Task(
        id=uuid.uuid4(),
        tenant_id="default",
        actor_user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
    )
    output_dir = tmp_path / "deliverables" / str(task.id) / "attempt-1"
    output_dir.mkdir(parents=True)
    target = output_dir / "tracking.xlsx"
    target.write_bytes(b"v1")

    class Runner:
        async def run(self, request: Any) -> WorkspaceShellResult:
            return WorkspaceShellResult(
                stdout="ok",
                stderr="",
                exit_code=0,
                duration_ms=5,
                changed_files=("tracking.xlsx",),
                workspace_dir=str(tmp_path),
                output_dir=str(output_dir),
                execution_id=str(task.id),
            )

    artifacts = _Artifacts()
    tool = WorkspaceShellTool(
        runner=Runner(),  # type: ignore[arg-type]
        artifacts=artifacts,  # type: ignore[arg-type]
        task=task,  # type: ignore[arg-type]
    )
    first = await tool.execute(
        {"target": "workspace", "command": "python make.py"},
        call=ToolCall(call_id="call-1", name="execute"),
    )
    target.write_bytes(b"v2")
    current = target.stat()
    os.utime(target, ns=(current.st_atime_ns, current.st_mtime_ns + 1_000_000))

    second = await tool.execute(
        {"target": "workspace", "command": "python make.py"},
        call=ToolCall(call_id="call-2", name="execute"),
    )

    assert json.loads(first.content)["outputs"][0]["version"] == 1
    assert "base_version" not in artifacts.calls[1]
    assert json.loads(second.content)["outputs"][0]["version"] == 2

async def test_workspace_quota_warning_returns_without_attribute_error() -> None:
    """达到配额告警阈值时，命令结果正常返回告警，不读取不存在的字段。"""
    task = _Task(
        id=uuid.uuid4(),
        tenant_id="default",
        actor_user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
    )
    warning = WorkspaceQuotaWarning(
        reason="workspace_size",
        ratio=0.9,
        workspace=WorkspaceUsage(size_bytes=900, file_count=1),
        user=WorkspaceUsage(size_bytes=900, file_count=1),
        limits=WorkspaceQuotaPolicy(
            workspace_bytes=1000, user_bytes=1000, file_limit=10
        ),
    )

    class Runner:
        async def run(self, request: Any) -> WorkspaceShellResult:
            return WorkspaceShellResult(
                stdout="ok",
                stderr="",
                exit_code=0,
                duration_ms=1,
                changed_files=(),
                workspace_dir="",
                output_dir="",
                execution_id=str(task.id),
                quota_warning=warning,
            )

    tool = WorkspaceShellTool(
        runner=Runner(),  # type: ignore[arg-type]
        artifacts=None,
        task=task,  # type: ignore[arg-type]
        locale="en-US",
    )
    result = await tool.execute(
        {"target": "workspace", "command": "true"},
        call=ToolCall(call_id="call-quota", name="execute"),
    )

    payload = json.loads(result.content)
    assert payload["exit_code"] == 0
    assert isinstance(payload["quota_warning"], str)
    assert "workspace" in payload["quota_warning"].lower()


async def test_workspace_shell_rejects_symlink_output_file(tmp_path: Path) -> None:
    """Worker 读取 checksum 也不能跟随 symlink；否则会把根外文件交给 Runtime。"""
    task = _Task(
        id=uuid.uuid4(),
        tenant_id="default",
        actor_user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
    )
    output_dir = tmp_path / "deliverables" / str(task.id) / "attempt-1"
    output_dir.mkdir(parents=True)
    outside = tmp_path / "outside.xlsx"
    outside.write_bytes(b"secret")
    (output_dir / "tracking.xlsx").symlink_to(outside)

    class Runner:
        async def run(self, request: Any) -> WorkspaceShellResult:
            return WorkspaceShellResult(
                stdout="ok",
                stderr="",
                exit_code=0,
                duration_ms=1,
                changed_files=("tracking.xlsx",),
                workspace_dir=str(tmp_path),
                output_dir=str(output_dir),
                execution_id=str(task.id),
            )

    artifacts = _Artifacts()
    tool = WorkspaceShellTool(
        runner=Runner(),  # type: ignore[arg-type]
        artifacts=artifacts,  # type: ignore[arg-type]
        task=task,  # type: ignore[arg-type]
    )

    result = await tool.execute(
        {"target": "workspace", "command": "true"},
        call=ToolCall(call_id="call-symlink", name="execute"),
    )

    assert json.loads(result.content)["outputs"] == []
    assert artifacts.calls == []


def test_skill_output_root_and_deliver_root_do_not_overlap(tmp_path: Path) -> None:
    """Skill 源目录在 outputs/，workspace 最终交付在 deliverables/；互不包含。"""
    execution_id = str(uuid.uuid4())
    outputs = tmp_path / "outputs" / execution_id
    source = outputs / "deliver"
    source.mkdir(parents=True)
    (source / "report.txt").write_text("skill source", encoding="utf-8")
    deliver = tmp_path / "deliverables" / execution_id
    deliver.mkdir(parents=True)
    (deliver / "tracking.xlsx").write_bytes(b"final")

    skill_files = collect_outputs(outputs, workspace_root=tmp_path)
    assert [item.relative_path for item in skill_files] == ["deliver/report.txt"]
    from muad_agent_core.sandbox.workspace_shell import _scan_deliverables

    assert _scan_deliverables(
        tmp_path, ("deliverables", execution_id), 10
    ) == ("tracking.xlsx",)


def test_checksum_cache_skips_read_when_stat_signature_matches(tmp_path: Path) -> None:
    task_id = str(uuid.uuid4())
    target = tmp_path / "deliverables" / task_id / "tracking.xlsx"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"v1")

    checksum, size, signature = _checksum_or_cached(
        tmp_path, ("deliverables", task_id, "tracking.xlsx"), None
    )
    assert checksum and size == 2
    cached, cached_size, cached_signature = _checksum_or_cached(
        tmp_path, ("deliverables", task_id, "tracking.xlsx"), signature
    )
    assert cached is None
    assert cached_size == size
    assert cached_signature == signature


def _worker_output_file(tmp_path: Path, name: str = "report.txt") -> Path:
    path = tmp_path / name
    path.write_bytes(b"payload")
    return path


def _output(name: str, path: Path) -> OutputFile:
    import hashlib

    data = path.read_bytes()
    return OutputFile(
        relative_path=name,
        size=len(data),
        checksum="sha256:" + hashlib.sha256(data).hexdigest(),
        path=path,
    )


def _worker_task() -> _Task:
    return _Task(
        id=uuid.uuid4(),
        tenant_id="default",
        actor_user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
    )


async def test_worker_stdout_limit_natural_completion_registers_with_shared_assessment(
    tmp_path: Path,
) -> None:
    path = _worker_output_file(tmp_path)
    result = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED,
        exit_code=0,
        output_notice="SKILL_STDOUT_LIMIT",
        output_truncated=True,
        process_completed=True,
        completion_proven=True,
        outputs=(_output("report.txt", path),),
    )
    artifacts = _Artifacts()
    failures: list[dict[str, str]] = []

    registered = await register_skill_outputs(
        artifacts,  # type: ignore[arg-type]
        _worker_task(),  # type: ignore[arg-type]
        result,
        purpose="TOOL_RESULT",
        failures=failures,
    )

    assert len(registered) == 1
    assert len(artifacts.calls) == 1
    assert failures == []
    rendered = _result_text(
        result,
        outputs=registered,
        registration_failures=failures,
        call_id="call-worker-stdout",
    )
    assert isinstance(rendered, ToolResult)
    payload = json.loads(rendered.content)
    assert payload["error"]["code"] == "SKILL_STDOUT_LIMIT"
    assert payload["output_notice"] == "SKILL_STDOUT_LIMIT"
    assert payload["output_truncated"] is True
    assert payload["required_count"] == 1
    assert payload["all_required_registered"] is True
    assert payload["outputs"][0]["artifact_id"] == str(registered[0].artifact_id)
    assert payload["outputs"][0]["version"] == 1
    assert payload["artifact_refs"][0]["tool_call_id"] == "call-worker-stdout"
    assert rendered.outcome is not None
    assert rendered.outcome.error_code == "SKILL_STDOUT_LIMIT"
    assert rendered.outcome.artifact_refs[0].artifact_id == str(registered[0].artifact_id)
    assert rendered.outcome.all_required_registered is True


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        (
            {
                "output_notice": "SKILL_STDOUT_LIMIT",
                "output_truncated": True,
                "process_completed": False,
                "terminated_by_host": True,
                "completion_proven": False,
            },
            "SKILL_STDOUT_LIMIT",
        ),
        (
            {
                "status": SkillExecutionStatus.SUCCEEDED,
                "output_notice": "SANDBOX_OUTPUT_LIMIT",
            },
            "SANDBOX_OUTPUT_LIMIT",
        ),
        (
            {"output_notice": "SKILL_OUTPUT_PATH_INVALID"},
            "SKILL_OUTPUT_PATH_INVALID",
        ),
    ],
)
async def test_worker_rejected_output_cases_never_register_and_keep_diagnostics(
    tmp_path: Path, kwargs: dict[str, object], reason: str
) -> None:
    path = _worker_output_file(tmp_path)
    defaults: dict[str, object] = {
        "status": SkillExecutionStatus.FAILED,
        "exit_code": 0,
        "outputs": (_output("report.txt", path),),
    }
    defaults.update(kwargs)
    result = SkillExecutionResult(**defaults)  # type: ignore[arg-type]
    artifacts = _Artifacts()
    failures: list[dict[str, str]] = []

    registered = await register_skill_outputs(
        artifacts,  # type: ignore[arg-type]
        _worker_task(),  # type: ignore[arg-type]
        result,
        failures=failures,
    )

    assert registered == ()
    assert artifacts.calls == []
    assert failures == [{"relative_path": "report.txt", "error_code": reason}]
    rendered = _result_text(
        result,
        outputs=registered,
        registration_failures=failures,
        call_id="call-worker-rejected",
    )
    assert isinstance(rendered, ToolResult)
    payload = json.loads(rendered.content)
    assert payload["outputs"] == []
    assert payload["required_count"] == 1
    assert payload["all_required_registered"] is False
    assert payload["registration_failures"] == [
        {"relative_path": "report.txt", "error_code": reason}
    ]
    assert rendered.outcome is not None
    if reason == "SKILL_STDOUT_LIMIT":
        assert rendered.outcome.error_code == "SKILL_STDOUT_LIMIT"
    else:
        assert rendered.outcome.error_code == reason
    assert rendered.outcome.artifact_refs == ()


async def test_worker_partial_registration_failure_keeps_required_set_and_diagnostic(
    tmp_path: Path,
) -> None:
    first = _worker_output_file(tmp_path, "a.txt")
    second = _worker_output_file(tmp_path, "b.txt")

    class _PartialArtifacts(_Artifacts):
        async def write_from_workspace(self, **kwargs: Any) -> TaskArtifactWriteResponse:
            if kwargs["relative_path"] == "b.txt":
                raise OSError("disk full")
            return await super().write_from_workspace(**kwargs)

    result = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED,
        exit_code=0,
        output_notice="SKILL_STDOUT_LIMIT",
        output_truncated=True,
        process_completed=True,
        completion_proven=True,
        outputs=(_output("a.txt", first), _output("b.txt", second)),
    )
    failures: list[dict[str, str]] = []
    registered = await register_skill_outputs(
        _PartialArtifacts(),  # type: ignore[arg-type]
        _worker_task(),  # type: ignore[arg-type]
        result,
        failures=failures,
    )
    assert [item.relative_path for item in registered] == ["a.txt"]
    assert failures == [{"relative_path": "b.txt", "error_code": "OSError"}]

    rendered = _result_text(
        result,
        outputs=registered,
        registration_failures=failures,
        call_id="call-worker-partial",
    )
    assert isinstance(rendered, ToolResult)
    payload = json.loads(rendered.content)
    assert payload["required_count"] == 2
    assert payload["all_required_registered"] is False
    assert payload["registration_failures"] == [
        {"relative_path": "b.txt", "error_code": "OSError"}
    ]
    assert rendered.outcome.artifact_refs == ()
    assert rendered.outcome.required_count == 2


async def test_worker_skill_output_registration_records_collect_and_trust_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_worker.worker import skill_outputs

    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    original = skill_outputs.record_output_registration

    def spy(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))
        original(*args, **kwargs)

    monkeypatch.setattr(skill_outputs, "record_output_registration", spy)
    path = _worker_output_file(tmp_path, "metric.txt")
    result = SkillExecutionResult(
        status=SkillExecutionStatus.SUCCEEDED,
        outputs=(_output("metric.txt", path),),
    )
    registered = await register_skill_outputs(
        _Artifacts(),  # type: ignore[arg-type]
        _worker_task(),  # type: ignore[arg-type]
        result,
    )
    assert len(registered) == 1
    assert any(args == ("collect", "ok") and kwargs.get("hash_bytes") for args, kwargs in calls)
    assert any(args == ("trust", "ok") for args, _kwargs in calls)
    assert any(args == ("submit", "ok") for args, _kwargs in calls)

    rejected = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED,
        output_notice="SANDBOX_OUTPUT_LIMIT",
        outputs=(_output("metric.txt", path),),
    )
    calls.clear()
    assert await register_skill_outputs(
        _Artifacts(),  # type: ignore[arg-type]
        _worker_task(),  # type: ignore[arg-type]
        rejected,
    ) == ()
    assert any(args == ("trust", "failed") for args, _kwargs in calls)
