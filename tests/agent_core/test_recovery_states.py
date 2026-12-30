"""Recovery fold: every declaration survives, unknown outcomes stay explicit."""

from __future__ import annotations

from muad_agent_core.agent.failure import denied_read_attempt
from muad_agent_core.agent.recovery import (
    NOT_EXECUTED_CODE,
    OUTCOME_UNKNOWN_CODE,
    RecoveryConsistencyError,
    RecoveryState,
    fold_events,
    history_messages,
    recover_call,
    replay_failure_state,
    turn_state,
)
from muad_agent_core.agent.termination import FailureState


def _events(*, calls: list[dict], prepared: list[dict] = (), completed: list[dict] = ()):
    events = [
        {
            "event_type": "ASSISTANT_TURN",
            "payload": {
                "text": "",
                "reasoning_content": None,
                "tool_calls": calls,
            },
        }
    ]
    events.extend(
        {"event_type": "TOOL_CALL", "payload": {"state": "STARTED", **item}}
        for item in prepared
    )
    events.extend(
        {"event_type": "TOOL_CALL", "payload": {"state": "COMPLETED", **item}}
        for item in completed
    )
    return events


def _declaration(call_id: str, name: str = "skill::s::run") -> dict:
    return {"id": call_id, "name": name, "registry_name": name, "arguments": {"q": "x"}}


def _prepared(call_id: str, *, mode: str | None = "ASYNC") -> dict:
    return {
        "tool_call_id": call_id,
        "name": "skill::s::run",
        "model_name": "skill__s__run",
        "args_hash": "sha256:x",
        "args_preview": {"q": "x"},
        "source": "SKILL",
        "execution_mode": mode,
        "retry_safety": "NON_RETRYABLE",
    }


def _completed(
    call_id: str,
    content: str,
    *,
    code: str | None = None,
    follow_ups: list[dict] | None = None,
) -> dict:
    return {
        "tool_call_id": call_id,
        "tool_name": "skill::s::run",
        "status": "OK" if code is None else "ERROR",
        "outcome": {
            "outcome_known": True,
            "business_status": "SUCCEEDED" if code is None else "FAILED",
            "failure_layer": "NONE" if code is None else "TOOL",
            "error_code": code,
            "retryable": False,
            "evidence_preview": "",
            "exit_code": None,
        },
        "content": content,
        "follow_ups": follow_ups or [],
    }


def test_declared_only_gets_explicit_not_executed() -> None:
    fold = fold_events(_events(calls=[_declaration("c1")]))
    messages = history_messages(fold, async_tools={"skill::s::run"})

    assert [message.role.value for message in messages] == ["assistant", "tool"]
    assert messages[0].tool_calls[0].id == "c1"
    assert messages[1].tool_call_id == "c1"
    assert NOT_EXECUTED_CODE in str(messages[1].content)
    assert turn_state(fold.turns[0].calls) is RecoveryState.DECLARED_ONLY


def test_prepared_only_async_is_not_executed_not_replayed() -> None:
    fold = fold_events(
        _events(calls=[_declaration("c1")], prepared=[_prepared("c1", mode="ASYNC")])
    )
    state, content = recover_call(fold.calls[0], async_tools={"skill::s::run"})

    assert state is RecoveryState.PREPARED_ONLY
    assert NOT_EXECUTED_CODE in str(content)


def test_prepared_only_sync_is_outcome_unknown() -> None:
    fold = fold_events(
        _events(calls=[_declaration("c1")], prepared=[_prepared("c1", mode="SYNC")])
    )
    state, content = recover_call(fold.calls[0], async_tools=set())

    assert state is RecoveryState.SYNC_UNKNOWN
    assert OUTCOME_UNKNOWN_CODE in str(content)
    assert '"retryable": false' in str(content)


def test_completed_with_prepared_is_replayed_verbatim() -> None:
    fold = fold_events(
        _events(
            calls=[_declaration("c1")],
            prepared=[_prepared("c1")],
            completed=[_completed("c1", "result")],
        )
    )
    state, content = recover_call(fold.calls[0])

    assert state is RecoveryState.COMPLETED
    assert content == "result"
    assert turn_state(fold.turns[0].calls) is RecoveryState.COMPLETED


def test_denied_before_prepared_keeps_the_denial_fact() -> None:
    fold = fold_events(
        _events(
            calls=[_declaration("c1")],
            completed=[_completed("c1", '{"error":{"code":"POLICY_DENIED"}}', code="POLICY_DENIED")],
        )
    )
    state, content = recover_call(fold.calls[0])

    assert state is RecoveryState.DENIED_BEFORE_PREPARED
    assert "POLICY_DENIED" in str(content)


def test_completed_without_prepared_outside_denials_is_inconsistent() -> None:
    fold = fold_events(
        _events(
            calls=[_declaration("c1")],
            completed=[_completed("c1", "result", code="SOMETHING_ELSE")],
        )
    )
    try:
        recover_call(fold.calls[0])
    except RecoveryConsistencyError as exc:
        assert exc.call_id == "c1"
    else:  # pragma: no cover
        raise AssertionError("completed without prepared must not be guessed as success")


def test_replay_tracks_pre_dispatch_denial_and_unverified_write_separately() -> None:
    denial = {
        **_completed("c1", "skill unavailable", code="SKILL_NOT_EFFECTIVE"),
        "handler_entered": False,
        "attempt": "skill:missing:sha256:x",
    }
    unknown = {
        **_completed("c2", "returned without a result"),
        "handler_entered": True,
        "outcome": {"business_status": "UNKNOWN", "failure_layer": "NONE", "outcome_known": False},
    }
    fold = fold_events(_events(
        calls=[_declaration("c1"), _declaration("c2")],
        prepared=[{**_prepared("c2", mode="SYNC"), "write_targets": ["platform:x"]}],
        completed=[denial, unknown],
    ))

    assert recover_call(fold.calls[0])[0] is RecoveryState.DENIED_BEFORE_PREPARED
    failure = replay_failure_state(fold, max_identical_failures=2)
    assert failure.blocked_attempts == {"skill:missing:sha256:x"}
    assert failure.unknown_write_targets == {"platform:x"}
    assert not failure.no_progress


def test_replay_restores_permission_scope_from_trusted_read_preparation() -> None:
    denied = _completed("c1", "denied", code="PLATFORM_QUERY_DENIED")
    denied["outcome"].update({"security_disposition": "DENIED", "scope": "OPERATION"})
    folded = fold_events(_events(
        calls=[_declaration("c1", "execute"), _declaration("c2", "execute")],
        prepared=[
            {**_prepared("c1", mode="SYNC"), "effect": "READ", "retry_safety": "READ_ONLY",
             "read_scope": "read:platform:customer", "read_parameters_hash": "query-one"},
            {**_prepared("c2", mode="SYNC"), "effect": "READ", "retry_safety": "READ_ONLY",
             "read_scope": "read:other", "read_parameters_hash": "query-two"},
        ],
        completed=[denied, _completed("c2", "ok")],
    ))
    state = replay_failure_state(folded, max_identical_failures=2)
    assert state.blocked_attempt_sources == {denied_read_attempt("read:platform:customer"): "c1"}
    assert state.failure_pending and not state.no_progress


def test_prepared_async_with_accepted_operation_is_not_an_unknown_write() -> None:
    events = _events(
        calls=[_declaration("c1")],
        prepared=[_prepared("c1", mode="ASYNC")],
    )
    events.append({
        "event_type": "TOOL_TASK_ACCEPTED",
        "payload": {
            "source_tool_call_id": "c1",
            "operation_id": "op-1",
            "task_id": "task-1",
            "task_status": "QUEUED",
        },
    })
    fold = fold_events(events)

    state, _content = recover_call(fold.calls[0], async_tools={"skill::s::run"})
    failure = replay_failure_state(fold, max_identical_failures=2)

    assert state is RecoveryState.OPERATION_PENDING
    assert not failure.unknown_write_targets
    assert not failure.unknown_write_operations


def test_replay_preserves_gate_and_unknown_write_sources() -> None:
    denial = {
        **_completed("c1", "denied", code="PLATFORM_AUTH_REJECTED"),
        "handler_entered": False,
        "attempt": "skill:missing:sha256:x",
    }
    gate = {
        **_completed("c2", "blocked", code="TOOL_RETRY_UNSAFE"),
        "attempt": "skill:missing:sha256:x",
    }
    gate["outcome"].update(
        {"source_tool_call_id": "c1", "gate_reason": "BLOCKED_ATTEMPT"}
    )
    fold = fold_events(
        _events(
            calls=[_declaration("c1"), _declaration("c2"), _declaration("c3")],
            prepared=[_prepared("c3", mode="SYNC")],
            completed=[denial, gate],
        )
    )

    failure = replay_failure_state(fold, max_identical_failures=5)

    assert failure.blocked_attempts == {"skill:missing:sha256:x"}
    assert failure.blocked_attempt_sources == {"skill:missing:sha256:x": "c1"}
    assert failure.unknown_write_targets == {"tool:skill::s::run"}
    assert failure.unknown_target_sources == {"tool:skill::s::run": "c3"}

    restored = FailureState.from_payload(failure.as_payload())
    assert restored.blocked_attempt_sources == failure.blocked_attempt_sources
    assert restored.unknown_target_sources == failure.unknown_target_sources


def test_prepared_partial_classifies_the_turn() -> None:
    fold = fold_events(
        _events(
            calls=[_declaration("c1"), _declaration("c2")],
            prepared=[_prepared("c1")],
            completed=[_completed("c1", "one")],
        )
    )

    assert turn_state(fold.turns[0].calls) is RecoveryState.PREPARED_PARTIAL
    tool_messages = [
        message for message in history_messages(fold) if message.tool_call_id is not None
    ]
    assert [message.tool_call_id for message in tool_messages] == ["c1", "c2"]


def test_round_follow_ups_come_after_every_tool_result_and_keep_references() -> None:
    """图片 follow-up 不得插进 tool 结果之间，且必须保留 artifact 引用。"""
    fold = fold_events(
        _events(
            calls=[_declaration("c1"), _declaration("c2")],
            prepared=[_prepared("c1"), _prepared("c2", mode="SYNC")],
            completed=[
                _completed(
                    "c1",
                    "image seen",
                    follow_ups=[
                        {
                            "kind": "image",
                            "artifact_id": "art-1",
                            "media_type": "image/png",
                            "text": "[重看附件] x.png",
                        }
                    ],
                ),
                _completed("c2", "second result"),
            ],
        )
    )

    messages = history_messages(fold)

    assert [message.role for message in messages] == [
        "assistant",
        "tool",
        "tool",
        "user",
    ]
    assert [message.tool_call_id for message in messages if message.role == "tool"] == [
        "c1",
        "c2",
    ]
    assert "second result" in str(messages[2].content)
    assert "art-1" in str(messages[3].content)


def test_approval_opens_a_new_dispatch_and_old_placeholders_never_close_it() -> None:
    pending = _completed("a", "awaiting approval", code="COMMAND_REVIEW_PENDING")
    pending["handler_entered"] = False
    review = _events(calls=[_declaration("a")], completed=[pending])
    started = _events(calls=[], prepared=[_prepared("a", mode="SYNC")])[1]
    for events in (review + [started], review + [started, review[-1]]):
        fold = fold_events(events)
        assert recover_call(fold.calls[0])[0] is RecoveryState.SYNC_UNKNOWN
        assert OUTCOME_UNKNOWN_CODE in str(history_messages(fold)[1].content)
        assert replay_failure_state(fold, max_identical_failures=2).unknown_write_targets
    done = _events(calls=[], completed=[_completed("a", "real")])[1]
    fold = fold_events([*review, started, done])
    assert recover_call(fold.calls[0]) == (RecoveryState.COMPLETED, "real")
    assert not replay_failure_state(fold, max_identical_failures=2).unknown_write_targets
    retry = fold_events([*review, started, done, started])
    assert recover_call(retry.calls[0])[0] is RecoveryState.SYNC_UNKNOWN


def test_reuse_keeps_turn_identity_and_earlier_unverified_writes() -> None:
    def start(target: str) -> dict[str, object]:
        return {**_prepared("x", mode="SYNC"), "write_targets": [target]}

    events = _events(calls=[_declaration("x")], prepared=[start("first")])
    events += _events(calls=[_declaration("x")], prepared=[start("second")],
                      completed=[_completed("x", "ambiguous")])
    fold = fold_events(events)
    assert len(fold.calls) == len(fold.turns) == 2
    assert all(call.completed is None for call in fold.calls)
    assert replay_failure_state(fold, max_identical_failures=2).unknown_write_targets == {"first", "second"}
    same = fold_events([events[0], events[1], events[3], events[4]])
    assert "first" in replay_failure_state(same, max_identical_failures=2).unknown_write_targets


def test_duplicate_declarations_cannot_take_each_others_result() -> None:
    events = _events(calls=[_declaration("d"), _declaration("d")],
                     prepared=[_prepared("d", mode="SYNC")], completed=[_completed("d", "late")])
    fold = fold_events(events)
    assert len(fold.calls) == 2 and all(call.completed is None for call in fold.calls)
    assert replay_failure_state(fold, max_identical_failures=2).unknown_write_targets
