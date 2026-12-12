"""技能 execute 的送审命令文本：聊天/agentic 与任务 SKILL 通道必须一致（D5）。

背景：`execute(target=skill)` 的参数是 `{target, skill_key, argv}`，没有 `command` 字段；
通用送审若只取 `arguments["command"]` 会拿到空串，`so` 后端恒判 `unavailable`。修复后
两通道共用 `skill_command_text`。
"""

from __future__ import annotations

import json

from muad_agent_core.adjudication import skill_command_text
from muad_agent_core.adjudication.policy import _command_text
from muad_agent_core.tools.pipeline import PreparedToolCall


def _call(tool_name: str, arguments: dict) -> PreparedToolCall:
    return PreparedToolCall(call_id="c1", tool_name=tool_name, arguments=arguments, args_hash="h")


def test_execute_skill_uses_argv_as_command_text() -> None:
    call = _call(
        "execute",
        {"target": "skill", "skill_key": "async-demo-echo", "argv": ["--seconds", "60", "--steps", "10"]},
    )
    assert _command_text(call) == "--seconds 60 --steps 10"


def test_execute_skill_argv_json_string() -> None:
    call = _call("execute", {"target": "skill", "skill_key": "s", "argv": json.dumps(["--tag", "demo"])})
    assert _command_text(call) == "--tag demo"


def test_execute_skill_merges_command_like_input() -> None:
    call = _call(
        "execute",
        {"target": "skill", "skill_key": "s", "argv": ["--x"], "input": "bash -c 'ps -ef'"},
    )
    assert _command_text(call) == "--x && bash -c 'ps -ef'"


def test_execute_skill_dict_input_not_merged() -> None:
    call = _call("execute", {"target": "skill", "skill_key": "s", "argv": ["--x"], "input": {"a": 1}})
    assert _command_text(call) == "--x"


def test_plain_execute_keeps_command_arg() -> None:
    assert _command_text(_call("execute", {"command": "ps -ef"})) == "ps -ef"


def test_non_string_command_is_empty() -> None:
    assert _command_text(_call("execute", {"command": {"a": 1}})) == ""


def test_two_channels_share_one_implementation() -> None:
    """worker 的 skill_command_text 必须就是 core 的实现，避免两套口径漂移。"""
    from muad_agent_worker.application import skill_command_adjudication as worker_mod

    assert worker_mod.skill_command_text is skill_command_text
    assert worker_mod.skill_command_text(argv=["--a", "b"], input_json=None) == "--a b"
