"""会话级执行轨迹聚合（TASK-004 / FX-01，对端 API-13）。

把同一会话的 `CanonicalEvent` / `ToolCallAudit` / `RunInterrupt` / `Artifact`
四类数据聚成一个四段式只读视图，各段内部按 `seq` / 时间升序。

安全口径（务必遵守）：
- **默认（审计权限）`include_internal=True`**：附带事件 `payload_json`、审计原始入参
  `args_preview_json` / `evidence_preview` / `error_message`、工件 `storage_key` / `metadata_json`。
  仅内部端点（持 `X-Internal-Service` 的可信调用方）可拿到。
- **对外（`include_internal=False`）**：不返回上述原始明细；`command_preview` /
  `output_preview` / 审核 `command_text` / 审核 `reason` / 中断提示与提案内的命令文本
  一律按掩码规则脱敏，审核字段（`adjudication` 等）仍然返回。
- `adjudication` 与 `final_command_hash` 始终返回，供无明文权限方对账。

本模块只做纯内存投影，DB 读取在 `WebchatHistoryService.get_trajectory` 中完成，
便于以构造数据做无库单测。
"""

from __future__ import annotations

import json
import re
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

__all__ = ["OUTLINE_EVENT_TYPES", "build_trajectory"]

#: 与审计轮廓一致的事件族：消息 / 工具 / 模型 / 提交操作。
#: RUN_STAGE、CONTEXT_*、MEMORY_*、COMPACTION_* 等内部流水事件不进入对外轨迹。
OUTLINE_EVENT_TYPES = frozenset(
    {
        "USER_MESSAGE",
        "ASSISTANT_MESSAGE",
        "ASSISTANT_TURN",
        "BACKGROUND_RESULT",
        "TOOL_CALL_STARTED",
        "TOOL_CALL",
        "SKILL_LOADED",
        "MODEL_CALL_STARTED",
        "MODEL_CALL_COMPLETED",
        "TOOL_SUBMISSION_PENDING",
        "TOOL_SUBMISSION_FAILED",
        "TOOL_TASK_ACCEPTED",
        "TOOL_RESULT_RECEIVED",
        "BACKGROUND_RESULT_LATE",
        "TASK_ACCEPTED",
    }
)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _event_outline(event: CanonicalEvent, *, include_internal: bool) -> dict[str, Any]:
    """事件轮廓；`include_internal` 时附带 payload_json 明细。"""
    view: dict[str, Any] = {
        "event_id": str(event.id),
        "seq": event.seq,
        "run_id": str(event.run_id) if event.run_id is not None else None,
        "event_type": event.event_type,
        "stream_type": event.stream_type,
        "artifact_id": str(event.artifact_id) if event.artifact_id is not None else None,
        "created_at": _iso(event.create_time),
    }
    if include_internal:
        view["payload"] = event.payload_json
    return view


#: 连接类/凭证类参数的掩码规则：命令预览与输出摘要都按这些规则脱敏后展示。
_MASK_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(mssb_[A-Za-z0-9_\-]{4,})"), "mssb_****"),
    (
        re.compile(
            r"(?i)((?:--?)(?:ticket|token|password|passwd|secret|key|authorization|admin-token)\s+)(\S+)"
        ),
        r"\1****",
    ),
    (re.compile(r"(?i)((?:--?)(?:user|username|admin-user|admin-username)\s+)(\S+)"), r"\1****"),
    (re.compile(r"(?i)((?:--?)(?:host|remote-path|path|file)\s+)(\S+)"), r"\1****"),
    (re.compile(r"([a-z][a-z0-9+.\-]*://)([^/\s:@]+):([^/\s@]+)@"), r"\1****:****@"),
)
#: 命令预览 / 输出摘要的长度上限。
_PREVIEW_LIMIT = 2048


def _mask_command(text: str) -> str:
    masked = text
    for pattern, replacement in _MASK_RULES:
        masked = pattern.sub(replacement, masked)
    return masked


def _mask_deep(value: Any) -> Any:
    """递归脱敏：字符串按掩码规则替换，容器逐元素处理（用于中断提案等嵌套结构）。"""
    if isinstance(value, str):
        return _mask_command(value)
    if isinstance(value, list):
        return [_mask_deep(item) for item in value]
    if isinstance(value, dict):
        return {key: _mask_deep(item) for key, item in value.items()}
    return value


def _clip_preview(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    return text if len(text) <= limit else text[:limit] + "…(truncated)"


def _command_from_args(args: dict[str, Any]) -> str | None:
    """从技能参数里取 `command_field` 指向的指令：优先 argv 的 `--command`，其次 input.command。"""
    argv = args.get("argv")
    if isinstance(argv, str):
        try:
            argv = json.loads(argv)
        except ValueError:
            argv = argv.split()
    if isinstance(argv, list):
        tokens = [str(item) for item in argv]
        for flag in ("--command", "--cmd", "-c"):
            if flag in tokens:
                index = tokens.index(flag)
                if index + 1 < len(tokens):
                    return tokens[index + 1]
        return " ".join(tokens) or None
    for key in ("command", "cmd"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value
    payload = args.get("input")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = None
    if isinstance(payload, dict):
        value = payload.get("command")
        if isinstance(value, str) and value.strip():
            return value
    return None


def _intent_from_reason(reason: str | None) -> str | None:
    """从规则原因里提取操作意图（形如“操作意图 READ-CONF-STATE”）。"""
    if not reason:
        return None
    matched = re.search(r"操作意图\s*[:：]?\s*([A-Z][A-Z0-9_\-]{2,})", reason)
    return matched.group(1) if matched else None


def _adjudication_view(audit: ToolCallAudit) -> dict[str, Any] | None:
    """审核诊断：与 Console 事件详情的 EventAdjudication 同构；没有审核记录时返回 None。"""
    diagnostic = audit.diagnostic_json if isinstance(audit.diagnostic_json, dict) else {}
    inner = diagnostic.get("adjudication")
    adjudication = inner if isinstance(inner, dict) else {}
    decision = audit.adjudication_decision or adjudication.get("decision")
    if not decision:
        return None
    return {
        "decision": decision,
        "source": adjudication.get("source"),
        "reason": adjudication.get("reason"),
        "latency_ms": adjudication.get("latency_ms"),
        "mode": adjudication.get("mode"),
        "domain": adjudication.get("domain"),
        "domain_mode": adjudication.get("domain_mode"),
        "global_mode": adjudication.get("global_mode"),
        "on_unavailable": adjudication.get("on_unavailable"),
        "adjudicator_ref": audit.adjudicator_ref
        or adjudication.get("adjudicator_ref")
        or adjudication.get("adjudicator"),
        "final_command_hash": audit.final_command_hash,
        "command_text": adjudication.get("command_text"),
    }


def _tool_audit_view(audit: ToolCallAudit, *, include_internal: bool) -> dict[str, Any]:
    """工具审计投影：`adjudication` 与安全预览始终返回；参数/证据/错误明细随 `include_internal`。"""
    adjudication = _adjudication_view(audit)
    if adjudication is not None and not include_internal:
        # 无审计权限：审核命令原文与原因里的连接类参数一并脱敏（规则原因常复述命令）。
        adjudication = dict(adjudication)
        for key in ("command_text", "reason"):
            value = adjudication.get(key)
            if isinstance(value, str):
                adjudication[key] = _mask_command(value)
    raw_args = audit.args_preview_json if isinstance(audit.args_preview_json, dict) else {}
    command = (adjudication.get("command_text") if adjudication else None) or _command_from_args(raw_args)
    skill_key = raw_args.get("skill_key") if isinstance(raw_args.get("skill_key"), str) else None
    evidence = audit.evidence_preview
    view: dict[str, Any] = {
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
        "adjudication": adjudication,
        "command_preview": _clip_preview(_mask_command(command)) if command else None,
        "intent": _intent_from_reason(adjudication.get("reason") if adjudication else None),
        "adjudication_reason": adjudication.get("reason") if adjudication else None,
        "adjudicator_ref": adjudication.get("adjudicator_ref") if adjudication else audit.adjudicator_ref,
        "final_command_hash": audit.final_command_hash,
        "skill_key": skill_key,
        "skill_name": skill_key,
        "output_preview": _clip_preview(_mask_command(evidence)) if evidence else None,
        "error_code": audit.error_code,
        "artifact_id": str(audit.artifact_id) if audit.artifact_id is not None else None,
        "start_time": _iso(audit.start_time),
        "end_time": _iso(audit.end_time),
        "created_at": _iso(audit.create_time),
    }
    if include_internal:
        view["args_preview"] = audit.args_preview_json
        view["evidence_preview"] = audit.evidence_preview
        view["error_message"] = audit.error_message
    return view


def _interrupt_view(interrupt: RunInterrupt, *, include_internal: bool) -> dict[str, Any]:
    """中断提案；`include_internal=False` 时对提示语与提案内的命令原文做脱敏。"""
    prompt_text = interrupt.prompt_text
    proposal = interrupt.proposal_json
    if not include_internal:
        prompt_text = _mask_command(prompt_text) if isinstance(prompt_text, str) else prompt_text
        proposal = _mask_deep(proposal)
    return {
        "interrupt_id": str(interrupt.id),
        "run_id": str(interrupt.run_id),
        "interrupt_type": interrupt.interrupt_type,
        "status": interrupt.status,
        "prompt_text": prompt_text,
        "proposal": proposal,
        "resolved_at": _iso(interrupt.resolved_at),
        "expires_at": _iso(interrupt.expires_at),
        "created_at": _iso(interrupt.create_time),
    }


def _artifact_view(artifact: Artifact, *, include_internal: bool) -> dict[str, Any]:
    """工件元信息；`include_internal` 时附带 storage_key / metadata。`checksum` 供下载校验。"""
    view: dict[str, Any] = {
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
    if include_internal:
        view["storage_key"] = artifact.storage_key
        view["metadata"] = artifact.metadata_json
    return view


def build_trajectory(
    *,
    conversation_id: uuid.UUID,
    last_seq: int,
    through_seq: int,
    events: Sequence[CanonicalEvent],
    tool_audits: Sequence[ToolCallAudit],
    interrupts: Sequence[RunInterrupt],
    artifacts: Sequence[Artifact],
    include_internal: bool = True,
) -> dict[str, Any]:
    """把四类行按 seq / 时间升序投影成四段式轨迹视图（JSON 安全）。

    事件只保留审计轮廓族（见 `OUTLINE_EVENT_TYPES`），内部流水事件被丢弃；
    `run_ids` 按首次出现顺序汇总本页涉及的执行 id。`adjudication` 始终返回；
    `include_internal=False` 时省略 payload / 参数 / 证据 / 存储键等明细，并对命令文本、
    审核原因、中断提示做脱敏（`_MASK_RULES`），审核字段本身不随明细关闭。
    """
    ordered_events = sorted(
        (event for event in events if event.event_type in OUTLINE_EVENT_TYPES),
        key=lambda e: (e.seq, str(e.id)),
    )
    ordered_audits = sorted(
        tool_audits, key=lambda a: (a.start_time, str(a.id))
    )
    ordered_interrupts = sorted(
        interrupts, key=lambda i: (i.create_time, str(i.id))
    )
    ordered_artifacts = sorted(
        artifacts, key=lambda a: (a.create_time, str(a.id))
    )

    run_ids: list[str] = []
    seen_runs: set[str] = set()
    for run_id in [
        *(event.run_id for event in ordered_events),
        *(audit.run_id for audit in ordered_audits),
        *(interrupt.run_id for interrupt in ordered_interrupts),
        *(artifact.run_id for artifact in ordered_artifacts),
    ]:
        if run_id is None:
            continue
        text = str(run_id)
        if text not in seen_runs:
            seen_runs.add(text)
            run_ids.append(text)

    return {
        "conversation_id": str(conversation_id),
        "last_seq": last_seq,
        "through_seq": through_seq,
        "run_ids": run_ids,
        "events": [_event_outline(event, include_internal=include_internal) for event in ordered_events],
        "tool_audits": [
            _tool_audit_view(audit, include_internal=include_internal) for audit in ordered_audits
        ],
        "interrupts": [
            _interrupt_view(interrupt, include_internal=include_internal)
            for interrupt in ordered_interrupts
        ],
        "artifacts": [
            _artifact_view(artifact, include_internal=include_internal)
            for artifact in ordered_artifacts
        ],
    }
