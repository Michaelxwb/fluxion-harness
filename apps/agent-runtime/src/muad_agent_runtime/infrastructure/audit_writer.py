"""tool/egress/model 三类审计写入 port 的 DB 实现（runtime schema 三张审计表）。"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from muad_logging import get_logger
from muad_logging.redaction import redact_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..application.egress_spool import EgressAuditSpool
from ..application.memory_observability import memory_audit_preview
from ..infrastructure.db import SessionFactoryProvider, get_session_factory
from ..infrastructure.models.runtime import (
    EgressAudit,
    ModelInvocationAudit,
    ToolCallAudit,
)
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


def _merge_review_diagnostic(value: dict[str, Any] | None) -> sa.ColumnElement[Any]:
    """批准重放覆盖 `PENDING_REVIEW` 占位行时，保留原行的审核诊断段。

    批准后的真实执行不再经过审核（`event.audit` 为空），直接覆盖会把
    `diagnostic_json.adjudication` 清空，事件轮廓只能退回"旧记录（全局档位）"。
    因此只替换控制事实，审核段仍取占位行的值。

    `value is None` 时不能 bind 为 JSONB：JSONB 绑定处理器会把 `None` 序列化成
    JSON 字符串 `"null"` 再 cast，落库是 JSONB 标量 `null` 而非 SQL NULL，与
    `jsonb_build_object(...)` 做 `||` 会拼成数组 `[null, {...}]`。故用
    `CAST(NULL AS JSONB)`，合并基准取空对象。
    """
    prior = ToolCallAudit.diagnostic_json.op("->")("adjudication")
    current: sa.ColumnElement[Any] = (
        sa.literal(value, type_=JSONB) if value is not None else sa.cast(sa.null(), JSONB)
    )
    base = sa.literal(value or {}, type_=JSONB)
    merged = base.op("||")(sa.func.jsonb_build_object("adjudication", prior))
    return sa.case((prior.is_(None), current), else_=merged)


class RuntimeAuditWriter:
    """注入执行链的审计 port；每个事件独立短事务，不携带凭据字段。"""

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
        egress_spool: EgressAuditSpool | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self._run_id = run_id
        self._task_id = task_id
        self._conversation_id = conversation_id
        self._user_id = user_id
        self._session_factory = session_factory or get_session_factory
        self._credential_canaries = credential_canaries
        self._egress_spool = egress_spool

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
    ) -> None:
        """写一条工具审计；同一 Run 内同一 `tool_call_id` 默认保留**首次**行（幂等重放）。

        模型在已产生正文后重试时可能重复自己（重发同一个工具调用，design §3.6）：审计层按
        `(run_id, tool_call_id)` 幂等——保留原行，重放不替换审计事实、不把唯一约束冲突升级成
        Run 失败。**唯一例外**：审核转人工挂起时落的 `PENDING_REVIEW` 占位行，会在批准重放真实
        执行后被覆盖为真实结果 + 审核裁决（design §438），以便"事件轮廓"显示最终态。
        """
        if tool_name == "remember":
            args_preview_json = memory_audit_preview(
                args_preview_json,
                args_hash=prepared_args_hash,
                status=status,
                canaries=self._credential_canaries,
            )
        inserted = await self._insert_tool_call(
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
        if inserted is None:
            record_outcome(TOOL_AUDIT_METRIC, "replay_skipped")
            logger.info(
                "tool_call_audit_replay_skipped",
                extra={"run_id": str(self._run_id), "tool_call_id": tool_call_id},
            )
            return
        record_outcome(TOOL_AUDIT_METRIC, "inserted")

    async def _insert_tool_call(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        tool_kind: str,
        prepared_args_hash: str,
        args_preview_json: dict[str, Any],
        status: str,
        start_time: datetime,
        end_time: datetime | None,
        latency_ms: int | None,
        error_code: str | None,
        artifact_id: uuid.UUID | None,
        business_status: str | None,
        execution_status: str | None,
        failure_layer: str | None,
        exit_code: int | None,
        output_truncated: bool | None,
        evidence_preview: str | None,
        retryable: bool | None,
        retry_disposition: str | None,
        agent_disposition: str | None,
        diagnostic_json: Mapping[str, Any] | None,
        adjudication_decision: str | None,
        adjudicator_ref: str | None,
        final_command_hash: str | None,
        risk_level: str | None,
    ) -> uuid.UUID | None:
        """幂等插入：命中原行（重放）返回 None，新行返回其 id。"""
        async with self._session_factory()() as session:
            inserted = await session.scalar(
                pg_insert(ToolCallAudit)
                .values(
                    tenant_id=self._tenant_id,
                    run_id=self._run_id,
                    task_id=self._task_id,
                    conversation_id=self._conversation_id,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    tool_kind=tool_kind,
                    prepared_args_hash=prepared_args_hash,
                    args_preview_json=redact_sensitive(args_preview_json),
                    status=status,
                    start_time=start_time,
                    end_time=end_time,
                    latency_ms=latency_ms,
                    error_code=error_code,
                    artifact_id=artifact_id,
                    business_status=business_status or "UNKNOWN",
                    execution_status=execution_status,
                    failure_layer=failure_layer,
                    exit_code=exit_code,
                    output_truncated=output_truncated,
                    # skill stdout 不默认可信：写入前必须脱敏（design §4.7）。
                    evidence_preview=redact_text(evidence_preview) if evidence_preview else None,
                    retryable=retryable,
                    retry_disposition=retry_disposition,
                    agent_disposition=agent_disposition,
                    diagnostic_json=bounded_diagnostic(diagnostic_json),
                    adjudication_decision=adjudication_decision,
                    adjudicator_ref=adjudicator_ref,
                    final_command_hash=final_command_hash,
                    risk_level=risk_level,
                )
                # 普通重复（模型重试同一调用）保持首次行不变（幂等）；唯一例外是"审核转人工"
                # 挂起时落的 PENDING_REVIEW 占位行——批准重放真实执行完成后需 UPDATE 它，让
                # 最终审计反映真实结果 + 审核裁决（design §438），而不是被 DO NOTHING 跳过、
                # 只剩"待审批"占位。故 set_ 仅在原行 status=PENDING_REVIEW 时生效。
                .on_conflict_do_update(
                    index_elements=["run_id", "tool_call_id"],
                    index_where=sa.text("run_id IS NOT NULL AND is_deleted = false"),
                    where=(ToolCallAudit.status == "PENDING_REVIEW"),
                    set_={
                        "status": status,
                        "start_time": start_time,
                        "end_time": end_time,
                        "latency_ms": latency_ms,
                        "error_code": error_code,
                        "artifact_id": artifact_id,
                        "business_status": business_status or "UNKNOWN",
                        "execution_status": execution_status,
                        "failure_layer": failure_layer,
                        "exit_code": exit_code,
                        "output_truncated": output_truncated,
                        "evidence_preview": (
                            redact_text(evidence_preview) if evidence_preview else None
                        ),
                        "retryable": retryable,
                        "retry_disposition": retry_disposition,
                        "agent_disposition": agent_disposition,
                        "diagnostic_json": _merge_review_diagnostic(
                            bounded_diagnostic(diagnostic_json)
                        ),
                        # 审核裁决列**不覆盖**：批准重放的这次真实执行不带审核元数据
                        # （approved 时 policy 跳过审核，event.audit 为空），若在此覆盖会把
                        # 占位行里的 review 裁决清空，导致"事件轮廓"看不到审核标签。保留原行
                        # 的 adjudication_decision/adjudicator_ref/final_command_hash（design §438）。
                    },
                )
                .returning(ToolCallAudit.id)
            )
            await session.commit()
        return inserted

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
    ) -> None:
        """Write one redacted egress phase; replay of the same attempt phase is ignored."""
        attempt_id = attempt_id or uuid.uuid4().hex
        try:
            async with self._session_factory()() as session:
                inserted = await session.scalar(
                    pg_insert(EgressAudit)
                    .values(
                        tenant_id=self._tenant_id,
                        run_id=self._run_id,
                        task_id=self._task_id,
                        user_id=self._user_id,
                        target_type=target_type,
                        target=target,
                        operation=operation,
                        method=method,
                        policy_decision=policy_decision,
                        status_code=status_code,
                        result_status=result_status,
                        latency_ms=latency_ms,
                        error_code=error_code,
                        attempt_id=attempt_id,
                        phase=phase,
                    )
                    .on_conflict_do_nothing(index_elements=["tenant_id", "attempt_id", "phase"])
                    .returning(EgressAudit.id)
                )
                await session.commit()
        except Exception:
            if self._egress_spool is None:
                raise
            event = {
                "tenant_id": self._tenant_id,
                "run_id": str(self._run_id),
                "task_id": str(self._task_id) if self._task_id else None,
                "user_id": str(self._user_id),
                "target_type": target_type,
                "target": target,
                "policy_decision": policy_decision,
                "operation": operation,
                "method": method,
                "status_code": status_code,
                "result_status": result_status,
                "latency_ms": latency_ms,
                "error_code": error_code,
                "attempt_id": attempt_id,
                "phase": phase,
            }
            if not self._egress_spool.append(event):
                logger.error("egress_audit_spool_overflow", extra={"tenant_id": self._tenant_id})
            return
        if inserted is None:
            logger.info("egress_audit_replay_skipped", extra={"attempt_id": attempt_id, "phase": phase})

    async def record_model_invocation(
        self,
        *,
        provider: str,
        model: str,
        attempt: int,
        retry_reason: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
        latency_ms: int | None,
        status: str,
        error_code: str | None = None,
        audit_id: uuid.UUID | None = None,
    ) -> None:
        async with self._session_factory()() as session:
            session.add(
                ModelInvocationAudit(
                    id=audit_id or uuid.uuid4(),
                    tenant_id=self._tenant_id,
                    run_id=self._run_id,
                    task_id=self._task_id,
                    provider=provider,
                    model=model,
                    attempt=attempt,
                    retry_reason=retry_reason,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    latency_ms=latency_ms,
                    status=status,
                    error_code=error_code,
                )
            )
            await session.commit()
