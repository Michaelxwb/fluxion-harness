"""Shared failure-state transition: live execution and recovery use the same order."""

from __future__ import annotations

from dataclasses import replace

import pytest
from muad_agent_core.agent.failure import (
    RETRY_GATE_UNVERIFIED_WRITE,
    FailureSignal,
    denied_read_attempt,
    has_unverified_write,
    overlaps_unknown_write,
    record_unverified_write,
    unverified_write_sources,
    update_failure_state,
)
from muad_agent_core.agent.termination import FailureState
from muad_agent_core.tools.outcome import DeliveryFact, FailureArtifactRef


def _failure(*, retryable: bool = True, code: str = "PLATFORM_TIMEOUT") -> FailureSignal:
    return FailureSignal(
        tool="skill::deliver::run",
        tool_call_id="call-1",
        business_status="FAILED",
        failure_layer="TOOL",
        error_code=code,
        message="try later",
        retryable=retryable,
    )


def _success() -> FailureSignal:
    return FailureSignal(
        tool="skill::deliver::run",
        tool_call_id="call-2",
        business_status="SUCCEEDED",
        failure_layer="NONE",
    )


def test_success_clears_the_retryable_counter_and_a_later_failure_is_progress() -> None:
    state = update_failure_state(FailureState(), _failure(), max_identical_failures=2)
    assert state.no_progress is False

    state = update_failure_state(state, _success(), max_identical_failures=2)
    assert state.identical_failures == {}
    assert state.last_failure is not None, "evidence stays observable after success"

    state = update_failure_state(state, _failure(), max_identical_failures=2)
    assert state.no_progress is False, "success resets the identical-failure chain"
    assert sum(state.identical_failures.values()) == 1


def test_threshold_still_stops_after_repeated_failures_without_success() -> None:
    state = update_failure_state(FailureState(), _failure(), max_identical_failures=2)
    state = update_failure_state(state, _failure(), max_identical_failures=2)

    assert state.no_progress is True
    assert sum(state.identical_failures.values()) == 2


def test_known_read_denial_blocks_the_resource_and_preserves_an_unrelated_success() -> None:
    denied = replace(
        _failure(retryable=False), tool="read:customer1", read_scope="read:customer1",
        attempt="read:customer1:query1", security_disposition="DENIED",
    )
    previous = update_failure_state(FailureState(), denied, max_identical_failures=2)
    independent = update_failure_state(previous, replace(_success(), tool="read:customer2"),
                                       max_identical_failures=2)
    assert previous == independent
    assert independent.blocked_attempt_sources == {denied_read_attempt("read:customer1"): "call-1"}
    assert independent.failure_pending and not independent.no_progress


def test_non_retryable_failure_preserves_a_chance_to_respond() -> None:
    state = update_failure_state(
        FailureState(), _failure(retryable=False), max_identical_failures=5
    )

    assert state.no_progress is False
    assert state.last_failure is not None
    assert state.last_failure.retryable is False


def test_cancelled_outcome_does_not_erase_progress_or_failure_facts() -> None:
    state = update_failure_state(FailureState(), _failure(), max_identical_failures=2)
    cancelled = FailureSignal(tool="skill", business_status="CANCELLED")

    updated = update_failure_state(state, cancelled, max_identical_failures=2)

    assert updated == state


def test_no_business_outcome_does_not_reset_failures() -> None:
    state = update_failure_state(FailureState(), _failure(), max_identical_failures=2)
    updated = update_failure_state(state, None, max_identical_failures=2)

    assert updated.identical_failures == state.identical_failures
    assert updated.no_progress is False
    assert updated.last_failure is not None


def test_unknown_business_outcome_retains_unverified_write_target() -> None:
    signal = FailureSignal(
        tool="execute", business_status="UNKNOWN", outcome_known=False,
        external_started=True, write_targets=frozenset({"platform:a"}),
    )

    state = update_failure_state(FailureState(), signal, max_identical_failures=2)

    restored = FailureState.from_payload(state.as_payload())
    assert overlaps_unknown_write(restored.unknown_write_targets, frozenset({"platform:a"}))
    assert not overlaps_unknown_write(restored.unknown_write_targets, frozenset())
    assert not overlaps_unknown_write(restored.unknown_write_targets, frozenset({"platform:b"}))
    assert not restored.no_progress


def test_normal_load_skill_result_clears_the_tool_failure_counter() -> None:
    refused = FailureSignal(tool="load_skill", business_status="DENIED", failure_layer="TOOL")
    state = update_failure_state(FailureState(), refused, max_identical_failures=2)

    state = update_failure_state(state, FailureSignal(tool="load_skill"), max_identical_failures=2)

    assert not state.identical_failures


def test_trusted_operation_identity_takes_precedence_over_the_target() -> None:
    targets = frozenset({"platform:a"})
    signal = FailureSignal(
        tool="write", business_status="UNKNOWN", outcome_known=False,
        external_started=True, write_targets=targets, write_operation_key="order:42",
    )

    state = update_failure_state(FailureState(), signal, max_identical_failures=2)
    restored = FailureState.from_payload(state.as_payload())

    assert has_unverified_write(
        restored, targets, "order:42", fallback_target="tool:write"
    )
    assert has_unverified_write(restored, targets, None, fallback_target="tool:write")
    assert not has_unverified_write(
        restored, targets, "order:43", fallback_target="tool:write"
    )
    assert not has_unverified_write(
        restored,
        targets,
        "order:42",
        fallback_target="tool:write",
        retry_safety="IDEMPOTENT",
    )


def test_trusted_success_clears_the_same_operation_key() -> None:
    targets = frozenset({"platform:a"})
    state = update_failure_state(
        FailureState(),
        FailureSignal(
            tool="write",
            business_status="UNKNOWN",
            outcome_known=False,
            external_started=True,
            write_targets=targets,
            write_operation_key="order:42",
        ),
        max_identical_failures=2,
    )

    state = update_failure_state(
        state,
        FailureSignal(
            tool="write",
            business_status="SUCCEEDED",
            write_targets=targets,
            write_operation_key="order:42",
        ),
        max_identical_failures=2,
    )

    assert not state.unknown_write_operations
    assert state.unknown_write_targets == frozenset()


def test_unverified_write_source_is_the_first_failure_and_clears_with_the_operation() -> None:
    targets = frozenset({"platform:a"})
    state = record_unverified_write(
        FailureState(),
        targets,
        "order:42",
        fallback_target="tool:write",
        source_call_id="call-1",
    )
    state = record_unverified_write(
        state,
        targets,
        "order:42",
        fallback_target="tool:write",
        source_call_id="call-2",
    )

    assert unverified_write_sources(
        state, targets, "order:42", fallback_target="tool:write"
    ) == frozenset({"call-1"})
    restored = FailureState.from_payload(state.as_payload())
    assert restored.unknown_operation_sources == {"order:42": "call-1"}

    state = update_failure_state(
        restored,
        FailureSignal(
            tool="write",
            business_status="SUCCEEDED",
            write_targets=targets,
            write_operation_key="order:42",
        ),
        max_identical_failures=2,
    )

    assert unverified_write_sources(
        state, targets, "order:42", fallback_target="tool:write"
    ) is None
    assert state.unknown_operation_sources == {}


def test_overlapping_unknown_targets_keep_each_candidate_source() -> None:
    state = record_unverified_write(
        FailureState(),
        frozenset({"platform:a"}),
        None,
        fallback_target="tool:write",
        source_call_id="call-a",
    )
    state = record_unverified_write(
        state,
        frozenset({"platform:b"}),
        None,
        fallback_target="tool:write",
        source_call_id="call-b",
    )

    assert unverified_write_sources(
        state, frozenset({"platform:a"}), None, fallback_target="tool:write"
    ) == frozenset({"call-a"})
    assert unverified_write_sources(
        state, frozenset({"platform:a", "platform:b"}), None, fallback_target="tool:write"
    ) == frozenset({"call-a", "call-b"})


def test_blocked_attempt_keeps_the_first_source_and_survives_checkpoint_roundtrip() -> None:
    state = update_failure_state(
        FailureState(),
        FailureSignal(
            tool="skill::deliver::run",
            tool_call_id="call-1",
            business_status="FAILED",
            failure_layer="TOOL",
            error_code="PLATFORM_AUTH_REJECTED",
            retryable=False,
            attempt="attempt-1",
        ),
        max_identical_failures=5,
    )
    state = update_failure_state(
        state,
        FailureSignal(
            tool="skill::deliver::run",
            tool_call_id="call-2",
            business_status="FAILED",
            failure_layer="TOOL",
            error_code="PLATFORM_AUTH_REJECTED",
            retryable=False,
            attempt="attempt-1",
        ),
        max_identical_failures=5,
    )

    assert state.blocked_attempts == frozenset({"attempt-1"})
    assert state.blocked_attempt_sources == {"attempt-1": "call-1"}

    restored = FailureState.from_payload(state.as_payload())
    assert restored.blocked_attempt_sources == state.blocked_attempt_sources

    orphan = FailureState.from_payload(
        {
            "blocked_attempts": ["attempt-1"],
            "blocked_attempt_sources": {
                "attempt-1": "call-1",
                "attempt-removed": "call-9",
            },
        }
    )
    assert orphan.blocked_attempt_sources == {"attempt-1": "call-1"}


def test_no_progress_freezes_the_direct_trigger_as_its_own_source() -> None:
    state = update_failure_state(
        FailureState(),
        _failure(retryable=False),
        max_identical_failures=2,
    )
    state = update_failure_state(state, _failure(retryable=False), max_identical_failures=2)
    assert state.no_progress is True
    assert state.no_progress_trigger_call_id == "call-1"
    assert state.no_progress_source_call_id == "call-1"

    state = update_failure_state(
        state,
        FailureSignal(
            tool="skill::deliver::run",
            tool_call_id="call-2",
            business_status="FAILED",
            failure_layer="TOOL",
            error_code="PLATFORM_AUTH_REJECTED",
            retryable=False,
            attempt="skill::deliver::run:",
        ),
        max_identical_failures=2,
    )
    assert state.no_progress_trigger_call_id == "call-1"
    assert state.no_progress_source_call_id == "call-1"


def test_gate_trigger_uses_only_the_explicit_business_source() -> None:
    key = "skill::deliver::run:TOOL_RETRY_BLOCKED:TOOL"
    blocked = FailureState(
        blocked_attempts=frozenset({"skill::deliver::run:abc"}),
        blocked_attempt_sources={"skill::deliver::run:abc": "call-1"},
        identical_failures={key: 1},
    )
    state = update_failure_state(
        blocked,
        FailureSignal(
            tool="skill::deliver::run",
            tool_call_id="call-2",
            business_status="FAILED",
            failure_layer="TOOL",
            error_code="TOOL_RETRY_UNSAFE",
            retryable=False,
            attempt="skill::deliver::run:abc",
            source_call_id="call-1",
        ),
        max_identical_failures=2,
    )

    assert state.no_progress is True
    assert state.no_progress_trigger_call_id == "call-2"
    assert state.no_progress_source_call_id == "call-1"

    ambiguous = update_failure_state(
        blocked,
        FailureSignal(
            tool="skill::deliver::run",
            tool_call_id="call-3",
            business_status="FAILED",
            failure_layer="TOOL",
            error_code="TOOL_RETRY_UNSAFE",
            retryable=False,
            attempt="skill::deliver::run:abc",
        ),
        max_identical_failures=2,
    )
    assert ambiguous.no_progress_trigger_call_id == "call-3"
    assert ambiguous.no_progress_source_call_id == ""


def test_unverified_write_gate_reason_is_stable() -> None:
    assert RETRY_GATE_UNVERIFIED_WRITE == "UNVERIFIED_WRITE"


def _output_failure(
    *,
    code: str = "SKILL_STDOUT_LIMIT",
    tool: str = "skill:demo",
    tool_call_id: str = "call-skill",
    refs: tuple[FailureArtifactRef, ...] = (),
    required_count: int | None = None,
    all_required_registered: bool = True,
    registration_failures: tuple[dict[str, str], ...] = (),
    attempt: str | None = "skill:demo:args",
) -> FailureSignal:
    refs = refs or (
        FailureArtifactRef(
            artifact_id="art-1",
            version="1",
            checksum="sha256:" + "a" * 64,
            tool_call_id=tool_call_id,
        ),
    )
    return FailureSignal(
        tool=tool,
        tool_call_id=tool_call_id,
        business_status="FAILED",
        failure_layer="CONTENT",
        error_code=code,
        message="output limit",
        retryable=False,
        artifact_refs=refs,
        required_count=len(refs) if required_count is None else required_count,
        all_required_registered=all_required_registered,
        registration_failures=registration_failures,
        attempt=attempt,
    )


def _delivery(
    *,
    artifact_id: str = "art-1",
    version: str = "1",
    checksum: str | None = None,
    confirmed: bool = True,
    tool_call_id: str = "call-deliver",
    outcome: str = "DELIVERED",
) -> FailureSignal:
    return FailureSignal(
        tool="deliver_artifact",
        tool_call_id=tool_call_id,
        business_status="NOT_APPLICABLE",
        failure_layer="NONE",
        delivery_fact=DeliveryFact(
            tool_call_id=tool_call_id,
            artifact_id=artifact_id,
            version=version,
            checksum=checksum or "sha256:" + "a" * 64,
            confirmed=confirmed,
            outcome=outcome,
        ),
    )


def test_confirmed_delivery_of_matching_required_artifact_clears_pending() -> None:
    state = update_failure_state(
        FailureState(), _output_failure(), max_identical_failures=2
    )
    assert state.failure_pending is True
    assert state.last_failure.required_count == 1
    assert state.last_failure.all_required_registered is True
    assert state.last_failure.artifact_refs[0].artifact_id == "art-1"

    state = update_failure_state(state, _delivery(), max_identical_failures=2)

    assert state.failure_pending is False
    assert state.last_failure is not None, "failure evidence stays observable"
    assert len(state.confirmed_deliveries) == 1
    assert state.confirmed_deliveries == frozenset({state.last_failure.artifact_refs[0]})


def test_partial_delivery_accumulates_and_duplicate_delivery_does_not_increase_required_progress() -> None:
    refs = (
        FailureArtifactRef("art-1", "1", "sha256:" + "a" * 64, "call-skill"),
        FailureArtifactRef("art-2", "1", "sha256:" + "b" * 64, "call-skill"),
    )
    state = update_failure_state(
        FailureState(),
        _output_failure(refs=refs, required_count=2),
        max_identical_failures=2,
    )
    state = update_failure_state(
        state, _delivery(artifact_id="art-1"), max_identical_failures=2
    )
    assert state.failure_pending is True
    assert len(state.confirmed_deliveries) == 1

    duplicate = update_failure_state(
        state, _delivery(artifact_id="art-1"), max_identical_failures=2
    )
    assert duplicate.failure_pending is True
    assert duplicate.confirmed_deliveries == state.confirmed_deliveries

    complete = update_failure_state(
        duplicate,
        _delivery(
            artifact_id="art-2",
            checksum="sha256:" + "b" * 64,
        ),
        max_identical_failures=2,
    )
    assert complete.failure_pending is False
    assert len(complete.confirmed_deliveries) == 2


def test_delivery_mismatches_unconfirmed_other_or_partial_required_set_do_not_clear() -> None:
    refs = (
        FailureArtifactRef("art-1", "1", "sha256:" + "a" * 64, "call-skill"),
        FailureArtifactRef("art-2", "2", "sha256:" + "b" * 64, "call-skill"),
    )
    base = update_failure_state(
        FailureState(),
        _output_failure(refs=refs, required_count=2),
        max_identical_failures=2,
    )
    cases = [
        _delivery(artifact_id="other"),
        _delivery(artifact_id="art-1", checksum="sha256:" + "c" * 64),
        _delivery(artifact_id="art-1", version="2"),
        _delivery(artifact_id="art-1", confirmed=False, outcome="UNCONFIRMED"),
        _delivery(artifact_id="art-1", confirmed=False, outcome="FAILED"),
    ]
    for signal in cases:
        updated = update_failure_state(base, signal, max_identical_failures=2)
        assert updated.failure_pending is True
        assert updated.confirmed_deliveries == frozenset()


def test_unregistered_partial_outputs_never_form_complete_remediation() -> None:
    refs = (
        FailureArtifactRef("art-1", "1", "sha256:" + "a" * 64, "call-skill"),
    )
    state = update_failure_state(
        FailureState(),
        _output_failure(
            refs=refs,
            required_count=2,
            all_required_registered=False,
            registration_failures=(
                {"relative_path": "b.txt", "error_code": "ARTIFACT_WRITE_FAILED"},
            ),
        ),
        max_identical_failures=2,
    )
    state = update_failure_state(state, _delivery(), max_identical_failures=2)
    assert state.failure_pending is True
    assert state.last_failure.all_required_registered is False
    assert state.last_failure.registration_failures == (
        {"relative_path": "b.txt", "error_code": "ARTIFACT_WRITE_FAILED"},
    )


@pytest.mark.parametrize("code", ["SANDBOX_OUTPUT_LIMIT", "SKILL_OUTPUT_PATH_INVALID"])
def test_directory_or_path_failure_cannot_be_remediated_by_output_delivery(code: str) -> None:
    state = update_failure_state(
        FailureState(),
        _output_failure(
            code=code, refs=(), required_count=1, all_required_registered=False
        ),
        max_identical_failures=2,
    )
    updated = update_failure_state(state, _delivery(), max_identical_failures=5)
    assert updated.failure_pending is True


def test_unrelated_same_tool_success_cannot_bypass_output_failure_remediation() -> None:
    state = update_failure_state(
        FailureState(), _output_failure(), max_identical_failures=5
    )
    unrelated = FailureSignal(
        tool="skill:demo",
        tool_call_id="call-other",
        business_status="SUCCEEDED",
        failure_layer="NONE",
    )
    updated = update_failure_state(state, unrelated, max_identical_failures=5)
    assert updated.failure_pending is True
    assert updated.last_failure.code == "SKILL_STDOUT_LIMIT"


def test_ordinary_failure_is_not_cleared_by_delivery_fact() -> None:
    state = update_failure_state(
        FailureState(),
        _failure(retryable=False, code="PLATFORM_AUTH_REJECTED"),
        max_identical_failures=2,
    )
    updated = update_failure_state(state, _delivery(), max_identical_failures=2)
    assert updated.failure_pending is True


def test_new_failure_does_not_inherit_old_confirmed_deliveries() -> None:
    refs = (
        FailureArtifactRef("art-1", "1", "sha256:" + "a" * 64, "call-skill"),
        FailureArtifactRef("art-2", "1", "sha256:" + "b" * 64, "call-skill"),
    )
    state = update_failure_state(
        FailureState(),
        _output_failure(refs=refs, required_count=2),
        max_identical_failures=5,
    )
    state = update_failure_state(
        state, _delivery(artifact_id="art-1"), max_identical_failures=5
    )
    assert len(state.confirmed_deliveries) == 1

    state = update_failure_state(
        state,
        _output_failure(
            tool_call_id="call-skill-2",
            code="SANDBOX_OUTPUT_LIMIT",
            all_required_registered=False,
            required_count=1,
            refs=(
                FailureArtifactRef(
                    "art-3", "1", "sha256:" + "c" * 64, "call-skill-2"
                ),
            ),
        ),
        max_identical_failures=5,
    )
    assert state.confirmed_deliveries == frozenset()
    assert state.failure_pending is True
    restored = FailureState.from_payload(state.as_payload())
    assert restored.confirmed_deliveries == frozenset()
    assert restored.last_failure.code == "SANDBOX_OUTPUT_LIMIT"


def test_remediation_preserves_security_gates_and_unverified_writes() -> None:
    state = record_unverified_write(
        FailureState(),
        frozenset({"platform:a"}),
        "order:42",
        fallback_target="tool:deliver",
        source_call_id="call-write",
    )
    state = update_failure_state(
        state, _output_failure(), max_identical_failures=5
    )
    state = update_failure_state(state, _delivery(), max_identical_failures=5)

    assert state.failure_pending is False
    assert state.last_failure is not None
    assert has_unverified_write(
        state, frozenset({"platform:a"}), "order:42", fallback_target="tool:x"
    )
    assert state.blocked_attempts
    assert state.blocked_attempt_sources == {"skill:demo:args": "call-skill"}


def test_failure_state_roundtrip_keeps_output_artifact_refs_and_confirmed_deliveries() -> None:
    refs = (
        FailureArtifactRef("art-1", "1", "sha256:" + "a" * 64, "call-skill"),
        FailureArtifactRef("art-2", "1", "sha256:" + "b" * 64, "call-skill"),
    )
    state = update_failure_state(
        FailureState(),
        _output_failure(refs=refs, required_count=2),
        max_identical_failures=5,
    )
    state = update_failure_state(
        state, _delivery(artifact_id="art-1"), max_identical_failures=5
    )
    restored = FailureState.from_payload(state.as_payload())
    assert restored == state
    assert restored.last_failure.artifact_refs == refs
    assert restored.last_failure.required_count == 2
    assert restored.last_failure.all_required_registered is True
    assert len(restored.confirmed_deliveries) == 1


def test_event_replay_restores_partial_delivery_then_completes() -> None:
    from muad_agent_core.agent.recovery import (
        CallFacts,
        CompletedFact,
        DeclaredCall,
        RecoveryFold,
        replay_failure_state,
    )

    declared = DeclaredCall("call-skill", "execute", "execute", {})
    completed = CompletedFact(
        call_id="call-skill",
        tool_name="execute",
        status="OK",
        content="payload",
        business_status="FAILED",
        failure_layer="CONTENT",
        error_code="SKILL_STDOUT_LIMIT",
        artifact_refs=(
            FailureArtifactRef("art-1", "1", "sha256:" + "a" * 64, "call-skill"),
            FailureArtifactRef("art-2", "1", "sha256:" + "b" * 64, "call-skill"),
        ),
        required_count=2,
        all_required_registered=True,
    )
    deliver = CompletedFact(
        call_id="call-deliver-1",
        tool_name="deliver_artifact",
        status="OK",
        content="delivered",
        business_status="NOT_APPLICABLE",
        failure_layer="NONE",
        delivery_fact=DeliveryFact(
            tool_call_id="call-deliver-1",
            artifact_id="art-1",
            version="1",
            checksum="sha256:" + "a" * 64,
            confirmed=True,
            outcome="DELIVERED",
        ),
    )
    fold = RecoveryFold(
        turns=(),
        calls=(
            CallFacts(declared, completed=completed),
            CallFacts(
                DeclaredCall("call-deliver-1", "deliver_artifact", "deliver_artifact", {}),
                completed=deliver,
            ),
        ),
        has_any_fact=True,
    )
    partial = replay_failure_state(fold, max_identical_failures=5)
    assert partial.failure_pending is True
    assert len(partial.confirmed_deliveries) == 1

    complete_delivery = replace(
        deliver,
        call_id="call-deliver-2",
        delivery_fact=DeliveryFact(
            tool_call_id="call-deliver-2",
            artifact_id="art-2",
            version="1",
            checksum="sha256:" + "b" * 64,
            confirmed=True,
            outcome="DELIVERED",
        ),
    )
    complete_fold = RecoveryFold(
        turns=(),
        calls=(
            *fold.calls,
            CallFacts(
                DeclaredCall("call-deliver-2", "deliver_artifact", "deliver_artifact", {}),
                completed=complete_delivery,
            ),
        ),
        has_any_fact=True,
    )
    complete = replay_failure_state(complete_fold, max_identical_failures=5)
    assert complete.failure_pending is False
    assert len(complete.confirmed_deliveries) == 2
