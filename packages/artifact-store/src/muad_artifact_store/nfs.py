from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import BinaryIO

from .immutable import copy_stream_to_temp, publish_if_absent

#: 共享产物根下的暂存目录：写入方先在无锁阶段把流复制到这里，提交阶段再硬链接到不可变键。
STAGING_DIR = ".staging"


class NfsArtifactStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()

    def resolve(self, storage_key: str) -> Path:
        path = (self.root / storage_key).resolve()
        if path == self.root or self.root not in path.parents:
            raise ValueError("invalid storage_key")
        return path

    def exists(self, storage_key: str) -> bool:
        return self.resolve(storage_key).exists()

    def write(self, storage_key: str, data: bytes) -> Path:
        """**不可变**写入：同一 `storage_key` 二次写入抛 `FileExistsError`（`RULE-skill-001`）。

        发布走共享原语 `publish_if_absent`：临时文件 + `os.link`（目标已存在即失败），
        读方永远看不到半截内容，**同键只有一个赢家**。不可变不是防呆而是**契约**：需要
        "改内容"的调用方只能写新 key（runtime 的长文档追加写正是靠"每次换一个新 key"做
        版本演进，见 `append_artifact`）。
        """
        target = self.resolve(storage_key)
        try:
            publish_if_absent(target, data)
        except FileExistsError as exc:
            raise FileExistsError(f"artifact already exists and is immutable: {storage_key}") from exc
        return target

    def stage_bytes(self, data: bytes) -> Path:
        """Write already-hashed bytes into a bounded staging temp file for later publish."""
        staging = self.root / STAGING_DIR
        staging.mkdir(parents=True, exist_ok=True)
        temp = staging / f".tmp-{os.getpid()}-{uuid.uuid4().hex}"
        try:
            with temp.open("wb") as handle:
                handle.write(data)
        except BaseException:
            temp.unlink(missing_ok=True)
            try:
                staging.rmdir()
            except OSError:
                pass
            raise
        return temp

    def stage_stream(
        self,
        source: BinaryIO,
        *,
        expected_size: int,
        expected_checksum: str,
    ) -> Path:
        """把流按块复制到受控暂存目录并校验；返回的临时文件由调用方发布或丢弃。"""
        staging = self.root / STAGING_DIR
        staging.mkdir(parents=True, exist_ok=True)
        temp = staging / f".tmp-{os.getpid()}-{uuid.uuid4().hex}"
        try:
            copy_stream_to_temp(
                temp,
                source,
                expected_size=expected_size,
                expected_checksum=expected_checksum,
            )
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        return temp

    def publish_staged(self, temp: Path, storage_key: str) -> Path:
        """把暂存文件硬链接到不可变键；目标已存在时保留既有字节并抛 `FileExistsError`。"""
        target = self.resolve(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(temp, target)
        except FileExistsError as exc:
            raise FileExistsError(f"artifact already exists and is immutable: {storage_key}") from exc
        return target

    def discard_staged(self, temp: Path) -> None:
        temp.unlink(missing_ok=True)

    def cleanup_staged(self, *, older_than_sec: float) -> int:
        """删除超过宽限期的暂存文件；正在复制中的文件 mtime 新，不会被误删。"""
        staging = self.root / STAGING_DIR
        if not staging.is_dir():
            return 0
        cutoff = time.time() - older_than_sec
        removed = 0
        for path in staging.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed
