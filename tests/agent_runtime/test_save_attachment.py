"""`save_attachment_to_workspace`：把 chat 附件字节落成本地 workspace 文件。

覆盖四件事（TASK-005 / FX-03）：
1. 写入后的文件字节与源 artifact **逐字节一致**（含 `\\x00` 的二进制）；
2. 非法 / 不存在的 `artifact_id` 报错；
3. `path` 越界（`..` / 绝对路径）被拒绝且**不落盘**；
4. 工具已注册且能力含 `WORKSPACE`。

**不依赖外部 Postgres**：用一个假 session 只回放 `_load` 需要的行，用一个 tmp 目录里的真实
`NfsArtifactStore` 播种字节——被测的读取、路径安全、落盘、校验全部是真代码。
"""

from __future__ import annotations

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
    AttachmentToolError,
    AttachmentToolSet,
)
from muad_agent_tools.runtime.attachments import SAVE_ATTACHMENT_TO_WORKSPACE_TOOL
from muad_artifact_store import NfsArtifactStore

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


def _row(*, storage_key: str, size: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        is_deleted=False,
        storage_key=storage_key,
        media_type="application/octet-stream",
        size=size,
        version=1,
        checksum="sha256:" + "a" * 64,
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
    row = _row(storage_key=storage_key, size=len(payload))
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
    row = _row(storage_key=storage_key, size=len(payload))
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
    row = _row(storage_key=storage_key, size=len(payload))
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
