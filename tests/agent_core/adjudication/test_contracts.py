"""契约最小必需集：字段、裁决域、兜底裁决与后端 Protocol 形态。"""

from __future__ import annotations

import pytest
from muad_agent_runtime.application.adjudication import (
    DECISIONS,
    AdjudicationBackend,
    AdjudicationRequest,
    AdjudicationVerdict,
    build_backend,
    unavailable_verdict,
)


def _req() -> AdjudicationRequest:
    return AdjudicationRequest(
        command_id="call-1",
        command_text="rm -rf /tmp/x",
        tool_name="execute",
        source="PLATFORM",
        effect="EXTERNAL",
    )


def test_request_only_carries_minimal_fields() -> None:
    """契约只保留最小必需集：不得引入 score/findings/trace/context 等附加字段。"""
    fields = set(AdjudicationRequest.__dataclass_fields__)
    assert fields == {"command_id", "command_text", "tool_name", "source", "effect"}


def test_verdict_only_carries_minimal_fields() -> None:
    # 最小必需集 + source：source 是后端**可选**上报的裁决来源（rule/llm/unavailable/...），
    # 仅供审计展示、不参与裁决语义；除此之外不得引入 score/findings/trace 等附加字段。
    fields = set(AdjudicationVerdict.__dataclass_fields__)
    assert fields == {"decision", "reason", "raw_ref", "source"}


def test_decisions_domain() -> None:
    assert DECISIONS == {"allow", "block", "review", "unavailable"}


@pytest.mark.parametrize("decision", ["allow", "block", "review", "unavailable"])
def test_verdict_accepts_valid_decision(decision: str) -> None:
    verdict = AdjudicationVerdict(decision=decision)  # type: ignore[arg-type]
    assert verdict.decision == decision
    assert verdict.reason == ""
    assert verdict.raw_ref == ""


def test_verdict_rejects_unknown_decision() -> None:
    with pytest.raises(ValueError):
        AdjudicationVerdict(decision="maybe")  # type: ignore[arg-type]


def test_unavailable_verdict_fills_ref_and_reason() -> None:
    verdict = unavailable_verdict("mcp:cmd@7", "timeout")
    assert verdict.decision == "unavailable"
    assert verdict.raw_ref == "mcp:cmd@7"
    assert verdict.reason == "timeout"


def test_request_is_frozen_and_value_typed() -> None:
    req = _req()
    with pytest.raises(Exception):
        req.command_id = "x"  # type: ignore[misc]


async def test_protocol_is_runtime_checkable() -> None:
    class _Backend:
        async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
            return AdjudicationVerdict(decision="allow")

    assert isinstance(_Backend(), AdjudicationBackend)


async def test_build_backend_placeholder_returns_none() -> None:
    """TASK-001 工厂骨架：未接入具体后端时返回 None，交由 policy fail-closed。"""
    assert build_backend(object(), object()) is None
