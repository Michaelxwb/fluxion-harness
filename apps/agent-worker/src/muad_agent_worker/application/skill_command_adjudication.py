"""技能/批处理运行期 argv 审核（TASK-012 / FEAT-03/05）。

`TaskType.SKILL`/`BATCH` 由 `_run_skill` 直接经沙箱执行，不经过 agent 工具策略。
本模块提供与 C-01 同源（`task_command_preflight`）的命令文本抽取，以及复用
`AdjudicationPolicy.evaluate_text` 的送审入口，保证与聊天/任务通道判定一致。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol

import sqlalchemy as sa

# 与 agentic/聊天 `execute(target=skill)` 共用同一口径（见 `policy._command_text`）。
from muad_agent_core.adjudication import (
    RAISE_EFFECTIVE_RISK_SQL,
    AdjudicationBackend,
    AdjudicationBackendKind,
    AdjudicationConfigResolver,
    AdjudicationPolicy,
    AdjudicationSettings,
    BuiltinVerifyAdjudicationBackend,
    DomainMode,
    RiskDomainResolver,
    RunContext,
    backend_adjudicator_ref,
    build_so_backend,
    normalize_risk,
    skill_command_text,  # noqa: F401  (re-export)
)
from muad_agent_core.adjudication import metrics as adjudication_metrics
from muad_agent_core.tools import ToolPolicyDecision
from muad_logging import get_logger

_LOGGER = get_logger(__name__)


def skill_adjudication_settings(policy: Mapping[str, Any] | None) -> AdjudicationSettings:
    """优先用任务快照冻结的审核段，缺失/旧快照回退当前环境。"""
    if isinstance(policy, Mapping):
        section = policy.get("adjudication")
        if isinstance(section, Mapping):
            return AdjudicationConfigResolver.resolve(section)
    return AdjudicationConfigResolver.resolve()


def _snapshot_of(task: Any) -> Mapping[str, Any] | None:
    snapshot = getattr(task, "execution_snapshot_json", None)
    return snapshot if isinstance(snapshot, Mapping) else None


def skill_risk_from_task(task: Any) -> str | None:
    """冻结快照里当前任务 skill 的风险；有 skill 但缺失/非法按 high（A 维度 fail-safe）。"""
    artifact = getattr(task, "skill_artifact_id", None)
    if artifact is None:
        return None
    snapshot = _snapshot_of(task)
    skills = snapshot.get("skills") if snapshot is not None else None
    if isinstance(skills, Sequence) and not isinstance(skills, (str, bytes)):
        for item in skills:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("artifact_id")) != str(artifact):
                continue
            raw = item.get("risk_level")
            return normalize_risk(raw if isinstance(raw, str) else None)
    return "high"


def skill_command_field_from_task(task: Any) -> str | None:
    """冻结快照里当前任务 skill 声明的 `command_field`（送审“最终指令”字段）。"""
    artifact = getattr(task, "skill_artifact_id", None)
    if artifact is None:
        return None
    snapshot = _snapshot_of(task)
    skills = snapshot.get("skills") if snapshot is not None else None
    if not isinstance(skills, Sequence) or isinstance(skills, (str, bytes)):
        return None
    for item in skills:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("artifact_id")) != str(artifact):
            continue
        raw = item.get("command_field")
        return raw if isinstance(raw, str) and raw else None
    return None


def task_effective_risk(task: Any) -> str | None:
    """任务快照继承的 effective_risk 上下文（父/批处理传播）；无则 None。"""
    snapshot = _snapshot_of(task)
    if snapshot is None:
        return None
    context = snapshot.get("context")
    if isinstance(context, Mapping):
        value = context.get("effective_risk")
        if value in ("high", "normal"):
            return str(value)
    value = snapshot.get("effective_risk")
    return str(value) if value in ("high", "normal") else None


def raised_effective_risk(current: str | None, skill_risk: str | None) -> str | None:
    """前向粘性合并：high 优先、只升不降；两者皆无返回 None（窗口未开）。"""
    if current is None and skill_risk is None:
        return None
    risk = normalize_risk(skill_risk)
    if current == "high" or risk == "high":
        return "high"
    return "normal"


async def raise_run_effective_risk(
    session: Any, run_id: Any, skill_risk: str | None, *, tenant_id: str
) -> str:
    """A1：送审前把 Run `effective_risk` 抬升到该 skill 风险（与 runtime 共用同一 SQL 常量，只升不降）。"""
    risk = normalize_risk(skill_risk)
    statement = sa.text(RAISE_EFFECTIVE_RISK_SQL)
    value = await session.scalar(
        statement, {"run_id": run_id, "risk": risk, "tenant_id": tenant_id}
    )
    if value is None:
        raise LookupError(f"run_record not found: {run_id}")
    return str(value)


async def evaluate_skill_command(
    *,
    argv: Sequence[str],
    input_json: Any,
    settings: AdjudicationSettings,
    backend: AdjudicationBackend | None,
    call_id: str = "skill",
    skill_risk: str | None = None,
    effective_risk: str | None = None,
    command_field: str | None = None,
) -> ToolPolicyDecision:
    """技能启动前对 argv(+input) 送审；`unattended=True` 下 review/block/unavailable→拒。

    走单一 `RiskDomainResolver`（domain=skill、risk=skill 风险、前向 Run 风险强制送审）；
    `MODE_SKILL=OFF` 由 `evaluate_text` 统一记录 `mode_off` 并放行。
    """
    domain_decision = RiskDomainResolver().resolve(
        "execute",
        {"target": "skill", "argv": list(argv)},
        RunContext(channel="task", effective_risk=effective_risk, skill_risk=skill_risk),
        command_field=command_field,
    )
    forced_high = effective_risk == "high" or domain_decision.risk == "high"
    if (
        backend is None
        and not forced_high
        and domain_decision.risk != "high"
        and not domain_decision.intent_unknown
    ):
        # 后端不可用（未配置审核官）且普通风险：按“未配置=不审”放行（E-02），与 runtime 同口径。
        # F13：fail-open 也要可观测——记一条 execute_unreviewed/backend_unavailable，便于统计
        # “因缺审核官而放行”的调用量（不新增指标标签，复用既有 decision/skip_reason）。
        adjudication_metrics.record_counter(
            adjudication_metrics.ADJUDICATION_DECISIONS_METRIC,
            1.0,
            {
                "risk_level": domain_decision.risk,
                "decision": "execute_unreviewed",
                "skip_reason": "backend_unavailable",
            },
        )
        return ToolPolicyDecision(True)
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref=backend_adjudicator_ref(backend) if backend is not None else "skill:unavailable",
        settings=settings,
        unattended=True,
        domain=domain_decision.domain,
        risk_level=domain_decision.risk,
        forced_high=forced_high,
        intent_unknown=domain_decision.intent_unknown,
    )
    return await policy.evaluate_text(
        command_text=skill_command_text(
            argv=argv, input_json=input_json, command_field=command_field
        ),
        tool_name="skill",
        call_id=call_id,
        source="SKILL",
        risk_level=domain_decision.risk,
    )


def build_skill_adjudicator(
    settings: AdjudicationSettings,
    *,
    mcp_backend: AdjudicationBackend | None = None,
) -> AdjudicationBackend | None:
    """按冻结矩阵选择技能审核后端。

    - `so`：`build_so_backend` 是惰性构造，路径空/库缺失都不抛，可用性在调用点判定；
    - `builtin`：启发式验证后端；
    - `mcp`：由调用方按冻结 catalog 装好后传入（需凭据 + McpToolBox 适配），缺则不可用。
    """
    if settings.backend is AdjudicationBackendKind.SO:
        return build_so_backend(
            settings.so_path, timeout_seconds=settings.so_timeout_seconds
        )
    if settings.backend is AdjudicationBackendKind.BUILTIN:
        return BuiltinVerifyAdjudicationBackend()
    if settings.backend is AdjudicationBackendKind.MCP:
        return mcp_backend
    return None


class SkillCommandAdjudicatorProtocol(Protocol):
    async def __call__(
        self, task: Any, argv: Sequence[str], input_json: Any
    ) -> ToolPolicyDecision: ...


class SkillAuditWriterProtocol(Protocol):
    """任务审核裁决落库 writer（TASK-013）：`record` 是旁路，失败不得抛出。"""

    async def record(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        tool_kind: str,
        decided_text: str,
        allowed: bool,
        audit: Mapping[str, Any] | None,
        arguments: Mapping[str, Any] | None = None,
        args_hash: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        latency_ms: int | None = None,
    ) -> None: ...


class SkillCommandAdjudicator:
    """`_run_skill` 启动前的送审器：读冻结矩阵、选后端、复用 `evaluate_text`。

    MCP 后端需要凭据与 MCP 客户端（任务侧免模型取 MCP 密钥是独立步骤），
    由 `mcp_backend_factory` 装配；未提供时 mcp 形态按不可用收敛为拒。
    裁决事实（allow/deny/unavailable）经 `audit_writer_factory` 落 `runtime.tool_call_audit`。
    """

    def __init__(
        self,
        *,
        mcp_backend_factory: Callable[[Any], Awaitable[AdjudicationBackend | None]] | None = None,
        audit_writer_factory: Callable[[Any], SkillAuditWriterProtocol | None] | None = None,
    ) -> None:
        self._mcp_backend_factory = mcp_backend_factory
        self._audit_writer_factory = audit_writer_factory

    async def __call__(
        self, task: Any, argv: Sequence[str], input_json: Any
    ) -> ToolPolicyDecision:
        snapshot = _snapshot_of(task)
        policy = snapshot.get("policy") if snapshot is not None else None
        settings = skill_adjudication_settings(policy)
        skill_risk = skill_risk_from_task(task)
        command_field = skill_command_field_from_task(task)
        effective_risk = raised_effective_risk(task_effective_risk(task), skill_risk)
        # 旧 TASKS_ENABLED kill-switch 合并为 MODE_TASK=OFF：任务通道关闭时非高危直接放行；
        # 高危/前向窗口仍强制送审（RULE-D1：Run high 或高危 skill 不可被 OFF 跳过）。
        # 语义说明：SKILL/BATCH 同样走 task 通道（`_run_skill`），故 `MODE_TASK=OFF` 对它们**整体**
        # 生效——这是合并后 kill-switch 的既定语义（有专项测试守护），并非“绕过 skill 域审核”。
        # 若只想关 task 域命令而保留 skill 域审核，请勿用 `MODE_TASK=OFF`，改配 skill 域自身档位。
        if (
            settings.effective_mode("task") is DomainMode.OFF
            and effective_risk != "high"
        ):
            return ToolPolicyDecision(True)
        probe = RiskDomainResolver().resolve(
            "execute",
            {"target": "skill", "argv": list(argv)},
            RunContext(channel="task", effective_risk=effective_risk, skill_risk=skill_risk),
            command_field=command_field,
        )
        mcp_backend = None
        if (
            settings.effective_mode(probe.domain) is not DomainMode.OFF
            and settings.backend is AdjudicationBackendKind.MCP
            and self._mcp_backend_factory is not None
        ):
            mcp_backend = await self._mcp_backend_factory(task)
        backend = build_skill_adjudicator(settings, mcp_backend=mcp_backend)
        command_text = skill_command_text(
            argv=argv, input_json=input_json, command_field=command_field
        )
        call_id = str(getattr(task, "id", "skill"))
        decision = await evaluate_skill_command(
            argv=argv,
            input_json=input_json,
            settings=settings,
            backend=backend,
            call_id=call_id,
            skill_risk=skill_risk,
            effective_risk=effective_risk,
            command_field=command_field,
        )
        await self._write_audit(task, decision, command_text, call_id)
        return decision

    async def _write_audit(
        self,
        task: Any,
        decision: ToolPolicyDecision,
        command_text: str,
        call_id: str,
    ) -> None:
        if self._audit_writer_factory is None or decision.audit is None:
            return
        writer = self._audit_writer_factory(task)
        if writer is None:
            return
        await writer.record(
            tool_call_id=call_id,
            tool_name="skill",
            tool_kind="SKILL",
            decided_text=command_text,
            allowed=decision.allowed,
            audit=decision.audit,
            arguments={"command": command_text},
            error_code=decision.error_code,
            error_message="" if decision.allowed else decision.reason,
        )
