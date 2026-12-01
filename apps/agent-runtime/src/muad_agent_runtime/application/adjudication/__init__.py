"""MSS 命令审核能力：可插拔审核后端（审什么由调用判定，谁审由能力角色配置）。"""

from .backend import AdjudicationBackend, build_backend
from .contracts import (
    DECISIONS,
    AdjudicationDecision,
    AdjudicationRequest,
    AdjudicationVerdict,
    unavailable_verdict,
)
from .policy import (
    COMMAND_ADJUDICATOR_UNAVAILABLE,
    COMMAND_BLOCKED,
    COMMAND_REVIEW_REQUIRED,
    AdjudicationPolicy,
    ReviewSignal,
)

__all__ = [
    "COMMAND_ADJUDICATOR_UNAVAILABLE",
    "COMMAND_BLOCKED",
    "COMMAND_REVIEW_REQUIRED",
    "DECISIONS",
    "AdjudicationBackend",
    "AdjudicationDecision",
    "AdjudicationPolicy",
    "AdjudicationRequest",
    "AdjudicationVerdict",
    "ReviewSignal",
    "build_backend",
    "unavailable_verdict",
]
