"""review 不执行：policy 在卡点抛 core `ReviewRequired`，prepare_execution 原样上抛（不派发）。

runner 层把 `ReviewRequired` 收成 PENDING_REVIEW 终态（core 改动，CI 集成验证）；
此处锁定单元边界：review 不会产出可运行调用 / 不会调用 handler，且携带冻结命令事实。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from muad_agent_core.tools import (
    ReviewRequired,
    ToolDefinition,
    ToolEffect,
    ToolExecutionPipeline,
    ToolRegistry,
    ToolResult,
)
from muad_agent_runtime.application.adjudication import (
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationVerdict,
    ReviewSignal,
)
from muad_contracts.tool_runtime import ToolRetrySafety

RAN: list[str] = []


async def _handler(arguments: dict[str, Any], *, call: Any) -> ToolResult:
    RAN.append("ran")
    return ToolResult(content="ok")


@dataclass
class _ReviewBackend:
    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        return AdjudicationVerdict("review", "needs human")


def _pipeline() -> ToolExecutionPipeline:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="execute",
            description="run",
            input_schema={
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
                "additionalProperties": True,
            },
            effect=ToolEffect.EXTERNAL,
            retry_safety=ToolRetrySafety.NON_RETRYABLE,
            handler=_handler,
        )
    )
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=_ReviewBackend(),
        adjudicator_ref="mcp:x@1",
        resolve_definition=registry.get,
    )
    return ToolExecutionPipeline(registry=registry, policy=policy)


@pytest.fixture(autouse=True)
def _clear() -> None:
    RAN.clear()


async def test_review_raises_review_required_not_executed() -> None:
    pipeline = _pipeline()
    prepared = pipeline.prepare(call_id="c1", tool_name="execute", arguments={"command": "rm -rf /x"})
    with pytest.raises(ReviewRequired) as info:
        await pipeline.prepare_execution(prepared)
    assert info.value.command_id == "c1"
    assert info.value.final_command_text == "rm -rf /x"
    assert RAN == []  # handler 未执行


async def test_review_signal_is_review_required_subclass() -> None:
    pipeline = _pipeline()
    prepared = pipeline.prepare(call_id="c2", tool_name="execute", arguments={"command": "x"})
    with pytest.raises(ReviewSignal) as info:
        await pipeline.prepare_execution(prepared)
    assert isinstance(info.value, ReviewRequired)


async def test_review_does_not_produce_runnable_call() -> None:
    pipeline = _pipeline()
    prepared = pipeline.prepare(call_id="c3", tool_name="execute", arguments={"command": "x"})
    with pytest.raises(ReviewRequired):
        outcome = await pipeline.prepare_execution(prepared)
        assert type(outcome).__name__ == "RunnableToolCall"  # 不应到达
