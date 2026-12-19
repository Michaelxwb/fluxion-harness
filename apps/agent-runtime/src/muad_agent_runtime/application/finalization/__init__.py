"""平台直出的收尾事实与确定性渲染（design §4.4-4.6）。"""

from .facts import (
    SCHEMA_VERSION,
    BusinessFailureFacts,
    CompletionFacts,
    EvidenceStatus,
    FailureSummary,
    FinalizationFacts,
    TerminationFacts,
    ToolCallRecord,
    ToolOutcomeCounts,
    UsageFacts,
    build_finalization_facts,
    tool_call_record,
)
from .render import (
    disclosure_locale,
    render_cancelled,
    render_finalization,
    render_pending_failure,
)

__all__ = [
    "SCHEMA_VERSION",
    "BusinessFailureFacts",
    "CompletionFacts",
    "EvidenceStatus",
    "FailureSummary",
    "FinalizationFacts",
    "TerminationFacts",
    "ToolCallRecord",
    "ToolOutcomeCounts",
    "UsageFacts",
    "build_finalization_facts",
    "disclosure_locale",
    "render_cancelled",
    "render_finalization",
    "render_pending_failure",
    "tool_call_record",
]
