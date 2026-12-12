"""任务通道审核组合：冻结白名单 + 无人值守全拒（阶段 1）。"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from muad_agent_core.tools import PreparedToolCall, ToolPolicyDecision
from muad_agent_worker.application.agentic.tools import (
    TOOL_NOT_ALLOWED,
    AgenticToolRegistry,
    task_adjudication_enabled,
)


class _Adjudication:
    def __init__(self, allowed: bool, audit: dict | None = None) -> None:
        self.allowed = allowed
        self.audit = audit
        self.calls: list[PreparedToolCall] = []

    async def __call__(self, call: PreparedToolCall) -> ToolPolicyDecision:
        self.calls.append(call)
        if self.allowed:
            return ToolPolicyDecision(True, audit=self.audit)
        return ToolPolicyDecision(
            False, "blocked by task adjudication", "COMMAND_BLOCKED", audit=self.audit
        )


def _call(name: str) -> PreparedToolCall:
    return PreparedToolCall(call_id="c1", tool_name=name, arguments={}, args_hash="h")


def _registry(
    adjudication: _Adjudication | None,
    allowed: tuple[str, ...] = ("execute",),
    *,
    audit_writer: object | None = None,
):
    return AgenticToolRegistry(
        registry=object(),  # type: ignore[arg-type]
        allowed={name: object() for name in allowed},
        adjudication=adjudication,  # type: ignore[arg-type]
        audit_writer=audit_writer,  # type: ignore[arg-type]
    )


def test_task_adjudication_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MUAD_ADJUDICATION_TASKS_ENABLED", raising=False)
    assert task_adjudication_enabled() is False
    monkeypatch.setenv("MUAD_ADJUDICATION_TASKS_ENABLED", "1")
    assert task_adjudication_enabled() is True


async def test_allowlisted_tool_is_denied_by_adjudication() -> None:
    adjudication = _Adjudication(False)

    decision = await _registry(adjudication).policy(_call("execute"))

    assert decision.allowed is False
    assert decision.error_code == "COMMAND_BLOCKED"
    assert len(adjudication.calls) == 1


async def test_non_allowlisted_tool_is_denied_before_adjudication() -> None:
    adjudication = _Adjudication(True)

    decision = _registry(adjudication, allowed=()).policy(_call("execute"))

    assert isinstance(decision, ToolPolicyDecision)
    assert decision.allowed is False
    assert decision.error_code == TOOL_NOT_ALLOWED
    assert adjudication.calls == []


def test_without_adjudication_allowlisted_tool_is_allowed() -> None:
    decision = _registry(None).policy(_call("execute"))

    assert isinstance(decision, ToolPolicyDecision)
    assert decision.allowed is True


_AUDIT = {
    "adjudication_decision": "review",
    "adjudicator_ref": "so:libmuad_adjudicate.so@abc123",
    "final_command_hash": "sha256:deadbeef",
    # 与 audit.build_audit 的真实结构一致：mode 在嵌套的 adjudication 段里（N-04）。
    "diagnostic_json": {"adjudication": {"mode": "ENFORCE"}},
}


async def test_denied_adjudication_logs_full_audit_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """阶段 1 日志审计：拒绝时记录 decision/mode/adjudicator/final_hash，但不含命令正文。"""
    with caplog.at_level(logging.WARNING):
        await _registry(_Adjudication(False, audit=_AUDIT)).policy(_call("execute"))

    assert "task command adjudication denied" in caplog.text
    assert "decision=review" in caplog.text
    assert "mode=ENFORCE" in caplog.text
    assert "adjudicator=so:libmuad_adjudicate.so@abc123" in caplog.text
    assert "final_hash=sha256:deadbeef" in caplog.text


async def test_allowed_adjudication_logs_audit_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """放行也要留审核痕迹，级别为 INFO。"""
    audit = {**_AUDIT, "adjudication_decision": "allow"}
    with caplog.at_level(logging.INFO):
        await _registry(_Adjudication(True, audit=audit)).policy(_call("execute"))

    assert "task command adjudication allowed" in caplog.text
    assert "decision=allow" in caplog.text


class _RecordingWriter:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    async def record(self, **kwargs) -> None:
        self.rows.append(kwargs)


async def test_allowed_adjudication_writes_audit_row() -> None:
    """TASK-013：AGENTIC 放行也落一条 task 归属的裁决行。"""
    writer = _RecordingWriter()
    audit = {**_AUDIT, "adjudication_decision": "allow"}
    decision = await _registry(
        _Adjudication(True, audit=audit), audit_writer=writer
    ).policy(_call("execute"))

    assert decision.allowed is True
    assert len(writer.rows) == 1
    row = writer.rows[0]
    assert row["tool_call_id"] == "c1"
    assert row["tool_name"] == "execute"
    assert row["allowed"] is True
    assert row["audit"]["adjudication_decision"] == "allow"


async def test_denied_adjudication_writes_audit_row() -> None:
    writer = _RecordingWriter()
    decision = await _registry(
        _Adjudication(False, audit=_AUDIT), audit_writer=writer
    ).policy(_call("execute"))

    assert decision.allowed is False
    assert len(writer.rows) == 1
    row = writer.rows[0]
    assert row["allowed"] is False
    assert row["error_code"] == "COMMAND_BLOCKED"


def test_task_adjudication_settings_reads_frozen_snapshot() -> None:
    """C-02 Task 侧：执行时从任务快照读回冻结开关；旧快照无分段则返回 None。"""
    from types import SimpleNamespace

    from muad_agent_worker.application.agentic.tools import task_adjudication_settings

    frozen = SimpleNamespace(
        snapshot=SimpleNamespace(
            policy={
                "adjudication": {
                    "adjudication_mode": "OBSERVE",
                    "on_unavailable": "FAIL_OPEN",
                    "enabled": True,
                    "adjudication_backend": "so",
                    "adjudication_so_path": "/opt/libmuad_adjudicate.so",
                }
            }
        )
    )
    settings = task_adjudication_settings(frozen)
    assert settings is not None
    assert settings.mode.value == "OBSERVE"
    assert settings.on_unavailable.value == "FAIL_OPEN"

    old = SimpleNamespace(snapshot=SimpleNamespace(policy={}))
    assert task_adjudication_settings(old) is None


# ---------------------------------------------------------------------------
# 任务通道 MCP 审核官接线（run.py 解析冻结 catalog → _build_task_adjudication 使用）
# ---------------------------------------------------------------------------


class _FakeBox:
    """鸭子类型的 `McpToolBox`：只记录 call 入参并回一个带 .text 的结果。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def call(self, server_id, tool_name, arguments, retry_safety=None, call_id="mcp"):
        self.calls.append((server_id, tool_name, arguments, retry_safety, call_id))

        class _Result:
            text = '{"decision":"allow","reason":"ok"}'

        return _Result()


def _snapshot_server(**overrides):
    from types import SimpleNamespace

    base = dict(
        server_id="00000000-0000-0000-0000-0000000000aa",
        key="inspector",
        endpoint="http://biz-mcp:8080/mcp",
        headers={},
        secret_header=None,
        catalog_revision=3,
        definitions=[{"name": "inspect_command", "retry_safety": "NON_RETRYABLE"}],
        capabilities=[
            {
                "role": "COMMAND_ADJUDICATOR",
                "tool": "inspect_command",
                "request_map": {"command_text": "command"},
                "verdict_paths": {"decision": "decision", "reason": "reason"},
            }
        ],
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_declares_role_detects_frozen_capability() -> None:
    from muad_agent_worker.application.agentic.mcp import declares_role

    assert declares_role(_snapshot_server(), "COMMAND_ADJUDICATOR") is True
    assert declares_role(_snapshot_server(capabilities=[]), "COMMAND_ADJUDICATOR") is False


def test_build_mcp_adjudicator_selects_role() -> None:
    from muad_agent_worker.application.agentic.mcp import build_mcp_adjudicator

    server = _snapshot_server()
    backend = build_mcp_adjudicator([server], {server.server_id: "s3cr3t"}, _FakeBox())
    assert backend is not None
    # 声明了角色的 server 应被选中，ref 形如 mcp:<key>@<revision>。
    assert backend.adjudicator_ref == "mcp:inspector@3"


def test_build_mcp_adjudicator_returns_none_without_role() -> None:
    from muad_agent_worker.application.agentic.mcp import build_mcp_adjudicator

    server = _snapshot_server(capabilities=[{"role": "OTHER", "tool": "x"}])
    assert build_mcp_adjudicator([server], {}, _FakeBox()) is None


async def test_mcp_adjudication_adapter_maps_to_box_call() -> None:
    from muad_agent_worker.application.agentic.mcp import (
        McpAdjudicationAdapter,
        _adjudicator_server,
    )

    box = _FakeBox()
    server = _adjudicator_server(_snapshot_server(), "s3cr3t")
    tool = server.tools[0]
    adapter = McpAdjudicationAdapter(box)

    result = await adapter.execute_tool_result(
        server=server,
        tool=tool,
        arguments={"command": "rm -rf /tmp/x"},
        policy_decision="ALLOW",
        call_id="adj-1",
    )

    assert result.text.startswith('{"decision":"allow"')
    assert len(box.calls) == 1
    server_id, tool_name, arguments, retry_safety, call_id = box.calls[0]
    assert str(server_id) == str(server.mcp_server_id)
    assert tool_name == "inspect_command"
    assert arguments == {"command": "rm -rf /tmp/x"}
    assert retry_safety.value == "NON_RETRYABLE"
    assert call_id == "adj-1"


def test_build_task_adjudication_uses_mcp_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """backend=mcp 且有审核官时应使用它（不再 fail-closed）。"""

    from muad_agent_core.tools import ToolPolicyDecision
    from muad_agent_worker.application.agentic.tools import _build_task_adjudication

    monkeypatch.setenv("MUAD_ADJUDICATION_TASKS_ENABLED", "1")
    monkeypatch.setenv("MUAD_ADJUDICATION_ENABLED", "1")
    monkeypatch.setenv("MUAD_ADJUDICATION_BACKEND", "mcp")
    monkeypatch.setenv("MUAD_ADJUDICATION_MODE", "ENFORCE")

    fake = SimpleNamespace(adjudicator_ref="mcp:inspector@3")
    policy = _build_task_adjudication(
        object(),  # type: ignore[arg-type] - 仅 build 期不访问
        base_policy=lambda call: ToolPolicyDecision(True),
        mcp_adjudicator=fake,  # type: ignore[arg-type]
    )
    assert policy is not None
    assert policy.backend is fake
    assert policy.adjudicator_ref == "mcp:inspector@3"


def test_build_task_adjudication_mcp_without_adjudicator_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_core.tools import ToolPolicyDecision
    from muad_agent_worker.application.agentic.tools import _build_task_adjudication

    monkeypatch.setenv("MUAD_ADJUDICATION_TASKS_ENABLED", "1")
    monkeypatch.setenv("MUAD_ADJUDICATION_ENABLED", "1")
    monkeypatch.setenv("MUAD_ADJUDICATION_BACKEND", "mcp")
    monkeypatch.setenv("MUAD_ADJUDICATION_ON_UNAVAILABLE", "REQUIRE_HUMAN")

    policy = _build_task_adjudication(
        object(),  # type: ignore[arg-type]
        base_policy=lambda call: ToolPolicyDecision(True),
        mcp_adjudicator=None,
    )
    assert policy is not None
    assert policy.backend is None
    assert policy.adjudicator_ref == "task:unavailable"


async def test_denied_adjudication_marks_task_denied() -> None:
    """任务通道：审核拒绝要记入 registry.denied，供 execute_agentic 判任务失败（口径 A）。"""
    registry = _registry(_Adjudication(False, audit=_AUDIT))
    decision = await registry.policy(_call("execute"))
    assert decision.allowed is False
    assert registry.denied == ["execute:COMMAND_BLOCKED"]


async def test_allowed_adjudication_keeps_task_not_denied() -> None:
    registry = _registry(_Adjudication(True, audit=_AUDIT))
    await registry.policy(_call("execute"))
    assert registry.denied == []
