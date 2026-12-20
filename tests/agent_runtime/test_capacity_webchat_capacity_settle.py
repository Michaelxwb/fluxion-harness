"""B-222: Redis renew/settle state machine with PG evidence and UNKNOWN retention.

Storage switched (TASK-007) from removed PG live rows to Redis control + model_call_evidence.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.model_capacity_service import (
    ModelCapacityService,
    default_model_control_store,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import SharedSettings
from muad_contracts.model_control import active_expiry_key, cap_key_resource_key, lease_key
from muad_contracts.model_pool import (
    ModelCallSettlement,
    ModelCapacityReservationRequest,
    ModelTokenUsage,
    ProbeCallOwner,
    RemoteCompletionProof,
)
from redis.asyncio import Redis

from agent_runtime.model_control_support import (
    MemberSeed,
    future,
    ready_control,
    seed_member,
    seed_model,
    seed_quota_group,
)

pytestmark = pytest.mark.integration


async def _seed(*, key_max: int = 2, group_max: int | None = None) -> tuple[str, MemberSeed]:
    tenant_id = f"settle-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    group_id = None
    if group_max is not None:
        group_id = await seed_quota_group(tenant_id, max_inflight=group_max)
    seed = await seed_member(
        tenant_id, model_id, max_inflight=key_max, quota_group_id=group_id
    )
    await ready_control(tenant_id)
    return tenant_id, seed


def _request(seed: MemberSeed, *, tokens: int = 100,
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


async def _redis_fields(tenant_id: str, key: str) -> dict[str, str]:
    client = Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)
    try:
        return dict(await client.hgetall(key))
    finally:
        await client.aclose()


async def _evidence(attempt_id: uuid.UUID) -> ModelCallEvidence | None:
    async with get_session_factory()() as session:
        return await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == attempt_id)
        )


def _proof(kind: str = "PROVIDER_CONFIRMED", reference: str = "ok") -> RemoteCompletionProof:
    return RemoteCompletionProof(
        kind=kind, reference=reference, completed_at=datetime.now(UTC)
    )


async def test_b222_renew_extends_lease_and_fences_stale_or_finished() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory, lease_duration_sec=1)
    deadline = future(300)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, deadline=deadline)
    )
    await asyncio.sleep(0.02)
    renewed = await service.renew(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner="rt-1",
        deadline_at=deadline,
        routing=reservation.routing,
    )
    assert reservation.lease_until < renewed.lease_until <= deadline
    for epoch, owner in ((reservation.epoch + 1, "rt-1"), (reservation.epoch, "other")):
        with pytest.raises(AppError) as err:
            await service.renew(
                tenant_id=tenant_id,
                call_attempt_id=reservation.call_attempt_id,
                epoch=epoch,
                lease_owner=owner,
                routing=reservation.routing,
            )
        assert err.value.code == ErrorCode.MODEL_CALL_LEASE_LOST

    settled = await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner="rt-1",
        routing=reservation.routing,
    )
    assert settled.state == "SETTLED"
    with pytest.raises(AppError) as lost:
        await service.renew(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            epoch=reservation.epoch,
            lease_owner="rt-1",
            routing=reservation.routing,
        )
    assert lost.value.code == ErrorCode.MODEL_CALL_LEASE_LOST


async def test_b222_renew_refuses_expired_lease_and_keeps_capacity_reserved() -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=90)
    )
    client = Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)
    try:
        past_ms = int(datetime.now(UTC).timestamp() * 1000) - 1000
        await client.hset(
            lease_key(tenant_id, reservation.call_attempt_id),
            "lease_until_ms", str(past_ms),
        )
        await client.zadd(active_expiry_key(tenant_id), {str(reservation.call_attempt_id): past_ms})
    finally:
        await client.aclose()
    with pytest.raises(AppError) as lost:
        await service.renew(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            epoch=reservation.epoch,
            lease_owner="rt-1",
            routing=reservation.routing,
        )
    assert lost.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    with pytest.raises(AppError) as blocked:
        await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=10))
    assert blocked.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    settled = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=reservation.epoch, lease_owner="rt-1", outcome="FAILED",
            remote_completion=_proof("SERVER_HARD_TIMEOUT", "hard"),
        ),
        routing=reservation.routing,
    )
    assert settled.state == "SETTLED" and settled.released is True
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 0 and int(fields["tokens"]) == 90


async def test_b222_settle_success_usage_replaces_and_repeat_is_idempotent() -> None:
    tenant_id, seed = await _seed(key_max=2, group_max=2)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=500)
    )
    proof = _proof()
    settlement = ModelCallSettlement(
        epoch=reservation.epoch,
        lease_owner="rt-1",
        outcome="SUCCEEDED",
        usage=ModelTokenUsage(input_tokens=120, output_tokens=80),
        remote_completion=proof,
    )
    first = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=settlement,
        routing=reservation.routing,
    )
    assert first.state == "SETTLED" and first.released is True
    key_fields = await _redis_fields(
        tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id)
    )
    assert (int(key_fields["inflight"]), int(key_fields["req"]), int(key_fields["tokens"])) == (
        0, 1, 200
    )
    repeat = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=settlement,
        routing=reservation.routing,
    )
    assert repeat.state == "SETTLED" and repeat.released is False
    key_fields = await _redis_fields(
        tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id)
    )
    assert int(key_fields["tokens"]) == 200
    with pytest.raises(AppError) as conflict:
        await service.settle(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            settlement=ModelCallSettlement(
                epoch=reservation.epoch, lease_owner="rt-1", outcome="NOT_SENT"
            ),
            routing=reservation.routing,
        )
    assert conflict.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    assert (await _evidence(reservation.call_attempt_id)).state == "SETTLED"


async def test_b222_settle_without_usage_keeps_conservative_reservation() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=400)
    )
    settlement = ModelCallSettlement(
        epoch=reservation.epoch, lease_owner="rt-1", outcome="SUCCEEDED",
        remote_completion=_proof(),
    )
    settled = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=settlement,
        routing=reservation.routing,
    )
    assert settled.state == "SETTLED" and settled.released is True
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert (int(fields["inflight"]), int(fields["req"]), int(fields["tokens"])) == (0, 1, 400)


async def test_b222_failure_without_evidence_holds_unknown_until_evidence_arrives() -> None:
    tenant_id, seed = await _seed(key_max=1, group_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=300)
    )
    failed = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=reservation.epoch, lease_owner="rt-1", outcome="FAILED"
        ),
        routing=reservation.routing,
    )
    assert failed.state == "UNKNOWN" and failed.released is False
    assert (await _evidence(reservation.call_attempt_id)).state == "UNKNOWN"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1 and int(fields["tokens"]) == 300
    with pytest.raises(AppError) as blocked:
        await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=10))
    assert blocked.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    with pytest.raises(AppError) as unsafe:
        await service.settle(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            settlement=ModelCallSettlement(
                epoch=reservation.epoch, lease_owner="rt-1", outcome="NOT_SENT"
            ),
            routing=reservation.routing,
        )
    assert unsafe.value.code == ErrorCode.MODEL_CALL_OUTCOME_UNKNOWN
    repeated = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=reservation.epoch, lease_owner="rt-1", outcome="UNKNOWN"
        ),
        routing=reservation.routing,
    )
    assert repeated.state == "UNKNOWN" and repeated.released is False
    evidenced = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=reservation.epoch, lease_owner="rt-1", outcome="FAILED",
            remote_completion=_proof("SERVER_HARD_TIMEOUT", "hard"),
        ),
        routing=reservation.routing,
    )
    assert evidenced.state == "SETTLED" and evidenced.released is True
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 0 and int(fields["tokens"]) == 300


async def test_b222_settle_without_quota_group_counts_only_key_resource() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=300)
    )
    settled = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=reservation.epoch, lease_owner="rt-1", outcome="SUCCEEDED",
            usage=ModelTokenUsage(input_tokens=40, output_tokens=60),
            remote_completion=_proof("PROVIDER_CONFIRMED", "no-group"),
        ),
        routing=reservation.routing,
    )
    assert settled.state == "SETTLED" and settled.released is True
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 0 and int(fields["tokens"]) == 100


async def test_b222_sweep_marks_expired_active_unknown_without_releasing() -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=250)
    )
    client = Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)
    try:
        past_ms = int(datetime.now(UTC).timestamp() * 1000) - 1000
        await client.hset(
            lease_key(tenant_id, reservation.call_attempt_id),
            "lease_until_ms", str(past_ms),
        )
        await client.zadd(active_expiry_key(tenant_id), {str(reservation.call_attempt_id): past_ms})
    finally:
        await client.aclose()
    report = await service.sweep_expired(tenant_id=tenant_id, limit=10)
    assert report.expired_active == 1 and report.pg_marked_unknown == 1
    assert report.released == 0
    assert (await _evidence(reservation.call_attempt_id)).state == "UNKNOWN"
    lease = await default_model_control_store().get_lease_fields(
        tenant_id, reservation.call_attempt_id
    )
    assert lease is not None and lease["state"] == "UNKNOWN"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1
