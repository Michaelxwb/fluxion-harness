"""Bounded presentation DTOs. Raw events, reasoning and storage paths never leave this boundary."""

import json
import re
from typing import Literal, cast

from muad_logging.redaction import is_sensitive_key, redact_text, redact_value
from pydantic import BaseModel, Field, JsonValue

EventFieldKey = Literal[
    "tool_name",
    "tool_call_id",
    "execution_status",
    "business_status",
    "exit_code",
    "skill_key",
    "script",
    "status",
    "duration_ms",
    "model",
    "provider",
    "attempt",
    "retry_reason",
    "input_tokens",
    "output_tokens",
    "operation_id",
    "task_id",
    "task_status",
    "completion_mode",
    "wait_generation",
    "execution_epoch",
    "error_code",
    "covers_up_to_seq",
    "bytes_before",
    "bytes_after",
    "operation_status",
    "protocol",
    "model_revision",
    "retryable",
    "retry_disposition",
    "agent_disposition",
    "message_source",
    "action_owner",
    "gate_reason",
    "trigger_tool_call_id",
    "source_tool_call_id",
    "field",
    "fields",
    "reason",
    "repair",
    "allowed_values",
    "entry",
    "diagnostic_truncated",
]
TEXT_LIMIT = 12000
ITEM_LIMIT = 20
_QUOTED_PAIR = re.compile(r'(?P<prefix>"(?P<key>[^"\\\r\n]{1,128})"\s*:\s*)"(?:\\.|[^"\\])*"')


class EventField(BaseModel):
    key: EventFieldKey
    value: str | int


class EventArgument(BaseModel):
    name: str
    value: str


class EventAttachment(BaseModel):
    id: str | None = None
    filename: str | None = None
    media_type: str | None = None
    size: int | None = None


class EventCompaction(BaseModel):
    layer: str
    groups: int | None = None
    bytes_saved: int | None = None
    dropped_records: int | None = None
    retained_from_seq: int | None = None


class ModelRunSummary(BaseModel):
    call_count: int
    success_count: int
    retry_count: int
    error_count: int
    input_tokens: int | None
    output_tokens: int | None
    duration_ms: int | None


class EventAdjudication(BaseModel):
    """一次命令审核的诊断投影（详情面板展示用；来源/裁决/耗时/审核方/原因）。"""

    decision: str | None = None
    source: str | None = None
    reason: str | None = None
    latency_ms: int | None = None
    mode: str | None = None
    domain: str | None = None
    domain_mode: str | None = None
    global_mode: str | None = None
    on_unavailable: str | None = None
    adjudicator_ref: str | None = None
    final_command_hash: str | None = None
    command_text: str | None = None


class RunEventDetail(BaseModel):
    seq: int
    event_type: str
    text: str | None = None
    text_truncated: bool = False
    fields: list[EventField] = Field(default_factory=list)
    arguments: list[EventArgument] = Field(default_factory=list)
    attachments: list[EventAttachment] = Field(default_factory=list)
    compaction: list[EventCompaction] = Field(default_factory=list)
    model_state: Literal["LINKED", "UNLINKED", "PENDING"] | None = None
    model_summary: ModelRunSummary | None = None
    adjudication: EventAdjudication | None = None


def _redact_quoted_pair(match: re.Match[str]) -> str:
    # Only mask sensitive keys in prose. The shared redactor handles nested escapes.
    return match["prefix"] + '"***"' if is_sensitive_key(match["key"]) else match[0]


def safe_text(value: JsonValue, limit: int = 512) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    # Also redact quoted JSON pairs embedded in prose/code without changing the message format.
    cleaned = redact_text(_QUOTED_PAIR.sub(_redact_quoted_pair, value))
    return cleaned[:limit]


def integer(value: JsonValue) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def add_fields(detail: RunEventDetail, data: dict[str, JsonValue], keys: tuple[EventFieldKey, ...]) -> None:
    for key in keys:
        value = data.get(key)
        normalized = integer(value) if isinstance(value, int) else safe_text(value)
        if normalized is not None:
            detail.fields.append(EventField(key=key, value=normalized))


def add_diagnostic_fields(detail: RunEventDetail, data: dict[str, JsonValue]) -> None:
    """Project the audit diagnostic without leaking unlisted keys."""
    if "retryable" in data:
        raw = data.get("retryable")
        text = "UNKNOWN" if raw is None else "YES" if raw is True else "NO"
        detail.fields.append(EventField(key="retryable", value=text))
    add_fields(
        detail,
        data,
        (
            "retry_disposition",
            "agent_disposition",
            "message_source",
            "action_owner",
            "gate_reason",
            "trigger_tool_call_id",
            "source_tool_call_id",
        ),
    )
    diagnostic = data.get("diagnostic")
    if not isinstance(diagnostic, dict):
        return
    if diagnostic.get("truncated") is True:
        detail.fields.append(EventField(key="diagnostic_truncated", value="YES"))
    inner = diagnostic.get("detail")
    if isinstance(inner, dict):
        for key in ("field", "fields", "reason", "repair", "allowed_values", "entry"):
            value = inner.get(key)
            if isinstance(value, list | tuple):
                if key == "fields":
                    parts = [
                        (
                            f"{item.get('field')} ({item.get('reason')})"
                            if isinstance(item, dict) and item.get("field")
                            else str(item)
                        )
                        for item in value[:ITEM_LIMIT]
                    ]
                    text = ", ".join(redact_text(part) for part in parts)
                else:
                    text = ", ".join(redact_text(str(item)) for item in value[:ITEM_LIMIT])
            elif isinstance(value, str):
                text = redact_text(value)
            else:
                continue
            normalized = safe_text(text, 512)
            if normalized is not None:
                detail.fields.append(EventField(key=key, value=normalized))
    for key in (
        "message_source",
        "action_owner",
        "gate_reason",
        "trigger_tool_call_id",
        "source_tool_call_id",
    ):
        value = diagnostic.get(key)
        normalized = safe_text(value, 512)
        if normalized is not None and normalized not in {
            str(item.value) for item in detail.fields if item.key == key
        }:
            detail.fields.append(EventField(key=cast(EventFieldKey, key), value=normalized))


def add_adjudication(detail: RunEventDetail, data: dict[str, JsonValue]) -> None:
    """从工具审计行投影审核诊断（diagnostic.adjudication + 三列），供详情面板展示。"""
    diagnostic = data.get("diagnostic")
    inner = diagnostic.get("adjudication") if isinstance(diagnostic, dict) else None
    inner = inner if isinstance(inner, dict) else {}
    decision = safe_text(data.get("adjudication_decision")) or safe_text(inner.get("decision"))
    if decision is None:
        return
    detail.adjudication = EventAdjudication(
        decision=decision,
        source=safe_text(inner.get("source")),
        reason=safe_text(inner.get("reason"), 2000),
        latency_ms=integer(inner.get("latency_ms")),
        mode=safe_text(inner.get("mode")),
        domain=safe_text(inner.get("domain")),
        domain_mode=safe_text(inner.get("domain_mode")),
        global_mode=safe_text(inner.get("global_mode")),
        on_unavailable=safe_text(inner.get("on_unavailable")),
        adjudicator_ref=safe_text(data.get("adjudicator_ref")) or safe_text(inner.get("adjudicator")),
        final_command_hash=safe_text(data.get("final_command_hash")),
        command_text=safe_text(inner.get("command_text"), 1024),
    )


def argument_views(value: JsonValue) -> list[EventArgument]:
    if not isinstance(value, dict):
        return []
    cleaned = redact_value(value)
    return [
        EventArgument(name=redact_text(key)[:128], value=json.dumps(item, ensure_ascii=False)[:1024])
        for key, item in list(cleaned.items())[:ITEM_LIMIT]
    ]


def attachment_view(data: dict[str, JsonValue]) -> EventAttachment:
    return EventAttachment(
        id=safe_text(data.get("artifact_id") or data.get("id")),
        filename=safe_text(data.get("filename")),
        media_type=safe_text(data.get("media_type")),
        size=integer(data.get("size")),
    )


def compaction_views(value: JsonValue) -> list[EventCompaction]:
    if not isinstance(value, dict):
        return []
    return [
        EventCompaction(
            layer=redact_text(key)[:128],
            groups=integer(item.get("groups")),
            bytes_saved=integer(item.get("bytes_saved")),
            dropped_records=integer(item.get("dropped_records")),
            retained_from_seq=integer(item.get("retained_from_seq")),
        )
        for key, item in list(value.items())[:ITEM_LIMIT]
        if isinstance(item, dict) and item.get("fired") is True
    ]
