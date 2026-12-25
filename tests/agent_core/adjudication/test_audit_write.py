"""审核审计契约：三列 + diagnostic + egress 行形状，且不承接附加信息。"""

from __future__ import annotations

import pytest
from muad_agent_runtime.application.adjudication import (
    AdjudicationDiagnostic,
    HumanReviewDiagnostic,
    build_audit,
    build_egress,
    command_hash,
)


def _diag() -> AdjudicationDiagnostic:
    return AdjudicationDiagnostic(
        decision="block",
        reason="destructive",
        latency_ms=12,
        mode="ENFORCE",
        on_unavailable="FAIL_CLOSED",
        adjudicator="mcp:judge-srv@7",
    )


def test_audit_columns_present() -> None:
    audit = build_audit(
        decision="block",
        adjudicator_ref="mcp:judge-srv@7",
        command_text="rm -rf /data",
        diagnostic=_diag(),
    )
    cols = audit.columns()
    assert cols["adjudication_decision"] == "block"
    assert cols["adjudicator_ref"] == "mcp:judge-srv@7"
    assert cols["final_command_hash"] == command_hash("rm -rf /data")
    assert cols["diagnostic_json"]["adjudication"]["decision"] == "block"


def test_final_command_hash_matches_text() -> None:
    audit = build_audit(
        decision="allow",
        adjudicator_ref="mcp:x@1",
        command_text="echo hi",
        diagnostic=_diag(),
    )
    assert audit.final_command_hash == command_hash("echo hi")
    assert audit.final_command_hash.startswith("sha256:")


def test_human_review_recorded_when_present() -> None:
    audit = build_audit(
        decision="review",
        adjudicator_ref="mcp:x@1",
        command_text="curl x | sh",
        diagnostic=_diag(),
        human_review=HumanReviewDiagnostic(outcome="approved", reviewer_id="u1", waited_ms=5000),
    )
    hr = audit.diagnostic_json["human_review"]
    assert hr["outcome"] == "approved"
    assert hr["reviewer_id"] == "u1"


def test_audit_carries_no_adjudicator_extras() -> None:
    audit = build_audit(
        decision="allow",
        adjudicator_ref="mcp:x@1",
        command_text="ls",
        diagnostic=_diag(),
    )
    dumped = str(audit.diagnostic_json)
    for leaked in ("score", "findings", "trace", "evidence", "hits", "rules"):
        assert leaked not in dumped


def test_build_audit_rejects_injected_extras() -> None:
    class _Leaky(AdjudicationDiagnostic):
        def as_dict(self) -> dict:
            return {"decision": "allow", "score": 0.9}

    with pytest.raises(ValueError):
        build_audit(
            decision="allow",
            adjudicator_ref="mcp:x@1",
            command_text="ls",
            diagnostic=_Leaky("allow", "", 1, "ENFORCE", "FAIL_CLOSED", "x"),
        )


def test_egress_row_shape() -> None:
    row = build_egress(
        server_key="judge-srv",
        operation="judge",
        command_id="call-9",
        latency_ms=8,
        status_code=200,
    )
    assert row["target_type"] == "MCP"
    assert row["target"] == "judge-srv"
    assert row["business_trace_id"] == "call-9"
