"""Verify the progress evidence available after interruption and a failed workbook read."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from muad_agent_core.tools import ToolEffect
from muad_agent_runtime.application.async_tools.continuation_service import ExecutionIdentity
from muad_agent_runtime.application.attachments.workspace_inputs import WorkspaceInputPolicy
from muad_agent_runtime.application.executor import (
    ExecutionDefaults,
    ExecutorRequest,
    ExecutorRunContext,
    _skill_execution_scope,
)
from muad_agent_tools.shared.attachments import ATTACHMENT_EXTRACT_FAILED, AttachmentToolError
from muad_artifact_store import NfsArtifactStore
from muad_contracts import ResolveDefinitionResponse

from .conftest import TenantContext
from .test_attachment_tools import _call, _tool_set
from .test_workspace_attachment_execution import _registry
from .test_workspace_attachment_report import _invoke, _receive, _sample


@pytest.mark.integration
async def test_interrupted_batch_summary_can_be_verified_without_another_command(
    tenant: TenantContext, resolved: ResolveDefinitionResponse,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = NfsArtifactStore(tmp_path / "artifacts")
    monkeypatch.setenv("ARTIFACT_ROOT", str(store.root))
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("SANDBOX_MODE", "bwrap")
    data, rows = _sample()
    run, _ = await _receive(tenant, store, data)
    request = ExecutorRequest(
        agent=resolved.agent, model=resolved.model, input_text="核实上次检查的进度",
        is_cancel_requested=lambda: asyncio.sleep(0, result=False),
        execution=ExecutionDefaults(workspace_inputs=WorkspaceInputPolicy()),
        execution_identity=ExecutionIdentity.of(run),
        run_context=ExecutorRunContext(run.tenant_id, run.id, run.conversation_id, run.user_id),
    )
    registry = _registry(tmp_path, request)
    guidance = registry.get("execute").description
    assert "<output>.progress.json" in guidance and "Printing alone" in guidance
    assert "after each saved batch" in guidance and "before waiting" in guidance
    assert "cumulative counts by verdict" in guidance and "inconclusive rows in checked" in guidance
    assert "CSV reader" in guidance and "quoted fields can span lines" in guidance
    assert "physical line counts if requested and verified for the whole file" in guidance
    reader = registry.get("read_workspace_file")
    assert reader.effect is ToolEffect.READ and "breakdown as unknown" in reader.description

    workspace, _ = _skill_execution_scope(request)
    assert workspace is not None
    workspace.mkdir(parents=True, exist_ok=True)
    batch = rows[:20]
    summary = {
        "target": len(rows), "checked": len(batch), "unchecked": len(rows) - len(batch),
        "verdicts": Counter(row[-1] for row in batch),
    }
    checkpoint = workspace / "batch-progress.json"
    checkpoint.write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    result = await _invoke(registry, reader.name, path=checkpoint.name)
    assert json.loads(result.content.split("\n", 1)[1]) == {
        "target": 1318, "checked": 20, "unchecked": 1298, "verdicts": {"未判定": 18, "有记录": 2},
    }


@pytest.mark.integration
@pytest.mark.parametrize("tool", ["read_attachment", "search_attachment"])
async def test_truncated_sheet_never_reports_empty_or_exposes_parser_details(
    tenant: TenantContext, tmp_path: Path, tool: str,
) -> None:
    original, _ = _sample()
    damaged = BytesIO()
    with ZipFile(BytesIO(original)) as source, ZipFile(damaged, "w") as target:
        for name in source.namelist():
            content = b"<worksheet><sheetData" if name.endswith("/sheet1.xml") else source.read(name)
            target.writestr(name, content)
    store = NfsArtifactStore(tmp_path / "artifacts")
    _, ids = await _receive(tenant, store, damaged.getvalue())
    args = {"artifact_id": ids[0]}
    if tool == "search_attachment":
        args["query"] = "银杉"
    with pytest.raises(AttachmentToolError) as error:
        await _call(_tool_set(tenant, store.root), tool, args)
    assert error.value.code == ATTACHMENT_EXTRACT_FAILED
    assert "告警明细.xlsx" in error.value.message
    assert "未知" in error.value.message and "不能填零" in error.value.message
    assert "unclosed token" not in error.value.message
