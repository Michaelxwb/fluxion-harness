"""review 人工卡：标准 confirmation 载荷（命令原文+原因+approve/reject），不含审核附加信息。"""

from __future__ import annotations

import pytest
from muad_agent_runtime.application.adjudication import (
    APPROVE_REJECT_OPTIONS,
    COMMAND_REVIEW_INTERRUPT,
    command_review_confirmation,
    normalize_decision,
)


def _card(**over: object) -> dict:
    payload = {
        "submission_id": "s1",
        "source_event_id": "e1",
        "command_text": "rm -rf /data",
        "reason": "命中破坏性操作",
        "expires_at": None,
    }
    payload.update(over)
    return command_review_confirmation(**payload)


def test_interrupt_type_constant() -> None:
    assert COMMAND_REVIEW_INTERRUPT == "COMMAND_REVIEW"


def test_card_has_approve_reject_only() -> None:
    options = _card()["options"]
    assert options == [
        {"value": "approve", "label": "批准"},
        {"value": "reject", "label": "拒绝"},
    ]
    assert APPROVE_REJECT_OPTIONS == tuple(options)


def test_card_prompt_contains_command_and_reason() -> None:
    prompt = _card()["prompt"]
    assert "rm -rf /data" in prompt
    assert "命中破坏性操作" in prompt


def test_card_is_single_select_no_free_text() -> None:
    card = _card()
    assert card["multi_select"] is False
    assert card["free_text"] is False
    assert card["allow_custom"] is False


def test_card_carries_no_adjudicator_extras() -> None:
    """卡片不承接 score/findings/trace 等审核工具附加信息。"""
    card = _card()
    for leaked in ("score", "findings", "trace", "evidence"):
        assert leaked not in card
    assert "score" not in card["prompt"].lower()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("approve", "approve"),
        ("批准", "approve"),
        ("同意", "approve"),
        ("APPROVE", "approve"),
        ("reject", "reject"),
        ("拒绝", "reject"),
        ("", "reject"),
        ("whatever", "reject"),
    ],
)
def test_normalize_decision(raw: str, expected: str) -> None:
    assert normalize_decision(raw) == expected
