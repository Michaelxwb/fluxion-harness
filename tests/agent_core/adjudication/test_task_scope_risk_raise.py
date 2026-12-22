"""F13：load_skill / read_skill_resource 也按 skill 自身声明风险抬升 effective_risk。"""

from __future__ import annotations

from typing import Any

from muad_agent_core.adjudication.settings import AdjudicationMode
from muad_agent_core.tools import ToolPolicyDecision
from muad_agent_core.tools.pipeline import PreparedToolCall
from muad_agent_runtime.application.adjudication import (
    AdjudicationPolicy,
    AdjudicationSettings,
)
from muad_agent_worker.application.agentic.tools import _TaskScopeAdjudicationPolicy
from muad_contracts.scheduling import SnapshotSkill


def _policy(skill_risk: str) -> _TaskScopeAdjudicationPolicy:
    return _TaskScopeAdjudicationPolicy(
        policy=AdjudicationPolicy(
            base_policy=None,
            backend=None,
            adjudicator_ref="builtin",
            resolve_definition=lambda name: None,
            settings=AdjudicationSettings(mode=AdjudicationMode.ENFORCE),
            domain="task",
            risk_level="normal",
        ),
        base=lambda call: ToolPolicyDecision(True),
        skills={"demo": SnapshotSkill.model_construct(risk_level=skill_risk)},
    )


async def _call(policy: _TaskScopeAdjudicationPolicy, tool_name: str) -> None:
    await policy(
        PreparedToolCall(
            call_id="c1",
            tool_name=tool_name,
            args_hash="h",
            arguments={"skill_key": "demo", "target": "skill"},
        )
    )


async def test_load_skill_raises_effective_risk_from_skill_marker() -> None:
    policy = _policy("high")
    await _call(policy, "load_skill")
    assert policy.effective_risk == "high"


async def test_read_skill_resource_raises_effective_risk_from_skill_marker() -> None:
    policy = _policy("high")
    await _call(policy, "read_skill_resource")
    assert policy.effective_risk == "high"


async def test_load_normal_skill_keeps_effective_risk_unset() -> None:
    policy = _policy("normal")
    await _call(policy, "load_skill")
    assert policy.effective_risk in (None, "normal")


def _unavailable_policy() -> _TaskScopeAdjudicationPolicy:
    return _TaskScopeAdjudicationPolicy(
        policy=AdjudicationPolicy(
            base_policy=None,
            backend=None,
            adjudicator_ref="builtin",
            resolve_definition=lambda name: None,
            settings=AdjudicationSettings(mode=AdjudicationMode.ENFORCE),
            domain="task",
            risk_level="normal",
        ),
        base=lambda call: ToolPolicyDecision(True),
        skills={},
        effective_risk="normal",
        backend_unavailable=True,
    )


async def test_persist_failure_degrades_to_in_memory_raise() -> None:
    """F12：落库失败不中断工具调用，降级为内存前向窗口抬升。"""
    policy = _policy("high")

    async def _boom(_skill_risk: str) -> str:
        raise RuntimeError("db down")

    policy.persist_effective_risk = _boom
    await _call(policy, "load_skill")  # 不应抛出
    assert policy.effective_risk == "high"


async def test_backend_unavailable_fail_open_records_audit_and_metric(monkeypatch: Any) -> None:
    """F13：未配置审核官的放行也要落 tool_call_audit（+ 指标），不再静默绕过。"""
    from muad_agent_core.adjudication import metrics as adjudication_metrics

    recorded: list[tuple[str, dict[str, str]]] = []
    monkeypatch.setattr(
        adjudication_metrics,
        "record_counter",
        lambda name, value, labels: recorded.append((name, labels)),
    )
    policy = _unavailable_policy()
    decision = await policy(
        PreparedToolCall(
            call_id="c2",
            tool_name="shell",
            args_hash="h",
            arguments={"command": "ls"},
        )
    )
    assert decision.allowed is True
    assert decision.audit is not None
    assert decision.audit["diagnostic_json"]["adjudication"]["decision"] == "unavailable"
    labels = [
        item for (name, item) in recorded if name == adjudication_metrics.ADJUDICATION_DECISIONS_METRIC
    ]
    assert any(
        item.get("decision") == "execute_unreviewed"
        and item.get("skip_reason") == "backend_fail_open"
        for item in labels
    )
