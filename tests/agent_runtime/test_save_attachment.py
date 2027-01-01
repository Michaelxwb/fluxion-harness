"""`save_attachment_to_workspace`：把 chat 附件字节落成本地 workspace 文件。

覆盖附件落盘、同内容复用和安全边界（TASK-005 / FX-03）。
1. 写入后的文件字节与源 artifact **逐字节一致**（含 `\\x00` 的二进制）；
2. 非法 / 不存在的 `artifact_id` 报错；
3. `path` 越界（`..` / 绝对路径）被拒绝且**不落盘**；
4. 工具已注册且能力含 `WORKSPACE`。

**不依赖外部 Postgres**：用一个假 session 只回放 `_load` 需要的行，用一个 tmp 目录里的真实
`NfsArtifactStore` 播种字节——被测的读取、路径安全、落盘、校验全部是真代码。
"""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_core.skill import checksum_file
from muad_agent_core.tools import ToolCall, ToolCapability, ToolRegistry
from muad_agent_runtime.application.attachments import tools
from muad_agent_runtime.application.attachments.tools import (
    ATTACHMENT_NOT_FOUND,
    ATTACHMENT_PATH_INVALID,
    ATTACHMENT_TOO_LARGE,
    ATTACHMENT_WRITE_UNAVAILABLE,
    AttachmentToolError,
    AttachmentToolSet,
)
from muad_agent_tools.runtime.attachments import SAVE_ATTACHMENT_TO_WORKSPACE_TOOL
from muad_artifact_store import NfsArtifactStore

pytestmark = [pytest.mark.no_datastore, pytest.mark.contract]

TENANT = "tenant-a"


class _Result:
    """`session.execute(...)` 的返回值：只需要 `scalar_one_or_none()`。"""

    def __init__(self, row: Any) -> None:
        self._row = row

    def scalar_one_or_none(self) -> Any:
        return self._row


class _Session:
    def __init__(self, row: Any) -> None:
        self._row = row

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def execute(self, _stmt: sa.Select[Any]) -> _Result:
        return _Result(self._row)


class _SessionFactory:
    def __init__(self, row: Any) -> None:
        self._row = row

    def __call__(self) -> _Session:
        return _Session(self._row)


def _row(storage_key: str, data: bytes) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        is_deleted=False,
        storage_key=storage_key,
        media_type="application/octet-stream",
        size=len(data),
        version=1,
        checksum="sha256:" + hashlib.sha256(data).hexdigest(),
        metadata_json={"filename": "material.bin"},
    )


def _toolset(
    *,
    artifact_root: Path,
    workspace: Path,
    row: Any,
    user_id: uuid.UUID | None = None,
) -> AttachmentToolSet:
    return AttachmentToolSet(
        session_factory=lambda: _SessionFactory(row),  # type: ignore[arg-type]
        artifact_root=str(artifact_root),
        tenant_id=TENANT,
        run_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        user_id=user_id if user_id is not None else uuid.uuid4(),
        agent_id=uuid.uuid4(),
        workspace_dir=workspace,
    )


def _seed(artifact_root: Path, storage_key: str, payload: bytes) -> None:
    NfsArtifactStore(artifact_root).write(storage_key, payload)


@pytest.fixture
def artifact_root(tmp_path: Path) -> Path:
    root = tmp_path / "artifacts"
    root.mkdir()
    return root


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


@pytest.mark.asyncio
async def test_writes_exact_binary_bytes_matching_source(artifact_root: Path, workspace: Path) -> None:
    storage_key = "inbound/material.bin"
    payload = b"\x00\x01\x02bin\x00ary\xff\xfe\x00tail"
    _seed(artifact_root, storage_key, payload)
    row = _row(storage_key, payload)
    toolset = _toolset(artifact_root=artifact_root, workspace=workspace, row=row)

    result = await toolset.save_attachment_to_workspace(
        {"artifact_id": str(row.id), "path": "outputs/received/material.bin"},
        call=ToolCall(call_id="c1", name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL),
    )

    target = workspace / "outputs/received/material.bin"
    assert target.is_file()
    assert target.read_bytes() == payload  # 二进制逐字节一致（含 \x00）
    assert str(row.id) in result.content
    assert "workspace:outputs/received/material.bin" in result.content
    assert str(len(payload)) in result.content
    assert checksum_file(target) in result.content


@pytest.mark.asyncio
async def test_same_size_corrupt_source_is_not_published(artifact_root: Path, workspace: Path) -> None:
    row = _row("inbound/material.bin", b"original")
    _seed(artifact_root, row.storage_key, b"tampered")
    toolset = _toolset(artifact_root=artifact_root, workspace=workspace, row=row)

    with pytest.raises(AttachmentToolError) as caught:
        await toolset.save_attachment_to_workspace(
            {"artifact_id": str(row.id), "path": "material.bin"},
            call=ToolCall(call_id="c1", name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL),
        )

    assert caught.value.code == ATTACHMENT_NOT_FOUND
    assert not list(workspace.iterdir())


@pytest.mark.asyncio
async def test_same_file_reused_without_source_io_or_overwrite(artifact_root: Path, workspace: Path) -> None:
    payload = b"original"
    row = _row("inbound/example.bin", payload)
    _seed(artifact_root, row.storage_key, payload)
    toolset = _toolset(artifact_root=artifact_root, workspace=workspace, row=row)
    arguments = {"artifact_id": str(row.id), "path": "same.bin"}
    target = workspace / "same.bin"

    async def save(call_id: str) -> str:
        call = ToolCall(call_id=call_id, name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL)
        return (await toolset.save_attachment_to_workspace(arguments, call=call)).content

    first = await save("c1")
    original = target.stat()
    (artifact_root / row.storage_key).unlink()
    assert await save("c2") == first
    assert target.stat().st_ino == original.st_ino
    assert target.stat().st_mtime_ns == original.st_mtime_ns
    target.write_bytes(b"changed!")
    with pytest.raises(AttachmentToolError) as caught:
        await save("c3")
    assert caught.value.code == ATTACHMENT_WRITE_UNAVAILABLE
    assert target.read_bytes() == b"changed!"


@pytest.mark.parametrize("winner", [b"original", b"changed!"])
def test_publish_race_preserves_winner_and_cleans_temp(workspace: Path, winner: bytes) -> None:
    # 模拟首次检查后、独占发布前，另一个写入者已经成功发布。
    target = workspace / "raced.bin"
    target.write_bytes(winner)
    inode = target.stat().st_ino
    data = b"original"
    digest = hashlib.sha256(data).hexdigest()
    parent = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if winner == data:
            tools._write_workspace_bytes(parent, target.name, data, digest)
        else:
            with pytest.raises(AttachmentToolError) as caught:
                tools._write_workspace_bytes(parent, target.name, data, digest)
            assert caught.value.code == ATTACHMENT_WRITE_UNAVAILABLE
    finally:
        os.close(parent)

    assert target.stat().st_ino == inode
    assert target.read_bytes() == winner
    assert list(workspace.iterdir()) == [target]


@pytest.mark.asyncio
async def test_short_write_fails_without_leaving_a_file(
    artifact_root: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"short-write-check"
    row = _row("inbound/short.bin", payload)
    _seed(artifact_root, row.storage_key, payload)
    toolset = _toolset(artifact_root=artifact_root, workspace=workspace, row=row)
    real_write = tools.os.write

    def short_write(fd: int, data: bytes) -> int:
        return real_write(fd, data[:-1] if data == payload else data)

    monkeypatch.setattr(tools.os, "write", short_write)
    with pytest.raises(AttachmentToolError) as caught:
        await toolset.save_attachment_to_workspace(
            {"artifact_id": str(row.id), "path": "short.bin"},
            call=ToolCall(call_id="c3", name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL),
        )

    assert caught.value.code == ATTACHMENT_WRITE_UNAVAILABLE
    assert not list(workspace.iterdir())


@pytest.mark.parametrize("kind", ["leaf", "parent", "fifo"])
@pytest.mark.asyncio
async def test_workspace_rejects_unsafe_targets(
    artifact_root: Path, workspace: Path, kind: str
) -> None:
    row = _row("inbound/link.bin", b"payload")
    outside = artifact_root / "outside.bin"
    outside.write_bytes(b"payload")
    if kind == "parent":
        (workspace / "link").symlink_to(artifact_root, target_is_directory=True)
    elif kind == "leaf":
        (workspace / "link").symlink_to(outside)
    else:
        os.mkfifo(workspace / "link")
    toolset = _toolset(artifact_root=artifact_root, workspace=workspace, row=row)

    with pytest.raises(AttachmentToolError) as caught:
        await toolset.save_attachment_to_workspace(
            {"artifact_id": str(row.id), "path": "link/outside.bin" if kind == "parent" else "link"},
            call=ToolCall(call_id="c4", name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL),
        )
    assert caught.value.code == (ATTACHMENT_WRITE_UNAVAILABLE if kind == "fifo" else ATTACHMENT_PATH_INVALID)
    assert outside.read_bytes() == b"payload"


@pytest.mark.asyncio
async def test_directory_target_is_rejected_and_closed(
    artifact_root: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _row("inbound/material.bin", b"payload")
    (workspace / "directory").mkdir()
    toolset = _toolset(artifact_root=artifact_root, workspace=workspace, row=row)
    real_open = tools.open_file_at
    opened: list[int] = []

    def track_open(parent: int, name: str, *, flags: int) -> int:
        fd = real_open(parent, name, flags=flags)
        opened.append(fd)
        return fd

    monkeypatch.setattr(tools, "open_file_at", track_open)
    with pytest.raises(AttachmentToolError) as caught:
        await toolset.save_attachment_to_workspace(
            {"artifact_id": str(row.id), "path": "directory"},
            call=ToolCall(call_id="c1", name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL),
        )

    assert caught.value.code == ATTACHMENT_WRITE_UNAVAILABLE
    assert len(opened) == 1
    with pytest.raises(OSError):
        os.fstat(opened[0])


@pytest.mark.asyncio
async def test_invalid_artifact_id_is_rejected(artifact_root: Path, workspace: Path) -> None:
    toolset = _toolset(artifact_root=artifact_root, workspace=workspace, row=None)

    with pytest.raises(AttachmentToolError) as caught:
        await toolset.save_attachment_to_workspace(
            {"artifact_id": "not-a-uuid", "path": "out.bin"},
            call=ToolCall(call_id="c2", name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL),
        )

    assert caught.value.code == ATTACHMENT_NOT_FOUND
    assert not (workspace / "out.bin").exists()


@pytest.mark.asyncio
async def test_missing_artifact_id_is_rejected(artifact_root: Path, workspace: Path) -> None:
    # `_load` 拿不到行（None）⇒ 按「不存在或不可访问」处理。
    toolset = _toolset(artifact_root=artifact_root, workspace=workspace, row=None)

    with pytest.raises(AttachmentToolError) as caught:
        await toolset.save_attachment_to_workspace(
            {"artifact_id": str(uuid.uuid4()), "path": "out.bin"},
            call=ToolCall(call_id="c3", name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL),
        )

    assert caught.value.code == ATTACHMENT_NOT_FOUND
    assert not (workspace / "out.bin").exists()


@pytest.mark.parametrize(
    "path",
    ["../evil.bin", "/abs/evil.bin", "nested/../../evil.bin", "..\\evil.bin", ""],
)
@pytest.mark.asyncio
async def test_path_escape_is_rejected_and_nothing_is_written(
    artifact_root: Path, workspace: Path, path: str
) -> None:
    storage_key = "inbound/material.bin"
    payload = b"payload"
    _seed(artifact_root, storage_key, payload)
    row = _row(storage_key, payload)
    toolset = _toolset(artifact_root=artifact_root, workspace=workspace, row=row)

    with pytest.raises(AttachmentToolError) as caught:
        await toolset.save_attachment_to_workspace(
            {"artifact_id": str(row.id), "path": path},
            call=ToolCall(call_id="c4", name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL),
        )

    assert caught.value.code == ATTACHMENT_PATH_INVALID
    # 越界路径不得在 workspace 之外落盘。
    assert not (workspace.parent / "evil.bin").exists()
    assert not Path("/abs/evil.bin").exists()


@pytest.mark.asyncio
async def test_rejects_artifact_over_size_limit(
    artifact_root: Path,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tools, "MAX_SAVE_BYTES", 8)
    storage_key = "inbound/big.bin"
    payload = b"0123456789abcdef"  # 16 字节 > 8
    _seed(artifact_root, storage_key, payload)
    row = _row(storage_key, payload)
    toolset = _toolset(artifact_root=artifact_root, workspace=workspace, row=row)

    with pytest.raises(AttachmentToolError) as caught:
        await toolset.save_attachment_to_workspace(
            {"artifact_id": str(row.id), "path": "big.bin"},
            call=ToolCall(call_id="c5", name=SAVE_ATTACHMENT_TO_WORKSPACE_TOOL),
        )

    assert caught.value.code == ATTACHMENT_TOO_LARGE
    assert not (workspace / "big.bin").exists()


def test_tool_is_registered_with_workspace_capability(artifact_root: Path, workspace: Path) -> None:
    registry = ToolRegistry()
    _toolset(artifact_root=artifact_root, workspace=workspace, row=None).register(registry)

    definition = registry.get(SAVE_ATTACHMENT_TO_WORKSPACE_TOOL)
    assert ToolCapability.WORKSPACE in definition.capabilities
    schema = definition.input_schema
    assert set(schema["properties"]) == {"artifact_id", "path"}
    assert set(schema["required"]) == {"artifact_id", "path"}


def test_tool_is_absent_without_a_workspace(artifact_root: Path) -> None:
    registry = ToolRegistry()
    AttachmentToolSet(
        session_factory=lambda: _SessionFactory(None),  # type: ignore[arg-type]
        artifact_root=str(artifact_root),
        tenant_id=TENANT,
    ).register(registry)

    assert SAVE_ATTACHMENT_TO_WORKSPACE_TOOL not in {item.name for item in registry.list()}
