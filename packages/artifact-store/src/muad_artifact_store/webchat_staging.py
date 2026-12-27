"""Webchat 共享卷上的发布凭据。只保留临时硬链接，不为核查再写一份内容或元数据。"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import uuid
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from .nfs import NfsArtifactStore

STAGING_KEY_PREFIX = "webchat/staging"
_KEY = re.compile(rf"{STAGING_KEY_PREFIX}/[0-9a-f]{{32}}")
_MARKER = re.compile(r"([0-9a-f]{64})\.[0-9a-f]{64}")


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
        if not names or names == [".writing"]:
            return None
        if len(names) != 1 or not _MARKER.fullmatch(names[0]):
            raise ValueError("ambiguous webchat publication")
        return directory / names[0]

    def verified_checksum(self, marker: Path) -> str:
        """只在异常核查时读取内容。绑定摘要、租户、键与主体，拒绝调换过的标记。"""
        match = _MARKER.fullmatch(marker.name)
        if not match:
            raise ValueError("invalid webchat staging marker")
        before = self.linked_stat(marker)
        with marker.open("rb") as stream:
            checksum = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        if marker != self._bound_path(match[1], checksum):
            raise ValueError("webchat publication mismatch")
        if not os.path.samestat(before, self.linked_stat(marker)):
            raise ValueError("webchat publication changed")
        return checksum
