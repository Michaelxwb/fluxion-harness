from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest
from muad_agent_core.agent import (
    AgentPolicy,
    AgentRunner,
    AgentRunRequest,
    RunnerCancelled,
)
from muad_agent_core.model import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelRole,
    ModelToolCall,
)
from muad_agent_core.model.attempts import ModelAttempt
from muad_agent_core.tools import (
    ToolCall,
    ToolCompleted,
    ToolConcurrency,
    ToolDefinition,
    ToolEffect,
    ToolRegistry,
    ToolResult,
)
from muad_agent_worker.application.agentic.run import _run_kernel

pytestmark = pytest.mark.unit


class _Events:
    def __init__(self) -> None:
        self.completed: list[ToolCompleted] = []

    async def on_model_started(self, _attempt: ModelAttempt) -> None:
        pass

    async def on_model_completed(self, _attempt: ModelAttempt) -> None:
        pass

    async def on_assistant_turn(self, turn: Any) -> None:
        pass

    async def on_tool_prepared(self, prepared: Any) -> None:
        pass

    async def on_tool_completed(self, item: ToolCompleted) -> None:
        self.completed.append(item)


class _Probe:
    def __init__(self) -> None:
        self.cancel_event = asyncio.Event()

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()


class _Provider:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        return ModelResponse(
            content="",
            finish_reason="tool_calls",
            tool_calls=(
                ModelToolCall(id="c1", name="one", arguments={}),
                ModelToolCall(id="c2", name="two", arguments={}),
            ),
        )


async def test_worker_kernel_parallel_cancel_uses_probe_event_and_cleans_all() -> None:
    started = {"one": asyncio.Event(), "two": asyncio.Event()}
    cleaned = {"one": asyncio.Event(), "two": asyncio.Event()}

    def handler(name: str, delay: float):
        async def slow(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
            started[name].set()
            try:
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(delay)
                cleaned[name].set()
            return ToolResult("late")

        return slow

    registry = ToolRegistry()
    for name, delay in (("one", 0.01), ("two", 0.15)):
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                effect=ToolEffect.READ,
                handler=handler(name, delay),
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=lambda arguments, name=name: name,
            )
        )
    provider = _Provider()
    events = _Events()
    probe = _Probe()
    request = AgentRunRequest(
        model_id="test",
        instructions="be helpful",
        messages=(ModelMessage(role=ModelRole.USER, content="hi"),),
        policy=AgentPolicy(),
    )
    runner = AgentRunner(provider=provider, registry=registry, parallel_limit=4)
    task = asyncio.create_task(_run_kernel(runner, request, events, probe, None))  # type: ignore[arg-type]
    await asyncio.wait_for(
        asyncio.gather(started["one"].wait(), started["two"].wait()), 1.0
    )
    probe.cancel_event.set()
    with pytest.raises(RunnerCancelled):
        await asyncio.wait_for(task, 1.0)
    assert provider.calls == 1
    assert cleaned["one"].is_set() and cleaned["two"].is_set()
    assert events.completed == []
