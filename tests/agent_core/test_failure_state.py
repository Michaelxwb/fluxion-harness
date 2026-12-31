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
from muad_agent_core.tools.outcome import DeliveryFact, FailureArtifactRef, skill_result_outcome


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


def test_confirmed_structured_failure_does_not_block_later_effectful_calls() -> None:
    """MSS 的 `{ok: false, exit_code: 3}` 从判定到状态：已核实失败，不进未验证写集合。

    回归 2026-12-31 trace bcc1b579：信封带命令退出码 = 命令已结束，不能按“结果未知”
    把 mss-host-exec 整体锁死。这里从 outcome 派生 signal，同时覆盖 outcome_known 传递。
    """
    execution = skill_result_outcome(
        status="SUCCEEDED",
        result={"ok": False, "status": "error", "exit_code": 3, "error": "exit code 3"},
        exit_code=0,
    )
    targets = frozenset({"skill:mss-host-exec"})
    signal = FailureSignal(
        tool="skill:mss-host-exec",
        tool_call_id="call-1",
        business_status=execution.business_status.value,
        failure_layer=execution.failure_layer.value,
        error_code=execution.error_code,
        retryable=execution.retryable,
        retry_disposition=execution.control.retry_disposition.value,
        outcome_known=execution.control.outcome_known,
        external_started=True,
        write_targets=targets,
    )

    state = update_failure_state(FailureState(), signal, max_identical_failures=3)

    assert execution.control.outcome_known is True
    assert not overlaps_unknown_write(state.unknown_write_targets, targets)
    assert not state.unknown_write_operations
    assert not state.no_progress


def test_normal_load_skill_result_clears_the_tool_failure_counter() -> None:
    refused = FailureSignal(tool="load_skill", business_status="DENIED", failure_layer="TOOL")
    state = update_failure_state(FailureState(), refused, max_identical_failures=2)

    state = update_failure_state(state, FailureSignal(tool="load_skill"), max_identical_failures=2)

    assert not state.identical_failures


def test_safe_reentry_needs_matching_contract_key_and_targets() -> None:
    targets = frozenset({"platform:a"})
    signal = FailureSignal(
        tool="write", business_status="UNKNOWN", outcome_known=False,
        external_started=True, write_targets=targets, write_operation_key="order:42",
        retry_safety="IDEMPOTENT",
    )

    state = update_failure_state(FailureState(), signal, max_identical_failures=2)
    restored = FailureState.from_payload(state.as_payload())

    assert has_unverified_write(
        restored, targets, "order:42", fallback_target="tool:write"
    )
    assert has_unverified_write(restored, targets, None, fallback_target="tool:write")
    assert has_unverified_write(
        restored, targets, "order:43", fallback_target="tool:write"
    )
    assert has_unverified_write(
        restored, frozenset({"platform:b"}), "order:42",
        fallback_target="tool:write", retry_safety="IDEMPOTENT",
    )
    untrusted = record_unverified_write(FailureState(), targets, "order:42", fallback_target="tool:write")
    assert has_unverified_write(
        untrusted, targets, "order:42", fallback_target="tool:write", retry_safety="IDEMPOTENT",
    )
    assert not has_unverified_write(
        restored,
        targets,
        "order:42",
        fallback_target="tool:write",
        retry_safety="IDEMPOTENT",
    )


def test_different_write_with_same_key_cannot_clear_a_restored_operation() -> None:
    original = record_unverified_write(
        FailureState(), frozenset({"platform:a"}), "order:42", fallback_target="tool:write",
        retry_safety="IDEMPOTENT",
    )
    restored = FailureState.from_payload(original.as_payload())
    updated = update_failure_state(
        restored,
        replace(_success(), write_operation_key="order:42", write_targets=frozenset({"platform:b"})),
        max_identical_failures=2,
    )
    assert updated.unknown_write_operations == original.unknown_write_operations
    assert updated.idempotent_operations == frozenset({"order:42"})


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
    # Old obligation keeps its own partial progress; the new call does not inherit it.
    assert len(state.confirmed_deliveries) == 1
    assert len(state.pending_output_failures) == 2
    assert state.failure_pending is True
    state = update_failure_state(
        state,
        _delivery(artifact_id="art-3", checksum="sha256:" + "c" * 64),
        max_identical_failures=5,
    )
    assert [item.tool_call_id for item in state.pending_output_failures] == [
        "call-skill",
        "call-skill-2",
    ]
    assert state.failure_pending is True
    restored = FailureState.from_payload(state.as_payload())
    assert len(restored.pending_output_failures) == 2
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


def _output_failure_signal(
    refs: tuple[FailureArtifactRef, ...] | None = None,
) -> FailureSignal:
    values = refs or (
        FailureArtifactRef("art-1", "1", "sha256:" + "a" * 64, "call-skill"),
    )
    return FailureSignal(
        tool="execute",
        tool_call_id="call-skill",
        business_status="FAILED",
        failure_layer="CONTENT",
        error_code="SKILL_STDOUT_LIMIT",
        retryable=False,
        artifact_refs=values,
        required_count=len(values),
        all_required_registered=True,
    )


def _delivery_success(
    artifact_id: str, checksum: str, *, call_id: str = "call-deliver"
) -> FailureSignal:
    return FailureSignal(
        tool="deliver_artifact",
        tool_call_id=call_id,
        business_status="SUCCEEDED",
        failure_layer="NONE",
        delivery_fact=DeliveryFact(
            tool_call_id=call_id,
            artifact_id=artifact_id,
            version="1",
            checksum=checksum,
            confirmed=True,
            outcome="DELIVERED",
        ),
    )


def test_intermediate_failure_does_not_overwrite_pending_output_remediation() -> None:
    a = "sha256:" + "a" * 64
    b = "sha256:" + "b" * 64
    state = update_failure_state(
        FailureState(), _output_failure_signal(), max_identical_failures=5
    )
    state = update_failure_state(
        state,
        FailureSignal(
            tool="deliver_artifact",
            tool_call_id="call-deliver-fail",
            business_status="FAILED",
            failure_layer="TOOL",
            error_code="ATTACHMENT_NOT_FOUND",
            retryable=False,
        ),
        max_identical_failures=5,
    )
    assert state.failure_pending is True
    assert state.pending_output_failures
    assert state.last_failure is not None
    assert state.last_failure.code == "ATTACHMENT_NOT_FOUND"

    state = update_failure_state(
        state,
        _delivery_success("unrelated-b", b, call_id="call-deliver-b"),
        max_identical_failures=5,
    )
    assert state.failure_pending is True
    assert state.pending_output_failures
    assert state.pending_output_failures[0].code == "SKILL_STDOUT_LIMIT"

    state = update_failure_state(
        state, _delivery_success("art-1", a, call_id="call-deliver-a"), max_identical_failures=5
    )
    assert state.failure_pending is False
    assert not state.pending_output_failures


def test_partial_delivery_then_other_failure_then_restore_and_complete() -> None:
    a = "sha256:" + "a" * 64
    b = "sha256:" + "b" * 64
    refs = (
        FailureArtifactRef("art-1", "1", a, "call-skill"),
        FailureArtifactRef("art-2", "1", b, "call-skill"),
    )
    state = update_failure_state(
        FailureState(), _output_failure_signal(refs), max_identical_failures=5
    )
    state = update_failure_state(
        state, _delivery_success("art-1", a, call_id="call-deliver-1"), max_identical_failures=5
    )
    assert state.failure_pending is True
    assert len(state.confirmed_deliveries) == 1

    state = update_failure_state(
        state,
        FailureSignal(
            tool="read_attachment",
            tool_call_id="call-read",
            business_status="FAILED",
            failure_layer="TOOL",
            error_code="ATTACHMENT_NOT_FOUND",
            retryable=False,
        ),
        max_identical_failures=5,
    )
    assert state.failure_pending is True
    assert state.pending_output_failures
    assert len(state.confirmed_deliveries) == 1

    restored = FailureState.from_payload(state.as_payload())
    assert restored.pending_output_failures
    assert len(restored.confirmed_deliveries) == 1
    restored = update_failure_state(
        restored,
        _delivery_success("art-2", b, call_id="call-deliver-2"),
        max_identical_failures=5,
    )
    assert not restored.pending_output_failures


def test_review_progress_cannot_clear_pending_output_failure() -> None:
    state = update_failure_state(
        FailureState(), _output_failure_signal(), max_identical_failures=5
    )
    state = update_failure_state(
        state,
        FailureSignal(
            tool="skill_review",
            tool_call_id="call-review-1",
            business_status="FAILED",
            failure_layer="TOOL",
            error_code="SKILL_REVIEW_NO_PROGRESS",
            retryable=False,
            review_progress=("draft-1", 1, 1, 0, "sha256:a"),
        ),
        max_identical_failures=5,
    )
    assert state.failure_pending is True
    assert state.pending_output_failures

    state = update_failure_state(
        state,
        FailureSignal(
            tool="skill_review",
            tool_call_id="call-review-2",
            business_status="SUCCEEDED",
            failure_layer="NONE",
            review_progress=("draft-1", 2, 0, 0, "sha256:b"),
        ),
        max_identical_failures=5,
    )
    assert state.pending_output_failures
    assert state.failure_pending is True

    restored = FailureState.from_payload(
        {**state.as_payload(), "failure_pending": False}
    )
    assert restored.pending_output_failures
    assert restored.failure_pending is True


def test_consecutive_output_failures_keep_each_obligation_until_delivered() -> None:
    a_checksum = "sha256:" + "a" * 64
    b_checksum = "sha256:" + "b" * 64
    failure_a = replace(
        _output_failure_signal(
            (FailureArtifactRef("art-a", "1", a_checksum, "call-skill-a"),)
        ),
        tool_call_id="call-skill-a",
    )
    failure_b = replace(
        _output_failure_signal(
            (FailureArtifactRef("art-b", "1", b_checksum, "call-skill-b"),)
        ),
        tool_call_id="call-skill-b",
    )
    state = update_failure_state(FailureState(), failure_a, max_identical_failures=5)
    state = update_failure_state(state, failure_b, max_identical_failures=5)
    assert len(state.pending_output_failures) == 2
    assert state.failure_pending is True

    state = update_failure_state(
        state,
        _delivery_success("art-b", b_checksum, call_id="call-deliver-b"),
        max_identical_failures=5,
    )
    assert [item.tool_call_id for item in state.pending_output_failures] == [
        "call-skill-a"
    ]
    assert state.failure_pending is True

    state = update_failure_state(
        state,
        _delivery_success("art-a", a_checksum, call_id="call-deliver-a"),
        max_identical_failures=5,
    )
    assert state.pending_output_failures == ()
    assert state.failure_pending is False


def test_ordinary_failure_resolves_independently_while_output_obligation_remains() -> None:
    checksum = "sha256:" + "a" * 64
    state = update_failure_state(
        FailureState(), _output_failure_signal(), max_identical_failures=5
    )
    read_failure = FailureSignal(
        tool="read_attachment",
        tool_call_id="call-read-fail",
        business_status="FAILED",
        failure_layer="TOOL",
        error_code="ATTACHMENT_NOT_FOUND",
        retryable=False,
    )
    read_success = FailureSignal(
        tool="read_attachment",
        tool_call_id="call-read-ok",
        business_status="SUCCEEDED",
        failure_layer="NONE",
    )
    state = FailureState.from_payload(
        update_failure_state(state, read_failure, max_identical_failures=5).as_payload()
    )
    state = FailureState.from_payload(
        update_failure_state(state, read_success, max_identical_failures=5).as_payload()
    )
    assert state.pending_ordinary_failure is None
    assert state.failure_pending is True
    assert len(state.pending_output_failures) == 1

    state = update_failure_state(
        state,
        _delivery_success("art-1", checksum, call_id="call-deliver-a"),
        max_identical_failures=5,
    )
    assert state.pending_output_failures == ()
    assert state.failure_pending is False
    assert state.last_failure is not None
    assert state.last_failure.code == "ATTACHMENT_NOT_FOUND"


def test_ordinary_failure_before_output_failure_resolves_in_either_success_order() -> None:
    checksum = "sha256:" + "a" * 64
    read_failure = FailureSignal(
        tool="read_attachment",
        tool_call_id="call-read-fail",
        business_status="FAILED",
        failure_layer="TOOL",
        error_code="ATTACHMENT_NOT_FOUND",
        retryable=False,
    )
    read_success = FailureSignal(
        tool="read_attachment",
        tool_call_id="call-read-ok",
        business_status="SUCCEEDED",
        failure_layer="NONE",
    )
    delivery_success = _delivery_success("art-1", checksum, call_id="call-deliver-a")
    for order in ((read_success, delivery_success), (delivery_success, read_success)):
        state = update_failure_state(
            FailureState(), read_failure, max_identical_failures=5
        )
        state = update_failure_state(
            state, _output_failure_signal(), max_identical_failures=5
        )
        for signal in order:
            state = FailureState.from_payload(
                update_failure_state(state, signal, max_identical_failures=5).as_payload()
            )
        assert state.failure_pending is False
        assert state.pending_ordinary_failure is None
        assert state.pending_output_failures == ()


def test_unknown_mcp_source_blocks_other_entry_on_same_server_after_recovery() -> None:
    server = frozenset({"mcp:crm"})
    state = record_unverified_write(
        FailureState(), server, None, fallback_target="mcp::crm::create"
    )
    restored = FailureState.from_payload(state.as_payload())
    assert unverified_write_sources(
        restored, server, "other", fallback_target="mcp::crm::update"
    ) == frozenset()
    assert has_unverified_write(restored, server, None, fallback_target="mcp::crm::update")
    assert not has_unverified_write(
        restored, frozenset({"mcp:stock"}), None, fallback_target="mcp::stock::update"
    )
