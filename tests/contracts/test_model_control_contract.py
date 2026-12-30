"""TASK-002: Redis model-control routing, retention, Lua args and error contracts."""

from __future__ import annotations

from uuid import uuid4

import pytest
from muad_contracts import (
    CapacityReason,
    ModelAttemptFact,
    ModelAttemptRef,
    TaskAttemptCheck,
    TaskCapacityOwner,
)
from muad_contracts.model_control import (
    FORBIDDEN_CONTROL_FIELDS,
    MAX_LUA_ARG_BYTES,
    MAX_ROUTING_BYTES,
    LeaseTiming,
    ModelControlError,
    ModelControlRetention,
    ModelControlState,
    ReservationRouting,
    assert_no_secret_fields,
    decode_lua_int,
    encode_lua_arg,
    encode_lua_args,
    is_retryable_control_error,
    map_control_error,
    parse_ms_field,
)
from pydantic import ValidationError

pytestmark = pytest.mark.unit
POLICY_HASH = "a" * 64


def _routing(**overrides: object) -> ReservationRouting:
    payload: dict[str, object] = {
        "call_attempt_id": uuid4(),
        "reservation_id": uuid4(),
        "owner_type": "RUN",
        "owner_id": uuid4(),
        "workload": "INTERACTIVE",
        "model_id": uuid4(),
        "policy_hash": POLICY_HASH,
        "deployment_id": uuid4(),
        "credential_id": uuid4(),
        "credential_revision": 1,
        "key_resource_id": uuid4(),
        "quota_group_id": uuid4(),
    }
    payload.update(overrides)
    return ReservationRouting(**payload)


def test_routing_round_trip_is_compact_and_preserves_identity() -> None:
    routing = _routing()
    raw = routing.encode()
    assert " " not in raw
    assert ReservationRouting.decode(raw) == routing
    assert routing.model_dump(mode="json")["call_attempt_id"] == str(routing.call_attempt_id)


def test_task_routing_requires_actor_execution_and_background_workload() -> None:
    execution = uuid4()
    task = _routing(
        owner_type="TASK",
        owner_id=execution,
        task_execution_id=execution,
        task_actor_user_id=uuid4(),
        workload="BACKGROUND",
    )
    assert task.task_execution_id == execution
    with pytest.raises(ValidationError, match="task_actor_user_id"):
        _routing(owner_type="TASK", owner_id=execution, task_execution_id=execution)
    with pytest.raises(ValidationError, match="task_execution_id"):
        _routing(owner_type="TASK", owner_id=execution, task_actor_user_id=uuid4())
    with pytest.raises(ValidationError, match="owner_id"):
        _routing(
            owner_type="TASK",
            owner_id=uuid4(),
            task_execution_id=execution,
            task_actor_user_id=uuid4(),
            workload="BACKGROUND",
        )
    with pytest.raises(ValidationError, match="BACKGROUND"):
        _routing(
            owner_type="TASK",
            owner_id=execution,
            task_execution_id=execution,
            task_actor_user_id=uuid4(),
            workload="INTERACTIVE",
        )
    _routing()
    with pytest.raises(ValidationError, match="only valid for TASK"):
        _routing(task_actor_user_id=uuid4())


@pytest.mark.parametrize(
    "field",
    [
        "call_attempt_id",
        "reservation_id",
        "owner_type",
        "owner_id",
        "workload",
        "model_id",
        "policy_hash",
        "deployment_id",
        "credential_id",
        "credential_revision",
        "key_resource_id",
    ],
)
def test_routing_rejects_missing_fields(field: str) -> None:
    payload = _routing().model_dump()
    del payload[field]
    with pytest.raises(ValidationError, match=field):
        ReservationRouting(**payload)


@pytest.mark.parametrize(
    "field,value",
    [
        ("policy_hash", "A" * 64),
        ("policy_hash", "a" * 63),
        ("policy_hash", "g" * 64),
        ("workload", "BATCH"),
        ("owner_type", "OTHER"),
        ("credential_revision", 0),
        ("credential_revision", True),
        ("schema_version", 2),
    ],
)
def test_routing_rejects_invalid_values(field: str, value: object) -> None:
    with pytest.raises(ValidationError, match=field):
        _routing(**{field: value})


@pytest.mark.parametrize(
    "field", ["api_key", "api_key_digest", "token", "access_token", "cookie", "authorization", "password"]
)
def test_routing_rejects_secret_fields(field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        _routing(**{field: "canary"})


def test_routing_decode_rejects_bad_json_shapes_and_unknown_fields() -> None:
    for raw in ["", "not-json", "[]", '{"unknown":"x"}', "{" + '"x":"' + "a" * MAX_ROUTING_BYTES + '"}']:
        with pytest.raises(ValueError):
            ReservationRouting.decode(raw)


def test_routing_script_keys_include_quota_and_settlement_keys() -> None:
    routing = _routing()
    keys = routing.script_keys("tenant-a", include_settlement=True)
    assert len(keys) == len(set(keys))
    assert any(":cap:GROUP:" in key for key in keys)
    assert any(":unknown:index" in key for key in keys)
    assert any(":settled:index" in key for key in keys)
    no_group = _routing(quota_group_id=None)
    assert not any(":cap:GROUP:" in key for key in no_group.script_keys("tenant-a"))


def test_retention_formula_uses_max_of_minimum_and_deadline_grace() -> None:
    policy = ModelControlRetention(tombstone_min_retention_ms=60_000, settlement_grace_ms=5_000)
    assert policy.retention_until_ms(settled_at_ms=1_000, deadline_ms=50_000) == 61_000
    assert policy.retention_until_ms(settled_at_ms=1_000, deadline_ms=70_000) == 75_000
    with pytest.raises(ValueError):
        policy.retention_until_ms(settled_at_ms=-1, deadline_ms=1)


def test_retention_requires_positive_retention_and_nonnegative_grace() -> None:
    with pytest.raises(ValidationError):
        ModelControlRetention(tombstone_min_retention_ms=0, settlement_grace_ms=1)
    with pytest.raises(ValidationError):
        ModelControlRetention(tombstone_min_retention_ms=1, settlement_grace_ms=-1)


def test_lease_timing_validates_interval_and_caps_renewal_at_deadline() -> None:
    timing = LeaseTiming(issued_ms=1_000, lease_until_ms=61_000, deadline_ms=120_000)
    assert timing.renewed_lease_until_ms(now_ms=50_000, lease_ttl_ms=60_000) == 110_000
    assert timing.renewed_lease_until_ms(now_ms=100_000, lease_ttl_ms=60_000) == 120_000
    with pytest.raises(ValidationError):
        LeaseTiming(issued_ms=1_000, lease_until_ms=1_000, deadline_ms=120_000)
    with pytest.raises(ValidationError):
        LeaseTiming(issued_ms=1_000, lease_until_ms=130_000, deadline_ms=120_000)


def test_parse_ms_field_rejects_garbage_negative_and_overflow() -> None:
    assert parse_ms_field("1700000000000") == 1_700_000_000_000
    for raw in ["", "-1", "1.5", " 1", "abc", str(1 << 63), "9" * 30]:
        with pytest.raises(ValueError):
            parse_ms_field(raw)


def test_lua_arg_encoding_is_strict_and_lossless_for_scalars() -> None:
    attempt = uuid4()
    assert encode_lua_arg(None) == ""
    assert encode_lua_arg(True) == "1"
    assert encode_lua_arg(False) == "0"
    assert encode_lua_arg(-42) == "-42"
    assert encode_lua_arg(attempt) == str(attempt)
    assert encode_lua_arg("plain") == "plain"
    assert encode_lua_args([None, True, 7, attempt, "x"]) == ("", "1", "7", str(attempt), "x")
    with pytest.raises(TypeError):
        encode_lua_arg(1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        encode_lua_arg("bad\nline")
    with pytest.raises(ValueError):
        encode_lua_arg("a" * (MAX_LUA_ARG_BYTES + 1))
    with pytest.raises(ValueError):
        encode_lua_arg(1 << 63)
    assert decode_lua_int("-42") == -42
    for raw in ["1.5", "", "--1", str(1 << 63)]:
        with pytest.raises(ValueError):
            decode_lua_int(raw)


def test_control_error_mapping_and_retryability() -> None:
    assert ModelControlError.CONTROL_RECOVERING.value == "CONTROL_RECOVERING"
    assert map_control_error("control_recovering") == "MODEL_CAPACITY_UNAVAILABLE"
    assert map_control_error("MODEL_DISABLED") == "MODEL_DISABLED"
    assert map_control_error("CREDENTIAL_MISSING") == "CREDENTIAL_MISSING"
    assert map_control_error("MODEL_CALL_LEASE_LOST") == "MODEL_CALL_LEASE_LOST"
    assert map_control_error("MODEL_CALL_OUTCOME_UNKNOWN") == "MODEL_CALL_OUTCOME_UNKNOWN"
    assert is_retryable_control_error("CONTROL_RECOVERING") is True
    assert is_retryable_control_error("CONTROL_UNAVAILABLE") is True
    assert is_retryable_control_error("MODEL_CALL_LEASE_LOST") is False
    with pytest.raises(ValueError):
        map_control_error("UNKNOWN_LUA_ERROR")
    assert is_retryable_control_error("UNKNOWN_LUA_ERROR") is False


def test_secret_field_scanner_is_recursive_and_allows_control_ids() -> None:
    assert_no_secret_fields(
        {
            "credential_id": str(uuid4()),
            "credential_revision": 1,
            "quota_group_id": None,
            "nested": {"workload": "PROBE"},
        }
    )
    assert "apikey" in FORBIDDEN_CONTROL_FIELDS
    for payload in [
        {"api_key": "canary"},
        {"nested": [{"access_token": "canary"}]},
        {"authorization": "Bearer canary"},
        {"client_secret": "canary"},
    ]:
        with pytest.raises(ValueError, match="forbidden field"):
            assert_no_secret_fields(payload)


def test_model_control_state_values() -> None:
    assert {state.value for state in ModelControlState} == {"READY", "AUTO_RECOVERING"}


def test_model_verification_accepts_only_unique_ids_with_closed_facts() -> None:
    ref = ModelAttemptRef.model_validate({
        "call_attempt_id": uuid4(), "model_id": uuid4(), "deadline_at": "2026-12-26T12:00:00Z",
    })
    owner = TaskCapacityOwner(task_execution_id=uuid4())
    for attempts in ((), (ref, ref)):
        with pytest.raises(ValidationError):
            TaskAttemptCheck(owner=owner, attempts=attempts)
    for state, outcome in (("SETTLED", None), ("ACTIVE", "NOT_SENT"), ("UNKNOWN", "FAILED")):
        with pytest.raises(ValidationError):
            ModelAttemptFact.model_validate({"state": state, "outcome": outcome})
    assert CapacityReason.parse("never_trust") is CapacityReason.CONTROL_UNAVAILABLE
    assert CapacityReason.parse(None) is CapacityReason.CONTROL_UNAVAILABLE
