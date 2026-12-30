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
from muad_agent_core.tools import ArtifactRef
from muad_agent_tools.ports import (
    DeliveryReceipt,
    PackageArchive,
    PortError,
    RegisteredArtifact,
    TerminalRunOutcome,
)
from muad_artifact_store import NfsArtifactStore
from muad_contracts import ResolvedSkill, RunStatus

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.models.runtime import Artifact, CanonicalEvent, RunRecord
from .attachments.output_service import OutputArtifactWriter, OutputKind
from .attachments.tools import AttachmentToolSet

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
        version=row.version,
        size=row.size,
    )


class RuntimeArtifactWritePort:
    def __init__(self, writer: OutputArtifactWriter) -> None:
        self._writer = writer

    async def find(
        self, *, relative_path: str, source: str
    ) -> RegisteredArtifact | None:
        row = await self._writer.find_artifact(
            relative_path=relative_path, source=source
        )
        if row is None:
            return None
        return RegisteredArtifact(
            ref=_artifact_ref(row),
            metadata=dict(row.metadata_json or {}),
        )

    async def save(
        self,
        data: bytes,
        *,
        filename: str,
        media_type: str,
        kind: str,
        metadata: Mapping[str, object],
    ) -> RegisteredArtifact:
        row = await self._writer.save(
            data,
            filename=filename,
            media_type=media_type,
            kind=cast(OutputKind, kind),
            metadata=dict(metadata),
        )
        return RegisteredArtifact(ref=_artifact_ref(row), metadata=dict(metadata))


class RuntimeDeliveryPort:
    def __init__(self, attachments: AttachmentToolSet) -> None:
        self._attachments = attachments

    @property
    def resource(self) -> str:
        return self._attachments.delivery_resource

    async def deliver_registered(self, artifact: ArtifactRef) -> DeliveryReceipt:
        return await self._attachments.deliver_export(artifact)


class RuntimeExecutionLookupPort:
    def __init__(self, session_factory: SessionFactoryProvider) -> None:
        self._session_factory = session_factory

    async def prior_target_miss(
        self, *, tenant_id: str, conversation_id: uuid.UUID, run_id: uuid.UUID, submission_id: uuid.UUID,
    ) -> bool:
        event = CanonicalEvent
        missed = sa.exists().where(
            event.tenant_id == tenant_id,
            event.conversation_id == conversation_id,
            event.run_id == run_id,
            event.submission_id == submission_id,
            event.is_deleted.is_(False),
            event.event_type == "TOOL_CALL",
            event.payload_json["tool_name"].astext == "export_execution_record",
            event.payload_json["outcome"]["error_code"].astext == "EXPORT_TARGET_REQUIRED",
        )
        async with self._session_factory()() as session:
            return bool(await session.scalar(sa.select(missed)))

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

    def artifact_id(self, skill_key: str) -> str | None:
        skill = self._skills.get(skill_key)
        return str(skill.artifact_id) if skill is not None else None

    async def raw_package(self, skill_key: str) -> PackageArchive | None:
        skill = self._skills.get(skill_key)
        return await asyncio.to_thread(self._read_package, skill) if skill is not None else None

    def _read_package(self, skill: ResolvedSkill) -> PackageArchive:
        try:
            data = self._store.resolve(skill.storage_key).read_bytes()
        except ValueError as exc:
            raise PortError("SKILL_ARTIFACT_UNAVAILABLE", "invalid skill storage key") from exc
        except OSError as exc:
            raise PortError("SKILL_ARTIFACT_UNAVAILABLE", "skill artifact is unreadable") from exc
        expected = skill.checksum.removeprefix("sha256:")
        if hashlib.sha256(data).hexdigest() != expected:
            raise PortError("SKILL_ARTIFACT_INTEGRITY_ERROR", "skill artifact checksum mismatch")
        return PackageArchive(
            content=data,
            checksum=skill.checksum,
            version=skill.version,
            artifact_id=str(skill.artifact_id),
        )


__all__ = [
    "RuntimeArtifactWritePort",
    "RuntimeDeliveryPort",
    "RuntimeExecutionLookupPort",
    "RuntimeSkillCatalogPort",
]
