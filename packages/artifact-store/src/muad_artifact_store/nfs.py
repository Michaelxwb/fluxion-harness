from __future__ import annotations

import errno
import hashlib
import os
import stat
import time
import uuid
from pathlib import Path
from typing import BinaryIO

from .immutable import STREAM_CHUNK_BYTES, copy_stream_to_temp, publish_if_absent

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

    def _open_storage_key_no_follow(self, storage_key: str) -> int:
        """Open a stored file under root component-by-component without following symlinks."""
        raw = str(storage_key)
        parts = tuple(part for part in raw.split("/") if part)
        if (
            not parts
            or raw.startswith("/")
            or "\\" in raw
            or "\x00" in raw
            or any(part in {".", ".."} for part in parts)
        ):
            raise ValueError("invalid storage_key")
        flags_dir = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        root_fd = os.open(self.root, flags_dir)
        try:
            for part in parts[:-1]:
                try:
                    next_fd = os.open(part, flags_dir | nofollow, dir_fd=root_fd)
                except OSError as exc:
                    if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                        raise ValueError("invalid storage_key") from exc
                    raise
                os.close(root_fd)
                root_fd = next_fd
            try:
                return os.open(
                    parts[-1],
                    os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=root_fd,
                )
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise ValueError("invalid storage_key") from exc
                raise
        finally:
            os.close(root_fd)

    def _stage_append_fd(
        self,
        existing_fd: int,
        content: bytes,
        *,
        max_bytes: int,
    ) -> tuple[Path, int, str]:
        staging = self.root / STAGING_DIR
        temp: Path | None = None
        source = None
        try:
            info = os.fstat(existing_fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("existing artifact is not a regular file")
            if info.st_size + len(content) > max_bytes:
                raise ValueError("append exceeds max_bytes")
            staging.mkdir(parents=True, exist_ok=True)
            temp = staging / f".tmp-{os.getpid()}-{uuid.uuid4().hex}"
            source = os.fdopen(existing_fd, "rb")
            existing_fd = -1
            digest = hashlib.sha256()
            total = 0
            with source, temp.open("wb") as target:
                while chunk := source.read(STREAM_CHUNK_BYTES):
                    target.write(chunk)
                    digest.update(chunk)
                    total += len(chunk)
                if content:
                    target.write(content)
                    digest.update(content)
                    total += len(content)
                target.flush()
                os.fsync(target.fileno())
            return temp, total, "sha256:" + digest.hexdigest()
        except BaseException:
            if existing_fd >= 0:
                try:
                    os.close(existing_fd)
                except OSError:
                    pass
            if temp is not None:
                temp.unlink(missing_ok=True)
            raise

    def stage_append(
        self,
        existing_path: Path,
        content: bytes,
        *,
        max_bytes: int,
    ) -> tuple[Path, int, str]:
        """Stream existing bytes + appended content into staging with one SHA-256 pass.

        Old versions are never rewritten; the caller publishes the new staging file under a
        new immutable key. ``content`` is already in memory from the tool argument.
        """
        path = Path(existing_path)
        if not path.is_absolute():
            path = self.root / path
        try:
            relative = path.relative_to(self.root)
        except ValueError as exc:
            raise ValueError("invalid storage_key") from exc
        existing_fd = self._open_storage_key_no_follow(relative.as_posix())
        return self._stage_append_fd(existing_fd, content, max_bytes=max_bytes)

    def stage_append_key(
        self,
        storage_key: str,
        content: bytes,
        *,
        max_bytes: int,
    ) -> tuple[Path, int, str]:
        """Append an artifact addressed by storage_key without following any symlink component."""
        existing_fd = self._open_storage_key_no_follow(storage_key)
        return self._stage_append_fd(existing_fd, content, max_bytes=max_bytes)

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
