"""Output registration performance + streaming invariants (real PG/filesystem)."""

from __future__ import annotations

import asyncio
import hashlib
import time
import tracemalloc
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from muad_agent_core.skill import OutputFile, checksum_file
from muad_agent_runtime.application.attachments.output_service import (
    OutputArtifactWriter,
    OutputScope,
    SkillOutputArtifactRegistrar,
    output_artifact_lock_identity,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Artifact

from agent_runtime.conftest import TenantContext
from agent_runtime.test_attachment_tools import _seed_run

pytestmark = pytest.mark.integration


def _workspace_file(tmp_path: Path, name: str, data: bytes) -> OutputFile:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    path = workspace / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return OutputFile(
        relative_path=name,
        size=len(data),
        checksum="sha256:" + hashlib.sha256(data).hexdigest(),
        path=path,
        workspace_root=workspace,
    )


def _writer(tenant: TenantContext, run_id: uuid.UUID, conversation_id: uuid.UUID, tmp_path: Path):
    return OutputArtifactWriter(
        artifact_root=tmp_path / "artifacts",
        session_factory=get_session_factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )


async def _rows(tenant_id: str, run_id: uuid.UUID) -> list[Artifact]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                sa.select(Artifact).where(
                    Artifact.tenant_id == tenant_id, Artifact.run_id == run_id
                )
            )
        )


async def _advisory_lock_free(tenant_id: str, storage_key: str) -> bool:
    identity = output_artifact_lock_identity(tenant_id, storage_key)
    async with get_session_factory()() as session:
        acquired = await session.scalar(
            sa.text("SELECT pg_try_advisory_lock(hashtextextended(:identity, 0))"),
            {"identity": identity},
        )
        if acquired:
            await session.scalar(
                sa.text("SELECT pg_advisory_unlock(hashtextextended(:identity, 0))"),
                {"identity": identity},
            )
            await session.rollback()
        return bool(acquired)


async def test_16mib_streaming_registration_is_bounded_and_hashes_once(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    data = b"x" * (16 * 1024 * 1024)
    output = _workspace_file(tmp_path, "big.bin", data)
    writer = _writer(tenant, run_id, conversation_id, tmp_path)
    registrar = SkillOutputArtifactRegistrar(writer)

    calls = {"count": 0}
    original_sha256 = hashlib.sha256

    def counting_sha256(*args, **kwargs):
        calls["count"] += 1
        return original_sha256(*args, **kwargs)

    import muad_artifact_store.immutable as immutable_module

    immutable_module.hashlib.sha256 = counting_sha256
    try:
        tracemalloc.start()
        tracemalloc.reset_peak()
        artifact_id = await registrar.register(output)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    finally:
        immutable_module.hashlib.sha256 = original_sha256

    assert calls["count"] == 1, "registration must stream-hash exactly once"
    assert peak < 8 * 1024 * 1024, f"peak memory grew with file size: {peak}"
    rows = await _rows(tenant.tenant_id, run_id)
    assert len(rows) == 1 and str(rows[0].id) == artifact_id
    assert rows[0].size == len(data) == output.size
    assert rows[0].checksum == output.checksum
    stored = tmp_path / "artifacts" / rows[0].storage_key
    assert stored.stat().st_size == len(data)
    assert not [path for path in (tmp_path / "artifacts" / ".staging").glob("*") if path.is_file()]
    assert await _advisory_lock_free(tenant.tenant_id, rows[0].storage_key)


async def test_precheck_hit_returns_without_reading_file_or_locking(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    output = _workspace_file(tmp_path, "small.txt", b"payload")
    writer = _writer(tenant, run_id, conversation_id, tmp_path)
    registrar = SkillOutputArtifactRegistrar(writer)
    first = await registrar.register(output)

    async def fail(*args, **kwargs):
        raise AssertionError("precheck hit must not stage or publish again")

    writer._stage_output_file = fail  # type: ignore[method-assign]
    writer._publish_staged_row = fail  # type: ignore[method-assign]
    output.path.unlink()
    second = await registrar.register(output)
    assert second == first
    assert len(await _rows(tenant.tenant_id, run_id)) == 1


async def test_concurrent_same_file_registration_keeps_one_winner_and_cleans_loser(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    output = _workspace_file(tmp_path, "race.txt", b"same bytes")
    writer = _writer(tenant, run_id, conversation_id, tmp_path)
    registrar = SkillOutputArtifactRegistrar(writer)

    first, second = await asyncio.gather(
        registrar.register(output), registrar.register(output)
    )
    assert first == second
    rows = await _rows(tenant.tenant_id, run_id)
    assert len(rows) == 1
    files = [path for path in (tmp_path / "artifacts").rglob("*") if path.is_file()]
    assert len(files) == 1, "losing writer must remove its own published key"
    staging = tmp_path / "artifacts" / ".staging"
    assert not [path for path in staging.glob("*") if path.is_file()]
    assert await _advisory_lock_free(tenant.tenant_id, rows[0].storage_key)


async def test_hundred_small_files_registration_p50_p95_stays_bounded(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    writer = _writer(tenant, run_id, conversation_id, tmp_path)
    registrar = SkillOutputArtifactRegistrar(writer)
    outputs = [
        _workspace_file(tmp_path, f"batch/{index}.txt", f"file-{index}".encode())
        for index in range(100)
    ]
    durations: list[float] = []
    for output in outputs:
        started = time.perf_counter()
        await registrar.register(output)
        durations.append(time.perf_counter() - started)
    durations.sort()
    p95 = durations[int(len(durations) * 0.95) - 1]
    assert len(await _rows(tenant.tenant_id, run_id)) == 100
    assert p95 < 1.0, f"small-file registration p95 too slow: {p95:.3f}s"
