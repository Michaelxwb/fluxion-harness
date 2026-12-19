"""Model control SWEEP: expired ACTIVE + rotating UNKNOWN evidence reconciliation (TASK-008)."""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

import sqlalchemy as sa
from muad_contracts.model_control import ReservationRouting, reservation_id_for
from muad_contracts.model_pool import ModelTokenUsage
from muad_logging import get_logger
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.model_control_store import (
    MAX_BATCH_CLEANUP,
    ModelControlRedisStore,
    ModelControlRejected,
    ModelControlUnavailable,
    SettleSpec,
    TombstoneCleanup,
)
from ..infrastructure.models.runtime import ModelCallEvidence
from ..metrics import (
    MODEL_CONTROL_ERRORS_METRIC,
    MODEL_CONTROL_EVIDENCE_RECONCILED_METRIC,
    MODEL_CONTROL_MISSING_EVIDENCE_RECOVERY_METRIC,
    MODEL_CONTROL_UNKNOWN_SWEEP_BATCHES_METRIC,
    MODEL_SWEEP_METRIC,
    record_counter,
)
from .model_capacity_service import EXPIRED_SWEEP_LIMIT_MAX, default_model_control_store
from .model_control_recovery import ModelControlRecovery, RecoverySummary

logger = get_logger(__name__)

SWEEP_LEADER_LOOP = "model-control-sweep"
SWEEP_LEADER_SCOPE = "tenant"
_ZERO_POLICY_HASH = "0" * 64
_CLEANUP_MAX_BATCHES = 64
_PG_FALLBACK_INTERVAL_SEC = 300.0


@dataclass(frozen=True, slots=True)
class SweepReport:
    tenant_id: str
    skipped: bool = False
    failure: str | None = None
    expired_active: int = 0
    unknown_checked: int = 0
    evidence_queried: bool = False
    terminal_reconciled: int = 0
    released: int = 0
    already_settled: int = 0
    pg_marked_unknown: int = 0
    unknown_retained: int = 0
    cleaned_tombstones: int = 0
    evidence_deleted: int = 0
    recovery_triggered: bool = False
    recovery: RecoverySummary | None = None
    expired_active_ids: tuple[uuid.UUID, ...] = ()
    unknown_ids_checked: tuple[uuid.UUID, ...] = ()


def _as_uuid(value: Any) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _ms(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return int(value.timestamp() * 1000)


def _routing_from_evidence(row: ModelCallEvidence) -> ReservationRouting:
    owner_type = str(row.owner_type)
    owner_id = _as_uuid(row.owner_id)
    return ReservationRouting(
        call_attempt_id=_as_uuid(row.id),
        reservation_id=_as_uuid(row.reservation_id),
        owner_type=cast(Any, owner_type),
        owner_id=owner_id,
        workload=cast(Any, str(row.workload)),
        model_id=_as_uuid(row.model_id),
        policy_hash=_ZERO_POLICY_HASH,
        deployment_id=_as_uuid(row.deployment_id),
        credential_id=_as_uuid(row.credential_id),
        credential_revision=int(row.credential_revision),
        key_resource_id=_as_uuid(row.key_resource_id),
        quota_group_id=None
        if row.quota_group_id is None
        else _as_uuid(row.quota_group_id),
        task_actor_user_id=None
        if row.task_actor_user_id is None
        else _as_uuid(row.task_actor_user_id),
        task_execution_id=owner_id if owner_type == "TASK" else None,
    )


def _usage_of(row: ModelCallEvidence) -> ModelTokenUsage | None:
    if row.input_tokens is None and row.output_tokens is None:
        return None
    return ModelTokenUsage(
        input_tokens=int(row.input_tokens or 0),
        output_tokens=int(row.output_tokens or 0),
    )


def _dedupe(ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
    seen: set[uuid.UUID] = set()
    result: list[uuid.UUID] = []
    for item in ids:
        value = _as_uuid(item)
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


class ModelControlSweep:
    def __init__(
        self,
        session_factory_provider: SessionFactoryProvider,
        *,
        redis_store: ModelControlRedisStore | None = None,
        recovery: ModelControlRecovery | None = None,
        limit: int = 50,
    ) -> None:
        if not 1 <= limit <= EXPIRED_SWEEP_LIMIT_MAX:
            raise ValueError(f"limit must be within 1..{EXPIRED_SWEEP_LIMIT_MAX}")
        self._sessions = session_factory_provider
        self._redis_store = redis_store
        self._recovery = recovery
        self._limit = limit
        self._unknown_cursors: dict[str, tuple[float | None, uuid.UUID | None]] = {}
        self._tombstone_cursors: dict[str, tuple[float, uuid.UUID]] = {}
        # 每个租户独立的低频兜底计时与扫描游标，避免共享实例下租户互相饿死。
        self._pg_fallback_at: dict[str, float] = {}
        self._pg_fallback_cursors: dict[str, tuple[datetime, uuid.UUID]] = {}

    def _store(self) -> ModelControlRedisStore:
        if self._redis_store is not None:
            return self._redis_store
        return default_model_control_store()

    def _recovery_service(self) -> ModelControlRecovery:
        if self._recovery is not None:
            return self._recovery
        return ModelControlRecovery(self._sessions, redis_store=self._redis_store)

    async def sweep_tenant(
        self,
        tenant_id: str,
        *,
        limit: int | None = None,
        owner: str | None = None,
    ) -> SweepReport:
        limit_value = limit if limit is not None else self._limit
        if not 1 <= limit_value <= EXPIRED_SWEEP_LIMIT_MAX:
            raise ValueError(f"limit must be within 1..{EXPIRED_SWEEP_LIMIT_MAX}")
        store = self._store()
        owner_token = owner or f"model-sweep-{uuid.uuid4().hex}"
        try:
            acquired = await store.leader_acquire(
                tenant_id,
                loop_name=SWEEP_LEADER_LOOP,
                scope=SWEEP_LEADER_SCOPE,
                owner=owner_token,
                ttl_ms=30_000,
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            logger.warning(
                "model_control_sweep_leader_failed",
                extra={"error_type": type(exc).__name__},
            )
            record_counter(MODEL_CONTROL_ERRORS_METRIC, 1, {"code": type(exc).__name__})
            return SweepReport(tenant_id=tenant_id, failure=type(exc).__name__)
        if not acquired.acquired:
            return SweepReport(tenant_id=tenant_id, skipped=True)
        try:
            return await self._sweep(
                tenant_id, store=store, limit=limit_value, owner=owner_token
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            logger.warning(
                "model_control_sweep_failed",
                extra={"tenant_id": tenant_id, "error_type": type(exc).__name__},
            )
            return SweepReport(tenant_id=tenant_id, failure=type(exc).__name__)
        finally:
            try:
                await store.leader_release(
                    tenant_id,
                    loop_name=SWEEP_LEADER_LOOP,
                    scope=SWEEP_LEADER_SCOPE,
                    owner=owner_token,
                )
            except (ModelControlRejected, ModelControlUnavailable):
                logger.warning("model_control_sweep_leader_release_failed")

    async def _sweep(
        self, tenant_id: str, *, store: ModelControlRedisStore, limit: int, owner: str
    ) -> SweepReport:
        cursor = self._unknown_cursors.get(tenant_id, (None, None))
        batch = await store.sweep_expired(
            tenant_id,
            limit=limit,
            unknown_cursor=cursor[0],
            unknown_cursor_id=cursor[1],
        )
        self._advance_cursor(
            tenant_id,
            batch.unknown_ids,
            batch.unknown_next_cursor,
            batch.unknown_next_cursor_id,
            limit,
        )
        unknown_ids = list(batch.unknown_ids)
        expired_active = list(batch.expired_active)
        candidates = _dedupe([*expired_active, *unknown_ids])
        terminal_reconciled = released = already_settled = marked = retained = 0
        if candidates:
            if not await self._renew_leader(store, tenant_id, owner):
                return SweepReport(
                    tenant_id=tenant_id,
                    failure="leader_lost",
                    expired_active=len(expired_active),
                    unknown_checked=len(unknown_ids),
                )
            fields_map = await store.get_lease_fields_batch(tenant_id, candidates)
            evidence = await self._query_evidence(tenant_id, candidates)
            missing_expired = [
                item for item in expired_active if _as_uuid(item) not in evidence
            ]
            if missing_expired:
                record_counter(MODEL_CONTROL_MISSING_EVIDENCE_RECOVERY_METRIC, 1)
                recovery = await self._recovery_service().recover_tenant(
                    tenant_id, force=True, owner=f"sweep-recovery-{uuid.uuid4().hex}"
                )
                return SweepReport(
                    tenant_id=tenant_id,
                    expired_active=len(expired_active),
                    unknown_checked=len(unknown_ids),
                    evidence_queried=True,
                    recovery_triggered=True,
                    recovery=recovery,
                    expired_active_ids=tuple(_as_uuid(item) for item in expired_active),
                    unknown_ids_checked=tuple(_as_uuid(item) for item in unknown_ids),
                )
            partial = await self._reconcile_and_mark(
                tenant_id,
                store=store,
                candidates=candidates,
                expired_active=set(_as_uuid(item) for item in expired_active),
                evidence=evidence,
                fields_map=fields_map,
            )
            terminal_reconciled = partial.terminal_reconciled
            released = partial.released
            already_settled = partial.already_settled
            marked = partial.pg_marked_unknown
            retained = partial.unknown_retained
        cleaned, deleted, cleanup_lost, cleanup_queried, saw_tombstones = (
            await self._drain_tombstone_cleanup(
                tenant_id, store=store, owner=owner
            )
        )
        if cleanup_lost:
            return SweepReport(
                tenant_id=tenant_id,
                failure="leader_lost",
                expired_active=len(expired_active),
                unknown_checked=len(unknown_ids),
                evidence_queried=bool(candidates) or cleanup_queried,
                terminal_reconciled=terminal_reconciled,
                released=released,
                already_settled=already_settled,
                pg_marked_unknown=marked,
                unknown_retained=retained,
                cleaned_tombstones=cleaned,
                evidence_deleted=deleted,
            )
        fallback_deleted, fallback_queried = await self._maybe_pg_fallback(
            tenant_id, store=store
        )
        deleted += fallback_deleted
        evidence_queried = bool(candidates) or cleanup_queried or fallback_queried
        had_activity = bool(
            candidates or saw_tombstones or cleaned or deleted or evidence_queried
        )
        if not had_activity:
            return SweepReport(tenant_id=tenant_id, cleaned_tombstones=cleaned)
        record_counter(MODEL_SWEEP_METRIC, len(expired_active) + len(unknown_ids))
        if unknown_ids:
            record_counter(MODEL_CONTROL_UNKNOWN_SWEEP_BATCHES_METRIC, 1)
        if terminal_reconciled:
            record_counter(
                MODEL_CONTROL_EVIDENCE_RECONCILED_METRIC,
                terminal_reconciled,
                {"source_kind": "SWEEP"},
            )
        return SweepReport(
            tenant_id=tenant_id,
            expired_active=len(expired_active),
            unknown_checked=len(unknown_ids),
            evidence_queried=evidence_queried,
            terminal_reconciled=terminal_reconciled,
            released=released,
            already_settled=already_settled,
            pg_marked_unknown=marked,
            unknown_retained=retained,
            cleaned_tombstones=cleaned,
            evidence_deleted=deleted,
            expired_active_ids=tuple(_as_uuid(item) for item in expired_active),
            unknown_ids_checked=tuple(_as_uuid(item) for item in unknown_ids),
        )

    async def _drain_tombstone_cleanup(
        self,
        tenant_id: str,
        *,
        store: ModelControlRedisStore,
        owner: str,
    ) -> tuple[int, int, bool, bool, bool]:
        cleaned_total = 0
        deleted_total = 0
        evidence_queried = False
        saw_tombstones = False
        cursor = self._tombstone_cursors.get(tenant_id)
        for _ in range(_CLEANUP_MAX_BATCHES):
            due = await store.list_due_tombstones(
                tenant_id,
                limit=MAX_BATCH_CLEANUP + 1,
                cursor_score=None if cursor is None else cursor[0],
                cursor_id=None if cursor is None else cursor[1],
            )
            if not due:
                self._tombstone_cursors.pop(tenant_id, None)
                break
            saw_tombstones = True
            if not await self._renew_leader(store, tenant_id, owner):
                return cleaned_total, deleted_total, True, evidence_queried, saw_tombstones
            page = due[:MAX_BATCH_CLEANUP]
            anchor = due[MAX_BATCH_CLEANUP] if len(due) > MAX_BATCH_CLEANUP else None
            attempt_ids = [attempt_id for attempt_id, _score in page]
            allowed_ids, deleted = await self._delete_due_evidence(
                tenant_id, attempt_ids
            )
            deleted_total += deleted
            evidence_queried = True
            if allowed_ids:
                cleanup = tuple(
                    TombstoneCleanup(
                        attempt_id, reservation_id_for(tenant_id, attempt_id)
                    )
                    for attempt_id in allowed_ids
                )
                cleaned = await store.cleanup_settled_tombstones(tenant_id, cleanup)
                cleaned_total += len(cleaned)
            if anchor is None:
                self._tombstone_cursors.pop(tenant_id, None)
                break
            cursor = (anchor[1], anchor[0])
            self._tombstone_cursors[tenant_id] = cursor
        return cleaned_total, deleted_total, False, evidence_queried, saw_tombstones

    async def _delete_due_evidence(
        self, tenant_id: str, attempt_ids: Sequence[uuid.UUID]
    ) -> tuple[list[uuid.UUID], int]:
        if not attempt_ids:
            return [], 0
        try:
            async with self._sessions()() as session, session.begin():
                stmt = (
                    delete(ModelCallEvidence)
                    .where(
                        ModelCallEvidence.tenant_id == tenant_id,
                        ModelCallEvidence.id.in_(list(attempt_ids)),
                        ModelCallEvidence.state == "SETTLED",
                        ModelCallEvidence.retention_until.is_not(None),
                        ModelCallEvidence.retention_until
                        <= sa.func.statement_timestamp(),
                        ModelCallEvidence.is_deleted.is_(False),
                    )
                    .returning(ModelCallEvidence.id)
                )
                deleted_ids = [
                    _as_uuid(row[0]) for row in (await session.execute(stmt)).all()
                ]
                deleted_set = set(deleted_ids)
                misses = [item for item in attempt_ids if item not in deleted_set]
                existing: set[uuid.UUID] = set()
                if misses:
                    rows = await session.execute(
                        select(ModelCallEvidence.id).where(
                            ModelCallEvidence.tenant_id == tenant_id,
                            ModelCallEvidence.id.in_(misses),
                        )
                    )
                    existing = {_as_uuid(row[0]) for row in rows.all()}
                allowed = [
                    item
                    for item in attempt_ids
                    if item in deleted_set or item not in existing
                ]
                return allowed, len(deleted_ids)
        except SQLAlchemyError as exc:
            raise ModelControlUnavailable("evidence_cleanup_unavailable") from exc

    async def _maybe_pg_fallback(
        self, tenant_id: str, *, store: ModelControlRedisStore
    ) -> tuple[int, bool]:
        now = time.monotonic()
        last = self._pg_fallback_at.get(tenant_id)
        if last is None:
            self._pg_fallback_at[tenant_id] = now
            return 0, False
        if now - last < _PG_FALLBACK_INTERVAL_SEC:
            return 0, False
        self._pg_fallback_at[tenant_id] = now
        deleted = 0
        try:
            for _ in range(_CLEANUP_MAX_BATCHES):
                scanned, removed = await self._cleanup_expired_evidence(
                    tenant_id, store=store, limit=MAX_BATCH_CLEANUP
                )
                deleted += removed
                if scanned < MAX_BATCH_CLEANUP:
                    break
        except SQLAlchemyError as exc:
            raise ModelControlUnavailable("evidence_fallback_unavailable") from exc
        return deleted, True

    async def _renew_leader(
        self, store: ModelControlRedisStore, tenant_id: str, owner: str
    ) -> bool:
        try:
            renewed = await store.leader_renew(
                tenant_id,
                loop_name=SWEEP_LEADER_LOOP,
                scope=SWEEP_LEADER_SCOPE,
                owner=owner,
                ttl_ms=30_000,
            )
        except (ModelControlRejected, ModelControlUnavailable):
            return False
        return renewed.renewed

    def _advance_cursor(
        self,
        tenant_id: str,
        unknown_ids: Sequence[uuid.UUID],
        next_cursor: float | None,
        next_cursor_id: uuid.UUID | None,
        limit: int,
    ) -> None:
        if not unknown_ids or len(unknown_ids) < limit:
            self._unknown_cursors.pop(tenant_id, None)
            return
        if next_cursor_id is None or next_cursor is None:
            self._unknown_cursors.pop(tenant_id, None)
            return
        self._unknown_cursors[tenant_id] = (next_cursor, _as_uuid(next_cursor_id))

    async def _query_evidence(
        self, tenant_id: str, attempt_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, ModelCallEvidence]:
        if not attempt_ids:
            return {}
        async with self._sessions()() as session:
            rows = await session.scalars(
                select(ModelCallEvidence).where(
                    ModelCallEvidence.tenant_id == tenant_id,
                    ModelCallEvidence.id.in_(list(attempt_ids)),
                    ModelCallEvidence.is_deleted.is_(False),
                )
            )
            return {_as_uuid(row.id): row for row in rows}

    async def _reconcile_and_mark(
        self,
        tenant_id: str,
        *,
        store: ModelControlRedisStore,
        candidates: Sequence[uuid.UUID],
        expired_active: set[uuid.UUID],
        evidence: dict[uuid.UUID, ModelCallEvidence],
        fields_map: dict[uuid.UUID, dict[str, str]],
    ) -> SweepReport:
        terminal_rows: list[ModelCallEvidence] = []
        pre_unknown_rows: list[ModelCallEvidence] = []
        mark_unknown_ids: list[uuid.UUID] = []
        retained = 0
        for attempt_id in candidates:
            row = evidence.get(attempt_id)
            if row is None:
                if attempt_id not in expired_active:
                    retained += 1
                continue
            if row.state == "SETTLED":
                terminal_rows.append(row)
                continue
            if attempt_id in expired_active:
                if row.state == "ACTIVE":
                    mark_unknown_ids.append(attempt_id)
                else:
                    retained += 1
                    if self._needs_redis_unknown(fields_map.get(attempt_id)):
                        pre_unknown_rows.append(row)
            else:
                retained += 1
        marked_ids = await self._mark_pg_unknown(tenant_id, mark_unknown_ids)
        unknown_rows = list(pre_unknown_rows)
        for row in evidence.values():
            if _as_uuid(row.id) in marked_ids and self._needs_redis_unknown(
                fields_map.get(_as_uuid(row.id))
            ):
                unknown_rows.append(row)
        terminal_reconciled = len(terminal_rows)
        released = already_settled = 0
        specs: list[SettleSpec] = []
        tags: list[tuple[str, ModelCallEvidence]] = []
        for row in terminal_rows:
            attempt_id = _as_uuid(row.id)
            fields = fields_map.get(attempt_id)
            if fields is None or fields.get("state") == "SETTLED":
                already_settled += 1
                continue
            specs.append(
                SettleSpec(
                    routing=_routing_from_evidence(row),
                    epoch=int(row.epoch),
                    lease_owner=str(row.lease_owner),
                    outcome=str(row.outcome),
                    usage=_usage_of(row),
                    trusted_evidence=True,
                    retention_until_ms=(
                        None if row.retention_until is None else _ms(row.retention_until)
                    ),
                )
            )
            tags.append(("terminal", row))
        for row in unknown_rows:
            specs.append(
                SettleSpec(
                    routing=_routing_from_evidence(row),
                    epoch=int(row.epoch),
                    lease_owner=str(row.lease_owner),
                    outcome="UNKNOWN",
                )
            )
            tags.append(("unknown", row))
        if specs:
            results = await store.settle_batch(tenant_id, specs)
            for (kind, row), result in zip(tags, results, strict=True):
                if isinstance(result, ModelControlRejected):
                    logger.warning(
                        "model_control_sweep_settle_rejected",
                        extra={
                            "attempt_id": str(row.id),
                            "kind": kind,
                            "code": result.code,
                        },
                    )
                    continue
                if kind == "terminal":
                    if result.released:
                        released += 1
                    else:
                        already_settled += 1
        return SweepReport(
            tenant_id=tenant_id,
            terminal_reconciled=terminal_reconciled,
            released=released,
            already_settled=already_settled,
            pg_marked_unknown=len(marked_ids),
            unknown_retained=retained,
        )

    @staticmethod
    def _needs_redis_unknown(fields: dict[str, str] | None) -> bool:
        return fields is not None and fields.get("state") not in ("UNKNOWN", "SETTLED")

    async def _mark_pg_unknown(
        self, tenant_id: str, attempt_ids: Sequence[uuid.UUID]
    ) -> set[uuid.UUID]:
        if not attempt_ids:
            return set()
        async with self._sessions()() as session, session.begin():
            stmt = (
                update(ModelCallEvidence)
                .where(
                    ModelCallEvidence.tenant_id == tenant_id,
                    ModelCallEvidence.state == "ACTIVE",
                    ModelCallEvidence.id.in_(list(attempt_ids)),
                    ModelCallEvidence.is_deleted.is_(False),
                )
                .values(state="UNKNOWN", update_time=sa.func.statement_timestamp())
                .returning(ModelCallEvidence.id)
            )
            return {_as_uuid(item) for item in await session.scalars(stmt)}

    async def _cleanup_expired_evidence(
        self,
        tenant_id: str,
        *,
        store: ModelControlRedisStore,
        limit: int,
    ) -> tuple[int, int]:
        """低频 PG 兜底：按 (retention_until,id) 扫描进度分页，跳过受保护项但不饿死后续行。"""
        cursor = self._pg_fallback_cursors.get(tenant_id)
        async with self._sessions()() as session:
            statement = select(
                ModelCallEvidence.id, ModelCallEvidence.retention_until
            ).where(
                ModelCallEvidence.tenant_id == tenant_id,
                ModelCallEvidence.state == "SETTLED",
                ModelCallEvidence.retention_until.is_not(None),
                ModelCallEvidence.retention_until <= sa.func.statement_timestamp(),
                ModelCallEvidence.is_deleted.is_(False),
            )
            if cursor is not None:
                statement = statement.where(
                    sa.tuple_(
                        ModelCallEvidence.retention_until, ModelCallEvidence.id
                    ) > cursor
                )
            rows = (
                await session.execute(
                    statement.order_by(
                        ModelCallEvidence.retention_until, ModelCallEvidence.id
                    ).limit(limit)
                )
            ).all()
            candidates: list[tuple[uuid.UUID, datetime]] = [
                (_as_uuid(row[0]), cast(datetime, row[1])) for row in rows
            ]
        if not candidates:
            self._pg_fallback_cursors.pop(tenant_id, None)
            return 0, 0
        next_cursor = (
            (candidates[-1][1], candidates[-1][0]) if len(candidates) == limit else None
        )
        candidate_ids = [attempt_id for attempt_id, _retention in candidates]
        try:
            fields = await store.get_lease_fields_batch(tenant_id, candidate_ids)
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            logger.warning(
                "model_control_evidence_cleanup_skipped",
                extra={"error_type": type(exc).__name__},
            )
            return 0, 0
        deletable = [
            attempt_id
            for attempt_id in candidate_ids
            if (
                attempt_id not in fields
                or fields[attempt_id].get("state") not in ("ACTIVE", "UNKNOWN")
            )
        ]
        deleted = 0
        if deletable:
            async with self._sessions()() as session, session.begin():
                result = await session.execute(
                    delete(ModelCallEvidence).where(
                        ModelCallEvidence.tenant_id == tenant_id,
                        ModelCallEvidence.state == "SETTLED",
                        ModelCallEvidence.retention_until.is_not(None),
                        ModelCallEvidence.retention_until <= sa.func.statement_timestamp(),
                        ModelCallEvidence.id.in_(deletable),
                        ModelCallEvidence.is_deleted.is_(False),
                    )
                )
                deleted = int(getattr(result, "rowcount", 0) or 0)
        if next_cursor is None:
            self._pg_fallback_cursors.pop(tenant_id, None)
        else:
            self._pg_fallback_cursors[tenant_id] = next_cursor
        return len(candidates), deleted


async def sweep_tenant(
    session_factory_provider: SessionFactoryProvider,
    tenant_id: str,
    *,
    redis_store: ModelControlRedisStore | None = None,
    limit: int = 50,
) -> SweepReport:
    return await ModelControlSweep(
        session_factory_provider, redis_store=redis_store, limit=limit
    ).sweep_tenant(tenant_id)


__all__ = ["ModelControlSweep", "SWEEP_LEADER_LOOP", "SweepReport", "sweep_tenant"]
