"""TASK-008: SWEEP reconciliation, rotation, cleanup order and PG-first UNKNOWN."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.model_capacity_service import (
    ModelCapacityService,
    default_model_control_store,
)
from muad_agent_runtime.application.model_control_sweep import ModelControlSweep
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_control_store import ModelControlUnavailable
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_contracts.model_control import (
    cap_key_resource_key,
    lease_key,
    settled_index_key,
    unknown_index_key,
)
from muad_contracts.model_pool import (
    ModelCapacityReservationRequest,
    ProbeCallOwner,
)
from sqlalchemy import event, text

from agent_runtime.model_control_support import (
    MemberSeed,
    expire_redis_lease,
    future,
    ready_control,
    redis_client,
    seed_member,
    seed_model,
)

pytestmark = pytest.mark.integration


async def _seed(*, key_max: int = 2) -> tuple[str, MemberSeed]:
    tenant_id = f"sweep-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    seed = await seed_member(tenant_id, model_id, max_inflight=key_max)
    await ready_control(tenant_id)
    return tenant_id, seed


def _request(seed: MemberSeed, *, tokens: int = 100) -> ModelCapacityReservationRequest:
    return ModelCapacityReservationRequest(
        call_attempt_id=uuid.uuid4(),
        model_id=seed.model_id,
        deployment_id=seed.deployment_id,
        credential_id=seed.credential_id,
        credential_revision=1,
        key_resource_id=seed.key_resource_id,
        quota_group_id=seed.quota_group_id,
        owner=ProbeCallOwner(probe_id=uuid.uuid4()),
        workload="INTERACTIVE",
        deadline_at=future(300),
        reserved_tokens=tokens,
    )


async def _evidence(attempt_id: uuid.UUID) -> ModelCallEvidence | None:
    async with get_session_factory()() as session:
        return await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == attempt_id)
        )


async def _make_pg_settled(
    attempt_id: uuid.UUID,
    *,
    outcome: str,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    retention_delta: timedelta = timedelta(minutes=5),
) -> None:
    now = datetime.now(UTC)
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE runtime.model_call_evidence SET state='SETTLED', outcome=:outcome,"
                " input_tokens=:inp, output_tokens=:out, settled_at=:same,"
                " retention_until=:ret WHERE id=:id"
            ),
            {
                "id": attempt_id,
                "outcome": outcome,
                "inp": input_tokens,
                "out": output_tokens,
                "same": now,
                "ret": now + retention_delta,
            },
        )
        await session.commit()


async def test_sweep_expired_active_marks_unknown_pg_first_and_is_idempotent() -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    await expire_redis_lease(tenant_id, reservation.call_attempt_id)
    sweep = ModelControlSweep(get_session_factory)
    report = await sweep.sweep_tenant(tenant_id)
    assert report.expired_active == 1
    assert report.pg_marked_unknown == 1
    assert report.recovery_triggered is False
    row = await _evidence(reservation.call_attempt_id)
    assert row is not None and row.state == "UNKNOWN"
    store = default_model_control_store()
    fields = await store.get_lease_fields(tenant_id, reservation.call_attempt_id)
    assert fields is not None and fields["state"] == "UNKNOWN"
    fields_cap = await store.get_lease_fields(tenant_id, reservation.call_attempt_id)
    assert fields_cap is not None
    client = await redis_client()
    try:
        cap = await client.hgetall(cap_key_resource_key(tenant_id, seed.key_resource_id))
        assert int(cap["inflight"]) == 1
        assert await client.zscore(unknown_index_key(tenant_id), str(reservation.call_attempt_id)) is not None
    finally:
        await client.aclose()

    updated_after_first = row.update_time
    second = await sweep.sweep_tenant(tenant_id)
    assert second.expired_active == 0
    assert second.unknown_checked == 1
    assert second.pg_marked_unknown == 0, "existing UNKNOWN is not rewritten"
    row_after = await _evidence(reservation.call_attempt_id)
    assert row_after is not None and row_after.state == "UNKNOWN"
    assert row_after.update_time == updated_after_first


async def test_sweep_reconciles_terminal_evidence_for_active_and_unknown() -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    active_terminal = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    await expire_redis_lease(tenant_id, active_terminal.call_attempt_id)
    await _make_pg_settled(
        active_terminal.call_attempt_id, outcome="SUCCEEDED", input_tokens=10, output_tokens=20
    )
    sweep = ModelControlSweep(get_session_factory)
    first = await sweep.sweep_tenant(tenant_id)
    assert first.terminal_reconciled == 1 and first.released == 1
    store = default_model_control_store()
    fields = await store.get_lease_fields(tenant_id, active_terminal.call_attempt_id)
    assert fields is not None and fields["state"] == "SETTLED"
    client = await redis_client()
    try:
        cap = await client.hgetall(cap_key_resource_key(tenant_id, seed.key_resource_id))
        assert (int(cap["inflight"]), int(cap["req"]), int(cap["tokens"])) == (0, 1, 30)
    finally:
        await client.aclose()

    unknown_terminal = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=80)
    )
    await service.mark_unknown(
        tenant_id=tenant_id,
        call_attempt_id=unknown_terminal.call_attempt_id,
        epoch=unknown_terminal.epoch,
        lease_owner="rt-1",
        routing=unknown_terminal.routing,
    )
    await _make_pg_settled(unknown_terminal.call_attempt_id, outcome="NOT_SENT")
    second = await sweep.sweep_tenant(tenant_id)
    assert second.unknown_checked == 1
    assert second.terminal_reconciled == 1 and second.released == 1
    fields = await store.get_lease_fields(tenant_id, unknown_terminal.call_attempt_id)
    assert fields is not None and fields["state"] == "SETTLED"
    assert fields.get("outcome") == "NOT_SENT"
    client = await redis_client()
    try:
        cap = await client.hgetall(cap_key_resource_key(tenant_id, seed.key_resource_id))
        assert int(cap["inflight"]) == 0
    finally:
        await client.aclose()


async def test_sweep_idle_has_no_pg_query_and_unknown_rotation_is_bounded() -> None:
    tenant_id, seed = await _seed(key_max=3)
    service = ModelCapacityService(get_session_factory)
    sweep = ModelControlSweep(get_session_factory)
    statements: list[str] = []
    bind = get_session_factory()().bind.sync_engine if False else None
    async with get_session_factory()() as session:
        bind = session.bind.sync_engine

    def capture(_conn, _cursor, statement, *args):
        del args
        statements.append(statement)

    event.listen(bind, "before_cursor_execute", capture)
    try:
        idle = await sweep.sweep_tenant(tenant_id)
    finally:
        event.remove(bind, "before_cursor_execute", capture)
    assert idle.evidence_queried is False
    assert not any("model_call_evidence" in item for item in statements), statements

    attempts = []
    for _ in range(3):
        reservation = await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
        )
        await service.mark_unknown(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            epoch=reservation.epoch,
            lease_owner="rt-1",
            routing=reservation.routing,
        )
        attempts.append(reservation.call_attempt_id)
    visited: set[uuid.UUID] = set()
    for _ in range(4):
        report = await sweep.sweep_tenant(tenant_id, limit=1)
        visited.update(report.unknown_ids_checked)
    assert visited == set(attempts), (visited, attempts)
    assert bind is not None


async def test_sweep_cleanup_deletes_evidence_after_tombstone_cleanup_and_guards_live_lease() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    sweep = ModelControlSweep(get_session_factory)
    first = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=50)
    )
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=first.call_attempt_id,
        epoch=first.epoch,
        lease_owner="rt-1",
        routing=first.routing,
    )
    past = datetime.now(UTC) - timedelta(hours=1)
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE runtime.model_call_evidence SET settled_at=:past, retention_until=:past"
                " WHERE id=:id"
            ),
            {"past": past, "id": first.call_attempt_id},
        )
        await session.commit()
    client = await redis_client()
    try:
        await client.hset(
            lease_key(tenant_id, first.call_attempt_id),
            "retention_until_ms",
            str(int(past.timestamp() * 1000)),
        )
        await client.zadd(
            settled_index_key(tenant_id),
            {str(first.call_attempt_id): int(past.timestamp() * 1000)},
        )
    finally:
        await client.aclose()
    report = await sweep.sweep_tenant(tenant_id)
    assert report.cleaned_tombstones == 1
    assert report.evidence_deleted == 1
    assert await _evidence(first.call_attempt_id) is None

    # Live Redis lease blocks PG evidence cleanup even if PG retention passed.
    live = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=60)
    )
    await _make_pg_settled(
        live.call_attempt_id, outcome="SUCCEEDED", retention_delta=timedelta(hours=-1)
    )
    expired = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=10)
    )
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=expired.call_attempt_id,
        epoch=expired.epoch,
        lease_owner="rt-1",
        routing=expired.routing,
    )
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE runtime.model_call_evidence SET settled_at=:past, retention_until=:past"
                " WHERE id=:id"
            ),
            {"past": past, "id": expired.call_attempt_id},
        )
        await session.commit()
    client = await redis_client()
    try:
        await client.hset(
            lease_key(tenant_id, expired.call_attempt_id),
            "retention_until_ms",
            str(int(past.timestamp() * 1000)),
        )
        await client.zadd(
            settled_index_key(tenant_id),
            {str(expired.call_attempt_id): int(past.timestamp() * 1000)},
        )
    finally:
        await client.aclose()
    blocked = await sweep.sweep_tenant(tenant_id)
    assert await _evidence(live.call_attempt_id) is not None, "ACTIVE Redis lease must block cleanup"
    assert await _evidence(expired.call_attempt_id) is None
    assert blocked.evidence_deleted == 1


async def test_sweep_cleanup_skips_on_redis_unavailable(monkeypatch) -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner="rt-1",
        routing=reservation.routing,
    )
    past = datetime.now(UTC) - timedelta(hours=1)
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE runtime.model_call_evidence SET settled_at=:past, retention_until=:past"
                " WHERE id=:id"
            ),
            {"past": past, "id": reservation.call_attempt_id},
        )
        await session.commit()
    store = default_model_control_store()

    async def unavailable(*args, **kwargs):
        raise ModelControlUnavailable("injected")

    monkeypatch.setattr(store, "get_lease_fields_batch", unavailable)
    report = await ModelControlSweep(get_session_factory).sweep_tenant(tenant_id)
    assert report.failure is not None or report.evidence_deleted == 0
    assert await _evidence(reservation.call_attempt_id) is not None
