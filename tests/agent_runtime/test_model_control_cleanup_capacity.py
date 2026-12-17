"""TASK-019: cleanup throughput, retained cap, evidence SQL and recovery fences."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.model_capacity_service import (
    ModelCapacityService,
    default_model_control_store,
)
from muad_agent_runtime.application.model_control_recovery import ModelControlRecovery
from muad_agent_runtime.application.model_control_sweep import ModelControlSweep
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_control_store import (
    ModelControlRedisStore,
    ModelControlRejected,
    ModelControlUnavailable,
    RebuildCapUpdate,
    RebuildSeed,
)
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.model_control import (
    ReservationRouting,
    cap_key_resource_key,
    lease_key,
    meta_key,
    reservation_id_for,
    reservation_key,
    settled_index_key,
    unknown_index_key,
)
from muad_contracts.model_pool import (
    ModelCapacityReservationRequest,
    ProbeCallOwner,
)
from sqlalchemy import event, select, text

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
    tenant_id = f"cleanup-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    seed = await seed_member(tenant_id, model_id, max_inflight=key_max)
    await ready_control(tenant_id)
    return tenant_id, seed


def _request(seed: MemberSeed, *, tokens: int = 64) -> ModelCapacityReservationRequest:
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


async def _set_retention(attempt_id: uuid.UUID, when: datetime) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE runtime.model_call_evidence SET settled_at=:when, retention_until=:when"
                " WHERE id=:id"
            ),
            {"when": when, "id": attempt_id},
        )
        await session.commit()


async def _mark_redis_due(
    tenant_id: str,
    attempt_id: uuid.UUID,
    reservation_id: uuid.UUID,
    when: datetime,
) -> None:
    when_ms = int(when.timestamp() * 1000)
    client = await redis_client()
    try:
        await client.hset(
            lease_key(tenant_id, attempt_id),
            mapping={"retention_until_ms": str(when_ms)},
        )
        await client.zadd(settled_index_key(tenant_id), {str(attempt_id): when_ms})
    finally:
        await client.aclose()


async def _make_due_tombstone(
    service: ModelCapacityService,
    tenant_id: str,
    seed: MemberSeed,
    *,
    tokens: int = 64,
) -> tuple[uuid.UUID, uuid.UUID]:
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=tokens)
    )
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        routing=reservation.routing,
    )
    past = datetime.now(UTC) - timedelta(hours=1)
    await _set_retention(reservation.call_attempt_id, past)
    await _mark_redis_due(
        tenant_id,
        reservation.call_attempt_id,
        reservation.reservation_id,
        past,
    )
    return reservation.call_attempt_id, reservation.reservation_id


async def _start_capture() -> tuple[object, list[str]]:
    async with get_session_factory()() as session:
        engine = session.bind.sync_engine
    statements: list[str] = []

    def capture(_conn, _cursor, statement, *args):
        del args
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    return (engine, capture), statements




async def test_due_tombstones_use_redis_time_and_idle_sweep_skips_pg() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        routing=reservation.routing,
    )
    store = default_model_control_store()
    assert await store.list_due_tombstones(tenant_id, limit=10) == ()
    handle, statements = await _start_capture()
    try:
        report = await ModelControlSweep(get_session_factory).sweep_tenant(tenant_id)
    finally:
        engine, capture = handle
        event.remove(engine, "before_cursor_execute", capture)
    assert report.evidence_queried is False
    assert report.cleaned_tombstones == 0
    assert not any("model_call_evidence" in item.lower() for item in statements)
    fields = await store.get_lease_fields(tenant_id, reservation.call_attempt_id)
    assert fields is not None and fields["state"] == "SETTLED"

    past = datetime.now(UTC) - timedelta(hours=1)
    await _set_retention(reservation.call_attempt_id, past)
    await _mark_redis_due(
        tenant_id,
        reservation.call_attempt_id,
        reservation.reservation_id,
        past,
    )
    due = await store.list_due_tombstones(tenant_id, limit=10)
    assert [attempt_id for attempt_id, _score in due] == [
        reservation.call_attempt_id
    ]
    cleaned = await ModelControlSweep(get_session_factory).sweep_tenant(tenant_id)
    assert cleaned.cleaned_tombstones == 1
    assert cleaned.evidence_deleted == 1
    assert await _evidence(reservation.call_attempt_id) is None
    assert await store.get_lease_fields(tenant_id, reservation.call_attempt_id) is None


async def test_cleanup_pg_first_keeps_tombstone_on_pg_failure(monkeypatch) -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    attempt_id, _reservation_id = await _make_due_tombstone(service, tenant_id, seed)
    sweep = ModelControlSweep(get_session_factory)
    store = default_model_control_store()

    async def fail_delete(self, tenant_id: str, attempt_ids):
        del self, tenant_id, attempt_ids
        raise ModelControlUnavailable("injected_delete_failure")

    with monkeypatch.context() as patch:
        patch.setattr(sweep, "_delete_due_evidence", fail_delete.__get__(sweep))
        report = await sweep.sweep_tenant(tenant_id)
    assert report.failure is not None
    assert report.evidence_deleted == 0
    assert await _evidence(attempt_id) is not None
    fields = await store.get_lease_fields(tenant_id, attempt_id)
    assert fields is not None and fields["state"] == "SETTLED"
    client = await redis_client()
    try:
        score = await client.zscore(settled_index_key(tenant_id), str(attempt_id))
        assert score is not None
    finally:
        await client.aclose()
    retried = await sweep.sweep_tenant(tenant_id)
    assert retried.cleaned_tombstones == 1
    assert retried.evidence_deleted == 1
    assert await _evidence(attempt_id) is None


async def test_cleanup_miss_blocks_future_retention_and_allows_missing_row() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        routing=reservation.routing,
    )
    past = datetime.now(UTC) - timedelta(hours=1)
    await _mark_redis_due(
        tenant_id,
        reservation.call_attempt_id,
        reservation.reservation_id,
        past,
    )
    sweep = ModelControlSweep(get_session_factory)
    blocked = await sweep.sweep_tenant(tenant_id)
    assert blocked.cleaned_tombstones == 0
    assert blocked.evidence_deleted == 0
    assert await _evidence(reservation.call_attempt_id) is not None
    store = default_model_control_store()
    fields = await store.get_lease_fields(tenant_id, reservation.call_attempt_id)
    assert fields is not None and fields["state"] == "SETTLED"

    await _set_retention(reservation.call_attempt_id, past)
    unblocked = await sweep.sweep_tenant(tenant_id)
    assert unblocked.cleaned_tombstones == 1
    assert unblocked.evidence_deleted == 1
    assert await _evidence(reservation.call_attempt_id) is None

    missing_id = uuid.uuid4()
    missing_reservation = reservation_id_for(tenant_id, missing_id)
    past_ms = int(past.timestamp() * 1000)
    client = await redis_client()
    try:
        await client.hset(
            lease_key(tenant_id, missing_id),
            mapping={
                "state": "SETTLED",
                "retention_until_ms": str(past_ms),
                "reservation_id": str(missing_reservation),
            },
        )
        await client.set(reservation_key(tenant_id, missing_reservation), "x")
        await client.zadd(settled_index_key(tenant_id), {str(missing_id): past_ms})
    finally:
        await client.aclose()
    allowed = await sweep.sweep_tenant(tenant_id)
    assert allowed.cleaned_tombstones == 1
    assert allowed.evidence_deleted == 0
    assert await store.get_lease_fields(tenant_id, missing_id) is None
    assert await store.get_routing(tenant_id, missing_reservation) is None


async def test_retained_cap_rejects_backlog_without_extra_rtt_and_allows_reuse(
    monkeypatch,
) -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(
        get_session_factory, max_retained_attempts=1
    )
    request = _request(seed)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=request
    )
    reused = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=request
    )
    assert reused.reused is True
    assert reused.reservation_id == reservation.reservation_id
    initial = await _evidence(reservation.call_attempt_id)
    assert initial is not None
    renewed = await service.renew(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        routing=reservation.routing,
    )
    assert renewed.state == "ACTIVE"
    replay_after_renew = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=request
    )
    assert replay_after_renew.reused is True
    frozen = await _evidence(reservation.call_attempt_id)
    assert frozen is not None and frozen.lease_until == initial.lease_until

    store = default_model_control_store()
    calls: list[str] = []
    original = store._call

    async def counting(name, keys, payload):
        calls.append(name)
        return await original(name, keys, payload)

    monkeypatch.setattr(store, "_call", counting)
    with pytest.raises(AppError) as blocked:
        await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
        )
    assert blocked.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    assert blocked.value.data == {"reason": "CONTROL_BACKLOG"}
    assert calls == ["RESERVE"]
    monkeypatch.undo()
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        routing=reservation.routing,
    )
    with pytest.raises(AppError) as settled_cap:
        await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
        )
    assert settled_cap.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    assert settled_cap.value.data == {"reason": "CONTROL_BACKLOG"}


async def test_expired_active_cannot_reuse_reservation() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    request = _request(seed)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=request
    )
    await expire_redis_lease(tenant_id, reservation.call_attempt_id)
    with pytest.raises(AppError) as lost:
        await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=request
        )
    assert lost.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    rows = 0
    async with get_session_factory()() as session:
        rows = len(
            list(
                await session.scalars(
                    select(ModelCallEvidence).where(
                        ModelCallEvidence.id == reservation.call_attempt_id
                    )
                )
            )
        )
    assert rows == 1
    client = await redis_client()
    try:
        cap = await client.hgetall(
            cap_key_resource_key(tenant_id, seed.key_resource_id)
        )
        assert int(cap["inflight"]) == 1
    finally:
        await client.aclose()


async def test_normal_path_evidence_sql_and_renew_zero_pg() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    handle, statements = await _start_capture()
    try:
        reservation = await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
        )
        evidence_sql = [
            item for item in statements if "model_call_evidence" in item.lower()
        ]
        assert len(evidence_sql) == 1
        assert "insert" in evidence_sql[0].lower()
        statements.clear()
        await service.renew(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            epoch=reservation.epoch,
            lease_owner=reservation.lease_owner,
            routing=reservation.routing,
        )
        assert statements == []
        statements.clear()
        await service.release_unsent(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            epoch=reservation.epoch,
            lease_owner=reservation.lease_owner,
            routing=reservation.routing,
        )
        finalize_sql = [
            item for item in statements if "model_call_evidence" in item.lower()
        ]
        assert len(finalize_sql) == 1
        assert "update" in finalize_sql[0].lower()
    finally:
        engine, capture = handle
        event.remove(engine, "before_cursor_execute", capture)


async def test_recovery_snapshot_uses_single_union_and_separate_unknown_tx() -> None:
    tenant_id, seed = await _seed(key_max=4)
    service = ModelCapacityService(get_session_factory)
    active = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=10)
    )
    expired = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=20)
    )
    past = datetime.now(UTC) - timedelta(seconds=30)
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE runtime.model_call_evidence SET lease_until=:past WHERE id=:id"
            ),
            {"past": past, "id": expired.call_attempt_id},
        )
        await session.commit()
    handle, statements = await _start_capture()
    try:
        summary = await ModelControlRecovery(get_session_factory).recover_tenant(
            tenant_id, force=True
        )
    finally:
        engine, capture = handle
        event.remove(engine, "before_cursor_execute", capture)
    assert summary.recovered is True, summary
    assert summary.expired_active_marked_unknown == 1
    selects = [
        item
        for item in statements
        if "model_call_evidence" in item.lower() and "select" in item.lower()
    ]
    updates = [
        item
        for item in statements
        if "model_call_evidence" in item.lower() and "update" in item.lower()
    ]
    assert len(selects) == 1 and "UNION ALL" in selects[0].upper()
    assert len(updates) == 1 and "SET" in updates[0].upper()
    store = default_model_control_store()
    assert (await store.get_lease_fields(tenant_id, active.call_attempt_id) or {}).get(
        "state"
    ) == "ACTIVE"
    assert (await store.get_lease_fields(tenant_id, expired.call_attempt_id) or {}).get(
        "state"
    ) == "UNKNOWN"
    row = await _evidence(expired.call_attempt_id)
    assert row is not None and row.state == "UNKNOWN"
    client = await redis_client()
    try:
        assert await client.zscore(
            unknown_index_key(tenant_id), str(expired.call_attempt_id)
        ) is not None
        cap = await client.hgetall(
            cap_key_resource_key(tenant_id, seed.key_resource_id)
        )
        assert int(cap["inflight"]) == 2
    finally:
        await client.aclose()


async def test_recovery_without_expired_active_has_no_update_statement() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    handle, statements = await _start_capture()
    try:
        summary = await ModelControlRecovery(get_session_factory).recover_tenant(
            tenant_id, force=True
        )
    finally:
        engine, capture = handle
        event.remove(engine, "before_cursor_execute", capture)
    assert summary.recovered is True, summary
    evidence_sql = [
        item for item in statements if "model_call_evidence" in item.lower()
    ]
    assert len(evidence_sql) == 1
    assert "UNION ALL" in evidence_sql[0].upper()
    assert not any("update" in item.lower() for item in evidence_sql)


async def test_recovery_update_miss_uses_fresh_settled_state(monkeypatch) -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    past = datetime.now(UTC) - timedelta(seconds=30)
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE runtime.model_call_evidence SET lease_until=:past WHERE id=:id"
            ),
            {"past": past, "id": reservation.call_attempt_id},
        )
        await session.commit()
    original = ModelControlRecovery._mark_expired_unknown_fresh

    async def settle_before_update(self, tenant_id: str, attempt_ids):
        async with get_session_factory()() as session:
            await session.execute(
                text(
                    "UPDATE runtime.model_call_evidence SET state='SETTLED',"
                    " outcome='NOT_SENT', settled_at=statement_timestamp(),"
                    " retention_until=statement_timestamp() + interval '10 minutes'"
                    " WHERE id=:id"
                ),
                {"id": reservation.call_attempt_id},
            )
            await session.commit()
        return await original(self, tenant_id, attempt_ids)

    monkeypatch.setattr(
        ModelControlRecovery, "_mark_expired_unknown_fresh", settle_before_update
    )
    summary = await ModelControlRecovery(get_session_factory).recover_tenant(
        tenant_id, force=True
    )
    assert summary.recovered is True, summary
    assert summary.active_seeded == 0
    assert summary.settled_replay_seeded == 1
    assert summary.expired_active_marked_unknown == 0
    store = default_model_control_store()
    fields = await store.get_lease_fields(tenant_id, reservation.call_attempt_id)
    assert fields is not None and fields["state"] == "SETTLED"
    client = await redis_client()
    try:
        assert await client.zscore(
            unknown_index_key(tenant_id), str(reservation.call_attempt_id)
        ) is None
        assert await client.zscore(
            settled_index_key(tenant_id), str(reservation.call_attempt_id)
        ) is not None
    finally:
        await client.aclose()


def _direct_seed(
    tenant_id: str,
    key_resource_id: uuid.UUID,
    attempt_id: uuid.UUID,
    *,
    kind: str,
    now_ms: int,
) -> RebuildSeed:
    reservation_id = reservation_id_for(tenant_id, attempt_id)
    routing = ReservationRouting(
        call_attempt_id=attempt_id,
        reservation_id=reservation_id,
        owner_type="PROBE",
        owner_id=uuid.uuid4(),
        workload="INTERACTIVE",
        model_id=uuid.uuid4(),
        policy_hash="0" * 64,
        deployment_id=uuid.uuid4(),
        credential_id=uuid.uuid4(),
        credential_revision=1,
        key_resource_id=key_resource_id,
        quota_group_id=None,
        task_actor_user_id=None,
        task_execution_id=None,
    )
    lease_fields = {
        "epoch": "1",
        "owner_type": "PROBE",
        "owner_id": str(routing.owner_id),
        "task_actor_user_id": "",
        "workload": "INTERACTIVE",
        "reservation_id": str(reservation_id),
        "deployment_id": str(routing.deployment_id),
        "credential_id": str(routing.credential_id),
        "credential_revision": "1",
        "key_resource_id": str(key_resource_id),
        "quota_group_id": "",
        "reserved_tokens": "100",
        "issued_ms": str(now_ms),
        "lease_until_ms": str(now_ms + 60_000),
        "deadline_ms": str(now_ms + 120_000),
        "lease_owner": "rt-recovery",
    }
    return RebuildSeed(
        kind=kind,
        attempt_id=attempt_id,
        reservation_id=reservation_id,
        routing=routing,
        lease_fields=lease_fields,
        lease_until_ms=now_ms + 60_000,
        deadline_ms=now_ms + 120_000,
    )


async def _cleanup_tenant(tenant_id: str) -> None:
    client = await redis_client()
    try:
        keys = [
            key
            async for key in client.scan_iter(match=f"muad:modelctl:{{{tenant_id}}}:*")
        ]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


async def test_rebuild_lua_leader_fence_idempotent_seeds_caps_and_finish() -> None:
    tenant_id = f"ctor-{uuid.uuid4().hex[:16]}"
    client = await redis_client()
    store = ModelControlRedisStore(client)
    try:
        key_resource_id = uuid.uuid4()
        with pytest.raises(ModelControlRejected):
            await store.rebuild_begin(tenant_id, recovery_id="r0", owner="nobody")
        old_owner = "leader-old"
        assert (
            await store.leader_acquire(
                tenant_id,
                loop_name="model-control-recovery",
                scope="tenant",
                owner=old_owner,
                ttl_ms=30_000,
            )
        ).acquired is True
        state = await store.rebuild_begin(
            tenant_id, recovery_id="r1", owner=old_owner
        )
        await client.hset(cap_key_resource_key(tenant_id, key_resource_id), "x", "1")
        await store.leader_release(
            tenant_id,
            loop_name="model-control-recovery",
            scope="tenant",
            owner=old_owner,
        )
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        seed_a = _direct_seed(
            tenant_id, key_resource_id, uuid.uuid4(), kind="ACTIVE", now_ms=now_ms
        )
        seed_u = _direct_seed(
            tenant_id, key_resource_id, uuid.uuid4(), kind="UNKNOWN", now_ms=now_ms
        )
        with pytest.raises(ModelControlRejected):
            await store.rebuild_seed(
                tenant_id,
                gen=state.gen,
                recovery_id="r1",
                owner=old_owner,
                batch_seq=1,
                seed_time_ms=now_ms,
                seeds=(seed_a,),
            )
        with pytest.raises(ModelControlRejected):
            await store.rebuild_caps(
                tenant_id,
                gen=state.gen,
                recovery_id="r1",
                owner=old_owner,
                updates=(RebuildCapUpdate("KEY", key_resource_id, 1, 1, 100, now_ms),),
            )
        with pytest.raises(ModelControlRejected):
            await store.rebuild_finish(
                tenant_id, gen=state.gen, recovery_id="r1", owner=old_owner
            )
        with pytest.raises(ModelControlRejected):
            await store.clear_control_state_for_rebuild(
                tenant_id, gen=state.gen, recovery_id="r1", owner=old_owner
            )
        assert await client.exists(lease_key(tenant_id, seed_a.attempt_id)) == 0
        assert await client.exists(cap_key_resource_key(tenant_id, key_resource_id)) == 1
        new_owner = "leader-new"
        assert (
            await store.leader_acquire(
                tenant_id,
                loop_name="model-control-recovery",
                scope="tenant",
                owner=new_owner,
                ttl_ms=30_000,
            )
        ).acquired is True
        state = await store.rebuild_begin(
            tenant_id, recovery_id="r1", owner=new_owner
        )
        cleared = await store.clear_control_state_for_rebuild(
            tenant_id, gen=state.gen, recovery_id="r1", owner=new_owner
        )
        assert cleared >= 1
        assert await client.exists(
            cap_key_resource_key(tenant_id, key_resource_id)
        ) == 0
        seed_time_ms = now_ms - 3600_000
        for _ in range(2):
            seeded = await store.rebuild_seed(
                tenant_id,
                gen=state.gen,
                recovery_id="r1",
                owner=new_owner,
                batch_seq=1,
                seed_time_ms=seed_time_ms,
                seeds=(seed_a, seed_u),
            )
            assert seeded.applied == 2
        assert await client.zscore(
            unknown_index_key(tenant_id), str(seed_u.attempt_id)
        ) == float(seed_time_ms)
        with pytest.raises(ModelControlRejected):
            await store.rebuild_finish(
                tenant_id,
                gen=state.gen,
                recovery_id="r1",
                owner=new_owner,
                expected_seeds=2,
                expected_batches=1,
                expected_caps=1,
            )
        updates = (
            RebuildCapUpdate(
                scope="KEY",
                resource_id=key_resource_id,
                inflight=1,
                req=1,
                tokens=100,
                win_start_ms=now_ms,
            ),
        )
        for _ in range(2):
            assert (
                await store.rebuild_caps(
                    tenant_id,
                    gen=state.gen,
                    recovery_id="r1",
                    owner=new_owner,
                    updates=updates,
                )
                == 1
            )
        cap = await client.hgetall(cap_key_resource_key(tenant_id, key_resource_id))
        assert cap["inflight"] == "1"
        assert cap["req"] == "1"
        assert cap["tokens"] == "100"
        finish = await store.rebuild_finish(
            tenant_id,
            gen=state.gen,
            recovery_id="r1",
            owner=new_owner,
            expected_seeds=2,
            expected_batches=1,
            expected_caps=1,
        )
        assert finish.state == "READY"
    finally:
        await _cleanup_tenant(tenant_id)
        await client.aclose()

async def test_cleanup_tick_is_bounded_and_resumes_with_cursor(monkeypatch) -> None:
    tenant_id, _seed_member = await _seed(key_max=1)
    past = datetime.now(UTC) - timedelta(hours=1)
    past_ms = int(past.timestamp() * 1000)
    ids = [uuid.uuid4() for _ in range(129)]
    client = await redis_client()
    try:
        pipe = client.pipeline(transaction=False)
        for attempt_id in ids:
            reservation_id = reservation_id_for(tenant_id, attempt_id)
            pipe.hset(
                lease_key(tenant_id, attempt_id),
                mapping={
                    "state": "SETTLED",
                    "retention_until_ms": str(past_ms),
                    "reservation_id": str(reservation_id),
                },
            )
            pipe.set(reservation_key(tenant_id, reservation_id), "x")
            pipe.zadd(settled_index_key(tenant_id), {str(attempt_id): past_ms})
        await pipe.execute()
    finally:
        await client.aclose()
    monkeypatch.setattr(
        "muad_agent_runtime.application.model_control_sweep._CLEANUP_MAX_BATCHES",
        1,
    )
    sweep = ModelControlSweep(get_session_factory)
    first = await sweep.sweep_tenant(tenant_id)
    assert first.cleaned_tombstones == 128
    assert first.evidence_deleted == 0
    second = await sweep.sweep_tenant(tenant_id)
    assert second.cleaned_tombstones == 1
    store = default_model_control_store()
    client = await redis_client()
    try:
        assert await client.zcard(settled_index_key(tenant_id)) == 0
        for attempt_id in ids[:3]:
            assert await store.get_lease_fields(tenant_id, attempt_id) is None
    finally:
        await client.aclose()

async def test_low_frequency_pg_fallback_cleans_historical_evidence_without_tombstone() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        routing=reservation.routing,
    )
    past = datetime.now(UTC) - timedelta(hours=1)
    await _set_retention(reservation.call_attempt_id, past)
    client = await redis_client()
    try:
        await client.delete(
            lease_key(tenant_id, reservation.call_attempt_id),
            reservation_key(tenant_id, reservation.reservation_id),
            settled_index_key(tenant_id),
        )
    finally:
        await client.aclose()
    sweep = ModelControlSweep(get_session_factory)
    sweep._pg_fallback_at[tenant_id] = 0.0
    report = await sweep.sweep_tenant(tenant_id)
    assert report.evidence_deleted == 1
    assert report.evidence_queried is True
    assert await _evidence(reservation.call_attempt_id) is None
    second = await sweep.sweep_tenant(tenant_id)
    assert second.evidence_deleted == 0
    assert second.evidence_queried is False

async def test_control_needs_recovery_reads_redis_info_dict_run_id() -> None:
    tenant_id, _seed_member = await _seed(key_max=1)
    store = default_model_control_store()
    assert await store.server_run_id(tenant_id)
    assert await store.control_needs_recovery(tenant_id) is False
    client = await redis_client()
    try:
        await client.hset(meta_key(tenant_id), "server_run_id", "different-run")
    finally:
        await client.aclose()
    assert await store.control_needs_recovery(tenant_id) is True

async def test_protected_active_candidate_does_not_starve_deletable_evidence() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    active = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    deletable_id, _reservation_id = await _make_due_tombstone(service, tenant_id, seed)
    past_ms = int((datetime.now(UTC) - timedelta(hours=1)).timestamp() * 1000)
    client = await redis_client()
    try:
        await client.zadd(
            settled_index_key(tenant_id), {str(active.call_attempt_id): past_ms}
        )
    finally:
        await client.aclose()
    report = await ModelControlSweep(get_session_factory).sweep_tenant(tenant_id)
    assert report.cleaned_tombstones == 1
    assert report.evidence_deleted == 1
    assert await _evidence(deletable_id) is None
    assert await _evidence(active.call_attempt_id) is not None
    store = default_model_control_store()
    fields = await store.get_lease_fields(tenant_id, active.call_attempt_id)
    assert fields is not None and fields["state"] == "ACTIVE"

async def test_same_retention_score_large_batch_and_protected_rotation(monkeypatch) -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    protected = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    past = datetime.now(UTC) - timedelta(hours=1)
    past_ms = int(past.timestamp() * 1000)
    ids = [uuid.uuid4() for _ in range(300)]
    client = await redis_client()
    try:
        pipe = client.pipeline(transaction=False)
        for attempt_id in ids:
            reservation_id = reservation_id_for(tenant_id, attempt_id)
            pipe.hset(
                lease_key(tenant_id, attempt_id),
                mapping={
                    "state": "SETTLED",
                    "retention_until_ms": str(past_ms),
                    "reservation_id": str(reservation_id),
                },
            )
            pipe.set(reservation_key(tenant_id, reservation_id), "x")
            pipe.zadd(settled_index_key(tenant_id), {str(attempt_id): past_ms})
        pipe.zadd(
            settled_index_key(tenant_id), {str(protected.call_attempt_id): past_ms}
        )
        await pipe.execute()
    finally:
        await client.aclose()
    monkeypatch.setattr(
        "muad_agent_runtime.application.model_control_sweep._CLEANUP_MAX_BATCHES",
        1,
    )
    sweep = ModelControlSweep(get_session_factory)
    cleaned = 0
    for _ in range(6):
        report = await sweep.sweep_tenant(tenant_id)
        cleaned += report.cleaned_tombstones
        if report.cleaned_tombstones == 0:
            break
    assert cleaned == 300
    store = default_model_control_store()
    fields = await store.get_lease_fields(tenant_id, protected.call_attempt_id)
    assert fields is not None and fields["state"] == "ACTIVE"
    client = await redis_client()
    try:
        assert await client.zscore(
            settled_index_key(tenant_id), str(protected.call_attempt_id)
        ) is not None
        assert await client.zcard(settled_index_key(tenant_id)) == 1
    finally:
        await client.aclose()


async def test_due_tombstones_rank_pagination_deep_cursor_stays_bounded() -> None:
    tenant_id, _seed_member = await _seed(key_max=1)
    past_ms = int((datetime.now(UTC) - timedelta(hours=1)).timestamp() * 1000)
    ids = [uuid.uuid4() for _ in range(300)]
    client = await redis_client()
    try:
        pipe = client.pipeline(transaction=False)
        for attempt_id in ids:
            pipe.zadd(settled_index_key(tenant_id), {str(attempt_id): past_ms})
        await pipe.execute()
    finally:
        await client.aclose()
    store = default_model_control_store()
    ordered = sorted(ids, key=str)
    cursor = ordered[200]
    page = await store.list_due_tombstones(
        tenant_id, limit=10, cursor_score=float(past_ms), cursor_id=cursor
    )
    assert [attempt_id for attempt_id, _score in page] == ordered[200:210]
    fallback = await store.list_due_tombstones(
        tenant_id, limit=10, cursor_score=float(past_ms), cursor_id=uuid.uuid4()
    )
    assert [attempt_id for attempt_id, _score in fallback] == ordered[:10]


async def test_pg_fallback_rotation_is_per_tenant_not_shared_single_timer() -> None:
    sweep = ModelControlSweep(get_session_factory)
    attempts: list[uuid.UUID] = []
    for _ in range(2):
        tenant_id, seed = await _seed(key_max=2)
        service = ModelCapacityService(get_session_factory)
        reservation = await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
        )
        await service.release_unsent(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            epoch=reservation.epoch,
            lease_owner=reservation.lease_owner,
            routing=reservation.routing,
        )
        await _set_retention(
            reservation.call_attempt_id, datetime.now(UTC) - timedelta(hours=1)
        )
        client = await redis_client()
        try:
            await client.delete(
                lease_key(tenant_id, reservation.call_attempt_id),
                reservation_key(tenant_id, reservation.reservation_id),
                settled_index_key(tenant_id),
            )
        finally:
            await client.aclose()
        sweep._pg_fallback_at[tenant_id] = 0.0
        attempts.append(reservation.call_attempt_id)
        tenant_ids = locals().get("tenant_ids", [])
        tenant_ids.append(tenant_id)
        locals()["tenant_ids"] = tenant_ids
    # Sweep both tenants sequentially with one shared sweep instance.
    assert len(tenant_ids) == 2
    first = await sweep.sweep_tenant(tenant_ids[0])
    second = await sweep.sweep_tenant(tenant_ids[1])
    assert first.evidence_deleted == 1 and second.evidence_deleted == 1
    assert await _evidence(attempts[0]) is None
    assert await _evidence(attempts[1]) is None



async def _seed_historical_settled_evidence(
    tenant_id: str, seed: MemberSeed, *, count: int, when: datetime
) -> list[uuid.UUID]:
    service = ModelCapacityService(get_session_factory)
    pairs: list[tuple[uuid.UUID, uuid.UUID]] = []
    for _ in range(count):
        reservation = await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
        )
        await service.release_unsent(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            epoch=reservation.epoch,
            lease_owner=reservation.lease_owner,
            routing=reservation.routing,
        )
        pairs.append((reservation.call_attempt_id, reservation.reservation_id))
    for attempt_id, _reservation_id in pairs:
        await _set_retention(attempt_id, when)
    client = await redis_client()
    try:
        pipe = client.pipeline(transaction=False)
        for attempt_id, reservation_id in pairs:
            pipe.delete(
                lease_key(tenant_id, attempt_id),
                reservation_key(tenant_id, reservation_id),
            )
        pipe.delete(settled_index_key(tenant_id))
        await pipe.execute()
    finally:
        await client.aclose()
    return [attempt_id for attempt_id, _reservation_id in pairs]


async def test_pg_fallback_pagination_full_batch_same_retention_and_cursor_order() -> None:
    tenant_id, seed = await _seed(key_max=2)
    when = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0)
    ids = await _seed_historical_settled_evidence(
        tenant_id, seed, count=4, when=when
    )
    sweep = ModelControlSweep(get_session_factory)
    store = default_model_control_store()
    assert await sweep._cleanup_expired_evidence(
        tenant_id, store=store, limit=2
    ) == (2, 2)
    cursor = sweep._pg_fallback_cursors[tenant_id]
    assert isinstance(cursor[0], datetime) and isinstance(cursor[1], uuid.UUID)
    assert await sweep._cleanup_expired_evidence(
        tenant_id, store=store, limit=2
    ) == (2, 2)
    assert tenant_id in sweep._pg_fallback_cursors
    assert await sweep._cleanup_expired_evidence(
        tenant_id, store=store, limit=2
    ) == (0, 0)
    assert tenant_id not in sweep._pg_fallback_cursors
    for attempt_id in ids:
        assert await _evidence(attempt_id) is None


async def test_pg_fallback_cursor_survives_across_maintenance_cycles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, seed = await _seed(key_max=2)
    when = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0)
    ids = await _seed_historical_settled_evidence(
        tenant_id, seed, count=5, when=when
    )
    monkeypatch.setattr(
        "muad_agent_runtime.application.model_control_sweep.MAX_BATCH_CLEANUP", 2
    )
    monkeypatch.setattr(
        "muad_agent_runtime.application.model_control_sweep._CLEANUP_MAX_BATCHES", 1
    )
    sweep = ModelControlSweep(get_session_factory)
    deleted = 0
    for _ in range(3):
        sweep._pg_fallback_at[tenant_id] = 0.0
        report = await sweep.sweep_tenant(tenant_id)
        assert report.failure is None
        deleted += report.evidence_deleted
    assert deleted == 5
    assert tenant_id not in sweep._pg_fallback_cursors
    for attempt_id in ids:
        assert await _evidence(attempt_id) is None
