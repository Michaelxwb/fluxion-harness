"""Authorize selected inbound artifacts and stage verified bytes for one workspace command."""

from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple, Self

import sqlalchemy as sa
from muad_agent_core.sandbox import SandboxPolicy
from muad_agent_tools.shared.attachments import (
    ATTACHMENT_NOT_FOUND,
    ATTACHMENT_TOO_LARGE,
    ATTACHMENT_TYPE_UNSUPPORTED,
    MAX_READ_BYTES,
    AttachmentToolError,
)
from muad_artifact_store.immutable import ArtifactContentMismatch, copy_stream_to_temp
from muad_common import process_settings
from muad_contracts.attachments import SUPPORTED_UPLOAD_FORMATS, is_archive_media_type
from muad_contracts.enums import RunStatus
from muad_logging import get_logger
from muad_skill_sdk.path_safety import UnsafePathError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from ...infrastructure.db import SessionFactoryProvider
from ...infrastructure.models.runtime import Artifact, Conversation, RunRecord
from .inbound import INBOUND_ARTIFACT_TYPES
from .output_service import open_output_file

logger = get_logger(__name__)
_MAX_FILES = 20
_MAX_TOTAL_BYTES = 2 * MAX_READ_BYTES
_SUFFIXES = MappingProxyType({
    item.media_type: item.extensions[0]
    for item in SUPPORTED_UPLOAD_FORMATS
    if not is_archive_media_type(item.media_type)
})
_CHECKSUM = re.compile(r"(?:sha256:)?([0-9a-fA-F]{64})")


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceInputPolicy:
    """A snapshot may narrow the host's safety limits but cannot add formats or paths."""

    max_files: int = _MAX_FILES
    max_file_bytes: int = MAX_READ_BYTES
    max_total_bytes: int = _MAX_TOTAL_BYTES
    suffixes: Mapping[str, str] = field(default_factory=lambda: _SUFFIXES)

    def __post_init__(self) -> None:
        for value, maximum in (
            (self.max_files, _MAX_FILES),
            (self.max_file_bytes, MAX_READ_BYTES),
            (self.max_total_bytes, _MAX_TOTAL_BYTES),
        ):
            if type(value) is not int or not 0 < value <= maximum:
                raise ValueError("invalid workspace input limit")
        if not isinstance(self.suffixes, Mapping) or not self.suffixes:
            raise ValueError("missing workspace input formats")
        suffixes = dict(self.suffixes)
        for media_type, extension in suffixes.items():
            if not isinstance(extension, str) or _SUFFIXES.get(media_type) != extension:
                raise ValueError("invalid workspace input format")
        object.__setattr__(self, "suffixes", MappingProxyType(suffixes))

    def to_snapshot(self) -> dict[str, object]:
        return {
            "max_files": self.max_files,
            "max_file_bytes": self.max_file_bytes,
            "max_total_bytes": self.max_total_bytes,
            "suffixes": dict(self.suffixes),
        }

    @classmethod
    def from_snapshot(cls, value: object) -> Self:
        fields = {"max_files", "max_file_bytes", "max_total_bytes", "suffixes"}
        if not isinstance(value, Mapping) or set(value) != fields:
            raise ValueError("invalid workspace input policy")
        return cls(
            max_files=value["max_files"],
            max_file_bytes=value["max_file_bytes"],
            max_total_bytes=value["max_total_bytes"],
            suffixes=value["suffixes"],
        )


def _unavailable(index: int | None = None) -> AttachmentToolError:
    # Only a copy failure after whole-batch authorization may identify the affected selection.
    missing = "Required attachment" if index is None else f"Selected upload at attachment_ids[{index}]"
    return AttachmentToolError(
        ATTACHMENT_NOT_FOUND,
        f"{missing} unavailable. No command ran. Stop here without retrying or probing other files. "
        "If identified, ask to replace only that upload by name. Other files are unverified.",
    )


def _storage_error(stage: str, exc: Exception) -> AttachmentToolError:
    logger.warning("workspace_input_failed", extra={"stage": stage, "error_type": type(exc).__name__})
    return AttachmentToolError("ATTACHMENT_READ_UNAVAILABLE", "Attachment storage temporarily unavailable")


class _Input(NamedTuple):
    """Only the projected authorization and byte identity facts survive the DB session."""

    id: uuid.UUID
    run_id: uuid.UUID
    user_id: uuid.UUID | None
    agent_id: uuid.UUID | None
    artifact_type: str
    version: int
    storage_key: str
    media_type: str
    size: int
    checksum: str

    def digest(self) -> str:
        match = _CHECKSUM.fullmatch(self.checksum)
        if match is None:
            raise _unavailable()
        return "sha256:" + match.group(1).lower()

    def copy(self, root: Path, target: Path) -> None:
        # Keep empty and dot components for the no-follow opener to reject before traversal.
        with open_output_file(root, tuple(self.storage_key.split("/")), self.size) as source:
            copy_stream_to_temp(target, source, expected_size=self.size, expected_checksum=self.digest())


def _private_directory(artifact_root: Path) -> Path:
    # Sandbox /tmp is a new tmpfs. Never follow a TMPDIR override into a shared or mounted tree.
    parent = Path("/tmp").resolve(strict=True)
    settings = process_settings()
    protected = (
        artifact_root, Path(settings.workspace_root), Path(settings.skill_cache_root),
        *(mount.source for mount in SandboxPolicy().system_mounts),
    )
    if any(parent.is_relative_to(root.expanduser().resolve()) for root in protected):
        raise AttachmentToolError("SANDBOX_UNAVAILABLE", "Cannot isolate workspace inputs")
    return Path(tempfile.mkdtemp(prefix="workspace-inputs-", dir=parent))


async def _copy_file(item: _Input, root: Path, target: Path, index: int) -> None:
    task = asyncio.create_task(asyncio.to_thread(item.copy, root, target))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        # Cancellation does not stop the thread. Cleanup must wait even for repeated cancellations.
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                continue
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning("cancelled_workspace_input_failed", extra={"error_type": type(error).__name__})
        raise
    except (FileNotFoundError, UnsafePathError, ArtifactContentMismatch):
        raise _unavailable(index) from None
    except OSError as exc:
        raise _storage_error("copy", exc) from None


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceInputs:
    """The caller supplies the trusted run context. Model arguments select IDs only."""

    session_factory: SessionFactoryProvider
    artifact_root: str | Path
    tenant_id: str
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    user_id: uuid.UUID
    agent_id: uuid.UUID
    lease_owner: str
    execution_epoch: int
    policy: WorkspaceInputPolicy

    async def prepare(self, ids: tuple[uuid.UUID, ...]) -> Callable[[], AbstractAsyncContextManager[Path]]:
        if not isinstance(ids, tuple) or not ids or not all(isinstance(key, uuid.UUID) for key in ids):
            raise AttachmentToolError("COMMON_VALIDATION_ERROR", "Invalid attachment selection")
        if len(ids) > self.policy.max_files:
            raise AttachmentToolError(ATTACHMENT_TOO_LARGE, "Too many selected attachments")
        if len(set(ids)) != len(ids):
            raise AttachmentToolError("COMMON_VALIDATION_ERROR", "Duplicate attachment selection")
        owners = (self.user_id, self.agent_id, self.run_id, self.conversation_id)
        if not self.tenant_id or not all(isinstance(owner, uuid.UUID) for owner in owners):
            raise _unavailable()
        if not isinstance(self.lease_owner, str) or not self.lease_owner.strip():
            raise _unavailable()
        if type(self.execution_epoch) is not int or self.execution_epoch <= 0:
            raise _unavailable()
        items = await self._load(ids)
        total = 0
        for item in items:
            if item.media_type.strip().lower() not in self.policy.suffixes:
                raise AttachmentToolError(ATTACHMENT_TYPE_UNSUPPORTED, "Unsupported workspace input type")
            if item.size <= 0 or item.version <= 0:
                raise _unavailable()
            total += item.size
            if item.size > self.policy.max_file_bytes or total > self.policy.max_total_bytes:
                raise AttachmentToolError(ATTACHMENT_TOO_LARGE, "Selected attachments exceed the byte limit")
            item.digest()
        return lambda: self._stage(ids, items)

    async def _load(self, ids: tuple[uuid.UUID, ...]) -> tuple[_Input, ...]:
        current = aliased(RunRecord)
        query = (
            sa.select(
                Artifact.id, Artifact.run_id, Artifact.user_id, Artifact.agent_id, Artifact.artifact_type,
                Artifact.version, Artifact.storage_key, Artifact.media_type, Artifact.size, Artifact.checksum,
            )
            .select_from(Artifact)
            .join(RunRecord, RunRecord.id == Artifact.run_id)
            .join(Conversation, Conversation.id == Artifact.conversation_id)
            .join(current, current.conversation_id == Conversation.id)
            .where(
                Artifact.id.in_(ids), Artifact.conversation_id == self.conversation_id,
                Artifact.tenant_id == self.tenant_id, Artifact.is_deleted.is_(False),
                Artifact.artifact_type.in_(INBOUND_ARTIFACT_TYPES), Artifact.task_id.is_(None),
                sa.or_(Artifact.user_id.is_(None), Artifact.user_id == self.user_id),
                sa.or_(Artifact.agent_id.is_(None), Artifact.agent_id == self.agent_id),
                RunRecord.conversation_id == self.conversation_id, current.id == self.run_id,
                current.status == RunStatus.RUNNING, current.cancel_requested.is_(False),
                current.unattended.is_(False),
                sa.or_(current.deadline_at.is_(None), current.deadline_at > sa.func.statement_timestamp()),
                current.execution_epoch == self.execution_epoch, current.lease_owner == self.lease_owner,
                current.lease_until > sa.func.statement_timestamp(),
                *(sa.and_(
                    owner.tenant_id == self.tenant_id, owner.user_id == self.user_id,
                    owner.agent_id == self.agent_id, owner.is_deleted.is_(False),
                ) for owner in (Conversation, RunRecord, current)),
            )
        )
        try:
            async with self.session_factory()() as session:
                rows = (await session.execute(query)).all()
        except (SQLAlchemyError, OSError) as exc:
            raise _storage_error("authorize", exc) from None
        found = {row.id: _Input(*row) for row in rows}
        if found.keys() != set(ids):
            raise _unavailable()
        return tuple(found[key] for key in ids)

    @asynccontextmanager
    async def _stage(self, ids: tuple[uuid.UUID, ...], items: tuple[_Input, ...]) -> AsyncIterator[Path]:
        root = Path(self.artifact_root)
        try:
            directory = _private_directory(root)
        except OSError as exc:
            raise _storage_error("create", exc) from None
        try:
            for index, item in enumerate(items):
                suffix = self.policy.suffixes[item.media_type.strip().lower()]
                await _copy_file(item, root, directory / f"{index}{suffix}", index)
            if items != await self._load(ids):
                raise _unavailable()
            yield directory
        finally:
            try:
                shutil.rmtree(directory)
            except OSError as exc:
                logger.warning("workspace_input_cleanup_failed", extra={"error_type": type(exc).__name__})
