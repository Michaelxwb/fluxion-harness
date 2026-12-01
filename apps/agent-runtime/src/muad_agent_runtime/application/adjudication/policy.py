"""审核策略：外层包装原工具策略，对执行类调用追加审核裁决。

TASK-001 只落骨架与三形态映射（allow/block/review/unavailable）；触发条件细化、开关与降级
（TASK-004/007）、review 重放（TASK-005）在此基础上叠加。底层同步策略与异步审核统一由卡点
`await`，调用顺序不变（先静态校验，再审核）。
"""

from __future__ import annotations

from dataclasses import dataclass

from muad_agent_core.tools import PreparedToolCall, ToolPolicy, ToolPolicyDecision

from .backend import AdjudicationBackend
from .contracts import AdjudicationRequest, AdjudicationVerdict

#: block 回给模型的受控错误码。
COMMAND_BLOCKED = "COMMAND_BLOCKED"
#: 审核不可用且 fail-closed 时的受控错误码。
COMMAND_ADJUDICATOR_UNAVAILABLE = "COMMAND_ADJUDICATOR_UNAVAILABLE"
#: 审核判定需人工确认时的错误码（真正挂起由 TASK-005 接管）。
COMMAND_REVIEW_REQUIRED = "COMMAND_REVIEW_REQUIRED"


@dataclass(frozen=True, slots=True)
class ReviewSignal(Exception):
    """审核判定为 review：本回合不执行，需人工确认（TASK-005 起挂起弹卡）。"""

    verdict: AdjudicationVerdict

    def __str__(self) -> str:  # pragma: no cover - 诊断用
        return f"adjudication requires human review: {self.verdict.reason}"


def _build_request(call: PreparedToolCall, ref: str) -> AdjudicationRequest:
    """从已冻结的 PreparedToolCall 组装送审请求（command_text 即最终下发串）。"""
    del ref
    command_text = call.arguments.get("command")
    if not isinstance(command_text, str):
        command_text = ""
    return AdjudicationRequest(
        command_id=call.call_id,
        command_text=command_text,
        tool_name=call.tool_name,
        source="PLATFORM",
        effect="EXTERNAL",
    )


@dataclass(slots=True)
class AdjudicationPolicy:
    """把审核裁决叠加到原工具策略之上。

    - `base_policy`：原有同步策略（如 `_frozen_tool_policy`），先跑；拒绝即拒绝。
    - `backend`：审核后端；`None` 视为不可用。
    - `adjudicator_ref`：写入契约 `raw_ref` 的后端标识（不含密钥）。
    """

    base_policy: ToolPolicy | None
    backend: AdjudicationBackend | None
    adjudicator_ref: str

    async def __call__(self, call: PreparedToolCall) -> ToolPolicyDecision:
        if self.base_policy is not None:
            base = self.base_policy(call)
            if hasattr(base, "__await__"):
                base = await base  # type: ignore[misc]
            if not base.allowed:
                return base
        return await self._adjudicate(call)

    async def _adjudicate(self, call: PreparedToolCall) -> ToolPolicyDecision:
        if self.backend is None:
            return ToolPolicyDecision(
                False, "command adjudicator unavailable", COMMAND_ADJUDICATOR_UNAVAILABLE
            )
        request = _build_request(call, self.adjudicator_ref)
        try:
            verdict = await self.backend.adjudicate(request)
        except Exception:  # noqa: BLE001 - 后端异常一律兜底为不可用，不抛到 handler 层
            verdict = AdjudicationVerdict(
                "unavailable", "command adjudicator error", self.adjudicator_ref
            )
        return self._map(verdict)

    @staticmethod
    def _map(verdict: AdjudicationVerdict) -> ToolPolicyDecision:
        if verdict.decision == "allow":
            return ToolPolicyDecision(True)
        if verdict.decision == "block":
            return ToolPolicyDecision(False, verdict.reason, COMMAND_BLOCKED)
        if verdict.decision == "review":
            raise ReviewSignal(verdict)
        return ToolPolicyDecision(
            False, verdict.reason or "command adjudicator unavailable", COMMAND_ADJUDICATOR_UNAVAILABLE
        )
