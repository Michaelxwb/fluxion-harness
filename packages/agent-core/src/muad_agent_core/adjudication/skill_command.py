"""技能命令文本抽取（聊天 / 任务两通道共用口径，D5）。

同一技能的"命令"在不同通道必须送审同一串文本，否则同一技能会因通道不同得到不同裁决：
- 任务 SKILL 通道（`SkillTaskExecutor` → `SkillCommandAdjudicator`）用 `skill_command_text`；
- agentic / 聊天 `execute(target=skill)` 由 `policy._command_text` 复用同一函数。

技能 `execute` 的调用参数是 `{target, skill_key, argv}`，没有 `command` 字段；若不在这里
拼出命令文本，通用送审会拿到空串，`so`/`mcp`/`builtin` 恒判 `unavailable`。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

#: 看起来像"可执行命令"的首命令名（与 C-01 `scan_task_command` 同源）。
_COMMAND_HEADS = frozenset(
    {
        "curl",
        "wget",
        "fetch",
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "ash",
        "fish",
        "python",
        "python3",
        "perl",
        "ruby",
        "node",
        "php",
        "sudo",
        "doas",
        "env",
        "busybox",
        "xargs",
        "eval",
        "base64",
        "openssl",
    }
)


def looks_like_command(text: str) -> bool:
    """首词是可执行命令名、或以 `./`/`/`/`~/` 开头时视为命令文本。"""
    stripped = text.strip()
    if not stripped:
        return False
    first = stripped.split(None, 1)[0]
    base = first.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base in _COMMAND_HEADS or first.startswith(("./", "../", "/", "~/"))


def skill_command_text(*, argv: Sequence[str], input_json: Any = None) -> str:
    """与 C-01 `scan_task_command` 同源：argv 拼接；input 仅在"看起来像命令"时并入。

    `input_json` 为业务载荷（通常是 dict）时不并审，避免误扫自然语言。
    """
    parts: list[str] = []
    joined = " ".join(str(arg) for arg in argv)
    if joined.strip():
        parts.append(joined)
    if isinstance(input_json, str) and looks_like_command(input_json):
        parts.append(input_json)
    return " && ".join(parts)


def _argv_list(raw: object) -> list[str]:
    """解析 `execute(target=skill)` 的 argv：可能是 list/tuple，也可能是 JSON 字符串。"""
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except (ValueError, TypeError):
            return [raw]
        raw = decoded
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    return []


def command_text_for(tool_name: str, arguments: Mapping[str, Any] | None) -> str:
    """从工具调用参数提取送审命令文本（chat / task / skill 单一取文本口径）。

    `execute(target=skill)` 用 `skill_command_text`（与任务 SKILL 通道一致）；其余取
    `arguments["command"]`。提取不到时返回空串，由调用方判 `intent_unknown`。
    """
    args: Mapping[str, Any] = arguments if isinstance(arguments, Mapping) else {}
    if tool_name == "execute" and args.get("target") == "skill":
        return skill_command_text(
            argv=_argv_list(args.get("argv")),
            input_json=args.get("input"),
        )
    command = args.get("command")
    return command if isinstance(command, str) else ""
