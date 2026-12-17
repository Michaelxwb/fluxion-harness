"""TASK 导出：timeline 来自 task_event，tasks.events 按 entity_id 归组，TASK 有开始时间。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from muad_console_platform.application.execution_diagnosis import build_diagnosis
from muad_console_platform.application.execution_export_view import build_report
from muad_console_platform.infrastructure.repositories.execution_export_repository import (
    ExecutionExportBundle,
    ExportSection,
)

TASK_ID = uuid.uuid4()
START = datetime(2026, 11, 18, 8, 15, 5, tzinfo=UTC)
END = START + timedelta(seconds=12)


def _bundle() -> ExecutionExportBundle:
    task_event = {
        "id": uuid.uuid4(),
        "tenant_id": "default",
        "entity_type": "EXECUTION",
        "entity_id": TASK_ID,
        "seq": 1,
        "event_type": "TOOL_CALL",
        "payload_json": {
            "state": "COMPLETED",
            "tool_call_id": "call-1",
            "tool_name": "execute",
            "status": "FAILED",
            "error_code": "SKILL_EXECUTION_FAILED",
            "result": '{"error":{"code":"SKILL_EXECUTION_FAILED","message":"missing --company-id"}}',
        },
        "create_time": (START + timedelta(seconds=3)).isoformat(),
    }
    failed_event = {
        **task_event,
        "id": uuid.uuid4(),
        "seq": 2,
        "event_type": "FAILED",
        "payload_json": {"error_code": "TASK_NO_PROGRESS", "error_message": "made no progress"},
        "create_time": END.isoformat(),
    }
    task_row = {
        "id": TASK_ID,
        "tenant_id": "default",
        "parent_id": None,
        "root_id": None,
        "status": "FAILED",
        "error_code": "TASK_NO_PROGRESS",
        "error_message": "agentic execution made no progress",
        "attempt": 1,
        "max_attempts": 3,
        "skill_id": None,
        "source_run_id": None,
        "deadline_at": (END + timedelta(hours=24)).isoformat(),
        "started_at": START.isoformat(),
        "finished_at": END.isoformat(),
        "delivery_status": None,
        "execution_snapshot_json": {},
        "snapshot_hash": "sha256:" + "a" * 64,
        "agent_name": "demo01",
        "actor_name": "Jahan02",
    }
    return ExecutionExportBundle(
        kind="TASK",
        record=task_row,
        sections={
            "task.task_execution": ExportSection(status="ok", rows=(task_row,)),
            "task.task_event": ExportSection(status="ok", rows=(task_event, failed_event)),
        },
        database_snapshot={"snapshot_time": START.isoformat()},
    )


def test_task_export_uses_task_events_and_started_at() -> None:
    bundle = _bundle()
    report = build_report(bundle, build_diagnosis(bundle))

    assert [item["event_type"] for item in report["timeline"]] == ["TOOL_CALL", "FAILED"]
    assert report["timeline"][0]["tool_call_id"] == "call-1"
    assert report["execution"]["start_time"] is not None
    assert report["execution"]["duration_ms"] == 12000
    assert report["execution"]["agent"]["name"] == "demo01"
    assert report["execution"]["actor"]["name"] == "Jahan02"
    assert report["tasks"][0]["events"][0]["event_type"] == "TOOL_CALL"
    assert report["tasks"][0]["events"][1]["event_type"] == "FAILED"


def test_task_export_does_not_claim_success_for_cancelled() -> None:
    bundle = _bundle()
    report = build_report(bundle, build_diagnosis(bundle))
    assert report["diagnosis"]["outcome"] == "FAILED"


def test_scheduled_task_counts_completed_calls_once() -> None:
    from muad_console_platform.application.execution_export_render import (
        render_calls_csv,
        render_failures_csv,
        render_markdown,
    )

    bundle = _bundle()
    bundle.record.update(
        status="COMPLETED", error_code=None, result_json={"result_status": "needs_attention"}
    )
    events = []
    for index in range(57):
        kind = "MODEL_CALL" if index % 2 == 0 else "TOOL_CALL"
        for state in ("STARTED", "COMPLETED"):
            payload = {"state": state, "tool_call_id": str(index), "status": "OK"}
            if index == 1 and state == "COMPLETED":
                payload["outcome"] = {"business_status": "FAILED", "failure_layer": "INPUT",
                                      "error_code": "SCHEMA_INVALID"}
            events.append({"entity_id": TASK_ID, "id": uuid.uuid4(), "event_type": kind,
                           "seq": len(events)+1, "payload_json": payload, "create_time": START.isoformat()})
    events.extend([events[3], {**events[3], "entity_id": uuid.uuid4(), "seq": 999}])
    bundle.sections["task.task_event"] = ExportSection(status="ok", rows=tuple(events))
    bundle.sections["runtime.tool_call_audit"] = ExportSection(status="ok", rows=({"status": "FAILED"},))
    report = build_report(bundle, build_diagnosis(bundle))
    assert report["summary"]["model_call_count"] == 29
    assert report["summary"]["tool_call_count"] == 28
    assert report["summary"]["failure_count"] == 1
    assert report["execution"]["status"] == "COMPLETED"
    assert report["execution"]["delivery_status"] == "UNKNOWN"
    assert report["tool_calls"][0]["exit_code"] is None
    assert render_calls_csv(report).count("SCHEMA_INVALID") == 1
    assert render_failures_csv(report).count("SCHEMA_INVALID") == 1
    assert "needs_attention" in render_markdown(report)
    assert "SCHEMA_INVALID" in render_markdown(report)


def test_task_failed_event_evidence_reaches_diagnosis_report_and_render() -> None:
    from muad_console_platform.application.execution_export_render import (
        render_failures_csv,
        render_markdown,
    )

    bundle = _bundle()
    events = list(bundle.sections["task.task_event"].rows)
    failed_event = dict(events[1])
    failed_event["payload_json"] = {
        "error_code": "TASK_NO_PROGRESS",
        "error_message": "made no progress",
        "failure_layer": "CONTENT",
        "exit_code": 3,
        "output_truncated": True,
        "evidence_preview": "stderr: missing failure envelope",
    }
    bundle.sections["task.task_event"] = ExportSection(
        status="ok", rows=(events[0], failed_event)
    )

    diagnosis = build_diagnosis(bundle)
    primary = diagnosis.primary_failure
    assert primary is not None
    assert primary.node_type == "TASK"
    assert primary.failure_layer == "CONTENT"
    assert primary.exit_code == 3
    assert primary.output_truncated is True
    assert primary.evidence_preview == "stderr: missing failure envelope"

    report = build_report(bundle, diagnosis)
    evidence = report["failure_evidence"]["failures"]
    assert any(
        item.get("source") == "TASK_EVENT"
        and item.get("evidence_preview") == "stderr: missing failure envelope"
        and item.get("exit_code") == 3
        and item.get("output_truncated") is True
        for item in evidence
    )
    assert report["timeline"][1]["evidence_preview"] == "stderr: missing failure envelope"
    markdown = render_markdown(report)
    assert "## 失败证据" in markdown
    assert "stderr: missing failure envelope" in markdown
    assert "layer=CONTENT" in markdown
    failures_csv = render_failures_csv(report)
    assert "stderr: missing failure envelope" in failures_csv
    assert "CONTENT" in failures_csv


def test_task_blocked_result_is_business_attention_not_success_without_failures() -> None:
    bundle = _bundle()
    bundle.record.update(
        status="COMPLETED",
        error_code=None,
        result_json={"result_status": "blocked", "text": "sandbox unavailable"},
    )
    diagnosis = build_diagnosis(bundle)
    report = build_report(bundle, diagnosis)

    assert any(item.code == "BUSINESS_ATTENTION" for item in diagnosis.insights)
    assert report["execution"]["result_status"]
    from muad_console_platform.application.execution_export_render import render_markdown

    assert "业务结果" in render_markdown(report)
