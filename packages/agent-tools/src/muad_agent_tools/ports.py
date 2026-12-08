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

TerminalRunOutcome = Literal["any", "failed", "completed", "cancelled"]


@dataclass(frozen=True, slots=True)
class ConsoleExportResult:
    content: bytes
    media_type: str
    filename: str
    truncated: bool
    complete: bool
    event_count: int
    omitted_events: int = 0
    total_events: int = 0


@dataclass(frozen=True, slots=True)
class PackageArchive:
    content: bytes
    checksum: str
    version: str = ""
    media_type: str = "application/zip"
    filename: str = ""


@dataclass(frozen=True, slots=True)
class DraftArchive:
    content: bytes
    revision: int
    filename: str = ""


class PortError(RuntimeError):
    """A host adapter could not satisfy a port contract."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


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
    async def latest_terminal_run(
        self,
        *,
        tenant_id: str,
        conversation_id: UUID,
        exclude_run_id: UUID,
        outcome: TerminalRunOutcome,
    ) -> UUID | None: ...


class ArtifactWritePort(Protocol):
    async def save(
        self,
        data: bytes,
        *,
        filename: str,
        media_type: str,
        kind: str,
        metadata: Mapping[str, object] | None = None,
    ) -> ArtifactRef: ...

    async def find_registered(self, *, relative_path: str, checksum: str) -> UUID | None: ...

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
    ) -> tuple[ArtifactRef, bool]: ...


class DeliveryPort(Protocol):
    async def deliver_registered(self, artifact: ArtifactRef) -> DeliveryReceipt: ...


class SkillCatalogPort(Protocol):
    async def raw_package(self, skill_key: str) -> PackageArchive | None: ...


class DraftPort(Protocol):
    async def archive(
        self,
        *,
        draft_id: str | None = None,
        key: str | None = None,
    ) -> DraftArchive | None: ...


__all__ = [
    "ArtifactWritePort",
    "ConsoleExportPort",
    "ConsoleExportResult",
    "DeliveryOutcome",
    "DeliveryPort",
    "DeliveryReceipt",
    "DraftArchive",
    "DraftPort",
    "ExecutionLookupPort",
    "PackageArchive",
    "PortError",
    "SkillCatalogPort",
    "TerminalRunOutcome",
]
