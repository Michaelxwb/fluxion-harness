"""F18：SkillExecutionRequest.risk_level 默认 high（调用方漏传不能静默降级成 normal）。"""

from __future__ import annotations

from dataclasses import fields

from muad_agent_core.skill.contracts import SkillExecutionRequest


def test_risk_level_defaults_high() -> None:
    defaults = {field.name: field.default for field in fields(SkillExecutionRequest)}
    assert defaults["risk_level"] == "high"
