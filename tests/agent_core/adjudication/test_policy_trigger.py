"""审核触发条件：只审 effect==EXTERNAL 且 retry_safety!=READ_ONLY 的执行类调用。

- execute（EXTERNAL）→ 审；
- 只读工具（READ_ONLY）→ 不审，backend 不被调用；
- MCP 非只读但目录 effect=READ → 仍按"提升为 EXTERNAL"审（与 build_prepared_call 一致）；
- 未注册工具 → 不审（交给 gate/base policy）；
- 底层策略拒绝 → 直接在审核之前返回拒绝。
"""

from __future__ import annotations

from typing import Any

import pytest
from muad_agent_core.tools import (
    PreparedToolCall,
    ToolDefinition,
    ToolEffect,
    ToolExecutionPipeline,
    ToolNotFoundError,
    ToolPolicyDecision,
    ToolRegistry,
    ToolResult,
)
from muad_agent_runtime.application.adjudication import (
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationVerdict,
)
from muad_contracts.tool_runtime import ToolRetrySafety


class _RecordingBackend:
    def __init__(self, verdict: AdjudicationVerdict) -> None:
        self._verdict = verdict
        self.requests: list[AdjudicationRequest] = []

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        self.requests.append(request)
        return self._verdict


def _definition(name: str, effect: ToolEffect, retry: ToolRetrySafety) -> ToolDefinition:
    async def handler(arguments: dict[str, Any], *, call: Any) -> ToolResult:
        return ToolResult(content="ok")

    return ToolDefinition(
        name=name,
        description=name,
        input_schema={
            "type": "object",
            "properties": {"command": {"type": "string"}, "target": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": True,
        },
        effect=effect,
        retry_safety=retry,
        handler=handler,
    )


def test_optional_lookup_only_resolves_registered_names() -> None:
    tools = ToolRegistry()
    definition = _definition("mcp::srv::judge", ToolEffect.EXTERNAL, ToolRetrySafety.NON_RETRYABLE)
    tools.register(definition)
    alias = tools.model_name_for(definition.name)
    assert tools.get_by_model_name(alias) is definition
    assert tools.find(definition.name) is definition
    for name in (alias, "absent"):
        assert tools.find(name) is None
        with pytest.raises(ToolNotFoundError):
            tools.get(name)


def _policy(
    backend: _RecordingBackend,
    definitions: dict[str, ToolDefinition],
    base: Any = None,
) -> AdjudicationPolicy:
    return AdjudicationPolicy(
        base_policy=base,
        backend=backend,
        adjudicator_ref="mcp:x@1",
        resolve_definition=definitions.get,
    )


def _call(tool_name: str, command: str = "ls", target: str | None = None) -> PreparedToolCall:
    args: dict[str, Any] = {"command": command}
    if target is not None:
        args["target"] = target
    return PreparedToolCall(call_id="c1", tool_name=tool_name, arguments=args, args_hash="sha256:x")


async def test_execute_external_is_adjudicated() -> None:
    backend = _RecordingBackend(AdjudicationVerdict("block", "no"))
    policy = _policy(
        backend,
        {"execute": _definition("execute", ToolEffect.EXTERNAL, ToolRetrySafety.NON_RETRYABLE)},
    )
    decision = await policy(_call("execute"))
    assert decision.allowed is False
    assert backend.requests[0].command_text == "ls"
    assert backend.requests[0].effect == "EXTERNAL"
    assert backend.requests[0].source == "PLATFORM"


async def test_skill_target_marks_source_skill() -> None:
    backend = _RecordingBackend(AdjudicationVerdict("allow"))
    policy = _policy(
        backend,
        {"execute": _definition("execute", ToolEffect.EXTERNAL, ToolRetrySafety.NON_RETRYABLE)},
    )
    await policy(_call("execute", target="skill"))
    assert backend.requests[0].source == "SKILL"


async def test_read_only_tool_not_adjudicated() -> None:
    backend = _RecordingBackend(AdjudicationVerdict("block", "should not run"))
    policy = _policy(backend, {"read": _definition("read", ToolEffect.READ, ToolRetrySafety.READ_ONLY)})
    decision = await policy(_call("read"))
    assert decision.allowed is True
    assert backend.requests == []


async def test_mcp_non_readonly_dir_read_is_promoted_and_adjudicated() -> None:
    backend = _RecordingBackend(AdjudicationVerdict("allow"))
    policy = _policy(
        backend,
        {"mcp::srv::judge": _definition("mcp::srv::judge", ToolEffect.READ, ToolRetrySafety.NON_RETRYABLE)},
    )
    decision = await policy(_call("mcp::srv::judge"))
    assert decision.allowed is True
    assert backend.requests[0].effect == "EXTERNAL"


async def test_mcp_readonly_not_adjudicated() -> None:
    backend = _RecordingBackend(AdjudicationVerdict("block"))
    policy = _policy(
        backend,
        {"mcp::srv::q": _definition("mcp::srv::q", ToolEffect.READ, ToolRetrySafety.READ_ONLY)},
    )
    decision = await policy(_call("mcp::srv::q"))
    assert decision.allowed is True
    assert backend.requests == []


async def test_unknown_tool_not_adjudicated() -> None:
    backend = _RecordingBackend(AdjudicationVerdict("block"))
    policy = _policy(backend, {})
    decision = await policy(_call("whatever"))
    assert decision.allowed is True
    assert backend.requests == []


async def test_base_policy_deny_short_circuits_before_adjudication() -> None:
    backend = _RecordingBackend(AdjudicationVerdict("allow"))
    denied = lambda call: ToolPolicyDecision(False, "denied by base", "BASE_DENIED")  # noqa: E731
    policy = _policy(
        backend,
        {"execute": _definition("execute", ToolEffect.EXTERNAL, ToolRetrySafety.NON_RETRYABLE)},
        base=denied,
    )
    decision = await policy(_call("execute"))
    assert decision.allowed is False
    assert decision.error_code == "BASE_DENIED"
    assert backend.requests == []


async def test_backend_error_becomes_unavailable_fail_closed() -> None:
    class _Boom(_RecordingBackend):
        async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
            raise RuntimeError("down")

    policy = _policy(
        _Boom(AdjudicationVerdict("allow")),
        {"execute": _definition("execute", ToolEffect.EXTERNAL, ToolRetrySafety.NON_RETRYABLE)},
    )
    decision = await policy(_call("execute"))
    assert decision.allowed is False
    assert decision.error_code == "COMMAND_ADJUDICATOR_UNAVAILABLE"


async def test_pipeline_denies_on_block_without_running_handler() -> None:
    ran: list[str] = []

    async def handler(arguments: dict[str, Any], *, call: Any) -> ToolResult:
        ran.append("ran")
        return ToolResult(content="ok")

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
            handler=handler,
        )
    )
    backend = _RecordingBackend(AdjudicationVerdict("block", "destructive"))
    policy = AdjudicationPolicy(
        base_policy=None, backend=backend, adjudicator_ref="mcp:x@1", resolve_definition=registry.get
    )
    pipeline = ToolExecutionPipeline(registry=registry, policy=policy)
    prepared = pipeline.prepare(call_id="c", tool_name="execute", arguments={"command": "rm -rf /"})
    result = await pipeline.execute(prepared)
    assert result.status == "POLICY_DENIED"
    assert ran == []


async def test_runtime_read_operation_skips_adjudication() -> None:
    """运行前已判为只读（read_operation 非空）→ 不送审。"""
    from muad_agent_core.tools.identity import ReadOperation

    backend = _RecordingBackend(AdjudicationVerdict("block", "should not run"))
    policy = _policy(
        backend,
        {"execute": _definition("execute", ToolEffect.EXTERNAL, ToolRetrySafety.NON_RETRYABLE)},
    )
    call = PreparedToolCall(
        call_id="c1",
        tool_name="execute",
        arguments={"command": "ls"},
        args_hash="sha256:x",
        read_operation=ReadOperation(scope="workspace", parameters_hash="h"),
    )
    decision = await policy(call)
    assert decision.allowed is True
    assert backend.requests == []
