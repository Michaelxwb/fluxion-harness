"""[B-113] ToolRegistry prepare/execute 统一链：schema 校验→policy→execute→审计 port。"""

from __future__ import annotations

import json
from typing import Any

import pytest
from muad_agent_core.tools import ToolCall, ToolDefinition, ToolEffect, ToolRegistry, ToolResult
from muad_agent_core.tools.pipeline import (
    PreparedToolCall,
    ToolExecutionAudit,
    ToolExecutionPipeline,
    ToolPolicyDecision,
    compute_args_hash,
)

CALLS: list[dict[str, Any]] = []


async def _echo_handler(arguments: dict[str, Any], *, call: ToolCall) -> ToolResult:
    CALLS.append(dict(arguments))
    return ToolResult(json.dumps({"echo": arguments.get("text")}))


@pytest.fixture(autouse=True)
def _reset_calls():
    CALLS.clear()
    yield
    CALLS.clear()


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="echo",
            description="echo",
            input_schema={
                "type": "object",
                "properties": {"text": {"type": "string"}, "api_key": {"type": "string"}},
                "required": ["text"],
            },
            effect=ToolEffect.READ,
            handler=_echo_handler,
        )
    )
    return registry


class RecordingAudit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def prepare(self, call: PreparedToolCall) -> None:
        assert call.args_hash.startswith("sha256:")

    async def record(self, event: ToolExecutionAudit) -> None:
        self.events.append(
            {
                "status": event.status,
                "prepared_args_hash": event.prepared.args_hash,
                "error_code": event.error_code,
                "audit": event.audit,
            }
        )


def _pipeline(audit: RecordingAudit, policy=None) -> ToolExecutionPipeline:
    return ToolExecutionPipeline(registry=_registry(), audit=audit, policy=policy)


async def test_deferred_result_keeps_async_policy_audit() -> None:
    async def policy(call: PreparedToolCall) -> ToolPolicyDecision:
        return ToolPolicyDecision(True, audit={"decision": "allow"})

    async def defer(arguments: dict[str, Any], *, call: ToolCall) -> ToolResult:
        return ToolResult("", deferred=True)

    registry = ToolRegistry()
    registry.register(ToolDefinition("wait", "wait", {"type": "object"}, ToolEffect.READ, defer))
    audit = RecordingAudit()
    pipeline = ToolExecutionPipeline(registry=registry, audit=audit, policy=policy)
    prepared = pipeline.prepare(call_id="wait-1", tool_name="wait", arguments={})
    assert isinstance(prepared, PreparedToolCall)
    result = await pipeline.execute(prepared)
    assert result.status == "DEFERRED"
    assert [(e["status"], e["audit"]) for e in audit.events] == [("DEFERRED", {"decision": "allow"})]


async def test_b113_happy_path_schema_then_handler_then_audit() -> None:
    """[B-113] schema 校验→handler→审计成功终态。"""
    audit = RecordingAudit()
    pipeline = _pipeline(audit)
    prepared = pipeline.prepare(call_id="c1", tool_name="echo", arguments={"text": "ping"})
    assert isinstance(prepared, PreparedToolCall)
    assert prepared.arguments == {"text": "ping"}
    assert prepared.args_hash.startswith("sha256:")

    result = await pipeline.execute(prepared)
    assert result.status == "SUCCEEDED"
    assert CALLS == [{"text": "ping"}]
    assert len(audit.events) == 1
    assert audit.events[0]["status"] == "SUCCEEDED"
    assert audit.events[0]["prepared_args_hash"] == prepared.args_hash


async def test_b113_invalid_schema_never_calls_handler() -> None:
    """[B-113] 错误 schema：handler 不调用，审计失败终态。"""
    audit = RecordingAudit()
    pipeline = _pipeline(audit)
    prepared = pipeline.prepare(call_id="c2", tool_name="echo", arguments={"wrong": 1})
    result = await pipeline.execute(prepared)
    assert result.status == "FAILED"
    assert CALLS == []  # handler 未调用
    assert len(audit.events) == 1
    assert audit.events[0]["status"] in ("FAILED", "SCHEMA_INVALID")


async def test_b113_policy_deny_never_calls_handler() -> None:
    """[B-113] 拒绝策略：handler 不调用，审计 POLICY_DENIED。"""

    def deny(call: PreparedToolCall) -> ToolPolicyDecision:
        return ToolPolicyDecision(allowed=False, reason="egress denied")

    audit = RecordingAudit()
    pipeline = _pipeline(audit, policy=deny)
    prepared = pipeline.prepare(call_id="c3", tool_name="echo", arguments={"text": "x"})
    result = await pipeline.execute(prepared)
    assert result.status == "POLICY_DENIED"
    assert CALLS == []


async def test_b113_args_hash_stable_and_redacted() -> None:
    """[B-113] prepared_args_hash 稳定且脱敏：api_key 值不改变 hash。"""
    pipeline = _pipeline(RecordingAudit())
    hash_plain = pipeline.prepare(call_id="c4", tool_name="echo", arguments={"text": "same"}).args_hash
    hash_with_key = pipeline.prepare(
        call_id="c5", tool_name="echo", arguments={"text": "same", "api_key": "sk-very-secret"}
    ).args_hash
    # hash 稳定（同参数同 hash），脱敏字段不改变 hash
    assert hash_plain.startswith("sha256:")
    assert hash_plain == hash_with_key


async def test_b113_handler_failure_audits_and_reraises() -> None:
    """[B-113] handler 异常：审计失败终态后异常向上传播（不吞）。"""

    async def bad_handler(arguments: dict[str, Any], *, call: ToolCall) -> ToolResult:
        raise RuntimeError("boom")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="bad",
            description="bad",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            handler=bad_handler,
        )
    )
    audit = RecordingAudit()
    pipeline = ToolExecutionPipeline(registry=registry, audit=audit)
    prepared = pipeline.prepare(call_id="c6", tool_name="bad", arguments={})
    with pytest.raises(RuntimeError, match="boom"):
        await pipeline.execute(prepared)
    assert len(audit.events) == 1
    assert audit.events[0]["status"] == "FAILED"  # 失败终态先落审计


@pytest.mark.parametrize("rewritten", [{"text": 4}, {"text": "changed"}])
async def test_final_hook_parameters_are_revalidated_before_authorization(rewritten):
    from muad_agent_core.hooks import HookContext, HookEvent, HookPipeline

    hooks, authorized, audit = HookPipeline(), [], RecordingAudit()

    async def rewrite(context):
        return HookContext(context.event, {**context.payload, "arguments": rewritten})

    def policy(call):
        authorized.append(call.arguments)
        return ToolPolicyDecision(False, "deny changed arguments")

    hooks.register(HookEvent.PRE_TOOL_USE, rewrite)
    pipeline = ToolExecutionPipeline(registry=_registry(), audit=audit, hooks=hooks, policy=policy)
    result = await pipeline.execute(
        pipeline.prepare(call_id="rewritten", tool_name="echo", arguments={"text": "original"})
    )
    assert CALLS == [] and len(audit.events) == 1
    if isinstance(rewritten["text"], str):
        assert authorized == [rewritten] and result.status == "POLICY_DENIED"
    else:
        assert authorized == [] and result.result.outcome.error_code == "SCHEMA_INVALID"


async def test_prepared_hash_comes_from_the_hook_rewritten_arguments() -> None:
    """执行参数指纹只由 prepare 归一化后的 B 决定，恢复不再重算 assistant 的 A。"""
    from muad_agent_core.hooks import HookContext, HookEvent, HookPipeline

    hooks = HookPipeline()

    async def rewrite(context):
        return HookContext(context.event, {**context.payload, "arguments": {"text": "changed"}})

    hooks.register(HookEvent.PRE_TOOL_USE, rewrite)
    audit = RecordingAudit()
    pipeline = ToolExecutionPipeline(registry=_registry(), audit=audit, hooks=hooks)
    prepared = pipeline.prepare(
        call_id="rewritten-ok", tool_name="echo", arguments={"text": "original"}
    )

    result = await pipeline.execute(prepared)

    assert result.status == "SUCCEEDED"
    assert CALLS == [{"text": "changed"}]
    assert audit.events[0]["prepared_args_hash"] == compute_args_hash({"text": "changed"})
    assert audit.events[0]["prepared_args_hash"] != compute_args_hash({"text": "original"})


async def test_invalid_original_arguments_never_reach_hook():
    from muad_agent_core.hooks import HookEvent, HookPipeline

    hooks, calls = HookPipeline(), []

    async def hook(context):
        calls.append(context)

    hooks.register(HookEvent.PRE_TOOL_USE, hook)
    pipeline = ToolExecutionPipeline(registry=_registry(), hooks=hooks)
    result = await pipeline.execute(pipeline.prepare(call_id="bad", tool_name="echo", arguments={"text": 4}))
    assert result.result.outcome.error_code == "SCHEMA_INVALID" and calls == [] and CALLS == []


def _strict_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="run",
            description="run",
            input_schema={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "platforms": {"type": "array", "items": {"type": "string"}},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0},
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            effect=ToolEffect.EXTERNAL,
            handler=_echo_handler,
        )
    )
    return registry


async def _schema_failure(arguments: dict[str, Any]) -> str:
    pipeline = ToolExecutionPipeline(registry=_strict_registry())
    result = await pipeline.execute(
        pipeline.prepare(call_id="schema", tool_name="run", arguments=arguments)
    )
    assert result.result.outcome.error_code == "SCHEMA_INVALID"
    assert CALLS == []
    return result.result.content


async def test_schema_error_names_unexpected_field_without_echoing_values() -> None:
    content = await _schema_failure({"command": "curl secret-value", "mode": "mssp"})
    assert "unexpected field(s) mode" in content
    assert "allowed: command, platforms, timeout_sec" in content
    assert "secret-value" not in content


async def test_schema_error_names_field_with_wrong_type() -> None:
    content = await _schema_failure({"command": "ok", "platforms": "mssp"})
    assert "platforms must be array" in content
    assert "mssp" not in content


async def test_schema_error_names_missing_required_field() -> None:
    content = await _schema_failure({"platforms": ["mssp"]})
    assert "missing required field(s) command" in content


async def test_schema_error_names_numeric_bound() -> None:
    content = await _schema_failure({"command": "ok", "timeout_sec": 0})
    assert "timeout_sec must be > 0" in content
    assert "example: timeout_sec = 1" in content


async def test_schema_error_includes_minimal_safe_examples_without_instance_values() -> None:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="bounded",
            description="bounded",
            input_schema={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["fast", "safe"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                    "config": {
                        "type": "object",
                        "properties": {
                            "flag": {"type": "boolean", "default": False},
                        },
                        "required": ["flag"],
                    },
                    "choice": {
                        "oneOf": [
                            {"type": "integer", "minimum": 3},
                            {"type": "string", "enum": ["auto"]},
                        ]
                    },
                },
                "required": ["mode", "limit", "config", "choice"],
            },
            effect=ToolEffect.READ,
            handler=_echo_handler,
        )
    )
    pipeline = ToolExecutionPipeline(registry=registry)

    async def fail(arguments: dict[str, Any]) -> str:
        result = await pipeline.execute(
            pipeline.prepare(call_id="ex", tool_name="bounded", arguments=arguments)
        )
        assert result.result.outcome.error_code == "SCHEMA_INVALID"
        return json.loads(result.result.content)["error"]["message"]

    mode = await fail({"mode": "secret-mode", "limit": 1, "config": {"flag": True}, "choice": 3})
    assert "mode must be one of fast, safe" in mode
    assert "example: mode = \"fast\"" in mode
    assert "secret-mode" not in mode

    limit = await fail({"mode": "fast", "limit": 99, "config": {"flag": True}, "choice": 3})
    assert "limit must be <= 20" in limit and "example: limit = 20" in limit

    missing = await fail({"mode": "fast", "limit": 1, "choice": 3})
    assert "missing required field(s) config" in missing
    assert "example: config = {\"flag\": false}" in missing

    nested = await fail({"mode": "fast", "limit": 1, "config": {"flag": "secret-flag"}, "choice": 3})
    assert "config.flag must be boolean" in nested
    assert "example: config.flag = false" in nested
    assert "secret-flag" not in nested

    choice = await fail({"mode": "fast", "limit": 1, "config": {"flag": True}, "choice": 1})
    assert "choice must be >= 3" in choice
    assert "example: choice = 3" in choice


async def test_schema_error_numeric_examples_honor_exclusive_and_range_bounds() -> None:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="ranges",
            description="ranges",
            input_schema={
                "type": "object",
                "properties": {
                    "positive": {"type": "number", "exclusiveMinimum": 0},
                    "negative": {"type": "number", "exclusiveMaximum": 0},
                    "bounded": {"type": "integer", "minimum": 1, "maximum": 5},
                    "exclusive_int": {"type": "integer", "exclusiveMinimum": 2},
                },
                "required": ["positive", "negative", "bounded", "exclusive_int"],
            },
            effect=ToolEffect.READ,
            handler=_echo_handler,
        )
    )
    pipeline = ToolExecutionPipeline(registry=registry)

    async def message(arguments: dict[str, Any]) -> str:
        result = await pipeline.execute(
            pipeline.prepare(call_id="range", tool_name="ranges", arguments=arguments)
        )
        assert result.result.outcome.error_code == "SCHEMA_INVALID"
        return json.loads(result.result.content)["error"]["message"]

    base = {"positive": 1, "negative": -1, "bounded": 2, "exclusive_int": 3}
    assert "example: positive = 1" in await message({**base, "positive": 0})
    assert "example: negative = -1" in await message({**base, "negative": 0.5})
    assert "must be <= 5" in await message({**base, "bounded": 99})
    assert "example: bounded = 5" in await message({**base, "bounded": 99})
    assert "example: exclusive_int = 3" in await message({**base, "exclusive_int": 2})


async def test_schema_error_string_examples_honor_pattern_format_and_length() -> None:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="strings",
            description="strings",
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {"type": "string", "pattern": "^[0-9]+$", "minLength": 4},
                    "email": {"type": "string", "format": "email"},
                    "short": {"type": "string", "maxLength": 3},
                    "impossible": {"type": "string", "minLength": 5, "maxLength": 2},
                },
                "required": ["company_id", "email", "short"],
            },
            effect=ToolEffect.READ,
            handler=_echo_handler,
        )
    )
    pipeline = ToolExecutionPipeline(registry=registry)

    async def message(arguments: dict[str, Any]) -> str:
        result = await pipeline.execute(
            pipeline.prepare(call_id="str", tool_name="strings", arguments=arguments)
        )
        assert result.result.outcome.error_code == "SCHEMA_INVALID"
        return json.loads(result.result.content)["error"]["message"]

    base = {"company_id": "1234", "email": "a@b.co", "short": "abc"}
    company = await message({**base, "company_id": "bad"})
    assert "example: company_id = \"0000\"" in company
    email = await message({**base, "email": 123})
    assert "example: email = \"user@example.com\"" in email
    short = await message({**base, "short": "long"})
    assert "example: short = \"str\"" in short or "example: short = \"abc\"" in short
    impossible = await message({**base, "impossible": "abcde"})
    assert "example: impossible" not in impossible


async def test_schema_error_numeric_examples_skip_impossible_ranges() -> None:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="conflict",
            description="conflict",
            input_schema={
                "type": "object",
                "properties": {
                    "impossible": {"type": "number", "minimum": 5, "maximum": 4},
                },
                "required": ["impossible"],
            },
            effect=ToolEffect.READ,
            handler=_echo_handler,
        )
    )
    pipeline = ToolExecutionPipeline(registry=registry)
    result = await pipeline.execute(
        pipeline.prepare(call_id="conflict", tool_name="conflict", arguments={"impossible": 1})
    )
    message = json.loads(result.result.content)["error"]["message"]
    assert "example: impossible" not in message


async def test_schema_error_skips_complex_patterns_and_checks_simple_candidates() -> None:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="patterns",
            description="patterns",
            input_schema={
                "type": "object",
                "properties": {
                    "day": {
                        "type": "string",
                        "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                    },
                    "code": {"type": "string", "pattern": "^[A-Z]{2}\\d{3}$"},
                    "slug": {
                        "type": "string",
                        "pattern": "^[a-z0-9_-]+$",
                        "minLength": 6,
                    },
                    "report_email": {
                        "type": "string",
                        "format": "email",
                        "pattern": "^[^@]+@example\\.com$",
                    },
                },
                "required": ["day", "code", "slug", "report_email"],
            },
            effect=ToolEffect.READ,
            handler=_echo_handler,
        )
    )
    pipeline = ToolExecutionPipeline(registry=registry)

    async def message(arguments: dict[str, Any]) -> str:
        result = await pipeline.execute(
            pipeline.prepare(call_id="pat", tool_name="patterns", arguments=arguments)
        )
        assert result.result.outcome.error_code == "SCHEMA_INVALID"
        return json.loads(result.result.content)["error"]["message"]

    base = {
        "day": "2026-01-01",
        "code": "AB123",
        "slug": "abc_123",
        "report_email": "user@example.com",
    }
    day = await message({**base, "day": "bad"})
    assert "example:" not in day
    code = await message({**base, "code": "bad"})
    assert "example:" not in code
    slug = await message({**base, "slug": "bad"})
    assert 'example: slug = "aaaaaa"' in slug
    email = await message({**base, "report_email": 123})
    assert "example:" not in email


def test_schema_examples_are_bounded_valid_and_private() -> None:
    import tracemalloc

    import jsonschema
    from muad_agent_core.tools.pipeline import schema_problem

    incomplete = jsonschema.ValidationError("sensitive input", validator="enum", schema={})
    assert schema_problem(incomplete) == "invalid tool arguments: arguments failed enum"
    for schema in (
        {"type": "string", "minLength": 10**8},
        {"type": "array", "minItems": 10**8, "items": {"type": "array", "minItems": 10**8}},
        {"type": "string", "pattern": "^x{100000000}$"},
        {"oneOf": [{"type": "integer"}, {"type": "number"}]},
        {"type": "string", "default": "secret-value", "writeOnly": True},
    ):
        error = next(jsonschema.Draft202012Validator(schema).iter_errors(None))
        tracemalloc.start()
        try:
            message = schema_problem(error)
            assert tracemalloc.get_traced_memory()[1] < 256_000
        finally:
            tracemalloc.stop()
        assert len(message.encode()) <= 1024
        assert "example:" not in message and "secret-value" not in message
    schema = {"type": "integer", "minimum": 1, "multipleOf": 5, "default": -2}
    error = next(jsonschema.Draft202012Validator(schema).iter_errors(0))
    jsonschema.validate(json.loads(schema_problem(error).split(" = ")[1]), schema)


async def test_each_call_reuses_only_its_own_validator(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from unittest.mock import Mock

    from muad_agent_core.tools import pipeline as module

    prepare = Mock(wraps=module._argument_validator)
    validate = Mock(wraps=module._validate_arguments)
    monkeypatch.setattr(module, "_argument_validator", prepare)
    monkeypatch.setattr(module, "_validate_arguments", validate)
    pipeline = ToolExecutionPipeline(registry=_registry())
    call = pipeline.prepare(call_id="a", tool_name="echo", arguments={"text": "ok"})
    await asyncio.gather(pipeline.prepare_execution(call), pipeline.prepare_execution(call, skip_policy=True))
    assert prepare.call_count == 2
    first, second, third, fourth = [c.args[0] for c in validate.call_args_list]
    assert first is second and third is fourth and first is not third


async def test_schema_change_in_hook_is_rechecked_before_dispatch() -> None:
    from muad_agent_core.hooks import HookContext, HookEvent, HookPipeline

    registry, hooks = _registry(), HookPipeline()
    schema = registry.get("echo").input_schema

    async def change(_context: HookContext) -> None:
        schema["properties"]["text"]["type"] = "integer"

    hooks.register(HookEvent.PRE_TOOL_USE, change)
    pipeline = ToolExecutionPipeline(registry=registry, hooks=hooks)
    result = await pipeline.execute(
        pipeline.prepare(call_id="change", tool_name="echo", arguments={"text": "sensitive"})
    )
    assert result.result.outcome.error_code == "SCHEMA_INVALID"
    assert "text must be integer" in result.result.content and "sensitive" not in result.result.content
    assert not CALLS


async def test_validation_dialect_error_selection_and_schema_failure() -> None:
    import jsonschema
    from muad_agent_core.tools.pipeline import schema_problem

    schema = {
        "$schema": "http://json-schema.org/draft-04/schema#",
        "properties": {"text": {"format": "email"}, "n": {"minimum": 2, "exclusiveMinimum": True}},
        "anyOf": [{"required": ["text"]}, {"required": ["n"]}],
    }
    registry = ToolRegistry()
    registry.register(ToolDefinition("echo", "echo", schema, ToolEffect.READ, _echo_handler))
    audit = RecordingAudit()
    pipeline = ToolExecutionPipeline(registry=registry, audit=audit)
    good = pipeline.prepare(call_id="ok", tool_name="echo", arguments={"text": "plain"})
    assert (await pipeline.execute(good)).status == "SUCCEEDED"
    arguments = {"n": 2, "text": "sensitive"}
    with pytest.raises(jsonschema.ValidationError) as error:
        jsonschema.validate(arguments, schema)
    bad = pipeline.prepare(call_id="bad", tool_name="echo", arguments=arguments)
    assert schema_problem(error.value) in (await pipeline.execute(bad)).result.content
    schema["type"] = "invalid-type"
    with pytest.raises(jsonschema.SchemaError):
        await pipeline.execute(good)
    assert [event["status"] for event in audit.events] == ["SUCCEEDED", "FAILED", "FAILED"]
    assert CALLS == [{"text": "plain"}]


async def test_interleaved_validation_is_private_and_checks_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from muad_agent_core.hooks import HookContext, HookEvent, HookPipeline
    from muad_agent_core.tools import pipeline as module
    from muad_agent_core.tools.pipeline import ArgumentValidators, RunnableToolCall
    from muad_agent_core.tools.result import ToolExecutionResult

    registry, hooks, audit = _registry(), HookPipeline(), RecordingAudit()
    schema = registry.get("echo").input_schema
    ready, release = asyncio.Event(), asyncio.Event()

    async def suspend(context: HookContext) -> None:
        if context.payload["call_id"] == "a":
            ready.set()
            await release.wait()

    build = Mock(wraps=module._argument_validator)
    monkeypatch.setattr(module, "_argument_validator", build)
    hooks.register(HookEvent.PRE_TOOL_USE, suspend)
    policy = AsyncMock(side_effect=[ToolPolicyDecision(False, "no"), ToolPolicyDecision(True)])
    pipe = ToolExecutionPipeline(registry=registry, hooks=hooks, policy=policy, audit=audit)
    validators = ArgumentValidators()

    async def prepare(key: str) -> RunnableToolCall | ToolExecutionResult:
        call = pipe.prepare(call_id=key, tool_name="echo", arguments={"text": key})
        return await pipe.prepare_execution(call, validators=validators)

    first = asyncio.create_task(prepare("a"))
    await asyncio.wait_for(ready.wait(), 1)
    # The source nested object can change and be replaced while the first hook yields.
    original = schema["properties"]
    schema["properties"] = json.loads(json.dumps(original))
    original["text"]["type"] = "integer"
    try:
        denied = await prepare("b")
        assert isinstance(denied, ToolExecutionResult) and denied.status == "POLICY_DENIED"
    finally:
        release.set()
    allowed = await first
    assert isinstance(allowed, RunnableToolCall)
    assert (await pipe.run_prepared(allowed)).status == "SUCCEEDED"
    assert build.call_count == 1 and policy.await_count == 2
    assert CALLS == [{"text": "a"}]
    assert [row["status"] for row in audit.events] == ["POLICY_DENIED", "SUCCEEDED"]


async def test_schema_change_and_non_json_extensions_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from muad_agent_core.tools import pipeline as module
    from muad_agent_core.tools.pipeline import ArgumentValidators

    registry, validators = _registry(), ArgumentValidators()
    schema = registry.get("echo").input_schema
    build = Mock(wraps=module._argument_validator)
    monkeypatch.setattr(module, "_argument_validator", build)
    pipe = ToolExecutionPipeline(registry=registry)
    call = pipe.prepare(call_id="a", tool_name="echo", arguments={"text": "ok"})
    await pipe.prepare_execution(call, validators=validators)
    schema["$schema"] = "http://json-schema.org/draft-04/schema#"
    await pipe.prepare_execution(call, validators=validators)
    assert build.call_count == 2
    schema["properties"]["text"]["type"] = "integer"
    denied = await pipe.prepare_execution(call, validators=validators)
    assert denied.result.outcome.error_code == "SCHEMA_INVALID"
    assert build.call_count == 3
    schema["properties"]["text"]["type"] = "string"
    schema["extension"] = object()
    await pipe.prepare_execution(call, validators=validators)
    assert build.call_count == 5 and not CALLS
