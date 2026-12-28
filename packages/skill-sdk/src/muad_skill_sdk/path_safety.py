"""共享路径安全原语：从受信根逐级拒绝 symlink，并提供基于 dir_fd 的安全打开/写入。"""

from __future__ import annotations

import errno
import os
import secrets
import stat
from collections.abc import Iterable
from pathlib import Path

_OPEN_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
_OPEN_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
_UNSAFE_ERRNOS = frozenset({errno.ELOOP, errno.ENOTDIR})


class UnsafePathError(ValueError):
    """目标路径包含 symlink、越界或形状不符合受信根。"""


def canonical_root(root: Path | str) -> Path:
    """只对受信根做一次 resolve；根本身允许是部署侧的符号链接。"""
    return Path(root).expanduser().resolve(strict=True)


def _checked_name(value: str | os.PathLike[str]) -> str:
    text = os.fspath(value)
    if not text or text in {".", ".."} or "/" in text or "\\" in text or "\x00" in text:
        raise UnsafePathError(f"invalid path component: {value!r}")
    return text


def _checked_parts(parts: Iterable[str | os.PathLike[str]]) -> tuple[str, ...]:
    return tuple(_checked_name(part) for part in parts)


def assert_no_symlink_chain(
    root: Path | str,
    target: Path | str,
    *,
    require_target: bool = False,
) -> Path:
    """从 canonical root 到 target 逐级 lstat；任一已存在组件是 symlink 即拒绝。

    `require_target=True` 用于输出目录等必须存在的目标；写入允许最后几级
    尚不存在，但已存在的祖先仍必须不是 symlink。
    """
    trusted = canonical_root(root)
    root_path = Path(root).expanduser()
    candidate = Path(target)
    try:
        if candidate.is_absolute():
            try:
                relative = candidate.relative_to(root_path)
            except ValueError:
                relative = candidate.relative_to(trusted)
        else:
            relative = candidate
    except ValueError as exc:
        raise UnsafePathError(f"path escapes trusted root: {candidate}") from exc
    current = trusted
    for part in relative.parts:
        if part in {"", ".", ".."}:
            raise UnsafePathError(f"invalid path component: {part!r}")
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            if require_target:
                raise FileNotFoundError(current) from None
            return candidate
        if stat.S_ISLNK(mode):
            raise UnsafePathError(f"symlink component rejected: {current}")
    return candidate


def _open_component(parent_fd: int, name: str, flags: int) -> int:
    try:
        return os.open(name, flags, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno in _UNSAFE_ERRNOS:
            raise UnsafePathError(f"symlink or non-directory component rejected: {name}") from exc
        raise


def open_dir_at(parent_fd: int, name: str, *, create: bool = False) -> int:
    """打开 parent_fd 下的子目录，不跟随 symlink；调用方负责关闭返回的 fd。"""
    name = _checked_name(name)
    if create:
        try:
            os.mkdir(name, 0o755, dir_fd=parent_fd)
        except FileExistsError:
            pass
    return _open_component(parent_fd, name, _OPEN_DIR_FLAGS | os.O_NOFOLLOW)


def open_dir_no_follow(
    root: Path | str,
    parts: Iterable[str | os.PathLike[str]],
    *,
    create: bool = False,
) -> int:
    """从受信根逐级打开目录，不跟随任何 symlink；返回调用方负责关闭的 fd。"""
    trusted = canonical_root(root)
    fd = os.open(trusted, _OPEN_DIR_FLAGS)
    try:
        for part in _checked_parts(parts):
            next_fd = open_dir_at(fd, part, create=create)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_file_at(parent_fd: int, name: str, *, flags: int = _OPEN_FILE_FLAGS) -> int:
    """打开 parent_fd 下的文件，拒绝最终组件是 symlink；调用方负责关闭 fd。"""
    return _open_component(parent_fd, _checked_name(name), flags | os.O_NOFOLLOW)


def open_file_no_follow(
    root: Path | str,
    parts: Iterable[str | os.PathLike[str]],
    *,
    flags: int = _OPEN_FILE_FLAGS,
) -> int:
    """从受信根逐级打开文件，拒绝任何 symlink 组件；调用方负责关闭 fd。"""
    checked = _checked_parts(parts)
    if not checked:
        raise UnsafePathError("file path is empty")
    parent_fd = open_dir_no_follow(root, checked[:-1])
    try:
        return open_file_at(parent_fd, checked[-1], flags=flags)
    finally:
        os.close(parent_fd)


def stat_at(parent_fd: int, name: str) -> os.stat_result:
    """lstat parent_fd 下的单个组件；不跟随 symlink。"""
    return os.stat(_checked_name(name), dir_fd=parent_fd, follow_symlinks=False)


def unlink_at(parent_fd: int, name: str) -> None:
    os.unlink(_checked_name(name), dir_fd=parent_fd)


def read_bytes_at(parent_fd: int, name: str) -> bytes:
    fd = open_file_at(parent_fd, name)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise UnsafePathError(f"not a regular file: {name}")
        return stream.read()


def write_stream_at(
    parent_fd: int,
    name: str,
    source_stream: object,
    *,
    chunk_bytes: int = 1024 * 1024,
    mode: int = 0o644,
) -> None:
    """逐块复制流到同目录临时文件，fsync 后 `os.replace`；不整文件进内存。"""
    if chunk_bytes < 1:
        raise ValueError("chunk_bytes must be positive")
    name = _checked_name(name)
    temp_name = ""
    descriptor = -1
    for _ in range(10):
        temp_name = f".tmp-{secrets.token_hex(8)}"
        try:
            descriptor = os.open(
                temp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                mode,
                dir_fd=parent_fd,
            )
            break
        except FileExistsError:
            continue
    if descriptor < 0:
        raise FileExistsError(f"could not allocate a temporary file next to {name}")
    try:
        with os.fdopen(descriptor, "wb") as target:
            while chunk := source_stream.read(chunk_bytes):  # type: ignore[attr-defined]
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    except BaseException:
        try:
            os.unlink(temp_name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        raise


def write_bytes_at(parent_fd: int, name: str, data: bytes, *, mode: int = 0o644) -> None:
    """同目录临时文件 + `os.replace` 原子写入；目标已存在时整体替换。"""
    from io import BytesIO

    write_stream_at(parent_fd, name, BytesIO(data), mode=mode)


def copy_file_into_dir_no_follow(
    destination: Path | str,
    relative_parts: Iterable[str | os.PathLike[str]],
    source_path: Path | str,
    *,
    chunk_bytes: int = 1024 * 1024,
) -> None:
    """在受信根下逐级不跟随 symlink 打开目标目录，再用有界流复制文件。"""
    parts = _checked_parts(relative_parts)
    if not parts:
        raise UnsafePathError("file path is empty")
    directory_fd = open_dir_no_follow(destination, parts[:-1], create=True)
    try:
        flags = _OPEN_FILE_FLAGS | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            source_fd = os.open(Path(source_path), flags)
        except OSError as exc:
            if exc.errno in _UNSAFE_ERRNOS:
                raise UnsafePathError(f"unsafe source path rejected: {source_path}") from exc
            raise
        source = None
        try:
            info = os.fstat(source_fd)
            if not stat.S_ISREG(info.st_mode):
                raise UnsafePathError(f"source is not a regular file: {source_path}")
            source = os.fdopen(source_fd, "rb")
            source_fd = -1
            write_stream_at(directory_fd, parts[-1], source, chunk_bytes=chunk_bytes)
        finally:
            if source is not None:
                source.close()
            elif source_fd >= 0:
                os.close(source_fd)
    finally:
        os.close(directory_fd)


__all__ = [
    "copy_file_into_dir_no_follow",
    "UnsafePathError",
    "assert_no_symlink_chain",
    "canonical_root",
    "open_dir_at",
    "open_dir_no_follow",
    "open_file_at",
    "open_file_no_follow",
    "read_bytes_at",
    "stat_at",
    "unlink_at",
    "write_bytes_at",
    "write_stream_at",
]
