"""域判定与 Run 风险前向（FEAT-04 / FEAT-05，design §3.4.4 / §3.5.2 / §3.5.3）。

`RiskDomainResolver.resolve` 从"工具名 + 参数 + Run 上下文"算出本次调用的域与风险：

1. 当前调用是 skill 执行（`execute(target=skill)`）→ `(skill, ctx.skill_risk)`，风险缺失按
   `high`（A 维度 fail-safe）；
2. 否则 Run `effective_risk` 非空（已进入 skill 前向窗口）→ `(skill, effective_risk)`；
3. 否则按 channel → `(chat | task, "normal")`；
4. 命令文本提取失败 → `intent_unknown=True`（B 维度，与"skill 风险缺失→high"正交，**不归
   high**）。

两个正交维度不能混用：A 维度是"skill 风险不知道"→ fail-safe high；B 维度是"命令意图不可
判"→ `intent_unknown`，按 Run 通道处置（chat 转人工 / task 拒）。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .skill_command import command_text_for

RISK_HIGH = "high"
RISK_NORMAL = "normal"
_VALID_RISKS = frozenset({RISK_HIGH, RISK_NORMAL})
_TASK_CHANNELS = frozenset({"task", "batch", "schedule"})
_SKILL_TOOL = "execute"


def normalize_risk(risk: str | None) -> str:
    """风险值归一：去空白并小写后匹配；缺失/非法一律按 `high`（fail-safe，A 维度）。"""
    normalized = risk.strip().lower() if isinstance(risk, str) else None
    return normalized if normalized in _VALID_RISKS else RISK_HIGH


@dataclass(frozen=True, slots=True)
class RunContext:
    """单次调用的 Run 上下文（由调用方从 Run 记录/快照构造）。"""

    channel: str = "chat"
    #: 当前 Run 的 effective_risk；None = 尚未调用任何 skill（前向窗口未开）。
    effective_risk: str | None = None
    #: 当前调用的 skill 风险（仅 skill 执行时有意义）；缺失按 high（fail-safe）。
    skill_risk: str | None = None


@dataclass(frozen=True, slots=True)
class DomainDecision:
    """一次调用的域 / 风险 / 意图判定结果。"""

    domain: str
    risk: str = RISK_NORMAL
    intent_unknown: bool = False


def _is_skill_execution(tool_name: str, arguments: Mapping[str, Any]) -> bool:
    return tool_name == _SKILL_TOOL and arguments.get("target") == "skill"


def _channel_domain(channel: str) -> str:
    """未进 skill 窗口时的域：异步/定时归 task，其余交互式（chat/IM/web）归 chat。"""
    return "task" if channel in _TASK_CHANNELS else "chat"


class RiskDomainResolver:
    """从工具调用与 Run 上下文判定 `(domain, risk, intent_unknown)`（无 I/O，纯函数）。"""

    def resolve(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        ctx: RunContext | None = None,
        *,
        command_field: str | None = None,
    ) -> DomainDecision:
        context = ctx or RunContext()
        args: Mapping[str, Any] = arguments if isinstance(arguments, Mapping) else {}
        if _is_skill_execution(tool_name, args):
            domain, risk = "skill", normalize_risk(context.skill_risk)
        elif context.effective_risk is not None:
            domain, risk = "skill", normalize_risk(context.effective_risk)
        else:
            domain, risk = _channel_domain(context.channel), RISK_NORMAL
        intent_unknown = not command_text_for(
            tool_name, args, command_field=command_field
        ).strip()
        return DomainDecision(domain, risk, intent_unknown)
