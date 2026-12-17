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


def _call(
    tool_name: str, arguments: dict, *, command_field: str | None = None
) -> PreparedToolCall:
    return PreparedToolCall(
        call_id="c1",
        tool_name=tool_name,
        arguments=arguments,
        args_hash="h",
        command_field=command_field,
    )


def test_execute_skill_uses_argv_as_command_text() -> None:
    call = _call(
        "execute",
        {"target": "skill", "skill_key": "async-demo-echo", "argv": ["--seconds", "60", "--steps", "10"]},
    )
    assert _command_text(call) == "--seconds 60 --steps 10"


def test_execute_skill_argv_json_string() -> None:
    call = _call("execute", {"target": "skill", "skill_key": "s", "argv": json.dumps(["--tag", "demo"])})
    assert _command_text(call) == "--tag demo"


def test_execute_skill_extracts_command_flag_value() -> None:
    """`--command` 声明命令时只审命令本体，不把 --host/--ticket 当成命令。"""
    call = _call(
        "execute",
        {
            "target": "skill",
            "skill_key": "mss-host-exec",
            "argv": ["--host", "30.30.12.2", "--command", "uname -a"],
        },
    )
    assert _command_text(call) == "uname -a"


def test_execute_skill_command_flag_equals_form_and_json_string() -> None:
    call = _call(
        "execute",
        {
            "target": "skill",
            "skill_key": "mss-host-exec",
            "argv": json.dumps(["--host", "h", "--command=hostname"]),
        },
    )
    assert _command_text(call) == "hostname"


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


def test_declared_command_field_argv_only_audits_command_value() -> None:
    """契约声明 command_field 后，只送审该字段值，host/ticket 等路由参数不送审。"""
    call = _call(
        "execute",
        {
            "target": "skill",
            "skill_key": "mss-host-exec",
            "argv": ["--host", "30.30.12.2", "--ticket", "t", "--script", "rm -rf /tmp/x"],
        },
        command_field="script",
    )
    assert _command_text(call) == "rm -rf /tmp/x"


def test_declared_command_field_reads_stdin_dict_field() -> None:
    """stdin dict 载荷按 command_field 取字段，解决 dict 命令不可见的缺口。"""
    call = _call(
        "execute",
        {
            "target": "skill",
            "skill_key": "sql-exec",
            "argv": [],
            "input": {"host": "h", "sql": "drop table t"},
        },
        command_field="sql",
    )
    assert _command_text(call) == "drop table t"


def test_declared_command_field_falls_back_to_default_flag_then_argv() -> None:
    with_default = _call(
        "execute",
        {"target": "skill", "skill_key": "s", "argv": ["--command", "ps aux"]},
        command_field="script",
    )
    assert _command_text(with_default) == "ps aux"
    fallback = _call(
        "execute",
        {"target": "skill", "skill_key": "s", "argv": ["--host", "h"]},
        command_field="script",
    )
    assert _command_text(fallback) == "--host h"
