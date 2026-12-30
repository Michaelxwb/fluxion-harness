"""Contract checks for the execution-export report shape and time policy."""

from __future__ import annotations

import re

from muad_console_platform.application.execution_diagnosis import build_diagnosis
from muad_console_platform.application.execution_export_view import build_report

from tests.console_platform.test_execution_diagnosis import _run_bundle

TIME_WITH_OFFSET = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$")


def test_report_contract_has_all_top_level_sections() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))

    assert set(report) == {
        "schema_version",
        "generated_at",
        "locale",
        "execution",
        "summary",
        "diagnosis",
        "timeline",
        "model_calls",
        "tool_calls",
        "egress_calls",
        "operations",
        "tasks",
        "links",
        "failure_evidence",
        "supplemental",
        "truncation",
        "data_quality",
        "database_snapshot",
        "data_policy",
    }
    assert report["schema_version"] == 1
    assert report["execution"]["kind"] == "RUN"
    assert report["execution"]["outcome"] == "FAILED"
    assert report["diagnosis"]["primary_failure"] is not None


def test_report_time_fields_always_carry_offset() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))

    assert TIME_WITH_OFFSET.match(report["generated_at"])
    assert TIME_WITH_OFFSET.match(report["execution"]["start_time"])
    assert TIME_WITH_OFFSET.match(report["execution"]["end_time"])
    assert TIME_WITH_OFFSET.match(report["timeline"][0]["create_time"])


def test_report_expands_only_explicitly_shared_tool_text() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    payload = bundle.sections["runtime.canonical_event"].rows[1]["payload_json"]
    payload.update(state="COMPLETED", preview="完整结果", tool_call_id="c", tool_name="test")
    assert "content" not in build_report(bundle, build_diagnosis(bundle))["timeline"][1]["payload"]
    payload["content_is_preview"] = True
    restored = build_report(bundle, build_diagnosis(bundle))["timeline"][1]["payload"]
    assert restored["content"] == restored["preview"] == "完整结果"
    assert "content_is_preview" not in restored and "content" not in payload


def test_report_stage_restores_null_fields_without_changing_persisted_snapshot() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    row = bundle.sections["runtime.canonical_event"].rows[1]
    row.update(event_type="RUN_STAGE", payload_json={"stage": "WAITING_TOOL"})
    report = build_report(bundle, build_diagnosis(bundle))
    assert report["timeline"][1]["payload"] == {
        "stage": "WAITING_TOOL", "started_at": None, "reason": None, "queued_at": None, "deadline_at": None,
    }
    assert row["payload_json"] == {"stage": "WAITING_TOOL"}


def test_report_policy_declares_raw_diagnostics_and_masked_credentials() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))

    assert report["data_policy"]["diagnostic_fields"] == "raw"
    assert report["data_policy"]["credentials"] == "masked"
    assert report["data_policy"]["conversation_text"] == "included"
    assert report["data_policy"]["admin_only"] is True
