"""Render one execution report to JSON/Markdown/CSV/ZIP.

Diagnostic fields stay raw. Only credential-shaped keys/strings are masked; token counts
such as ``input_tokens``/``output_tokens`` are diagnostics, not credentials.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from muad_logging.redaction import REDACTED, is_sensitive_key, redact_text

from .execution_export_view import REPORT_DATA_POLICY

ZIP_FILES = (
    "report.json",
    "report.md",
    "events.csv",
    "failures.csv",
    "calls.csv",
    "tasks.csv",
    "README.md",
)


class ExecutionExportTooLarge(RuntimeError):
    """The final package cannot satisfy the byte budget without losing required facts."""


@dataclass(frozen=True)
class RenderedExport:
    content: bytes
    media_type: str
    extension: str
    truncated: bool
    complete: bool
    event_count: int
    omitted_events: int | None
    total_events: int | None

    @property
    def filename(self) -> str:
        return f"execution-export.{self.extension}"


def _looks_credential_key(key: str) -> bool:
    return is_sensitive_key(key)


def _masked_value(value: Any) -> str:
    if isinstance(value, str):
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
        return f"{REDACTED} (length={len(value)}, sha256={digest})"
    return REDACTED


def _mask_text(value: str) -> str:
    return redact_text(value)


def mask_credentials(value: Any) -> Any:
    """Recursively mask credential keys and credential-looking substrings."""
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            text_key = str(key)
            if _looks_credential_key(text_key):
                result[text_key] = _masked_value(item)
            else:
                result[text_key] = mask_credentials(item)
        return result
    if isinstance(value, list):
        return [mask_credentials(item) for item in value]
    if isinstance(value, tuple):
        return [mask_credentials(item) for item in value]
    if isinstance(value, str):
        return _mask_text(value)
    return value


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _masked_report(report: Mapping[str, Any]) -> dict[str, Any]:
    masked: dict[str, Any] = mask_credentials(report)
    if "data_policy" in report:
        masked["data_policy"] = dict(REPORT_DATA_POLICY)
    return masked


def render_json(report: Mapping[str, Any]) -> bytes:
    return _encode_json(_masked_report(report))


def _encode_json(report: Mapping[str, Any]) -> bytes:
    return (json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n").encode("utf-8")


_NOT_A_FAILURE = frozenset({"UNKNOWN", "NOT_APPLICABLE"})
_TRANSPORT_FAILURES = frozenset({"ERROR", "FAILED", "DENY", "DENIED"})


def _failure_rows(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    diagnosis = _mapping(report.get("diagnosis"))
    rows: list[dict[str, Any]] = []
    primary = diagnosis.get("primary_failure")
    if isinstance(primary, Mapping):
        rows.append({**dict(primary), "is_primary": True})
    for item in _list(diagnosis.get("contributing_failures")):
        if isinstance(item, Mapping):
            rows.append({**dict(item), "is_primary": False})
    # 业务 UNKNOWN/NOT_APPLICABLE 不是 confirmed 失败；transport 失败仍然列出。
    return [
        row
        for row in rows
        if str(row.get("business_status") or "") not in _NOT_A_FAILURE
        or str(row.get("status") or "") in _TRANSPORT_FAILURES
    ]


def render_markdown(report: Mapping[str, Any]) -> str:
    return _render_markdown(_masked_report(report))


def _render_markdown(report: Mapping[str, Any]) -> str:
    execution = _mapping(report.get("execution"))
    diagnosis = _mapping(report.get("diagnosis"))
    summary = _mapping(report.get("summary"))
    log_lookup = _mapping(diagnosis.get("log_lookup"))
    lines = [
        "# 执行链路分析包",
        "",
        f"- 类型: {execution.get('kind')}",
        f"- ID: `{execution.get('id')}`",
        f"- 状态: {execution.get('status')} / {execution.get('outcome')}",
        f"- 错误码: {execution.get('error_code') or '-'}",
        f"- 错误信息: {execution.get('error_message') or '-'}",
        f"- Trace: {execution.get('trace_id') or '-'}",
        f"- 开始: {execution.get('start_time') or '-'}",
        f"- 结束: {execution.get('end_time') or '-'}",
        "",
        "## 失败定位",
        "",
    ]
    if execution.get("kind") == "TASK":
        scope = "仅统计可见事件" if summary.get("calls_partial") else "根任务"
        lines.extend([
            f"- 业务结果 {execution.get('result_status') or '未知'}",
            f"- 消息交付 {execution.get('delivery_status') or 'UNKNOWN'}",
            f"- 调用次数（{scope}） 模型 {summary.get('model_call_count')}，"
            f"工具 {summary.get('tool_call_count')}",
        ])
    primary = diagnosis.get("primary_failure")
    if isinstance(primary, Mapping):
        lines.extend(
            [
                f"- 首个失败节点: {primary.get('node_type')} / seq={primary.get('seq') or '-'}",
                f"- 服务: {primary.get('service') or '-'}",
                f"- 错误码: {primary.get('error_code') or '-'}",
                f"- 依据: {primary.get('basis') or '-'}",
            ]
        )
        if primary.get("source_error_code"):
            lines.append(f"- 原始失败码: {primary.get('source_error_code')}")
        if primary.get("failure_layer"):
            lines.append(f"- 失败层: {primary.get('failure_layer')}")
        if primary.get("exit_code") is not None:
            lines.append(f"- 退出码: {primary.get('exit_code')}")
        if primary.get("output_truncated") is not None:
            lines.append(f"- 输出截断: {primary.get('output_truncated')}")
        if primary.get("evidence_preview"):
            lines.append(f"- 失败证据: {primary.get('evidence_preview')}")
    elif _mapping(report.get("diagnosis")).get("outcome") == "CANCELLED":
        lines.append("- 已取消，无错误码")
    elif _failure_rows(report):
        lines.append("- 执行过程中的失败见下表")
    elif execution.get("kind") == "TASK":
        lines.append("- 可见事件中未记录失败节点")
    else:
        lines.append("- 未发现失败节点（成功执行不伪造失败）")
    lines.extend(["", "## 失败候选", "", "| 节点 | seq | 状态 | 错误码 | 服务 |", "|---|---|---|---|---|"])
    for item in _failure_rows(report):
        lines.append(
            f"| {item.get('node_type')} | {item.get('seq') or '-'} | {item.get('status') or '-'} | "
            f"{item.get('error_code') or '-'} | {item.get('service') or '-'} |"
        )
    finalization = _mapping(execution.get("finalization"))
    if finalization:
        termination = _mapping(finalization.get("termination"))
        usage = _mapping(finalization.get("usage"))
        lines.extend(["", "## 收尾事实", ""])
        lines.append(f"- 终止原因: {termination.get('reason') or '-'}")
        if termination.get("error_code"):
            lines.append(f"- 终止错误码: {termination.get('error_code')}")
        lines.append(
            "- 用量: 轮次 {turns}/{turns_limit}，工具 {tools}/{tools_limit}，耗时 {elapsed}ms".format(
                turns=usage.get("turns_used", "-"),
                turns_limit=usage.get("turns_limit") or "-",
                tools=usage.get("tool_calls_used", "-"),
                tools_limit=usage.get("tool_calls_limit") or "-",
                elapsed=usage.get("elapsed_ms", "-"),
            )
        )
        lines.append(f"- 证据状态: {finalization.get('evidence_status') or '-'}")
        if finalization.get("evidence_incomplete"):
            lines.append("- 证据可能不完整：输出被截断")
        evidence = _mapping(finalization.get("business_failure_evidence"))
        for item in _list(evidence.get("failures")):
            if isinstance(item, Mapping):
                lines.append(
                    f"- 业务失败: {item.get('tool') or '?'} / layer={item.get('failure_layer') or '-'}"
                    f" / code={item.get('error_code') or '-'}"
                    f" / evidence={item.get('evidence_preview') or '-'}"
                )
    failure_evidence = _mapping(report.get("failure_evidence"))
    evidence_failures = _list(failure_evidence.get("failures"))
    if evidence_failures:
        lines.extend(["", "## 失败证据", ""])
        for item in evidence_failures:
            if not isinstance(item, Mapping):
                continue
            label = (
                item.get("event_type")
                or item.get("tool")
                or item.get("source")
                or "failure"
            )
            parts = [f"- {label}"]
            if item.get("error_code"):
                parts.append(f"code={item.get('error_code')}")
            if item.get("source_error_code"):
                parts.append(f"source_code={item.get('source_error_code')}")
            if item.get("failure_layer"):
                parts.append(f"layer={item.get('failure_layer')}")
            if item.get("exit_code") is not None:
                parts.append(f"exit_code={item.get('exit_code')}")
            if item.get("output_truncated") is not None:
                parts.append(f"output_truncated={item.get('output_truncated')}")
            if item.get("evidence_preview"):
                parts.append(f"evidence={item.get('evidence_preview')}")
            lines.append(" / ".join(parts))
    budget = _mapping(_mapping(execution.get("snapshot")).get("effective_budget"))
    if "history_budget_tokens" in budget:
        lines.append(
            f"- 冻结预算: history_budget_tokens={budget.get('history_budget_tokens')}，"
            f"persist_threshold_bytes={budget.get('persist_threshold_bytes')}"
        )
    lines.extend(["", "## 压缩统计", ""])
    compaction = _mapping(summary.get("compaction"))
    lines.append(
        f"- budget 层: fired={compaction.get('budget_fired', 0)}，"
        f"丢弃组={compaction.get('groups_dropped', 0)}，"
        f"marker-only={compaction.get('marker_only', 0)}"
    )
    lines.append(
        f"- degraded: occurrences={compaction.get('degraded_occurrences', 0)}，"
        f"unique_results={compaction.get('degraded_unique_results', 0)}，"
        f"含降级事件={compaction.get('degraded_event_count', 0)}"
    )
    lines.append(
        f"- summary 层: fired={compaction.get('summary_fired', 0)}，"
        f"groups={compaction.get('summary_groups', 0)}，"
        f"bytes_saved={compaction.get('summary_bytes_saved', 0)}"
    )
    lines.extend(["", "## 耗时", ""])
    timing = _mapping(summary.get("timing"))
    lines.extend(_timing_lines(timing))
    slow = _list(summary.get("slowest_steps"))
    for item in slow:
        if isinstance(item, Mapping):
            lines.append(
                f"- 慢步骤 {item.get('node_type')}: {item.get('label')} / {item.get('duration_ms')}ms"
            )
    lines.extend(["", "## 日志定位", ""])
    keys = _mapping(log_lookup.get("keys"))
    for key, value in keys.items():
        lines.append(f"- {key}: `{value}`")
    for command in _list(log_lookup.get("commands")):
        lines.append(f"```bash\n{command}\n```")
    quality = _mapping(report.get("data_quality"))
    truncation = _mapping(report.get("truncation"))
    lines.extend(["", "## 数据范围", ""])
    lines.append(f"- 数据库完整: {quality.get('db_complete')}")
    lines.append(f"- 导出包截断: {quality.get('export_truncated')}")
    lines.append(f"- 证据可能不完整: {quality.get('evidence_incomplete')}")
    lines.append("- 事件口径: ASSISTANT_DELTA 流式增量已排除，不计入 event_count")
    if truncation.get("truncated"):
        lines.append(f"- 截断详情: {truncation}")
    warnings = _list(quality.get("warnings"))
    for warning in warnings:
        lines.append(f"- 不可读段: {warning}")
    return "\n".join(lines) + "\n"


def _csv(rows: list[dict[str, Any]], fields: list[str]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def _render_events_csv(report: Mapping[str, Any]) -> str:
    rows = []
    for event in _list(report.get("timeline")):
        if not isinstance(event, Mapping):
            continue
        rows.append(
            {
                **dict(event),
                "payload": _json_text(event.get("payload")) if event.get("payload") is not None else "",
            }
        )
    return _csv(
        rows,
        [
            "seq",
            "event_type",
            "create_time",
            "elapsed_ms",
            "interval_ms",
            "status",
            "error_code",
            "service",
            "tool_call_id",
            "task_id",
            "operation_id",
            "text",
            "payload",
        ],
    )


def render_failures_csv(report: Mapping[str, Any]) -> str:
    return _render_failures_csv(_masked_report(report))


def _render_failures_csv(report: Mapping[str, Any]) -> str:
    return _csv(
        _failure_rows(report),
        [
            "node_type",
            "node_id",
            "seq",
            "occurred_at",
            "status",
            "business_status",
            "failure_layer",
            "exit_code",
            "output_truncated",
            "evidence_preview",
            "retryable",
            "retry_disposition",
            "agent_disposition",
            "diagnostic",
            "error_code",
            "error_message",
            "service",
            "basis",
            "is_primary",
        ],
    )


def render_calls_csv(report: Mapping[str, Any]) -> str:
    return _render_calls_csv(_masked_report(report))


def _render_calls_csv(report: Mapping[str, Any]) -> str:
    rows: list[dict[str, Any]] = []
    for name in ("model_calls", "tool_calls", "egress_calls"):
        for item in _list(report.get(name)):
            if isinstance(item, Mapping):
                rows.append({"call_type": name, **dict(item)})
    return _csv(
        rows,
        [
            "call_type",
            "audit_id",
            "occurred_at",
            "provider",
            "model",
            "tool_name",
            "tool_call_id",
            "target",
            "status",
            "result_status",
            "business_status",
            "failure_layer",
            "exit_code",
            "output_truncated",
            "evidence_preview",
            "retryable",
            "retry_disposition",
            "agent_disposition",
            "diagnostic",
            "error_code",
            "error_message",
            "latency_ms",
        ],
    )


def _render_tasks_csv(report: Mapping[str, Any]) -> str:
    rows = []
    for task in _list(report.get("tasks")):
        if isinstance(task, Mapping):
            rows.append({**dict(task), "events": _json_text(task.get("events"))})
    return _csv(
        rows,
        [
            "task_id",
            "parent_id",
            "status",
            "error_code",
            "error_message",
            "attempt",
            "max_attempts",
            "intent_key",
            "skill_id",
            "source_run_id",
            "deadline_at",
            "started_at",
            "finished_at",
            "delivery_status",
            "events",
        ],
    )


def _timing_lines(timing: Mapping[str, Any]) -> list[str]:
    """Render the timing facts as human-readable Markdown instead of a Python dict."""
    labels = (
        ("elapsed_seconds", "总耗时", "s"),
        ("queue_wait_ms", "排队等待", "ms"),
        ("seconds_before_absolute_deadline", "距绝对截止", "s"),
    )
    lines: list[str] = []
    known: set[str] = set()
    for key, label, unit in labels:
        known.add(key)
        value = timing.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            lines.append(f"- {label}: {value}{unit}")
    known.add("ended_before_absolute_deadline")
    ended = timing.get("ended_before_absolute_deadline")
    if isinstance(ended, bool):
        lines.append(f"- 截止前结束: {'是' if ended else '否'}")
    for key, value in timing.items():
        if key not in known:
            lines.append(f"- {key}: {value}")
    return lines


def _render_readme(report: Mapping[str, Any]) -> str:
    policy = _mapping(report.get("data_policy"))
    return (
        "# 执行链路分析包说明\n\n"
        "本包由 Console 的“导出链路”生成，用于单次执行失败/成功复盘。\n\n"
        f"- 诊断字段: {policy.get('diagnostic_fields')}\n"
        f"- 凭据字段: {policy.get('credentials')}\n"
        f"- 对话正文: {policy.get('conversation_text')}\n"
        f"- 仅管理员: {policy.get('admin_only')}\n\n"
        "report.json 是完整结构化数据；report.md 是人读摘要；"
        "events.csv/failures.csv/calls.csv/tasks.csv 供表格分析。\n\n"
        "## 事件口径\n\n"
        "- `ASSISTANT_DELTA` 是流式增量，最终正文已包含在 `ASSISTANT_MESSAGE` 中；"
        "导出时排除，不计入 `event_count`。\n"
        "- 因此包内事件数可能小于数据库原始 `canonical_event` 行数。\n\n"
        "Secret、Authorization、Cookie、api_key、access_token、password、私钥和 DSN 不会以原文出现。\n"
    )


def render_zip(report: Mapping[str, Any]) -> bytes:
    report = _masked_report(report)
    payloads = {
        "report.json": _encode_json(report),
        "report.md": _render_markdown(report).encode("utf-8"),
        "events.csv": _render_events_csv(report).encode("utf-8"),
        "failures.csv": _render_failures_csv(report).encode("utf-8"),
        "calls.csv": _render_calls_csv(report).encode("utf-8"),
        "tasks.csv": _render_tasks_csv(report).encode("utf-8"),
        "README.md": _render_readme(report).encode("utf-8"),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in ZIP_FILES:
            archive.writestr(name, payloads[name])
    return buffer.getvalue()


def _int_value(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _execution_terminal(result: Mapping[str, Any]) -> bool:
    status = str(_mapping(result.get("execution")).get("status") or "").upper()
    return status in {"COMPLETED", "FAILED", "CANCELLED", "CANCELED", "TIMED_OUT"}


def _finalize_report(
    result: dict[str, Any], *, total_events: int, counts_exact: bool
) -> None:
    """Derive every count and completeness flag from the final timeline.

    Repository truncation and render-time trimming previously computed counts
    independently; this is the single place that writes the final report's counts.
    """
    kind = str(_mapping(result.get("execution")).get("kind") or "").upper()
    total_key = "total_task_events" if kind == "TASK" else "total_events"
    omitted_key = "omitted_task_events" if kind == "TASK" else "omitted_events"
    timeline = _list(result.get("timeline"))
    event_count = len(timeline)
    omitted_events = max(0, total_events - event_count)
    truncation = dict(result.get("truncation") or {})
    truncation["truncated"] = bool(truncation.get("truncated") or omitted_events)
    truncation[total_key] = total_events if counts_exact else None
    truncation[omitted_key] = omitted_events if counts_exact else None
    if not counts_exact:
        truncation[f"{omitted_key}_lower_bound"] = omitted_events
    result["truncation"] = truncation
    summary = dict(result.get("summary") or {})
    summary["event_count"] = event_count
    result["summary"] = summary
    quality = dict(result.get("data_quality") or {})
    export_truncated = bool(truncation.get("truncated"))
    execution_terminal = _execution_terminal(result)
    quality["export_truncated"] = export_truncated
    quality["execution_terminal"] = execution_terminal
    quality["complete"] = (
        bool(quality.get("db_complete", True))
        and not export_truncated
        and execution_terminal
    )
    result["data_quality"] = quality


def _trim_timeline(result: dict[str, Any], limit: int) -> None:
    timeline = _list(result.get("timeline"))
    if len(timeline) <= limit:
        return
    head = (limit + 1) // 2
    tail = limit - head
    indices = list(range(head)) + list(range(len(timeline) - tail, len(timeline)))
    primary = _mapping(result.get("diagnosis")).get("primary_failure")
    primary_seq = primary.get("seq") if isinstance(primary, Mapping) else None
    if indices and primary_seq is not None:
        for index, event in enumerate(timeline):
            if isinstance(event, Mapping) and event.get("seq") == primary_seq:
                if index not in indices:
                    indices[head - 1] = index
                break
    selected = [timeline[index] for index in sorted(indices)]
    result["timeline"] = selected
    _trim_event_references(result, {row["seq"] for row in selected if "seq" in row})


def _trim_event_references(result: dict[str, Any], sequences: set[object]) -> None:
    retained = {f"event:{sequence}" for sequence in sequences}
    if "links" in result:
        result["links"] = [
            link for link in _list(result.get("links"))
            if all(
                not reference.startswith("event:") or reference in retained
                for reference in (str(link.get("from")), str(link.get("to")))
            )
        ]
    execution = _mapping(result.get("execution"))
    if execution.get("kind") == "TASK" and "tasks" in result:
        result["tasks"] = [
            {**task, "events": [row for row in task["events"] if row.get("seq") in sequences]}
            if task.get("task_id") == execution.get("id") else task
            for task in _list(result.get("tasks"))
        ]


def _fit_and_render(
    report: Mapping[str, Any],
    max_bytes: int,
    max_events: int | None,
    render: Callable[[Mapping[str, Any]], bytes],
) -> tuple[dict[str, Any], bytes]:
    result = dict(report)
    truncation = _mapping(result.get("truncation"))
    kind = _mapping(result.get("execution")).get("kind")
    suffix = "task_events" if kind == "TASK" else "events"
    lower_bound = _int_value(truncation.get(f"omitted_{suffix}_lower_bound"))
    total = _int_value(truncation.get(f"total_{suffix}"))
    if total is None:
        omitted = lower_bound if lower_bound is not None else _int_value(truncation.get(f"omitted_{suffix}"))
        total = len(_list(result.get("timeline"))) + (omitted or 0)
    if max_events is not None:
        _trim_timeline(result, max(0, max_events))

    while True:
        _finalize_report(result, total_events=total, counts_exact=lower_bound is None)
        content = render(result)
        if len(content) <= max_bytes:
            return result, content
        supplemental = _mapping(result.get("supplemental"))
        if supplemental:
            supplemental.pop(next(iter(supplemental)))
            result["supplemental"] = supplemental
            result["truncation"]["truncated"] = True
            continue
        event_count = result["summary"]["event_count"]
        if event_count <= 1:
            raise ExecutionExportTooLarge(f"export exceeds max_bytes={max_bytes} after trimming")
        _trim_timeline(result, event_count // 2)


def fit_report(report: Mapping[str, Any], max_bytes: int, *, max_events: int | None = None) -> dict[str, Any]:
    return _fit_and_render(report, max_bytes, max_events, render_json)[0]


def render_report(
    report: Mapping[str, Any],
    store_format: str,
    *,
    max_bytes: int,
    max_events: int | None = None,
) -> RenderedExport:
    extension = store_format.lower()
    if extension == "json":
        render = render_json
    elif extension == "zip":
        render = render_zip
    else:
        raise ValueError(f"unsupported execution export format: {store_format}")
    fitted, content = _fit_and_render(report, max_bytes, max_events, render)
    kind = _mapping(fitted.get("execution")).get("kind")
    suffix = "task_events" if kind == "TASK" else "events"
    truncation = fitted["truncation"]
    return RenderedExport(
        content,
        f"application/{extension}",
        extension,
        truncated=truncation["truncated"],
        complete=fitted["data_quality"]["complete"],
        event_count=fitted["summary"]["event_count"],
        omitted_events=truncation[f"omitted_{suffix}"],
        total_events=truncation[f"total_{suffix}"],
    )
