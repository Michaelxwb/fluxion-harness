"""审核策略：外层包装原工具策略，对**执行类**调用追加审核裁决（唯一卡点）。

触发条件（design §3.2.1）：工具定义 `effect == EXTERNAL` 且 `retry_safety != READ_ONLY`。
只读/非外部副作用的调用不审。`EXECUTE_TOOL`（execute，target=workspace/draft/skill）整体
声明为 EXTERNAL，天然覆盖；未注册工具不审（交给 gate/base policy）。底层同步策略先跑、
拒绝即拒绝；通过的再审核。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from time import monotonic
from typing import Any

from muad_contracts import canonical_json
from muad_contracts.tool_runtime import ToolRetrySafety
from muad_logging import get_logger
from muad_logging.redaction import redact_value

from muad_agent_core.tools import PreparedToolCall, ToolDefinition, ToolEffect, ToolPolicy, ToolPolicyDecision
from muad_agent_core.tools.pipeline import compute_args_hash

from . import metrics as adjudication_metrics
from .audit import AdjudicationDiagnostic, build_audit, command_hash
from .backend import AdjudicationBackend
from .contracts import AdjudicationRequest, AdjudicationVerdict
from .heuristics import classify as _classify_script
from .mapping import COMMAND_ADJUDICATOR_UNAVAILABLE, COMMAND_BLOCKED
from .settings import (
    AdjudicationAction,
    AdjudicationMode,
    AdjudicationSettings,
    BackendOutcome,
    DomainMode,
    settle,
)
from .signal import ReviewSignal
from .skill_command import command_text_for

#: 解析工具定义（按 registry 名）。未注册返回 None（不审，交给 gate/base policy）。
ResolveDefinition = Callable[[str], ToolDefinition | None]

_LOGGER = get_logger(__name__)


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


def _command_text(call: PreparedToolCall) -> str:
    """送审命令文本（与任务 SKILL 通道同口径，D5）。"""
    return command_text_for(
        call.tool_name, call.arguments, command_field=call.command_field
    )


def has_workspace_inputs(tool_name: object, arguments: object) -> bool:
    return (
        isinstance(arguments, Mapping)
        and "attachment_ids" in arguments
        and (tool_name == "execute" or arguments.get("target") == "workspace")
    )


def workspace_review_digest(tool_name: object, arguments: object) -> str | None:
    """审批中断和复用键绑定未经裁剪或脱敏的完整参数，保留附件顺序。"""
    if not isinstance(arguments, Mapping) or not has_workspace_inputs(tool_name, arguments):
        return None
    encoded = canonical_json({"tool": tool_name, "arguments": dict(arguments)})
    return "sha256:" + sha256(encoded.encode()).hexdigest()


def valid_workspace_review(record: Mapping[str, object]) -> bool:
    """审核题干允许去掉两端空白，命令哈希仍对应送审文本，参数哈希仍覆盖原始命令。"""
    args = record.get("frozen_args")
    if not isinstance(args, Mapping) or args.get("target") != "workspace" or "attachment_ids" not in args:
        return False
    command = args.get("command")
    reviewed = record.get("final_command_text")
    return (
        record.get("tool_name") == "execute"
        and record.get("adjudication") == "review"
        and record.get("dispatched") is False
        and isinstance(command, str)
        and bool(command.strip())
        and isinstance(reviewed, str)
        and reviewed in (command, command.strip())
        and record.get("final_command_hash") == command_hash(reviewed)
        and record.get("prepared_args_hash") == compute_args_hash(args)
    )


_SUBJECT_ARGS_LIMIT = 300


def _review_subject(
    command_text: str,
    tool_name: str,
    arguments: Mapping[str, Any] | None,
) -> str:
    """人工确认题干：命令原文优先；无可审文本时退回「工具名 + 参数摘要」，避免空卡片。

    无文本调用（如 report 类模板工具）原本把空串塞进题干，用户看不到要确认什么；
    参数摘要只用于人工确认展示，按敏感键脱敏后再截断。
    """
    text = command_text.strip()
    if text:
        return text
    if not arguments:
        return f"{tool_name}（该调用没有命令文本）"
    preview = dict(arguments)
    if has_workspace_inputs(tool_name, arguments):
        preview.pop("attachment_ids", None)
    payload = json.dumps(
        redact_value(preview), ensure_ascii=False, sort_keys=True, default=str
    )
    if len(payload) > _SUBJECT_ARGS_LIMIT:
        payload = payload[:_SUBJECT_ARGS_LIMIT] + "…"
    return f"{tool_name}（无命令文本，参数）：{payload}"


def _build_request(
    call: PreparedToolCall,
    definition: ToolDefinition | None,
    *,
    risk_level: str = "high",
) -> AdjudicationRequest:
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
        risk_level=risk_level,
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
    #: 命令所属域（skill/chat/task/egress）；None 时 `effective_mode` 走全局兜底。
    domain: str | None = None
    #: 命令风险等级（high/normal）；skill 风险缺失按 high（fail-safe）。
    risk_level: str = "high"
    #: Run `effective_risk=high` 强制送审（RULE-D1）：域 `OFF`/`HIGH_RISK_ONLY` 都跳过不了，
    #: 按 `ENFORCE` 姿态；域 `OBSERVE` 仍只记录不拦（S-09）；全局 `MODE=OFF` 总闸优先压过。
    forced_high: bool = False
    #: 命令意图不可判（无法提取可审文本，B 维度，与"skill 风险缺失→high"正交）。
    intent_unknown: bool = False
    #: 恢复时的原始检查点。调用 ID 只能定位审批记录，带件执行还必须核对冻结的操作。
    review_records: tuple[Mapping[str, object], ...] = ()

    def _matches_approval(self, call: PreparedToolCall) -> bool:
        matches = [r for r in self.review_records if r.get("tool_call_id") == call.call_id]
        has_inputs = has_workspace_inputs(call.tool_name, call.arguments)
        if not matches:
            return not self.review_records and not has_inputs
        if len(matches) != 1:
            return False
        record = matches[0]
        if (
            record.get("adjudication") != "review"
            or record.get("review_outcome") != "approved"
            or record.get("dispatched")
            or record.get("tool_name") != call.tool_name
            or record.get("frozen_args") != call.arguments
            or record.get("prepared_args_hash") != call.args_hash
        ):
            return False
        if has_inputs:
            return valid_workspace_review(record)
        return call.args_hash == compute_args_hash(call.arguments)

    def _mode(self) -> DomainMode:
        # 全局 MODE=OFF 是总闸（压过一切域档位与 Run high 强制送审）。
        if self.settings.mode is AdjudicationMode.OFF:
            return DomainMode.OFF
        mode = self.settings.effective_mode(self.domain)
        if self.forced_high and mode is not DomainMode.OBSERVE:
            return DomainMode.ENFORCE
        return mode

    def _record_decision(self, *, risk_level: str, decision: str, skip_reason: str = "") -> None:
        adjudication_metrics.record_counter(
            adjudication_metrics.ADJUDICATION_DECISIONS_METRIC,
            1.0,
            {
                "risk_level": risk_level,
                "decision": decision,
                "skip_reason": skip_reason,
            },
        )

    def _skip_not_high_risk(self, risk: str) -> ToolPolicyDecision | None:
        """HIGH_RISK_ONLY 触发层过滤：normal 免审，必须在 intent_unknown/后端判定之前。"""
        if self._mode() is DomainMode.HIGH_RISK_ONLY and risk != "high":
            self._record_decision(
                risk_level=risk, decision="allow", skip_reason="not_high_risk_skill"
            )
            return ToolPolicyDecision(True)
        return None

    async def __call__(self, call: PreparedToolCall) -> ToolPolicyDecision:
        if call.call_id in self.rejected_reviews:
            # 已人工拒绝：强制拦截，绝不进入 handler（拒绝即 COMMAND_BLOCKED 终态）。
            return ToolPolicyDecision(
                False, "command rejected by human reviewer", COMMAND_BLOCKED
            )
        if call.call_id in self.approved_reviews:
            if not self._matches_approval(call):
                return ToolPolicyDecision(False, "approved command arguments changed", COMMAND_BLOCKED)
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
        if self._mode() is DomainMode.OFF:
            # OFF（总闸/域关闭）：不审核直接执行，并记录未审决策（skip_reason=mode_off）。
            self._record_decision(
                risk_level=self.risk_level,
                decision="execute_unreviewed",
                skip_reason="mode_off",
            )
            return ToolPolicyDecision(True)
        definition = self._definition(call)
        if not self._triggered(call, definition):
            return ToolPolicyDecision(True)
        # 只在「本会送审」的调用上记 not_high_risk_skill，避免未触发审核的普通工具稀释指标。
        skipped = self._skip_not_high_risk(self.risk_level)
        if skipped is not None:
            return skipped
        if self.intent_unknown:
            return await self._handle_intent_unknown(call, definition)
        return await self._adjudicate(call, definition)

    async def _handle_intent_unknown(
        self, call: PreparedToolCall, definition: ToolDefinition | None
    ) -> ToolPolicyDecision:
        """命令意图不可判（B 维度）：chat 转人工挂起 / 异步通道拒绝；OBSERVE 只记录放行。"""
        started = monotonic()
        request = _build_request(call, definition, risk_level=self.risk_level)
        return self._intent_unknown_decision(request, started, call.arguments)

    def _intent_unknown_decision(
        self,
        request: AdjudicationRequest,
        started: float,
        arguments: Mapping[str, Any] | None = None,
    ) -> ToolPolicyDecision:
        risk = self.risk_level
        verdict = AdjudicationVerdict(
            "review", "命令意图不可判（无可审文本）", self.adjudicator_ref, "policy"
        )
        audit = self._audit_meta(verdict, request, _elapsed_ms(started))
        if self._mode() is DomainMode.OBSERVE:
            self._record_decision(
                risk_level=risk,
                decision="execute_unreviewed",
                skip_reason="intent_unknown",
            )
            return ToolPolicyDecision(True, audit=audit)
        if self.unattended:
            self._record_decision(
                risk_level=risk, decision="block", skip_reason="intent_unknown"
            )
            return ToolPolicyDecision(
                False, "命令意图不可判，异步通道拒绝执行", COMMAND_BLOCKED, audit=audit
            )
        self._record_decision(
            risk_level=risk, decision="review", skip_reason="intent_unknown"
        )
        raise ReviewSignal(
            verdict,
            command_id=request.command_id,
            final_command_text=_review_subject(
                request.command_text, request.tool_name, arguments
            ),
            audit=audit,
        )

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
        return await self._adjudicate_request(
            _build_request(call, definition, risk_level=self.risk_level)
        )

    async def evaluate_text(
        self,
        *,
        command_text: str,
        tool_name: str,
        call_id: str,
        source: str = "SKILL",
        risk_level: str | None = None,
    ) -> ToolPolicyDecision:
        """以命令文本直接送审（技能/批处理等没有 `PreparedToolCall` 的执行路径）。

        复用与聊天/任务通道**完全一致**的判定：启发式 block/review 下限、后端裁决、
        `settle` 降级矩阵，以及 `unattended` 下 review→deny。技能 argv 一律送审，
        不套用 `_should_adjudicate`（那依赖工具注册表）。

        部署级关闭 / `OFF` 与 `__call__` 同口径：不调后端、不落审核。否则任务/skill
        通道会在 OFF 下仍调用后端并写出一条 review 审计，与 chat 行为不一致。
        """
        risk = risk_level if risk_level is not None else self.risk_level
        if self._mode() is DomainMode.OFF:
            self._record_decision(
                risk_level=risk, decision="execute_unreviewed", skip_reason="mode_off"
            )
            return ToolPolicyDecision(True)
        skipped = self._skip_not_high_risk(risk)
        if skipped is not None:
            return skipped
        request = AdjudicationRequest(
            command_id=call_id,
            command_text=command_text,
            tool_name=tool_name,
            source=source,
            effect=str(ToolEffect.EXTERNAL),
            risk_level=risk,
        )
        if self.intent_unknown:
            return self._intent_unknown_decision(request, monotonic())
        return await self._adjudicate_request(request)

    async def _adjudicate_request(self, request: AdjudicationRequest) -> ToolPolicyDecision:
        started = monotonic()
        mode = self._mode()
        risk = request.risk_level or "high"
        enforce_like = mode in (DomainMode.ENFORCE, DomainMode.HIGH_RISK_ONLY)

        # 触发层 HIGH_RISK_ONLY 过滤：normal 免审（不调后端），只记录指标。
        if mode is DomainMode.HIGH_RISK_ONLY and risk != "high":
            self._record_decision(
                risk_level=risk, decision="allow", skip_reason="not_high_risk_skill"
            )
            return ToolPolicyDecision(True)

        # 启发式兜底（FEAT-09 / FEAT-10）：ENFORCE 类生效；OBSERVE 运行但只记录。
        heuristic = _classify_script(request.command_text)
        heuristic_hit = heuristic if (enforce_like or mode is DomainMode.OBSERVE) else None
        if heuristic_hit is not None:
            _LOGGER.info(
                "adjudication heuristic_hit=%s mode=%s risk=%s tool=%s source=%s",
                heuristic_hit,
                mode.value,
                risk,
                request.tool_name,
                request.source,
            )
        script_floor = heuristic if enforce_like else None
        if script_floor == "block":
            return self._apply(
                AdjudicationAction.BLOCK,
                AdjudicationVerdict("block", "阻塞式命令链（内容不可见）", self.adjudicator_ref, "policy"),
                request,
                _elapsed_ms(started),
                risk_level=risk,
                heuristic=heuristic_hit or "",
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
        action = settle(
            mode,
            outcome,
            risk,
            on_unavailable=self.settings.on_unavailable,
        )
        # 启发式 review 下限：仅 ENFORCE 类；后端放行也不能掩盖"执行已有脚本"的需确认。
        if script_floor == "review" and action in {
            AdjudicationAction.EXECUTE,
            AdjudicationAction.EXECUTE_UNREVIEWED,
        }:
            action = AdjudicationAction.REVIEW
            verdict = _review_verdict(verdict, "执行已有脚本/内容不可见，需人工确认", self.adjudicator_ref)
        return self._apply(
            action,
            verdict,
            request,
            _elapsed_ms(started),
            risk_level=risk,
            heuristic=heuristic_hit or "",
        )

    def _apply(
        self,
        action: AdjudicationAction,
        verdict: AdjudicationVerdict,
        request: AdjudicationRequest,
        latency_ms: int,
        *,
        risk_level: str = "high",
        heuristic: str = "",
    ) -> ToolPolicyDecision:
        # 审核元数据：policy 是唯一审计组装点，executor 只透传落库（TASK-008）。
        # 注意：审计列存**后端原始裁决**（verdict.decision），指标 decision 是**最终动作**
        # （含 execute_unreviewed / unavailable），两者语义不同。
        audit = self._audit_meta(verdict, request, latency_ms, heuristic=heuristic)
        mode = self._mode()
        if action is AdjudicationAction.EXECUTE:
            self._record_decision(risk_level=risk_level, decision="allow")
            return ToolPolicyDecision(True, audit=audit)
        if action is AdjudicationAction.EXECUTE_UNREVIEWED:
            skip_reason = ""
            if mode is DomainMode.OBSERVE:
                skip_reason = "mode_observe"
            elif mode is DomainMode.OFF:
                skip_reason = "mode_off"
            elif verdict.decision == "unavailable":
                # on_unavailable=FAIL_OPEN：后端不可用时放行，原因要可区分，不能记成空串。
                skip_reason = "backend_fail_open"
            self._record_decision(
                risk_level=risk_level,
                decision="execute_unreviewed",
                skip_reason=skip_reason,
            )
            return ToolPolicyDecision(True, audit=audit)
        if action is AdjudicationAction.BLOCK:
            self._record_decision(risk_level=risk_level, decision="block")
            return ToolPolicyDecision(False, verdict.reason, COMMAND_BLOCKED, audit=audit)
        if action is AdjudicationAction.REVIEW:
            if self.unattended:
                # 无人值守：review 一律 deny 不挂起（design §3.5.2 情况 B）。
                # 记为 block（不是 review）——实际拒掉了，与 `_intent_unknown_decision` 同口径。
                self._record_decision(risk_level=risk_level, decision="block")
                return ToolPolicyDecision(
                    False, verdict.reason or "command requires review", COMMAND_BLOCKED, audit=audit
                )
            self._record_decision(risk_level=risk_level, decision="review")
            raise ReviewSignal(
                verdict,
                command_id=request.command_id,
                final_command_text=request.command_text,
                audit=audit,
            )
        self._record_decision(risk_level=risk_level, decision="unavailable")
        return ToolPolicyDecision(
            False,
            verdict.reason or "command adjudicator unavailable",
            COMMAND_ADJUDICATOR_UNAVAILABLE,
            audit=audit,
        )

    def unreviewed_unavailable(
        self, call: PreparedToolCall, *, risk_level: str
    ) -> ToolPolicyDecision:
        """E-02「未配置审核官」的快速放行，也必须产出与 `_apply(EXECUTE_UNREVIEWED)` 一致的审计/指标。

        供调用方在后端不可用时复用统一组装点，避免绕过 policy 导致 `tool_call_audit` 缺记录
        （F13：只记指标不落审计不算可观测）。
        """
        started = monotonic()
        request = _build_request(call, self._definition(call), risk_level=risk_level)
        verdict = AdjudicationVerdict(
            "unavailable",
            "command adjudicator unavailable",
            self.adjudicator_ref,
            "unavailable",
        )
        return self._apply(
            AdjudicationAction.EXECUTE_UNREVIEWED,
            verdict,
            request,
            _elapsed_ms(started),
            risk_level=risk_level,
        )

    def _audit_meta(
        self,
        verdict: AdjudicationVerdict,
        request: AdjudicationRequest,
        latency_ms: int,
        *,
        heuristic: str = "",
    ) -> dict[str, Any]:
        diagnostic = AdjudicationDiagnostic(
            decision=verdict.decision,
            reason=_controlled_reason(verdict),
            latency_ms=latency_ms,
            # mode 记录本次实际生效档位（含 forced_high 提升），全局档位单独保留备查。
            mode=self._mode().value,
            on_unavailable=self.settings.on_unavailable.value,
            adjudicator=self.adjudicator_ref,
            source=verdict.source,
            domain=self.domain or "",
            domain_mode=self.settings.effective_mode(self.domain).value,
            global_mode=self.settings.mode.value,
            heuristic=heuristic,
        )
        meta = build_audit(
            decision=verdict.decision,
            adjudicator_ref=self.adjudicator_ref,
            command_text=request.command_text,
            diagnostic=diagnostic,
        ).columns()
        # 风险维度随审计透传（tool_call_audit.risk_level），不参与 hash/裁决。
        meta["risk_level"] = request.risk_level
        return meta
