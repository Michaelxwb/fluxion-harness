"""Persist user-facing text or binary artifacts with run-scoped ownership."""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import sqlalchemy as sa
from muad_agent_core.skill import OutputFile
from muad_artifact_store import NfsArtifactStore
from muad_contracts.attachments import ALLOWED_ATTACHMENT_MEDIA_TYPES

from ...infrastructure.db import SessionFactoryProvider
from ...infrastructure.models.runtime import Artifact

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
        try:
            async with self._session_factory()() as session:
                session.add(row)
                await session.commit()
        except BaseException as exc:
            try:
                path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                exc.add_note(f"Artifact cleanup failed: {cleanup_error}")
            raise
        return row

    async def find_registered(self, *, relative_path: str, checksum: str) -> uuid.UUID | None:
        """本 Run 里已经登记过的**同路径同内容**产物（重试复用；内容变了就是新产物）。"""
        if self.scope.run_id is None:
            return None
        async with self._session_factory()() as session:
            found = await session.scalar(
                sa.select(Artifact.id)
                .where(
                    Artifact.tenant_id == self.scope.tenant_id,
                    Artifact.run_id == self.scope.run_id,
                    Artifact.checksum == checksum,
                    Artifact.is_deleted.is_(False),
                    Artifact.metadata_json["relative_path"].astext == relative_path,
                )
                .limit(1)
            )
        return found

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
                        Artifact.is_deleted.is_(False),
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


class SkillOutputArtifactRegistrar:
    """把 ``SKILL_OUTPUT_DIR`` 中已登记的产物写入既有 Artifact Store。

    只复用 ``OutputArtifactWriter``：产物行仍是 ``AGENT_OUTPUT`` + 本次 Run，
    因此后续仍由现有 ``deliver_artifact``/附件机制交付，不新增下载面。
    """

    def __init__(self, writer: OutputArtifactWriter) -> None:
        self._writer = writer

    async def register(self, output: OutputFile) -> str:
        data = await asyncio.to_thread(_read_output_snapshot, output)
        media_type = mimetypes.guess_type(output.relative_path)[0] or "application/octet-stream"
        # 同一 Run 内对**同一路径同一内容**的重复登记复用原行：交付重试不该造出第二份产物
        # （否则用户会收到两张同一文件的卡片）。
        existing = await self._writer.find_registered(
            relative_path=output.relative_path, checksum=output.checksum
        )
        if existing is not None:
            return str(existing)
        row = await self._writer.save(
            data,
            filename=Path(output.relative_path).name,
            media_type=media_type,
            kind="IMAGE" if media_type.startswith("image/") and media_type in ALLOWED_ATTACHMENT_MEDIA_TYPES
            else "DOCUMENT",
            metadata={"relative_path": output.relative_path, "skill_output": True},
        )
        return str(row.id)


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
