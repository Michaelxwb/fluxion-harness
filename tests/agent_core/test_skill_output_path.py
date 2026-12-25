"""SKILL_OUTPUT_DIR 根链安全与 Task 尝试隔离。"""

from __future__ import annotations

from pathlib import Path

import pytest
from muad_agent_core.skill import (
    SkillOutputPathError,
    collect_outputs,
)

pytestmark = pytest.mark.unit


def _workspace(tmp_path: Path) -> tuple[Path, Path]:
    workspace = tmp_path / "workspace"
    output = workspace / "outputs" / "exec-1"
    output.mkdir(parents=True)
    return workspace, output


def test_normal_output_path_is_registered(tmp_path: Path) -> None:
    workspace, output = _workspace(tmp_path)
    (output / "reports").mkdir()
    (output / "reports" / "a.txt").write_text("hello", encoding="utf-8")

    files = collect_outputs(output, workspace_root=workspace)

    assert [item.relative_path for item in files] == ["reports/a.txt"]
    assert files[0].path.read_text(encoding="utf-8") == "hello"


def test_output_root_symlink_is_rejected(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "outputs").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (workspace / "outputs" / "exec-1").symlink_to(outside, target_is_directory=True)

    with pytest.raises(SkillOutputPathError) as caught:
        collect_outputs(workspace / "outputs" / "exec-1", workspace_root=workspace)

    assert caught.value.code == "SKILL_OUTPUT_PATH_INVALID"


def test_task_output_directory_must_match_current_attempt(tmp_path: Path) -> None:
    workspace, output = _workspace(tmp_path)
    for attempt in (1, 2):
        directory = output / f"attempt-{attempt}"
        directory.mkdir()
        (directory / "report.txt").write_text(str(attempt), encoding="utf-8")

    [current] = collect_outputs(output / "attempt-2", workspace_root=workspace, task_attempt=2)
    assert current.relative_path == "report.txt"
    assert current.path.read_text(encoding="utf-8") == "2"
    with pytest.raises(SkillOutputPathError):
        collect_outputs(output / "attempt-1", workspace_root=workspace, task_attempt=2)


def test_output_shape_must_be_outputs_execution_id(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    wrong = workspace / "other" / "exec-1"
    wrong.mkdir(parents=True)

    with pytest.raises(SkillOutputPathError) as caught:
        collect_outputs(wrong, workspace_root=workspace)

    assert caught.value.code == "SKILL_OUTPUT_PATH_INVALID"


def test_child_symlink_is_skipped(tmp_path: Path) -> None:
    workspace, output = _workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (output / "escape").symlink_to(outside, target_is_directory=True)

    files = collect_outputs(output, workspace_root=workspace)

    assert files == ()


def test_stream_copy_into_output_dir_rejects_symlink_and_copies_bounded(tmp_path: Path) -> None:
    from muad_skill_sdk.path_safety import (
        UnsafePathError,
        copy_file_into_dir_no_follow,
    )

    source = tmp_path / "source.txt"
    source.write_bytes(b"streamed-content")
    destination = tmp_path / "dest"
    destination.mkdir()
    copy_file_into_dir_no_follow(destination, ("nested", "out.txt"), source)
    assert (destination / "nested" / "out.txt").read_bytes() == b"streamed-content"

    outside = tmp_path / "outside"
    outside.mkdir()
    (destination / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(UnsafePathError):
        copy_file_into_dir_no_follow(destination, ("link", "out.txt"), source)


def test_missing_output_directory_has_no_outputs(tmp_path: Path) -> None:
    workspace, output = _workspace(tmp_path)

    assert collect_outputs(output / "missing", workspace_root=workspace) == ()


def test_absolute_target_under_symlinked_root_is_accepted(tmp_path: Path) -> None:
    from muad_skill_sdk.path_safety import assert_no_symlink_chain

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    target = link / "sub"
    target.mkdir()

    assert assert_no_symlink_chain(link, target) == target


def test_absolute_target_outside_symlinked_root_is_rejected(tmp_path: Path) -> None:
    from muad_skill_sdk.path_safety import UnsafePathError, assert_no_symlink_chain

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(UnsafePathError):
        assert_no_symlink_chain(link, outside)
