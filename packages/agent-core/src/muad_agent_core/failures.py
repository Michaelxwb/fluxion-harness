"""Plain-language hints for user-visible failure messages.

The runtime finalization renderer and the worker delivery templates both need
the same "what happened / what to do next" text for a tool or platform error
code.  This module is a pure presentation mapping: no I/O, no platform imports,
and no knowledge of a specific host.  The original code stays available to the
caller for the technical-details block.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from muad_contracts.i18n import normalize_locale

from .messages import agent_message

SKILL_NOT_EFFECTIVE = "SKILL_NOT_EFFECTIVE"


def skill_not_effective_message(key: str, *, locale: str | None = None) -> str:
    return agent_message("failure.SKILL_NOT_EFFECTIVE_MESSAGE", locale, skill=key)


@dataclass(frozen=True, slots=True)
class FailureHint:
    """A localized, user-readable explanation of a failure code."""

    title: str
    next_step: str
    #: False when the code did not match a known family.  Callers use it to
    #: record a visible fallback instead of pretending the code was understood.
    known: bool = True
    action_owner: str | None = None


@dataclass(frozen=True, slots=True)
class _Hint:
    key: str
    next_key: str | None = None
    known: bool = True
    action_owner: str | None = None
    args: Mapping[str, str] = field(default_factory=dict)


def failure_hint(
    code: str | None,
    *,
    locale: str | None = "zh-CN",
    tool: str | None = None,
    detail: Mapping[str, object] | None = None,
) -> FailureHint:
    """Return a localized hint for ``code``; unknown codes get a generic one.

    The function never raises: failure rendering must not fail the run because
    a new tool introduced a code that this mapping does not know yet.
    """

    resolved = normalize_locale(locale) or "zh-CN"
    normalized = (code or "").strip().upper()
    special = _invocation_hint(normalized, detail or {}) or _schedule_or_gate(
        normalized, detail or {}
    )
    if special is not None:
        return _localize(special, resolved)
    if normalized == "WORKSPACE_QUOTA_EXCEEDED" and (detail or {}).get("reason"):
        values = detail or {}
        return _localize(
            _Hint(
                "failure.WORKSPACE_QUOTA",
                action_owner="USER",
                args={
                    "reason": str(values.get("reason", "")),
                    "used": str(values.get("used", "?")),
                    "limit": str(values.get("limit", "?")),
                },
            ),
            resolved,
        )
    hint = (
        _common_hint(normalized, tool)
        or _platform_hint(normalized)
        or _run_hint(normalized)
        or _execution_hint(normalized, tool)
    )
    if hint is not None:
        return _localize(hint, resolved)
    name = (tool or "").strip()
    key = "UNKNOWN_NAMED" if name else "UNKNOWN"
    return _localize(
        _Hint(
            f"failure.{key}",
            next_key="failure.UNKNOWN" if name else None,
            known=False,
            args={"tool": name},
        ),
        resolved,
    )


def _localize(hint: _Hint, locale: str) -> FailureHint:
    next_key = hint.next_key or hint.key
    return FailureHint(
        title=agent_message(f"{hint.key}.title", locale, **hint.args),
        next_step=agent_message(f"{next_key}.next", locale, **hint.args),
        known=hint.known,
        action_owner=hint.action_owner,
    )


def _common_hint(code: str, tool: str | None = None) -> _Hint | None:
    if code in {
        "COMMON_VALIDATION_ERROR",
        "COMMON_BAD_REQUEST",
        "SCHEMA_INVALID",
        "INVALID_ARGUMENTS",
    }:
        return _Hint("failure.COMMON_VALIDATION_ERROR", action_owner="USER")
    if code == "SKILL_RESOURCE_NOT_FOUND":
        return _Hint("failure.SKILL_RESOURCE_NOT_FOUND")
    if code in {
        "ATTACHMENT_PATH_INVALID",
        "ATTACHMENT_NOT_FOUND",
        "ATTACHMENT_TYPE_UNSUPPORTED",
        "ATTACHMENT_TOO_LARGE",
    }:
        return _Hint(f"failure.{code}", action_owner="USER")
    if code == "ATTACHMENT_READ_UNAVAILABLE":
        return _Hint("failure.ATTACHMENT_READ_UNAVAILABLE", action_owner="ADMIN")
    if code == "FORBIDDEN":
        return _Hint("failure.FORBIDDEN", action_owner="ADMIN")
    if code == "COMMON_NOT_FOUND":
        if tool == "get_task":
            return _Hint("failure.TASK_NOT_VISIBLE")
        return _Hint("failure.COMMON_NOT_FOUND")
    if code == "COMMON_CONFLICT":
        return _Hint("failure.COMMON_CONFLICT", action_owner="USER")
    if code == "COMMON_INTERNAL_ERROR":
        return _Hint("failure.COMMON_INTERNAL_ERROR", action_owner="ADMIN")
    return None


def _platform_hint(code: str) -> _Hint | None:
    if code == "PLATFORM_AUTH_REJECTED":
        return _Hint("failure.PLATFORM_AUTH_REJECTED", action_owner="ADMIN")
    if code == "PLATFORM_ADAPTER_NOT_FOUND":
        return _Hint("failure.PLATFORM_ADAPTER_NOT_FOUND", action_owner="ADMIN")
    if code == "PLATFORM_SESSION_REQUIRED":
        return _Hint("failure.PLATFORM_SESSION_REQUIRED", action_owner="USER")
    if code == "MSS_TICKET_INVALID":
        # MSS 会话票失效与「平台登录态缺失」同一处置：需要重新登录/重建会话。
        return _Hint("failure.PLATFORM_SESSION_REQUIRED", action_owner="USER")
    if code == "CREDENTIAL_MISSING":
        return _Hint("failure.CREDENTIAL_MISSING", action_owner="ADMIN")
    if code == "PLATFORM_SETTINGS_UNAVAILABLE":
        return _Hint("failure.PLATFORM_SETTINGS_UNAVAILABLE", action_owner="ADMIN")
    if code == "PLATFORM_BUSINESS_ERROR":
        return _Hint("failure.PLATFORM_BUSINESS_ERROR", action_owner="USER")
    if code.startswith("CONTROL_") or code.startswith("CREDENTIAL_"):
        return _Hint("failure.CONTROL_OR_CREDENTIAL", action_owner="ADMIN")
    return None


def _execution_hint(code: str, tool: str | None) -> _Hint | None:
    if code == SKILL_NOT_EFFECTIVE:
        return _Hint("failure.SKILL_NOT_EFFECTIVE")
    if code == "SKILL_EXECUTION_FAILED":
        return _Hint("failure.SKILL_EXECUTION_FAILED")
    if code == "SKILL_STDOUT_LIMIT":
        return _Hint("failure.SKILL_STDOUT_LIMIT")
    if code == "SANDBOX_OUTPUT_LIMIT":
        return _Hint("failure.SANDBOX_OUTPUT_LIMIT")
    if code == "SANDBOX_UNAVAILABLE":
        return _Hint("failure.SANDBOX_UNAVAILABLE", action_owner="ADMIN")
    if code == "SKILL_OUTPUT_PATH_INVALID":
        return _Hint("failure.SKILL_OUTPUT_PATH_INVALID")
    if code in {"MODEL_IMAGE_INVALID", "MODEL_IMAGE_LIMIT", "MODEL_IMAGE_UNSUPPORTED"}:
        return _Hint(f"failure.{code}", action_owner="USER")
    if code == "SKILL_OUTPUT_CONTRACT_VIOLATION":
        return _Hint("failure.SKILL_OUTPUT_CONTRACT_VIOLATION", action_owner="ADMIN")
    if code.startswith("MODEL_"):
        return _Hint("failure.MODEL")
    if code.startswith("SANDBOX_") or code.startswith("WORKSPACE_"):
        return _Hint("failure.EXECUTION_ENVIRONMENT")
    if code.startswith(("TOOL_", "SKILL_", "MCP_")):
        name = (tool or "").strip()
        key = "failure.TOOL_NAMED" if name else "failure.TOOL"
        return _Hint(
            key,
            next_key="failure.TOOL" if name else None,
            args={"tool": name},
        )
    if code == "COMMAND_BLOCKED":
        return _Hint("failure.COMMAND_BLOCKED", action_owner="USER")
    if code == "COMMAND_ADJUDICATOR_UNAVAILABLE":
        return _Hint("failure.COMMAND_ADJUDICATOR_UNAVAILABLE", action_owner="ADMIN")
    return None


def _run_hint(code: str) -> _Hint | None:
    if code == "RUN_BUDGET_EXCEEDED":
        return _Hint("failure.RUN_BUDGET_EXCEEDED")
    if code == "RUN_DEADLINE_EXCEEDED":
        return _Hint("failure.RUN_DEADLINE_EXCEEDED")
    if code == "RUN_EVENT_PERSISTENCE_FAILED":
        return _Hint("failure.RUN_EVENT_PERSISTENCE_FAILED")
    if code == "RUN_ABANDONED":
        return _Hint("failure.RUN_ABANDONED")
    if code == "RUN_SHUTDOWN":
        return _Hint("failure.RUN_SHUTDOWN", action_owner="NONE")
    if code == "RUN_NO_PROGRESS":
        return _Hint("failure.RUN_NO_PROGRESS")
    if code == "RUN_TOOL_FAILURE_UNRESOLVED":
        return _Hint("failure.RUN_TOOL_FAILURE_UNRESOLVED", action_owner="NONE")
    if code == "PROMOTION_SOURCE_INVALID":
        return _Hint("failure.PROMOTION_SOURCE_INVALID", action_owner="USER")
    if code == "RUN_NOT_COMPLETED":
        return _Hint("failure.RUN_NOT_COMPLETED", action_owner="USER")
    if code == "RUN_SKILL_CALL_MISSING":
        return _Hint("failure.RUN_SKILL_CALL_MISSING", action_owner="USER")
    if code in {"RUN_CAPACITY_EXCEEDED", "CAPACITY_EXCEEDED", "RUN_QUEUE_TIMEOUT"}:
        return _Hint("failure.RUN_CAPACITY")
    if code.startswith("TASK_"):
        return _Hint("failure.TASK")
    return None


#: Owner for schedule codes whose text lives in the catalog under ``failure.<CODE>``.
_SCHEDULE_HINT_OWNERS: dict[str, str | None] = {
    "SCHEDULE_TIMEZONE_REQUIRED": "USER",
    "SCHEDULE_PARAMETER_INCOMPLETE": "USER",
    "SCHEDULE_DRAFT_INVALID": "USER",
    "SCHEDULE_NO_FUTURE_OCCURRENCE": "USER",
    "SCHEDULE_DEPENDENCY_MISSING": "ADMIN",
    "SCHEDULE_ARGV_INVALID": "USER",
    "SCHEDULE_INPUT_INVALID": "USER",
    "SCHEDULE_GRANT_DENIED": "ADMIN",
    "SCHEDULE_DRAFT_EXPIRED": "USER",
    "SCHEDULE_CONFIRMATION_REQUIRED": "USER",
    "SCHEDULE_CONFIRMATION_REPLAY": "USER",
    "SCHEDULE_VERSION_CONFLICT": "USER",
    "SCHEDULE_NOT_FOUND": "USER",
    "SCHEDULE_STATE_INVALID": "USER",
    "SCHEDULE_AMBIGUOUS": "USER",
    "SCHEDULE_OCCURRENCE_DUPLICATE": "USER",
    "SCHEDULE_ADMISSION_FAILED": None,
    "SCHEDULE_QUOTA_EXCEEDED": "USER",
    "SCHEDULE_DELIVERY_UNSUPPORTED": "USER",
    "SCHEDULE_TOOL_WILDCARD_UNSUPPORTED": "USER",
}


def _invocation_hint(code: str, detail: Mapping[str, object]) -> _Hint | None:
    """Skill invocation contract/input failures: separate package vs self-service causes."""
    if code != "SKILL_INVOCATION_INVALID":
        return None
    reason = detail.get("reason")
    prefix = "failure.SKILL_INVOCATION_INVALID"
    if reason in {"CONTRACT_MISSING", "CONTRACT_INVALID"}:
        suffix = "REIMPORT" if detail.get("repair") == "REIMPORT_SKILL" else "UNDETERMINED"
        kind = "CONTRACT_MISSING" if reason == "CONTRACT_MISSING" else "CONTRACT_INVALID"
        return _Hint(
            f"{prefix}.{kind}",
            next_key=f"{prefix}.{suffix}",
            action_owner="ADMIN",
        )
    return _Hint(f"{prefix}.default")


def _schedule_or_gate(code: str, detail: Mapping[str, object]) -> _Hint | None:
    """Schedule and retry-gate hints.

    The first rule group reads only verified `reason`/`repair` facts; when the
    facts are absent it must not guess the cause or the repair action.
    """
    if code == "TOOL_RETRY_UNSAFE":
        gate = detail.get("gate_reason")
        if gate == "UNVERIFIED_WRITE":
            return _Hint("failure.TOOL_RETRY_UNSAFE.UNVERIFIED_WRITE")
        if gate == "FAILURE_UNRESOLVED":
            return _Hint("failure.TOOL_RETRY_UNSAFE.FAILURE_UNRESOLVED", action_owner="NONE")
        return _Hint("failure.TOOL_RETRY_UNSAFE.default")
    if not code.startswith("SCHEDULE_"):
        return None
    if code == "SCHEDULE_INVOCATION_CONTRACT_MISSING":
        reason = detail.get("reason")
        if reason in {"CONTRACT_MISSING", "CONTRACT_INVALID"}:
            prefix = (
                "failure.SCHEDULE_INVOCATION_CONTRACT_MISSING.CONTRACT_MISSING"
                if reason == "CONTRACT_MISSING"
                else "failure.SCHEDULE_INVOCATION_CONTRACT_MISSING.CONTRACT_INVALID"
            )
            suffix = (
                "REIMPORT"
                if detail.get("repair") == "REIMPORT_SKILL"
                else "UNDETERMINED"
            )
            return _Hint(
                prefix,
                next_key=f"failure.SCHEDULE_INVOCATION_CONTRACT_MISSING.{suffix}",
                action_owner="ADMIN",
            )
        return _Hint("failure.SCHEDULE_INVOCATION_CONTRACT_MISSING.default")
    owner = _SCHEDULE_HINT_OWNERS.get(code)
    if code in _SCHEDULE_HINT_OWNERS:
        return _Hint(f"failure.{code}", action_owner=owner)
    return _Hint("failure.SCHEDULE_UNKNOWN")
