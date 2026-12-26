"""Skill 内容窗口：固定安全上限、资源索引与行分页/字面量搜索。

这些上限是**一次进入模型上下文**的硬边界，不是 Skill 包大小限制（包大小仍由导入侧校验）。
Runtime / Worker / Console 共用本模块，避免三处各自定义阈值。
"""

from __future__ import annotations

import codecs
import io
from collections.abc import Iterable, Iterator
from pathlib import Path

MAX_INSTRUCTION_BYTES = 1024 * 1024
WARN_INSTRUCTION_BYTES = 64 * 1024
MAX_INLINE_SKILL_BYTES = 32 * 1024
MAX_RESOURCE_BYTES = 256 * 1024
RESOURCE_PAGE_LINES = 200
MAX_RESOURCE_PAGE_LINES = 2000
#: 单次读取进入模型上下文的字节上限。行数不等于体积：200 行代码可以是 80KB。
RESOURCE_PAGE_BYTES = 24 * 1024
MAX_RESOURCE_INDEX_ENTRIES = 200
RESOURCE_INDEX_PREVIEW_BYTES = 64 * 1024
#: 索引覆盖的包内目录；根级元数据（SKILL.md、manifest、运行标记）不进索引。
INDEX_DIRECTORIES = ("references", "assets", "scripts", "config")
#: 只给带预览的目录；scripts/config 只给 path/size/kind，避免把技能说明撑大。
PREVIEW_DIRECTORIES = ("references", "assets")
INDEX_KINDS = {
    "references": "reference",
    "assets": "asset",
    "scripts": "script",
    "config": "config",
}
MAX_SEARCH_HITS = 50
DEFAULT_SEARCH_HITS = 20
DEFAULT_CONTEXT_LINES = 2
MAX_CONTEXT_LINES = 10


class ResourceNotTextError(ValueError):
    """资源不是 UTF-8 文本，不能按正文读取/搜索。"""


class ResourceNotFoundError(ValueError):
    """资源不存在或越出 Skill 包根。"""


def resolve_resource(root: Path | str, relative: str) -> Path:
    base = Path(root).resolve()
    candidate = (base / relative).resolve()
    if candidate != base and base not in candidate.parents:
        raise ResourceNotFoundError(relative)
    if not candidate.is_file():
        raise ResourceNotFoundError(relative)
    return candidate


def read_text_prefix(path: Path, limit: int) -> tuple[str, bool]:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    truncated = len(data) > limit
    try:
        return data[:limit].decode("utf-8"), truncated
    except UnicodeDecodeError as exc:
        raise ResourceNotTextError(str(path)) from exc


def is_binary_bytes(data: bytes) -> bool:
    if b"\x00" in data:
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def resource_index(root: Path | str) -> tuple[list[dict[str, object]], bool]:
    """有界资源索引：覆盖 references/assets/scripts/config；只有前两者带预览。"""
    base = Path(root)
    entries: list[dict[str, object]] = []
    preview_budget = RESOURCE_INDEX_PREVIEW_BYTES
    truncated = False
    for directory in INDEX_DIRECTORIES:
        parent = base / directory
        if not parent.is_dir():
            continue
        for path in sorted(
            item for item in parent.rglob("*") if _is_indexable(base, item)
        ):
            if len(entries) >= MAX_RESOURCE_INDEX_ENTRIES:
                return entries, True
            relative = path.relative_to(base).as_posix()
            entry: dict[str, object] = {
                "path": relative,
                "size": path.stat().st_size,
                "kind": INDEX_KINDS.get(directory, "text"),
            }
            if directory in PREVIEW_DIRECTORIES:
                preview_budget, preview_truncated = _attach_preview(
                    entry, path, preview_budget
                )
                truncated = truncated or preview_truncated
            entries.append(entry)
    return entries, truncated


def _is_indexable(base: Path, path: Path) -> bool:
    if not path.is_file() or path.is_symlink() or path.suffix == ".pyc":
        return False
    parts = path.relative_to(base).parts
    return not any(part.startswith(".") or part == "__pycache__" for part in parts)


def _attach_preview(
    entry: dict[str, object], path: Path, budget: int
) -> tuple[int, bool]:
    """给文本参考/素材补 preview 与 headings；返回（剩余预算, 是否已截断）。"""
    try:
        with path.open("rb") as stream:
            head = stream.read(4096)
    except OSError:
        return budget, False
    if is_binary_bytes(head):
        entry["kind"] = "binary"
        return budget, False
    text = head.decode("utf-8", errors="replace")
    headings = [
        line.strip() for line in text.splitlines() if line.lstrip().startswith("#")
    ][:10]
    preview = " ".join(text.split())[:200]
    cost = len(preview.encode("utf-8")) + sum(
        len(item.encode("utf-8")) for item in headings
    )
    if budget < cost:
        return 0, True
    entry["headings"] = headings
    entry["preview"] = preview
    return budget - cost, False


def _line_page(
    lines: Iterable[tuple[str, int]],
    *,
    offset_line: int,
    limit_lines: int,
    byte_limit: int,
) -> tuple[str, int, bool, int]:
    if offset_line < 0 or limit_lines < 1:
        raise ValueError("offset_line must be >= 0 and limit_lines must be positive")
    selected: list[str] = []
    total = 0
    bytes_used = 0
    blocked = False
    for line, size in lines:
        total += 1
        if total <= offset_line:
            continue
        if len(selected) >= limit_lines or blocked:
            continue
        if bytes_used + size > byte_limit:
            blocked = True
            if selected:
                # 当前行无法完整放入本页：截断本页，保留它在下一页的起点。
                continue
            # 首行就超预算：仍返回这一行，否则 next_offset_line 不前进会形成空页死循环。
        selected.append(line)
        bytes_used += size
    next_offset = offset_line + len(selected)
    truncated = next_offset < total
    if not selected and offset_line >= total:
        return "", total, False, total
    return "".join(selected), next_offset, truncated, total


def _file_lines(path: Path) -> Iterator[tuple[str, int]]:
    with path.open("rb") as stream:
        for raw in stream:
            try:
                yield raw.decode("utf-8"), len(raw)
            except UnicodeDecodeError as exc:
                raise ResourceNotTextError(str(path)) from exc


def _text_lines(text: str) -> Iterator[tuple[str, int]]:
    for line in io.StringIO(text, newline=""):
        yield line, len(line.encode("utf-8"))


def line_page_text(
    text: str,
    *,
    offset_line: int,
    limit_lines: int,
    byte_limit: int = MAX_RESOURCE_BYTES,
) -> tuple[str, int, bool, int]:
    """纯文本版 `line_page`；返回 (content, next_offset_line, truncated, total_lines)。"""
    return _line_page(
        _text_lines(text),
        offset_line=offset_line,
        limit_lines=limit_lines,
        byte_limit=byte_limit,
    )


def line_page(
    path: Path,
    *,
    offset_line: int,
    limit_lines: int,
    byte_limit: int = MAX_RESOURCE_BYTES,
) -> tuple[str, int, bool, int]:
    """按行读取；返回 (content, next_offset_line, truncated, total_lines)。

    单行放不进剩余字节预算时，本页到此为止；不跳过该行继续取后面的行。
    `next_offset_line` 始终按**已消费（返回）的行数**推进，避免跨页丢失或重复。
    """
    return _line_page(
        _file_lines(path),
        offset_line=offset_line,
        limit_lines=limit_lines,
        byte_limit=byte_limit,
    )


def search_literal(
    path: Path,
    query: str,
    *,
    max_hits: int = DEFAULT_SEARCH_HITS,
    context_lines: int = DEFAULT_CONTEXT_LINES,
) -> tuple[list[dict[str, object]], bool]:
    if not query:
        raise ValueError("query must not be empty")
    if type(max_hits) is not int or not 1 <= max_hits <= MAX_SEARCH_HITS:
        raise ValueError(f"max_hits must be in 1..{MAX_SEARCH_HITS}")
    if type(context_lines) is not int or not 0 <= context_lines <= MAX_CONTEXT_LINES:
        raise ValueError(f"context_lines must be in 0..{MAX_CONTEXT_LINES}")
    needle = query.casefold()
    hits: list[dict[str, object]] = []
    truncated = False
    window_size = max(context_lines + 1, 2)
    window: list[str] = []
    context_after = 0
    with path.open("rb") as stream:
        decoder = codecs.getincrementaldecoder("utf-8")()
        for number, raw in enumerate(stream, start=1):
            try:
                line = decoder.decode(raw)
            except UnicodeDecodeError as exc:
                raise ResourceNotTextError(str(path)) from exc
            if truncated:
                # 仍须逐行解码，让尾部坏字节走同一错误路径。
                continue
            window.append(line)
            if context_after > 0:
                context_after -= 1
                if context_after == 0:
                    window.clear()
            if needle in line.casefold():
                if len(hits) >= max_hits:
                    truncated = True
                    continue
                before = window[-(context_lines + 1):-1]
                hits.append(
                    {
                        "line": number,
                        "text": line.rstrip("\r\n"),
                        "before": [item.rstrip("\r\n") for item in before],
                    }
                )
                context_after = context_lines
            if len(window) > window_size:
                window.pop(0)
    return hits, truncated


__all__ = [
    "DEFAULT_CONTEXT_LINES",
    "DEFAULT_SEARCH_HITS",
    "INDEX_DIRECTORIES",
    "INDEX_KINDS",
    "MAX_CONTEXT_LINES",
    "MAX_INLINE_SKILL_BYTES",
    "MAX_INSTRUCTION_BYTES",
    "MAX_RESOURCE_BYTES",
    "MAX_RESOURCE_INDEX_ENTRIES",
    "MAX_RESOURCE_PAGE_LINES",
    "MAX_SEARCH_HITS",
    "PREVIEW_DIRECTORIES",
    "RESOURCE_INDEX_PREVIEW_BYTES",
    "RESOURCE_PAGE_BYTES",
    "RESOURCE_PAGE_LINES",
    "ResourceNotFoundError",
    "ResourceNotTextError",
    "WARN_INSTRUCTION_BYTES",
    "is_binary_bytes",
    "line_page",
    "line_page_text",
    "read_text_prefix",
    "resolve_resource",
    "resource_index",
    "search_literal",
]
