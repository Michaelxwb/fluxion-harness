"""Shared attachment read/view tools, document extraction and text windows.

Both Runtime and Worker adapters supply only storage/ownership via a resolver; this module
owns tool definitions, extraction, pagination, cursors, archive projection and per-instance
text caching so the model-visible behavior cannot drift between hosts.
"""

from __future__ import annotations

import asyncio
import base64
import io
import threading
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any

from muad_agent_core.model import ImagePart, ModelMessage, ModelRole
from muad_agent_core.tools import (
    ToolCall,
    ToolCapability,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolRegistry,
    ToolResult,
)
from muad_contracts import is_archive_media_type
from muad_logging import get_logger

from .archive_reader import ArchiveReadError, render_archive_text

READ_ATTACHMENT_TOOL = "read_attachment"
VIEW_IMAGE_TOOL = "view_image"

MAX_READ_BYTES = 50 * 1024 * 1024
MAX_TEXT_CHARS = 20_000
MAX_TEXT_CACHE_ENTRIES = 4
#: Fixed process-level parsing concurrency bound; never a runtime setting.
MAX_DOCUMENT_PARSE_WORKERS = 2
#: Hard bound for one document parse wait; on timeout the worker pool is replaced so a
#: stuck parser thread cannot starve later document reads forever.
MAX_DOCUMENT_PARSE_SECONDS = 30.0

ATTACHMENT_NOT_FOUND = "ATTACHMENT_NOT_FOUND"
ATTACHMENT_TYPE_UNSUPPORTED = "ATTACHMENT_TYPE_UNSUPPORTED"
ATTACHMENT_EXTRACT_FAILED = "ATTACHMENT_EXTRACT_FAILED"
ATTACHMENT_TOO_LARGE = "ATTACHMENT_TOO_LARGE"
ATTACHMENT_WRITE_UNAVAILABLE = "ATTACHMENT_WRITE_UNAVAILABLE"
ATTACHMENT_OFFSET_INVALID = "ATTACHMENT_OFFSET_INVALID"
ATTACHMENT_LIMIT_INVALID = "ATTACHMENT_LIMIT_INVALID"
ATTACHMENT_QUERY_INVALID = "ATTACHMENT_QUERY_INVALID"
ATTACHMENT_SCOPE_INVALID = "ATTACHMENT_SCOPE_INVALID"
ATTACHMENT_PATH_INVALID = "ATTACHMENT_PATH_INVALID"
ATTACHMENT_DIRECTION_INVALID = "ATTACHMENT_DIRECTION_INVALID"

DEFAULT_OFFSET = 0
SKIP_CHUNK_CHARS = 64 * 1024
VIEW_PREFIX = "已重新附上图片（附件 ID "
READ_ATTACHMENT_DESCRIPTION = (
    "Preview one text segment by attachment id. For plain text including CSV continue with the "
    "returned cursor. For extracted documents including XLSX use the next character offset. "
    "Use only the continuation shown for the same file and stop at the end. A segment can split "
    "a record. Re-read omitted evidence before citing it. For images use view_image."
)
WORKSPACE_INPUT_HINT = (
    " For headers or a few opening rows use read_attachment. For examples with locations use "
    "search_attachment. Report only the visible range and never infer row counts from previews. "
    "For exact counts, all rows, comparison or conversion of eligible uploads, even small ones, "
    "prefer execute(target=workspace) with attachment_ids."
)
VIEW_IMAGE_DESCRIPTION = (
    "Attach a previously sent image to the conversation again so you can look at it. Use this "
    "when an earlier image is relevant but is no longer in front of you."
)

_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


class AttachmentToolError(ToolError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, retryable=None)


@dataclass(frozen=True, slots=True)
class TextCursor:
    """可续读的文本位置：文本 IO cookie + 已消费字符数。"""

    cookie: int
    chars: int


@dataclass(frozen=True, slots=True)
class ResolvedAttachment:
    """Host-resolved attachment metadata plus requested data.

    For plain text, ``data`` is the requested segment and cursor metadata is set.
    For images/documents, hosts may defer the full read through ``load_data``; the
    shared tool only calls it when it actually needs bytes (view_image or a parser
    cache miss), so cache hits and image guidance never re-read the file.
    """

    artifact_id: str
    media_type: str
    filename: str
    data: bytes
    total_chars: int | None = None
    next_cursor: TextCursor | None = None
    kind: str | None = None
    load_data: Callable[[], Awaitable[bytes]] | None = None


Resolver = Callable[[str, int, int, TextCursor | None], Awaitable[ResolvedAttachment]]


def encode_cursor(cursor: TextCursor) -> str:
    return f"v1:{cursor.cookie}:{cursor.chars}"


def decode_cursor(raw: str) -> TextCursor:
    try:
        version, cookie, chars = raw.split(":")
        if version != "v1":
            raise ValueError
        parsed = TextCursor(int(cookie), int(chars))
        if parsed.cookie < 0 or parsed.chars < 0:
            raise ValueError
        return parsed
    except (AttributeError, TypeError, ValueError) as exc:
        raise AttachmentToolError("COMMON_VALIDATION_ERROR", "cursor is invalid") from exc


def is_plain_text_media_type(media_type: str) -> bool:
    return media_type.startswith("text/") or media_type in {
        "application/json",
        "application/xml",
        "application/yaml",
    }


def validate_text_window(offset: int, limit: int) -> None:
    if offset < 0:
        raise AttachmentToolError(ATTACHMENT_OFFSET_INVALID, f"offset 不能为负：{offset}")
    if limit < 1 or limit > MAX_TEXT_CHARS:
        raise AttachmentToolError(
            ATTACHMENT_LIMIT_INVALID, f"limit 必须在 1..{MAX_TEXT_CHARS} 之间：{limit}"
        )


def slice_text(text: str, offset: int, limit: int) -> str:
    validate_text_window(offset, limit)
    return text[offset : offset + limit]


def segment_note(offset: int, limit: int, total: int, *, media_type: str) -> str:
    start = min(offset, total)
    end = min(offset + limit, total)
    note = f"（片段 {start}–{end} / 共 {total} 字符"
    if 0 < end - start < total:
        note += "；按字符分段，首尾的行或单元格可能不完整"
    if is_archive_media_type(media_type):
        note += "；范围和总长均指整个 ZIP 预览，含清单、分隔行和可读正文。成员正文长度以清单为准"
    elif media_type == _XLSX:
        note += (
            "；单个 Excel 单元格内可有换行、编号及首尾标记，"
            "只能据此描述文本段，不能认定为完整行或统计表格行数"
        )
    if end < total:
        note += f"；未完，继续读请用 offset={end}，本页请求 {limit} 字符，单次上限 {MAX_TEXT_CHARS}"
    else:
        note += "；已到末尾，无更多内容"
    return note + "）"


def read_text_segment(
    path: Path,
    offset: int,
    limit: int,
    cursor: TextCursor | None = None,
) -> tuple[bytes, int | None, TextCursor | None]:
    """按字符读取文本；cursor 续读时直接从上次的 IO cookie 开始，不重扫前文。"""
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        if cursor is not None:
            handle.seek(cursor.cookie)
            start = cursor.chars
        else:
            handle.seek(0)
            skipped = 0
            while skipped < offset:
                chunk = handle.read(min(offset - skipped, SKIP_CHUNK_CHARS))
                if not chunk:
                    break
                skipped += len(chunk)
            start = skipped
        segment = handle.read(limit)
        end = start + len(segment)
        # Capture the cookie before looking ahead so the next page starts at the unread character.
        if len(segment) == limit:
            cookie = handle.tell()
            if handle.read(1):
                return segment.encode("utf-8"), None, TextCursor(cookie, end)
        return segment.encode("utf-8"), end, None


def text_segment_result(
    label: str, data: bytes, offset: int, total: int | None, next_cursor: TextCursor | None,
    *, cursor: TextCursor | None, media_type: str | None = None,
) -> ToolResult:
    segment = data.decode("utf-8", errors="replace")
    start = cursor.chars if cursor else offset
    if total is not None:
        start = min(start, total)
    end = start + len(segment)
    note = f"[{label}] 字符 {start}..{end}"
    note += f" / 共 {total} 字符" if total is not None else " / 总字符数未知"
    if media_type == "text/csv":
        if cursor is None and offset == 0 and next_cursor is None and total == len(segment):
            # read_text_segment 已统一 CR、LF 和 CRLF。末尾换行不会额外产生空行。
            lines = segment.count("\n") + int(bool(segment) and not segment.endswith("\n"))
            note += f"；整份 CSV 共 {lines} 个物理行，包含可能的表头和引号内换行"
        else:
            note += "；本段无法确定整份 CSV 的物理行数"
        note += "；业务记录数须按 CSV 解析，不能按换行统计"
    if next_cursor is not None:
        note += "；未完，游标仅用于续读，不可用于推算总长"
        note += f"；继续读请用 cursor={encode_cursor(next_cursor)}"
    elif end == total:
        note += "；已到末尾，无更多内容"
    return ToolResult("\n".join([note, segment]) if segment else note)


def extract_document(data: bytes, media_type: str) -> str:
    """Extract text with real parsers only inside this function (lazy imports)."""
    if is_archive_media_type(media_type):
        try:
            return render_archive_text(data)
        except ArchiveReadError as exc:
            code = ATTACHMENT_TOO_LARGE if exc.kind == "TOO_LARGE" else ATTACHMENT_EXTRACT_FAILED
            raise AttachmentToolError(code, exc.message) from exc
    try:
        if media_type == "application/pdf":
            from pypdf import PdfReader

            return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
        if media_type == _DOCX:
            import docx

            return "\n".join(paragraph.text for paragraph in docx.Document(io.BytesIO(data)).paragraphs)
        if media_type == _XLSX:
            import openpyxl  # type: ignore[import-untyped]

            book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            lines: list[str] = []
            for sheet in book.worksheets:
                lines.append(f"[{sheet.title}]")
                for row in sheet.iter_rows(values_only=True):
                    lines.append("\t".join("" if cell is None else str(cell) for cell in row))
            return "\n".join(lines)
        if media_type == _PPTX:
            from pptx import Presentation

            return "\n".join(
                shape.text
                for slide in Presentation(io.BytesIO(data)).slides
                for shape in slide.shapes
                if hasattr(shape, "text")
            )
        if media_type.startswith("text/"):
            # Search offsets must use the same universal newlines as read_text_segment.
            with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace") as text:
                return text.read()
    except Exception as exc:  # parser exception types vary (corrupt/encrypted)
        raise AttachmentToolError(
            ATTACHMENT_EXTRACT_FAILED,
            "文档无法解析（可能已加密或损坏）。本次读取无法确定原始总量和处理进度。"
            "没有独立证据的总数、已检查数和未检查数均应报告未知，不能填零或据此判定为空表。",
        ) from exc
    raise AttachmentToolError(ATTACHMENT_TYPE_UNSUPPORTED, f"尚不支持的内容类型: {media_type}")


ParseObserver = Callable[[str, float, float], None]
_EXECUTOR_LOCK = threading.Lock()
_PARSE_EXECUTOR: ThreadPoolExecutor | None = None
_PARSE_STUCK_LOCK = threading.Lock()
_PARSE_STUCK = 0


def document_parse_executor() -> ThreadPoolExecutor:
    """Lazy process-level dedicated parser executor (never the default asyncio pool)."""
    global _PARSE_EXECUTOR
    with _EXECUTOR_LOCK:
        if _PARSE_EXECUTOR is None:
            _PARSE_EXECUTOR = ThreadPoolExecutor(
                max_workers=MAX_DOCUMENT_PARSE_WORKERS,
                thread_name_prefix="muad-doc-parse",
            )
        return _PARSE_EXECUTOR


def _parse_stuck_count() -> int:
    with _PARSE_STUCK_LOCK:
        return _PARSE_STUCK


_available = MAX_DOCUMENT_PARSE_WORKERS
_waiters: deque[Future[None]] = deque()


def _release_slot() -> None:
    global _available
    with _PARSE_STUCK_LOCK:
        if not _waiters:
            _available += 1
            return
        ticket = _waiters.popleft()
        ticket.set_result(None)


async def _acquire_slot() -> None:
    global _available
    with _PARSE_STUCK_LOCK:
        if _PARSE_STUCK >= MAX_DOCUMENT_PARSE_WORKERS:
            get_logger(__name__).error("document_parse_pool_exhausted stuck=%d", _PARSE_STUCK)
            raise AttachmentToolError(
                ATTACHMENT_EXTRACT_FAILED, "文档解析线程池暂不可用，请联系管理员检查未返回的解析线程"
            )
        if _available:
            _available -= 1
            return
        ticket: Future[None] = Future()
        _waiters.append(ticket)
    try:
        async with asyncio.timeout(MAX_DOCUMENT_PARSE_SECONDS):
            await asyncio.shield(asyncio.wrap_future(ticket))
    except BaseException:
        with _PARSE_STUCK_LOCK:
            granted = ticket.done()
            if not granted:
                _waiters.remove(ticket)
                ticket.cancel()
        if granted:
            _release_slot()
        raise


def _track_stuck(future: Future[str], observer: ParseObserver | None) -> None:
    global _PARSE_STUCK
    if future.cancel() or future.done():
        return
    with _PARSE_STUCK_LOCK:
        _PARSE_STUCK += 1
    if observer:
        observer("STUCK", float(_parse_stuck_count()), 0.0)

    def released(_completed: Future[str]) -> None:
        global _PARSE_STUCK
        with _PARSE_STUCK_LOCK:
            _PARSE_STUCK -= 1
        if observer:
            observer("STUCK", float(_parse_stuck_count()), 0.0)

    future.add_done_callback(released)


class AttachmentExtractor:
    """Per-instance bounded text cache + bounded dedicated parse executor."""

    def __init__(self, *, observer: ParseObserver | None = None) -> None:
        self._cache: OrderedDict[str, str] = OrderedDict()
        self._observer = observer

    def invalidate(self, artifact_id: object) -> None:
        self._cache.pop(str(artifact_id), None)

    def cached(self, artifact_id: object) -> str | None:
        return self._cache.get(str(artifact_id))

    async def extract(
        self,
        artifact_id: str,
        data: bytes | Callable[[], Awaitable[bytes]],
        media_type: str,
    ) -> str:
        key = str(artifact_id)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        queued_at = monotonic()
        if self._observer is not None:
            self._observer("STARTED", 0.0, 0.0)
        status = "FAILED"
        queue_ms = duration_ms = 0.0
        try:
            await _acquire_slot()
            queue_ms = (monotonic() - queued_at) * 1000
            text, duration_ms = await self._parse(data, media_type)
            status = "SUCCESS"
        except TimeoutError:
            raise AttachmentToolError(
                ATTACHMENT_EXTRACT_FAILED,
                f"文档解析超时（超过 {MAX_DOCUMENT_PARSE_SECONDS:g} 秒）",
            ) from None
        except asyncio.CancelledError:
            status = "CANCELLED"
            raise
        finally:
            if self._observer:
                self._observer(status, duration_ms, queue_ms)
        self._cache[key] = text
        self._cache.move_to_end(key)
        while len(self._cache) > MAX_TEXT_CACHE_ENTRIES:
            self._cache.popitem(last=False)
        return text

    async def _parse(
        self, data: bytes | Callable[[], Awaitable[bytes]], media_type: str
    ) -> tuple[str, float]:
        started = monotonic()
        try:
            payload = await data() if callable(data) else data
            if self._observer:
                self._observer("READ", (monotonic() - started) * 1000, 0.0)
            if len(payload) > MAX_READ_BYTES:
                raise AttachmentToolError(
                    ATTACHMENT_TOO_LARGE, f"附件超过可读取上限（{MAX_READ_BYTES} 字节）"
                )
            started = monotonic()
            future = document_parse_executor().submit(extract_document, payload, media_type)
        except BaseException:
            _release_slot()
            raise
        future.add_done_callback(lambda _: _release_slot())
        wrapped = asyncio.wrap_future(future)
        try:
            async with asyncio.timeout(MAX_DOCUMENT_PARSE_SECONDS):
                text = await asyncio.shield(wrapped)
        except (TimeoutError, asyncio.CancelledError):
            _track_stuck(future, self._observer)
            wrapped.cancel()
            raise
        return text, (monotonic() - started) * 1000


def require_int(arguments: Mapping[str, object], name: str, default: int, code: str) -> int:
    value = arguments.get(name, default)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise AttachmentToolError(code, f"{name} 必须是整数：{value!r}")


def _cursor_arg(arguments: Mapping[str, object]) -> TextCursor | None:
    raw = arguments.get("cursor")
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw:
        raise AttachmentToolError("COMMON_VALIDATION_ERROR", "cursor must be a non-empty string")
    return decode_cursor(raw)


def read_window(arguments: Mapping[str, object]) -> tuple[int, int, TextCursor | None]:
    offset = require_int(arguments, "offset", DEFAULT_OFFSET, ATTACHMENT_OFFSET_INVALID)
    limit = require_int(arguments, "limit", MAX_TEXT_CHARS, ATTACHMENT_LIMIT_INVALID)
    cursor = _cursor_arg(arguments)
    if cursor is not None and offset:
        raise AttachmentToolError(
            "COMMON_VALIDATION_ERROR", "offset and cursor cannot be used together"
        )
    return offset, limit, cursor


def _artifact_id(arguments: Mapping[str, Any]) -> str:
    value = arguments.get("artifact_id")
    if not isinstance(value, str) or not value.strip():
        raise AttachmentToolError("COMMON_VALIDATION_ERROR", "artifact_id must be a non-empty string")
    return value.strip()


def _is_image(row: ResolvedAttachment) -> bool:
    return row.kind == "IMAGE" or row.media_type.startswith("image/")


async def load_attachment_bytes(resolve_path: Callable[[], Path], size: int) -> bytes:
    if size > MAX_READ_BYTES:
        raise AttachmentToolError(ATTACHMENT_TOO_LARGE, f"附件超过可读取上限（{MAX_READ_BYTES} 字节）")
    try:
        return await asyncio.to_thread(lambda: resolve_path().read_bytes())
    except (OSError, ValueError) as exc:
        raise AttachmentToolError(ATTACHMENT_NOT_FOUND, "附件内容不可读") from exc


async def resolve_file_attachment(
    *, artifact_id: str, media_type: str, filename: str, kind: object, size: int,
    resolve_path: Callable[[], Path], offset: int, limit: int, cursor: TextCursor | None,
) -> ResolvedAttachment:
    """宿主先核对归属。路径解析与文件读取同线程执行，文档在缓存未命中且取得许可后读取。"""
    file_kind = kind if isinstance(kind, str) else None
    if not is_plain_text_media_type(media_type):
        return ResolvedAttachment(
            artifact_id, media_type, filename, b"", kind=file_kind,
            load_data=lambda: load_attachment_bytes(resolve_path, size),
        )
    if not 1 <= limit <= MAX_TEXT_CHARS or offset < 0:
        # view_image 与无效窗口只需元数据，由工具层统一返回对应错误。
        return ResolvedAttachment(artifact_id, media_type, filename, b"", kind=file_kind)
    display = filename or "(未命名)"
    if size > MAX_READ_BYTES:
        raise AttachmentToolError(
            ATTACHMENT_TOO_LARGE, f"{display}：附件超过可读取上限（{MAX_READ_BYTES} 字节）",
        )
    try:
        data, total, next_cursor = await asyncio.to_thread(
            lambda: read_text_segment(resolve_path(), offset, limit, cursor)
        )
    except (OSError, ValueError) as exc:
        raise AttachmentToolError(ATTACHMENT_NOT_FOUND, f"{display}：附件内容不可读") from exc
    return ResolvedAttachment(
        artifact_id, media_type, filename, data, total_chars=total, next_cursor=next_cursor, kind=file_kind,
    )


def _read_definition(handler: Any, *, workspace_inputs: bool) -> ToolDefinition:
    return ToolDefinition(
        name=READ_ATTACHMENT_TOOL,
        description=READ_ATTACHMENT_DESCRIPTION + (WORKSPACE_INPUT_HINT if workspace_inputs else ""),
        input_schema={
            "type": "object",
            "properties": {
                "artifact_id": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "cursor": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_TEXT_CHARS},
            },
            "required": ["artifact_id"],
            "additionalProperties": False,
        },
        effect=ToolEffect.READ,
        handler=handler,
        capabilities=frozenset({ToolCapability.ATTACHMENT_READ}),
        externalizable_result=False,
    )


def _view_definition(handler: Any) -> ToolDefinition:
    return ToolDefinition(
        name=VIEW_IMAGE_TOOL,
        description=VIEW_IMAGE_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {"artifact_id": {"type": "string"}},
            "required": ["artifact_id"],
            "additionalProperties": False,
        },
        effect=ToolEffect.READ,
        handler=handler,
        capabilities=frozenset({ToolCapability.ATTACHMENT_READ}),
    )


class AttachmentReadTools:
    def __init__(
        self,
        resolve: Resolver,
        *,
        extractor: AttachmentExtractor | None = None,
    ) -> None:
        self._resolve = resolve
        self.extractor = extractor or AttachmentExtractor()

    def register_read(self, registry: ToolRegistry, *, workspace_inputs: bool = False) -> None:
        registry.register(_read_definition(self.read_attachment, workspace_inputs=workspace_inputs))

    def register_view(self, registry: ToolRegistry) -> None:
        registry.register(_view_definition(self.view_image))

    def register(self, registry: ToolRegistry) -> None:
        self.register_read(registry)
        self.register_view(registry)

    async def read_attachment(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        artifact_id = _artifact_id(arguments)
        offset, limit, cursor = read_window(arguments)
        row = await self._resolve(artifact_id, offset, limit, cursor)
        filename = row.filename or "(未命名)"
        if _is_image(row):
            return ToolResult(
                f"这是图片附件 {row.artifact_id}（{filename}），不能当文本读；"
                f"如需查看请调用 {VIEW_IMAGE_TOOL}。"
            )
        if is_plain_text_media_type(row.media_type):
            try:
                validate_text_window(offset, limit)
            except AttachmentToolError as exc:
                raise AttachmentToolError(exc.code, f"{filename}：{exc.message}") from exc
            return text_segment_result(
                filename, row.data, offset, row.total_chars, row.next_cursor,
                cursor=cursor, media_type=row.media_type,
            )
        if cursor is not None:
            raise AttachmentToolError("COMMON_VALIDATION_ERROR", "cursor is only supported for plain text")
        try:
            validate_text_window(offset, limit)
        except AttachmentToolError as exc:
            raise AttachmentToolError(exc.code, f"{filename}：{exc.message}") from exc
        try:
            source: bytes | Callable[[], Awaitable[bytes]] = (
                row.load_data if row.load_data is not None and not row.data else row.data
            )
            text = await self.extractor.extract(row.artifact_id, source, row.media_type)
        except AttachmentToolError as exc:
            raise AttachmentToolError(exc.code, f"{filename}：{exc.message}") from exc
        segment = slice_text(text, offset, limit)
        lines = [f"[{filename}]"]
        if segment:
            lines.append(segment)
        lines.append(segment_note(offset, limit, len(text), media_type=row.media_type))
        return ToolResult("\n".join(lines))

    async def view_image(
        self, arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        artifact_id = _artifact_id(arguments)
        row = await self._resolve(artifact_id, 0, 0, None)
        if not row.media_type.startswith("image/") or (
            row.kind is not None and row.kind != "IMAGE"
        ):
            raise AttachmentToolError(
                ATTACHMENT_TYPE_UNSUPPORTED, f"附件 {row.artifact_id} 不是图片，无法重看"
            )
        display = row.filename or "(未命名)"
        data = row.data
        if not data and row.load_data is not None:
            try:
                data = await row.load_data()
            except AttachmentToolError as exc:
                raise AttachmentToolError(exc.code, f"{display}：{exc.message}") from exc
        if len(data) > MAX_READ_BYTES:
            raise AttachmentToolError(
                ATTACHMENT_TOO_LARGE,
                f"{display}：附件超过可读取上限（{MAX_READ_BYTES} 字节）",
            )
        return ToolResult(
            f"{VIEW_PREFIX}{row.artifact_id}）：{row.filename or '(未命名)'}",
            follow_ups=(
                ModelMessage(
                    role=ModelRole.USER,
                    content=(
                        f"[重看附件] {row.filename or row.artifact_id}",
                        ImagePart(
                            media_type=row.media_type,
                            data_base64=base64.b64encode(data).decode("ascii"),
                            artifact_id=row.artifact_id,
                        ),
                    ),
                ),
            ),
        )


__all__ = [
    "ATTACHMENT_DIRECTION_INVALID",
    "ATTACHMENT_EXTRACT_FAILED",
    "ATTACHMENT_LIMIT_INVALID",
    "ATTACHMENT_NOT_FOUND",
    "ATTACHMENT_OFFSET_INVALID",
    "ATTACHMENT_PATH_INVALID",
    "ATTACHMENT_QUERY_INVALID",
    "ATTACHMENT_SCOPE_INVALID",
    "ATTACHMENT_TOO_LARGE",
    "ATTACHMENT_TYPE_UNSUPPORTED",
    "ATTACHMENT_WRITE_UNAVAILABLE",
    "AttachmentExtractor",
    "AttachmentReadTools",
    "AttachmentToolError",
    "MAX_DOCUMENT_PARSE_SECONDS",
    "MAX_DOCUMENT_PARSE_WORKERS",
    "MAX_READ_BYTES",
    "MAX_TEXT_CACHE_ENTRIES",
    "MAX_TEXT_CHARS",
    "READ_ATTACHMENT_DESCRIPTION",
    "READ_ATTACHMENT_TOOL",
    "ResolvedAttachment",
    "TextCursor",
    "VIEW_IMAGE_DESCRIPTION",
    "VIEW_IMAGE_TOOL",
    "VIEW_PREFIX",
    "WORKSPACE_INPUT_HINT",
    "decode_cursor",
    "document_parse_executor",
    "encode_cursor",
    "extract_document",
    "is_plain_text_media_type",
    "load_attachment_bytes",
    "read_text_segment",
    "read_window",
    "require_int",
    "resolve_file_attachment",
    "segment_note",
    "slice_text",
    "text_segment_result",
    "validate_text_window",
]
