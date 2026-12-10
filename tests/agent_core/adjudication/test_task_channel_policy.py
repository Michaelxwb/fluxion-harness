"""任务通道审核组合：冻结白名单 + 无人值守全拒（阶段 1）。"""

from __future__ import annotations

import pytest
from muad_agent_core.tools import PreparedToolCall, ToolPolicyDecision
from muad_agent_worker.application.agentic.tools import (
    TOOL_NOT_ALLOWED,
    AgenticToolRegistry,
    task_adjudication_enabled,
)


class _Adjudication:
    def __init__(self, allowed: bool) -> None:
        self.allowed = allowed
        self.calls: list[PreparedToolCall] = []

    async def __call__(self, call: PreparedToolCall) -> ToolPolicyDecision:
        self.calls.append(call)
        if self.allowed:
            return ToolPolicyDecision(True)
        return ToolPolicyDecision(False, "blocked by task adjudication", "COMMAND_BLOCKED")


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
