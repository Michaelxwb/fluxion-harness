"""Chat ZIP tool contract and bounded in-memory preparation."""

from __future__ import annotations

import io
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from muad_agent_core.tools import (
    ToolCapability,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolHandler,
    static_write_targets,
)
from muad_contracts.platform_settings import ArtifactSettings

from ..shared.member_paths import MemberPathError, normalize_member_path

CREATE_ARCHIVE_TOOL = "create_archive"


def create_archive_definition(handler: ToolHandler, *, max_files: int) -> ToolDefinition:
    return ToolDefinition(
        name=CREATE_ARCHIVE_TOOL,
        description=(
            "Create a real ZIP file from explicitly supplied relative paths and UTF-8 text "
            "contents, preserving directories. Use this to package generated Skill files. "
            "Only supplied files are included. Returns an artifact_id; call deliver_artifact "
            "to send it to the user. This does not import or validate a Skill. "
            "Existing artifact references and binary input are not supported."
        ),
        input_schema={
            "type": "object",
            "required": ["filename", "files"],
            "additionalProperties": False,
            "properties": {
                "filename": {"type": "string"},
                "files": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": max_files,
                    "items": {
                        "type": "object",
                        "required": ["path", "content"],
                        "additionalProperties": False,
                        "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    },
                },
            },
        },
        effect=ToolEffect.WRITE,
        write_targets=static_write_targets("archive"),
        handler=handler,
        capabilities=frozenset({ToolCapability.ATTACHMENT_WRITE}),
    )


#: `_utf8_capped` 的分块大小（按**字符**计）
_ENCODE_CHUNK_CHARS = 64 * 1024


class ArchiveToolError(ToolError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, retryable=None)


@dataclass(frozen=True)
class ArchiveFile:
    path: str
    data: bytes


def _utf8(value: str) -> bytes:
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ArchiveToolError("ARCHIVE_CONTENT_INVALID", "文件内容和路径必须是有效 UTF-8 文本") from exc


def _utf8_capped(content: str, limit: int) -> bytes:
    """编码为 UTF-8，**一旦超过 limit 就失败**，不物化整个字节对象。

    只按字符数预检是不够的：CJK / 非 BMP 文本编码后可达字符数的 3–4×，一段接近上限的
    50 MiB 字符会先被编码成 ~200 MiB 的字节对象**再**被拒——纯放大，而且这段编码跑在
    `asyncio.to_thread` 的线程里，照样吃 worker 的内存。分块编码（按**字符**切，切片永远
    落在码位边界）把峰值压到 `limit` + 一个块（2026-10-03 review）。
    """
    if len(content) > limit:  # 快路径：字节数恒 ≥ 字符数，字符数已超则必然超
        raise ArchiveToolError("ARCHIVE_TOO_LARGE", "单个文件超过 ZIP 打包上限")
    chunks: list[bytes] = []
    size = 0
    for start in range(0, len(content), _ENCODE_CHUNK_CHARS):
        chunk = _utf8(content[start : start + _ENCODE_CHUNK_CHARS])
        size += len(chunk)
        if size > limit:
            raise ArchiveToolError("ARCHIVE_TOO_LARGE", "单个文件超过 ZIP 打包上限")
        chunks.append(chunk)
    return b"".join(chunks)


def validate_member_path(value: object) -> str:
    """校验并**规范化**成员路径，返回最终写进 ZIP 的名字。

    规则与读取侧共用 `member_paths.normalize_member_path`（NFC、拒绝绝对路径/`..`/反斜杠/
    控制与格式字符/纯空白段/超长）；这里只把它的异常翻成打包工具的错误码，消息保持原样。
    """
    try:
        return normalize_member_path(value)
    except MemberPathError as exc:
        raise ArchiveToolError("ARCHIVE_PATH_INVALID", str(exc)) from exc


def archive_filename(value: object) -> str:
    name = validate_member_path(value)
    if "/" in name or not name.lower().endswith(".zip") or name.lower() == ".zip":
        raise ArchiveToolError("ARCHIVE_FILENAME_INVALID", "filename 必须是 ZIP 文件名，不能包含目录")
    return name


def archive_arguments(arguments: Mapping[str, object]) -> tuple[str, object]:
    if set(arguments) != {"filename", "files"}:
        raise ArchiveToolError("ARCHIVE_ARGUMENTS_INVALID", "必须且仅提供 filename 和 files")
    return archive_filename(arguments["filename"]), arguments["files"]


def archive_files(
    value: object, *, max_bytes: int, max_files: int | None = None,
) -> tuple[ArchiveFile, ...]:
    #: 文件数上限来自本次 Run 冻结的 `artifact.max_archive_files`；缺失时取 contracts schema 默认
    #: （单一来源，不在此复制一份常量）。
    limit = max_files if max_files is not None else ArtifactSettings().max_archive_files
    if not isinstance(value, list) or not 1 <= len(value) <= limit:
        raise ArchiveToolError("ARCHIVE_FILES_INVALID", f"files 必须包含 1..{limit} 个文本文件")
    files: list[ArchiveFile] = []
    names: set[str] = set()
    folded: set[str] = set()
    directories: set[str] = set()
    total = 0
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"path", "content"}:
            raise ArchiveToolError("ARCHIVE_FILES_INVALID", "每个文件仅接受 path 和 content")
        path = validate_member_path(item["path"])
        parents = {str(parent) for parent in PurePosixPath(path).parents if str(parent) != "."}
        if path in names or path in directories or names & parents:
            raise ArchiveToolError("ARCHIVE_PATH_CONFLICT", "文件路径重复或存在文件与目录冲突")
        # **大小写冲突单独拒**：`A.txt` 与 `a.txt` 在 macOS/Windows 上是**同一个文件**，
        # 解压时后者静默覆盖前者——那不是"严格与否"，是**丢文件**。在创建时报错，
        # 作者改个名字即可；等用户在 Windows 上解压才发现，代价高得多。
        if path.casefold() in folded:
            raise ArchiveToolError(
                "ARCHIVE_PATH_CONFLICT",
                f"文件路径大小写冲突（在大小写不敏感的文件系统上会互相覆盖）：{path}",
            )
        content = item["content"]
        if not isinstance(content, str):
            raise ArchiveToolError("ARCHIVE_CONTENT_INVALID", "content 必须是文本字符串")
        # 单项按**编码后的字节数**判，再累加；按字符数判会让 CJK 串带着 3–4× 的字节对象
        # 走到这里才被拒（见 `_utf8_capped`）
        data = _utf8_capped(content, max_bytes)
        total += len(data)
        if total > max_bytes:
            raise ArchiveToolError("ARCHIVE_TOO_LARGE", "文件总大小超过 ZIP 打包上限")
        files.append(ArchiveFile(path, data))
        names.add(path)
        folded.add(path.casefold())
        directories.update(parents)
    return tuple(files)


def build_archive(files: tuple[ArchiveFile, ...], *, max_bytes: int) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in files:
            archive.writestr(item.path, item.data)
    data = buffer.getvalue()
    if len(data) > max_bytes:
        raise ArchiveToolError("ARCHIVE_TOO_LARGE", "生成的 ZIP 文件超过上限")
    return data


def prepare_archive(
    raw: object, *, max_files: int | None = None, max_bytes: int,
) -> tuple[tuple[ArchiveFile, ...], bytes]:
    """Use the host's output limit both before and after ZIP compression."""
    files = archive_files(raw, max_files=max_files, max_bytes=max_bytes)
    return files, build_archive(files, max_bytes=max_bytes)
