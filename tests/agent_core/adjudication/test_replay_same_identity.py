"""重放：已人工批准的命令 id 跳过审核、按冻结参数原样放行；未批准仍审核。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from muad_agent_core.tools import (
    PreparedToolCall,
    ToolDefinition,
    ToolEffect,
    ToolPolicyDecision,
)
from muad_agent_runtime.application.adjudication import (
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationVerdict,
)
from muad_contracts.tool_runtime import ToolRetrySafety

BACKEND_CALLS: list[str] = []


@dataclass
class _Backend:
    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        BACKEND_CALLS.append(request.command_id)
        return AdjudicationVerdict("review", "needs human")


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


def _call(call_id: str) -> PreparedToolCall:
    return PreparedToolCall(call_id=call_id, tool_name="execute", arguments={"command": "ls"}, args_hash="h")


@pytest.fixture(autouse=True)
def _clear() -> None:
    BACKEND_CALLS.clear()


async def test_approved_review_skips_adjudication_and_allows() -> None:
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=_Backend(),
        adjudicator_ref="mcp:x@1",
        resolve_definition=lambda name: _definition(),
        approved_reviews=frozenset({"c-approved"}),
    )
    decision = await policy(_call("c-approved"))
    assert decision == ToolPolicyDecision(True)
    assert BACKEND_CALLS == []  # 跳审核


async def test_unapproved_still_adjudicated() -> None:
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=_Backend(),
        adjudicator_ref="mcp:x@1",
        resolve_definition=lambda name: _definition(),
        approved_reviews=frozenset({"c-other"}),
    )
    from muad_agent_runtime.application.adjudication import ReviewSignal

    with pytest.raises(ReviewSignal):
        await policy(_call("c-new"))
    assert BACKEND_CALLS == ["c-new"]


async def test_approved_still_honors_base_policy() -> None:
    def deny(call: PreparedToolCall) -> ToolPolicyDecision:
        return ToolPolicyDecision(False, "denied", "BASE")

    policy = AdjudicationPolicy(
        base_policy=deny,
        backend=_Backend(),
        adjudicator_ref="mcp:x@1",
        resolve_definition=lambda name: _definition(),
        approved_reviews=frozenset({"c1"}),
    )
    decision = await policy(_call("c1"))
    assert decision.allowed is False
    assert decision.error_code == "BASE"
