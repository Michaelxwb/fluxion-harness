"""TASK-008: missing PG evidence branch and READ COMMITTED delayed-commit fence."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from muad_agent_runtime.application.model_capacity_service import (
    ModelCapacityService,
    default_model_control_store,
)
from muad_agent_runtime.application.model_control_sweep import ModelControlSweep
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_control_store import Candidate, ReserveSpec
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.model_pool import (
    ModelCapacityReservationRequest,
    ProbeCallOwner,
)
from sqlalchemy import select, text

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


async def _seed(*, key_max: int = 1) -> tuple[str, MemberSeed]:
    tenant_id = f"missing-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    seed = await seed_member(tenant_id, model_id, max_inflight=key_max)
    await ready_control(tenant_id)
    return tenant_id, seed


def _request(seed: MemberSeed) -> ModelCapacityReservationRequest:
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
        reserved_tokens=64,
    )


def _spec(seed: MemberSeed, attempt_id: uuid.UUID) -> ReserveSpec:
    return ReserveSpec(
        call_attempt_id=attempt_id,
        reservation_id=uuid.uuid4(),
        owner_type="PROBE",
        owner_id=uuid.uuid4(),
        task_actor_user_id=None,
        workload="INTERACTIVE",
        model_id=seed.model_id,
        policy_hash="c" * 64,
        lease_owner="rt-direct",
        reserved_tokens=64,
        deadline_at=future(300),
        lease_ttl_ms=60_000,
        candidates=(
            Candidate(
                deployment_id=seed.deployment_id,
                credential_id=seed.credential_id,
                credential_revision=1,
                key_resource_id=seed.key_resource_id,
                quota_group_id=seed.quota_group_id,
                weight=1,
                enabled=True,
                key_max_inflight=1,
            ),
        ),
    )


async def _evidence_count(attempt_id: uuid.UUID) -> int:
    async with get_session_factory()() as session:
        rows = await session.scalars(
            select(ModelCallEvidence).where(ModelCallEvidence.id == attempt_id)
        )
        return len(list(rows))


async def test_sweep_missing_evidence_triggers_recovery_and_releases_stale_capacity() -> None:
    tenant_id, seed = await _seed(key_max=1)
    store = default_model_control_store()
    attempt_id = uuid.uuid4()
    grant = await store.reserve(tenant_id, _spec(seed, attempt_id))
    await expire_redis_lease(tenant_id, attempt_id)
    client = await redis_client()
    try:
        cap = await client.hgetall(
            f"muad:modelctl:{{{tenant_id}}}:cap:KEY:{seed.key_resource_id}"
        )
        assert int(cap["inflight"]) == 1
    finally:
        await client.aclose()
    report = await ModelControlSweep(get_session_factory).sweep_tenant(tenant_id)
    assert report.recovery_triggered is True
    assert report.recovery is not None and report.recovery.recovered is True
    assert await _evidence_count(attempt_id) == 0
    assert await store.get_lease_fields(tenant_id, attempt_id) is None
    service = ModelCapacityService(get_session_factory)
    fresh = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    assert fresh.state == "ACTIVE"
    assert grant.epoch == 1


async def test_sweep_pg_query_failure_does_not_release_or_mark(monkeypatch) -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    await expire_redis_lease(tenant_id, reservation.call_attempt_id)
    sweep = ModelControlSweep(get_session_factory)

    async def fail(self, tenant_id: str, attempt_ids):
        del self, tenant_id, attempt_ids
        raise RuntimeError("pg_down")

    monkeypatch.setattr(ModelControlSweep, "_query_evidence", fail)
    with pytest.raises(RuntimeError):
        await sweep.sweep_tenant(tenant_id)
    store = default_model_control_store()
    fields = await store.get_lease_fields(tenant_id, reservation.call_attempt_id)
    assert fields is not None and fields["state"] == "ACTIVE"
    async with get_session_factory()() as session:
        row = await session.scalar(
            select(ModelCallEvidence).where(
                ModelCallEvidence.id == reservation.call_attempt_id
            )
        )
    assert row is not None and row.state == "ACTIVE"
    client = await redis_client()
    try:
        cap = await client.hgetall(
            f"muad:modelctl:{{{tenant_id}}}:cap:KEY:{seed.key_resource_id}"
        )
        assert int(cap["inflight"]) == 1
    finally:
        await client.aclose()


async def test_missing_evidence_delayed_commit_waits_and_keeps_occupied_capacity() -> None:
    tenant_id, seed = await _seed(key_max=1)
    factory = get_session_factory()
    async with factory() as session:
        tx = await session.begin()
        await session.execute(
            text("SELECT id FROM control.model_credential WHERE id = :id FOR SHARE"),
            {"id": seed.credential_id},
        )
        store = default_model_control_store()
        attempt_id = uuid.uuid4()
        grant = await store.reserve(tenant_id, _spec(seed, attempt_id))
        routing = grant.routing
        session.add(
            ModelCallEvidence(
                id=attempt_id,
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
                lease_owner="rt-direct",
                epoch=1,
                reserved_tokens=64,
                issued_at=datetime.fromtimestamp(grant.issued_ms / 1000, tz=UTC),
                lease_until=datetime.fromtimestamp(grant.lease_until_ms / 1000, tz=UTC),
                deadline_at=datetime.fromtimestamp(grant.deadline_ms / 1000, tz=UTC),
                state="ACTIVE",
            )
        )
        await session.flush()
        await expire_redis_lease(tenant_id, attempt_id)
        task = asyncio.create_task(
            ModelControlSweep(get_session_factory).sweep_tenant(tenant_id)
        )
        await asyncio.sleep(0.25)
        assert not task.done(), "missing-evidence recovery must wait on the config fence"
        meta = await store.get_meta(tenant_id)
        assert meta["control_state"] == "AUTO_RECOVERING"
        await tx.commit()
    report = await asyncio.wait_for(task, timeout=5)
    assert report.recovery_triggered is True
    assert report.recovery is not None and report.recovery.recovered is True
    assert report.recovery.active_seeded == 1
    fields = await store.get_lease_fields(tenant_id, attempt_id)
    assert fields is not None and fields["state"] == "ACTIVE"
    client = await redis_client()
    try:
        cap = await client.hgetall(
            f"muad:modelctl:{{{tenant_id}}}:cap:KEY:{seed.key_resource_id}"
        )
        assert int(cap["inflight"]) == 1
    finally:
        await client.aclose()
    with pytest.raises(AppError) as blocked:
        await ModelCapacityService(get_session_factory).reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
        )
    assert blocked.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE


async def test_missing_evidence_rollback_then_fence_excludes_stale_lease() -> None:
    tenant_id, seed = await _seed(key_max=1)
    factory = get_session_factory()
    async with factory() as session:
        tx = await session.begin()
        await session.execute(
            text("SELECT id FROM control.model_credential WHERE id = :id FOR SHARE"),
            {"id": seed.credential_id},
        )
        store = default_model_control_store()
        attempt_id = uuid.uuid4()
        grant = await store.reserve(tenant_id, _spec(seed, attempt_id))
        routing = grant.routing
        session.add(
            ModelCallEvidence(
                id=attempt_id,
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
                lease_owner="rt-direct",
                epoch=1,
                reserved_tokens=64,
                issued_at=datetime.fromtimestamp(grant.issued_ms / 1000, tz=UTC),
                lease_until=datetime.fromtimestamp(grant.lease_until_ms / 1000, tz=UTC),
                deadline_at=datetime.fromtimestamp(grant.deadline_ms / 1000, tz=UTC),
                state="ACTIVE",
            )
        )
        await session.flush()
        await expire_redis_lease(tenant_id, attempt_id)
        task = asyncio.create_task(
            ModelControlSweep(get_session_factory).sweep_tenant(tenant_id)
        )
        await asyncio.sleep(0.25)
        assert not task.done(), "recovery must wait for the in-flight reserve transaction"
        await tx.rollback()
    report = await asyncio.wait_for(task, timeout=5)
    assert report.recovery_triggered is True
    assert report.recovery is not None and report.recovery.recovered is True
    assert report.recovery.open_rows == 0
    assert await _evidence_count(attempt_id) == 0
    assert await store.get_lease_fields(tenant_id, attempt_id) is None
    fresh = await ModelCapacityService(get_session_factory).reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    assert fresh.state == "ACTIVE"
