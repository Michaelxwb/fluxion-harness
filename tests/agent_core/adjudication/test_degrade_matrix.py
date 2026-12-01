"""降级矩阵 3×3：settle 纯函数 + policy 在 OFF/OBSERVE/ENFORCE 下的实际行为。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from muad_agent_core.tools import (
    PreparedToolCall,
    ReviewRequired,
    ToolDefinition,
    ToolEffect,
    ToolPolicyDecision,
)
from muad_agent_runtime.application.adjudication import (
    AdjudicationAction,
    AdjudicationMode,
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationSettings,
    AdjudicationVerdict,
    BackendOutcome,
    OnUnavailable,
    settle,
)
from muad_contracts.tool_runtime import ToolRetrySafety

# ---------------------------------------------------------------------------
# settle 纯函数矩阵
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "on_unavail", "outcome", "expected"),
    [
        # OFF 不审、直接执行
        ("OFF", "FAIL_CLOSED", "block", "EXECUTE_UNREVIEWED"),
        ("OFF", "FAIL_OPEN", "unavailable", "EXECUTE_UNREVIEWED"),
        # OBSERVE 只审不拦
        ("OBSERVE", "FAIL_CLOSED", "allow", "EXECUTE"),
        ("OBSERVE", "FAIL_CLOSED", "block", "EXECUTE_UNREVIEWED"),
        ("OBSERVE", "FAIL_CLOSED", "review", "EXECUTE_UNREVIEWED"),
        ("OBSERVE", "FAIL_CLOSED", "unavailable", "EXECUTE_UNREVIEWED"),
        # ENFORCE allow/block/review
        ("ENFORCE", "FAIL_CLOSED", "allow", "EXECUTE"),
        ("ENFORCE", "FAIL_CLOSED", "block", "BLOCK"),
        ("ENFORCE", "FAIL_CLOSED", "review", "REVIEW"),
        # ENFORCE unavailable 按 on_unavailable
        ("ENFORCE", "FAIL_CLOSED", "unavailable", "FAIL_CLOSED"),
        ("ENFORCE", "REQUIRE_HUMAN", "unavailable", "REVIEW"),
        ("ENFORCE", "FAIL_OPEN", "unavailable", "EXECUTE_UNREVIEWED"),
    ],
)
def test_settle_matrix(mode: str, on_unavail: str, outcome: str, expected: str, monkeypatch) -> None:
    monkeypatch.setattr("os.environ", {})
    settings = AdjudicationSettings(
        mode=AdjudicationMode(mode),
        on_unavailable=OnUnavailable(on_unavail),
        enabled=True,
    )
    assert settle(settings, BackendOutcome(outcome)) is AdjudicationAction(expected)


def test_disabled_overrides_everything() -> None:
    settings = AdjudicationSettings(mode=AdjudicationMode.ENFORCE, enabled=False)
    assert settle(settings, BackendOutcome.BLOCK) is AdjudicationAction.EXECUTE_UNREVIEWED


# ---------------------------------------------------------------------------
# policy 行为
# ---------------------------------------------------------------------------


@dataclass
class _Backend:
    verdict: AdjudicationVerdict
    calls: int = 0

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        self.calls += 1
        return self.verdict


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


def _policy(backend: _Backend, settings: AdjudicationSettings) -> AdjudicationPolicy:
    return AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref="mcp:x@1",
        resolve_definition=lambda name: _definition(),
        settings=settings,
    )


async def test_off_skips_backend_and_allows() -> None:
    backend = _Backend(AdjudicationVerdict("block", "no"))
    policy = _policy(backend, AdjudicationSettings(mode=AdjudicationMode.OFF))
    decision = await policy(_call())
    assert decision == ToolPolicyDecision(True)
    assert backend.calls == 0


async def test_disabled_skips_backend_and_allows() -> None:
    backend = _Backend(AdjudicationVerdict("block", "no"))
    policy = _policy(backend, AdjudicationSettings(enabled=False))
    decision = await policy(_call())
    assert decision.allowed is True
    assert backend.calls == 0


async def test_observe_calls_backend_but_never_blocks() -> None:
    backend = _Backend(AdjudicationVerdict("block", "no"))
    policy = _policy(backend, AdjudicationSettings(mode=AdjudicationMode.OBSERVE))
    decision = await policy(_call())
    assert decision.allowed is True
    assert backend.calls == 1


async def test_observe_review_is_not_suspended() -> None:
    backend = _Backend(AdjudicationVerdict("review", "maybe"))
    policy = _policy(backend, AdjudicationSettings(mode=AdjudicationMode.OBSERVE))
    decision = await policy(_call())
    assert decision.allowed is True  # OBSERVE 不挂起


async def test_enforce_review_suspends() -> None:
    backend = _Backend(AdjudicationVerdict("review", "needs human"))
    policy = _policy(backend, AdjudicationSettings())
    with pytest.raises(ReviewRequired):
        await policy(_call())


async def test_enforce_unavailable_fail_closed() -> None:
    class _Boom(_Backend):
        async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
            raise RuntimeError("down")

    policy = _policy(_Boom(AdjudicationVerdict("allow")), AdjudicationSettings())
    decision = await policy(_call())
    assert decision.allowed is False
    assert decision.error_code == "COMMAND_ADJUDICATOR_UNAVAILABLE"


async def test_enforce_unavailable_fail_open_allows() -> None:
    class _Boom(_Backend):
        async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
            raise RuntimeError("down")

    settings = AdjudicationSettings(on_unavailable=OnUnavailable.FAIL_OPEN)
    decision = await _policy(_Boom(AdjudicationVerdict("allow")), settings)(_call())
    assert decision.allowed is True


async def test_enforce_unavailable_require_human_suspends() -> None:
    class _Boom(_Backend):
        async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
            raise RuntimeError("down")

    settings = AdjudicationSettings(on_unavailable=OnUnavailable.REQUIRE_HUMAN)
    with pytest.raises(ReviewRequired):
        await _policy(_Boom(AdjudicationVerdict("allow")), settings)(_call())
