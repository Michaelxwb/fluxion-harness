"""TASK-007: ModelControlService reserve/renew/settle with real PG + Redis."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.model_capacity_service import (
    ModelCapacityService,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_call_evidence import EvidenceRecord
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.model_pool import (
    ModelCallSettlement,
    ModelCapacityReservationRequest,
    ModelTokenUsage,
    ProbeCallOwner,
    RemoteCompletionProof,
)
from sqlalchemy import event

from agent_runtime.model_control_support import (
    MemberSeed,
    future,
    ready_control,
    seed_member,
    seed_model,
    seed_quota_group,
)

pytestmark = pytest.mark.integration
TENANT = f"ctrl-{uuid.uuid4().hex[:16]}"


async def _seed(*, key_max: int = 2, group_max: int | None = None) -> MemberSeed:
    model_id = await seed_model(TENANT)
    group_id = None
    if group_max is not None:
        group_id = await seed_quota_group(TENANT, max_inflight=group_max)
    return await seed_member(
        TENANT, model_id, max_inflight=key_max, quota_group_id=group_id
    )


async def _request(seed: MemberSeed, *, attempt: uuid.UUID | None = None,
                   tokens: int = 100, deadline: datetime | None = None,
                   owner=None, workload: str = "INTERACTIVE") -> ModelCapacityReservationRequest:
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
        deadline_at=deadline or future(),
        reserved_tokens=tokens,
    )


async def _evidence(attempt_id: uuid.UUID) -> ModelCallEvidence | None:
    async with get_session_factory()() as session:
        return await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == attempt_id)
        )


def _service(**kwargs) -> ModelCapacityService:
    return ModelCapacityService(get_session_factory, **kwargs)


async def test_reserve_commits_evidence_and_reuses_attempt_without_capacity() -> None:
    seed = await _seed(key_max=1)
    await ready_control(TENANT)
    service = _service()
    attempt = uuid.uuid4()
    base_request = await _request(seed, attempt=attempt)
    first = await service.reserve(
        tenant_id=TENANT, lease_owner="rt-1", request=base_request
    )
    assert first.reused is False and first.epoch == 1
    row = await _evidence(attempt)
    assert row is not None and row.state == "ACTIVE"
    assert row.reservation_id == first.reservation_id
    assert row.key_resource_id == seed.key_resource_id
    assert row.owner_type == "PROBE"

    replay = await service.reserve(
        tenant_id=TENANT, lease_owner="rt-1", request=base_request
    )
    assert replay.reused is True
    assert replay.reservation_id == first.reservation_id

    # capacity is full: another attempt is rejected, replay still works
    with pytest.raises(AppError) as full:
        await service.reserve(
            tenant_id=TENANT, lease_owner="rt-1", request=await _request(seed)
        )
    assert full.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    after_full = await _evidence(attempt)
    assert after_full is not None and after_full.state == row.state
    assert after_full.update_time == row.update_time

    # a later deadline cannot be used to extend a replayed attempt
    with pytest.raises(AppError) as changed:
        changed_request = base_request.model_copy(update={"deadline_at": future(600)})
        await service.reserve(
            tenant_id=TENANT,
            lease_owner="rt-1",
            request=changed_request,
        )
    assert changed.value.code == ErrorCode.MODEL_CALL_LEASE_LOST


async def test_reserve_checks_frozen_target_before_granting_capacity() -> None:
    seed = await _seed()
    await ready_control(TENANT)
    service = _service()
    for update, code in (
        ({"credential_id": uuid.uuid4()}, ErrorCode.COMMON_NOT_FOUND),
        ({"credential_revision": 2}, ErrorCode.MODEL_CREDENTIAL_CHANGED),
    ):
        request = (await _request(seed)).model_copy(update=update)
        with pytest.raises(AppError) as error:
            await service.reserve(tenant_id=TENANT, lease_owner="rt-1", request=request)
        assert error.value.code == code
        assert await _evidence(request.call_attempt_id) is None


async def test_reserve_rejects_disabled_and_expired_without_evidence() -> None:
    seed = await _seed(key_max=1)
    await ready_control(TENANT)
    service = _service()
    expired = await _request(seed, deadline=datetime.now(UTC) - timedelta(seconds=1))
    with pytest.raises(AppError) as err:
        await service.reserve(tenant_id=TENANT, lease_owner="rt-1", request=expired)
    assert err.value.code == ErrorCode.MODEL_WAIT_TIMEOUT

    await service.settle(
        tenant_id=TENANT,
        call_attempt_id=(await service.reserve(
            tenant_id=TENANT, lease_owner="rt-1", request=await _request(seed)
        )).call_attempt_id,
        settlement=ModelCallSettlement(epoch=1, lease_owner="rt-1", outcome="NOT_SENT"),
    )

    disabled_model = await seed_model(TENANT, model_enabled=False)
    disabled = await seed_member(TENANT, disabled_model, max_inflight=1)
    with pytest.raises(AppError) as disabled_err:
        await service.reserve(
            tenant_id=TENANT, lease_owner="rt-1", request=await _request(disabled)
        )
    assert disabled_err.value.code == ErrorCode.MODEL_DISABLED


async def test_renew_is_redis_only_and_fences_stale_holders(monkeypatch) -> None:
    seed = await _seed(key_max=2)
    await ready_control(TENANT)
    service = _service()
    deadline = future(300)
    reservation = await service.reserve(
        tenant_id=TENANT,
        lease_owner="rt-1",
        request=await _request(seed, deadline=deadline),
    )
    sql: list[str] = []
    async with get_session_factory()() as session:
        bind = session.bind.sync_engine

    def capture(_conn, _cursor, statement, *args):
        sql.append(statement)

    event.listen(bind, "before_cursor_execute", capture)
    try:
        renewed = await service.renew(
            tenant_id=TENANT,
            call_attempt_id=reservation.call_attempt_id,
            epoch=reservation.epoch,
            lease_owner="rt-1",
            deadline_at=deadline,
            routing=reservation.routing,
        )
    finally:
        event.remove(bind, "before_cursor_execute", capture)
    assert renewed.state == "ACTIVE"
    assert reservation.lease_until <= renewed.lease_until <= deadline
    assert not any("model_call_evidence" in statement for statement in sql)
    assert not any("task." in statement for statement in sql)

    for epoch, owner in ((2, "rt-1"), (1, "other")):
        with pytest.raises(AppError) as err:
            await service.renew(
                tenant_id=TENANT,
                call_attempt_id=reservation.call_attempt_id,
                epoch=epoch,
                lease_owner=owner,
                routing=reservation.routing,
            )
        assert err.value.code == ErrorCode.MODEL_CALL_LEASE_LOST

    # replay uses the stored deadline and cannot extend past it
    bigger = await service.renew(
        tenant_id=TENANT,
        call_attempt_id=reservation.call_attempt_id,
        epoch=1,
        lease_owner="rt-1",
        routing=reservation.routing,
    )
    assert bigger.lease_until <= deadline


async def test_settle_success_usage_failure_unknown_and_contradiction() -> None:
    seed = await _seed(key_max=1)
    await ready_control(TENANT)
    service = _service()
    first = await service.reserve(tenant_id=TENANT, lease_owner="rt-1",
                                  request=await _request(seed, tokens=400))
    proof = RemoteCompletionProof(kind="PROVIDER_CONFIRMED", reference="ok",
                                  completed_at=datetime.now(UTC))
    settled = await service.settle(
        tenant_id=TENANT,
        call_attempt_id=first.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=1, lease_owner="rt-1", outcome="SUCCEEDED",
            usage=ModelTokenUsage(input_tokens=40, output_tokens=60), remote_completion=proof,
        ),
        routing=first.routing,
    )
    assert settled.state == "SETTLED" and settled.released is True
    row = await _evidence(first.call_attempt_id)
    assert row is not None and row.state == "SETTLED"
    assert (row.input_tokens, row.output_tokens) == (40, 60)
    assert row.retention_until is not None

    # same settlement is idempotent, Redis not double-decremented
    repeat = await service.settle(
        tenant_id=TENANT,
        call_attempt_id=first.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=1, lease_owner="rt-1", outcome="SUCCEEDED",
            usage=ModelTokenUsage(input_tokens=40, output_tokens=60), remote_completion=proof,
        ),
        routing=first.routing,
    )
    assert repeat.state == "SETTLED" and repeat.released is False

    # contradictory result is rejected and PG stays unchanged
    with pytest.raises(AppError) as conflict:
        await service.settle(
            tenant_id=TENANT,
            call_attempt_id=first.call_attempt_id,
            settlement=ModelCallSettlement(epoch=1, lease_owner="rt-1", outcome="NOT_SENT"),
            routing=first.routing,
        )
    assert conflict.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    assert (await _evidence(first.call_attempt_id)).outcome == "SUCCEEDED"

    second = await service.reserve(tenant_id=TENANT, lease_owner="rt-1",
                                   request=await _request(seed))
    unknown = await service.settle(
        tenant_id=TENANT,
        call_attempt_id=second.call_attempt_id,
        settlement=ModelCallSettlement(epoch=1, lease_owner="rt-1", outcome="FAILED"),
        routing=second.routing,
    )
    assert unknown.state == "UNKNOWN" and unknown.released is False
    assert (await _evidence(second.call_attempt_id)).state == "UNKNOWN"

    # UNKNOWN cannot be claimed NOT_SENT by a public settle
    with pytest.raises(AppError) as unsafe:
        await service.settle(
            tenant_id=TENANT,
            call_attempt_id=second.call_attempt_id,
            settlement=ModelCallSettlement(epoch=1, lease_owner="rt-1", outcome="NOT_SENT"),
            routing=second.routing,
        )
    assert unsafe.value.code == ErrorCode.MODEL_CALL_OUTCOME_UNKNOWN
    assert (await _evidence(second.call_attempt_id)).state == "UNKNOWN"

    late_proof = RemoteCompletionProof(kind="SERVER_HARD_TIMEOUT", reference="hard",
                                       completed_at=datetime.now(UTC))
    late = await service.settle(
        tenant_id=TENANT,
        call_attempt_id=second.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=1, lease_owner="rt-1", outcome="FAILED", remote_completion=late_proof
        ),
        routing=second.routing,
    )
    assert late.state == "SETTLED" and late.released is True


async def test_settle_wrong_identity_does_not_mutate_pg() -> None:
    seed = await _seed(key_max=1)
    await ready_control(TENANT)
    service = _service()
    first = await service.reserve(tenant_id=TENANT, lease_owner="rt-1",
                                  request=await _request(seed))
    before = await _evidence(first.call_attempt_id)
    for settlement in (
        ModelCallSettlement(epoch=2, lease_owner="rt-1", outcome="NOT_SENT"),
        ModelCallSettlement(epoch=1, lease_owner="other", outcome="NOT_SENT"),
    ):
        with pytest.raises(AppError) as err:
            await service.settle(
                tenant_id=TENANT,
                call_attempt_id=first.call_attempt_id,
                settlement=settlement,
                routing=first.routing,
            )
        assert err.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    after = await _evidence(first.call_attempt_id)
    assert after is not None and before is not None
    assert after.state == before.state == "ACTIVE"
    assert after.outcome == before.outcome is None
    assert after.update_time == before.update_time


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_reserve_evidence_failure_releases_unsent_capacity(
    monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
) -> None:
    seed = await _seed(key_max=1)
    await ready_control(TENANT)
    service = _service()

    async def fail_insert(self, session, record: EvidenceRecord):
        raise error("boom")

    monkeypatch.setattr(
        "muad_agent_runtime.infrastructure.model_call_evidence.ModelCallEvidenceStore.insert",
        fail_insert,
    )
    with pytest.raises(error):
        await service.reserve(tenant_id=TENANT, lease_owner="rt-1",
                              request=await _request(seed))
    from muad_common import SharedSettings
    from muad_contracts.model_control import cap_key_resource_key
    from redis.asyncio import Redis

    client = Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)
    try:
        fields = await client.hgetall(cap_key_resource_key(TENANT, seed.key_resource_id))
    finally:
        await client.aclose()
    assert int(fields.get("inflight", "0")) == 0
