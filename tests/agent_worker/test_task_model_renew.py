"""TASK-007: Worker Task model path renews via API-29 and stops at known lease validity."""

from __future__ import annotations

import asyncio
import socket
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
import uvicorn
from agent_runtime.model_control_support import (
    MemberSeed,
    future,
    insert_execution,
    ready_control,
    seed_member,
    seed_model,
)
from muad_agent_core.agent import RunnerCancelled
from muad_agent_core.model import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelRole,
    ModelUnavailableError,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import ModelCallEvidence
from muad_agent_runtime.main import app as runtime_app
from muad_agent_worker.application.agentic.model import (
    CapacityBoundProvider,
    CapacityModelPool,
    FrozenMember,
    ModelTarget,
)
from muad_agent_worker.infrastructure.console_credentials import (
    ResolvedCredentials,
    ResolvedModelCredential,
)
from muad_agent_worker.infrastructure.task_capacity_client import (
    CapacityUnavailable,
    TaskCapacityClient,
)
from muad_common import reset_settings_cache
from muad_contracts import TaskCapacityGrant, TaskCapacitySelection
from muad_contracts.model_control import cap_key_resource_key
from redis.asyncio import Redis

from agent_worker.conftest import TEST_INTERNAL_SERVICE_TOKEN

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _serve(app: Any):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)
        listener.close()


class _Credentials:
    def __init__(self, seed: MemberSeed) -> None:
        self._seed = seed

    async def resolve(self, **kwargs: Any) -> ResolvedCredentials:
        del kwargs
        return ResolvedCredentials(
            model=ResolvedModelCredential(
                model_id=self._seed.model_id,
                deployment_id=self._seed.deployment_id,
                credential_id=self._seed.credential_id,
                credential_revision=1,
                key_resource_id=self._seed.key_resource_id,
                quota_group_id=self._seed.quota_group_id,
                provider_key="openai",
                base_url="https://api.example.com/v1",
                api_key=self._seed.api_key,
            ),
            mcp_secrets={},
        )


class _SlowProvider:
    def __init__(self, delay: float) -> None:
        self._delay = delay
        self.cancelled = False
        self.calls = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        del request
        self.calls += 1
        try:
            await asyncio.sleep(self._delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return ModelResponse(
            content="done", finish_reason="stop", input_tokens=11, output_tokens=4
        )

    async def aclose(self) -> None:
        return None


async def _redis_fields(tenant_id: str, key: str) -> dict[str, str]:
    from muad_common import SharedSettings

    client = Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)
    try:
        return dict(await client.hgetall(key))
    finally:
        await client.aclose()


@pytest.mark.parametrize("with_image", [False, True])
async def test_worker_task_path_reserves_renews_and_settles_completion_evidence(
    request: pytest.FixtureRequest, with_image: bool,
) -> None:
    assert request.node.get_closest_marker("own_datastore") is None
    tenant_id = f"taskrenew-{uuid.uuid4().hex[:14]}"
    model_id = await seed_model(tenant_id)
    seed = await seed_member(tenant_id, model_id, max_inflight=2)
    actor = uuid.uuid4()
    execution_id = await insert_execution(tenant_id, actor_user_id=actor)
    await ready_control(tenant_id)
    reset_settings_cache()

    from agent_runtime.test_model_images import _part

    message = ModelMessage(ModelRole.USER, ("hello", _part(64, 8688)) if with_image else "hello")
    async with _serve(runtime_app) as url:
        client = TaskCapacityClient(url, service_token=TEST_INTERNAL_SERVICE_TOKEN)
        renew = AsyncMock(wraps=client.renew)
        client.renew = renew
        try:
            await _drive_renewal(client, seed, tenant_id, actor, execution_id, message)
            assert renew.await_count >= 1
        finally:
            await client.aclose()

    async with get_session_factory()() as session:
        query = sa.select(ModelCallEvidence).where(ModelCallEvidence.tenant_id == tenant_id)
        rows = (await session.scalars(query)).all()
    assert len(rows) == 1
    assert rows[0].owner_type == "TASK" and rows[0].task_actor_user_id == actor
    assert rows[0].state == "SETTLED" and rows[0].outcome == "SUCCEEDED"
    assert (rows[0].input_tokens, rows[0].output_tokens) == (11, 4)
    fields = await _redis_fields(tenant_id, cap_key_resource_key(tenant_id, seed.key_resource_id))
    assert int(fields["inflight"]) == 0 and int(fields["tokens"]) == 15


async def _drive_renewal(
    client: TaskCapacityClient, seed: MemberSeed, tenant_id: str, actor: uuid.UUID,
    execution_id: uuid.UUID, message: ModelMessage,
) -> None:
    async with httpx.AsyncClient() as http_client:
        inner = _SlowProvider(0.22)
        pool = CapacityModelPool(
            capacity=client,
            credentials=_Credentials(seed),  # type: ignore[arg-type]
            tenant_id=tenant_id,
            actor_user_id=actor,
            execution_id=execution_id,
            deadline_at=future(120),
            http_client=http_client,
            renew_interval_sec=0.03,
            provider_factory=lambda **kwargs: inner,  # type: ignore[arg-type,return-value]
        )
        target = ModelTarget(
            model_id=seed.model_id,
            model_name="gpt-4o-mini",
            protocol="OPENAI",
            params={},
            members=(FrozenMember(
                deployment_id=seed.deployment_id, credential_id=seed.credential_id, revision=1,
            ),),
        )
        provider = await pool.provider(target)
        request = ModelRequest(model_id=target.model_name, messages=(message,), max_tokens=32)
        response = await provider.complete(request)
        assert response.content == "done"
        assert inner.calls == 1


class _ExpiringPool:
    renew_interval_sec = 0.02

    def __init__(self) -> None:
        self.renew_calls = 0
        self.settle_calls: list[dict[str, Any]] = []
        member = FrozenMember(deployment_id=uuid.uuid4(), credential_id=uuid.uuid4(), revision=1)
        self.target = ModelTarget(uuid.uuid4(), "gpt-4o-mini", "OPENAI", {}, (member,))

    async def resolve(self, target: ModelTarget, member: FrozenMember) -> ResolvedCredentials:
        return ResolvedCredentials(ResolvedModelCredential(
            target.model_id, member.deployment_id, member.credential_id, member.revision,
            uuid.uuid4(), None, "openai", "https://example.invalid", "test",
        ), {})

    async def renew(self, grant: TaskCapacityGrant) -> TaskCapacityGrant:
        del grant
        self.renew_calls += 1
        raise CapacityUnavailable("unreachable")

    async def settle(self, grant: TaskCapacityGrant, **kwargs: Any) -> None:
        self.settle_calls.append({"grant": grant, **kwargs})


async def test_worker_await_with_lease_cancels_call_after_known_expiry() -> None:
    pool = _ExpiringPool()
    provider = CapacityBoundProvider(pool=pool, target=pool.target)  # type: ignore[arg-type]
    call = asyncio.create_task(asyncio.sleep(5))
    grant = TaskCapacityGrant(
        reservation_id=uuid.uuid4(),
        epoch=1,
        lease_until=datetime.now(UTC) + timedelta(milliseconds=180),
    )
    started = asyncio.get_running_loop().time()
    with pytest.raises(RunnerCancelled):
        await provider._await_with_lease(call, grant)  # noqa: SLF001
    elapsed = asyncio.get_running_loop().time() - started
    assert call.cancelled()
    assert elapsed < 1.0
    assert pool.renew_calls >= 1
    # repeated control failures do not extend the known lease
    assert elapsed >= 0.1


async def test_worker_complete_settles_unknown_when_renewal_expires() -> None:
    inner = _SlowProvider(5.0)

    class _CompletingPool(_ExpiringPool):
        renew_interval_sec = 0.02

        async def reserve(self, request, target, tokens):
            return TaskCapacitySelection(
                member_index=0,
                reservation_id=uuid.uuid4(),
                epoch=1,
                lease_until=datetime.now(UTC) + timedelta(milliseconds=150),
            )

        def provider_for(self, resolved, target):
            return inner

    real_pool = _CompletingPool()
    provider = CapacityBoundProvider(pool=real_pool, target=real_pool.target)  # type: ignore[arg-type]
    request = ModelRequest(
        model_id="gpt-4o-mini",
        messages=(ModelMessage(role=ModelRole.USER, content="hello"),),
        max_tokens=32,
    )
    with pytest.raises(RunnerCancelled):
        await provider.complete(request)
    assert inner.cancelled is True
    assert real_pool.settle_calls and real_pool.settle_calls[0]["outcome"] == "UNKNOWN"


class _HungRenewPool(_ExpiringPool):
    renew_interval_sec = 0.02

    def __init__(self) -> None:
        super().__init__()
        self.renew_cancelled = asyncio.Event()

    async def renew(self, grant: TaskCapacityGrant) -> TaskCapacityGrant:
        del grant
        self.renew_calls += 1
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            self.renew_cancelled.set()
            raise
        raise AssertionError("hung renew must be cancelled by lease deadline")


async def test_worker_await_with_lease_bounds_hung_renew() -> None:
    pool = _HungRenewPool()
    provider = CapacityBoundProvider(pool=pool, target=pool.target)  # type: ignore[arg-type]
    call = asyncio.create_task(asyncio.sleep(5))
    grant = TaskCapacityGrant(
        reservation_id=uuid.uuid4(),
        epoch=1,
        lease_until=datetime.now(UTC) + timedelta(milliseconds=180),
    )
    started = asyncio.get_running_loop().time()
    with pytest.raises(RunnerCancelled):
        await provider._await_with_lease(call, grant)  # noqa: SLF001
    elapsed = asyncio.get_running_loop().time() - started
    assert call.cancelled()
    assert pool.renew_cancelled.is_set(), "hung renew must be cancelled at lease expiry"
    assert elapsed < 1.0
    assert pool.renew_calls >= 1


async def test_worker_complete_outer_cancel_cancels_upstream_and_settles_unknown() -> None:
    inner = _SlowProvider(5.0)

    class _CompletingPool(_ExpiringPool):
        renew_interval_sec = 0.02

        async def reserve(self, request, target, tokens):
            return TaskCapacitySelection(
                member_index=0,
                reservation_id=uuid.uuid4(),
                epoch=1,
                lease_until=datetime.now(UTC) + timedelta(seconds=5),
            )

        def provider_for(self, resolved, target):
            return inner

    pool = _CompletingPool()
    provider = CapacityBoundProvider(pool=pool, target=pool.target)  # type: ignore[arg-type]
    request = ModelRequest(
        model_id="gpt-4o-mini",
        messages=(ModelMessage(role=ModelRole.USER, content="hello"),),
        max_tokens=32,
    )
    task = asyncio.create_task(provider.complete(request))
    for _ in range(200):
        if inner.calls:
            break
        await asyncio.sleep(0.01)
    assert inner.calls == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert inner.cancelled is True, "outer cancellation must cancel and await the upstream task"
    assert pool.settle_calls and pool.settle_calls[0]["outcome"] == "UNKNOWN"


async def test_worker_complete_expired_grant_settles_not_sent_without_provider_call() -> None:
    inner = _SlowProvider(5.0)

    class _ExpiredPool(_ExpiringPool):
        async def reserve(self, request, target, tokens):
            return TaskCapacitySelection(
                member_index=0,
                reservation_id=uuid.uuid4(),
                epoch=1,
                lease_until=datetime.now(UTC) - timedelta(milliseconds=1),
            )

        def provider_for(self, resolved, target):
            return inner

    pool = _ExpiredPool()
    provider = CapacityBoundProvider(pool=pool, target=pool.target)  # type: ignore[arg-type]
    request = ModelRequest(
        model_id="gpt-4o-mini",
        messages=(ModelMessage(role=ModelRole.USER, content="hello"),),
        max_tokens=32,
    )
    with pytest.raises(ModelUnavailableError):
        await provider.complete(request)
    assert inner.calls == 0
    assert pool.settle_calls and pool.settle_calls[0]["outcome"] == "NOT_SENT"
