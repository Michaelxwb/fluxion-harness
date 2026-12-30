"""Host-neutral ports used by built-in tools.

The package owns tool definitions and handlers; a host supplies these ports.
No port may open a database session, perform network I/O, or read process
settings on its own — adapters in the host own those concerns.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol
from uuid import UUID

from muad_agent_core.tools import ArtifactRef

from .shared.attachments import ResolvedAttachment, TextCursor

TerminalRunOutcome = Literal["any", "failed", "completed", "cancelled"]


@dataclass(frozen=True, slots=True)
class ConsoleExportResult:
    content: bytes
    media_type: str
    filename: str
    truncated: bool
    complete: bool
    event_count: int
    omitted_events: int | None
    total_events: int | None


@dataclass(frozen=True, slots=True)
class PackageArchive:
    content: bytes
    checksum: str
    version: str = ""
    artifact_id: str = ""
    media_type: str = "application/zip"
    filename: str = ""


@dataclass(frozen=True, slots=True)
class DraftArchive:
    content: bytes | None
    revision: int
    draft_id: str
    key: str
    etag: str


class PortError(RuntimeError):
    """A host adapter could not satisfy a port contract."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class AttachmentPort(Protocol):
    async def resolve(
        self,
        artifact_id: str,
        offset: int,
        limit: int,
        cursor: TextCursor | None,
    ) -> ResolvedAttachment: ...


class ExportArtifactSource(StrEnum):
    EXECUTION = "execution-export"
    USAGE = "usage-data-export"
    SKILL = "skill-export"
    DRAFT = "draft-export"


class DeliveryOutcome(StrEnum):
    DELIVERED = "DELIVERED"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"
    UNCONFIRMED = "UNCONFIRMED"


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    outcome: DeliveryOutcome
    artifact_id: str
    text: str = ""
    fallback_url: str | None = None


class ConsoleExportPort(Protocol):
    async def export_run(
        self,
        *,
        tenant_id: str,
        run_id: UUID,
        store_format: str,
        locale: str,
        trace_id: str = "",
    ) -> ConsoleExportResult: ...

    async def export_task(
        self,
        *,
        tenant_id: str,
        task_id: UUID,
        store_format: str,
        locale: str,
        trace_id: str = "",
    ) -> ConsoleExportResult: ...


class ExecutionLookupPort(Protocol):
    async def prior_target_miss(
        self, *, tenant_id: str, conversation_id: UUID, run_id: UUID, submission_id: UUID,
    ) -> bool: ...

    async def latest_terminal_run(
        self,
        *,
        tenant_id: str,
        conversation_id: UUID,
        exclude_run_id: UUID,
        outcome: TerminalRunOutcome,
    ) -> UUID | None: ...


@dataclass(frozen=True, slots=True)
class RegisteredArtifact:
    ref: ArtifactRef
    metadata: Mapping[str, object]


class ArtifactWritePort(Protocol):
    async def find(
        self, *, relative_path: str, source: str
    ) -> RegisteredArtifact | None: ...

    async def save(
        self,
        data: bytes,
        *,
        filename: str,
        media_type: str,
        kind: str,
        metadata: Mapping[str, object],
    ) -> RegisteredArtifact: ...


class DeliveryPort(Protocol):
    @property
    def resource(self) -> str: ...

    async def deliver_registered(self, artifact: ArtifactRef) -> DeliveryReceipt: ...


class SkillCatalogPort(Protocol):
    def artifact_id(self, skill_key: str) -> str | None: ...

    async def raw_package(self, skill_key: str) -> PackageArchive | None: ...


class DraftPort(Protocol):
    async def archive(
        self,
        *,
        draft_id: str | None = None,
        key: str | None = None,
        if_none_match: str | None = None,
    ) -> DraftArchive: ...


__all__ = [
    "ArtifactWritePort",
    "AttachmentPort",
    "ConsoleExportPort",
    "ConsoleExportResult",
    "DeliveryOutcome",
    "DeliveryPort",
    "DeliveryReceipt",
    "DraftArchive",
    "DraftPort",
    "ExecutionLookupPort",
    "ExportArtifactSource",
    "PackageArchive",
    "PortError",
    "RegisteredArtifact",
    "SkillCatalogPort",
    "TerminalRunOutcome",
]
