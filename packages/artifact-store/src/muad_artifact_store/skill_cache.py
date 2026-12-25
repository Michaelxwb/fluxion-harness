from __future__ import annotations

import asyncio
import compileall
import hashlib
import os
import shutil
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path

from muad_logging import get_logger

from .nfs import NfsArtifactStore

logger = get_logger(__name__)

#: Closed status vocabulary for the host-owned precompile counter.
PRECOMPILE_PRECOMPILED = "PRECOMPILED"
PRECOMPILE_DEGRADED = "DEGRADED"
PRECOMPILE_SKIPPED = "SKIPPED"


class SkillArtifactCacheError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class SkillArtifactCache:
    def __init__(
        self,
        store: NfsArtifactStore,
        cache_root: str | Path,
        *,
        on_precompile_status: Callable[[str], None] | None = None,
    ) -> None:
        self.store = store
        self.cache_root = Path(cache_root)
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self._on_precompile_status = on_precompile_status
        self._memory_index: dict[str, Path] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    async def ensure(self, *, artifact_id: str, storage_key: str, checksum: str) -> Path:
        normalized = checksum.removeprefix("sha256:")

        indexed = self._memory_index.get(normalized)
        if indexed is not None and (indexed / "READY").exists():
            return indexed

        final_dir = self.cache_root / normalized
        if (final_dir / "READY").exists():
            self._memory_index[normalized] = final_dir
            return final_dir

        lock = await self._lock_for(normalized)
        async with lock:
            if (final_dir / "READY").exists():
                self._memory_index[normalized] = final_dir
                return final_dir
            return await asyncio.to_thread(
                self._prepare,
                artifact_id,
                storage_key,
                normalized,
                final_dir,
            )

    async def _lock_for(self, checksum: str) -> asyncio.Lock:
        async with self._guard:
            return self._locks.setdefault(checksum, asyncio.Lock())

    def _prepare(
        self,
        artifact_id: str,
        storage_key: str,
        checksum: str,
        final_dir: Path,
    ) -> Path:
        source = self.store.resolve(storage_key)
        if not source.is_file():
            raise SkillArtifactCacheError("SKILL_ARTIFACT_UNAVAILABLE")

        digest = hashlib.sha256()
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != checksum:
            raise SkillArtifactCacheError("SKILL_ARTIFACT_INTEGRITY_ERROR")

        temp_root = Path(tempfile.mkdtemp(prefix=f".tmp-{checksum[:12]}-", dir=self.cache_root))
        try:
            local_zip = temp_root / "skill.zip"
            shutil.copy2(source, local_zip)
            unpack_dir = temp_root / "unpacked"
            unpack_dir.mkdir()

            with zipfile.ZipFile(local_zip) as archive:
                self._safe_extract(archive, unpack_dir)

            # Only compile bytes in the writable cache copy; never execute package code
            # and never write to the artifact store or a read-only mount.
            self._precompile_python(unpack_dir)

            (unpack_dir / "READY").write_text(
                f"artifact_id={artifact_id}\nchecksum={checksum}\n",
                encoding="utf-8",
            )

            if final_dir.exists():
                shutil.rmtree(final_dir)
            os.replace(unpack_dir, final_dir)
            self._memory_index[checksum] = final_dir
            return final_dir
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)

    def _precompile_python(self, unpack_dir: Path) -> None:
        try:
            sources = sorted(
                path
                for path in unpack_dir.rglob("*.py")
                if path.is_file() and not path.is_symlink()
            )
        except OSError as exc:
            self._report_precompile(
                PRECOMPILE_DEGRADED, reason=type(exc).__name__, failed=0, total=0
            )
            return
        if not sources:
            self._set_precompile_status(PRECOMPILE_SKIPPED)
            return
        failed = 0
        last_error = ""
        for source in sources:
            try:
                if not compileall.compile_file(source, quiet=2, force=True):
                    failed += 1
                    last_error = last_error or "PyCompileError"
            except Exception as exc:  # noqa: BLE001 - optimization must degrade, not fail execution
                failed += 1
                last_error = last_error or type(exc).__name__
        if failed:
            self._report_precompile(
                PRECOMPILE_DEGRADED,
                reason=last_error,
                failed=failed,
                total=len(sources),
            )
        else:
            self._set_precompile_status(PRECOMPILE_PRECOMPILED)

    def _report_precompile(
        self, status: str, *, reason: str, failed: int, total: int
    ) -> None:
        logger.warning(
            "skill_precompile_degraded status=%s reason=%s failed=%d total=%d",
            status,
            reason,
            failed,
            total,
        )
        self._set_precompile_status(status)

    def _set_precompile_status(self, status: str) -> None:
        if self._on_precompile_status is None:
            return
        try:
            self._on_precompile_status(status)
        except Exception as exc:  # noqa: BLE001 - metrics callback must not break cache preparation
            logger.warning(
                "skill_precompile_status_callback_failed error=%s",
                type(exc).__name__,
            )

    @staticmethod
    def _safe_extract(archive: zipfile.ZipFile, destination: Path) -> None:
        root = destination.resolve()
        for member in archive.infolist():
            target = (destination / member.filename).resolve()
            if target != root and root not in target.parents:
                raise SkillArtifactCacheError("SKILL_ARTIFACT_UNAVAILABLE")
        archive.extractall(destination)
