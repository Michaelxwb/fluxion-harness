"""仅用于验证的内置审核后端（进程内函数形态），通过独立开关启用，默认关闭。

目的：验证"把审核后端从 MCP 换成进程内函数后，上层 Policy/Pipeline 行为不变"。
这不是生产能力——不代表内建 core 包/so 审核就绪（后者仍为非范围）。

开关：环境变量 `MUAD_ADJUDICATION_VERIFY_BUILTIN`（取值 `1/true/yes/on` 视为开启）。
- 未设置或关闭：`build_verify_backend()` 返回 `None`，装配点回落原 MCP 逻辑，零影响；
- 开启：装配点改用本后端，按命令文本走保守启发式产出裁决，用于联调。

裁决来源复用 `heuristics.classify`（只会 block/review/None），兜底 allow 语义与真实后端一致：
命中 block → block；命中 review → review；其余 → allow。异常一律视为 unavailable。
"""

from __future__ import annotations

import os

from .contracts import (
    AdjudicationDecision,
    AdjudicationRequest,
    AdjudicationVerdict,
    unavailable_verdict,
)
from .heuristics import classify

ENV_FLAG = "MUAD_ADJUDICATION_VERIFY_BUILTIN"
_TRUTHY = {"1", "true", "yes", "on"}


class BuiltinVerifyAdjudicationBackend:
    """进程内函数形态的验证后端：不依赖网络/MCP，裁决由启发式规则给出。"""

    adjudicator_ref = "core:builtin-verify@1"

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        try:
            decision = classify(request.command_text)
        except Exception as exc:  # 防御：启发式异常也视为不可用，交由 settle 收敛
            return unavailable_verdict(self.adjudicator_ref, type(exc).__name__)
        if decision is None:
            return AdjudicationVerdict("allow", "", self.adjudicator_ref, "builtin")
        resolved: AdjudicationDecision = "block" if decision == "block" else "review"
        reason = f"builtin heuristic: {resolved}"
        return AdjudicationVerdict(resolved, reason, self.adjudicator_ref, "builtin")


def verify_backend_enabled() -> bool:
    """验证开关是否开启。默认关闭——只有显式设为真值才启用。"""
    return os.environ.get(ENV_FLAG, "").strip().lower() in _TRUTHY


def build_verify_backend() -> BuiltinVerifyAdjudicationBackend | None:
    """开关开启时返回验证后端，否则 None（装配点据此回落原逻辑）。"""
    return BuiltinVerifyAdjudicationBackend() if verify_backend_enabled() else None
