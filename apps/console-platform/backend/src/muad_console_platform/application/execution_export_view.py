"""Build the report view from a collected execution bundle.

The view is deliberately a plain dict with a stable schema: JSON rendering, Markdown
summary and CSV all consume the same shape. Diagnostic fields stay raw; the renderer
is responsible for masking credential-shaped keys before writing the artifact.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from muad_common.task_delivery import business_status, delivery_summary
from muad_contracts.tool_events import restore_tool_content
from muad_contracts.webchat import WebchatExecutionStatus

from ..infrastructure.repositories.execution_export_repository import (
    ExecutionExportBundle,
    ExportSection,
)
from .audit_query_service import format_console_time
from .execution_diagnosis import Diagnosis, service_for, task_event_evidence

SCHEMA_VERSION = 1
SUPPLEMENTAL_SECTIONS = (
    "runtime.run_continuation",
    "runtime.tool_result_inbox",
    "runtime.run_submission",
    "runtime.run_interrupt",
    "runtime.tool_control_outbox",
    "runtime.artifact",
)
REPORT_DATA_POLICY = {
    "diagnostic_fields": "raw",
    "credentials": "masked",
    "conversation_text": "included",
    "admin_only": True,
}


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _time_text(value: Any) -> str | None:
    parsed = _parse_time(value)
    return format_console_time(parsed) if parsed else (str(value) if value else None)


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _section_rows(bundle: ExecutionExportBundle, name: str) -> tuple[dict[str, Any], ...]:
    section = bundle.sections.get(name)
    return section.rows if isinstance(section, ExportSection) and section.status == "ok" else ()


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _duration_ms(start: Any, end: Any) -> int | None:
    first, last = _parse_time(start), _parse_time(end)
    if first is None or last is None:
        return None
    return max(0, int((last - first).total_seconds() * 1000))


def _compaction_stats(timeline: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Derive compaction counts from existing events; no new storage or DB writes."""
    budget_fired = 0
    groups_dropped = 0
    dropped_records = 0
    marker_only = 0
    degraded_events = 0
    degraded_occurrences = 0
    unique_degraded: set[str] = set()
    summary_fired = 0
    summary_groups = 0
    summary_bytes_saved = 0
    for event in timeline:
        if event.get("event_type") != "CONTEXT_COMPACTED":
            continue
        payload = _mapping(event.get("payload"))
        layers = _mapping(payload.get("layers"))
        for name, raw_layer in layers.items():
            layer = _mapping(raw_layer)
            if layer.get("fired") is not True:
                continue
            layer_name = str(layer.get("layer") or name)
            if layer_name == "summary":
                summary_fired += 1
                summary_groups += _int(layer.get("groups")) or 0
                summary_bytes_saved += _int(layer.get("bytes_saved")) or 0
            if layer_name != "budget":
                continue
            budget_fired += 1
            groups = _int(layer.get("groups")) or 0
            bytes_saved = _int(layer.get("bytes_saved")) or 0
            groups_dropped += groups
            dropped_records += _int(layer.get("dropped_records")) or 0
            degraded_groups = _int(layer.get("degraded_groups")) or 0
            if groups == 0 and bytes_saved == 0:
                marker_only += 1
            if degraded_groups > 0:
                degraded_events += 1
                degraded_occurrences += degraded_groups
                call_ids = layer.get("degraded_call_ids")
                if isinstance(call_ids, list) and call_ids:
                    unique_degraded.update(
                        f"call:{item}" for item in call_ids if isinstance(item, str) and item
                    )
                else:
                    tools = layer.get("degraded_tools")
                    if isinstance(tools, list):
                        unique_degraded.update(
                            f"label:{item}" for item in tools if isinstance(item, str) and item
                        )
    return {
        "budget_fired": budget_fired,
        "groups_dropped": groups_dropped,
        "dropped_records": dropped_records,
        "marker_only": marker_only,
        "degraded_occurrences": degraded_occurrences,
        "degraded_unique_results": len(unique_degraded),
        "degraded_event_count": degraded_events,
        "summary_fired": summary_fired,
        "summary_groups": summary_groups,
        "summary_bytes_saved": summary_bytes_saved,
    }


def _summary(
    bundle: ExecutionExportBundle,
    diagnosis: Diagnosis,
    timeline: list[dict[str, Any]],
    projected_models: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    record = bundle.record
    if projected_models is None:
        projected_models = _project_model_calls(bundle)
    counted_models = [
        row
        for row in projected_models
        if row["scope"] == ("TASK" if bundle.kind == "TASK" else "RUN")
    ]
    tools = bundle.calls.tools
    egress = _section_rows(bundle, "runtime.egress_audit")
    operations = _section_rows(bundle, "runtime.tool_operation")
    tasks = _section_rows(bundle, "task.task_execution")
    start = _parse_time(record.get("start_time"))
    end = _parse_time(record.get("end_time") or record.get("finished_at"))
    deadline = _parse_time(record.get("deadline_at"))
    timing: dict[str, Any] = {}
    if start and end:
        timing["elapsed_seconds"] = round((end - start).total_seconds(), 3)
    queued = _parse_time(record.get("queued_at"))
    if queued and start:
        timing["queue_wait_ms"] = max(0, int((start - queued).total_seconds() * 1000))
    if deadline and end:
        gap = (deadline - end).total_seconds()
        timing["seconds_before_absolute_deadline"] = round(gap, 3)
        timing["ended_before_absolute_deadline"] = gap > 0
    slow: list[dict[str, Any]] = []
    for row in counted_models:
        latency = _int(row.get("latency_ms"))
        if latency is not None:
            slow.append(
                {
                    "node_type": "MODEL_CALL",
                    "label": f"{row.get('provider')}/{row.get('model')}",
                    "duration_ms": latency,
                    "status": row.get("status"),
                    "error_code": row.get("error_code"),
                    "scope": row["scope"],
                    "scope_basis": row["scope_basis"],
                }
            )
    for row in tools:
        latency = _int(row.get("latency_ms"))
        if latency is not None:
            slow.append(
                {
                    "node_type": "TOOL_CALL",
                    "label": str(row.get("tool_name") or ""),
                    "duration_ms": latency,
                    "status": row.get("status"),
                    "error_code": row.get("error_code"),
                }
            )
    for row in egress:
        latency = _int(row.get("latency_ms"))
        if latency is not None:
            slow.append(
                {
                    "node_type": "EGRESS_CALL",
                    "label": str(row.get("target") or ""),
                    "duration_ms": latency,
                    "status": row.get("result_status"),
                    "error_code": row.get("error_code"),
                }
            )
    slow.sort(key=lambda item: item["duration_ms"], reverse=True)
    scope_counts = Counter(str(row["scope"]) for row in projected_models)
    basis_counts = Counter(str(row["scope_basis"]) for row in projected_models)
    compaction = _compaction_stats(timeline)
    return {
        "calls_partial": bundle.calls.incomplete
        or bool(bundle.truncation.get("truncated") or bundle.warnings),
        "event_count": len(timeline),
        "model_call_count": len(counted_models),
        "tool_call_count": len(tools),
        "egress_call_count": len(egress),
        "operation_count": len(operations),
        "task_count": len(tasks),
        "failure_count": len(diagnosis.contributing_failures) + (1 if diagnosis.primary_failure else 0),
        "retry_count": sum(1 for row in counted_models if row.get("status") == "RETRY"),
        "total_model_latency_ms": sum(_int(row.get("latency_ms")) or 0 for row in counted_models),
        "total_tool_latency_ms": sum(_int(row.get("latency_ms")) or 0 for row in tools),
        "timing": timing,
        "slowest_steps": slow[:5],
        "compaction": compaction,
        "degraded_occurrences": compaction["degraded_occurrences"],
        "degraded_unique_results": compaction["degraded_unique_results"],
        "model_call_scope": {
            "basis": (
                "Run aggregates count only model calls with scope=RUN; model_calls retains "
                "all rows with scope and scope_basis. TASK exports keep their own execution scope."
            ),
            "limitations": [
                "model_invocation_audit has no workload/scope column; classification uses "
                "explicit memory-job attribution, dedicated model-call events, then run end_time "
                "vs audit create_time, otherwise defaults to RUN",
                "create_time is the audit write timestamp, not the exact model call start time",
                "BACKGROUND is only a model-pool scheduling class and never classifies POST_RUN "
                "by itself (run summary compression and post-run memory consolidation both use it)",
                "post-run calls without explicit attribution and outside the run end_time bound "
                "cannot be distinguished and remain visible in model_calls",
            ],
            "scope_counts": {
                key: scope_counts.get(key, 0)
                for key in ("RUN", "POST_RUN", "TASK")
            },
            "scope_basis_counts": dict(sorted(basis_counts.items())),
        },
    }


def _runtime_budget(raw_policy: object) -> dict[str, int | bool | None]:
    policy = _mapping(raw_policy)
    compaction = _mapping(policy.get("compaction"))
    summary = _mapping(compaction.get("summary"))
    enabled = summary.get("enabled")
    threshold = _mapping(compaction.get("tool_result")).get("persist_threshold_bytes")
    values = {
        **{key: policy.get(key) for key in (
            "max_turns", "max_tool_calls", "deadline_ms", "max_model_retries", "max_identical_failures",
        )},
        "history_budget_tokens": compaction.get("history_budget_tokens"),
        "persist_threshold_bytes": threshold,
    }
    return {
        **{key: value if type(value) is int else None for key, value in values.items()},
        "summary_enabled": enabled if isinstance(enabled, bool) else None,
        "summary_model_frozen": bool(policy.get("summary_model")) if isinstance(enabled, bool) else None,
    }


def _task_budget(raw_budget: object) -> dict[str, int | bool | None]:
    budget = _mapping(raw_budget)
    values = {
        "max_turns": budget.get("max_steps"),
        "max_tool_calls": budget.get("max_tool_calls"),
        "deadline_ms": budget.get("deadline_ms"),
        "max_model_retries": budget.get("max_model_retries"),
        "max_identical_failures": budget.get("max_identical_failures"),
        "execution_timeout_sec": budget.get("execution_timeout_sec"),
    }
    return {key: value if type(value) is int else None for key, value in values.items()}


def _execution(bundle: ExecutionExportBundle) -> dict[str, Any]:
    record = bundle.record
    kind = bundle.kind
    task = kind == "TASK"
    snapshot_rows = _section_rows(bundle, "runtime.runtime_snapshot")
    snapshot = None
    if task:
        snapshot_value = _mapping(record.get("execution_snapshot_json"))
        if snapshot_value:
            agent = _mapping(snapshot_value.get("agent"))
            model = _mapping(snapshot_value.get("model"))
            skills = _list(snapshot_value.get("skills"))
            snapshot = {
                "schema_version": snapshot_value.get("schema_version"),
                "hash": record.get("snapshot_hash"),
                "agent_revision": agent.get("revision"),
                "model_id": model.get("id"),
                "model_revision": model.get("revision"),
                "skills": skills,
                "prompt_template_version": snapshot_value.get("prompt_template_version"),
                "mcp_catalog_revision": snapshot_value.get("mcp_catalog_revision"),
                "mcp_catalog_hash": snapshot_value.get("mcp_catalog_hash"),
                "effective_budget": _task_budget(snapshot_value.get("budget")),
            }
    elif snapshot_rows:
        row = snapshot_rows[0]
        agent = _mapping(row.get("agent_json"))
        model = _mapping(row.get("model_json"))
        skills = _list(row.get("skill_catalog_json"))
        mcp = _mapping(row.get("mcp_catalog_json"))
        snapshot = {
            "schema_version": row.get("schema_version"),
            "hash": row.get("content_hash"),
            "agent_revision": row.get("agent_revision") or agent.get("revision"),
            "model_id": model.get("model_id") or model.get("id"),
            "model_revision": row.get("model_revision") or model.get("revision"),
            "skills": skills,
            "prompt_template_version": row.get("prompt_template_version"),
            "mcp_catalog_revision": mcp.get("revision"),
            "mcp_catalog_hash": mcp.get("hash"),
            "effective_budget": _runtime_budget(row.get("policy_json")),
        }
    start = record.get("started_at") if task else record.get("start_time")
    end = record.get("end_time") or record.get("finished_at")
    return {
        "kind": kind,
        "id": str(record.get("id")),
        "status": record.get("status"),
        "outcome": None,
        "error_code": record.get("error_code"),
        "error_message": record.get("error_message"),
        "trace_id": record.get("trace_id"),
        "run_id": str(record.get("id"))
        if kind == "RUN"
        else (str(record.get("source_run_id")) if record.get("source_run_id") else None),
        "task_id": str(record.get("id")) if task else None,
        "start_time": _time_text(start),
        "end_time": _time_text(end),
        "duration_ms": _duration_ms(start, end),
        "deadline_at": _time_text(record.get("deadline_at")),
        "agent": {
            "id": str(record.get("agent_id")) if record.get("agent_id") else None,
            "name": record.get("agent_name"),
        },
        "actor": {
            "id": str(record.get("user_id") or record.get("actor_user_id") or "") or None,
            "name": record.get("actor_name"),
        },
        "attempt": record.get("attempt") if task else None,
        "max_attempts": record.get("max_attempts") if task else None,
        "skill_id": str(record.get("skill_id")) if task and record.get("skill_id") else None,
        "intent_key": record.get("intent_key") if task else None,
        "source_run_id": str(record.get("source_run_id")) if task and record.get("source_run_id") else None,
        "delivery_status": record.get("delivery_status") if task else None,
        "input_text": record.get("input_text") if kind == "RUN" else None,
        "input": record.get("input_json") if task else None,
        "result": record.get("result_json") if task else None,
        "snapshot": snapshot,
        "finalization": _finalization(bundle),
    }


def _finalization(bundle: ExecutionExportBundle) -> dict[str, Any] | None:
    """最近一次失败终态的平台收尾事实；成功/取消没有完整 finalization。"""
    for row in reversed(_section_rows(bundle, "runtime.canonical_event")):
        payload = _mapping(row.get("payload_json"))
        value = payload.get("finalization")
        if isinstance(value, Mapping):
            return dict(value)
    return None


def _timeline(bundle: ExecutionExportBundle) -> list[dict[str, Any]]:
    if bundle.kind == "TASK":
        task_rows = _section_rows(bundle, "task.task_event")
        return _task_event_timeline(bundle, list(task_rows))
    rows = _section_rows(bundle, "runtime.canonical_event")
    events: list[dict[str, Any]] = []
    previous = None
    for row in rows:
        payload = _mapping(row.get("payload_json"))
        if row.get("event_type") == "TOOL_CALL":
            payload = restore_tool_content(payload)
        elif row.get("event_type") == "RUN_STAGE":
            payload = WebchatExecutionStatus.restore_fields(payload)
        current = _parse_time(row.get("create_time"))
        elapsed = None
        interval = None
        origin = _parse_time(bundle.record.get("start_time"))
        if origin and current:
            elapsed = max(0, int((current - origin).total_seconds() * 1000))
        if previous and current:
            interval = max(0, int((current - previous).total_seconds() * 1000))
        previous = current
        text = payload.get("text") if isinstance(payload.get("text"), str) else None
        events.append(
            {
                "seq": row.get("seq"),
                "event_type": row.get("event_type"),
                "create_time": _time_text(row.get("create_time")),
                "elapsed_ms": elapsed,
                "interval_ms": interval,
                "status": payload.get("status") or payload.get("terminal_status"),
                "error_code": payload.get("error_code"),
                "service": service_for(
                    "EVENT",
                    str(payload.get("error_code") or "") or None,
                    has_task=bool(payload.get("task_id")),
                ),
                "tool_call_id": payload.get("tool_call_id"),
                "task_id": payload.get("task_id"),
                "operation_id": payload.get("operation_id"),
                "has_artifact": bool(row.get("artifact_id")),
                "text": text,
                "payload": dict(payload),
            }
        )
    return events


def _task_event_timeline(
    bundle: ExecutionExportBundle, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """TASK 的审计事件就是 timeline；按 task_event 的 seq 与 create_time 展示。"""
    events: list[dict[str, Any]] = []
    previous = None
    origin = _parse_time(bundle.record.get("started_at"))
    for row in rows:
        payload = _mapping(row.get("payload_json"))
        current = _parse_time(row.get("create_time"))
        elapsed = None
        interval = None
        if origin and current:
            elapsed = max(0, int((current - origin).total_seconds() * 1000))
        if previous and current:
            interval = max(0, int((current - previous).total_seconds() * 1000))
        previous = current
        error_code = _mapping(payload.get("outcome")).get("error_code") or payload.get("error_code")
        evidence = task_event_evidence(payload)
        text = payload.get("text") if isinstance(payload.get("text"), str) else None
        events.append(
            {
                "seq": row.get("seq"),
                "event_type": row.get("event_type"),
                "create_time": _time_text(row.get("create_time")),
                "elapsed_ms": elapsed,
                "interval_ms": interval,
                "status": payload.get("status") or payload.get("state"),
                "error_code": error_code,
                "source_error_code": evidence.get("source_error_code"),
                "failure_layer": evidence.get("failure_layer"),
                "exit_code": evidence.get("exit_code"),
                "output_truncated": evidence.get("output_truncated"),
                "evidence_preview": evidence.get("evidence_preview"),
                "service": service_for(
                    "EVENT",
                    str(error_code or "") or None,
                    has_task=row.get("entity_type") == "EXECUTION",
                ),
                "tool_call_id": payload.get("tool_call_id"),
                "task_id": str(row.get("entity_id")) if row.get("entity_type") == "EXECUTION" else None,
                "operation_id": payload.get("operation_id"),
                "has_artifact": bool(payload.get("artifact_id")),
                "text": text,
                "payload": dict(payload),
            }
        )
    return events


_RUN_MODEL_EVENT_TYPES = frozenset(
    {"model.started", "model.completed", "MODEL_CALL_STARTED", "MODEL_CALL_COMPLETED"}
)
_MEMORY_EVENT_TYPES = frozenset(
    {"MEMORY_CONSOLIDATED", "MEMORY_CONSOLIDATION", "MEMORY_CONSOLIDATION_CALL"}
)
_ACTIVE_RUN_STATUSES = frozenset(
    {"CREATED", "RUNNING", "WAITING_TOOL", "WAITING_INPUT", "QUEUED", "WAITING"}
)


def _event_model_ids(bundle: ExecutionExportBundle) -> tuple[set[str], set[str]]:
    run_ids: set[str] = set()
    memory_ids: set[str] = set()
    for row in _section_rows(bundle, "runtime.canonical_event"):
        event_type = str(row.get("event_type") or "")
        payload = _mapping(row.get("payload_json"))
        audit_id = payload.get("model_audit_id")
        if not isinstance(audit_id, str) or not audit_id:
            continue
        if event_type in _MEMORY_EVENT_TYPES:
            memory_ids.add(audit_id)
        elif event_type in _RUN_MODEL_EVENT_TYPES:
            run_ids.add(audit_id)
    return run_ids, memory_ids


def _explicit_row_scope(row: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Read only explicit attribution columns if a bundle provides them."""
    for key in ("owner_type", "owner_kind", "call_owner_type"):
        value = row.get(key)
        if not isinstance(value, str):
            continue
        normalized = value.strip().upper()
        if normalized in {"MEMORY_JOB", "MEMORY_CONSOLIDATION", "POST_RUN"}:
            return "POST_RUN", "WORKLOAD"
        if normalized in {"RUN", "MAIN", "SUMMARY"}:
            return "RUN", "WORKLOAD"
    owner = row.get("call_owner") or row.get("owner")
    if isinstance(owner, Mapping):
        kind = owner.get("kind")
        if isinstance(kind, str):
            normalized = kind.strip().upper()
            if normalized in {"MEMORY_JOB", "MEMORY_CONSOLIDATION", "POST_RUN"}:
                return "POST_RUN", "WORKLOAD"
            if normalized in {"RUN", "MAIN", "SUMMARY"}:
                return "RUN", "WORKLOAD"
    return None, None


def _model_scope(
    bundle: ExecutionExportBundle,
    row: Mapping[str, Any],
    *,
    run_event_ids: set[str],
    memory_event_ids: set[str],
    run_ended: bool,
    end_time: datetime | None,
) -> tuple[str, str]:
    if bundle.kind == "TASK":
        return "TASK", "TASK_EXECUTION"
    audit_id = str(row.get("id") or "")
    if audit_id and audit_id in memory_event_ids:
        return "POST_RUN", "DEDICATED_EVENT"
    explicit_scope, explicit_basis = _explicit_row_scope(row)
    if explicit_scope == "POST_RUN":
        return explicit_scope, explicit_basis or "WORKLOAD"
    if audit_id and audit_id in run_event_ids:
        return "RUN", "DEDICATED_EVENT"
    if explicit_scope == "RUN":
        return "RUN", explicit_basis or "WORKLOAD"
    created = _parse_time(row.get("create_time"))
    if run_ended and end_time is not None and created is not None:
        return ("POST_RUN" if created > end_time else "RUN"), "RUN_END_TIME"
    return "RUN", "DEFAULT_RUN_UNKNOWN"


def _project_model_calls(bundle: ExecutionExportBundle) -> list[dict[str, Any]]:
    """Single projection consumed by model_calls and every Run summary aggregate."""
    run_event_ids: set[str] = set()
    memory_event_ids: set[str] = set()
    if bundle.kind == "RUN":
        run_event_ids, memory_event_ids = _event_model_ids(bundle)
    record = bundle.record
    end_time = _parse_time(record.get("end_time") or record.get("finished_at"))
    status = str(record.get("status") or "").upper()
    run_ended = end_time is not None and status not in _ACTIVE_RUN_STATUSES
    projected: list[dict[str, Any]] = []
    for row in bundle.calls.models:
        scope, basis = _model_scope(
            bundle,
            row,
            run_event_ids=run_event_ids,
            memory_event_ids=memory_event_ids,
            run_ended=run_ended,
            end_time=end_time,
        )
        projected.append(
            {
                "audit_id": str(row.get("id")),
                "occurred_at": _time_text(row.get("create_time")),
                "provider": row.get("provider"),
                "model": row.get("model"),
                "attempt": row.get("attempt"),
                "status": row.get("status"),
                "retry_reason": row.get("retry_reason"),
                "error_code": row.get("error_code"),
                "input_tokens": row.get("input_tokens"),
                "output_tokens": row.get("output_tokens"),
                "cached_tokens": row.get("cached_tokens"),
                "uncached_tokens": _uncached(row.get("input_tokens"), row.get("cached_tokens")),
                "latency_ms": row.get("latency_ms"),
                "scope": scope,
                "scope_basis": basis,
            }
        )
    return projected


def _uncached(inputs: object, cached: object) -> int | None:
    if isinstance(inputs, int) and isinstance(cached, int) and 0 <= cached <= inputs:
        return inputs - cached
    return None


def _model_calls(bundle: ExecutionExportBundle) -> list[dict[str, Any]]:
    return _project_model_calls(bundle)


def _tool_calls(bundle: ExecutionExportBundle) -> list[dict[str, Any]]:
    return [
        {
            "audit_id": str(row.get("id")),
            "occurred_at": _time_text(row.get("create_time")),
            "tool_call_id": row.get("tool_call_id"),
            "tool_name": row.get("tool_name"),
            "tool_kind": row.get("tool_kind"),
            "status": row.get("status"),
            "error_code": row.get("error_code"),
            "error_message": row.get("error_message"),
            "business_status": row.get("business_status"),
            "execution_status": row.get("execution_status"),
            "failure_layer": row.get("failure_layer"),
            "exit_code": row.get("exit_code"),
            "output_truncated": row.get("output_truncated"),
            "evidence_preview": row.get("evidence_preview"),
            "retryable": row.get("retryable"),
            "retry_disposition": row.get("retry_disposition"),
            "agent_disposition": row.get("agent_disposition"),
            "diagnostic": row.get("diagnostic_json"),
            "latency_ms": row.get("latency_ms"),
            "task_id": str(row.get("task_id")) if row.get("task_id") else None,
            "arguments": row.get("args_preview_json"),
            "adjudication_decision": row.get("adjudication_decision"),
            "adjudicator_ref": row.get("adjudicator_ref"),
            "final_command_hash": row.get("final_command_hash"),
            "adjudication_detail": _adjudication_detail(row.get("diagnostic_json")),
        }
        for row in bundle.calls.tools
    ]


def _adjudication_detail(diagnostic: Any) -> Any:
    """从 `diagnostic_json` 取审核段（decision/reason/mode/code）；容错字符串形态。"""
    if isinstance(diagnostic, str):
        try:
            diagnostic = json.loads(diagnostic)
        except ValueError:
            return None
    if isinstance(diagnostic, Mapping):
        return diagnostic.get("adjudication")
    return None


def _egress_calls(bundle: ExecutionExportBundle) -> list[dict[str, Any]]:
    return [
        {
            "audit_id": str(row.get("id")),
            "occurred_at": _time_text(row.get("create_time")),
            "target_type": row.get("target_type"),
            "target": row.get("target"),
            "adapter_key": row.get("adapter_key"),
            "platform_id": str(row.get("platform_id")) if row.get("platform_id") else None,
            "method": row.get("method"),
            "operation": row.get("operation"),
            "policy_decision": row.get("policy_decision"),
            "status_code": row.get("status_code"),
            "result_status": row.get("result_status"),
            "error_code": row.get("error_code"),
            "latency_ms": row.get("latency_ms"),
        }
        for row in _section_rows(bundle, "runtime.egress_audit")
    ]


def _operations(bundle: ExecutionExportBundle) -> list[dict[str, Any]]:
    return [
        {
            "operation_id": str(row.get("id")),
            "source_tool_call_id": row.get("source_tool_call_id"),
            "completion_mode": row.get("completion_mode"),
            "status": row.get("status"),
            "error_phase": row.get("error_phase"),
            "error_code": row.get("error_code"),
            "task_id": str(row.get("task_id")) if row.get("task_id") else None,
            "submitted_at": _time_text(row.get("submitted_at")),
            "completed_at": _time_text(row.get("completed_at")),
        }
        for row in _section_rows(bundle, "runtime.tool_operation")
    ]


def _tasks(bundle: ExecutionExportBundle) -> list[dict[str, Any]]:
    events_by_task: dict[str, list[dict[str, Any]]] = {}
    for name in ("task.task_event", "task.task_event.children"):
        for row in _section_rows(bundle, name):
            task_id = str(row.get("entity_id"))
            events_by_task.setdefault(task_id, []).append(
                {
                    "seq": row.get("seq"),
                    "event_type": row.get("event_type"),
                    "create_time": _time_text(row.get("create_time")),
                    "trace_id": row.get("trace_id"),
                    "payload": row.get("payload_json"),
                }
            )
    tasks: list[dict[str, Any]] = []
    for row in _section_rows(bundle, "task.task_execution"):
        task_id = str(row.get("id"))
        tasks.append(
            {
                "task_id": task_id,
                "parent_id": str(row.get("parent_id")) if row.get("parent_id") else None,
                "root_id": str(row.get("root_id")) if row.get("root_id") else None,
                "status": row.get("status"),
                "error_code": row.get("error_code"),
                "error_message": row.get("error_message"),
                "attempt": row.get("attempt"),
                "max_attempts": row.get("max_attempts"),
                "intent_key": row.get("intent_key"),
                "skill_id": str(row.get("skill_id")) if row.get("skill_id") else None,
                "source_run_id": str(row.get("source_run_id")) if row.get("source_run_id") else None,
                "deadline_at": _time_text(row.get("deadline_at")),
                "started_at": _time_text(row.get("started_at")),
                "finished_at": _time_text(row.get("finished_at")),
                "delivery_status": row.get("delivery_status"),
                "events": events_by_task.get(task_id, []),
            }
        )
    return tasks


def _links(
    bundle: ExecutionExportBundle, timeline: list[dict[str, Any]], tasks: list[dict[str, Any]]
) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    root = f"{bundle.kind.lower()}:{bundle.record.get('id')}"
    for event in timeline:
        event_id = f"event:{event['seq']}"
        links.append({"from": root, "to": event_id, "type": "HAS_EVENT"})
        payload = _mapping(event.get("payload"))
        if payload.get("model_audit_id"):
            links.append(
                {"from": event_id, "to": f"model_call:{payload['model_audit_id']}", "type": "MODEL_CALL"}
            )
        if payload.get("tool_call_id"):
            links.append(
                {"from": event_id, "to": f"tool_call:{payload['tool_call_id']}", "type": "TOOL_CALL"}
            )
        if payload.get("operation_id"):
            links.append(
                {"from": event_id, "to": f"operation:{payload['operation_id']}", "type": "OPERATION"}
            )
        if payload.get("task_id"):
            links.append({"from": event_id, "to": f"task:{payload['task_id']}", "type": "SPAWNED_TASK"})
    for operation in _operations(bundle):
        if operation["task_id"]:
            links.append(
                {
                    "from": f"operation:{operation['operation_id']}",
                    "to": f"task:{operation['task_id']}",
                    "type": "SUBMITTED_TASK",
                }
            )
    for task in tasks:
        if task.get("source_run_id"):
            links.append(
                {
                    "from": f"run:{task['source_run_id']}",
                    "to": f"task:{task['task_id']}",
                    "type": "SPAWNED_TASK",
                }
            )
        if task.get("parent_id"):
            links.append(
                {"from": f"task:{task['parent_id']}", "to": f"task:{task['task_id']}", "type": "CHILD_TASK"}
            )
        for event in task.get("events", []):
            links.append(
                {
                    "from": f"task:{task['task_id']}",
                    "to": f"task_event:{task['task_id']}:{event['seq']}",
                    "type": "HAS_EVENT",
                }
            )
    return links


def _supplemental(bundle: ExecutionExportBundle) -> dict[str, Any]:
    return {
        "continuations": [dict(row) for row in _section_rows(bundle, "runtime.run_continuation")],
        "tool_result_inbox": [dict(row) for row in _section_rows(bundle, "runtime.tool_result_inbox")],
        "submissions": [dict(row) for row in _section_rows(bundle, "runtime.run_submission")],
        "interrupts": [dict(row) for row in _section_rows(bundle, "runtime.run_interrupt")],
        "control_outbox": [dict(row) for row in _section_rows(bundle, "runtime.tool_control_outbox")],
        "artifacts": [dict(row) for row in _section_rows(bundle, "runtime.artifact")],
        "conversation": next((dict(row) for row in _section_rows(bundle, "runtime.conversation")), None),
    }


def _task_event_failure_evidence(bundle: ExecutionExportBundle) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    for row in _section_rows(bundle, "task.task_event"):
        payload = _mapping(row.get("payload_json"))
        evidence = task_event_evidence(payload)
        if (
            row.get("event_type") not in {"FAILED", "DEADLINE_EXCEEDED", "DELIVERY_FAILED"}
            and not evidence.get("error_code")
        ):
            continue
        if not any(
            evidence.get(key) not in (None, "")
            for key in (
                "error_code",
                "source_error_code",
                "error_message",
                "failure_layer",
                "exit_code",
                "evidence_preview",
            )
        ):
            continue
        failures.append(
            {
                "source": "TASK_EVENT",
                "task_id": str(row.get("entity_id")) if row.get("entity_id") else None,
                "event_type": row.get("event_type"),
                "seq": row.get("seq"),
                "occurred_at": _time_text(row.get("create_time")),
                **evidence,
            }
        )
    return failures


_CONFIRMED_TOOL_FAILURES = frozenset({"FAILED", "TIMED_OUT", "DENIED"})
_CONFIRMED_FAILURE_LAYERS = frozenset({"TOOL", "CONTENT"})


def _tool_failure_evidence(bundle: ExecutionExportBundle) -> list[dict[str, Any]]:
    """Project confirmed tool-audit failures without importing Runtime application code."""
    failures: list[dict[str, Any]] = []
    for row in bundle.calls.tools:
        if (
            str(row.get("business_status") or "") not in _CONFIRMED_TOOL_FAILURES
            or str(row.get("failure_layer") or "") not in _CONFIRMED_FAILURE_LAYERS
        ):
            continue
        failures.append(
            {
                "source": "TOOL_CALL_AUDIT",
                "tool": row.get("tool_name"),
                "tool_call_id": row.get("tool_call_id"),
                "status": row.get("status"),
                "business_status": row.get("business_status"),
                "failure_layer": row.get("failure_layer"),
                "error_code": row.get("error_code"),
                "error_message": row.get("error_message"),
                "exit_code": row.get("exit_code"),
                "output_truncated": row.get("output_truncated"),
                "diagnostic": row.get("diagnostic_json") or row.get("diagnostic"),
                "evidence_preview": row.get("evidence_preview"),
                "retryable": row.get("retryable"),
                "retry_disposition": row.get("retry_disposition"),
                "agent_disposition": row.get("agent_disposition"),
                "occurred_at": _time_text(
                    row.get("create_time") or row.get("start_time")
                ),
            }
        )
    return failures


def _failure_identity(item: Mapping[str, Any]) -> tuple[str, ...]:
    tool_call_id = item.get("tool_call_id")
    if isinstance(tool_call_id, str) and tool_call_id:
        return ("tool_call_id", tool_call_id)
    return (
        "fallback",
        str(item.get("source") or ""),
        str(item.get("task_id") or ""),
        str(item.get("event_type") or ""),
        str(item.get("seq") or ""),
        str(item.get("tool") or ""),
        str(item.get("error_code") or ""),
    )


def _merge_failure_evidence(
    existing: Sequence[Any],
    tool_failures: Sequence[dict[str, Any]],
    task_failures: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    index: dict[tuple[str, ...], int] = {}
    for raw in (*existing, *tool_failures, *task_failures):
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        key = _failure_identity(item)
        position = index.get(key)
        if position is None:
            index[key] = len(merged)
            merged.append(item)
            continue
        current = merged[position]
        for field, value in item.items():
            if current.get(field) in (None, "") and value not in (None, ""):
                current[field] = value
    return merged


def _data_quality(bundle: ExecutionExportBundle, finalization: Mapping[str, Any] | None) -> dict[str, Any]:
    db_complete = not bundle.warnings
    export_truncated = bool(bundle.truncation.get("truncated"))
    return {
        # `complete` 保留给旧读者；新读者必须分开看数据库完整性与包截断。
        "complete": db_complete and not export_truncated,
        "db_complete": db_complete,
        "export_truncated": export_truncated,
        "evidence_incomplete": bool((finalization or {}).get("evidence_incomplete")),
        "warnings": [dict(item) for item in bundle.warnings],
        "section_status": {name: section.status for name, section in bundle.sections.items()},
    }


def build_report(
    bundle: ExecutionExportBundle, diagnosis: Diagnosis, *, locale: str = "zh-CN"
) -> dict[str, Any]:
    timeline = _timeline(bundle)
    tasks = _tasks(bundle)
    execution = _execution(bundle)
    projected_model_calls = _project_model_calls(bundle)
    execution["outcome"] = diagnosis.outcome
    if bundle.kind == "TASK":
        result = _mapping(bundle.record.get("result_json"))
        execution["result_status"] = business_status(result.get("result_status"))
        messages = _section_rows(bundle, "task.final_messages")
        summary = delivery_summary(messages, has_outputs=bool(messages and messages[0].get("artifact_count")))
        execution["delivery_summary"] = summary.model_dump(mode="json")
        execution["delivery_status"] = summary.status
    finalization = execution.get("finalization")
    failure_evidence = dict(_mapping((finalization or {}).get("business_failure_evidence")))
    tool_failures = _tool_failure_evidence(bundle)
    task_failures = _task_event_failure_evidence(bundle)
    existing_failures = _list(failure_evidence.get("failures"))
    if existing_failures or tool_failures or task_failures:
        failures = _merge_failure_evidence(existing_failures, tool_failures, task_failures)
        failure_evidence["failures"] = failures
        if not failure_evidence.get("last_failure") and failures:
            failure_evidence["last_failure"] = failures[-1]
        if execution.get("status") == "COMPLETED":
            failure_evidence["decisive_failure"] = None
        else:
            failure_evidence.setdefault("decisive_failure", None)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": format_console_time(datetime.now(UTC)),
        "locale": locale,
        "execution": execution,
        "summary": _summary(bundle, diagnosis, timeline, projected_model_calls),
        "diagnosis": diagnosis.as_dict(),
        "timeline": timeline,
        "model_calls": projected_model_calls,
        "tool_calls": _tool_calls(bundle),
        "egress_calls": _egress_calls(bundle),
        "operations": _operations(bundle),
        "tasks": tasks,
        "links": _links(bundle, timeline, tasks),
        "supplemental": _supplemental(bundle),
        "truncation": dict(bundle.truncation),
        "failure_evidence": failure_evidence,
        "data_quality": _data_quality(bundle, finalization),
        "database_snapshot": dict(bundle.database_snapshot),
        "data_policy": dict(REPORT_DATA_POLICY),
    }
