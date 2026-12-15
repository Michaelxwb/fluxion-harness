"""任务通道审核审计落库：把裁决写进 `runtime.tool_call_audit`（Task 归属，run_id 为空）。

与 Runtime 侧共用同一张表与口径（design §3.3.4）：

- 物化列只来自裁决：`adjudication_decision` / `adjudicator_ref` / `final_command_hash`
  + `diagnostic_json.adjudication`（自由文本已裁剪）；
- worker 不依赖 `muad_agent_runtime`，故用 raw INSERT，不用其 ORM；
- Task 行 `run_id` / `conversation_id` 为 NULL，满足 `ck_tool_call_audit_run_or_task`；
- 按 `(task_id, tool_call_id)` 幂等（`uq_tool_call_audit_task_tool_call`），重放 DO NOTHING；
- 写失败不阻断裁决：超时/异常只告警 + 指标（同 `DatabaseMcpAudit`），执行仍按裁决走。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from muad_agent_core.adjudication.audit import adjudication_columns, verify_command_hash
from muad_logging import get_logger
from muad_logging.redaction import redact_value
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .. import metrics

logger = get_logger(__name__)

#: 写失败不阻断裁决；超时有界，避免坏库拖住任务启动/工具调用。
TOOL_CALL_AUDIT_TIMEOUT_SEC = 5.0

_INSERT = sa.text(
    """
    INSERT INTO runtime.tool_call_audit (
        tenant_id, run_id, task_id, conversation_id,
        tool_call_id, tool_name, tool_kind,
        prepared_args_hash, args_preview_json,
        status, start_time, latency_ms, error_code, error_message,
        diagnostic_json,
        adjudication_decision, adjudicator_ref, final_command_hash, risk_level
    ) VALUES (
        :tenant_id, NULL, :task_id, NULL,
        :tool_call_id, :tool_name, :tool_kind,
        :prepared_args_hash, CAST(:args_preview AS jsonb),
        :status, now(), :latency_ms, :error_code, :error_message,
        CAST(:diagnostic AS jsonb),
        :adjudication_decision, :adjudicator_ref, :final_command_hash, :risk_level
    )
    ON CONFLICT (task_id, tool_call_id)
        WHERE task_id IS NOT NULL AND is_deleted = false
    DO NOTHING
    """
)


def _json_text(value: Any) -> str:
    """序列化为 JSON 文本并去掉 NUL（Postgres jsonb 不接受 `\\u0000`）。"""
    return json.dumps(value, ensure_ascii=False, default=str).replace("\x00", "")


class DatabaseToolCallAudit:
    """把任务工具调用的审核裁决写入 `runtime.tool_call_audit`（Task 归属）。"""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        tenant_id: UUID | str,
        task_id: UUID | str,
        timeout_seconds: float = TOOL_CALL_AUDIT_TIMEOUT_SEC,
    ) -> None:
        self._sessions = sessions
        self._tenant_id = tenant_id
        self._task_id = task_id
        self._timeout = timeout_seconds

    async def record(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        tool_kind: str,
        allowed: bool,
        audit: Mapping[str, Any] | None,
        decided_text: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        args_hash: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        latency_ms: int | None = None,
    ) -> None:
        """写入一行审核裁决；任何失败都只告警 + 指标，绝不抛出（不阻断裁决）。"""
        columns = adjudication_columns(audit)
        final_hash = columns.get("final_command_hash")
        diagnostic = _diagnostic_of(audit)
        if latency_ms is None:
            latency_ms = _latency_of(diagnostic)
        if final_hash and decided_text and not _hash_matches(final_hash, decided_text):
            # 审跑一致断言：记录 hash 与下发文本不符是缺陷信号，留高优痕迹且不落库。
            logger.error(
                "tool_call_audit_inconsistent task=%s call=%s recorded=%s",
                self._task_id,
                tool_call_id,
                final_hash,
            )
            metrics.record_outcome(metrics.TOOL_CALL_AUDIT_METRIC, "inconsistent")
            return
        params = {
            "tenant_id": self._tenant_id,
            "task_id": self._task_id,
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "tool_kind": tool_kind,
            "prepared_args_hash": args_hash or _fallback_args_hash(decided_text, arguments),
            "args_preview": _preview_json(arguments),
            "status": "OK" if allowed else "DENY",
            "latency_ms": latency_ms,
            "error_code": error_code,
            "error_message": error_message,
            "diagnostic": _json_text(diagnostic),
            "adjudication_decision": columns.get("adjudication_decision"),
            "adjudicator_ref": columns.get("adjudicator_ref"),
            "final_command_hash": final_hash,
            "risk_level": columns.get("risk_level"),
        }
        await self._write(params, tool_call_id)

    async def _write(self, params: Mapping[str, Any], tool_call_id: str) -> None:
        try:
            async with asyncio.timeout(self._timeout):
                async with self._sessions.begin() as session:
                    result = await session.execute(_INSERT, params)
                    inserted = getattr(result, "rowcount", 0) == 1
        except Exception:  # noqa: BLE001 - 审计是旁路，失败只告警 + 指标，不阻断裁决
            logger.warning(
                "tool_call_audit_write_failed",
                extra={"task_id": str(self._task_id), "tool_call_id": tool_call_id},
            )
            metrics.record_outcome(metrics.TOOL_CALL_AUDIT_METRIC, "failed")
            return
        # 命中唯一键即重放：已有一行，DO NOTHING，不算失败。
        metrics.record_outcome(
            metrics.TOOL_CALL_AUDIT_METRIC, "ok" if inserted else "conflict"
        )


def _diagnostic_of(audit: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not audit:
        return {}
    diagnostic = audit.get("diagnostic_json")
    return diagnostic if isinstance(diagnostic, Mapping) else {}


def _latency_of(diagnostic: Mapping[str, Any]) -> int | None:
    section = diagnostic.get("adjudication")
    if isinstance(section, Mapping):
        latency = section.get("latency_ms")
        if isinstance(latency, int):
            return latency
    return None


def _hash_matches(recorded: str, decided_text: str) -> bool:
    try:
        verify_command_hash(recorded, decided_text)
    except Exception:  # noqa: BLE001 - 不一致即断言失败，交由调用处留痕
        return False
    return True


def _preview_json(arguments: Mapping[str, Any] | None) -> str:
    """命令正文视图：脱敏 + 去 NUL；无人值守审核据此复核（design §3.2.3）。"""
    redacted = redact_value(dict(arguments or {}))
    return _json_text(redacted)


def _fallback_args_hash(
    decided_text: str | None, arguments: Mapping[str, Any] | None
) -> str:
    from muad_agent_core.tools.pipeline import compute_args_hash

    if decided_text:
        return compute_args_hash({"command": decided_text})
    return compute_args_hash(dict(arguments or {}))


__all__ = ["DatabaseToolCallAudit", "TOOL_CALL_AUDIT_TIMEOUT_SEC"]
