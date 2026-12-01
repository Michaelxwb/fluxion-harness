"""裁决 → 工具策略决定/复核信号 的统一映射。

- allow        → 放行（`ToolPolicyDecision(allowed=True)`）
- block        → 拒绝，回受控 reason + `COMMAND_BLOCKED`
- review       → `ReviewSignal`（交 TASK-005 挂起人工确认）
- unavailable  → 拒绝，回受控 reason + `COMMAND_ADJUDICATOR_UNAVAILABLE`（fail-closed 默认）
"""

from __future__ import annotations

from muad_agent_core.tools import ReviewRequired, ToolPolicyDecision

from .contracts import AdjudicationVerdict
from .signal import ReviewSignal

COMMAND_BLOCKED = "COMMAND_BLOCKED"
COMMAND_ADJUDICATOR_UNAVAILABLE = "COMMAND_ADJUDICATOR_UNAVAILABLE"


def map_verdict(
    verdict: AdjudicationVerdict,
    *,
    command_id: str,
    final_command_text: str,
) -> ToolPolicyDecision:
    """裁决映射。review 抛 core 的 `ReviewRequired`（同时兼容为 `ReviewSignal`）。"""
    if verdict.decision == "allow":
        return ToolPolicyDecision(True)
    if verdict.decision == "block":
        return ToolPolicyDecision(False, verdict.reason, COMMAND_BLOCKED)
    if verdict.decision == "review":
        raise ReviewSignal(verdict, command_id=command_id, final_command_text=final_command_text)
    return ToolPolicyDecision(
        False,
        verdict.reason or "command adjudicator unavailable",
        COMMAND_ADJUDICATOR_UNAVAILABLE,
    )
