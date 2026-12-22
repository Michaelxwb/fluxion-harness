"""TASK-017: single-transaction skill output registration with expression-unique dedup."""

from __future__ import annotations

import asyncio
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


class _AckLostTransaction:
    def __init__(self, inner: object, state: dict[str, bool]) -> None:
        self._inner = inner
        self._state = state

    async def __aenter__(self) -> object:
        await self._inner.__aenter__()  # type: ignore[attr-defined]
        return self

    async def __aexit__(self, exc_type, exc, tb):  # noqa: ANN001, ANN201
        if exc_type is None and self._state["arm"]:
            self._state["arm"] = False
            self._state["raised"] = True
            if self._state["mode"] == "rollback":
                await self._inner.__aexit__(  # type: ignore[attr-defined]
                    RuntimeError, RuntimeError("commit failed"), None
                )
            else:
                await self._inner.__aexit__(None, None, None)  # type: ignore[attr-defined]
            if self._state["mode"] == "cancel":
                raise asyncio.CancelledError()
            raise RuntimeError("commit acknowledgement lost")
        return await self._inner.__aexit__(exc_type, exc, tb)  # type: ignore[attr-defined]


class _AckLostSession:
    def __init__(self, inner: object, state: dict[str, object]) -> None:
        self._inner = inner
        self._state = state

    def begin(self):  # noqa: ANN201
        return _AckLostTransaction(self._inner.begin(), self._state)  # type: ignore[attr-defined]

    async def __aenter__(self):  # noqa: ANN204
        await self._inner.__aenter__()  # type: ignore[attr-defined]
        return self

    async def __aexit__(self, exc_type, exc, tb):  # noqa: ANN001, ANN201
        return await self._inner.__aexit__(exc_type, exc, tb)  # type: ignore[attr-defined]

    def __getattr__(self, name: str):  # noqa: ANN204
        return getattr(self._inner, name)


def _ack_lost_factory(real_factory, state: dict[str, object]):  # noqa: ANN001, ANN202
    maker = real_factory()

    def factory():  # noqa: ANN202
        return _AckLostSession(maker(), state)

    return lambda: factory


async def _artifact_rows(tenant_id: str, run_id: uuid.UUID) -> list[Artifact]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                sa.select(Artifact).where(
                    Artifact.tenant_id == tenant_id, Artifact.run_id == run_id
                )
            )
        )


async def test_register_prechecks_reuses_existing_id_and_reuses_one_connection(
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
    assert sessions["count"] == 2, "precheck query plus one pinned connection for publish+commit"
    second = await registrar.register(output)
    assert sessions["count"] == 3, "precheck hit returns without lock or write transaction"
    assert first == second
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1
    assert str(rows[0].id) == first
    assert len(_files(artifact_root)) == 1
    output.path.unlink()
    third = await registrar.register(output)
    assert third == first and len(_files(artifact_root)) == 1, "precheck hit must not read the file"


async def test_fresh_register_queries_existing_rows_once_for_precheck(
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
    original_lookup = writer._registered_id_in
    calls = {"count": 0}

    async def count_lookup(session, relative_path, checksum):  # noqa: ANN001
        calls["count"] += 1
        return await original_lookup(session, relative_path, checksum)

    monkeypatch.setattr(writer, "_registered_id_in", count_lookup)
    artifact_id = await registrar.register(_output_file(tmp_path))

    assert calls["count"] == 1, "fresh registration relies on insert conflict, no in-transaction prequery"
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1 and str(rows[0].id) == artifact_id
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


async def test_register_commit_ack_lost_after_commit_keeps_file_and_row(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    state: dict[str, object] = {"arm": True, "raised": False, "mode": "commit"}
    factory = _ack_lost_factory(get_session_factory, state)
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=factory,  # type: ignore[arg-type]
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    artifact_id = await registrar.register(_output_file(tmp_path))
    assert state["raised"] is True
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1 and str(rows[0].id) == artifact_id
    assert len(_files(artifact_root)) == 1, "committed artifact file must be kept"


async def test_register_ack_lost_verify_error_retry_preserves_own_file(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """提交成功但确认丢失，按 id 核实失败后重试查到同一行时不得删除自己的文件。"""
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    state: dict[str, object] = {"arm": True, "raised": False, "mode": "commit"}
    factory = _ack_lost_factory(get_session_factory, state)
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=factory,  # type: ignore[arg-type]
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    original_verified = writer._verified_row_id
    calls = {"count": 0}

    async def fail_verify_once(session, row):  # noqa: ANN001
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("temporary verify failure")
        return await original_verified(session, row)

    monkeypatch.setattr(writer, "_verified_row_id", fail_verify_once)
    artifact_id = await registrar.register(_output_file(tmp_path))

    assert state["raised"] is True
    assert calls["count"] == 1
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1 and str(rows[0].id) == artifact_id
    assert len(_files(artifact_root)) == 1, "own committed artifact file must be preserved"


async def test_register_ack_lost_verify_and_retry_lookup_failure_preserves_own_file(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """确认丢失后核实失败、下一次查重再失败，仍不得删除自身已提交文件。"""
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    state: dict[str, object] = {"arm": True, "raised": False, "mode": "commit"}
    factory = _ack_lost_factory(get_session_factory, state)
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=factory,  # type: ignore[arg-type]
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    original_registered = writer._registered_id_in
    calls = {"lookup": 0, "verify": 0}

    async def fail_verify(session, row):  # noqa: ANN001
        calls["verify"] += 1
        raise RuntimeError("temporary verify failure")

    async def fail_second_lookup(session, relative_path, checksum):  # noqa: ANN001
        calls["lookup"] += 1
        if calls["lookup"] == 2:
            raise RuntimeError("temporary lookup failure")
        return await original_registered(session, relative_path, checksum)

    monkeypatch.setattr(writer, "_verified_row_id", fail_verify)
    monkeypatch.setattr(writer, "_registered_id_in", fail_second_lookup)
    with pytest.raises(RuntimeError):
        await registrar.register(_output_file(tmp_path))

    assert calls == {"lookup": 2, "verify": 1}
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1
    assert len(_files(artifact_root)) == 1, "own committed artifact file must be preserved"


async def test_register_ack_lost_verify_cancelled_preserves_file_and_propagates(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    state: dict[str, object] = {"arm": True, "raised": False, "mode": "commit"}
    factory = _ack_lost_factory(get_session_factory, state)
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=factory,  # type: ignore[arg-type]
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)

    async def cancel_verify(session, row):  # noqa: ANN001
        raise asyncio.CancelledError()

    monkeypatch.setattr(writer, "_verified_row_id", cancel_verify)
    with pytest.raises(asyncio.CancelledError):
        await registrar.register(_output_file(tmp_path))
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1
    assert len(_files(artifact_root)) == 1


async def test_register_commit_ack_lost_confirmed_absent_retries_and_commits(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    state: dict[str, object] = {"arm": True, "raised": False, "mode": "rollback"}
    factory = _ack_lost_factory(get_session_factory, state)
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=factory,  # type: ignore[arg-type]
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    artifact_id = await registrar.register(_output_file(tmp_path))
    assert state["raised"] is True
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1 and str(rows[0].id) == artifact_id
    assert len(_files(artifact_root)) == 1, "idempotent retry under lock commits and keeps the file"


async def test_register_commit_cancelled_after_commit_preserves_file_and_propagates(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    state: dict[str, object] = {"arm": True, "raised": False, "mode": "cancel"}
    factory = _ack_lost_factory(get_session_factory, state)
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=factory,  # type: ignore[arg-type]
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    with pytest.raises(asyncio.CancelledError):
        await registrar.register(_output_file(tmp_path))
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1 and len(_files(artifact_root)) == 1


class _SessionExitCancelSession:
    def __init__(self, inner: object) -> None:
        self._inner = inner
        self._commit_started = False

    def begin(self):
        self._commit_started = True
        return self._inner.begin()  # type: ignore[attr-defined]

    async def __aenter__(self):
        await self._inner.__aenter__()  # type: ignore[attr-defined]
        return self

    async def __aexit__(self, exc_type, exc, tb):
        result = await self._inner.__aexit__(exc_type, exc, tb)  # type: ignore[attr-defined]
        if exc_type is None and self._commit_started:
            raise asyncio.CancelledError()
        return result

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


async def test_register_session_exit_cancelled_after_commit_preserves_file_and_propagates(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    real_factory = get_session_factory

    def factory():
        maker = real_factory()
        return lambda: _SessionExitCancelSession(maker())

    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=factory,  # type: ignore[arg-type]
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    with pytest.raises(asyncio.CancelledError):
        await registrar.register(_output_file(tmp_path))
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1 and len(_files(artifact_root)) == 1
