"""任务通道审核组合：冻结白名单 + 无人值守全拒（阶段 1）。"""

from __future__ import annotations

import logging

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


def _registry(adjudication: _Adjudication | None, allowed: tuple[str, ...] = ("execute",)):
    return AgenticToolRegistry(
        registry=object(),  # type: ignore[arg-type]
        allowed={name: object() for name in allowed},
        adjudication=adjudication,  # type: ignore[arg-type]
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
    "diagnostic_json": {"mode": "ENFORCE"},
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
