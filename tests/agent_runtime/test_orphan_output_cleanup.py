"""Bounded leader-only cleanup of unreferenced final outbound artifacts (real PG + FS)."""

from __future__ import annotations

import math
import os
import time
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.attachments.orphan_outputs import (
    OrphanCleanupReport,
    OrphanScanCursor,
    cleanup_orphan_outputs,
)
from muad_agent_runtime.application.attachments.output_service import (
    OutputArtifactWriter,
    OutputScope,
    output_artifact_lock_identity,
)
from muad_agent_runtime.application.attachments import orphan_outputs
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory

from agent_runtime.conftest import TenantContext
from agent_runtime.test_attachment_tools import _seed_run

pytestmark = pytest.mark.integration


def _touch(root: Path, key: str, *, data: bytes = b"orphan", age_sec: float = 7200) -> Path:
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = time.time() - age_sec
    os.utime(path, (stamp, stamp))
    return path


def _key(run_id: uuid.UUID, *, version: str = "1") -> str:
    return f"outbound/{run_id}/{uuid.uuid4()}/v{version}"


async def test_cleanup_removes_only_stale_unreferenced_outbound_files(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    run_id, conversation_id = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    writer = OutputArtifactWriter(
        artifact_root=root,
        session_factory=get_session_factory,
        scope=OutputScope(tenant.tenant_id, run_id, conversation_id),
    )
    recorded = await writer.save(
        b"kept", filename="kept.txt", media_type="text/plain", kind="DOCUMENT"
    )
    recorded_path = root / recorded.storage_key
    os.utime(recorded_path, (time.time() - 7200, time.time() - 7200))
    stale_key = _key(run_id)
    stale_path = _touch(root, stale_key)
    fresh_path = _touch(root, _key(run_id), age_sec=10)
    staging = _touch(root, f".staging/.tmp-{uuid.uuid4().hex}")
    skills = _touch(root, f"skills/{uuid.uuid4()}/{uuid.uuid4()}/skill.zip")

    report = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        cursor=OrphanScanCursor(),
        tenant_id=tenant.tenant_id,
    )

    assert isinstance(report, OrphanCleanupReport)
    assert report.removed_files == 1
    assert not stale_path.exists()
    assert recorded_path.exists() and fresh_path.exists()
    assert staging.exists() and skills.exists()
    assert report.scanned_files >= 2
    assert report.candidate_files >= 2


async def test_scan_is_bounded_and_cursor_advances_across_calls(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    stale = [_touch(root, _key(run_id)) for _ in range(7)]
    cursor = OrphanScanCursor()

    first = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        cursor=cursor,
        tenant_id=tenant.tenant_id,
        max_files=3,
        db_batch_size=10,
    )
    assert first.scanned_files == 3
    assert first.budget_exhausted is True
    assert first.removed_files <= 3

    removed_total = first.removed_files
    for _ in range(6):
        report = await cleanup_orphan_outputs(
            get_session_factory,
            artifact_root=root,
            cursor=cursor,
            tenant_id=tenant.tenant_id,
            max_files=3,
            db_batch_size=10,
        )
        assert report.scanned_files <= 3
        removed_total += report.removed_files
        if all(not path.exists() for path in stale):
            break
    assert removed_total == 7
    assert all(not path.exists() for path in stale)


async def test_time_budget_stops_scan_immediately(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    _touch(root, _key(run_id))
    ticks = iter([0.0, 10.0])
    monkeypatch.setattr(orphan_outputs.time, "monotonic", lambda: next(ticks, 10.0))
    report = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        tenant_id=tenant.tenant_id,
        time_budget_sec=1.0,
    )
    assert report.scanned_files == 0
    assert report.budget_exhausted is True


async def test_batch_query_count_is_bounded_not_per_file(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    for _ in range(3):
        _touch(root, _key(run_id))
    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    engine = get_engine()
    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        report = await cleanup_orphan_outputs(
            get_session_factory,
            artifact_root=root,
            tenant_id=tenant.tenant_id,
            db_batch_size=2,
            max_files=100,
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture)

    batch_queries = [
        item
        for item in statements
        if "FROM runtime.artifact" in item and "storage_key IN" in item
    ]
    assert report.removed_files == 3
    assert report.artifact_batch_queries == math.ceil(3 / 2)
    assert len(batch_queries) == report.artifact_batch_queries


async def test_locked_candidate_is_skipped_and_removed_after_unlock(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    key = _key(run_id)
    path = _touch(root, key)
    identity = output_artifact_lock_identity(tenant.tenant_id, key)
    engine = get_engine()
    async with engine.connect() as conn:
        await conn.execute(
            sa.text("SELECT pg_advisory_lock(hashtextextended(:identity, 0))"),
            {"identity": identity},
        )
        locked = await cleanup_orphan_outputs(
            get_session_factory,
            artifact_root=root,
            tenant_id=tenant.tenant_id,
        )
        assert locked.skipped_locked == 1
        assert locked.removed_files == 0
        assert path.exists()
        await conn.execute(
            sa.text("SELECT pg_advisory_unlock(hashtextextended(:identity, 0))"),
            {"identity": identity},
        )
        await conn.rollback()

    unlocked = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        tenant_id=tenant.tenant_id,
    )
    assert unlocked.removed_files == 1
    assert not path.exists()


async def test_database_unavailable_skips_round_preserves_file_and_recovers(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    key = _key(run_id)
    path = _touch(root, key)
    cursor = OrphanScanCursor()

    def broken_factory():
        raise RuntimeError("db down")

    failed = await cleanup_orphan_outputs(
        broken_factory,
        artifact_root=root,
        cursor=cursor,
        tenant_id=tenant.tenant_id,
        max_files=10,
    )
    assert failed.database_unavailable is True
    assert failed.removed_files == 0
    assert path.exists()

    recovered = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        cursor=cursor,
        tenant_id=tenant.tenant_id,
        max_files=10,
    )
    assert recovered.removed_files == 1
    assert not path.exists()
