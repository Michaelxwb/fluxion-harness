"""审计诊断区分：域、生效模式、域档位、全局档位（修复“事件轮廓误显示全局 ENFORCE”）。"""

from muad_agent_core.adjudication.contracts import AdjudicationRequest, AdjudicationVerdict
from muad_agent_core.adjudication.policy import AdjudicationPolicy
from muad_agent_core.adjudication.settings import AdjudicationMode, AdjudicationSettings, DomainMode


class _Backend:
    def __init__(self, decision: str) -> None:
        self.decision = decision
        self.calls = 0

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        self.calls += 1
        return AdjudicationVerdict(self.decision, "because", "so:test")


async def test_chat_observe_audit_records_effective_domain_mode() -> None:
    settings = AdjudicationSettings(mode=AdjudicationMode.ENFORCE, mode_chat=DomainMode.OBSERVE)
    backend = _Backend("review")
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref="so:test",
        settings=settings,
        domain="chat",
        risk_level="normal",
    )
    decision = await policy.evaluate_text(
        command_text="echo hi", tool_name="execute", call_id="c1", source="CHAT"
    )
    assert backend.calls == 1
    assert decision.allowed is True
    assert decision.audit is not None
    diag = decision.audit["diagnostic_json"]["adjudication"]
    assert diag["domain"] == "chat"
    assert diag["mode"] == "OBSERVE"
    assert diag["domain_mode"] == "OBSERVE"
    assert diag["global_mode"] == "ENFORCE"


async def test_high_risk_skill_forced_enforce_keeps_configured_domain_mode() -> None:
    settings = AdjudicationSettings(
        mode=AdjudicationMode.ENFORCE, mode_skill=DomainMode.HIGH_RISK_ONLY
    )
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=_Backend("allow"),
        adjudicator_ref="so:test",
        settings=settings,
        domain="skill",
        risk_level="high",
        forced_high=True,
    )
    decision = await policy.evaluate_text(
        command_text="echo hi", tool_name="execute", call_id="c1", source="SKILL"
    )
    assert decision.allowed is True
    assert decision.audit is not None
    diag = decision.audit["diagnostic_json"]["adjudication"]
    assert diag["domain"] == "skill"
    assert diag["mode"] == "ENFORCE"
    assert diag["domain_mode"] == "HIGH_RISK_ONLY"
    assert diag["global_mode"] == "ENFORCE"


async def test_unconfigured_domain_falls_back_to_global_mode_in_diagnostic() -> None:
    settings = AdjudicationSettings(mode=AdjudicationMode.ENFORCE)
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=_Backend("allow"),
        adjudicator_ref="builtin",
        settings=settings,
        risk_level="normal",
    )
    decision = await policy.evaluate_text(
        command_text="echo hi", tool_name="execute", call_id="c1", source="CHAT"
    )
    assert decision.audit is not None
    diag = decision.audit["diagnostic_json"]["adjudication"]
    assert diag["domain"] == ""
    assert diag["mode"] == "ENFORCE"
    assert diag["domain_mode"] == "ENFORCE"
    assert diag["global_mode"] == "ENFORCE"
