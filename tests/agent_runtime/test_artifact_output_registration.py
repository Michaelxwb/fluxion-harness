"""TASK-017: single-transaction skill output registration with expression-unique dedup."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.attachments.output_service import (
    OutputArtifactError,
    OutputArtifactWriter,
    OutputScope,
    SkillOutputArtifactRegistrar,
)
from muad_agent_runtime.application.attachments.tools import resolve_workspace_file
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Artifact

from agent_runtime.conftest import TenantContext
from agent_runtime.test_attachment_tools import _seed_run

pytestmark = pytest.mark.integration


def _output_file(tmp_path: Path, name: str = "report.txt", data: bytes = b"report") -> object:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    path = workspace / name
    path.write_bytes(data)
    return resolve_workspace_file(workspace, name)


def _files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()]


async def _artifact_rows(tenant_id: str, run_id: uuid.UUID) -> list[Artifact]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                sa.select(Artifact).where(
                    Artifact.tenant_id == tenant_id, Artifact.run_id == run_id
                )
            )
        )


async def test_register_uses_one_transaction_and_reuses_existing_id(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    sessions = {"count": 0}
    real_factory = get_session_factory

    def counting_factory():
        sessions["count"] += 1
        return real_factory()

    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=counting_factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    output = _output_file(tmp_path)

    first = await registrar.register(output)
    assert sessions["count"] == 1, "registration must use one session/transaction"
    second = await registrar.register(output)
    assert sessions["count"] == 2, "second call still uses exactly one session"
    assert first == second
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1
    assert str(rows[0].id) == first
    assert len(_files(artifact_root)) == 1


async def test_register_conflict_reads_winner_and_removes_duplicate_file(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    output = _output_file(tmp_path)

    winner = await registrar.register(output)
    assert len(_files(artifact_root)) == 1
    original_lookup = writer._registered_id_in
    calls = {"count": 0}

    async def miss_first_check(session, relative_path, checksum):  # noqa: ANN001
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return await original_lookup(session, relative_path, checksum)

    monkeypatch.setattr(writer, "_registered_id_in", miss_first_check)
    winner_again = await registrar.register(output)

    assert winner_again == winner
    assert calls["count"] >= 2
    assert len(_files(artifact_root)) == 1, "losing duplicate file must be removed"
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1, "expression unique index guarantees a single row"


async def test_register_db_failure_removes_written_file_and_is_explicit(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact_root = tmp_path / "artifacts"
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=OutputScope(tenant.tenant_id, uuid.uuid4(), uuid.uuid4()),
    )

    def invalid_values(row):  # noqa: ANN001
        values = OutputArtifactWriter._insert_values(row)
        values["tenant_id"] = "x" * 100
        return values

    monkeypatch.setattr(writer, "_insert_values", invalid_values)
    registrar = SkillOutputArtifactRegistrar(writer)
    output = _output_file(tmp_path)

    with pytest.raises(OutputArtifactError) as raised:
        await registrar.register(output)
    assert raised.value.code == "ARTIFACT_WRITE_FAILED"
    assert _files(artifact_root) == [], "failed registration must not leave orphan files"
