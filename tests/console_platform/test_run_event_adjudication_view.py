"""Event detail adjudication projection: domain/domain_mode/global_mode passthrough."""

from muad_console_platform.application.run_event_view import RunEventDetail, add_adjudication


def _detail() -> RunEventDetail:
    return RunEventDetail(seq=7, event_type="TOOL_CALL")


def test_add_adjudication_keeps_effective_domain_modes() -> None:
    detail = _detail()
    add_adjudication(
        detail,
        {
            "adjudication_decision": "review",
            "adjudicator_ref": "so:libmuad_adjudicate.so@abc123",
            "diagnostic": {
                "adjudication": {
                    "decision": "review",
                    "source": "rule",
                    "reason": "命令意图不可判",
                    "latency_ms": 10,
                    "mode": "ENFORCE",
                    "domain": "skill",
                    "domain_mode": "HIGH_RISK_ONLY",
                    "global_mode": "ENFORCE",
                    "on_unavailable": "REQUIRE_HUMAN",
                    "command_text": "sudo -n cat /etc/shadow",
                }
            },
        },
    )

    assert detail.adjudication is not None
    assert detail.adjudication.mode == "ENFORCE"
    assert detail.adjudication.domain == "skill"
    assert detail.adjudication.domain_mode == "HIGH_RISK_ONLY"
    assert detail.adjudication.global_mode == "ENFORCE"
    assert detail.adjudication.command_text == "sudo -n cat /etc/shadow"


def test_add_adjudication_legacy_record_leaves_new_modes_empty() -> None:
    detail = _detail()
    add_adjudication(
        detail,
        {
            "adjudication_decision": "review",
            "diagnostic": {"adjudication": {"decision": "review", "mode": "ENFORCE"}},
        },
    )

    assert detail.adjudication is not None
    assert detail.adjudication.mode == "ENFORCE"
    assert detail.adjudication.domain is None
    assert detail.adjudication.domain_mode is None
    assert detail.adjudication.global_mode is None
    assert detail.adjudication.command_text is None


def test_add_adjudication_without_decision_is_skipped() -> None:
    detail = _detail()
    add_adjudication(detail, {"diagnostic": {"adjudication": {}}})

    assert detail.adjudication is None
