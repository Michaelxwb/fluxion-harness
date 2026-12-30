"""v2 tool events, prepared facts and deterministic batch stop."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from muad_agent_core.agent import AgentPolicy, AgentRunner, AgentRunRequest
from muad_agent_core.model import (
    ModelMessage,
    ModelResponse,
    ModelRole,
    ModelToolCall,
)
from muad_agent_core.tools import (
    ArtifactRef,
    ArtifactRole,
    AssistantTurn,
    PreparedCall,
    ToolCall,
    ToolCompleted,
    ToolConcurrency,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolRegistry,
    ToolResult,
    completed_from_result,
)
from muad_contracts import (
    TOOL_EVENT_SCHEMA_VERSION,
    PreparedCallEvent,
    ToolCompletedEvent,
    ToolEventOutcome,
)
from pydantic import ValidationError


class _Provider:
    def __init__(self, responses: list[ModelResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> ModelResponse:
        self.requests.append(request)
        return self._responses.pop(0)


def _request() -> AgentRunRequest:
    return AgentRunRequest(
        model_id="probe",
        instructions="test",
        messages=(ModelMessage(role=ModelRole.USER, content="go"),),
        policy=AgentPolicy(),
    )


def _tool_call(call_id: str, name: str, arguments: Mapping[str, Any] | None = None) -> ModelResponse:
    return ModelResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=(ModelToolCall(id=call_id, name=name, arguments=dict(arguments or {})),),
    )


def _text(content: str) -> ModelResponse:
    return ModelResponse(content=content, finish_reason="stop")


def _registry(handler: Any, name: str = "mcp::server::lookup") -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name=name,
            description="lookup",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=handler,
        )
    )
    return registry


async def test_assistant_prepared_and_completed_events_carry_identity() -> None:
    model_name = "mcp__server__lookup"
    turns: list[AssistantTurn] = []
    prepared: list[PreparedCall] = []
    completed: list[ToolCompleted] = []

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        return ToolResult("pong")

    async def on_assistant(turn: AssistantTurn) -> None:
        turns.append(turn)

    async def on_prepared(item: PreparedCall) -> None:
        prepared.append(item)

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    provider = _Provider(
        [
            _tool_call("c1", model_name, {"query": "x", "api_key": "sk-secret"}),
            _text("done"),
        ]
    )
    result = await AgentRunner(provider=provider, registry=_registry(handler)).run(
        _request(),
        on_assistant_turn=on_assistant,
        on_tool_prepared=on_prepared,
        on_tool_completed=on_completed,
    )

    assert result.final_text == "done"
    tool_turn = next(turn for turn in turns if turn.calls)
    assert tool_turn.message.tool_calls[0].name == model_name, "provider history keeps model name"
    assert tool_turn.calls[0].name == "mcp::server::lookup", "registry name is the internal identity"
    assert tool_turn.calls[0].model_name == model_name
    assert prepared[0].call == tool_turn.calls[0]
    assert prepared[0].source == "MCP"
    assert prepared[0].tool_name == "lookup"
    assert prepared[0].args_hash.startswith("sha256:")
    assert "sk-secret" not in repr(prepared[0].args_preview)
    assert completed[0].tool_call_id == "c1"
    assert completed[0].status == "OK"
    assert completed[0].content == "pong"

    prepared_event = PreparedCallEvent.model_validate(
        {
            "tool_call_id": prepared[0].call.call_id,
            "name": prepared[0].call.name,
            "model_name": prepared[0].call.model_name,
            "args_hash": prepared[0].args_hash,
            "args_preview": dict(prepared[0].args_preview),
            "source": prepared[0].source,
            "skill_id": None,
            "skill_key": None,
            "tool_name": prepared[0].tool_name,
            "execution_mode": None,
            "retry_safety": str(prepared[0].retry_safety),
        }
    )
    assert prepared_event.schema_version == TOOL_EVENT_SCHEMA_VERSION == 2
    assert prepared_event.state == "STARTED"

    completed_event = ToolCompletedEvent.model_validate(
        {
            "tool_call_id": completed[0].tool_call_id,
            "tool_name": completed[0].tool_name,
            "status": completed[0].status,
            "outcome": {
                "business_status": str(completed[0].outcome.business_status),
                "failure_layer": str(completed[0].outcome.failure_layer),
                "error_code": completed[0].outcome.error_code,
                "retryable": completed[0].outcome.retryable,
                "evidence_preview": completed[0].outcome.evidence.preview,
                "exit_code": completed[0].outcome.exit_code,
            },
            "content": completed[0].content,
        }
    )
    assert completed_event.schema_version == 2
    assert completed_event.state == "COMPLETED"
    assert completed_event.outcome.boundary_kind == "NONE"
    assert completed_event.outcome.stop_confirmed is True


async def test_prepared_event_write_failure_aborts_handler_io() -> None:
    calls: list[str] = []
    completed: list[ToolCompleted] = []

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append(call.call_id)
        return ToolResult("should not run")

    async def fail_prepared(item: PreparedCall) -> None:
        raise RuntimeError("event store unavailable")

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    provider = _Provider(
        [_tool_call("c1", "mcp__server__lookup"), _text("recovered")]
    )
    from muad_agent_core.agent import RunnerPersistenceError

    with pytest.raises(RunnerPersistenceError) as stopped:
        await AgentRunner(provider=provider, registry=_registry(handler)).run(
            _request(), on_tool_prepared=fail_prepared, on_tool_completed=on_completed,
        )
    assert isinstance(stopped.value.__cause__, RuntimeError)
    assert calls == [] and completed == []
    assert len(provider.requests) == 1


async def test_deterministic_read_failure_allows_an_independent_serial_call() -> None:
    calls: list[str] = []
    completed: list[ToolCompleted] = []

    async def failing(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append("fail")
        raise ToolError("PLATFORM_AUTH_REJECTED", "rejected", retryable=False)

    async def should_not_run(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        calls.append("second")
        return ToolResult("ran")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="fail",
            description="fail",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=failing,
        )
    )
    registry.register(
        ToolDefinition(
            name="second",
            description="second",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=should_not_run,
        )
    )
    provider = _Provider(
        [
            ModelResponse(
                content="",
                finish_reason="tool_calls",
                tool_calls=(
                    ModelToolCall("c1", "fail", {}),
                    ModelToolCall("c2", "second", {}),
                ),
            ),
            ModelResponse(content="Completed the second read.", finish_reason="stop"),
        ]
    )

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    result = await AgentRunner(provider=provider, registry=registry).run(
        _request(), on_tool_completed=on_completed
    )

    assert result.status.value == "COMPLETED"
    assert calls == ["fail", "second"]
    assert len(completed) == 2
    assert completed[1].tool_call_id == "c2"
    assert completed[1].content == "ran"
    assert completed[1].outcome.retryable is False


async def test_typed_round_port_rewrites_result_and_completed_event_keeps_artifacts() -> None:
    from dataclasses import replace

    from muad_agent_core.model import ImagePart
    from muad_agent_core.tools import ArtifactRef

    seen: list[ToolResult] = []
    completed: list[ToolCompleted] = []

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        return ToolResult(
            "body",
            artifacts=(ArtifactRef("artifact-1", "text/plain", filename="r.txt"),),
            follow_ups=(
                ModelMessage(
                    role=ModelRole.USER,
                    content=(
                        "[image]",
                        ImagePart(
                            media_type="image/png",
                            data_base64="AAAA",
                            artifact_id="artifact-1",
                        ),
                    ),
                ),
            ),
        )

    class _Port:
        async def finish_round(self, results: Any) -> Any:
            seen.extend(results)
            return tuple(replace(result, content="ref") for result in results)

    async def on_completed(item: ToolCompleted) -> None:
        completed.append(item)

    provider = _Provider([_tool_call("c1", "mcp__server__lookup"), _text("done")])
    await AgentRunner(
        provider=provider,
        registry=_registry(handler),
        tool_round_results=_Port(),
    ).run(_request(), on_tool_completed=on_completed)

    assert seen[0].content == "body"
    assert completed[0].content == "ref"
    assert completed[0].artifacts[0].artifact_id == "artifact-1"
    assert completed[0].follow_ups[0].kind == "image"
    assert completed[0].follow_ups[0].media_type == "image/png"
    assert completed[0].follow_ups[0].artifact_id == "artifact-1"


def test_tool_event_outcome_carries_verified_gate_attribution() -> None:
    outcome = ToolEventOutcome(
        business_status="FAILED",
        failure_layer="TOOL",
        error_code="TOOL_RETRY_UNSAFE",
        retryable=False,
        gate_reason="UNVERIFIED_WRITE",
        source_tool_call_id="call-1",
    )

    assert outcome.gate_reason == "UNVERIFIED_WRITE"
    assert outcome.source_tool_call_id == "call-1"

    with pytest.raises(ValidationError):
        ToolEventOutcome(
            business_status="FAILED",
            failure_layer="TOOL",
            gate_reason="NOT_A_GATE_REASON",
        )


def test_image_artifact_is_marked_as_image_in_completed_events() -> None:
    call = ToolCall("call-1", "view_image", "view_image", {})
    result = ToolResult(
        "image seen",
        artifacts=(ArtifactRef("artifact-1", "image/png", filename="x.png", size=3),),
    )

    completed = completed_from_result(call, result, "SUCCEEDED")

    assert completed.artifacts[0].role is ArtifactRole.IMAGE


@pytest.mark.parametrize("fallback", [False, True])
async def test_nul_tool_body_matches_model_and_event_after_round(fallback: bool) -> None:
    raw = "甲" * 3238 + "\x00" * 90 + "乙\n\t\\u0000␀"
    expected = raw.replace("\x00", "␀")
    completed: list[ToolCompleted] = []
    seen: list[str] = []

    async def handler(arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        return ToolResult(raw)

    class Port:
        async def finish_round(self, results: Sequence[ToolResult]) -> Sequence[ToolResult]:
            seen.append(results[0].content)
            if fallback:
                raise OSError("artifact storage unavailable")
            return results

    async def collect(item: ToolCompleted) -> None:
        completed.append(item)

    provider = _Provider([_tool_call("c1", "mcp__server__lookup"), _text("done")])
    result = await AgentRunner(
        provider=provider, registry=_registry(handler), tool_round_results=Port()
    ).run(_request(), on_tool_completed=collect)
    assert result.final_text == "done"
    assert seen == [raw]
    assert completed[0].nul_count == 90
    assert completed[0].content == expected
    assert provider.requests[1].messages[-1].content == expected


@pytest.mark.asyncio
async def test_call_ids_survive_truncated_history_reuse_and_protocol_roundtrip() -> None:
    from muad_agent_core.agent.continuation import RunnerCheckpoint
    from muad_agent_core.agent.recovery import fold_events, history_messages
    from muad_agent_core.model import ModelRequest, OpenAICompatibleProvider

    turns: list[AssistantTurn] = []
    executed: list[str] = []

    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        executed.append(call.call_id)
        return ToolResult("ok")

    async def keep(turn: AssistantTurn) -> None:
        if turn.calls:
            turns.append(turn)

    def batch(*ids: str) -> ModelResponse:
        return ModelResponse("", "tool_calls", tuple(
            ModelToolCall(i, "mcp__server__lookup", {"query": str(n)}) for n, i in enumerate(ids)
        ), reasoning_content="kept")

    provider = _Provider([batch("old", "", "one", "one"), batch("one", ""), _text("done")])
    await AgentRunner(provider=provider, registry=_registry(handler)).run(
        _request(), checkpoint=RunnerCheckpoint(used_call_ids=frozenset({"old"})), on_assistant_turn=keep,
    )
    ids = [call.call_id for turn in turns for call in turn.calls]
    assert len(set(ids)) == len(executed) == 6 and set(ids) == set(executed)
    assert not {"old", ""}.intersection(ids) and ids[2] == "one"
    payloads = [turn.as_event().model_dump(mode="json") for turn in turns]
    first = payloads[0]["tool_calls"]
    assert first[0]["provider_id"] == "old" and first[3]["provider_id"] == "one"
    assert "provider_id" not in first[2] and "provider_id" not in first[1]
    fold = fold_events([{"event_type": "ASSISTANT_TURN", "payload": data} for data in payloads])
    messages = history_messages(fold)
    request = ModelRequest("model", messages)
    wire = OpenAICompatibleProvider.request_payload(request, "model", "https://example.invalid")
    assert "provider_id" not in str(wire) and "mcp::" not in str(wire)
    for pos, names in ((0, ["old", ids[1], "one", ids[3]]), (5, ["one", ids[5]])):
        group = wire["messages"][pos:pos + len(names) + 1]
        assert group[0]["reasoning_content"] == "kept"
        assert [call["id"] for call in group[0]["tool_calls"]] == names
        assert [message["tool_call_id"] for message in group[1:]] == names


@pytest.mark.parametrize("parallel", [False, True])
async def test_failed_confirmation_fences_waiting_dispatches(parallel: bool) -> None:
    from muad_agent_core.agent import RunnerPersistenceError

    calls: list[str] = []
    prepared: list[str] = []
    registry = ToolRegistry()

    async def handler(arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        calls.append(call.call_id)
        return ToolResult("unexpected")

    async def fail_first(item: PreparedCall) -> None:
        prepared.append(item.call.call_id)
        if len(prepared) == 1:
            await asyncio.sleep(0)
            raise RuntimeError("confirmation lost")
        await asyncio.Event().wait()

    names = ("one", "two", "three")
    for name in names:
        registry.register(ToolDefinition(
            name=name, description=name, input_schema={"type": "object"}, effect=ToolEffect.READ,
            handler=handler,
            concurrency=ToolConcurrency.PARALLEL_READ if parallel else ToolConcurrency.SERIAL,
            resource_key=lambda args, name=name: name,
        ))
    provider = _Provider([ModelResponse(
        content="", finish_reason="tool_calls",
        tool_calls=tuple(ModelToolCall(name, name, {}) for name in names),
    )])
    async with asyncio.timeout(2):
        with pytest.raises(RunnerPersistenceError) as stopped:
            await AgentRunner(provider=provider, registry=registry, parallel_limit=2).run(
                _request(), on_tool_prepared=fail_first
            )
    assert isinstance(stopped.value.__cause__, RuntimeError)
    assert not calls and prepared == (["one", "two"] if parallel else ["one"])
