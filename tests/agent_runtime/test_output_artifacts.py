from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest
from muad_agent_runtime.application.attachments.output_service import (
    OutputArtifactError,
    OutputArtifactWriter,
    OutputScope,
    SkillOutputArtifactRegistrar,
)
from muad_agent_runtime.application.attachments.tools import resolve_workspace_file
from muad_agent_runtime.infrastructure.db import get_session_factory
from sqlalchemy.exc import DBAPIError

from agent_runtime.conftest import TenantContext
from agent_runtime.test_attachment_tools import _seed_run


class _AddFailsSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    def add(self, row) -> None:
        del row
        raise DBAPIError("INSERT", {}, Exception("db down"))


async def test_database_failure_removes_written_artifact(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    writer = OutputArtifactWriter(
        artifact_root=tmp_path,
        session_factory=get_session_factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    original = OutputArtifactWriter._insert_values

    def failing_values(row):
        values = original(row)
        values["tenant_id"] = "x" * 100
        return values

    monkeypatch.setattr(writer, "_insert_values", failing_values)
    with pytest.raises(DBAPIError):
        await writer.save(b"payload", filename="a.zip", media_type="application/zip", kind="OTHER")
    assert not any(path.is_file() for path in tmp_path.rglob("*"))


async def test_missing_run_cannot_create_output(tmp_path: Path) -> None:
    writer = OutputArtifactWriter(
        artifact_root=tmp_path,
        session_factory=get_session_factory,
        scope=OutputScope("tenant", None, uuid.uuid4()),
    )
    with pytest.raises(OutputArtifactError) as error:
        await writer.save(b"x", filename="a.zip", media_type="application/zip", kind="OTHER")
    assert error.value.code == "ATTACHMENT_WRITE_UNAVAILABLE"
    assert not any(tmp_path.iterdir())


async def test_storage_failure_is_explicit(tmp_path: Path) -> None:
    blocked_root = tmp_path / "not-a-directory"
    blocked_root.write_text("occupied", encoding="utf-8")
    writer = OutputArtifactWriter(
        artifact_root=blocked_root,
        session_factory=get_session_factory,
        scope=OutputScope("tenant", uuid.uuid4(), uuid.uuid4()),
    )
    with pytest.raises(OutputArtifactError) as error:
        await writer.save(b"x", filename="a.zip", media_type="application/zip", kind="OTHER")
    assert error.value.code == "ARTIFACT_WRITE_FAILED"
    assert blocked_root.read_text(encoding="utf-8") == "occupied"


async def test_registrar_does_not_publish_bytes_changed_after_inspection(tmp_path: Path) -> None:
    path = tmp_path / "report.txt"
    path.write_bytes(b"original")
    output = resolve_workspace_file(tmp_path, path.name)
    path.write_bytes(b"modified")
    artifact_root = tmp_path / "artifacts"
    registrar = SkillOutputArtifactRegistrar(OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=OutputScope("tenant", uuid.uuid4(), uuid.uuid4()),
    ))
    with pytest.raises(OutputArtifactError, match="已变化"):
        await registrar.register(output)
    assert not [path for path in artifact_root.rglob("*") if path.is_file()]
    assert not list((artifact_root / ".staging").glob("*"))


async def test_find_artifact_is_scoped_by_source(tenant: TenantContext, tmp_path: Path) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    writer = OutputArtifactWriter(
        artifact_root=tmp_path,
        session_factory=get_session_factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    export = await writer.save(
        b"export",
        filename="demo.zip",
        media_type="application/zip",
        kind="DOCUMENT",
        metadata={"relative_path": "exports/skill/demo.zip", "source": "skill-export"},
    )
    await writer.save(
        b"agent",
        filename="agent.zip",
        media_type="application/zip",
        kind="DOCUMENT",
        metadata={"relative_path": "exports/skill/demo.zip", "source": "agent"},
    )

    found = await writer.find_artifact(
        relative_path="exports/skill/demo.zip", source="skill-export"
    )

    assert found is not None
    assert found.id == export.id
    assert found.size == 6


class _AckLostSaveSession:
    def __init__(self, inner, exc: BaseException | None = None):
        self._inner = inner
        self._exc = exc or RuntimeError("commit acknowledgement lost")

    async def commit(self):
        await self._inner.commit()
        raise self._exc

    async def __aenter__(self):
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return await self._inner.__aexit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._inner, name)


async def test_save_commit_ack_lost_after_commit_keeps_file_and_row(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    real_factory = get_session_factory

    def factory():
        maker = real_factory()
        return lambda: _AckLostSaveSession(maker())

    writer = OutputArtifactWriter(
        artifact_root=tmp_path,
        session_factory=factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    artifact = await writer.save(
        b"payload", filename="a.zip", media_type="application/zip", kind="OTHER"
    )
    assert artifact.id is not None
    assert any(path.is_file() for path in tmp_path.rglob("*"))


async def test_save_commit_cancelled_after_commit_preserves_file_and_propagates(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    real_factory = get_session_factory

    def factory():
        maker = real_factory()
        return lambda: _AckLostSaveSession(maker(), asyncio.CancelledError())

    writer = OutputArtifactWriter(
        artifact_root=tmp_path,
        session_factory=factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    with pytest.raises(asyncio.CancelledError):
        await writer.save(
            b"payload", filename="a.zip", media_type="application/zip", kind="OTHER"
        )
    assert any(path.is_file() for path in tmp_path.rglob("*"))


class _CommitFailsSaveSession:
    def __init__(self, inner) -> None:
        self._inner = inner

    async def commit(self) -> None:
        raise DBAPIError("COMMIT", {}, Exception("db down"))

    async def __aenter__(self):
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return await self._inner.__aexit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._inner, name)


async def test_save_commit_failure_without_visible_row_preserves_file(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    real_factory = get_session_factory

    def factory():
        maker = real_factory()
        return lambda: _CommitFailsSaveSession(maker())

    writer = OutputArtifactWriter(
        artifact_root=tmp_path,
        session_factory=factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    with pytest.raises(DBAPIError):
        await writer.save(
            b"payload", filename="a.zip", media_type="application/zip", kind="OTHER"
        )
    assert any(path.is_file() for path in tmp_path.rglob("*"))
