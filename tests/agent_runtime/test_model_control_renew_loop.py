"""TASK-007: Runtime executor renew loop uses RENEW result, zero PG, bounded stop."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from muad_agent_core.model import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelRole,
    ModelUnavailableError,
)
from muad_agent_runtime.application.context_settings import PoolExecutionPolicy
from muad_agent_runtime.application.executor import (
    PoolCallScope,
    PooledModelProvider,
)
from muad_agent_runtime.application.model_allocator import ModelAllocation
from muad_agent_runtime.application.model_capacity_service import ModelCapacityService
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.model_config_reader import MemberRef
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.model_control import cap_key_resource_key
from muad_contracts.model_pool import (
    ModelCapacityReservationRequest,
    ProbeCallOwner,
    RunCallOwner,
    SelectedModelCredential,
)
from redis.asyncio import Redis
from sqlalchemy import event

from agent_runtime.model_control_support import (
    MemberSeed,
    future,
    ready_control,
    seed_member,
    seed_model,
)

pytestmark = pytest.mark.integration


async def _seed(*, lease_sec: int | None = None) -> tuple[str, MemberSeed]:
    tenant_id = f"renew-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    seed = await seed_member(tenant_id, model_id, max_inflight=2)
    await ready_control(tenant_id)
    return tenant_id, seed


def _policy() -> PoolExecutionPolicy:
    return PoolExecutionPolicy(
        dispatch_epoch_sec=60,
        input_estimate_multiplier=1.0,
        interactive_weight=8,
        background_weight=1,
        aging_interval_sec=30,
        model_wait_timeout_sec=5,
    )


def _model_request() -> ModelRequest:
    return ModelRequest(
        model_id="gpt-4o-mini",
        messages=(ModelMessage(role=ModelRole.USER, content="hello"),),
        temperature=0.0,
        max_tokens=32,
    )


class _Credentials:
    def __init__(self, credential: SelectedModelCredential) -> None:
        self._credential = credential
        self.calls = 0

    async def resolve_credentials(self, *, tenant_id: str, payload: dict, trace_id: str):
        del tenant_id, payload, trace_id
        self.calls += 1
        return {"model": self._credential.to_internal_payload()}


class _SlowProvider:
    def __init__(self, delay: float, response: ModelResponse | None = None) -> None:
        self._delay = delay
        self._response = response or ModelResponse(
            content="pong", finish_reason="stop", input_tokens=7, output_tokens=3
        )
        self.cancelled = False

    async def complete(self, request: ModelRequest) -> ModelResponse:
        del request
        try:
            await asyncio.sleep(self._delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return self._response

    async def aclose(self) -> None:
        return None


def _provider(
    *,
    tenant_id: str,
    seed: MemberSeed,
    service: ModelCapacityService,
    credentials: _Credentials,
    inner: _SlowProvider,
    heartbeat_sec: float = 0.02,
) -> PooledModelProvider:
    from muad_agent_runtime.application.model_allocator import ModelAllocator

    scope = PoolCallScope(
        tenant_id=tenant_id,
        model_id=seed.model_id,
        run_id=uuid.uuid4(),
        lease_owner="rt-renew",
        policy=_policy(),
        members=(MemberRef(seed.deployment_id, seed.credential_id, 1),),
        deadline_at=future(60),
        owner=RunCallOwner(run_id=uuid.uuid4()),
        workload="INTERACTIVE",
    )
    return PooledModelProvider(
        scope=scope,
        allocator=ModelAllocator(get_session_factory, capacity=service),
        capacity=service,
        credentials=credentials,  # type: ignore[arg-type]
        provider_factory=lambda credential: inner,  # type: ignore[arg-type]
        model="gpt-4o-mini",
        heartbeat_sec=heartbeat_sec,
    )


async def _redis_fields(tenant_id: str, key: str) -> dict[str, str]:
    from muad_common import SharedSettings

    client = Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)
    try:
        return dict(await client.hgetall(key))
    finally:
        await client.aclose()


async def test_real_pooled_provider_renews_and_settles_completion_evidence() -> None:
    tenant_id, seed = await _seed()
    service = ModelCapacityService(get_session_factory, lease_duration_sec=1)
    credential = SelectedModelCredential(
        model_id=seed.model_id,
        deployment_id=seed.deployment_id,
        credential_id=seed.credential_id,
        credential_revision=1,
        key_resource_id=seed.key_resource_id,
        quota_group_id=seed.quota_group_id,
        provider_key="openai",
        base_url="https://api.example.com/v1",
        api_key=seed.api_key,
    )
    credentials = _Credentials(credential)
    inner = _SlowProvider(0.25)
    provider = _provider(
        tenant_id=tenant_id,
        seed=seed,
        service=service,
        credentials=credentials,
        inner=inner,
    )
    renew_calls = {"count": 0}
    original_renew = service.renew

    async def counted_renew(*args, **kwargs):
        renew_calls["count"] += 1
        return await original_renew(*args, **kwargs)

    service.renew = counted_renew  # type: ignore[method-assign]
    response = await provider.complete(_model_request())
    assert response.content == "pong"
    assert renew_calls["count"] >= 1, "heartbeat must renew via RENEW Lua"
    assert credentials.calls == 1

    async with get_session_factory()() as session:
        rows = (await session.scalars(sa.select(ModelCallEvidence))).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.state == "SETTLED" and row.outcome == "SUCCEEDED"
    assert (row.input_tokens, row.output_tokens) == (7, 3)
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 0 and int(fields["tokens"]) == 10


async def test_renew_loop_updates_local_lease_and_never_queries_pg() -> None:
    tenant_id, seed = await _seed()
    service = ModelCapacityService(get_session_factory, lease_duration_sec=1)
    reservation = await service.reserve(
        tenant_id=tenant_id,
        lease_owner="rt-renew",
        request=ModelCapacityReservationRequest(
            call_attempt_id=uuid.uuid4(),
            model_id=seed.model_id,
            deployment_id=seed.deployment_id,
            credential_id=seed.credential_id,
            credential_revision=1,
            key_resource_id=seed.key_resource_id,
            quota_group_id=seed.quota_group_id,
            owner=ProbeCallOwner(probe_id=uuid.uuid4()),
            workload="INTERACTIVE",
            deadline_at=future(60),
            reserved_tokens=32,
        ),
    )
    allocation = ModelAllocation(
        reservation_id=reservation.reservation_id,
        call_attempt_id=reservation.call_attempt_id,
        lease_epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        state=reservation.state,
        issued_at=reservation.issued_at,
        lease_until=reservation.lease_until,
        reserved_tokens=reservation.reserved_tokens,
        reused=False,
        member=SimpleNamespace(
            deployment_id=seed.deployment_id,
            credential_id=seed.credential_id,
        ),  # type: ignore[arg-type]
        policy_hash="0" * 64,
        routing=reservation.routing,
    )
    provider = PooledModelProvider.__new__(PooledModelProvider)
    provider._scope = SimpleNamespace(  # noqa: SLF001
        tenant_id=tenant_id,
        run_id=uuid.uuid4(),
        deadline_at=future(60),
        lease_owner="rt-renew",
    )
    provider._capacity = service  # noqa: SLF001
    provider._heartbeat_sec = 0.03  # noqa: SLF001
    provider._provider_name = "test"  # noqa: SLF001
    provider._model = "gpt-4o-mini"  # noqa: SLF001

    statements: list[str] = []
    async with get_session_factory()() as session:
        bind = session.bind.sync_engine

    def capture(_conn, _cursor, statement, *args):
        del args
        statements.append(statement)

    event.listen(bind, "before_cursor_execute", capture)
    stop, lost = asyncio.Event(), asyncio.Event()
    try:
        task = asyncio.create_task(
            provider._renew_loop(allocation, stop=stop, lost=lost)  # noqa: SLF001
        )
        await asyncio.sleep(0.15)
        stop.set()
        await asyncio.wait_for(task, timeout=2)
    finally:
        event.remove(bind, "before_cursor_execute", capture)
    assert not lost.is_set()
    assert allocation.lease_until >= reservation.lease_until
    assert not any("model_call_evidence" in sql for sql in statements)
    assert not any("model_call_lease" in sql for sql in statements)


async def test_renew_loop_stops_when_control_unreachable_past_lease() -> None:
    tenant_id, seed = await _seed()
    service = ModelCapacityService(get_session_factory, lease_duration_sec=1)
    reservation = await service.reserve(
        tenant_id=tenant_id,
        lease_owner="rt-renew",
        request=ModelCapacityReservationRequest(
            call_attempt_id=uuid.uuid4(),
            model_id=seed.model_id,
            deployment_id=seed.deployment_id,
            credential_id=seed.credential_id,
            credential_revision=1,
            key_resource_id=seed.key_resource_id,
            quota_group_id=seed.quota_group_id,
            owner=ProbeCallOwner(probe_id=uuid.uuid4()),
            workload="INTERACTIVE",
            deadline_at=future(60),
            reserved_tokens=32,
        ),
    )
    allocation = ModelAllocation(
        reservation_id=reservation.reservation_id,
        call_attempt_id=reservation.call_attempt_id,
        lease_epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        state=reservation.state,
        issued_at=reservation.issued_at,
        lease_until=datetime.now(UTC) + timedelta(milliseconds=200),
        reserved_tokens=reservation.reserved_tokens,
        reused=False,
        member=SimpleNamespace(
            deployment_id=seed.deployment_id,
            credential_id=seed.credential_id,
        ),  # type: ignore[arg-type]
        policy_hash="0" * 64,
        routing=reservation.routing,
    )
    provider = PooledModelProvider.__new__(PooledModelProvider)
    provider._scope = SimpleNamespace(  # noqa: SLF001
        tenant_id=tenant_id,
        run_id=uuid.uuid4(),
        deadline_at=future(60),
        lease_owner="rt-renew",
    )
    provider._heartbeat_sec = 0.03  # noqa: SLF001
    provider._provider_name = "test"  # noqa: SLF001
    provider._model = "gpt-4o-mini"  # noqa: SLF001
    provider._capacity = SimpleNamespace(  # noqa: SLF001
        renew=lambda **kwargs: _raise_unavailable()
    )

    stop, lost = asyncio.Event(), asyncio.Event()
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(
        provider._renew_loop(allocation, stop=stop, lost=lost),  # noqa: SLF001
        timeout=1.5,
    )
    elapsed = asyncio.get_running_loop().time() - started
    assert lost.is_set()
    assert elapsed < 1.0, "bounded stop should follow known lease expiry, not wait forever"


async def _raise_unavailable() -> None:
    raise AppError(ErrorCode.MODEL_CAPACITY_UNAVAILABLE)


async def test_send_cancels_provider_when_renew_control_expires() -> None:
    tenant_id, seed = await _seed()
    service = ModelCapacityService(get_session_factory, lease_duration_sec=1)
    credential = SelectedModelCredential(
        model_id=seed.model_id,
        deployment_id=seed.deployment_id,
        credential_id=seed.credential_id,
        credential_revision=1,
        key_resource_id=seed.key_resource_id,
        quota_group_id=seed.quota_group_id,
        provider_key="openai",
        base_url="https://api.example.com/v1",
        api_key=seed.api_key,
    )
    inner = _SlowProvider(5.0)
    provider = _provider(
        tenant_id=tenant_id,
        seed=seed,
        service=service,
        credentials=_Credentials(credential),
        inner=inner,
        heartbeat_sec=0.03,
    )

    async def unavailable(**kwargs):
        del kwargs
        raise AppError(ErrorCode.MODEL_CAPACITY_UNAVAILABLE)

    service.renew = unavailable  # type: ignore[method-assign]
    started = asyncio.get_running_loop().time()
    with pytest.raises(ModelUnavailableError):
        await provider.complete(_model_request())
    elapsed = asyncio.get_running_loop().time() - started
    assert inner.cancelled is True
    assert elapsed < 2.0
    async with get_session_factory()() as session:
        row = await session.scalar(sa.select(ModelCallEvidence))
    assert row is not None and row.state == "UNKNOWN"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 1


async def test_renew_loop_timeout_marks_lease_lost_and_cancels_hung_renew() -> None:
    tenant_id, seed = await _seed()
    service = ModelCapacityService(get_session_factory, lease_duration_sec=1)
    reservation = await service.reserve(
        tenant_id=tenant_id,
        lease_owner="rt-renew",
        request=ModelCapacityReservationRequest(
            call_attempt_id=uuid.uuid4(),
            model_id=seed.model_id,
            deployment_id=seed.deployment_id,
            credential_id=seed.credential_id,
            credential_revision=1,
            key_resource_id=seed.key_resource_id,
            quota_group_id=seed.quota_group_id,
            owner=ProbeCallOwner(probe_id=uuid.uuid4()),
            workload="INTERACTIVE",
            deadline_at=future(60),
            reserved_tokens=32,
        ),
    )
    allocation = ModelAllocation(
        reservation_id=reservation.reservation_id,
        call_attempt_id=reservation.call_attempt_id,
        lease_epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        state=reservation.state,
        issued_at=reservation.issued_at,
        lease_until=datetime.now(UTC) + timedelta(milliseconds=200),
        reserved_tokens=reservation.reserved_tokens,
        reused=False,
        member=SimpleNamespace(
            deployment_id=seed.deployment_id,
            credential_id=seed.credential_id,
        ),  # type: ignore[arg-type]
        policy_hash="0" * 64,
        routing=reservation.routing,
    )
    provider = PooledModelProvider.__new__(PooledModelProvider)
    provider._scope = SimpleNamespace(  # noqa: SLF001
        tenant_id=tenant_id,
        run_id=uuid.uuid4(),
        deadline_at=future(60),
        lease_owner="rt-renew",
    )
    provider._heartbeat_sec = 0.03  # noqa: SLF001
    provider._provider_name = "test"  # noqa: SLF001
    provider._model = "gpt-4o-mini"  # noqa: SLF001
    renew_cancelled = asyncio.Event()

    async def hung_renew(**kwargs):
        del kwargs
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            renew_cancelled.set()
            raise

    provider._capacity = SimpleNamespace(renew=hung_renew)  # noqa: SLF001
    stop, lost = asyncio.Event(), asyncio.Event()
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(
        provider._renew_loop(allocation, stop=stop, lost=lost),  # noqa: SLF001
        timeout=1.5,
    )
    elapsed = asyncio.get_running_loop().time() - started
    assert lost.is_set()
    assert renew_cancelled.is_set(), "timeout must cancel the hung renew call"
    assert elapsed < 1.0


async def test_send_expired_lease_does_not_call_provider_and_releases_unsent() -> None:
    tenant_id, seed = await _seed()
    service = ModelCapacityService(get_session_factory, lease_duration_sec=1)
    reservation = await service.reserve(
        tenant_id=tenant_id,
        lease_owner="rt-renew",
        request=ModelCapacityReservationRequest(
            call_attempt_id=uuid.uuid4(),
            model_id=seed.model_id,
            deployment_id=seed.deployment_id,
            credential_id=seed.credential_id,
            credential_revision=1,
            key_resource_id=seed.key_resource_id,
            quota_group_id=seed.quota_group_id,
            owner=ProbeCallOwner(probe_id=uuid.uuid4()),
            workload="INTERACTIVE",
            deadline_at=future(60),
            reserved_tokens=32,
        ),
    )
    allocation = ModelAllocation(
        reservation_id=reservation.reservation_id,
        call_attempt_id=reservation.call_attempt_id,
        lease_epoch=reservation.epoch,
        lease_owner=reservation.lease_owner,
        state=reservation.state,
        issued_at=reservation.issued_at,
        lease_until=datetime.now(UTC) - timedelta(milliseconds=1),
        reserved_tokens=reservation.reserved_tokens,
        reused=False,
        member=SimpleNamespace(
            deployment_id=seed.deployment_id,
            credential_id=seed.credential_id,
        ),  # type: ignore[arg-type]
        policy_hash="0" * 64,
        routing=reservation.routing,
    )

    class _NeverProvider:
        called = False

        async def complete(self, request):
            del request
            self.called = True
            raise AssertionError("expired lease must not reach provider")

        async def aclose(self) -> None:
            return None

    inner = _NeverProvider()
    provider = _provider(
        tenant_id=tenant_id,
        seed=seed,
        service=service,
        credentials=SimpleNamespace(),  # type: ignore[arg-type]
        inner=inner,  # type: ignore[arg-type]
    )
    with pytest.raises(ModelUnavailableError):
        await provider._send(  # noqa: SLF001
            SimpleNamespace(allocation=allocation, credential=SimpleNamespace()),
            _model_request(),
            None,
            SimpleNamespace(closed=False, value=False),
        )
    assert inner.called is False
    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ModelCallEvidence).where(
                ModelCallEvidence.id == reservation.call_attempt_id
            )
        )
    assert row is not None
    assert row.state == "SETTLED" and row.outcome == "NOT_SENT"
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 0


async def test_send_expired_reused_allocation_does_not_release_capacity() -> None:
    class _FakeCapacity:
        def __init__(self) -> None:
            self.release_calls = 0
            self.unknown_calls = 0

        async def release_unsent(self, **kwargs):
            del kwargs
            self.release_calls += 1

        async def mark_unknown(self, **kwargs):
            del kwargs
            self.unknown_calls += 1

    fake = _FakeCapacity()
    provider = PooledModelProvider.__new__(PooledModelProvider)
    provider._scope = SimpleNamespace(  # noqa: SLF001
        tenant_id="t",
        run_id=uuid.uuid4(),
        deadline_at=future(60),
        lease_owner="rt-renew",
    )
    provider._audit_writer = None  # noqa: SLF001
    provider._capacity = fake  # type: ignore[assignment]  # noqa: SLF001

    def _unexpected_factory(credential):
        del credential
        raise AssertionError("expired reused allocation must not create provider")

    provider._provider_factory = _unexpected_factory  # type: ignore[assignment]  # noqa: SLF001
    allocation = ModelAllocation(
        reservation_id=uuid.uuid4(),
        call_attempt_id=uuid.uuid4(),
        lease_epoch=1,
        lease_owner="rt-renew",
        state="ACTIVE",
        issued_at=datetime.now(UTC) - timedelta(seconds=2),
        lease_until=datetime.now(UTC) - timedelta(milliseconds=1),
        reserved_tokens=32,
        reused=True,
        member=SimpleNamespace(deployment_id=uuid.uuid4(), credential_id=uuid.uuid4()),  # type: ignore[arg-type]
        policy_hash="0" * 64,
        routing=None,
    )
    with pytest.raises(ModelUnavailableError):
        await provider._send(  # noqa: SLF001
            SimpleNamespace(allocation=allocation, credential=SimpleNamespace()),
            _model_request(),
            None,
            SimpleNamespace(closed=False, value=False),
        )
    assert fake.release_calls == 0
    assert fake.unknown_calls == 0
