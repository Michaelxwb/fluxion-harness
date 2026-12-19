"""Online upgrades must not deadlock against old-version Worker lock orders."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import asyncpg
import pytest

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


def _ini(tmp_path: Path, info: dict[str, str]) -> Path:
    ini = tmp_path / "deadlock-safety.ini"
    ini.write_text(
        "[alembic]\nscript_location = migrations\nprepend_sys_path = .\n"
        f"sqlalchemy.url = {info['database_url']}\n",
        encoding="utf-8",
    )
    return ini


def _dsn(info: dict[str, str]) -> str:
    return info["database_url"].replace("postgresql+asyncpg://", "postgresql://")


async def _wait_for_migration_lock_wait(dsn: str, timeout: float = 120.0) -> None:
    observer = await asyncpg.connect(dsn)
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            waiting = await observer.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "AND state = 'active' AND wait_event_type = 'Lock' "
                "AND query ILIKE '%task.task_schedule%')"
            )
            if waiting:
                return
            await asyncio.sleep(0.05)
        raise AssertionError("migration never waited on task.task_schedule")
    finally:
        await observer.close()


async def _finish(proc: asyncio.subprocess.Process) -> tuple[int, str]:
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=300)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, out.decode()[-2000:] + err.decode()[-2000:]


async def test_upgrade_from_0067_does_not_deadlock_with_schedule_claim(
    datastore_at_revision, tmp_path: Path
) -> None:
    info = datastore_at_revision("0067")
    dsn = _dsn(info)
    worker = await asyncpg.connect(dsn)
    proc: asyncio.subprocess.Process | None = None
    try:
        tx = worker.transaction()
        await tx.start()
        # Old worker fire-claim order: lock task_schedule first, then read task_execution.
        await worker.execute("SELECT id FROM task.task_schedule LIMIT 1 FOR UPDATE")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "migrations/db_migrate.py",
            "-c",
            str(_ini(tmp_path, info)),
            "upgrade",
            "head",
            cwd=ROOT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await _wait_for_migration_lock_wait(dsn)
        await asyncio.wait_for(
            worker.execute("SELECT count(*) FROM task.task_execution"), timeout=5
        )
        await tx.commit()
        code, output = await _finish(proc)
        assert code == 0, output
        assert "deadlock detected" not in output
    finally:
        await worker.close()
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_upgrade_retries_after_transient_deadlock(
    datastore_at_revision, tmp_path: Path
) -> None:
    info = datastore_at_revision("0067")
    dsn = _dsn(info)
    worker = await asyncpg.connect(dsn)
    proc: asyncio.subprocess.Process | None = None
    try:
        tx = worker.transaction()
        await tx.start()
        await worker.execute("SELECT count(*) FROM task.task_delivery")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "migrations/db_migrate.py",
            "-c",
            str(_ini(tmp_path, info)),
            "upgrade",
            "head",
            cwd=ROOT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await _wait_for_migration_lock_wait(dsn)
        aborted = False
        try:
            await worker.execute("SELECT id FROM task.task_schedule LIMIT 1 FOR UPDATE")
        except asyncpg.DeadlockDetectedError:
            aborted = True
            await tx.rollback()
        if not aborted:
            await tx.commit()
        code, output = await _finish(proc)
        assert code == 0, output
        assert "deadlock detected, retrying" in output
    finally:
        await worker.close()
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
