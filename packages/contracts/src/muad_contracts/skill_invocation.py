"""Business CLI arguments and the Skill invocation contract."""

from __future__ import annotations

import re
from typing import Any, Literal, Self

from pydantic import ConfigDict, Field, model_validator

from .tasks import ContractModel

MAX_SKILL_ARGV_ITEMS = 256
MAX_SKILL_ARGV_BYTES = 64 * 1024

#: Long option names accepted by ``argv`` invocation; the leading ``--`` is implicit.
ARGV_OPTION_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
RESERVED_ARGV_OPTIONS = frozenset({"help", "version"})
#: ``argv`` options are scalar command-line tokens; structured values cannot be expressed.
ARGV_SCALAR_TYPES = frozenset({"string", "integer", "number", "boolean"})


def validate_platform_keys(raw: object, *, allow_empty: bool) -> tuple[str, ...]:
    """Validate the declaration and preserve first occurrence order."""
    if not isinstance(raw, list) or (not allow_empty and not raw):
        raise ValueError("invalid platform list")
    if any(not isinstance(key, str) or not key.strip() for key in raw):
        raise ValueError("invalid platform key")
    return tuple(dict.fromkeys(key.strip() for key in raw))


def validate_skill_argv(value: object) -> tuple[str, ...]:
    """Preserve argument boundaries; reject invalid OS arguments before execution."""
    if not isinstance(value, (list, tuple)):
        raise ValueError("argv must be an array of strings")
    if len(value) > MAX_SKILL_ARGV_ITEMS:
        raise ValueError("argv exceeds the argument count limit")
    size = 0
    for argument in value:
        if not isinstance(argument, str) or "\x00" in argument:
            raise ValueError("argv must contain only strings without NUL bytes")
        try:
            size += len(argument.encode("utf-8")) + 1
        except UnicodeEncodeError as exc:
            raise ValueError("argv must contain valid UTF-8 strings") from exc
        if size > MAX_SKILL_ARGV_BYTES:
            raise ValueError("argv exceeds the byte limit")
    return tuple(value)


class SkillInvocationContract(ContractModel):
    """Skill 的调用契约：只描述默认入口的通道与参数形状。

    契约随不可变 artifact 冻结，定时任务 preflight 与对话直接调用共用同一份事实。
    业务结果（空输出、业务错误、超时）不在契约范围内。
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    version: Literal[1] = 1
    invocation: Literal["argv", "stdin"]
    contract_schema: dict[str, Any] = Field(alias="schema")
    #: 声明哪个参数是“最终要执行的指令”，审核只送审该字段的值；
    #: 连接/路由参数（host、ticket、path 等）不参与审核。必须是 schema 的 string 属性。
    command_field: str | None = None
    #: 声明哪个参数是“动作选择器”（如 exec/list/result），供 runtime 解析 frontmatter
    #: 顶层 `read_only_actions`（SkillManifest 一等字段）：只有该字段的取值命中只读
    #: 动作词表时才按读操作登记。必须是 schema 的 string 属性；缺省按 `action`
    #: （即 `--action`）解析，且只对 argv 通道生效（stdin 非空一律按写）。
    action_field: str | None = None

    @model_validator(mode="after")
    def _validate_schema(self) -> Self:
        _check_contract_schema(self.contract_schema, invocation=self.invocation)
        self._validate_string_field(self.command_field, "command_field")
        self._validate_string_field(self.action_field, "action_field")
        return self

    def _validate_string_field(self, field: str | None, label: str) -> None:
        if field is None:
            return
        properties = self.contract_schema.get("properties") or {}
        definition = properties.get(field)
        if definition is None:
            raise ValueError(f"{label} {field!r} is not a declared property")
        if definition.get("type") != "string":
            raise ValueError(f"{label} must reference a string property")


def _check_contract_schema(schema: dict[str, Any], *, invocation: str) -> None:
    """校验契约 schema 的可调用形状；具体值校验在执行边界完成。"""
    if schema.get("type") != "object":
        raise ValueError("schema.type must be 'object'")
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        raise ValueError("schema.properties must be an object")
    if schema.get("additionalProperties") is not False:
        raise ValueError("schema.additionalProperties must be false")
    required = schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(name, str) for name in required):
        raise ValueError("schema.required must be an array of strings")
    if len(set(required)) != len(required):
        raise ValueError("schema.required must not contain duplicates")
    unknown = [name for name in required if name not in properties]
    if unknown:
        raise ValueError(
            "schema.required references undeclared properties: " + ", ".join(unknown)
        )
    for name, definition in properties.items():
        if not isinstance(name, str) or not name:
            raise ValueError("schema property names must be non-empty strings")
        if "\x00" in name:
            raise ValueError("schema property names must not contain NUL bytes")
        if not isinstance(definition, dict):
            raise ValueError(f"schema property {name!r} must be an object")
        if invocation == "argv":
            if name in RESERVED_ARGV_OPTIONS:
                raise ValueError(f"argv option {name!r} is reserved")
            if ARGV_OPTION_NAME_PATTERN.fullmatch(name) is None:
                raise ValueError(
                    f"argv option {name!r} must be a long option name without '--'"
                )
            _check_argv_value_type(name, definition)


def _check_argv_value_type(name: str, definition: dict[str, Any]) -> None:
    """argv 只能承载标量文本：结构化类型会让契约在运行时永远无法满足。

    只保证「声明出来的类型在命令行上可表达」。``array``/``object``/``null`` 以及多类型
    数组都无法用一个字符串 token 表达，留到调用时只会被反复判 INVALID_VALUE 打回。
    """
    declared = definition.get("type")
    if declared is None:
        return
    if not isinstance(declared, str) or declared not in ARGV_SCALAR_TYPES:
        allowed = ", ".join(sorted(ARGV_SCALAR_TYPES))
        raise ValueError(f"argv option {name!r} type must be one of {allowed}")
