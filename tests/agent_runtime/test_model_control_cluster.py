"""TASK-006: model-control scripts on a real Redis 6.2.20 Cluster (explicit same-slot KEYS)."""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from muad_agent_runtime.infrastructure.model_control_lua import SCRIPTS
from muad_agent_runtime.infrastructure.model_control_store import (
    Candidate,
    ModelControlRedisStore,
    ModelControlRejected,
    ReserveSpec,
)
from muad_common.redis_client import split_cluster_seeds
from muad_contracts.model_control import (
    active_expiry_key,
    lease_key,
    meta_key,
    redis_cluster_key_slot,
    reservation_key,
    settled_index_key,
)
from redis.asyncio.cluster import ClusterNode, RedisCluster
from redis.exceptions import RedisClusterException, RedisError

pytestmark = pytest.mark.integration


def _cluster_nodes() -> list[ClusterNode]:
    raw = os.environ.get("MUAD_CLUSTER_SEEDS", "127.0.0.1:6391,127.0.0.1:6392,127.0.0.1:6393")
    nodes = []
    for item in split_cluster_seeds(raw):
        host, _, port = item.rpartition(":")
        nodes.append(ClusterNode(host or "127.0.0.1", int(port)))
    return nodes


@pytest.fixture
async def cluster_client():
    client = RedisCluster(
        startup_nodes=_cluster_nodes(),
        require_full_coverage=False,
        decode_responses=True,
        socket_timeout=3,
        socket_connect_timeout=2,
    )
    try:
        await client.ping()
        info = await client.info("server")
        assert str(info.get("redis_version", "")).startswith("6.2.")
    except (RedisError, RedisClusterException, OSError, AssertionError) as exc:
        await client.aclose()
        pytest.skip(f"Redis Cluster unavailable locally/CI shard: {type(exc).__name__}: {exc}")
    try:
        yield client
    finally:
        await client.aclose()


def _spec(attempt: uuid.UUID) -> ReserveSpec:
    return ReserveSpec(
        call_attempt_id=attempt,
        reservation_id=uuid.uuid4(),
        owner_type="RUN",
        owner_id=uuid.uuid4(),
        task_actor_user_id=None,
        workload="INTERACTIVE",
        model_id=uuid.uuid4(),
        policy_hash="d" * 64,
        lease_owner="runtime-cluster",
        reserved_tokens=64,
        deadline_at=datetime.now(UTC) + timedelta(minutes=10),
        lease_ttl_ms=60_000,
        candidates=(
            Candidate(
                deployment_id=uuid.uuid4(),
                credential_id=uuid.uuid4(),
                credential_revision=1,
                key_resource_id=uuid.uuid4(),
                quota_group_id=None,
                weight=1,
                enabled=True,
                key_max_inflight=2,
            ),
        ),
    )


async def _initialize_cluster(store: ModelControlRedisStore, tenant: str) -> None:
    shas = await store.preload_scripts()
    assert set(shas) == set(SCRIPTS)
    owner = "cluster-init-leader"
    acquired = await store.leader_acquire(
        tenant,
        loop_name="model-control-recovery",
        scope="tenant",
        owner=owner,
        ttl_ms=30_000,
    )
    assert acquired.acquired is True
    state = await store.rebuild_begin(
        tenant, recovery_id="cluster-init", owner=owner
    )
    await store.rebuild_finish(
        tenant, gen=state.gen, recovery_id="cluster-init", owner=owner
    )
    assert await store.control_needs_recovery(tenant) is False


async def test_cluster_reserve_renew_settle_uses_same_slot_explicit_keys(
    cluster_client: RedisCluster,
) -> None:
    tenant = f"mcc-{uuid.uuid4().hex}"
    store = ModelControlRedisStore(cluster_client)
    await _initialize_cluster(store, tenant)
    attempt = uuid.uuid4()
    spec = _spec(attempt)
    grant = await store.reserve(tenant, spec)
    full = replace(spec.candidates[0], key_max_inflight=1)
    limit = replace(full, quota_group_id=uuid.uuid4(), group_max_inflight=1, group_tpm=1)
    for candidate, reason in ((full, "KEY_BUSY"), (limit, "REQUEST_TOO_LARGE")):
        with pytest.raises(ModelControlRejected) as exc:
            await store.reserve(tenant, replace(_spec(uuid.uuid4()), candidates=(candidate,)))
        assert exc.value.reason == reason
    keys = (
        meta_key(tenant),
        lease_key(tenant, attempt),
        reservation_key(tenant, grant.routing.reservation_id),
        active_expiry_key(tenant),
        settled_index_key(tenant),
    )
    assert len({redis_cluster_key_slot(key) for key in keys}) == 1
    renewed = await store.renew(
        tenant,
        call_attempt_id=attempt,
        epoch=1,
        lease_owner=spec.lease_owner,
        lease_ttl_ms=30_000,
        reservation_id=grant.routing.reservation_id,
    )
    assert renewed.state == "ACTIVE"
    settled = await store.settle(
        tenant,
        call_attempt_id=attempt,
        epoch=1,
        lease_owner=spec.lease_owner,
        outcome="FAILED",
        retention_until_ms=int(datetime.now(UTC).timestamp() * 1000) + 60_000,
        reservation_id=grant.routing.reservation_id,
    )
    assert settled.released is True
    # All keys share one tenant slot.
    await cluster_client.delete(*keys)
