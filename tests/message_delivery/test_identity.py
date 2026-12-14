"""TASK-002: frozen delivery identities and wire-format parity with contracts."""

from __future__ import annotations

import uuid

from muad_contracts.delivery import (
    EXECUTION_DELIVERY_KEY,
    EXECUTION_MESSAGE_DELIVERY_KEY,
    HUMAN_DELIVERY_KEY,
    RUN_DELIVERY_KEY,
    RUN_MESSAGE_DELIVERY_KEY,
    TERMINAL_DELIVERY_KEY,
)
from muad_message_delivery import (
    execution_final_key,
    execution_message_key,
    human_question_key,
    interaction_id_from_key,
    run_artifact_key,
    run_message_key,
    run_terminal_key,
    run_waiting_delivery_key,
    run_waiting_message_key,
    task_result_key,
)

RUN = uuid.UUID("11111111-1111-1111-1111-111111111111")
TASK = uuid.UUID("22222222-2222-2222-2222-222222222222")
MESSAGE = uuid.UUID("33333333-3333-3333-3333-333333333333")
INTERRUPT = uuid.UUID("44444444-4444-4444-4444-444444444444")
ARTIFACT = uuid.UUID("55555555-5555-5555-5555-555555555555")


def test_frozen_keys_match_contract_regexes_and_exact_strings() -> None:
    assert run_terminal_key(RUN) == f"run:{RUN}:terminal"
    assert TERMINAL_DELIVERY_KEY.match(run_terminal_key(RUN))
    assert run_message_key(RUN, MESSAGE) == f"run:{RUN}:message:{MESSAGE}"
    assert RUN_MESSAGE_DELIVERY_KEY.match(run_message_key(RUN, MESSAGE))
    assert run_waiting_message_key(RUN, INTERRUPT) == f"run:{RUN}:message:{INTERRUPT}"
    assert run_waiting_delivery_key(RUN, INTERRUPT) == f"run:{RUN}:waiting-input:{INTERRUPT}"
    assert run_artifact_key(RUN, ARTIFACT) == f"run:{RUN}:{ARTIFACT}"
    assert RUN_DELIVERY_KEY.match(run_artifact_key(RUN, ARTIFACT))
    assert execution_final_key(TASK) == f"execution:{TASK}:final"
    assert EXECUTION_DELIVERY_KEY.match(execution_final_key(TASK))
    assert execution_message_key(TASK, MESSAGE) == f"execution:{TASK}:message:{MESSAGE}"
    assert EXECUTION_MESSAGE_DELIVERY_KEY.match(execution_message_key(TASK, MESSAGE))
    assert human_question_key(INTERRUPT) == f"human:{INTERRUPT}"
    assert HUMAN_DELIVERY_KEY.match(human_question_key(INTERRUPT))
    assert task_result_key(TASK) == f"task:{TASK}:final"


def test_human_key_roundtrip_only_accepts_human_questions() -> None:
    assert interaction_id_from_key(human_question_key(INTERRUPT)) == INTERRUPT
    assert interaction_id_from_key(run_terminal_key(RUN)) is None
    assert interaction_id_from_key("human:not-a-uuid") is None
