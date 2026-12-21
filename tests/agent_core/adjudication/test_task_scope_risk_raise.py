"""F13：load_skill / read_skill_resource 也按 skill 自身声明风险抬升 effective_risk。"""

from __future__ import annotations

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
