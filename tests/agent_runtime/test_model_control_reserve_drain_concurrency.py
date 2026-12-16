"""TASK-007: real Runtime reserve/settle racing Console Redis live-index drain reader."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from muad_agent_runtime.application.model_capacity_service import ModelCapacityService
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import SharedSettings
from muad_console_platform.infrastructure.model_control_drain_reader import (
    ModelControlDrainReader,
    ModelControlDrainUnavailable,
)
from muad_contracts.model_pool import (
    ModelCallSettlement,
    ModelCapacityReservationRequest,
    ProbeCallOwner,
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


async def _seed(*, key_max: int = 2, group_max: int = 2) -> tuple[str, MemberSeed, uuid.UUID]:
    tenant_id = f"drain-{uuid.uuid4().hex[:16]}"
    model_id = await seed_model(tenant_id)
    group_id = await seed_quota_group(tenant_id, max_inflight=group_max)
    seed = await seed_member(
        tenant_id, model_id, max_inflight=key_max, quota_group_id=group_id
    )
    await ready_control(tenant_id)
    return tenant_id, seed, group_id


def _request(seed: MemberSeed, *, tokens: int = 32) -> ModelCapacityReservationRequest:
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
        deadline_at=future(120),
        reserved_tokens=tokens,
    )


async def test_runtime_reservations_race_console_drain_reader() -> None:
    tenant_id, seed, group_id = await _seed(key_max=2, group_max=2)
    client = Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)
    reader = ModelControlDrainReader(client)
    service = ModelCapacityService(get_session_factory)
    try:
        assert await reader.has_live_for_credential(tenant_id, seed.credential_id) is False
        assert await reader.has_live_for_group(tenant_id, group_id) is False

        async def reserve():
            try:
                return await service.reserve(
                    tenant_id=tenant_id, lease_owner="rt-drain", request=_request(seed)
                )
            except AppError as exc:
                assert exc.code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE
                return None

        async def poll() -> list[bool]:
            samples: list[bool] = []
            for _ in range(60):
                samples.append(await reader.has_live_for_credential(tenant_id, seed.credential_id))
                await asyncio.sleep(0.002)
            return samples

        reserve_results, samples = await asyncio.gather(
            asyncio.gather(*(reserve() for _ in range(8))), poll()
        )
        granted = [item for item in reserve_results if item is not None]
        assert len(granted) == 2
        assert any(samples), "Console drain must observe live Runtime reservations"
        assert await reader.has_live_for_credential(tenant_id, seed.credential_id) is True
        assert await reader.has_live_for_group(tenant_id, group_id) is True

        # UNKNOWN keeps both credential and group live; release only via evidence settle.
        unknown = await service.settle(
            tenant_id=tenant_id,
            call_attempt_id=granted[0].call_attempt_id,
            settlement=ModelCallSettlement(
                epoch=granted[0].epoch, lease_owner=granted[0].lease_owner, outcome="UNKNOWN"
            ),
            routing=granted[0].routing,
        )
        assert unknown.state == "UNKNOWN"
        assert await reader.has_live_for_credential(tenant_id, seed.credential_id) is True
        assert await reader.has_live_for_group(tenant_id, group_id) is True

        from muad_contracts.model_pool import RemoteCompletionProof

        proof = RemoteCompletionProof(
            kind="SERVER_HARD_TIMEOUT", reference="drain-hard-timeout",
            completed_at=datetime.now(UTC),
        )
        released = await service.settle(
            tenant_id=tenant_id,
            call_attempt_id=granted[0].call_attempt_id,
            settlement=ModelCallSettlement(
                epoch=granted[0].epoch, lease_owner=granted[0].lease_owner,
                outcome="FAILED", remote_completion=proof,
            ),
            routing=granted[0].routing,
        )
        assert released.state == "SETTLED" and released.released is True
        await service.release_unsent(
            tenant_id=tenant_id,
            call_attempt_id=granted[1].call_attempt_id,
            epoch=granted[1].epoch,
            lease_owner=granted[1].lease_owner,
            routing=granted[1].routing,
        )
        assert await reader.has_live_for_credential(tenant_id, seed.credential_id) is False
        assert await reader.has_live_for_group(tenant_id, group_id) is False
    finally:
        await client.aclose()


async def test_drain_reader_fails_closed_when_control_state_missing_or_recovering() -> None:
    tenant_id, seed, group_id = await _seed()
    client = Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True)
    reader = ModelControlDrainReader(client)
    try:
        missing = f"missing-{uuid.uuid4().hex[:12]}"
        with pytest.raises(ModelControlDrainUnavailable):
            await reader.has_live_for_credential(missing, seed.credential_id)
        # tenant meta exists but AUTO_RECOVERING (fresh state without rebuild finish)
        store = service_store()
        owner = "drain-recovery-owner"
        acquired = await store.leader_acquire(
            tenant_id,
            loop_name="model-control-recovery",
            scope="tenant",
            owner=owner,
            ttl_ms=30_000,
        )
        assert acquired.acquired is True
        state = await store.rebuild_begin(
            tenant_id, recovery_id="recover-test", owner=owner
        )
        assert state.state == "AUTO_RECOVERING"
        with pytest.raises(ModelControlDrainUnavailable):
            await reader.has_live_for_group(tenant_id, group_id)
    finally:
        await client.aclose()


def service_store():
    from muad_agent_runtime.application.model_capacity_service import default_model_control_store

    return default_model_control_store()
