"""MSS 命令审核能力：可插拔审核后端（审什么由调用判定，谁审由能力角色配置）。"""

from .audit import (
    AdjudicationAudit,
    AdjudicationDiagnostic,
    AuditConsistencyError,
    HumanReviewDiagnostic,
    build_audit,
    build_egress,
    command_hash,
    safe_write_audit,
    verify_command_hash,
)
from .backend import AdjudicationBackend, backend_adjudicator_ref, build_backend
from .builtin_backend import (
    BuiltinVerifyAdjudicationBackend,
    build_verify_backend,
    verify_backend_enabled,
)
from .card import (
    COMMAND_REVIEW_INTERRUPT,
    command_review_prompt,
    normalize_decision,
)
from .contracts import (
    DECISIONS,
    AdjudicationDecision,
    AdjudicationRequest,
    AdjudicationVerdict,
    unavailable_verdict,
)
from .heuristics import classify as classify_script_command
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
    AdjudicationBackendKind,
    AdjudicationMode,
    AdjudicationSettings,
    BackendOutcome,
    OnUnavailable,
    settle,
)
from .signal import ReviewSignal
from .so_backend import SoAdjudicationBackend, build_so_backend

__all__ = [
    "AdjudicationAudit",
    "AdjudicationDiagnostic",
    "AuditConsistencyError",
    "COMMAND_ADJUDICATOR",
    "HumanReviewDiagnostic",
    "COMMAND_REVIEW_INTERRUPT",
    "COMMAND_ADJUDICATOR_UNAVAILABLE",
    "COMMAND_BLOCKED",
    "DECISIONS",
    "AdjudicationAction",
    "AdjudicationBackend",
    "AdjudicationBackendKind",
    "AdjudicationDecision",
    "AdjudicationMode",
    "AdjudicationPolicy",
    "AdjudicationRequest",
    "AdjudicationSettings",
    "AdjudicationVerdict",
    "BackendOutcome",
    "BuiltinVerifyAdjudicationBackend",
    "backend_adjudicator_ref",
    "McpAdjudicationBackend",
    "McpCapability",
    "OnUnavailable",
    "ResolvedAdjudicator",
    "ReviewSignal",
    "SoAdjudicationBackend",
    "approved_call_ids",
    "build_audit",
    "build_backend",
    "build_egress",
    "build_so_backend",
    "build_verify_backend",
    "classify_script_command",
    "command_hash",
    "command_review_prompt",
    "verify_command_hash",
    "find_role",
    "map_verdict",
    "normalize_decision",
    "rejected_call_ids",
    "safe_write_audit",
    "settle",
    "unavailable_verdict",
    "verify_backend_enabled",
]
