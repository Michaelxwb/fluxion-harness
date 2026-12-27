"""Webchat 共享卷上的发布凭据。只保留临时硬链接，不为核查再写一份内容或元数据。"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import re
import stat
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import BinaryIO

from muad_logging import get_logger

from .nfs import NfsArtifactStore

logger = get_logger(__name__)
STAGING_KEY_PREFIX = "webchat/staging"
_KEY = re.compile(rf"{STAGING_KEY_PREFIX}/[0-9a-f]{{32}}")
_MARKER = re.compile(r"([0-9a-f]{64})\.[0-9a-f]{64}")
WRITING = ".writing"


async def run_staging_io[T](operation: Callable[[], T]) -> T:
    """取消不能停止同步 IO。线程结束前不得释放文件锁或数据库登记锁。"""
    task = asyncio.get_running_loop().run_in_executor(None, operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        result = asyncio.gather(task, return_exceptions=True)
        while not result.done():
            try:
                await asyncio.shield(result)
            except asyncio.CancelledError:
                continue
        if isinstance(result.result()[0], BaseException):
            logger.warning("webchat_upload_cancelled_io_failed")
        raise


def lock_pending(path: Path, expected: os.stat_result) -> BinaryIO:
    """写入方和回收方互斥。独立描述符跨写句柄关闭、改名和登记持锁，进程退出即释放。"""
    if not stat.S_ISREG(expected.st_mode):
        raise ValueError("invalid webchat staging file")
    handle = os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK), "rb+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(expected, os.fstat(handle.fileno())):
            raise ValueError("webchat staging file replaced")
        return handle
    except BaseException:
        handle.close()
        raise


def pending_root(store: NfsArtifactStore, tenant_id: str) -> Path:
    """只按受信租户定位。路径不带原文件名、用户标识或凭据。"""
    scope = hashlib.sha256(tenant_id.encode()).hexdigest()
    return store.root / STAGING_KEY_PREFIX / ".pending" / scope


@dataclass(frozen=True, slots=True)
class UploadPublication:
    """每个系统生成的键只创建一个私有目录，登记明确后一起移除。"""

    store: NfsArtifactStore
    tenant_id: str
    storage_key: str

    def __post_init__(self) -> None:
        if not self.tenant_id or not _KEY.fullmatch(self.storage_key):
            raise ValueError("invalid webchat publication")

    @property
    def target(self) -> Path:
        return self.store.root / self.storage_key

    @property
    def directory(self) -> Path:
        return pending_root(self.store, self.tenant_id) / self.target.name

    def marker(self, user_id: uuid.UUID, entry_id: uuid.UUID, checksum: str) -> Path:
        owner = hashlib.sha256(user_id.bytes + entry_id.bytes).hexdigest()
        return self._bound_path(owner, checksum)

    def _bound_path(self, owner: str, checksum: str) -> Path:
        identity = f"{self.tenant_id}\0{self.storage_key}\0{owner}\0{checksum}"
        tag = hashlib.sha256(identity.encode()).hexdigest()
        return self.directory / f"{owner}.{tag}"

    def create_directory(self) -> None:
        directory = self.directory
        if directory.resolve() != directory:
            raise ValueError("unsafe webchat staging directory")
        directory.mkdir(parents=True, exist_ok=False)

    def published_stat(self) -> os.stat_result:
        path = self.target
        if path.parent.resolve() != path.parent:
            raise ValueError("unsafe webchat staging directory")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("invalid webchat staging target")
        return info

    def linked_stat(self, marker: Path) -> os.stat_result:
        info = self.published_stat()
        if marker.parent != self.directory or marker.resolve() != marker:
            raise ValueError("unsafe webchat staging marker")
        if not os.path.samestat(info, marker.lstat()):
            raise ValueError("webchat staging target replaced")
        return info

    def pending_marker(self) -> Path | None:
        directory = self.directory
        if directory.resolve() != directory:
            raise ValueError("unsafe webchat staging directory")
        with os.scandir(directory) as entries:
            names = [entry.name for entry in islice(entries, 2)]
        if not names:
            return None
        if len(names) != 1 or not (names[0] == WRITING or _MARKER.fullmatch(names[0])):
            raise ValueError("ambiguous webchat publication")
        return directory / names[0]

    def verified_checksum(self, marker: Path) -> str:
        """只在异常核查时读取内容。绑定摘要、租户、键与主体，拒绝调换过的标记。"""
        match = _MARKER.fullmatch(marker.name)
        if not match:
            raise ValueError("invalid webchat staging marker")
        before = marker.lstat()
        if not stat.S_ISREG(before.st_mode) or marker.parent != self.directory or marker.resolve() != marker:
            raise ValueError("unsafe webchat staging marker")
        with marker.open("rb") as stream:
            if not os.path.samestat(before, os.fstat(stream.fileno())):
                raise ValueError("webchat publication changed")
            checksum = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        if marker != self._bound_path(match[1], checksum):
            raise ValueError("webchat publication mismatch")
        if not os.path.samestat(before, marker.lstat()):
            raise ValueError("webchat publication changed")
        return checksum
