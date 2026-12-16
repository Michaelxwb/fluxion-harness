"""TASK-005: PG model_call_evidence store — insert/replay/unknown/retention (real PG)."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_call_evidence import (
    EvidenceFinalization,
    EvidenceNotFound,
    EvidenceRecord,
    EvidenceRejected,
    ModelCallEvidenceStore,
    compute_retention_until,
)
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_contracts.model_control import ModelControlRetention
from muad_contracts.model_pool import ModelTokenUsage, RemoteCompletionProof

pytestmark = pytest.mark.integration
TENANT = f"evidence-{uuid.uuid4()}"
RETENTION = ModelControlRetention(tombstone_min_retention_ms=60_000, settlement_grace_ms=5_000)


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _record(**changes: object) -> EvidenceRecord:
    now = _now()
    values: dict[str, object] = {
        "tenant_id": TENANT,
        "call_attempt_id": uuid.uuid4(),
        "reservation_id": uuid.uuid4(),
        "owner_type": "RUN",
        "owner_id": uuid.uuid4(),
        "task_actor_user_id": None,
        "model_id": uuid.uuid4(),
        "deployment_id": uuid.uuid4(),
        "credential_id": uuid.uuid4(),
        "credential_revision": 1,
        "key_resource_id": uuid.uuid4(),
        "quota_group_id": None,
        "workload": "INTERACTIVE",
        "lease_owner": "runtime-a",
        "epoch": 1,
        "reserved_tokens": 128,
        "issued_at": now,
        "lease_until": now + timedelta(minutes=1),
        "deadline_at": now + timedelta(minutes=10),
    }
    values.update(changes)
    return EvidenceRecord(**values)


def _finalization(record: EvidenceRecord, **changes: object) -> EvidenceFinalization:
    values: dict[str, object] = {
        "tenant_id": record.tenant_id,
        "call_attempt_id": record.call_attempt_id,
        "owner_type": record.owner_type,
        "owner_id": record.owner_id,
        "task_actor_user_id": record.task_actor_user_id,
        "lease_owner": record.lease_owner,
        "epoch": record.epoch,
        "outcome": "SUCCEEDED",
        "usage": ModelTokenUsage(input_tokens=10, output_tokens=2),
        "completion_proof": RemoteCompletionProof(
            kind="PROVIDER_CONFIRMED", reference="req-1", completed_at=_now()
        ),
    }
    values.update(changes)
    return EvidenceFinalization(**values)


async def _insert(record: EvidenceRecord) -> EvidenceRecord:
    store = ModelCallEvidenceStore(retention=RETENTION)
    async with get_session_factory()() as session:
        async with session.begin():
            return await store.insert(session, record)


async def _fetch(attempt_id: uuid.UUID) -> ModelCallEvidence | None:
    async with get_session_factory()() as session:
        return await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == attempt_id)
        )


async def test_insert_and_read_round_trip_uses_attempt_pk() -> None:
    record = _record()
    stored = await _insert(record)
    assert stored == record
    store = ModelCallEvidenceStore(retention=RETENTION)
    async with get_session_factory()() as session:
        loaded = await store.get(session, tenant_id=TENANT, call_attempt_id=record.call_attempt_id)
        batch = await store.get_batch(
            session, tenant_id=TENANT, call_attempt_ids=[record.call_attempt_id]
        )
    assert loaded == record
    assert batch[record.call_attempt_id] == record
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(
                ModelCallEvidence.id == record.call_attempt_id,
                ModelCallEvidence.tenant_id == TENANT,
            )
        )
        assert row is not None


async def test_insert_task_requires_actor_and_background() -> None:
    execution, actor = uuid.uuid4(), uuid.uuid4()
    task = _record(
        owner_type="TASK", owner_id=execution, task_actor_user_id=actor, workload="BACKGROUND"
    )
    await _insert(task)
    with pytest.raises(EvidenceRejected) as exc:
        await _insert(_record(owner_type="TASK", owner_id=uuid.uuid4(), workload="BACKGROUND"))
    assert exc.value.reason == "EVIDENCE_INVALID"
    with pytest.raises(EvidenceRejected):
        await _insert(
            _record(owner_type="TASK", owner_id=uuid.uuid4(), task_actor_user_id=actor)
        )
    with pytest.raises(EvidenceRejected):
        await _insert(_record(task_actor_user_id=actor))


async def test_insert_rejects_expired_deadline_and_bad_interval() -> None:
    now = _now()
    past = now - timedelta(minutes=10)
    with pytest.raises(EvidenceRejected) as exc:
        await _insert(
            _record(
                issued_at=past,
                lease_until=past + timedelta(minutes=1),
                deadline_at=past + timedelta(minutes=2),
            )
        )
    assert exc.value.reason == "EVIDENCE_DEADLINE_EXPIRED"
    with pytest.raises(EvidenceRejected) as exc:
        await _insert(
            _record(
                issued_at=now,
                lease_until=now + timedelta(minutes=2),
                deadline_at=now + timedelta(minutes=1),
            )
        )
    assert exc.value.reason == "EVIDENCE_INVALID"


async def test_insert_replay_is_idempotent_but_never_extends_deadline() -> None:
    record = _record()
    await _insert(record)
    replayed = await _insert(record)
    assert replayed == record
    changed = replace(record, deadline_at=record.deadline_at + timedelta(minutes=1))
    with pytest.raises(EvidenceRejected) as exc:
        await _insert(changed)
    assert exc.value.reason == "EVIDENCE_DEADLINE_CHANGED"
    wrong_owner = replace(record, owner_id=uuid.uuid4())
    with pytest.raises(EvidenceRejected) as exc:
        await _insert(wrong_owner)
    assert exc.value.reason == "EVIDENCE_IDENTITY_MISMATCH"


async def test_mark_unknown_is_batch_conditional_and_idempotent() -> None:
    store = ModelCallEvidenceStore(retention=RETENTION)
    first, second = _record(), _record()
    await _insert(first)
    await _insert(second)
    now = _now()
    async with get_session_factory()() as session:
        async with session.begin():
            changed = await store.mark_unknown(
                session, tenant_id=TENANT, attempt_ids=[first.call_attempt_id, second.call_attempt_id]
            )
    assert set(changed) == {first.call_attempt_id, second.call_attempt_id}
    async with get_session_factory()() as session:
        async with session.begin():
            again = await store.mark_unknown(
                session, tenant_id=TENANT, attempt_ids=[first.call_attempt_id, second.call_attempt_id]
            )
    assert again == []
    async with get_session_factory()() as session:
        rows = (await session.scalars(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.tenant_id == TENANT)
        )).all()
        assert {row.state for row in rows} == {"UNKNOWN"}
        assert all(row.update_time >= now for row in rows)


async def test_list_expired_settled_and_retention_formula() -> None:
    store = ModelCallEvidenceStore(retention=RETENTION)
    record = _record(deadline_at=_now() + timedelta(minutes=10))
    await _insert(record)
    async with get_session_factory()() as session:
        async with session.begin():
            result = await store.finalize(session, _finalization(record))
    assert result.state == "SETTLED"
    assert result.retention_until == compute_retention_until(
        settled_at=result.settled_at, deadline_at=record.deadline_at, retention=RETENTION
    )
    assert result.retention_until == record.deadline_at + timedelta(milliseconds=5_000)
    async with get_session_factory()() as session:
        async with session.begin():
            due = await store.list_expired_settled(
                session, tenant_id=TENANT, cutoff=result.retention_until
            )
    assert due == [record.call_attempt_id]


async def test_finalize_not_sent_requires_trusted_and_blocks_unknown_public() -> None:
    store = ModelCallEvidenceStore(retention=RETENTION)
    public = _record()
    internal = _record()
    await _insert(public)
    await _insert(internal)
    async with get_session_factory()() as session:
        async with session.begin():
            await store.mark_unknown(
                session, tenant_id=TENANT, attempt_ids=[public.call_attempt_id, internal.call_attempt_id]
            )
    async with get_session_factory()() as session:
        async with session.begin():
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(
                    session,
                    _finalization(
                        public, outcome="NOT_SENT", usage=None, completion_proof=None,
                        trusted_not_sent=True,
                    ),
                )
            assert exc.value.reason == "EVIDENCE_NOT_SENT_REJECTED"
            proof = RemoteCompletionProof(
                kind="PROVIDER_CONFIRMED", reference="late-1", completed_at=_now()
            )
            result = await store.finalize(session, _finalization(public, completion_proof=proof, usage=None))
            assert result.outcome == "SUCCEEDED" and result.idempotent is False
            internal_result = await store.finalize(
                session,
                _finalization(
                    internal, outcome="NOT_SENT", usage=None, completion_proof=None,
                    trusted_not_sent=True, internal_reconcile=True,
                ),
            )
            assert internal_result.outcome == "NOT_SENT"
    assert (await _fetch(public.call_attempt_id)).state == "SETTLED"
    assert (await _fetch(internal.call_attempt_id)).outcome == "NOT_SENT"


async def test_finalize_idempotent_conflict_and_completion_proof_rules() -> None:
    store = ModelCallEvidenceStore(retention=RETENTION)
    record = _record()
    await _insert(record)
    async with get_session_factory()() as session:
        async with session.begin():
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(session, _finalization(record, completion_proof=None))
            assert exc.value.reason == "EVIDENCE_COMPLETION_REQUIRED"
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(
                    session,
                    _finalization(
                        record, outcome="NOT_SENT", usage=None, completion_proof=None,
                        trusted_not_sent=False,
                    ),
                )
            assert exc.value.reason == "EVIDENCE_NOT_SENT_REJECTED"
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(
                    session,
                    _finalization(
                        record, outcome="NOT_SENT", usage=ModelTokenUsage(input_tokens=1, output_tokens=0),
                        completion_proof=None, trusted_not_sent=True,
                    ),
                )
            assert exc.value.reason == "EVIDENCE_INVALID"
            first = await store.finalize(session, _finalization(record))
            assert first.idempotent is False
    async with get_session_factory()() as session:
        async with session.begin():
            replay = await store.finalize(session, _finalization(record))
            assert replay.idempotent is True and replay.outcome == "SUCCEEDED"
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(
                    session,
                    _finalization(record, outcome="FAILED"),
                )
            assert exc.value.reason == "EVIDENCE_CONFLICT"
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(
                    session,
                    _finalization(record, usage=ModelTokenUsage(input_tokens=99, output_tokens=1)),
                )
            assert exc.value.reason == "EVIDENCE_CONFLICT"
    row = await _fetch(record.call_attempt_id)
    assert row is not None and row.state == "SETTLED"
    assert row.input_tokens == 10 and row.output_tokens == 2


async def test_finalize_failed_requires_proof_and_allows_unknown_monotonic() -> None:
    store = ModelCallEvidenceStore(retention=RETENTION)
    record = _record()
    await _insert(record)
    async with get_session_factory()() as session:
        async with session.begin():
            await store.mark_unknown(
                session, tenant_id=TENANT, attempt_ids=[record.call_attempt_id]
            )
    proof = RemoteCompletionProof(
        kind="SERVER_HARD_TIMEOUT", reference="timeout-1", completed_at=_now()
    )
    async with get_session_factory()() as session:
        async with session.begin():
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(
                    session, _finalization(record, outcome="FAILED", completion_proof=None)
                )
            assert exc.value.reason == "EVIDENCE_COMPLETION_REQUIRED"
            result = await store.finalize(
                session,
                _finalization(record, outcome="FAILED", completion_proof=proof, usage=None),
            )
    assert result.outcome == "FAILED" and result.usage is None


async def test_finalize_missing_evidence_and_identity_mismatches_do_not_modify() -> None:
    store = ModelCallEvidenceStore(retention=RETENTION)
    record = _record()
    await _insert(record)
    async with get_session_factory()() as session:
        async with session.begin():
            with pytest.raises(EvidenceNotFound):
                await store.finalize(session, _finalization(_record()))
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(session, _finalization(record, lease_owner="runtime-b"))
            assert exc.value.reason == "EVIDENCE_OWNER_MISMATCH"
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(session, _finalization(record, epoch=2))
            assert exc.value.reason == "EVIDENCE_EPOCH_MISMATCH"
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(session, _finalization(record, owner_id=uuid.uuid4()))
            assert exc.value.reason == "EVIDENCE_OWNER_MISMATCH"
    row = await _fetch(record.call_attempt_id)
    assert row is not None and row.state == "ACTIVE" and row.outcome is None


async def test_finalize_task_actor_mismatch_and_active_not_sent() -> None:
    store = ModelCallEvidenceStore(retention=RETENTION)
    execution, actor = uuid.uuid4(), uuid.uuid4()
    task = _record(
        owner_type="TASK", owner_id=execution, task_actor_user_id=actor, workload="BACKGROUND"
    )
    await _insert(task)
    async with get_session_factory()() as session:
        async with session.begin():
            with pytest.raises(EvidenceRejected) as exc:
                await store.finalize(
                    session,
                    _finalization(task, task_actor_user_id=uuid.uuid4()),
                )
            assert exc.value.reason == "EVIDENCE_ACTOR_MISMATCH"
    row = await _fetch(task.call_attempt_id)
    assert row is not None and row.state == "ACTIVE"

    active = _record()
    await _insert(active)
    async with get_session_factory()() as session:
        async with session.begin():
            result = await store.finalize(
                session,
                _finalization(
                    active, outcome="NOT_SENT", usage=None, completion_proof=None,
                    trusted_not_sent=True,
                ),
            )
    assert result.outcome == "NOT_SENT" and result.usage is None

async def test_insert_rejects_replay_when_evidence_is_unknown() -> None:
    record = _record()
    await _insert(record)
    store = ModelCallEvidenceStore(retention=RETENTION)
    async with get_session_factory()() as session:
        async with session.begin():
            await store.mark_unknown(
                session, tenant_id=TENANT, attempt_ids=[record.call_attempt_id]
            )
    with pytest.raises(EvidenceRejected) as exc:
        await _insert(record)
    assert exc.value.reason == "EVIDENCE_STATE_CONFLICT"
