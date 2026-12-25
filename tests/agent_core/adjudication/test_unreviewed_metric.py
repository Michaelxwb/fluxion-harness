"""审核决策指标：`adjudication_decisions_total{risk_level,decision,skip_reason}`（替代旧 unreviewed）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from muad_agent_core.adjudication import metrics as adjudication_metrics
from muad_agent_core.tools import (
    PreparedToolCall,
    ToolDefinition,
    ToolEffect,
)
from muad_agent_runtime.application.adjudication import (
    AdjudicationMode,
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationSettings,
    AdjudicationVerdict,
)
from muad_contracts.tool_runtime import ToolRetrySafety


@dataclass
class _Backend:
    decision: str = "block"

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        return AdjudicationVerdict(self.decision, "because")


def _definition() -> ToolDefinition:
    async def handler(arguments: dict[str, Any], *, call: Any) -> Any:  # pragma: no cover
        raise AssertionError("not executed in this test")

    return ToolDefinition(
        name="execute",
        description="run",
        input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
        effect=ToolEffect.EXTERNAL,
        retry_safety=ToolRetrySafety.NON_RETRYABLE,
        handler=handler,
    )


def _call() -> PreparedToolCall:
    return PreparedToolCall(
        call_id="c1", tool_name="execute", arguments={"command": "rm -rf /"}, args_hash="h"
    )


def _policy(decision: str, *, mode: AdjudicationMode) -> AdjudicationPolicy:
    return AdjudicationPolicy(
        base_policy=None,
        backend=_Backend(decision),
        adjudicator_ref="so:x@1",
        resolve_definition=lambda name: _definition(),
        settings=AdjudicationSettings(mode=mode),
    )


@pytest.fixture()
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake(name: str, amount: float = 1, labels: dict[str, str] | None = None) -> None:
        calls.append({"name": name, "amount": amount, "labels": labels or {}})

    monkeypatch.setattr(adjudication_metrics, "record_counter", fake)
    return calls


async def test_observe_block_executes_unreviewed_and_records_metric(
    recorded: list[dict[str, Any]],
) -> None:
    decision = await _policy("block", mode=AdjudicationMode.OBSERVE)(_call())

    assert decision.allowed is True  # 放行，但属于"未审核"
    assert recorded and recorded[0]["name"] == adjudication_metrics.ADJUDICATION_DECISIONS_METRIC
    assert recorded[0]["labels"] == {
        "risk_level": "high",
        "decision": "execute_unreviewed",
        "skip_reason": "mode_observe",
    }


async def test_enforce_block_records_block_decision(recorded: list[dict[str, Any]]) -> None:
    decision = await _policy("block", mode=AdjudicationMode.ENFORCE)(_call())

    assert decision.allowed is False
    assert recorded and recorded[0]["labels"] == {
        "risk_level": "high",
        "decision": "block",
        "skip_reason": "",
    }


async def test_observe_allow_records_allow_decision(recorded: list[dict[str, Any]]) -> None:
    decision = await _policy("allow", mode=AdjudicationMode.OBSERVE)(_call())

    assert decision.allowed is True
    assert recorded and recorded[0]["labels"] == {
        "risk_level": "high",
        "decision": "allow",
        "skip_reason": "",
    }
