"""TASK-007: reserve capacity boundaries, config FOR SHARE, PG-first settle and audit commit."""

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
from muad_agent_runtime.infrastructure.audit_writer import RuntimeAuditWriter
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.model_call_evidence import (
    EvidenceRejected,
    ModelCallEvidenceStore,
)
from muad_agent_runtime.infrastructure.model_control_store import (
    ModelControlUnavailable,
    ReserveGrant,
    ReserveSpec,
)
from muad_agent_runtime.infrastructure.models.runtime import (
    ModelCallEvidence,
    ModelInvocationAudit,
)
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.model_control import cap_group_key, cap_key_resource_key
from muad_contracts.model_pool import (
    ModelCallSettlement,
    ModelCapacityReservationRequest,
    ModelTokenUsage,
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
    seed_quota_group,
)

pytestmark = pytest.mark.integration


async def _seed(*, key_max: int = 2, group_max: int | None = None,
                rpm: int | None = None, tpm: int | None = None) -> tuple[str, MemberSeed]:
    tenant_id = f"rs-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    group_id = None
    if group_max is not None:
        group_id = await seed_quota_group(
            tenant_id, max_inflight=group_max, rpm=rpm, tpm=tpm
        )
    seed = await seed_member(
        tenant_id, model_id, max_inflight=key_max, quota_group_id=group_id
    )
    await ready_control(tenant_id)
    return tenant_id, seed


def _request(seed: MemberSeed, *, attempt: uuid.UUID | None = None,
             tokens: int = 64, deadline: datetime | None = None) -> ModelCapacityReservationRequest:
    return ModelCapacityReservationRequest(
        call_attempt_id=attempt or uuid.uuid4(),
        model_id=seed.model_id,
        deployment_id=seed.deployment_id,
        credential_id=seed.credential_id,
        credential_revision=1,
        key_resource_id=seed.key_resource_id,
        quota_group_id=seed.quota_group_id,
        owner=ProbeCallOwner(probe_id=uuid.uuid4()),
        workload="INTERACTIVE",
        deadline_at=deadline or future(120),
        reserved_tokens=tokens,
    )


async def _redis_fields(tenant_id: str, key: str) -> dict[str, str]:
    from muad_common import SharedSettings

    client = Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)
    try:
        return dict(await client.hgetall(key))
    finally:
        await client.aclose()


async def test_concurrent_reserves_never_exceed_key_capacity() -> None:
    tenant_id, seed = await _seed(key_max=3)
    service = ModelCapacityService(get_session_factory)
    results = await asyncio.gather(
        *(service.reserve(tenant_id=tenant_id, lease_owner=f"rt-{i}", request=_request(seed))
          for i in range(12)),
        return_exceptions=True,
    )
    ok = [item for item in results if not isinstance(item, BaseException)]
    failed = [item for item in results if isinstance(item, AppError)]
    assert len(ok) == 3, results
    assert len(failed) == 9
    assert all(item.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE for item in failed)
    async with get_session_factory()() as session:
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(ModelCallEvidence).where(
                ModelCallEvidence.tenant_id == tenant_id
            )
        )
    assert count == 3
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
    again = await service.reserve(tenant_id=tenant_id, lease_owner="rt-new", request=_request(seed))
    assert again.state == "ACTIVE"


async def test_quota_group_merges_keys_and_owners() -> None:
    tenant_id, first = await _seed(key_max=4, group_max=1)
    model_two = await seed_model(tenant_id)
    second = await seed_member(
        tenant_id, model_two, max_inflight=4, quota_group_id=first.quota_group_id
    )
    service = ModelCapacityService(get_session_factory)
    held = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(first)
    )
    with pytest.raises(AppError) as blocked:
        await service.reserve(tenant_id=tenant_id, lease_owner="rt-2", request=_request(second))
    assert blocked.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    fields = await _redis_fields(tenant_id, cap_group_key(tenant_id, first.quota_group_id))
    assert int(fields["inflight"]) == 1
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=held.call_attempt_id,
        epoch=held.epoch,
        lease_owner="rt-1",
        routing=held.routing,
    )
    other = await service.reserve(tenant_id=tenant_id, lease_owner="rt-2", request=_request(second))
    assert other.state == "ACTIVE"


async def test_tpm_rejects_tokens_over_limit() -> None:
    tenant_id, seed = await _seed(key_max=4, group_max=4, tpm=100)
    service = ModelCapacityService(get_session_factory)
    first = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=70)
    )
    with pytest.raises(AppError) as blocked:
        await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=40)
        )
    assert blocked.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=first.call_attempt_id,
        epoch=first.epoch,
        lease_owner="rt-1",
        routing=first.routing,
    )


async def test_reserve_config_for_share_waits_for_console_for_update() -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    engine = get_engine()
    async with engine.connect() as conn:
        transaction = await conn.begin()
        await conn.execute(
            text("SELECT id FROM control.model_credential WHERE id = :id FOR UPDATE"),
            {"id": seed.credential_id},
        )
        await conn.execute(
            text("UPDATE control.model_credential SET max_inflight = 1 WHERE id = :id"),
            {"id": seed.credential_id},
        )
        task = asyncio.create_task(
            service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed))
        )
        await asyncio.sleep(0.3)
        assert not task.done(), "reserve must wait for config row FOR SHARE"
        fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
        assert fields.get("inflight") in (None, "0")
        await transaction.commit()
    reservation = await asyncio.wait_for(task, timeout=5)
    assert reservation.state == "ACTIVE"
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == reservation.call_attempt_id)
        )
    assert row is not None and row.state == "ACTIVE"


async def test_settle_pg_commit_then_redis_failure_retries_idempotently(monkeypatch) -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=300)
    )
    proof = RemoteCompletionProof(
        kind="PROVIDER_CONFIRMED", reference="ok", completed_at=datetime.now(UTC)
    )
    settlement = ModelCallSettlement(
        epoch=reservation.epoch,
        lease_owner="rt-1",
        outcome="SUCCEEDED",
        usage=ModelTokenUsage(input_tokens=10, output_tokens=20),
        remote_completion=proof,
    )
    real_store = service._store()  # noqa: SLF001 - fault injection on Redis client seam
    original_settle = real_store.settle
    calls = {"n": 0}

    async def fail_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ModelControlUnavailable("injected")
        return await original_settle(*args, **kwargs)

    monkeypatch.setattr(real_store, "settle", fail_once)
    with pytest.raises(AppError) as failed:
        await service.settle(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            settlement=settlement,
            routing=reservation.routing,
        )
    assert failed.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == reservation.call_attempt_id)
        )
    assert row is not None and row.state == "SETTLED"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1, "Redis not settled yet after PG commit failure"

    retried = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=settlement,
        routing=reservation.routing,
    )
    assert retried.state == "SETTLED" and retried.released is True
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 0
    assert int(fields["tokens"]) == 30


async def test_pg_finalize_failure_keeps_redis_capacity(monkeypatch) -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed, tokens=64)
    )
    proof = RemoteCompletionProof(
        kind="PROVIDER_CONFIRMED", reference="ok", completed_at=datetime.now(UTC)
    )

    async def reject(self, session, request):
        raise EvidenceRejected("EVIDENCE_INVALID")

    monkeypatch.setattr(ModelCallEvidenceStore, "finalize", reject)
    with pytest.raises(AppError) as err:
        await service.settle(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            settlement=ModelCallSettlement(
                epoch=reservation.epoch,
                lease_owner="rt-1",
                outcome="SUCCEEDED",
                usage=ModelTokenUsage(input_tokens=1, output_tokens=1),
                remote_completion=proof,
            ),
            routing=reservation.routing,
        )
    assert err.value.code == ErrorCode.COMMON_VALIDATION_ERROR
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == reservation.call_attempt_id)
        )
    assert row is not None and row.state == "ACTIVE"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1


async def test_audit_callback_commits_with_evidence_or_rolls_back_both() -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    run_id = uuid.uuid4()
    actor_writer = RuntimeAuditWriter(
        tenant_id=tenant_id,
        run_id=run_id,
        task_id=None,
        conversation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        session_factory=get_session_factory,
    )
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    proof = RemoteCompletionProof(
        kind="PROVIDER_CONFIRMED", reference="ok", completed_at=datetime.now(UTC)
    )

    async def audit(session):
        await actor_writer.record_model_invocation(
            provider="probe",
            model="gpt-4o-mini",
            attempt=1,
            retry_reason=None,
            input_tokens=1,
            output_tokens=1,
            latency_ms=1,
            status="OK",
            audit_id=uuid.uuid4(),
            session=session,
        )

    settled = await service.settle(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        settlement=ModelCallSettlement(
            epoch=1,
            lease_owner="rt-1",
            outcome="SUCCEEDED",
            usage=ModelTokenUsage(input_tokens=1, output_tokens=1),
            remote_completion=proof,
        ),
        routing=reservation.routing,
        audit=audit,
    )
    assert settled.state == "SETTLED"
    async with get_session_factory()() as session:
        audit_count = await session.scalar(
            sa.select(sa.func.count()).select_from(ModelInvocationAudit).where(
                ModelInvocationAudit.run_id == run_id
            )
        )
    assert audit_count == 1

    # audit failure rolls back evidence terminal write and never settles Redis
    second = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )

    async def broken_audit(session):
        del session
        raise RuntimeError("audit down")

    with pytest.raises(RuntimeError):
        await service.settle(
            tenant_id=tenant_id,
            call_attempt_id=second.call_attempt_id,
            settlement=ModelCallSettlement(
                epoch=1,
                lease_owner="rt-1",
                outcome="SUCCEEDED",
                usage=ModelTokenUsage(input_tokens=1, output_tokens=1),
                remote_completion=proof,
            ),
            routing=second.routing,
            audit=broken_audit,
        )
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == second.call_attempt_id)
        )
    assert row is not None and row.state == "ACTIVE"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1


async def test_mark_unknown_pg_first_and_wrong_identity_no_change() -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    with pytest.raises(AppError) as fenced:
        await service.mark_unknown(
            tenant_id=tenant_id,
            call_attempt_id=reservation.call_attempt_id,
            epoch=2,
            lease_owner="rt-1",
            routing=reservation.routing,
        )
    assert fenced.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == reservation.call_attempt_id)
        )
    assert row is not None and row.state == "ACTIVE"
    lease = await default_model_control_store().get_lease_fields(
        tenant_id, reservation.call_attempt_id
    )
    assert lease is not None and lease["state"] == "ACTIVE"

    run_id = uuid.uuid4()
    actor_writer = RuntimeAuditWriter(
        tenant_id=tenant_id,
        run_id=run_id,
        task_id=None,
        conversation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        session_factory=get_session_factory,
    )

    async def audit(session):
        await actor_writer.record_model_invocation(
            provider="probe",
            model="gpt-4o-mini",
            attempt=1,
            retry_reason="LEASE_LOST",
            input_tokens=None,
            output_tokens=None,
            latency_ms=None,
            status="ERROR",
            audit_id=uuid.uuid4(),
            session=session,
        )

    unknown = await service.mark_unknown(
        tenant_id=tenant_id,
        call_attempt_id=reservation.call_attempt_id,
        epoch=1,
        lease_owner="rt-1",
        routing=reservation.routing,
        audit=audit,
    )
    assert unknown.state == "UNKNOWN" and unknown.released is False
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == reservation.call_attempt_id)
        )
        audit_count = await session.scalar(
            sa.select(sa.func.count()).select_from(ModelInvocationAudit).where(
                ModelInvocationAudit.run_id == run_id
            )
        )
    assert row is not None and row.state == "UNKNOWN"
    assert audit_count == 1
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1

async def test_replay_rejects_pg_unknown_while_redis_still_active() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    request = _request(seed, tokens=100)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=request
    )
    # 模拟 PG-first UNKNOWN 已提交、随后 Redis SETTLE 失败留下的正常故障窗口。
    async with get_session_factory()() as session:
        async with session.begin():
            await session.execute(
                sa.update(ModelCallEvidence)
                .where(ModelCallEvidence.id == reservation.call_attempt_id)
                .values(state="UNKNOWN")
            )
    with pytest.raises(AppError) as lost:
        await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=request
        )
    assert lost.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(
                ModelCallEvidence.id == reservation.call_attempt_id
            )
        )
    assert row is not None and row.state == "UNKNOWN"
    lease = await default_model_control_store().get_lease_fields(
        tenant_id, reservation.call_attempt_id
    )
    assert lease is not None and lease["state"] == "ACTIVE"
    fields = await _redis_fields(
        tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id)
    )
    assert int(fields["inflight"]) == 1 and int(fields["tokens"]) == 100


@pytest.mark.parametrize("reused", [False, True])
async def test_cancel_during_redis_reserve_releases_only_fresh_grant(
    monkeypatch: pytest.MonkeyPatch, reused: bool,
) -> None:
    tenant_id, seed = await _seed(key_max=1)
    store = default_model_control_store()
    service = ModelCapacityService(get_session_factory, redis_store=store)
    request = _request(seed)
    if reused:
        await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=request)
    reserved, reply = asyncio.Event(), asyncio.Event()
    original = store.reserve

    async def delayed(tenant: str, spec: ReserveSpec) -> ReserveGrant:
        grant = await original(tenant, spec)
        reserved.set()
        await reply.wait()
        return grant

    monkeypatch.setattr(store, "reserve", delayed)
    task = asyncio.create_task(service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=request))
    try:
        await asyncio.wait_for(reserved.wait(), 5)
        task.cancel()
    finally:
        reply.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == int(reused)
    async with get_session_factory()() as session:
        count = await session.scalar(
            sa.select(sa.func.count(ModelCallEvidence.id)).where(ModelCallEvidence.tenant_id == tenant_id)
        )
    assert count == int(reused)


async def test_reused_grant_cannot_create_first_evidence_or_release_winner_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, seed = await _seed(key_max=1)
    service = ModelCapacityService(get_session_factory)
    attempt = uuid.uuid4()
    request = _request(seed, attempt=attempt, tokens=64)
    first_insert = asyncio.Event()
    release_insert = asyncio.Event()
    original_insert = ModelCallEvidenceStore.insert

    async def paused_insert(self, session, record):
        if record.call_attempt_id == attempt:
            first_insert.set()
            await release_insert.wait()
        return await original_insert(self, session, record)

    monkeypatch.setattr(ModelCallEvidenceStore, "insert", paused_insert)
    first = asyncio.create_task(
        service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=request)
    )
    try:
        await asyncio.wait_for(first_insert.wait(), timeout=5)
        with pytest.raises(AppError) as pending:
            await service.reserve(
                tenant_id=tenant_id, lease_owner="rt-1", request=request
            )
        assert pending.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
        assert pending.value.data == {"reason": "EVIDENCE_PENDING"}
        async with get_session_factory()() as session:
            count = await session.scalar(
                sa.select(sa.func.count()).select_from(ModelCallEvidence).where(
                    ModelCallEvidence.tenant_id == tenant_id
                )
            )
        assert count == 0, "REUSED must not insert the first evidence row"
        fields = await _redis_fields(
            tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id)
        )
        assert int(fields["inflight"]) == 1, "pending replay must not release the winner"
        release_insert.set()
        winner = await asyncio.wait_for(first, timeout=5)
    finally:
        release_insert.set()
        if not first.done():
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
    assert winner.state == "ACTIVE" and winner.reused is False
    replayed = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=request
    )
    assert replayed.state == "ACTIVE" and replayed.reused is True
    assert replayed.reservation_id == winner.reservation_id
    async with get_session_factory()() as session:
        rows = list(
            await session.scalars(
                sa.select(ModelCallEvidence).where(ModelCallEvidence.tenant_id == tenant_id)
            )
        )
    assert len(rows) == 1 and rows[0].state == "ACTIVE"
    with pytest.raises(AppError) as blocked:
        await service.reserve(
            tenant_id=tenant_id,
            lease_owner="rt-c",
            request=_request(seed, tokens=64),
        )
    assert blocked.value.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
    released = await service.release_unsent(
        tenant_id=tenant_id,
        call_attempt_id=winner.call_attempt_id,
        epoch=winner.epoch,
        lease_owner=winner.lease_owner,
        routing=winner.routing,
    )
    assert released.released is True
    third = await service.reserve(
        tenant_id=tenant_id,
        lease_owner="rt-c",
        request=_request(seed, tokens=64),
    )
    assert third.state == "ACTIVE"


class _AckLostTransaction:
    def __init__(self, inner, state):
        self._inner = inner
        self._state = state

    async def __aenter__(self):
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None and self._state["arm"]:
            self._state["arm"] = False
            self._state["raised"] = True
            if self._state["mode"] == "rollback":
                await self._inner.__aexit__(RuntimeError, RuntimeError("commit failed"), None)
            else:
                await self._inner.__aexit__(None, None, None)
            raise RuntimeError("commit acknowledgement lost")
        return await self._inner.__aexit__(exc_type, exc, tb)


class _ProxySession:
    def __init__(self, inner, state):
        self._inner = inner
        self._state = state

    def begin(self):
        return _AckLostTransaction(self._inner.begin(), self._state)

    async def __aenter__(self):
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return await self._inner.__aexit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _ack_lost_provider(real_provider, state):
    def provider():
        maker = real_provider()

        def factory():
            return _ProxySession(maker(), state)

        return factory

    return provider


async def test_reserve_commit_ack_lost_after_commit_keeps_active_evidence_and_capacity() -> None:
    tenant_id, seed = await _seed(key_max=1)
    state = {"arm": True, "raised": False, "mode": "commit"}
    service = ModelCapacityService(_ack_lost_provider(get_session_factory, state))
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed)
    )
    assert state["raised"] is True
    assert reservation.state == "ACTIVE"
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.id == reservation.call_attempt_id)
        )
    assert row is not None and row.state == "ACTIVE"
    lease = await default_model_control_store().get_lease_fields(
        tenant_id, reservation.call_attempt_id
    )
    assert lease is not None and lease["state"] == "ACTIVE"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1


async def test_reserve_commit_ack_lost_confirmed_absent_retains_capacity() -> None:
    tenant_id, seed = await _seed(key_max=1)
    state = {"arm": True, "raised": False, "mode": "rollback"}
    service = ModelCapacityService(_ack_lost_provider(get_session_factory, state))
    request = _request(seed)
    with pytest.raises(RuntimeError, match="commit acknowledgement lost"):
        await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=request)
    async with get_session_factory()() as session:
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(ModelCallEvidence).where(
                ModelCallEvidence.tenant_id == tenant_id
            )
        )
    assert count == 0
    lease = await default_model_control_store().get_lease_fields(tenant_id, request.call_attempt_id)
    assert lease is not None and lease["state"] == "ACTIVE"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1, "ambiguous commit must retain Redis capacity for recovery"


async def test_reserve_commit_ack_lost_unverifiable_retains_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, seed = await _seed(key_max=1)
    state = {"arm": True, "raised": False, "mode": "commit"}
    service = ModelCapacityService(_ack_lost_provider(get_session_factory, state))
    original_replay = ModelCallEvidenceStore.replay_existing

    async def broken_verify(self, session, record):
        raise RuntimeError("verify unavailable")

    monkeypatch.setattr(ModelCallEvidenceStore, "replay_existing", broken_verify)
    with pytest.raises(RuntimeError, match="commit acknowledgement lost"):
        await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed))
    monkeypatch.setattr(ModelCallEvidenceStore, "replay_existing", original_replay)
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.tenant_id == tenant_id)
        )
    assert row is not None and row.state == "ACTIVE"
    lease = await default_model_control_store().get_lease_fields(tenant_id, row.id)
    assert lease is not None and lease["state"] == "ACTIVE"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1


async def test_replay_rejects_reserved_tokens_change() -> None:
    tenant_id, seed = await _seed(key_max=2)
    service = ModelCapacityService(get_session_factory)
    attempt = uuid.uuid4()
    base = _request(seed, attempt=attempt, tokens=100)
    reservation = await service.reserve(
        tenant_id=tenant_id, lease_owner="rt-1", request=base
    )
    changed = base.model_copy(update={"reserved_tokens": 10_000})
    with pytest.raises(AppError) as lost:
        await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=changed
        )
    assert lost.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(
                ModelCallEvidence.id == reservation.call_attempt_id
            )
        )
    assert row is not None and row.reserved_tokens == 100
    fields = await _redis_fields(
        tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id)
    )
    assert int(fields["inflight"]) == 1 and int(fields["tokens"]) == 100


class _DelayedCommitTransaction:
    def __init__(self, inner, state):
        self._inner = inner
        self._state = state

    async def __aenter__(self):
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None and self._state["arm"]:
            self._state["arm"] = False
            await asyncio.sleep(self._state["delay"])
        return await self._inner.__aexit__(exc_type, exc, tb)


class _DelayedCommitSession:
    def __init__(self, inner, state):
        self._inner = inner
        self._state = state

    def begin(self):
        return _DelayedCommitTransaction(self._inner.begin(), self._state)

    async def __aenter__(self):
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return await self._inner.__aexit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _delayed_commit_provider(real_provider, state):
    def provider():
        maker = real_provider()

        def factory():
            return _DelayedCommitSession(maker(), state)

        return factory

    return provider


async def test_reserve_commit_delay_past_lease_rejects_without_releasing_committed_grant() -> None:
    tenant_id, seed = await _seed(key_max=1)
    state = {"arm": True, "delay": 1.1}
    service = ModelCapacityService(
        _delayed_commit_provider(get_session_factory, state), lease_duration_sec=1
    )
    with pytest.raises(AppError) as expired:
        await service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=_request(seed))
    assert expired.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(ModelCallEvidence.tenant_id == tenant_id)
        )
    assert row is not None and row.state == "ACTIVE"
    lease = await default_model_control_store().get_lease_fields(tenant_id, row.id)
    assert lease is not None and lease["state"] == "ACTIVE"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1, "committed grant expiry must not settle NOT_SENT"


class _AfterCommitBarrierTransaction:
    def __init__(self, inner, state: dict[str, object]) -> None:
        self._inner = inner
        self._state = state

    async def __aenter__(self):
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            result = await self._inner.__aexit__(None, None, None)
            if self._state["armed"]:
                self._state["armed"] = False
                committed = self._state["committed"]
                resume = self._state["resume"]
                committed.set()  # type: ignore[attr-defined]
                await resume.wait()  # type: ignore[attr-defined]
            return result
        return await self._inner.__aexit__(exc_type, exc, tb)


class _AfterCommitBarrierSession:
    def __init__(self, inner, state: dict[str, object]) -> None:
        self._inner = inner
        self._state = state

    def begin(self):
        return _AfterCommitBarrierTransaction(self._inner.begin(), self._state)

    async def __aenter__(self):
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return await self._inner.__aexit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _after_commit_barrier_provider(committed: asyncio.Event, resume: asyncio.Event):
    real_provider = get_session_factory
    state: dict[str, object] = {"armed": True, "committed": committed, "resume": resume}

    def provider():
        maker = real_provider()

        def factory():
            return _AfterCommitBarrierSession(maker(), state)

        return factory

    return provider

@pytest.mark.parametrize("cancel", [False, True])
async def test_committed_grant_reused_then_original_exit_never_releases_peer_capacity(cancel: bool) -> None:
    tenant_id, seed = await _seed(key_max=1)
    committed = asyncio.Event()
    resume = asyncio.Event()
    service = ModelCapacityService(
        _after_commit_barrier_provider(committed, resume), lease_duration_sec=1
    )
    request = _request(seed, tokens=64)
    original = asyncio.create_task(
        service.reserve(tenant_id=tenant_id, lease_owner="rt-1", request=request)
    )
    try:
        await asyncio.wait_for(committed.wait(), timeout=5)
        peer = await service.reserve(
            tenant_id=tenant_id, lease_owner="rt-1", request=request
        )
        assert peer.state == "ACTIVE" and peer.reused is True
        if cancel:
            original.cancel()
            with pytest.raises(asyncio.CancelledError):
                await original
        else:
            await asyncio.sleep(1.1)
            resume.set()
            with pytest.raises(AppError) as expired:
                await original
            assert expired.value.code == ErrorCode.MODEL_CALL_LEASE_LOST
    finally:
        resume.set()
        if not original.done():
            original.cancel()
            await asyncio.gather(original, return_exceptions=True)
    lease = await default_model_control_store().get_lease_fields(
        tenant_id, request.call_attempt_id
    )
    assert lease is not None and lease["state"] == "ACTIVE"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1, "original request must not release a reused peer grant"
