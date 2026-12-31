"""execute 工具：技能契约声明的只读动作（list/result）不登记为未验证写。

回归 2026-12-31 技能重试门禁：结果未知后的“查证”通道（list/result）不能被
同技能的写悬案连带拦住。只读动作由 frontmatter 顶层 `read_only_actions` 声明
（配合 `invocation_contract.action_field` 定位动作参数），runtime 通用读取；
未声明的技能、未知动作、以及 stdin（input）非空的调用一律保持“按写处理”。

只读判定只在 execute 定义这一处求值（pipeline.build_prepared_call 唯一消费
write_targets/read_operation），因此本文件的 stdin 旁路断言即覆盖同步与异步
执行路径。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from muad_agent_core.tools import (
    ToolCall,
    ToolExecutionPipeline,
    ToolRegistry,
    ToolResult,
)
from muad_agent_tools.shared.execute import execute_definition
from muad_contracts import ToolRetrySafety


def _definition(manifests: dict[str, dict[str, Any]]):
    async def handler(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        return ToolResult("ok")

    return execute_definition(
        skill=handler,
        workspace=handler,
        platforms=True,
        workspace_target="ws",
        manifests=manifests,
    )


def _call(action: str, skill_key: str = "mss-host-exec") -> dict[str, Any]:
    return {
        "target": "skill",
        "skill_key": skill_key,
        "argv": ["--action", action, "--command", "placeholder"],
    }


READ_ONLY_MANIFEST = {
    "mss-host-exec": {
        "platforms": ["mssb_demo"],
        "read_only_actions": ["list", "result"],
    }
}


def test_declared_read_only_actions_have_no_write_targets() -> None:
    definition = _definition(READ_ONLY_MANIFEST)

    assert definition.write_targets(_call("list")) == frozenset()
    assert definition.write_targets(_call("result")) == frozenset()


def test_exec_action_still_registers_platform_write_targets() -> None:
    definition = _definition(READ_ONLY_MANIFEST)

    targets = definition.write_targets(_call("exec"))

    assert "skill:mss-host-exec" in targets
    assert "platform:mssb_demo" in targets


def test_action_with_equals_syntax_is_recognised() -> None:
    definition = _definition(READ_ONLY_MANIFEST)
    arguments = {
        "target": "skill",
        "skill_key": "mss-host-exec",
        "argv": ["--action=result", "--cmd-id", "cmd-1"],
    }

    assert definition.write_targets(arguments) == frozenset()


def test_skill_without_read_only_declaration_defaults_to_write() -> None:
    definition = _definition({"legacy-skill": {"platforms": ["mssb_demo"]}})

    assert definition.write_targets(_call("list", "legacy-skill")) == frozenset(
        {"skill:legacy-skill", "platform:mssb_demo"}
    )


async def test_declared_read_only_action_yields_read_operation() -> None:
    definition = _definition(READ_ONLY_MANIFEST)

    read = await definition.read_operation(_call("result"))

    assert read is not None
    assert read.scope == "skill:mss-host-exec:result"
    assert len(read.parameters_hash) == 64


async def test_exec_action_has_no_read_operation() -> None:
    definition = _definition(READ_ONLY_MANIFEST)

    assert await definition.read_operation(_call("exec")) is None


async def test_stdin_input_forces_write_treatment() -> None:
    """stdin 通道（input）非空时可携带与 argv 等价的写指令，不得借 --action 取得只读身份。"""
    definition = _definition(READ_ONLY_MANIFEST)
    arguments = {
        "target": "skill",
        "skill_key": "mss-host-exec",
        "argv": ["--action", "list"],
        "input": {"command": "systemctl restart nginx"},
    }

    assert definition.write_targets(arguments) == frozenset(
        {"skill:mss-host-exec", "platform:mssb_demo"}
    )
    assert await definition.read_operation(arguments) is None


async def test_empty_stdin_input_keeps_declared_read_only_action() -> None:
    definition = _definition(READ_ONLY_MANIFEST)
    arguments = {
        "target": "skill",
        "skill_key": "mss-host-exec",
        "argv": ["--action", "result", "--cmd-id", "cmd-1"],
        "input": {},
    }

    assert definition.write_targets(arguments) == frozenset()
    assert await definition.read_operation(arguments) is not None


async def test_read_only_call_is_prepared_as_read_operation() -> None:
    """PreparedCall 冻结事实：声明只读动作 effect=READ、READ_ONLY、无写目标/写操作键。"""
    definition = _definition(READ_ONLY_MANIFEST)
    registry = ToolRegistry()
    registry.register(definition)
    pipeline = ToolExecutionPipeline(registry=registry)
    prepared = pipeline.prepare(
        call_id="c1", tool_name="execute", arguments=_call("list")
    )

    runnable = await pipeline.prepare_execution(prepared)

    assert not isinstance(runnable, Exception)
    dispatch = runnable.dispatch  # type: ignore[union-attr]
    assert dispatch.effect == "READ"
    assert dispatch.retry_safety is ToolRetrySafety.READ_ONLY
    assert dispatch.write_targets == frozenset()
    assert dispatch.write_operation_key is None
    assert dispatch.read_operation is not None
    assert dispatch.read_operation.scope == "skill:mss-host-exec:list"


SELECTOR_MANIFEST = {
    "selector-skill": {
        "platforms": ["mssb_demo"],
        "invocation_contract": {"action_field": "op"},
        "read_only_actions": ["list"],
    }
}


def test_declared_action_field_locates_action_flag() -> None:
    """动作参数名由契约 action_field 声明（--op），runtime 不硬编码 --action。"""
    definition = _definition(SELECTOR_MANIFEST)
    arguments = {"target": "skill", "skill_key": "selector-skill", "argv": ["--op", "list"]}

    assert definition.write_targets(arguments) == frozenset()


async def test_declared_action_field_accepts_equals_syntax() -> None:
    definition = _definition(SELECTOR_MANIFEST)
    arguments = {"target": "skill", "skill_key": "selector-skill", "argv": ["--op=list"]}

    read = await definition.read_operation(arguments)

    assert read is not None
    assert read.scope == "skill:selector-skill:list"


def test_flag_outside_declared_action_field_stays_write() -> None:
    """契约声明动作字段为 op 时，--action 不再被当作动作选择器（安全默认按写）。"""
    definition = _definition(SELECTOR_MANIFEST)
    arguments = {"target": "skill", "skill_key": "selector-skill", "argv": ["--action", "list"]}

    assert "skill:selector-skill" in definition.write_targets(arguments)

def test_blank_or_non_string_action_field_falls_back_to_action() -> None:
    """action_field 为空串/非字符串时安全回落到 --action，不解析失败。"""
    for raw in ("", "   ", 7, None, ["op"]):
        manifest = {
            "selector-skill": {
                "platforms": ["mssb_demo"],
                "invocation_contract": {"action_field": raw},
                "read_only_actions": ["list"],
            }
        }
        definition = _definition(manifest)
        arguments = {"target": "skill", "skill_key": "selector-skill", "argv": ["--action", "list"]}

        assert definition.write_targets(arguments) == frozenset(), raw


async def test_stdin_input_with_read_only_action_is_prepared_as_write() -> None:
    """pipeline 端到端：--action list + 非空 input 仍按写准备（effect 非 READ、有写目标）。"""
    definition = _definition(READ_ONLY_MANIFEST)
    registry = ToolRegistry()
    registry.register(definition)
    pipeline = ToolExecutionPipeline(registry=registry)
    prepared = pipeline.prepare(
        call_id="c2",
        tool_name="execute",
        arguments={
            "target": "skill",
            "skill_key": "mss-host-exec",
            "argv": ["--action", "list"],
            "input": {"command": "systemctl restart nginx"},
        },
    )

    runnable = await pipeline.prepare_execution(prepared)

    assert not isinstance(runnable, Exception)
    dispatch = runnable.dispatch  # type: ignore[union-attr]
    assert dispatch.effect != "READ"
    assert dispatch.retry_safety is not ToolRetrySafety.READ_ONLY
    assert dispatch.write_targets
    assert dispatch.read_operation is None
