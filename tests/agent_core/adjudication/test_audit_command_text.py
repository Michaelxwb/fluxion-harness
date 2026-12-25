"""事件轮廓展示的送审原文：进诊断、截断、凭据打码。"""

from __future__ import annotations

from muad_agent_core.adjudication.audit import AdjudicationDiagnostic, build_audit


def _diagnostic() -> AdjudicationDiagnostic:
    return AdjudicationDiagnostic(
        decision="review",
        reason="执行已有脚本/内容不可见，需人工确认",
        latency_ms=12,
        mode="ENFORCE",
        on_unavailable="REQUIRE_HUMAN",
        adjudicator="so:libmuad_adjudicate.so@abc",
        source="rule",
        domain="skill",
        domain_mode="HIGH_RISK_ONLY",
        global_mode="ENFORCE",
    )


def test_build_audit_stores_command_text_in_diagnostic() -> None:
    audit = build_audit(
        decision="review",
        adjudicator_ref="so:libmuad_adjudicate.so@abc",
        command_text="sudo -n cat /etc/ssh/sshd_config",
        diagnostic=_diagnostic(),
    )

    assert audit.diagnostic_json["adjudication"]["command_text"] == (
        "sudo -n cat /etc/ssh/sshd_config"
    )


def test_build_audit_masks_credentials_in_command_text() -> None:
    audit = build_audit(
        decision="review",
        adjudicator_ref="so:libmuad_adjudicate.so@abc",
        command_text="--ticket mssb_secret --token=tok123 --command ps aux",
        diagnostic=_diagnostic(),
    )

    text = audit.diagnostic_json["adjudication"]["command_text"]
    assert "mssb_secret" not in text
    assert "tok123" not in text
    assert "--ticket ***" in text
    assert "--token=***" in text
    assert "--command ps aux" in text


def test_build_audit_truncates_long_command_text() -> None:
    audit = build_audit(
        decision="review",
        adjudicator_ref="so:libmuad_adjudicate.so@abc",
        command_text="a" * 2000,
        diagnostic=_diagnostic(),
    )

    assert len(audit.diagnostic_json["adjudication"]["command_text"]) == 1024
