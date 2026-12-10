"""创建任务时的静态命令预扫（RULE-05 / FEAT-06）。

只扫描任务定义里**显式声明**的命令（`argv`、脚本/命令字段，以及“看起来像命令”的
文本 input），命中 `block`/`review` 即拒绝创建；自然语言 prompt 不扫，避免把
“帮我用 curl 下载”这类描述误判。模型运行时动态生成的命令由运行期审核兜底（全拒）。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from muad_agent_core.adjudication.heuristics import classify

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


def _looks_like_command(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    first = stripped.split(None, 1)[0]
    base = first.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base in _COMMAND_HEADS or first.startswith(("./", "../", "/", "~/"))


def scan_task_command(
    *,
    argv: Iterable[str] | None = None,
    input_text: str | None = None,
) -> str | None:
    """返回命中的裁决 `"block"` / `"review"`；未命中返回 None。"""
    candidates: list[str] = []
    if argv:
        candidates.append(" ".join(str(item) for item in argv))
    if input_text and _looks_like_command(input_text):
        candidates.append(input_text)
    for candidate in candidates:
        decision = classify(candidate)
        if decision is not None:
            return decision
    return None


def scan_task_payload(payload: Any) -> str | None:
    """从创建载荷里提取显式命令并预扫；支持 Pydantic 模型或 dict。"""
    data = payload.model_dump(mode="python") if hasattr(payload, "model_dump") else payload
    if not isinstance(data, dict):
        return None
    argv = data.get("argv")
    decision = scan_task_command(argv=argv if isinstance(argv, list) else None)
    if decision is not None:
        return decision
    for key in ("script", "command", "input"):
        value = data.get(key)
        if isinstance(value, str):
            decision = scan_task_command(input_text=value)
            if decision is not None:
                return decision
    return None
