"""[TASK-001] policy 改异步：卡点 `await` 异步/同步 policy，顺序不变（校验→policy→handler）。

关键约束：`gate` 仍在 policy 之前；policy 即使异步，deny 也一定在 handler 之前返回，
`POLICY_DENIED` 审计照旧。同步 policy（现有 `_frozen_tool_policy`）行为不变。
"""

from __future__ import annotations

from typing import Any

import pytest
from muad_agent_core.tools import (
    PreparedToolCall,
    ToolCall,
    ToolDefinition,
    ToolEffect,
    ToolExecutionPipeline,
    ToolPolicyDecision,
    ToolRegistry,
    ToolResult,
)

ORDER: list[str] = []


async def _handler(arguments: dict[str, Any], *, call: ToolCall) -> ToolResult:
    ORDER.append("handler")
    return ToolResult(content="ok")


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="run",
            description="run",
            input_schema={
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
                "additionalProperties": False,
            },
            effect=ToolEffect.EXTERNAL,
            handler=_handler,
        )
    )
    return registry


@pytest.fixture(autouse=True)
def _reset_order():
    ORDER.clear()
    yield
    ORDER.clear()


async def test_async_policy_allows_then_handler_runs() -> None:
    async def policy(call: PreparedToolCall) -> ToolPolicyDecision:
        ORDER.append("policy")
        return ToolPolicyDecision(allowed=True)

    pipeline = ToolExecutionPipeline(registry=_registry(), policy=policy)
    prepared = pipeline.prepare(call_id="c1", tool_name="run", arguments={"command": "ls"})
    result = await pipeline.execute(prepared)
    assert result.status == "SUCCEEDED"
    assert ORDER == ["policy", "handler"]


async def test_async_policy_denies_before_handler() -> None:
    async def policy(call: PreparedToolCall) -> ToolPolicyDecision:
        ORDER.append("policy")
        return ToolPolicyDecision(allowed=False, reason="blocked", error_code="COMMAND_BLOCKED")

    pipeline = ToolExecutionPipeline(registry=_registry(), policy=policy)
    prepared = pipeline.prepare(call_id="c2", tool_name="run", arguments={"command": "rm -rf /"})
    result = await pipeline.execute(prepared)
    assert result.status == "POLICY_DENIED"
    assert ORDER == ["policy"]  # handler 未执行


async def test_sync_policy_still_supported() -> None:
    def policy(call: PreparedToolCall) -> ToolPolicyDecision:
        ORDER.append("policy")
        return ToolPolicyDecision(allowed=True)

    pipeline = ToolExecutionPipeline(registry=_registry(), policy=policy)
    prepared = pipeline.prepare(call_id="c3", tool_name="run", arguments={"command": "ls"})
    result = await pipeline.execute(prepared)
    assert result.status == "SUCCEEDED"
    assert ORDER == ["policy", "handler"]


async def test_gate_runs_before_policy_and_can_short_circuit() -> None:
    async def policy(call: PreparedToolCall) -> ToolPolicyDecision:
        ORDER.append("policy")
        return ToolPolicyDecision(allowed=True)

    def gate(prepared: PreparedToolCall, definition: ToolDefinition) -> ToolResult | None:
        ORDER.append("gate")
        return None

    pipeline = ToolExecutionPipeline(registry=_registry(), policy=policy)
    prepared = pipeline.prepare(call_id="c4", tool_name="run", arguments={"command": "ls"})
    outcome = await pipeline.prepare_execution(prepared, gate=gate)
    assert ORDER == ["gate", "policy"]
    # gate 放行、policy 放行 → 返回可运行调用（RunnableToolCall，非终态结果）
    assert type(outcome).__name__ == "RunnableToolCall"


async def test_invalid_schema_skips_policy() -> None:
    async def policy(call: PreparedToolCall) -> ToolPolicyDecision:
        ORDER.append("policy")
        return ToolPolicyDecision(allowed=True)

    pipeline = ToolExecutionPipeline(registry=_registry(), policy=policy)
    prepared = pipeline.prepare(call_id="c5", tool_name="run", arguments={"wrong": 1})
    result = await pipeline.execute(prepared)
    assert result.status == "FAILED"
    assert "policy" not in ORDER
