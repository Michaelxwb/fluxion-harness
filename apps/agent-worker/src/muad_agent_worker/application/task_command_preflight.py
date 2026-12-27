"""创建任务时的静态命令预扫（RULE-05 / FEAT-06 / TASK-007）。

只扫描任务定义里**显式声明**的命令（`argv`、脚本/命令字段，以及“看起来像命令”的
文本 input），命中 `block`/`review` 即拒绝创建；自然语言 prompt 不扫，避免把
“帮我用 curl 下载”这类描述误判。模型运行时动态生成的命令由运行期审核兜底。

档位收敛（TASK-007）：传入 `settings` 时按任务域档位决定是否预扫——
全局 OFF / 任务域 OFF 放行；OBSERVE 创建期不拦（运行期只记录）；
ENFORCE 下 high/normal 都跑共享 heuristics 下限；HIGH_RISK_ONLY 仅 high 风险跑。
`skill_risk` 由受理检查从冻结快照读取（AGENTIC 建单 skill 未定按 normal）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from muad_agent_core.adjudication import (
    AdjudicationConfigResolver,
    AdjudicationMode,
    AdjudicationSettings,
    DomainMode,
)
from muad_agent_core.adjudication.heuristics import classify
from muad_agent_core.adjudication.skill_command import (
    looks_like_command as _looks_like_command,  # noqa: F401  (re-export)
)
from muad_agent_core.adjudication.skill_command import skill_command_text
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import ScheduleDraftRequest


def scan_task_command(
    *,
    argv: Iterable[str] | None = None,
    input_text: str | None = None,
) -> str | None:
    """返回命中的裁决 `"block"` / `"review"`；未命中返回 None。"""
    candidates: list[str] = []
    if argv:
        items = [str(item) for item in argv]
        # 与运行期同口径：技能 argv 的 `--command/--cmd` 才是命令主体；整串里
        # `--host ...` 会稀释命令级规则，两种形态都扫，避免创建期漏检。
        extracted = skill_command_text(argv=items)
        if extracted:
            candidates.append(extracted)
        joined = " ".join(items)
        if joined not in candidates:
            candidates.append(joined)
    if input_text and _looks_like_command(input_text):
        candidates.append(input_text)
    for candidate in candidates:
        decision = classify(candidate)
        if decision is not None:
            return decision
    return None


def _preflight_runs(settings: AdjudicationSettings, skill_risk: str | None) -> bool:
    """创建期是否执行 heuristics 下限扫描（域档位收敛）。"""
    if settings.mode is AdjudicationMode.OFF:
        return False
    mode = settings.effective_mode("task")
    if mode in (DomainMode.OFF, DomainMode.OBSERVE):
        return False
    # 生产链路经 `AdjudicationConfigResolver.resolve()` 校验，task 域不会取到 HIGH_RISK_ONLY；
    # 但本函数显式支持未校验 settings（旧调用方/单测），保留该过滤作为防御（见 test_task_preflight_risk）。
    if mode is DomainMode.HIGH_RISK_ONLY and skill_risk != "high":
        return False
    return True


def _as_mapping(payload: Any) -> Mapping[str, Any] | None:
    data = payload.model_dump(mode="python") if hasattr(payload, "model_dump") else payload
    return data if isinstance(data, Mapping) else None


def payload_adjudication_settings(payload: Any) -> AdjudicationSettings:
    """读载荷/快照冻结的审核设置；缺失或旧快照回退当前环境（单一 ConfigResolver）。"""
    data = _as_mapping(payload)
    if data is not None:
        policy = data.get("policy")
        section = policy.get("adjudication") if isinstance(policy, Mapping) else None
        if isinstance(section, Mapping):
            return AdjudicationConfigResolver.resolve(section)
    return AdjudicationConfigResolver.resolve()


def payload_skill_risk(payload: Any) -> str:
    """从载荷/快照的 skills 提取最高风险；缺省按 normal（AGENTIC 未定）。"""
    data = _as_mapping(payload)
    if data is None:
        return "normal"
    skills = data.get("skills")
    if not isinstance(skills, (list, tuple)):
        return "normal"
    risks = [item.get("risk_level") for item in skills if isinstance(item, Mapping)]
    return "high" if any(risk == "high" for risk in risks) else "normal"


def _command_field_of(data: Mapping[str, Any]) -> str | None:
    field = data.get("command_field")
    if isinstance(field, str) and field:
        return field
    contract = data.get("invocation_contract")
    if isinstance(contract, Mapping):
        declared = contract.get("command_field")
        if isinstance(declared, str) and declared:
            return declared
    return None


def _scan_section(data: Mapping[str, Any]) -> str | None:
    argv = data.get("argv")
    decision = scan_task_command(argv=argv if isinstance(argv, list) else None)
    if decision is not None:
        return decision
    # 契约声明了 command_field 时，命令主体在该字段的参数值里；预扫口径要与运行期一致。
    declared_field = _command_field_of(data)
    if declared_field is not None:
        declared_value = data.get(declared_field)
        if isinstance(declared_value, str):
            decision = scan_task_command(input_text=declared_value)
            if decision is not None:
                return decision
    for key in ("script", "command", "input", "input_json"):
        value = data.get(key)
        if isinstance(value, str):
            decision = scan_task_command(input_text=value)
            if decision is not None:
                return decision
    return None


def scan_task_payload(
    payload: Any,
    *,
    settings: AdjudicationSettings | None = None,
    skill_risk: str | None = None,
) -> str | None:
    """从创建载荷里提取显式命令并预扫；支持 Pydantic 模型或 dict。

    `settings=None` 保留无条件扫描（旧调用方/直接单测）；提供 `settings` 时
    按 `_preflight_runs` 的域档位规则收敛。
    """
    data = _as_mapping(payload)
    if data is None:
        return None
    if settings is not None and not _preflight_runs(settings, skill_risk):
        return None
    decision = _scan_section(data)
    if decision is not None:
        return decision
    # 日程草稿/计划载荷把显式命令放在嵌套 payload / plan 中（如 SKILL_PLAN 的 argv/input）。
    for key in ("payload", "plan"):
        nested = data.get(key)
        if isinstance(nested, Mapping):
            decision = _scan_section(nested)
            if decision is not None:
                return decision
    return None


def check_task_commands(payload: Mapping[str, object] | ScheduleDraftRequest) -> None:
    """受理前用同一份冻结内容判定风险、审核设置和显式命令。"""
    data = payload.model_dump(mode="python") if isinstance(payload, ScheduleDraftRequest) else payload
    decision = scan_task_payload(
        data, settings=payload_adjudication_settings(data), skill_risk=payload_skill_risk(data)
    )
    if decision is not None:
        raise AppError(
            ErrorCode.COMMON_VALIDATION_ERROR,
            data={"reason": "TASK_COMMAND_BLOCKED", "decision": decision},
        )
