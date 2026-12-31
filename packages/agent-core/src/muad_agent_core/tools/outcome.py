"""业务执行的结果契约（design §4.2）。

一次业务执行只在这里判定一次：适配器把结构化执行事实映射成 `ExecutionOutcome`，pipeline
只消费、不解析任意文本。**只有 `target=skill` 的业务执行**会产生 `CONTENT` 失败；
`workspace_shell` / `skill_draft_shell` 的退出码只是结果证据。

模块保持纯函数、无 IO。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, cast

from muad_contracts.skill_results import SkillBusinessConclusion, SkillCallStatus
from muad_contracts.tool_events import (
    ToolEventArtifactRef,
    ToolEventDeliveryFact,
    ToolEventOutcome,
    ToolEventRegistrationFailure,
)
from muad_logging.redaction import redact_text

SKILL_STDOUT_LIMIT = "SKILL_STDOUT_LIMIT"
SANDBOX_OUTPUT_LIMIT = "SANDBOX_OUTPUT_LIMIT"
SKILL_OUTPUT_PATH_INVALID = "SKILL_OUTPUT_PATH_INVALID"
OUTPUT_NOTICE_MESSAGES: Mapping[str, str] = {
    SKILL_STDOUT_LIMIT: "Skill standard output or error output exceeded the allowed limit.",
    SANDBOX_OUTPUT_LIMIT: "Skill output directory exceeded the allowed limit.",
    SKILL_OUTPUT_PATH_INVALID: "Skill output path is invalid or unsafe.",
}

TOOL_FAILED_CODE = "TOOL_FAILED"
SKILL_FAILED_CODE = "SKILL_EXECUTION_FAILED"
#: 平台明确“命令未下发/未执行”（被拒、配置缺失、认证被拒、桥不可用）时的稳定错误码。
SKILL_NOT_EXECUTED = "SKILL_NOT_EXECUTED"
#: 非零退出但 stderr 没有失败信封：技能违反输出协议，平台无法核对结果。
SKILL_CONTRACT_VIOLATION = "SKILL_OUTPUT_CONTRACT_VIOLATION"
#: 证据 preview 的默认上限：头尾各保留一段，尾部优先（失败原因通常在最后）。
DEFAULT_EVIDENCE_PREVIEW_BYTES = 1024
#: 属于"环境/平台"的失败前缀：这类失败再试也不会成功，Run 第一次即停。
ENVIRONMENT_CODE_PREFIXES = ("PLATFORM_", "CREDENTIAL_", "CONTROL_", "SANDBOX_", "MODEL_")
ARTICLE_MARKER = "…（中间省略）…"
#: 逐平台报告的一行摘要上限；详情只保留短原因，完整结构仍在工具错误载荷里。
PLATFORM_SUMMARY_LIMIT = 300


class BusinessStatus(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    REVIEW_PASSED = "REVIEW_PASSED"
    REVIEW_FINDINGS = "REVIEW_FINDINGS"
    NO_DEVICES = "NO_DEVICES"
    NEEDS_INPUT = "NEEDS_INPUT"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"
    CANCELLED = "CANCELLED"
    DENIED = "DENIED"
    RATE_LIMITED = "RATE_LIMITED"
    #: 该调用不是业务执行（读取/诊断/草稿/workspace），或业务状态未知。
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNKNOWN = "UNKNOWN"


class FailureLayer(StrEnum):
    NONE = "NONE"
    TOOL = "TOOL"
    CONTENT = "CONTENT"


class AgentDisposition(StrEnum):
    CONTINUE = "CONTINUE"
    WAIT = "WAIT"
    STOP = "STOP"


class RetryDisposition(StrEnum):
    ALLOW = "ALLOW"
    WAIT_THEN_RETRY = "WAIT_THEN_RETRY"
    BLOCK = "BLOCK"


class FailureScope(StrEnum):
    CALL = "CALL"
    OPERATION = "OPERATION"
    RUN = "RUN"
    DELIVERY = "DELIVERY"


class EvidenceStatus(StrEnum):
    NONE = "NONE"
    PARTIAL = "PARTIAL"
    CONFIRMED = "CONFIRMED"
    UNKNOWN = "UNKNOWN"


class SecurityDisposition(StrEnum):
    NORMAL = "NORMAL"
    DENIED = "DENIED"
    VIOLATION = "VIOLATION"


class ExecutionBoundary(StrEnum):
    NONE = "NONE"
    TIME = "TIME"
    OUTPUT = "OUTPUT"
    RESOURCE = "RESOURCE"
    TERMINATION = "TERMINATION"
    CONTEXT = "CONTEXT"
    OBSERVABILITY = "OBSERVABILITY"


@dataclass(frozen=True, slots=True)
class FailureControl:
    """控制失败后续行为；不把 Agent 续行与原调用重试合并。"""

    agent_disposition: AgentDisposition = AgentDisposition.CONTINUE
    retry_disposition: RetryDisposition = RetryDisposition.ALLOW
    scope: FailureScope = FailureScope.CALL
    sent: bool = False
    outcome_known: bool = True
    evidence_status: EvidenceStatus = EvidenceStatus.CONFIRMED
    retry_after: str | None = None
    security_disposition: SecurityDisposition = SecurityDisposition.NORMAL
    boundary_kind: ExecutionBoundary = ExecutionBoundary.NONE
    stop_confirmed: bool = True

    def as_payload(self) -> dict[str, object]:
        return {
            "agent_disposition": self.agent_disposition.value,
            "retry_disposition": self.retry_disposition.value,
            "scope": self.scope.value,
            "sent": self.sent,
            "outcome_known": self.outcome_known,
            "evidence_status": self.evidence_status.value,
            "retry_after": self.retry_after,
            "security_disposition": self.security_disposition.value,
            "boundary_kind": self.boundary_kind.value,
            "stop_confirmed": self.stop_confirmed,
        }


FAILURE_STATUSES = frozenset(
    (BusinessStatus.FAILED, BusinessStatus.TIMED_OUT, BusinessStatus.DENIED)
)
#: 不改变失败计数的业务状态：成功/不适用/未知都代表"这次调用没有确认失败"。
NON_FAILURE_STATUSES = frozenset(
    (BusinessStatus.SUCCEEDED, BusinessStatus.NOT_APPLICABLE, BusinessStatus.UNKNOWN)
)


@dataclass(frozen=True, slots=True)
class ExecutionEvidence:
    """一次调用的证据预览：有界、脱敏；原始 stdout/stderr 不进入审计表。"""

    preview: str = ""
    output_truncated: bool = False
    artifact_id: str | None = None
    diagnostic: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class FailureArtifactRef:
    """本次输出边界失败调用产生且完整性可证明的中立产物引用。"""

    artifact_id: str
    version: str
    checksum: str
    tool_call_id: str

    def as_payload(self) -> dict[str, str]:
        return {
            "artifact_id": self.artifact_id,
            "version": self.version,
            "checksum": self.checksum,
            "tool_call_id": self.tool_call_id,
        }

    @classmethod
    def from_payload(cls, payload: object) -> FailureArtifactRef | None:
        if not isinstance(payload, Mapping):
            return None
        values = {
            key: payload.get(key)
            for key in ("artifact_id", "version", "checksum", "tool_call_id")
        }
        if not all(isinstance(value, str) and value for value in values.values()):
            return None
        return cls(
            artifact_id=cast(str, values["artifact_id"]),
            version=cast(str, values["version"]),
            checksum=cast(str, values["checksum"]),
            tool_call_id=cast(str, values["tool_call_id"]),
        )


@dataclass(frozen=True, slots=True)
class DeliveryFact:
    """中立交付事实：Runtime deliver_artifact 回传，Agent Core 只消费数据。"""

    tool_call_id: str
    artifact_id: str
    version: str
    checksum: str
    confirmed: bool
    outcome: str = ""

    @property
    def delivery_outcome(self) -> str:
        return self.outcome

    def as_payload(self) -> dict[str, object]:
        return {
            "tool_call_id": self.tool_call_id,
            "artifact_id": self.artifact_id,
            "version": self.version,
            "checksum": self.checksum,
            "confirmed": self.confirmed,
            "outcome": self.outcome,
        }

    @classmethod
    def from_payload(cls, payload: object) -> DeliveryFact | None:
        if not isinstance(payload, Mapping):
            return None
        tool_call_id = payload.get("tool_call_id")
        artifact_id = payload.get("artifact_id")
        version = payload.get("version")
        checksum = payload.get("checksum")
        confirmed = payload.get("confirmed")
        outcome = payload.get("outcome")
        if (
            not all(
                isinstance(value, str) and value
                for value in (tool_call_id, artifact_id, version, checksum)
            )
            or not isinstance(confirmed, bool)
        ):
            return None
        return cls(
            tool_call_id=cast(str, tool_call_id),
            artifact_id=cast(str, artifact_id),
            version=cast(str, version),
            checksum=cast(str, checksum),
            confirmed=confirmed,
            outcome=outcome if isinstance(outcome, str) else "",
        )


_AUDIT_OWNER_VALUES = frozenset({"USER", "ADMIN", "NONE"})
_AUDIT_MESSAGE_SOURCES = frozenset({"PLATFORM", "CATALOG", "LOCAL"})
_AUDIT_GATE_REASONS = frozenset({"BLOCKED_ATTEMPT", "UNVERIFIED_WRITE", "RETRY_GUARDED"})
_AUDIT_OUTPUT_NOTICES = frozenset(
    {
        "SKILL_STDOUT_LIMIT",
        "SANDBOX_OUTPUT_LIMIT",
        "SKILL_OUTPUT_PATH_INVALID",
        "SANDBOX_START_FAILED",
    }
)
_AUDIT_PROFILE_CAUSES = frozenset({"CONTRACT", "TRUNCATION"})


def _safe_diagnostic_code(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 128
        and all(
            char.isupper() or char.isdigit() or char in {"_", "-"} for char in value
        )
    )


def project_diagnostic(raw: object) -> dict[str, Any] | None:
    """Closed allowlist for public tool diagnostics (audit/events/export)."""
    if not isinstance(raw, Mapping):
        return None
    diagnostic: dict[str, Any] = {}
    detail = raw.get("detail")
    if isinstance(detail, Mapping) and detail:
        diagnostic["detail"] = dict(detail)
    owner = raw.get("action_owner")
    if isinstance(owner, str) and owner in _AUDIT_OWNER_VALUES:
        diagnostic["action_owner"] = owner
    hint_known = raw.get("hint_known")
    if isinstance(hint_known, bool):
        diagnostic["hint_known"] = hint_known
    source = raw.get("message_source")
    if isinstance(source, str) and source in _AUDIT_MESSAGE_SOURCES:
        diagnostic["message_source"] = source
    gate = raw.get("gate_reason")
    if isinstance(gate, str) and gate in _AUDIT_GATE_REASONS:
        diagnostic["gate_reason"] = gate
    for key in ("trigger_tool_call_id", "source_tool_call_id", "source_attempt"):
        value = raw.get(key)
        if isinstance(value, str) and 0 < len(value) <= 128:
            diagnostic[key] = value
    notice = raw.get("output_notice")
    if isinstance(notice, str) and notice in _AUDIT_OUTPUT_NOTICES:
        diagnostic["output_notice"] = notice
    truncated = raw.get("output_truncated")
    if isinstance(truncated, bool):
        diagnostic["output_truncated"] = truncated
    cause = raw.get("profile_failure_cause")
    if isinstance(cause, str) and cause in _AUDIT_PROFILE_CAUSES:
        diagnostic["profile_failure_cause"] = cause
    result_code = raw.get("result_error_code")
    if _safe_diagnostic_code(result_code):
        diagnostic["result_error_code"] = result_code
    required_count = raw.get("required_count")
    if (
        isinstance(required_count, int)
        and not isinstance(required_count, bool)
        and required_count >= 0
    ):
        diagnostic["required_count"] = required_count
    all_registered = raw.get("all_required_registered")
    if isinstance(all_registered, bool):
        diagnostic["all_required_registered"] = all_registered
    failures = raw.get("registration_failures")
    if isinstance(failures, (list, tuple)) and 0 < len(failures) <= 32:
        projected: list[dict[str, str]] = []
        for item in failures:
            if not isinstance(item, Mapping):
                continue
            relative_path = item.get("relative_path")
            error_code = item.get("error_code")
            if (
                isinstance(relative_path, str)
                and _safe_diagnostic_code(error_code)
            ):
                projected.append(
                    {
                        "relative_path": redact_text(relative_path)[:512],
                        "error_code": str(error_code),
                    }
                )
        if projected:
            diagnostic["registration_failures"] = projected
    return diagnostic or None


def is_empty_error(value: object) -> bool:
    """`error` 字段是否为空：null、空串、空对象、空数组都不算失败。

    显式列举而不使用 `not value`，避免把 `0`/`False` 误当成“无错误”。
    """
    return value is None or value == "" or value == {} or value == []


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    call_id: str = ""
    tool_name: str = ""
    transport_status: str = "OK"
    business_status: BusinessStatus = BusinessStatus.NOT_APPLICABLE
    failure_layer: FailureLayer = FailureLayer.NONE
    error_code: str | None = None
    error_message: str = ""
    exit_code: int | None = None
    retryable: bool = False
    control: FailureControl = field(default_factory=FailureControl)
    evidence: ExecutionEvidence = field(default_factory=ExecutionEvidence)
    execution_status: SkillCallStatus | None = None
    review_progress: tuple[str, int, int, int, str] | None = None
    customer_options: tuple[dict[str, str], ...] = ()
    #: 输出边界失败的中立产物引用/必需产物登记完整性（不依赖 Runtime 私有类型）。
    artifact_refs: tuple[FailureArtifactRef, ...] = ()
    required_count: int = 0
    all_required_registered: bool = False
    registration_failures: tuple[dict[str, str], ...] = ()
    #: `deliver_artifact` 确认交付事实；只有它参与输出失败的 pending 解除。
    delivery_fact: DeliveryFact | None = None

    @property
    def failure_artifacts(self) -> tuple[FailureArtifactRef, ...]:
        return self.artifact_refs

    @property
    def is_failure(self) -> bool:
        return self.business_status in FAILURE_STATUSES and self.failure_layer is not FailureLayer.NONE

    def with_identity(self, *, call_id: str, tool_name: str, transport_status: str) -> ExecutionOutcome:
        """pipeline 填充调用身份；解析器只负责业务判定。"""
        return ExecutionOutcome(
            call_id=call_id,
            tool_name=tool_name,
            transport_status=transport_status,
            business_status=self.business_status,
            failure_layer=self.failure_layer,
            error_code=self.error_code,
            error_message=self.error_message,
            exit_code=self.exit_code,
            retryable=self.retryable,
            control=self.control,
            evidence=self.evidence,
            execution_status=self.execution_status,
            review_progress=self.review_progress,
            customer_options=self.customer_options,
            artifact_refs=self.artifact_refs,
            required_count=self.required_count,
            all_required_registered=self.all_required_registered,
            registration_failures=self.registration_failures,
            delivery_fact=self.delivery_fact,
        )


def tool_event_outcome(outcome: ExecutionOutcome) -> ToolEventOutcome:
    """Project the same execution and recovery facts for Runtime and Worker events."""
    diagnostic = outcome.evidence.diagnostic or {}
    control = outcome.control
    gate = diagnostic.get("gate_reason")
    source = diagnostic.get("source_tool_call_id")
    owner = diagnostic.get("action_owner")
    hint_known = diagnostic.get("hint_known")
    return ToolEventOutcome(
        business_status=outcome.business_status.value,
        failure_layer=outcome.failure_layer.value,
        error_code=outcome.error_code,
        error_message=outcome.error_message[:1024],
        retryable=outcome.retryable,
        agent_disposition=control.agent_disposition.value,
        retry_disposition=control.retry_disposition.value,
        scope=control.scope.value,
        sent=control.sent,
        outcome_known=control.outcome_known,
        evidence_status=control.evidence_status.value,
        retry_after=control.retry_after,
        security_disposition=control.security_disposition.value,
        boundary_kind=control.boundary_kind.value,
        stop_confirmed=control.stop_confirmed,
        evidence_preview=outcome.evidence.preview,
        exit_code=outcome.exit_code,
        execution_status=outcome.execution_status.value if outcome.execution_status else None,
        review_progress=outcome.review_progress,
        customer_options=outcome.customer_options,
        gate_reason=(
            cast(Literal["BLOCKED_ATTEMPT", "UNVERIFIED_WRITE", "RETRY_GUARDED", "FAILURE_UNRESOLVED"], gate)
            if isinstance(gate, str)
            and gate in {"BLOCKED_ATTEMPT", "UNVERIFIED_WRITE", "RETRY_GUARDED", "FAILURE_UNRESOLVED"}
            else None
        ),
        source_tool_call_id=source if isinstance(source, str) and source else None,
        action_owner=(
            cast(Literal["USER", "ADMIN", "NONE"], owner)
            if isinstance(owner, str) and owner in {"USER", "ADMIN", "NONE"}
            else None
        ),
        hint_known=hint_known if isinstance(hint_known, bool) else None,
        artifact_refs=tuple(
            ToolEventArtifactRef(**item.as_payload()) for item in outcome.artifact_refs
        ),
        required_count=outcome.required_count,
        all_required_registered=outcome.all_required_registered,
        registration_failures=tuple(
            ToolEventRegistrationFailure(**dict(item))
            for item in outcome.registration_failures
        ),
        delivery_fact=(
            ToolEventDeliveryFact(
                tool_call_id=outcome.delivery_fact.tool_call_id,
                artifact_id=outcome.delivery_fact.artifact_id,
                version=outcome.delivery_fact.version,
                checksum=outcome.delivery_fact.checksum,
                confirmed=outcome.delivery_fact.confirmed,
                outcome=outcome.delivery_fact.outcome,
            )
            if outcome.delivery_fact is not None
            else None
        ),
        diagnostic=project_diagnostic(outcome.evidence.diagnostic),
    )


def visible_nul(text: str) -> str:
    """正文保留 NUL 的位置，字面量反斜杠转义保持原样。"""
    return text.replace("\x00", "␀")


def strip_nul(text: str) -> str:
    """去掉 NUL 字节（``\\x00``）——PostgreSQL 的 text/jsonb 列不接受它。

    这是落库前必须做的清洗：``/proc/*/cmdline``、``/proc/*/environ``、``/dev/shm/*``
    与二进制文件等输出天然带 ``\\x00``，原样写入 ``runtime.tool_call_audit`` 会抛
    ``CharacterNotInRepertoireError: invalid byte sequence ... 0x00`` 并让整个 Run 失败
    （见 docs/bugs/2026-11-27-run-common-internal-error-nul-audit.md）。

    只清 ``\\x00``：换行/制表等控制字符在预览里有信息量，PostgreSQL 文本列唯一硬性拒绝的是 NUL。
    """
    return text.replace("\x00", "")


def bounded_preview(
    text: str,
    *,
    limit_bytes: int = DEFAULT_EVIDENCE_PREVIEW_BYTES,
) -> str:
    """头尾保留的脱敏预览；截断标记可见，不切断多字节字符。"""
    if limit_bytes <= 0:
        raise ValueError("preview limit must be positive")
    redacted = strip_nul(redact_text(text)).strip()
    data = redacted.encode("utf-8")
    if len(data) <= limit_bytes:
        return redacted
    head_bytes = limit_bytes // 3
    tail_bytes = limit_bytes - head_bytes
    head = data[:head_bytes].decode("utf-8", errors="ignore")
    tail = data[len(data) - tail_bytes :].decode("utf-8", errors="ignore")
    return f"{head}{ARTICLE_MARKER}{tail}"


def evidence_for(
    *texts: str,
    output_truncated: bool = False,
    artifact_id: str | None = None,
    diagnostic: Mapping[str, object] | None = None,
    limit_bytes: int = DEFAULT_EVIDENCE_PREVIEW_BYTES,
) -> ExecutionEvidence:
    """按给定顺序取第一段非空文本作为预览（失败优先 stderr，其次 stdout）。"""
    preview = ""
    for text in texts:
        if isinstance(text, str) and text.strip():
            preview = bounded_preview(text, limit_bytes=limit_bytes)
            break
    return ExecutionEvidence(
        preview=preview,
        output_truncated=output_truncated,
        artifact_id=artifact_id,
        diagnostic=dict(diagnostic) if diagnostic else None,
    )


def _retryable_for(code: str, retryable: bool | None) -> bool:
    if retryable is not None:
        return retryable
    return not code.startswith(ENVIRONMENT_CODE_PREFIXES)


def platform_sessions_summary(payload: object) -> str:
    """把工具错误载荷里的逐平台报告压成一行有界摘要。

    报告已经由平台层脱敏；这里只读取安全投影字段，供现有 `evidence_preview` 展示。
    不是逐平台报告时返回空串。
    """
    if not isinstance(payload, Mapping):
        return ""
    platforms = payload.get("platforms")
    if not isinstance(platforms, list):
        return ""
    parts: list[str] = []
    for item in platforms:
        if not isinstance(item, Mapping):
            continue
        key = str(item.get("key") or "")
        available = item.get("available")
        if available is True:
            parts.append(f"{key}=ok")
            continue
        if available is False:
            error = item.get("error")
            err = error if isinstance(error, Mapping) else {}
            detail = err.get("detail")
            det = detail if isinstance(detail, Mapping) else {}
            status = det.get("http_status")
            message = det.get("message")
            suffix = f"(http={status})" if status is not None else ""
            if isinstance(message, str) and message:
                suffix += f" {message[:80]}"
            parts.append(f"{key}={err.get('code') or 'ERROR'}{suffix}")
            continue
        reason = item.get("reason")
        parts.append(f"{key}=not_checked" + (f"({reason})" if reason else ""))
    if not parts:
        return ""
    return ("platform_sessions: " + "; ".join(parts))[:PLATFORM_SUMMARY_LIMIT]


def tool_exception_outcome(
    *,
    code: str | None,
    message: str,
    retryable: bool | None = None,
    retry_after: str | None = None,
    status_code: int | None = None,
    evidence_text: str | None = None,
    sent: bool = False,
    outcome_known: bool = True,
) -> ExecutionOutcome:
    """处理器宣告的失败 → TOOL 失败；错误码沿用异常自带的 `.code`（缺失为内部错误）。

    `retryable=None` 表示异常未声明：按既有策略（平台/环境前缀确定性、其余可纠正）。
    `evidence_text` 允许宿主把已脱敏的附加事实（如逐平台报告）并入证据预览。
    """
    resolved = code or "COMMON_INTERNAL_ERROR"
    # An unknown result never permits a retry: the previous write may have landed.
    resolved_retryable = _retryable_for(resolved, retryable) if outcome_known else False
    rate_limited = resolved == "LOCAL_RATE_LIMITED" or (
        resolved == "MCP_TRANSPORT_FAILED" and status_code == 429
    )
    waitable_rate_limit = rate_limited and resolved_retryable and outcome_known
    return ExecutionOutcome(
        transport_status="ERROR",
        business_status=BusinessStatus.FAILED,
        failure_layer=FailureLayer.TOOL,
        error_code=resolved,
        error_message=message,
        retryable=resolved_retryable,
        control=FailureControl(
            retry_disposition=(
                RetryDisposition.WAIT_THEN_RETRY if waitable_rate_limit
                else RetryDisposition.ALLOW if resolved_retryable and outcome_known
                else RetryDisposition.BLOCK
            ),
            agent_disposition=AgentDisposition.WAIT if waitable_rate_limit else AgentDisposition.CONTINUE,
            retry_after=retry_after,
            sent=sent,
            outcome_known=outcome_known,
            evidence_status=EvidenceStatus.CONFIRMED if outcome_known else EvidenceStatus.UNKNOWN,
        ),
        evidence=evidence_for(evidence_text or message),
    )


def policy_denied_outcome(code: str, message: str) -> ExecutionOutcome:
    return ExecutionOutcome(
        transport_status="BLOCKED",
        business_status=BusinessStatus.DENIED,
        failure_layer=FailureLayer.TOOL,
        error_code=code,
        error_message=message,
        retryable=False,
        control=FailureControl(
            retry_disposition=RetryDisposition.BLOCK,
            security_disposition=SecurityDisposition.DENIED,
        ),
        evidence=evidence_for(message),
    )


def not_applicable_outcome(*, transport_status: str = "OK") -> ExecutionOutcome:
    return ExecutionOutcome(
        transport_status=transport_status,
        business_status=BusinessStatus.NOT_APPLICABLE,
    )


def unconfirmed_delivery_outcome() -> ExecutionOutcome:
    """交付结果未知：产物已写出，但不能声称已送达。"""
    return ExecutionOutcome(
        business_status=BusinessStatus.NOT_APPLICABLE,
        control=FailureControl(sent=True, outcome_known=False),
    )


def shell_outcome(
    *,
    stdout: str = "",
    stderr: str = "",
    exit_code: int | None = None,
    output_truncated: bool = False,
) -> ExecutionOutcome:
    """非业务执行（workspace/draft/诊断）只记录退出码与证据，不判定业务成败。

    入参是宿主持有的**类型化执行事实**，不是模型可见正文；不得再从 JSON 文本反推。
    """
    return ExecutionOutcome(
        business_status=BusinessStatus.NOT_APPLICABLE,
        failure_layer=FailureLayer.NONE,
        exit_code=exit_code,
        control=FailureControl(outcome_known=not output_truncated),
        evidence=evidence_for(
            stderr,
            stdout,
            output_truncated=output_truncated,
        ),
    )


#: Skill 执行载荷的状态词表（与 `SkillExecutionStatus` 同值；此处不 import 以免成环）。
_SKILL_STATUSES = frozenset(("SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED"))


def _last_json_object(text: str) -> dict[str, Any] | None:
    """stderr 的**最后一个** JSON 对象才是失败信封（前面可能是日志行）。"""
    for line in reversed([line.strip() for line in text.splitlines() if line.strip()]):
        try:
            payload = json.loads(line)
        except RecursionError:
            # A diagnostic beyond the decoder limit cannot prove a successful or retryable result.
            return None
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _failure_envelope(stderr: str) -> tuple[str | None, str, bool | None]:
    envelope = _last_json_object(stderr)
    if envelope is None or envelope.get("ok") is not False:
        return None, "", None
    nested = envelope.get("error")
    if not isinstance(nested, Mapping):
        return None, "", None
    raw_code = nested.get("code")
    if not isinstance(raw_code, str) or not raw_code.strip():
        return None, "", None
    message = nested.get("message")
    retryable = nested.get("retryable")
    return (
        raw_code.strip(),
        message if isinstance(message, str) else "",
        retryable if isinstance(retryable, bool) else None,
    )


def _review_progress(result: object) -> tuple[str, int, int, int, str] | None:
    if not isinstance(result, Mapping):
        return None
    draft = result.get("reviewed_draft")
    summary = result.get("summary")
    if not isinstance(draft, Mapping) or not isinstance(summary, Mapping):
        return None
    draft_id, revision, errors = draft.get("draft_id"), draft.get("revision"), summary.get("errors")
    if not (isinstance(draft_id, str) and type(revision) is int and type(errors) is int):
        return None
    warnings = summary.get("warnings")
    if type(warnings) is not int:
        warnings = 0
    fingerprint = summary.get("fingerprint")
    findings = result.get("findings")
    canonical = json.dumps(
        {
            "errors": errors,
            "warnings": warnings,
            "fingerprint": fingerprint if isinstance(fingerprint, str) else "",
            "findings": findings if isinstance(findings, list) else [],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return draft_id, revision, errors, warnings, digest


def _customer_options(result: object) -> tuple[dict[str, str], ...]:
    candidates = result.get("candidates") if isinstance(result, Mapping) else None
    if not isinstance(candidates, list):
        return ()
    return tuple(
        {"id": item["id"], "name": item["name"]}
        for item in candidates if isinstance(item, dict)
        and isinstance(item.get("id"), str) and isinstance(item.get("name"), str)
    )


def _skill_output_diagnostic(
    *,
    output_notice: str | None,
    output_truncated: bool,
    profile_failure_cause: str | None,
    result_error_code: str | None,
) -> dict[str, object] | None:
    if not (
        output_notice is not None
        or profile_failure_cause is not None
        or result_error_code is not None
        or output_truncated
    ):
        return None
    diagnostic: dict[str, object] = {"output_truncated": bool(output_truncated)}
    if output_notice is not None:
        diagnostic["output_notice"] = output_notice
    if profile_failure_cause is not None:
        diagnostic["profile_failure_cause"] = profile_failure_cause
    if result_error_code is not None:
        diagnostic["result_error_code"] = result_error_code
    return diagnostic


def skill_result_outcome(
    *,
    status: str,
    stdout: str = "",
    stderr: str = "",
    result: object = None,
    exit_code: int | None = None,
    output_truncated: bool = False,
    execution_status: SkillCallStatus | None = None,
    business_conclusion: SkillBusinessConclusion | None = None,
    result_error_code: str | None = None,
    execution_started: bool | None = None,
    output_notice: str | None = None,
    profile_failure_cause: str | None = None,
) -> ExecutionOutcome:
    """`execute(target=skill)` 的**类型化执行事实** → `ExecutionOutcome`。

    只消费执行器已经给出的 `status/exit_code/result` 与脚本协议要求的 stderr 失败信封；
    stdout 只作证据。
    """
    diagnostic = _skill_output_diagnostic(
        output_notice=output_notice,
        output_truncated=output_truncated,
        profile_failure_cause=profile_failure_cause,
        result_error_code=result_error_code,
    )
    notice = output_notice
    if (
        status != "CANCELLED"
        and notice is not None
        and notice in OUTPUT_NOTICE_MESSAGES
        and profile_failure_cause != "CONTRACT"
    ):
        return ExecutionOutcome(
            business_status=(
                BusinessStatus.TIMED_OUT if status == "TIMED_OUT" else BusinessStatus.FAILED
            ),
            execution_status=execution_status,
            failure_layer=FailureLayer.CONTENT,
            error_code=notice,
            error_message=OUTPUT_NOTICE_MESSAGES[notice],
            exit_code=exit_code,
            retryable=False,
            control=FailureControl(
                retry_disposition=RetryDisposition.BLOCK,
                outcome_known=not output_truncated,
                evidence_status=(
                    EvidenceStatus.PARTIAL
                    if output_truncated
                    else EvidenceStatus.CONFIRMED
                ),
                boundary_kind=ExecutionBoundary.OUTPUT,
            ),
            review_progress=None,
            evidence=evidence_for(
                stderr,
                stdout,
                output_truncated=output_truncated,
                diagnostic=diagnostic,
            ),
        )
    if execution_status is SkillCallStatus.COMPLETED and business_conclusion is not None:
        return ExecutionOutcome(
            execution_status=execution_status,
            business_status=BusinessStatus(business_conclusion.value),
            review_progress=_review_progress(result),
            customer_options=(
                _customer_options(result)
                if business_conclusion is SkillBusinessConclusion.NEEDS_INPUT else ()
            ),
            exit_code=exit_code,
            evidence=ExecutionEvidence(output_truncated=output_truncated),
            control=FailureControl(
                evidence_status=EvidenceStatus.PARTIAL if output_truncated else EvidenceStatus.CONFIRMED,
                outcome_known=not output_truncated,
                boundary_kind=ExecutionBoundary.OUTPUT if output_truncated else ExecutionBoundary.NONE,
            ),
        )
    if status == "CANCELLED":
        return ExecutionOutcome(
            business_status=BusinessStatus.CANCELLED,
            execution_status=execution_status,
            failure_layer=FailureLayer.NONE,
            control=FailureControl(outcome_known=execution_started is False),
            exit_code=exit_code,
            evidence=evidence_for(stderr, stdout, output_truncated=output_truncated),
        )
    if status in ("FAILED", "TIMED_OUT"):
        code, message, envelope_retryable = _failure_envelope(stderr)
        boundary = (
            ExecutionBoundary.TIME
            if status == "TIMED_OUT"
            else ExecutionBoundary.OUTPUT if output_truncated else ExecutionBoundary.NONE
        )
        review = (
            _review_progress(result)
            if execution_status is SkillCallStatus.FAILED and result_error_code is None
            else None
        )
        # A verified review report is a complete business result even though the
        # checker exits 1 to signal findings; it is not an unverified write.
        retryable = envelope_retryable is True
        # 宿主确认沙箱命令未启动：没有进入执行阶段，安全重试不依赖脚本失败信封。
        not_started = execution_started is False
        if not_started:
            retryable = True
        partial = output_truncated or status == "TIMED_OUT"
        known = (
            execution_started is False
            or review is not None
            or (not partial and code is not None)
        )
        retry_disposition = (
            RetryDisposition.ALLOW
            if not_started or (known and retryable)
            else RetryDisposition.BLOCK
        )
        # 非零退出却没有失败信封：技能违反了输出协议，平台无法核对结果。
        # 截断/超时已有专门边界，不再套用契约违规语义。
        missing_envelope = (
            result_error_code is None
            and code is None
            and not partial
            and review is None
            and execution_started is not False
        )
        return ExecutionOutcome(
            business_status=(
                BusinessStatus.TIMED_OUT if status == "TIMED_OUT" else BusinessStatus.FAILED
            ),
            execution_status=execution_status,
            failure_layer=FailureLayer.TOOL if result_error_code else FailureLayer.CONTENT,
            error_code=(
                result_error_code
                or code
                or (SKILL_CONTRACT_VIOLATION if missing_envelope else SKILL_FAILED_CODE)
            ),
            error_message=(
                "Skill did not produce a verifiable result."
                if result_error_code
                else (
                    "Skill exited non-zero without a failure envelope "
                    "(code/message/retryable) as the last stderr line; "
                    "the result cannot be verified."
                    if missing_envelope
                    else redact_text(message) if message else redact_text(stderr.strip())[:500]
                )
            ),
            exit_code=exit_code,
            retryable=retryable,
            control=FailureControl(
                retry_disposition=retry_disposition,
                outcome_known=known,
                evidence_status=(
                    EvidenceStatus.PARTIAL if partial
                    else EvidenceStatus.CONFIRMED if known else EvidenceStatus.UNKNOWN
                ),
                boundary_kind=boundary,
            ),
            review_progress=review,
            evidence=evidence_for(
                stderr,
                stdout,
                output_truncated=output_truncated,
                diagnostic=diagnostic,
            ),
        )

    return _structured_skill_outcome(
        result,
        exit_code=exit_code,
        stdout=stdout,
        output_truncated=output_truncated,
    )


#: 信封 error 文本进入 error_message 前的最长字符数（只作诊断，不承载业务语义）。
SKILL_ERROR_MESSAGE_LIMIT = 500


def _envelope_exit_code(result: Mapping[str, object]) -> int | None:
    """信封自报的命令退出码（不是技能进程退出码）；布尔值不算退出码。"""
    observed = result.get("exit_code")
    return observed if isinstance(observed, int) and not isinstance(observed, bool) else None


#: 平台自报“命令未下发/未执行”的 status：这是可核实的终态，不产生未知副作用。
#: 语义依据平台技能信封契约（mss-host-exec SKILL.md 的失败 status）：
#: - rejected：本地前置校验拒绝（如多命令拼接），命令未下发；
#: - config_error：缺少必要配置（如 ticket），命令未下发；
#: - platform_error：平台桥不可用/凭证缺失，请求未到达执行侧；
#: - http_401 / http_403：mss-server 拒绝平台凭证或 ticket 无效，命令未下发。
#: 不在此列的状态一律保持 UNKNOWN：`timeout`/`malformed_response` 表示远端可能已
#: 执行但结果不可见；`error`（无 exit_code）语义含混、同样可能已执行，按 RULE-003
#: “没有可核实完成或未派发事实的调用视为结果未知”处理。
_NOT_EXECUTED_SKILL_STATUSES = frozenset(
    {"rejected", "config_error", "platform_error", "http_401", "http_403"}
)

#: 平台自报“结果不可见”的 status：远端可能已执行，属结果未知，必须保守按 UNKNOWN。
#: 即使信封同时自报 `executed: false`（矛盾组合），也不采信“未下发”：宁可停下
#: 报告，也不能在“外部可能已产生副作用”时放行相同操作（RULE-003）。
_UNKNOWN_SKILL_STATUSES = frozenset({"timeout", "malformed_response"})


def _envelope_status(result: Mapping[str, object]) -> str:
    """信封自报的状态字符串（归一化为小写）；非字符串按空串处理。"""
    status = result.get("status")
    return status.strip().lower() if isinstance(status, str) else ""


def _envelope_terminal_failure(result: Mapping[str, object]) -> bool:
    """信封是否给出可核实的终态失败：已执行（带退出码）或明确未执行（被拒/配置/认证）。

    信封的 `executed: false`、整数退出码、或“未下发”类 status 都证明平台对这次调用
    已有结论；只有既无退出码、又没有未下发事实的失败（超时、坏响应、半截信封）才
    无法区分“没执行”与“结果不可见”。
    """
    if _envelope_exit_code(result) is not None:
        return True
    status = _envelope_status(result)
    # `timeout`/`malformed_response` 语义是“可能已下发但结果不可见”：与 `executed: false`
    # 同时出现是矛盾组合，保守按未知处理（见 _UNKNOWN_SKILL_STATUSES）。
    if status in _UNKNOWN_SKILL_STATUSES:
        return False
    # `executed: false` 是平台声明的“未下发”事实，比 status 词表更稳定（不依赖具体命名）。
    if result.get("executed") is False:
        return True
    return status in _NOT_EXECUTED_SKILL_STATUSES


def _envelope_error_message(
    error: object, observed_exit_code: int | None, status: str
) -> str:
    """失败信封的可读原因：字符串脱敏截断，其他形状用退出码或平台状态兜底。"""
    if isinstance(error, str) and error:
        return redact_text(error)[:SKILL_ERROR_MESSAGE_LIMIT]
    if observed_exit_code is not None:
        return f"Platform reported failure with exit code {observed_exit_code}."
    if status:
        return f"Platform reported failure with status {status}."
    return ""


def _output_is_partial(result: Mapping[str, object], output_truncated: bool) -> bool:
    """输出是否不完整：外层采集截断或平台信封自报 `truncated` 都算。"""
    return output_truncated or result.get("truncated") is True


def _unknown_structured_outcome(
    *, exit_code: int | None, stdout: str, output_truncated: bool
) -> ExecutionOutcome:
    """没有可核实的业务结论：只保留证据，不制造失败事实。"""
    return ExecutionOutcome(
        business_status=BusinessStatus.UNKNOWN,
        failure_layer=FailureLayer.NONE,
        exit_code=exit_code,
        evidence=evidence_for(stdout, output_truncated=output_truncated),
        control=FailureControl(
            evidence_status=EvidenceStatus.PARTIAL if output_truncated else EvidenceStatus.UNKNOWN,
            outcome_known=False,
            boundary_kind=ExecutionBoundary.OUTPUT if output_truncated else ExecutionBoundary.NONE,
        ),
    )


def _structured_skill_outcome(
    result: object,
    *,
    exit_code: int | None,
    stdout: str,
    output_truncated: bool,
) -> ExecutionOutcome:
    """结构化结果的成功/失败/未知判定（`skill_result_outcome` 的 SUCCEEDED 段）。

    只有结构化结果才能确认业务结论；纯文本/缺失按 UNKNOWN（只作证据）。
    `error` 键存在但值为空（null/""/{}/[]）不算失败：MSS 等平台的成功信封自带
    `"error": null`，把它当失败会让 EXTERNAL 写永远停在“未验证”，后续调用全部
    被重试门禁拦成 TOOL_RETRY_UNSAFE（RUN_NO_PROGRESS）。

    平台报告失败（`ok: false` 或非空 `error`）且信封给出可核实事实时——命令退出码
    （进程已结束）或明确“未下发/未执行”的 status（被拒、配置缺失、平台不可用、
    凭证/ticket 被拒）——这是**已核实失败**，不是“结果未知”：同一操作按 BLOCK 不
    接受重试，但不进未验证写集合，其他命令仍可继续。缺少这两类事实时（超时、坏
    响应、连接中断、半截信封），无法区分“没执行”与“结果不可见”，仍按 UNKNOWN
    处理。输出不完整（外层采集截断或信封自报 `truncated`）时证据降级为 PARTIAL /
    ExecutionBoundary.OUTPUT，但事实已被观测到，仍算已核实失败。

    `exit_code` 参数只作证据、不参与业务成败判定：结构化信封的 `ok` 才是平台给出的
    业务结论；技能进程退出码由调用方另行观察，信封内的 `exit_code` 才用于证明
    “被观测的命令已结束”。
    """
    if not isinstance(result, Mapping):
        return _unknown_structured_outcome(
            exit_code=exit_code, stdout=stdout, output_truncated=output_truncated
        )
    if result.get("ok") is False or not is_empty_error(result.get("error")):
        observed_exit_code = _envelope_exit_code(result)
        if not _envelope_terminal_failure(result):
            return _unknown_structured_outcome(
                exit_code=exit_code, stdout=stdout, output_truncated=output_truncated
            )
        partial = _output_is_partial(result, output_truncated)
        status = _envelope_status(result)
        return ExecutionOutcome(
            business_status=BusinessStatus.FAILED,
            failure_layer=FailureLayer.CONTENT,
            # 未执行（无退出码）与已执行失败分别用稳定码，审计侧能区分两类事实。
            error_code=SKILL_FAILED_CODE if observed_exit_code is not None else SKILL_NOT_EXECUTED,
            error_message=_envelope_error_message(result.get("error"), observed_exit_code, status),
            exit_code=exit_code,
            retryable=False,
            evidence=evidence_for(
                stdout,
                output_truncated=partial,
                diagnostic={"skill_status": status} if status else None,
            ),
            control=FailureControl(
                retry_disposition=RetryDisposition.BLOCK,
                evidence_status=EvidenceStatus.PARTIAL if partial else EvidenceStatus.CONFIRMED,
                outcome_known=True,
                boundary_kind=ExecutionBoundary.OUTPUT if partial else ExecutionBoundary.NONE,
            ),
        )
    return ExecutionOutcome(
        business_status=BusinessStatus.SUCCEEDED,
        failure_layer=FailureLayer.NONE,
        exit_code=exit_code,
        # 成功调用不落正文预览：证据只服务失败/诊断（design §4.7）。
        evidence=ExecutionEvidence(output_truncated=output_truncated),
        control=FailureControl(
            evidence_status=EvidenceStatus.PARTIAL if output_truncated else EvidenceStatus.CONFIRMED,
            outcome_known=not output_truncated,
            boundary_kind=ExecutionBoundary.OUTPUT if output_truncated else ExecutionBoundary.NONE,
        ),
    )


def skill_execution_outcome(payload: Mapping[str, Any]) -> ExecutionOutcome | None:
    """Worker 执行信封（已解析的 Mapping）→ `ExecutionOutcome`。

    只认带 Skill 状态词的执行载荷；draft/workspace 载荷返回 `None`。这是 Worker 任务路径
    消费执行器结构的事实，不是对模型可见正文的推断。
    """
    if not isinstance(payload, Mapping):
        return None
    status = payload.get("status")
    if not isinstance(status, str) or status not in _SKILL_STATUSES:
        return None
    stdout = payload.get("stdout")
    stderr = payload.get("stderr")
    exit_code = payload.get("exit_code")
    execution_status = payload.get("execution_status")
    conclusion = payload.get("business_status")
    error = payload.get("error_code")
    execution_started = payload.get("execution_started")
    return skill_result_outcome(
        status=status,
        execution_started=execution_started if isinstance(execution_started, bool) else None,
        execution_status=(
            SkillCallStatus(execution_status)
            if isinstance(execution_status, str) and execution_status in SkillCallStatus._value2member_map_
            else None
        ),
        business_conclusion=(
            SkillBusinessConclusion(conclusion)
            if isinstance(conclusion, str) and conclusion in SkillBusinessConclusion._value2member_map_
            else None
        ),
            result_error_code=error if isinstance(error, str) else None,
        stdout=stdout if isinstance(stdout, str) else "",
        stderr=stderr if isinstance(stderr, str) else "",
        result=payload.get("result"),
        exit_code=exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
        output_truncated=payload.get("output_truncated") is True,
        output_notice=(
            payload.get("output_notice")
            if isinstance(payload.get("output_notice"), str) and payload.get("output_notice")
            else None
        ),
        profile_failure_cause=(
            payload.get("profile_failure_cause")
            if isinstance(payload.get("profile_failure_cause"), str)
            and payload.get("profile_failure_cause")
            else None
        ),
    )
