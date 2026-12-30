"""网页暂存上传的登记、受理核属与 Run 独立不可变制品原语（design §3.3/§3.4/§3.6）。

分工与边界：

- **入口/Agent 核属**（`assert_entry_agent_binding`）：受信登记端口在落行**之前**核当前入口是
  本租户启用中、绑定该 Agent 的真实 `control.bot_account` 行——自报入口/Agent 或预造入口引用
  一律显式拒绝（跨租户/不存在不泄露存在性）。用户活性与入口授权由 CHAT 认证面在 Gateway 侧核验。
- **登记**（`register_staged_upload`）：Gateway 把字节流式写进共享 artifact store 后，经
  受信端口登记**权威元信息**并拿到 `upload_id`。登记行是 `channel_upload`，**不是** artifact
  行；`storage_key` 由系统生成（相对路径），大小/类型/校验和在这里做第一道显式拒绝。
- **受理核属**（`resolve_message_uploads`）：只有**未受理的新提交**才校验暂存 TTL 与归属；
  跨租户一律 `COMMON_NOT_FOUND`（不泄露存在性），同租户越权/借入口 `FORBIDDEN`，过期
  `UPLOAD_EXPIRED`，数量超限 `ATTACHMENT_COUNT_EXCEEDED`。幂等重放由 Run 受理路径在调用本
  模块**之前**完成（已受理提交不重新依赖暂存状态）。
- **Run 独立不可变制品**（`publish_run_artifact`）：受理时按上传行发布 Run 自己的
  `storage_key`（≠暂存键）：先校验真实字节的 sha256 与登记一致，再用 `os.link` 原子硬链接
  发布——目标已存在即 `FileExistsError`（同键二次写入绝不覆盖，`harness-skill#RULE-skill-001`）。
  暂存键与各 Run 的键是**不同目录项**：清理暂存或某一 Run 的制品都不会删掉其他引用的字节。
- **清理**（`cleanup_expired_staging`）：只软删过期且未归属的暂存登记并删除其暂存文件；
  已受理制品的字节在 Run 自己的键上，不因暂存清理消失。活跃引用与孤儿宽限的完整保护
  属 TASK-069 的清理任务，本模块只提供暂存侧的最小正确语义。

时间一律取 PG 服务端时钟：TTL 判定跨实例一致，不用进程墙钟。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_artifact_store import NfsArtifactStore
from muad_artifact_store.webchat_staging import STAGING_KEY_PREFIX, UploadPublication
from muad_common import process_settings
from muad_contracts.platform_settings import WebchatSettings
from muad_logging import get_logger
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db_clock import database_now
from ..infrastructure.models.runtime import ChannelUpload
from .attachments.outbound_locks import output_artifact_lock_identity

logger = get_logger(__name__)

#: 暂存上传的 kind 词表（与 `ck_channel_upload_kind` 同形）。
CHANNEL_UPLOAD_KINDS = frozenset({"IMAGE", "DOCUMENT", "OTHER"})
#: 暂存键长度上限（DB 是 text，这里给路径语义一个明确边界）。
STAGING_KEY_MAX_LENGTH = 512
#: Run 自己的制品键前缀：`runs/<run_id>/attachments/<upload_id>`（全部系统生成，不含用户输入）。
RUN_ARTIFACT_KEY_PREFIX = "runs"
#: 单次清理扫描上限（有界前进，不一次扫全表）。
CLEANUP_BATCH_SIZE = 100

_CHECKSUM_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
_MEDIA_TYPE_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*$"
)
#: 入口/Agent 核属：只读 Console 拥有的 `control.bot_account` 当前事实（同一 PG，先例见
#: `infrastructure/model_config_reader`）；跨 Owner 不落副本、不双写。
_ENTRY_BINDING_SQL = sa.text(
    "SELECT agent_id, enabled FROM control.bot_account"
    " WHERE id = :entry_id AND tenant_id = :tenant_id AND is_deleted = false"
)

_STAGING_KEY_LOCK_SQL = sa.text(
    "WITH locked AS (SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))) "
    "SELECT EXISTS (SELECT 1 FROM runtime.channel_upload WHERE tenant_id = :tenant_id "
    "AND storage_key = :storage_key AND is_deleted = false), clock_timestamp() FROM locked"
)

# 只根据前一件决定是否继续，违规件本身必须返回。直接 IN 会在首件失败时读取所有后续项。
_MESSAGE_UPLOADS = sa.select(
    ChannelUpload, sa.column("checked_at", sa.DateTime(timezone=True)),
).from_statement(
    sa.text("""
        WITH RECURSIVE batch(pos, upload, checked_at) AS (
            SELECT 1, u, statement_timestamp() FROM runtime.channel_upload u
            WHERE u.id = (:ids)[1] AND u.tenant_id = :tenant_id AND u.is_deleted IS FALSE
            UNION ALL
            SELECT b.pos + 1, u, b.checked_at FROM batch b
            JOIN runtime.channel_upload u ON u.id = (:ids)[b.pos + 1]
            WHERE u.tenant_id = :tenant_id AND u.is_deleted IS FALSE
              AND b.pos < cardinality(:ids)
              AND (b.upload).user_id = :user_id AND (b.upload).entry_id = :entry_id
              AND (b.upload).expires_at > b.checked_at
        )
        SELECT (upload).*, checked_at FROM batch ORDER BY pos
    """).bindparams(sa.bindparam("ids", type_=sa.ARRAY(sa.Uuid())))
)


@dataclass(frozen=True, slots=True)
class ChannelUploadLimits:
    """暂存上传的门控（来自 `webchat` 设置组；默认值与既有附件门控一致）。"""

    upload_max_bytes: int
    upload_max_per_message: int
    staging_ttl_sec: int

    def __post_init__(self) -> None:
        if self.upload_max_bytes <= 0 or self.upload_max_per_message <= 0:
            raise ValueError("channel upload limits must be positive")
        if self.staging_ttl_sec <= 0:
            raise ValueError("staging TTL must be positive")


def upload_limits_from_settings(webchat: WebchatSettings) -> ChannelUploadLimits:
    """从已校验的网页设置提取暂存门控。"""
    return ChannelUploadLimits(
        upload_max_bytes=webchat.upload_max_bytes,
        upload_max_per_message=webchat.upload_max_per_message,
        staging_ttl_sec=webchat.upload_staging_ttl_sec,
    )


def validate_storage_key(storage_key: str) -> None:
    """暂存键必须是系统生成的相对路径：空串/绝对路径/反斜杠/`.`/`..` 段一律显式拒绝。"""
    if not storage_key or len(storage_key) > STAGING_KEY_MAX_LENGTH:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    if storage_key.startswith("/") or "\\" in storage_key:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    if any(part in ("", ".", "..") for part in storage_key.split("/")):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)


def validate_upload_metadata(
    *,
    kind: str,
    media_type: str,
    checksum: str,
    filename: str | None,
    size: int,
    limits: ChannelUploadLimits,
) -> None:
    """登记元信息的结构与边界：坏形状显式校验失败；超单文件上限用附件门控词表的稳定码。"""
    if kind not in CHANNEL_UPLOAD_KINDS:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    if len(media_type) > 128 or not _MEDIA_TYPE_PATTERN.match(media_type):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    if not _CHECKSUM_PATTERN.match(checksum):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    if filename is not None and (not filename or len(filename) > 255):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    if size <= 0:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    if size > limits.upload_max_bytes:
        raise AppError(
            ErrorCode.ATTACHMENT_TOO_LARGE,
            message_args={"limit": limits.upload_max_bytes},
        )


def run_artifact_storage_key(*, run_id: uuid.UUID, upload_id: uuid.UUID) -> str:
    """Run 自己的制品键：只由系统 UUID 拼出，**与暂存键必然不同**（不同目录项）。"""
    return f"{RUN_ARTIFACT_KEY_PREFIX}/{run_id}/attachments/{upload_id}"


def publish_run_artifact(
    *, store: NfsArtifactStore, upload: ChannelUpload, storage_key: str
) -> None:
    """把暂存字节发布为 Run 自己的不可变键：校验 checksum 后原子硬链接（目标存在即失败）。

    读不到暂存字节 ⇒ `UPLOAD_EXPIRED`（对用户就是"重新上传"）；字节与登记校验和不一致 ⇒
    `COMMON_CONFLICT`（登记内容不可信，拒绝受理）。发布用 `os.link`：内核原子判定"目标不存在"，
    两个写者不可能都成功、也绝无覆盖；暂存文件与 Run 键共享 inode，删任一路径都不影响另一路径
    的字节（这正是"暂存/其他 Run 清理不删当前字节"的机制）。
    """
    staged = _resolve_staged_path(store, upload.storage_key)
    if _staged_checksum(staged) != upload.checksum:
        raise AppError(ErrorCode.COMMON_CONFLICT)
    target = store.resolve(storage_key)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(staged, target)
    except FileExistsError as exc:
        raise AppError(ErrorCode.COMMON_CONFLICT) from exc
    except OSError as exc:
        logger.warning(
            "run_artifact_publish_failed",
            extra={"upload_id": str(upload.id), "error_type": type(exc).__name__},
        )
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc


async def _lock_new_staging_key(
    session: AsyncSession, *, tenant_id: str, storage_key: str
) -> datetime:
    """预检同时取事务锁。无登记行也必须取锁，唯一索引兜底等锁时的并发提交。"""
    identity = output_artifact_lock_identity(tenant_id, storage_key)
    # CTE 先产出锁行，再取锁后时钟。锁等待不占用暂存 TTL。
    result = await session.execute(
        _STAGING_KEY_LOCK_SQL,
        {"identity": identity, "tenant_id": tenant_id, "storage_key": storage_key},
    )
    conflict, now = result.one()
    if conflict:
        raise AppError(ErrorCode.COMMON_CONFLICT)
    if not isinstance(now, datetime):
        raise RuntimeError("database clock missing")
    return now


def _check_published_upload(tenant_id: str, storage_key: str, size: int) -> None:
    """只在锁内核验系统发布键。迟到登记若输给孤儿清理，不能再插入登记行。"""
    try:
        store = NfsArtifactStore(process_settings().artifact_root)
        publication = UploadPublication(store, tenant_id, storage_key)
    except ValueError as exc:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc
    try:
        info = publication.published_stat()
    except FileNotFoundError as exc:
        raise AppError(ErrorCode.UPLOAD_EXPIRED) from exc
    except (OSError, ValueError) as exc:
        logger.warning("staged_upload_stat_failed", extra={"error_type": type(exc).__name__})
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc
    if info.st_size != size:
        raise AppError(ErrorCode.COMMON_CONFLICT)


async def assert_entry_agent_binding(
    session: AsyncSession, *, tenant_id: str, entry_id: uuid.UUID, agent_id: uuid.UUID
) -> None:
    """受信登记端口的入口/Agent 核属：入口必须是本租户**启用中**、绑定该 Agent 的真实入口账号。

    - 跨租户/不存在/已删除 ⇒ `COMMON_NOT_FOUND`（不泄露存在性）；
    - 同租户入口绑定了别的 Agent 或已停用 ⇒ `FORBIDDEN`（显式越权）。

    用户活性与入口授权由 CHAT 认证面（Console API-12 主体）在 Gateway 侧实时核验；本函数只核
    Runtime 能权威判定的入口身份事实——自报入口/Agent 没有位置，也不编造未登记的入口引用。
    """
    row = (
        await session.execute(_ENTRY_BINDING_SQL, {"entry_id": entry_id, "tenant_id": tenant_id})
    ).first()
    if row is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    if row.agent_id != agent_id or not row.enabled:
        raise AppError(ErrorCode.FORBIDDEN)


async def register_staged_upload(
    session: AsyncSession,
    *,
    tenant_id: str,
    user_id: uuid.UUID,
    entry_id: uuid.UUID,
    storage_key: str,
    kind: str,
    media_type: str,
    checksum: str,
    filename: str | None,
    size: int,
    limits: ChannelUploadLimits,
) -> ChannelUpload:
    """登记暂存上传（返回 `upload_id` 载体）：元信息/键形状先校验，TTL 从 PG 时钟起算。"""
    validate_storage_key(storage_key)
    validate_upload_metadata(
        kind=kind,
        media_type=media_type,
        checksum=checksum,
        filename=filename,
        size=size,
        limits=limits,
    )
    now = await _lock_new_staging_key(session, tenant_id=tenant_id, storage_key=storage_key)
    if storage_key.startswith(f"{STAGING_KEY_PREFIX}/"):
        await asyncio.to_thread(_check_published_upload, tenant_id, storage_key, size)
    row = ChannelUpload(
        tenant_id=tenant_id,
        user_id=user_id,
        entry_id=entry_id,
        storage_key=storage_key,
        kind=kind,
        media_type=media_type,
        checksum=checksum,
        filename=filename,
        size=size,
        expires_at=now + timedelta(seconds=limits.staging_ttl_sec),
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:
        # 并发登记同键：活跃唯一索引是兜底，落败者同样得到显式冲突。
        raise AppError(ErrorCode.COMMON_CONFLICT) from exc
    return row


async def resolve_message_uploads(
    session: AsyncSession,
    *,
    tenant_id: str,
    user_id: uuid.UUID,
    entry_id: uuid.UUID,
    text: str,
    upload_ids: list[uuid.UUID],
    limits: ChannelUploadLimits,
) -> tuple[ChannelUpload, ...]:
    """新消息受理前的暂存核属：内容/数量门控 + tenant/user/entry 核属 + TTL 判定。

    只在**未受理的新提交**路径调用；返回的登记行是发布 Run 制品的权威输入
    （调用方不得再信客户端给过的任何元信息）。
    """
    if not upload_ids:
        if not text.strip():
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        return ()
    if len(set(upload_ids)) != len(upload_ids):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    if len(upload_ids) > limits.upload_max_per_message:
        raise AppError(
            ErrorCode.ATTACHMENT_COUNT_EXCEEDED,
            data={"limit": limits.upload_max_per_message},
            message_args={"limit": limits.upload_max_per_message},
        )
    rows = await session.execute(
        _MESSAGE_UPLOADS,
        {"ids": upload_ids, "tenant_id": tenant_id, "user_id": user_id, "entry_id": entry_id},
    )
    result: list[ChannelUpload] = []
    for upload, checked_at in rows:
        if upload.user_id != user_id or upload.entry_id != entry_id:
            raise AppError(ErrorCode.FORBIDDEN)
        if upload.expires_at <= checked_at:
            raise AppError(ErrorCode.UPLOAD_EXPIRED)
        result.append(upload)
    if len(result) != len(upload_ids):
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    return tuple(result)


async def cleanup_expired_staging(
    session: AsyncSession,
    *,
    artifact_root: str | Path,
    batch_size: int = CLEANUP_BATCH_SIZE,
) -> int:
    """清理过期未归属的暂存登记：软删行 + 删除暂存文件；已受理的 Run 制品不受影响。

    行锁 + `SKIP LOCKED` 让并发清理者各自前进（不互相等待）；只处理 `expires_at <= now`
    的活跃行，清理本身幂等。返回本次软删的行数。
    """
    if isinstance(batch_size, bool) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    store = NfsArtifactStore(artifact_root)
    now = await database_now(session)
    rows = list(
        (
            await session.scalars(
                sa.select(ChannelUpload)
                .where(
                    ChannelUpload.is_deleted.is_(False),
                    ChannelUpload.expires_at <= now,
                )
                .order_by(ChannelUpload.expires_at)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )
    for row in rows:
        row.is_deleted = True
        row.update_time = sa.func.now()
        _remove_staged_file(store, row)
    await session.flush()
    return len(rows)


def _resolve_staged_path(store: NfsArtifactStore, storage_key: str) -> Path:
    path = store.resolve(storage_key)
    if not path.is_file():
        raise AppError(ErrorCode.UPLOAD_EXPIRED)
    return path


def _staged_checksum(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
    except FileNotFoundError as exc:
        raise AppError(ErrorCode.UPLOAD_EXPIRED) from exc
    except OSError as exc:
        logger.warning("staged_upload_read_failed", extra={"error_type": type(exc).__name__})
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc
    return f"sha256:{digest}"


def _remove_staged_file(store: NfsArtifactStore, row: ChannelUpload) -> None:
    """删暂存文件（行已软删）：文件缺失是幂等清理的正常情形；其余 IO 失败留可观测告警。"""
    try:
        store.resolve(row.storage_key).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "staged_upload_unlink_failed",
            extra={"upload_id": str(row.id), "error_type": type(exc).__name__},
        )
