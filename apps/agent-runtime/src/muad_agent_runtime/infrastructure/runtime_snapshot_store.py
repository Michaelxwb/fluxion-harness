"""Shared immutable RuntimeSnapshot storage, narrow reads and reference-safe cleanup."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from muad_logging import get_logger
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .models.async_tools import RunContinuation
from .models.runtime import MemoryConsolidationJob, RunRecord, RuntimeSnapshot

logger = get_logger("muad_agent_runtime.runtime_snapshot")

SNAPSHOT_CONTENT_COLUMNS: tuple[str, ...] = (
    "schema_version",
    "agent_revision",
    "model_revision",
    "agent_json",
    "model_json",
    "skill_catalog_json",
    "mcp_catalog_json",
    "policy_json",
    "prompt_template_version",
)
_SNAPSHOT_READABLE_COLUMNS = frozenset(("id", "tenant_id", "content_hash", *SNAPSHOT_CONTENT_COLUMNS))
_REFERENCE_TABLES: tuple[type[Any], ...] = (
    RunRecord,
    RunContinuation,
    MemoryConsolidationJob,
)
_JSON_COLUMNS = frozenset(
    (
        "agent_json",
        "model_json",
        "skill_catalog_json",
        "mcp_catalog_json",
        "policy_json",
    )
)


class RuntimeSnapshotConflict(RuntimeError):
    """A stored row with the same content hash disagrees with the incoming payload."""


class RuntimeSnapshotUnavailable(LookupError):
    """A referenced snapshot row is missing, soft-deleted or belongs to another tenant."""


def _canonical_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def snapshot_content_hash(values: Mapping[str, Any]) -> str:
    """Canonical full-column hash: schema_version, revisions, catalogs, policy and prompt version."""
    payload = {name: _canonical_value(values[name]) for name in SNAPSHOT_CONTENT_COLUMNS}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def snapshot_content_values(snapshot: RuntimeSnapshot) -> dict[str, Any]:
    return {name: getattr(snapshot, name) for name in SNAPSHOT_CONTENT_COLUMNS}


def snapshot_from_columns(
    row: Mapping[str, Any], *, tenant_id: str | None = None
) -> RuntimeSnapshot:
    """Build a transient attribute view from a narrow projection."""
    values = dict(row)
    if tenant_id is not None:
        values.setdefault("tenant_id", tenant_id)
    return RuntimeSnapshot(**values)


class RuntimeSnapshotStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _validate_content(self, values: Mapping[str, Any], content_hash: str) -> None:
        expected = snapshot_content_hash(values)
        if content_hash != expected:
            raise RuntimeSnapshotConflict(
                f"snapshot content_hash does not cover all columns: expected={expected} stored={content_hash}"
            )

    def _validate_existing(
        self, existing: RuntimeSnapshot, values: Mapping[str, Any]
    ) -> None:
        existing_values = snapshot_content_values(existing)
        mismatched = [
            name
            for name in SNAPSHOT_CONTENT_COLUMNS
            if json.dumps(_canonical_value(existing_values[name]), sort_keys=True, separators=(",", ":"))
            != json.dumps(_canonical_value(values[name]), sort_keys=True, separators=(",", ":"))
        ]
        existing_expected = snapshot_content_hash(existing_values)
        if mismatched or existing.content_hash != existing_expected:
            logger.warning(
                "runtime_snapshot_content_conflict",
                extra={
                    "tenant_id": existing.tenant_id,
                    "snapshot_id": str(existing.id),
                    "content_hash": existing.content_hash,
                    "mismatched": mismatched,
                    "stored_hash_consistent": existing.content_hash == existing_expected,
                },
            )
            raise RuntimeSnapshotConflict(
                "shared snapshot content conflict: "
                f"snapshot_id={existing.id} content_hash={existing.content_hash} "
                f"mismatched={','.join(mismatched) or 'stored_content_hash'}"
            )

    async def insert_shared(self, snapshot: RuntimeSnapshot) -> RuntimeSnapshot:
        """Insert or reuse the immutable shared row; existing rows stay FOR KEY SHARE locked."""
        if snapshot.id is None:
            snapshot.id = uuid.uuid4()
        values = snapshot_content_values(snapshot)
        self._validate_content(values, snapshot.content_hash)
        for _ in range(3):
            new_id = await self._session.scalar(
                pg_insert(RuntimeSnapshot)
                .values(
                    id=snapshot.id,
                    tenant_id=snapshot.tenant_id,
                    content_hash=snapshot.content_hash,
                    is_deleted=False,
                    **values,
                )
                .on_conflict_do_nothing(
                    index_elements=["tenant_id", "content_hash"],
                    index_where=sa.text("is_deleted = false"),
                )
                .returning(RuntimeSnapshot.id)
            )
            if new_id is not None:
                snapshot.id = new_id
                return snapshot
            existing = await self._session.scalar(
                sa.select(RuntimeSnapshot)
                .prefix_with("/* snapshot_conflict */")
                .where(
                    RuntimeSnapshot.tenant_id == snapshot.tenant_id,
                    RuntimeSnapshot.content_hash == snapshot.content_hash,
                    RuntimeSnapshot.is_deleted == sa.false(),
                )
                .with_for_update(read=True, key_share=True)
            )
            if existing is not None:
                self._validate_existing(existing, values)
                return existing
        raise RuntimeSnapshotConflict(
            "shared snapshot contention persisted after retries: "
            f"tenant_id={snapshot.tenant_id} content_hash={snapshot.content_hash}"
        )

    async def load_columns(
        self,
        snapshot_id: uuid.UUID,
        tenant_id: str,
        columns: Sequence[str],
        *,
        for_key_share: bool = False,
        require: bool = True,
    ) -> dict[str, Any] | None:
        requested = tuple(columns)
        unknown = [name for name in requested if name not in _SNAPSHOT_READABLE_COLUMNS]
        if unknown or not requested:
            raise ValueError(f"invalid snapshot columns: {unknown or 'empty'}")
        stmt = sa.select(*(getattr(RuntimeSnapshot, name) for name in requested)).where(
            RuntimeSnapshot.id == snapshot_id,
            RuntimeSnapshot.tenant_id == tenant_id,
            RuntimeSnapshot.is_deleted.is_(False),
        )
        if for_key_share:
            stmt = stmt.with_for_update(read=True, key_share=True)
        row = (await self._session.execute(stmt)).mappings().first()
        if row is None:
            if require:
                raise RuntimeSnapshotUnavailable(
                    f"runtime snapshot unavailable: tenant_id={tenant_id} snapshot_id={snapshot_id}"
                )
            return None
        return dict(row)

    async def lock_reference(self, snapshot_id: uuid.UUID, tenant_id: str) -> None:
        await self.load_columns(
            snapshot_id, tenant_id, ("id",), for_key_share=True, require=True
        )

    async def cleanup_unreferenced(
        self,
        *,
        tenant_id: str,
        older_than: datetime,
        limit: int = 100,
    ) -> int:
        """Physically delete expired shared rows with no references in any of the three tables."""
        if limit <= 0:
            raise ValueError("snapshot cleanup limit must be positive")
        referenced = (
            sa.exists().where(RunRecord.snapshot_id == RuntimeSnapshot.id)
            | sa.exists().where(RunContinuation.snapshot_id == RuntimeSnapshot.id)
            | sa.exists().where(MemoryConsolidationJob.snapshot_id == RuntimeSnapshot.id)
        )
        candidates = list(
            await self._session.scalars(
                sa.select(RuntimeSnapshot.id)
                .where(
                    RuntimeSnapshot.tenant_id == tenant_id,
                    RuntimeSnapshot.is_deleted.is_(False),
                    RuntimeSnapshot.create_time < older_than,
                    ~referenced,
                )
                .order_by(RuntimeSnapshot.create_time, RuntimeSnapshot.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        removed = 0
        if candidates:
            result = await self._session.execute(
                sa.delete(RuntimeSnapshot).where(
                    RuntimeSnapshot.id.in_(candidates),
                    RuntimeSnapshot.tenant_id == tenant_id,
                    RuntimeSnapshot.is_deleted.is_(False),
                    ~referenced,
                ).returning(RuntimeSnapshot.id)
            )
            removed = len(result.scalars().all())
        if removed:
            logger.info(
                "runtime_snapshot_cleanup",
                extra={"tenant_id": tenant_id, "removed": removed, "candidates": len(candidates)},
            )
        return removed


async def cleanup_unreferenced_snapshots(
    session: AsyncSession, *, tenant_id: str, older_than: datetime, limit: int = 100
) -> int:
    return await RuntimeSnapshotStore(session).cleanup_unreferenced(
        tenant_id=tenant_id, older_than=older_than, limit=limit
    )


__all__ = [
    "RuntimeSnapshotConflict",
    "RuntimeSnapshotStore",
    "RuntimeSnapshotUnavailable",
    "SNAPSHOT_CONTENT_COLUMNS",
    "cleanup_unreferenced_snapshots",
    "snapshot_content_hash",
    "snapshot_content_values",
    "snapshot_from_columns",
]
