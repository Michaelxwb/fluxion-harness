"""TASK-004：域判定、Run 风险前向、全局 OFF 总闸与 Run high 强制送审。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from muad_agent_core.adjudication import (
    AdjudicationMode,
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationSettings,
    AdjudicationVerdict,
    DomainMode,
    RiskDomainResolver,
    RunContext,
)
from muad_agent_core.tools import PreparedToolCall, ToolDefinition, ToolEffect
from muad_contracts.tool_runtime import ToolRetrySafety

# ---------------------------------------------------------------------------
# RiskDomainResolver.resolve（纯函数）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("channel", "expected"),
    [("chat", "chat"), ("im", "chat"), ("webchat", "chat"), ("task", "task"), ("batch", "task")],
)
def test_non_skill_channel_maps_to_domain(channel: str, expected: str) -> None:
    decision = RiskDomainResolver().resolve(
        "execute",
        {"command": "ls"},
        RunContext(channel=channel),
    )
    assert decision.domain == expected
    assert decision.risk == "normal"
    assert decision.intent_unknown is False


def test_skill_execution_uses_skill_risk_and_missing_defaults_high() -> None:
    resolver = RiskDomainResolver()
    missing = resolver.resolve(
        "execute",
        {"target": "skill", "skill_key": "s1", "argv": ["ls"]},
        RunContext(skill_risk=None),
    )
    assert (missing.domain, missing.risk, missing.intent_unknown) == ("skill", "high", False)

    explicit_normal = resolver.resolve(
        "execute",
        {"target": "skill", "skill_key": "s1", "argv": ["ls"]},
        RunContext(skill_risk="normal"),
    )
    assert (explicit_normal.domain, explicit_normal.risk) == ("skill", "normal")

    illegal = resolver.resolve(
        "execute",
        {"target": "skill", "skill_key": "s1", "argv": ["ls"]},
        RunContext(skill_risk="banana"),
    )
    assert illegal.risk == "high"  # 非法 risk 也 fail-safe 按 high


def test_forward_window_gives_skill_domain_with_run_effective_risk() -> None:
    resolver = RiskDomainResolver()
    decision = resolver.resolve(
        "execute",
        {"command": "ls"},
        RunContext(channel="chat", effective_risk="normal"),
    )
    assert (decision.domain, decision.risk) == ("skill", "normal")

    high = resolver.resolve(
        "execute",
        {"command": "ls"},
        RunContext(channel="task", effective_risk="high"),
    )
    assert (high.domain, high.risk) == ("skill", "high")


def test_intent_unknown_is_orthogonal_to_risk() -> None:
    resolver = RiskDomainResolver()
    chat_missing = resolver.resolve("execute", {}, RunContext(channel="chat"))
    assert chat_missing.intent_unknown is True
    assert chat_missing.risk == "normal"  # 不归 high（B 维度与 A 维度正交）

    skill_missing_argv = resolver.resolve(
        "execute",
        {"target": "skill", "skill_key": "s1"},
        RunContext(skill_risk="high"),
    )
    assert skill_missing_argv.intent_unknown is True
    assert skill_missing_argv.risk == "high"  # risk 来自 skill 风险，而不是 intent

    skill_with_argv = resolver.resolve(
        "execute",
        {"target": "skill", "skill_key": "s1", "argv": ["echo", "hi"]},
        RunContext(skill_risk="normal"),
    )
    assert skill_with_argv.intent_unknown is False


# ---------------------------------------------------------------------------
# 全局 MODE=OFF 总闸（settings.effective_mode）
# ---------------------------------------------------------------------------


def test_global_off_master_switch_overrides_domain_modes() -> None:
    settings = AdjudicationSettings(
        mode=AdjudicationMode.OFF,
        mode_skill=DomainMode.ENFORCE,
        mode_chat=DomainMode.OBSERVE,
        mode_task=DomainMode.ENFORCE,
        mode_egress=DomainMode.ENFORCE,
    )
    for domain in ("skill", "chat", "task", "egress"):
        assert settings.effective_mode(domain) is DomainMode.OFF


def test_global_observe_does_not_override_explicit_domain_mode() -> None:
    # S-04：全局 OBSERVE 不是总闸，域显式档位仍优先。
    settings = AdjudicationSettings(
        mode=AdjudicationMode.OBSERVE,
        mode_skill=DomainMode.HIGH_RISK_ONLY,
    )
    assert settings.effective_mode("skill") is DomainMode.HIGH_RISK_ONLY
    assert settings.effective_mode("chat") is DomainMode.OBSERVE


# ---------------------------------------------------------------------------
# policy：Run high 强制送审（RULE-D1）
# ---------------------------------------------------------------------------


@dataclass
class _Backend:
    decision: str = "block"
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
    settings: AdjudicationSettings,
    *,
    domain: str = "skill",
    risk_level: str = "normal",
    forced_high: bool = False,
) -> AdjudicationPolicy:
    return AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref="mcp:x@1",
        resolve_definition=lambda name: _definition(),
        settings=settings,
        domain=domain,
        risk_level=risk_level,
        forced_high=forced_high,
    )


async def test_forced_high_reviews_even_when_domain_off() -> None:
    # B-07：Run high × MODE_SKILL=OFF → 域 OFF 跳过不了，按 ENFORCE 拦截。
    backend = _Backend("block")
    settings = AdjudicationSettings(mode_skill=DomainMode.OFF)
    decision = await _policy(backend, settings, forced_high=True, risk_level="high")(_call())
    assert decision.allowed is False
    assert backend.calls == 1


async def test_forced_high_reviews_normal_command_under_high_risk_only() -> None:
    # Run high 优先于域档位：HIGH_RISK_ONLY 的 normal 免审不适用。
    backend = _Backend("block")
    settings = AdjudicationSettings(mode_skill=DomainMode.HIGH_RISK_ONLY)
    decision = await _policy(backend, settings, forced_high=True, risk_level="normal")(_call())
    assert decision.allowed is False
    assert backend.calls == 1


async def test_forced_high_keeps_observe_record_only() -> None:
    # S-09：域 OBSERVE 仍只记录不拦（含高危）。
    backend = _Backend("block")
    settings = AdjudicationSettings(mode_skill=DomainMode.OBSERVE)
    decision = await _policy(backend, settings, forced_high=True, risk_level="high")(_call())
    assert decision.allowed is True
    assert backend.calls == 1
    assert decision.audit is not None
    assert decision.audit["adjudication_decision"] == "block"


async def test_global_off_master_switch_beats_forced_high() -> None:
    # S-14：全局 MODE=OFF 总闸压过域档位与 Run high 强制送审。
    backend = _Backend("block")
    settings = AdjudicationSettings(mode=AdjudicationMode.OFF, mode_skill=DomainMode.ENFORCE)
    decision = await _policy(backend, settings, forced_high=True, risk_level="high")(_call())
    assert decision.allowed is True
    assert backend.calls == 0
    assert decision.audit is None  # 总闸在触发前直接放行，不产审计
