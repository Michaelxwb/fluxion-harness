"""TASK-002：settle(mode,outcome,risk) 与 HIGH_RISK_ONLY 触发层过滤。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from muad_agent_core.adjudication import metrics as adjudication_metrics
from muad_agent_core.tools import PreparedToolCall, ToolDefinition, ToolEffect
from muad_agent_runtime.application.adjudication import (
    AdjudicationAction,
    AdjudicationMode,
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationSettings,
    AdjudicationVerdict,
    BackendOutcome,
    DomainMode,
    OnUnavailable,
    settle,
)
from muad_contracts.tool_runtime import ToolRetrySafety


@pytest.mark.parametrize(
    ("mode", "risk", "outcome", "expected"),
    [
        # OBSERVE 下 high 也只记录不拦
        (DomainMode.OBSERVE, "high", BackendOutcome.BLOCK, AdjudicationAction.EXECUTE_UNREVIEWED),
        (DomainMode.OBSERVE, "high", BackendOutcome.REVIEW, AdjudicationAction.EXECUTE_UNREVIEWED),
        (DomainMode.OBSERVE, "high", BackendOutcome.ALLOW, AdjudicationAction.EXECUTE),
        # ENFORCE 下 high/normal 同矩阵
        (DomainMode.ENFORCE, "normal", BackendOutcome.BLOCK, AdjudicationAction.BLOCK),
        (DomainMode.ENFORCE, "high", BackendOutcome.REVIEW, AdjudicationAction.REVIEW),
        # HIGH_RISK_ONLY 是 ENFORCE 姿态（哪怕 risk normal 也不在 settle 里过滤）
        (DomainMode.HIGH_RISK_ONLY, "normal", BackendOutcome.BLOCK, AdjudicationAction.BLOCK),
    ],
)
def test_settle_takes_effective_mode_and_risk(
    mode: DomainMode, risk: str, outcome: BackendOutcome, expected: AdjudicationAction
) -> None:
    assert settle(mode, outcome, risk) is expected


def test_settle_default_risk_and_on_unavailable() -> None:
    assert settle(DomainMode.ENFORCE, BackendOutcome.BLOCK) is AdjudicationAction.BLOCK
    assert (
        settle(
            DomainMode.ENFORCE,
            BackendOutcome.UNAVAILABLE,
            on_unavailable=OnUnavailable.REQUIRE_HUMAN,
        )
        is AdjudicationAction.REVIEW
    )
    assert (
        settle(
            DomainMode.ENFORCE,
            BackendOutcome.UNAVAILABLE,
            on_unavailable=OnUnavailable.FAIL_OPEN,
        )
        is AdjudicationAction.EXECUTE_UNREVIEWED
    )


@dataclass
class _Backend:
    decision: str = "allow"
    calls: int = 0

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        self.calls += 1
        return AdjudicationVerdict(self.decision, "ok")


def _definition() -> ToolDefinition:
    async def handler(arguments: dict[str, Any], *, call: Any) -> Any:  # pragma: no cover
        raise AssertionError

    return ToolDefinition(
        name="execute",
        description="run",
        input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
        effect=ToolEffect.EXTERNAL,
        retry_safety=ToolRetrySafety.NON_RETRYABLE,
        handler=handler,
    )


def _call() -> PreparedToolCall:
    return PreparedToolCall(call_id="c1", tool_name="execute", arguments={"command": "ls"}, args_hash="h")


def _policy(
    backend: _Backend,
    *,
    risk_level: str,
    domain: str | None = "skill",
) -> AdjudicationPolicy:
    settings = AdjudicationSettings(
        mode=AdjudicationMode.ENFORCE,
        mode_skill=DomainMode.HIGH_RISK_ONLY,
    )
    return AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref="mcp:x@1",
        resolve_definition=lambda name: _definition(),
        settings=settings,
        domain=domain,
        risk_level=risk_level,
    )


@dataclass
class _Recorded:
    calls: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture()
def recorded(monkeypatch: pytest.MonkeyPatch) -> _Recorded:
    rec = _Recorded()

    def fake(name: str, amount: float = 1, labels: dict[str, str] | None = None) -> None:
        rec.calls.append({"name": name, "amount": amount, "labels": labels or {}})

    monkeypatch.setattr(adjudication_metrics, "record_counter", fake)
    return rec


async def test_high_risk_only_normal_skips_backend_and_records(
    recorded: _Recorded,
) -> None:
    backend = _Backend("block")
    decision = await _policy(backend, risk_level="normal")(_call())
    assert decision.allowed is True
    assert backend.calls == 0
    assert recorded.calls and recorded.calls[0]["labels"] == {
        "risk_level": "normal",
        "decision": "allow",
        "skip_reason": "not_high_risk_skill",
    }


async def test_high_risk_only_high_goes_to_backend(recorded: _Recorded) -> None:
    backend = _Backend("block")
    decision = await _policy(backend, risk_level="high")(_call())
    assert decision.allowed is False
    assert backend.calls == 1
    assert recorded.calls and recorded.calls[0]["labels"] == {
        "risk_level": "high",
        "decision": "block",
        "skip_reason": "",
    }


async def test_high_risk_only_evaluate_text_normal_skips_backend(recorded: _Recorded) -> None:
    backend = _Backend("block")
    policy = _policy(backend, risk_level="high")
    decision = await policy.evaluate_text(
        command_text="ls", tool_name="skill", call_id="c2", source="SKILL", risk_level="normal"
    )
    assert decision.allowed is True
    assert backend.calls == 0
    assert recorded.calls and recorded.calls[0]["labels"]["skip_reason"] == "not_high_risk_skill"
