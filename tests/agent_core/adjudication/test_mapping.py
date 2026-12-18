"""裁决 → 工具策略决定/复核信号 映射：allow/block/review/unavailable 的稳定行为。"""

from __future__ import annotations

import pytest
from muad_agent_runtime.application.adjudication import (
    COMMAND_ADJUDICATOR_UNAVAILABLE,
    COMMAND_BLOCKED,
    AdjudicationVerdict,
    ReviewSignal,
    map_verdict,
)


def test_allow_maps_to_allowed() -> None:
    decision = map_verdict(AdjudicationVerdict("allow"), command_id="c", final_command_text="ls")
    assert decision.allowed is True
    assert decision.error_code is None


def test_block_maps_to_denied_with_reason() -> None:
    decision = map_verdict(
        AdjudicationVerdict("block", "destructive"), command_id="c", final_command_text="ls"
    )
    assert decision.allowed is False
    assert decision.reason == "destructive"
    assert decision.error_code == COMMAND_BLOCKED


def test_review_raises_signal() -> None:
    verdict = AdjudicationVerdict("review", "needs human")
    with pytest.raises(ReviewSignal) as info:
        map_verdict(verdict, command_id="c", final_command_text="ls")
    assert info.value.verdict is verdict


def test_unavailable_maps_to_fail_closed() -> None:
    decision = map_verdict(
        AdjudicationVerdict("unavailable", "backend down"), command_id="c", final_command_text="ls"
    )
    assert decision.allowed is False
    assert decision.reason == "backend down"
    assert decision.error_code == COMMAND_ADJUDICATOR_UNAVAILABLE


def test_unavailable_without_reason_uses_default() -> None:
    decision = map_verdict(AdjudicationVerdict("unavailable"), command_id="c", final_command_text="ls")
    assert decision.allowed is False
    assert decision.error_code == COMMAND_ADJUDICATOR_UNAVAILABLE
    assert decision.reason
