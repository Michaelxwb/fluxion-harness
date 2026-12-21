"""降级矩阵：settle(mode,outcome,risk) 纯函数 + policy 在 OFF/OBSERVE/ENFORCE 下的实际行为。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from muad_agent_core.adjudication import metrics as adjudication_metrics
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
    DomainMode,
    OnUnavailable,
    settle,
)
from muad_contracts.tool_runtime import ToolRetrySafety

# ---------------------------------------------------------------------------
# settle 纯函数矩阵（mode 为已算好的 effective_mode，on_unavailable 可选）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "on_unavail", "outcome", "expected"),
    [
        # OFF 不审、直接执行
        ("OFF", "FAIL_CLOSED", "block", "EXECUTE_UNREVIEWED"),
        ("OFF", "FAIL_OPEN", "unavailable", "EXECUTE_UNREVIEWED"),
        # OBSERVE 只审不拦（含高危）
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
        # HIGH_RISK_ONLY 是 ENFORCE 姿态（risk 过滤在触发层）
        ("HIGH_RISK_ONLY", "FAIL_CLOSED", "allow", "EXECUTE"),
        ("HIGH_RISK_ONLY", "FAIL_CLOSED", "block", "BLOCK"),
        ("HIGH_RISK_ONLY", "FAIL_CLOSED", "review", "REVIEW"),
        ("HIGH_RISK_ONLY", "FAIL_CLOSED", "unavailable", "FAIL_CLOSED"),
    ],
)
def test_settle_matrix(mode: str, on_unavail: str, outcome: str, expected: str) -> None:
    action = settle(
        DomainMode(mode),
        BackendOutcome(outcome),
        "high",
        on_unavailable=OnUnavailable(on_unavail),
    )
    assert action is AdjudicationAction(expected)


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


# ---------------------------------------------------------------------------
# 走读复核（F6/F17）：指标只在会送审的调用上记 not_high_risk_skill；FAIL_OPEN 原因可区分
# ---------------------------------------------------------------------------


def _read_only_definition() -> ToolDefinition:
    async def handler(arguments: dict[str, Any], *, call: Any) -> Any:  # pragma: no cover
        raise AssertionError

    return ToolDefinition(
        name="load_skill",
        description="load",
        input_schema={"type": "object", "properties": {}},
        effect=ToolEffect.READ,
        retry_safety=ToolRetrySafety.READ_ONLY,
        handler=handler,
    )


def _recorded_skips(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    recorded: list[dict[str, str]] = []
    monkeypatch.setattr(
        adjudication_metrics,
        "record_counter",
        lambda name, value, labels=None: recorded.append(dict(labels or {})),
    )
    return recorded


def _high_risk_only_policy(resolve_definition: Any) -> AdjudicationPolicy:
    return AdjudicationPolicy(
        base_policy=None,
        backend=_Backend(AdjudicationVerdict("allow", "ok")),
        adjudicator_ref="mcp:x@1",
        resolve_definition=resolve_definition,
        settings=AdjudicationSettings(
            mode=AdjudicationMode.ENFORCE, mode_skill=DomainMode.HIGH_RISK_ONLY
        ),
        domain="skill",
        risk_level="normal",
    )


async def test_high_risk_only_does_not_record_skip_for_untriggered_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只读工具根本不会送审，不应记 not_high_risk_skill（否则指标被稀释）。"""
    recorded = _recorded_skips(monkeypatch)
    decision = await _high_risk_only_policy(lambda name: _read_only_definition())(_call())
    assert decision.allowed is True
    assert not any(item.get("skip_reason") == "not_high_risk_skill" for item in recorded)


async def test_high_risk_only_records_skip_for_triggered_normal_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外部工具本会送审，被 HIGH_RISK_ONLY 过滤时才记 not_high_risk_skill。"""
    recorded = _recorded_skips(monkeypatch)
    decision = await _high_risk_only_policy(lambda name: _definition())(_call())
    assert decision.allowed is True
    assert any(item.get("skip_reason") == "not_high_risk_skill" for item in recorded)


async def test_fail_open_unavailable_records_backend_fail_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """on_unavailable=FAIL_OPEN 放行时，skip_reason 要是 backend_fail_open 而不是空串。"""
    recorded = _recorded_skips(monkeypatch)
    policy = _policy(
        _Backend(AdjudicationVerdict("unavailable", "down")),
        AdjudicationSettings(
            mode=AdjudicationMode.ENFORCE, on_unavailable=OnUnavailable.FAIL_OPEN
        ),
    )
    decision = await policy(_call())
    assert decision.allowed is True
    assert any(item.get("skip_reason") == "backend_fail_open" for item in recorded)
