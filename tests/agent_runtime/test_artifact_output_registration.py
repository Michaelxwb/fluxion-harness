"""TASK-017: single-transaction skill output registration with expression-unique dedup."""

from __future__ import annotations

import asyncio
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_core.skill import OutputFile
from muad_agent_runtime.application.attachments.output_service import (
    OutputArtifactError,
    OutputArtifactWriter,
    OutputScope,
    SkillOutputArtifactRegistrar,
    discard_local_completion_artifacts,
    output_artifact_lock_identity,
)
from muad_agent_runtime.application.attachments.tools import resolve_workspace_file
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Artifact

from agent_runtime.conftest import TenantContext
from agent_runtime.test_attachment_tools import _seed_run

pytestmark = pytest.mark.integration


async def _try_output_lock(tenant_id: str, storage_key: str) -> bool:
    identity = output_artifact_lock_identity(tenant_id, storage_key)
    async with get_engine().connect() as connection:
        acquired = bool(
            await connection.scalar(
                sa.text("SELECT pg_try_advisory_lock(hashtextextended(:identity, 0))"),
                {"identity": identity},
            )
        )
        if acquired:
            await connection.execute(
                sa.text("SELECT pg_advisory_unlock(hashtextextended(:identity, 0))"),
                {"identity": identity},
            )
        await connection.rollback()
        return acquired


def _output_file(tmp_path: Path, name: str = "report.txt", data: bytes = b"report") -> OutputFile:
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
    assert sessions["count"] == 2, (
        "cold writer precheck and publish use one connection each, not during stage"
    )
    second = await registrar.register(output)
    assert sessions["count"] == 2, "registered-key cache hit returns without DB connection or read"
    assert first == second
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1
    assert str(rows[0].id) == first
    assert len(_files(artifact_root)) == 1
    output.path.unlink()
    third = await registrar.register(output)
    assert third == first and len(_files(artifact_root)) == 1, "precheck hit must not read the file"


async def test_fresh_register_preloads_registered_cache_without_per_file_query(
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
    original_load = writer._load_registered_cache
    calls = {"lookup": 0, "load": 0}

    async def count_lookup(session, relative_path, checksum):  # noqa: ANN001
        calls["lookup"] += 1
        return await original_lookup(session, relative_path, checksum)

    async def count_load(session, relative_path, checksum):  # noqa: ANN001
        calls["load"] += 1
        return await original_load(session, relative_path, checksum)

    monkeypatch.setattr(writer, "_registered_id_in", count_lookup)
    monkeypatch.setattr(writer, "_load_registered_cache", count_load)
    artifact_id = await registrar.register(_output_file(tmp_path))

    assert calls == {"lookup": 0, "load": 1}, (
        "fresh registration preloads run snapshot once without per-file or in-transaction query"
    )
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1 and str(rows[0].id) == artifact_id
    assert len(_files(artifact_root)) == 1


async def test_stale_snapshot_miss_reuses_registered_file_when_source_deleted(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    scope = OutputScope(tenant.tenant_id, run_id, conversation_id)
    writer_a = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=scope,
    )
    registrar_a = SkillOutputArtifactRegistrar(writer_a)
    await registrar_a.register(_output_file(tmp_path, "prime.txt", b"prime"))
    output = _output_file(tmp_path, "report.xlsx", b"spreadsheet")

    writer_b = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=scope,
    )
    winner = await SkillOutputArtifactRegistrar(writer_b).register(output)
    output.path.unlink()

    reused = await registrar_a.register(output)

    assert reused == winner
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 2
    assert any(str(row.id) == winner for row in rows)
    assert (writer_a._registered_cache or {}).get(
        ("report.xlsx", output.checksum)
    ) == uuid.UUID(winner)


async def test_stale_snapshot_stage_failure_without_registered_row_keeps_original_error(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    scope = OutputScope(tenant.tenant_id, run_id, conversation_id)
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=scope,
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    await registrar.register(_output_file(tmp_path, "prime2.txt", b"prime"))
    output = _output_file(tmp_path, "missing.txt", b"missing")
    output.path.unlink()

    with pytest.raises(OutputArtifactError) as raised:
        await registrar.register(output)

    assert raised.value.code == "ATTACHMENT_NOT_FOUND"


async def test_registered_cache_drops_snapshot_when_limit_reached(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.application.attachments import output_service

    monkeypatch.setattr(output_service, "_REGISTERED_CACHE_LIMIT", 2)
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    for index in range(2):
        await registrar.register(
            _output_file(tmp_path, f"cache-{index}.txt", f"cache-{index}".encode())
        )
    assert isinstance(writer._registered_cache, dict)
    assert len(writer._registered_cache) == 2

    third = await registrar.register(
        _output_file(tmp_path, "cache-3.txt", b"cache-3")
    )

    assert third
    assert writer._registered_cache is None
    assert writer._registered_cache_disabled is True
    fourth = await registrar.register(
        _output_file(tmp_path, "cache-4.txt", b"cache-4")
    )
    assert fourth
    assert writer._registered_cache is None


async def test_cancel_during_copy_cleans_up_staged_file(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    writer = OutputArtifactWriter(
        artifact_root=root, session_factory=get_session_factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    stage = writer._stage_output_file
    staged = threading.Event()
    release = threading.Event()

    def pause(*args, **kwargs):
        path = stage(*args, **kwargs)
        staged.set()
        assert release.wait(5)
        return path

    monkeypatch.setattr(writer, "_stage_output_file", pause)
    task = asyncio.create_task(registrar.register(_output_file(tmp_path)))
    assert await asyncio.to_thread(staged.wait, 2)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not any(path.is_file() for path in root.rglob("*"))


async def test_register_lock_is_after_stage_and_before_publish_and_released(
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
    original_new_row = writer._new_row
    keys: dict[str, str] = {}

    def capture_row(**kwargs):  # noqa: ANN003, ANN202
        row = original_new_row(**kwargs)
        keys["storage_key"] = row.storage_key
        return row

    monkeypatch.setattr(writer, "_new_row", capture_row)
    original_stage = writer._stage_output_file
    stage_started = threading.Event()
    stage_release = threading.Event()

    def blocking_stage(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        stage_started.set()
        assert stage_release.wait(5)
        return original_stage(*args, **kwargs)

    monkeypatch.setattr(writer, "_stage_output_file", blocking_stage)
    original_publish = writer._publish_staged_for_attempt
    publish_started = asyncio.Event()
    publish_release = asyncio.Event()

    async def pause_publish(staged, storage_key, *, retry, publish_state):  # noqa: ANN001, ANN202
        publish_started.set()
        await publish_release.wait()
        await original_publish(
            staged, storage_key, retry=retry, publish_state=publish_state
        )

    monkeypatch.setattr(writer, "_publish_staged_for_attempt", pause_publish)
    task = asyncio.create_task(registrar.register(_output_file(tmp_path)))
    assert await asyncio.to_thread(stage_started.wait, 2)
    assert get_engine().pool.checkedout() == 0, (
        "streaming stage must not hold a pooled database connection"
    )
    assert await _try_output_lock(tenant.tenant_id, keys["storage_key"]) is True, (
        "advisory lock must not be held during streaming stage"
    )
    stage_release.set()
    await asyncio.wait_for(publish_started.wait(), timeout=2)
    assert await _try_output_lock(tenant.tenant_id, keys["storage_key"]) is False, (
        "transaction advisory lock must cover publish through commit"
    )
    publish_release.set()
    artifact_id = await task

    assert artifact_id
    assert await _try_output_lock(tenant.tenant_id, keys["storage_key"]) is True, (
        "transaction advisory lock must be released after commit"
    )
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1 and str(rows[0].id) == artifact_id


async def test_register_cancel_releases_xact_lock_and_discards_stage(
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
    publish_started = asyncio.Event()
    keys: dict[str, str] = {}

    async def pause_publish(staged, storage_key, *, retry, publish_state):  # noqa: ANN001, ANN202
        del staged, retry, publish_state
        keys["storage_key"] = storage_key
        publish_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(writer, "_publish_staged_for_attempt", pause_publish)
    task = asyncio.create_task(registrar.register(_output_file(tmp_path)))
    await asyncio.wait_for(publish_started.wait(), timeout=2)
    assert await _try_output_lock(tenant.tenant_id, keys["storage_key"]) is False
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await _try_output_lock(tenant.tenant_id, keys["storage_key"]) is True
    assert not [path for path in artifact_root.rglob("*") if path.is_file()]
    assert len(await _artifact_rows(tenant.tenant_id, run_id)) == 0


async def test_new_writer_preloads_existing_registered_rows_and_returns_zero_read(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    scope = OutputScope(tenant.tenant_id, run_id, conversation_id)
    first_writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=scope,
    )
    output = _output_file(tmp_path)
    winner = await SkillOutputArtifactRegistrar(first_writer).register(output)
    output.path.unlink()

    second_writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=scope,
    )

    async def fail_lookup(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise AssertionError("preloaded cache hit must not perform per-file precheck query")

    monkeypatch.setattr(second_writer, "_registered_id_in", fail_lookup)
    reused = await SkillOutputArtifactRegistrar(second_writer).register(output)

    assert reused == winner
    rows = await _artifact_rows(tenant.tenant_id, run_id)
    assert len(rows) == 1 and str(rows[0].id) == winner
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

    async def count_lookup(session, relative_path, checksum):  # noqa: ANN001
        calls["count"] += 1
        return await original_lookup(session, relative_path, checksum)

    writer._registered_cache = {}
    monkeypatch.setattr(writer, "_registered_id_in", count_lookup)
    winner_again = await registrar.register(output)

    assert winner_again == winner
    assert calls["count"] == 1, "only conflict path queries DB; cache precheck missed staled snapshot"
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

    async def fail_conflict_lookup(session, relative_path, checksum):  # noqa: ANN001
        calls["lookup"] += 1
        if calls["lookup"] == 1:
            raise RuntimeError("temporary lookup failure")
        return await original_registered(session, relative_path, checksum)

    monkeypatch.setattr(writer, "_verified_row_id", fail_verify)
    monkeypatch.setattr(writer, "_registered_id_in", fail_conflict_lookup)
    with pytest.raises(RuntimeError):
        await registrar.register(_output_file(tmp_path))

    assert calls == {"lookup": 1, "verify": 1}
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


async def test_discard_local_completion_artifacts_invalidates_writer_cache(
    tenant: TenantContext, tmp_path: Path
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    artifact_root = tmp_path / "artifacts"
    writer = OutputArtifactWriter(
        artifact_root=artifact_root,
        session_factory=get_session_factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    output = _output_file(tmp_path, "report.txt", b"cache-invalidation")
    first = await registrar.register(output)
    assert writer._registered_cache  # noqa: SLF001 - preloaded/live cache snapshot
    other = OutputArtifactWriter(
        artifact_root=artifact_root, session_factory=get_session_factory,
        scope=OutputScope("unrelated", uuid.uuid4(), None),
    )
    await other._precheck_registration("unrelated", "checksum", "load")
    other._remember_registered("unrelated", "checksum", uuid.uuid4())
    second_file = _output_file(tmp_path, "keep.txt", b"unchanged")
    keep = await registrar.register(second_file)
    await discard_local_completion_artifacts(
        get_session_factory,
        artifact_root,
        tenant_id=tenant.tenant_id,
        run_id=run_id,
        artifact_ids=(uuid.UUID(first),),
        execution_id="exec-cache-invalidate",
        tool_call_id="call-cache-invalidate",
    )
    assert other._cached_precheck("unrelated", "checksum")[1] == "hit"
    assert writer._cached_precheck("report.txt", output.checksum)[0] is None
    assert writer._cached_precheck("keep.txt", second_file.checksum)[0] == uuid.UUID(keep)
    second = await registrar.register(output)
    assert second != first
    assert len(await _artifact_rows(tenant.tenant_id, run_id)) == 2


async def test_registration_records_collect_trust_precheck_stage_publish_commit_and_io(
    tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime.application.attachments import output_service

    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    original = output_service.record_output_registration

    def spy(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))
        original(*args, **kwargs)

    monkeypatch.setattr(output_service, "record_output_registration", spy)
    run_id, conversation_id = await _seed_run(tenant)
    writer = OutputArtifactWriter(
        artifact_root=tmp_path / "artifacts",
        session_factory=get_session_factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    registrar = SkillOutputArtifactRegistrar(writer)
    data = b"metrics-bytes"
    output = _output_file(tmp_path, "metrics.txt", data)
    registrar.allow_output("metrics.txt", output.checksum)

    first = await registrar.register(output)
    assert first
    stages = {
        args[0]
        for args, _kwargs in calls
        if len(args) >= 2 and args[1] in {"ok", "hit", "miss", "cache_hit"}
    }
    assert {"collect", "trust", "precheck", "stage", "publish", "commit"} <= stages
    assert any(
        kwargs.get("hash_bytes", 0) > 0 and kwargs.get("logical_read_bytes", 0) > 0
        for _args, kwargs in calls
    )

    calls.clear()
    again = await registrar.register(output)
    assert again == first
    assert any(
        args == ("precheck", "cache_hit") for args, _kwargs in calls
    )
