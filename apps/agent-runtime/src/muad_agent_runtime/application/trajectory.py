"""会话级执行轨迹聚合（TASK-004 / FX-01，对端 API-13）。

把同一会话的 `CanonicalEvent` / `ToolCallAudit` / `RunInterrupt` / `Artifact`
四类数据聚成一个四段式只读视图，各段内部按 `seq` / 时间升序。

安全口径（务必遵守）：
- **工具事件（ToolCallAudit）走白名单投影**：只暴露 `tool_name` 等非敏感字段，
  `args_preview_json` / `prepared_args_hash` / `final_command_hash` / `diagnostic_json`
  / `evidence_preview` / `error_message` 等 argv 掩码与内部诊断一律不出现。
- **事件（CanonicalEvent）只暴露事件轮廓元信息**，不暴露 `payload_json`（可能含
  工具入参、系统提示、推理内容等正文）。
- **工件（Artifact）不暴露 `storage_key` / `metadata_json`** 等存储与内部元数据。

本模块只做纯内存投影，DB 读取在 `WebchatHistoryService.get_trajectory` 中完成，
便于以构造数据做无库单测。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from ..infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    RunInterrupt,
    ToolCallAudit,
)

__all__ = ["build_trajectory"]


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _event_outline(event: CanonicalEvent) -> dict[str, Any]:
    """事件轮廓：仅元信息，**绝不包含 payload_json**。"""
    return {
        "event_id": str(event.id),
        "seq": event.seq,
        "run_id": str(event.run_id) if event.run_id is not None else None,
        "event_type": event.event_type,
        "stream_type": event.stream_type,
        "artifact_id": str(event.artifact_id) if event.artifact_id is not None else None,
        "created_at": _iso(event.create_time),
    }


def _tool_audit_view(audit: ToolCallAudit) -> dict[str, Any]:
    """工具审计白名单投影：**不读取 args_preview_json** 及其它内部敏感列。"""
    return {
        "audit_id": str(audit.id),
        "run_id": str(audit.run_id),
        "tool_call_id": audit.tool_call_id,
        "tool_name": audit.tool_name,
        "tool_kind": audit.tool_kind,
        "status": audit.status,
        "execution_status": audit.execution_status,
        "business_status": audit.business_status,
        "failure_layer": audit.failure_layer,
        "latency_ms": audit.latency_ms,
        "exit_code": audit.exit_code,
        "risk_level": audit.risk_level,
        "adjudication_decision": audit.adjudication_decision,
        "error_code": audit.error_code,
        "artifact_id": str(audit.artifact_id) if audit.artifact_id is not None else None,
        "start_time": _iso(audit.start_time),
        "end_time": _iso(audit.end_time),
        "created_at": _iso(audit.create_time),
    }


def _interrupt_view(interrupt: RunInterrupt) -> dict[str, Any]:
    return {
        "interrupt_id": str(interrupt.id),
        "run_id": str(interrupt.run_id),
        "interrupt_type": interrupt.interrupt_type,
        "status": interrupt.status,
        "prompt_text": interrupt.prompt_text,
        "proposal": interrupt.proposal_json,
        "resolved_at": _iso(interrupt.resolved_at),
        "expires_at": _iso(interrupt.expires_at),
        "created_at": _iso(interrupt.create_time),
    }


def _artifact_view(artifact: Artifact) -> dict[str, Any]:
    """工件元信息：**不暴露 storage_key / metadata_json**，`checksum` 供下载校验。"""
    return {
        "artifact_id": str(artifact.id),
        "run_id": str(artifact.run_id) if artifact.run_id is not None else None,
        "artifact_type": artifact.artifact_type,
        "media_type": artifact.media_type,
        "size": artifact.size,
        "checksum": artifact.checksum,
        "preview": artifact.preview_text,
        "logical_file_id": str(artifact.logical_file_id),
        "version": artifact.version,
        "created_at": _iso(artifact.create_time),
    }


def build_trajectory(
    *,
    conversation_id: uuid.UUID,
    last_seq: int,
    through_seq: int,
    events: Sequence[CanonicalEvent],
    tool_audits: Sequence[ToolCallAudit],
    interrupts: Sequence[RunInterrupt],
    artifacts: Sequence[Artifact],
) -> dict[str, Any]:
    """把四类行按 seq / 时间升序投影成四段式轨迹视图（JSON 安全）。"""
    ordered_events = sorted(events, key=lambda e: (e.seq, str(e.id)))
    ordered_audits = sorted(
        tool_audits, key=lambda a: (a.start_time, str(a.id))
    )
    ordered_interrupts = sorted(
        interrupts, key=lambda i: (i.create_time, str(i.id))
    )
    ordered_artifacts = sorted(
        artifacts, key=lambda a: (a.create_time, str(a.id))
    )

    return {
        "conversation_id": str(conversation_id),
        "last_seq": last_seq,
        "through_seq": through_seq,
        "events": [_event_outline(event) for event in ordered_events],
        "tool_audits": [_tool_audit_view(audit) for audit in ordered_audits],
        "interrupts": [_interrupt_view(interrupt) for interrupt in ordered_interrupts],
        "artifacts": [_artifact_view(artifact) for artifact in ordered_artifacts],
    }
