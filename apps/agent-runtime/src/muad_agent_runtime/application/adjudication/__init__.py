"""MSS 命令审核能力：可插拔审核后端（审什么由调用判定，谁审由能力角色配置）。"""

from .backend import AdjudicationBackend, build_backend
from .card import (
    COMMAND_REVIEW_INTERRUPT,
    APPROVE_REJECT_OPTIONS,
    command_review_confirmation,
    normalize_decision,
)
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
from .settings import (
    AdjudicationAction,
    AdjudicationMode,
    AdjudicationSettings,
    BackendOutcome,
    OnUnavailable,
    settle,
)
from .signal import ReviewSignal

__all__ = [
    "APPROVE_REJECT_OPTIONS",
    "COMMAND_ADJUDICATOR",
    "COMMAND_REVIEW_INTERRUPT",
    "COMMAND_ADJUDICATOR_UNAVAILABLE",
    "COMMAND_BLOCKED",
    "DECISIONS",
    "AdjudicationAction",
    "AdjudicationBackend",
    "AdjudicationDecision",
    "AdjudicationMode",
    "AdjudicationPolicy",
    "AdjudicationRequest",
    "AdjudicationSettings",
    "AdjudicationVerdict",
    "BackendOutcome",
    "McpAdjudicationBackend",
    "McpCapability",
    "OnUnavailable",
    "ResolvedAdjudicator",
    "ReviewSignal",
    "approved_call_ids",
    "build_backend",
    "command_review_confirmation",
    "find_role",
    "map_verdict",
    "normalize_decision",
    "rejected_call_ids",
    "settle",
    "unavailable_verdict",
]
