"""MSS 命令审核能力：可插拔审核后端（审什么由调用判定，谁审由能力角色配置）。"""

from .backend import AdjudicationBackend, build_backend
from .contracts import (
    DECISIONS,
    AdjudicationDecision,
    AdjudicationRequest,
    AdjudicationVerdict,
    unavailable_verdict,
)
from .mcp_backend import (
    COMMAND_ADJUDICATOR,
    McpAdjudicationBackend,
    McpCapability,
    ResolvedAdjudicator,
    find_role,
)
from .policy import (
    COMMAND_ADJUDICATOR_UNAVAILABLE,
    COMMAND_BLOCKED,
    COMMAND_REVIEW_REQUIRED,
    AdjudicationPolicy,
    ReviewSignal,
)

__all__ = [
    "COMMAND_ADJUDICATOR",
    "COMMAND_ADJUDICATOR_UNAVAILABLE",
    "COMMAND_BLOCKED",
    "COMMAND_REVIEW_REQUIRED",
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
    "build_backend",
    "find_role",
    "unavailable_verdict",
]
