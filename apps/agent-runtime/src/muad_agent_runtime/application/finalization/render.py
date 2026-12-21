"""平台确定性的收尾文案（design §4.5）。

失败收尾不调用模型：同一份 facts 在任何历史/压缩状态下都渲染出同一段文本。文案只引用
facts 中已脱敏、有界的摘要，不渲染原始 stdout/stderr，也不写与事实矛盾的固定句。

用户可见正文只放「发生了什么、下一步」；终止码、工具码、Run ID 与平台原文属于运维证据，
统一放在末尾的技术信息块，供用户复制给开发排查。
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from muad_agent_core.agent.termination import TerminationReason
from muad_agent_core.failures import FailureHint, failure_hint
from muad_agent_core.messages import agent_message, agent_message_has
from muad_contracts.agent_error import AgentErrorEnvelope
from muad_logging import get_logger
from pydantic import ValidationError

from ...metrics import FINALIZATION_FAILURE_HINT_MISSING_METRIC, record_counter
from .facts import EvidenceStatus, FailureSummary, FinalizationFacts

logger = get_logger(__name__)
_PREVIEW_LIMIT = 300
_GATE_FAILURE_CODES = frozenset({
    "TOOL_RETRY_UNSAFE", "TOOL_RETRY_BLOCKED", "TOOL_NOT_EXECUTED",
    "TOOL_BUDGET_EXHAUSTED", "COMMAND_REVIEW_PENDING",
})


def render_finalization(
    facts: FinalizationFacts,
    *,
    locale: str | None = "zh-CN",
    run_id: str | None = None,
    include_technical: bool = True,
) -> str:
    """确定性渲染；未知 locale 回落 zh-CN，不编造语言。"""
    zh = _is_chinese(locale)
    reason = facts.termination.reason
    if reason is TerminationReason.CANCELLED:
        return render_cancelled(facts, locale=locale, run_id=run_id)

    primary = _primary_failure(facts)
    reason_text, next_step = _reason_and_next(facts, primary, locale=locale, zh=zh)
    lines = [
        _msg("finalization.run_incomplete", zh),
        _msg("finalization.cause_label", zh) + reason_text,
    ]
    lines.extend(_blocker_lines(facts, primary, locale=locale, zh=zh))
    repeat_count = facts.business_failure_evidence.repeat_count
    if repeat_count > 1:
        lines.append(
            _msg("finalization.repeated_failure", zh, count=repeat_count)
        )
    if facts.has_unverified_write:
        next_step = _msg("finalization.verify_previous", zh)
    impact = _impact_line(facts, primary, zh)
    if impact:
        lines.append(_msg("finalization.impact_label", zh) + impact)
    lines.extend(
        [
            _msg("finalization.next_step_label", zh) + next_step,
            _completion_line(facts, zh),
        ]
    )
    if include_technical:
        lines.extend(["", *render_technical_details(facts, locale=locale, run_id=run_id)])
    return "\n".join(lines)


def disclosure_locale(text: str, *, fallback: str | None = "zh-CN") -> str:
    """Choose the deterministic failure note's language from the visible reply.

    A model may switch language because the current user message asked for it;
    the host-appended note must not contradict the body with the platform default.
    Clearly mixed/ambiguous bodies keep the frozen run/default locale.
    """
    cjk = sum(1 for char in text if 0x4E00 <= ord(char) <= 0x9FFF)
    latin = sum(1 for char in text if char.isascii() and char.isalpha())
    if cjk >= 8 and latin <= cjk * 2:
        return "zh-CN"
    if latin >= 40 and cjk * 10 <= latin:
        return "en-US"
    return fallback or "zh-CN"


def render_pending_failure(facts: FinalizationFacts, *, locale: str | None = "zh-CN") -> str:
    """正常完成但仍有未解决失败时，只披露用户能理解的具体原因。"""
    zh = _is_chinese(locale)
    pending = facts.business_failure_evidence.pending_failures
    if not pending:
        return ""
    for primary in pending:
        hint = _hint(
            primary.error_code, locale=locale, tool=primary.tool, detail=_hint_detail(primary),
        )
        platform = _platform_detail(primary.evidence_preview, zh)
        if platform:
            lines = [_msg("finalization.platform_response_label", zh) + platform]
        elif hint.known and primary.failure_layer == "CONTENT":
            # Content failures are platform/business answers; tool-wrapper noise stays hidden.
            lines = [_msg("finalization.note_label", zh) + hint.title]
        else:
            # No concrete cause for the user; try the next unresolved failure.
            continue
        next_step = hint.next_step if hint.known else _generic_next_step(zh)
        lines.append(_msg("finalization.next_step_label", zh) + next_step)
        return _msg("finalization.additional_note_label", zh) + "\n" + "\n".join(lines)
    return ""


def render_technical_details(
    facts: FinalizationFacts, *, locale: str | None, run_id: str | None,
) -> list[str]:
    return _technical_lines(facts, _primary_failure(facts), zh=_is_chinese(locale), run_id=run_id)


def render_cancelled(
    facts: FinalizationFacts | None = None,
    *,
    locale: str | None = "zh-CN",
    run_id: str | None = None,
) -> str:
    """取消不是失败：不写错误码，只说明已停止与可查看的既有结果。"""
    zh = _is_chinese(locale)
    lines = [
        _msg("finalization.cancelled_title", zh),
        _msg("finalization.cancelled_body", zh),
    ]
    technical: list[str] = []
    if run_id:
        technical.append(_msg("finalization.technical.run_id", zh, id=str(run_id)))
    if facts is not None:
        usage = _usage_brief(facts, zh)
        if usage:
            technical.append("- " + usage)
    if technical:
        lines.extend(
            [
                "",
                _msg("finalization.technical.header", zh),
                *technical,
            ]
        )
    return "\n".join(lines)


def _primary_failure(facts: FinalizationFacts) -> FailureSummary | None:
    """NO_PROGRESS uses only the frozen decisive failure; never the last row."""
    evidence = facts.business_failure_evidence
    if facts.termination.reason in {
        TerminationReason.NO_PROGRESS,
        TerminationReason.TOOL_FAILURE,
    }:
        if evidence.decisive_failure is not None:
            return evidence.decisive_failure
        if not evidence.failures:
            return None
        # A gate-block source may not match the original failure call; do not hide
        # the real blocker. Prefer a structured platform error over gate noise.
        candidates = [
            item for item in evidence.failures
            if item.error_code not in _GATE_FAILURE_CODES
        ]
        with_platform = [
            item for item in candidates
            if _platform_detail(item.evidence_preview, True)
        ]
        if with_platform:
            return with_platform[-1]
        return candidates[-1] if candidates else evidence.last_failure
    return evidence.last_failure


def _json_value(text: str) -> object:
    try:
        return json.loads(text.strip())
    except (ValueError, TypeError):
        # execute/Skill stderr may contain diagnostic lines before the final
        # JSON envelope; the last object is the contract, not a platform guess.
        for line in reversed([line.strip() for line in text.splitlines() if line.strip()]):
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if isinstance(payload, dict):
                return payload
        return None


def _normalized_error(preview: str) -> AgentErrorEnvelope | None:
    """Read only the skill/adapter error envelope; never guess a platform shape."""
    candidate = _find_error_envelope(_json_value(preview), depth=0)
    if candidate is None:
        return None
    try:
        return AgentErrorEnvelope.model_validate(candidate)
    except ValidationError:
        return None


def _find_error_envelope(data: object, *, depth: int) -> dict[str, object] | None:
    if depth > 2:
        return None
    if isinstance(data, str):
        return _find_error_envelope(_json_value(data), depth=depth + 1)
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    if isinstance(error, dict) and isinstance(error.get("code"), str) and error["code"]:
        platform = error.get("platform")
        args = error.get("message_args")
        return {
            "code": error["code"],
            "message": error.get("message") if isinstance(error.get("message"), str) else None,
            "message_key": (
                error.get("message_key") if isinstance(error.get("message_key"), str) else None
            ),
            "message_args": {
                str(key): str(value) for key, value in args.items()
            } if isinstance(args, dict) else None,
            "platform": platform if isinstance(platform, dict) else None,
            "retryable": error.get("retryable") is True,
        }
    if depth < 2:
        nested = data.get("stderr")
        if isinstance(nested, (dict, str)):
            return _find_error_envelope(nested, depth=depth + 1)
    return None


def _platform_detail(preview: str, zh: bool) -> str:
    """Display normalized platform data, then the adapter's safe message."""
    envelope = _normalized_error(preview)
    if envelope is None:
        return ""
    platform = envelope.platform
    if platform is not None:
        code = str(platform.code).strip() if platform.code is not None else ""
        if envelope.message_key and agent_message_has(envelope.message_key):
            message = _clip(agent_message(envelope.message_key, "zh-CN" if zh else "en-US",
                                         **(envelope.message_args or {})))
        else:
            key = ("finalization.platform_permission_denied" if code == "9002"
                   else "finalization.platform_unknown_failure")
            message = _msg(key, zh)
        return _msg("finalization.platform_code_message", zh, code=code, message=message) if code else message
    locale = "zh-CN" if zh else "en-US"
    if envelope.message_key and agent_message_has(envelope.message_key):
        return _clip(agent_message(
            envelope.message_key, locale, **(envelope.message_args or {}),
        ))
    return _clip(envelope.message) if envelope.message else ""


def _blocker_lines(
    facts: FinalizationFacts, primary: FailureSummary | None, *, locale: str | None, zh: bool,
) -> list[str]:
    """Budget/deadline stops still need the actual blocker, not only the counter."""
    if primary is None:
        return []
    detail = _platform_detail(primary.evidence_preview, zh)
    if facts.termination.reason in {
        TerminationReason.TURN_BUDGET,
        TerminationReason.TOOL_BUDGET,
        TerminationReason.DEADLINE,
    }:
        hint = _hint(
            primary.error_code, locale=locale, tool=primary.tool, detail=_hint_detail(primary),
        )
        return [_msg("finalization.blocked_label", zh) + (detail or hint.title)]
    if detail:
        return [_msg("finalization.platform_response_label", zh) + detail]
    return []


def _reason_and_next(
    facts: FinalizationFacts,
    primary: FailureSummary | None,
    *,
    locale: str | None,
    zh: bool,
) -> tuple[str, str]:
    reason = facts.termination.reason
    if reason is TerminationReason.TURN_BUDGET:
        return (
            _msg("finalization.turn_budget.title", zh),
            _msg("finalization.turn_budget.next", zh),
        )
    if reason is TerminationReason.TOOL_BUDGET:
        return (
            _msg("finalization.tool_budget.title", zh),
            _msg("finalization.tool_budget.next", zh),
        )
    if reason is TerminationReason.DEADLINE:
        return (
            _msg("finalization.deadline.title", zh),
            _msg("finalization.deadline.next", zh),
        )
    if reason in {TerminationReason.NO_PROGRESS, TerminationReason.TOOL_FAILURE}:
        if primary is None:
            return _msg("finalization.no_primary.title", zh), _generic_next_step(zh)
        hint = _hint(
            primary.error_code,
            locale=locale,
            tool=primary.tool,
            detail=_hint_detail(primary),
        )
        next_step = hint.next_step if hint.known else _generic_next_step(zh)
        return hint.title, next_step

    hint = _hint(facts.termination.error_code, locale=locale)
    if hint.known:
        return hint.title, hint.next_step
    return (
        _msg("finalization.generic_error", zh),
        _msg("finalization.generic_error_next", zh),
    )


def _detail_of(primary: FailureSummary | None) -> dict[str, object]:
    if primary is None or not isinstance(primary.diagnostic, Mapping):
        return {}
    detail = primary.diagnostic.get("detail")
    return dict(detail) if isinstance(detail, Mapping) else {}


def _hint_detail(primary: FailureSummary | None) -> dict[str, object] | None:
    detail = _detail_of(primary)
    if primary is not None and isinstance(primary.diagnostic, Mapping):
        for key in ("gate_reason", "source_tool_call_id"):
            value = primary.diagnostic.get(key)
            if isinstance(value, str) and value:
                detail.setdefault(key, value)
    return detail or None


def _impact_line(
    facts: FinalizationFacts, primary: FailureSummary | None, zh: bool
) -> str:
    if facts.has_unverified_write is True:
        return _msg("finalization.impact_unverified_write", zh)
    detail = _detail_of(primary)
    confirmed_preflight = (
        facts.has_unverified_write is False
        and primary is not None
        and primary.tool in {"draft_schedule", "draft_schedule_update"}
        and primary.error_code == "SCHEDULE_INVOCATION_CONTRACT_MISSING"
        and bool(detail.get("reason") or detail.get("repair") or detail.get("fields"))
    )
    if confirmed_preflight:
        return _msg("finalization.preflight_failed", zh)
    return ""


def _hint(
    code: str | None,
    *,
    locale: str | None,
    tool: str | None = None,
    detail: Mapping[str, object] | None = None,
) -> FailureHint:
    """Render a hint and make an unregistered code family visible to operators."""
    hint = failure_hint(code, locale=locale, tool=tool, detail=detail)
    if not hint.known:
        record_counter(FINALIZATION_FAILURE_HINT_MISSING_METRIC)
        logger.warning("finalization_failure_hint_missing code=%s", code or "")
    return hint


def _technical_lines(
    facts: FinalizationFacts,
    primary: FailureSummary | None,
    *,
    zh: bool,
    run_id: str | None,
) -> list[str]:
    lines = [_msg("finalization.technical.header", zh)]
    if facts.termination.error_code:
        lines.append(
            _msg(
                "finalization.technical.termination",
                zh,
                reason=str(facts.termination.reason),
                code=facts.termination.error_code,
            )
        )
    evidence = facts.business_failure_evidence
    if evidence.trigger_tool_call_id:
        lines.append(
            _msg("finalization.technical.trigger_call", zh, id=evidence.trigger_tool_call_id)
        )
    if evidence.source_tool_call_id:
        lines.append(
            _msg("finalization.technical.source_call", zh, id=evidence.source_tool_call_id)
        )
    if primary is not None:
        if primary.error_code:
            lines.append(
                _msg("finalization.technical.error_code", zh, code=primary.error_code)
            )
        if primary.tool:
            lines.append(_msg("finalization.technical.tool", zh, tool=primary.tool))
        if primary.exit_code is not None:
            lines.append(
                _msg("finalization.technical.exit_code", zh, code=str(primary.exit_code))
            )
        lines.append(
            _msg(
                "finalization.technical.replayable",
                zh,
                value=_retry_label(primary.retryable, zh),
            )
        )
        if primary.retry_disposition:
            lines.append(
                _msg(
                    "finalization.technical.retry_disposition",
                    zh,
                    value=primary.retry_disposition,
                )
            )
        if primary.agent_disposition:
            lines.append(
                _msg(
                    "finalization.technical.agent_disposition",
                    zh,
                    value=primary.agent_disposition,
                )
            )
        diagnostic = primary.diagnostic or {}
        owner = diagnostic.get("action_owner")
        if isinstance(owner, str) and owner:
            lines.append(
                _msg("finalization.technical.action_owner", zh, value=owner)
            )
        source = diagnostic.get("message_source")
        if isinstance(source, str) and source:
            lines.append(
                _msg("finalization.technical.message_source", zh, value=source)
            )
        gate = diagnostic.get("gate_reason")
        if isinstance(gate, str) and gate:
            lines.append(
                _msg("finalization.technical.gate_reason", zh, value=gate)
            )
        lines.extend(_detail_lines(_detail_of(primary), zh))
    protecting = next(
        (
            item
            for item in evidence.failures
            if item.error_code == "TOOL_RETRY_UNSAFE"
            and item.tool_call_id == evidence.trigger_tool_call_id
        ),
        None,
    )
    if protecting is not None and protecting is not primary:
        gate_reason = (protecting.diagnostic or {}).get("gate_reason")
        lines.append(
            _msg(
                "finalization.technical.protection",
                zh,
                value=_gate_label(gate_reason, zh),
            )
        )
    if run_id:
        lines.append(_msg("finalization.technical.run_id", zh, id=str(run_id)))
    usage = _usage_brief(facts, zh)
    if usage:
        lines.append("- " + usage)
    lines.append("- " + _evidence_line(facts, zh))
    if primary is not None and primary.evidence_preview.strip():
        lines.append(
            _message_label(primary, zh)
            + (_platform_detail(primary.evidence_preview, zh) or _clip(primary.evidence_preview))
        )
    if facts.pending_tool_calls:
        names = _msg("finalization.list_separator", zh).join(
            call.get("tool_name") or call.get("call_id") or "?"
            for call in facts.pending_tool_calls
        )
        lines.append(
            _msg(
                "finalization.technical.pending_calls",
                zh,
                count=len(facts.pending_tool_calls),
                names=names,
            )
        )
    return lines


_DETAIL_KEYS = {
    "field": "finalization.detail.field",
    "fields": "finalization.detail.fields",
    "reason": "finalization.detail.reason",
    "repair": "finalization.detail.repair",
    "allowed_values": "finalization.detail.allowed_values",
    "entry": "finalization.detail.entry",
}


def _detail_lines(detail: Mapping[str, object], zh: bool) -> list[str]:
    lines: list[str] = []
    for key, message_key in _DETAIL_KEYS.items():
        if key not in detail:
            continue
        value = detail[key]
        if key == "fields" and isinstance(value, (list, tuple)):
            parts: list[str] = []
            for item in value:
                if not isinstance(item, Mapping):
                    parts.append(str(item))
                    continue
                name = str(item.get("field") or "").strip()
                reason = str(item.get("reason") or "").strip()
                parts.append(f"{name} ({reason})" if name and reason else name or reason)
            text = ", ".join(_clip(part) for part in parts if part)
        elif isinstance(value, (list, tuple)):
            text = ", ".join(_clip(str(item)) for item in value)
        else:
            text = _clip(str(value))
        if text:
            lines.append(_msg(message_key, zh) + text)
    return lines


def _message_label(primary: FailureSummary, zh: bool) -> str:
    source = (primary.diagnostic or {}).get("message_source")
    if source == "PLATFORM":
        return _msg("finalization.message.platform", zh)
    if source == "LOCAL":
        return _msg("finalization.message.local", zh)
    if source == "CATALOG":
        return _msg("finalization.message.catalog", zh)
    return _msg("finalization.message.evidence", zh)


def _retry_label(value: bool | None, zh: bool) -> str:
    if value is True:
        return _msg("finalization.boolean.yes", zh)
    if value is False:
        return _msg("finalization.boolean.no", zh)
    return _msg("finalization.boolean.unknown", zh)


def _gate_label(value: object, zh: bool) -> str:
    labels = {
        "RETRY_GUARDED": "finalization.gate.retry_guarded",
        "UNVERIFIED_WRITE": "finalization.gate.unverified_write",
        "BLOCKED_ATTEMPT": "finalization.gate.blocked_attempt",
    }
    key = str(value or "")
    label = _msg(labels.get(key, "finalization.gate.unsafe"), zh)
    if not key:
        return label
    suffix = _msg("finalization.gate.suffix", zh, value=key)
    return label + suffix


def _usage_brief(facts: FinalizationFacts, zh: bool) -> str:
    usage = facts.usage
    if not any((usage.turns_used, usage.tool_calls_used, usage.elapsed_ms)):
        return ""
    return _msg(
        "finalization.usage",
        zh,
        turns=f"{usage.turns_used}/{usage.turns_limit or '-'}",
        tools=f"{usage.tool_calls_used}/{usage.tool_calls_limit or '-'}",
        elapsed=f"{usage.elapsed_ms / 1000:.1f}s/{usage.deadline_ms / 1000:.1f}s",
    )


_EVIDENCE_KEYS = {
    EvidenceStatus.CONFIRMED_FAILURE: "finalization.evidence.confirmed_failure",
    EvidenceStatus.CONFIRMED_NONE: "finalization.evidence.confirmed_none",
    EvidenceStatus.NOT_OBSERVED: "finalization.evidence.not_observed",
    EvidenceStatus.UNKNOWN: "finalization.evidence.unknown",
}


def _evidence_line(facts: FinalizationFacts, zh: bool) -> str:
    status = EvidenceStatus(facts.evidence_status)
    message_key = _EVIDENCE_KEYS.get(status, _EVIDENCE_KEYS[EvidenceStatus.UNKNOWN])
    line = _msg(
        "finalization.evidence.header",
        zh,
        status=_msg(message_key, zh),
    )
    if facts.evidence_incomplete:
        line += _msg("finalization.evidence.truncated", zh)
    return line


def _completion_line(facts: FinalizationFacts, zh: bool) -> str:
    if facts.completion.status == "UNKNOWN":
        if facts.tool_outcomes.succeeded > 0:
            return _msg(
                "finalization.completion.unknown_with_results",
                zh,
                count=facts.tool_outcomes.succeeded,
            )
        return _msg("finalization.completion.unknown", zh)
    if facts.completion.status == "CONTRACT_VERIFIED":
        return _msg("finalization.completion.verified", zh)
    return _msg("finalization.completion.failed", zh)


def _generic_next_step(zh: bool) -> str:
    return _msg("finalization.generic_next_step", zh)


def _msg(key: str, zh: bool, **args: object) -> str:
    return agent_message(key, "zh-CN" if zh else "en-US", **args)


def _is_chinese(locale: str | None) -> bool:
    # Only an explicit English signal selects English; an unknown/empty locale
    # falls back to zh-CN (the project's default-locale policy).
    return not str(locale or "").lower().startswith("en")


def _clip(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= _PREVIEW_LIMIT:
        return text
    return text[: _PREVIEW_LIMIT - 1] + "…"
