"""Worker attachment resolver maps storage failures to typed attachment errors."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from muad_agent_core.tools import ToolCall, ToolError
from muad_agent_worker.application.agentic.run import _attachment_tools

pytestmark = pytest.mark.unit


def _tools(tmp_path: Any, *, storage_key: str, media_type: str = "text/plain"):
    ref = SimpleNamespace(
        storage_key=storage_key,
        media_type=media_type,
        filename="",
        size=1,
        kind="DOCUMENT",
    )

    class Artifacts:
        async def read(self, **kwargs: Any) -> Any:
            return ref

    deps = SimpleNamespace(
        settings=SimpleNamespace(artifact_root=str(tmp_path)),
        artifacts=Artifacts(),
    )
    frozen = SimpleNamespace(tenant_id="t", execution_id="e")
    return _attachment_tools(deps, frozen)


async def test_worker_resolver_maps_invalid_key_and_missing_file_to_not_found(
    tmp_path,
) -> None:
    tools = _tools(tmp_path, storage_key="../escape")
    with pytest.raises(ToolError) as invalid:
        await tools.read_attachment(
            {"artifact_id": "a"}, call=ToolCall(call_id="c1", name="read_attachment")
        )
    assert invalid.value.code == "ATTACHMENT_NOT_FOUND"

    tools = _tools(tmp_path, storage_key="missing.txt")
    with pytest.raises(ToolError) as missing:
        await tools.read_attachment(
            {"artifact_id": "a"}, call=ToolCall(call_id="c1", name="read_attachment")
        )
    assert missing.value.code == "ATTACHMENT_NOT_FOUND"


async def test_worker_resolver_maps_artifact_client_missing_code_to_attachment_not_found(
    tmp_path,
) -> None:
    from muad_agent_worker.infrastructure.task_artifact_client import TaskArtifactError

    class FailingArtifacts:
        async def read(self, **kwargs: Any) -> Any:
            raise TaskArtifactError("not found", code="COMMON_NOT_FOUND")

    deps = SimpleNamespace(
        settings=SimpleNamespace(artifact_root=str(tmp_path)),
        artifacts=FailingArtifacts(),
    )
    frozen = SimpleNamespace(tenant_id="t", execution_id="e")
    tools = _attachment_tools(deps, frozen)
    with pytest.raises(ToolError) as missing:
        await tools.read_attachment(
            {"artifact_id": "a"}, call=ToolCall(call_id="c1", name="read_attachment")
        )
    assert missing.value.code == "ATTACHMENT_NOT_FOUND"
    assert "COMMON_NOT_FOUND" not in missing.value.message
