"""deliver_artifact(path=...)：workspace 文件校验与交付工具契约。"""

from __future__ import annotations

from pathlib import Path

import pytest
from muad_agent_core.tools import ToolRegistry
from muad_agent_runtime.application.attachments.tools import AttachmentToolSet, resolve_workspace_file
from muad_agent_tools.runtime.attachments import DELIVER_ARTIFACT_TOOL
from muad_agent_tools.shared.attachments import (
    ATTACHMENT_NOT_FOUND,
    ATTACHMENT_PATH_INVALID,
    AttachmentToolError,
)


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    for relative in ("outputs/call-1/report.pdf", "skill-drafts/my-skill/SKILL.md", "data/state.json"):
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("content", encoding="utf-8")
    return workspace


def test_resolves_shared_data_and_outputs_under_workspace(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    for relative in ("outputs/call-1/report.pdf", "data/state.json"):
        output = resolve_workspace_file(workspace, relative)
        assert output.relative_path == relative
        assert output.path.is_file()


@pytest.mark.parametrize(
    "path",
    [
        "skill-drafts/my-skill/SKILL.md",
        "draft-tests/00000000-0000-0000-0000-000000000001/data/state.json",
        ".draft-activity",
    ],
)
def test_rejects_protected_draft_entries(tmp_path: Path, path: str) -> None:
    workspace = _workspace(tmp_path)
    (workspace / ".draft-activity").write_text("", encoding="utf-8")
    draft = workspace / "draft-tests" / "00000000-0000-0000-0000-000000000001" / "data"
    draft.mkdir(parents=True)
    (draft / "state.json").write_text("secret", encoding="utf-8")
    with pytest.raises(AttachmentToolError) as caught:
        resolve_workspace_file(workspace, path)
    assert caught.value.code == ATTACHMENT_PATH_INVALID


def test_rejects_symlink_target_inside_protected_draft_entry(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    alias = workspace / "data" / "alias.md"
    alias.symlink_to(workspace / "skill-drafts" / "my-skill" / "SKILL.md")

    with pytest.raises(AttachmentToolError) as caught:
        resolve_workspace_file(workspace, "data/alias.md")
    assert caught.value.code == ATTACHMENT_PATH_INVALID


def test_raw_draft_prefix_is_rejected_even_if_symlink_points_to_data(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "skill-drafts").rename(workspace / "skill-drafts-real")
    (workspace / "skill-drafts").symlink_to(workspace / "data")
    with pytest.raises(AttachmentToolError) as caught:
        resolve_workspace_file(workspace, "skill-drafts/state.json")
    assert caught.value.code == ATTACHMENT_PATH_INVALID


@pytest.mark.parametrize("path", ["../outside.txt", "/etc/passwd", "..\\outside.txt", ""])
def test_rejects_paths_outside_the_agent_workspace(tmp_path: Path, path: str) -> None:
    workspace = _workspace(tmp_path)
    with pytest.raises(AttachmentToolError) as caught:
        resolve_workspace_file(workspace, path)
    assert caught.value.code == ATTACHMENT_PATH_INVALID


def test_rejects_symlink_escape_and_missing_file(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (workspace / "link.txt").symlink_to(outside)

    with pytest.raises(AttachmentToolError) as escaped:
        resolve_workspace_file(workspace, "link.txt")
    assert escaped.value.code == ATTACHMENT_PATH_INVALID

    with pytest.raises(AttachmentToolError) as missing:
        resolve_workspace_file(workspace, "nope.txt")
    assert missing.value.code == ATTACHMENT_NOT_FOUND


def test_deliver_artifact_accepts_either_artifact_id_or_path() -> None:
    registry = ToolRegistry()
    AttachmentToolSet(
        session_factory=lambda: None,  # type: ignore[arg-type]
        artifact_root="/tmp/artifacts",
        tenant_id="tenant-a",
    ).register(registry)

    schema = registry.get(DELIVER_ARTIFACT_TOOL).input_schema
    assert set(schema["properties"]) == {"artifact_id", "path", "allow_internal", "force"}
    assert "required" not in schema


def test_internal_symlink_alias_resolves_to_canonical_workspace_identity(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    canonical = workspace / "outputs/call-1/report.pdf"
    alias = workspace / "data/alias.txt"
    alias.symlink_to(canonical)

    via_alias = resolve_workspace_file(workspace, "data/alias.txt")
    via_dot = resolve_workspace_file(workspace, "outputs/./call-1/report.pdf")

    assert via_alias.relative_path == "outputs/call-1/report.pdf"
    assert via_dot.relative_path == "outputs/call-1/report.pdf"
    assert via_alias.checksum == via_dot.checksum
