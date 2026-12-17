"""Model control recovery: config fence, consistent snapshot, fenced Redis rebuild."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

import sqlalchemy as sa
from muad_contracts.model_control import ModelControlRetention, ReservationRouting
from muad_logging import get_logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.model_control_store import (
    ModelControlRedisStore,
    ModelControlRejected,
    ModelControlUnavailable,
    RebuildCapUpdate,
    RebuildSeed,
)
from ..infrastructure.models.runtime import ModelCallEvidence
from ..metrics import (
    MODEL_CONTROL_ERRORS_METRIC,
    MODEL_CONTROL_RECOVERY_SEEDED_METRIC,
    MODEL_CONTROL_STATE_METRIC,
    record_counter,
    record_gauge,
)
from .model_capacity_service import default_model_control_store

logger = get_logger(__name__)

WINDOW_MS = 60_000
LEADER_LOOP = "model-control-recovery"
_LEADER_SCOPE = "tenant"
_ZERO_POLICY_HASH = "0" * 64
_TENANT_LOCK_TABLES = (
    "model_definition",
    "model_deployment",
    "model_credential",
    "model_quota_group",
)
_MODEL_COLUMNS = (
    ModelCallEvidence.id,
    ModelCallEvidence.reservation_id,
    ModelCallEvidence.owner_type,
    ModelCallEvidence.owner_id,
    ModelCallEvidence.task_actor_user_id,
    ModelCallEvidence.model_id,
    ModelCallEvidence.deployment_id,
    ModelCallEvidence.credential_id,
    ModelCallEvidence.credential_revision,
    ModelCallEvidence.key_resource_id,
    ModelCallEvidence.quota_group_id,
    ModelCallEvidence.workload,
    ModelCallEvidence.lease_owner,
    ModelCallEvidence.epoch,
    ModelCallEvidence.reserved_tokens,
    ModelCallEvidence.issued_at,
    ModelCallEvidence.lease_until,
    ModelCallEvidence.deadline_at,
    ModelCallEvidence.state,
    ModelCallEvidence.outcome,
    ModelCallEvidence.input_tokens,
    ModelCallEvidence.output_tokens,
    ModelCallEvidence.settled_at,
    ModelCallEvidence.retention_until,
)


@dataclass(frozen=True, slots=True)
class RecoverySummary:
    tenant_id: str
    recovered: bool = False
    skipped: bool = False
    gen: int | None = None
    recovery_id: str | None = None
    open_rows: int = 0
    active_seeded: int = 0
    unknown_seeded: int = 0
    settled_replay_seeded: int = 0
    expired_active_marked_unknown: int = 0
    cap_updates: int = 0
    stale_keys_cleared: int = 0
    failure: str | None = None


class RecoveryLeaderLost(RuntimeError):
    """The recovery leader lease was lost before READY; keep AUTO_RECOVERING."""


def _ms(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return int(value.timestamp() * 1000)


def _as_uuid(value: Any) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def _bucket(ms: int) -> int:
    return (ms // WINDOW_MS) * WINDOW_MS


def _routing_from_row(row: Mapping[str, Any]) -> ReservationRouting:
    owner_type = str(row["owner_type"])
    owner_id = _as_uuid(row["owner_id"])
    return ReservationRouting(
        call_attempt_id=_as_uuid(row["id"]),
        reservation_id=_as_uuid(row["reservation_id"]),
        owner_type=cast(Any, owner_type),
        owner_id=owner_id,
        workload=cast(Any, str(row["workload"])),
        model_id=_as_uuid(row["model_id"]),
        policy_hash=_ZERO_POLICY_HASH,
        deployment_id=_as_uuid(row["deployment_id"]),
        credential_id=_as_uuid(row["credential_id"]),
        credential_revision=int(row["credential_revision"]),
        key_resource_id=_as_uuid(row["key_resource_id"]),
        quota_group_id=None
        if row["quota_group_id"] is None
        else _as_uuid(row["quota_group_id"]),
        task_actor_user_id=None
        if row["task_actor_user_id"] is None
        else _as_uuid(row["task_actor_user_id"]),
        task_execution_id=owner_id if owner_type == "TASK" else None,
    )


def _open_lease_fields(row: Mapping[str, Any], *, state: str) -> dict[str, str]:
    owner_type = str(row["owner_type"])
    owner_id = _as_uuid(row["owner_id"])
    fields = {
        "state": state,
        "epoch": str(int(row["epoch"])),
        "owner_type": owner_type,
        "owner_id": str(owner_id),
        "task_actor_user_id": ""
        if row["task_actor_user_id"] is None
        else str(_as_uuid(row["task_actor_user_id"])),
        "workload": str(row["workload"]),
        "reservation_id": str(_as_uuid(row["reservation_id"])),
        "deployment_id": str(_as_uuid(row["deployment_id"])),
        "credential_id": str(_as_uuid(row["credential_id"])),
        "credential_revision": str(int(row["credential_revision"])),
        "key_resource_id": str(_as_uuid(row["key_resource_id"])),
        "quota_group_id": ""
        if row["quota_group_id"] is None
        else str(_as_uuid(row["quota_group_id"])),
        "reserved_tokens": str(int(row["reserved_tokens"])),
        "issued_ms": str(_ms(row["issued_at"])),
        "lease_until_ms": str(_ms(row["lease_until"])),
        "deadline_ms": str(_ms(row["deadline_at"])),
        "lease_owner": str(row["lease_owner"]),
    }
    if owner_type == "TASK":
        fields["task_execution_id"] = str(owner_id)
    return fields


def _settled_fields(row: Mapping[str, Any], recovery_ms: int) -> dict[str, str]:
    settled_at = row["settled_at"]
    settled_ms = recovery_ms if settled_at is None else _ms(settled_at)
    return {
        "state": "SETTLED",
        "epoch": str(int(row["epoch"])),
        "reservation_id": str(_as_uuid(row["reservation_id"])),
        "outcome": str(row["outcome"] or ""),
        "released": "1",
        "settled_at_ms": str(settled_ms),
        "deadline_ms": str(_ms(row["deadline_at"])),
        "retention_until_ms": str(_ms(row["retention_until"])),
    }


def _settled_window_contrib(row: Mapping[str, Any]) -> tuple[int, int] | None:
    outcome = str(row["outcome"] or "")
    if outcome == "NOT_SENT":
        return (0, 0)
    reserved = int(row["reserved_tokens"])
    usage_total: int | None = None
    if row["input_tokens"] is not None or row["output_tokens"] is not None:
        usage_total = int(row["input_tokens"] or 0) + int(row["output_tokens"] or 0)
    if outcome == "ADMIN_SETTLED":
        req = 0
        tokens = 0 if usage_total is None else min(reserved, usage_total)
        return (req, tokens)
    req = 1
    tokens = reserved if usage_total is None else min(reserved, usage_total)
    return (req, tokens)


@dataclass(slots=True)
class _CapAccumulator:
    inflight: int = 0
    req: int = 0
    tokens: int = 0
    win_start_ms: int = 0

    def add(self, *, inflight: int, req: int, tokens: int, bucket_ms: int) -> None:
        self.inflight += inflight
        self.req += req
        self.tokens += tokens
        if self.win_start_ms == 0 or bucket_ms < self.win_start_ms:
            self.win_start_ms = bucket_ms


class _SeedBuilder:
    def __init__(self, *, recovery_ms: int) -> None:
        self._recovery_ms = recovery_ms
        self._current_bucket = _bucket(recovery_ms)
        self._previous_bucket = self._current_bucket - WINDOW_MS
        self._caps: dict[tuple[str, uuid.UUID], _CapAccumulator] = {}
        self.seeds: list[RebuildSeed] = []
        self.active_seeded = 0
        self.unknown_seeded = 0
        self.settled_replay_seeded = 0
        self.open_rows = 0

    def _cap(self, scope: str, resource_id: uuid.UUID) -> _CapAccumulator:
        key = (scope, resource_id)
        acc = self._caps.get(key)
        if acc is None:
            acc = _CapAccumulator()
            self._caps[key] = acc
        return acc

    def _add_cap(
        self,
        row: Mapping[str, Any],
        *,
        inflight: int,
        req: int,
        tokens: int,
        bucket_ms: int,
    ) -> None:
        for scope, resource_id in (
            ("KEY", _as_uuid(row["key_resource_id"])),
            *(
                (("GROUP", _as_uuid(row["quota_group_id"])),)
                if row["quota_group_id"] is not None
                else ()
            ),
        ):
            self._cap(scope, resource_id).add(
                inflight=inflight, req=req, tokens=tokens, bucket_ms=bucket_ms
            )

    def add_row(self, row: Mapping[str, Any], *, state: str | None = None) -> None:
        actual_state = str(row["state"] if state is None else state)
        routing = _routing_from_row(row)
        if actual_state == "SETTLED":
            if row["retention_until"] is None or row["retention_until"] <= _ms_to_dt(
                self._recovery_ms
            ):
                return
            fields = _settled_fields(row, self._recovery_ms)
            self.seeds.append(
                RebuildSeed(
                    kind="SETTLED_REPLAY",
                    attempt_id=_as_uuid(row["id"]),
                    reservation_id=_as_uuid(row["reservation_id"]),
                    routing=routing,
                    lease_fields=fields,
                    lease_until_ms=_ms(row["lease_until"]),
                    deadline_ms=_ms(row["deadline_at"]),
                    retention_until_ms=_ms(row["retention_until"]),
                )
            )
            self.settled_replay_seeded += 1
            self._add_settled_capacity(row)
            return
        effective = "ACTIVE" if actual_state == "ACTIVE" else "UNKNOWN"
        if effective == "ACTIVE":
            self.active_seeded += 1
        else:
            self.unknown_seeded += 1
        self.open_rows += 1
        self.seeds.append(
            RebuildSeed(
                kind=cast(Any, effective),
                attempt_id=_as_uuid(row["id"]),
                reservation_id=_as_uuid(row["reservation_id"]),
                routing=routing,
                lease_fields=_open_lease_fields(row, state=effective),
                lease_until_ms=_ms(row["lease_until"]),
                deadline_ms=_ms(row["deadline_at"]),
            )
        )
        self._add_cap(
            row,
            inflight=1,
            req=1,
            tokens=int(row["reserved_tokens"]),
            bucket_ms=self._current_bucket,
        )

    def _add_settled_capacity(self, row: Mapping[str, Any]) -> None:
        if _ms(row["issued_at"]) < self._previous_bucket:
            return
        contrib = _settled_window_contrib(row)
        if contrib is None:
            return
        req, tokens = contrib
        if req == 0 and tokens == 0:
            return
        bucket = max(self._previous_bucket, min(self._current_bucket, _bucket(_ms(row["issued_at"]))))
        self._add_cap(row, inflight=0, req=req, tokens=tokens, bucket_ms=bucket)

    def drain_seeds(self) -> tuple[RebuildSeed, ...]:
        seeds = tuple(self.seeds)
        self.seeds.clear()
        return seeds

    def cap_updates(self) -> tuple[RebuildCapUpdate, ...]:
        return tuple(
            RebuildCapUpdate(
                scope=cast(Any, scope),
                resource_id=resource_id,
                inflight=acc.inflight,
                req=acc.req,
                tokens=acc.tokens,
                win_start_ms=acc.win_start_ms or self._current_bucket,
            )
            for (scope, resource_id), acc in self._caps.items()
        )


def _ms_to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC)


class ModelControlRecovery:
    """Per-tenant leader recovery with a READ COMMITTED config-row fence."""

    def __init__(
        self,
        session_factory_provider: SessionFactoryProvider,
        *,
        redis_store: ModelControlRedisStore | None = None,
        retention: ModelControlRetention | None = None,
        seed_batch_size: int = 100,
        leader_ttl_ms: int = 30_000,
    ) -> None:
        if seed_batch_size < 1:
            raise ValueError("seed_batch_size must be positive")
        self._sessions = session_factory_provider
        self._redis_store = redis_store
        self._retention = retention
        self._seed_batch_size = seed_batch_size
        self._leader_ttl_ms = leader_ttl_ms

    def _store(self) -> ModelControlRedisStore:
        if self._redis_store is not None:
            return self._redis_store
        return default_model_control_store()

    async def needs_recovery(self, tenant_id: str) -> bool:
        return await self._store().control_needs_recovery(tenant_id)

    async def recover_tenant(
        self,
        tenant_id: str,
        *,
        force: bool = False,
        owner: str | None = None,
        recovery_id: str | None = None,
    ) -> RecoverySummary:
        store = self._store()
        owner_token = owner or f"model-recovery-{uuid.uuid4().hex}"
        try:
            acquired = await store.leader_acquire(
                tenant_id,
                loop_name=LEADER_LOOP,
                scope=_LEADER_SCOPE,
                owner=owner_token,
                ttl_ms=self._leader_ttl_ms,
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            logger.warning(
                "model_control_recovery_leader_failed",
                extra={"code": getattr(exc, "code", type(exc).__name__)},
            )
            return RecoverySummary(tenant_id=tenant_id, failure=type(exc).__name__)
        if not acquired.acquired:
            return RecoverySummary(tenant_id=tenant_id, skipped=True)
        try:
            if not force and not await store.control_needs_recovery(tenant_id):
                return RecoverySummary(tenant_id=tenant_id, skipped=True)
            return await self._recover(
                tenant_id, owner=owner_token, recovery_id=recovery_id
            )
        except Exception as exc:  # noqa: BLE001 - explicit failure summary; meta stays recovering
            logger.warning(
                "model_control_recovery_failed",
                extra={
                    "tenant_id": tenant_id,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                exc_info=True,
            )
            record_counter(MODEL_CONTROL_ERRORS_METRIC, 1, {"code": type(exc).__name__})
            return RecoverySummary(tenant_id=tenant_id, failure=type(exc).__name__)
        finally:
            try:
                await store.leader_release(
                    tenant_id, loop_name=LEADER_LOOP, scope=_LEADER_SCOPE, owner=owner_token
                )
            except (ModelControlRejected, ModelControlUnavailable):
                logger.warning("model_control_recovery_leader_release_failed")

    async def rebuild(
        self,
        tenant_id: str,
        recovery_id: str | None = None,
        *,
        owner: str | None = None,
        force: bool = True,
    ) -> RecoverySummary:
        return await self.recover_tenant(
            tenant_id, force=force, owner=owner, recovery_id=recovery_id
        )

    async def _recover(
        self, tenant_id: str, *, owner: str, recovery_id: str | None = None
    ) -> RecoverySummary:
        store = self._store()
        recovery_id = recovery_id or f"recovery-{uuid.uuid4().hex}"
        try:
            state = await store.rebuild_begin(
                tenant_id, recovery_id=recovery_id, owner=owner
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            raise RuntimeError(f"rebuild_begin failed: {type(exc).__name__}") from exc
        record_gauge(MODEL_CONTROL_STATE_METRIC, 0, {"state": "READY"})
        record_gauge(MODEL_CONTROL_STATE_METRIC, 1, {"state": "AUTO_RECOVERING"})
        await self._config_fence(tenant_id)
        await self._require_leader(store, tenant_id, owner)
        try:
            cleared = await store.clear_control_state_for_rebuild(
                tenant_id,
                gen=state.gen,
                recovery_id=recovery_id,
                owner=owner,
                checkpoint=lambda: self._require_leader(store, tenant_id, owner),
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            raise RecoveryLeaderLost(
                f"clear_control_state_for_rebuild failed: {type(exc).__name__}"
            ) from exc
        builder, marked, seeded_total, batch_count = await self._read_and_seed(
            store, tenant_id, state.gen, recovery_id, owner
        )
        cap_updates = builder.cap_updates()
        cap_count = 0
        try:
            if cap_updates:
                await self._require_leader(store, tenant_id, owner)
                cap_count = await store.rebuild_caps(
                    tenant_id,
                    gen=state.gen,
                    recovery_id=recovery_id,
                    owner=owner,
                    updates=cap_updates,
                )
            await self._require_leader(store, tenant_id, owner)
            finish = await store.rebuild_finish(
                tenant_id,
                gen=state.gen,
                recovery_id=recovery_id,
                owner=owner,
                expected_seeds=seeded_total,
                expected_batches=batch_count,
                expected_caps=cap_count,
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            raise RecoveryLeaderLost("rebuild_finish failed") from exc
        if finish.state != "READY":
            raise RecoveryLeaderLost(f"unexpected finish state {finish.state}")
        record_gauge(MODEL_CONTROL_STATE_METRIC, 0, {"state": "AUTO_RECOVERING"})
        record_gauge(MODEL_CONTROL_STATE_METRIC, 1, {"state": "READY"})
        for kind, count in (
            ("ACTIVE", builder.active_seeded),
            ("UNKNOWN", builder.unknown_seeded),
            ("SETTLED_REPLAY", builder.settled_replay_seeded),
        ):
            if count:
                record_counter(
                    MODEL_CONTROL_RECOVERY_SEEDED_METRIC, count, {"kind": kind}
                )
        return RecoverySummary(
            tenant_id=tenant_id,
            recovered=True,
            gen=state.gen,
            recovery_id=recovery_id,
            open_rows=builder.open_rows,
            active_seeded=builder.active_seeded,
            unknown_seeded=builder.unknown_seeded,
            settled_replay_seeded=builder.settled_replay_seeded,
            expired_active_marked_unknown=marked,
            cap_updates=cap_count,
            stale_keys_cleared=cleared,
        )

    async def _require_leader(
        self, store: ModelControlRedisStore, tenant_id: str, owner: str
    ) -> None:
        try:
            renewed = await store.leader_renew(
                tenant_id,
                loop_name=LEADER_LOOP,
                scope=_LEADER_SCOPE,
                owner=owner,
                ttl_ms=self._leader_ttl_ms,
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            raise RecoveryLeaderLost("leader renew failed") from exc
        if not renewed.renewed:
            raise RecoveryLeaderLost("recovery leader lost")

    async def _config_fence(self, tenant_id: str) -> None:
        async with self._sessions()() as session:
            async with session.begin():
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
                await self._lock_config_rows(session, tenant_id)

    async def _read_and_seed(
        self,
        store: ModelControlRedisStore,
        tenant_id: str,
        gen: int,
        recovery_id: str,
        owner: str,
    ) -> tuple[_SeedBuilder, int, int, int]:
        builder: _SeedBuilder | None = None
        recovery_ms: int | None = None
        marked = 0
        seeded_total = 0
        batch_count = 0
        async with self._sessions()() as read_session:
            async with read_session.begin():
                await read_session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                )
                result = await self._snapshot_stream(read_session, tenant_id)
                try:
                    batch: list[dict[str, Any]] = []
                    async for raw in result.mappings():
                        row = dict(raw)
                        if builder is None:
                            recovery_ms = _ms(row["recovery_time"])
                            builder = _SeedBuilder(recovery_ms=recovery_ms)
                        if recovery_ms is None:
                            raise ValueError("snapshot recovery time unavailable")
                        batch.append(row)
                        if len(batch) < self._seed_batch_size:
                            continue
                        marked += await self._process_snapshot_batch(
                            tenant_id, batch, builder, recovery_ms
                        )
                        batch.clear()
                        seeds = builder.drain_seeds()
                        if seeds:
                            batch_count += 1
                            await self._seed_batch(
                                store,
                                tenant_id,
                                gen,
                                recovery_id,
                                owner,
                                batch_seq=batch_count,
                                seed_time_ms=recovery_ms,
                                seeds=seeds,
                            )
                            seeded_total += len(seeds)
                    if batch and builder is not None and recovery_ms is not None:
                        marked += await self._process_snapshot_batch(
                            tenant_id, batch, builder, recovery_ms
                        )
                        batch.clear()
                        seeds = builder.drain_seeds()
                        if seeds:
                            batch_count += 1
                            await self._seed_batch(
                                store,
                                tenant_id,
                                gen,
                                recovery_id,
                                owner,
                                batch_seq=batch_count,
                                seed_time_ms=recovery_ms,
                                seeds=seeds,
                            )
                            seeded_total += len(seeds)
                finally:
                    await result.close()
        if builder is None:
            recovery_ms = int(datetime.now(UTC).timestamp() * 1000)
            builder = _SeedBuilder(recovery_ms=recovery_ms)
        return builder, marked, seeded_total, batch_count

    async def _seed_batch(
        self,
        store: ModelControlRedisStore,
        tenant_id: str,
        gen: int,
        recovery_id: str,
        owner: str,
        *,
        batch_seq: int,
        seed_time_ms: int,
        seeds: Sequence[RebuildSeed],
    ) -> None:
        try:
            await store.rebuild_seed(
                tenant_id,
                gen=gen,
                recovery_id=recovery_id,
                owner=owner,
                batch_seq=batch_seq,
                seed_time_ms=seed_time_ms,
                seeds=seeds,
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            raise RecoveryLeaderLost(
                f"rebuild_seed failed: {type(exc).__name__}"
            ) from exc
        await self._require_leader(store, tenant_id, owner)

    async def _process_snapshot_batch(
        self,
        tenant_id: str,
        rows: Sequence[dict[str, Any]],
        builder: _SeedBuilder,
        recovery_ms: int,
    ) -> int:
        recovery_dt = _ms_to_dt(recovery_ms)
        expired_ids = [
            _as_uuid(row["id"])
            for row in rows
            if str(row["state"]) == "ACTIVE"
            and row["lease_until"] <= recovery_dt
        ]
        updated: set[uuid.UUID] = set()
        fresh_map: dict[uuid.UUID, dict[str, Any]] = {}
        if expired_ids:
            updated, fresh_map = await self._mark_expired_unknown_fresh(
                tenant_id, expired_ids
            )
        marked = 0
        expired_set = set(expired_ids)
        for row in rows:
            attempt_id = _as_uuid(row["id"])
            if attempt_id not in expired_set:
                builder.add_row(row, state=str(row["state"]))
                continue
            if attempt_id in updated:
                marked += 1
                builder.add_row(row, state="UNKNOWN")
                continue
            fresh = fresh_map.get(attempt_id)
            if fresh is None:
                continue
            state_value = str(fresh["state"])
            if state_value == "ACTIVE" and fresh["lease_until"] <= recovery_dt:
                state_value = "UNKNOWN"
            builder.add_row(fresh, state=state_value)
        return marked

    async def _mark_expired_unknown_fresh(
        self, tenant_id: str, attempt_ids: Sequence[uuid.UUID]
    ) -> tuple[set[uuid.UUID], dict[uuid.UUID, dict[str, Any]]]:
        fresh_map: dict[uuid.UUID, dict[str, Any]] = {}
        async with self._sessions()() as session:
            async with session.begin():
                stmt = (
                    sa.update(ModelCallEvidence)
                    .where(
                        ModelCallEvidence.tenant_id == tenant_id,
                        ModelCallEvidence.state == "ACTIVE",
                        ModelCallEvidence.id.in_(list(attempt_ids)),
                        ModelCallEvidence.is_deleted.is_(False),
                    )
                    .values(state="UNKNOWN", update_time=sa.func.statement_timestamp())
                    .returning(ModelCallEvidence.id)
                )
                updated = {_as_uuid(item) for item in await session.scalars(stmt)}
                missing = [
                    attempt_id for attempt_id in attempt_ids if attempt_id not in updated
                ]
                if missing:
                    fresh = await self._read_rows_by_ids(session, tenant_id, missing)
                    fresh_map = {_as_uuid(row["id"]): row for row in fresh}
            return updated, fresh_map

    async def _lock_config_rows(self, session: AsyncSession, tenant_id: str) -> None:
        for table in _TENANT_LOCK_TABLES:
            statement = sa.text(
                f"SELECT id FROM control.{table}"
                " WHERE tenant_id = :tenant_id ORDER BY id FOR UPDATE"
            )
            await session.execute(statement, {"tenant_id": tenant_id})

    async def _snapshot_stream(
        self, session: AsyncSession, tenant_id: str
    ) -> Any:
        ts = sa.func.statement_timestamp().label("recovery_time")
        open_stmt = sa.select(*_MODEL_COLUMNS, ts).where(
            ModelCallEvidence.tenant_id == tenant_id,
            ModelCallEvidence.state.in_(["ACTIVE", "UNKNOWN"]),
            ModelCallEvidence.is_deleted.is_(False),
        )
        settled_stmt = sa.select(*_MODEL_COLUMNS, ts).where(
            ModelCallEvidence.tenant_id == tenant_id,
            ModelCallEvidence.state == "SETTLED",
            ModelCallEvidence.retention_until.is_not(None),
            ModelCallEvidence.retention_until > sa.func.statement_timestamp(),
            ModelCallEvidence.is_deleted.is_(False),
        )
        return await session.stream(open_stmt.union_all(settled_stmt))

    async def _read_rows_by_ids(
        self, session: AsyncSession, tenant_id: str, attempt_ids: Sequence[uuid.UUID]
    ) -> list[dict[str, Any]]:
        ts = sa.func.statement_timestamp().label("recovery_time")
        stmt = sa.select(*_MODEL_COLUMNS, ts).where(
            ModelCallEvidence.tenant_id == tenant_id,
            ModelCallEvidence.id.in_(list(attempt_ids)),
            ModelCallEvidence.is_deleted.is_(False),
        )
        result = await session.execute(stmt)
        return [dict(row) for row in result.mappings()]

async def recover_tenant(
    session_factory_provider: SessionFactoryProvider,
    tenant_id: str,
    *,
    redis_store: ModelControlRedisStore | None = None,
    force: bool = True,
) -> RecoverySummary:
    return await ModelControlRecovery(
        session_factory_provider, redis_store=redis_store
    ).recover_tenant(tenant_id, force=force)


__all__ = [
    "LEADER_LOOP",
    "ModelControlRecovery",
    "RecoveryLeaderLost",
    "RecoverySummary",
    "recover_tenant",
]
