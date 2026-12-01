"""审核判定为 review 时抛出的信号：本回合不执行，需人工确认（TASK-005 起挂起弹卡）。"""

from __future__ import annotations

from dataclasses import dataclass

from .contracts import AdjudicationVerdict


@dataclass(frozen=True, slots=True)
class ReviewSignal(Exception):
    """review 裁决信号。携带完整裁决，供上层（TASK-005）挂起与展示。"""

    verdict: AdjudicationVerdict

    def __str__(self) -> str:  # pragma: no cover - 诊断用
        return f"adjudication requires human review: {self.verdict.reason}"
