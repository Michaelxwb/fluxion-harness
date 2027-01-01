"""TASK-004 / FX-01 会话轨迹聚合端点（纯内存，不建库、不连 Postgres）。

覆盖：
- 四类数据（events/tool_audits/interrupts/artifacts）都在聚合结果里，且各自按 seq/时间升序；
- `events` 只保留审计轮廓族（内部流水事件被丢弃），并给出 `run_ids`；
- 工具审计**始终**带结构化审核诊断 `adjudication`（决策/来源/规则引用/命令哈希等）；
- `include_internal=True`（默认）附带 payload / 参数 / 证据 / 错误 / 存储键等明细，
  关闭后只保留审核字段与元信息；
- 空会话返回空集合而非报错。
"""

from __future__ import annotations

import json
import shlex
import uuid
from datetime import UTC, datetime

import pytest
from muad_agent_core.adjudication.audit import AdjudicationDiagnostic, build_audit, command_hash
from muad_agent_runtime.application.trajectory import build_trajectory
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    RunInterrupt,
    ToolCallAudit,
)
from muad_contracts.webchat import WebchatTrajectory

pytestmark = pytest.mark.unit

TENANT = "tenant-a"
CONVERSATION = uuid.uuid4()
RUN = uuid.uuid4()

#: 只在内部分支返回的明细字段。
INTERNAL_KEYS = ("payload", "args_preview", "evidence_preview", "error_message")
#: argv 掩码原文：默认返回（对接方要看命令），关闭 include_internal 时必须消失。
ARGV_SECRET = "ssh root@10.0.0.9 -p 22"
#: ticket 明文：任何视图都不能出现（仅 `mssb_****` 掩码形式）。
TICKET = "mssb_REALSECRET123"


def _ts(minute: int) -> datetime:
    return datetime(2026, 1, 1, 0, minute, 0, tzinfo=UTC)


def _event(
    seq: int, *, event_type: str = "TOOL_CALL", stream_type: str | None = "tool.started"
) -> CanonicalEvent:
    return CanonicalEvent(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        run_id=RUN,
        seq=seq,
        event_type=event_type,
        stream_type=stream_type,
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
        args_preview_json={
            "skill_key": "mss-host-exec",
            "argv": json.dumps(["--ticket", "mssb_REALSECRET123", "--command", ARGV_SECRET]),
        },
        status="SUCCEEDED",
        start_time=_ts(minute),
        end_time=_ts(minute),
        latency_ms=900,
        exit_code=0,
        risk_level="high",
        adjudication_decision="ASK_HUMAN",
        execution_status="SUCCEEDED",
        business_status="SUCCEEDED",
        failure_layer=None,
        error_code=None,
        error_message="remote stderr",
        evidence_preview="规则命中的证据片段",
        diagnostic_json={
            "adjudication": {
                "decision": "ASK_HUMAN",
                "source": "so",
                "reason": "命中高风险规则 BLK-MONGO-001；操作意图 READ-CONF-STATE",
                "latency_ms": 42,
                "mode": "ENFORCE",
                "domain": "skill",
                "domain_mode": "HIGH_RISK_ONLY",
                "global_mode": "ENFORCE",
                "on_unavailable": "REQUIRE_HUMAN",
                "command_text": "mongosh --eval 'db.adminCommand({listDatabases:1})'",
            }
        },
        adjudicator_ref="so:libmuad_adjudicate.so@340431",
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
        storage_key="workspace/2026/out.txt",
        media_type="text/plain",
        size=123,
        checksum="sha256:" + "0" * 64,
        preview_text="preview",
        metadata_json={"relative_path": "out.txt"},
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

    assert set(("events", "tool_audits", "interrupts", "artifacts", "run_ids")).issubset(result)
    assert result["conversation_id"] == str(CONVERSATION)
    assert result["last_seq"] == 5
    assert result["through_seq"] == 5

    assert [item["seq"] for item in result["events"]] == [2, 5]
    assert all(item["event_type"] == "TOOL_CALL" for item in result["events"])
    assert [item["tool_call_id"] for item in result["tool_audits"]] == ["call-1", "call-3"]
    assert len(result["interrupts"]) == 1
    assert result["interrupts"][0]["interrupt_type"] == "EXTERNAL_COMMAND_CONFIRMATION"
    assert [item["preview"] for item in result["artifacts"]] == ["preview", "preview"]
    assert [item["version"] for item in result["artifacts"]] == [1, 1]


def test_trajectory_always_returns_structured_adjudication() -> None:
    """审核字段必返：决策、来源、原因、模式、域、后端引用、命令哈希与命令原文。"""
    result = _build(events=[_event(1)], tool_audits=[_audit(2)])
    adjudication = result["tool_audits"][0]["adjudication"]

    assert adjudication is not None
    assert adjudication["decision"] == "ASK_HUMAN"
    assert adjudication["source"] == "so"
    assert adjudication["reason"].startswith("命中高风险规则")
    assert adjudication["mode"] == "ENFORCE"
    assert adjudication["domain"] == "skill"
    assert adjudication["domain_mode"] == "HIGH_RISK_ONLY"
    assert adjudication["global_mode"] == "ENFORCE"
    assert adjudication["on_unavailable"] == "REQUIRE_HUMAN"
    assert adjudication["adjudicator_ref"].startswith("so:libmuad_adjudicate.so@")
    assert adjudication["final_command_hash"] == "cafebabe"
    assert adjudication["command_text"].startswith("mongosh")
    assert adjudication["latency_ms"] == 42


def test_trajectory_without_audit_has_no_adjudication() -> None:
    assert _build()["tool_audits"] == []
    audit = _audit(1)
    audit.adjudication_decision = None
    audit.diagnostic_json = None
    result = _build(tool_audits=[audit])
    assert result["tool_audits"][0]["adjudication"] is None


def test_trajectory_returns_internal_fields_by_default() -> None:
    """对接方要看到命令原文 / 参数 / 证据 / 存储键：默认返回。"""
    result = _build(events=[_event(1)], tool_audits=[_audit(2)], artifacts=[_artifact(3)])

    assert result["events"][0]["payload"]["tool_name"] == "run_shell"
    audit = result["tool_audits"][0]
    assert ARGV_SECRET in json.loads(audit["args_preview"]["argv"])
    assert audit["evidence_preview"] == "规则命中的证据片段"
    assert audit["error_message"] == "remote stderr"
    artifact = result["artifacts"][0]
    assert artifact["storage_key"] == "workspace/2026/out.txt"
    assert artifact["metadata"]["relative_path"] == "out.txt"
    # 输出必须能被公开契约严格校验（网关 `_project` 的 `extra=forbid` 不会 500）。
    WebchatTrajectory.model_validate(result)
    assert ARGV_SECRET in json.dumps(result, ensure_ascii=False)


def test_trajectory_can_omit_internal_fields() -> None:
    result = _build(
        events=[_event(1)],
        tool_audits=[_audit(2)],
        artifacts=[_artifact(3)],
        include_internal=False,
    )
    assert set(INTERNAL_KEYS).isdisjoint(result["events"][0])
    audit = result["tool_audits"][0]
    assert "args_preview" not in audit
    assert "evidence_preview" not in audit
    assert "error_message" not in audit
    assert "storage_key" not in result["artifacts"][0]
    # 审核字段不随明细关闭。
    assert audit["adjudication"]["decision"] == "ASK_HUMAN"
    serialized = json.dumps(result, ensure_ascii=False)
    assert ARGV_SECRET not in serialized
    WebchatTrajectory.model_validate(result)


def test_trajectory_empty_conversation_returns_empty_collections() -> None:
    result = _build(events=[], tool_audits=[], interrupts=[], artifacts=[])
    assert result["events"] == []
    assert result["tool_audits"] == []
    assert result["interrupts"] == []
    assert result["artifacts"] == []
    assert result["run_ids"] == []
    assert result["last_seq"] == 5


def test_trajectory_drops_internal_event_types() -> None:
    """只保留审计轮廓族；RUN_STAGE / CONTEXT_* / MEMORY_* 等内部流水事件被丢弃。"""
    result = _build(
        events=[
            _event(1, event_type="RUN_STAGE", stream_type=None),
            _event(2, event_type="USER_MESSAGE", stream_type=None),
            _event(3, event_type="CONTEXT_COMPACTED", stream_type=None),
            _event(4, event_type="MEMORY_WRITTEN", stream_type=None),
            _event(5, event_type="TOOL_CALL", stream_type="tool.started"),
            _event(6, event_type="ASSISTANT_MESSAGE", stream_type=None),
        ]
    )
    assert [item["event_type"] for item in result["events"]] == [
        "USER_MESSAGE",
        "TOOL_CALL",
        "ASSISTANT_MESSAGE",
    ]


def test_trajectory_reports_run_ids_in_first_seen_order() -> None:
    other_run = uuid.uuid4()
    other_event = _event(3)
    other_event.run_id = other_run
    result = _build(
        events=[_event(1), other_event, _event(5)],
        tool_audits=[_audit(2)],
        interrupts=[_interrupt(4)],
        artifacts=[_artifact(6)],
    )
    assert result["run_ids"] == [str(RUN), str(other_run)]
    WebchatTrajectory.model_validate(result)


def test_trajectory_exposes_masked_command_preview_and_skill() -> None:
    """展示字段：命令预览/意图/技能身份/结果摘要，命令里的凭据被掩码。"""
    result = _build(tool_audits=[_audit(1)])
    audit = result["tool_audits"][0]

    assert audit["skill_key"] == "mss-host-exec"
    assert audit["skill_name"] == "mss-host-exec"
    # command_text 存在时以审核命令为准
    assert audit["command_preview"].startswith("mongosh")
    assert audit["intent"] == "READ-CONF-STATE"
    assert audit["adjudication_reason"].startswith("命中高风险规则")
    assert audit["adjudicator_ref"].startswith("so:")
    assert audit["output_preview"] == "规则命中的证据片段"


def test_command_preview_falls_back_to_argv_and_masks_secrets() -> None:
    audit = _audit(1)
    audit.diagnostic_json = None
    audit.adjudication_decision = None
    result = _build(tool_audits=[audit])
    audit = result["tool_audits"][0]
    assert audit["command_preview"] == ARGV_SECRET
    # 预览是脱敏后的展示字段；原始参数（含 ticket）只在 include_internal 分支出现。
    assert "mssb_REALSECRET123" not in (audit["command_preview"] or "")


def test_trajectory_masks_equals_style_flags_in_public_fields_and_internal_previews() -> None:
    command = "cli --token=canary --password='private value' --host=internal --action list"
    masked = "cli --token=**** --password=**** --host=**** --action list"
    audit = _audit(1)
    audit.diagnostic_json["adjudication"]["command_text"] = command
    audit.diagnostic_json["adjudication"]["reason"] = command
    audit.evidence_preview = command
    interrupt = _interrupt(1)
    interrupt.proposal_json = {"commands": [command]}

    public = _build(tool_audits=[audit], interrupts=[interrupt], include_internal=False)
    item = public["tool_audits"][0]
    assert item["command_preview"] == item["output_preview"] == masked
    assert item["adjudication"]["command_text"] == item["adjudication_reason"] == masked
    assert public["interrupts"][0]["proposal"]["commands"] == [masked]

    internal = _build(tool_audits=[audit])["tool_audits"][0]
    assert internal["command_preview"] == internal["output_preview"] == masked
    assert internal["adjudication"]["command_text"] == internal["evidence_preview"] == command


def test_audit_masks_whole_credentials_before_storage_and_public_projection() -> None:
    command = "cli --password='private CANARY' --host=internal https://u:CANARY-token=123@host/p"
    record = build_audit(
        decision="review", adjudicator_ref="example", command_text=command,
        diagnostic=AdjudicationDiagnostic("review", command, 1, "ENFORCE", "FAIL_CLOSED", "example"),
    )
    assert record.final_command_hash == command_hash(command)
    assert "CANARY" not in str(record.diagnostic_json)
    assert "--host=internal" in record.diagnostic_json["adjudication"]["command_text"]
    audit = _audit(1)
    audit.diagnostic_json = record.diagnostic_json
    public = _build(tool_audits=[audit], include_internal=False)["tool_audits"][0]
    masked = "cli --password=**** --host=**** https://****:****@host/p"
    assert public["command_preview"] == public["adjudication_reason"] == masked


@pytest.mark.parametrize("command", [
    shlex.join(["cli", "--password", "abc'CANARY"]),
    shlex.join(["cli", "--api-key=abc CANARY"]),
    r'cli --token=private\ CANARY',
    'cli --auth "private CANARY',
    "连接https://u:CANARY@host/p",
    "连接https://u:CANARY-token=123@host/p",
    "Authorization: Bearer CANARY",
])
def test_public_trajectory_masks_complete_values(command: str) -> None:
    audit = _audit(1)
    audit.diagnostic_json["adjudication"] = {"reason": command}
    audit.args_preview_json = {"argv": command}
    interrupt = _interrupt(1)
    interrupt.proposal_json = {"command": command}
    public = _build(tool_audits=[audit], interrupts=[interrupt], include_internal=False)
    assert "CANARY" not in json.dumps(public)
    assert "****" in public["tool_audits"][0]["command_preview"]
    assert _build(interrupts=[interrupt])["interrupts"][0]["proposal"]["command"] == command


def test_trajectory_masks_argv_values_and_artifact_previews_publicly() -> None:
    audit = _audit(1)
    audit.diagnostic_json = None
    audit.adjudication_decision = None
    audit.args_preview_json = {
        "argv": ["--password", "private value", "--token=private value", "--action", "list"]
    }
    artifact = _artifact(1)
    artifact.preview_text = "curl --token=private-value --action list"

    result = _build(tool_audits=[audit], artifacts=[artifact], include_internal=False)

    assert result["tool_audits"][0]["command_preview"] == (
        "--password **** --token=**** --action list"
    )
    assert result["artifacts"][0]["preview"] == "curl --token=**** --action list"


def test_no_permission_view_masks_interrupts() -> None:
    """无审计权限时，中断提示与提案里的 ticket 必须掩码；有权限时保留原文。"""
    interrupt = _interrupt(1)
    interrupt.prompt_text = f"命令执行需人工确认： --action list --ticket {TICKET}"
    interrupt.proposal_json = {"command": f"--action list --ticket {TICKET}", "reason": "排查"}

    full = _build(interrupts=[interrupt])["interrupts"][0]
    assert TICKET in full["prompt_text"]
    assert TICKET in full["proposal"]["command"]

    slim = _build(interrupts=[interrupt], include_internal=False)["interrupts"][0]
    assert TICKET not in json.dumps(slim, ensure_ascii=False)
    assert slim["prompt_text"].endswith("--action list --ticket ****")
    assert slim["proposal"]["command"].endswith("--ticket ****")
    assert slim["proposal"]["reason"] == "排查"


def test_no_permission_view_masks_adjudication_command_text() -> None:
    """审核对象本身含 ticket 时，对外只给掩码后的 command_text / reason。"""
    audit = _audit(1)
    audit.diagnostic_json["adjudication"]["command_text"] = f"mss-cli --ticket {TICKET} exec"
    audit.diagnostic_json["adjudication"]["reason"] = (
        f"操作意图 READ-CONF-STATE；执行 mss-cli --ticket {TICKET} exec"
    )

    slim = _build(tool_audits=[audit], include_internal=False)["tool_audits"][0]
    assert TICKET not in json.dumps(slim, ensure_ascii=False)
    assert slim["adjudication"]["command_text"] == "mss-cli --ticket **** exec"
    assert TICKET not in slim["adjudication_reason"]
    assert slim["intent"] == "READ-CONF-STATE"
    assert slim["adjudication"]["decision"] == "ASK_HUMAN"
    assert slim["command_preview"] == "mss-cli --ticket **** exec"
    WebchatTrajectory.model_validate(_build(tool_audits=[audit], include_internal=False))


def test_safe_preview_survives_when_internal_fields_off() -> None:
    result = _build(tool_audits=[_audit(1)], include_internal=False)
    audit = result["tool_audits"][0]
    assert "args_preview" not in audit
    assert audit["command_preview"].startswith("mongosh")
    assert audit["output_preview"]
    assert audit["adjudication"]["decision"] == "ASK_HUMAN"
