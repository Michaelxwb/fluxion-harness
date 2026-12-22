"""Persist user-facing text or binary artifacts with run-scoped ownership."""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import re
import stat
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

import sqlalchemy as sa
from muad_agent_core.skill import OutputFile
from muad_artifact_store import ArtifactContentMismatch, NfsArtifactStore
from muad_contracts.attachments import ALLOWED_ATTACHMENT_MEDIA_TYPES
from muad_logging import get_logger
from muad_skill_sdk.path_safety import UnsafePathError, open_file_no_follow
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker

from ...infrastructure.db import SessionFactoryProvider
from ...infrastructure.models.runtime import Artifact
from .outbound_locks import logical_artifact_lock_identity, output_artifact_lock_identity

logger = get_logger(__name__)

OUTPUT_ARTIFACT_TYPE = "OUTPUT"
#: 旧名称保留为同一值的别名：调用方迁移期间不需要改 import，但落库类型只有 OUTPUT。
AGENT_OUTPUT_ARTIFACT_TYPE = OUTPUT_ARTIFACT_TYPE
MAX_OUTPUT_BYTES = 50 * 1024 * 1024
OutputKind = Literal["IMAGE", "DOCUMENT", "OTHER"]
PinnedSession = AsyncSession | AsyncConnection
#: Finite idempotent retries while the session advisory lock is still held.
COMMIT_RETRY_ATTEMPTS = 2
_LOCK_SQL = sa.text("SELECT pg_advisory_lock(hashtextextended(:identity, 0))")
_UNLOCK_SQL = sa.text("SELECT pg_advisory_unlock(hashtextextended(:identity, 0))")
_XACT_LOCK_SQL = sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))")
_REGISTERED_ID_SQL = sa.text(
    "SELECT artifact.id FROM runtime.artifact "
    "WHERE artifact.tenant_id = :tenant_id "
    "AND artifact.run_id = :run_id "
    "AND artifact.artifact_type = :artifact_type "
    "AND artifact.checksum = :checksum "
    "AND artifact.is_deleted = false "
    "AND artifact.metadata_json ->> 'relative_path' = :relative_path "
    "LIMIT 1"
)
_INSERT_ARTIFACT_SQL = sa.text(
    "INSERT INTO runtime.artifact ("
    "id, tenant_id, run_id, task_id, conversation_id, agent_id, user_id, "
    "artifact_type, logical_file_id, version, storage_key, media_type, size, checksum, metadata_json"
    ") VALUES ("
    ":id, :tenant_id, :run_id, :task_id, :conversation_id, :agent_id, :user_id, "
    ":artifact_type, :logical_file_id, :version, :storage_key, :media_type, :size, :checksum, "
    "CAST(:metadata_json AS jsonb)"
    ") ON CONFLICT DO NOTHING RETURNING id"
)
_REGISTERED_CACHE_LIMIT = 512
_REGISTERED_CACHE_SQL = sa.text(
    "SELECT artifact.id, artifact.checksum, artifact.metadata_json ->> 'relative_path' "
    "FROM runtime.artifact "
    "WHERE artifact.tenant_id = :tenant_id "
    "AND artifact.run_id = :run_id "
    "AND artifact.artifact_type = :artifact_type "
    "AND artifact.is_deleted = false "
    "AND artifact.metadata_json ->> 'relative_path' IS NOT NULL "
    "LIMIT :limit"
)


class _CommitUnverified(RuntimeError):
    def __init__(self, cause: BaseException) -> None:
        self.cause = cause
        super().__init__(str(cause))


class _AppendLimitExceeded(ValueError):
    pass


class OutputArtifactError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class OutputScope:
    tenant_id: str
    run_id: uuid.UUID | None
    conversation_id: uuid.UUID | None
    #: 产物归属：历史产出按 agent + user 检索（跨会话）。
    agent_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None


def output_version_key(run_id: uuid.UUID | None, artifact_id: uuid.UUID, version: int | str) -> str:
    """产物的不可变存储键。`version` 允许是**不透明后缀**（追加写用 uuid），不一定是序号。"""
    return f"outbound/{run_id}/{artifact_id}/v{version}"


class OutputArtifactWriter:
    def __init__(
        self, *, artifact_root: str | Path, session_factory: SessionFactoryProvider, scope: OutputScope
    ) -> None:
        self._store = NfsArtifactStore(artifact_root)
        self._session_factory = session_factory
        self.scope = scope
        self._registered_cache: dict[tuple[str, str], uuid.UUID] | None = None
        self._registered_cache_disabled = False

    def _engine_of(self, maker: object) -> AsyncEngine | None:
        if isinstance(maker, async_sessionmaker):
            bind = maker.kw.get("bind")
            if isinstance(bind, AsyncEngine):
                return bind
        return None

    @asynccontextmanager
    async def _pinned_database(
        self, *, autocommit_precheck: bool = False
    ) -> AsyncIterator[tuple[PinnedSession, Any]]:
        """One physical connection for registration precheck + xact lock + short transaction."""
        maker = self._session_factory()
        engine = self._engine_of(maker)
        if engine is None:
            session = maker()
            discarded = {"value": False}

            async def discard() -> None:
                discarded["value"] = True

            async with session as active:
                yield active, discard
            return
        connection = await engine.connect()
        discarded = {"value": False}

        async def discard() -> None:
            discarded["value"] = True

        try:
            if autocommit_precheck:
                await connection.execution_options(isolation_level="AUTOCOMMIT")
            yield connection, discard
        finally:
            failed = False
            try:
                if autocommit_precheck:
                    if connection.in_transaction():
                        await connection.rollback()
                    await connection.execution_options(isolation_level="READ COMMITTED")
            except BaseException:
                failed = True
            try:
                if failed or discarded["value"]:
                    await connection.invalidate()
                await connection.close()
            except BaseException as exc:  # noqa: BLE001
                logger.warning(
                    "output_artifact_connection_close_failed",
                    extra={"error_type": type(exc).__name__},
                )

    @staticmethod
    async def _finish_precheck(session: PinnedSession) -> None:
        if isinstance(session, AsyncConnection):
            if session.in_transaction():
                await session.rollback()
            await session.execution_options(isolation_level="READ COMMITTED")
        else:
            await session.rollback()

    @staticmethod
    async def _acquire_session_lock(session: AsyncSession, identity: str) -> None:
        await session.execute(_LOCK_SQL, {"identity": identity})
        await session.rollback()

    @staticmethod
    async def _release_session_lock(
        session: AsyncSession, identity: str, discard: Any
    ) -> None:
        try:
            result = await session.execute(_UNLOCK_SQL, {"identity": identity})
            unlocked = bool(result.scalar())
            if not unlocked:
                logger.warning(
                    "output_artifact_lock_not_held",
                    extra={"lock_identity": identity},
                )
                await discard()
        except BaseException as exc:  # noqa: BLE001 - never return a locked connection
            logger.warning(
                "output_artifact_unlock_failed",
                extra={"error_type": type(exc).__name__},
            )
            await discard()

    def _stage_bytes(self, data: bytes) -> Path:
        try:
            return self._store.stage_bytes(data)
        except OSError as exc:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物文件保存失败") from exc

    async def save(
        self,
        data: bytes,
        *,
        filename: str,
        media_type: str,
        kind: OutputKind,
        metadata: dict[str, object] | None = None,
    ) -> Artifact:
        if self.scope.run_id is None:
            raise OutputArtifactError("ATTACHMENT_WRITE_UNAVAILABLE", "当前运行不支持写出产物")
        if len(data) > MAX_OUTPUT_BYTES:
            raise OutputArtifactError("ATTACHMENT_TOO_LARGE", f"产物超过上限（{MAX_OUTPUT_BYTES} 字节）")

        def prepare() -> tuple[Artifact, Path]:
            row = self._row(
                data, filename=filename, media_type=media_type, kind=kind, metadata=metadata
            )
            return row, self._stage_bytes(data)

        row, staged = await asyncio.to_thread(prepare)
        try:
            await self._publish_staged_row(
                row, staged, relative_path=None, dedupe=False
            )
        finally:
            await asyncio.to_thread(self._store.discard_staged, staged)
        return row

    async def _registered_id_in(
        self, session: PinnedSession, relative_path: str, checksum: str
    ) -> uuid.UUID | None:
        if self.scope.run_id is None:
            raise OutputArtifactError("ATTACHMENT_WRITE_UNAVAILABLE", "当前运行不支持写出产物")
        found: uuid.UUID | None = await session.scalar(
            _REGISTERED_ID_SQL,
            {
                "tenant_id": self.scope.tenant_id,
                "run_id": self.scope.run_id,
                "artifact_type": OUTPUT_ARTIFACT_TYPE,
                "checksum": checksum,
                "relative_path": relative_path,
            },
        )
        return found

    def _cached_precheck(
        self, relative_path: str, checksum: str
    ) -> tuple[uuid.UUID | None, str]:
        cache = self._registered_cache
        if cache is not None:
            found = cache.get((relative_path, checksum))
            if found is not None:
                return found, "hit"
            return None, "miss"
        if self._registered_cache_disabled:
            return None, "query"
        return None, "load"

    async def _load_registered_cache(
        self, session: PinnedSession, relative_path: str, checksum: str
    ) -> uuid.UUID | None:
        if self.scope.run_id is None:
            raise OutputArtifactError("ATTACHMENT_WRITE_UNAVAILABLE", "当前运行不支持写出产物")
        rows = (
            await session.execute(
                _REGISTERED_CACHE_SQL,
                {
                    "tenant_id": self.scope.tenant_id,
                    "run_id": self.scope.run_id,
                    "artifact_type": OUTPUT_ARTIFACT_TYPE,
                    "limit": _REGISTERED_CACHE_LIMIT + 1,
                },
            )
        ).all()
        if len(rows) > _REGISTERED_CACHE_LIMIT:
            self._registered_cache_disabled = True
            return await self._registered_id_in(session, relative_path, checksum)
        cache: dict[tuple[str, str], uuid.UUID] = {}
        for artifact_id, row_checksum, row_path in rows:
            if row_path is None:
                continue
            cache[(str(row_path), str(row_checksum))] = uuid.UUID(str(artifact_id))
        self._registered_cache = cache
        return cache.get((relative_path, checksum))

    def _remember_registered(
        self, relative_path: str, checksum: str, artifact_id: uuid.UUID
    ) -> None:
        cache = self._registered_cache
        if not isinstance(cache, dict):
            return
        key = (relative_path, checksum)
        if key not in cache and len(cache) >= _REGISTERED_CACHE_LIMIT:
            self._registered_cache = None
            self._registered_cache_disabled = True
            return
        cache[key] = artifact_id

    def _invalidate_registered_cache(self) -> None:
        self._registered_cache = None

    async def _precheck_registration(
        self, relative_path: str, checksum: str, mode: str
    ) -> uuid.UUID | None:
        if mode == "miss":
            return None
        async with self._pinned_database(autocommit_precheck=True) as (session, _discard):
            if mode == "load":
                existing = await self._load_registered_cache(
                    session, relative_path, checksum
                )
            else:
                existing = await self._registered_id_in(
                    session, relative_path, checksum
                )
            await self._finish_precheck(session)
            return existing

    async def _lookup_registered_after_stage_error(
        self, relative_path: str, checksum: str
    ) -> uuid.UUID | None:
        try:
            existing = await self._precheck_registration(
                relative_path, checksum, "query"
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - keep original stage error
            logger.warning(
                "output_artifact_fallback_lookup_failed",
                extra={"error_type": type(exc).__name__},
            )
            return None
        if existing is not None:
            self._remember_registered(relative_path, checksum, existing)
        return existing

    async def find_registered(self, *, relative_path: str, checksum: str) -> uuid.UUID | None:
        """本 Run 里已经登记过的**同路径同内容**产物（重试复用；内容变了就是新产物）。"""
        if self.scope.run_id is None:
            return None
        async with self._session_factory()() as session:
            return await self._registered_id_in(session, relative_path, checksum)

    async def find_trusted_skill_output(
        self, *, workspace_relative_path: str, checksum: str
    ) -> uuid.UUID | None:
        """Recovery lookup for a previously integrity-approved Skill output (one query)."""
        if self.scope.run_id is None:
            return None
        async with self._session_factory()() as session:
            found: uuid.UUID | None = await session.scalar(
                sa.select(Artifact.id)
                .where(
                    Artifact.tenant_id == self.scope.tenant_id,
                    Artifact.run_id == self.scope.run_id,
                    Artifact.artifact_type == OUTPUT_ARTIFACT_TYPE,
                    Artifact.checksum == checksum,
                    Artifact.is_deleted.is_(False),
                    Artifact.metadata_json["skill_output_trusted"].astext == "true",
                    Artifact.metadata_json["workspace_relative_path"].astext
                    == workspace_relative_path,
                )
                .limit(1)
            )
            return found

    @staticmethod
    def _insert_values(row: Artifact) -> dict[str, object]:
        return {
            "id": row.id,
            "tenant_id": row.tenant_id,
            "run_id": row.run_id,
            "task_id": row.task_id,
            "conversation_id": row.conversation_id,
            "agent_id": row.agent_id,
            "user_id": row.user_id,
            "artifact_type": row.artifact_type,
            "logical_file_id": row.logical_file_id,
            "version": row.version,
            "storage_key": row.storage_key,
            "media_type": row.media_type,
            "size": row.size,
            "checksum": row.checksum,
            "metadata_json": row.metadata_json,
        }

    @staticmethod
    def _discard_written(path: Path | None, *, note: str) -> None:
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "output_artifact_cleanup_failed",
                extra={"path": str(path), "error_type": type(exc).__name__, "note": note},
            )

    def _output_location(
        self, output: OutputFile, relative_path: str
    ) -> tuple[Path, tuple[str, ...]]:
        relative = PurePosixPath(relative_path)
        if (
            not relative.parts
            or relative.is_absolute()
            or ".." in relative.parts
            or "\\" in relative_path
            or "\x00" in relative_path
        ):
            raise OutputArtifactError("ATTACHMENT_PATH_INVALID", "产物路径不合法")
        if output.workspace_root is not None:
            return Path(output.workspace_root), relative.parts
        path = Path(output.path)
        parts = relative.parts
        if len(path.parts) >= len(parts) and tuple(path.parts[-len(parts):]) == parts:
            return Path(*path.parts[: -len(parts)]), parts
        return path.parent, (path.name,)

    def _stage_output_file(
        self, output: OutputFile, root: Path, parts: tuple[str, ...]
    ) -> Path:
        try:
            descriptor = open_file_no_follow(root, parts)
        except (OSError, UnsafePathError) as exc:
            raise OutputArtifactError("ATTACHMENT_NOT_FOUND", "产物文件不可读") from exc
        try:
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != output.size:
                    raise OutputArtifactError(
                        "ARTIFACT_WRITE_FAILED", "产物文件已变化，请重新核验后交付"
                    )
                return self._store.stage_stream(
                    stream,
                    expected_size=output.size,
                    expected_checksum=output.checksum,
                )
        except OutputArtifactError:
            raise
        except ArtifactContentMismatch as exc:
            raise OutputArtifactError(
                "ARTIFACT_WRITE_FAILED", "产物文件已变化，请重新核验后交付"
            ) from exc
        except OSError as exc:
            raise OutputArtifactError("ATTACHMENT_NOT_FOUND", "产物文件不可读") from exc

    def _discard_published_key(self, storage_key: str) -> None:
        try:
            path = self._store.resolve(storage_key)
        except ValueError:
            return
        self._discard_written(path, note="registration_loser")

    async def save_registered_file(
        self,
        output: OutputFile,
        *,
        relative_path: str,
        media_type: str,
        kind: OutputKind,
        metadata: dict[str, object] | None = None,
    ) -> uuid.UUID:
        """Stream a workspace file into an immutable outbound key, then persist its row."""
        if self.scope.run_id is None:
            raise OutputArtifactError("ATTACHMENT_WRITE_UNAVAILABLE", "当前运行不支持写出产物")
        if output.size > MAX_OUTPUT_BYTES:
            raise OutputArtifactError("ATTACHMENT_TOO_LARGE", "产物文件超过可交付上限")
        canonical = _normalized_output_path(relative_path) or relative_path
        cached, precheck_mode = self._cached_precheck(canonical, output.checksum)
        if cached is not None:
            return cached
        root, parts = self._output_location(output, canonical)
        try:
            existing = await self._precheck_registration(
                canonical, output.checksum, precheck_mode
            )
        except SQLAlchemyError as exc:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物登记失败") from exc
        if existing is not None:
            return existing
        row = self._new_row(
            checksum=output.checksum,
            size=output.size,
            filename=Path(canonical).name,
            media_type=media_type,
            kind=kind,
            metadata={
                "relative_path": canonical,
                "skill_output": True,
                **(metadata or {}),
            },
        )
        try:
            staged = await asyncio.to_thread(
                self._stage_output_file, output, root, parts
            )
        except OutputArtifactError:
            existing = await self._lookup_registered_after_stage_error(
                canonical, output.checksum
            )
            if existing is not None:
                return existing
            raise
        try:
            async with self._pinned_database() as (session, discard):
                return await self._publish_staged_locked(
                    session,
                    discard,
                    row,
                    staged,
                    relative_path=canonical,
                    dedupe=True,
                )
        except SQLAlchemyError as exc:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物登记失败") from exc
        finally:
            await asyncio.to_thread(self._store.discard_staged, staged)

    async def save_registered(
        self,
        data: bytes,
        *,
        relative_path: str,
        media_type: str,
        kind: OutputKind,
        metadata: dict[str, object] | None = None,
    ) -> uuid.UUID:
        if self.scope.run_id is None:
            raise OutputArtifactError("ATTACHMENT_WRITE_UNAVAILABLE", "当前运行不支持写出产物")
        if len(data) > MAX_OUTPUT_BYTES:
            raise OutputArtifactError("ARTIFACT_TOO_LARGE", f"产物超过上限（{MAX_OUTPUT_BYTES} 字节）")
        canonical = _normalized_output_path(relative_path) or relative_path
        checksum = await asyncio.to_thread(
            lambda: "sha256:" + hashlib.sha256(data).hexdigest()
        )
        cached, precheck_mode = self._cached_precheck(canonical, checksum)
        if cached is not None:
            return cached
        try:
            existing = await self._precheck_registration(
                canonical, checksum, precheck_mode
            )
        except SQLAlchemyError as exc:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物登记失败") from exc
        if existing is not None:
            return existing
        row = self._new_row(
            checksum=checksum,
            size=len(data),
            filename=Path(canonical).name,
            media_type=media_type,
            kind=kind,
            metadata={
                "relative_path": canonical,
                "skill_output": True,
                **(metadata or {}),
            },
        )
        staged = await asyncio.to_thread(self._stage_bytes, data)
        try:
            async with self._pinned_database() as (session, discard):
                return await self._publish_staged_locked(
                    session,
                    discard,
                    row,
                    staged,
                    relative_path=canonical,
                    dedupe=True,
                )
        except SQLAlchemyError as exc:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物登记失败") from exc
        finally:
            await asyncio.to_thread(self._store.discard_staged, staged)

    async def _publish_staged_row(
        self,
        row: Artifact,
        staged: Path,
        *,
        relative_path: str | None,
        dedupe: bool,
    ) -> uuid.UUID:
        async with self._pinned_database() as (session, discard):
            return await self._publish_staged_locked(
                session,
                discard,
                row,
                staged,
                relative_path=relative_path,
                dedupe=dedupe,
            )

    async def _publish_staged_locked(
        self,
        session: PinnedSession,
        discard: Any,
        row: Artifact,
        staged: Path,
        *,
        relative_path: str | None,
        dedupe: bool,
    ) -> uuid.UUID:
        identity = output_artifact_lock_identity(row.tenant_id, row.storage_key)
        publish_state = {"published": False}
        cleanup_own = False
        preserve = False
        result_id: uuid.UUID | None = None
        try:
            try:
                result_id, duplicate = await self._commit_registration_with_retry(
                    session,
                    row,
                    staged,
                    relative_path=relative_path,
                    dedupe=dedupe,
                    identity=identity,
                    publish_state=publish_state,
                )
                cleanup_own = duplicate
            except asyncio.CancelledError:
                preserve = True
                self._invalidate_registered_cache()
                await discard()
                raise
            except _CommitUnverified as exc:
                preserve = True
                self._invalidate_registered_cache()
                await discard()
                logger.warning(
                    "output_artifact_commit_unverified",
                    extra={
                        "artifact_id": str(row.id),
                        "error_type": type(exc.cause).__name__,
                        "verification": "uncertain",
                    },
                )
                raise exc.cause from exc.cause
            except BaseException:
                cleanup_own = bool(publish_state["published"])
                self._invalidate_registered_cache()
                raise
        finally:
            if publish_state["published"] and cleanup_own and not preserve:
                await asyncio.to_thread(self._discard_published_key, row.storage_key)
        if result_id is None:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物登记失败")
        if relative_path is not None:
            self._remember_registered(relative_path, row.checksum, result_id)
        return result_id

    async def _publish_staged_for_attempt(
        self,
        staged: Path,
        storage_key: str,
        *,
        retry: bool,
        publish_state: dict[str, bool],
    ) -> None:
        try:
            await asyncio.to_thread(self._store.publish_staged, staged, storage_key)
        except FileExistsError as exc:
            if retry:
                publish_state["published"] = True
                return
            raise OutputArtifactError(
                "ARTIFACT_WRITE_FAILED", "产物文件保存失败"
            ) from exc
        except OSError as exc:
            raise OutputArtifactError(
                "ARTIFACT_WRITE_FAILED", "产物文件保存失败"
            ) from exc
        publish_state["published"] = True

    async def _verified_row_id(
        self, session: PinnedSession, row: Artifact
    ) -> uuid.UUID | None:
        async with session.begin():
            return cast(
                uuid.UUID | None,
                await session.scalar(
                    sa.select(Artifact.id).where(
                        Artifact.id == row.id,
                        Artifact.tenant_id == row.tenant_id,
                    )
                ),
            )

    async def _commit_registration_with_retry(
        self,
        session: PinnedSession,
        row: Artifact,
        staged: Path,
        *,
        relative_path: str | None,
        dedupe: bool,
        identity: str,
        publish_state: dict[str, bool],
    ) -> tuple[uuid.UUID, bool]:
        last_error: BaseException | None = None
        uncertain = False
        for attempt in range(COMMIT_RETRY_ATTEMPTS + 1):
            if attempt > 0:
                try:
                    await session.rollback()
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    cause = last_error or exc
                    raise _CommitUnverified(cause) from cause
                try:
                    found = await self._verified_row_id(session, row)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if uncertain and last_error is None:
                        last_error = exc
                    found = None
                if found is not None:
                    return found, False
            body_done = False
            try:
                async with session.begin():
                    await session.execute(_XACT_LOCK_SQL, {"identity": identity})
                    await self._publish_staged_for_attempt(
                        staged,
                        row.storage_key,
                        retry=attempt > 0,
                        publish_state=publish_state,
                    )
                    outcome = await self._registration_transaction_body(
                        session,
                        row,
                        relative_path=relative_path,
                        dedupe=dedupe,
                    )
                    body_done = True
                    await session.commit()
                return outcome
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                if not body_done:
                    if uncertain:
                        cause = last_error or exc
                        raise _CommitUnverified(cause) from cause
                    raise
                uncertain = True
                last_error = exc
                if attempt >= COMMIT_RETRY_ATTEMPTS:
                    raise _CommitUnverified(exc) from exc
        raise _CommitUnverified(last_error or OutputArtifactError(
            "ARTIFACT_WRITE_FAILED", "产物登记失败"
        ))

    async def _registration_transaction_body(
        self,
        session: PinnedSession,
        row: Artifact,
        *,
        relative_path: str | None,
        dedupe: bool,
    ) -> tuple[uuid.UUID, bool]:
        values = self._insert_values(row)
        metadata_json = values.pop("metadata_json")
        inserted = await session.scalar(
            _INSERT_ARTIFACT_SQL,
            {
                **values,
                "metadata_json": json.dumps(metadata_json, ensure_ascii=False),
            },
        )
        if inserted is not None:
            return inserted, False
        if dedupe and relative_path is not None:
            existing = await self._registered_id_in(session, relative_path, row.checksum)
        else:
            existing = await session.scalar(
                sa.select(Artifact.id).where(
                    Artifact.id == row.id,
                    Artifact.tenant_id == row.tenant_id,
                )
            )
        if existing is None:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物登记冲突但未找到既有记录")
        if not dedupe and existing != row.id:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物登记冲突但未找到既有记录")
        return existing, dedupe and existing != row.id

    def _prepare_append_row(
        self,
        latest: Artifact,
        content: bytes,
        *,
        new_id: uuid.UUID,
        storage_key: str,
        max_bytes: int,
    ) -> tuple[Artifact, Path]:
        filename = _artifact_filename(latest)
        if latest.size > max_bytes:
            raise _AppendLimitExceeded
        try:
            existing = self._store.resolve(latest.storage_key).read_bytes()
        except (OSError, ValueError) as exc:
            raise OutputArtifactError("ATTACHMENT_NOT_FOUND", "附件内容不可读") from exc
        merged = existing + content
        if len(merged) > max_bytes:
            raise _AppendLimitExceeded
        checksum = "sha256:" + hashlib.sha256(merged).hexdigest()
        row = Artifact(
            id=new_id,
            tenant_id=latest.tenant_id,
            run_id=latest.run_id,
            task_id=None,
            conversation_id=latest.conversation_id,
            agent_id=latest.agent_id,
            user_id=latest.user_id,
            artifact_type=latest.artifact_type,
            logical_file_id=latest.logical_file_id,
            version=latest.version + 1,
            storage_key=storage_key,
            media_type=latest.media_type,
            size=len(merged),
            checksum=checksum,
            metadata_json=dict(latest.metadata_json or {}),
        )
        try:
            staged = self._store.stage_bytes(merged)
        except OSError as exc:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物文件保存失败") from exc
        return row, staged

    async def append_artifact(
        self,
        artifact_id: uuid.UUID,
        content: bytes,
        *,
        max_bytes: int,
    ) -> Artifact:
        if self.scope.run_id is None:
            raise OutputArtifactError("ATTACHMENT_WRITE_UNAVAILABLE", "当前运行不支持写出产物")
        async with self._session_factory()() as lookup_session:
            row = await lookup_session.scalar(
                sa.select(Artifact).where(
                    Artifact.id == artifact_id,
                    Artifact.tenant_id == self.scope.tenant_id,
                    Artifact.run_id == self.scope.run_id,
                    Artifact.is_deleted.is_(False),
                )
            )
        if row is None:
            raise OutputArtifactError("ATTACHMENT_NOT_FOUND", "附件不存在或不可访问")
        if row.artifact_type != OUTPUT_ARTIFACT_TYPE:
            raise OutputArtifactError(
                "ATTACHMENT_TYPE_UNSUPPORTED",
                f"{_artifact_filename(row)}：只能追加本次运行自己写出的产物",
            )
        logical_identity = logical_artifact_lock_identity(row.tenant_id, row.logical_file_id)
        async with self._pinned_database() as (session, discard):
            logical_locked = False
            staged: Path | None = None
            try:
                await self._acquire_session_lock(session, logical_identity)
                logical_locked = True
                async with session.begin():
                    latest_mapping = (
                        await session.execute(
                            sa.select(Artifact.__table__)
                            .where(
                                Artifact.tenant_id == row.tenant_id,
                                Artifact.logical_file_id == row.logical_file_id,
                                Artifact.is_deleted.is_(False),
                            )
                            .order_by(Artifact.version.desc())
                            .limit(1)
                        )
                    ).mappings().one_or_none()
                latest = (
                    Artifact(**latest_mapping)
                    if latest_mapping is not None
                    else None
                )
                if latest is None:
                    raise OutputArtifactError("ATTACHMENT_NOT_FOUND", "附件不存在或不可访问")
                new_id = uuid.uuid4()
                storage_key = output_version_key(
                    latest.run_id, new_id, uuid.uuid4().hex
                )
                try:
                    new_row, staged = await asyncio.to_thread(
                        self._prepare_append_row,
                        latest,
                        content,
                        new_id=new_id,
                        storage_key=storage_key,
                        max_bytes=max_bytes,
                    )
                except _AppendLimitExceeded:
                    raise OutputArtifactError(
                        "ATTACHMENT_TOO_LARGE",
                        f"{_artifact_filename(latest)}：追加后超过上限（{max_bytes} 字节），已有内容未改动",
                    ) from None
                await self._publish_staged_locked(
                    session,
                    discard,
                    new_row,
                    staged,
                    relative_path=None,
                    dedupe=False,
                )
                return new_row
            finally:
                if staged is not None:
                    await asyncio.to_thread(self._store.discard_staged, staged)
                if logical_locked:
                    await self._release_session_lock(session, logical_identity, discard)

    async def find_artifact(self, *, relative_path: str, source: str) -> Artifact | None:
        """本 Run 里同一逻辑路径、同一来源的产物；导出幂等键不依赖可变内容哈希。"""
        if self.scope.run_id is None:
            return None
        async with self._session_factory()() as session:
            return cast(
                Artifact | None,
                await session.scalar(
                    sa.select(Artifact)
                    .where(
                        Artifact.tenant_id == self.scope.tenant_id,
                        Artifact.run_id == self.scope.run_id,
                        ((Artifact.is_deleted) == sa.false()),
                        Artifact.metadata_json["relative_path"].astext == relative_path,
                        Artifact.metadata_json["source"].astext == source,
                    )
                    .limit(1)
                ),
            )

    def _new_row(
        self,
        *,
        checksum: str,
        size: int,
        filename: str,
        media_type: str,
        kind: OutputKind,
        metadata: dict[str, object] | None = None,
    ) -> Artifact:
        artifact_id = uuid.uuid4()
        return Artifact(
            id=artifact_id,
            tenant_id=self.scope.tenant_id,
            run_id=self.scope.run_id,
            task_id=None,
            conversation_id=self.scope.conversation_id,
            agent_id=self.scope.agent_id,
            user_id=self.scope.user_id,
            artifact_type=OUTPUT_ARTIFACT_TYPE,
            logical_file_id=uuid.uuid4(),
            version=1,
            storage_key=output_version_key(self.scope.run_id, artifact_id, 1),
            media_type=media_type,
            size=size,
            checksum=checksum,
            metadata_json={
                "kind": kind,
                "filename": filename,
                "source": "agent",
                **dict(metadata or {}),
            },
        )

    def _row(
        self,
        data: bytes,
        *,
        filename: str,
        media_type: str,
        kind: OutputKind,
        metadata: dict[str, object] | None = None,
    ) -> Artifact:
        return self._new_row(
            checksum="sha256:" + hashlib.sha256(data).hexdigest(),
            size=len(data),
            filename=filename,
            media_type=media_type,
            kind=kind,
            metadata=metadata,
        )


#: Skill 输出目录固定为 workspace/outputs/<execution_id>；交互式调用是
#: `skill-<uuid5>`，Worker Task 是 UUID，草稿试跑也复用 `skill-...`。
_MANAGED_SKILL_OUTPUT_PATH = re.compile(
    r"^outputs/(?:skill-[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/|$)"
)


class SkillOutputTrust:
    """Run 级共享的可信 Skill 产物事实（进程内按 tenant+run 共享）。

    `register` 是所有登记入口的唯一门：Skill 自动登记先登记执行目录与允许的
    (路径, checksum)，拒绝的执行目录整目录拒绝；deliver_artifact(path)、最终
    MEDIA 与恢复登记都必须通过同一 `check`。普通 workspace 文件不在托管目录内，
    仍走既有路径校验。
    """

    def __init__(self) -> None:
        self._managed_dirs: set[str] = set()
        self._denied_dirs: dict[str, str] = {}
        self._allowed: dict[str, str] = {}
        self._rejected_paths: dict[str, str] = {}

    @staticmethod
    def _path(relative_path: str) -> str:
        return _normalized_output_path(relative_path)

    @staticmethod
    def _under(path: str, prefix: str) -> bool:
        return path == prefix or path.startswith(prefix + "/")

    def mark_execution(
        self, workspace_relative_dir: str, *, registerable: bool, reason: str
    ) -> None:
        prefix = self._path(workspace_relative_dir).rstrip("/")
        if not prefix:
            return
        self._managed_dirs.add(prefix)
        if not registerable:
            self._denied_dirs[prefix] = reason[:128]
            for key in list(self._allowed):
                if self._under(key, prefix):
                    del self._allowed[key]

    def allow_output(self, workspace_relative_path: str, checksum: str) -> None:
        key = self._path(workspace_relative_path)
        if key:
            self._allowed[key] = checksum

    def record_rejected(self, relative_path: str, reason: str) -> None:
        key = self._path(relative_path)
        if not key:
            return
        self._rejected_paths[key] = reason[:128]
        self._allowed.pop(key, None)

    def rejected_reason(self, relative_path: str) -> str | None:
        key = self._path(relative_path)
        if not key:
            return None
        if key in self._rejected_paths:
            return self._rejected_paths[key]
        for prefix, reason in self._denied_dirs.items():
            if self._under(key, prefix):
                return reason
        return None

    def check(self, relative_path: str, checksum: str) -> str | None:
        key = self._path(relative_path)
        if not key:
            return "SKILL_OUTPUT_PATH_INVALID"
        rejected = self.rejected_reason(key)
        if rejected is not None:
            return rejected
        for prefix in self._managed_dirs:
            if self._under(key, prefix):
                allowed = self._allowed.get(key)
                if allowed is None:
                    return "SKILL_OUTPUT_UNTRUSTED"
                if allowed != checksum:
                    return "SKILL_OUTPUT_CHANGED"
                return None
        if _MANAGED_SKILL_OUTPUT_PATH.match(key):
            return "SKILL_OUTPUT_UNTRUSTED"
        return None


_TRUST_REGISTRY: OrderedDict[tuple[str, uuid.UUID], SkillOutputTrust] = OrderedDict()
_MAX_RUN_TRUST_ENTRIES = 512


def run_output_trust(scope: OutputScope | None) -> SkillOutputTrust:
    """All registrars/writers of the same Run share one trust store."""
    if scope is None or scope.run_id is None:
        return SkillOutputTrust()
    key = (scope.tenant_id, scope.run_id)
    trust = _TRUST_REGISTRY.get(key)
    if trust is None:
        trust = SkillOutputTrust()
        _TRUST_REGISTRY[key] = trust
        while len(_TRUST_REGISTRY) > _MAX_RUN_TRUST_ENTRIES:
            _TRUST_REGISTRY.popitem(last=False)
    else:
        _TRUST_REGISTRY.move_to_end(key)
    return trust


class SkillOutputArtifactRegistrar:
    """把 ``SKILL_OUTPUT_DIR`` 中已登记的产物写入既有 Artifact Store。

    只复用 ``OutputArtifactWriter``：产物行仍是 ``AGENT_OUTPUT`` + 本次 Run，
    因此后续仍由现有 ``deliver_artifact``/附件机制交付，不新增下载面。所有入口
    （Skill 自动登记、路径交付、最终 MEDIA、恢复登记）都经过同一可信事实校验。
    """

    def __init__(self, writer: OutputArtifactWriter) -> None:
        self._writer = writer
        scope = getattr(writer, "scope", None)
        self._trust = (
            run_output_trust(scope) if isinstance(scope, OutputScope) else SkillOutputTrust()
        )

    def mark_skill_execution(
        self, workspace_relative_dir: str, *, registerable: bool, reason: str
    ) -> None:
        self._trust.mark_execution(
            workspace_relative_dir, registerable=registerable, reason=reason
        )

    def allow_output(self, workspace_relative_path: str, checksum: str) -> None:
        self._trust.allow_output(workspace_relative_path, checksum)

    def record_rejected(self, relative_path: str, reason: str) -> None:
        self._trust.record_rejected(relative_path, reason)

    def rejected_reason(self, relative_path: str) -> str | None:
        return self._trust.rejected_reason(relative_path)

    async def register(
        self, output: OutputFile, *, workspace_relative_path: str | None = None
    ) -> str:
        check_path = workspace_relative_path or output.relative_path
        reason = self._trust.check(check_path, output.checksum)
        if reason == "SKILL_OUTPUT_UNTRUSTED":
            finder = getattr(type(self._writer), "find_trusted_skill_output", None)
            if callable(finder):
                existing = await finder(
                    self._writer,
                    workspace_relative_path=check_path,
                    checksum=output.checksum,
                )
                if existing is not None:
                    return str(existing)
        if reason is not None:
            raise OutputArtifactError(
                "ATTACHMENT_WRITE_UNAVAILABLE",
                "该文件来自被拒绝、不完整或未经完整性判定的技能输出，不能登记交付",
            )
        media_type = mimetypes.guess_type(output.relative_path)[0] or "application/octet-stream"
        kind: OutputKind = (
            "IMAGE"
            if media_type.startswith("image/") and media_type in ALLOWED_ATTACHMENT_MEDIA_TYPES
            else "DOCUMENT"
        )
        # 统一用规范化 workspace 相对路径作为产物身份（展示文件名仍是 basename）；
        # 所有入口（Skill 自动登记 / 路径交付 / MEDIA / 恢复）共享同一去重键。
        canonical_path = _normalized_output_path(check_path) or output.relative_path
        metadata = None
        if workspace_relative_path:
            metadata = {
                "workspace_relative_path": canonical_path,
                "skill_output_trusted": True,
            }
        save_file = getattr(self._writer, "save_registered_file", None)
        if callable(save_file):
            artifact_id = await save_file(
                output,
                relative_path=canonical_path,
                media_type=media_type,
                kind=kind,
                metadata=metadata,
            )
        else:
            artifact_id = await self._writer.save_registered(
                output,
                relative_path=canonical_path,
                media_type=media_type,
                kind=kind,
                metadata=metadata,
            )
        return str(artifact_id)

    async def register_skill_output(
        self, output: OutputFile, *, workspace_relative_path: str
    ) -> str:
        return await self.register(output, workspace_relative_path=workspace_relative_path)


def _artifact_filename(row: Artifact) -> str:
    name = (row.metadata_json or {}).get("filename")
    return name if isinstance(name, str) and name else "(未命名)"


def _normalized_output_path(relative_path: str) -> str:
    try:
        return PurePosixPath(str(relative_path)).as_posix()
    except (TypeError, ValueError):
        return ""


from .orphan_outputs import (  # noqa: E402 - re-exported cleanup entry point
    ORPHAN_DB_BATCH_SIZE,
    ORPHAN_OUTPUT_GRACE_SEC,
    ORPHAN_SCAN_MAX_ENTRIES,
    ORPHAN_SCAN_MAX_FILES,
    ORPHAN_SCAN_TIME_BUDGET_SEC,
    OrphanCleanupReport,
    OrphanScanCursor,
    cleanup_orphan_outputs,
)

__all__ = [
    "AGENT_OUTPUT_ARTIFACT_TYPE",
    "MAX_OUTPUT_BYTES",
    "ORPHAN_DB_BATCH_SIZE",
    "ORPHAN_OUTPUT_GRACE_SEC",
    "ORPHAN_SCAN_MAX_ENTRIES",
    "ORPHAN_SCAN_MAX_FILES",
    "ORPHAN_SCAN_TIME_BUDGET_SEC",
    "OUTPUT_ARTIFACT_TYPE",
    "OrphanCleanupReport",
    "OrphanScanCursor",
    "OutputArtifactError",
    "OutputArtifactWriter",
    "OutputKind",
    "OutputScope",
    "SkillOutputArtifactRegistrar",
    "SkillOutputTrust",
    "cleanup_orphan_outputs",
    "output_artifact_lock_identity",
    "output_version_key",
    "run_output_trust",
]



