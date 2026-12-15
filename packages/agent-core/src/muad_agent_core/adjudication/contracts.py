"""可插拔审核后端的稳定内部契约（仅最小必需集）。

审核逻辑只依赖这两个契约，与"MCP/core/so/任何具体审核工具"无关。审核工具自己产出的
附加信息（分数、命中规则、findings、trace 等）由审核工具自己负责记录/呈现，fluxion 契约
**不承接、不透传、不解释**（design §3.2.2）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

AdjudicationDecision = Literal["allow", "block", "review", "unavailable"]

#: 允许的裁决集合，供解析/校验复用，避免各处重复字面量。
DECISIONS: frozenset[str] = frozenset({"allow", "block", "review", "unavailable"})


@dataclass(frozen=True, slots=True)
class AdjudicationRequest:
    """送审命令。`command_text` 与最终下发文本必须是同一份冻结串（D5 审跑一致）。

    `command_id` 即 `tool_call_id`，用于跨层关联"审了哪条命令、跑了哪条"。
    """

    command_id: str
    command_text: str
    tool_name: str
    source: str
    effect: str
    #: 命令风险等级（high/normal）；skill 风险缺失按 high（fail-safe）。
    risk_level: str = "high"


@dataclass(frozen=True, slots=True)
class AdjudicationVerdict:
    """唯一必需裁决（+ 可见原因 + fluxion 自填的审计引用）。

    - `decision`：allow / block / review / unavailable；
    - `reason`：block/review 回给模型的受控可见原因（非审核工具的附加信息）；
    - `raw_ref`：由 fluxion 后端自身填充的 `adjudicator_ref`（`<后端类型>:<标识>@<版本>`），
      非审核工具提供，且不得含密钥。
    """

    decision: AdjudicationDecision
    reason: str = ""
    raw_ref: str = ""
    #: 裁决来源（rule / llm / unavailable / builtin / mcp / policy）：由后端或策略**可选**上报，
    #: 仅用于审计展示，不参与裁决语义；老实现不填即空串。
    source: str = ""

    def __post_init__(self) -> None:
        if self.decision not in DECISIONS:
            raise ValueError(f"invalid adjudication decision: {self.decision!r}")


def unavailable_verdict(raw_ref: str, reason: str = "") -> AdjudicationVerdict:
    """兜底裁决：后端异常/超时/解析不到 decision 时使用，不抛到 handler 层。"""
    return AdjudicationVerdict(
        decision="unavailable", reason=reason, raw_ref=raw_ref, source="unavailable"
    )
