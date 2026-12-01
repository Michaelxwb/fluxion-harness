"""审核策略：外层包装原工具策略，对**执行类**调用追加审核裁决（唯一卡点）。

触发条件（design §3.2.1）：工具定义 `effect == EXTERNAL` 且 `retry_safety != READ_ONLY`。
只读/非外部副作用的调用不审。`EXECUTE_TOOL`（execute，target=workspace/draft/skill）整体
声明为 EXTERNAL，天然覆盖；未注册工具不审（交给 gate/base policy）。底层同步策略先跑、
拒绝即拒绝；通过的再审核。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from muad_agent_core.tools import PreparedToolCall, ToolDefinition, ToolEffect, ToolPolicy, ToolPolicyDecision
from muad_contracts.tool_runtime import ToolRetrySafety

from .backend import AdjudicationBackend
from .contracts import AdjudicationRequest, AdjudicationVerdict
from .heuristics import classify as _classify_script
from .mapping import COMMAND_ADJUDICATOR_UNAVAILABLE, COMMAND_BLOCKED, map_verdict
from .settings import (
    AdjudicationAction,
    AdjudicationMode,
    AdjudicationSettings,
    BackendOutcome,
    settle,
)
from .signal import ReviewSignal

#: 解析工具定义（按 registry 名）。未注册返回 None（不审，交给 gate/base policy）。
ResolveDefinition = Callable[[str], ToolDefinition | None]


def _effective_effect(call: PreparedToolCall, definition: ToolDefinition) -> ToolEffect:
    """与 `build_prepared_call` 同步的 effect 归一：MCP 非只读调用提升为 EXTERNAL。

    这样审核触发条件与冻结事实（PreparedCall.effect）一致，不会因 MCP 目录 effect 标成
    READ 而漏审执行类调用。
    """
    if call.tool_name.startswith("mcp::") and definition.retry_safety != ToolRetrySafety.READ_ONLY:
        return ToolEffect.EXTERNAL
    return definition.effect


def _should_adjudicate(call: PreparedToolCall, definition: ToolDefinition | None) -> bool:
    if definition is None:
        return False
    if definition.retry_safety == ToolRetrySafety.READ_ONLY:
        return False
    return _effective_effect(call, definition) == ToolEffect.EXTERNAL


def _call_source(call: PreparedToolCall) -> str:
    """命令来源：execute/MCP 等执行类统一按 PLATFORM；skill 目标标注 SKILL。"""
    if call.tool_name == "execute" and call.arguments.get("target") == "skill":
        return "SKILL"
    return "PLATFORM"


def _build_request(call: PreparedToolCall, definition: ToolDefinition | None) -> AdjudicationRequest:
    """从已冻结的 PreparedToolCall 组装送审请求（command_text 即最终下发串）。

    `definition` 为 None（退化单测模式）时 effect 按 EXTERNAL 送审。
    """
    command_text = call.arguments.get("command")
    if not isinstance(command_text, str):
        command_text = ""
    effect = _effective_effect(call, definition) if definition is not None else ToolEffect.EXTERNAL
    return AdjudicationRequest(
        command_id=call.call_id,
        command_text=command_text,
        tool_name=call.tool_name,
        source=_call_source(call),
        effect=str(effect),
    )


def _review_verdict(verdict: AdjudicationVerdict, reason: str, ref: str) -> AdjudicationVerdict:
    """启发式把放行升级为 review 时构造的裁决（覆盖后端 reason，保留 ref）。"""
    del verdict
    return AdjudicationVerdict("review", reason, ref)


@dataclass(slots=True)
class AdjudicationPolicy:
    """把审核裁决叠加到原工具策略之上（唯一卡点）。

    - `base_policy`：原有同步策略（`_frozen_tool_policy`），先跑；拒绝即拒绝。
    - `backend`：审核后端；`None` 视为不可用（fail-closed）。
    - `adjudicator_ref`：写入契约 `raw_ref` 的后端标识（不含密钥）。
    - `resolve_definition`：按名解析工具定义以判定触发条件；`None` 时退化为"全部审核"
      （TASK-001 行为，便于单测构造）。
    """

    base_policy: ToolPolicy | None
    backend: AdjudicationBackend | None
    adjudicator_ref: str
    resolve_definition: ResolveDefinition | None = field(default=None)
    #: 已人工批准重放的命令 id（`tool_call_id`）：跳过审核，按冻结参数原样执行（design §3.2.4）。
    approved_reviews: frozenset[str] = field(default_factory=frozenset)
    #: 审核开关与降级矩阵（随 Run 快照冻结，TASK-007）。
    settings: AdjudicationSettings = field(default_factory=AdjudicationSettings)
    #: 无人值守（定时/批量）：review 一律 deny 不挂起（design §3.5.2 情况 B）。
    unattended: bool = False

    async def __call__(self, call: PreparedToolCall) -> ToolPolicyDecision:
        if call.call_id in self.approved_reviews:
            # 已批准重放：只跳审核，其余（原策略）照常；参数沿用冻结 prepared，不换入口。
            if self.base_policy is not None:
                base = self.base_policy(call)
                if hasattr(base, "__await__"):
                    base = await base  # type: ignore[misc]
                if not base.allowed:
                    return base
            return ToolPolicyDecision(True)
        if self.base_policy is not None:
            base = self.base_policy(call)
            if hasattr(base, "__await__"):
                base = await base  # type: ignore[misc]
            if not base.allowed:
                return base
        if not self.settings.enabled or self.settings.mode is AdjudicationMode.OFF:
            # 部署级关闭 / OFF：不审核直接执行（未审核标记由审计落，TASK-008）。
            return ToolPolicyDecision(True)
        definition = self._definition(call)
        if not self._triggered(call, definition):
            return ToolPolicyDecision(True)
        return await self._adjudicate(call, definition)

    def _definition(self, call: PreparedToolCall) -> ToolDefinition | None:
        if self.resolve_definition is None:
            return None
        return self.resolve_definition(call.tool_name)

    def _triggered(self, call: PreparedToolCall, definition: ToolDefinition | None) -> bool:
        # 无 resolve_definition（单测/退化）→ 一律审核；否则按定义判定。
        if self.resolve_definition is None:
            return True
        return _should_adjudicate(call, definition)

    async def _adjudicate(
        self, call: PreparedToolCall, definition: ToolDefinition | None
    ) -> ToolPolicyDecision:
        request = _build_request(call, definition)
        # 启发式兜底（FEAT-09）：仅 ENFORCE 生效；block 链直接拦、不进后端；review 作为下限。
        script_floor = (
            _classify_script(request.command_text)
            if self.settings.mode is AdjudicationMode.ENFORCE
            else None
        )
        if script_floor == "block":
            return ToolPolicyDecision(False, "阻塞式命令链（内容不可见）", COMMAND_BLOCKED)
        if self.backend is None:
            outcome = BackendOutcome.UNAVAILABLE
            verdict = AdjudicationVerdict("unavailable", "command adjudicator unavailable", self.adjudicator_ref)
        else:
            try:
                verdict = await self.backend.adjudicate(request)
            except Exception:  # noqa: BLE001 - 后端异常一律兜底为不可用，不抛到 handler 层
                verdict = AdjudicationVerdict(
                    "unavailable", "command adjudicator error", self.adjudicator_ref
                )
            outcome = BackendOutcome(verdict.decision)
        action = settle(self.settings, outcome)
        # 启发式 review 下限：后端放行也不能掩盖"执行已有脚本"的需确认。
        if script_floor == "review" and action in {
            AdjudicationAction.EXECUTE,
            AdjudicationAction.EXECUTE_UNREVIEWED,
        }:
            action = AdjudicationAction.REVIEW
            verdict = _review_verdict(verdict, "执行已有脚本/内容不可见，需人工确认", self.adjudicator_ref)
        return self._apply(action, verdict, request)

    def _apply(
        self,
        action: AdjudicationAction,
        verdict: AdjudicationVerdict,
        request: AdjudicationRequest,
    ) -> ToolPolicyDecision:
        if action is AdjudicationAction.EXECUTE:
            return ToolPolicyDecision(True)
        if action is AdjudicationAction.EXECUTE_UNREVIEWED:
            # 放行但"未审核"（OFF/OBSERVE/FAIL_OPEN）：审计/告警由 TASK-008 落。
            return ToolPolicyDecision(True)
        if action is AdjudicationAction.BLOCK:
            return ToolPolicyDecision(False, verdict.reason, COMMAND_BLOCKED)
        if action is AdjudicationAction.REVIEW:
            if self.unattended:
                # 无人值守：review 一律 deny 不挂起（design §3.5.2 情况 B）。
                return ToolPolicyDecision(False, verdict.reason or "command requires review", COMMAND_BLOCKED)
            raise ReviewSignal(
                verdict,
                command_id=request.command_id,
                final_command_text=request.command_text,
            )
        return ToolPolicyDecision(
            False,
            verdict.reason or "command adjudicator unavailable",
            COMMAND_ADJUDICATOR_UNAVAILABLE,
        )
