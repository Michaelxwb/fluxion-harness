"""Runtime adapters for the host-neutral export ports.

These adapters are intentionally thin: they delegate to the existing artifact,
skill and draft services.  Moving the tools into ``muad_agent_tools`` must not
change session boundaries, caching or delivery semantics.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

import sqlalchemy as sa
from muad_agent_core.skill.draft_shell import (
    DraftShellArchive,
    DraftShellRequest,
    DraftShellRunner,
)
from muad_agent_core.tools import ArtifactRef
from muad_agent_tools.ports import (
    ConsoleExportResult,
    DeliveryReceipt,
    DraftArchive,
    PackageArchive,
    PortError,
    TerminalRunOutcome,
)
from muad_artifact_store import NfsArtifactStore
from muad_contracts import ResolvedSkill, RunStatus

from ..infrastructure.console_client import ConsoleExecutionExportClient
from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.models.runtime import Artifact, RunRecord
from .attachments.output_service import OutputArtifactWriter, OutputKind
from .attachments.tools import AttachmentToolSet
from .draft_tools import SkillDraftTools
from .skill_tools import DraftShellContext

_TERMINAL_STATUSES: dict[TerminalRunOutcome, tuple[str, ...]] = {
    "any": (
        RunStatus.COMPLETED.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    ),
    "failed": (RunStatus.FAILED.value,),
    "completed": (RunStatus.COMPLETED.value,),
    "cancelled": (RunStatus.CANCELLED.value,),
}


def _artifact_ref(row: Artifact) -> ArtifactRef:
    metadata = row.metadata_json if isinstance(row.metadata_json, Mapping) else {}
    filename = metadata.get("filename")
    return ArtifactRef(
        artifact_id=str(row.id),
        media_type=row.media_type,
        filename=filename if isinstance(filename, str) else None,
        checksum=row.checksum,
        size=row.size,
    )


class RuntimeArtifactWritePort:
    def __init__(self, writer: OutputArtifactWriter) -> None:
        self._writer = writer
        self._artifact_locks: dict[tuple[str, str], asyncio.Lock] = {}

    async def save(
        self,
        data: bytes,
        *,
        filename: str,
        media_type: str,
        kind: str,
        metadata: Mapping[str, object] | None = None,
    ) -> ArtifactRef:
        row = await self._writer.save(
            data,
            filename=filename,
            media_type=media_type,
            kind=cast(OutputKind, kind),
            metadata=dict(metadata or {}),
        )
        return _artifact_ref(row)

    async def find_registered(self, *, relative_path: str, checksum: str) -> uuid.UUID | None:
        return await self._writer.find_registered(
            relative_path=relative_path, checksum=checksum
        )

    async def find_or_create(
        self,
        data: bytes,
        *,
        filename: str,
        media_type: str,
        kind: str,
        metadata: Mapping[str, object],
        relative_path: str,
        checksum: str,
    ) -> tuple[ArtifactRef, bool]:
        # A Run is owned by one Runtime process; this singleflight closes the
        # find-then-save race between concurrent tool calls in the same Run.
        key = (relative_path, checksum)
        lock = self._artifact_locks.setdefault(key, asyncio.Lock())
        async with lock:
            existing = await self._writer.find_registered(
                relative_path=relative_path, checksum=checksum
            )
            if existing is not None:
                return (
                    ArtifactRef(
                        artifact_id=str(existing),
                        media_type=media_type,
                        filename=filename,
                        checksum=checksum,
                        size=len(data),
                    ),
                    True,
                )
            row = await self._writer.save(
                data,
                filename=filename,
                media_type=media_type,
                kind=cast(OutputKind, kind),
                metadata=dict(metadata),
            )
            return _artifact_ref(row), False


class RuntimeConsoleExportPort:
    def __init__(self, client: ConsoleExecutionExportClient) -> None:
        self._client = client

    async def export_run(
        self,
        *,
        tenant_id: str,
        run_id: uuid.UUID,
        store_format: str,
        locale: str,
        trace_id: str = "",
    ) -> ConsoleExportResult:
        return await self._client.export_run(
            tenant_id=tenant_id,
            run_id=run_id,
            store_format=store_format,
            locale=locale,
            trace_id=trace_id,
        )

    async def export_task(
        self,
        *,
        tenant_id: str,
        task_id: uuid.UUID,
        store_format: str,
        locale: str,
        trace_id: str = "",
    ) -> ConsoleExportResult:
        return await self._client.export_task(
            tenant_id=tenant_id,
            task_id=task_id,
            store_format=store_format,
            locale=locale,
            trace_id=trace_id,
        )


class RuntimeDeliveryPort:
    def __init__(self, attachments: AttachmentToolSet) -> None:
        self._attachments = attachments

    async def deliver_registered(self, artifact: ArtifactRef) -> DeliveryReceipt:
        return await self._attachments.deliver_registered_by_id(artifact.artifact_id)


class RuntimeExecutionLookupPort:
    def __init__(self, session_factory: SessionFactoryProvider) -> None:
        self._session_factory = session_factory

    async def latest_terminal_run(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        exclude_run_id: uuid.UUID,
        outcome: TerminalRunOutcome,
    ) -> uuid.UUID | None:
        statuses = _TERMINAL_STATUSES[outcome]
        async with self._session_factory()() as session:
            found = await session.scalar(
                sa.select(RunRecord.id)
                .where(
                    RunRecord.tenant_id == tenant_id,
                    RunRecord.conversation_id == conversation_id,
                    RunRecord.is_deleted.is_(False),
                    RunRecord.status.in_(statuses),
                    RunRecord.id != exclude_run_id,
                )
                .order_by(
                    RunRecord.end_time.desc().nullslast(),
                    RunRecord.create_time.desc(),
                )
                .limit(1)
            )
        return found


class RuntimeSkillCatalogPort:
    def __init__(self, *, skills: Sequence[ResolvedSkill], artifact_root: str | Path) -> None:
        self._skills = {skill.key: skill for skill in skills}
        self._store = NfsArtifactStore(artifact_root)

    async def raw_package(self, skill_key: str) -> PackageArchive | None:
        skill = self._skills.get(skill_key)
        if skill is None:
            return None
        try:
            path = self._store.resolve(skill.storage_key)
        except ValueError as exc:
            raise PortError("SKILL_ARTIFACT_UNAVAILABLE", "invalid skill storage key") from exc
        if not path.is_file():
            raise PortError("SKILL_ARTIFACT_UNAVAILABLE", "skill artifact is missing")
        data = path.read_bytes()
        expected = skill.checksum.removeprefix("sha256:")
        if hashlib.sha256(data).hexdigest() != expected:
            raise PortError("SKILL_ARTIFACT_INTEGRITY_ERROR", "skill artifact checksum mismatch")
        return PackageArchive(
            content=data,
            checksum=skill.checksum,
            version=skill.version,
        )


class RuntimeDraftPort:
    def __init__(
        self,
        *,
        draft_shell: DraftShellRunner | None,
        draft_tools: SkillDraftTools | None,
        context: DraftShellContext,
    ) -> None:
        self._draft_shell = draft_shell
        self._draft_tools = draft_tools
        self._context = context

    async def archive(
        self,
        *,
        draft_id: str | None = None,
        key: str | None = None,
    ) -> DraftArchive | None:
        if bool(draft_id) == bool(key):
            raise ValueError("exactly one of draft_id or key is required")
        archive: DraftShellArchive
        if draft_id is not None:
            if self._draft_shell is None:
                raise PortError("DRAFT_ARCHIVE_UNAVAILABLE", "draft shell is not configured")
            archive = await self._draft_shell.fetch_archive(
                DraftShellRequest(
                    tenant_id=self._context.tenant_id,
                    owner_user_id=self._context.owner_user_id,
                    agent_id=self._context.agent_id,
                    draft_id=draft_id,
                    command="archive",
                )
            )
        else:
            if self._draft_tools is None:
                raise PortError("DRAFT_ARCHIVE_UNAVAILABLE", "draft tools are not configured")
            archive = await self._draft_tools.review_archive(str(key))
        return DraftArchive(
            content=archive.zip_bytes,
            revision=archive.revision,
            filename=f"draft-{archive.draft_id}-r{archive.revision}.zip",
        )


__all__ = [
    "RuntimeArtifactWritePort",
    "RuntimeConsoleExportPort",
    "RuntimeDeliveryPort",
    "RuntimeDraftPort",
    "RuntimeExecutionLookupPort",
    "RuntimeSkillCatalogPort",
]
