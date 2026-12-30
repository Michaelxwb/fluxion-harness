"""精简模型调用执行证据仓库：PG `runtime.model_call_evidence`（TASK-005）。

证据行是自动重建与完成前置校验的持久事实，不承担实时容量控制；所有写入都在调用方事务内
完成（本模块不 commit），证据终态与模型审计/完成事实由 `CompletionEvidenceWriter` 统一提交。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from muad_contracts.model_control import (
    ADMIN_SETTLE_AUTHORIZE_ACTION,
    ADMIN_SETTLE_RESOURCE_TYPE,
    ModelControlRetention,
)
from muad_contracts.model_pool import ModelTokenUsage, RemoteCompletionProof
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .db_clock import database_now
from .models.runtime import ModelCallEvidence

EVIDENCE_STATES = frozenset({"ACTIVE", "UNKNOWN", "SETTLED"})
EVIDENCE_OUTCOMES = frozenset({"NOT_SENT", "SUCCEEDED", "FAILED", "ADMIN_SETTLED"})
OWNER_TYPES = frozenset({"RUN", "MEMORY_JOB", "PROBE", "TASK"})
WORKLOADS = frozenset({"INTERACTIVE", "BACKGROUND", "PROBE"})

REASON_INVALID = "EVIDENCE_INVALID"
REASON_NOT_FOUND = "EVIDENCE_NOT_FOUND"
REASON_DEADLINE_EXPIRED = "EVIDENCE_DEADLINE_EXPIRED"
REASON_IDENTITY_MISMATCH = "EVIDENCE_IDENTITY_MISMATCH"
REASON_OWNER_MISMATCH = "EVIDENCE_OWNER_MISMATCH"
REASON_ACTOR_MISMATCH = "EVIDENCE_ACTOR_MISMATCH"
REASON_EPOCH_MISMATCH = "EVIDENCE_EPOCH_MISMATCH"
REASON_DEADLINE_CHANGED = "EVIDENCE_DEADLINE_CHANGED"
REASON_COMPLETION_REQUIRED = "EVIDENCE_COMPLETION_REQUIRED"
REASON_NOT_SENT_REJECTED = "EVIDENCE_NOT_SENT_REJECTED"
REASON_STATE_CONFLICT = "EVIDENCE_STATE_CONFLICT"
REASON_CONFLICT = "EVIDENCE_CONFLICT"
REASON_REPLAY_PENDING = "EVIDENCE_REPLAY_PENDING"


class EvidenceError(RuntimeError):
    """模型调用证据拒绝/缺失的基类；调用方必须显式处理，不静默吞掉。"""


class EvidenceRejected(EvidenceError):
    def __init__(self, reason: str, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message or reason)


class EvidenceNotFound(EvidenceRejected):
    def __init__(self) -> None:
        super().__init__(REASON_NOT_FOUND)


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    tenant_id: str
    call_attempt_id: UUID
    reservation_id: UUID
    owner_type: str
    owner_id: UUID
    task_actor_user_id: UUID | None
    model_id: UUID
    deployment_id: UUID
    credential_id: UUID
    credential_revision: int
    key_resource_id: UUID
    quota_group_id: UUID | None
    workload: str
    lease_owner: str
    epoch: int
    reserved_tokens: int
    issued_at: datetime
    lease_until: datetime
    deadline_at: datetime
    state: str = "ACTIVE"
    outcome: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    settled_at: datetime | None = None
    retention_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class EvidenceFinalization:
    """完成结算输入：身份/栅栏/结果/证据形状；由 store 做 PG 条件校验。"""

    tenant_id: str
    call_attempt_id: UUID
    owner_type: str
    owner_id: UUID
    lease_owner: str
    epoch: int
    outcome: str
    task_actor_user_id: UUID | None = None
    usage: ModelTokenUsage | None = None
    completion_proof: RemoteCompletionProof | None = None
    trusted_not_sent: bool = False
    internal_reconcile: bool = False


@dataclass(frozen=True, slots=True)
class EvidenceResult:
    tenant_id: str
    call_attempt_id: UUID
    state: str
    outcome: str
    usage: ModelTokenUsage | None
    settled_at: datetime
    retention_until: datetime
    idempotent: bool


@dataclass(frozen=True, slots=True)
class AdminEvidenceSettlement:
    """受信管理结算的 PG 结果：保留已提交终态与是否幂等。"""

    record: EvidenceRecord
    idempotent: bool


def compute_retention_until(
    *, settled_at: datetime, deadline_at: datetime, retention: ModelControlRetention
) -> datetime:
    if not isinstance(retention, ModelControlRetention):
        raise TypeError("retention must be ModelControlRetention")
    if settled_at.tzinfo is None or deadline_at.tzinfo is None:
        raise EvidenceRejected(REASON_INVALID, "settled_at/deadline_at must be timezone-aware")
    retention_ms = retention.retention_until_ms(
        settled_at_ms=_epoch_ms(settled_at), deadline_ms=_epoch_ms(deadline_at)
    )
    return datetime.fromtimestamp(retention_ms / 1000.0, tz=UTC)


def _epoch_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _is_aware(value: Any) -> bool:
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def _is_uuid(value: Any) -> bool:
    return isinstance(value, UUID)


def _validate_insert_record(record: EvidenceRecord) -> None:
    if not isinstance(record, EvidenceRecord):
        raise EvidenceRejected(REASON_INVALID, "record must be EvidenceRecord")
    if not isinstance(record.tenant_id, str) or not record.tenant_id.strip():
        raise EvidenceRejected(REASON_INVALID, "tenant_id required")
    for name in ("call_attempt_id", "reservation_id", "owner_id", "model_id", "deployment_id",
                 "credential_id", "key_resource_id"):
        if not _is_uuid(getattr(record, name)):
            raise EvidenceRejected(REASON_INVALID, f"{name} must be UUID")
    if record.quota_group_id is not None and not _is_uuid(record.quota_group_id):
        raise EvidenceRejected(REASON_INVALID, "quota_group_id must be UUID or None")
    if record.task_actor_user_id is not None and not _is_uuid(record.task_actor_user_id):
        raise EvidenceRejected(REASON_INVALID, "task_actor_user_id must be UUID or None")
    if record.owner_type not in OWNER_TYPES:
        raise EvidenceRejected(REASON_INVALID, "invalid owner_type")
    if (record.owner_type == "TASK") != (record.task_actor_user_id is not None):
        raise EvidenceRejected(REASON_INVALID, "task_actor_user_id must match TASK owner")
    if record.workload not in WORKLOADS:
        raise EvidenceRejected(REASON_INVALID, "invalid workload")
    if record.owner_type == "TASK" and record.workload != "BACKGROUND":
        raise EvidenceRejected(REASON_INVALID, "TASK workload must be BACKGROUND")
    if not isinstance(record.lease_owner, str) or not record.lease_owner.strip():
        raise EvidenceRejected(REASON_INVALID, "lease_owner required")
    for name in ("credential_revision", "epoch", "reserved_tokens"):
        value = getattr(record, name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise EvidenceRejected(REASON_INVALID, f"{name} must be non-negative integer")
    if record.credential_revision < 1 or record.epoch < 1:
        raise EvidenceRejected(REASON_INVALID, "credential_revision/epoch must be >= 1")
    for name in ("issued_at", "lease_until", "deadline_at"):
        if not _is_aware(getattr(record, name)):
            raise EvidenceRejected(REASON_INVALID, f"{name} must be timezone-aware")
    if not record.issued_at < record.lease_until <= record.deadline_at:
        raise EvidenceRejected(REASON_INVALID, "issued_at < lease_until <= deadline_at required")
    if record.state != "ACTIVE" or record.outcome is not None or record.input_tokens is not None:
        raise EvidenceRejected(REASON_INVALID, "new evidence must be ACTIVE without outcome/usage")
    if (
        record.output_tokens is not None
        or record.settled_at is not None
        or record.retention_until is not None
    ):
        raise EvidenceRejected(REASON_INVALID, "new evidence must not carry settled fields")


def _validate_replay(existing: EvidenceRecord, incoming: EvidenceRecord) -> None:
    if existing.tenant_id != incoming.tenant_id:
        raise EvidenceRejected(REASON_IDENTITY_MISMATCH, "attempt belongs to another tenant")
    immutable = (
        "reservation_id", "owner_type", "owner_id", "task_actor_user_id", "model_id",
        "deployment_id", "credential_id", "credential_revision", "key_resource_id",
        "quota_group_id", "workload", "lease_owner", "epoch", "reserved_tokens",
        "issued_at",
    )
    if any(getattr(existing, name) != getattr(incoming, name) for name in immutable):
        raise EvidenceRejected(REASON_IDENTITY_MISMATCH, "attempt identity is frozen")
    if existing.deadline_at != incoming.deadline_at:
        raise EvidenceRejected(REASON_DEADLINE_CHANGED, "attempt deadline cannot be changed")
    if existing.state != "ACTIVE":
        raise EvidenceRejected(
            REASON_STATE_CONFLICT, f"attempt state {existing.state} cannot be replayed"
        )


def _row_to_record(row: ModelCallEvidence) -> EvidenceRecord:
    return EvidenceRecord(
        tenant_id=row.tenant_id,
        call_attempt_id=row.id,
        reservation_id=row.reservation_id,
        owner_type=row.owner_type,
        owner_id=row.owner_id,
        task_actor_user_id=row.task_actor_user_id,
        model_id=row.model_id,
        deployment_id=row.deployment_id,
        credential_id=row.credential_id,
        credential_revision=row.credential_revision,
        key_resource_id=row.key_resource_id,
        quota_group_id=row.quota_group_id,
        workload=row.workload,
        lease_owner=row.lease_owner,
        epoch=row.epoch,
        reserved_tokens=row.reserved_tokens,
        issued_at=row.issued_at,
        lease_until=row.lease_until,
        deadline_at=row.deadline_at,
        state=row.state,
        outcome=row.outcome,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        settled_at=row.settled_at,
        retention_until=row.retention_until,
    )


def _usage_of_request(request: EvidenceFinalization) -> ModelTokenUsage | None:
    usage = request.usage
    if usage is not None and not isinstance(usage, ModelTokenUsage):
        raise EvidenceRejected(REASON_INVALID, "usage must be ModelTokenUsage or None")
    return usage


def _validate_finalization(request: EvidenceFinalization) -> None:
    if not isinstance(request, EvidenceFinalization):
        raise EvidenceRejected(REASON_INVALID, "request must be EvidenceFinalization")
    if not isinstance(request.tenant_id, str) or not request.tenant_id.strip():
        raise EvidenceRejected(REASON_INVALID, "tenant_id required")
    if not _is_uuid(request.call_attempt_id) or not _is_uuid(request.owner_id):
        raise EvidenceRejected(REASON_INVALID, "call_attempt_id/owner_id must be UUID")
    if request.owner_type not in OWNER_TYPES or request.owner_type == "TASK":
        if request.owner_type != "TASK" or request.task_actor_user_id is None:
            raise EvidenceRejected(REASON_INVALID, "invalid owner/task actor")
    elif request.task_actor_user_id is not None:
        raise EvidenceRejected(REASON_INVALID, "task actor only valid for TASK")
    if not isinstance(request.lease_owner, str) or not request.lease_owner.strip():
        raise EvidenceRejected(REASON_INVALID, "lease_owner required")
    if not isinstance(request.epoch, int) or isinstance(request.epoch, bool) or request.epoch < 1:
        raise EvidenceRejected(REASON_INVALID, "epoch must be >= 1")
    if request.outcome not in {"SUCCEEDED", "FAILED", "NOT_SENT"}:
        raise EvidenceRejected(REASON_INVALID, "outcome must be terminal settlement outcome")
    if request.trusted_not_sent and request.outcome != "NOT_SENT":
        raise EvidenceRejected(REASON_INVALID, "trusted_not_sent only valid for NOT_SENT")
    _usage_of_request(request)
    if request.completion_proof is not None and not isinstance(
        request.completion_proof, RemoteCompletionProof
    ):
        raise EvidenceRejected(
            REASON_INVALID, "completion_proof must be RemoteCompletionProof"
        )


def _identity_check(row: ModelCallEvidence, request: EvidenceFinalization) -> None:
    if (
        row.owner_type != request.owner_type
        or row.owner_id != request.owner_id
        or row.lease_owner != request.lease_owner
    ):
        raise EvidenceRejected(REASON_OWNER_MISMATCH, "owner/lease_owner mismatch")
    if row.task_actor_user_id != request.task_actor_user_id:
        raise EvidenceRejected(REASON_ACTOR_MISMATCH, "task actor mismatch")
    if row.epoch != request.epoch:
        raise EvidenceRejected(REASON_EPOCH_MISMATCH, "epoch mismatch")


def _validate_settlement_request_shape(request: EvidenceFinalization) -> None:
    usage = _usage_of_request(request)
    if request.outcome == "NOT_SENT":
        if usage is not None or request.completion_proof is not None:
            raise EvidenceRejected(REASON_INVALID, "NOT_SENT must not carry usage/proof")
        if not request.trusted_not_sent:
            raise EvidenceRejected(REASON_NOT_SENT_REJECTED, "NOT_SENT requires trusted proof")
    elif request.completion_proof is None:
        raise EvidenceRejected(REASON_COMPLETION_REQUIRED, "terminal outcome requires completion proof")


def _settlement_shape(row: ModelCallEvidence, request: EvidenceFinalization) -> None:
    _validate_settlement_request_shape(request)
    if (
        request.outcome == "NOT_SENT"
        and row.state == "UNKNOWN"
        and not request.internal_reconcile
    ):
        raise EvidenceRejected(REASON_NOT_SENT_REJECTED, "public API rejects UNKNOWN+NOT_SENT")


def _usage_tuple(usage: ModelTokenUsage | None) -> tuple[int, int] | None:
    return None if usage is None else (usage.input_tokens, usage.output_tokens)


def _usage_from_row(row: ModelCallEvidence) -> ModelTokenUsage | None:
    if row.input_tokens is None and row.output_tokens is None:
        return None
    return ModelTokenUsage(
        input_tokens=int(row.input_tokens or 0),
        output_tokens=int(row.output_tokens or 0),
    )


def _validate_admin_settlement(
    *,
    tenant_id: str,
    call_attempt_id: UUID,
    outcome: str,
    usage: ModelTokenUsage | None,
    authorized_at: datetime,
) -> None:
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise EvidenceRejected(REASON_INVALID, "tenant_id required")
    if not _is_uuid(call_attempt_id):
        raise EvidenceRejected(REASON_INVALID, "call_attempt_id must be UUID")
    if outcome not in {"SUCCEEDED", "FAILED", "NOT_SENT", "ADMIN_SETTLED"}:
        raise EvidenceRejected(REASON_INVALID, "invalid admin settlement outcome")
    if usage is not None and not isinstance(usage, ModelTokenUsage):
        raise EvidenceRejected(REASON_INVALID, "usage must be ModelTokenUsage or None")
    if outcome == "NOT_SENT" and usage is not None:
        raise EvidenceRejected(REASON_INVALID, "NOT_SENT must not carry usage")
    if not _is_aware(authorized_at):
        raise EvidenceRejected(REASON_INVALID, "authorized_at must be timezone-aware")


def _idempotent_result(row: ModelCallEvidence, request: EvidenceFinalization) -> EvidenceResult:
    existing_usage = (
        None
        if row.input_tokens is None
        else ModelTokenUsage(input_tokens=row.input_tokens, output_tokens=row.output_tokens or 0)
    )
    if row.outcome != request.outcome or _usage_tuple(existing_usage) != _usage_tuple(request.usage):
        raise EvidenceRejected(REASON_CONFLICT, "settlement conflicts with persisted terminal evidence")
    if row.settled_at is None or row.retention_until is None:
        raise EvidenceRejected(REASON_CONFLICT, "settled evidence missing terminal fields")
    return EvidenceResult(
        tenant_id=row.tenant_id,
        call_attempt_id=row.id,
        state=row.state,
        outcome=row.outcome,
        usage=existing_usage,
        settled_at=row.settled_at,
        retention_until=row.retention_until,
        idempotent=True,
    )


def _insert_values(record: EvidenceRecord) -> dict[str, Any]:
    return {
        "id": record.call_attempt_id,
        "tenant_id": record.tenant_id,
        "reservation_id": record.reservation_id,
        "owner_type": record.owner_type,
        "owner_id": record.owner_id,
        "task_actor_user_id": record.task_actor_user_id,
        "model_id": record.model_id,
        "deployment_id": record.deployment_id,
        "credential_id": record.credential_id,
        "credential_revision": record.credential_revision,
        "key_resource_id": record.key_resource_id,
        "quota_group_id": record.quota_group_id,
        "workload": record.workload,
        "lease_owner": record.lease_owner,
        "epoch": record.epoch,
        "reserved_tokens": record.reserved_tokens,
        "issued_at": record.issued_at,
        "lease_until": record.lease_until,
        "deadline_at": record.deadline_at,
        "state": "ACTIVE",
    }


class ModelCallEvidenceStore:
    """PG 证据读写；所有方法使用传入 session，绝不自行 commit。"""

    def __init__(self, *, retention: ModelControlRetention) -> None:
        if not isinstance(retention, ModelControlRetention):
            raise TypeError("retention must be ModelControlRetention")
        self._retention = retention

    async def insert(self, session: AsyncSession, record: EvidenceRecord) -> EvidenceRecord:
        _validate_insert_record(record)
        table = ModelCallEvidence.__table__
        values = _insert_values(record)
        select_values = [
            sa.literal(values[name], type_=table.c[name].type).label(name)
            for name in values
        ]
        row_select = sa.select(*select_values).where(
            sa.literal(record.deadline_at, type_=sa.DateTime(timezone=True))
            > sa.func.statement_timestamp()
        )
        statement = (
            pg_insert(ModelCallEvidence)
            .from_select(list(values), row_select)
            .on_conflict_do_nothing(index_elements=[ModelCallEvidence.id])
            .returning(ModelCallEvidence.id)
        )
        inserted = (await session.execute(statement)).scalar_one_or_none()
        if inserted is not None:
            return record
        now = await database_now(session)
        if record.deadline_at <= now:
            raise EvidenceRejected(REASON_DEADLINE_EXPIRED, "deadline already elapsed")
        existing = await session.scalar(
            sa.select(ModelCallEvidence)
            .where(ModelCallEvidence.id == record.call_attempt_id)
            .with_for_update()
        )
        if existing is None:
            raise EvidenceRejected(REASON_STATE_CONFLICT, "evidence insert raced without a row")
        _validate_replay(_row_to_record(existing), record)
        return _row_to_record(existing)

    async def replay_existing(self, session: AsyncSession, record: EvidenceRecord) -> EvidenceRecord:
        """REUSED 预占只核对已提交证据：不补建首条行；未提交暂不可用，终态拒绝。"""
        _validate_insert_record(record)
        existing = await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == record.call_attempt_id)
        )
        if existing is None:
            raise EvidenceRejected(REASON_REPLAY_PENDING, "evidence not yet committed")
        existing_record = _row_to_record(existing)
        _validate_replay(existing_record, record)
        return existing_record

    async def get(
        self, session: AsyncSession, *, tenant_id: str, call_attempt_id: UUID
    ) -> EvidenceRecord | None:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(
                ModelCallEvidence.tenant_id == tenant_id,
                ModelCallEvidence.id == call_attempt_id,
                ModelCallEvidence.is_deleted.is_(False),
            )
        )
        return None if row is None else _row_to_record(row)

    async def get_batch(
        self, session: AsyncSession, *, tenant_id: str, call_attempt_ids: Sequence[UUID]
    ) -> dict[UUID, EvidenceRecord]:
        ids = list(call_attempt_ids)
        if not ids:
            return {}
        if any(not _is_uuid(item) for item in ids):
            raise EvidenceRejected(REASON_INVALID, "call_attempt_ids must be UUIDs")
        # Administrative NOT_SENT can release capacity but cannot authorize another send.
        audit = sa.table(
            "config_audit_log", sa.column("tenant_id"), sa.column("resource_type"),
            sa.column("resource_id"), sa.column("action"), schema="control",
        )
        row = ModelCallEvidence
        managed = sa.select(1).select_from(audit).where(
            audit.c.tenant_id == row.tenant_id, audit.c.resource_id == row.id,
            audit.c.resource_type == ADMIN_SETTLE_RESOURCE_TYPE,
            audit.c.action == ADMIN_SETTLE_AUTHORIZE_ACTION,
        ).exists()
        rows = await session.scalars(sa.select(row).where(
            row.tenant_id == tenant_id, row.id.in_(ids), row.is_deleted.is_(False),
            sa.or_(
                sa.and_(row.state != "SETTLED", row.outcome.is_(None)),
                sa.and_(row.state == "SETTLED", row.outcome != "ADMIN_SETTLED",
                        row.retention_until > sa.func.statement_timestamp(), ~managed),
            ),
        ))
        return {item.id: _row_to_record(item) for item in rows}

    async def finalize(self, session: AsyncSession, request: EvidenceFinalization) -> EvidenceResult:
        _validate_finalization(request)
        _validate_settlement_request_shape(request)
        now_expr = sa.func.statement_timestamp()
        min_interval = sa.text(
            "make_interval(secs => :min_retention_sec)"
        ).bindparams(
            min_retention_sec=self._retention.tombstone_min_retention_ms / 1000.0
        )
        grace_interval = sa.text(
            "make_interval(secs => :settlement_grace_sec)"
        ).bindparams(
            settlement_grace_sec=self._retention.settlement_grace_ms / 1000.0
        )
        retention_expr = sa.func.greatest(
            now_expr + min_interval,
            ModelCallEvidence.deadline_at + grace_interval,
        )
        usage = _usage_of_request(request)
        conditions = [
            ModelCallEvidence.id == request.call_attempt_id,
            ModelCallEvidence.tenant_id == request.tenant_id,
            ModelCallEvidence.owner_type == request.owner_type,
            ModelCallEvidence.owner_id == request.owner_id,
            ModelCallEvidence.lease_owner == request.lease_owner,
            ModelCallEvidence.epoch == request.epoch,
            ModelCallEvidence.task_actor_user_id.is_not_distinct_from(
                request.task_actor_user_id
            ),
            ModelCallEvidence.state.in_(["ACTIVE", "UNKNOWN"]),
            ModelCallEvidence.is_deleted.is_(False),
        ]
        if request.outcome == "NOT_SENT" and not request.internal_reconcile:
            conditions.append(ModelCallEvidence.state == "ACTIVE")
        statement = (
            sa.update(ModelCallEvidence)
            .where(*conditions)
            .values(
                state="SETTLED",
                outcome=request.outcome,
                input_tokens=None if usage is None else usage.input_tokens,
                output_tokens=None if usage is None else usage.output_tokens,
                settled_at=now_expr,
                retention_until=retention_expr,
                update_time=now_expr,
            )
            .returning(ModelCallEvidence)
        )
        updated = await session.scalar(statement)
        if updated is not None:
            if updated.settled_at is None or updated.retention_until is None:
                raise EvidenceRejected(REASON_STATE_CONFLICT, "settled evidence missing terminal fields")
            return EvidenceResult(
                tenant_id=updated.tenant_id,
                call_attempt_id=updated.id,
                state=updated.state,
                outcome=updated.outcome or "",
                usage=ModelTokenUsage(
                    input_tokens=int(updated.input_tokens or 0),
                    output_tokens=int(updated.output_tokens or 0),
                )
                if updated.input_tokens is not None or updated.output_tokens is not None
                else None,
                settled_at=updated.settled_at,
                retention_until=updated.retention_until,
                idempotent=False,
            )
        return await self._classify_finalize_miss(session, request)

    async def _classify_finalize_miss(
        self, session: AsyncSession, request: EvidenceFinalization
    ) -> EvidenceResult:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(
                ModelCallEvidence.id == request.call_attempt_id
            )
        )
        if row is None:
            raise EvidenceNotFound()
        if row.tenant_id != request.tenant_id:
            raise EvidenceRejected(REASON_IDENTITY_MISMATCH, "tenant mismatch")
        _identity_check(row, request)
        if row.state == "SETTLED":
            return _idempotent_result(row, request)
        if row.state not in {"ACTIVE", "UNKNOWN"}:
            raise EvidenceRejected(REASON_STATE_CONFLICT, "evidence state is not open")
        _settlement_shape(row, request)
        raise EvidenceRejected(REASON_STATE_CONFLICT, "evidence changed concurrently")

    async def settle_admin(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        call_attempt_id: UUID,
        outcome: str,
        usage: ModelTokenUsage | None,
        authorized_at: datetime,
    ) -> AdminEvidenceSettlement:
        """API-30 管理结算：仅 UNKNOWN→SETTLED；同结果幂等，矛盾/越权动作拒绝。"""
        _validate_admin_settlement(
            tenant_id=tenant_id,
            call_attempt_id=call_attempt_id,
            outcome=outcome,
            usage=usage,
            authorized_at=authorized_at,
        )
        row = await self._lock_admin_row(session, tenant_id, call_attempt_id)
        if row.state == "SETTLED":
            return self._idempotent_admin(
                row, outcome=outcome, usage=usage, authorized_at=authorized_at
            )
        if row.state != "UNKNOWN":
            raise EvidenceRejected(
                REASON_STATE_CONFLICT, "admin settlement requires UNKNOWN evidence"
            )
        return await self._settle_admin_unknown(
            session, row, outcome=outcome, usage=usage
        )

    @staticmethod
    async def _lock_admin_row(
        session: AsyncSession, tenant_id: str, call_attempt_id: UUID
    ) -> ModelCallEvidence:
        row = await session.scalar(
            sa.select(ModelCallEvidence)
            .where(
                ModelCallEvidence.id == call_attempt_id,
                ModelCallEvidence.tenant_id == tenant_id,
                ModelCallEvidence.is_deleted.is_(False),
            )
            .with_for_update()
        )
        if row is None:
            raise EvidenceNotFound()
        return row

    async def _settle_admin_unknown(
        self,
        session: AsyncSession,
        row: ModelCallEvidence,
        *,
        outcome: str,
        usage: ModelTokenUsage | None,
    ) -> AdminEvidenceSettlement:
        now = await database_now(session)
        retention_until = compute_retention_until(
            settled_at=now, deadline_at=row.deadline_at, retention=self._retention
        )
        updated = await session.scalar(
            sa.update(ModelCallEvidence)
            .where(
                ModelCallEvidence.id == row.id,
                ModelCallEvidence.tenant_id == row.tenant_id,
                ModelCallEvidence.state == "UNKNOWN",
                ModelCallEvidence.is_deleted.is_(False),
            )
            .values(
                state="SETTLED",
                outcome=outcome,
                input_tokens=None if usage is None else usage.input_tokens,
                output_tokens=None if usage is None else usage.output_tokens,
                settled_at=now,
                retention_until=retention_until,
                update_time=now,
            )
            .returning(ModelCallEvidence)
        )
        if updated is None:
            raise EvidenceRejected(REASON_STATE_CONFLICT, "evidence changed concurrently")
        return AdminEvidenceSettlement(record=_row_to_record(updated), idempotent=False)

    @staticmethod
    def _idempotent_admin(
        row: ModelCallEvidence,
        *,
        outcome: str,
        usage: ModelTokenUsage | None,
        authorized_at: datetime,
    ) -> AdminEvidenceSettlement:
        existing_usage = _usage_from_row(row)
        if row.outcome != outcome or _usage_tuple(existing_usage) != _usage_tuple(usage):
            raise EvidenceRejected(REASON_CONFLICT, "admin settlement conflicts with terminal evidence")
        if row.settled_at is None or row.retention_until is None:
            raise EvidenceRejected(REASON_CONFLICT, "settled evidence missing terminal fields")
        if row.settled_at < authorized_at:
            raise EvidenceRejected(
                REASON_STATE_CONFLICT, "attempt was settled by another action"
            )
        return AdminEvidenceSettlement(record=_row_to_record(row), idempotent=True)

    async def mark_unknown_checked(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        call_attempt_id: UUID,
        owner_type: str,
        owner_id: UUID,
        task_actor_user_id: UUID | None,
        lease_owner: str,
        epoch: int,
    ) -> EvidenceRecord:
        """按冻结身份条件标记 UNKNOWN；身份不符不改行，已终态保持终态。"""
        row = await session.scalar(
            sa.select(ModelCallEvidence)
            .where(ModelCallEvidence.id == call_attempt_id)
            .with_for_update()
        )
        if row is None:
            raise EvidenceNotFound()
        if row.tenant_id != tenant_id:
            raise EvidenceRejected(REASON_IDENTITY_MISMATCH, "tenant mismatch")
        if row.owner_type != owner_type or row.owner_id != owner_id:
            raise EvidenceRejected(REASON_OWNER_MISMATCH, "owner mismatch")
        if row.task_actor_user_id != task_actor_user_id:
            raise EvidenceRejected(REASON_ACTOR_MISMATCH, "task actor mismatch")
        if row.lease_owner != lease_owner or row.epoch != epoch:
            raise EvidenceRejected(REASON_EPOCH_MISMATCH, "lease owner/epoch mismatch")
        if row.state in {"SETTLED", "UNKNOWN"}:
            return _row_to_record(row)
        if row.state != "ACTIVE":
            raise EvidenceRejected(REASON_STATE_CONFLICT, "evidence state is not open")
        updated = await session.scalar(
            sa.update(ModelCallEvidence)
            .where(
                ModelCallEvidence.id == call_attempt_id,
                ModelCallEvidence.tenant_id == tenant_id,
                ModelCallEvidence.state == "ACTIVE",
                ModelCallEvidence.is_deleted.is_(False),
            )
            .values(state="UNKNOWN", update_time=sa.func.now())
            .returning(ModelCallEvidence)
        )
        if updated is None:
            raise EvidenceRejected(REASON_STATE_CONFLICT, "evidence changed concurrently")
        return _row_to_record(updated)

    async def mark_unknown(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        attempt_ids: Sequence[UUID],
        now: datetime | None = None,
    ) -> list[UUID]:
        ids = list(attempt_ids)
        if not ids:
            return []
        if any(not _is_uuid(item) for item in ids):
            raise EvidenceRejected(REASON_INVALID, "attempt_ids must be UUIDs")
        moment = now if now is not None else await database_now(session)
        if not _is_aware(moment):
            raise EvidenceRejected(REASON_INVALID, "now must be timezone-aware")
        updated = await session.scalars(
            sa.update(ModelCallEvidence)
            .where(
                ModelCallEvidence.tenant_id == tenant_id,
                ModelCallEvidence.id.in_(ids),
                ModelCallEvidence.state == "ACTIVE",
                ModelCallEvidence.is_deleted.is_(False),
            )
            .values(state="UNKNOWN", update_time=moment)
            .returning(ModelCallEvidence.id)
        )
        return list(updated)

    async def list_expired_settled(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        cutoff: datetime,
        limit: int = 100,
    ) -> list[UUID]:
        if not _is_aware(cutoff):
            raise EvidenceRejected(REASON_INVALID, "cutoff must be timezone-aware")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise EvidenceRejected(REASON_INVALID, "limit must be 1..1000")
        rows = await session.scalars(
            sa.select(ModelCallEvidence.id)
            .where(
                ModelCallEvidence.tenant_id == tenant_id,
                ModelCallEvidence.state == "SETTLED",
                ModelCallEvidence.retention_until <= cutoff,
                ModelCallEvidence.is_deleted.is_(False),
            )
            .order_by(ModelCallEvidence.retention_until, ModelCallEvidence.id)
            .limit(limit)
        )
        return list(rows)


__all__ = [
    "EVIDENCE_OUTCOMES",
    "EVIDENCE_STATES",
    "AdminEvidenceSettlement",
    "EvidenceError",
    "EvidenceFinalization",
    "EvidenceNotFound",
    "EvidenceRecord",
    "EvidenceRejected",
    "EvidenceResult",
    "ModelCallEvidenceStore",
    "compute_retention_until",
]
