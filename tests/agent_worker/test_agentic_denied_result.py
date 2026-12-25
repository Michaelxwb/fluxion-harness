"""审核拒绝时的部分结果：失败终态仍保留报告正文与拒绝摘要。"""

from __future__ import annotations

from muad_agent_core.agent import AgentRunResult, AgentRunStatus
from muad_agent_core.model import ModelUsage
from muad_agent_worker.application.agentic.run import _denied_partial_result


def _result(text: str) -> AgentRunResult:
    return AgentRunResult(
        final_text=text,
        status=AgentRunStatus.COMPLETED,
        turns=3,
        tool_calls=5,
        usage=ModelUsage(input_tokens=120, output_tokens=80),
    )


def test_denied_partial_result_keeps_report_and_denials() -> None:
    payload = _denied_partial_result(
        _result("已排查 30.30.12.2：开放 22/443。"),
        ["execute:COMMAND_BLOCKED", "workspace:REVIEW"],
        result_status="progress",
    )

    assert payload["text"] == "已排查 30.30.12.2：开放 22/443。"
    assert payload["denied"] == ["execute:COMMAND_BLOCKED", "workspace:REVIEW"]
    assert payload["partial"] is True
    assert payload["turns"] == 3
    assert payload["tool_calls"] == 5
    assert payload["usage"] == {"input_tokens": 120, "output_tokens": 80}


def test_denied_partial_result_explains_when_no_text_was_produced() -> None:
    payload = _denied_partial_result(
        _result(""), ["execute:COMMAND_BLOCKED"], result_status=None
    )

    assert "审核被拒绝" in str(payload["text"])
    assert payload["partial"] is True
