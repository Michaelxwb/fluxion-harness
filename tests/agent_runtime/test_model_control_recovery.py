"""TASK-008: READ COMMITTED recovery fence, two PG sets and Redis rebuild."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.model_capacity_service import (
    ModelCapacityService,
    default_model_control_store,
)
from muad_agent_runtime.application.model_control_recovery import ModelControlRecovery
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_control_store import (
    Candidate,
    ModelControlRedisStore,
    ReserveSpec,
)
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import SharedSettings
from muad_contracts.model_control import (
    unknown_index_key,
)
from muad_contracts.model_pool import (
    ModelCallSettlement,
    ModelCapacityReservationRequest,
    ProbeCallOwner,
    RemoteCompletionProof,
)
from redis.asyncio import Redis
from sqlalchemy import text

from agent_runtime.model_control_support import (
    MemberSeed,
    future,
    ready_control,
    seed_member,
    seed_model,
)

pytestmark = pytest.mark.integration


async def _seed(*, key_max: int = 2) -> tuple[str, MemberSeed]:
    tenant_id = f"recover-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    seed = await seed_member(tenant_id, model_id, max_inflight=key_max)
    await ready_control(tenant_id)
    return tenant_id, seed


def _request(seed: MemberSeed, *, tokens: int = 64,
             deadline: datetime | None = None) -> ModelCapacityReservationRequest:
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
        deadline_at=deadline or future(300),
        reserved_tokens=tokens,
    )


async def _redis() -> Redis:
    return Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)


async def _drop_control_keys(tenant_id: str) -> None:
    client = await _redis()
    try:
        keys = [key async for key in client.scan_iter(match=f"muad:modelctl:{{{tenant_id}}}:*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


async def _evidence(attempt_id: uuid.UUID) -> ModelCallEvidence | None:
    async with get_session_factory()() as session:
        return await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == attempt_id)
        )


async def test_recovery_restores_open_and_settled_sets_and_resets_dispatch() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    active = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=100)
    )
    usage_attempt = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=200)
    )
    await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=usage_attempt.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=usage_attempt.epoch,
            lease_owner="rt-1",
            outcome="SUCCEEDED",
            usage=__import__("muad_contracts.model_pool", fromlist=["ModelTokenUsage"]).ModelTokenUsage(
                input_tokens=30, output_tokens=20
            ),
            remote_completion=RemoteCompletionProof(
                kind="PROVIDER_CONFIRMED",
                reference="ok",
                completed_at=datetime.now(UTC),
            ),
        ),
        routing=usage_attempt.routing,
    )
    not_sent = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=70)
    )
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=not_sent.call_attempt_id,
        epoch=not_sent.epoch,
        lease_owner="rt-1",
        routing=not_sent.routing,
    )

    # Drop all control state (simulating Redis restart) and recover from PG evidence.
    await _drop_control_keys(tenant_id)
    summary = await ModelControlRecovery(get_session_factory).recover_tenant(tenant_id)
    assert summary.recovered is True, summary
    assert summary.active_seeded == 1
    assert summary.settled_replay_seeded == 2
    assert summary.unknown_seeded == 0

    store = default_model_control_store()
    meta = await store.get_meta(tenant_id)
    assert meta["control_state"] == "READY"
    active_fields = await store.get_lease_fields(tenant_id, active.call_attempt_id)
    assert active_fields is not None and active_fields["state"] == "ACTIVE"
    assert await store.get_routing(tenant_id, active.reservation_id) is not None

    for settled in (usage_attempt, not_sent):
        fields = await store.get_lease_fields(tenant_id, settled.call_attempt_id)
        assert fields is not None and fields["state"] == "SETTLED"
        assert await store.get_routing(tenant_id, settled.reservation_id) is not None

    client = await _redis()
    try:
        cap = await client.hgetall(
            f"muad:modelctl:{{{tenant_id}}}:cap:KEY:{seed.key_resource_id}"
        )
        assert int(cap["inflight"]) == 1
        assert int(cap["req"]) == 2
        assert int(cap["tokens"]) == 150
        dispatch_keys = [
            key async for key in client.scan_iter(
                match=f"muad:modelctl:{{{tenant_id}}}:dispatch:*"
            )
        ]
        assert dispatch_keys == [], "dispatch statistics reset on recovery"
    finally:
        await client.aclose()

    another = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=10)
    )
    assert another.state == "ACTIVE"
    with pytest.raises(AppError) as blocked:
        await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=10)
        )
    assert blocked.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE


async def test_recovery_marks_expired_active_unknown_pg_first_and_retains_capacity() -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=120)
    )
    past = datetime.now(UTC) - timedelta(seconds=5)
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE runtime.model_call_evidence SET lease_until = :past WHERE id = :id"
            ),
            {"past": past, "id": reservation.call_attempt_id},
        )
        await session.commit()
    await _drop_control_keys(tenant_id)
    summary = await ModelControlRecovery(get_session_factory).recover_tenant(tenant_id)
    assert summary.recovered is True, summary
    assert summary.active_seeded == 0
    assert summary.unknown_seeded == 1
    assert summary.expired_active_marked_unknown == 1
    row = await _evidence(reservation.call_attempt_id)
    assert row is not None and row.state == "UNKNOWN"
    fields = await default_model_control_store().get_lease_fields(
        tenant_id, reservation.call_attempt_id
    )
    assert fields is not None and fields["state"] == "UNKNOWN"
    client = await _redis()
    try:
        score = await client.zscore(unknown_index_key(tenant_id), str(reservation.call_attempt_id))
        assert score is not None
        expiry = await client.hget(
            f"muad:modelctl:{{{tenant_id}}}:cap:KEY:{seed.key_resource_id}", "inflight"
        )
        assert int(expiry or 0) == 1
    finally:
        await client.aclose()


async def test_recovery_read_committed_fence_waits_for_reserve_config_share() -> None:
    tenant_id, seed = await _seed(key_max=1)
    store: ModelControlRedisStore = default_model_control_store()
    factory = get_session_factory()
    grant = None
    request_id = uuid.uuid4()
    async with factory() as session:
        async with session.begin():
            await session.execute(
                text(
                    "SELECT id FROM control.model_credential WHERE id = :id FOR SHARE"
                ),
                {"id": seed.credential_id},
            )
            candidate = Candidate(
                deployment_id=seed.deployment_id,
                credential_id=seed.credential_id,
                credential_revision=1,
                key_resource_id=seed.key_resource_id,
                quota_group_id=seed.quota_group_id,
                weight=1,
                enabled=True,
                key_max_inflight=1,
            )
            grant = await store.reserve(
                tenant_id,
                ReserveSpec(
                    call_attempt_id=request_id,
                    reservation_id=uuid.uuid4(),
                    owner_type="PROBE",
                    owner_id=uuid.uuid4(),
                    task_actor_user_id=None,
                    workload="INTERACTIVE",
                    model_id=seed.model_id,
                    policy_hash="a" * 64,
                    lease_owner="rt-fence",
                    reserved_tokens=100,
                    deadline_at=future(300),
                    lease_ttl_ms=60_000,
                    candidates=(candidate,),
                ),
            )
            routing = grant.routing
            session.add(
                ModelCallEvidence(
                    id=request_id,
                    tenant_id=tenant_id,
                    reservation_id=routing.reservation_id,
                    owner_type=routing.owner_type,
                    owner_id=routing.owner_id,
                    task_actor_user_id=routing.task_actor_user_id,
                    model_id=routing.model_id,
                    deployment_id=routing.deployment_id,
                    credential_id=routing.credential_id,
                    credential_revision=routing.credential_revision,
                    key_resource_id=routing.key_resource_id,
                    quota_group_id=routing.quota_group_id,
                    workload=routing.workload,
                    lease_owner="rt-fence",
                    epoch=1,
                    reserved_tokens=100,
                    issued_at=datetime.fromtimestamp(grant.issued_ms / 1000, tz=UTC),
                    lease_until=datetime.fromtimestamp(grant.lease_until_ms / 1000, tz=UTC),
                    deadline_at=datetime.fromtimestamp(grant.deadline_ms / 1000, tz=UTC),
                    state="ACTIVE",
                )
            )
            await session.flush()
            trigger_owner = "trigger-fence-owner"
            acquired = await store.leader_acquire(
                tenant_id,
                loop_name="model-control-recovery",
                scope="tenant",
                owner=trigger_owner,
                ttl_ms=30_000,
            )
            assert acquired.acquired is True
            await store.rebuild_begin(
                tenant_id, recovery_id="trigger-fence", owner=trigger_owner
            )
            await store.leader_release(
                tenant_id,
                loop_name="model-control-recovery",
                scope="tenant",
                owner=trigger_owner,
            )
            task = asyncio.create_task(
                ModelControlRecovery(get_session_factory).recover_tenant(
                    tenant_id, force=True, owner="leader-a"
                )
            )
            await asyncio.sleep(0.25)
            assert not task.done(), "recovery must wait on config FOR UPDATE fence"
            meta = await store.get_meta(tenant_id)
            assert meta["control_state"] == "AUTO_RECOVERING"
            await session.commit()
    summary = await asyncio.wait_for(task, timeout=5)
    assert summary.recovered is True, summary
    assert summary.active_seeded == 1
    fields = await store.get_lease_fields(tenant_id, request_id)
    assert fields is not None and fields["state"] == "ACTIVE"
    client = await _redis()
    try:
        inflight = await client.hget(
            f"muad:modelctl:{{{tenant_id}}}:cap:KEY:{seed.key_resource_id}", "inflight"
        )
        assert int(inflight or 0) == 1
    finally:
        await client.aclose()


async def test_recovery_skips_when_another_leader_holds_lock() -> None:
    tenant_id, _member = await _seed(key_max=1)
    store = default_model_control_store()
    assert (
        await store.leader_acquire(
            tenant_id,
            loop_name="model-control-recovery",
            scope="tenant",
            owner="other",
            ttl_ms=5000,
        )
    ).acquired is True
    summary = await ModelControlRecovery(get_session_factory).recover_tenant(
        tenant_id, force=True, owner="mine"
    )
    assert summary.skipped is True and summary.recovered is False


async def test_recovery_two_pg_sets_window_not_sent_and_replay_only() -> None:
    tenant_id, seed = await _seed(key_max=4)
    now = datetime.now(UTC)
    old_issued = now - timedelta(minutes=10)
    future_deadline = now + timedelta(minutes=30)
    future_retention = now + timedelta(minutes=30)

    def row(
        state: str,
        *,
        reserved: int,
        issued_at: datetime,
        outcome: str | None = None,
        in_tokens: int | None = None,
        out_tokens: int | None = None,
        settled: bool = False,
    ) -> ModelCallEvidence:
        return ModelCallEvidence(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            reservation_id=uuid.uuid4(),
            owner_type="PROBE",
            owner_id=uuid.uuid4(),
            task_actor_user_id=None,
            model_id=seed.model_id,
            deployment_id=seed.deployment_id,
            credential_id=seed.credential_id,
            credential_revision=1,
            key_resource_id=seed.key_resource_id,
            quota_group_id=None,
            workload="PROBE",
            lease_owner="rt-1",
            epoch=1,
            reserved_tokens=reserved,
            issued_at=issued_at,
            lease_until=future_deadline,
            deadline_at=future_deadline,
            state=state,
            outcome=outcome,
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            settled_at=now if settled else None,
            retention_until=future_retention if settled else None,
        )

    rows = [
        row("ACTIVE", reserved=100, issued_at=now),
        row("SETTLED", reserved=200, issued_at=now, outcome="SUCCEEDED",
            in_tokens=10, out_tokens=10, settled=True),
        row("SETTLED", reserved=50, issued_at=now, outcome="FAILED", settled=True),
        row("SETTLED", reserved=60, issued_at=now, outcome="NOT_SENT", settled=True),
        row("SETTLED", reserved=80, issued_at=old_issued, outcome="SUCCEEDED",
            in_tokens=5, out_tokens=5, settled=True),
    ]
    async with get_session_factory()() as session:
        session.add_all(rows)
        await session.commit()
    await _drop_control_keys(tenant_id)
    summary = await ModelControlRecovery(get_session_factory).recover_tenant(tenant_id)
    assert summary.recovered is True, summary
    assert summary.active_seeded == 1
    assert summary.settled_replay_seeded == 4
    client = await _redis()
    try:
        cap = await client.hgetall(
            f"muad:modelctl:{{{tenant_id}}}:cap:KEY:{seed.key_resource_id}"
        )
        assert int(cap["inflight"]) == 1
        assert int(cap["req"]) == 3
        assert int(cap["tokens"]) == 170
    finally:
        await client.aclose()


async def test_recovery_restores_task_actor_routing_and_can_settle_after_rebuild() -> None:
    from muad_contracts.model_pool import TaskCallOwner

    from agent_runtime.model_control_support import insert_execution

    tenant_id, seed = await _seed(key_max=2)
    actor = uuid.uuid4()
    execution_id = await insert_execution(tenant_id, actor_user_id=actor)
    service = ModelCapacityService(get_session_factory)
    request = ModelCapacityReservationRequest(
        call_attempt_id=uuid.uuid4(),
        model_id=seed.model_id,
        deployment_id=seed.deployment_id,
        credential_id=seed.credential_id,
        credential_revision=1,
        key_resource_id=seed.key_resource_id,
        quota_group_id=seed.quota_group_id,
        owner=TaskCallOwner(task_execution_id=execution_id),
        workload="BACKGROUND",
        deadline_at=future(300),
        reserved_tokens=32,
    )
    reservation = await service.reserve(
        tenant_id=tenant_id,
        lease_owner=f"task:{execution_id}",
        request=request,
        task_actor_user_id=actor,
    )
    await _drop_control_keys(tenant_id)
    summary = await ModelControlRecovery(get_session_factory).recover_tenant(tenant_id)
    assert summary.recovered is True, summary
    store = default_model_control_store()
    routing = await store.get_routing(tenant_id, reservation.reservation_id)
    assert routing is not None
    assert routing.task_actor_user_id == actor
    assert routing.task_execution_id == execution_id
    fields = await store.get_lease_fields(tenant_id, reservation.call_attempt_id)
    assert fields is not None and fields["task_actor_user_id"] == str(actor)
    assert fields["task_execution_id"] == str(execution_id)
    renewed = await service.renew(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        routing=routing,
    )
    assert renewed.state == "ACTIVE"
    settled = await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        routing=routing,
    )
    assert settled.state == "SETTLED" and settled.released is True


async def test_recovery_stays_auto_recovering_when_leader_lost(monkeypatch) -> None:
    from muad_agent_runtime.infrastructure.model_control_store import LeaderResult

    tenant_id, _member = await _seed(key_max=1)
    await _drop_control_keys(tenant_id)
    store = default_model_control_store()

    async def lost(*args, **kwargs):
        del args, kwargs
        return LeaderResult(renewed=False)

    monkeypatch.setattr(store, "leader_renew", lost)
    summary = await ModelControlRecovery(get_session_factory).recover_tenant(
        tenant_id, force=True, owner="leader-x"
    )
    assert summary.recovered is False and summary.failure is not None
    meta = await store.get_meta(tenant_id)
    assert meta["control_state"] == "AUTO_RECOVERING"


async def test_runtime_model_control_loop_recovers_tenants() -> None:
    import asyncio
    import contextlib

    from muad_agent_runtime.main import model_control_loop

    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    await _drop_control_keys(tenant_id)
    task = asyncio.create_task(
        model_control_loop(get_session_factory, owner="loop-test", interval_sec=0.01)
    )
    try:
        store = default_model_control_store()
        for _ in range(100):
            meta = None
            with contextlib.suppress(Exception):
                meta = await store.get_meta(tenant_id)
            if meta and meta.get("control_state") == "READY":
                fields = await store.get_lease_fields(tenant_id, reservation.call_attempt_id)
                if fields and fields.get("state") == "ACTIVE":
                    break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("model control loop did not recover tenant")
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert reservation.call_attempt_id is not None


async def test_auto_recovery_second_replica_with_stale_judgement_skips() -> None:
    tenant_id, _seed_member = await _seed(key_max=1)
    await _drop_control_keys(tenant_id)
    replica_a = ModelControlRecovery(get_session_factory)
    replica_b = ModelControlRecovery(get_session_factory)
    assert await replica_a.needs_recovery(tenant_id) is True
    assert await replica_b.needs_recovery(tenant_id) is True
    first = await replica_a.recover_tenant(tenant_id, force=False, owner="pod-a")
    second = await replica_b.recover_tenant(tenant_id, force=False, owner="pod-b")
    assert first.recovered is True and first.failure is None
    assert second.recovered is False and second.skipped is True and second.failure is None
    meta = await default_model_control_store().get_meta(tenant_id)
    assert meta["control_state"] == "READY" and int(meta["gen"]) == int(first.gen)


async def test_runtime_model_control_loop_requests_conditional_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import muad_agent_runtime.main as main_module
    from muad_agent_runtime.application.model_control_recovery import RecoverySummary

    tenant_id, _seed_member = await _seed(key_max=1)
    calls: list[bool] = []

    async def fake_page(provider, *, cursor, limit=100):
        del provider, cursor, limit
        return [tenant_id], ""

    async def fake_needs(self, target):
        del self, target
        return True

    async def fake_recover(self, target, *, force=False, owner=None, recovery_id=None):
        del self, target, owner, recovery_id
        calls.append(force)
        return RecoverySummary(tenant_id=tenant_id, recovered=True, gen=1)

    monkeypatch.setattr(main_module, "_control_tenants_page", fake_page)
    monkeypatch.setattr(ModelControlRecovery, "needs_recovery", fake_needs)
    monkeypatch.setattr(ModelControlRecovery, "recover_tenant", fake_recover)
    task = asyncio.create_task(
        main_module.model_control_loop(
            get_session_factory, owner="loop-test", interval_sec=0.01
        )
    )
    try:
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.01)
        assert calls, "model control loop did not invoke recovery"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert all(force is False for force in calls), calls
