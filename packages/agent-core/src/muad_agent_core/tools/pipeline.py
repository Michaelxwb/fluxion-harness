"""The single tool boundary: validate, hook, revalidate, authorize, execute, audit."""

from __future__ import annotations

import inspect
import json
import math
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from itertools import islice
from time import monotonic
from typing import Any, Protocol, cast
from uuid import UUID

import jsonschema
from muad_contracts import ToolRetrySafety, canonical_json
from muad_contracts.canonical import ensure_strict_json
from muad_logging import get_logger
from muad_logging.redaction import redact_value
from pydantic import JsonValue, TypeAdapter

from ..hooks.pipeline import HookEvent, HookPipeline
from .identity import PreparedCall, ReadOperation, ToolCall
from .outcome import (
    ExecutionOutcome,
    RetryDisposition,
    bounded_preview,
    policy_denied_outcome,
    tool_exception_outcome,
)
from .registry import ToolDefinition, ToolEffect, ToolNotFoundError, ToolRegistry
from .result import ToolError, ToolExecutionResult, ToolResult, failure_result

logger = get_logger(__name__)

JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
REDACTED_KEYS = frozenset({"api_key", "secret", "token", "password"})


def _render_example(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _simple_schema(value: object, depth: int = 0, budget: Iterator[int] | None = None) -> bool:
    """Limit validation work before constructing a candidate."""
    if budget is None:
        budget = iter(range(64))
    if depth > 6 or next(budget, None) is None:
        return False
    if isinstance(value, dict):
        if len(value) > 12 or value.get("writeOnly"):
            return False
        for key, child in value.items():
            if len(key) > 64 or key.startswith("$") or key == "patternProperties":
                return False
            if key == "format" and child != "email":
                return False
            if key == "pattern" and child not in ("^[0-9]+$", "^[a-z0-9_-]+$"):
                return False
            if not _simple_schema(child, depth + 1, budget):
                return False
    if isinstance(value, list):
        return len(value) <= 8 and all(_simple_schema(v, depth + 1, budget) for v in value)
    if isinstance(value, str):
        return len(value) <= 128
    if isinstance(value, (int, float)):
        return abs(value) <= 10**12
    return True


def _candidates(schema: Mapping[str, Any], upper: bool) -> Iterator[object]:
    if isinstance(schema.get("default"), (bool, int, float)):
        yield schema["default"]
    for item in schema.get("enum", ()):
        if isinstance(item, (str, int, float)):
            yield item
    for branch in schema.get("oneOf", schema.get("anyOf", ())):
        if isinstance(branch, dict):
            yield from _candidates(branch, upper)
    kind = schema.get("type")
    if kind in ("integer", "number"):
        bounds = [schema.get("minimum"), schema.get("maximum")]
        if "exclusiveMinimum" in schema:
            bounds[0] = math.floor(schema["exclusiveMinimum"]) + 1
        if "exclusiveMaximum" in schema:
            bounds[1] = math.ceil(schema["exclusiveMaximum"]) - 1
        yield from (reversed(bounds) if upper else bounds)
        yield schema.get("multipleOf", 1)
        yield 0
    elif kind == "string":
        length = schema.get("minLength", 0)
        if length <= 64:
            if schema.get("format") == "email":
                yield "user@example.com"
            yield "str"
            yield "a" * max(1, int(length))
            yield "0" * max(1, int(length))
    elif kind == "boolean":
        yield True
    elif kind == "array":
        yield []
    elif kind == "object":
        properties = schema.get("properties", {})
        result = {}
        for name in schema.get("required", ()):
            value = _schema_example(properties.get(name), name)
            if value is None or isinstance(value, (list, dict)):
                return
            result[name] = value
        yield result


def _schema_example(
    schema: object, name: str, upper: bool = False
) -> object | None:
    if not isinstance(schema, dict) or not _simple_schema(schema):
        return None
    if any(key in name.lower() for key in REDACTED_KEYS):
        return None
    validator = jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
    )
    for candidate in islice(_candidates(schema, upper), 12):
        if candidate is not None and validator.is_valid(candidate):
            return candidate
    return None


def _with_example(message: str, name: str, schema: object, upper: bool = False) -> str:
    example = _schema_example(schema, name, upper)
    if example is None:
        return message
    result = f"{message}; example: {name} = {_render_example(example)}"
    return result if len(result.encode()) <= 1024 else message


def _argument_validator(schema: Mapping[str, Any]) -> jsonschema.protocols.Validator:
    cls = jsonschema.validators.validator_for(schema)
    cls.check_schema(cast(dict[str, Any], schema))
    return cls(schema)


def _validate_arguments(
    validator: jsonschema.protocols.Validator, arguments: Mapping[str, JsonValue]
) -> None:
    # 与 jsonschema.validate 一致，多错时须选 best_match，不能只取首错。
    error = jsonschema.exceptions.best_match(validator.iter_errors(arguments))
    if error is not None:
        raise error


def _schema_snapshot(schema: Mapping[str, Any]) -> str | None:
    # 嵌套定义仍可变。必须保留关键字次序（影响选错）及布尔值与数字的区别。
    try:
        return json.dumps(schema, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        # 扩展类型无法比较时，第二次按原流程重新准备。
        return None


class ArgumentValidators:
    """One execution owns at most one private schema per used tool."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[str, jsonschema.protocols.Validator]] = {}

    def for_tool(self, definition: ToolDefinition) -> jsonschema.protocols.Validator:
        schema = definition.input_schema
        snapshot = _schema_snapshot(schema)
        if snapshot is None:
            return _argument_validator(schema)
        entry = self._entries.get(definition.name)
        if entry is not None and entry[0] == snapshot and entry[1].schema == schema:
            return entry[1]
        # A hook may mutate nested objects and restore equal content before another call resumes.
        private = json.loads(snapshot)
        if private != schema:
            return _argument_validator(schema)
        validator = _argument_validator(private)
        self._entries[definition.name] = (snapshot, validator)
        return validator


def schema_problem(error: jsonschema.ValidationError) -> str:
    """Describe the constraint without rendering the supplied values."""
    schema = error.schema if isinstance(error.schema, Mapping) else {}
    rule = error.validator
    prefix = "invalid tool arguments: "
    parts = [str(part)[:48] for part in islice(error.absolute_path, 4)]
    where = ".".join(parts) or "arguments"
    properties = schema.get("properties", {})
    if rule == "required" and isinstance(error.instance, Mapping):
        missing = next((k for k in schema["required"] if k not in error.instance), None)
        if missing is not None:
            message = prefix + "missing required field(s) " + missing[:64]
            return _with_example(message, missing[:64], properties.get(missing))
    if rule == "additionalProperties" and isinstance(error.instance, Mapping):
        unknown = next((k for k in error.instance if k not in properties), "")
        allowed = sorted(k[:32] for k in islice(properties, 6))
        return prefix + f"unexpected field(s) {unknown[:32]}; allowed: " + ", ".join(allowed)
    message = prefix + where
    value = error.validator_value
    operators = {"minimum": ">=", "exclusiveMinimum": ">", "maximum": "<=", "exclusiveMaximum": "<"}
    if rule == "type" and isinstance(value, str):
        message += f" must be {value}"
    elif rule in operators and _simple_schema(value):
        message += f" must be {operators[rule]} {value}"
    elif (
        rule == "enum" and isinstance(value, list) and _simple_schema(schema)
        and not any(k in where.lower() for k in REDACTED_KEYS)
    ):
        choices = [str(v) for v in value if isinstance(v, (str, int, float))]
        message += " must be one of " + ", ".join(choices) if len(choices) == len(value) else " failed enum"
    elif rule in ("minItems", "maxItems") and _simple_schema(value):
        op = "at least" if rule == "minItems" else "at most"
        message += f" must have {op} {value} item(s)"
    else:
        message += f" failed {rule}"
    if len(message.encode()) > 1024:
        return prefix + f"{where} failed {rule}"
    return _with_example(message, where, schema, rule in ("maximum", "exclusiveMaximum"))


def compute_args_hash(arguments: Mapping[str, object]) -> str:
    redacted = redact_value(
        {key: value for key, value in arguments.items() if key.lower() not in REDACTED_KEYS}
    )
    return "sha256:" + sha256(canonical_json(redacted).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class PreparedToolCall:
    call_id: str
    tool_name: str
    arguments: dict[str, JsonValue]
    args_hash: str
    model_name: str = ""
    read_operation: ReadOperation | None = None
    #: skill 契约声明的“最终指令”字段；审核只送审该字段的值。
    command_field: str | None = None


@dataclass(frozen=True, slots=True)
class ToolPolicyDecision:
    allowed: bool
    reason: str = ""
    error_code: str | None = None
    #: 审核元数据（中立 dict，由 policy 填充、审计写入方消费）：不引入 runtime 类型，
    #: 让 agent-core 保持对审核实现无依赖。无审核时保持 None。
    audit: Mapping[str, JsonValue] | None = None


#: 授权回调：同步或异步均可。同步返回值直接使用，异步则 await。
ToolPolicy = Callable[[PreparedToolCall], ToolPolicyDecision | Awaitable[ToolPolicyDecision]]


class ReviewRequired(Exception):
    """审核判定需人工确认：本回合不执行 handler，回合末挂起（design §3.2.4）。

    由 policy 在 `prepare_execution` 的 policy 卡点抛出；`_prepare_call` 收成
    `PENDING_REVIEW` 终态（不调 handler），并参与回合末挂起与冻结重放。
    `command_id` 即 `tool_call_id`，`final_command_text` 是送审且将要下发的同一份冻结串；
    `reason` 回给人工卡展示。
    """

    def __init__(
        self,
        command_id: str,
        final_command_text: str,
        reason: str,
        *,
        audit: dict[str, object] | None = None,
    ) -> None:
        super().__init__(reason or "command requires human review")
        self.command_id = command_id
        self.final_command_text = final_command_text
        self.reason = reason
        #: 审核裁决元数据（decision/adjudicator_ref 等），供审计落库（design §438）。
        self.audit = audit


async def _resolve_policy(policy: ToolPolicy, call: PreparedToolCall) -> ToolPolicyDecision:
    """统一同步/异步 policy 的取用，保证异步审核与原有同步校验的调用顺序不变。"""
    outcome = policy(call)
    if inspect.isawaitable(outcome):
        return await outcome
    return outcome


@dataclass(frozen=True, slots=True)
class ToolExecutionAudit:
    prepared: PreparedToolCall
    definition: ToolDefinition | None
    status: str
    error_code: str | None
    started_at: datetime
    latency_ms: int
    outcome: ExecutionOutcome | None = None
    #: 审核元数据（来自命中的 `ToolPolicyDecision.audit`）；无审核时 None。
    audit: Mapping[str, JsonValue] | None = None


class AuditPort(Protocol):
    def prepare(self, call: PreparedToolCall) -> None: ...

    async def record(self, event: ToolExecutionAudit) -> None: ...


@dataclass(frozen=True, slots=True)
class RunnableToolCall:
    """校验/授权通过、可以进入 handler IO 的调用（并发批只包住这一段）。"""

    prepared: PreparedToolCall
    definition: ToolDefinition
    dispatch: PreparedCall
    #: 审核元数据（policy 填充），供 `run_prepared` 的审计写入消费；无审核时 None。
    audit: Mapping[str, JsonValue] | None = None


#: Runner-owned pre-dispatch gate. It runs after validation/hooks and before policy/handler,
#: so policy denials and blocked attempts share one decision point.
DispatchGate = Callable[[PreparedCall], ToolExecutionResult | None]


def build_prepared_call(
    prepared: PreparedToolCall, definition: ToolDefinition
) -> PreparedCall:
    """把校验后的调用冻结成外部执行前的持久事实（参数只保留脱敏/有界预览）。"""
    source, skill_id, skill_key, tool_name = _call_source(
        prepared.tool_name, prepared.arguments
    )
    effect = definition.effect
    read = prepared.read_operation
    if source == "MCP" and definition.retry_safety is not ToolRetrySafety.READ_ONLY:
        effect = ToolEffect.EXTERNAL
    targets = (
        definition.write_targets(prepared.arguments)
        if definition.write_targets is not None
        else frozenset()
    )
    if (
        not targets
        and effect is not ToolEffect.READ
        and definition.retry_safety is not ToolRetrySafety.READ_ONLY
    ):
        targets = frozenset({f"tool:{tool_name or prepared.tool_name}"})
    operation_key = (
        definition.write_operation_key(prepared.arguments)
        if definition.write_operation_key is not None
        else None
    )
    return PreparedCall(
        call=ToolCall(
            call_id=prepared.call_id,
            name=prepared.tool_name,
            model_name=prepared.model_name or prepared.tool_name,
            arguments=prepared.arguments,
            read_operation=read,
        ),
        args_hash=prepared.args_hash,
        args_preview=_bounded_args_preview(prepared.arguments),
        source=source,
        skill_id=skill_id,
        skill_key=skill_key,
        tool_name=tool_name,
        execution_mode=definition.execution_mode,
        retry_safety=ToolRetrySafety.READ_ONLY if read is not None else definition.retry_safety,
        effect=ToolEffect.READ.value if read is not None else effect.value,
        write_targets=frozenset(target for target in targets if isinstance(target, str) and target)
        if read is None else frozenset(),
        write_operation_key=operation_key if read is None and isinstance(operation_key, str) and operation_key
        else None,
        read_operation=read,
    )


def _bounded_args_preview(
    arguments: Mapping[str, object], *, limit_bytes: int = 2048
) -> Mapping[str, object]:
    redacted = redact_value(dict(arguments))
    encoded = canonical_json(redacted)
    if len(encoded.encode("utf-8")) <= limit_bytes:
        return redacted if isinstance(redacted, Mapping) else {}
    return {
        "_truncated": True,
        "preview": bounded_preview(encoded, limit_bytes=limit_bytes),
    }


def _call_source(
    name: str, arguments: Mapping[str, object]
) -> tuple[str, UUID | None, str | None, str | None]:
    """从已冻结的工具名/参数投影来源；恢复只读这些事实，不重新解析当前配置。"""
    if name.startswith("mcp::"):
        parts = name.split("::", 2)
        return "MCP", None, None, parts[2] if len(parts) == 3 else None
    if name.startswith("skill::"):
        parts = name.split("::", 2)
        skill_id = None
        if len(parts) == 3:
            try:
                skill_id = UUID(parts[1])
            except ValueError:
                skill_id = None
        return "SKILL", skill_id, None, parts[2] if len(parts) == 3 else None
    if name == "execute" and arguments.get("target") == "skill":
        skill_key = arguments.get("skill_key")
        tool = arguments.get("tool")
        return (
            "SKILL",
            None,
            skill_key if isinstance(skill_key, str) else None,
            tool if isinstance(tool, str) else None,
        )
    return "PLATFORM", None, None, None


class ToolExecutionPipeline:
    def __init__(
        self,
        *,
        registry: ToolRegistry,
        audit: AuditPort | None = None,
        policy: ToolPolicy | None = None,
        hooks: HookPipeline | None = None,
    ) -> None:
        self._registry, self._audit, self._policy = registry, audit, policy
        self._hooks = hooks or HookPipeline()

    def prepare(
        self, *, call_id: str, tool_name: str, arguments: Mapping[str, object]
    ) -> PreparedToolCall:
        data = JSON_OBJECT.validate_python(ensure_strict_json(dict(arguments)))
        return PreparedToolCall(
            call_id=call_id,
            tool_name=tool_name,
            arguments=data,
            args_hash=compute_args_hash(data),
            model_name=self._registry.model_name_for(tool_name),
        )

    async def execute(self, prepared: PreparedToolCall) -> ToolExecutionResult:
        outcome = await self.prepare_execution(prepared)
        if isinstance(outcome, ToolExecutionResult):
            return outcome
        return await self.run_prepared(outcome)

    async def prepare_execution(
        self,
        prepared: PreparedToolCall,
        *,
        gate: DispatchGate | None = None,
        skip_policy: bool = False,
        validators: ArgumentValidators | None = None,
    ) -> RunnableToolCall | ToolExecutionResult:
        """按序校验和授权。人工批准后只跳过 policy，仍须校验和执行 gate。"""
        started_at, started = datetime.now(UTC), monotonic()
        if self._audit is not None:
            self._audit.prepare(prepared)
        definition: ToolDefinition | None = None
        execution: ToolExecutionResult | None = None
        audit: Mapping[str, JsonValue] | None = None
        try:
            definition = self._registry.get(prepared.tool_name)
            validators = validators or ArgumentValidators()
            _validate_arguments(validators.for_tool(definition), prepared.arguments)
            prepared = await self._validate_and_hook(prepared, definition)
            if self._audit is not None:
                self._audit.prepare(prepared)
            _validate_arguments(validators.for_tool(definition), prepared.arguments)
            if definition.read_operation is not None:
                read_operation = await definition.read_operation(prepared.arguments)
                prepared = replace(prepared, read_operation=read_operation)
            dispatch = build_prepared_call(prepared, definition)
            execution = gate(dispatch) if gate is not None else None
            if execution is None:
                execution, audit = await self._blocked(
                    prepared, definition, skip_policy=skip_policy
                )
        except (ToolNotFoundError, jsonschema.ValidationError, ToolError, ValueError) as exc:
            execution = self._preparation_failure(prepared, exc)
        except Exception as exc:
            await self._audit_preparation_exception(prepared, definition, started_at, started, exc)
            raise
        if execution is not None:
            await self._record_audit(
                prepared, definition, execution.status, execution.result.outcome.error_code,
                started_at, started, execution.result.outcome, audit,
            )
            return execution
        assert definition is not None  # 校验通过 ⇒ registry.get 已成功
        return RunnableToolCall(prepared, definition, dispatch, audit)

    def _preparation_failure(
        self,
        prepared: PreparedToolCall,
        error: ToolNotFoundError | jsonschema.ValidationError | ToolError | ValueError,
    ) -> ToolExecutionResult:
        if isinstance(error, ToolNotFoundError):
            unknown = ToolError("TOOL_NOT_FOUND", f"unknown tool: {prepared.tool_name}", retryable=True)
            return self._failure(prepared, unknown, status="NOT_FOUND")
        if isinstance(error, ToolError):
            return failure_result(self._call(prepared), error)
        # 实例可能含私有输入，只回字段与期望，不回显任何值。
        message = (
            schema_problem(error)
            if isinstance(error, jsonschema.ValidationError)
            else "invalid tool arguments"
        )
        return self._failure(prepared, ToolError("SCHEMA_INVALID", message, retryable=True))

    async def _audit_preparation_exception(
        self,
        prepared: PreparedToolCall,
        definition: ToolDefinition | None,
        started_at: datetime,
        started: float,
        exc: Exception,
    ) -> None:
        if isinstance(exc, ReviewRequired):
            # 待人工确认时交回 Runner 挂起，不记成执行失败。
            code = "COMMAND_REVIEW_REQUIRED"
            await self._record_audit(
                prepared,
                definition,
                "PENDING_REVIEW",
                code,
                started_at,
                started,
                tool_exception_outcome(
                    code=code, message=exc.reason or "command requires human review", retryable=False
                ),
                cast("Mapping[str, JsonValue] | None", exc.audit),
            )
            return
        code = str(getattr(exc, "code", "COMMON_INTERNAL_ERROR"))
        await self._record_audit(
            prepared,
            definition,
            "FAILED",
            code,
            started_at,
            started,
            tool_exception_outcome(
                code=code,
                message=str(exc),
                retryable=getattr(exc, "retryable", None),
                retry_after=getattr(exc, "retry_after", None),
            ),
        )

    async def run_prepared(self, runnable: RunnableToolCall) -> ToolExecutionResult:
        """handler IO + POST hook（可并发调用）；审计在本方法内完成。"""
        started_at, started = datetime.now(UTC), monotonic()
        try:
            execution = await self._invoke(runnable.prepared, runnable.definition)
            if execution.result.deferred:
                await self._record_audit(
                    runnable.prepared,
                    runnable.definition,
                    "DEFERRED",
                    None,
                    started_at,
                    started,
                    None,
                    runnable.audit,
                )
                return execution
        except ToolError as exc:
            execution = failure_result(self._call(runnable.prepared), exc)
            await self._record_audit(
                runnable.prepared,
                runnable.definition,
                execution.status,
                exc.code,
                started_at,
                started,
                execution.result.outcome,
                runnable.audit,
            )
            return execution
        except Exception as exc:
            error = str(getattr(exc, "code", "COMMON_INTERNAL_ERROR"))
            await self._record_audit(
                runnable.prepared,
                runnable.definition,
                "FAILED",
                error,
                started_at,
                started,
                tool_exception_outcome(
                    code=error,
                    message=str(exc),
                    retryable=getattr(exc, "retryable", None),
                    sent=getattr(exc, "sent", False) is True,
                    outcome_known=getattr(exc, "outcome_known", False) is True,
                ),
                runnable.audit,
            )
            raise
        await self._record_audit(
            runnable.prepared,
            runnable.definition,
            execution.status,
            execution.result.outcome.error_code,
            started_at,
            started,
            execution.result.outcome,
            runnable.audit,
        )
        return execution

    async def _record_audit(
        self,
        prepared: PreparedToolCall,
        definition: ToolDefinition | None,
        status: str,
        error: str | None,
        started_at: datetime,
        started: float,
        outcome: ExecutionOutcome | None,
        audit: Mapping[str, JsonValue] | None = None,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.record(
            ToolExecutionAudit(
                prepared,
                definition,
                status,
                error,
                started_at,
                int((monotonic() - started) * 1000),
                outcome=outcome,
                audit=audit,
            )
        )

    async def _blocked(
        self,
        call: PreparedToolCall,
        definition: ToolDefinition,
        *,
        skip_policy: bool = False,
    ) -> tuple[ToolExecutionResult | None, Mapping[str, JsonValue] | None]:
        """返回 (终态结果, 审核元数据)。放行时结果为 None，审核元数据透传给审计写入。

        `skip_policy=True` 时不跑 policy（用于已人工批准命令的再次执行），但仍要求 tools
        有 handler；无审核元数据（该次执行不是"审核裁决"）。
        """
        audit: Mapping[str, JsonValue] | None = None
        if self._policy is not None and not skip_policy:
            decision = await _resolve_policy(self._policy, call)
            audit = decision.audit
            if not decision.allowed:
                error = decision.error_code or "FORBIDDEN"
                identity = self._call(call)
                result = ToolResult(
                    content=ToolError(error, decision.reason).content(),
                    outcome=policy_denied_outcome(error, decision.reason),
                ).with_identity(identity)
                return ToolExecutionResult(identity, result, "POLICY_DENIED"), audit
            if audit and isinstance(audit.get("final_command_hash"), str):
                # 延迟导入：adjudication 包会反向依赖 tools，模块级导入会成环。
                from ..adjudication.audit import AuditConsistencyError, verify_command_hash

                command = call.arguments.get("command")
                final_command_hash = audit.get("final_command_hash")
                if isinstance(command, str) and isinstance(final_command_hash, str):
                    try:
                        verify_command_hash(final_command_hash, command)
                    except AuditConsistencyError as exc:
                        identity = self._call(call)
                        result = ToolResult(
                            content=ToolError("COMMAND_HASH_MISMATCH", str(exc)).content(),
                            outcome=policy_denied_outcome("COMMAND_HASH_MISMATCH", str(exc)),
                        ).with_identity(identity)
                        return ToolExecutionResult(identity, result, "POLICY_DENIED"), audit
        if definition.handler is None:
            return (
                self._failure(call, ToolError("NO_HANDLER", "no handler registered")),
                audit,
            )
        return None, audit

    async def _invoke(
        self,
        call: PreparedToolCall,
        definition: ToolDefinition,
    ) -> ToolExecutionResult:
        assert definition.handler is not None
        identity = self._call(call)
        result = await definition.handler(identity.arguments, call=identity)
        if not isinstance(result, ToolResult):
            raise TypeError(
                f"tool {definition.name!r} returned {type(result).__name__}, expected ToolResult"
            )
        if result.deferred:
            return ToolExecutionResult(identity, result.with_identity(identity), "DEFERRED")
        try:
            context = await self._hooks.run(
                HookEvent.POST_TOOL_USE,
                {
                    "call_id": call.call_id,
                    "tool": call.tool_name,
                    "arguments": call.arguments,
                    "result": result.content,
                },
            )
        except Exception as exc:
            control = result.outcome.control
            error = ToolError(
                "TOOL_POST_PROCESSING_FAILED",
                "The tool ran, but its result could not be processed. Verify it before running it again.",
                retryable=False,
                sent=control.sent,
                outcome_known=control.outcome_known,
            )
            failure = failure_result(identity, error)
            outcome = replace(
                failure.result.outcome,
                control=replace(control, retry_disposition=RetryDisposition.BLOCK),
            )
            preserved = replace(
                failure.result,
                outcome=outcome,
                artifacts=result.artifacts,
                follow_ups=result.follow_ups,
            )
            logger.warning("post_tool_hook_failed", extra={"error_type": type(exc).__name__})
            return replace(failure, result=preserved)
        updated = context.payload.get("result", result.content)
        if isinstance(updated, str) and updated != result.content:
            result = replace(result, content=updated)
        result = replace(result, externalizable=definition.externalizable_result)
        return ToolExecutionResult(identity, result.with_identity(identity), "SUCCEEDED")

    async def _validate_and_hook(
        self, call: PreparedToolCall, definition: ToolDefinition
    ) -> PreparedToolCall:
        context = await self._hooks.run(
            HookEvent.PRE_TOOL_USE,
            {
                "call_id": call.call_id,
                "tool": call.tool_name,
                "arguments": dict(call.arguments),
            },
        )
        payload = context.payload.get("arguments", call.arguments)
        if not isinstance(payload, Mapping):
            raise ToolError("SCHEMA_INVALID", "PRE_TOOL_USE returned invalid arguments")
        final = self.prepare(call_id=call.call_id, tool_name=call.tool_name, arguments=payload)
        return replace(final, model_name=call.model_name)

    @staticmethod
    def _call(prepared: PreparedToolCall) -> ToolCall:
        return ToolCall(
            call_id=prepared.call_id,
            name=prepared.tool_name,
            model_name=prepared.model_name or prepared.tool_name,
            arguments=prepared.arguments,
            read_operation=prepared.read_operation,
        )

    def _failure(
        self, prepared: PreparedToolCall, error: ToolError, *, status: str = "FAILED"
    ) -> ToolExecutionResult:
        return failure_result(self._call(prepared), error, status=status)
