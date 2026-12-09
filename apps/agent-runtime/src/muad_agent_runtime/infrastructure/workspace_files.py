"""Workspace-relative file operations for user-confirmed cleanup on Linux."""
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TypedDict

from muad_agent_core.sandbox.workspace import WorkspaceUnavailable

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def open_directory(root: Path, relative: str) -> Iterator[int]:
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or "\x00" in relative:
        raise WorkspaceUnavailable("invalid workspace path")
    with ExitStack() as stack:
        fd = os.open(root, DIR_FLAGS)
        stack.callback(os.close, fd)
        for component in path.parts:
            fd = os.open(component, DIR_FLAGS, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


@dataclass(frozen=True)
class FileStamp:
    path: str
    size: int
    mtime_ns: int
    ctime_ns: int
    device: int
    inode: int


def stamp(parent: int, name: str, path: str) -> FileStamp:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise WorkspaceUnavailable("selection must be a regular file")
    return FileStamp(path, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino)


def snapshot_file(root: Path, relative: str) -> FileStamp:
    path = PurePosixPath(relative)
    if path.name in {"", ".", ".."}:
        raise WorkspaceUnavailable("invalid file")
    with open_directory(root, str(path.parent)) as parent:
        return stamp(parent, path.name, relative)


def delete_confirmed(root: Path, expected: FileStamp) -> str:
    path = PurePosixPath(expected.path)
    try:
        with open_directory(root, str(path.parent)) as parent:
            if stamp(parent, path.name, expected.path) != expected:
                return "changed"
            os.unlink(path.name, dir_fd=parent)
            return "deleted"
    except FileNotFoundError:
        return "absent"
    except (OSError, WorkspaceUnavailable):
        return "unavailable"


def directory_bytes(fd: int) -> int:
    def failed(exc: OSError) -> None:
        raise exc

    total = 0
    for _, dirs, files, current in os.fwalk(".", dir_fd=fd, onerror=failed):
        for name in (*dirs, *files):
            info = os.stat(name, dir_fd=current, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                total += info.st_size
    return total


class DirectoryItem(TypedDict):
    path: str
    size: int
    kind: str
    modified_ns: int


def list_directory(root: Path, relative: str) -> list[DirectoryItem]:
    rows: list[DirectoryItem] = []
    with open_directory(root, relative) as parent:
        for name in os.listdir(parent):
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            path = str(PurePosixPath(relative, name))
            if stat.S_ISDIR(info.st_mode):
                with open_directory(root, path) as child:
                    size = directory_bytes(child)
                kind = "directory"
            elif stat.S_ISREG(info.st_mode):
                size, kind = info.st_size, "file"
            else:
                continue
            rows.append(DirectoryItem(path=path, size=size, kind=kind, modified_ns=info.st_mtime_ns))
    return sorted(rows, key=lambda row: (-row["size"], row["path"]))
