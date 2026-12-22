"""MSS 命令审核共享能力：契约、降级矩阵、策略与可插拔后端。

同时供 agent-runtime 与 agent-worker 使用。运行时专属能力（人工确认文案 `card`、
审批重放 `replay`）不在此包内。
"""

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
from .backend import AdjudicationBackend, backend_adjudicator_ref
from .builtin_backend import (
    BuiltinVerifyAdjudicationBackend,
    build_verify_backend,
    verify_backend_enabled,
)
from .contracts import (
    DECISIONS,
    AdjudicationDecision,
    AdjudicationRequest,
    AdjudicationVerdict,
    unavailable_verdict,
)
from .domain_resolver import DomainDecision, RiskDomainResolver, RunContext, normalize_risk
from .effective_risk import RAISE_EFFECTIVE_RISK_SQL, READ_EFFECTIVE_RISK_SQL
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
from .resolver import AdjudicationConfigResolver
from .settings import (
    ADJUDICATION_DOMAINS,
    AdjudicationAction,
    AdjudicationBackendKind,
    AdjudicationConfigError,
    AdjudicationMode,
    AdjudicationSettings,
    BackendOutcome,
    DomainMode,
    OnUnavailable,
    settle,
)
from .signal import ReviewSignal
from .skill_command import command_text_for, looks_like_command, skill_command_text
from .so_backend import SoAdjudicationBackend, build_so_backend

__all__ = [
    "AdjudicationAudit",
    "AdjudicationDiagnostic",
    "AuditConsistencyError",
    "COMMAND_ADJUDICATOR",
    "HumanReviewDiagnostic",
    "COMMAND_ADJUDICATOR_UNAVAILABLE",
    "COMMAND_BLOCKED",
    "DECISIONS",
    "ADJUDICATION_DOMAINS",
    "AdjudicationAction",
    "AdjudicationBackend",
    "AdjudicationBackendKind",
    "AdjudicationConfigError",
    "AdjudicationConfigResolver",
    "AdjudicationDecision",
    "AdjudicationMode",
    "AdjudicationPolicy",
    "AdjudicationRequest",
    "AdjudicationSettings",
    "AdjudicationVerdict",
    "BackendOutcome",
    "BuiltinVerifyAdjudicationBackend",
    "DomainDecision",
    "DomainMode",
    "RiskDomainResolver",
    "RunContext",
    "command_text_for",
    "normalize_risk",
    "RAISE_EFFECTIVE_RISK_SQL",
    "READ_EFFECTIVE_RISK_SQL",
    "backend_adjudicator_ref",
    "McpAdjudicationBackend",
    "McpCapability",
    "OnUnavailable",
    "ResolvedAdjudicator",
    "ReviewSignal",
    "SoAdjudicationBackend",
    "looks_like_command",
    "skill_command_text",
    "build_audit",
    "build_egress",
    "build_so_backend",
    "build_verify_backend",
    "classify_script_command",
    "command_hash",
    "verify_command_hash",
    "find_role",
    "map_verdict",
    "safe_write_audit",
    "settle",
    "unavailable_verdict",
    "verify_backend_enabled",
]
