"""技能/批处理运行期 argv 审核（TASK-012）。

`TaskType.SKILL`/`BATCH` 由 `_run_skill` 直接经沙箱执行，不经过 agent 工具策略。
本模块提供与 C-01 同源（`task_command_preflight`）的命令文本抽取，以及复用
`AdjudicationPolicy.evaluate_text` 的送审入口，保证与聊天/任务通道判定一致。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from muad_agent_core.adjudication import (
    AdjudicationBackend,
    AdjudicationPolicy,
    AdjudicationSettings,
    backend_adjudicator_ref,
)
from muad_agent_core.tools import ToolPolicyDecision

from .task_command_preflight import _looks_like_command


def skill_command_text(*, argv: Sequence[str], input_json: Any) -> str:
    """与 C-01 `scan_task_command` 同源：argv 拼接；input 仅在"看起来像命令"时并入。

    `input_json` 为业务载荷（通常是 dict）时不并审，避免误扫自然语言。
    """
    parts: list[str] = []
    joined = " ".join(str(arg) for arg in argv)
    if joined.strip():
        parts.append(joined)
    if isinstance(input_json, str) and _looks_like_command(input_json):
        parts.append(input_json)
    return " && ".join(parts)


def skill_adjudication_settings(policy: Mapping[str, Any] | None) -> AdjudicationSettings:
    """优先用任务快照冻结的审核段，缺失/旧快照回退当前环境。"""
    if isinstance(policy, Mapping):
        section = policy.get("adjudication")
        if isinstance(section, Mapping):
            return AdjudicationSettings.parse(section)
    return AdjudicationSettings.from_env()


async def evaluate_skill_command(
    *,
    argv: Sequence[str],
    input_json: Any,
    settings: AdjudicationSettings,
    backend: AdjudicationBackend | None,
    call_id: str = "skill",
) -> ToolPolicyDecision:
    """技能启动前对 argv(+input) 送审；`unattended=True` 下 review/block/unavailable→拒。

    关闭审核（`settings.enabled=False`）时直接放行，交给上层调度语义。
    """
    if not settings.enabled:
        return ToolPolicyDecision(True)
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref=backend_adjudicator_ref(backend) if backend is not None else "skill:unavailable",
        settings=settings,
        unattended=True,
    )
    return await policy.evaluate_text(
        command_text=skill_command_text(argv=argv, input_json=input_json),
        tool_name="skill",
        call_id=call_id,
        source="SKILL",
    )
