"""Shape and rendered-value validation for a Skill invocation contract.

The contract covers the **default entrypoint** only; callers decide whether the selected
script is the default entrypoint. This module has no I/O and does not execute the Skill.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

import jsonschema
from jsonschema import FormatChecker
from muad_contracts import SkillInvocationContract
from muad_contracts.skill_invocation import validate_skill_argv
from pydantic import ValidationError

ValidationPhase = Literal["shape", "rendered"]
CONTRACT_MISSING = "CONTRACT_MISSING"
CONTRACT_INVALID = "CONTRACT_INVALID"

#: argv 元素格式错误时的自纠提示——比 repair 动作名更直接，模型据此一步改对。
_ARGV_ELEMENT_HINTS = {
    "POSITIONAL_NOT_SUPPORTED": (
        "argv 只接受 --option value 形式的元素；接收文本/命令的技能要把整段内容放进对应长选项的"
        "同一个值里，不要按空格拆成多个元素；需要 shell 语法（管道/重定向/引号）时用 sh -c \"...\" 包一层。"
    ),
    "SHORT_OPTION_NOT_SUPPORTED": "argv 只接受长选项（--option value），短选项不受支持。",
}


class SkillContractError(ValueError):
    """A contract problem the caller translates into its own tool error."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        detail: Mapping[str, Any],
        retryable: bool,
    ) -> None:
        self.message = message
        self.reason = reason
        self.detail = dict(detail)
        self.retryable = retryable
        super().__init__(message)

    @property
    def diagnostic(self) -> dict[str, object] | None:
        repair = self.detail.get("repair")
        if self.reason in (CONTRACT_MISSING, CONTRACT_INVALID):
            detail = {"reason": self.reason}
            if repair == "REIMPORT_SKILL":
                detail["repair"] = repair
            return {"detail": detail, "action_owner": "ADMIN"}
        if self.reason not in (
            "CHANNEL_MISMATCH", "BOOLEAN_MUST_BE_FLAG", "MISSING_VALUE", "DUPLICATE_OPTION",
            "INVALID_OPTION", "UNKNOWN_OPTION", "INVALID", "INVALID_TYPE", "INVALID_VALUE",
            "INVALID_FORMAT", "MISSING_REQUIRED", "UNKNOWN_ARGUMENT", "POSITIONAL_NOT_SUPPORTED",
            "SHORT_OPTION_NOT_SUPPORTED",
        ):
            return None
        detail = {"reason": self.reason}
        if repair in (
            "FIX_SKILL_ARGV", "FIX_SKILL_INPUT", "PROVIDE_SKILL_ARGV",
            "PROVIDE_SKILL_INPUT", "USE_DECLARED_CHANNEL", "USE_LONG_OPTIONS",
        ):
            detail["repair"] = repair
        return {"detail": detail}


class SkillInvocationError(ValueError):
    """A fixable invocation error; callers translate it to a field/tool error."""

    def __init__(
        self,
        *,
        field: str,
        reason: str,
        repair: str,
        invocation: str,
        required: Sequence[str] = (),
        allowed_values: Sequence[str] = (),
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        self.field = field
        self.reason = reason
        self.repair = repair
        self.invocation = invocation
        self.required = tuple(required)
        self.allowed_values = tuple(allowed_values)
        self.detail = dict(detail or {})
        super().__init__(f"{field}: {reason}")

    def as_detail(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "field": self.field,
            "reason": self.reason,
            "repair": self.repair,
            "invocation": self.invocation,
        }
        if self.required:
            data["required"] = list(self.required)
        if self.allowed_values:
            data["allowed_values"] = list(self.allowed_values)
        if self.detail:
            data["detail"] = dict(self.detail)
        return data


def guard_skill_invocation(
    frontmatter: Mapping[str, Any] | None,
    *,
    input_data: Mapping[str, Any],
    argv: Sequence[str],
) -> None:
    """Validate the default entrypoint's declared channel and rendered values."""
    raw = frontmatter.get("invocation_contract") if isinstance(frontmatter, Mapping) else None
    if raw is None:
        raise SkillContractError(
            "Skill invocation contract is missing; re-import the Skill",
            reason=CONTRACT_MISSING,
            detail={"reason": CONTRACT_MISSING, "repair": "REIMPORT_SKILL"},
            retryable=False,
        )
    try:
        contract = SkillInvocationContract.model_validate(raw)
    except ValidationError as exc:
        raise SkillContractError(
            "Skill invocation contract is invalid; re-import the Skill",
            reason=CONTRACT_INVALID,
            detail={"reason": CONTRACT_INVALID, "repair": "REIMPORT_SKILL"},
            retryable=False,
        ) from exc
    try:
        validate_skill_invocation(
            contract,
            input_data=input_data,
            argv=argv,
            phase="rendered",
        )
    except SkillInvocationError as exc:
        raise SkillContractError(
            f"{exc.field}: {exc.reason}",
            reason=exc.reason,
            detail=exc.as_detail(),
            retryable=True,
        ) from exc


def validate_skill_invocation(
    contract: SkillInvocationContract,
    *,
    input_data: Mapping[str, Any],
    argv: Sequence[str],
    phase: ValidationPhase,
) -> None:
    """Validate one call against the declared channel.

    ``shape`` checks structure, required keys, unknown keys and templates; ``rendered``
    additionally checks concrete values (``format``/``pattern``/``enum``/range).
    """
    schema = contract.contract_schema
    properties = schema["properties"]
    if contract.invocation == "argv":
        if input_data:
            raise SkillInvocationError(
                field="payload.input",
                reason="CHANNEL_MISMATCH",
                repair="USE_DECLARED_CHANNEL",
                invocation="argv",
            )
        parsed = _parse_argv(argv, properties)
        _check_required(
            parsed,
            schema,
            field="payload.argv",
            invocation="argv",
            allowed_values=_argv_allowed_values(properties),
        )
        if phase == "rendered":
            _validate_values(
                _coerce_argv_values(
                    parsed,
                    properties,
                    field="payload.argv",
                    allowed_values=_argv_allowed_values(properties),
                ),
                schema,
                field="payload.argv",
                invocation="argv",
                allowed_values=_argv_allowed_values(properties),
            )
        return

    if argv:
        raise SkillInvocationError(
            field="payload.argv",
            reason="CHANNEL_MISMATCH",
            repair="USE_DECLARED_CHANNEL",
            invocation="stdin",
        )
    if not isinstance(input_data, Mapping):
        raise SkillInvocationError(
            field="payload.input",
            reason="INVALID_TYPE",
            repair="PROVIDE_SKILL_INPUT",
            invocation="stdin",
        )
    allowed_values = tuple(properties)
    _check_unknown(
        input_data,
        properties,
        field="payload.input",
        invocation="stdin",
        allowed_values=allowed_values,
    )
    _check_required(
        input_data,
        schema,
        field="payload.input",
        invocation="stdin",
        allowed_values=allowed_values,
    )
    if phase == "rendered":
        _validate_values(
            dict(input_data),
            schema,
            field="payload.input",
            invocation="stdin",
            allowed_values=allowed_values,
        )


def _parse_argv(argv: Sequence[str], properties: Mapping[str, Any]) -> dict[str, Any]:
    try:
        tokens = validate_skill_argv(argv)
    except ValueError as exc:
        raise SkillInvocationError(
            field="payload.argv",
            reason="INVALID",
            repair="PROVIDE_SKILL_ARGV",
            invocation="argv",
            detail={"message": str(exc)},
        ) from exc

    parsed: dict[str, Any] = {}
    allowed_values = _argv_allowed_values(properties)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--" or not token.startswith("--"):
            reason = (
                "POSITIONAL_NOT_SUPPORTED"
                if not token.startswith("-")
                else "SHORT_OPTION_NOT_SUPPORTED"
            )
            raise SkillInvocationError(
                field="payload.argv",
                reason=reason,
                repair="USE_LONG_OPTIONS",
                invocation="argv",
                detail={"hint": _ARGV_ELEMENT_HINTS[reason]},
            )
        name, separator, value = token[2:].partition("=")
        if not name:
            raise SkillInvocationError(
                field="payload.argv",
                reason="INVALID_OPTION",
                repair="USE_LONG_OPTIONS",
                invocation="argv",
            )
        if name not in properties:
            raise SkillInvocationError(
                field="payload.argv",
                reason="UNKNOWN_OPTION",
                repair="PROVIDE_SKILL_ARGV",
                invocation="argv",
                allowed_values=allowed_values,
            )
        if name in parsed:
            raise SkillInvocationError(
                field="payload.argv",
                reason="DUPLICATE_OPTION",
                repair="PROVIDE_SKILL_ARGV",
                invocation="argv",
            )
        definition = properties[name]
        is_boolean = isinstance(definition, Mapping) and definition.get("type") == "boolean"
        if separator:
            if is_boolean:
                raise SkillInvocationError(
                    field="payload.argv",
                    reason="BOOLEAN_MUST_BE_FLAG",
                    repair="PROVIDE_SKILL_ARGV",
                    invocation="argv",
                    allowed_values=(f"--{name}",),
                )
            parsed[name] = value
        elif is_boolean:
            parsed[name] = True
        else:
            index += 1
            if index >= len(tokens) or tokens[index].startswith("--"):
                raise SkillInvocationError(
                    field="payload.argv",
                    reason="MISSING_VALUE",
                    repair="PROVIDE_SKILL_ARGV",
                    invocation="argv",
                    allowed_values=allowed_values,
                )
            parsed[name] = tokens[index]
        index += 1
    return parsed


_INTEGER_TEXT = re.compile(r"[+-]?[0-9]+")
_NUMBER_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _coerce_argv_values(
    values: Mapping[str, Any],
    properties: Mapping[str, Any],
    *,
    field: str,
    allowed_values: Sequence[str],
) -> dict[str, Any]:
    """按契约声明把 argv 的 text 归一成标量，再交给值校验。

    argv 的每个 token 都是字符串（命令行只有字节，没有类型），契约却可以声明
    `integer`/`number`。不归一时这类选项在 argv 通道下无解：模型只能给字符串，
    字符串必然对不上类型声明。归一**只在 rendered 阶段做**——shape 阶段的值可能是
    `{{previous_day}}` 这类模板；归一结果**只用于校验**，执行时传给子进程的仍是原始 token。
    """
    coerced: dict[str, Any] = {}
    for name, value in values.items():
        definition = properties.get(name)
        declared = definition.get("type") if isinstance(definition, Mapping) else None
        if isinstance(value, str) and declared in {"integer", "number"}:
            coerced[name] = _coerce_number(
                value,
                declared,
                field=f"{field}.{name}",
                allowed_values=allowed_values,
            )
        else:
            coerced[name] = value
    return coerced


def _coerce_number(
    text: str,
    declared: str,
    *,
    field: str,
    allowed_values: Sequence[str],
) -> int | float:
    pattern = _INTEGER_TEXT if declared == "integer" else _NUMBER_TEXT
    if pattern.fullmatch(text) is None:
        raise SkillInvocationError(
            field=field,
            reason="INVALID_VALUE",
            repair="FIX_SKILL_ARGV",
            invocation="argv",
            allowed_values=allowed_values,
            detail={"validator": "type", "expected": declared},
        )
    try:
        value = int(text) if declared == "integer" else float(text)
    except (ValueError, OverflowError) as exc:
        raise SkillInvocationError(
            field=field,
            reason="INVALID_VALUE",
            repair="FIX_SKILL_ARGV",
            invocation="argv",
            allowed_values=allowed_values,
            detail={"validator": "type", "expected": declared},
        ) from exc
    if isinstance(value, float) and not math.isfinite(value):
        raise SkillInvocationError(
            field=field,
            reason="INVALID_VALUE",
            repair="FIX_SKILL_ARGV",
            invocation="argv",
            allowed_values=allowed_values,
            detail={"validator": "type", "expected": declared},
        )
    return value


def _check_required(
    values: Mapping[str, Any],
    schema: Mapping[str, Any],
    *,
    field: str,
    invocation: str,
    allowed_values: Sequence[str],
) -> None:
    missing = [name for name in schema.get("required", []) if name not in values]
    if not missing:
        return
    raise SkillInvocationError(
        field=field,
        reason="MISSING_REQUIRED",
        repair="PROVIDE_SKILL_ARGV" if invocation == "argv" else "PROVIDE_SKILL_INPUT",
        invocation=invocation,
        required=missing,
        allowed_values=allowed_values,
    )


def _check_unknown(
    values: Mapping[str, Any],
    properties: Mapping[str, Any],
    *,
    field: str,
    invocation: str,
    allowed_values: Sequence[str],
) -> None:
    unknown = [name for name in values if name not in properties]
    if not unknown:
        return
    raise SkillInvocationError(
        field=field,
        reason="UNKNOWN_ARGUMENT",
        repair="PROVIDE_SKILL_INPUT",
        invocation=invocation,
        detail={"unknown": unknown},
        allowed_values=allowed_values,
    )


def _validate_values(
    values: dict[str, Any],
    schema: Mapping[str, Any],
    *,
    field: str,
    invocation: str,
    allowed_values: Sequence[str],
) -> None:
    try:
        jsonschema.validate(
            instance=values,
            schema=schema,
            format_checker=FormatChecker(),
        )
    except jsonschema.SchemaError as exc:
        raise SkillInvocationError(
            field=field,
            reason="CONTRACT_INVALID",
            repair="REIMPORT_SKILL",
            invocation=invocation,
            detail={"message": exc.message},
        ) from exc
    except jsonschema.ValidationError as exc:
        reason = "INVALID_FORMAT" if exc.validator == "format" else "INVALID_VALUE"
        path = ".".join(str(part) for part in exc.absolute_path) or field
        raise SkillInvocationError(
            field=f"{field}.{path}" if path != field else field,
            reason=reason,
            repair="FIX_SKILL_ARGV" if invocation == "argv" else "FIX_SKILL_INPUT",
            invocation=invocation,
            allowed_values=allowed_values,
            detail={
                "validator": str(exc.validator),
                "expected": exc.validator_value,
            },
        ) from exc


def _argv_allowed_values(properties: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(f"--{name}" for name in properties)
