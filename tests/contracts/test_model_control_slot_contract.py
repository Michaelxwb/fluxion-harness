"""TASK-002: model-control Redis keys share one tenant hash tag / CRC16 slot."""

from __future__ import annotations

from uuid import uuid4

import pytest
from muad_contracts.model_control import (
    MODEL_CONTROL_KEY_PREFIX,
    WAKE_CHANNELS,
    WAKEUP_CHANNEL_RUNTIME_EVENTS,
    WAKEUP_CHANNEL_TASK,
    active_expiry_key,
    cap_group_key,
    cap_key,
    cap_key_resource_key,
    dispatch_key,
    leader_key,
    lease_key,
    live_cred_key,
    live_group_key,
    meta_key,
    parse_model_control_key,
    rebuild_key_inventory,
    recovery_key,
    recovery_leader_key,
    redis_cluster_key_slot,
    reservation_key,
    settled_index_key,
    unknown_index_key,
    validate_script_keys,
    wake_channels,
    workload_key,
)
from redis.crc import key_slot

pytestmark = pytest.mark.unit
TENANT = "tenant-a"
OTHER = "tenant-b"
MODEL = uuid4()
DEPLOYMENT = uuid4()
ATTEMPT = uuid4()
RESERVATION = uuid4()
KEY_RESOURCE = uuid4()
QUOTA_GROUP = uuid4()
CREDENTIAL = uuid4()
POLICY_HASH = "b" * 64


def _keys(tenant: str = TENANT) -> tuple[tuple[str, str], ...]:
    return (
        ("meta", meta_key(tenant)),
        ("cap:KEY", cap_key(tenant, "KEY", KEY_RESOURCE)),
        ("cap:GROUP", cap_group_key(tenant, QUOTA_GROUP)),
        ("dispatch", dispatch_key(tenant, MODEL, POLICY_HASH)),
        ("lease", lease_key(tenant, ATTEMPT)),
        ("reservation", reservation_key(tenant, RESERVATION)),
        ("active:expiry", active_expiry_key(tenant)),
        ("workload", workload_key(tenant, DEPLOYMENT, "INTERACTIVE")),
        ("live:cred", live_cred_key(tenant, CREDENTIAL)),
        ("live:group", live_group_key(tenant, QUOTA_GROUP)),
        ("unknown:index", unknown_index_key(tenant)),
        ("settled:index", settled_index_key(tenant)),
        ("leader", leader_key(tenant, "model-control-recovery", "tenant")),
        ("recovery", recovery_key(tenant)),
        ("recovery_leader", recovery_leader_key(tenant)),
    )


def test_all_model_control_keys_share_same_hash_tag_and_redis_crc16_slot() -> None:
    for tenant in (TENANT, OTHER):
        pairs = _keys(tenant)
        keys = [key for _, key in pairs]
        slots = {redis_cluster_key_slot(key) for key in keys}
        assert slots == {key_slot(keys[0].encode())}
        assert redis_cluster_key_slot(meta_key("tenant-x")) == 10639
        for _, key in pairs:
            assert key.startswith(f"{MODEL_CONTROL_KEY_PREFIX}{{{tenant}}}:")
            parsed_tenant, parsed_kind = parse_model_control_key(key)
            assert parsed_tenant == tenant
            assert parsed_kind in {
                "meta",
                "cap:KEY",
                "cap:GROUP",
                "dispatch",
                "lease",
                "reservation",
                "active:expiry",
                "workload",
                "live:cred",
                "live:group",
                "unknown:index",
                "settled:index",
                "leader",
                "recovery",
            }


def test_validate_script_keys_accepts_explicit_same_slot_and_rejects_unknown_or_duplicate() -> None:
    keys = [meta_key(TENANT), lease_key(TENANT, ATTEMPT), active_expiry_key(TENANT)]
    assert validate_script_keys(keys, tenant_id=TENANT) == tuple(keys)
    with pytest.raises(ValueError, match="duplicates"):
        validate_script_keys([keys[0], keys[0]], tenant_id=TENANT)
    with pytest.raises(ValueError, match="empty"):
        validate_script_keys([], tenant_id=TENANT)
    with pytest.raises(ValueError, match="unknown"):
        validate_script_keys(
            [meta_key(TENANT), f"{MODEL_CONTROL_KEY_PREFIX}{{{TENANT}}}:bogus"],
            tenant_id=TENANT,
        )
    with pytest.raises(ValueError, match="cross tenant"):
        validate_script_keys([meta_key(TENANT), meta_key(OTHER)], tenant_id=TENANT)
    with pytest.raises(ValueError, match="share one tenant"):
        validate_script_keys([meta_key(TENANT), meta_key(OTHER)])


@pytest.mark.parametrize(
    "key",
    [
        "",
        "muad:modelctl:tenant-a:meta",
        "muad:modelctl:{}:meta",
        "muad:modelctl:{tenant a}:meta",
        f"muad:modelctl:{{{TENANT}:meta",
        f"muad:modelctl:{{{TENANT}}}:meta:extra",
        f"muad:modelctl:x{{{TENANT}}}:meta",
        f"{MODEL_CONTROL_KEY_PREFIX}{{{TENANT}}}:cap:BAD:{KEY_RESOURCE}",
        f"{MODEL_CONTROL_KEY_PREFIX}{{{TENANT}}}:dispatch:{MODEL}:not-hash",
        f"{MODEL_CONTROL_KEY_PREFIX}{{{TENANT}}}:lease:not-a-uuid",
    ],
)
def test_parse_model_control_key_rejects_malformed_or_unknown_keys(key: str) -> None:
    with pytest.raises(ValueError):
        parse_model_control_key(key)


@pytest.mark.parametrize("tenant", ["", " spaced", "tenant{1}", "x" * 129, "-leading", "tenant/1"])
def test_key_builders_reject_invalid_tenant_ids(tenant: str) -> None:
    with pytest.raises(ValueError, match="tenant_id"):
        meta_key(tenant)


def test_key_builders_reject_invalid_identifiers_and_scopes() -> None:
    with pytest.raises(ValueError, match="scope"):
        cap_key(TENANT, "OTHER", KEY_RESOURCE)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="canonical lowercase UUID"):
        lease_key(TENANT, str(ATTEMPT).upper())
    with pytest.raises(ValueError, match="canonical lowercase UUID"):
        lease_key(TENANT, "not-a-uuid")
    with pytest.raises(ValueError, match="policy_hash"):
        dispatch_key(TENANT, MODEL, "BAD")
    with pytest.raises(ValueError, match="workload"):
        workload_key(TENANT, DEPLOYMENT, "BATCH")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="loop_name"):
        leader_key(TENANT, "Bad Loop", "tenant")
    with pytest.raises(ValueError, match="scope"):
        leader_key(TENANT, "cleanup", "bad scope")


def test_cap_key_resource_alias_matches_explicit_key() -> None:
    assert cap_key_resource_key(TENANT, KEY_RESOURCE) == cap_key(TENANT, "KEY", KEY_RESOURCE)


def test_rebuild_inventory_and_wake_channels_are_explicit() -> None:
    inventory = rebuild_key_inventory(TENANT)
    assert len(inventory) == 6
    assert len(set(inventory)) == len(inventory)
    assert {redis_cluster_key_slot(key) for key in inventory} == {
        redis_cluster_key_slot(meta_key(TENANT))
    }
    assert wake_channels() == WAKE_CHANNELS == (
        WAKEUP_CHANNEL_TASK,
        WAKEUP_CHANNEL_RUNTIME_EVENTS,
    )
    assert WAKEUP_CHANNEL_TASK == "muad:task:wakeup"
    assert WAKEUP_CHANNEL_RUNTIME_EVENTS == "muad:runtime:events"
