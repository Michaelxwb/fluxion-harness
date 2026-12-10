"""TASK-011: bounded Skill instructions, resource index and line paging."""

from __future__ import annotations

from pathlib import Path

import pytest
from muad_skill_sdk.skill_package import SkillPackage
from muad_skill_sdk.skill_resources import (
    MAX_INSTRUCTION_BYTES,
    RESOURCE_PAGE_LINES,
    line_page,
    resource_index,
    search_literal,
)

pytestmark = pytest.mark.unit


def _package(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(
        "---\nname: demo\ndescription: demo skill\n---\n# Demo\n\nbody\n",
        encoding="utf-8",
    )
    return root


def test_skill_package_caps_oversized_instructions(tmp_path: Path) -> None:
    root = _package(tmp_path / "skill")
    (root / "SKILL.md").write_text(
        "---\nname: demo\ndescription: demo skill\n---\n# Demo\n\n"
        + "x" * (MAX_INSTRUCTION_BYTES + 1024),
        encoding="utf-8",
    )

    package = SkillPackage.load(root)

    assert package.instructions_truncated is True
    assert len(package.instructions.encode("utf-8")) <= MAX_INSTRUCTION_BYTES


def test_large_reference_is_indexed_and_paged_to_completion(tmp_path: Path) -> None:
    root = _package(tmp_path / "skill")
    reference = root / "references" / "big.txt"
    reference.parent.mkdir()
    lines = [f"line {index}\n" for index in range(1, 3001)]
    reference.write_text("".join(lines), encoding="utf-8")

    index, truncated = resource_index(root)
    assert truncated is False
    entry = next(item for item in index if item["path"] == "references/big.txt")
    assert entry["size"] > 0 and entry["kind"] == "reference"

    content = ""
    offset = 0
    while True:
        page, offset, more, total = line_page(
            reference, offset_line=offset, limit_lines=RESOURCE_PAGE_LINES
        )
        content += page
        assert total == 3000
        if not more:
            break
    assert content == "".join(lines)


def test_literal_search_finds_lines_and_binary_asset_has_no_preview(tmp_path: Path) -> None:
    root = _package(tmp_path / "skill")
    reference = root / "references" / "guide.md"
    reference.parent.mkdir()
    reference.write_text("alpha\nneedle here\nomega\n", encoding="utf-8")
    assets = root / "assets"
    assets.mkdir()
    (assets / "logo.png").write_bytes(b"\x89PNG\x00binary")

    hits, truncated = search_literal(reference, "needle")
    assert truncated is False
    assert hits == [
        {"line": 2, "text": "needle here", "before": ["alpha"]},
    ]
    index, _ = resource_index(root)
    binary = next(item for item in index if item["path"] == "assets/logo.png")
    assert "preview" not in binary and "headings" not in binary


def test_line_page_stops_before_an_overlong_line_without_skipping(tmp_path: Path) -> None:
    """放不进字节预算的行必须截断本页，不能让 C/D 被跳过或重复。"""
    path = tmp_path / "long-line.txt"
    path.write_bytes(b"A\n" + b"X" * 300_000 + b"\nC\nD\n")

    page, next_offset, truncated, total = line_page(
        path, offset_line=0, limit_lines=10, byte_limit=256
    )
    assert page == "A\n"
    assert next_offset == 1
    assert truncated is True
    assert total == 4

    page, next_offset, truncated, total = line_page(
        path, offset_line=1, limit_lines=10, byte_limit=256
    )
    assert page == ""
    assert next_offset == 1
    assert truncated is True
    assert total == 4


def test_resource_index_does_not_follow_file_symlinks(tmp_path: Path) -> None:
    root = _package(tmp_path / "skill")
    references = root / "references"
    references.mkdir()
    (references / "real.txt").write_text("real", encoding="utf-8")
    (references / "link.txt").symlink_to(references / "real.txt")

    index, _ = resource_index(root)

    assert [item["path"] for item in index] == ["references/real.txt"]
