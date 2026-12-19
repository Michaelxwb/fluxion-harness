"""TASK-011: session-aware AuditBatcher, process micro-batching and spool removal (real PG)."""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.audit_batcher import (
    AuditBatcher,
    AuditBatcherClosed,
    AuditEntry,
    AuditWriteError,
    shutdown_process_audit_batchers,
    write_audit_entries_in_session,
)
from muad_agent_runtime.infrastructure.audit_writer import RuntimeAuditWriter, ToolCallAuditEntry
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    EgressAudit,
    ModelInvocationAudit,
    ToolCallAudit,
)

pytestmark = pytest.mark.integration


def _tenant() -> str:
    return f"audit-batch-{uuid.uuid4()}"


def _writer(tenant: str, session_factory=get_session_factory) -> RuntimeAuditWriter:
    return RuntimeAuditWriter(
        tenant_id=tenant,
        run_id=uuid.uuid4(),
        task_id=None,
        conversation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        session_factory=session_factory,
    )


def _tool_entry(call_id: str, **changes: object) -> ToolCallAuditEntry:
    values: dict[str, object] = {
        "tool_call_id": call_id,
        "tool_name": "execute",
        "tool_kind": "SKILL",
        "prepared_args_hash": "sha256:" + "0" * 64,
        "args_preview_json": {"api_key": "secret-canary"},
        "status": "OK",
        "start_time": datetime.now(UTC),
        "end_time": datetime.now(UTC),
    }
    values.update(changes)
    return ToolCallAuditEntry(**values)


def _model_entry(tenant: str, entry_id: uuid.UUID | None = None, **changes: object) -> AuditEntry:
    row_id = entry_id or uuid.uuid4()
    values: dict[str, object] = {
        "id": row_id,
        "tenant_id": tenant,
        "run_id": uuid.uuid4(),
        "provider": "probe",
        "model": "gpt-test",
        "attempt": 1,
        "status": "SUCCEEDED",
    }
    values.update(changes)
    return AuditEntry(
        table="model_invocation_audit",
        entry_id=row_id,
        values={key: value for key, value in values.items() if key != "id"},
        conflict_elements=("id",),
    )


async def _count(model: type[sa.orm.DeclarativeBase], tenant: str) -> int:
    async with get_session_factory()() as session:
        return int(
            await session.scalar(
                sa.select(sa.func.count()).select_from(model).where(model.tenant_id == tenant)
            )
            or 0
        )


async def test_session_aware_tool_batch_uses_caller_transaction() -> None:
    tenant = _tenant()
    writer = _writer(tenant)
    entries = [_tool_entry("call-1"), _tool_entry("call-2")]
    async with get_session_factory()() as session:
        async with session.begin():
            outcomes = await writer.record_tool_calls(entries, session=session)
            assert [outcome.inserted for outcome in outcomes] == [True, True]
            assert session.in_transaction() is True
            pending = await session.scalar(
                sa.select(sa.func.count()).select_from(ToolCallAudit).where(
                    ToolCallAudit.tenant_id == tenant
                )
            )
            assert pending == 2
        # another connection must not see uncommitted rows; we only commit on exit here
    assert await _count(ToolCallAudit, tenant) == 2
    async with get_session_factory()() as session:
        async with session.begin():
            outcomes = await writer.record_tool_calls(
                [_tool_entry("call-3")], session=session
            )
            assert outcomes[0].inserted is True
            await session.rollback()
    assert await _count(ToolCallAudit, tenant) == 2
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ToolCallAudit).where(ToolCallAudit.tenant_id == tenant)
        )
        assert row is not None
        assert "secret-canary" not in str(row.args_preview_json)


async def test_batch_failure_falls_back_and_isolates_bad_row() -> None:
    tenant = _tenant()
    good = _model_entry(tenant, provider="ok")
    bad = _model_entry(tenant, provider=None)
    async with get_session_factory()() as session:
        async with session.begin():
            outcomes = await write_audit_entries_in_session(session, [good, bad])
    by_id = {outcome.entry_id: outcome for outcome in outcomes}
    assert by_id[good.entry_id].error is None and by_id[good.entry_id].inserted is True
    assert by_id[bad.entry_id].error is not None
    assert await _count(ModelInvocationAudit, tenant) == 1


async def test_process_batcher_rejects_after_shutdown_and_drains_pending() -> None:
    tenant = _tenant()
    batcher = AuditBatcher(get_session_factory, "model_invocation_audit")
    entries = [_model_entry(tenant) for _ in range(5)]
    outcomes = await asyncio.gather(*(batcher.submit(entry) for entry in entries))
    assert all(outcome.inserted for outcome in outcomes)
    assert await _count(ModelInvocationAudit, tenant) == 5
    await batcher.shutdown()
    with pytest.raises(AuditBatcherClosed):
        await batcher.submit(_model_entry(tenant))
    with pytest.raises(AuditBatcherClosed):
        await batcher.submit(_model_entry(tenant))


async def test_process_batcher_bad_row_does_not_block_healthy_row() -> None:
    tenant = _tenant()
    batcher = AuditBatcher(get_session_factory, "model_invocation_audit", max_batch=2)
    good = _model_entry(tenant)
    bad = _model_entry(tenant, provider=None)
    results = await asyncio.gather(
        batcher.submit(good), batcher.submit(bad), return_exceptions=True
    )
    assert not isinstance(results[0], Exception) and results[0].inserted is True
    assert isinstance(results[1], AuditWriteError)
    await batcher.shutdown()
    assert await _count(ModelInvocationAudit, tenant) == 1


async def test_idempotent_model_and_egress_writes_reuse_stable_id_and_remove_spool() -> None:
    tenant = _tenant()
    writer = _writer(tenant)
    audit_id = uuid.uuid4()
    await writer.record_model_invocation(
        provider="probe",
        model="gpt-test",
        attempt=1,
        retry_reason=None,
        input_tokens=1,
        output_tokens=1,
        latency_ms=2,
        status="SUCCEEDED",
        audit_id=audit_id,
    )
    await writer.record_model_invocation(
        provider="probe",
        model="gpt-test",
        attempt=1,
        retry_reason=None,
        input_tokens=1,
        output_tokens=1,
        latency_ms=2,
        status="SUCCEEDED",
        audit_id=audit_id,
    )
    assert await _count(ModelInvocationAudit, tenant) == 1
    await writer.record_egress(
        target_type="HTTP",
        target="https://example.test",
        policy_decision="ALLOW",
        attempt_id="attempt-1",
        phase="completed",
    )
    await writer.record_egress(
        target_type="HTTP",
        target="https://example.test",
        policy_decision="ALLOW",
        attempt_id="attempt-1",
        phase="completed",
    )
    assert await _count(EgressAudit, tenant) == 1
    await writer.aclose()
    assert importlib.util.find_spec("muad_agent_runtime.application.egress_spool") is None
    await shutdown_process_audit_batchers()


class _BrokenFactory:
    def __call__(self) -> object:
        raise ConnectionError("db down")


async def test_egress_failure_is_explicit_without_spool_fallback() -> None:
    writer = _writer(_tenant(), session_factory=_BrokenFactory())  # type: ignore[arg-type]
    with pytest.raises(AuditWriteError):
        await writer.record_egress(
            target_type="HTTP",
            target="https://example.test",
            policy_decision="ALLOW",
        )


async def test_session_aware_model_audit_does_not_touch_process_batcher() -> None:
    tenant = _tenant()
    writer = _writer(tenant)
    audit_id = uuid.uuid4()
    async with get_session_factory()() as session:
        async with session.begin():
            await writer.record_model_invocation(
                provider="probe",
                model="gpt-test",
                attempt=1,
                retry_reason=None,
                input_tokens=None,
                output_tokens=None,
                latency_ms=None,
                status="SUCCEEDED",
                audit_id=audit_id,
                session=session,
            )
            assert session.in_transaction() is True
            await session.rollback()
    assert await _count(ModelInvocationAudit, tenant) == 0
    await writer.aclose()
