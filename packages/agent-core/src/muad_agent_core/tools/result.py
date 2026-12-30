"""工具结果与失败的类型化契约。

成功正文是数据，失败由 `ToolError` 或 `ToolResult.outcome` 表达；pipeline 不再解析正文
JSON 判断成败。`ToolError` 的序列化形状仍是模型可见的 `{"error": {...}}`，但它只由
工具自己抛出，不再作为成功结果的副产物被反向识别。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from muad_contracts.tool_events import (
    ToolCompletedEvent,
    ToolEventFollowUp,
)
from muad_contracts.tool_events import (
    ToolEventArtifact as ContractToolEventArtifact,
)
from muad_logging.redaction import REDACTED, redact_text, redact_value

from .identity import ToolCall
from .outcome import (
    AgentDisposition,
    ExecutionOutcome,
    RetryDisposition,
    not_applicable_outcome,
    platform_sessions_summary,
    tool_event_outcome,
    tool_exception_outcome,
)
from .result_budget import PREVIEW_OMISSION_PREFIX

if TYPE_CHECKING:
    from ..model.provider import ModelMessage


#: 外置工具结果的续读提示；写入侧与重建侧共用同一 payload 实现。
REFERENCE_READ_HINT = (
    "需要原文/完整内容时调用 read_attachment(artifact_id, offset, limit)；"
    "每页最多 20000 字符，可用 cursor/offset 分段续读"
)


def redact_tool_diagnostics(content: str) -> str:
    """Protect historic stderr on replay without editing stored facts, stdout or business results."""
    # The omitted middle can contain the stderr key while leaving its value in the tail.
    if PREVIEW_OMISSION_PREFIX in content:
        return redact_text(content)
    if not any(key in content for key in ('"stderr"', '"diagnostic"', '"error"', '"artifact"', r'\"')):
        return content
    try:
        payload = json.loads(content)
        if not isinstance(payload, dict):
            return content
        fields = {key: payload[key] for key in ("stderr", "diagnostic", "error") if key in payload}
        safe = redact_value(fields)
        artifact = payload.get("artifact")
        if isinstance(artifact, dict) and isinstance(artifact.get("preview"), str):
            preview = redact_tool_diagnostics(artifact["preview"])
            if preview != artifact["preview"]:
                safe["artifact"] = {**artifact, "preview": preview}
        if safe == fields:
            return content
        return json.dumps({**payload, **safe}, ensure_ascii=False)
    except ValueError:
        # Head/tail previews can be partial JSON with escaped diagnostic fields.
        return redact_text(content)
    except RecursionError:
        return REDACTED


def reference_payload(
    *, artifact_id: str, size: int, checksum: str, preview: str
) -> str:
    """外置结果的模型可见形态：引用四键保持并附确定性续读提示。"""
    return json.dumps(
        {
            "artifact": {
                "artifact_id": artifact_id,
                "size": size,
                "checksum": checksum,
                "preview": preview,
            },
            "read_hint": REFERENCE_READ_HINT,
        },
        ensure_ascii=False,
    )


class ArtifactRole(StrEnum):
    RESULT = "RESULT"
    IMAGE = "IMAGE"
    ATTACHMENT = "ATTACHMENT"
    REPORT = "REPORT"
    TRANSCRIPT = "TRANSCRIPT"


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    artifact_id: str
    media_type: str
    filename: str | None = None
    checksum: str | None = None
    size: int | None = None
    role: ArtifactRole | None = None
    version: int | None = None


@dataclass(frozen=True, slots=True)
class ToolEventArtifact:
    artifact_id: str
    role: ArtifactRole
    media_type: str
    filename: str | None = None
    checksum: str | None = None
    size: int | None = None


@dataclass(frozen=True, slots=True)
class ToolFollowUp:
    kind: str
    artifact_id: str | None = None
    media_type: str | None = None
    text: str | None = None


@dataclass(frozen=True, slots=True)
class ToolCompleted:
    tool_call_id: str
    tool_name: str
    status: str
    outcome: ExecutionOutcome
    content: str
    artifacts: tuple[ToolEventArtifact, ...] = ()
    follow_ups: tuple[ToolFollowUp, ...] = ()
    handler_entered: bool = False
    attempt: str | None = None
    read_scope: str | None = None
    # 仅供运行时诊断，不进入线上事件协议。
    nul_count: int = 0


@dataclass(frozen=True, slots=True)
class ToolResult:
    content: str
    outcome: ExecutionOutcome = field(default_factory=not_applicable_outcome)
    follow_ups: tuple[ModelMessage, ...] = ()
    artifacts: tuple[ArtifactRef, ...] = ()
    call_id: str = ""
    #: 工具可声明“正文本身必须内联”（read_attachment/load_skill），整轮外置不得再包装。
    externalizable: bool = True
    #: 工具已转入持久等待：本轮不产出工具消息或完成事实，由等待结果按同一 call_id 落库。
    deferred: bool = False

    def with_identity(self, call: ToolCall) -> ToolResult:
        return ToolResult(
            content=self.content,
            outcome=self.outcome.with_identity(
                call_id=call.call_id,
                tool_name=call.name,
                transport_status=self.outcome.transport_status,
            ),
            follow_ups=self.follow_ups,
            artifacts=self.artifacts,
            call_id=call.call_id,
            externalizable=self.externalizable,
            deferred=self.deferred,
        )


class ToolError(Exception):
    """工具自己宣告的失败；pipeline 只做序列化与审计，不再推断。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        detail: Mapping[str, Any] | None = None,
        retryable: bool | None = None,
        retry_after: str | None = None,
        status_code: int | None = None,
        platform_sessions: Mapping[str, Any] | None = None,
        sent: bool = False,
        outcome_known: bool = True,
        diagnostic: Mapping[str, object] | None = None,
    ) -> None:
        self.diagnostic = diagnostic
        self.code = code
        self.message = message
        self.detail = dict(detail) if detail else None
        self.retryable = retryable
        self.retry_after = retry_after
        self.status_code = status_code
        self.sent = sent
        self.outcome_known = outcome_known
        self.platform_sessions = dict(platform_sessions) if platform_sessions else None
        super().__init__(message)

    def _host_owned(self) -> bool:
        return bool(
            self.diagnostic
            and self.diagnostic.get("action_owner") in {"ADMIN", "NONE"}
        )

    def content(self) -> str:
        error: dict[str, object] = {"code": self.code, "message": self.message}
        if self.detail:
            error["detail"] = self.detail
        retryable = False if self._host_owned() else self.retryable
        if retryable is not None and self.outcome_known:
            error["retryable"] = retryable
        if self.diagnostic:
            for key in ("cause", "next_step", "action_owner"):
                value = self.diagnostic.get(key)
                if isinstance(value, str) and value:
                    error[key] = value
        if not self.outcome_known:
            error["outcome_known"] = False
        payload: dict[str, object] = {"error": error}
        if self.platform_sessions:
            payload["platform_sessions"] = self.platform_sessions
        return json.dumps(payload, ensure_ascii=False)

    def outcome(self) -> ExecutionOutcome:
        summary = platform_sessions_summary(self.platform_sessions)
        evidence_text = "; ".join(part for part in (self.message, summary) if part)
        outcome = tool_exception_outcome(
            code=self.code,
            message=self.message,
            retryable=self.retryable,
            retry_after=self.retry_after,
            status_code=self.status_code,
            evidence_text=evidence_text,
            sent=self.sent,
            outcome_known=self.outcome_known,
        )

        if not self.diagnostic:
            return outcome
        outcome = replace(
            outcome, evidence=replace(outcome.evidence, diagnostic=self.diagnostic)
        )
        # A configured failure owned by the host (ADMIN/NONE) is closed at the tool
        # boundary: the model must not retry another path or explain the cause itself.
        if self.diagnostic.get("action_owner") in {"ADMIN", "NONE"}:
            outcome = replace(
                outcome,
                retryable=False,
                control=replace(
                    outcome.control,
                    retry_disposition=RetryDisposition.BLOCK,
                    agent_disposition=AgentDisposition.STOP,
                ),
            )
        return outcome

    def to_result(self) -> ToolResult:
        return ToolResult(content=self.content(), outcome=self.outcome())


@dataclass(frozen=True, slots=True)
class ToolExecutionResult:
    """pipeline 的最终返回：调用身份 + typed 结果 + transport 状态。"""

    call: ToolCall
    result: ToolResult
    status: str


def completed_from_result(
    call: ToolCall, result: ToolResult, status: str
) -> ToolCompleted:
    """宿主/恢复视图消费的完成事实；正文、产物 role 与 follow-up 引用一起冻结。"""
    return ToolCompleted(
        tool_call_id=call.call_id,
        tool_name=call.name,
        status=status,
        outcome=result.outcome,
        content=result.content,
        artifacts=tuple(
            ToolEventArtifact(
                artifact_id=artifact.artifact_id,
                role=artifact.role or (
                    ArtifactRole.IMAGE
                    if artifact.media_type.startswith("image/")
                    else ArtifactRole.RESULT
                ),
                media_type=artifact.media_type,
                filename=artifact.filename,
                checksum=artifact.checksum,
                size=artifact.size,
            )
            for artifact in result.artifacts
        ),
        follow_ups=tuple(
            follow_up
            for message in result.follow_ups
            if (follow_up := _follow_up_from_message(message)) is not None
        ),
    )


def _follow_up_from_message(message: object) -> ToolFollowUp | None:
    """把进程内 follow-up 消息压成事件引用；base64 图像字节绝不进入事件。"""
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return ToolFollowUp(kind="text", text=content)
    if not isinstance(content, tuple):
        return None
    texts = [part for part in content if isinstance(part, str)]
    images = [part for part in content if not isinstance(part, str)]
    if images:
        media_type = getattr(images[0], "media_type", None)
        artifact_id = getattr(images[0], "artifact_id", None)
        return ToolFollowUp(
            kind="image",
            artifact_id=artifact_id if isinstance(artifact_id, str) and artifact_id else None,
            media_type=media_type if isinstance(media_type, str) else None,
            text="\n".join(texts) or None,
        )
    return ToolFollowUp(kind="text", text="\n".join(texts) or None)


def completed_event(completed: ToolCompleted) -> ToolCompletedEvent:
    """Project a typed tool completion into the canonical/wire event shape."""
    return ToolCompletedEvent(
        tool_call_id=completed.tool_call_id,
        tool_name=completed.tool_name,
        status=completed.status,
        handler_entered=completed.handler_entered,
        attempt=completed.attempt,
        read_scope=completed.read_scope,
        outcome=tool_event_outcome(completed.outcome),
        content=completed.content,
        artifacts=[
            ContractToolEventArtifact(
                artifact_id=item.artifact_id,
                role=str(item.role),
                media_type=item.media_type,
                filename=item.filename,
                checksum=item.checksum,
                size=item.size,
            )
            for item in completed.artifacts
        ],
        follow_ups=[
            ToolEventFollowUp(
                kind=item.kind,
                artifact_id=item.artifact_id,
                media_type=item.media_type,
                text=item.text,
            )
            for item in completed.follow_ups
        ],
    )


def failure_result(call: ToolCall, error: ToolError, *, status: str = "FAILED") -> ToolExecutionResult:
    result = error.to_result().with_identity(call)
    return ToolExecutionResult(call=call, result=result, status=status)
