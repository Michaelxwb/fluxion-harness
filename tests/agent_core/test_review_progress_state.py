"""Review no-progress state: latest vs best, direct identical stop and checkpoint restore."""

from __future__ import annotations

from dataclasses import replace

from muad_agent_core.agent.failure import FailureSignal, update_failure_state
from muad_agent_core.agent.termination import FailureState
from muad_contracts.skill_results import SkillCallStatus


def _signal(
    *,
    draft: str = "draft-1",
    revision: int,
    errors: int,
    warnings: int = 0,
    digest: str = "sha256:aaa",
    call_id: str = "call-review",
) -> FailureSignal:
    return FailureSignal(
        tool="skill:self-skill-review",
        tool_call_id=call_id,
        business_status="FAILED",
        failure_layer="CONTENT",
        error_code="SKILL_EXECUTION_FAILED",
        retryable=False,
        review_progress=(draft, revision, errors, warnings, digest),
    )


def _apply(state: FailureState, signal: FailureSignal, max_identical: int = 5) -> FailureState:
    return update_failure_state(state, signal, max_identical_failures=max_identical)


def test_identical_review_second_time_stops_immediately_and_freezes_trigger() -> None:
    state = _apply(FailureState(), _signal(revision=6, errors=3, call_id="review-1"))
    assert state.no_progress is False
    assert state.reviews["draft-1"].last == (6, 3, 0, "sha256:aaa")
    assert state.reviews["draft-1"].best == (6, 3)

    state = _apply(
        state,
        _signal(
            revision=7,
            errors=3,
            digest="sha256:bbb",
            call_id="review-2",
        ),
    )
    assert state.no_progress is False, "new revision with changed findings may continue"
    assert state.reviews["draft-1"].last == (7, 3, 0, "sha256:bbb")
    assert state.reviews["draft-1"].best == (6, 3)
    assert state.identical_failures["review:draft-1:NO_PROGRESS"] == 1

    state = _apply(
        state,
        _signal(
            revision=7,
            errors=3,
            digest="sha256:bbb",
            call_id="review-3",
        ),
    )
    assert state.no_progress is True, "second identical review stops without waiting for threshold"
    assert state.no_progress_trigger_call_id == "review-3"
    assert state.no_progress_source_call_id == "review-3"
    assert state.last_failure is not None
    assert state.last_failure.code == "SKILL_REVIEW_NO_PROGRESS"

    state = _apply(
        state,
        _signal(
            revision=7,
            errors=3,
            digest="sha256:bbb",
            call_id="review-4",
        ),
    )
    assert state.no_progress_trigger_call_id == "review-3", "first trigger is frozen"
    assert state.no_progress_source_call_id == "review-3"


def test_checkpoint_round_trip_preserves_last_and_best_and_still_stops() -> None:
    state = _apply(FailureState(), _signal(revision=6, errors=3, digest="sha256:a"))
    state = _apply(
        state, _signal(revision=7, errors=3, digest="sha256:b", call_id="review-2")
    )
    restored = FailureState.from_payload(state.as_payload())
    assert restored.reviews["draft-1"].last == (7, 3, 0, "sha256:b")
    assert restored.reviews["draft-1"].best == (6, 3)

    stopped = _apply(
        restored, _signal(revision=7, errors=3, digest="sha256:b", call_id="review-3")
    )
    assert stopped.no_progress is True
    assert stopped.no_progress_trigger_call_id == "review-3"


def test_old_checkpoint_without_digest_is_safe_and_never_false_stops() -> None:
    legacy = {
        "reviews": {"draft-1": [6, 3]},
    }
    restored = FailureState.from_payload(legacy)
    assert restored.reviews["draft-1"].last is None
    assert restored.reviews["draft-1"].best == (6, 3)

    first = _apply(restored, _signal(revision=6, errors=3, digest="sha256:a"))
    assert first.no_progress is False
    second = _apply(first, _signal(revision=6, errors=3, digest="sha256:a"))
    assert second.no_progress is True


def test_same_revision_different_findings_digest_allows_one_more_chance() -> None:
    state = _apply(FailureState(), _signal(revision=6, errors=3, digest="sha256:a"))
    changed = _apply(
        state,
        _signal(
            revision=6,
            errors=3,
            warnings=2,
            digest="sha256:b",
            call_id="review-2",
        ),
    )
    assert changed.no_progress is False
    assert changed.reviews["draft-1"].last == (6, 3, 2, "sha256:b")
    assert changed.identical_failures["review:draft-1:NO_PROGRESS"] == 1


def test_only_strictly_lower_errors_on_newer_revision_resets_progress() -> None:
    state = _apply(FailureState(), _signal(revision=6, errors=3, digest="sha256:a"))
    state = _apply(
        state, _signal(revision=7, errors=3, digest="sha256:b", call_id="review-2")
    )
    assert state.identical_failures["review:draft-1:NO_PROGRESS"] == 1

    state = _apply(
        state, _signal(revision=8, errors=3, digest="sha256:c", call_id="review-3")
    )
    assert "review:draft-1:NO_PROGRESS" in state.identical_failures
    assert state.identical_failures["review:draft-1:NO_PROGRESS"] == 2
    assert state.reviews["draft-1"].best == (6, 3)

    improved = _apply(
        state, _signal(revision=8, errors=2, digest="sha256:d", call_id="review-4")
    )
    assert improved.no_progress is False
    assert "review:draft-1:NO_PROGRESS" not in improved.identical_failures
    assert improved.reviews["draft-1"].best == (8, 2)
    assert improved.reviews["draft-1"].last == (8, 2, 0, "sha256:d")


def test_errors_zero_clears_review_state_and_new_run_gets_a_fresh_chance() -> None:
    state = _apply(FailureState(), _signal(revision=6, errors=3))
    state = _apply(state, _signal(revision=6, errors=3, call_id="review-2"))
    assert state.no_progress is True

    cleared = _apply(
        state,
        replace(
            _signal(revision=9, errors=0, call_id="review-3"),
            business_status="SUCCEEDED",
            failure_layer="NONE",
            error_code=None,
        ),
    )
    assert "draft-1" not in cleared.reviews
    assert "review:draft-1:NO_PROGRESS" not in cleared.identical_failures

    fresh_run = _apply(FailureState(), _signal(revision=9, errors=3, call_id="review-new"))
    assert fresh_run.no_progress is False
    assert fresh_run.reviews["draft-1"].best == (9, 3)


def test_outcome_progress_digest_changes_with_findings() -> None:
    def report(message: str) -> dict[str, object]:
        return {
            "summary": {
                "errors": 1,
                "warnings": 1,
                "files": 1,
                "fingerprint": "sha256:" + "f" * 64,
            },
            "findings": [
                {
                    "rule": "SS-R001",
                    "severity": "error",
                    "file": "SKILL.md",
                    "line": 1,
                    "message": message,
                }
            ],
            "reviewed_draft": {
                "draft_id": "draft-1",
                "revision": 7,
                "fingerprint": "sha256:" + "f" * 64,
            },
        }

    from muad_agent_core.tools.outcome import skill_result_outcome

    first = skill_result_outcome(
        status="FAILED",
        execution_status=SkillCallStatus.FAILED,
        result=report("first finding"),
        exit_code=1,
    )
    second = skill_result_outcome(
        status="FAILED",
        execution_status=SkillCallStatus.FAILED,
        result=report("changed finding"),
        exit_code=1,
    )
    assert first.review_progress is not None and second.review_progress is not None
    assert first.review_progress[:4] == ("draft-1", 7, 1, 1)
    assert first.review_progress[4].startswith("sha256:")
    assert first.review_progress[4] != second.review_progress[4]
