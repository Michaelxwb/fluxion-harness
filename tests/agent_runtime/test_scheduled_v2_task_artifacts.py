"""TASK-008：Task 产物写入与不可变版本（design §3.1.5 API-28、§3.4.6、§4.4 item 10）。

真实边界：真实 Runtime 应用（内部服务身份门控 + 真实路由）、真实 PostgreSQL（
`task.task_execution` 与 `runtime.artifact` 都是真实行）、真实共享存储（`NfsArtifactStore`
落临时目录，不 mock）。归属只在 Owner 复核：请求体不带 actor/agent，Runtime 只读
Execution 当前事实。

覆盖 checklist：XOR/无 Run 写入、重复版本请求幂等、跨 tenant/actor/agent、checksum
一致性、缺失对象、存储失败、内部留档不可下载、Run 产物回归。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import uuid
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from httpx import AsyncClient, Response
from muad_agent_core.agent import AgentRunner, AgentRunRequest, AgentRunStatus, RunnerCancelled
from muad_agent_core.model import ModelRole, ModelToolCall
from muad_agent_core.tools import (
    ArtifactRef,
    ToolCall,
    ToolCompleted,
    ToolDefinition,
    ToolEffect,
    ToolRegistry,
    ToolResult,
)
from muad_agent_core.tools.result_budget import ToolResultBudget
from muad_agent_runtime.api.deps import get_artifact_store
from muad_agent_runtime.application.attachments.task_artifacts import (
    _commit_task_artifact,
    load_task_owner,
    write_task_artifact,
)
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    Conversation,
    RunRecord,
)
from muad_agent_runtime.main import app
from muad_agent_worker.application.agentic.artifacts import TaskArtifactRoundWriter
from muad_agent_worker.infrastructure.task_artifact_client import TaskArtifactClient
from muad_api import AppError, metrics
from muad_api.error_codes import ErrorCode
from muad_artifact_store import NfsArtifactStore
from muad_common import SharedSettings
from muad_contracts import (
    TaskArtifactWriteRequest,
    TaskArtifactWriteResponse,
    TaskWorkspaceArtifactWriteRequest,
)
from sqlalchemy.exc import OperationalError

from agent_runtime.conftest import CLEANUP_ORDER, TenantContext
from tests.kernel_adapter_contract import ScriptedModelProvider, text_reply, tool_call_reply
from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration

#: 产物行先于 Run 相关表清理（同 Owner 物理 FK），再走套件既有顺序。
PURGE_ORDER = ("artifact", *CLEANUP_ORDER)


def _checksum(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


async def _purge(tenant_id: str) -> None:
    async with get_session_factory()() as session:
        for table in PURGE_ORDER:
            await session.execute(
                sa.text(f"DELETE FROM runtime.{table} WHERE tenant_id = :tenant_id"),
                {"tenant_id": tenant_id},
            )
        await session.execute(
            sa.text("DELETE FROM task.task_execution WHERE tenant_id = :tenant_id"),
            {"tenant_id": tenant_id},
        )
        await session.commit()


@pytest.fixture()
async def task_tenant(tenant: TenantContext) -> AsyncIterator[TenantContext]:
    try:
        yield tenant
    finally:
        await _purge(tenant.tenant_id)


@pytest.fixture()
def artifact_root(tmp_path: Path) -> AsyncIterator[Path]:
    """共享存储的真实根目录：覆盖依赖后写入/解析都落这个临时目录。"""
    app.dependency_overrides[get_artifact_store] = lambda: NfsArtifactStore(tmp_path)
    try:
        yield tmp_path
    finally:
        app.dependency_overrides.pop(get_artifact_store, None)


async def _seed_execution(
    tenant: TenantContext,
    *,
    tenant_id: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    agent_id: uuid.UUID | None = None,
) -> uuid.UUID:
    execution_id = uuid.uuid4()
    async with get_session_factory()() as session:
        await session.execute(
            sa.text(
                "INSERT INTO task.task_execution"
                " (id, tenant_id, agent_id, actor_user_id, trigger_type, status, input_json,"
                "  execution_snapshot_json, snapshot_hash, idempotency_key)"
                " VALUES (:id, :tenant_id, :agent_id, :actor_user_id, 'SCHEDULED', 'RUNNING',"
                "  '{}'::jsonb, '{}'::jsonb, :snapshot_hash, :idempotency_key)"
            ),
            {
                "id": execution_id,
                "tenant_id": tenant_id or tenant.tenant_id,
                "agent_id": agent_id or tenant.agent_id,
                "actor_user_id": actor_user_id or tenant.platform_user_id,
                "snapshot_hash": "sha256:" + "e" * 64,
                "idempotency_key": f"exec-{execution_id}",
            },
        )
        await session.commit()
    return execution_id


def _body(
    execution_id: uuid.UUID,
    *,
    filename: str,
    data: bytes,
    media_type: str = "text/markdown",
    base_version: int = 0,
    checksum: str | None = None,
    size: int | None = None,
) -> TaskArtifactWriteRequest:
    return TaskArtifactWriteRequest(
        task_execution_id=execution_id,
        filename=filename,
        media_type=media_type,
        size=len(data) if size is None else size,
        checksum=checksum or _checksum(data),
        base_version=base_version,
    )


async def _write(
    client: AsyncClient, tenant_id: str, body: TaskArtifactWriteRequest, data: bytes
) -> Response:
    return await client.post(
        "/internal/artifacts",
        data={"metadata": body.model_dump_json()},
        files={"content": ("content", data, "application/octet-stream")},
        headers={"X-Tenant-Id": tenant_id},
    )


async def _read(
    client: AsyncClient,
    tenant: TenantContext,
    artifact_id: uuid.UUID,
    *,
    version: str,
    checksum: str,
    user_id: uuid.UUID | None = None,
    agent_id: uuid.UUID | None = None,
    tenant_id: str | None = None,
) -> Response:
    return await client.get(
        f"/internal/artifacts/{artifact_id}/versions/{version}",
        params={
            "checksum": checksum,
            "user_id": str(user_id or tenant.platform_user_id),
            "agent_ids": str(agent_id or tenant.agent_id),
        },
        headers={"X-Tenant-Id": tenant_id or tenant.tenant_id},
    )


async def _rows(tenant_id: str) -> list[Artifact]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(sa.select(Artifact).where(Artifact.tenant_id == tenant_id))
        )


def _code(response: Response) -> str:
    return str(response.json()["code"])


def _data(response: Response) -> dict[str, Any]:
    payload = response.json()["data"]
    assert isinstance(payload, dict)
    return payload


def _files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()]


async def test_write_registers_task_owned_version_without_run(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """无 Run 写入：task_id=Execution.id、run_id=NULL、键按 tenant/Execution 生成。"""
    execution_id = await _seed_execution(task_tenant)
    body = _body(execution_id, filename="report.md", data=b"hello task")
    response = await _write(client, task_tenant.tenant_id, body, b"hello task")

    assert response.status_code == 200, response.text
    data = _data(response)
    assert data["version"] == "1"
    assert data["checksum"] == body.checksum

    rows = await _rows(task_tenant.tenant_id)
    assert len(rows) == 1
    row = rows[0]
    assert str(row.id) == data["artifact_id"]
    assert row.run_id is None, "Task-owned 行不得挂 Run（XOR）"
    assert row.task_id == execution_id
    assert row.conversation_id is None, "任务产物不要求 Conversation"
    assert row.artifact_type == "OUTPUT"
    assert row.user_id == task_tenant.platform_user_id
    assert row.agent_id == task_tenant.agent_id
    assert row.storage_key == f"tasks/{task_tenant.tenant_id}/{execution_id}/{row.id}/v1"
    assert row.metadata_json["filename"] == "report.md"
    assert row.version == 1
    assert row.logical_file_id is not None
    assert (artifact_root / row.storage_key).read_bytes() == b"hello task"


_ROUND_BODIES = {"one": "private-body-甲", "two": "private-body-乙", "three": "private-body-丙"}


async def _exercise_round(writer: TaskArtifactRoundWriter, fault: str) -> None:
    calls = [ModelToolCall(key, "echo") for key in _ROUND_BODIES]
    provider = ScriptedModelProvider([tool_call_reply(*calls), text_reply("done")])
    registry = ToolRegistry()
    completed: list[ToolCompleted] = []

    async def echo(arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        existing = ArtifactRef(f"old-{call.call_id}", "text/plain")
        return ToolResult(_ROUND_BODIES[call.call_id], artifacts=(existing,))

    async def record(event: ToolCompleted) -> None:
        completed.append(event)

    registry.register(ToolDefinition("echo", "echo", {"type": "object"}, ToolEffect.READ, echo))
    runner = AgentRunner(provider=provider, registry=registry, tool_round_results=writer)
    request = AgentRunRequest(model_id="m", instructions="i")
    if fault in {"cancel", "lease"}:
        error = asyncio.CancelledError if fault == "cancel" else RunnerCancelled
        with pytest.raises(error, match="cancel round"):
            await runner.run(request, on_tool_completed=record)
        assert completed == [] and provider.call_count == 1
        return
    result = await runner.run(request, on_tool_completed=record)
    assert result.status is AgentRunStatus.COMPLETED and result.final_text == "done"
    tools = [m for m in provider.requests[-1].messages if m.role is ModelRole.TOOL]
    if fault == "ok":
        assert [e.tool_call_id for e in completed] == list(_ROUND_BODIES)
        for event, message in zip(completed, tools, strict=True):
            original, external = event.artifacts
            assert original.artifact_id == f"old-{event.tool_call_id}"
            assert event.content == message.content
            assert json.loads(event.content)["artifact"]["artifact_id"] == external.artifact_id
        return
    assert [(m.tool_call_id, m.content) for m in tools] == list(_ROUND_BODIES.items())
    assert [
        (e.tool_call_id, e.status, e.content, [a.artifact_id for a in e.artifacts]) for e in completed
    ] == [(key, "OK", body, [f"old-{key}"]) for key, body in _ROUND_BODIES.items()]


async def _check_round_files(
    tenant_id: str, execution: uuid.UUID, root: Path, receipts: list[TaskArtifactWriteResponse]
) -> None:
    rows = {row.id: row for row in await _rows(tenant_id)}
    assert len(rows) == len(receipts) == len(_files(root))
    for receipt, text in zip(receipts, _ROUND_BODIES.values(), strict=False):
        row = rows[receipt.artifact_id]
        assert (row.tenant_id, row.task_id, row.run_id) == (tenant_id, execution, None)
        assert row.artifact_type == "TOOL_RESULT"
        assert str(row.version) == receipt.version == "1"
        assert row.checksum == receipt.checksum == _checksum(text.encode())
        assert row.storage_key == f"tasks/{tenant_id}/{execution}/{row.id}/v{row.version}"
        assert (root / row.storage_key).read_bytes() == text.encode()


@pytest.mark.parametrize("fault", ["ok", "reject", "lost", "late", "cancel", "lease"])
async def test_worker_round_preserves_remote_evidence_and_stops_on_failure(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient, fault: str,
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, execution = task_tenant.tenant_id, await _seed_execution(task_tenant)
    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    requests: list[httpx.Request] = []
    receipts: list[TaskArtifactWriteResponse] = []

    async def deliver(request: httpx.Request) -> Response:
        response = await client.post(request.url.path, headers=request.headers, content=request.content)
        receipts.append(TaskArtifactWriteResponse.model_validate(_data(response)))
        return Response(response.status_code, content=response.content)

    async def intercept(request: httpx.Request) -> Response:
        requests.append(request)
        if len(requests) == 1 or fault == "ok":
            return await deliver(request)
        if fault == "reject":
            return Response(503, json={"code": "untrusted-marker"})
        if fault == "cancel":
            raise asyncio.CancelledError("cancel round")
        if fault == "lease":
            raise RunnerCancelled("cancel round")
        if fault == "lost":
            await deliver(request)
        raise httpx.ReadTimeout("untrusted-marker")

    async with AsyncClient(transport=httpx.MockTransport(intercept)) as transport:
        writer = TaskArtifactRoundWriter(
            TaskArtifactClient("http://runtime", transport), ToolResultBudget(1, 1, 1, 1),
            tenant_id=tenant_id, execution_id=execution,
        )
        await _exercise_round(writer, fault)
    attempts = 3 if fault == "ok" else 2
    assert [(r.method, r.url.path) for r in requests] == [("POST", "/internal/artifacts")] * attempts
    assert len(receipts) == {"ok": 3, "lost": 2}.get(fault, 1)
    await _check_round_files(tenant_id, execution, artifact_root, receipts)
    if fault == "late":
        await deliver(requests[1])  # 客户端已回退，才将暂存的第二个请求交给 Runtime。
        assert len(receipts) == 2
        await _check_round_files(tenant_id, execution, artifact_root, receipts)
    _check_round_observations(caplog, failed=fault in {"reject", "lost", "late"})


def _check_round_observations(caplog: pytest.LogCaptureFixture, *, failed: bool) -> None:
    warnings = [r for r in caplog.records if r.message == "tool_round_results_failed"]
    assert len(warnings) == int(failed)
    for warning in warnings:
        assert warning.results == 3 and warning.error_type == "ROUND_WRITE_FAILED"
        assert warning.exc_info is None
    rendered = metrics.render_metrics()
    samples = [line for line in rendered.splitlines() if line.startswith("context_compaction_total")]
    expected = 'context_compaction_total{layer="tool_results",status="FAILED"} 1'
    assert samples == ([expected] if failed else [])
    observations = repr([vars(r) for r in caplog.records]) + rendered
    assert "untrusted-marker" not in observations and "private-body" not in observations


def _workspace_output(
    tmp_path: Path, task_tenant: TenantContext, execution_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> tuple[bytes, TaskWorkspaceArtifactWriteRequest]:
    workspace_root = tmp_path / "workspaces"
    output = (
        workspace_root
        / task_tenant.tenant_id
        / str(task_tenant.platform_user_id)
        / str(task_tenant.agent_id)
        / "deliverables"
        / str(execution_id)
        / "attempt-0"
    )
    output.mkdir(parents=True)
    content = b"from shared pvc"
    (output / "report.md").write_bytes(content)
    monkeypatch.setattr(
        app.state,
        "settings",
        SharedSettings(workspace_root=str(workspace_root)),
        raising=False,
    )
    body = TaskWorkspaceArtifactWriteRequest(
        task_execution_id=execution_id,
        origin="WORKSPACE",
        relative_path="report.md",
        media_type="text/markdown",
        size=len(content),
        checksum=_checksum(content),
        attempt=0,
        lease_epoch=0,
    )
    return content, body


async def test_workspace_metadata_registration_reads_shared_output(
    task_tenant: TenantContext,
    artifact_root: Path,
    client: AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker 只传元数据；Runtime 从共享 workspace 根读取并发布到产物根。"""
    execution_id = await _seed_execution(task_tenant)
    content, body = _workspace_output(tmp_path, task_tenant, execution_id, monkeypatch)
    from muad_agent_runtime.application.attachments import task_artifacts

    metric_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    original = task_artifacts.record_output_registration

    def spy(*args: Any, **kwargs: Any) -> None:
        metric_calls.append((args, kwargs))
        original(*args, **kwargs)


    monkeypatch.setattr(task_artifacts, "record_output_registration", spy)
    with capture_sql(get_engine()) as statements:
        response = await client.post(
            "/internal/artifacts/workspace",
            json=body.model_dump(mode="json"),
            headers={"X-Tenant-Id": task_tenant.tenant_id},
        )
    reads = [sql for sql in statements if "FROM task.task_execution" in sql]
    assert len(reads) == 2
    assert "FOR UPDATE" not in reads[0] and "FOR UPDATE" in reads[1]

    assert response.status_code == 200, response.text
    data = _data(response)
    rows = await _rows(task_tenant.tenant_id)
    assert len(rows) == 1
    assert rows[0].storage_key.startswith("tasks/")
    assert (artifact_root / rows[0].storage_key).read_bytes() == content
    assert data["checksum"] == body.checksum
    stages = {
        args[0]
        for args, _kwargs in metric_calls
        if len(args) >= 2 and args[1] in {"ok", "hit", "miss"}
    }
    assert {"collect", "trust", "precheck", "stage", "publish", "commit"} <= stages
    assert any(
        kwargs.get("hash_bytes") and kwargs.get("logical_read_bytes")
        for _args, kwargs in metric_calls
    )


async def test_skill_origin_registration_reads_output_root(
    task_tenant: TenantContext,
    artifact_root: Path,
    client: AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skill 来源仍从 outputs/<execution_id> 读取，不会被交付目录迁移影响。"""
    execution_id = await _seed_execution(task_tenant)
    workspace_root = tmp_path / "workspaces"
    output = (
        workspace_root
        / task_tenant.tenant_id
        / str(task_tenant.platform_user_id)
        / str(task_tenant.agent_id)
        / "outputs"
        / str(execution_id)
        / "attempt-0"
    )
    output.mkdir(parents=True)
    content = b"skill source"
    (output / "report.md").write_bytes(content)
    monkeypatch.setattr(
        app.state,
        "settings",
        SharedSettings(workspace_root=str(workspace_root)),
        raising=False,
    )
    body = TaskWorkspaceArtifactWriteRequest(
        task_execution_id=execution_id,
        origin="SKILL",
        relative_path="report.md",
        purpose="TOOL_RESULT",
        media_type="text/markdown",
        size=len(content),
        checksum=_checksum(content),
        attempt=0,
        lease_epoch=0,
    )

    response = await client.post(
        "/internal/artifacts/workspace",
        json=body.model_dump(mode="json"),
        headers={"X-Tenant-Id": task_tenant.tenant_id},
    )

    assert response.status_code == 200, response.text
    rows = await _rows(task_tenant.tenant_id)
    assert len(rows) == 1
    assert rows[0].artifact_type == "TOOL_RESULT"
    assert (artifact_root / rows[0].storage_key).read_bytes() == content


async def test_workspace_registration_rejects_checksum_mismatch(
    task_tenant: TenantContext,
    artifact_root: Path,
    client: AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution_id = await _seed_execution(task_tenant)
    workspace_root = tmp_path / "workspaces"
    output = (
        workspace_root
        / task_tenant.tenant_id
        / str(task_tenant.platform_user_id)
        / str(task_tenant.agent_id)
        / "deliverables"
        / str(execution_id)
        / "attempt-0"
    )
    output.mkdir(parents=True)
    content = b"real bytes"
    (output / "report.md").write_bytes(content)
    monkeypatch.setattr(
        app.state,
        "settings",
        SharedSettings(workspace_root=str(workspace_root)),
        raising=False,
    )
    body = TaskWorkspaceArtifactWriteRequest(
        task_execution_id=execution_id,
        origin="WORKSPACE",
        relative_path="report.md",
        media_type="text/markdown",
        size=len(content),
        checksum=_checksum(b"other bytes"),
        attempt=0,
        lease_epoch=0,
    )

    response = await client.post(
        "/internal/artifacts/workspace",
        json=body.model_dump(mode="json"),
        headers={"X-Tenant-Id": task_tenant.tenant_id},
    )

    assert response.status_code == 409
    assert await _rows(task_tenant.tenant_id) == []


async def test_workspace_commit_rechecks_lease_before_publishing(
    task_tenant: TenantContext, artifact_root: Path
) -> None:
    """复制完成后租约已被回收：提交阶段必须拒绝，且不发布任何字节或行。"""
    execution_id = await _seed_execution(task_tenant)
    async with get_session_factory()() as session:
        guard = await load_task_owner(
            session, tenant_id=task_tenant.tenant_id, execution_id=execution_id
        )
    assert guard is not None
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE task.task_execution SET lease_epoch = lease_epoch + 1"
                " WHERE id = :id"
            ),
            {"id": execution_id},
        )

    data = b"late bytes"
    store = NfsArtifactStore(artifact_root)
    staged = store.stage_stream(
        io.BytesIO(data),
        expected_size=len(data),
        expected_checksum=_checksum(data),
    )
    body = _body(execution_id, filename="late.txt", data=data)
    async with get_session_factory()() as session:
        with pytest.raises(AppError) as error:
            await _commit_task_artifact(
                session,
                tenant_id=task_tenant.tenant_id,
                request=body,
                store=store,
                staged=staged,
                guard=guard,
            )
    assert error.value.code == ErrorCode.TASK_ARTIFACT_NOT_FOUND
    store.discard_staged(staged)

    assert await _rows(task_tenant.tenant_id) == []
    assert [path for path in artifact_root.rglob("*") if path.is_file()] == []


async def test_replayed_write_returns_original_version(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """同一调用的重复请求返回原版本：不重复落盘、不多出版本。"""
    execution_id = await _seed_execution(task_tenant)
    body = _body(execution_id, filename="same.md", data=b"same payload")

    first = await _write(client, task_tenant.tenant_id, body, b"same payload")
    second = await _write(client, task_tenant.tenant_id, body, b"same payload")

    assert first.status_code == 200 and second.status_code == 200
    assert _data(second) == _data(first)
    rows = await _rows(task_tenant.tenant_id)
    assert len(rows) == 1
    assert rows[0].version == 1
    assert len(_files(artifact_root)) == 1


async def test_same_name_with_other_content_conflicts(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """同 filename 的第二次新建（base_version=0）不是"新版本"，显式冲突且不改动旧字节。"""
    execution_id = await _seed_execution(task_tenant)
    first = await _write(
        client, task_tenant.tenant_id, _body(execution_id, filename="r.md", data=b"one"), b"one"
    )
    conflict = await _write(
        client, task_tenant.tenant_id, _body(execution_id, filename="r.md", data=b"two"), b"two"
    )

    assert first.status_code == 200
    assert conflict.status_code == 409
    assert _code(conflict) == "ARTIFACT_VERSION_CONFLICT"
    rows = await _rows(task_tenant.tenant_id)
    assert len(rows) == 1
    assert (artifact_root / rows[0].storage_key).read_bytes() == b"one"
    assert len(_files(artifact_root)) == 1


async def test_append_versions_are_immutable_and_replayable(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """版本即行：追加产生新 artifact_id/新键；旧行字节不动；重放幂等；过期 base 冲突。"""
    execution_id = await _seed_execution(task_tenant)
    v1 = await _write(
        client, task_tenant.tenant_id, _body(execution_id, filename="log.md", data=b"v1"), b"v1"
    )
    v1_id = uuid.UUID(_data(v1)["artifact_id"])
    v2_body = _body(execution_id, filename="log.md", data=b"v2", base_version=1)
    v2 = await _write(client, task_tenant.tenant_id, v2_body, b"v2")
    replay = await _write(client, task_tenant.tenant_id, v2_body, b"v2")
    stale = await _write(
        client,
        task_tenant.tenant_id,
        _body(execution_id, filename="log.md", data=b"v3", base_version=1),
        b"v3",
    )

    v2_id = uuid.UUID(_data(v2)["artifact_id"])
    assert _data(v2)["version"] == "2"
    assert v2_id != v1_id, "版本即行：新版本必须有新的 artifact_id"
    assert _data(replay) == _data(v2), "同一调用重放必须返回原版本"
    assert stale.status_code == 409 and _code(stale) == "ARTIFACT_VERSION_CONFLICT"

    rows = sorted(await _rows(task_tenant.tenant_id), key=lambda row: row.version)
    assert [row.version for row in rows] == [1, 2]
    assert rows[0].id == v1_id
    assert rows[0].logical_file_id == rows[1].logical_file_id
    assert rows[0].checksum == _checksum(b"v1")
    assert rows[1].id == v2_id
    assert rows[1].checksum == _checksum(b"v2")
    assert (artifact_root / rows[0].storage_key).read_bytes() == b"v1", "历史版本字节不可变"
    assert (artifact_root / rows[1].storage_key).read_bytes() == b"v2"
    assert len(_files(artifact_root)) == 2


async def test_new_attempt_is_a_new_logical_file(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """每一次执行尝试都是新产物：跨 attempt 不聚合成版本链。"""
    execution_id = await _seed_execution(task_tenant)
    first = await _write(
        client, task_tenant.tenant_id, _body(execution_id, filename="daily.md", data=b"day1"), b"day1"
    )
    first_id = uuid.UUID(_data(first)["artifact_id"])

    async with get_session_factory()() as session:
        await session.execute(
            sa.text("UPDATE task.task_execution SET attempt = 2 WHERE id = :id"),
            {"id": execution_id},
        )
        await session.commit()

    second = await _write(
        client, task_tenant.tenant_id, _body(execution_id, filename="daily.md", data=b"day2"), b"day2"
    )
    second_id = uuid.UUID(_data(second)["artifact_id"])

    assert _data(second)["version"] == "1", "新 attempt 从 v1 开始，不是 v2"
    assert second_id != first_id
    rows = await _rows(task_tenant.tenant_id)
    assert len(rows) == 2
    assert len({row.logical_file_id for row in rows}) == 2, "跨 attempt 不共享 logical_file_id"


async def test_read_requires_the_exact_version_and_checksum(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """按 version+checksum 取指定版本；不匹配就冲突，绝不拿最新版冒充。"""
    execution_id = await _seed_execution(task_tenant)
    await _write(
        client, task_tenant.tenant_id, _body(execution_id, filename="doc.md", data=b"first"), b"first"
    )
    second = await _write(
        client,
        task_tenant.tenant_id,
        _body(execution_id, filename="doc.md", data=b"second", base_version=1),
        b"second",
    )
    rows = sorted(await _rows(task_tenant.tenant_id), key=lambda row: row.version)
    v1_row, v2_row = rows[0], rows[1]
    assert uuid.UUID(_data(second)["artifact_id"]) == v2_row.id

    v1 = await _read(
        client, task_tenant, v1_row.id, version="1", checksum=v1_row.checksum
    )
    assert v1.status_code == 200, v1.text
    reference = _data(v1)
    assert reference["storage_key"] == v1_row.storage_key
    assert reference["checksum"] == v1_row.checksum
    assert reference["size"] == v1_row.size
    assert (artifact_root / reference["storage_key"]).read_bytes() == b"first"

    v2 = await _read(
        client, task_tenant, v2_row.id, version="2", checksum=v2_row.checksum
    )
    assert v2.status_code == 200, v2.text
    assert (artifact_root / _data(v2)["storage_key"]).read_bytes() == b"second"

    wrong_checksum = await _read(
        client, task_tenant, v1_row.id, version="1", checksum=_checksum(b"second")
    )
    missing_version = await _read(
        client, task_tenant, v1_row.id, version="9", checksum=v1_row.checksum
    )
    assert wrong_checksum.status_code == 409
    assert _code(wrong_checksum) == "ARTIFACT_VERSION_CONFLICT"
    assert missing_version.status_code == 409
    assert _code(missing_version) == "ARTIFACT_VERSION_CONFLICT"
    assert "storage_key" not in wrong_checksum.text


async def test_cross_tenant_user_and_agent_are_not_found(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """跨租户写/读、他人用户、他人 Agent 一律 404 且不泄露存在性。"""
    execution_id = await _seed_execution(task_tenant)
    written = await _write(
        client, task_tenant.tenant_id, _body(execution_id, filename="a.md", data=b"a"), b"a"
    )
    artifact_id = uuid.UUID(_data(written)["artifact_id"])
    checksum = _checksum(b"a")
    foreign_tenant = TenantContext(
        tenant_id=f"test-{uuid.uuid4()}", agent_id=uuid.uuid4(), platform_user_id=uuid.uuid4()
    )
    try:
        responses = [
            await _write(
                client,
                foreign_tenant.tenant_id,
                _body(execution_id, filename="a.md", data=b"a"),
                b"a",
            ),
            await _read(
                client,
                foreign_tenant,
                artifact_id,
                version="1",
                checksum=checksum,
                user_id=task_tenant.platform_user_id,
                agent_id=task_tenant.agent_id,
            ),
            await _read(
                client, task_tenant, artifact_id, version="1", checksum=checksum, user_id=uuid.uuid4()
            ),
            await _read(
                client, task_tenant, artifact_id, version="1", checksum=checksum, agent_id=uuid.uuid4()
            ),
        ]
    finally:
        await _purge(foreign_tenant.tenant_id)

    for response in responses:
        assert response.status_code == 404, response.text
        assert _code(response) == "TASK_ARTIFACT_NOT_FOUND"
    signatures = {
        (response.status_code, _code(response), response.json()["msg"]) for response in responses
    }
    assert len(signatures) == 1, "拒绝路径不可分辨（不泄露存在性）"
    assert len(await _rows(task_tenant.tenant_id)) == 1
    assert len(_files(artifact_root)) == 1


async def test_missing_or_damaged_object_is_explicit_not_substituted(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """行在、字节不在（或长度不符）→ 显式 404；不拿别的版本顶上。"""
    execution_id = await _seed_execution(task_tenant)
    await _write(
        client, task_tenant.tenant_id, _body(execution_id, filename="m.md", data=b"old"), b"old"
    )
    second = await _write(
        client,
        task_tenant.tenant_id,
        _body(execution_id, filename="m.md", data=b"new!", base_version=1),
        b"new!",
    )
    rows = sorted(await _rows(task_tenant.tenant_id), key=lambda row: row.version)
    v1_row, v2_row = rows[0], rows[1]
    assert uuid.UUID(_data(second)["artifact_id"]) == v2_row.id
    target = artifact_root / v1_row.storage_key

    target.unlink()
    missing = await _read(
        client, task_tenant, v1_row.id, version="1", checksum=v1_row.checksum
    )
    target.write_bytes(b"x")  # 长度与记录不符：不能按错误长度把字节发出去
    damaged = await _read(
        client, task_tenant, v1_row.id, version="1", checksum=v1_row.checksum
    )
    current = await _read(
        client, task_tenant, v2_row.id, version="2", checksum=v2_row.checksum
    )

    assert missing.status_code == 404 and _code(missing) == "TASK_ARTIFACT_NOT_FOUND"
    assert damaged.status_code == 404 and _code(damaged) == "TASK_ARTIFACT_NOT_FOUND"
    assert current.status_code == 200, "缺失的旧版本不影响其它版本"


async def test_internal_archive_artifact_is_not_downloadable(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """内部留档（TOOL_RESULT/TRANSCRIPT）即使挂着 task_id 也不在可下载白名单里。"""
    execution_id = await _seed_execution(task_tenant)
    seeded = [
        (await _seed_artifact(task_tenant, execution_id, artifact_root, "TOOL_RESULT"), b"raw tool"),
        (await _seed_artifact(task_tenant, execution_id, artifact_root, "TRANSCRIPT"), b"raw chat"),
    ]
    responses = [
        await _read(client, task_tenant, artifact_id, version="1", checksum=_checksum(data))
        for artifact_id, data in seeded
    ]
    for response in responses:
        assert response.status_code == 404
        assert _code(response) == "TASK_ARTIFACT_NOT_FOUND"
        assert "raw" not in response.text and "storage_key" not in response.text


async def test_run_owned_artifact_is_not_on_the_task_surface(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """Run 产物（task_id 为 NULL）不在这条下载面上：两条面互不顶替。"""
    artifact_id = await _seed_run_artifact(task_tenant, artifact_root)
    response = await _read(
        client, task_tenant, artifact_id, version="1", checksum=_checksum(b"run bytes")
    )
    assert response.status_code == 404
    assert _code(response) == "TASK_ARTIFACT_NOT_FOUND"


async def test_write_requires_internal_service_identity(
    task_tenant: TenantContext,
    artifact_root: Path,
    anonymous_client: AsyncClient,
) -> None:
    """受信身份门控：没有内部服务身份不触达写入。"""
    execution_id = await _seed_execution(task_tenant)
    body = _body(execution_id, filename="a.md", data=b"a")
    response = await anonymous_client.post(
        "/internal/artifacts",
        data={"metadata": body.model_dump_json()},
        files={"content": ("content", b"a", "application/octet-stream")},
        headers={"X-Tenant-Id": task_tenant.tenant_id},
    )
    assert response.status_code == 403
    assert await _rows(task_tenant.tenant_id) == []
    assert _files(artifact_root) == []


async def test_write_rejects_declared_checksum_mismatch(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient
) -> None:
    """声明的 checksum/size 与真实字节不符：冲突且不留行、不留文件。"""
    execution_id = await _seed_execution(task_tenant)
    mismatched = _body(execution_id, filename="c.md", data=b"real", checksum=_checksum(b"other"))
    wrong_size = _body(execution_id, filename="s.md", data=b"real", size=99)

    responses = [
        await _write(client, task_tenant.tenant_id, mismatched, b"real"),
        await _write(client, task_tenant.tenant_id, wrong_size, b"real"),
    ]
    for response in responses:
        assert response.status_code == 409
        assert _code(response) == "ARTIFACT_VERSION_CONFLICT"
    assert await _rows(task_tenant.tenant_id) == []
    assert _files(artifact_root) == []


async def test_write_rejects_empty_result(task_tenant: TenantContext, client: AsyncClient) -> None:
    """零字节结果无法被下载引用（AttachmentRef.size>0），在写入口显式拒绝。"""
    execution_id = await _seed_execution(task_tenant)
    response = await _write(
        client, task_tenant.tenant_id, _body(execution_id, filename="empty.md", data=b""), b""
    )
    assert response.status_code == 422
    assert _code(response) == "COMMON_VALIDATION_ERROR"


async def test_write_rejects_malformed_metadata(
    task_tenant: TenantContext, client: AsyncClient
) -> None:
    """元信息不是合法契约 JSON：校验失败，不猜字段。"""
    execution_id = await _seed_execution(task_tenant)
    response = await client.post(
        "/internal/artifacts",
        data={"metadata": json.dumps({"task_execution_id": str(execution_id), "filename": "x"})},
        files={"content": ("content", b"x", "application/octet-stream")},
        headers={"X-Tenant-Id": task_tenant.tenant_id},
    )
    assert response.status_code == 422
    assert _code(response) == "COMMON_VALIDATION_ERROR"


async def test_storage_failure_is_explicit(
    task_tenant: TenantContext, tmp_path: Path, client: AsyncClient
) -> None:
    """存储写失败：显式 500，不落行；不把失败伪装成成功。"""
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("occupied", encoding="utf-8")
    app.dependency_overrides[get_artifact_store] = lambda: NfsArtifactStore(blocked)
    try:
        execution_id = await _seed_execution(task_tenant)
        response = await _write(
            client, task_tenant.tenant_id, _body(execution_id, filename="f.md", data=b"x"), b"x"
        )
    finally:
        app.dependency_overrides.pop(get_artifact_store, None)

    assert response.status_code == 500
    assert _code(response) == "COMMON_INTERNAL_ERROR"
    assert await _rows(task_tenant.tenant_id) == []
    assert blocked.read_text(encoding="utf-8") == "occupied"


class _CommitFails:
    """只破坏 commit 的真实会话代理：其余读写都走真实 PG（模拟元数据落库失败）。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def add(self, row: Any) -> None:
        del row
        raise OperationalError("INSERT", {}, Exception("db down"))

    async def commit(self) -> None:
        raise OperationalError("COMMIT", {}, Exception("db down"))


async def test_metadata_persist_failure_discards_written_file(
    task_tenant: TenantContext, artifact_root: Path
) -> None:
    """行没落成时删除本次写的文件：不留孤儿，也不留指向不存在文件的引用。"""
    execution_id = await _seed_execution(task_tenant)
    body = _body(execution_id, filename="orphan.md", data=b"payload")
    async with get_session_factory()() as session:
        with pytest.raises(OperationalError):
            await write_task_artifact(
                _CommitFails(session),
                tenant_id=task_tenant.tenant_id,
                request=body,
                content=b"payload",
                store=NfsArtifactStore(artifact_root),
            )

    assert _files(artifact_root) == []
    assert await _rows(task_tenant.tenant_id) == []


async def _seed_artifact(
    tenant: TenantContext,
    execution_id: uuid.UUID,
    root: Path,
    artifact_type: str,
    data: bytes = b"seed",
) -> uuid.UUID:
    """直接落一行非本写入方的产物（内部留档），验证下载面的类型白名单。"""
    artifact_id = uuid.uuid4()
    key = f"tools/{tenant.tenant_id}/{execution_id}/{artifact_id}/result.bin"
    target = root / key
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    async with get_session_factory()() as session:
        session.add(
            Artifact(
                id=artifact_id,
                tenant_id=tenant.tenant_id,
                run_id=None,
                task_id=execution_id,
                conversation_id=None,
                agent_id=tenant.agent_id,
                user_id=tenant.platform_user_id,
                artifact_type=artifact_type,
                storage_key=key,
                media_type="text/plain",
                size=len(data),
                checksum=_checksum(data),
                metadata_json={"filename": "seed.txt", "version": 1, "versions": []},
            )
        )
        await session.commit()
    return artifact_id


async def _seed_run_artifact(tenant: TenantContext, root: Path) -> uuid.UUID:
    """Run 产物（task_id 为 NULL）：证明 Run/Task 两条下载面互不顶替。"""
    data = b"run bytes"
    artifact_id = uuid.uuid4()
    key = f"outbound/{artifact_id}/v1"
    target = root / key
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    conversation_id = uuid.uuid4()
    run_id = uuid.uuid4()
    async with get_session_factory()() as session:
        session.add(
            Conversation(
                id=conversation_id,
                tenant_id=tenant.tenant_id,
                user_id=tenant.platform_user_id,
                agent_id=tenant.agent_id,
                status="ACTIVE",
                last_seq=0,
            )
        )
        await session.flush()
        session.add(
            RunRecord(
                id=run_id,
                tenant_id=tenant.tenant_id,
                conversation_id=conversation_id,
                user_id=tenant.platform_user_id,
                agent_id=tenant.agent_id,
                status="COMPLETED",
                input_text="seed",
                trace_id=f"trace-{run_id}",
            )
        )
        await session.flush()
        session.add(
            Artifact(
                id=artifact_id,
                tenant_id=tenant.tenant_id,
                run_id=run_id,
                task_id=None,
                conversation_id=None,
                agent_id=tenant.agent_id,
                user_id=tenant.platform_user_id,
                artifact_type="OUTPUT",
                storage_key=key,
                media_type="text/plain",
                size=len(data),
                checksum=_checksum(data),
                metadata_json={"filename": "run.txt", "version": 1, "versions": []},
            )
        )
        await session.commit()
    return artifact_id


@pytest.mark.parametrize("symlink_kind", ["output_root", "nested_dir", "file"])
async def test_workspace_registration_rejects_symlink_components(
    task_tenant: TenantContext,
    client: AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    symlink_kind: str,
) -> None:
    """output root、中间目录或最终文件的 symlink 都必须拒绝，不能读到根外。"""
    execution_id = await _seed_execution(task_tenant)
    workspace_root = tmp_path / "workspaces"
    base = (
        workspace_root
        / task_tenant.tenant_id
        / str(task_tenant.platform_user_id)
        / str(task_tenant.agent_id)
        / "deliverables"
    )
    base.mkdir(parents=True)
    output = base / str(execution_id) / "attempt-0"
    output.parent.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    content = b"outside secret"
    (outside / "report.md").write_bytes(content)

    if symlink_kind == "output_root":
        output.symlink_to(outside, target_is_directory=True)
        relative = "report.md"
    elif symlink_kind == "nested_dir":
        output.mkdir()
        (output / "nested").symlink_to(outside, target_is_directory=True)
        relative = "nested/report.md"
    else:
        output.mkdir()
        (output / "report.md").symlink_to(outside / "report.md")
        relative = "report.md"

    monkeypatch.setattr(
        app.state,
        "settings",
        SharedSettings(workspace_root=str(workspace_root)),
        raising=False,
    )
    body = TaskWorkspaceArtifactWriteRequest(
        task_execution_id=execution_id,
        origin="WORKSPACE",
        relative_path=relative,
        media_type="text/markdown",
        size=len(content),
        checksum=_checksum(content),
        attempt=0,
        lease_epoch=0,
    )

    response = await client.post(
        "/internal/artifacts/workspace",
        json=body.model_dump(mode="json"),
        headers={"X-Tenant-Id": task_tenant.tenant_id},
    )

    assert response.status_code == 404, response.text
    assert await _rows(task_tenant.tenant_id) == []


async def test_workspace_rewrite_uses_runtime_ledger_not_worker_version(
    task_tenant: TenantContext,
    artifact_root: Path,
    client: AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """续接后 Worker 丢失内存版本也要追加 v2；Runtime 按账本决定版本。"""
    execution_id = await _seed_execution(task_tenant)
    workspace_root = tmp_path / "workspaces"
    deliver = (
        workspace_root
        / task_tenant.tenant_id
        / str(task_tenant.platform_user_id)
        / str(task_tenant.agent_id)
        / "deliverables"
        / str(execution_id)
        / "attempt-0"
    )
    deliver.mkdir(parents=True)
    path = deliver / "report.txt"
    monkeypatch.setattr(
        app.state,
        "settings",
        SharedSettings(workspace_root=str(workspace_root)),
        raising=False,
    )

    versions: list[str] = []
    for content in (b"v1", b"v2"):
        path.write_bytes(content)
        body = TaskWorkspaceArtifactWriteRequest(
            task_execution_id=execution_id,
            origin="WORKSPACE",
            relative_path="report.txt",
            media_type="text/plain",
            size=len(content),
            checksum=_checksum(content),
            attempt=0,
            lease_epoch=0,
        )
        response = await client.post(
            "/internal/artifacts/workspace",
            json=body.model_dump(mode="json"),
            headers={"X-Tenant-Id": task_tenant.tenant_id},
        )
        assert response.status_code == 200, response.text
        versions.append(_data(response)["version"])

    assert versions == ["1", "2"]
    replay = TaskWorkspaceArtifactWriteRequest(
        task_execution_id=execution_id,
        origin="WORKSPACE",
        relative_path="report.txt",
        media_type="text/plain",
        size=2,
        checksum=_checksum(b"v2"),
        attempt=0,
        lease_epoch=0,
    )
    replay_response = await client.post(
        "/internal/artifacts/workspace",
        json=replay.model_dump(mode="json"),
        headers={"X-Tenant-Id": task_tenant.tenant_id},
    )
    assert replay_response.status_code == 200, replay_response.text
    assert _data(replay_response)["version"] == "2"
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            sa.text("UPDATE task.task_execution SET attempt = 1, lease_epoch = 1 WHERE id = :id"),
            {"id": execution_id},
        )
    retry = replay.model_copy(update={"attempt": 1, "lease_epoch": 1})
    retry_response = await client.post(
        "/internal/artifacts/workspace",
        json=retry.model_dump(mode="json"),
        headers={"X-Tenant-Id": task_tenant.tenant_id},
    )
    assert retry_response.status_code == 404, retry_response.text
    rows = sorted(await _rows(task_tenant.tenant_id), key=lambda row: row.version)
    assert [row.version for row in rows] == [1, 2]
    assert (artifact_root / rows[1].storage_key).read_bytes() == b"v2"


class _CommitAckLost:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def commit(self) -> None:
        await self._inner.commit()
        raise RuntimeError("commit acknowledgement lost")


async def test_metadata_commit_ack_lost_after_commit_keeps_file_and_row(
    task_tenant: TenantContext, artifact_root: Path
) -> None:
    execution_id = await _seed_execution(task_tenant)
    body = _body(execution_id, filename="acked.md", data=b"payload")
    async with get_session_factory()() as session:
        result = await write_task_artifact(
            _CommitAckLost(session),
            tenant_id=task_tenant.tenant_id,
            request=body,
            content=b"payload",
            store=NfsArtifactStore(artifact_root),
        )
    rows = await _rows(task_tenant.tenant_id)
    assert [row.id for row in rows] == [result.artifact_id]
    assert len(_files(artifact_root)) == 1


class _CommitFailsOnly:
    def __init__(self, inner: Any, exc: BaseException | None = None) -> None:
        self._inner = inner
        self._exc = exc or OperationalError("COMMIT", {}, Exception("db down"))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def commit(self) -> None:
        raise self._exc


async def test_metadata_commit_unconfirmed_preserves_written_file(
    task_tenant: TenantContext, artifact_root: Path
) -> None:
    execution_id = await _seed_execution(task_tenant)
    body = _body(execution_id, filename="unconfirmed.md", data=b"payload")
    async with get_session_factory()() as session:
        with pytest.raises(OperationalError):
            await write_task_artifact(
                _CommitFailsOnly(session),
                tenant_id=task_tenant.tenant_id,
                request=body,
                content=b"payload",
                store=NfsArtifactStore(artifact_root),
            )
    assert len(_files(artifact_root)) == 1
    assert await _rows(task_tenant.tenant_id) == []


async def test_metadata_commit_cancelled_after_commit_preserves_file_and_propagates(
    task_tenant: TenantContext, artifact_root: Path
) -> None:
    execution_id = await _seed_execution(task_tenant)
    body = _body(execution_id, filename="cancelled.md", data=b"payload")

    class _CancelAfterCommit(_CommitAckLost):
        async def commit(self) -> None:
            await self._inner.commit()
            raise asyncio.CancelledError()

    async with get_session_factory()() as session:
        with pytest.raises(asyncio.CancelledError):
            await write_task_artifact(
                _CancelAfterCommit(session),
                tenant_id=task_tenant.tenant_id,
                request=body,
                content=b"payload",
                store=NfsArtifactStore(artifact_root),
            )
    assert len(await _rows(task_tenant.tenant_id)) == 1
    assert len(_files(artifact_root)) == 1


@pytest.mark.parametrize("change", ["agent_id", "user_id", "is_deleted", "artifact_type"])
async def test_artifact_must_match_live_owner_before_conflict_or_file_access(
    task_tenant: TenantContext, artifact_root: Path, client: AsyncClient, change: str
) -> None:
    execution_id = await _seed_execution(task_tenant)
    body = _body(execution_id, filename="safe.md", data=b"safe")
    await _write(client, task_tenant.tenant_id, body, b"safe")
    (item,) = await _rows(task_tenant.tenant_id)
    other = uuid.uuid4()
    grants = f"{other},{task_tenant.agent_id}"
    values = {"agent_id": other, "user_id": other, "is_deleted": True, "artifact_type": "TOOL_RESULT"}
    async with get_session_factory()() as session:
        await session.execute(
            sa.update(Artifact).where(
                Artifact.tenant_id == task_tenant.tenant_id, Artifact.id == item.id
            ).values({change: values[change]})
        )
        await session.commit()

    class DeniedStore(NfsArtifactStore):
        def resolve(self, storage_key: str) -> Path:
            pytest.fail("拒绝时不得访问产物对象")

    app.dependency_overrides[get_artifact_store] = lambda: DeniedStore(artifact_root)
    for version in ("1", "2"):
        response = await client.get(
            f"/internal/artifacts/{item.id}/versions/{version}",
            params={"agent_ids": grants, "user_id": str(task_tenant.platform_user_id),
                    "checksum": item.checksum},
            headers={"X-Tenant-Id": task_tenant.tenant_id},
        )
        assert response.status_code == 404 and _code(response) == "TASK_ARTIFACT_NOT_FOUND"


async def test_read_rejects_absent_repeated_or_invalid_scope(
    task_tenant: TenantContext, client: AsyncClient
) -> None:
    agent = str(task_tenant.agent_id)
    for values in ([], [agent, agent], [""], [f"{agent},invalid"]):
        result = await client.get(
            f"/internal/artifacts/{uuid.uuid4()}/versions/1",
            params=[("user_id", str(task_tenant.platform_user_id)), ("checksum", _checksum(b"x")),
                    *(("agent_ids", value) for value in values)],
            headers={"X-Tenant-Id": task_tenant.tenant_id},
        )
        assert result.status_code in (400, 422)
        assert _code(result) == "COMMON_VALIDATION_ERROR"
