"""B-221 / B-01: Redis Lua reserve capacity, shared metering and no oversubscription.

Storage switched (TASK-007) from the removed PG live tables to Redis control +
runtime.model_call_evidence; business assertions stay on real PG + Redis.
"""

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
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import SharedSettings
from muad_contracts.model_control import cap_group_key, cap_key_resource_key
from muad_contracts.model_pool import (
    MemoryJobCallOwner,
    ModelCallSettlement,
    ModelCapacityReservationRequest,
    ProbeCallOwner,
    RemoteCompletionProof,
    RunCallOwner,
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


async def _seed(*, key_max: int = 2, group_max: int | None = None,
                tpm: int | None = None, credential_enabled: bool = True) -> tuple[str, MemberSeed]:
    tenant_id = f"resv-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    group_id = None
    if group_max is not None:
        group_id = await seed_quota_group(tenant_id, max_inflight=group_max, tpm=tpm)
    seed = await seed_member(
        tenant_id, model_id, max_inflight=key_max, quota_group_id=group_id,
        credential_enabled=credential_enabled,
    )
    await ready_control(tenant_id)
    return tenant_id, seed


def _request(seed: MemberSeed, *, attempt: uuid.UUID | None = None, tokens: int = 64,
             owner=None, workload: str = "INTERACTIVE", deadline: datetime | None = None):
    return ModelCapacityReservationRequest(
        call_attempt_id=attempt or uuid.uuid4(),
        model_id=seed.model_id,
        deployment_id=seed.deployment_id,
        credential_id=seed.credential_id,
        credential_revision=1,
        key_resource_id=seed.key_resource_id,
        quota_group_id=seed.quota_group_id,
        owner=owner or ProbeCallOwner(probe_id=uuid.uuid4()),
        workload=workload,
        deadline_at=deadline or future(120),
        reserved_tokens=tokens,
    )


async def _redis_fields(tenant_id: str, key: str) -> dict[str, str]:
    client = Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)
    try:
        return dict(await client.hgetall(key))
    finally:
        await client.aclose()


async def _evidence_count(tenant_id: str) -> int:
    async with get_session_factory()() as session:
        return int(
            await session.scalar(
                sa.select(sa.func.count()).select_from(ModelCallEvidence).where(
                    ModelCallEvidence.tenant_id == tenant_id
                )
            )
            or 0
        )


async def test_b221_duplicate_attempt_reserves_exactly_once_and_fences_identity() -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    attempt = uuid.uuid4()
    owner = ProbeCallOwner(probe_id=uuid.uuid4())
    deadline = future(120)
    request = _request(seed, attempt=attempt, owner=owner, deadline=deadline)
    first = await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=request)
    replay = await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=request)
    assert replay.reused is True and replay.reservation_id == first.reservation_id
    assert await _evidence_count(tenant_id) == 1

    # same attempt with changed owner/deadline is fenced
    for changed in (
        request.model_copy(update={"owner": ProbeCallOwner(probe_id=uuid.uuid4())}),
        request.model_copy(update={"deadline_at": future(600)}),
    ):
        with pytest.raises(AppError) as err:
            await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=changed)
        assert err.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1


async def test_b221_same_key_merges_across_workloads_and_owners() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1",
        request=_request(seed, owner=RunCallOwner(run_id=uuid.uuid4()), workload="INTERACTIVE"),
    )
    await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1",
        request=_request(seed, owner=MemoryJobCallOwner(memory_job_id=uuid.uuid4()),
                         workload="BACKGROUND"),
    )
    with pytest.raises(AppError) as full:
        await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1",
            request=_request(seed, owner=ProbeCallOwner(probe_id=uuid.uuid4()), workload="PROBE"),
        )
    assert full.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 2 and int(fields["req"]) == 2


async def test_b221_quota_group_shared_tokens_and_key_capacity() -> None:
    tenant_id, seed = await _seed(key_max=4, group_max=2, tpm=100)
    service = ModelCapacityService(get_session_factory)
    first = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=60)
    )
    with pytest.raises(AppError) as over_tpm:
        await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=50)
        )
    assert over_tpm.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    second = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=40)
    )
    with pytest.raises(AppError) as over_inflight:
        await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=1)
        )
    assert over_inflight.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    group_fields = await _redis_fields(tenant_id, cap_group_key(tenant_id, seed.quota_group_id))
    assert int(group_fields["inflight"]) == 2
    for item in (first, second):
        await service.release_unsent(
            tenant_id=tenant_id,
            call_attempt_id=item.call_attempt_id,
            epoch=item.epoch,
            lease_owner=item.lease_owner,
            routing=item.routing,
        )
    group_fields = await _redis_fields(tenant_id, cap_group_key(tenant_id, seed.quota_group_id))
    assert int(group_fields["inflight"]) == 0 and int(group_fields["req"]) == 0


async def test_b221_expired_deadline_and_disabled_credential_never_reserve() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    expired = _request(seed, deadline=datetime.now(UTC) - timedelta(seconds=1))
    with pytest.raises(AppError) as err:
        await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=expired)
    assert err.value.code == ErrorCode.MODEL_WAIT_TIMEOUT

    disabled_tenant, disabled = await _seed(key_max=2, credential_enabled=False)
    with pytest.raises(AppError) as disabled_err:
        await service.reserve(
            tenant_id=disabled_tenant, lease_owner="rt-1", request=_request(disabled)
        )
    assert disabled_err.value.code == ErrorCode.MODEL_DISABLED
    assert await _evidence_count(tenant_id) == 0
    assert await _evidence_count(disabled_tenant) == 0


async def test_b01_concurrent_reserves_stop_at_key_capacity() -> None:
    tenant_id, seed = await _seed(key_max=3)
    service = ModelCapacityService(get_session_factory)
    results = await asyncio.gather(
        *(
            service.reserve(
                tenant_id=tenant_id, lease_owner=f"rt-{i}",
                request=_request(seed, owner=ProbeCallOwner(probe_id=uuid.uuid4())),
            )
            for i in range(12)
        ),
        return_exceptions=True,
    )
    ok = [item for item in results if not isinstance(item, BaseException)]
    rejected = [item for item in results if isinstance(item, AppError)]
    assert len(ok) == 3 and len(rejected) == 9
    assert all(item.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE for item in rejected)
    assert await _evidence_count(tenant_id) == 3
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 3
    for item in ok:
        await service.release_unsent(
            tenant_id=tenant_id,
            call_attempt_id=item.call_attempt_id,
            epoch=item.epoch,
            lease_owner=item.lease_owner,
            routing=item.routing,
        )
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 0


async def test_b01_release_unknown_retains_capacity_until_evidence() -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=100)
    )
    await service.mark_unknown(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=reservation.epoch,
        lease_owner="rt-1",
        routing=reservation.routing,
    )
    with pytest.raises(AppError) as blocked:
        await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed))
    assert blocked.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    with pytest.raises(AppError) as unsafe:
        await service.release_unsent(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            epoch=reservation.epoch,
            lease_owner="rt-1",
            routing=reservation.routing,
        )
    assert unsafe.value.code == ErrorCode.MODEL_CALL_OUTCOME_UNKNOWN
    proof = RemoteCompletionProof(
        kind="SERVER_HARD_TIMEOUT", reference="hard", completed_at=datetime.now(UTC)
    )
    settled = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=reservation.epoch, lease_owner="rt-1",
            outcome="FAILED", remote_completion=proof,
        ),
        routing=reservation.routing,
    )
    assert settled.state == "SETTLED" and settled.released is True
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 0
    lease = await default_model_control_store().get_lease_fields(
        tenant_id, reservation.call_attempt_id
    )
    assert lease is not None and lease["state"] == "SETTLED"
