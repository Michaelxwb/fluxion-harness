"""草稿文件存储：`skill-drafts/{tenant}/{user}/{agent}/{key}` 下的路径安全、原子写与 zip 导出。"""

from __future__ import annotations

import base64
import errno
import io
import os
import re
import secrets
import shutil
import stat
import uuid
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from muad_api import AppError, inc_counter
from muad_api.error_codes import ErrorCode
from muad_common import SharedSettings, process_settings
from muad_common.draft_testing import DRAFT_TESTS_DIR
from muad_common.workspaces import DRAFT_ACTIVITY_MARKER
from muad_logging import get_logger
from muad_skill_sdk.path_safety import (
    UnsafePathError,
    open_dir_at,
    open_dir_no_follow,
    open_file_at,
    read_bytes_at,
    stat_at,
    unlink_at,
    write_bytes_at,
)

from ..infrastructure.models.control import SkillDraft
from ..metrics import SKILL_DRAFT_PATH_INVALID_METRIC

DRAFT_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ZIP_FIXED_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
FILE_NOT_FOUND_REPAIR = (
    'read the draft root with path="" to list the available files; write(path) recreates a missing file'
)
STORAGE_MISSING_IMPORT_REPAIR = (
    "import the effective artifact into the draft (action=import artifact_id=<effective_artifact_id>)"
)
STORAGE_MISSING_RECREATE_REPAIR = (
    "delete the draft (action=delete without path) and create it again with action=create key=<key>; "
    "files that were never submitted cannot be recovered"
)
_TEST_DATA_DIR = DRAFT_TESTS_DIR

logger = get_logger("muad_console_platform.skill_draft_store")


@dataclass(frozen=True, slots=True)
class DraftFile:
    path: str
    content: str
    encoding: str
    size: int


class DraftRestoreError(Exception):
    """制品不能安全还原成草稿目录；由应用服务映射为 DRAFT_STORAGE_MISSING。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def invalid_path(path: str) -> AppError:
    inc_counter(SKILL_DRAFT_PATH_INVALID_METRIC, 1)
    logger.warning("skill_draft_path_invalid path=%s", path)
    return AppError(ErrorCode.DRAFT_PATH_INVALID, data={"path": path})


def file_not_found(draft: SkillDraft, path: str) -> AppError:
    return AppError(
        ErrorCode.DRAFT_FILE_NOT_FOUND,
        data={
            "draft_id": str(draft.id),
            "path": path,
            "repair": FILE_NOT_FOUND_REPAIR,
        },
    )


def storage_missing(
    draft: SkillDraft,
    path: str,
    *,
    effective_artifact_id: str | None = None,
    effective_artifact_version: str | None = None,
    reason: str | None = None,
) -> AppError:
    data: dict[str, Any] = {
        "draft_id": str(draft.id),
        "key": draft.key,
        "path": path,
        "effective_artifact_id": effective_artifact_id,
        "effective_artifact_version": effective_artifact_version,
        "repair": (
            STORAGE_MISSING_IMPORT_REPAIR
            if effective_artifact_id is not None
            else STORAGE_MISSING_RECREATE_REPAIR
        ),
    }
    if reason is not None:
        data["reason"] = reason
    return AppError(ErrorCode.DRAFT_STORAGE_MISSING, data=data)


def _safe_component(value: str, label: str) -> str:
    text = str(value)
    if not text or text in {".", ".."} or "/" in text or "\\" in text or "\x00" in text:
        raise ValueError(f"invalid draft {label}: {value!r}")
    return text


def validate_draft_key(key: str) -> str:
    if not DRAFT_KEY_PATTERN.fullmatch(key) or ".." in key:
        raise invalid_path(key)
    return key


def normalize_relative_path(raw: str, *, allow_empty: bool = False) -> PurePosixPath:
    """规范化草稿内相对路径；绝对路径、`..`、反斜杠与盘符一律拒绝。"""
    if not isinstance(raw, str) or "\x00" in raw or "\\" in raw or re.match(r"^[A-Za-z]:", raw):
        raise invalid_path(str(raw))
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts:
        raise invalid_path(raw)
    parts = tuple(part for part in path.parts if part not in ("", "."))
    if not parts and not allow_empty:
        raise invalid_path(raw)
    return PurePosixPath(*parts)


class SkillDraftStore:
    def __init__(
        self,
        root: Path | str,
        *,
        quota_bytes: int,
        file_limit: int,
        file_max_bytes: int,
    ) -> None:
        self._root = Path(root)
        self.quota_bytes = quota_bytes
        self.file_limit = file_limit
        self.file_max_bytes = file_max_bytes

    @classmethod
    def from_settings(cls, settings: SharedSettings | None = None) -> SkillDraftStore:
        settings = settings or process_settings()
        # 草稿落在 workspaces 卷内：{root}/{tenant}/{user}/{agent}/skill-drafts/{key}，
        # 与 outputs 同级，随 agent 目录统一清理。
        return cls(
            settings.workspace_root,
            quota_bytes=settings.skill_draft_quota_mib * 1024 * 1024,
            file_limit=settings.skill_draft_file_limit,
            file_max_bytes=settings.skill_draft_file_max_bytes,
        )

    def _draft_parts(self, draft: SkillDraft) -> tuple[str, ...]:
        validate_draft_key(draft.key)
        return (
            _safe_component(draft.tenant_id, "tenant_id"),
            _safe_component(str(draft.owner_user_id), "owner_user_id"),
            _safe_component(str(draft.agent_id), "agent_id"),
            "skill-drafts",
            draft.key,
        )

    def _agent_parts(self, draft: SkillDraft) -> tuple[str, ...]:
        return self._draft_parts(draft)[:-2]

    def _open_parts(self, parts: tuple[str, ...], *, create: bool) -> int:
        try:
            return open_dir_no_follow(self._root, parts, create=create)
        except FileNotFoundError:
            if not create:
                raise
            self._root.mkdir(parents=True, exist_ok=True)
            return open_dir_no_follow(self._root, parts, create=True)

    def _open_draft_dir(self, draft: SkillDraft, *, create: bool = False) -> int:
        try:
            return self._open_parts(self._draft_parts(draft), create=create)
        except UnsafePathError as exc:
            raise invalid_path(draft.key) from exc

    def _open_parent(
        self, draft: SkillDraft, relative: PurePosixPath, *, create: bool = False
    ) -> tuple[int, str]:
        parts = (*self._draft_parts(draft), *relative.parts[:-1])
        try:
            return self._open_parts(parts, create=create), relative.parts[-1]
        except UnsafePathError as exc:
            raise invalid_path(relative.as_posix()) from exc

    def draft_dir(self, draft: SkillDraft) -> Path:
        return self._root.joinpath(*self._draft_parts(draft))

    def ensure(self, draft: SkillDraft) -> Path:
        os.close(self._open_draft_dir(draft, create=True))
        self.touch_activity(draft)
        return self.draft_dir(draft)

    def exists(self, draft: SkillDraft) -> bool:
        try:
            os.close(self._open_draft_dir(draft))
        except FileNotFoundError:
            return False
        return True

    def touch_activity(self, draft: SkillDraft) -> None:
        """刷新 agent 目录上的草稿活动标记：workspace 清理据此保活。"""
        try:
            agent_fd = self._open_parts(self._agent_parts(draft), create=True)
        except UnsafePathError as exc:
            raise invalid_path(draft.key) from exc
        try:
            try:
                marker_fd = os.open(
                    DRAFT_ACTIVITY_MARKER,
                    os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o644,
                    dir_fd=agent_fd,
                )
                os.close(marker_fd)
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ENOTDIR, errno.EISDIR}:
                    raise invalid_path(DRAFT_ACTIVITY_MARKER) from exc
                raise
        finally:
            os.close(agent_fd)

    def read(self, draft: SkillDraft, raw_path: str) -> DraftFile | dict[str, Any]:
        relative = normalize_relative_path(raw_path, allow_empty=True)
        if not relative.parts:
            try:
                draft_fd = self._open_draft_dir(draft)
            except FileNotFoundError:
                raise storage_missing(draft, "") from None
            try:
                entries = self._entries_from_fd(draft, relative, draft_fd)
            finally:
                os.close(draft_fd)
            return {"type": "directory", "path": "", "entries": entries}

        try:
            parent_fd, name = self._open_parent(draft, relative)
        except FileNotFoundError:
            raise file_not_found(draft, relative.as_posix()) from None
        try:
            data = self._read_entry(draft, relative, parent_fd, name)
            if isinstance(data, list):
                return {"type": "directory", "path": relative.as_posix(), "entries": data}
        finally:
            os.close(parent_fd)
        try:
            content = data.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            content = base64.b64encode(data).decode("ascii")
            encoding = "base64"
        return DraftFile(path=relative.as_posix(), content=content, encoding=encoding, size=len(data))

    def _read_entry(
        self,
        draft: SkillDraft,
        relative: PurePosixPath,
        parent_fd: int,
        name: str,
    ) -> bytes | list[dict[str, Any]]:
        try:
            fd = open_file_at(parent_fd, name)
        except FileNotFoundError:
            raise file_not_found(draft, relative.as_posix()) from None
        except UnsafePathError as exc:
            raise invalid_path(relative.as_posix()) from exc
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            os.close(fd)
            try:
                child_fd = open_dir_at(parent_fd, name)
            except UnsafePathError as exc:
                raise invalid_path(relative.as_posix()) from exc
            try:
                return self._entries_from_fd(draft, relative, child_fd)
            finally:
                os.close(child_fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            raise invalid_path(relative.as_posix())
        with os.fdopen(fd, "rb") as stream:
            return stream.read()

    def write(self, draft: SkillDraft, raw_path: str, content: str) -> int:
        return self.write_bytes(draft, raw_path, content.encode("utf-8"))

    def write_bytes(self, draft: SkillDraft, raw_path: str, data: bytes) -> int:
        relative = normalize_relative_path(raw_path)
        if len(data) > self.file_max_bytes:
            raise AppError(
                ErrorCode.DRAFT_QUOTA_EXCEEDED,
                data={"reason": "FILE_TOO_LARGE", "path": relative.as_posix()},
            )
        parent_fd, name = self._open_parent(draft, relative, create=True)
        try:
            try:
                info = stat_at(parent_fd, name)
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISLNK(info.st_mode) or stat.S_ISDIR(info.st_mode):
                    raise invalid_path(raw_path)
            write_bytes_at(parent_fd, name, data)
        finally:
            os.close(parent_fd)
        self.touch_activity(draft)
        return len(data)

    def remove_file(self, draft: SkillDraft, raw_path: str) -> int:
        relative = normalize_relative_path(raw_path)
        try:
            parent_fd, name = self._open_parent(draft, relative)
        except FileNotFoundError:
            raise file_not_found(draft, relative.as_posix()) from None
        try:
            try:
                info = stat_at(parent_fd, name)
            except FileNotFoundError:
                raise file_not_found(draft, relative.as_posix()) from None
            if stat.S_ISLNK(info.st_mode):
                raise invalid_path(raw_path)
            if stat.S_ISDIR(info.st_mode):
                raise file_not_found(draft, relative.as_posix())
            if not stat.S_ISREG(info.st_mode):
                raise invalid_path(raw_path)
            size = info.st_size
            unlink_at(parent_fd, name)
        finally:
            os.close(parent_fd)
        self._prune_empty_dirs(draft, relative.parts[:-1])
        self.touch_activity(draft)
        return size

    def remove_draft(self, draft: SkillDraft) -> None:
        parts = self._draft_parts(draft)
        try:
            parent_fd = self._open_parts(parts[:-1], create=False)
        except FileNotFoundError:
            parent_fd = None
        except UnsafePathError as exc:
            raise invalid_path(draft.key) from exc
        if parent_fd is not None:
            try:
                try:
                    info = stat_at(parent_fd, parts[-1])
                except FileNotFoundError:
                    pass
                else:
                    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                        raise invalid_path(draft.key)
                    shutil.rmtree(parts[-1], dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
        self._remove_test_data(draft)

    def _remove_test_data(self, draft: SkillDraft) -> None:
        try:
            agent_fd = self._open_parts(self._agent_parts(draft), create=False)
        except FileNotFoundError:
            return
        except UnsafePathError as exc:
            raise invalid_path(draft.key) from exc
        try:
            try:
                tests_fd = open_dir_at(agent_fd, _TEST_DATA_DIR)
            except FileNotFoundError:
                return
            except UnsafePathError as exc:
                raise invalid_path(draft.key) from exc
            try:
                name = str(uuid.UUID(str(draft.id)))
                try:
                    info = stat_at(tests_fd, name)
                except FileNotFoundError:
                    return
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                    raise invalid_path(draft.key)
                shutil.rmtree(name, dir_fd=tests_fd)
            finally:
                os.close(tests_fd)
        finally:
            os.close(agent_fd)

    def existing_size(self, draft: SkillDraft, raw_path: str) -> int | None:
        relative = normalize_relative_path(raw_path)
        try:
            parent_fd, name = self._open_parent(draft, relative)
        except FileNotFoundError:
            return None
        try:
            try:
                info = stat_at(parent_fd, name)
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(info.st_mode):
                raise invalid_path(raw_path)
            if not stat.S_ISREG(info.st_mode):
                return None
            return info.st_size
        finally:
            os.close(parent_fd)

    def restore_zip(self, draft: SkillDraft, data: bytes) -> None:
        """从已提交制品还原缺失的草稿目录；先完整校验再原子换入。"""
        members = self._read_restore_members(data)
        parts = self._draft_parts(draft)
        try:
            parent_fd = self._open_parts(parts[:-1], create=True)
        except UnsafePathError as exc:
            raise invalid_path(draft.key) from exc
        staging_name: str | None = None
        try:
            try:
                info = stat_at(parent_fd, parts[-1])
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                    raise invalid_path(draft.key)
                # 并发请求已恢复或创建了目录：保留现有内容，丢弃本次副本。
                return
            staging_name = self._make_staging_dir(parent_fd, draft.key)
            self._write_restore_members(parent_fd, staging_name, members)
            try:
                os.rename(
                    staging_name, parts[-1], src_dir_fd=parent_fd, dst_dir_fd=parent_fd
                )
            except OSError:
                try:
                    info = stat_at(parent_fd, parts[-1])
                except FileNotFoundError:
                    raise
                if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                    return
                raise
            staging_name = None
        finally:
            if staging_name is not None:
                shutil.rmtree(staging_name, dir_fd=parent_fd, ignore_errors=True)
            os.close(parent_fd)
        self.touch_activity(draft)

    @staticmethod
    def _make_staging_dir(parent_fd: int, key: str) -> str:
        for _ in range(10):
            name = f".restore-{key}-{secrets.token_hex(8)}"
            try:
                os.mkdir(name, 0o700, dir_fd=parent_fd)
                return name
            except FileExistsError:
                continue
        raise FileExistsError(f"could not allocate a staging directory for draft {key}")

    def _write_restore_members(
        self,
        parent_fd: int,
        staging_name: str,
        members: list[tuple[PurePosixPath, bytes]],
    ) -> None:
        staging_fd = open_dir_at(parent_fd, staging_name)
        try:
            for relative, payload in members:
                fd = staging_fd
                owns_fd = False
                try:
                    for part in relative.parts[:-1]:
                        next_fd = open_dir_at(fd, part, create=True)
                        if owns_fd:
                            os.close(fd)
                        fd = next_fd
                        owns_fd = True
                    write_bytes_at(fd, relative.parts[-1], payload)
                finally:
                    if owns_fd:
                        os.close(fd)
        finally:
            os.close(staging_fd)

    def _read_restore_members(self, data: bytes) -> list[tuple[PurePosixPath, bytes]]:
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise DraftRestoreError("ARTIFACT_INVALID") from exc
        members: list[tuple[PurePosixPath, bytes]] = []
        seen: set[str] = set()
        total = 0
        with archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise DraftRestoreError("ARTIFACT_SYMLINK")
                try:
                    relative = normalize_relative_path(info.filename)
                except AppError as exc:
                    raise DraftRestoreError("ARTIFACT_PATH_INVALID") from exc
                key = relative.as_posix()
                if key in seen:
                    raise DraftRestoreError("ARTIFACT_DUPLICATE_PATH")
                seen.add(key)
                if info.file_size > self.file_max_bytes:
                    raise DraftRestoreError("ARTIFACT_FILE_TOO_LARGE")
                total += info.file_size
                if len(members) >= self.file_limit or total > self.quota_bytes:
                    raise DraftRestoreError("ARTIFACT_QUOTA_EXCEEDED")
                try:
                    payload = archive.read(info)
                except (RuntimeError, NotImplementedError) as exc:
                    raise DraftRestoreError("ARTIFACT_INVALID") from exc
                members.append((relative, payload))
        if not members:
            raise DraftRestoreError("ARTIFACT_EMPTY")
        return members

    def export_zip(self, draft: SkillDraft) -> bytes:
        try:
            draft_fd = self._open_draft_dir(draft)
        except FileNotFoundError:
            raise storage_missing(draft, "") from None
        buffer = _ZipBuffer()
        try:
            for relative, payload in self._iter_files(relative=PurePosixPath(), dir_fd=draft_fd):
                info = zipfile.ZipInfo(relative.as_posix(), date_time=ZIP_FIXED_TIMESTAMP)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                buffer.writestr(info, payload)
        finally:
            os.close(draft_fd)
        return buffer.bytes()

    def _iter_files(
        self, *, relative: PurePosixPath, dir_fd: int
    ) -> Iterator[tuple[PurePosixPath, bytes]]:
        with os.scandir(dir_fd) as iterator:
            children = sorted(iterator, key=lambda item: item.name)
        for child in children:
            child_relative = relative / child.name
            if child.is_symlink():
                raise invalid_path(child_relative.as_posix())
            info = child.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                try:
                    child_fd = open_dir_at(dir_fd, child.name)
                except UnsafePathError as exc:
                    raise invalid_path(child_relative.as_posix()) from exc
                try:
                    yield from self._iter_files(relative=child_relative, dir_fd=child_fd)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(info.st_mode):
                yield child_relative, read_bytes_at(dir_fd, child.name)
            else:
                raise invalid_path(child_relative.as_posix())

    def _entries_from_fd(
        self, draft: SkillDraft, relative: PurePosixPath, dir_fd: int
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        with os.scandir(dir_fd) as iterator:
            children = sorted(iterator, key=lambda item: item.name)
        for child in children:
            child_relative = relative / child.name
            if child.is_symlink():
                raise invalid_path(child_relative.as_posix())
            info = child.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                entry_type, size = "directory", 0
            elif stat.S_ISREG(info.st_mode):
                entry_type, size = "file", info.st_size
            else:
                raise invalid_path(child_relative.as_posix())
            entries.append(
                {
                    "name": child.name,
                    "path": child_relative.as_posix(),
                    "type": entry_type,
                    "size": size,
                }
            )
        return entries

    def _prune_empty_dirs(self, draft: SkillDraft, parent_parts: tuple[str, ...]) -> None:
        for depth in range(len(parent_parts), 0, -1):
            prefix = (*self._draft_parts(draft), *parent_parts[:depth])
            try:
                parent_fd = self._open_parts(prefix[:-1], create=False)
            except (FileNotFoundError, UnsafePathError):
                return
            try:
                os.rmdir(prefix[-1], dir_fd=parent_fd)
            except OSError:
                return
            finally:
                os.close(parent_fd)


class _ZipBuffer:
    """小包装：把 zip 写到内存，避免调用方直接管理 BytesIO 生命周期。"""

    def __init__(self) -> None:
        self._stream = io.BytesIO()
        self._archive = zipfile.ZipFile(self._stream, "w", zipfile.ZIP_DEFLATED)

    def writestr(self, info: zipfile.ZipInfo, data: bytes) -> None:
        self._archive.writestr(info, data)

    def bytes(self) -> bytes:
        self._archive.close()
        return self._stream.getvalue()
