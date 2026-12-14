"""企微媒体取件：**流式**下载 + 按官方算法解密 + 解密后判定类型与校验和。

**为什么不复用 SDK 的 `WSClient.download_file`**（三条都是源码事实）：

1. 它内部 `await response.read()` —— **无字节上限**，多大都全量进内存（几百 KB 的图与 2 GiB 的文件一视同仁）；
2. 它的超时写死 10s（`WeComApiClient(timeout=10000)`）且外部不可配；
3. `aes_key` 缺失时它只打一条 warn 就把**加密原文**当文件返回 —— 上层会把密文当图片/文档用，
   而验收要求「密钥缺失必须明确失败」。

所以下载由本仓自实现，**只复用官方 SDK 的解密函数**（AES-256-CBC / IV = 密钥前 16 字节 /
PKCS#7），避免与官方算法分叉。

**凭据卫生**：`url` 与 `aes_key` 不进日志、不进异常消息（`RULE-secret-001`）。

**类型判定在解密之后**：解密字节的魔术字节 → `Content-Disposition` 文件名的扩展名 →
`application/octet-stream` 兜底。**不采信下载响应的 `Content-Type`** —— 那描述的是加密载荷，
不是文件本身；兜底值也不在白名单内，会由实检门控拒绝并反馈，不会静默放行。
"""

from __future__ import annotations

import hashlib
import re
import ssl
from urllib.parse import unquote

import httpx
from muad_common.tls import parse_max_tls_version
from muad_contracts import SUPPORTED_UPLOAD_FORMATS
from muad_logging import get_logger

from .sdk_port import (
    WeComMediaContent,
    WeComMediaDecryptError,
    WeComMediaError,
    WeComMediaNetworkError,
    WeComMediaTimeoutError,
    WeComMediaTooLargeError,
    WeComMediaUploadTooLargeError,
)

logger = get_logger(__name__)

#: 单文件下载超时。超时是**传输安全**属性（不是产品策略），故写死在这里而不由调用方注入。
MEDIA_TIMEOUT_SEC = 30.0

#: 加密带来的**固定**长度增量：AES-CBC + PKCS#7 最多多出整整一个分组。
#: 流式读取的上限要允许它 —— 上限说的是**明文**，而流里流的是密文。此前两处口径不一致
#: （读的时候比密文、解密后又比明文），于是"恰好等于上限"的合法附件被自己的加密开销挤掉：
#: 实测 1024 字节明文 → 1040 字节密文 ⇒ 报 `WeComMediaTooLargeError`（生产 50 MiB 边界同理）。
ENCRYPTION_OVERHEAD_BYTES = 16

_CHUNK_BYTES = 64 * 1024
_OCTET_STREAM = "application/octet-stream"

_MAGIC_TYPES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"%PDF-", "application/pdf"),
)

#: 扩展名 → 媒体类型：**从契约的展示清单派生**，不再维护第三份副本。
#: 同一个扩展名可能对应多个可接受类型（例如 `.zip` 的两种写法），取清单里的第一个。
_EXTENSION_TYPES: dict[str, str] = {}
for _format in SUPPORTED_UPLOAD_FORMATS:
    for _extension in _format.extensions:
        _EXTENSION_TYPES.setdefault(_extension, _format.media_type)
del _format, _extension

_FILENAME_UTF8_RE = re.compile(r"filename\*=UTF-8''([^;\s]+)", re.IGNORECASE)
_FILENAME_RE = re.compile(r'filename="?([^";\s]+)"?', re.IGNORECASE)

#: 异常链里可能出现的 URL（签名在 query 里）：记录根因前先抹掉。
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"]+")
_URL_PLACEHOLDER = "<url>"
#: 取根因时的链路深度上限：异常链可能自引用，遍历必须有界。
_CAUSE_DEPTH_LIMIT = 8
#: 根因文本长度上限：只留能定位问题的部分，不把整段响应栈塞进日志。
_CAUSE_TEXT_LIMIT = 200


def build_media_ssl_context(max_tls_version: str | None) -> ssl.SSLContext | None:
    """按配置构造媒体下载的 TLS context；不设上限时返回 `None`（保持 httpx 默认行为）。

    信任源与 httpx 默认一致（certifi / `SSL_CERT_FILE`），只改协议上限；
    `check_hostname` 与 `CERT_REQUIRED` 保持默认——**只降版本，不放松校验**。
    """
    version = parse_max_tls_version(max_tls_version)
    if version is None:
        return None
    context = httpx.create_ssl_context()
    context.maximum_version = version
    return context


def _safe_cause(exc: BaseException) -> str:
    """链路最内层的原因（类型 + 文本）：`ConnectError` 四个字不足以定位握手失败。

    文本里的 URL 换成占位符（签名是凭据），长度有界；异常链遍历同样有界。
    """
    cause = exc
    seen: set[int] = set()
    while id(cause) not in seen and len(seen) < _CAUSE_DEPTH_LIMIT:
        seen.add(id(cause))
        inner = cause.__cause__ or cause.__context__
        if inner is None:
            break
        cause = inner
    text = _URL_IN_TEXT_RE.sub(_URL_PLACEHOLDER, str(cause)).strip()
    if len(text) > _CAUSE_TEXT_LIMIT:
        text = f"{text[:_CAUSE_TEXT_LIMIT]}…"
    return f"{type(cause).__name__}: {text}" if text else type(cause).__name__


async def download_media(
    url: str,
    aes_key: str | None,
    *,
    max_bytes: int,
    timeout_sec: float = MEDIA_TIMEOUT_SEC,
    ssl_context: ssl.SSLContext | None = None,
) -> WeComMediaContent:
    """下载并解密一个企微媒体文件。

    `max_bytes` 由调用方给定（产品策略常量的唯一来源是门控 `MAX_ATTACHMENT_BYTES`），
    本函数在**流式读取时**执行它：累计超限立刻中止，不把整个响应体读完。

    上限说的是**明文**：传输中允许 `ENCRYPTION_OVERHEAD_BYTES` 的加密开销（流里流的是密文），
    解密之后**再严格比一次明文长度**——两个阶段的尺寸口径必须一致，否则边界上的合法附件会被
    自己的加密开销挤掉。

    成功与失败**都留一条日志**（失败按原因分类）。日志里只有类型、字节数与失败原因——
    `url`/`aes_key`/文件名都不在其中，这样"日志不含凭据"才是可被检验的事实而不是空断言。
    """
    try:
        encrypted, filename = await _fetch_encrypted(
            url,
            max_bytes=max_bytes,
            timeout_sec=timeout_sec,
            ssl_context=ssl_context,
        )
        data = _decrypt(encrypted, aes_key)
        if len(data) > max_bytes:
            raise WeComMediaTooLargeError(max_bytes)
    except WeComMediaError as exc:
        logger.warning("wecom_media_failed reason=%s error=%s", type(exc).__name__, exc)
        raise
    content = WeComMediaContent(
        data=data,
        media_type=_media_type(data, filename),
        filename=filename,
        checksum=hashlib.sha256(data).hexdigest(),
    )
    logger.info("wecom_media_downloaded media_type=%s size=%s", content.media_type, len(data))
    return content


async def _fetch_encrypted(
    url: str,
    *,
    max_bytes: int,
    timeout_sec: float,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[bytes, str | None]:
    """取回**未解密**的原始字节与文件名（文件名来自 `Content-Disposition`）。

    `max_bytes` 是**明文**上限：流式累计到"明文上限 + 加密开销"即中止（密文必然略长），
    但报出去的仍是产品上限 —— 这一层不该让调用方看到内部余量。

    异常消息里**不含 `url`**：取的是异常链最内层原因，并先把文本里的 URL 换成占位符
    （httpx 的异常文本可能带完整地址，签名在 query 里）。只有类名时定位不了握手失败，
    所以这点细节必须留下。
    """
    abort_at = max_bytes + ENCRYPTION_OVERHEAD_BYTES
    try:
        # `verify` 只接受显式 context：不设上限时传 `True`，与 httpx 默认路径完全一致。
        verify = ssl_context if ssl_context is not None else True
        async with httpx.AsyncClient(
            timeout=timeout_sec, follow_redirects=True, verify=verify
        ) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                filename = _filename_from_disposition(response.headers.get("content-disposition"))
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes(_CHUNK_BYTES):
                    total += len(chunk)
                    if total > abort_at:
                        # 立刻退出 async with ⇒ 中断响应流，不读完剩余字节
                        raise WeComMediaTooLargeError(max_bytes)
                    chunks.append(chunk)
                return b"".join(chunks), filename
    except httpx.TimeoutException as exc:
        raise WeComMediaTimeoutError("wecom media download timed out") from exc
    except httpx.HTTPError as exc:
        raise WeComMediaNetworkError(
            f"wecom media download failed: {_safe_cause(exc)}"
        ) from exc


def _decrypt(encrypted: bytes, aes_key: str | None) -> bytes:
    """按官方算法解密。密钥缺失与密钥不匹配都归为解密失败（**绝不放行密文**）。"""
    if not aes_key:
        raise WeComMediaDecryptError("wecom media aeskey missing")
    from aibot.crypto_utils import decrypt_file  # type: ignore[import-untyped]

    try:
        decrypted: bytes = decrypt_file(encrypted, aes_key)
        return decrypted
    except (ValueError, RuntimeError) as exc:
        raise WeComMediaDecryptError("wecom media decrypt failed") from exc


def _media_type(data: bytes, filename: str | None) -> str:
    for magic, media_type in _MAGIC_TYPES:
        if data.startswith(magic):
            return media_type
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    suffix = _suffix(filename)
    if suffix in _EXTENSION_TYPES:
        return _EXTENSION_TYPES[suffix]
    return _OCTET_STREAM


def _suffix(filename: str | None) -> str:
    if not filename:
        return ""
    _, dot, extension = filename.rpartition(".")
    return f".{extension.lower()}" if dot else ""


def _filename_from_disposition(value: str | None) -> str | None:
    """优先 RFC 5987 的 `filename*=UTF-8''…`，否则退回 `filename=…`。"""
    if not value:
        return None
    utf8_match = _FILENAME_UTF8_RE.search(value)
    if utf8_match:
        return unquote(utf8_match.group(1))
    match = _FILENAME_RE.search(value)
    return unquote(match.group(1)) if match else None


# --------------------------------------------------------------------------- 上传（出站）
#
# 官方 **Python** SDK 没有上传能力（`aibot` 1.0.2 = PyPI 最新，只有 `download_file`），
# 所以按官方 **Node** SDK 的协议自行驱动：`init → chunk × N → finish`。以下口径全部来自
# TASK-001 的真机实测（事实表见设计 §3.6「真机探针结论」）。

#: 单分片大小（**base64 编码前**）。官方口径。
UPLOAD_CHUNK_BYTES = 512 * 1024
#: 分片数上限 ⇒ 单文件约 50 MB。**渠道硬上限**，不是我们的产品策略（与下载侧的
#: `MAX_ATTACHMENT_BYTES` 性质不同：那个数我们可以自己定，这个不能）。
MAX_UPLOAD_CHUNKS = 100
#: `aibot_upload_media_init` 要求 total_size 至少 5 字节；更小会返回 40058。
WECOM_MIN_UPLOAD_BYTES = 5

UPLOAD_INIT_CMD = "aibot_upload_media_init"
UPLOAD_CHUNK_CMD = "aibot_upload_media_chunk"
UPLOAD_FINISH_CMD = "aibot_upload_media_finish"


def uploadable_media_type(kind: str) -> str:
    """把渠道中立的 `AttachmentRef.kind` 映射成企微的**发送形态**。

    企微只收 `image`/`file` 两种，没有「其它」这一档；`kind=IMAGE` 判图片（与入站同口径），
    其余一律当文件。**「发不发得了」不在这里决定**（那是尺寸的事），这里只决定形态。
    """
    return "image" if kind == "IMAGE" else "file"


def chunk_upload(data: bytes) -> list[bytes]:
    """按官方口径切分上传分片。

    `chunk_index` 是 **0-based**：Node SDK 的类型注释写"从 1 开始"、它自己的实现却从 0 起，
    两者互相矛盾，**真机判 0-based**（TASK-001 实测 1 片与 3 片全过）。

    分片超上限**抛错**而不是截断 —— 截断会发出去一个**被砍掉一半的文件**，比明确失败更糟。
    """
    chunks = [
        data[offset : offset + UPLOAD_CHUNK_BYTES]
        for offset in range(0, len(data), UPLOAD_CHUNK_BYTES)
    ]
    if len(chunks) > MAX_UPLOAD_CHUNKS:
        raise WeComMediaUploadTooLargeError(len(data), MAX_UPLOAD_CHUNKS)
    return chunks or [b""]
