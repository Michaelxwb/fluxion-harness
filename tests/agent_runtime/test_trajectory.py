"""TASK-004 / FX-01 会话轨迹聚合端点（纯内存，不建库、不连 Postgres）。

覆盖：
- 四类数据（events/tool_audits/interrupts/artifacts）在聚合结果里都存在，且各自按 seq/时间升序；
- 响应序列化后**不含** `args_preview_json`（argv 掩码，关键安全断言），也不含其它内部敏感字段；
- 空会话返回空集合而非报错。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest
from muad_contracts.webchat import WebchatTrajectory

from muad_agent_runtime.application.trajectory import build_trajectory
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    RunInterrupt,
    ToolCallAudit,
)

pytestmark = pytest.mark.unit

TENANT = "tenant-a"
CONVERSATION = uuid.uuid4()
RUN = uuid.uuid4()

#: 这些字段一律不得出现在轨迹响应里（argv/命令/内部诊断都不外泄）。
FORBIDDEN_KEYS = (
    "args_preview_json",
    "prepared_args_hash",
    "final_command_hash",
    "adjudicator_ref",
    "diagnostic_json",
    "evidence_preview",
    "error_message",
    "storage_key",
    "metadata_json",
)
#: 埋在 args_preview_json 里的 argv 掩码原文，绝不能出现在序列化结果中。
ARGV_SECRET = "ssh root@10.0.0.9 -p 22"


def _ts(minute: int) -> datetime:
    return datetime(2026, 1, 1, 0, minute, 0, tzinfo=UTC)


def _event(seq: int, *, event_type: str = "TOOL_CALL", stream_type: str | None = "tool.started") -> CanonicalEvent:
    return CanonicalEvent(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        run_id=RUN,
        seq=seq,
        event_type=event_type,
        stream_type=stream_type,
        # 事件 payload 故意塞进 argv 掩码：投影必须整体丢弃 payload，故不会外泄。
        payload_json={"args_preview_json": {"argv": ARGV_SECRET}, "tool_name": "run_shell"},
        artifact_id=None,
        create_time=_ts(seq),
    )


def _audit(minute: int, *, tool_name: str = "run_shell") -> ToolCallAudit:
    return ToolCallAudit(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        run_id=RUN,
        tool_call_id=f"call-{minute}",
        tool_name=tool_name,
        tool_kind="TOOL",
        prepared_args_hash="deadbeef",
        args_preview_json={"argv": ARGV_SECRET},
        status="SUCCEEDED",
        start_time=_ts(minute),
        end_time=_ts(minute),
        latency_ms=900,
        exit_code=0,
        risk_level="normal",
        adjudication_decision="ALLOW",
        execution_status="SUCCEEDED",
        business_status="SUCCEEDED",
        failure_layer=None,
        error_code=None,
        error_message="secret stderr",
        evidence_preview="secret evidence",
        diagnostic_json={"detail": "secret"},
        adjudicator_ref="backend:1@v1",
        final_command_hash="cafebabe",
        artifact_id=None,
        create_time=_ts(minute),
    )


def _interrupt(minute: int) -> RunInterrupt:
    return RunInterrupt(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        run_id=RUN,
        interrupt_type="EXTERNAL_COMMAND_CONFIRMATION",
        prompt_text="确认执行该命令？",
        options_json=[{"value": "approve"}],
        status="WAITING",
        resolution_json=None,
        proposal_json={"command": "iptables -L", "reason": "排查防火墙"},
        resolved_at=None,
        expires_at=None,
        create_time=_ts(minute),
    )


def _artifact(minute: int, *, artifact_type: str = "OUTPUT") -> Artifact:
    return Artifact(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        run_id=RUN,
        task_id=None,
        artifact_type=artifact_type,
        logical_file_id=uuid.uuid4(),
        version=1,
        storage_key="secret/storage/key",
        media_type="text/plain",
        size=123,
        checksum="sha256:" + "0" * 64,
        preview_text="preview",
        metadata_json={"relative_path": "out.txt", "secret": "hidden"},
        create_time=_ts(minute),
    )


def _build(**overrides):
    data = {
        "conversation_id": CONVERSATION,
        "last_seq": 5,
        "through_seq": 5,
        "events": [],
        "tool_audits": [],
        "interrupts": [],
        "artifacts": [],
    }
    data.update(overrides)
    return build_trajectory(**data)


def test_trajectory_aggregates_four_sections_in_order() -> None:
    result = _build(
        # 故意打乱输入顺序，验证投影按 seq / 时间升序重排。
        events=[_event(5), _event(2)],
        tool_audits=[_audit(3), _audit(1)],
        interrupts=[_interrupt(4)],
        artifacts=[_artifact(6), _artifact(2)],
    )

    assert set(("events", "tool_audits", "interrupts", "artifacts")).issubset(result)
    assert result["conversation_id"] == str(CONVERSATION)
    assert result["last_seq"] == 5
    assert result["through_seq"] == 5

    # events 按 seq 升序
    assert [item["seq"] for item in result["events"]] == [2, 5]
    assert all(item["event_type"] == "TOOL_CALL" for item in result["events"])
    # tool_audits 按 start_time 升序
    assert [item["tool_call_id"] for item in result["tool_audits"]] == ["call-1", "call-3"]
    # interrupts 按 create_time 升序（此处仅一条，字段齐备）
    assert len(result["interrupts"]) == 1
    assert result["interrupts"][0]["interrupt_type"] == "EXTERNAL_COMMAND_CONFIRMATION"
    # artifacts 按 create_time 升序
    assert [item["preview"] for item in result["artifacts"]] == ["preview", "preview"]
    versions = [item["version"] for item in result["artifacts"]]
    assert versions == [1, 1]


def test_trajectory_strips_args_preview_json() -> None:
    result = _build(
        events=[_event(1)],
        tool_audits=[_audit(2)],
        interrupts=[_interrupt(3)],
        artifacts=[_artifact(4)],
    )

    # 工具事件仅保留 tool_name 等非敏感字段
    assert result["tool_audits"][0]["tool_name"] == "run_shell"

    serialized = json.dumps(result, ensure_ascii=False)
    # 关键安全断言：argv 掩码与一切内部敏感字段都不得出现在响应里。
    for forbidden in FORBIDDEN_KEYS:
        assert forbidden not in serialized, f"敏感字段泄露: {forbidden}"
    assert ARGV_SECRET not in serialized
    # 事件 payload 里也能塞 args_preview_json，同样不能外泄。
    assert "args_preview_json" not in json.dumps(result["events"], ensure_ascii=False)


def test_trajectory_empty_conversation_returns_empty_collections() -> None:
    result = _build(events=[], tool_audits=[], interrupts=[], artifacts=[])
    assert result["events"] == []
    assert result["tool_audits"] == []
    assert result["interrupts"] == []
    assert result["artifacts"] == []
    assert result["last_seq"] == 5


def test_trajectory_output_matches_public_contract() -> None:
    """运行端输出必须能被公开契约严格校验（网关 `_project` 的 `extra=forbid` 不会 500）。"""
    result = _build(
        events=[_event(2)],
        tool_audits=[_audit(3)],
        interrupts=[_interrupt(4)],
        artifacts=[_artifact(5)],
    )
    projected = WebchatTrajectory.model_validate(result)
    dumped = json.dumps(projected.model_dump(mode="json"), ensure_ascii=False)
    for forbidden in FORBIDDEN_KEYS:
        assert forbidden not in dumped, f"敏感字段泄露: {forbidden}"
    assert projected.tool_audits[0].tool_name == "run_shell"

