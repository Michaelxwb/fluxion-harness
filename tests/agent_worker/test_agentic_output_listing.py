"""TASK-009：模型可见的交付产物列表与终态 outbox 使用同一查询。"""

from __future__ import annotations

import json
import uuid

import pytest
from muad_agent_core.tools import ToolExecutionPipeline
from muad_agent_runtime.infrastructure.models.runtime import Artifact
from muad_agent_tools.worker.execution import LIST_OUTPUTS_TOOL
from muad_agent_worker.application.agentic.output_tools import OUTPUT_LOOKUP_FAILED, ListOutputsTool
from muad_agent_worker.application.agentic.snapshot import load_frozen_execution
from muad_agent_worker.application.agentic.tools import build_registry
from muad_agent_worker.application.task_outputs import load_task_outputs
from muad_agent_worker.infrastructure.models.task import TaskExecution

from agent_worker.conftest import TenantContext
from agent_worker.test_scheduled_v2_agentic_adapter import agentic_snapshot, insert_task

pytestmark = pytest.mark.integration


async def _add_artifact(
    tenant: TenantContext,
    *,
    task_id: uuid.UUID,
    filename: str,
    logical_file_id: uuid.UUID | None = None,
    version: int = 1,
    attempt: int = 1,
) -> uuid.UUID:
    artifact_id = uuid.uuid4()
    async with tenant.session_factory() as session, session.begin():
        session.add(
            Artifact(
                id=artifact_id,
                tenant_id=tenant.tenant_id,
                run_id=None,
                task_id=task_id,
                artifact_type="OUTPUT",
                logical_file_id=logical_file_id or uuid.uuid4(),
                version=version,
                storage_key=f"tasks/{tenant.tenant_id}/{task_id}/{artifact_id}/v{version}",
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                size=100,
                checksum="sha256:" + "a" * 64,
                metadata_json={"filename": filename, "kind": "DOCUMENT", "attempt": attempt},
            )
        )
    return artifact_id


def _pipeline(tenant: TenantContext, task: TaskExecution) -> ToolExecutionPipeline:
    built = build_registry(
        load_frozen_execution(task), mcp=None, skills=None,
        outputs=ListOutputsTool(tenant.session_factory, task),
    )
    assert [tool.name for tool in built.registry.model_tools()] == [LIST_OUTPUTS_TOOL]
    assert built.allowed[LIST_OUTPUTS_TOOL].allowlist_key == f"PLATFORM:{LIST_OUTPUTS_TOOL}"
    return ToolExecutionPipeline(registry=built.registry, policy=built.policy)


async def test_list_outputs_uses_current_task_scope_only(tenant: TenantContext) -> None:
    task = await insert_task(tenant, agentic_snapshot())
    child = await insert_task(
        tenant,
        agentic_snapshot(),
        parent_id=task.id,
        root_id=task.id,
        item_key="child-1",
    )
    await _add_artifact(tenant, task_id=task.id, filename="parent.xlsx")
    await _add_artifact(tenant, task_id=child.id, filename="child.xlsx")

    pipeline = _pipeline(tenant, task)
    execution = await pipeline.execute(
        pipeline.prepare(call_id="call-outputs", tool_name=LIST_OUTPUTS_TOOL, arguments={})
    )
    assert execution.status == "SUCCEEDED"
    payload = json.loads(execution.result.content)
    assert payload["total"] == 1
    assert [item["filename"] for item in payload["outputs"]] == ["parent.xlsx"]
    assert all("storage_key" not in item for item in payload["outputs"])

    async with tenant.session_factory() as session:
        all_outputs = await load_task_outputs(
            session,
            tenant_id=tenant.tenant_id,
            task_id=task.id,
            include_children=True,
        )
        self_outputs = await load_task_outputs(
            session,
            tenant_id=tenant.tenant_id,
            task_id=task.id,
            include_children=False,
        )
    assert {item.metadata["filename"] for item in all_outputs} == {
        "parent.xlsx",
        "child.xlsx",
    }
    assert [item.metadata["filename"] for item in self_outputs] == ["parent.xlsx"]


async def test_load_task_outputs_returns_only_latest_version(tenant: TenantContext) -> None:
    task = await insert_task(tenant, agentic_snapshot(), attempt=2)
    logical = uuid.uuid4()
    await _add_artifact(tenant, task_id=task.id, filename="previous-attempt.xlsx")
    await _add_artifact(
        tenant, task_id=task.id, filename="old.xlsx", logical_file_id=logical, version=1, attempt=2
    )
    await _add_artifact(
        tenant, task_id=task.id, filename="latest.xlsx", logical_file_id=logical, version=2, attempt=2
    )

    async with tenant.session_factory() as session:
        outputs = await load_task_outputs(
            session, tenant_id=tenant.tenant_id, task_id=task.id
        )

    assert [item.version for item in outputs] == [2]
    assert outputs[0].metadata["filename"] == "latest.xlsx"


async def test_list_outputs_query_failure_is_model_visible(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = await insert_task(tenant, agentic_snapshot())

    async def boom(*_args, **_kwargs):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(
        "muad_agent_worker.application.agentic.output_tools.load_task_outputs", boom
    )
    pipeline = _pipeline(tenant, task)
    execution = await pipeline.execute(
        pipeline.prepare(call_id="call-outputs", tool_name=LIST_OUTPUTS_TOOL, arguments={})
    )
    assert execution.status == "FAILED"
    assert execution.result.outcome.error_code == OUTPUT_LOOKUP_FAILED
    assert execution.result.outcome.retryable is True
