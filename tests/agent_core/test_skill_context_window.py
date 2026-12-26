"""TASK-011: bounded Skill instructions, resource index and line paging."""

from __future__ import annotations

from pathlib import Path

import pytest
from muad_skill_sdk.skill_package import SkillPackage
from muad_skill_sdk.skill_resources import (
    MAX_CONTEXT_LINES,
    MAX_INSTRUCTION_BYTES,
    MAX_SEARCH_HITS,
    RESOURCE_PAGE_LINES,
    line_page,
    line_page_text,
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


def test_line_page_returns_an_overlong_first_line_instead_of_stalling(
    tmp_path: Path,
) -> None:
    """放不进字节预算的行必须截断本页；但首行超限时仍要返回它，否则页码不前进。"""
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
    assert page == "X" * 300_000 + "\n"
    assert next_offset == 2
    assert truncated is True
    assert total == 4

    page, next_offset, truncated, total = line_page(
        path, offset_line=2, limit_lines=10, byte_limit=256
    )
    assert page == "C\nD\n"
    assert next_offset == 4
    assert truncated is False
    assert total == 4


def test_line_page_text_matches_file_paging_and_boundary_semantics(
    tmp_path: Path,
) -> None:
    lines = [f"line-{index}\n" for index in range(1, 501)]
    text = "".join(lines)
    path = tmp_path / "text.txt"
    path.write_text(text, encoding="utf-8")

    paged = ""
    text_offset = 0
    while True:
        page, next_offset, truncated, total = line_page_text(
            text, offset_line=text_offset, limit_lines=200, byte_limit=24 * 1024
        )
        file_page, file_offset, file_truncated, file_total = line_page(
            path, offset_line=text_offset, limit_lines=200, byte_limit=24 * 1024
        )
        assert (page, next_offset, truncated, total) == (
            file_page,
            file_offset,
            file_truncated,
            file_total,
        )
        paged += page
        text_offset = next_offset
        if not truncated:
            break
    assert paged == text
    assert total == 500

    empty, next_offset, more, total = line_page_text(
        text, offset_line=500, limit_lines=200, byte_limit=24 * 1024
    )
    assert empty == "" and more is False and total == 500
    assert next_offset == 500

    with pytest.raises(ValueError):
        line_page_text(text, offset_line=-1, limit_lines=10, byte_limit=100)
    with pytest.raises(ValueError):
        line_page_text(text, offset_line=0, limit_lines=0, byte_limit=100)


def test_resource_index_covers_scripts_and_config_but_not_root_metadata(
    tmp_path: Path,
) -> None:
    """脚本与配置必须可见（否则模型只能猜路径），根级运行标记不进索引。"""
    root = _package(tmp_path / "skill")
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "fetch.py").write_text("print('x')\n" * 500, encoding="utf-8")
    config = root / "config"
    config.mkdir()
    (config / "api.json").write_text('{"base": "http://x"}', encoding="utf-8")
    (root / "READY").write_text("runtime marker", encoding="utf-8")

    index, truncated = resource_index(root)

    by_path = {item["path"]: item for item in index}
    assert truncated is False
    assert by_path["scripts/fetch.py"]["kind"] == "script"
    assert by_path["scripts/fetch.py"]["size"] > 0
    assert "preview" not in by_path["scripts/fetch.py"]
    assert by_path["config/api.json"]["kind"] == "config"
    assert "READY" not in by_path


def test_resource_index_does_not_follow_file_symlinks(tmp_path: Path) -> None:
    root = _package(tmp_path / "skill")
    references = root / "references"
    references.mkdir()
    (references / "real.txt").write_text("real", encoding="utf-8")
    (references / "link.txt").symlink_to(references / "real.txt")

    index, _ = resource_index(root)

    assert [item["path"] for item in index] == ["references/real.txt"]


@pytest.mark.parametrize("extra", [False, True])
def test_literal_search_requires_an_extra_match_to_truncate(tmp_path: Path, extra: bool) -> None:
    path = tmp_path / "notes.md"
    text = "开头\r\nStraße.a\r\nSTRASSE.A\r\nstrasseXa\r\n"
    path.write_bytes((text + ("straße.a" if extra else "")).encode())
    hits, truncated = search_literal(path, "strasse.a", max_hits=2, context_lines=2)
    assert hits == [
        {"line": 2, "text": "Straße.a", "before": ["开头"]},
        {"line": 3, "text": "STRASSE.A", "before": ["开头", "Straße.a"]},
    ]
    assert truncated is extra


@pytest.mark.parametrize("value", [True, False, 1.0, 1.5, "1", None])
@pytest.mark.parametrize("parameter", ["max_hits", "context_lines"])
def test_literal_search_rejects_non_integer_limits_before_open(
    tmp_path: Path, parameter: str, value: object,
) -> None:
    with pytest.raises(ValueError, match=parameter):
        search_literal(tmp_path / "missing", "hit", **{parameter: value})


@pytest.mark.parametrize(
    ("parameter", "value"),
    [
        ("max_hits", 0),
        ("max_hits", MAX_SEARCH_HITS + 1),
        ("context_lines", -1),
        ("context_lines", MAX_CONTEXT_LINES + 1),
    ],
)
def test_literal_search_rejects_out_of_range_limits(
    tmp_path: Path, parameter: str, value: int,
) -> None:
    with pytest.raises(ValueError, match=parameter):
        search_literal(tmp_path / "missing", "hit", **{parameter: value})


@pytest.mark.parametrize(("limit", "context"), [(1, 0), (MAX_SEARCH_HITS, MAX_CONTEXT_LINES)])
def test_literal_search_accepts_integer_boundaries(tmp_path: Path, limit: int, context: int) -> None:
    path = tmp_path / "hits.txt"
    path.write_text("context\n" * context + "hit\n" * (limit + 1), encoding="utf-8")
    hits, truncated = search_literal(path, "hit", max_hits=limit, context_lines=context)
    assert truncated and len(hits) == limit
    assert hits[0]["before"] == ["context"] * context


def test_literal_search_still_decodes_after_truncation(tmp_path: Path) -> None:
    from muad_skill_sdk.skill_resources import ResourceNotTextError

    path = tmp_path / "bad.txt"
    path.write_bytes(b"hit\nhit\n" + b"tail\n" * 2000 + b"\xff")
    with pytest.raises(ResourceNotTextError) as caught:
        search_literal(path, "hit", max_hits=1)
    assert isinstance(caught.value.__cause__, UnicodeDecodeError)
    with pytest.raises(FileNotFoundError):
        search_literal(tmp_path / "missing", "hit")
