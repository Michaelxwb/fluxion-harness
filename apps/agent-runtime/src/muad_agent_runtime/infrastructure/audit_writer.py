"""tool/egress/model 三类审计写入 port 的 DB 实现（runtime schema 三张审计表）。

TASK-011：工具回合批量写入；有调用方事务时复用同一 session/保存点批写；独立模型/egress
审计走进程级按表 AuditBatcher，caller await commit；移除 EgressAuditSpool 补偿链。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from muad_logging import get_logger
from muad_logging.redaction import redact_text
from sqlalchemy.ext.asyncio import AsyncSession

from ..application.audit_batcher import (
    AuditBatcher,
    AuditEntry,
    AuditWriteError,
    AuditWriteOutcome,
    get_process_audit_batcher,
    shutdown_process_audit_batchers,
    write_audit_entries_in_session,
)
from ..application.memory_observability import memory_audit_preview
from ..infrastructure.db import SessionFactoryProvider, get_session_factory
from ..metrics import TOOL_AUDIT_METRIC, record_outcome

logger = get_logger(__name__)

SENSITIVE_KEY_MARKERS = (
    "password",
    "secret",
    "token",
    "api_key",
    "credential",
    "authorization",
    "cookie",
    # CHAT 两枚独立 Cookie 的**名字**（TASK-041）：`Cookie: muad_chat_session=…; muad_chat_csrf=…`
    # 的 `cookie` 前缀键只吃掉第一对，第二对必须按名字丢键（2026-10-18 TASK-045 canary 反查）。
    "muad_chat_session",
    "muad_chat_csrf",
)


def redact_sensitive(value: Any) -> Any:
    """按已知敏感 key 递归遮蔽（设计 §3.5「写前递归脱敏」；RULE-04/RULE-08）。

    作为审计写入的边界责任：任何调用方传入的 payload 落库前都会先过这里，
    避免密钥/令牌以明文进入 `runtime.*_audit`。
    """
    if isinstance(value, dict):
        return {
            str(key): ("<redacted>" if _is_sensitive_key(str(key)) else redact_sensitive(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_sensitive(item) for item in value]
    return value


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in SENSITIVE_KEY_MARKERS)


#: Emergency guard only; the executor already projects the public diagnostic.
MAX_DIAGNOSTIC_BYTES = 4096


def bounded_diagnostic(value: object) -> dict[str, Any] | None:
    """Redact nested values and keep the stored diagnostic bounded."""
    if not isinstance(value, Mapping):
        return None
    redacted: object = redact_sensitive(dict(value))
    encoded = json.dumps(redacted, ensure_ascii=False, sort_keys=True, default=str)
    if len(encoded.encode("utf-8")) > MAX_DIAGNOSTIC_BYTES:
        return {"truncated": True}
    return redacted if isinstance(redacted, dict) else None


@dataclass(frozen=True, slots=True)
class ToolCallAuditEntry:
    tool_call_id: str
    tool_name: str
    tool_kind: str
    prepared_args_hash: str
    args_preview_json: dict[str, Any]
    status: str
    start_time: datetime
    end_time: datetime | None = None
    latency_ms: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    artifact_id: uuid.UUID | None = None
    business_status: str | None = None
    execution_status: str | None = None
    failure_layer: str | None = None
    exit_code: int | None = None
    output_truncated: bool | None = None
    evidence_preview: str | None = None
    retryable: bool | None = None
    retry_disposition: str | None = None
    agent_disposition: str | None = None
    diagnostic_json: Mapping[str, Any] | None = None
    adjudication_decision: str | None = None
    adjudicator_ref: str | None = None
    final_command_hash: str | None = None
    risk_level: str | None = None
    audit_id: uuid.UUID | None = None


class RuntimeAuditWriter:
    """注入执行链的审计 port；不携带凭据字段，session-aware 路径不嵌套事务。"""

    def __init__(
        self,
        *,
        tenant_id: str,
        run_id: uuid.UUID,
        task_id: uuid.UUID | None,
        conversation_id: uuid.UUID,
        user_id: uuid.UUID,
        session_factory: SessionFactoryProvider | None = None,
        credential_canaries: tuple[str, ...] = (),
    ) -> None:
        self._tenant_id = tenant_id
        self._run_id = run_id
        self._task_id = task_id
        self._conversation_id = conversation_id
        self._user_id = user_id
        self._session_factory = session_factory or get_session_factory
        self._credential_canaries = credential_canaries

    async def record_tool_call(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        tool_kind: str,
        prepared_args_hash: str,
        args_preview_json: dict[str, Any],
        status: str,
        start_time: datetime,
        end_time: datetime | None = None,
        latency_ms: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        artifact_id: uuid.UUID | None = None,
        business_status: str | None = None,
        execution_status: str | None = None,
        failure_layer: str | None = None,
        exit_code: int | None = None,
        output_truncated: bool | None = None,
        evidence_preview: str | None = None,
        retryable: bool | None = None,
        retry_disposition: str | None = None,
        agent_disposition: str | None = None,
        diagnostic_json: Mapping[str, Any] | None = None,
        adjudication_decision: str | None = None,
        adjudicator_ref: str | None = None,
        final_command_hash: str | None = None,
        risk_level: str | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """写一条工具审计；同一 Run 内同一 `tool_call_id` 幂等保留首次行。

        唯一例外：审核转人工挂起时落的 `PENDING_REVIEW` 占位行，会在批准重放真实执行后被覆盖为
        真实结果 + 保留原审核裁决（design §438），以便"事件轮廓"显示最终态。
        """
        entry = ToolCallAuditEntry(
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            tool_kind=tool_kind,
            prepared_args_hash=prepared_args_hash,
            args_preview_json=args_preview_json,
            status=status,
            start_time=start_time,
            end_time=end_time,
            latency_ms=latency_ms,
            error_code=error_code,
            error_message=error_message,
            artifact_id=artifact_id,
            business_status=business_status,
            execution_status=execution_status,
            failure_layer=failure_layer,
            exit_code=exit_code,
            output_truncated=output_truncated,
            evidence_preview=evidence_preview,
            retryable=retryable,
            retry_disposition=retry_disposition,
            agent_disposition=agent_disposition,
            diagnostic_json=diagnostic_json,
            adjudication_decision=adjudication_decision,
            adjudicator_ref=adjudicator_ref,
            final_command_hash=final_command_hash,
            risk_level=risk_level,
        )
        outcomes = await self.record_tool_calls([entry], session=session)
        if outcomes and outcomes[0].error is not None:
            error = outcomes[0].error
            # 仅保留异常类名会丢掉 SQL 层根因（缺列/约束不匹配等），排查时无从定位。
            raise AuditWriteError(
                "tool_call_audit", outcomes[0].entry_id, f"{type(error).__name__}: {error}"[:500]
            )

    async def record_tool_calls(
        self,
        entries: Sequence[ToolCallAuditEntry],
        *,
        session: AsyncSession | None = None,
    ) -> list[AuditWriteOutcome]:
        """工具回合批写：一个事务（或调用方 session）内多行 INSERT + 冲突幂等。"""
        if not entries:
            return []
        audit_entries = [self._tool_entry(entry) for entry in entries]
        if session is not None:
            outcomes = await write_audit_entries_in_session(session, audit_entries)
        else:
            outcomes = await self._write_independent(audit_entries)
        self._record_tool_outcomes(outcomes)
        return outcomes

    def _tool_entry(self, entry: ToolCallAuditEntry) -> AuditEntry:
        entry_id = entry.audit_id or uuid.uuid4()
        args_preview = entry.args_preview_json
        if entry.tool_name == "remember":
            args_preview = memory_audit_preview(
                args_preview,
                args_hash=entry.prepared_args_hash,
                status=entry.status,
                canaries=self._credential_canaries,
            )
        values = {
            "id": entry_id,
            "tenant_id": self._tenant_id,
            "run_id": self._run_id,
            "task_id": self._task_id,
            "conversation_id": self._conversation_id,
            "tool_call_id": entry.tool_call_id,
            "tool_name": entry.tool_name,
            "tool_kind": entry.tool_kind,
            "prepared_args_hash": entry.prepared_args_hash,
            "args_preview_json": redact_sensitive(args_preview),
            "status": entry.status,
            "start_time": entry.start_time,
            "end_time": entry.end_time,
            "latency_ms": entry.latency_ms,
            "error_code": entry.error_code,
            "error_message": redact_text(entry.error_message) if entry.error_message else None,
            "artifact_id": entry.artifact_id,
            "business_status": entry.business_status or "UNKNOWN",
            "execution_status": entry.execution_status,
            "failure_layer": entry.failure_layer,
            "exit_code": entry.exit_code,
            "output_truncated": entry.output_truncated,
            "evidence_preview": redact_text(entry.evidence_preview) if entry.evidence_preview else None,
            "retryable": entry.retryable,
            "retry_disposition": entry.retry_disposition,
            "agent_disposition": entry.agent_disposition,
            "diagnostic_json": bounded_diagnostic(entry.diagnostic_json),
            "adjudication_decision": entry.adjudication_decision,
            "adjudicator_ref": entry.adjudicator_ref,
            "final_command_hash": entry.final_command_hash,
            "risk_level": entry.risk_level,
        }
        return AuditEntry(
            table="tool_call_audit",
            entry_id=entry_id,
            values=values,
            conflict_elements=("run_id", "tool_call_id"),
            conflict_where="run_id IS NOT NULL AND is_deleted = false",
            # 普通重放保持首次行（DO NOTHING）；唯一例外是审核转人工挂起时落的
            # `PENDING_REVIEW` 占位行——批准重放真实执行完成后用本次结果覆盖它，让
            # "事件轮廓"显示最终态（design §438）。审核裁决列不覆盖：批准重放不带审核
            # 元数据，覆盖会清空占位行的审核标签；diagnostic_json 仅替换控制段，其
            # `adjudication` 子键保留占位行的值。
            update_columns=(
                "status",
                "start_time",
                "end_time",
                "latency_ms",
                "error_code",
                "artifact_id",
                "business_status",
                "execution_status",
                "failure_layer",
                "exit_code",
                "output_truncated",
                "evidence_preview",
                "retryable",
                "retry_disposition",
                "agent_disposition",
                "diagnostic_json",
            ),
            # ON CONFLICT DO UPDATE 的 WHERE 与 SET 同作用域：裸列名会与 excluded 歧义。
            update_where="tool_call_audit.status = 'PENDING_REVIEW'",
            preserve_json_keys=(("diagnostic_json", "adjudication"),),
        )

    async def _write_independent(self, entries: Sequence[AuditEntry]) -> list[AuditWriteOutcome]:
        async with self._session_factory()() as session:
            async with session.begin():
                return await write_audit_entries_in_session(session, entries)

    def _record_tool_outcomes(self, outcomes: Sequence[AuditWriteOutcome]) -> None:
        for outcome in outcomes:
            if outcome.inserted:
                record_outcome(TOOL_AUDIT_METRIC, "inserted")
            elif outcome.error is None:
                record_outcome(TOOL_AUDIT_METRIC, "replay_skipped")
                logger.info("tool_call_audit_replay_skipped", extra={"run_id": str(self._run_id)})
            else:
                logger.warning(
                    "tool_call_audit_write_failed",
                    extra={"run_id": str(self._run_id), "error_type": type(outcome.error).__name__},
                )

    async def record_egress(
        self,
        *,
        target_type: str,
        target: str,
        policy_decision: str,
        operation: str = "",
        method: str | None = None,
        status_code: int | None = None,
        result_status: str = "OK",
        latency_ms: int | None = None,
        error_code: str | None = None,
        attempt_id: str | None = None,
        phase: str = "completed",
        session: AsyncSession | None = None,
    ) -> None:
        """写一条已脱敏 egress 阶段；同 attempt/phase 幂等；DB 失败显式上抛，无补偿 spool。"""
        attempt = attempt_id or uuid.uuid4().hex
        entry_id = uuid.uuid4()
        entry = AuditEntry(
            table="egress_audit",
            entry_id=entry_id,
            values={
                "id": entry_id,
                "tenant_id": self._tenant_id,
                "run_id": self._run_id,
                "task_id": self._task_id,
                "user_id": self._user_id,
                "target_type": target_type,
                "target": target,
                "operation": operation,
                "method": method,
                "policy_decision": policy_decision,
                "status_code": status_code,
                "result_status": result_status,
                "latency_ms": latency_ms,
                "error_code": error_code,
                "attempt_id": attempt,
                "phase": phase,
            },
            conflict_elements=("tenant_id", "attempt_id", "phase"),
        )
        if session is not None:
            outcomes = await write_audit_entries_in_session(session, [entry])
            outcome = outcomes[0]
        else:
            batcher = get_process_audit_batcher(self._session_factory, "egress_audit")
            outcome = await batcher.submit(entry)
        if outcome.error is not None:
            raise AuditWriteError("egress_audit", entry_id, type(outcome.error).__name__)
        if not outcome.inserted:
            logger.info(
                "egress_audit_replay_skipped",
                extra={"attempt_id": attempt, "phase": phase},
            )

    async def record_model_invocation(
        self,
        *,
        provider: str,
        model: str,
        attempt: int,
        retry_reason: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
        cached_tokens: int | None = None,
        dispatched: bool | None = None,
        latency_ms: int | None,
        status: str,
        error_code: str | None = None,
        audit_id: uuid.UUID | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        entry_id = audit_id or uuid.uuid4()
        entry = AuditEntry(
            table="model_invocation_audit",
            entry_id=entry_id,
            values={
                "id": entry_id,
                "tenant_id": self._tenant_id,
                "run_id": self._run_id,
                "task_id": self._task_id,
                "provider": provider,
                "model": model,
                "attempt": attempt,
                "retry_reason": retry_reason,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cached_tokens": cached_tokens,
                "dispatched": dispatched,
                "latency_ms": latency_ms,
                "status": status,
                "error_code": error_code,
            },
            conflict_elements=("id",),
        )
        if session is not None:
            outcome = (await write_audit_entries_in_session(session, [entry]))[0]
        else:
            batcher: AuditBatcher = get_process_audit_batcher(
                self._session_factory, "model_invocation_audit"
            )
            outcome = await batcher.submit(entry)
        if outcome.error is not None:
            raise AuditWriteError("model_invocation_audit", entry_id, type(outcome.error).__name__)
        if not outcome.inserted:
            logger.info("model_invocation_audit_replay_skipped", extra={"audit_id": str(entry_id)})

    async def aclose(self) -> None:
        await shutdown_process_audit_batchers(self._session_factory)


__all__ = [
    "MAX_DIAGNOSTIC_BYTES",
    "SENSITIVE_KEY_MARKERS",
    "RuntimeAuditWriter",
    "ToolCallAuditEntry",
    "bounded_diagnostic",
    "redact_sensitive",
]
