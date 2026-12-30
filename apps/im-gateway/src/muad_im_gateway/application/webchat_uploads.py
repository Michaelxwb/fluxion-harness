"""Webchat 流式上传与动态限额（design §3.4 API-10、§3.7 配置契约；TASK-054）。

职责与边界：

- **流式落共享字节**：`multipart/form-data` 的部件体按入站块读入并写入**共享** artifact store
  （暂存键 `webchat/staging/<uuid>`，只由系统生成），不整包驻留内存；临时文件 + `os.link`
  原子发布（目标已存在即冲突、绝不覆盖），与入站附件落盘同一不可变契约。
- **动态限额**：`webchat.upload_max_bytes` / `upload_max_per_message` 只来自平台设置快照
  （Console 权威、唯一来源），并以启动硬预算 `chat_upload_hard_max_bytes` 作为解析上界——
  设置超预算**显式失败**，不静默取小值掩盖配置冲突（§3.7）。
- **门控复用既有词表**：MIME 白名单与 `ATTACHMENT_TYPE_NOT_ALLOWED` / `ATTACHMENT_COUNT_EXCEEDED`
  / `ATTACHMENT_TOO_LARGE` 与入站附件门控同源；超限在**写入途中**中止（拒绝发生在昂贵处理
  之前），半成品与临时文件立即清理。
- **登记转 Owner**：字节写好后才经受信端口（`POST /internal/webchat/uploads`，TASK-058）登记
  权威元信息；响应只回 `upload_id` 与元信息（不伪造 artifact_id、不回存储键），网关不持库。
- **发布与登记**：只有明确拒绝才回收本次发布。回执未知时保留两个硬链接，交给 Runtime
  在登记锁和宽限期保护下核查。
- **请求形状**：一次请求只登记**一个** `file` 部件（响应契约是单个 `WebchatUpload`，前端按文件
  逐个上传）；单请求文件部件数仍受 `upload_max_per_message` 上界约束。文件名只作元信息，
  绝不参与路径拼接。
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO, Literal, Protocol

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_artifact_store import NfsArtifactStore
from muad_artifact_store.immutable import STREAM_CHUNK_BYTES
from muad_artifact_store.webchat_staging import (
    STAGING_KEY_PREFIX,
    WRITING,
    UploadPublication,
    lock_pending,
    run_staging_io,
)
from muad_contracts import ALLOWED_ATTACHMENT_MEDIA_TYPES
from muad_contracts.channel import AttachmentKind
from muad_contracts.platform_settings import PlatformSettingsClient, PlatformSettingsSnapshot
from muad_contracts.webchat import WebchatUpload, WebchatUploadRegistration
from muad_logging import get_logger
from pydantic import ValidationError

from .chat_principal import ChatIdentity
from .inbound_attachments import kind_for
from .platform_settings import resolve_platform_settings
from .webchat_core import WEBCHAT_CHANNEL, ChatSurface
from .webchat_service import WebchatEntrySource, resolve_authorized_entry

logger = get_logger(__name__)
type _Disposition = Literal["discard", "keep", "confirm"]

#: 上传部件的字段名（前端 `WEBCHAT_UPLOAD_FIELD` 同源）：请求里只有这一个文件部件。
UPLOAD_FIELD_NAME = "file"
#: 只接纳 Owner 在插入前明确返回的拒绝。冲突、传输失败和回执损坏都不能证明未登记。
_REGISTRATION_REFUSED = frozenset({
    ErrorCode.FORBIDDEN, ErrorCode.COMMON_NOT_FOUND, ErrorCode.COMMON_VALIDATION_ERROR,
    ErrorCode.ATTACHMENT_TOO_LARGE,
})
#: 部件头块与传输前言的有界上限（缓冲上界 = 单个入站块 + 分隔符长度）。
MAX_HEADER_BYTES = 8 * 1024
#: boundary 长度上限（RFC 7578 的 boundary ≤ 70；这里给应用一个明确边界）。
MAX_BOUNDARY_LENGTH = 200
#: 文件名长度上限（与 Runtime 登记校验同值）。
MAX_FILENAME_LENGTH = 255

_HEADER_LINE_PATTERN = re.compile(r"^([A-Za-z0-9-]+):[ \t]*(.*)$")


@dataclass(frozen=True, slots=True)
class WebchatUploadLimits:
    """上传门控：字节上限与单请求文件部件数（都来自平台设置，Console 权威）。"""

    max_bytes: int
    max_per_request: int

    def __post_init__(self) -> None:
        if self.max_bytes <= 0 or self.max_per_request <= 0:
            raise ValueError("webchat upload limits must be positive")


def resolve_upload_limits(
    snapshot: PlatformSettingsSnapshot, *, hard_max_bytes: int
) -> WebchatUploadLimits:
    """平台设置快照 → 上传门控；设置超启动硬预算显式失败（不静默取小值，§3.7）。"""
    if isinstance(hard_max_bytes, bool) or hard_max_bytes <= 0:
        raise ValueError("hard_max_bytes must be a positive integer")
    webchat = resolve_platform_settings(
        snapshot, chat_upload_hard_max_bytes=hard_max_bytes
    ).webchat
    return WebchatUploadLimits(
        max_bytes=webchat.upload_max_bytes, max_per_request=webchat.upload_max_per_message
    )


class WebchatUploadOwnerPort(Protocol):
    """登记接口要的 Owner 能力（Runtime 是唯一实现；结构替身只需实现同一动词面）。"""

    async def register_upload(
        self, registration: WebchatUploadRegistration, *, tenant_id: str
    ) -> dict[str, Any]: ...


class WebchatUploadService:
    """API-10 应用服务：入口授权 → 动态限额 → 流式落共享字节 → 转 Owner 登记。"""

    def __init__(
        self,
        *,
        runtime: WebchatUploadOwnerPort,
        entries: WebchatEntrySource,
        settings: PlatformSettingsClient,
        store: NfsArtifactStore,
        tenant_id: str,
        hard_max_bytes: int,
        surface: ChatSurface | None = None,
    ) -> None:
        if isinstance(hard_max_bytes, bool) or hard_max_bytes <= 0:
            raise ValueError("hard_max_bytes must be a positive integer")
        self._runtime = runtime
        self._entries = entries
        self._settings = settings
        self._store = store
        self._tenant_id = tenant_id
        self._hard_max_bytes = hard_max_bytes
        # 上传归属与**本次发送入口**一致：入口解析按当前 surface 的通道过滤，不写死 WEBCHAT。
        self._surface = surface or ChatSurface(channel=WEBCHAT_CHANNEL)

    async def upload(
        self,
        identity: ChatIdentity,
        entry_id: uuid.UUID,
        *,
        stream: AsyncIterator[bytes],
        content_type: str | None,
    ) -> WebchatUpload:
        """流式接收一个上传：字节落共享存储后经受信端口登记，返回权威元信息。"""
        ref = resolve_authorized_entry(
            self._entries, identity, entry_id, channel=self._surface.channel
        )
        limits = await self._limits()
        reader = _MultipartReader(stream, _boundary_of(content_type))
        user_id = identity.principal.platform_user_id
        sink = _StagingSink(
            store=self._store, staging_key=_staging_key(), max_bytes=limits.max_bytes,
            tenant_id=self._tenant_id, user_id=user_id, entry_id=ref.entry_id,
        )
        disposition: _Disposition = "discard"
        try:
            staged = await _stage_single_part(reader, sink, limits)
            registration = WebchatUploadRegistration(
                user_id=user_id, agent_id=ref.agent_id, entry_id=ref.entry_id,
                storage_key=staged.staging_key, kind=staged.kind, media_type=staged.media_type,
                checksum=staged.checksum, filename=staged.filename, size=staged.size,
            )
            await sink.publish()
            disposition = "keep"
            try:
                data = await self._runtime.register_upload(registration, tenant_id=self._tenant_id)
            except AppError as exc:
                if exc.code in _REGISTRATION_REFUSED:
                    disposition = "discard"
                raise
            view = _upload_view(data, staged)
            disposition = "confirm"
            return view
        finally:
            await sink.finish(disposition)

    async def _limits(self) -> WebchatUploadLimits:
        """动态限额唯一来源：平台设置快照 + 启动硬预算上界（设置源损坏即显式失败）。"""
        snapshot = await self._settings.fetch_snapshot(tenant_id=self._tenant_id)
        return resolve_upload_limits(snapshot, hard_max_bytes=self._hard_max_bytes)


@dataclass(frozen=True, slots=True)
class _StagedPart:
    """一个文件部件的权威元信息（字节已完整落盘后才有值）。"""

    staging_key: str
    kind: AttachmentKind
    media_type: str
    filename: str | None
    size: int
    checksum: str


async def _stage_single_part(
    reader: _MultipartReader, sink: _StagingSink, limits: WebchatUploadLimits
) -> _StagedPart:
    """扫描部件：只接受一个 `file` 部件；MIME/数量门控都在写字节之前判定。"""
    await reader.start()
    file_parts = 0
    staged: _StagedPart | None = None
    while True:
        headers = await reader.read_headers()
        disposition = _parse_disposition(headers.get("content-disposition"))
        is_file = disposition.name == UPLOAD_FIELD_NAME and disposition.filename is not None
        if is_file:
            file_parts += 1
            if file_parts > limits.max_per_request:
                raise AppError(
                    ErrorCode.ATTACHMENT_COUNT_EXCEEDED,
                    message_args={"limit": limits.max_per_request},
                )
            if file_parts > 1:
                # 响应契约是单个 WebchatUpload：一次请求只登记一个上传。
                raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
            media_type = _allowed_media_type(headers.get("content-type"))
            finished = await reader.stream_part_body(sink)
            if sink.size == 0:
                # 空文件在登记端口也是非法元信息：在这里就拒，不花一次登记往返。
                raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
            staged = _StagedPart(
                staging_key=sink.staging_key,
                kind=kind_for(media_type),
                media_type=media_type,
                filename=_safe_filename(_decode_header_value(disposition.filename or "")),
                size=sink.size,
                checksum=sink.checksum,
            )
        else:
            finished = await reader.stream_part_body()
        if finished:
            break
    if staged is None:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    return staged


async def _volume_io(operation: Callable[[], None]) -> None:
    try:
        await run_staging_io(operation)
    except FileExistsError as exc:
        raise AppError(ErrorCode.COMMON_CONFLICT) from exc
    except (OSError, ValueError) as exc:
        logger.warning("webchat_upload_io_failed errno=%s", getattr(exc, "errno", None))
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc


class _StagingSink:
    """为当前文件合并小片段，满一个块再顺序写入，写全并成功关闭后才能发布。"""

    def __init__(
        self, *, store: NfsArtifactStore, staging_key: str, max_bytes: int,
        tenant_id: str, user_id: uuid.UUID, entry_id: uuid.UUID,
    ) -> None:
        self.staging_key = staging_key
        self._publication = UploadPublication(store, tenant_id, staging_key)
        self._user_id, self._entry_id = user_id, entry_id
        self._max_bytes = max_bytes
        self._digest = hashlib.sha256()
        self._size = 0
        self._handle: BinaryIO | None = None
        self._guard: BinaryIO | None = None
        self._tmp: Path | None = None
        self._owned: os.stat_result | None = None
        self._published = False

    @property
    def size(self) -> int:
        return self._size

    @property
    def checksum(self) -> str:
        return f"sha256:{self._digest.hexdigest()}"

    def check_size(self, available: int) -> None:
        if self._size + available > self._max_bytes:
            raise AppError(
                ErrorCode.ATTACHMENT_TOO_LARGE, message_args={"limit": self._max_bytes}
            )

    async def write(self, chunk: memoryview, *, final: bool) -> None:
        await _volume_io(partial(self._write_block, chunk, final))

    def _write_block(self, chunk: memoryview, final: bool) -> None:
        if self._handle is None:
            self._publication.create_directory()
            self._tmp = self._publication.directory / WRITING
            self._handle = self._tmp.open("xb")
            self._owned = os.fstat(self._handle.fileno())
            self._guard = lock_pending(self._tmp, self._owned)
        if self._handle.write(chunk) != len(chunk):
            raise OSError(errno.EIO, "short webchat upload write")
        self._digest.update(chunk)
        self._size += len(chunk)
        if final:
            self._close()

    def _close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None or self._tmp is None:
            raise ValueError("missing upload bytes")
        handle.close()

    def _link(self) -> None:
        if self._tmp is None or self._owned is None:
            raise ValueError("missing upload marker")
        current = self._tmp.lstat()
        if current.st_size != self.size or not os.path.samestat(self._owned, current):
            raise ValueError("webchat upload changed before publication")
        marker = self._publication.marker(self._user_id, self._entry_id, self.checksum)
        self._tmp = self._tmp.rename(marker)
        os.link(marker, self._publication.target, follow_symlinks=False)
        self._published = True

    async def publish(self) -> None:
        if self._handle is not None:
            await _volume_io(self._close)
        await _volume_io(self._link)

    async def finish(self, disposition: _Disposition) -> None:
        if self._tmp is not None:
            await _volume_io(partial(self._finish, disposition))

    def _finish(self, disposition: _Disposition) -> None:
        try:
            if disposition != "keep":
                self._cleanup(remove_target=disposition == "discard")
        finally:
            if self._guard is not None:
                try:
                    self._guard.close()
                except OSError as exc:
                    logger.warning("webchat_upload_unlock_failed errno=%s", exc.errno)

    def _cleanup(self, *, remove_target: bool) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                handle.close()
            except OSError as exc:
                logger.warning("webchat_upload_close_failed errno=%s", exc.errno)
        marker = self._tmp
        if marker is None:
            return
        try:
            if self._owned is not None:
                if not os.path.samestat(self._owned, marker.lstat()):
                    raise ValueError("webchat upload marker replaced")
                if remove_target and self._published:
                    self._publication.linked_stat(marker)
                    self._publication.target.unlink()
                marker.unlink()
            marker.parent.rmdir()
        except (OSError, ValueError) as exc:
            logger.warning("webchat_upload_cleanup_failed error_type=%s", type(exc).__name__)


class _MultipartReader:
    """`multipart/form-data` 的有界流式读取：部件头有界，部件体按块交出，不整包驻留内存。"""

    def __init__(self, stream: AsyncIterator[bytes], boundary: bytes) -> None:
        self._iterator = stream.__aiter__()
        self._marker = b"--" + boundary
        self._delimiter = b"\r\n" + self._marker
        self._buffer = bytearray()
        self._eof = False

    async def start(self) -> None:
        """消费首个分隔行（`--boundary` + CRLF）；传输前言有界丢弃。"""
        while True:
            index = self._buffer.find(self._marker)
            if index >= 0:
                break
            if len(self._buffer) > MAX_HEADER_BYTES or not await self._pull():
                raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        del self._buffer[: index + len(self._marker)]
        await self._expect_crlf()

    async def read_headers(self) -> dict[str, str]:
        """读取一个部件的头块（有界）；返回小写头名 → 原值。"""
        while True:
            index = self._buffer.find(b"\r\n\r\n")
            if index >= 0:
                break
            if len(self._buffer) > MAX_HEADER_BYTES or not await self._pull():
                raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        block = bytes(self._buffer[:index])
        del self._buffer[: index + 4]
        return _parse_header_block(block)

    async def stream_part_body(self, sink: _StagingSink | None = None) -> bool:
        """复用解析缓冲聚合写入块，不重复扫描已确认的正文，保留可能跨块的分隔符。"""
        hold = len(self._delimiter) - 1
        scanned = 0
        while True:
            index = self._buffer.find(self._delimiter, scanned)
            available = index if index >= 0 else max(0, len(self._buffer) - hold)
            flush = available
            if sink is not None:
                sink.check_size(available)
                if index < 0:
                    flush -= flush % STREAM_CHUNK_BYTES
                for start in range(0, flush, STREAM_CHUNK_BYTES):
                    end = min(flush, start + STREAM_CHUNK_BYTES)
                    with memoryview(self._buffer)[start:end] as block:
                        await sink.write(block, final=end == index)
            if index >= 0:
                del self._buffer[: index + len(self._delimiter)]
                return await self._after_boundary()
            if flush:
                del self._buffer[:flush]
            scanned = available - flush
            if not await self._pull():
                raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)

    async def _after_boundary(self) -> bool:
        """分隔行之后：`--` = 已到闭合分隔符，CRLF = 还有下一个部件。"""
        if not await self._fill(2):
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        suffix = bytes(self._buffer[:2])
        if suffix == b"--":
            del self._buffer[:2]
            await self._consume_optional_crlf()
            return True
        if suffix == b"\r\n":
            del self._buffer[:2]
            return False
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)

    async def _expect_crlf(self) -> None:
        if not await self._fill(2) or bytes(self._buffer[:2]) != b"\r\n":
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        del self._buffer[:2]

    async def _consume_optional_crlf(self) -> None:
        if await self._fill(2) and bytes(self._buffer[:2]) == b"\r\n":
            del self._buffer[:2]

    async def _fill(self, minimum: int) -> bool:
        while len(self._buffer) < minimum:
            if not await self._pull():
                return False
        return True

    async def _pull(self) -> bool:
        """拉一个**非空**入站块进缓冲；流结束返回 False（空块跳过，不空转）。"""
        while not self._eof:
            try:
                chunk = await anext(self._iterator)
            except StopAsyncIteration:
                self._eof = True
                return False
            if chunk:
                self._buffer.extend(chunk)
                return True
        return False


def _boundary_of(content_type: str | None) -> bytes:
    """`Content-Type` → boundary 字节；非 multipart/缺 boundary 一律显式拒绝。"""
    if content_type is None:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    media_type, _, params = content_type.partition(";")
    if media_type.strip().lower() != "multipart/form-data":
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    boundary: str | None = None
    for raw in params.split(";"):
        key, _, value = raw.partition("=")
        if key.strip().lower() == "boundary":
            boundary = value.strip().strip('"')
    if not boundary or len(boundary) > MAX_BOUNDARY_LENGTH:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    try:
        return boundary.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc


def _parse_header_block(block: bytes) -> dict[str, str]:
    """部件头块 → 小写头名映射；坏行/折行显式拒绝（浏览器不产生折行）。"""
    headers: dict[str, str] = {}
    for raw_line in block.split(b"\r\n"):
        if not raw_line:
            continue
        match = _HEADER_LINE_PATTERN.match(raw_line.decode("latin-1"))
        if match is None:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        headers[match.group(1).lower()] = match.group(2).strip()
    return headers


@dataclass(frozen=True, slots=True)
class _PartDisposition:
    name: str | None
    filename: str | None


def _parse_disposition(value: str | None) -> _PartDisposition:
    """`Content-Disposition` → (字段名, 文件名)；非 `form-data` 视作非文件部件。"""
    if value is None or value.split(";")[0].strip().lower() != "form-data":
        return _PartDisposition(name=None, filename=None)
    name: str | None = None
    filename: str | None = None
    for raw in value.split(";")[1:]:
        key, _, raw_value = raw.partition("=")
        parsed = _unquote(raw_value.strip())
        if key.strip().lower() == "name":
            name = parsed
        elif key.strip().lower() == "filename":
            filename = parsed
    return _PartDisposition(name=name, filename=filename)


def _unquote(value: str) -> str:
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        return value[1:-1]
    return value


def _decode_header_value(value: str) -> str:
    """头块按 latin-1 读入：这里把浏览器原样放入的 UTF-8 文件名还原成文本。"""
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def _allowed_media_type(value: str | None) -> str:
    """部件 MIME 必须在既有附件白名单内（可执行内容默认拒绝），否则显式拒绝。"""
    media_type = (value or "").strip().lower()
    if media_type not in ALLOWED_ATTACHMENT_MEDIA_TYPES:
        raise AppError(
            ErrorCode.ATTACHMENT_TYPE_NOT_ALLOWED,
            message_args={"type": media_type or "未知类型"},
        )
    return media_type


def _safe_filename(value: str | None) -> str | None:
    """文件名只作元信息：空/纯空白 → None；超长或含控制字符显式拒绝（绝不参与路径拼接）。"""
    if value is None:
        return None
    name = value.strip()
    if not name:
        return None
    if len(name) > MAX_FILENAME_LENGTH or any(char in name for char in "\r\n\x00"):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    return name


def _staging_key() -> str:
    """暂存键只由系统生成：用户文件名只作元信息，绝不参与路径拼接。"""
    return f"{STAGING_KEY_PREFIX}/{uuid.uuid4().hex}"


def _upload_view(data: dict[str, Any], staged: _StagedPart) -> WebchatUpload:
    """Owner 登记回执 → 公开契约；字段不符显式失败（不回显内部内容）。"""
    try:
        view = WebchatUpload.model_validate(data)
    except ValidationError as exc:
        logger.warning("webchat_upload_registration_shape_invalid")
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc

    if (view.size, view.checksum, view.media_type, view.kind, view.filename) != (
        staged.size, staged.checksum, staged.media_type, staged.kind, staged.filename
    ):
        logger.warning("webchat_upload_registration_mismatch")
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    return view
