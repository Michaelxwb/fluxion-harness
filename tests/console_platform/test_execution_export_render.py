"""TASK-003: report rendering, credential masking and bounded package shape."""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from muad_console_platform.application.execution_diagnosis import build_diagnosis
from muad_console_platform.application.execution_export_render import (
    ZIP_FILES,
    ExecutionExportTooLarge,
    fit_report,
    mask_credentials,
    render_json,
    render_markdown,
    render_report,
    render_zip,
)
from muad_console_platform.application.execution_export_view import build_report

from tests.console_platform.test_execution_diagnosis import _run_bundle


def test_mask_credentials_preserves_diagnostic_token_counts() -> None:
    value = {
        "input_tokens": 123,
        "output_tokens": 45,
        "token_coverage": 88.5,
        "history_budget_tokens": 251904,
        "api_key": "sk-live-secret",
        "password": "p@ss",
        "Authorization": "Bearer abc.def",
        "nested": {"client_secret": "cs", "query": "原文参数"},
        "message": "Authorization: Bearer abc.def api_key=sk-live-secret",
    }
    masked = mask_credentials(value)
    assert masked["input_tokens"] == 123
    assert masked["output_tokens"] == 45
    assert masked["token_coverage"] == 88.5
    assert masked["history_budget_tokens"] == 251904
    assert "sk-live-secret" not in json.dumps(masked)
    assert "abc.def" not in json.dumps(masked)
    assert "p@ss" not in json.dumps(masked)
    assert masked["nested"]["query"] == "原文参数"


def test_zip_contains_fixed_files_and_markdown_summary() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))
    archive_bytes = render_zip(report)

    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        assert tuple(archive.namelist()) == ZIP_FILES
        payload = json.loads(archive.read("report.json"))
        markdown = archive.read("report.md").decode("utf-8")
        readme = archive.read("README.md").decode("utf-8")
        events = archive.read("events.csv").decode("utf-8")
        failures = archive.read("failures.csv").decode("utf-8")
        calls = archive.read("calls.csv").decode("utf-8")

    assert payload["schema_version"] == 1
    assert "失败定位" in markdown
    assert "muad-agent-worker" in markdown
    assert "总耗时:" in markdown
    assert "{'elapsed_seconds'" not in markdown
    assert "ASSISTANT_DELTA" in markdown
    assert "ASSISTANT_DELTA" in readme
    assert "event_count" in readme
    assert "诊断字段: raw" in readme
    assert "seq,event_type" in events
    assert "node_type,node_id" in failures
    assert "call_type" in calls


def test_max_events_trims_to_the_configured_limit_exactly() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))
    report["timeline"] = [
        {"seq": seq, "event_type": "TOOL_CALL", "payload": {}}
        for seq in range(1, 7)
    ]

    rendered = render_report(report, "json", max_bytes=20_000_000, max_events=3)
    payload = json.loads(rendered.content)

    assert len(payload["timeline"]) == 3
    assert payload["summary"]["event_count"] == 3
    assert rendered.event_count == 3
    assert rendered.omitted_events == 3
    assert rendered.total_events == 6
    assert rendered.truncated is True


def test_compaction_stats_distinguish_dropped_marker_degraded_unique_and_summary() -> None:
    from tests.console_platform.test_execution_diagnosis import _run_bundle

    bundle = _run_bundle(status="COMPLETED", error_code=None)
    section = bundle.sections["runtime.canonical_event"]
    rows = [
        *section.rows,
        {
            "seq": 99,
            "event_type": "CONTEXT_COMPACTED",
            "create_time": "2026-11-19T00:00:05+00:00",
            "payload_json": {
                "layers": {
                    "summary": {
                        "layer": "summary",
                        "fired": True,
                        "groups": 19,
                        "bytes_saved": 9000,
                    },
                    "budget": {
                        "layer": "budget",
                        "fired": True,
                        "groups": 3,
                        "bytes_saved": 4000,
                        "dropped_records": 4,
                        "degraded_groups": 2,
                        "degraded_tools": ["read a", "read b"],
                        "degraded_call_ids": ["call-a", "call-b"],
                    },
                }
            },
        },
        {
            "seq": 100,
            "event_type": "CONTEXT_COMPACTED",
            "create_time": "2026-11-19T00:00:06+00:00",
            "payload_json": {
                "layers": {
                    "budget": {
                        "layer": "budget",
                        "fired": True,
                        "groups": 0,
                        "bytes_saved": 0,
                        "degraded_groups": 1,
                        "degraded_call_ids": ["call-a"],
                    }
                }
            },
        },
    ]
    sections = dict(bundle.sections)
    sections["runtime.canonical_event"] = type(section)(status="ok", rows=tuple(rows))
    bundle = type(bundle)(
        kind=bundle.kind,
        record=bundle.record,
        sections=sections,
        truncation=bundle.truncation,
        database_snapshot=bundle.database_snapshot,
    )
    report = build_report(bundle, build_diagnosis(bundle))
    stats = report["summary"]["compaction"]
    assert stats["budget_fired"] == 2
    assert stats["groups_dropped"] == 3
    assert stats["marker_only"] == 1
    assert stats["degraded_occurrences"] == 3
    assert stats["degraded_unique_results"] == 2
    assert stats["summary_fired"] == 1
    assert stats["summary_groups"] == 19
    assert stats["summary_bytes_saved"] == 9000
    assert report["summary"]["degraded_occurrences"] == 3
    assert report["summary"]["degraded_unique_results"] == 2
    markdown = render_markdown(report)
    assert "## 压缩统计" in markdown
    assert "occurrences=3" in markdown and "unique_results=2" in markdown
    assert "marker-only=1" in markdown


def test_task_counts_follow_the_final_trimmed_timeline() -> None:
    bundle = _run_bundle(status="FAILED", error_code="TASK_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))
    report["execution"]["kind"] = "TASK"
    report["timeline"] = [
        {"seq": seq, "event_type": "TOOL_CALL", "payload": {}}
        for seq in range(1, 66)
    ]
    report["summary"]["event_count"] = 65
    task_id = report["execution"]["id"]
    report["tasks"] = [{"task_id": task_id, "events": [{"seq": seq} for seq in range(1, 66)]}]
    report["links"] = [
        {"from": f"task:{task_id}", "to": f"event:{seq}", "type": "HAS_EVENT"}
        for seq in range(1, 66)
    ]

    rendered = render_report(report, "json", max_bytes=20_000_000, max_events=40)
    payload = json.loads(rendered.content)

    assert len(payload["timeline"]) == 40
    assert payload["summary"]["event_count"] == 40
    assert rendered.event_count == 40
    assert rendered.omitted_events == 25
    assert rendered.total_events == 65
    assert payload["truncation"]["total_task_events"] == 65
    assert payload["truncation"]["omitted_task_events"] == 25
    sequences = [row["seq"] for row in payload["timeline"]]
    assert [row["seq"] for row in payload["tasks"][0]["events"]] == sequences
    assert [row["to"] for row in payload["links"]] == [f"event:{seq}" for seq in sequences]


def test_zip_budget_is_measured_on_the_archive() -> None:
    report = {
        "execution": {"kind": "RUN", "status": "COMPLETED", "input_text": "diagnostic " * 10_000},
        "timeline": [{"seq": 1, "event_type": "RUN_COMPLETED"}],
    }
    assert len(render_json(report)) > 8_000
    rendered = render_report(report, "zip", max_bytes=8_000)
    assert len(rendered.content) <= 8_000
    assert rendered.complete is True


def test_byte_trim_retains_supplemental_sections_that_fit() -> None:
    report = {
        "execution": {"kind": "RUN", "status": "COMPLETED"},
        "supplemental": {"large": "x" * 20_000, "small": "diagnostic"},
    }
    exported = render_report(report, "json", max_bytes=2_000)
    assert exported.truncated
    assert json.loads(exported.content)["supplemental"] == {"small": "diagnostic"}


def test_unknown_event_total_remains_unknown_after_trimming() -> None:
    report = {
        "execution": {"kind": "RUN", "status": "FAILED"},
        "timeline": [{"seq": seq} for seq in range(5)],
        "truncation": {"truncated": True, "omitted_events_lower_bound": 1},
    }
    rendered = render_report(report, "json", max_bytes=8_000, max_events=3)
    assert rendered.total_events is None and rendered.omitted_events is None
    assert json.loads(rendered.content)["truncation"]["omitted_events_lower_bound"] == 3


def test_byte_budget_that_cannot_fit_fails_explicitly() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))
    report["timeline"] = [
        {"seq": seq, "event_type": "TOOL_CALL", "payload": {"text": "x" * 200}}
        for seq in range(1, 301)
    ]

    with pytest.raises(ExecutionExportTooLarge):
        render_report(report, "json", max_bytes=1_024, max_events=10_000)


def test_non_terminal_run_is_not_complete() -> None:
    bundle = _run_bundle(status="RUNNING", error_code=None)
    report = build_report(bundle, build_diagnosis(bundle))

    rendered = render_report(report, "json", max_bytes=20_000_000, max_events=10_000)
    payload = json.loads(rendered.content)

    assert payload["execution"]["status"] == "RUNNING"
    assert payload["data_quality"]["execution_terminal"] is False
    assert rendered.complete is False


def test_markdown_timing_is_readable_for_task_facts() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))
    report["summary"]["timing"] = {
        "seconds_before_absolute_deadline": 10.5,
        "ended_before_absolute_deadline": True,
    }

    markdown = render_markdown(report)

    assert "距绝对截止: 10.5s" in markdown
    assert "截止前结束: 是" in markdown
    assert "{'seconds_before_absolute_deadline'" not in markdown


def test_e02_fit_report_keeps_primary_failure_and_marks_truncation() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))
    report["timeline"] = [
        {
            "seq": seq,
            "event_type": "TOOL_CALL",
            "create_time": "2026-11-09T10:00:00+00:00",
            "payload": {"text": "x" * 200},
        }
        for seq in range(1, 301)
    ]
    report["diagnosis"]["primary_failure"]["seq"] = 150
    fitted = fit_report(report, max_bytes=20_000, max_events=40)

    assert fitted["truncation"]["truncated"] is True
    assert fitted["truncation"]["omitted_events"] > 0
    assert any(item["seq"] == 150 for item in fitted["timeline"])


def test_markdown_and_json_keep_diagnostic_text_but_mask_secret() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))
    json_text = render_json(report).decode("utf-8")
    markdown = render_markdown(report)

    assert "工具失败诊断-原文" in json_text
    assert "skill failed diagnostic-原文" in json_text
    assert "sk-should-be-masked" not in json_text
    assert "sk-should-be-masked" not in markdown


def test_calls_export_preserves_window_limit_without_a_run_failure() -> None:
    from muad_console_platform.application.execution_export_render import (
        render_calls_csv,
        render_failures_csv,
    )

    report = {
        "execution": {"status": "COMPLETED"},
        "tool_calls": [{
            "tool_name": "execute", "status": "OK", "business_status": "RATE_LIMITED",
            "error_code": "LOCAL_RATE_LIMITED",
        }],
        "egress_calls": [{"result_status": "BLOCKED", "error_code": "LIMIT_WINDOW"}],
        "diagnosis": {},
    }
    calls = render_calls_csv(report)
    assert "RATE_LIMITED" in calls
    assert "LOCAL_RATE_LIMITED" in calls
    assert "LIMIT_WINDOW" in calls
    assert "RATE_LIMITED" not in render_failures_csv(report)


def test_only_system_report_policy_is_restored_after_masking() -> None:
    policy = {"password": "SECRET_CANARY", "credentials": "SECRET_CANARY"}
    report = {"data_policy": policy, "events": [{"payload": {"data_policy": policy}}]}
    rendered = render_json(report)
    assert b"SECRET_CANARY" not in rendered
    assert json.loads(rendered)["data_policy"]["credentials"] == "masked"
    assert "SECRET_CANARY" not in str(mask_credentials(report))


@pytest.mark.parametrize("format_name", ["json", "zip"])
def test_task_byte_trim_keeps_source_gap_separate(format_name: str) -> None:
    report = {
        "execution": {"kind": "TASK", "status": "COMPLETED"},
        "timeline": [
            {"seq": 1, "event_type": "QUEUED"},
            {"seq": 2, "text": " ".join(map(str, range(10_000)))},
        ],
        "truncation": {"truncated": True, "max_events": 2, "omitted_events_lower_bound": 1},
    }
    rendered = render_report(report, format_name, max_bytes=8_000, max_events=2)
    if format_name == "zip":
        with zipfile.ZipFile(io.BytesIO(rendered.content)) as archive:
            report_json = archive.read("report.json")
    else:
        report_json = rendered.content
    final = json.loads(report_json)
    assert rendered.truncated and not rendered.complete
    assert rendered.event_count == final["summary"]["event_count"] == len(final["timeline"]) == 1
    assert rendered.total_events == final["truncation"]["total_task_events"] == 2
    assert rendered.omitted_events == final["truncation"]["omitted_task_events"] == 1
    assert final["truncation"]["omitted_events_lower_bound"] == 1
