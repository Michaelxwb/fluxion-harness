import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

import pytest
from muad_agent_core.agent import (
    AgentPolicy,
    AgentRunner,
    AgentRunRequest,
    AgentRunStatus,
    RunnerCancelled,
    RunnerDeadlineExceeded,
    RunnerEmptyReply,
    RunnerModelError,
)
from muad_agent_core.context.compactor import ContextCompactor, split_groups
from muad_agent_core.context.plan import ContextPlan, RunInput, render_context
from muad_agent_core.hooks import HookEvent, HookPipeline
from muad_agent_core.memory.components import MemoryComponent
from muad_agent_core.model import (
    DEFAULT_DEADLINE_MS,
    ModelMessage,
    ModelProvider,
    ModelRateLimitedError,
    ModelRequest,
    ModelResponse,
    ModelRole,
    ModelToolCall,
    ModelUnavailableError,
    text_of,
)
from muad_agent_core.model.errors import ModelNotSentError, ModelOutcomeUnknown, ProviderRateLimited
from muad_agent_core.tools import (
    PreparedToolCall,
    ToolCall,
    ToolCompleted,
    ToolConcurrency,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolExecutionPipeline,
    ToolPolicyDecision,
    ToolRegistry,
    ToolResult,
    static_write_targets,
)
from muad_agent_core.tools.identity import PreparedCall, ReadOperation
from muad_agent_core.tools.outcome import BusinessStatus, ExecutionOutcome, FailureScope, SecurityDisposition


class _MemoryLoader:
    def __init__(self, language: str | None) -> None:
        self.language = language
        self.refreshes = 0

    async def refresh(self) -> MemoryComponent:
        self.refreshes += 1
        return MemoryComponent(
            snapshot_revision=1,
            text="memory block",
            language=self.language,
        )


class ScriptedModelProvider:
    def __init__(self, script: list[ModelResponse | Exception]) -> None:
        self._script = list(script)
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if not self._script:
            raise AssertionError("unexpected model call")
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _text(content: str, *, input_tokens: int = 1, output_tokens: int = 1) -> ModelResponse:
    return ModelResponse(
        content=content,
        finish_reason="stop",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


def _tool_call(
    call_id: str,
    name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    input_tokens: int = 1,
    output_tokens: int = 1,
) -> ModelResponse:
    return ModelResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=(
            ModelToolCall(id=call_id, name=name, arguments=dict(arguments or {})),
        ),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


def _echo_tool(registry: ToolRegistry, calls: list[dict[str, Any]]) -> None:
    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append(dict(arguments))
        return ToolResult(json.dumps({"echo": arguments.get("text")}))

    registry.register(
        ToolDefinition(
            name="echo",
            description="echoes text",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=handler,
        )
    )


def _multi_tool_call(*calls: tuple[str, str]) -> ModelResponse:
    """一次模型响应里声明**多个**工具调用（元组顺序即执行顺序）。"""
    return ModelResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=tuple(
            ModelToolCall(id=call_id, name=name, arguments={}) for call_id, name in calls
        ),
    )


def _image_tool(registry: ToolRegistry) -> None:
    """带 `follow_up_messages` 的工具（`view_image` 的形态）：结果之后补一条 user 消息。"""

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        return ToolResult(
            f"IMG:{call.call_id}",
            follow_ups=(
                ModelMessage(role=ModelRole.USER, content="[重看附件] pic.png"),
            ),
        )

    registry.register(
        ToolDefinition(
            name="view_image",
            description="re-open an image attachment",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=handler,
        )
    )


def _request(policy: AgentPolicy | None = None) -> AgentRunRequest:
    return AgentRunRequest(
        model_id="gpt-4o-mini",
        instructions="be helpful",
        messages=(ModelMessage(role=ModelRole.USER, content="hi"),),
        policy=policy or AgentPolicy(),
    )


async def test_mcp_model_tool_name_maps_back_to_registry_name() -> None:
    """Provider-safe `model_name` is resolved back before planning/execution."""
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append(dict(arguments))
        return ToolResult("pong")

    name = ToolRegistry.namespaced("fake-mcp-bearer", "platform.ping")
    registry.register(
        ToolDefinition(
            name=name,
            description="ping",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=handler,
        )
    )
    model_name = registry.model_tools()[0].model_name
    assert model_name == "mcp__fake-mcp-bearer__platform_ping"
    provider = ScriptedModelProvider([_tool_call("c1", model_name), _text("done")])
    runner = AgentRunner(provider=provider, registry=registry)

    result = await runner.run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert result.tool_calls == 1
    assert calls == [{}]
    assert result.final_text == "done"
    assert provider.requests[1].messages[-1].content == "pong"


async def test_tool_call_then_final_answer_and_hook_order() -> None:
    provider = ScriptedModelProvider([_tool_call("c1", "echo", {"text": "ping"}), _text("done")])
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []
    _echo_tool(registry, calls)
    events: list[str] = []
    hooks = HookPipeline()

    async def record(context: Any) -> None:
        events.append(str(context.event))

    for event in HookEvent:
        hooks.register(event, record)

    runner = AgentRunner(provider=provider, registry=registry, hooks=hooks)
    result = await runner.run(_request())

    assert result.final_text == "done"
    assert result.status is AgentRunStatus.COMPLETED
    assert result.turns == 2
    assert result.tool_calls == 1
    assert calls == [{"text": "ping"}]
    # 07/08：Hook 事件扩展后，注册哪些就观测哪些；pre/post_model 仅在注册时出现
    assert [e for e in events if e in {
        HookEvent.USER_PROMPT.value, HookEvent.PRE_TOOL_USE.value,
        HookEvent.POST_TOOL_USE.value, HookEvent.STOP.value,
    }] == [
        HookEvent.USER_PROMPT.value,
        HookEvent.PRE_TOOL_USE.value,
        HookEvent.POST_TOOL_USE.value,
        HookEvent.USER_PROMPT.value,
        HookEvent.STOP.value,
    ]
    assert [str(message.role) for message in provider.requests[0].messages][0] == "system"
    assert "be helpful" in provider.requests[0].messages[0].content
    assert provider.requests[1].messages[-1].role is ModelRole.TOOL
    assert provider.requests[1].messages[-1].tool_call_id == "c1"


async def test_rule01_follow_up_message_does_not_orphan_sibling_tool_result() -> None:
    """[RULE-01] 同轮「看图 + 其他工具」：补消息落在**回合末**，两条结果都留得住。

    补消息是 `user` 角色（tool 角色带不了图像块）。它若插在两条 tool 结果之间，后面那条就与
    声明它的 assistant 隔开了 —— 压缩器的 `split_groups` 只把「当前组声明过的」tool 消息收进组，
    被隔开的那条会被当孤儿**整条丢掉**（2026-10-06 review 实测：同轮 search 结果消失）。
    """
    provider = ScriptedModelProvider(
        [_multi_tool_call(("c1", "view_image"), ("c2", "echo")), _text("done")]
    )
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []
    _echo_tool(registry, calls)
    _image_tool(registry)

    runner = AgentRunner(provider=provider, registry=registry)
    result = await runner.run(_request())

    assert result.final_text == "done"
    assert result.tool_calls == 2
    sent = provider.requests[1].messages
    # ① 两条工具结果都在，且顺序与声明一致
    assert [m.tool_call_id for m in sent if m.role is ModelRole.TOOL] == ["c1", "c2"]
    # ② 补消息在整回合之后，不在两条结果中间
    assert sent[-1].role is ModelRole.USER
    assert "重看附件" in text_of(sent[-1].content)
    # ③ 压缩器的分组视角：整回合仍是一个不可分单元，没有任何 tool 消息被判成孤儿
    round_group = [group for group in split_groups(sent) if any(m.tool_calls for m in group)]
    assert len(round_group) == 1
    assert {m.tool_call_id for m in round_group[0] if m.role is ModelRole.TOOL} == {"c1", "c2"}


async def test_tool_budget_stops_further_execution() -> None:
    provider = ScriptedModelProvider([_tool_call("c1", "echo"), _tool_call("c2", "echo")])
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []
    _echo_tool(registry, calls)

    runner = AgentRunner(provider=provider, registry=registry)
    result = await runner.run(_request(AgentPolicy(max_tool_calls=1)))

    assert result.status is AgentRunStatus.BUDGET_EXCEEDED
    assert result.tool_calls == 1
    assert calls == [{}]
    assert len(provider.requests) == 2


async def test_max_turns_budget_finalizes_without_extra_model_call() -> None:
    provider = ScriptedModelProvider([_tool_call("c1", "echo")])
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []
    _echo_tool(registry, calls)

    runner = AgentRunner(provider=provider, registry=registry)
    result = await runner.run(_request(AgentPolicy(max_turns=1, max_tool_calls=5)))

    assert result.status is AgentRunStatus.BUDGET_EXCEEDED
    assert result.turns == 1
    assert calls == []


async def test_unknown_tool_is_fed_back_to_model() -> None:
    provider = ScriptedModelProvider([_tool_call("c1", "missing"), _text("recovered")])
    runner = AgentRunner(provider=provider, registry=ToolRegistry())

    result = await runner.run(_request())

    assert result.final_text == "recovered"
    assert result.tool_calls == 1
    tool_message = provider.requests[1].messages[-1]
    assert tool_message.role is ModelRole.TOOL
    assert "unknown tool: missing" in tool_message.content


async def test_tool_handler_failure_is_fed_back_to_model() -> None:
    """可重试的工具失败会喂回模型（确定性失败改为直接终止，见下方 NO_PROGRESS 用例）。"""

    class _Transient(RuntimeError):
        code = "TOOL_TRANSIENT"
        message = "handler exploded"
        retryable = True

    async def failing(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise _Transient("handler exploded")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="boom",
            description="fails",
            input_schema={"type": "object"},
            effect=ToolEffect.WRITE,
            handler=failing,
        )
    )
    provider = ScriptedModelProvider([_tool_call("c1", "boom"), _text("recovered")])

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.final_text == "recovered"
    assert "handler exploded" in provider.requests[1].messages[-1].content


async def test_structured_tool_error_lets_the_model_fix_and_succeed() -> None:
    calls: list[Mapping[str, Any]] = []

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append(dict(arguments))
        if arguments.get("days") == 99:
            raise ToolError(
                "SKILL_INVOCATION_INVALID",
                "payload.input.days: INVALID_VALUE",
                detail={
                    "field": "payload.input.days",
                    "reason": "INVALID_VALUE",
                    "repair": "FIX_SKILL_INPUT",
                },
                retryable=True,
            )
        return ToolResult('{"ok":true}')

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            "weather", "weather", {"type": "object"}, ToolEffect.READ, handler
        )
    )
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "weather", {"city": "北京", "days": 99}),
            _tool_call("c2", "weather", {"city": "北京", "days": 2}),
            _text("已按错误提示改为 2 天并完成。"),
        ]
    )

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert result.final_text == "已按错误提示改为 2 天并完成。"
    assert calls == [{"city": "北京", "days": 99}, {"city": "北京", "days": 2}]
    tool_message = provider.requests[1].messages[-1]
    assert tool_message.role is ModelRole.TOOL
    assert "INVALID_VALUE" in tool_message.content
    assert "payload.input.days" in tool_message.content


class _CodedToolError(RuntimeError):
    """模拟 `AttachmentToolError` / `ArchiveToolError`：工具自己的错误类型，携带 `.code`。"""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        self.code = code
        self.message = message
        self.retryable = retryable
        super().__init__(message)


async def test_coded_tool_failure_reaches_the_model_with_its_code() -> None:
    """带 `.code` 的工具错误必须与「返回错误体」的工具**同形**到达模型。

    `skill_tools`/`task_tools`/`memory_tools` 在自己那层把领域错误转成
    `{"error": {"code", "message"}}` **返回**；attachments/archive 则是**抛出**带 `.code`
    的自己人错误。此前后者只被拼成 `tool failed: AttachmentToolError: …` —— 同一件事两套
    说法，而且模型看不到错误码（2026-10-03 review）。
    """
    async def failing(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise _CodedToolError("ARTIFACT_WRITE_FAILED", "存储暂时不可用", retryable=True)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="boom",
            description="fails",
            input_schema={"type": "object"},
            effect=ToolEffect.WRITE,
            handler=failing,
        )
    )
    provider = ScriptedModelProvider([_tool_call("c1", "boom"), _text("recovered")])

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.final_text == "recovered"
    payload = json.loads(provider.requests[1].messages[-1].content)
    assert payload == {
        "error": {"code": "ARTIFACT_WRITE_FAILED", "message": "存储暂时不可用", "retryable": True}
    }


async def test_pre_tool_use_hook_can_block_execution() -> None:
    provider = ScriptedModelProvider([_tool_call("c1", "echo"), _text("done")])
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []
    _echo_tool(registry, calls)
    hooks = HookPipeline()

    async def block(context: Any) -> None:
        raise PermissionError("denied by policy")

    hooks.register(HookEvent.PRE_TOOL_USE, block)

    result = await AgentRunner(provider=provider, registry=registry, hooks=hooks).run(_request())

    assert calls == [], "被策略拦截的调用不得执行"
    # 策略拦截属于「模型可纠正」的失败：按阈值重试，不把 Run 直接停掉。
    assert result.status is AgentRunStatus.COMPLETED
    assert result.final_text == "done"
    assert len(provider.requests) == 2
    assert "denied by policy" in provider.requests[1].messages[-1].content


async def test_unsubmitted_model_is_retried_with_backoff() -> None:
    provider = ScriptedModelProvider(
        [
            ModelNotSentError("down"),
            ModelNotSentError("down"),
            _text("ok"),
        ]
    )

    result = await AgentRunner(provider=provider, registry=ToolRegistry()).run(_request())

    assert result.final_text == "ok"
    assert len(provider.requests) == 3
    attempts = [request.attempt for request in provider.requests]
    assert [item.ordinal for item in attempts] == [1, 2, 3]
    assert len({item.logical_call_id for item in attempts}) == 1
    assert len({item.call_attempt_id for item in attempts}) == 3


async def test_unavailable_model_fails_after_retry_budget() -> None:
    provider = ScriptedModelProvider([ModelNotSentError("down"), ModelNotSentError("down")])
    policy = AgentPolicy(max_model_retries=1)

    with pytest.raises(RunnerModelError):
        await AgentRunner(provider=provider, registry=ToolRegistry()).run(_request(policy))

    assert len(provider.requests) == 2


async def test_rate_limit_honors_retry_after() -> None:
    provider = ScriptedModelProvider(
        [ProviderRateLimited("slow down", retry_after=0.05), _text("ok")]
    )

    started = time.monotonic()
    result = await AgentRunner(provider=provider, registry=ToolRegistry()).run(_request())
    elapsed = time.monotonic() - started

    assert result.final_text == "ok"
    assert elapsed >= 0.05


@pytest.mark.parametrize(
    ("code", "status_code", "retryable", "retry_after", "expected_calls"),
    [
        ("MCP_TRANSPORT_FAILED", 429, True, "0.02", 2),
        ("MCP_TRANSPORT_FAILED", 429, True, None, 2),
        ("MCP_TRANSPORT_FAILED", 429, False, "0.02", 1),
        ("MCP_TRANSPORT_FAILED", 429, True, "60", 1),
        ("MCP_TRANSPORT_FAILED", 429, True, "Infinity", 1),
        ("MCP_TRANSPORT_FAILED", 503, True, "0.02", 1),
        ("LOCAL_RATE_LIMITED", None, True, None, 2),
    ],
)
async def test_tool_throttle_retries_same_call_within_deadline(
    code: str,
    status_code: int | None,
    retryable: bool,
    retry_after: str | None,
    expected_calls: int,
) -> None:
    class TransportFailure(Exception):
        code: str
        status_code: int | None
        retryable: bool
        retry_after: str | None

    error = TransportFailure("tool temporarily unavailable")
    error.code = code
    error.status_code = status_code
    error.retryable = retryable
    error.retry_after = retry_after
    attempts: list[tuple[str, float]] = []

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        attempts.append((call.call_id, time.monotonic()))
        if len(attempts) == 1:
            raise error
        return ToolResult("lookup recovered")

    registry = ToolRegistry()
    registry.register(ToolDefinition("lookup", "lookup", {"type": "object"}, ToolEffect.READ, handler))
    provider = ScriptedModelProvider([_tool_call("c1", "lookup"), _text("done")])
    request = _request(AgentPolicy(deadline_ms=5000))

    result = await AgentRunner(provider=provider, registry=registry).run(request)

    assert result.status is AgentRunStatus.COMPLETED
    assert [call_id for call_id, _ in attempts] == ["c1"] * expected_calls
    observed = provider.requests[1].messages[-1].content
    if expected_calls == 2:
        assert attempts[1][1] - attempts[0][1] >= float(retry_after or "0.1") - 0.001
        assert observed == "lookup recovered"
    else:
        assert "tool temporarily unavailable" in observed


async def test_deadline_exceeded_between_steps() -> None:
    class SlowProvider:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            await asyncio.sleep(0.05)
            return _tool_call("c1", "echo")

    registry = ToolRegistry()
    _echo_tool(registry, [])
    policy = AgentPolicy(deadline_ms=30)

    with pytest.raises(RunnerDeadlineExceeded):
        await AgentRunner(provider=SlowProvider(), registry=registry).run(_request(policy))


async def test_deadline_is_enforced_on_the_in_flight_model_call() -> None:
    """[ADR-07] 总 deadline 约束**正在飞的那次调用**：超了就不许以 COMPLETED 收尾。

    修复前 `_ensure_runnable` 只在步与步之间检查，模型调用返回后直接进 finalize ⇒ deadline 20ms、
    调用 ~50ms 的 Run 照样 COMPLETED（2026-10-06 review 实测：20ms 配 95ms 调用 → COMPLETED）。
    """

    class _SlowProvider:
        def __init__(self) -> None:
            self.request: ModelRequest | None = None

        async def complete(self, request: ModelRequest) -> ModelResponse:
            self.request = request
            await asyncio.sleep(0.05)
            return _text("done")

    provider = _SlowProvider()
    runner = AgentRunner(provider=provider, registry=ToolRegistry())

    with pytest.raises(RunnerDeadlineExceeded):
        await runner.run(_request(AgentPolicy(deadline_ms=20)))

    # 逐请求超时按**剩余总预算**派生（ADR-07：单次请求预算 = min(上限, 剩余总预算)）
    assert provider.request is not None and provider.request.timeout_sec is not None
    assert 0 < provider.request.timeout_sec <= 0.02


async def test_external_cancellation_is_checked_between_steps() -> None:
    provider = ScriptedModelProvider([_tool_call("c1", "echo"), _text("never")])
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []
    state = {"cancelled": False}

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append(dict(arguments))
        state["cancelled"] = True
        return ToolResult("{}")

    registry.register(
        ToolDefinition(
            name="echo",
            description="echo",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=handler,
        )
    )

    with pytest.raises(RunnerCancelled):
        await AgentRunner(provider=provider, registry=registry).run(
            _request(),
            is_cancelled=lambda: state["cancelled"],
        )

    assert calls == [{}]
    assert len(provider.requests) == 1


async def test_cancel_event_aborts_inflight_tool_without_completion() -> None:
    entered = asyncio.Event()
    aborted = asyncio.Event()
    completed: list[ToolCompleted] = []

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        entered.set()
        try:
            await asyncio.sleep(30)
        finally:
            aborted.set()
        return ToolResult("late")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="slow",
            description="slow tool",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=handler,
        )
    )
    provider = ScriptedModelProvider([_tool_call("c1", "slow")])
    cancel = asyncio.Event()

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry).run(
            _request(),
            cancel_event=cancel,
            on_tool_completed=on_completed,
        )
    )
    await asyncio.wait_for(entered.wait(), 1.0)
    cancel.set()

    with pytest.raises(RunnerCancelled):
        await asyncio.wait_for(task, 1.0)
    assert aborted.is_set(), "cancel_event must cancel the in-flight tool coroutine"
    assert completed == [], "an aborted tool call must not emit a completed result"


async def test_parallel_cancel_event_waits_for_all_cleanups_and_raises_cancelled() -> None:
    started = {"one": asyncio.Event(), "two": asyncio.Event()}
    cleanup_done = {"one": asyncio.Event(), "two": asyncio.Event()}
    cleanup_order: list[str] = []

    def parallel_tool(name: str, delay: float):
        async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
            started[name].set()
            try:
                await asyncio.sleep(30)
            finally:
                cleanup_order.append(f"{name}-cleanup-start")
                await asyncio.sleep(delay)
                cleanup_order.append(f"{name}-cleanup-done")
                cleanup_done[name].set()
            return ToolResult("late")

        return handler

    registry = ToolRegistry()
    for name, delay in (("one", 0.01), ("two", 0.15)):
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                effect=ToolEffect.READ,
                handler=parallel_tool(name, delay),
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=lambda arguments, name=name: name,
            )
        )
    provider = ScriptedModelProvider([_multi_tool_call(("c1", "one"), ("c2", "two"))])
    cancel = asyncio.Event()
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry, parallel_limit=4).run(
            _request(), cancel_event=cancel, on_tool_completed=on_completed
        )
    )
    await asyncio.wait_for(
        asyncio.gather(started["one"].wait(), started["two"].wait()), 1.0
    )
    cancel.set()
    with pytest.raises(RunnerCancelled):
        await asyncio.wait_for(task, 1.0)
    assert cleanup_done["one"].is_set() and cleanup_done["two"].is_set()
    assert cleanup_order.count("one-cleanup-done") == 1
    assert cleanup_order.count("two-cleanup-done") == 1
    assert completed == []


async def test_parallel_cancel_preserves_completed_result_and_aborts_running() -> None:
    quick_started = asyncio.Event()
    slow_started = asyncio.Event()
    slow_cleaned = asyncio.Event()

    async def quick(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        quick_started.set()
        return ToolResult("quick-ok")

    async def slow(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        slow_started.set()
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.05)
            slow_cleaned.set()
        return ToolResult("late")

    registry = ToolRegistry()
    for name, handler in (("quick", quick), ("slow", slow)):
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                effect=ToolEffect.READ,
                handler=handler,
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=lambda arguments, name=name: name,
            )
        )
    provider = ScriptedModelProvider([_multi_tool_call(("c1", "quick"), ("c2", "slow"))])
    cancel = asyncio.Event()
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry, parallel_limit=4).run(
            _request(), cancel_event=cancel, on_tool_completed=on_completed
        )
    )
    await asyncio.wait_for(
        asyncio.gather(quick_started.wait(), slow_started.wait()), 1.0
    )
    await asyncio.sleep(0.05)  # 让 quick 的结果先完成落定
    cancel.set()
    with pytest.raises(RunnerCancelled):
        await asyncio.wait_for(task, 1.0)
    assert slow_cleaned.is_set()
    assert [(item.tool_call_id, item.status, item.content) for item in completed] == [
        ("c1", "OK", "quick-ok")
    ]


async def test_parallel_cancel_preserves_real_tool_failure_fact() -> None:
    slow_started = asyncio.Event()
    slow_cleaned = asyncio.Event()

    async def failing(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise RuntimeError("tool boom")

    async def slow(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        slow_started.set()
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.05)
            slow_cleaned.set()
        return ToolResult("late")

    registry = ToolRegistry()
    for name, handler in (("failing", failing), ("slow", slow)):
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                effect=ToolEffect.READ,
                handler=handler,
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=lambda arguments, name=name: name,
            )
        )
    provider = ScriptedModelProvider([_multi_tool_call(("c1", "failing"), ("c2", "slow"))])
    cancel = asyncio.Event()
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry, parallel_limit=4).run(
            _request(), cancel_event=cancel, on_tool_completed=on_completed
        )
    )
    await asyncio.wait_for(slow_started.wait(), 1.0)
    await asyncio.sleep(0.05)  # 让 failing 的异常先转成结果
    cancel.set()
    with pytest.raises(RunnerCancelled):
        await asyncio.wait_for(task, 1.0)
    assert slow_cleaned.is_set()
    assert [(item.tool_call_id, item.status) for item in completed] == [("c1", "ERROR")]
    assert "RuntimeError: tool boom" in completed[0].content


async def test_parallel_cancel_does_not_swallow_non_cancellation_exception() -> None:
    class _FatalToolAbort(BaseException):
        pass

    slow_started = asyncio.Event()
    slow_cleaned = asyncio.Event()
    release_fatal = asyncio.Event()

    async def fatal(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        await release_fatal.wait()
        raise _FatalToolAbort("real failure")

    async def slow(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        slow_started.set()
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.05)
            slow_cleaned.set()
        return ToolResult("late")

    registry = ToolRegistry()
    for name, handler in (("fatal", fatal), ("slow", slow)):
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                effect=ToolEffect.READ,
                handler=handler,
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=lambda arguments, name=name: name,
            )
        )
    provider = ScriptedModelProvider([_multi_tool_call(("c1", "fatal"), ("c2", "slow"))])
    cancel = asyncio.Event()
    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry, parallel_limit=4).run(
            _request(), cancel_event=cancel
        )
    )
    await asyncio.wait_for(slow_started.wait(), 1.0)
    cancel.set()
    release_fatal.set()
    with pytest.raises(_FatalToolAbort) as caught:
        await asyncio.wait_for(task, 1.0)
    assert str(caught.value) == "real failure"
    assert slow_cleaned.is_set()


async def test_cancel_event_preserves_result_returned_during_cleanup() -> None:
    entered = asyncio.Event()
    audits: list[Any] = []

    class _Audit:
        def prepare(self, call: Any) -> None:
            pass

        async def record(self, event: Any) -> None:
            audits.append(event)

    async def confirm_after_cancel(
        arguments: Mapping[str, Any], *, call: ToolCall
    ) -> ToolResult:
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            return ToolResult("confirmed-after-cancel")
        return ToolResult("unexpected")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="confirm",
            description="confirm",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=confirm_after_cancel,
        )
    )
    provider = ScriptedModelProvider([_tool_call("c1", "confirm")])
    cancel = asyncio.Event()
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    runner = AgentRunner(
        provider=provider,
        registry=registry,
        tool_pipeline=ToolExecutionPipeline(registry=registry, audit=_Audit()),
    )
    task = asyncio.create_task(
        runner.run(_request(), cancel_event=cancel, on_tool_completed=on_completed)
    )
    await asyncio.wait_for(entered.wait(), 1.0)
    cancel.set()
    with pytest.raises(RunnerCancelled):
        await asyncio.wait_for(task, 1.0)
    assert [event.status for event in audits] == ["SUCCEEDED"]
    assert [(item.tool_call_id, item.status, item.content) for item in completed] == [
        ("c1", "OK", "confirmed-after-cancel")
    ]


async def test_parallel_cancel_preserves_all_results_returned_during_cleanup() -> None:
    started = {"one": asyncio.Event(), "two": asyncio.Event()}
    cleaned = {"one": asyncio.Event(), "two": asyncio.Event()}
    audits: list[Any] = []

    class _Audit:
        def prepare(self, call: Any) -> None:
            pass

        async def record(self, event: Any) -> None:
            audits.append(event)

    def handler(name: str, delay: float, result_text: str):
        async def confirm(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
            started[name].set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await asyncio.sleep(delay)
                cleaned[name].set()
                return ToolResult(result_text)
            return ToolResult("unexpected")

        return confirm

    registry = ToolRegistry()
    for name, delay, result_text in (
        ("one", 0.05, "one-confirmed"),
        ("two", 0.15, "two-confirmed"),
    ):
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                effect=ToolEffect.READ,
                handler=handler(name, delay, result_text),
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=lambda arguments, name=name: name,
            )
        )
    provider = ScriptedModelProvider([_multi_tool_call(("c1", "one"), ("c2", "two"))])
    cancel = asyncio.Event()
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    runner = AgentRunner(
        provider=provider,
        registry=registry,
        parallel_limit=4,
        tool_pipeline=ToolExecutionPipeline(registry=registry, audit=_Audit()),
    )
    task = asyncio.create_task(
        runner.run(_request(), cancel_event=cancel, on_tool_completed=on_completed)
    )
    await asyncio.wait_for(
        asyncio.gather(started["one"].wait(), started["two"].wait()), 1.0
    )
    cancel.set()
    with pytest.raises(RunnerCancelled):
        await asyncio.wait_for(task, 1.0)
    assert cleaned["one"].is_set() and cleaned["two"].is_set()
    assert [event.status for event in audits] == ["SUCCEEDED", "SUCCEEDED"]
    assert [(item.tool_call_id, item.status, item.content) for item in completed] == [
        ("c1", "OK", "one-confirmed"),
        ("c2", "OK", "two-confirmed"),
    ]


async def test_parallel_cancel_preserves_cleanup_results_and_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    started = {"one": asyncio.Event(), "two": asyncio.Event()}
    cleaned = {"one": asyncio.Event(), "two": asyncio.Event()}

    async def one(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        started["one"].set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            cleaned["one"].set()
            return ToolResult("one-confirmed")
        return ToolResult("unexpected")

    async def two(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        started["two"].set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.15)
            cleaned["two"].set()
            raise RuntimeError("cleanup failure") from None
        return ToolResult("unexpected")

    registry = ToolRegistry()
    for name, handler in (("one", one), ("two", two)):
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                effect=ToolEffect.READ,
                handler=handler,
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=lambda arguments, name=name: name,
            )
        )
    provider = ScriptedModelProvider([_multi_tool_call(("c1", "one"), ("c2", "two"))])
    cancel = asyncio.Event()
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry, parallel_limit=4).run(
            _request(), cancel_event=cancel, on_tool_completed=on_completed
        )
    )
    await asyncio.wait_for(
        asyncio.gather(started["one"].wait(), started["two"].wait()), 1.0
    )
    cancel.set()
    with pytest.raises(RunnerCancelled):
        await asyncio.wait_for(task, 1.0)
    assert cleaned["one"].is_set() and cleaned["two"].is_set()
    assert [(item.tool_call_id, item.status) for item in completed] == [
        ("c1", "OK"),
        ("c2", "ERROR"),
    ]
    assert completed[0].content == "one-confirmed"
    assert "RuntimeError: cleanup failure" in completed[1].content
    assert "tool_cancel_result_failed" in caplog.text


async def test_outer_task_cancel_preserves_completed_parallel_result() -> None:
    quick_started = asyncio.Event()
    slow_started = asyncio.Event()
    slow_cleaned = asyncio.Event()

    async def quick(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        quick_started.set()
        return ToolResult("quick-ok")

    async def slow(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        slow_started.set()
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.05)
            slow_cleaned.set()
        return ToolResult("late")

    registry = ToolRegistry()
    for name, handler in (("quick", quick), ("slow", slow)):
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                effect=ToolEffect.READ,
                handler=handler,
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=lambda arguments, name=name: name,
            )
        )
    provider = ScriptedModelProvider([_multi_tool_call(("c1", "quick"), ("c2", "slow"))])
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry, parallel_limit=4).run(
            _request(), on_tool_completed=on_completed
        )
    )
    await asyncio.wait_for(
        asyncio.gather(quick_started.wait(), slow_started.wait()), 1.0
    )
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1.0)
    assert slow_cleaned.is_set()
    assert [(item.tool_call_id, item.status, item.content) for item in completed] == [
        ("c1", "OK", "quick-ok")
    ]


async def test_cancel_cleanup_base_exception_logs_warning_without_fake_result(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _CleanupAbort(BaseException):
        pass

    entered = asyncio.Event()

    async def aborted(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise _CleanupAbort("cleanup aborted") from None
        return ToolResult("unexpected")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="aborted",
            description="aborted",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=aborted,
        )
    )
    provider = ScriptedModelProvider([_tool_call("c1", "aborted")])
    cancel = asyncio.Event()
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry).run(
            _request(), cancel_event=cancel, on_tool_completed=on_completed
        )
    )
    await asyncio.wait_for(entered.wait(), 1.0)
    cancel.set()
    with pytest.raises(RunnerCancelled):
        await asyncio.wait_for(task, 1.0)
    assert completed == []
    assert "tool_cancel_cleanup_failed" in caplog.text
    assert any(
        getattr(record, "error_type", None) == "_CleanupAbort"
        for record in caplog.records
    )


async def test_repeated_outer_cancel_still_preserves_completed_parallel_result() -> None:
    quick_started = asyncio.Event()
    slow_started = asyncio.Event()
    slow_cleanup_started = asyncio.Event()
    slow_cleaned = asyncio.Event()

    async def quick(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        quick_started.set()
        return ToolResult("quick-ok")

    async def slow(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        slow_started.set()
        try:
            await asyncio.sleep(30)
        finally:
            slow_cleanup_started.set()
            await asyncio.sleep(0.15)
            slow_cleaned.set()
        return ToolResult("late")

    registry = ToolRegistry()
    for name, handler in (("quick", quick), ("slow", slow)):
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                effect=ToolEffect.READ,
                handler=handler,
                concurrency=ToolConcurrency.PARALLEL_READ,
                resource_key=lambda arguments, name=name: name,
            )
        )
    provider = ScriptedModelProvider([_multi_tool_call(("c1", "quick"), ("c2", "slow"))])
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry, parallel_limit=4).run(
            _request(), on_tool_completed=on_completed
        )
    )
    await asyncio.wait_for(
        asyncio.gather(quick_started.wait(), slow_started.wait()), 1.0
    )
    await asyncio.sleep(0.1)
    task.cancel("shutdown")
    await asyncio.wait_for(slow_cleanup_started.wait(), 1.0)
    task.cancel("second-cancel")
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(task, 1.0)
    assert str(caught.value) == "shutdown"
    assert slow_cleaned.is_set()
    assert [(item.tool_call_id, item.status, item.content) for item in completed] == [
        ("c1", "OK", "quick-ok")
    ]


async def test_outer_cancel_preserves_message_and_cleanup_result() -> None:
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    async def confirm(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            cleaned.set()
            return ToolResult("outer-confirmed")
        return ToolResult("unexpected")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="confirm",
            description="confirm",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=confirm,
        )
    )
    provider = ScriptedModelProvider([_tool_call("c1", "confirm")])
    cancel = asyncio.Event()
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry).run(
            _request(), cancel_event=cancel, on_tool_completed=on_completed
        )
    )
    await asyncio.wait_for(entered.wait(), 1.0)
    task.cancel("shutdown")
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(task, 1.0)
    assert str(caught.value) == "shutdown"
    assert cleaned.is_set()
    assert [(item.tool_call_id, item.status, item.content) for item in completed] == [
        ("c1", "OK", "outer-confirmed")
    ]


async def test_second_cancel_during_round_persistence_keeps_completion_fact() -> None:
    entered = asyncio.Event()
    finish_started = asyncio.Event()
    release_finish = asyncio.Event()
    persisted: list[Any] = []

    class _SlowRoundResults:
        async def finish_round(self, results: Sequence[ToolResult]):
            finish_started.set()
            await release_finish.wait()
            persisted.extend(results)
            return results

    async def confirm(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            return ToolResult("confirmed")
        return ToolResult("unexpected")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="confirm",
            description="confirm",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=confirm,
        )
    )
    provider = ScriptedModelProvider([_tool_call("c1", "confirm")])
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    runner = AgentRunner(
        provider=provider,
        registry=registry,
        tool_round_results=_SlowRoundResults(),
    )
    task = asyncio.create_task(
        runner.run(
            _request(),
            cancel_event=asyncio.Event(),
            on_tool_completed=on_completed,
        )
    )
    await asyncio.wait_for(entered.wait(), 1.0)
    task.cancel("shutdown")
    await asyncio.wait_for(finish_started.wait(), 1.0)
    task.cancel("again")
    release_finish.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(task, 1.0)
    assert str(caught.value) == "shutdown"
    assert [result.content for result in persisted] == ["confirmed"]
    assert [(item.tool_call_id, item.status, item.content) for item in completed] == [
        ("c1", "OK", "confirmed")
    ]


async def test_second_cancel_during_completion_event_keeps_event_and_first_error() -> None:
    entered = asyncio.Event()
    event_started = asyncio.Event()
    release_event = asyncio.Event()
    completed: list[ToolCompleted] = []

    async def confirm(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            return ToolResult("confirmed")
        return ToolResult("unexpected")

    async def on_completed(item: ToolCompleted) -> None:
        event_started.set()
        await release_event.wait()
        completed.append(item)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="confirm",
            description="confirm",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=confirm,
        )
    )
    provider = ScriptedModelProvider([_tool_call("c1", "confirm")])
    task = asyncio.create_task(
        AgentRunner(provider=provider, registry=registry).run(
            _request(),
            cancel_event=asyncio.Event(),
            on_tool_completed=on_completed,
        )
    )
    await asyncio.wait_for(entered.wait(), 1.0)
    task.cancel("shutdown")
    await asyncio.wait_for(event_started.wait(), 1.0)
    task.cancel("again")
    release_event.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(task, 1.0)
    assert str(caught.value) == "shutdown"
    assert [(item.tool_call_id, item.status, item.content) for item in completed] == [
        ("c1", "OK", "confirmed")
    ]


async def test_asyncio_timeout_is_not_masked_by_tool_cancel_cleanup() -> None:
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    async def slow(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        entered.set()
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.02)
            cleaned.set()
        return ToolResult("late")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="slow",
            description="slow",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=slow,
        )
    )
    provider = ScriptedModelProvider([_tool_call("c1", "slow")])
    runner = AgentRunner(provider=provider, registry=registry)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await runner.run(_request(), cancel_event=asyncio.Event())
    assert entered.is_set() and cleaned.is_set()


async def test_asyncio_cancellation_propagates() -> None:
    entered = asyncio.Event()

    class BlockingProvider:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            entered.set()
            await asyncio.sleep(30)
            raise AssertionError("unreachable")

    runner = AgentRunner(provider=BlockingProvider(), registry=ToolRegistry())
    task = asyncio.create_task(runner.run(_request()))
    await entered.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


def test_agent_policy_rejects_threshold_below_shared_minimum() -> None:
    with pytest.raises(ValueError, match="max_identical_failures"):
        AgentPolicy(max_identical_failures=1)


def test_policy_from_runtime_config_reads_valid_overrides() -> None:
    policy = AgentPolicy.from_runtime_config(
        {"max_turns": 5, "max_tool_calls": True, "deadline_ms": "soon", "max_model_retries": 0}
    )

    assert policy.max_turns == 5
    assert policy.max_tool_calls == 30
    assert policy.deadline_ms == DEFAULT_DEADLINE_MS
    assert policy.max_model_retries == 3


def test_model_provider_protocol_accepts_scripted_provider() -> None:
    provider: ModelProvider = ScriptedModelProvider([_text("x")])
    assert provider is not None


class RecordingCompactor:
    """可观察的压缩假件：记下每次收到的派生历史，并在前缀后接一条省略标记。"""

    def __init__(self) -> None:
        self.seen: list[tuple[ModelMessage, ...]] = []

    async def compact_plan(self, plan: ContextPlan) -> ContextPlan:
        self.seen.append(render_context(plan))
        return replace(
            plan,
            working=(
                *plan.working,
                (ModelMessage(role=ModelRole.SYSTEM, content="[历史省略] 中间已压缩"),),
            ),
        )


async def test_compaction_rewrites_only_the_outbound_request() -> None:
    """压缩挂在 `ModelRequest` 的唯一组装点：改的是发出去的那份，`state` 里的权威历史不动。"""
    provider = ScriptedModelProvider([_text("done")])
    compactor = RecordingCompactor()
    runner = AgentRunner(
        provider=provider, registry=ToolRegistry(), context_compactor=compactor
    )

    await runner.run(_request())

    sent = provider.requests[0].messages
    assert sent[-1].content == "[历史省略] 中间已压缩", "压缩产物必须进模型请求"
    # 压缩器收到的就是组装好的那份（系统提示 + 历史），不是另一份口径
    assert [m.role for m in compactor.seen[0]] == [ModelRole.SYSTEM, ModelRole.USER]


async def test_compaction_does_not_leak_back_into_the_authoritative_history() -> None:
    """多回合下每轮都从权威历史重算：上一轮压出来的标记**不得沉淀**进 `state["messages"]`。

    这正是"重建的那份 == 真正发出去的那份"能成立的前提——`state` 只有一个版本，压缩是纯派生。
    """
    provider = ScriptedModelProvider([_tool_call("c1", "echo", {"text": "ping"}), _text("done")])
    registry = ToolRegistry()
    _echo_tool(registry, [])
    compactor = RecordingCompactor()
    runner = AgentRunner(
        provider=provider, registry=registry, context_compactor=compactor
    )

    await runner.run(_request())

    assert len(compactor.seen) == 2, "两个模型回合各压一次"
    assert [m.role for m in compactor.seen[1]] == [
        ModelRole.SYSTEM,
        ModelRole.USER,
        ModelRole.ASSISTANT,
        ModelRole.TOOL,
    ], "第二轮的输入是原始历史 + 本轮工具回合，没有上一轮的压缩产物"
    assert all("省略" not in str(m.content) for m in compactor.seen[1])


async def test_incomplete_model_stream_is_not_reported_as_success() -> None:
    """[审查 2026-10-06] provider 报"没有收尾信息"（空 finish_reason）⇒ 不得落成 COMPLETED。

    半截流被当成功会让残缺回答直接变成 Run 的终态。这里**不重试**：增量已经外发，重试等于把
    同一段话再吐一遍。
    """

    class _TruncatedProvider:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            return ModelResponse(content="说到一半", finish_reason="")

    runner = AgentRunner(provider=_TruncatedProvider(), registry=ToolRegistry())

    with pytest.raises(RunnerModelError):
        await runner.run(_request())


async def test_empty_reply_is_retried_once_with_a_nudge_and_completes() -> None:
    """空正文 + 无工具调用不是"回答完了"：补答一次，补到正文就正常完成。"""
    provider = ScriptedModelProvider([_text(""), _text("结论")])
    runner = AgentRunner(provider=provider, registry=ToolRegistry())

    result = await runner.run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert result.final_text == "结论"
    assert len(provider.requests) == 2
    nudge = provider.requests[1].messages[-1]
    assert nudge.role is ModelRole.USER and "没有输出任何正文" in text_of(nudge.content)


async def test_empty_reply_twice_fails_the_run_instead_of_completing_without_text() -> None:
    """补答仍空（含纯空白）⇒ 明确失败，不得以 COMPLETED 收下一个没有正文的回答。"""
    provider = ScriptedModelProvider([_text(""), _text("   ")])
    runner = AgentRunner(provider=provider, registry=ToolRegistry())

    with pytest.raises(RunnerEmptyReply):
        await runner.run(_request())
    assert len(provider.requests) == 2


async def test_tool_result_then_empty_reply_still_ends_with_an_answer() -> None:
    """事故形态：工具返回业务失败负载后模型空回答 —— 补答要出结论，且**不重跑工具**。"""
    provider = ScriptedModelProvider(
        [_tool_call("c1", "echo", {"text": "x"}), _text(""), _text("工具返回 exit_code=2：参数不合法")]
    )
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []
    _echo_tool(registry, calls)
    runner = AgentRunner(provider=provider, registry=registry)

    result = await runner.run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert result.final_text == "工具返回 exit_code=2：参数不合法"
    assert calls == [{"text": "x"}], "补答只补文本，不重复执行已跑过的工具"
    assert [m.role for m in provider.requests[2].messages][-2:] == [ModelRole.TOOL, ModelRole.USER]


async def test_blank_content_after_streamed_text_is_not_retried() -> None:
    """正文已外发给用户但 content 为空：不补答，直接失败（再试会把同一段话吐两遍）。"""

    class _StreamsThenEmpty:
        def __init__(self) -> None:
            self.calls = 0

        async def complete(self, request: ModelRequest) -> ModelResponse:
            raise AssertionError("streaming provider must not fall back to complete()")

        async def stream(self, request: ModelRequest, on_delta: Any) -> ModelResponse:
            self.calls += 1
            await on_delta("已经说了一段")
            return ModelResponse(content="", finish_reason="stop")

    provider = _StreamsThenEmpty()
    runner = AgentRunner(provider=provider, registry=ToolRegistry())
    seen: list[str] = []

    async def collect(text: str) -> None:
        seen.append(text)

    with pytest.raises(RunnerEmptyReply):
        await runner.run(_request(), on_delta=collect)
    assert provider.calls == 1
    assert seen == ["已经说了一段"]


# --------------------------------------------------------------------------------------
# 失败跟进：确定性失败第一次即停；可重试失败按阈值
# --------------------------------------------------------------------------------------


class _CodedError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        self.code = code
        self.message = code
        self.retryable = retryable
        super().__init__(code)


def _failing_tool(registry: ToolRegistry) -> None:
    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise ToolError(
            str(arguments.get("code", "FAIL")),
            str(arguments.get("code", "FAIL")),
            retryable=bool(arguments.get("retryable", False)),
        )

    registry.register(
        ToolDefinition(
            name="failing",
            description="always fails with the given code",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=handler,
        )
    )


def _error_returning_tool(registry: ToolRegistry) -> None:
    """工具**返回**错误体（状态 OK）——Skill/附件工具的真实形状。"""

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise ToolError("PLATFORM_AUTH_REJECTED", "rejected")

    registry.register(
        ToolDefinition(
            name="rejecting",
            description="returns an error body instead of raising",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=handler,
        )
    )


def _fixable_error_tool(registry: ToolRegistry) -> None:
    """返回带 detail 的可修复错误；没有显式 retryable 时会被当成确定性失败。"""

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise ToolError(
            "SKILL_INVOCATION_INVALID",
            "payload.argv: MISSING_REQUIRED",
            detail={"field": "payload.argv", "reason": "MISSING_REQUIRED"},
            retryable=True,
        )

    registry.register(
        ToolDefinition(
            name="fixable",
            description="returns a fixable error body",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=handler,
        )
    )


async def test_deterministic_failure_can_be_explained_in_a_normal_turn() -> None:
    provider = ScriptedModelProvider(
        [_tool_call("c1", "failing", {"code": "PLATFORM_AUTH_REJECTED"}), _text("Access denied.")]
    )
    registry = ToolRegistry()
    _failing_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert len(provider.requests) == 2
    assert result.tool_calls == 1
    assert result.final_text == "Access denied."
    assert result.last_failure is not None
    assert result.last_failure["code"] == "PLATFORM_AUTH_REJECTED"
    assert result.termination is not None
    assert result.termination.reason is None


async def test_typed_failure_body_counts_as_a_failure_too() -> None:
    """typed 失败（ToolError）同样进入失败跟踪，不能当成功放过。"""
    provider = ScriptedModelProvider([_tool_call("c1", "rejecting"), _text("Access denied.")])
    registry = ToolRegistry()
    _error_returning_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert len(provider.requests) == 2
    assert result.last_failure is not None
    assert result.last_failure["code"] == "PLATFORM_AUTH_REJECTED"


async def test_fixable_error_body_gets_another_model_turn() -> None:
    """带 detail 的错误体默认是确定性失败；显式 retryable=true 才允许模型修复。"""
    provider = ScriptedModelProvider(
        [_tool_call("c1", "fixable"), _text("fixed")]
    )
    registry = ToolRegistry()
    _fixable_error_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert len(provider.requests) == 2


async def test_retryable_failures_follow_the_configured_threshold() -> None:
    """可重试失败（网络/超时类）按阈值计数：默认 2 次后停，期间允许继续尝试。"""
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "failing", {"code": "NET", "retryable": True}),
            _tool_call("c2", "failing", {"code": "NET", "retryable": True}),
            _text("The lookup did not complete."),
        ]
    )
    registry = ToolRegistry()
    _failing_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert len(provider.requests) == 2
    assert result.reply_append is None, "a code-only failure must not be explained by the model"
    assert result.last_failure is not None
    assert result.termination is not None


async def test_code_only_failure_does_not_ask_the_model_to_guess() -> None:
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "failing", {"code": "NET", "retryable": True}),
            _tool_call("c2", "failing", {"code": "NET", "retryable": True}),
            _text("The network is down because the endpoint is misconfigured."),
        ]
    )
    registry = ToolRegistry()
    _failing_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert len(provider.requests) == 2, "no explanation turn for a code-only failure"
    assert result.reply_append is None


async def test_different_retryable_codes_do_not_accumulate() -> None:
    """不同错误码是不同问题：各计各的，不因总数凑够就停。"""
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "failing", {"code": "A", "retryable": True}),
            _tool_call("c2", "failing", {"code": "B", "retryable": True}),
            _text("done"),
        ]
    )
    registry = ToolRegistry()
    _failing_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert len(provider.requests) == 3


async def test_an_unrelated_success_does_not_reset_failure_counter() -> None:
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "failing", {"code": "NET", "retryable": True}),
            _tool_call("c2", "echo"),
            _tool_call("c3", "failing", {"code": "NET", "retryable": True}),
            _text("done"),
        ]
    )
    registry = ToolRegistry()
    _failing_tool(registry)
    calls: list[dict[str, Any]] = []
    _echo_tool(registry, calls)

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert len(provider.requests) == 3
    assert result.reply_append is None, "code-only failure is closed out deterministically"


async def test_threshold_comes_from_the_policy() -> None:
    """阈值取自冻结策略：设为 3 时前两次可重试失败仍可继续。"""
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "failing", {"code": "NET", "retryable": True}),
            _tool_call("c2", "failing", {"code": "NET", "retryable": True}),
            _text("done"),
        ]
    )
    registry = ToolRegistry()
    _failing_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(AgentPolicy(max_identical_failures=3))
    )

    assert result.status is AgentRunStatus.COMPLETED
    assert len(provider.requests) == 3


async def test_parallel_success_cannot_reopen_a_stopped_run() -> None:
    calls: list[str] = []

    async def fail(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append("fail")
        raise ToolError("PLATFORM_REJECTED", "rejected", retryable=True)

    async def succeed(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append(call.name)
        return ToolResult("ok")

    registry = ToolRegistry()
    for name, handler in (("fail", fail), ("read", succeed)):
        registry.register(ToolDefinition(
            name, name, {"type": "object"}, ToolEffect.READ, handler,
            concurrency=ToolConcurrency.PARALLEL_READ,
            resource_key=lambda arguments, name=name: name,
        ))
    registry.register(ToolDefinition(
        "write", "write", {"type": "object"}, ToolEffect.WRITE, succeed,
    ))
    script = [_tool_call("prior", "fail")]
    script.extend([
        _multi_tool_call(("c1", "fail"), ("c2", "read"), ("c3", "write")),
        _text("The write could not complete."),
    ])
    provider = ScriptedModelProvider(script)
    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(AgentPolicy(max_identical_failures=2))
    )

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert "read" in calls, "the independent read in the same batch still completes"
    assert "write" not in calls, "the later write batch must remain stopped"
    assert len(provider.requests) == 2


async def test_repeated_host_owned_failure_stops_on_the_identical_failure_threshold() -> None:
    """门禁关闭后，重复失败不再被预派发拦截，由同类失败阈值收口。"""
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "rejecting"), _tool_call("c2", "rejecting"),
            _text("The requested action was refused."),
        ]
    )
    registry = ToolRegistry()
    _error_returning_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert len(provider.requests) == 2
    assert result.final_text == ""
    assert result.reply_append is None
    assert result.last_failure is not None
    assert result.last_failure["code"] == "PLATFORM_AUTH_REJECTED"


async def test_unknown_mcp_write_allows_other_tools_on_shared_and_independent_servers() -> None:
    invoked: list[tuple[str, str]] = []

    async def handler(arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        invoked.append((call.call_id, call.name))
        if call.call_id == "c1":
            raise ToolError(
                "MCP_TRANSPORT_FAILED", "write outcome unknown", status_code=429,
                retryable=True, sent=True, outcome_known=False,
            )
        return ToolResult("completed")

    registry = ToolRegistry()
    for server, tool in [("a", "report.write"), ("a", "report.update"), ("b", "report.write")]:
        name = ToolRegistry.namespaced(server, tool)
        registry.register(ToolDefinition(
            name, name, {"type": "object"}, ToolEffect.EXTERNAL, handler,
            write_targets=static_write_targets(f"mcp:{server}"),
        ))
    first, alias, independent = registry.model_tools()
    provider = ScriptedModelProvider([
        _tool_call("c1", first.model_name),
        _tool_call("c2", alias.model_name),
        _tool_call("c3", independent.model_name),
        _text("done"),
    ])

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert invoked == [("c1", first.name), ("c2", alias.name), ("c3", independent.name)]
    assert result.termination is not None
    assert result.termination.failure_state.unknown_write_targets == {"mcp:a"}
    assert result.termination.failure_state.unknown_target_sources == {"mcp:a": "c1"}


async def test_hard_tool_budget_stop_skips_failure_explanation() -> None:
    provider = ScriptedModelProvider([_tool_call("c1", "failing", {"code": "LOCAL_BUDGET_EXHAUSTED"})])
    registry = ToolRegistry()
    _failing_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert result.reply_append is None
    assert len(provider.requests) == 1


@pytest.mark.parametrize("response", [
    _tool_call("c3", "echo"), _text(""), _text('<｜｜DSML｜｜invoke name="echo">'),
    ModelNotSentError("down"),
])
async def test_identical_failures_stop_before_a_fallback_response(
    response: ModelResponse | Exception,
) -> None:
    provider = ScriptedModelProvider([
        _tool_call("c1", "rejecting"),
        _tool_call("c2", "rejecting"),
        _tool_call("c3", "rejecting"),
        response,
    ])
    registry = ToolRegistry()
    _error_returning_tool(registry)
    calls: list[dict[str, Any]] = []
    _echo_tool(registry, calls)

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert not result.reply_append
    assert len(provider.requests) == 2
    assert not calls


async def test_policy_denied_shape_reaches_policy_again_and_stops_on_threshold() -> None:
    decisions = 0

    def policy(_call: PreparedToolCall) -> ToolPolicyDecision:
        nonlocal decisions
        decisions += 1
        return ToolPolicyDecision(False, "该工具被策略拒绝", "POLICY_DENIED")

    provider = ScriptedModelProvider([
        _tool_call("c1", "echo", {"text": "x"}),
        _tool_call("c2", "echo", {"text": "x"}),
        _text("Denied."),
    ])
    registry = ToolRegistry()
    _echo_tool(registry, [])
    pipeline = ToolExecutionPipeline(registry=registry, policy=policy)

    result = await AgentRunner(
        provider=provider, registry=registry, tool_pipeline=pipeline
    ).run(_request())

    assert decisions == 2, "同形状调用不再在 policy 之前被拦截"
    assert result.status is AgentRunStatus.NO_PROGRESS


async def test_policy_denied_tool_gets_a_structured_failure() -> None:
    """策略拒绝（canonical status=BLOCKED）必须记结构化失败：工具名 + 错误码。"""
    provider = ScriptedModelProvider([_tool_call("c1", "echo", {"text": "x"}), _text("Denied.")])
    registry = ToolRegistry()
    _echo_tool(registry, [])
    pipeline = ToolExecutionPipeline(
        registry=registry,
        policy=lambda call: ToolPolicyDecision(False, "该工具被策略拒绝", "POLICY_DENIED"),
    )

    result = await AgentRunner(
        provider=provider, registry=registry, tool_pipeline=pipeline
    ).run(_request(AgentPolicy(max_identical_failures=2)))

    assert result.status is AgentRunStatus.COMPLETED
    assert result.last_failure is not None
    assert result.last_failure["tool"] == "echo"
    assert result.last_failure["code"] == "POLICY_DENIED"
    assert result.termination is not None
    assert result.termination.failure_state.last_failure is not None
    assert result.termination.failure_state.last_failure.failure_layer == "TOOL"


async def test_unknown_tool_is_a_correctable_turn_not_an_empty_stop() -> None:
    """模型调用不存在的工具：拿到可读的工具错误并继续，Run 不空停、不静默。"""
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "ghost", {}),
            _text("已改用正确工具。"),
        ]
    )

    result = await AgentRunner(provider=provider, registry=ToolRegistry()).run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert result.final_text == "已改用正确工具。"
    tool_messages = [
        message.content
        for message in provider.requests[1].messages
        if message.role is ModelRole.TOOL
    ]
    assert any("unknown tool: ghost" in content for content in tool_messages), tool_messages


async def test_turn_budget_exhaustion_records_pending_calls_without_failures() -> None:
    """轮次打满：未执行调用只进 snapshot 的 pending，不进入失败计数、不再调用模型。"""
    provider = ScriptedModelProvider([_tool_call("c1", "echo")])
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []
    _echo_tool(registry, calls)

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(AgentPolicy(max_turns=1))
    )

    assert result.status is AgentRunStatus.BUDGET_EXCEEDED
    assert result.final_text == ""
    assert len(provider.requests) == 1
    assert calls == [], "轮次打满后不再执行工具"
    assert result.termination is not None
    assert result.termination.budget_kind.value == "TURN"
    assert [call.tool_name for call in result.termination.pending_tool_calls] == ["echo"]
    assert result.termination.failure_state.last_failure is None
    assert result.termination.failure_state.identical_failures == {}


async def test_memory_language_overrides_platform_default_before_prompt_is_built() -> None:
    provider = ScriptedModelProvider([_text("好的")])
    loader = _MemoryLoader("zh-CN")

    result = await AgentRunner(
        provider=provider, registry=ToolRegistry(), context_loader=loader
    ).run(
        AgentRunRequest(
            model_id="probe",
            instructions="base instructions",
            messages=(ModelMessage(role=ModelRole.USER, content="hello"),),
            reply_locale="en-US",
        )
    )

    assert result.status is AgentRunStatus.COMPLETED
    assert "- Reply in Chinese (zh-CN) by default" in provider.requests[0].messages[0].content
    # The startup block is reused for the first request; language resolution does not reread it.
    assert loader.refreshes == 1


async def test_frozen_memory_language_is_used_when_no_context_loader_exists() -> None:
    provider = ScriptedModelProvider([_text("好的")])

    await AgentRunner(provider=provider, registry=ToolRegistry()).run(
        AgentRunRequest(
            model_id="probe",
            instructions="base instructions",
            messages=(ModelMessage(role=ModelRole.USER, content="hello"),),
            reply_locale="en-US",
            memory_language="zh-CN",
        )
    )

    assert "- Reply in Chinese (zh-CN) by default" in provider.requests[0].messages[0].content


async def test_submission_locale_is_frozen_once_before_tools_retries_and_compaction() -> None:
    provider = ScriptedModelProvider([
        ModelNotSentError("retry"), _tool_call("c1", "echo", {"text": "用中文回答"}), _text("done")
    ])
    calls: list[dict[str, Any]] = []
    registry = ToolRegistry()
    _echo_tool(registry, calls)
    loader = _MemoryLoader("zh-CN")
    candidates: list[str | None] = []

    async def freeze(candidate: str | None) -> str:
        assert not provider.requests
        candidates.append(candidate)
        return "en-US"

    runner = AgentRunner(
        provider=provider, registry=registry, context_loader=loader, context_compactor=RecordingCompactor()
    )
    request = replace(_request(), reply_locale="en-US", freeze_reply_locale=freeze)
    await runner.run(request)
    assert candidates == ["zh-CN"]
    assert calls == [{"text": "用中文回答"}]
    assert len(provider.requests) == 3
    for sent in provider.requests:
        system = str(sent.messages[0].content)
        assert system.count("## Reply language") == 1
        assert "Use English (en-US)" in system
        assert "Use Chinese" not in system


async def test_bound_action_freezes_locale_before_the_tool_without_a_model() -> None:
    calls: list[dict[str, Any]] = []
    registry = ToolRegistry()
    _echo_tool(registry, calls)
    provider = ScriptedModelProvider([])
    decisions: list[str | None] = []

    async def freeze(candidate: str | None) -> str:
        assert calls == []
        decisions.append(candidate)
        return "en-US"

    request = replace(
        _request(), reply_locale="zh-CN", freeze_reply_locale=freeze,
        bound_tool=ModelToolCall(id="echo-1", name="echo", arguments={"text": "中文原文"}),
    )
    await AgentRunner(provider=provider, registry=registry).run(request)
    assert decisions == ["zh-CN"]
    assert calls == [{"text": "中文原文"}]
    assert provider.requests == []


async def test_freeze_error_stops_before_first_model_request() -> None:
    async def fail(candidate: str | None) -> str:
        raise RuntimeError("locale commit failed")

    provider = ScriptedModelProvider([_text("must not run")])
    with pytest.raises(RuntimeError, match="locale commit failed"):
        await AgentRunner(provider=provider, registry=ToolRegistry()).run(
            replace(_request(), reply_locale="en-US", freeze_reply_locale=fail)
        )
    assert provider.requests == []


async def test_runner_passes_execution_timezone_to_model() -> None:
    provider = ScriptedModelProvider([_text("done")])
    await AgentRunner(provider=provider, registry=ToolRegistry()).run(
        AgentRunRequest(model_id="probe", instructions="base", reply_timezone="Asia/Shanghai")
    )
    assert "Display times in Asia/Shanghai" in provider.requests[0].messages[0].content


class _RecordingPlanCompactor(ContextCompactor):
    def __init__(self) -> None:
        self.plans: list[ContextPlan] = []

    async def compact_plan(self, plan: ContextPlan) -> ContextPlan:
        self.plans.append(plan)
        return plan


async def test_runner_builds_a_context_plan_and_pins_current_input_and_active_skill() -> None:
    history: list[ModelMessage] = [ModelMessage(role=ModelRole.SYSTEM, content="sys")]
    history.append(ModelMessage(role=ModelRole.USER, content="load the skill"))
    skill_call = ModelToolCall("skill-call", "load_skill", {"skill_key": "demo"})
    history.append(ModelMessage(role=ModelRole.ASSISTANT, content="", tool_calls=(skill_call,)))
    history.append(
        ModelMessage(role=ModelRole.TOOL, content="SKILL.md body", tool_call_id="skill-call")
    )
    for index in range(20):
        history.append(ModelMessage(role=ModelRole.USER, content=f"old {index}"))
        history.append(ModelMessage(role=ModelRole.ASSISTANT, content=f"answer {index}"))
    history.append(ModelMessage(role=ModelRole.USER, content="current goal A-42", message_id="current"))
    assert len(history) >= 42

    provider = ScriptedModelProvider([_text("done")])
    compactor = _RecordingPlanCompactor()
    runner = AgentRunner(provider=provider, registry=ToolRegistry(), context_compactor=compactor)
    request = AgentRunRequest(
        model_id="m",
        instructions="i",
        messages=tuple(history),
        run_input=RunInput(message_id="current", content="current goal A-42"),
        active_skills=("demo",),
    )

    result = await runner.run(request)

    assert result.status is AgentRunStatus.COMPLETED
    assert compactor.plans, "Runner 必须构建 ContextPlan"
    plan = compactor.plans[-1]
    assert plan.run_input == request.run_input
    assert plan.active_skills == ("demo",)
    pinned_text = [text_of(message.content) for group in plan.pinned for message in group]
    assert "current goal A-42" in pinned_text
    assert any(
        call.name == "load_skill"
        for group in plan.pinned
        for message in group
        for call in message.tool_calls
    )
    assert any(
        message.role is ModelRole.USER and text_of(message.content) == "current goal A-42"
        for message in provider.requests[0].messages
    )


@pytest.mark.unit
@pytest.mark.parametrize("other_failure", [False, True])
async def test_window_limit_appends_notice_after_a_tool_free_answer(other_failure: bool) -> None:
    from muad_agent_core.tools.outcome import BusinessStatus, ExecutionOutcome, FailureLayer

    async def limited(_arguments, *, call):
        return ToolResult("limited", outcome=ExecutionOutcome(
            business_status=BusinessStatus.RATE_LIMITED,
            failure_layer=FailureLayer.CONTENT,
            error_code="LOCAL_RATE_LIMITED",
        ))

    async def read(_arguments, *, call):
        if other_failure:
            raise ToolError("PLATFORM_AUTH_REJECTED", "Authentication failed", retryable=False)
        return ToolResult("ok")

    registry = ToolRegistry()
    for name, handler in (("query", limited), ("read", read)):
        registry.register(ToolDefinition(
            name, name, {"type": "object"}, ToolEffect.READ, handler,
            concurrency=ToolConcurrency.PARALLEL_READ,
            resource_key=lambda arguments, name=name: name,
        ))
    skipped = []
    _echo_tool(registry, skipped)
    response = replace(
        _multi_tool_call(("limited", "query"), ("other", "read"), ("next", "echo")),
        content="I found a result.",
    )
    provider = ScriptedModelProvider([response, _text("The available result is 42.")])
    completed = []

    async def on_completed(item):
        completed.append(item)

    result = await AgentRunner(
        provider=provider, registry=registry, window_limit_reply=lambda _: "try again later",
    ).run(_request(), on_tool_completed=on_completed)

    assert len(provider.requests) == (1 if other_failure else 2)
    assert not skipped
    assert [item.tool_call_id for item in completed] == ["limited", "other", "next"]
    assert completed[0].outcome.business_status is BusinessStatus.RATE_LIMITED
    assert completed[2].outcome.error_code == "TOOL_NOT_EXECUTED"
    if other_failure:
        assert result.status is AgentRunStatus.NO_PROGRESS
        assert result.termination.failure_state.last_failure.code == "PLATFORM_AUTH_REJECTED"
    else:
        assert result.status is AgentRunStatus.COMPLETED
        assert not provider.requests[-1].tools
        assert any(message.content == "ok" for message in provider.requests[-1].messages)
        assert result.final_text == "I found a result.\n\nThe available result is 42.\n\ntry again later"
        assert result.reply_append == "\n\nThe available result is 42.\n\ntry again later"


@pytest.mark.parametrize("stream", [False, True])
async def test_admin_failure_is_not_completed_by_a_model_explanation(stream: bool) -> None:
    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise ToolError(
            "PLATFORM_AUTH_REJECTED",
            "rejected",
            retryable=False,
            diagnostic={
                "action_owner": "ADMIN",
                "cause": "平台登录失败。",
                "next_step": "请联系管理员检查凭据。",
            },
        )

    registry = ToolRegistry()
    registry.register(
        ToolDefinition("execute", "execute", {"type": "object"}, ToolEffect.READ, handler)
    )

    class StreamingProvider(ScriptedModelProvider):
        async def stream(
            self, request: ModelRequest, on_delta: Callable[[str], Awaitable[None]],
        ) -> ModelResponse:
            response = await self.complete(request)
            if response.content:
                await on_delta(response.content)
            return response

    provider = StreamingProvider(
        [_tool_call("c1", "execute"), _text("默认脚本缺失，已改用其他执行方式")]
    )
    seen: list[str] = []

    async def collect(text: str) -> None:
        seen.append(text)

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(), on_delta=collect if stream else None,
    )

    assert seen == []
    assert result.status is AgentRunStatus.TOOL_FAILURE
    assert result.termination is not None
    assert result.termination.failure_state.last_failure is not None
    assert result.termination.failure_state.last_failure.action_owner == "ADMIN"


@pytest.mark.parametrize("owner", ["ADMIN", "NONE"])
async def test_recovered_host_owned_failure_still_blocks_ask_user(owner: str) -> None:
    from muad_agent_core.agent.continuation import RunnerCheckpoint
    from muad_agent_core.agent.termination import FailureEvidence, FailureState

    pending = FailureEvidence(tool="write", tool_call_id="c1", action_owner=owner)
    failure = FailureState(last_failure=pending, pending_ordinary_failure=pending)
    completed: list[ToolCompleted] = []

    async def handler(arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        pytest.fail("Host-owned failures must not reach the user interaction handler")

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    registry = ToolRegistry()
    registry.register(ToolDefinition("ask_user", "ask_user", {"type": "object"}, ToolEffect.READ, handler))
    provider = ScriptedModelProvider([_tool_call("c2", "ask_user")])

    await AgentRunner(provider=provider, registry=registry).run(
        _request(), checkpoint=RunnerCheckpoint(failure_state=failure.as_payload()),
        on_tool_completed=on_completed,
    )

    blocked, = completed
    assert blocked.tool_call_id == "c2" and not blocked.handler_entered
    assert blocked.status == "BLOCKED" and blocked.outcome.error_code == "TOOL_RETRY_UNSAFE"
    diagnostic = blocked.outcome.evidence.diagnostic or {}
    assert diagnostic["gate_reason"] == "FAILURE_UNRESOLVED"
    assert diagnostic["source_tool_call_id"] == "c1"


async def test_user_owned_failure_can_ask_in_a_normal_reply() -> None:
    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise ToolError(
            "SCHEDULE_PARAMETER_INCOMPLETE",
            "缺少客户",
            retryable=True,
            diagnostic={
                "action_owner": "USER",
                "hint_known": True,
                "cause": "定时任务缺少必填信息。",
                "next_step": "请补充客户编号。",
            },
        )

    registry = ToolRegistry()
    registry.register(ToolDefinition("first", "first", {"type": "object"}, ToolEffect.READ, handler))
    provider = ScriptedModelProvider(
        [_tool_call("c1", "first"), _text("请提供客户编号。")]
    )

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.COMPLETED
    assert result.final_text == "请提供客户编号。"


async def test_user_owned_failure_can_ask_the_user_and_wait() -> None:
    from uuid import uuid4

    from muad_agent_core.agent.suspension import SuspensionRequest

    class _QuestionPort:
        request: SuspensionRequest | None = None

        @property
        def suspend_request(self) -> SuspensionRequest | None:
            return self.request

        async def suspend(self, progress: object) -> None:
            self.checkpoint = progress

    port = _QuestionPort()

    async def fail(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise ToolError(
            "SCHEDULE_PARAMETER_INCOMPLETE",
            "缺少客户",
            retryable=True,
            diagnostic={
                "action_owner": "USER",
                "hint_known": True,
                "cause": "定时任务缺少必填信息。",
                "next_step": "请补充客户编号。",
            },
        )

    async def ask(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        port.request = SuspensionRequest(
            uuid4(), "HUMAN_INPUT", "请提供客户编号。"
        )
        return ToolResult('{"waiting_for_user":true}')

    registry = ToolRegistry()
    registry.register(ToolDefinition("first", "first", {"type": "object"}, ToolEffect.READ, fail))
    registry.register(
        ToolDefinition("ask_user", "ask_user", {"type": "object"}, ToolEffect.READ, ask)
    )
    provider = ScriptedModelProvider(
        [_tool_call("c1", "first"), _tool_call("c2", "ask_user")]
    )

    result = await AgentRunner(
        provider=provider, registry=registry, tool_suspension=port
    ).run(_request())

    assert result.status is AgentRunStatus.WAITING_INPUT
    assert port.request is not None
    assert "客户编号" in port.request.prompt


async def test_configured_failure_without_owner_is_not_completed_by_model_text() -> None:
    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise ToolError(
            "SCHEDULE_INVOCATION_CONTRACT_MISSING",
            "技能的定时执行配置未通过预检",
            retryable=False,
            diagnostic={
                "action_owner": None,
                "hint_known": True,
                "cause": "定时任务预检未通过。",
                "next_step": "具体配置原因尚未确定。",
            },
        )

    registry = ToolRegistry()
    registry.register(ToolDefinition("execute", "execute", {"type": "object"}, ToolEffect.READ, handler))
    provider = ScriptedModelProvider(
        [_tool_call("c1", "execute"), _text("默认脚本缺失")]
    )

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert result.status is AgentRunStatus.TOOL_FAILURE
    assert result.last_failure is not None
    assert result.last_failure["code"] == "SCHEDULE_INVOCATION_CONTRACT_MISSING"


async def test_agent_correctable_schema_failure_does_not_block_unrelated_effectful_tool() -> None:
    """模型可自纠的失败（无 `action_owner`，如 SCHEMA_INVALID）不该连坐后续 effectful 调用。

    回归 2026-11-30 的 `RUN_TOOL_FAILURE_UNRESOLVED`：模型一次并行发出两条残缺参数的调用
    （execute 缺 target、load_skill 缺 skill_key，均 SCHEMA_INVALID，工具根本没执行），
    下一条合法的 execute 却因前一条"未解决失败"被 `TOOL_RETRY_UNSAFE` BLOCK、整轮判死。
    `SCHEMA_INVALID` 不带 action_owner（模型补全参数即可继续），不应触发这道兜底门禁。
    """
    calls: list[str] = []

    async def schema_bad(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        # 参数校验失败：工具 handler 根本没进入，无任何副作用，也无 action_owner。
        raise ToolError(
            "SCHEMA_INVALID",
            "missing required field: target",
            retryable=True,
        )

    async def other(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append(call.name)
        return ToolResult("ok")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition("execute", "execute", {"type": "object"}, ToolEffect.EXTERNAL, schema_bad)
    )
    registry.register(
        ToolDefinition(
            "other",
            "other",
            {"type": "object"},
            ToolEffect.WRITE,
            other,
            write_targets=lambda _arguments: frozenset({"platform:b"}),
        )
    )
    provider = ScriptedModelProvider(
        [_tool_call("c1", "execute"), _tool_call("c2", "other"), _text("done")]
    )

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    # 无关的 effectful 调用应正常执行，而不是被前一条 schema 失败连坐 BLOCK。
    assert calls == ["other"]
    assert result.status is not AgentRunStatus.TOOL_FAILURE


async def test_unresolved_failure_no_longer_blocks_another_effectful_tool() -> None:
    calls: list[str] = []

    async def first(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raise ToolError(
            "SCHEDULE_INVOCATION_CONTRACT_MISSING",
            "技能的定时执行配置未通过预检",
            retryable=False,
            diagnostic={
                "action_owner": "USER",
                "cause": "技能缺少定时执行配置。",
                "next_step": "请修改任务信息。",
            },
        )

    async def other(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append(call.name)
        return ToolResult("should not run")

    registry = ToolRegistry()
    registry.register(ToolDefinition("first", "first", {"type": "object"}, ToolEffect.WRITE, first))
    registry.register(
        ToolDefinition(
            "other",
            "other",
            {"type": "object"},
            ToolEffect.WRITE,
            other,
            write_targets=lambda _arguments: frozenset({"platform:b"}),
        )
    )
    provider = ScriptedModelProvider(
        [_tool_call("c1", "first"), _tool_call("c2", "other"), _text("changed approach")]
    )

    result = await AgentRunner(provider=provider, registry=registry).run(_request())

    assert calls == ["other"]
    assert result.status is not AgentRunStatus.TOOL_FAILURE


async def test_repeated_failure_stops_on_the_identical_failure_threshold() -> None:
    completed: list[ToolCompleted] = []

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "failing", {"code": "PLATFORM_AUTH_REJECTED"}),
            _tool_call("c2", "failing", {"code": "PLATFORM_AUTH_REJECTED"}),
            _text("The retry is blocked."),
        ]
    )
    registry = ToolRegistry()
    _failing_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(), on_tool_completed=on_completed
    )

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert [item.status for item in completed] == ["ERROR", "ERROR"]
    assert [item.outcome.error_code for item in completed] == [
        "PLATFORM_AUTH_REJECTED",
        "PLATFORM_AUTH_REJECTED",
    ]


async def test_scoped_read_denial_blocks_changed_parameters_and_allows_another_resource() -> None:
    invoked: list[str] = []
    completed: list[ToolCompleted] = []
    prepared: list[PreparedCall] = []

    async def query(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        resource = arguments["resource"]
        invoked.append(resource)
        if resource != "denied":
            return ToolResult("ok", outcome=ExecutionOutcome(business_status=BusinessStatus.SUCCEEDED))
        failed = ToolError("PLATFORM_QUERY_DENIED", "Denied", retryable=False, sent=True).to_result()
        return replace(failed, outcome=replace(failed.outcome, control=replace(
            failed.outcome.control, scope=FailureScope.OPERATION,
            security_disposition=SecurityDisposition.DENIED,
        )))

    async def on_prepared(event: PreparedCall) -> None:
        prepared.append(event)

    async def on_completed(event: ToolCompleted) -> None:
        completed.append(event)

    async def read_operation(args: Mapping[str, Any]) -> ReadOperation:
        return ReadOperation(f"read:platform:authorization:{args['resource']}", str(args["window"]))

    registry = ToolRegistry()
    registry.register(ToolDefinition(
        "query", "read platform", {"type": "object"}, ToolEffect.EXTERNAL, query,
        read_operation=read_operation,
    ))
    provider = ScriptedModelProvider([
        _tool_call("c1", "query", {"resource": "denied", "window": 1}),
        _tool_call("c2", "query", {"resource": "denied", "window": 2}),
        _tool_call("c3", "query", {"resource": "other", "window": 1}),
        _text("one query succeeded"),
    ])
    await AgentRunner(provider=provider, registry=registry).run(
        _request(), on_tool_prepared=on_prepared, on_tool_completed=on_completed,
    )
    assert invoked == ["denied", "other"]
    assert [event.effect for event in prepared] == ["READ", "READ"]
    assert completed[1].status == "BLOCKED"
    assert completed[1].read_scope == "read:platform:authorization:denied"
    assert (completed[1].outcome.evidence.diagnostic or {})["source_tool_call_id"] == "c1"


async def test_repeated_read_query_after_confirmed_failure_is_not_blocked() -> None:
    """读操作是查证通道：同参查询失败后仍可重复（result 轮询/列表重试），不锁尝试身份。"""
    from muad_agent_core.tools.outcome import FailureLayer

    invoked: list[int] = []
    completed: list[ToolCompleted] = []

    async def query(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        invoked.append(int(arguments["window"]))
        return ToolResult("failed", outcome=ExecutionOutcome(
            business_status=BusinessStatus.FAILED,
            failure_layer=FailureLayer.CONTENT,
            error_code="PLATFORM_QUERY_FAILED",
            retryable=False,
        ))

    async def read_operation(_args: Mapping[str, Any]) -> ReadOperation:
        # 相同参数 → 相同 hash：两个查询是“同一查询”的重试。
        return ReadOperation("skill:mss-host-exec:result", "fixed-hash")

    registry = ToolRegistry()
    registry.register(ToolDefinition(
        "query", "read platform", {"type": "object"}, ToolEffect.EXTERNAL, query,
        read_operation=read_operation,
    ))
    provider = ScriptedModelProvider([
        _tool_call("c1", "query", {"window": 1}),
        _tool_call("c2", "query", {"window": 1}),
        _text("gave up"),
    ])

    async def on_completed(event: ToolCompleted) -> None:
        completed.append(event)

    await AgentRunner(provider=provider, registry=registry).run(
        _request(), on_tool_completed=on_completed,
    )

    assert invoked == [1, 1], "同参只读查询失败后必须仍可再次执行"
    assert completed[1].status != "BLOCKED"


async def test_unverified_write_allows_changed_parameters_on_the_same_target() -> None:
    invoked: list[tuple[str, Mapping[str, object]]] = []
    completed: list[ToolCompleted] = []

    async def handler(arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        invoked.append((call.call_id, dict(arguments)))
        if call.call_id == "c1":
            raise ToolError(
                "REMOTE_TIMEOUT", "write outcome unknown", sent=True, outcome_known=False
            )
        return ToolResult("ok")

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            "write",
            "write",
            {"type": "object"},
            ToolEffect.WRITE,
            handler,
            write_targets=lambda arguments: frozenset({f"platform:{arguments['target']}"}),
        )
    )
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "write", {"target": "a"}),
            _tool_call("c2", "write", {"target": "a", "n": 2}),
            _text("done"),
        ]
    )

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(), on_tool_completed=on_completed
    )

    assert result.status is AgentRunStatus.COMPLETED
    assert invoked == [("c1", {"target": "a"}), ("c2", {"target": "a", "n": 2})]
    assert [item.outcome.error_code for item in completed] == ["REMOTE_TIMEOUT", None]
    assert result.termination is not None
    assert result.termination.failure_state.unknown_target_sources == {"platform:a": "c1"}


@pytest.mark.parametrize("outcome_known", [False, True])
async def test_new_identical_writes_execute_until_the_failure_threshold(outcome_known: bool) -> None:
    completed: list[ToolCompleted] = []
    invoked: list[str] = []

    async def handler(arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        invoked.append(call.call_id)
        raise ToolError(
            "REMOTE_TIMEOUT", "write timeout", retryable=False, sent=True, outcome_known=outcome_known,
        )

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            "write",
            "write",
            {"type": "object"},
            ToolEffect.WRITE,
            handler,
            write_targets=static_write_targets("platform:a"),
        )
    )
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "write"),
            _tool_call("c2", "write"),
            _tool_call("c3", "write"),
        ]
    )

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(AgentPolicy(max_identical_failures=2)), on_tool_completed=on_completed
    )

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert invoked == ["c1", "c2"]
    assert [item.outcome.error_code for item in completed] == ["REMOTE_TIMEOUT", "REMOTE_TIMEOUT"]
    assert all(item.handler_entered for item in completed)
    assert result.termination is not None
    assert result.termination.failure_state.no_progress_source_call_id == "c2"
    expected_targets = set() if outcome_known else {"platform:a"}
    assert result.termination.failure_state.unknown_write_targets == expected_targets


async def test_identical_failure_threshold_uses_the_latest_call_as_source() -> None:
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "failing", {"code": "PLATFORM_AUTH_REJECTED"}),
            _tool_call("c2", "failing", {"code": "PLATFORM_AUTH_REJECTED"}),
            _tool_call("c3", "failing", {"code": "PLATFORM_AUTH_REJECTED"}),
            _text("stopped"),
        ]
    )
    registry = ToolRegistry()
    _failing_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(AgentPolicy(max_identical_failures=2))
    )

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert len(provider.requests) == 2
    assert result.termination is not None
    failure = result.termination.failure_state
    assert failure.no_progress_trigger_call_id == "c2"
    assert failure.no_progress_source_call_id == "c2"


async def test_no_progress_direct_failure_is_its_own_source() -> None:
    provider = ScriptedModelProvider(
        [
            _tool_call("c1", "failing", {"code": "PLATFORM_AUTH_REJECTED", "retryable": True}),
            _tool_call("c2", "failing", {"code": "PLATFORM_AUTH_REJECTED", "retryable": True}),
            _text("stopped"),
        ]
    )
    registry = ToolRegistry()
    _failing_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(AgentPolicy(max_identical_failures=2))
    )

    assert result.status is AgentRunStatus.NO_PROGRESS
    assert result.termination is not None
    failure = result.termination.failure_state
    assert failure.no_progress_trigger_call_id == "c2"
    assert failure.no_progress_source_call_id == "c2"


async def test_alternating_failures_still_stop_as_a_failure_loop() -> None:
    provider = ScriptedModelProvider([
        _tool_call("c1", "failing", {"code": "FAIL_A"}),
        _tool_call("c2", "failing", {"code": "FAIL_B"}),
        _tool_call("c3", "failing", {"code": "FAIL_A"}),
        _text("done"),
    ])
    registry = ToolRegistry()
    _failing_tool(registry)

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(AgentPolicy(max_turns=20, max_tool_calls=20, max_identical_failures=2))
    )

    assert result.status in {AgentRunStatus.NO_PROGRESS, AgentRunStatus.TOOL_FAILURE}
    assert result.termination is not None
    assert result.termination.failure_state.last_failure is not None
    assert result.termination.failure_state.no_progress is True


async def test_repeated_successful_calls_do_not_stop_a_correct_loop() -> None:
    provider = ScriptedModelProvider([
        _tool_call("c1", "echo", {"text": "same"}),
        _tool_call("c2", "echo", {"text": "same"}),
        _tool_call("c3", "echo", {"text": "same"}),
        _text("done"),
    ])
    registry = ToolRegistry()
    calls: list[dict[str, Any]] = []
    _echo_tool(registry, calls)

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(AgentPolicy(max_turns=20, max_tool_calls=20, max_identical_failures=2))
    )

    assert result.status is AgentRunStatus.COMPLETED
    assert len(calls) == 3


async def test_repeated_successful_calls_with_changing_results_do_not_stop() -> None:
    seen: list[dict[str, Any]] = []

    async def counting(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        seen.append(dict(arguments))
        return ToolResult(json.dumps({"n": len(seen)}))

    provider = ScriptedModelProvider([
        *[_tool_call(f"c{i}", "count") for i in range(5)],
        _text("done"),
    ])
    registry = ToolRegistry()
    registry.register(ToolDefinition(
        name="count",
        description="returns a changing value",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
        handler=counting,
    ))

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(AgentPolicy(max_turns=20, max_tool_calls=20, max_identical_failures=2))
    )

    assert result.status is AgentRunStatus.COMPLETED
    assert len(seen) == 5


async def test_tool_suspension_decision_continue_and_finish_are_honored() -> None:
    from uuid import uuid4

    from muad_agent_core.agent.continuation import WaitDecision
    from muad_agent_core.agent.suspension import SuspensionRequest

    class _DecisionPort:
        def __init__(self, decision: WaitDecision) -> None:
            self.decision = decision
            self.request: SuspensionRequest | None = None
            self.suspended = 0

        @property
        def suspend_request(self) -> SuspensionRequest | None:
            return self.request

        async def suspend(self, progress: object) -> WaitDecision:
            self.suspended += 1
            return self.decision

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        return ToolResult('{"waiting_for_user":true}')

    port_continue = _DecisionPort(WaitDecision.CONTINUE)

    async def ask_then_stage(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        port_continue.request = SuspensionRequest(uuid4(), "HUMAN_INPUT", "ask?")
        return await handler(arguments, call=call)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition("ask", "ask", {"type": "object"}, ToolEffect.READ, ask_then_stage)
    )
    provider = ScriptedModelProvider([_tool_call("c1", "ask"), _text("continued after resume")])
    result = await AgentRunner(
        provider=provider, registry=registry, tool_suspension=port_continue
    ).run(_request())
    assert result.status is AgentRunStatus.COMPLETED
    assert result.final_text == "continued after resume"
    assert port_continue.suspended == 1
    assert len(provider.requests) == 2

    port_finish = _DecisionPort(WaitDecision.FINISH)
    async def stage_finish(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        port_finish.request = SuspensionRequest(uuid4(), "HUMAN_INPUT", "ask?")
        return ToolResult('{"waiting_for_user":true}')

    registry_finish = ToolRegistry()
    registry_finish.register(
        ToolDefinition("ask", "ask", {"type": "object"}, ToolEffect.READ, stage_finish)
    )
    provider_finish = ScriptedModelProvider([_tool_call("c1", "ask"), _text("must not run")])
    with pytest.raises(Exception) as cancelled:
        await AgentRunner(
            provider=provider_finish, registry=registry_finish, tool_suspension=port_finish
        ).run(_request())
    assert "finished before suspension" in str(cancelled.value)
    assert port_finish.suspended == 1
    assert len(provider_finish.requests) == 1



@pytest.mark.parametrize("first,second", [("skill", "workspace"), ("workspace", "skill")])
async def test_shared_platform_allows_new_write_after_hook(first: str, second: str) -> None:
    from muad_agent_core.hooks import HookContext
    from muad_agent_tools.shared.execute import execute_definition

    calls: list[str] = []
    prepared: list[PreparedCall] = []
    hooks = HookPipeline()

    async def on_prepared(item: PreparedCall) -> None:
        prepared.append(item)

    def args(target: str, key: str) -> dict[str, object]:
        if target == "skill":
            return {"target": target, "skill_key": key, "input": {}}
        return {"target": target, "command": "echo", "platforms": [key, f" {key} "]}

    async def rewrite(ctx: HookContext) -> HookContext:
        if ctx.payload["call_id"] != "c2":
            return ctx
        return HookContext(ctx.event, {**ctx.payload, "arguments": args(second, "a")})

    async def handler(arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        calls.append(call.call_id)
        if len(calls) == 1:
            raise ToolError("REMOTE_TIMEOUT", "unknown", sent=True, outcome_known=False)
        return ToolResult("ok")

    hooks.register(HookEvent.PRE_TOOL_USE, rewrite)
    registry = ToolRegistry()
    registry.register(execute_definition(
        skill=handler, workspace=handler, platforms=True, workspace_target="ws",
        manifests={"a": {"platforms": ["a", "z"]}, "b": {"platforms": ["b"]}},
    ))
    provider = ScriptedModelProvider([
        _tool_call("c1", "execute", args(first, "a")),
        _tool_call("c2", "execute", args(second, "b")),
        _tool_call("c3", "execute", args("skill", "b")), _text("done"),
    ])
    await AgentRunner(provider=provider, registry=registry, hooks=hooks).run(
        _request(), on_tool_prepared=on_prepared,
    )
    assert calls == ["c1", "c2", "c3"]
    assert prepared[0].write_targets & prepared[1].write_targets == {"platform:a"}


@pytest.mark.parametrize("fault", [ModelUnavailableError("lost"), ModelRateLimitedError("unproven")])
async def test_missing_transport_evidence_does_not_authorize_retry(fault: Exception) -> None:
    provider = ScriptedModelProvider([fault, _text("duplicate")])
    with pytest.raises(ModelOutcomeUnknown):
        await AgentRunner(provider=provider, registry=ToolRegistry()).run(_request())
    assert len(provider.requests) == 1
