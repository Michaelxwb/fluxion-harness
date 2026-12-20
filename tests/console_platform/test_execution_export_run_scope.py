"""Execution export Run scope, single model projection and failure evidence (INV-23)."""

from __future__ import annotations

import uuid

import muad_console_platform.application.execution_export_view as view
import pytest
from muad_console_platform.application.execution_diagnosis import build_diagnosis
from muad_console_platform.application.execution_export_render import (
    render_calls_csv,
    render_failures_csv,
)
from muad_console_platform.application.execution_export_view import build_report
from muad_console_platform.infrastructure.repositories.execution_export_repository import (
    ExecutionExportBundle,
    ExportSection,
)

pytestmark = pytest.mark.unit

RUN_ID = str(uuid.uuid4())
AGENT_ID = str(uuid.uuid4())
USER_ID = str(uuid.uuid4())


def _section(name: str, rows: list[dict[str, object]]) -> tuple[str, ExportSection]:
    return name, ExportSection(status="ok", rows=tuple(rows))


def _model(
    audit_id: str,
    created: str | None,
    *,
    status: str = "OK",
    latency: int = 100,
    input_tokens: int = 10,
    output_tokens: int = 2,
    retry_reason: str | None = None,
    **extra: object,
) -> dict[str, object]:
    return {
        "id": audit_id,
        "create_time": created,
        "provider": "openai",
        "model": "gpt-test",
        "attempt": 0,
        "status": status,
        "retry_reason": retry_reason,
        "error_code": None,
        "latency_ms": latency,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        **extra,
    }


def _event(
    seq: int,
    event_type: str,
    *,
    created: str = "2026-11-09T10:00:01+00:00",
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "seq": seq,
        "event_type": event_type,
        "create_time": created,
        "payload_json": dict(payload or {}),
        "artifact_id": None,
    }


def _bundle(
    *,
    kind: str = "RUN",
    status: str = "COMPLETED",
    end_time: str | None = "2026-11-09T10:00:03+00:00",
    events: list[dict[str, object]] | None = None,
    models: list[dict[str, object]] | None = None,
    tools: list[dict[str, object]] | None = None,
    task_events: list[dict[str, object]] | None = None,
) -> ExecutionExportBundle:
    record: dict[str, object] = {
        "id": RUN_ID if kind == "RUN" else str(uuid.uuid4()),
        "agent_id": AGENT_ID,
        "user_id": USER_ID,
        "status": status,
        "error_code": None,
        "error_message": None,
        "input_text": "question",
        "start_time": "2026-11-09T10:00:00+00:00",
        "end_time": end_time,
        "finished_at": end_time,
        "deadline_at": "2026-11-09T10:10:00+00:00",
    }
    sections = dict(
        [
            _section("runtime.canonical_event", events or []),
            _section("runtime.model_invocation_audit", models or []),
            _section("runtime.tool_call_audit", tools or []),
            _section("task.task_event", task_events or []),
        ]
    )
    return ExecutionExportBundle(
        kind=kind,
        record=record,
        sections=sections,
        database_snapshot={
            "snapshot_time": "2026-11-09 10:00:04+00:00",
            "transaction_read_only": "on",
            "transaction_isolation": "repeatable read",
        },
    )


def test_model_calls_single_projection_classifies_run_post_run_and_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = [
        _event(1, "model.started", payload={"model_audit_id": "main-1"}),
        _event(2, "model.completed", payload={"model_audit_id": "main-1"}),
        _event(3, "model.started", payload={"model_audit_id": "summary-1"}),
        _event(4, "MEMORY_CONSOLIDATED", payload={"model_audit_id": "memory-event"}),
    ]
    models = [
        _model("main-1", "2026-11-09T10:00:01+00:00", latency=100),
        _model(
            "summary-1",
            "2026-11-09T10:00:02+00:00",
            status="RETRY",
            latency=50,
            retry_reason="RATE_LIMITED",
            input_tokens=4,
            output_tokens=1,
        ),
        # Explicit memory consolidation ownership wins even when create_time is before end.
        _model("memory-owner", "2026-11-09T10:00:02+00:00", latency=70, owner_type="MEMORY_JOB"),
        _model("memory-event", "2026-11-09T10:00:01+00:00", latency=60),
        # BACKGROUND alone does not classify POST_RUN: before end_time it stays RUN.
        _model(
            "background-run",
            "2026-11-09T10:00:01.500000+00:00",
            latency=30,
            workload="BACKGROUND",
        ),
        # After end_time is the auxiliary POST_RUN bound even without explicit ownership.
        _model(
            "post-time",
            "2026-11-09T10:00:04+00:00",
            latency=200,
            workload="BACKGROUND",
        ),
        _model("missing-time", None, latency=40),
    ]
    bundle = _bundle(status="COMPLETED", events=events, models=models)
    original = view._project_model_calls
    calls = {"count": 0}

    def counted(bundle_arg):
        calls["count"] += 1
        return original(bundle_arg)

    monkeypatch.setattr(view, "_project_model_calls", counted)
    report = build_report(bundle, build_diagnosis(bundle))

    assert calls["count"] == 1, "build_report must project model calls exactly once"
    by_id = {item["audit_id"]: item for item in report["model_calls"]}
    assert len(by_id) == len(models)
    assert by_id["main-1"]["scope"] == "RUN"
    assert by_id["main-1"]["scope_basis"] == "DEDICATED_EVENT"
    assert by_id["summary-1"]["scope"] == "RUN"
    assert by_id["summary-1"]["scope_basis"] == "DEDICATED_EVENT"
    assert by_id["memory-event"]["scope"] == "POST_RUN"
    assert by_id["memory-event"]["scope_basis"] == "DEDICATED_EVENT"
    assert by_id["memory-owner"]["scope"] == "POST_RUN"
    assert by_id["background-run"]["scope"] == "RUN"
    assert by_id["background-run"]["scope_basis"] == "RUN_END_TIME"
    assert by_id["post-time"]["scope"] == "POST_RUN"
    assert by_id["post-time"]["scope_basis"] == "RUN_END_TIME"
    assert by_id["missing-time"]["scope"] == "RUN"
    assert by_id["missing-time"]["scope_basis"] == "DEFAULT_RUN_UNKNOWN"

    summary = report["summary"]
    assert summary["model_call_count"] == 4
    assert summary["retry_count"] == 1
    assert summary["total_model_latency_ms"] == 100 + 50 + 30 + 40
    model_slow = [item for item in summary["slowest_steps"] if item["node_type"] == "MODEL_CALL"]
    assert all(item["scope"] == "RUN" for item in model_slow)
    assert [item["duration_ms"] for item in model_slow] == [100, 50, 40, 30]
    assert summary["model_call_scope"]["scope_counts"] == {
        "RUN": 4,
        "POST_RUN": 3,
        "TASK": 0,
    }
    limitations = " ".join(summary["model_call_scope"]["limitations"])
    assert "BACKGROUND" in limitations
    assert "create_time" in limitations


def test_unfinished_run_and_missing_times_default_to_run_unknown() -> None:
    running = _bundle(
        status="RUNNING",
        end_time=None,
        models=[_model("call-1", "2026-11-09T10:00:04+00:00", latency=15)],
    )
    report = build_report(running, build_diagnosis(running))
    assert report["model_calls"][0]["scope"] == "RUN"
    assert report["model_calls"][0]["scope_basis"] == "DEFAULT_RUN_UNKNOWN"
    assert report["summary"]["model_call_count"] == 1

    missing = _bundle(
        status="COMPLETED",
        end_time=None,
        models=[_model("call-2", "2026-11-09T10:00:04+00:00", latency=25)],
    )
    report = build_report(missing, build_diagnosis(missing))
    assert report["model_calls"][0]["scope"] == "RUN"
    assert report["model_calls"][0]["scope_basis"] == "DEFAULT_RUN_UNKNOWN"
    assert report["summary"]["total_model_latency_ms"] == 25


def test_task_export_keeps_its_own_model_scope_and_counts() -> None:
    root_id = str(uuid.uuid4())
    task_events = [
        {
            "id": str(uuid.uuid4()),
            "entity_id": root_id,
            "seq": 1,
            "event_type": "MODEL_CALL",
            "create_time": "2026-11-09T10:00:01+00:00",
            "payload_json": {
                "state": "STARTED",
                "model_id": "task-model",
            },
        },
        {
            "id": str(uuid.uuid4()),
            "entity_id": root_id,
            "seq": 2,
            "event_type": "MODEL_CALL",
            "create_time": "2026-11-09T10:00:02+00:00",
            "payload_json": {
                "state": "COMPLETED",
                "model_id": "task-model",
                "outcome": {"status": "OK"},
            },
        },
    ]
    bundle = _bundle(kind="TASK", status="COMPLETED", task_events=task_events)
    bundle.record["id"] = root_id
    report = build_report(bundle, build_diagnosis(bundle))

    assert len(report["model_calls"]) == 1
    assert report["model_calls"][0]["scope"] == "TASK"
    assert report["model_calls"][0]["scope_basis"] == "TASK_EXECUTION"
    assert report["summary"]["model_call_count"] == 1


def test_success_run_failure_evidence_comes_from_tool_audit_and_never_fakes_decisive() -> None:
    tool_call_id = "call-skill-stdout"
    tool_row = {
        "id": str(uuid.uuid4()),
        "create_time": "2026-11-09T10:00:01+00:00",
        "tool_call_id": tool_call_id,
        "tool_name": "execute",
        "tool_kind": "SKILL",
        "status": "OK",
        "business_status": "FAILED",
        "failure_layer": "CONTENT",
        "error_code": "SKILL_STDOUT_LIMIT",
        "error_message": "Skill standard output or error output exceeded the allowed limit.",
        "exit_code": 0,
        "output_truncated": True,
        "evidence_preview": "partial",
        "retryable": False,
        "retry_disposition": "BLOCK",
        "agent_disposition": "CONTINUE",
        "diagnostic_json": {
            "output_notice": "SKILL_STDOUT_LIMIT",
            "output_truncated": True,
            "profile_failure_cause": "TRUNCATION",
            "result_error_code": "SKILL_RESULT_INVALID",
        },
        "latency_ms": 20,
    }
    duplicate_finalization = _event(
        1,
        "RUN_COMPLETED",
        payload={
            "status": "COMPLETED",
            "finalization": {
                "business_failure_evidence": {
                    "failures": [
                        {
                            "tool": "execute",
                            "tool_call_id": tool_call_id,
                            "business_status": "FAILED",
                            "failure_layer": "CONTENT",
                            "error_code": "SKILL_STDOUT_LIMIT",
                            "diagnostic": None,
                        }
                    ],
                    "last_failure": {
                        "tool_call_id": tool_call_id,
                        "error_code": "SKILL_STDOUT_LIMIT",
                    },
                    "decisive_failure": {
                        "tool_call_id": tool_call_id,
                        "error_code": "SKILL_STDOUT_LIMIT",
                    },
                    "trigger_tool_call_id": None,
                    "source_tool_call_id": None,
                    "repeat_count": 0,
                }
            },
        },
    )
    bundle = _bundle(
        status="COMPLETED",
        events=[duplicate_finalization],
        tools=[tool_row, dict(tool_row)],  # duplicate tool audit row by stable tool_call_id
    )
    report = build_report(bundle, build_diagnosis(bundle))

    assert report["execution"]["outcome"] == "SUCCEEDED"
    evidence = report["failure_evidence"]
    assert len(evidence["failures"]) == 1, "tool_call_id deduplicates finalization/audit rows"
    failure = evidence["failures"][0]
    assert failure["error_code"] == "SKILL_STDOUT_LIMIT"
    assert failure["output_truncated"] is True
    assert failure["diagnostic"]["output_notice"] == "SKILL_STDOUT_LIMIT"
    assert failure["diagnostic"]["profile_failure_cause"] == "TRUNCATION"
    assert failure["occurred_at"] is not None
    assert evidence["decisive_failure"] is None
    assert evidence["last_failure"] is not None
    assert report["diagnosis"]["primary_failure"] is None

    calls_csv = render_calls_csv(report)
    failures_csv = render_failures_csv(report)
    assert "SKILL_STDOUT_LIMIT" in calls_csv
    assert "output_notice" in calls_csv
    assert "SKILL_STDOUT_LIMIT" in failures_csv
    assert "output_notice" in failures_csv
