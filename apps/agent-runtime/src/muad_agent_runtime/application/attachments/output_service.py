"""Persist user-facing text or binary artifacts with run-scoped ownership."""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import re
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, cast

import sqlalchemy as sa
from muad_agent_core.skill import OutputFile
from muad_artifact_store import NfsArtifactStore
from muad_contracts.attachments import ALLOWED_ATTACHMENT_MEDIA_TYPES
from muad_logging import get_logger
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ...infrastructure.db import SessionFactoryProvider
from ...infrastructure.models.runtime import Artifact
from .commit_verification import verify_artifacts_committed

logger = get_logger(__name__)

OUTPUT_ARTIFACT_TYPE = "OUTPUT"
#: 旧名称保留为同一值的别名：调用方迁移期间不需要改 import，但落库类型只有 OUTPUT。
AGENT_OUTPUT_ARTIFACT_TYPE = OUTPUT_ARTIFACT_TYPE
MAX_OUTPUT_BYTES = 50 * 1024 * 1024
OutputKind = Literal["IMAGE", "DOCUMENT", "OTHER"]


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


@dataclass(slots=True)
class _RegistrationAttempt:
    row: Artifact
    written: Path | None = None
    duplicate: bool = False
    outcome_id: uuid.UUID | None = None
    preserve_written: bool = False


class OutputArtifactWriter:
    def __init__(
        self, *, artifact_root: str | Path, session_factory: SessionFactoryProvider, scope: OutputScope
    ) -> None:
        self._store = NfsArtifactStore(artifact_root)
        self._session_factory = session_factory
        self.scope = scope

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
        row = self._row(data, filename=filename, media_type=media_type, kind=kind, metadata=metadata)
        try:
            path = self._store.write(row.storage_key, data)
        except OSError as exc:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物文件保存失败") from exc
        commit_attempted = False
        try:
            async with self._session_factory()() as session:
                session.add(row)
                commit_attempted = True
                await session.commit()
        except BaseException as exc:
            if commit_attempted:
                verified = await verify_artifacts_committed(self._session_factory, [row.id])
                if verified == "committed":
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    return row
                logger.warning(
                    "output_artifact_commit_unverified",
                    extra={
                        "artifact_id": str(row.id),
                        "error_type": type(exc).__name__,
                        "verification": verified,
                    },
                )
                raise
            self._cleanup_failed_save(path, exc)
            raise
        return row

    @staticmethod
    def _cleanup_failed_save(path: Path, exc: BaseException) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as cleanup_error:
            exc.add_note(f"Artifact cleanup failed: {cleanup_error}")

    def _registered_query(self, relative_path: str, checksum: str) -> sa.Select[tuple[uuid.UUID]]:
        if self.scope.run_id is None:
            raise OutputArtifactError("ATTACHMENT_WRITE_UNAVAILABLE", "当前运行不支持写出产物")
        return (
            sa.select(Artifact.id)
            .where(
                Artifact.tenant_id == self.scope.tenant_id,
                Artifact.run_id == self.scope.run_id,
                Artifact.artifact_type == OUTPUT_ARTIFACT_TYPE,
                Artifact.checksum == checksum,
                ((Artifact.is_deleted) == sa.false()),
                Artifact.metadata_json["relative_path"].astext == relative_path,
            )
            .limit(1)
        )

    async def _registered_id_in(
        self, session: AsyncSession, relative_path: str, checksum: str
    ) -> uuid.UUID | None:
        found: uuid.UUID | None = await session.scalar(
            self._registered_query(relative_path, checksum)
        )
        return found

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

    async def save_registered(
        self,
        data: bytes,
        *,
        relative_path: str,
        media_type: str,
        kind: OutputKind,
        metadata: dict[str, object] | None = None,
    ) -> uuid.UUID:
        """单事务登记 skill 输出：唯一表达式索引查重/ON CONFLICT 回读，失败与冲突清理文件。"""
        if self.scope.run_id is None:
            raise OutputArtifactError("ATTACHMENT_WRITE_UNAVAILABLE", "当前运行不支持写出产物")
        if len(data) > MAX_OUTPUT_BYTES:
            raise OutputArtifactError("ARTIFACT_TOO_LARGE", f"产物超过上限（{MAX_OUTPUT_BYTES} 字节）")
        row = self._row(
            data,
            filename=Path(relative_path).name,
            media_type=media_type,
            kind=kind,
            metadata={"relative_path": relative_path, "skill_output": True, **(metadata or {})},
        )
        attempt = _RegistrationAttempt(row)
        try:
            await self._register_in_transaction(attempt, data, relative_path)
        except OutputArtifactError:
            if not attempt.preserve_written:
                self._discard_written(attempt.written, note="registration_failed")
            raise
        except SQLAlchemyError as exc:
            if not attempt.preserve_written:
                self._discard_written(attempt.written, note="registration_db_failed")
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物登记失败") from exc
        except BaseException:
            if not attempt.preserve_written:
                self._discard_written(attempt.written, note="registration_aborted")
            raise
        if attempt.duplicate:
            self._discard_written(attempt.written, note="duplicate_registration")
        if attempt.outcome_id is None:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物登记失败")
        return attempt.outcome_id

    async def _register_in_transaction(
        self, attempt: _RegistrationAttempt, data: bytes, relative_path: str
    ) -> None:
        body_done = False
        async with self._session_factory()() as session:
            try:
                async with session.begin():
                    existing = await self._registered_id_in(
                        session, relative_path, attempt.row.checksum
                    )
                    if existing is not None:
                        attempt.outcome_id, attempt.duplicate = existing, True
                    else:
                        attempt.written = self._write_registration_file(attempt.row, data)
                        attempt.outcome_id = await session.scalar(
                            pg_insert(Artifact)
                            .values(**self._insert_values(attempt.row))
                            .on_conflict_do_nothing()
                            .returning(Artifact.id)
                        )
                        if attempt.outcome_id is None:
                            existing = await self._registered_id_in(
                                session, relative_path, attempt.row.checksum
                            )
                            if existing is None:
                                raise OutputArtifactError(
                                    "ARTIFACT_WRITE_FAILED", "产物登记冲突但未找到既有记录"
                                )
                            attempt.outcome_id, attempt.duplicate = existing, True
                    body_done = True
                if not attempt.duplicate:
                    # 事务已提交：外层 Session 退出期间取消/异常也不得删除已登记文件。
                    attempt.preserve_written = True
            except BaseException as exc:
                if body_done:
                    attempt.preserve_written = True
                    await self._resolve_registration_commit_failure(attempt, exc)
                else:
                    raise

    def _write_registration_file(self, row: Artifact, data: bytes) -> Path:
        try:
            return self._store.write(row.storage_key, data)
        except OSError as exc:
            raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物文件保存失败") from exc

    async def _resolve_registration_commit_failure(
        self, attempt: _RegistrationAttempt, exc: BaseException
    ) -> None:
        if isinstance(exc, asyncio.CancelledError):
            raise exc
        if attempt.duplicate:
            return
        if attempt.outcome_id is None:
            raise exc
        verified = await verify_artifacts_committed(self._session_factory, [attempt.outcome_id])
        if verified == "committed":
            return
        logger.warning(
            "output_artifact_commit_unverified",
            extra={
                "artifact_id": str(attempt.outcome_id),
                "error_type": type(exc).__name__,
                "verification": verified,
            },
        )
        raise exc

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

    def _row(
        self,
        data: bytes,
        *,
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
            size=len(data),
            checksum="sha256:" + hashlib.sha256(data).hexdigest(),
            metadata_json={
                "kind": kind,
                "filename": filename,
                "source": "agent",
                **dict(metadata or {}),
            },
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
        data = await asyncio.to_thread(_read_output_snapshot, output)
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
        # 同一 Run 内对同一路径同一内容的重复登记在单事务内复用原行：重试/并发都只产生一行。
        artifact_id = await self._writer.save_registered(
            data,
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


def _normalized_output_path(relative_path: str) -> str:
    try:
        return PurePosixPath(str(relative_path)).as_posix()
    except (TypeError, ValueError):
        return ""


def _read_output_snapshot(output: OutputFile) -> bytes:
    try:
        with output.path.open("rb") as stream:
            data = stream.read(min(output.size, MAX_OUTPUT_BYTES) + 1)
    except OSError as exc:
        raise OutputArtifactError("ATTACHMENT_NOT_FOUND", "产物文件不可读") from exc
    if len(data) > MAX_OUTPUT_BYTES:
        raise OutputArtifactError("ATTACHMENT_TOO_LARGE", "产物文件超过可交付上限")
    if len(data) != output.size or "sha256:" + hashlib.sha256(data).hexdigest() != output.checksum:
        raise OutputArtifactError("ARTIFACT_WRITE_FAILED", "产物文件已变化，请重新核验后交付")
    return data
