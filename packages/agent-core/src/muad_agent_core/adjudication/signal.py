"""审核判定为 review 时抛出的信号（core `ReviewRequired` 的子类），携带裁决供人工卡展示。"""

from __future__ import annotations

from muad_agent_core.tools import ReviewRequired

from .contracts import AdjudicationVerdict


class ReviewSignal(ReviewRequired):
    """review 裁决信号。是 core `ReviewRequired` 的特化，runner 按 ReviewRequired 统一处理。"""

    def __init__(
        self,
        verdict: AdjudicationVerdict,
        *,
        command_id: str,
        final_command_text: str,
        audit: dict[str, object] | None = None,
    ) -> None:
        super().__init__(command_id, final_command_text, verdict.reason, audit=audit)
        self.verdict = verdict

    def __str__(self) -> str:  # pragma: no cover - 诊断用
        return f"adjudication requires human review: {self.verdict.reason}"
