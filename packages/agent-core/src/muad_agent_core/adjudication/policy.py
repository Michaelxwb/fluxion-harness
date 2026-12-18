"""审核策略：外层包装原工具策略，对**执行类**调用追加审核裁决（唯一卡点）。

触发条件（design §3.2.1）：工具定义 `effect == EXTERNAL` 且 `retry_safety != READ_ONLY`。
只读/非外部副作用的调用不审。`EXECUTE_TOOL`（execute，target=workspace/draft/skill）整体
声明为 EXTERNAL，天然覆盖；未注册工具不审（交给 gate/base policy）。底层同步策略先跑、
拒绝即拒绝；通过的再审核。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from muad_contracts.tool_runtime import ToolRetrySafety

from muad_agent_core.tools import PreparedToolCall, ToolDefinition, ToolEffect, ToolPolicy, ToolPolicyDecision

from . import metrics as adjudication_metrics
from .audit import AdjudicationDiagnostic, build_audit
from .backend import AdjudicationBackend
from .contracts import AdjudicationRequest, AdjudicationVerdict
from .heuristics import classify as _classify_script
from .mapping import COMMAND_ADJUDICATOR_UNAVAILABLE, COMMAND_BLOCKED
from .settings import (
    AdjudicationAction,
    AdjudicationMode,
    AdjudicationSettings,
    BackendOutcome,
    settle,
)
from .signal import ReviewSignal
from .skill_command import skill_command_text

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


def _adjudicator_server_key(adjudicator_ref: str) -> str | None:
    """从 `adjudicator_ref`（形如 `mcp:<server_key>@<rev>`）解析出审核官 MCP server key。

    非 MCP 后端（如内联函数形态 `core:...`）返回 None——这类没有"自身出站调用"，无需排除。
    """
    if not adjudicator_ref.startswith("mcp:"):
        return None
    body = adjudicator_ref[len("mcp:") :]
    server_key = body.split("@", 1)[0]
    return server_key or None


def _is_adjudicator_self_call(call: PreparedToolCall, adjudicator_ref: str) -> bool:
    """判断这次工具调用是否就是"审核官后端"自己的出站调用（`mcp::<server>::<tool>`）。

    自适应、按配置：仅当审核官本身是 MCP 后端、且调用工具名归属同一 server 时判定为其自身调用。
    这样审核器执行审核的 MCP 调用不会被再次送审（避免自审自己），且不依赖任何具体工具名。
    """
    server_key = _adjudicator_server_key(adjudicator_ref)
    if server_key is None:
        return False
    return call.tool_name.startswith(f"mcp::{server_key}::")


def _should_adjudicate(call: PreparedToolCall, definition: ToolDefinition | None) -> bool:
    if definition is None:
        return False
    if definition.retry_safety == ToolRetrySafety.READ_ONLY:
        return False
    if call.read_operation is not None:
        # 运行前已判定为只读操作：pipeline 会按 READ 执行，无需送审。
        return False
    return _effective_effect(call, definition) == ToolEffect.EXTERNAL


def _call_source(call: PreparedToolCall) -> str:
    """命令来源：execute/MCP 等执行类统一按 PLATFORM；skill 目标标注 SKILL。"""
    if call.tool_name == "execute" and call.arguments.get("target") == "skill":
        return "SKILL"
    return "PLATFORM"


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


def _command_text(call: PreparedToolCall) -> str:
    """送审命令文本（与任务 SKILL 通道同口径，D5）。

    `execute(target=skill)` 的参数是 `{target, skill_key, argv}`，没有 `command` 字段；若只取
    `arguments["command"]` 会得到空串，后端（so/mcp/builtin）恒判 `unavailable`。这里改用与
    `SkillCommandAdjudicator` 相同的 `skill_command_text`，保证聊天与任务两通道送审一致。
    """
    arguments = call.arguments
    if call.tool_name == "execute" and arguments.get("target") == "skill":
        return skill_command_text(
            argv=_argv_list(arguments.get("argv")),
            input_json=arguments.get("input"),
        )
    command = arguments.get("command")
    return command if isinstance(command, str) else ""


def _build_request(call: PreparedToolCall, definition: ToolDefinition | None) -> AdjudicationRequest:
    """从已冻结的 PreparedToolCall 组装送审请求（command_text 即最终下发串）。

    `definition` 为 None（退化单测模式）时 effect 按 EXTERNAL 送审。
    """
    command_text = _command_text(call)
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
    return AdjudicationVerdict("review", reason, ref, "policy")


def _elapsed_ms(started: float) -> int:
    """从 `monotonic()` 起点到现在的毫秒数。"""
    return int((monotonic() - started) * 1000)


def _controlled_reason(verdict: AdjudicationVerdict) -> str:
    """诊断里的受控原因：仅回传审核官给定的 `reason`（不回传附加信息/命令原文）。"""
    return verdict.reason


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
    #: 已人工拒绝的命令 id（`tool_call_id`）：强制拦截，绝不执行（拒绝即 COMMAND_BLOCKED 终态）。
    rejected_reviews: frozenset[str] = field(default_factory=frozenset)
    #: 审核开关与降级矩阵（随 Run 快照冻结，TASK-007）。
    settings: AdjudicationSettings = field(default_factory=AdjudicationSettings)
    #: 无人值守（定时/批量）：review 一律 deny 不挂起（design §3.5.2 情况 B）。
    unattended: bool = False

    async def __call__(self, call: PreparedToolCall) -> ToolPolicyDecision:
        if call.call_id in self.rejected_reviews:
            # 已人工拒绝：强制拦截，绝不进入 handler（拒绝即 COMMAND_BLOCKED 终态）。
            return ToolPolicyDecision(
                False, "command rejected by human reviewer", COMMAND_BLOCKED
            )
        if call.call_id in self.approved_reviews:
            # 已批准重放：只跳审核，其余（原策略）照常；参数沿用冻结 prepared，不换入口。
            if self.base_policy is not None:
                base = self.base_policy(call)
                if hasattr(base, "__await__"):
                    base = await base
                if not base.allowed:
                    return base
            return ToolPolicyDecision(True)
        if self.base_policy is not None:
            base = self.base_policy(call)
            if hasattr(base, "__await__"):
                base = await base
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
        # 自适应排除"审核官自身的调用"：审核器（MCP 后端）执行审核时的出站调用不再二次送审，
        # 否则会自审自己（递归/噪声）。判定依据是 `adjudicator_ref` 解析出的 server key，
        # 与调用工具名前缀 `mcp::<server_key>::` 比对——纯配置驱动，不写死任何工具名。
        if _is_adjudicator_self_call(call, self.adjudicator_ref):
            return False
        return _should_adjudicate(call, definition)

    async def _adjudicate(
        self, call: PreparedToolCall, definition: ToolDefinition | None
    ) -> ToolPolicyDecision:
        return await self._adjudicate_request(_build_request(call, definition))

    async def evaluate_text(
        self,
        *,
        command_text: str,
        tool_name: str,
        call_id: str,
        source: str = "SKILL",
    ) -> ToolPolicyDecision:
        """以命令文本直接送审（技能/批处理等没有 `PreparedToolCall` 的执行路径）。

        复用与聊天/任务通道**完全一致**的判定：启发式 block/review 下限、后端裁决、
        `settle` 降级矩阵，以及 `unattended` 下 review→deny。技能 argv 一律送审，
        不套用 `_should_adjudicate`（那依赖工具注册表）。

        部署级关闭 / `OFF` 与 `__call__` 同口径：不调后端、不落审核。否则任务/skill
        通道会在 OFF 下仍调用后端并写出一条 review 审计，与 chat 行为不一致。
        """
        if not self.settings.enabled or self.settings.mode is AdjudicationMode.OFF:
            return ToolPolicyDecision(True)
        request = AdjudicationRequest(
            command_id=call_id,
            command_text=command_text,
            tool_name=tool_name,
            source=source,
            effect=str(ToolEffect.EXTERNAL),
        )
        return await self._adjudicate_request(request)

    async def _adjudicate_request(self, request: AdjudicationRequest) -> ToolPolicyDecision:
        started = monotonic()
        # 启发式兜底（FEAT-09）：仅 ENFORCE 生效；block 链直接拦、不进后端；review 作为下限。
        script_floor = (
            _classify_script(request.command_text)
            if self.settings.mode is AdjudicationMode.ENFORCE
            else None
        )
        if script_floor == "block":
            return self._apply(
                AdjudicationAction.BLOCK,
                AdjudicationVerdict("block", "阻塞式命令链（内容不可见）", self.adjudicator_ref, "policy"),
                request,
                _elapsed_ms(started),
            )
        if self.backend is None:
            outcome = BackendOutcome.UNAVAILABLE
            verdict = AdjudicationVerdict(
                "unavailable", "command adjudicator unavailable", self.adjudicator_ref, "unavailable"
            )
        else:
            try:
                verdict = await self.backend.adjudicate(request)
            except Exception:  # noqa: BLE001 - 后端异常一律兜底为不可用，不抛到 handler 层
                verdict = AdjudicationVerdict(
                    "unavailable", "command adjudicator error", self.adjudicator_ref, "unavailable"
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
        return self._apply(action, verdict, request, _elapsed_ms(started))

    def _apply(
        self,
        action: AdjudicationAction,
        verdict: AdjudicationVerdict,
        request: AdjudicationRequest,
        latency_ms: int,
    ) -> ToolPolicyDecision:
        # 审核元数据：policy 是唯一审计组装点，executor 只透传落库（TASK-008）。
        audit = self._audit_meta(verdict, request, latency_ms)
        if action is AdjudicationAction.EXECUTE:
            return ToolPolicyDecision(True, audit=audit)
        if action is AdjudicationAction.EXECUTE_UNREVIEWED:
            # 放行但"未审核"（OBSERVE/FAIL_OPEN）：审计由 TASK-008 落；decision 记实际裁决。
            # 降级可见性（NFR-SEC-02）：按裁决/档位计数，告警对 `decision!="allow"` 触发。
            adjudication_metrics.record_counter(
                adjudication_metrics.ADJUDICATION_UNREVIEWED_METRIC,
                1.0,
                {
                    "decision": verdict.decision,
                    "mode": self.settings.mode.value,
                    "on_unavailable": self.settings.on_unavailable.value,
                },
            )
            return ToolPolicyDecision(True, audit=audit)
        if action is AdjudicationAction.BLOCK:
            return ToolPolicyDecision(False, verdict.reason, COMMAND_BLOCKED, audit=audit)
        if action is AdjudicationAction.REVIEW:
            if self.unattended:
                # 无人值守：review 一律 deny 不挂起（design §3.5.2 情况 B）。
                return ToolPolicyDecision(
                    False, verdict.reason or "command requires review", COMMAND_BLOCKED, audit=audit
                )
            raise ReviewSignal(
                verdict,
                command_id=request.command_id,
                final_command_text=request.command_text,
                audit=audit,
            )
        return ToolPolicyDecision(
            False,
            verdict.reason or "command adjudicator unavailable",
            COMMAND_ADJUDICATOR_UNAVAILABLE,
            audit=audit,
        )

    def _audit_meta(
        self, verdict: AdjudicationVerdict, request: AdjudicationRequest, latency_ms: int
    ) -> dict[str, Any]:
        diagnostic = AdjudicationDiagnostic(
            decision=verdict.decision,
            reason=_controlled_reason(verdict),
            latency_ms=latency_ms,
            mode=self.settings.mode.value,
            on_unavailable=self.settings.on_unavailable.value,
            adjudicator=self.adjudicator_ref,
            source=verdict.source,
        )
        return build_audit(
            decision=verdict.decision,
            adjudicator_ref=self.adjudicator_ref,
            command_text=request.command_text,
            diagnostic=diagnostic,
        ).columns()
