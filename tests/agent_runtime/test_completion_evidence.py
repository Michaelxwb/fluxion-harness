"""TASK-005: CompletionEvidenceWriter session-aware transaction ownership (real PG)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.model_completion_evidence import (
    CompletionEvidenceWriter,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_call_evidence import (
    EvidenceFinalization,
    EvidenceRecord,
    EvidenceRejected,
    ModelCallEvidenceStore,
)
from muad_agent_runtime.infrastructure.models.runtime import (
    ModelCallEvidence,
    ModelInvocationAudit,
)
from muad_contracts.model_control import ModelControlRetention
from muad_contracts.model_pool import ModelTokenUsage, RemoteCompletionProof

pytestmark = pytest.mark.integration
TENANT = f"completion-{uuid.uuid4()}"
RETENTION = ModelControlRetention(tombstone_min_retention_ms=60_000, settlement_grace_ms=5_000)


def _record() -> EvidenceRecord:
    now = datetime.now(UTC).replace(microsecond=0)
    return EvidenceRecord(
        tenant_id=TENANT,
        call_attempt_id=uuid.uuid4(),
        reservation_id=uuid.uuid4(),
        owner_type="RUN",
        owner_id=uuid.uuid4(),
        task_actor_user_id=None,
        model_id=uuid.uuid4(),
        deployment_id=uuid.uuid4(),
        credential_id=uuid.uuid4(),
        credential_revision=1,
        key_resource_id=uuid.uuid4(),
        quota_group_id=None,
        workload="INTERACTIVE",
        lease_owner="runtime-a",
        epoch=1,
        reserved_tokens=128,
        issued_at=now,
        lease_until=now + timedelta(minutes=1),
        deadline_at=now + timedelta(minutes=10),
    )


def _request(record: EvidenceRecord, **changes: object) -> EvidenceFinalization:
    values: dict[str, object] = {
        "tenant_id": record.tenant_id,
        "call_attempt_id": record.call_attempt_id,
        "owner_type": record.owner_type,
        "owner_id": record.owner_id,
        "task_actor_user_id": record.task_actor_user_id,
        "lease_owner": record.lease_owner,
        "epoch": record.epoch,
        "outcome": "SUCCEEDED",
        "usage": ModelTokenUsage(input_tokens=12, output_tokens=3),
        "completion_proof": RemoteCompletionProof(
            kind="PROVIDER_CONFIRMED", reference="resp-1", completed_at=datetime.now(UTC)
        ),
    }
    values.update(changes)
    return EvidenceFinalization(**values)


async def _insert(record: EvidenceRecord) -> None:
    store = ModelCallEvidenceStore(retention=RETENTION)
    async with get_session_factory()() as session:
        async with session.begin():
            await store.insert(session, record)


async def _audit(session: object, record: EvidenceRecord, marker: str) -> None:
    session.add(
        ModelInvocationAudit(
            id=uuid.uuid4(),
            tenant_id=TENANT,
            run_id=uuid.uuid4(),
            provider="probe",
            model="gpt-test",
            attempt=1,
            status=marker,
        )
    )
    await session.flush()


async def _audit_count() -> int:
    async with get_session_factory()() as session:
        return int(
            await session.scalar(
                sa.select(sa.func.count()).select_from(ModelInvocationAudit).where(
                    ModelInvocationAudit.tenant_id == TENANT
                )
            )
            or 0
        )


async def test_writer_commits_evidence_and_audit_in_one_short_transaction() -> None:
    record = _record()
    await _insert(record)
    store = ModelCallEvidenceStore(retention=RETENTION)
    writer = CompletionEvidenceWriter(store, session_factory=get_session_factory)

    async def audit(session):
        await _audit(session, record, "COMMITTED")

    result = await writer.finalize(_request(record), audit=audit)
    assert result.committed is True
    assert result.outcome == "SUCCEEDED"
    assert result.usage == ModelTokenUsage(input_tokens=12, output_tokens=3)
    async with get_session_factory()() as session:
        row = await session.get(ModelCallEvidence, record.call_attempt_id)
        assert row is not None and row.state == "SETTLED" and row.outcome == "SUCCEEDED"
    assert await _audit_count() == 1


async def test_writer_rolls_back_evidence_when_audit_fails() -> None:
    record = _record()
    await _insert(record)
    store = ModelCallEvidenceStore(retention=RETENTION)
    writer = CompletionEvidenceWriter(store, session_factory=get_session_factory)

    async def audit(session):
        await _audit(session, record, "SHOULD_ROLLBACK")
        raise RuntimeError("audit failed")

    with pytest.raises(RuntimeError, match="audit failed"):
        await writer.finalize(_request(record), audit=audit)
    async with get_session_factory()() as session:
        row = await session.get(ModelCallEvidence, record.call_attempt_id)
        assert row is not None and row.state == "ACTIVE" and row.outcome is None
    assert await _audit_count() == 0


async def test_writer_uses_caller_session_without_committing_or_nesting() -> None:
    record = _record()
    await _insert(record)
    store = ModelCallEvidenceStore(retention=RETENTION)
    writer = CompletionEvidenceWriter(store, session_factory=get_session_factory)
    seen_sessions: list[object] = []

    async def audit(session):
        seen_sessions.append(session)
        await _audit(session, record, "CALLER")

    async with get_session_factory()() as session:
        async with session.begin():
            result = await writer.finalize(_request(record), session=session, audit=audit)
            assert result.committed is False
            assert seen_sessions == [session]
            assert session.in_transaction() is True
            visible = await session.get(ModelCallEvidence, record.call_attempt_id)
            assert visible is not None and visible.state == "SETTLED"
    async with get_session_factory()() as session:
        row = await session.get(ModelCallEvidence, record.call_attempt_id)
        assert row is not None and row.state == "SETTLED"
    assert await _audit_count() == 1


async def test_writer_caller_rollback_keeps_evidence_open() -> None:
    record = _record()
    await _insert(record)
    store = ModelCallEvidenceStore(retention=RETENTION)
    writer = CompletionEvidenceWriter(store, session_factory=get_session_factory)

    async def audit(session):
        await _audit(session, record, "ROLLBACK")
        raise RuntimeError("caller abort")

    with pytest.raises(RuntimeError, match="caller abort"):
        async with get_session_factory()() as session:
            async with session.begin():
                await writer.finalize(_request(record), session=session, audit=audit)
    async with get_session_factory()() as session:
        row = await session.get(ModelCallEvidence, record.call_attempt_id)
        assert row is not None and row.state == "ACTIVE"
    assert await _audit_count() == 0


async def test_writer_rejects_conflicting_settlement_and_keeps_pg_unchanged() -> None:
    record = _record()
    await _insert(record)
    store = ModelCallEvidenceStore(retention=RETENTION)
    writer = CompletionEvidenceWriter(store, session_factory=get_session_factory)
    first = await writer.finalize(_request(record))
    assert first.committed is True
    with pytest.raises(EvidenceRejected) as exc:
        await writer.finalize(_request(record, outcome="FAILED"))
    assert exc.value.reason == "EVIDENCE_CONFLICT"
    async with get_session_factory()() as session:
        row = await session.get(ModelCallEvidence, record.call_attempt_id)
        assert row is not None and row.state == "SETTLED" and row.outcome == "SUCCEEDED"


async def test_concurrent_settlement_has_one_winner_and_idempotent_or_conflict() -> None:
    record = _record()
    await _insert(record)
    store = ModelCallEvidenceStore(retention=RETENTION)
    writer = CompletionEvidenceWriter(store, session_factory=get_session_factory)

    async def settle(outcome: str, tokens: int):
        request = _request(
            record,
            outcome=outcome,
            usage=ModelTokenUsage(input_tokens=tokens, output_tokens=0),
            completion_proof=RemoteCompletionProof(
                kind="PROVIDER_CONFIRMED", reference="concurrent", completed_at=datetime.now(UTC)
            ),
        )
        return await writer.finalize(request)

    results = await asyncio.gather(
        settle("SUCCEEDED", 10),
        settle("SUCCEEDED", 10),
        settle("FAILED", 20),
        return_exceptions=True,
    )
    successes = [item for item in results if not isinstance(item, Exception)]
    errors = [item for item in results if isinstance(item, Exception)]
    assert len(successes) + len(errors) == 3
    assert all(isinstance(item, EvidenceRejected) for item in errors)
    assert any(item.committed for item in successes)
    async with get_session_factory()() as session:
        row = await session.get(ModelCallEvidence, record.call_attempt_id)
        assert row is not None and row.state == "SETTLED"
        assert row.outcome in {"SUCCEEDED", "FAILED"}
