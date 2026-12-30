"""TASK-006: Redis 6.2.20 model-control Lua state machine (standalone)."""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
import redis.asyncio as redis_async
from muad_agent_runtime.infrastructure.model_control_lua import SCRIPTS
from muad_agent_runtime.infrastructure.model_control_store import (
    Candidate,
    ModelControlRedisStore,
    ModelControlRejected,
    RebuildCapUpdate,
    RebuildSeed,
    ReserveSpec,
    TombstoneCleanup,
)
from muad_contracts.model_control import (
    active_expiry_key,
    dispatch_key,
    lease_key,
    meta_key,
    redis_cluster_key_slot,
    reservation_key,
    settled_index_key,
    unknown_index_key,
)
from muad_contracts.model_pool import ModelTokenUsage

pytestmark = pytest.mark.integration


@pytest.fixture
async def redis_client():
    url = os.environ.get("REDIS_URL") or "redis://localhost:6379/0"
    client = redis_async.Redis.from_url(url, decode_responses=True)
    try:
        await client.ping()
        version = await client.info("server")
        assert str(version.get("redis_version", "")).startswith("6.2.")
    except Exception as exc:  # noqa: BLE001 - env blocked
        await client.aclose()
        pytest.fail(f"env_blocked: Redis 6.2.20 standalone unavailable: {exc}")
    try:
        yield client
    finally:
        await client.aclose()


def _tenant() -> str:
    return f"mc-{uuid.uuid4().hex}"


def _candidate(**changes: object) -> Candidate:
    values: dict[str, object] = {
        "deployment_id": uuid.uuid4(),
        "credential_id": uuid.uuid4(),
        "credential_revision": 1,
        "key_resource_id": uuid.uuid4(),
        "quota_group_id": None,
        "weight": 1,
        "enabled": True,
        "key_max_inflight": 2,
        "key_rpm": None,
        "key_tpm": None,
    }
    values.update(changes)
    return Candidate(**values)


def _spec(attempt: uuid.UUID, **changes: object) -> ReserveSpec:
    values: dict[str, object] = {
        "call_attempt_id": attempt,
        "reservation_id": uuid.uuid4(),
        "owner_type": "RUN",
        "owner_id": uuid.uuid4(),
        "task_actor_user_id": None,
        "workload": "INTERACTIVE",
        "model_id": uuid.uuid4(),
        "policy_hash": "c" * 64,
        "lease_owner": "runtime-a",
        "reserved_tokens": 128,
        "deadline_at": datetime.now(UTC) + timedelta(minutes=10),
        "lease_ttl_ms": 60_000,
        "candidates": (_candidate(),),
    }
    values.update(changes)
    return ReserveSpec(**values)


async def _acquire_recovery(store: ModelControlRedisStore, tenant: str, owner: str) -> None:
    acquired = await store.leader_acquire(
        tenant,
        loop_name="model-control-recovery",
        scope="tenant",
        owner=owner,
        ttl_ms=30_000,
    )
    assert acquired.acquired is True


async def _release_recovery(store: ModelControlRedisStore, tenant: str, owner: str) -> None:
    await store.leader_release(
        tenant, loop_name="model-control-recovery", scope="tenant", owner=owner
    )


async def _ready(client, tenant: str) -> ModelControlRedisStore:
    store = ModelControlRedisStore(client)
    owner = f"init-{uuid.uuid4().hex}"
    await _acquire_recovery(store, tenant, owner)
    try:
        state = await store.rebuild_begin(
            tenant, recovery_id=f"init-{uuid.uuid4().hex}", owner=owner
        )
        await store.rebuild_finish(
            tenant, gen=state.gen, recovery_id=state.recovery_id, owner=owner
        )
    finally:
        await _release_recovery(store, tenant, owner)
    return store


async def _cleanup(client, tenant: str) -> None:
    keys = [key async for key in client.scan_iter(match=f"muad:modelctl:{{{tenant}}}:*")]
    if keys:
        await client.delete(*keys)


async def test_fresh_control_is_auto_recovering_until_rebuild_finishes(redis_client) -> None:
    tenant = _tenant()
    store = ModelControlRedisStore(redis_client)
    with pytest.raises(ModelControlRejected) as exc:
        await store.reserve(tenant, _spec(uuid.uuid4()))
    assert exc.value.code == "CONTROL_RECOVERING"
    assert await redis_client.hget(meta_key(tenant), "control_state") == "AUTO_RECOVERING"
    owner = "owner-recover-1"
    await _acquire_recovery(store, tenant, owner)
    state = await store.rebuild_begin(tenant, recovery_id="recover-1", owner=owner)
    finish = await store.rebuild_finish(
        tenant, gen=state.gen, recovery_id="recover-1", owner=owner
    )
    assert finish.state == "READY"
    await _cleanup(redis_client, tenant)


async def test_reserve_reuses_attempt_caps_capacity_and_settles(redis_client) -> None:
    tenant = _tenant()
    store = await _ready(redis_client, tenant)
    candidate = _candidate(key_max_inflight=1)
    attempt = uuid.uuid4()
    spec = _spec(attempt, candidates=(candidate,))
    grant = await store.reserve(tenant, spec)
    assert grant.reused is False
    assert grant.routing.deployment_id == candidate.deployment_id
    keys = [
        meta_key(tenant),
        lease_key(tenant, attempt),
        reservation_key(tenant, grant.routing.reservation_id),
    ]
    assert len({redis_cluster_key_slot(key) for key in keys}) == 1
    reused = await store.reserve(tenant, spec)
    assert reused.reused is True
    assert reused.lease_until_ms == grant.lease_until_ms
    with pytest.raises(ModelControlRejected) as exc:
        await store.reserve(
            tenant,
            _spec(uuid.uuid4(), candidates=(candidate,)),
        )
    assert exc.value.code == "MODEL_CAPACITY_UNAVAILABLE"
    with pytest.raises(ModelControlRejected) as exc:
        await store.reserve(
            tenant,
            replace(spec, deadline_at=spec.deadline_at + timedelta(minutes=1)),
        )
    assert exc.value.code == "MODEL_CALL_LEASE_LOST"
    settled = await store.settle(
        tenant,
        call_attempt_id=attempt,
        epoch=1,
        lease_owner="runtime-a",
        outcome="NOT_SENT",
        reservation_id=grant.routing.reservation_id,
    )
    assert settled.released is True and settled.state == "SETTLED"
    duplicate = await store.settle(
        tenant,
        call_attempt_id=attempt,
        epoch=1,
        lease_owner="runtime-a",
        outcome="NOT_SENT",
        reservation_id=grant.routing.reservation_id,
    )
    assert duplicate.released is False and duplicate.idempotent is True
    await store.reserve(tenant, _spec(uuid.uuid4(), candidates=(candidate,)))
    await _cleanup(redis_client, tenant)


async def test_renew_unknown_public_reject_and_usage_settlement(redis_client) -> None:
    tenant = _tenant()
    store = await _ready(redis_client, tenant)
    candidate = _candidate(key_max_inflight=1)
    attempt = uuid.uuid4()
    grant = await store.reserve(
        tenant,
        _spec(attempt, candidates=(candidate,), lease_ttl_ms=5_000),
    )
    renewed = await store.renew(
        tenant,
        call_attempt_id=attempt,
        epoch=1,
        lease_owner="runtime-a",
        lease_ttl_ms=60_000,
        reservation_id=grant.routing.reservation_id,
    )
    assert renewed.lease_until_ms > grant.lease_until_ms
    with pytest.raises(ModelControlRejected) as exc:
        await store.renew(
            tenant,
            call_attempt_id=attempt,
            epoch=1,
            lease_owner="runtime-b",
            lease_ttl_ms=60_000,
            reservation_id=grant.routing.reservation_id,
        )
    assert exc.value.code == "MODEL_CALL_LEASE_LOST"
    unknown = await store.mark_unknown(
        tenant,
        call_attempt_id=attempt,
        epoch=1,
        lease_owner="runtime-a",
        reservation_id=grant.routing.reservation_id,
    )
    assert unknown.state == "UNKNOWN" and unknown.released is False
    assert await redis_client.zcard(unknown_index_key(tenant)) == 1
    with pytest.raises(ModelControlRejected) as exc:
        await store.reserve(tenant, _spec(uuid.uuid4(), candidates=(candidate,)))
    assert exc.value.code == "MODEL_CAPACITY_UNAVAILABLE"
    with pytest.raises(ModelControlRejected) as exc:
        await store.settle(
            tenant,
            call_attempt_id=attempt,
            epoch=1,
            lease_owner="runtime-a",
            outcome="NOT_SENT",
            reservation_id=grant.routing.reservation_id,
        )
    assert exc.value.code == "MODEL_CALL_OUTCOME_UNKNOWN"
    settled = await store.settle(
        tenant,
        call_attempt_id=attempt,
        epoch=1,
        lease_owner="runtime-a",
        outcome="SUCCEEDED",
        usage=ModelTokenUsage(input_tokens=100, output_tokens=10),
        retention_until_ms=int(datetime.now(UTC).timestamp() * 1000) + 60_000,
        reservation_id=grant.routing.reservation_id,
    )
    assert settled.released is True and settled.outcome == "SUCCEEDED"
    await store.reserve(tenant, _spec(uuid.uuid4(), candidates=(candidate,)))
    await _cleanup(redis_client, tenant)


async def test_sweep_reports_expired_active_and_cleans_expired_tombstone(redis_client) -> None:
    tenant = _tenant()
    store = await _ready(redis_client, tenant)
    attempt = uuid.uuid4()
    spec = _spec(attempt, lease_ttl_ms=20)
    grant = await store.reserve(tenant, spec)
    time.sleep(0.06)
    batch = await store.sweep_expired(tenant, limit=10)
    assert attempt in batch.expired_active
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    settled = await store.settle(
        tenant,
        call_attempt_id=attempt,
        epoch=1,
        lease_owner=spec.lease_owner,
        outcome="FAILED",
        usage=ModelTokenUsage(input_tokens=1, output_tokens=1),
        retention_until_ms=now_ms + 10,
        reservation_id=grant.routing.reservation_id,
    )
    assert settled.released is True
    time.sleep(0.03)
    cleanup = await store.sweep_expired(
        tenant,
        limit=10,
        cleanup=(TombstoneCleanup(attempt, grant.routing.reservation_id),),
    )
    assert attempt in cleanup.cleaned
    assert await redis_client.exists(lease_key(tenant, attempt)) == 0
    assert await redis_client.exists(reservation_key(tenant, grant.routing.reservation_id)) == 0
    assert await redis_client.zcard(settled_index_key(tenant)) == 0
    await _cleanup(redis_client, tenant)


async def test_rebuild_flow_rejects_old_recovery_and_restores_active(redis_client) -> None:
    tenant = _tenant()
    store = await _ready(redis_client, tenant)
    candidate = _candidate(key_max_inflight=1)
    attempt = uuid.uuid4()
    spec = _spec(attempt, candidates=(candidate,))
    grant = await store.reserve(tenant, spec)
    owner = "owner-recover-v2"
    await _acquire_recovery(store, tenant, owner)
    state = await store.rebuild_begin(
        tenant, recovery_id="recover-v2", owner=owner
    )
    assert state.state == "AUTO_RECOVERING"
    with pytest.raises(ModelControlRejected) as exc:
        await store.reserve(tenant, _spec(uuid.uuid4(), candidates=(candidate,)))
    assert exc.value.code == "CONTROL_RECOVERING"
    routing = grant.routing
    lease_fields = {
        "state": "ACTIVE",
        "epoch": "1",
        "owner_type": routing.owner_type,
        "owner_id": str(routing.owner_id),
        "task_actor_user_id": "",
        "workload": routing.workload,
        "reservation_id": str(routing.reservation_id),
        "deployment_id": str(routing.deployment_id),
        "credential_id": str(routing.credential_id),
        "credential_revision": str(routing.credential_revision),
        "key_resource_id": str(routing.key_resource_id),
        "quota_group_id": "",
        "reserved_tokens": str(spec.reserved_tokens),
        "issued_ms": str(grant.issued_ms),
        "lease_until_ms": str(grant.lease_until_ms),
        "deadline_ms": str(grant.deadline_ms),
        "lease_owner": spec.lease_owner,
    }
    window_start = (grant.issued_ms // 60_000) * 60_000
    seed = RebuildSeed(
        kind="ACTIVE",
        attempt_id=attempt,
        reservation_id=routing.reservation_id,
        routing=routing,
        lease_fields=lease_fields,
        lease_until_ms=grant.lease_until_ms,
        deadline_ms=grant.deadline_ms,
    )
    seed_time_ms = int(datetime.now(UTC).timestamp() * 1000)
    seeded = await store.rebuild_seed(
        tenant,
        gen=state.gen,
        recovery_id="recover-v2",
        owner=owner,
        batch_seq=1,
        seed_time_ms=seed_time_ms,
        seeds=(seed,),
    )
    assert seeded.applied == 1
    caps = await store.rebuild_caps(
        tenant,
        gen=state.gen,
        recovery_id="recover-v2",
        owner=owner,
        updates=(
            RebuildCapUpdate(
                scope="KEY",
                resource_id=routing.key_resource_id,
                inflight=1,
                req=1,
                tokens=spec.reserved_tokens,
                win_start_ms=window_start,
            ),
        ),
    )
    assert caps == 1
    with pytest.raises(ModelControlRejected):
        await store.rebuild_finish(
            tenant,
            gen=state.gen,
            recovery_id="old-id",
            owner=owner,
            expected_seeds=1,
            expected_batches=1,
            expected_caps=1,
        )
    finish = await store.rebuild_finish(
        tenant,
        gen=state.gen,
        recovery_id="recover-v2",
        owner=owner,
        expected_seeds=1,
        expected_batches=1,
        expected_caps=1,
    )
    assert finish.state == "READY"
    renewed = await store.renew(
        tenant,
        call_attempt_id=attempt,
        epoch=1,
        lease_owner=spec.lease_owner,
        lease_ttl_ms=30_000,
        reservation_id=routing.reservation_id,
    )
    assert renewed.state == "ACTIVE"
    await _cleanup(redis_client, tenant)


async def test_leader_compare_owner_and_disabled_candidate(redis_client) -> None:
    tenant = _tenant()
    store = await _ready(redis_client, tenant)
    assert (await store.leader_acquire(
        tenant, loop_name="cleanup", scope="all", owner="pod-a", ttl_ms=5_000
    )).acquired is True
    assert (await store.leader_acquire(
        tenant, loop_name="cleanup", scope="all", owner="pod-b", ttl_ms=5_000
    )).acquired is False
    assert (await store.leader_renew(
        tenant, loop_name="cleanup", scope="all", owner="pod-b", ttl_ms=5_000
    )).renewed is False
    assert (await store.leader_renew(
        tenant, loop_name="cleanup", scope="all", owner="pod-a", ttl_ms=5_000
    )).renewed is True
    assert (await store.leader_release(
        tenant, loop_name="cleanup", scope="all", owner="pod-a"
    )).released is True
    disabled = _candidate(enabled=False)
    with pytest.raises(ModelControlRejected) as exc:
        await store.reserve(tenant, _spec(uuid.uuid4(), candidates=(disabled,)))
    assert exc.value.code == "MODEL_DISABLED"
    await _cleanup(redis_client, tenant)


async def test_preload_scripts_evalsha_and_explicit_keys_contract(redis_client) -> None:
    tenant = _tenant()
    store = await _ready(redis_client, tenant)
    shas = await store.preload_scripts()
    assert set(shas) == set(SCRIPTS)
    grant = await store.reserve(tenant, _spec(uuid.uuid4()))
    dispatch = dispatch_key(
        tenant, grant.routing.model_id, grant.routing.policy_hash
    )
    assert await redis_client.exists(dispatch) == 1
    assert redis_cluster_key_slot(active_expiry_key(tenant)) == redis_cluster_key_slot(dispatch)
    await _cleanup(redis_client, tenant)


async def test_unknown_limit_and_internal_trusted_not_sent(redis_client) -> None:
    tenant = _tenant()
    store = await _ready(redis_client, tenant)
    candidate = _candidate(key_max_inflight=2)
    first = uuid.uuid4()
    grant = await store.reserve(tenant, _spec(first, candidates=(candidate,)))
    await store.mark_unknown(
        tenant,
        call_attempt_id=first,
        epoch=1,
        lease_owner="runtime-a",
        reservation_id=grant.routing.reservation_id,
    )
    with pytest.raises(ModelControlRejected) as exc:
        await store.reserve(
            tenant,
            _spec(uuid.uuid4(), candidates=(candidate,), unknown_limit=1),
        )
    assert exc.value.code == "MODEL_CAPACITY_UNAVAILABLE"
    assert exc.value.reason == "UNKNOWN_BACKLOG"
    settled = await store.settle(
        tenant,
        call_attempt_id=first,
        epoch=1,
        lease_owner="runtime-a",
        outcome="NOT_SENT",
        trusted_evidence=True,
        reservation_id=grant.routing.reservation_id,
    )
    assert settled.released is True and settled.outcome == "NOT_SENT"
    await _cleanup(redis_client, tenant)


@pytest.mark.parametrize(
    ("concurrent", "rpm", "tokens", "reason"), [
        (1, None, 256, "GROUP_BUSY"), (3, 1, 256, "GROUP_WINDOW"),
        (3, None, 255, "GROUP_WINDOW"), (1, 1, 127, "REQUEST_TOO_LARGE"), (3, None, 256, "KEY_BUSY"),
    ],
)
async def test_group_denial_precedes_key_and_separates_impossible_from_temporary(
    redis_client: redis_async.Redis, concurrent: int, rpm: int | None, tokens: int, reason: str,
) -> None:
    tenant = _tenant()
    store = await _ready(redis_client, tenant)
    member = _candidate(
        key_max_inflight=1, quota_group_id=uuid.uuid4(), group_max_inflight=concurrent,
        group_rpm=rpm, group_tpm=tokens,
    )
    try:
        if tokens >= 128:
            await store.reserve(tenant, _spec(uuid.uuid4(), candidates=(member,)))
        with pytest.raises(ModelControlRejected) as exc:
            await store.reserve(tenant, _spec(uuid.uuid4(), candidates=(member,)))
        assert exc.value.reason == reason
        if reason == "REQUEST_TOO_LARGE":
            await store.reserve(tenant, _spec(uuid.uuid4(), candidates=(member,), reserved_tokens=tokens))
        elif reason == "GROUP_WINDOW":
            fresh = replace(member, key_resource_id=uuid.uuid4())
            from muad_contracts.model_control import cap_group_key
            assert member.quota_group_id is not None
            await redis_client.hset(cap_group_key(tenant, member.quota_group_id), "win_start_ms", "0")
            await store.reserve(tenant, _spec(uuid.uuid4(), candidates=(fresh,)))
    finally:
        await _cleanup(redis_client, tenant)


async def test_pool_wide_denials_preserve_share_backlog_and_mixed_capacity(
    redis_client: redis_async.Redis,
) -> None:
    tenant = _tenant()
    store = await _ready(redis_client, tenant)
    full = _candidate(key_max_inflight=1)
    tiny = _candidate(quota_group_id=uuid.uuid4(), group_max_inflight=2, group_tpm=1)
    free = replace(full, key_max_inflight=2)
    try:
        await store.reserve(tenant, _spec(uuid.uuid4(), candidates=(full,)))
        clock, _ = await redis_client.time()
        cases = (
            (_spec(uuid.uuid4(), candidates=(tiny, full)), "POOL_BUSY"),
            (_spec(uuid.uuid4(), candidates=(full, tiny)), "POOL_BUSY"),
            (_spec(uuid.uuid4(), candidates=(free,), max_retained_attempts=1), "CONTROL_BACKLOG"),
            (_spec(uuid.uuid4(), candidates=(free,), workload="BACKGROUND", wait_since_ms=clock * 1000),
             "WORKLOAD_SHARE"),
        )
        for spec, reason in cases:
            with pytest.raises(ModelControlRejected) as exc:
                await store.reserve(tenant, spec)
            assert exc.value.reason == reason
        await store.reserve(tenant, replace(cases[-1][0], wait_since_ms=0))
    finally:
        await _cleanup(redis_client, tenant)
