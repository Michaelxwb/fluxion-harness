"""Bounded, leader-only cleanup of unreferenced final outbound output files.

Only ``outbound/**`` final files are scanned; ``.staging/**`` and ``skills/**`` belong to
their own cleanup paths. Each round is bounded by file count, wall time and DB batch size,
uses at most one database connection, and coordinates per key with outbound writers through
the same PostgreSQL session advisory lock identity.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import threading
import time
import uuid
from collections.abc import Awaitable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from muad_artifact_store import NfsArtifactStore
from muad_logging import get_logger
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from ...infrastructure.db import SessionFactoryProvider
from ...infrastructure.models.runtime import Artifact, RunRecord
from .outbound_locks import output_artifact_lock_identity

logger = get_logger(__name__)

#: Named code constants (not configuration): bounded maintenance constants.
ORPHAN_SCAN_MAX_FILES = 500
ORPHAN_SCAN_TIME_BUDGET_SEC = 5.0
ORPHAN_SCAN_MAX_ENTRIES = 10_000
ORPHAN_DB_BATCH_SIZE = 100
ORPHAN_OUTPUT_GRACE_SEC = 3600.0
ORPHAN_DB_CONNECT_TIMEOUT_SEC = 0.5
ORPHAN_SCAN_SHARDS = 16

_LOCK_IDENTITY_SQL = sa.text("SELECT pg_try_advisory_lock(hashtextextended(:identity, 0))")
_UNLOCK_IDENTITY_SQL = sa.text("SELECT pg_advisory_unlock(hashtextextended(:identity, 0))")


@dataclass(frozen=True, slots=True)
class _ScannedFile:
    path: Path
    size: int
    mtime: float


@dataclass(frozen=True, slots=True)
class _ScanBatch:
    files: tuple[_ScannedFile, ...]
    entries: int
    pass_complete: bool
    budget_hit: bool


@dataclass
class OrphanScanCursor:
    """Leader-local scanning cursor: one deterministic shard pass per round."""

    shard_index: int = 0
    pass_complete: bool = False
    _generator: Iterator[str | None] | None = field(default=None, init=False, repr=False)
    _outbound: Path | None = field(default=None, init=False, repr=False)
    _lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False, compare=False
    )

    def reset(self) -> None:
        with self._lock:
            self._close_generator()
            self.shard_index = 0
            self.pass_complete = False

    def _close_generator(self) -> None:
        generator = self._generator
        self._generator = None
        if generator is not None:
            close = getattr(generator, "close", None)
            if callable(close):
                close()

    def _next_item(self, outbound: Path) -> str | None:
        while self.shard_index < ORPHAN_SCAN_SHARDS and not self.pass_complete:
            if self._generator is None or self._outbound != outbound:
                self._close_generator()
                self._outbound = outbound
                self._generator = _iter_shard_entries(outbound, self.shard_index)
            try:
                return next(self._generator)
            except StopIteration:
                self._close_generator()
                self.shard_index += 1
        self.pass_complete = True
        raise StopIteration

    def next_path(self, outbound: Path) -> str | None:
        while True:
            with self._lock:
                if self.pass_complete:
                    return None
                try:
                    item = self._next_item(outbound)
                except StopIteration:
                    self.pass_complete = True
                    return None
            if item is not None:
                return item

    def collect_batch(
        self,
        outbound: Path,
        *,
        max_files: int,
        max_entries: int,
        deadline: float | None = None,
    ) -> _ScanBatch:
        files: list[_ScannedFile] = []
        entries = 0
        budget_hit = False
        with self._lock:
            if self.pass_complete:
                return _ScanBatch((), 0, True, False)
        while len(files) < max_files:
            if entries >= max_entries:
                budget_hit = True
                break
            if deadline is not None and time.monotonic() >= deadline:
                budget_hit = True
                break
            with self._lock:
                if self.pass_complete:
                    return _ScanBatch(tuple(files), entries, True, budget_hit)
                try:
                    item = self._next_item(outbound)
                except StopIteration:
                    self.pass_complete = True
                    return _ScanBatch(tuple(files), entries, True, budget_hit)
            entries += 1
            if item is None:
                continue
            try:
                info = os.lstat(item)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            files.append(
                _ScannedFile(Path(item), int(info.st_size), float(info.st_mtime))
            )
        with self._lock:
            pass_complete = self.pass_complete
        return _ScanBatch(tuple(files), entries, pass_complete, budget_hit)


@dataclass(frozen=True, slots=True)
class OrphanCleanupReport:
    scanned_files: int = 0
    candidate_files: int = 0
    batches: int = 0
    artifact_batch_queries: int = 0
    removed_files: int = 0
    removed_bytes: int = 0
    scanned_entries: int = 0
    skipped_locked: int = 0
    skipped_existing: int = 0
    skipped_db_error: int = 0
    skipped_unknown_tenant: int = 0
    skipped_delete_error: int = 0
    budget_exhausted: bool = False
    database_unavailable: bool = False
    cursor: OrphanScanCursor | None = None

    @property
    def removed(self) -> int:
        return self.removed_files

    @property
    def scanned(self) -> int:
        return self.scanned_files

    @property
    def batch_queries(self) -> int:
        return self.artifact_batch_queries

    def summary(self) -> str:
        return (
            f"orphan-output-cleanup: scanned={self.scanned_files} "
            f"entries={self.scanned_entries} "
            f"candidates={self.candidate_files} batches={self.batches} "
            f"batch_queries={self.artifact_batch_queries} removed={self.removed_files} "
            f"skipped_locked={self.skipped_locked} skipped_db={self.skipped_db_error} "
            f"budget_exhausted={str(self.budget_exhausted).lower()}"
        )


@dataclass(frozen=True, slots=True)
class _OrphanCandidate:
    storage_key: str
    path: Path
    size: int


class _DatabaseUnavailable(RuntimeError):
    pass


async def _run_cleanup_to_completion(
    awaitable: Awaitable[Any],
) -> tuple[bool, BaseException | None, asyncio.CancelledError | None]:
    task = asyncio.ensure_future(awaitable)
    try:
        await asyncio.shield(task)
        return True, None, None
    except asyncio.CancelledError as canceled:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if task.cancelled():
            return False, None, canceled
        try:
            task.result()
        except BaseException as exc:
            return False, exc, canceled
        return True, None, canceled
    except BaseException as exc:
        return False, exc, None


@dataclass
class _CleanupDatabase:
    session: AsyncSession
    connection: AsyncConnection | None = None
    stack: AsyncExitStack | None = None
    discarded: bool = False
    broken: bool = False

    async def close(self) -> None:
        cancelled: asyncio.CancelledError | None = None

        async def step(
            awaitable: Awaitable[Any], event: str | None
        ) -> None:
            nonlocal cancelled
            ok, error, canceled = await _run_cleanup_to_completion(awaitable)
            if canceled is not None:
                cancelled = cancelled or canceled
                self.discarded = True
            if not ok:
                self.discarded = True
                if error is not None and event is not None:
                    logger.warning(
                        event,
                        extra={"error_type": type(error).__name__},
                    )

        if self.connection is not None:
            await step(self.session.close(), None)
            if self.discarded:
                await step(
                    self.connection.invalidate(),
                    "orphan_output_connection_close_failed",
                )
            await step(
                self.connection.close(),
                "orphan_output_connection_close_failed",
            )
            if cancelled is not None:
                raise cancelled
            return
        if self.stack is not None:
            await step(self.stack.aclose(), "orphan_output_db_close_failed")
            if cancelled is not None:
                raise cancelled

    def discard(self) -> None:
        self.discarded = True

    async def recover(self) -> bool:
        try:
            await self.session.rollback()
            return True
        except asyncio.CancelledError:
            self.discarded = True
            self.broken = True
            raise
        except Exception:
            self.discarded = True
            self.broken = True
            return False


def _engine_of(maker: object) -> AsyncEngine | None:
    if isinstance(maker, async_sessionmaker):
        bind = maker.kw.get("bind")
        if isinstance(bind, AsyncEngine):
            return bind
    return None


async def _open_database(session_factory: SessionFactoryProvider) -> _CleanupDatabase:
    try:
        maker = session_factory()
    except Exception as exc:  # noqa: BLE001
        raise _DatabaseUnavailable(type(exc).__name__) from exc
    engine = _engine_of(maker)
    if engine is not None:
        try:
            connection = await asyncio.wait_for(
                engine.connect(), timeout=ORPHAN_DB_CONNECT_TIMEOUT_SEC
            )
        except Exception as exc:  # noqa: BLE001
            raise _DatabaseUnavailable(type(exc).__name__) from exc
        session = AsyncSession(bind=connection, expire_on_commit=False)
        return _CleanupDatabase(session=session, connection=connection)
    stack = AsyncExitStack()
    try:
        session = await stack.enter_async_context(maker())
    except Exception as exc:  # noqa: BLE001
        await stack.aclose()
        raise _DatabaseUnavailable(type(exc).__name__) from exc
    return _CleanupDatabase(session=session, stack=stack)


def _shard_index(name: str) -> int:
    digest = hashlib.sha256(name.encode("utf-8")).digest()
    return digest[0] % ORPHAN_SCAN_SHARDS


def _walk_entries(directory: Path) -> Iterator[str | None]:
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        yield None
                        yield from _walk_entries(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False) and not entry.name.startswith("."):
                        yield entry.path
                    else:
                        yield None
                except OSError:
                    yield None
    except OSError:
        return


def _iter_shard_entries(outbound: Path, shard: int) -> Iterator[str | None]:
    try:
        with os.scandir(outbound) as entries:
            for entry in entries:
                if _shard_index(entry.name) != shard:
                    yield None
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        yield None
                        yield from _walk_entries(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False) and not entry.name.startswith("."):
                        yield entry.path
                    else:
                        yield None
                except OSError:
                    yield None
    except OSError:
        return


def _scan_root(artifact_root: str | Path) -> Path | None:
    store = NfsArtifactStore(artifact_root)
    root = store.root
    outbound = root / "outbound"
    if not outbound.is_dir() or outbound.is_symlink():
        return None
    return root


def _run_id_from_storage_key(storage_key: str) -> uuid.UUID | None:
    parts = storage_key.split("/")
    if len(parts) < 3 or parts[0] != "outbound":
        return None
    try:
        return uuid.UUID(parts[1])
    except ValueError:
        return None


def _unlink_regular(path: Path) -> int | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    os.unlink(path)
    return int(info.st_size)


async def _try_lock(session: AsyncSession, identity: str) -> bool:
    acquired = await session.scalar(
        _LOCK_IDENTITY_SQL, {"identity": identity}
    )
    await session.rollback()
    return bool(acquired)


async def _unlock(session: AsyncSession, identity: str, database: _CleanupDatabase) -> bool:
    try:
        unlocked = bool(
            await session.scalar(_UNLOCK_IDENTITY_SQL, {"identity": identity})
        )
        await session.rollback()
    except asyncio.CancelledError:
        database.discard()
        database.broken = True
        raise
    except Exception as exc:  # noqa: BLE001 - never leave a pooled connection locked
        logger.warning(
            "orphan_output_unlock_failed",
            extra={"error_type": type(exc).__name__},
        )
        database.discard()
        database.broken = True
        return False
    if not unlocked:
        logger.warning("orphan_output_lock_not_held", extra={"lock_identity": identity})
        database.discard()
        database.broken = True
        return False
    return True


async def _load_existing_and_tenants(
    session: AsyncSession,
    candidates: list[_OrphanCandidate],
    *,
    tenant_id: str | None,
) -> tuple[set[str], dict[uuid.UUID, str]]:
    keys = [item.storage_key for item in candidates]
    rows = (
        await session.execute(
            sa.select(Artifact.storage_key, Artifact.tenant_id).where(
                Artifact.storage_key.in_(keys)
            )
        )
    ).all()
    existing = {str(row.storage_key) for row in rows}
    await session.rollback()
    if tenant_id is not None:
        return existing, {}
    orphan_keys = [key for key in keys if key not in existing]
    run_ids = {
        parsed
        for key in orphan_keys
        if (parsed := _run_id_from_storage_key(key)) is not None
    }
    tenants: dict[uuid.UUID, str] = {}
    if run_ids:
        run_rows = (
            await session.execute(
                sa.select(RunRecord.id, RunRecord.tenant_id).where(
                    RunRecord.id.in_(run_ids)
                )
            )
        ).all()
        tenants = {row.id: str(row.tenant_id) for row in run_rows}
        await session.rollback()
    return existing, tenants


async def _collect_scan_batch(
    cursor: OrphanScanCursor,
    outbound: Path,
    *,
    max_files: int,
    max_entries: int,
    deadline: float,
) -> _ScanBatch:
    task = asyncio.create_task(
        asyncio.to_thread(
            cursor.collect_batch,
            outbound,
            max_files=max_files,
            max_entries=max_entries,
            deadline=deadline,
        )
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if task.done() and not task.cancelled():
            try:
                task.exception()
            except BaseException:
                pass
        raise


async def cleanup_orphan_outputs(
    session_factory: SessionFactoryProvider,
    *,
    artifact_root: str | Path,
    cursor: OrphanScanCursor | None = None,
    tenant_id: str | None = None,
    max_files: int | None = None,
    max_entries: int | None = None,
    time_budget_sec: float | None = None,
    db_batch_size: int | None = None,
    grace_sec: float | None = None,
    now: float | None = None,
) -> OrphanCleanupReport:
    """One bounded leader-side cleanup round for ``outbound/**`` final orphan files."""
    max_files_value = ORPHAN_SCAN_MAX_FILES if max_files is None else max_files
    max_entries_value = ORPHAN_SCAN_MAX_ENTRIES if max_entries is None else max_entries
    time_budget = ORPHAN_SCAN_TIME_BUDGET_SEC if time_budget_sec is None else time_budget_sec
    batch_size = ORPHAN_DB_BATCH_SIZE if db_batch_size is None else db_batch_size
    grace = ORPHAN_OUTPUT_GRACE_SEC if grace_sec is None else grace_sec
    if isinstance(max_files_value, bool) or max_files_value < 1:
        raise ValueError("max_files must be positive")
    if isinstance(max_entries_value, bool) or max_entries_value < 1:
        raise ValueError("max_entries must be positive")
    if time_budget <= 0:
        raise ValueError("time_budget_sec must be positive")
    if isinstance(batch_size, bool) or batch_size < 1:
        raise ValueError("db_batch_size must be positive")
    if grace < 0:
        raise ValueError("grace_sec must be non-negative")

    active_cursor = cursor if cursor is not None else OrphanScanCursor()
    if active_cursor.pass_complete:
        active_cursor.reset()
    try:
        root = await asyncio.to_thread(_scan_root, artifact_root)
    except BaseException:
        active_cursor.reset()
        raise
    if root is None:
        active_cursor.reset()
        return OrphanCleanupReport(cursor=active_cursor)
    outbound = root / "outbound"

    stats = {
        "scanned_files": 0,
        "candidate_files": 0,
        "batches": 0,
        "artifact_batch_queries": 0,
        "removed_files": 0,
        "removed_bytes": 0,
        "scanned_entries": 0,
        "skipped_locked": 0,
        "skipped_existing": 0,
        "skipped_db_error": 0,
        "skipped_unknown_tenant": 0,
        "skipped_delete_error": 0,
    }
    budget_exhausted = False
    database_unavailable = False
    started = time.monotonic()
    deadline = started + float(time_budget)
    current_time = time.time() if now is None else float(now)
    database: _CleanupDatabase | None = None
    candidates: list[_OrphanCandidate] = []

    async def ensure_database() -> _CleanupDatabase | None:
        nonlocal database, database_unavailable
        if database is not None and not database.broken:
            return database
        if database_unavailable:
            return None
        try:
            database = await _open_database(session_factory)
            return database
        except _DatabaseUnavailable as exc:
            database_unavailable = True
            active_cursor.reset()
            logger.warning(
                "orphan_output_db_unavailable",
                extra={"error_type": str(exc)},
            )
            return None

    async def flush() -> None:
        nonlocal database, database_unavailable, budget_exhausted
        if not candidates:
            return
        if time.monotonic() >= deadline:
            candidates.clear()
            budget_exhausted = True
            return
        batch = list(candidates)
        candidates.clear()
        handle = await ensure_database()
        if handle is None:
            stats["skipped_db_error"] += len(batch)
            return
        try:
            existing, run_tenants = await _load_existing_and_tenants(
                handle.session, batch, tenant_id=tenant_id
            )
        except asyncio.CancelledError:
            handle.discard()
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed, skip this round
            database_unavailable = True
            stats["skipped_db_error"] += len(batch)
            logger.warning(
                "orphan_output_db_query_failed",
                extra={"error_type": type(exc).__name__},
            )
            active_cursor.reset()
            if not await handle.recover():
                await handle.close()
                database = None
            return
        stats["batches"] += 1
        stats["artifact_batch_queries"] += 1
        for candidate in batch:
            if time.monotonic() >= deadline:
                budget_exhausted = True
                break
            if candidate.storage_key in existing:
                stats["skipped_existing"] += 1
                continue
            if tenant_id is not None:
                resolved_tenant = tenant_id
            else:
                run_id = _run_id_from_storage_key(candidate.storage_key)
                resolved_tenant = (
                    run_tenants.get(run_id) if run_id is not None else None
                ) or ""
            identity = output_artifact_lock_identity(
                resolved_tenant, candidate.storage_key
            )
            lock_acquired = False
            try:
                lock_acquired = await _try_lock(handle.session, identity)
            except asyncio.CancelledError:
                handle.discard()
                raise
            except Exception as exc:  # noqa: BLE001
                database_unavailable = True
                stats["skipped_db_error"] += 1
                logger.warning(
                    "orphan_output_lock_query_failed",
                    extra={
                        "storage_key": candidate.storage_key,
                        "error_type": type(exc).__name__,
                    },
                )
                active_cursor.reset()
                if not await handle.recover():
                    await handle.close()
                    database = None
                return
            if not lock_acquired:
                stats["skipped_locked"] += 1
                logger.warning(
                    "orphan_output_skipped_locked",
                    extra={"storage_key": candidate.storage_key},
                )
                continue
            failure: BaseException | None = None
            try:
                if time.monotonic() >= deadline:
                    budget_exhausted = True
                    continue
                async with handle.session.begin():
                    still_present = await handle.session.scalar(
                        sa.select(Artifact.id)
                        .where(Artifact.storage_key == candidate.storage_key)
                        .limit(1)
                    )
                if still_present is not None:
                    stats["skipped_existing"] += 1
                    continue
                if time.monotonic() >= deadline:
                    budget_exhausted = True
                    continue
                try:
                    removed_size = await asyncio.to_thread(
                        _unlink_regular, candidate.path
                    )
                except OSError as exc:
                    stats["skipped_delete_error"] += 1
                    logger.warning(
                        "orphan_output_delete_failed",
                        extra={
                            "storage_key": candidate.storage_key,
                            "error_type": type(exc).__name__,
                        },
                    )
                    continue
                if removed_size is not None:
                    stats["removed_files"] += 1
                    stats["removed_bytes"] += removed_size
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                failure = exc
                database_unavailable = True
                stats["skipped_db_error"] += 1
                logger.warning(
                    "orphan_output_verify_failed",
                    extra={
                        "storage_key": candidate.storage_key,
                        "error_type": type(exc).__name__,
                    },
                )
                active_cursor.reset()
            finally:
                if not await _unlock(handle.session, identity, handle):
                    database_unavailable = True
            if handle.broken:
                database_unavailable = True
                return
            if failure is not None:
                if not await handle.recover():
                    await handle.close()
                    database = None
                return

    try:
        while True:
            if stats["scanned_files"] >= max_files_value:
                budget_exhausted = True
                break
            if stats["scanned_entries"] >= max_entries_value:
                budget_exhausted = True
                break
            if time.monotonic() >= deadline:
                budget_exhausted = True
                break
            remaining_files = max_files_value - stats["scanned_files"]
            remaining_entries = max_entries_value - stats["scanned_entries"]
            batch = await _collect_scan_batch(
                active_cursor,
                outbound,
                max_files=min(remaining_files, batch_size),
                max_entries=remaining_entries,
                deadline=deadline,
            )
            stats["scanned_entries"] += batch.entries
            for scanned in batch.files:
                stats["scanned_files"] += 1
                if current_time - scanned.mtime < grace:
                    continue
                try:
                    storage_key = scanned.path.relative_to(root).as_posix()
                except ValueError:
                    continue
                candidates.append(
                    _OrphanCandidate(
                        storage_key=storage_key,
                        path=scanned.path,
                        size=scanned.size,
                    )
                )
                stats["candidate_files"] += 1
                if len(candidates) >= batch_size:
                    await flush()
                    if database_unavailable or budget_exhausted:
                        break
            if database_unavailable:
                break
            if budget_exhausted:
                break
            if batch.budget_hit:
                budget_exhausted = True
                break
            if batch.pass_complete:
                break
        if candidates:
            await flush()
    except BaseException:
        active_cursor.reset()
        raise
    finally:
        if database is not None:
            await database.close()
            database = None
        if budget_exhausted:
            logger.warning(
                "orphan_output_scan_budget_exhausted",
                extra={
                    "scanned_files": stats["scanned_files"],
                    "scanned_entries": stats["scanned_entries"],
                    "time_budget_sec": time_budget,
                },
            )

    report = OrphanCleanupReport(
        **stats,
        budget_exhausted=budget_exhausted,
        database_unavailable=database_unavailable,
        cursor=active_cursor,
    )
    if report.scanned_files or report.removed_files or report.skipped_locked:
        logger.info("orphan_output_cleanup_tick", extra={"summary": report.summary()})
    return report


__all__ = [
    "ORPHAN_DB_BATCH_SIZE",
    "ORPHAN_OUTPUT_GRACE_SEC",
    "ORPHAN_SCAN_MAX_ENTRIES",
    "ORPHAN_SCAN_MAX_FILES",
    "ORPHAN_SCAN_TIME_BUDGET_SEC",
    "OrphanCleanupReport",
    "OrphanScanCursor",
    "cleanup_orphan_outputs",
]
