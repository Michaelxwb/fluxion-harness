"""MSS 命令审核能力：可插拔审核后端（审什么由调用判定，谁审由能力角色配置）。"""

from .backend import AdjudicationBackend, build_backend
from .contracts import (
    DECISIONS,
    AdjudicationDecision,
    AdjudicationRequest,
    AdjudicationVerdict,
    unavailable_verdict,
)
from .mapping import COMMAND_ADJUDICATOR_UNAVAILABLE, COMMAND_BLOCKED, map_verdict
from .mcp_backend import (
    COMMAND_ADJUDICATOR,
    McpAdjudicationBackend,
    McpCapability,
    ResolvedAdjudicator,
    find_role,
)
from .policy import AdjudicationPolicy
from .replay import approved_call_ids, rejected_call_ids
from .signal import ReviewSignal

__all__ = [
    "COMMAND_ADJUDICATOR",
    "COMMAND_ADJUDICATOR_UNAVAILABLE",
    "COMMAND_BLOCKED",
    "DECISIONS",
    "AdjudicationBackend",
    "AdjudicationDecision",
    "AdjudicationPolicy",
    "AdjudicationRequest",
    "AdjudicationVerdict",
    "McpAdjudicationBackend",
    "McpCapability",
    "ResolvedAdjudicator",
    "ReviewSignal",
    "approved_call_ids",
    "build_backend",
    "find_role",
    "map_verdict",
    "rejected_call_ids",
    "unavailable_verdict",
]
