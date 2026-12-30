"""Versioned tool-event payloads shared by Runtime canonical events and Worker task events."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

TOOL_EVENT_SCHEMA_VERSION = 2

ArtifactRoleValue = str


def confirmed_event_group(seqs: Sequence[int], size: int) -> bool:
    """An atomic event group owns exactly one contiguous positive range."""
    return len(seqs) == size > 0 and all(
        type(seq) is int and seq > 0 and seq == seqs[0] + i for i, seq in enumerate(seqs)
    )


class _ToolEventModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolEventArtifact(_ToolEventModel):
    artifact_id: str
    role: ArtifactRoleValue
    media_type: str
    filename: str | None = None
    checksum: str | None = None
    size: int | None = None


class ToolEventFollowUp(_ToolEventModel):
    kind: str
    artifact_id: str | None = None
    media_type: str | None = None
    text: str | None = None


class ToolEventArtifactRef(_ToolEventModel):
    artifact_id: str
    version: str
    checksum: str
    tool_call_id: str


class ToolEventRegistrationFailure(_ToolEventModel):
    relative_path: str
    error_code: str


class ToolEventDeliveryFact(_ToolEventModel):
    tool_call_id: str
    artifact_id: str
    version: str
    checksum: str
    confirmed: bool
    outcome: str = ""


class ToolEventOutcome(_ToolEventModel):
    business_status: str
    failure_layer: str
    error_code: str | None = None
    error_message: str = ""
    retryable: bool = False
    agent_disposition: Literal["CONTINUE", "WAIT", "STOP"] = "CONTINUE"
    retry_disposition: Literal["ALLOW", "WAIT_THEN_RETRY", "BLOCK"] = "ALLOW"
    scope: Literal["CALL", "OPERATION", "RUN", "DELIVERY"] = "CALL"
    sent: bool = False
    outcome_known: bool = True
    evidence_status: Literal["NONE", "PARTIAL", "CONFIRMED", "UNKNOWN"] = "CONFIRMED"
    retry_after: str | None = None
    security_disposition: Literal["NORMAL", "DENIED", "VIOLATION"] = "NORMAL"
    boundary_kind: Literal[
        "NONE", "TIME", "OUTPUT", "RESOURCE", "TERMINATION", "CONTEXT", "OBSERVABILITY"
    ] = "NONE"
    stop_confirmed: bool = True
    evidence_preview: str = ""
    exit_code: int | None = None
    execution_status: str | None = None
    review_progress: tuple[str, int, int, int, str] | None = None
    customer_options: tuple[dict[str, str], ...] = ()
    #: Pre-dispatch gate attribution; only present on a retry-gated call.
    gate_reason: Literal[
        "BLOCKED_ATTEMPT", "UNVERIFIED_WRITE", "RETRY_GUARDED", "FAILURE_UNRESOLVED"
    ] | None = None
    source_tool_call_id: str | None = None
    #: Verified repair owner from the shared failure mapping.
    action_owner: Literal["USER", "ADMIN", "NONE"] | None = None
    #: Whether the shared mapping actually matched this code.
    hint_known: bool | None = None
    artifact_refs: tuple[ToolEventArtifactRef, ...] = ()
    required_count: int = 0
    all_required_registered: bool = False
    registration_failures: tuple[ToolEventRegistrationFailure, ...] = ()
    delivery_fact: ToolEventDeliveryFact | None = None
    diagnostic: dict[str, Any] | None = None


class AssistantToolCallEvent(_ToolEventModel):
    id: str
    provider_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    name: str
    registry_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)


class AssistantTurnEvent(_ToolEventModel):
    call_attempt_id: UUID | None = None
    schema_version: int = TOOL_EVENT_SCHEMA_VERSION
    text: str = ""
    reasoning_content: str | None = None
    tool_calls: list[AssistantToolCallEvent] = Field(default_factory=list)


class PreparedCallEvent(_ToolEventModel):
    schema_version: int = TOOL_EVENT_SCHEMA_VERSION
    state: Literal["STARTED"] = "STARTED"
    tool_call_id: str
    name: str
    model_name: str
    args_hash: str
    args_preview: dict[str, Any] = Field(default_factory=dict)
    source: str
    skill_id: str | None = None
    skill_key: str | None = None
    tool_name: str | None = None
    execution_mode: str | None = None
    retry_safety: str
    effect: str = "EXTERNAL"
    write_targets: tuple[str, ...] = ()
    write_operation_key: str | None = None
    read_scope: str | None = None
    read_parameters_hash: str | None = None


class ToolCompletedEvent(_ToolEventModel):
    schema_version: int = TOOL_EVENT_SCHEMA_VERSION
    state: Literal["COMPLETED"] = "COMPLETED"
    tool_call_id: str
    tool_name: str
    status: str
    outcome: ToolEventOutcome
    content: str
    artifacts: list[ToolEventArtifact] = Field(default_factory=list)
    follow_ups: list[ToolEventFollowUp] = Field(default_factory=list)
    handler_entered: bool | None = None
    attempt: str | None = None
    read_scope: str | None = None


def is_inline_tool_result(payload: dict[str, JsonValue]) -> bool:
    artifacts = payload.get("artifacts", [])
    return (
        payload.get("state") == "COMPLETED"
        and isinstance(payload.get("tool_call_id"), str)
        and isinstance(payload.get("tool_name"), str)
        and "artifact_id" not in payload
        and isinstance(artifacts, list)
        and all(isinstance(item, dict) and item.get("role") != "RESULT" for item in artifacts)
    )


def restore_tool_content(payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Restore only explicitly shared text. A preview on its own can be partial or redacted."""
    if (
        payload.get("content_is_preview") is not True
        or not is_inline_tool_result(payload)
        or "content" in payload
        or not isinstance(payload.get("preview"), str)
    ):
        return payload
    result = payload.copy()
    del result["content_is_preview"]
    result["content"] = payload["preview"]
    return result


__all__ = [
    "TOOL_EVENT_SCHEMA_VERSION",
    "AssistantToolCallEvent",
    "AssistantTurnEvent",
    "PreparedCallEvent",
    "ToolCompletedEvent",
    "ToolEventArtifact",
    "ToolEventArtifactRef",
    "ToolEventDeliveryFact",
    "ToolEventRegistrationFailure",
    "ToolEventFollowUp",
    "ToolEventOutcome",
    "is_inline_tool_result",
    "restore_tool_content",
]
