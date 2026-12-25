"""Bounded leader-only cleanup of unreferenced final outbound artifacts (real PG + FS)."""

from __future__ import annotations

import asyncio
import math
import os
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.attachments import orphan_outputs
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
    scanned_total = first.scanned_files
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
        scanned_total += report.scanned_files
        if all(not path.exists() for path in stale):
            break
    assert removed_total == 7
    assert scanned_total == 7, "resumed rounds must not rescan earlier files"
    assert all(not path.exists() for path in stale)


async def test_time_budget_stops_scan_immediately(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    _touch(root, _key(run_id))
    ticks = iter([0.0, 10.0])
    monkeypatch.setattr(
        orphan_outputs,
        "time",
        SimpleNamespace(monotonic=lambda: next(ticks, 10.0), time=time.time),
    )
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

def _top_level_names_for_two_shards() -> tuple[str, ...]:
    from muad_agent_runtime.application.attachments.orphan_outputs import _shard_index

    names: list[str] = []
    seen: set[int] = set()
    index = 0
    while len(names) < 2:
        candidate = f"shard-item-{index}"
        shard = _shard_index(candidate)
        if shard not in seen:
            seen.add(shard)
            names.append(candidate)
        index += 1
    return tuple(names)


async def test_scan_cursor_traverses_each_file_once_per_pass(tmp_path: Path) -> None:
    outbound = tmp_path / "artifacts" / "outbound"
    outbound.mkdir(parents=True)
    names = _top_level_names_for_two_shards()
    for name in names:
        (outbound / name).write_text("x", encoding="utf-8")
    cursor = OrphanScanCursor()

    found = [cursor.next_path(outbound) for _ in range(6)]

    assert sorted(Path(item).name for item in found if item is not None) == sorted(names)
    assert found.count(None) == 4
    assert cursor.pass_complete is True
    assert cursor._generator is None, "completed pass must release scan FD"

    cursor.reset()
    refreshed = [cursor.next_path(outbound) for _ in range(3)]
    assert sorted(Path(item).name for item in refreshed if item is not None) == sorted(names)


async def test_one_round_does_not_rescan_same_referenced_files(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    first = _touch(root, _key(run_id), age_sec=10)
    second = _touch(root, _key(run_id), age_sec=10)
    cursor = OrphanScanCursor()

    report = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        cursor=cursor,
        tenant_id=tenant.tenant_id,
        max_files=100,
    )

    assert report.scanned_files == 2
    assert report.budget_exhausted is False
    assert report.cursor.pass_complete is True
    assert first.exists() and second.exists()

    second_round = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        cursor=cursor,
        tenant_id=tenant.tenant_id,
        max_files=100,
    )
    assert second_round.scanned_files == 2, "next round restarts a fresh full pass"


async def test_one_round_scans_files_in_different_shards_without_repeating(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    root = tmp_path / "artifacts"
    names = _top_level_names_for_two_shards()
    paths = [
        _touch(root, f"outbound/{name}/{uuid.uuid4()}/v1")
        for name in names
    ]

    report = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        tenant_id=tenant.tenant_id,
        max_files=100,
        max_entries=1000,
    )

    assert report.scanned_files == 2
    assert report.removed_files == 2
    assert report.budget_exhausted is False
    assert all(not path.exists() for path in paths)


async def test_entry_budget_bounds_empty_directories_and_resumes(
    tenant: TenantContext, tmp_path: Path, database_guard: None
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    outbound = root / "outbound"
    for index in range(12):
        (outbound / f"empty-{index}").mkdir(parents=True)
    cursor = OrphanScanCursor()

    limited = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        cursor=cursor,
        tenant_id=tenant.tenant_id,
        max_files=100,
        max_entries=7,
    )
    assert limited.budget_exhausted is True
    assert limited.scanned_entries == 7
    assert limited.cursor.pass_complete is False

    continued = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        cursor=cursor,
        tenant_id=tenant.tenant_id,
        max_files=100,
        max_entries=1000,
    )
    assert continued.scanned_entries >= 1
    assert continued.cursor.pass_complete is True


async def test_slow_scandir_runs_off_event_loop(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    _touch(root, _key(run_id))
    original_scandir = os.scandir
    calls = {"count": 0}

    def slow_scandir(path):  # noqa: ANN001, ANN201
        calls["count"] += 1
        time.sleep(0.12)
        return original_scandir(path)

    monkeypatch.setattr(orphan_outputs.os, "scandir", slow_scandir)
    stop = asyncio.Event()
    ticks = {"count": 0}

    async def heartbeat() -> None:
        while not stop.is_set():
            ticks["count"] += 1
            await asyncio.sleep(0.01)

    task = asyncio.create_task(heartbeat())
    try:
        report = await cleanup_orphan_outputs(
            get_session_factory,
            artifact_root=root,
            tenant_id=tenant.tenant_id,
            max_files=100,
        )
    finally:
        stop.set()
        await task

    assert calls["count"] >= 1
    assert report.scanned_files >= 1
    assert ticks["count"] >= 3, "slow filesystem scan must not block the event loop"


async def test_cancel_during_slow_scan_waits_for_worker_before_closing_cursor(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    stale = _touch(root, _key(run_id))
    cursor = OrphanScanCursor()
    original_scandir = os.scandir
    started = threading.Event()
    finished = threading.Event()

    def slow_scandir(path):  # noqa: ANN001, ANN201
        started.set()
        time.sleep(0.2)
        try:
            return original_scandir(path)
        finally:
            finished.set()

    monkeypatch.setattr(orphan_outputs.os, "scandir", slow_scandir)
    task = asyncio.create_task(
        cleanup_orphan_outputs(
            get_session_factory,
            artifact_root=root,
            cursor=cursor,
            tenant_id=tenant.tenant_id,
        )
    )
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.005)
    assert started.is_set()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert finished.is_set(), "background scan must finish before generator close"
    assert cursor._generator is None
    assert cursor.shard_index == 0 and cursor.pass_complete is False
    assert stale.exists(), "cancelling must not delete the scanned file"


async def test_cancel_during_database_batch_query_propagates(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    stale = _touch(root, _key(run_id))
    cursor = OrphanScanCursor()
    started = asyncio.Event()

    async def slow_load(session, batch, *, tenant_id):  # noqa: ANN001
        del session, batch, tenant_id
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(orphan_outputs, "_load_existing_and_tenants", slow_load)
    task = asyncio.create_task(
        cleanup_orphan_outputs(
            get_session_factory,
            artifact_root=root,
            cursor=cursor,
            tenant_id=tenant.tenant_id,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cursor._generator is None
    assert stale.exists()


async def test_cancel_during_lock_query_propagates(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    stale = _touch(root, _key(run_id))
    cursor = OrphanScanCursor()
    started = asyncio.Event()

    async def slow_lock(session, identity):  # noqa: ANN001
        del session, identity
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(orphan_outputs, "_try_lock", slow_lock)
    task = asyncio.create_task(
        cleanup_orphan_outputs(
            get_session_factory,
            artifact_root=root,
            cursor=cursor,
            tenant_id=tenant.tenant_id,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cursor._generator is None
    assert stale.exists()


async def test_cancel_during_verify_unlocks_and_propagates(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    key = _key(run_id)
    stale = _touch(root, key)
    cursor = OrphanScanCursor()
    started = threading.Event()
    finished = threading.Event()
    original_unlink = orphan_outputs._unlink_regular

    def slow_unlink(path):  # noqa: ANN001, ANN201
        started.set()
        time.sleep(0.2)
        try:
            return original_unlink(path)
        finally:
            finished.set()

    monkeypatch.setattr(orphan_outputs, "_unlink_regular", slow_unlink)
    task = asyncio.create_task(
        cleanup_orphan_outputs(
            get_session_factory,
            artifact_root=root,
            cursor=cursor,
            tenant_id=tenant.tenant_id,
        )
    )
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.005)
    assert started.is_set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(finished.wait, 2.0)

    assert cursor._generator is None
    identity = output_artifact_lock_identity(tenant.tenant_id, key)
    async with get_engine().connect() as connection:
        acquired = await connection.scalar(
            sa.text("SELECT pg_try_advisory_lock(hashtextextended(:identity, 0))"),
            {"identity": identity},
        )
        assert acquired is True, "verification cancellation must release the advisory lock"
        await connection.execute(
            sa.text("SELECT pg_advisory_unlock(hashtextextended(:identity, 0))"),
            {"identity": identity},
        )
        await connection.rollback()
    if stale.exists():
        stale.unlink()


async def test_cancel_during_database_close_propagates_after_cleanup(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    stale = _touch(root, _key(run_id))
    started = asyncio.Event()
    closed = {"session": False}
    original_close = orphan_outputs.AsyncSession.close

    calls = {"count": 0}

    async def slow_close(session):  # noqa: ANN001
        calls["count"] += 1
        if calls["count"] > 1:
            await original_close(session)
            return
        started.set()
        await asyncio.sleep(0.2)
        await original_close(session)
        closed["session"] = True

    monkeypatch.setattr(orphan_outputs.AsyncSession, "close", slow_close)
    task = asyncio.create_task(
        cleanup_orphan_outputs(
            get_session_factory,
            artifact_root=root,
            tenant_id=tenant.tenant_id,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not stale.exists()
    assert closed["session"] is True, "session close must complete before cancellation propagates"


async def test_cancel_during_connection_close_waits_for_close_and_propagates(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    stale = _touch(root, _key(run_id))
    started = asyncio.Event()
    closed = {"connection": False}
    original_close = orphan_outputs.AsyncConnection.close
    calls = {"count": 0}

    async def slow_close(connection):  # noqa: ANN001
        calls["count"] += 1
        if calls["count"] > 1:
            await original_close(connection)
            return
        started.set()
        await asyncio.sleep(0.2)
        await original_close(connection)
        closed["connection"] = True

    monkeypatch.setattr(orphan_outputs.AsyncConnection, "close", slow_close)
    task = asyncio.create_task(
        cleanup_orphan_outputs(
            get_session_factory,
            artifact_root=root,
            tenant_id=tenant.tenant_id,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not stale.exists()
    assert closed["connection"] is True, "connection close must finish before cancellation propagates"


async def test_database_verify_deadline_stops_before_delete(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    key = _key(run_id)
    path = _touch(root, key)
    clock = SimpleNamespace(now=100.0, time=time.time)
    clock.monotonic = lambda: clock.now  # type: ignore[attr-defined]
    monkeypatch.setattr(orphan_outputs, "time", clock)
    original_try_lock = orphan_outputs._try_lock

    async def slow_try_lock(session, identity):  # noqa: ANN001
        clock.now = 105.0
        return await original_try_lock(session, identity)

    monkeypatch.setattr(orphan_outputs, "_try_lock", slow_try_lock)
    report = await cleanup_orphan_outputs(
        get_session_factory,
        artifact_root=root,
        tenant_id=tenant.tenant_id,
        time_budget_sec=1.0,
    )

    assert report.budget_exhausted is True
    assert report.removed_files == 0
    assert path.exists(), "deadline during DB verify must not delete the file"


async def test_orphan_output_loop_passes_session_factory_provider(
    tenant: TenantContext, tmp_path: Path, database_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_runtime import main as runtime_main
    from muad_agent_runtime.application import leader_election

    run_id, _ = await _seed_run(tenant)
    root = tmp_path / "artifacts"
    stale = _touch(root, _key(run_id))

    class _StopLoop(Exception):
        pass

    class _Lease:
        sleeps = 0
        released = False

        async def sleep(self, interval: float) -> None:
            del interval
            self.sleeps += 1
            if self.sleeps > 1:
                raise _StopLoop

        async def ensure(self) -> bool:
            return True

        async def release(self) -> None:
            self.released = True

    lease = _Lease()
    monkeypatch.setattr(leader_election, "leader_lease", lambda *a, **k: lease)

    with pytest.raises(_StopLoop):
        await runtime_main._orphan_output_loop(str(root), interval_sec=0.01)

    assert not stale.exists(), "production loop must invoke cleanup with the session provider"
    assert lease.released is True
