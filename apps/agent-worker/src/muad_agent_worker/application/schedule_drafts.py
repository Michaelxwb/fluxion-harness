"""API-01：创建可预览、无副作用的 Schedule Draft（design §2.3.3 / §3.3.4 / §10.2）。

三条硬约束：

1. **身份来自可信上下文**：owner/agent 来自受信服务身份下的请求头，body 不接受 owner；
   UPDATE 还要复核目标 Schedule 的 owner/agent，跨用户/跨租户一律 404（不暴露存在性）。
2. **无副作用**：Preflight 只做静态可执行性校验（复用 Admission 的依赖解析与失败分类），
   本模块只写一条 PENDING Draft；不建 ACTIVE Schedule，不建 Fire/Execution/Delivery。
   确认与生效是另一个入口（API-27）。
3. **可预览、可重放**：`draft_hash` 是规范化 JSON 的 SHA-256，覆盖 payload/session/delivery/
   recurrence/context；预览给出做什么、何时、时区、首次触发、在哪看、依赖与预算。

用户与模型只选择 **payload**（REMINDER / SKILL_PLAN / AGENT_TURN），`mode` 是服务端内部
派生字段；`session_target` 决定上下文，`delivery` 决定结果去哪，两者分离。

`delivery.intent` 是 Schedule 的显式选择，独立于创建入口：PUSH 必须带一条当前用户的有效
出站路由，NONE 只读任务中心；入口通道只作来源元数据，不决定也不限制投递目标。
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from muad_agent_core.skill import SkillInvocationError, validate_skill_invocation
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    AgentTurnPayload,
    DeliveryIntent,
    DraftKind,
    DraftStatus,
    ReminderPayload,
    ScheduleAdmissionMaterials,
    ScheduleAdmissionRequest,
    ScheduleDraftRequest,
    SchedulePayload,
    SchedulePolicy,
    ScheduleToolMaterials,
    SkillInvocationContract,
    SkillPlanPayload,
    ToolAllowlistEntry,
    canonical_json,
    delivery_target_key,
    derive_schedule_mode,
    parse_schedule_payload,
    snapshot_hash,
)
from muad_contracts.enums import OUTBOUND_CHANNELS
from muad_contracts.platform_settings import PlatformSettings
from muad_contracts.scheduling import DeliveryPlan, ScheduleDestination
from muad_contracts.tasks import DeliveryRouteInput
from muad_logging import get_logger
from muad_logging.redaction import redact_text
from pydantic import ValidationError
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.task import DeliveryRoute, TaskSchedule, TaskScheduleDraft, TaskScheduleRevision
from ..metrics import SCHEDULE_PREFLIGHT_METRIC, record_outcome
from ..scheduler.client import ScheduleMaterialsError, ScheduleMaterialsProtocol
from ..scheduler.recurrence import RecurrenceRule, build_rule, initial_fire_at, next_slot
from ..scheduler.templates import (
    ALLOWED_VARIABLES,
    VARIABLE_PATTERN,
    render_argv,
    render_input_template,
    validate_input_template,
)
from .delivery_routes import compute_route_hash
from .schedule_admission import (
    REPAIR_ACTIONS,
    AdmissionRequest,
    allowlist_key,
    build_snapshot,
    materials_failure,
    render_agent_turn,
)
from .schedule_destination import destination_for, is_bound
from .schedule_quota import ScheduleQuota, ensure_min_interval, ensure_schedule_capacity

DRAFT_HASH_PREFIX = "sha256:"
DRAFT_STATUS_PENDING = str(DraftStatus.PENDING)
DRAFT_STATUS_EXPIRED = str(DraftStatus.EXPIRED)
logger = get_logger(__name__)

#: 授权类失败（其余永久失败一律按「依赖缺失」上报，精确原因走 `data.admission_code`）。
_GRANT_ADMISSION_CODES = frozenset({"GRANT_REVOKED", "TOOL_REVOKED"})

#: 预算来源：AGENT_TURN 只引用平台设置；其它 payload 不消费模型预算。
BUDGET_SOURCE_PLATFORM = "PLATFORM"
BUDGET_SOURCE_NONE = "NONE"

#: Secret 形状：只判类别，绝不回显命中内容。
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "PRIVATE_KEY"),
    (re.compile(r"\b(?:sk|rk)-[A-Za-z0-9_\-]{20,}"), "PROVIDER_KEY"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS_ACCESS_KEY"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "GITHUB_TOKEN"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "SLACK_TOKEN"),
)

#: UPDATE 预览的差异字段：只比配置事实，不比运行时进度。
DIFF_FIELDS = (
    "name",
    "payload",
    "session_target",
    "delivery_intent",
    "tools",
    "recurrence",
    "context",
)
#: policy 拆成原子字段，避免整段 JSON 在 120 字符卡片里被截断。
POLICY_DIFF_FIELDS = tuple(SchedulePolicy.model_fields)


@dataclass(frozen=True, slots=True)
class DraftIdentity:
    """可信上下文里的调用身份；body 无法覆盖。"""

    tenant_id: str
    owner_user_id: uuid.UUID
    agent_id: uuid.UUID
    entry_channel: str | None = None


@dataclass(frozen=True, slots=True)
class PreflightResult:
    """一次静态 Preflight 的结论：首次触发 + 依赖摘要 + 业务名称 + 预算 + 投递意图。"""

    first_fire_at: datetime
    delivery: DeliveryIntent
    dependencies: tuple[str, ...] = ()
    dependency_labels: tuple[str, ...] = ()
    budget: dict[str, Any] = field(default_factory=dict)
    budget_source: str = BUDGET_SOURCE_NONE
    dispatch_check: dict[str, Any] | None = None


def draft_payload(body: ScheduleDraftRequest, *, delivery: DeliveryIntent | None = None) -> dict[str, Any]:
    """Draft 的规范载荷：`draft_hash` 与 `payload_json` 是同一份事实。"""
    payload = body.model_dump(mode="json")
    if delivery is not None:
        payload["delivery"]["intent"] = str(delivery)
    return payload


def schedule_draft_hash(payload: Mapping[str, Any]) -> str:
    """canonical JSON（键序无关）的 sha256；与 `draft_hash` 列 CHECK 同格式。"""
    canonical = canonical_json(dict(payload))
    return DRAFT_HASH_PREFIX + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_plan_envelope(raw: Mapping[str, Any]) -> dict[str, Any]:
    """允许 `plan` 直接作为 SchedulePlan 对象提交（契约 §10.11 的入参形状）。"""
    data = dict(raw)
    plan = data.pop("plan", None)
    if plan is None:
        return data
    if any(key in data for key in ("payload", "session_target", "delivery")):
        raise AppError(
            ErrorCode.SCHEDULE_DRAFT_INVALID,
            data={"reason": "PLAN_ENVELOPE_CONFLICT", "fields": ["plan"]},
        )
    if not isinstance(plan, Mapping):
        raise AppError(
            ErrorCode.SCHEDULE_DRAFT_INVALID, data={"reason": "PLAN_ENVELOPE_INVALID"}
        )
    data.update(plan)
    return data


def parse_draft_request(raw: Mapping[str, Any]) -> ScheduleDraftRequest:
    """请求边界的显式失败：缺时区/缺必填/形状非法各有稳定错误码，不落到通用 422。"""
    recurrence = raw.get("recurrence")
    timezone = recurrence.get("timezone") if isinstance(recurrence, Mapping) else None
    if not isinstance(timezone, str) or not timezone.strip():
        # 服务器时区不是答案（E-01）：宁可直接问用户要 IANA 时区。
        raise AppError(ErrorCode.SCHEDULE_TIMEZONE_REQUIRED)
    try:
        return ScheduleDraftRequest.model_validate(_normalize_plan_envelope(raw))
    except ValidationError as exc:
        errors = exc.errors()
        # 模型级校验（跨字段）没有字段路径：`loc` 可能是空元组，不能下标取。
        locations = [(item.get("loc") or (), item.get("type")) for item in errors]
        missing = sorted({str(loc[0]) for loc, kind in locations if kind == "missing" and loc})
        fields = missing or sorted({str(loc[0]) for loc, _kind in locations if loc})
        code = (
            ErrorCode.SCHEDULE_PARAMETER_INCOMPLETE
            if missing
            else ErrorCode.SCHEDULE_DRAFT_INVALID
        )
        data: dict[str, Any] = {"fields": fields}
        if any(loc and loc[0] == "recurrence" for loc, _kind in locations):
            data["reason"] = "RECURRENCE_INVALID"
        raise AppError(code, data=data) from exc


def _iter_text(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _iter_text(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_text(item)


def secret_category(value: Any) -> str | None:
    """命中类别（不含原文）；键值型 Secret 复用日志脱敏的同一套形状。"""
    for text in _iter_text(value):
        for pattern, category in _SECRET_PATTERNS:
            if pattern.search(text):
                return category
        if redact_text(text) != text:
            return "KEY_VALUE_PATTERN"
    return None


def scan_draft_secrets(body: ScheduleDraftRequest) -> None:
    """instruction/context/payload 不落 Secret：命中即明确拒绝（design §3.5.13）。"""
    fields = {
        "instruction": body.instruction,
        "name": body.name,
        "context": body.context.model_dump(mode="json"),
        "payload": body.payload.model_dump(mode="json"),
    }
    for name, value in fields.items():
        category = secret_category(value)
        if category is not None:
            raise AppError(
                ErrorCode.SCHEDULE_DRAFT_INVALID,
                data={"reason": "SECRET_DETECTED", "field": name, "category": category},
            )


def resolve_delivery_intent(requested: DeliveryIntent) -> DeliveryIntent:
    """PUSH 是用户/Schedule 的显式目标，不再由创建入口决定；入口只作来源元数据。"""
    return requested


def ensure_delivery_target(body: ScheduleDraftRequest) -> None:
    """PUSH 的 route 必须是本平台可出站通道；是否属于本用户/Agent 在确认边界复核。"""
    route = body.delivery.route
    if route is None:
        return
    if route.channel not in OUTBOUND_CHANNELS:
        raise _delivery_error("ENTRY_CHANNEL_UNSUPPORTED")


def _delivery_error(reason: str) -> AppError:
    return AppError(
        ErrorCode.SCHEDULE_DELIVERY_UNSUPPORTED,
        data={
            "reason": reason,
            "repair": REPAIR_ACTIONS["SCHEDULE_DELIVERY_UNSUPPORTED"],
        },
    )


def recurrence_rule(body: ScheduleDraftRequest) -> RecurrenceRule:
    recurrence = body.recurrence
    try:
        return build_rule(
            kind=str(recurrence.kind),
            timezone=recurrence.timezone,
            cron=recurrence.cron,
            run_at=recurrence.run_at,
        )
    except ValueError as exc:
        raise AppError(
            ErrorCode.SCHEDULE_DRAFT_INVALID, data={"reason": "RECURRENCE_INVALID"}
        ) from exc


def _first_fire(rule: RecurrenceRule, moment: datetime) -> datetime:
    advance = initial_fire_at(rule, moment)
    if advance.next_fire_at is None:
        # ONCE 指向过去/已无未来槽：宁可拒绝，也不建一条永远不会触发的事实。
        raise AppError(
            ErrorCode.SCHEDULE_NO_FUTURE_OCCURRENCE,
            data={"reason": "NO_FUTURE_OCCURRENCE"},
        )
    return advance.next_fire_at


def check_min_interval(rule: RecurrenceRule, first_fire_at: datetime, quota: ScheduleQuota) -> None:
    """相邻本地计划槽间隔（单次任务没有相邻槽，不校验）。"""
    occurrences = [first_fire_at]
    following = next_slot(rule, first_fire_at)
    if following is not None:
        occurrences.append(following.utc)
    ensure_min_interval(occurrences, quota=quota)


def _unknown_template_variables(template: Mapping[str, Any]) -> list[str]:
    found = set(VARIABLE_PATTERN.findall(canonical_json(dict(template))))
    return sorted(name for name in found if name not in ALLOWED_VARIABLES)


def check_skill_plan(payload: SkillPlanPayload) -> None:
    """只校验模板语法/变量，不虚构 input_schema，也不提前执行业务（§2.3.3）。"""
    template = {"input": payload.input, "argv": list(payload.argv)}
    try:
        validate_input_template(template)
    except AppError as exc:
        raise AppError(
            ErrorCode.SCHEDULE_PARAMETER_INCOMPLETE,
            data={"unknown_variables": _unknown_template_variables(template)},
        ) from exc


def check_agent_turn(payload: AgentTurnPayload) -> None:
    """prompt 与 Skill 模板同一变量白名单；未知变量在草稿阶段即拒绝。"""
    unknown = _unknown_template_variables({"prompt": payload.prompt})
    if unknown:
        raise AppError(
            ErrorCode.SCHEDULE_PARAMETER_INCOMPLETE,
            data={"unknown_variables": unknown},
        )


def _tool_matches(entry: ToolAllowlistEntry, tool: ScheduleToolMaterials) -> bool:
    if tool.source != entry.source or tool.tool_name != entry.tool_name:
        return False
    if entry.source == "MCP":
        return bool(tool.server_key == entry.server_key)
    return bool(tool.skill_id == entry.skill_id)


def check_plan_materials(
    payload: SchedulePayload, materials: ScheduleAdmissionMaterials
) -> tuple[str, ...]:
    """按 payload 核对已解析的材料，返回预览用的依赖摘要。"""
    if isinstance(payload, SkillPlanPayload):
        skill = next((item for item in materials.skills if item.skill_id == payload.skill_id), None)
        if skill is None:
            raise AppError(
                ErrorCode.SCHEDULE_DEPENDENCY_MISSING,
                data={
                    "admission_code": "SKILL_MISSING",
                    "repair": REPAIR_ACTIONS["SKILL_MISSING"],
                },
            )
        check_skill_plan(payload)
        return (f"SKILL:{skill.skill_id}:{skill.key}",)
    if isinstance(payload, AgentTurnPayload):
        check_agent_turn(payload)
        follows_owner = not payload.tools_allow or payload.tools_allow == ["*"]
        entries = payload.allowlist_entries()
        missing = [
            allowlist_key(entry)
            for entry in entries
            if not any(_tool_matches(entry, tool) for tool in materials.tools)
        ]
        if missing:
            raise AppError(
                ErrorCode.SCHEDULE_DEPENDENCY_MISSING,
                data={
                    "admission_code": "TOOL_MISSING",
                    "repair": REPAIR_ACTIONS["TOOL_MISSING"],
                    "dependencies": missing,
                },
            )
        if follows_owner:
            return tuple(_material_key(tool) for tool in materials.tools)
        return tuple(allowlist_key(entry) for entry in entries)
    return ()


#: 预览依赖业务名称上限：展示文本另做整体截断，结构化字段也保持有界。
DEPENDENCY_LABEL_MAX_CHARS = 120
_UUID_TEXT = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_INTERNAL_TOOL_LABELS = frozenset({"execute_skill"})


def _business_label(value: object, *, dependency_key: str | None = None) -> str | None:
    """依赖业务名称：拒绝 UUID/内部 key/原始 allowlist/控制字符，无法取得返回 None。"""
    if not isinstance(value, str):
        return None
    label = " ".join(value.replace("\r", " ").replace("\n", " ").split())
    if not label or label == dependency_key:
        return None
    if _UUID_TEXT.search(label):
        return None
    if label.startswith(("SKILL:", "MCP:")):
        return None
    if label in _INTERNAL_TOOL_LABELS:
        return None
    return label[:DEPENDENCY_LABEL_MAX_CHARS]


def _skill_label(
    skill_id: uuid.UUID | None, materials: ScheduleAdmissionMaterials
) -> str | None:
    if skill_id is None:
        return None
    skill = next((item for item in materials.skills if item.skill_id == skill_id), None)
    return _business_label(skill.name if skill is not None else None)


def _dependency_labels(
    payload: SchedulePayload, materials: ScheduleAdmissionMaterials
) -> tuple[str, ...]:
    """与 `check_plan_materials` 同一依赖集的业务名称；任一名称缺失则整体回落数量。"""
    if isinstance(payload, SkillPlanPayload):
        label = _skill_label(payload.skill_id, materials)
        return (label,) if label is not None else ()
    if isinstance(payload, AgentTurnPayload):
        follows_owner = not payload.tools_allow or payload.tools_allow == ["*"]
        labels: list[str] = []
        if follows_owner:
            for tool in materials.tools:
                key = _material_key(tool)
                if tool.source == "SKILL":
                    label = _skill_label(tool.skill_id, materials)
                else:
                    label = _business_label(tool.tool_name, dependency_key=key)
                if label is None:
                    return ()
                labels.append(label)
            return tuple(labels)
        for entry in payload.allowlist_entries():
            key = allowlist_key(entry)
            if entry.source == "SKILL":
                label = _skill_label(entry.skill_id, materials)
            else:
                label = _business_label(entry.tool_name, dependency_key=key)
            if label is None:
                return ()
            labels.append(label)
        return tuple(labels)
    return ()


def _material_key(tool: ScheduleToolMaterials) -> str:
    if tool.source == "MCP" and tool.server_key:
        return f"MCP:{tool.server_key}:{tool.tool_name}"
    return f"SKILL:{tool.skill_id}:{tool.tool_name}"


def materials_error(
    tenant_id: str, exc: ScheduleMaterialsError, request: ScheduleAdmissionRequest
) -> AppError:
    """只用归一后的准入原因和本地请求生成可返回的提示。"""
    error = materials_failure(tenant_id, exc)
    data: dict[str, object] = {"admission_code": error.code, "repair": error.repair}
    if error.code == "WILDCARD_NOT_SUPPORTED":
        code = ErrorCode.SCHEDULE_TOOL_WILDCARD_UNSUPPORTED
        data["allowed_values"] = [
            f"SKILL:{entry.skill_id}:execute"
            for entry in request.tool_allowlist
            if entry.source == "SKILL" and entry.tool_name == "*"
        ]
    elif error.code == "SCHEDULE_DELIVERY_UNSUPPORTED":
        code = ErrorCode.SCHEDULE_DELIVERY_UNSUPPORTED
    elif error.code in _GRANT_ADMISSION_CODES:
        code = ErrorCode.SCHEDULE_GRANT_DENIED
    elif error.permanent:
        code = ErrorCode.SCHEDULE_DEPENDENCY_MISSING
    else:
        code = ErrorCode.SCHEDULE_ADMISSION_FAILED
    return AppError(code, data=data)


def _skill_of(
    payload: SkillPlanPayload, materials: ScheduleAdmissionMaterials
) -> Any:
    skill = next(
        (item for item in materials.skills if item.skill_id == payload.skill_id),
        None,
    )
    if skill is None:
        raise AppError(
            ErrorCode.SCHEDULE_DEPENDENCY_MISSING,
            data={
                "admission_code": "SKILL_MISSING",
                "repair": REPAIR_ACTIONS["SKILL_MISSING"],
            },
        )
    return skill


def _invocation_contract(skill: Any) -> SkillInvocationContract:
    frontmatter = skill.frontmatter if isinstance(skill.frontmatter, Mapping) else {}
    raw = frontmatter.get("invocation_contract")
    if raw is None:
        raise AppError(
            ErrorCode.SCHEDULE_INVOCATION_CONTRACT_MISSING,
            data={
                "field": "payload.skill_id",
                "reason": "CONTRACT_MISSING",
                "repair": "REIMPORT_SKILL",
            },
        )
    try:
        return SkillInvocationContract.model_validate(raw)
    except ValidationError as exc:
        raise AppError(
            ErrorCode.SCHEDULE_INVOCATION_CONTRACT_MISSING,
            data={
                "field": "payload.skill_id",
                "reason": "CONTRACT_INVALID",
                "repair": "REIMPORT_SKILL",
            },
        ) from exc


def _invocation_app_error(exc: SkillInvocationError) -> AppError:
    code = (
        ErrorCode.SCHEDULE_ARGV_INVALID
        if exc.invocation == "argv"
        else ErrorCode.SCHEDULE_INPUT_INVALID
    )
    return AppError(code, data=exc.as_detail())


def check_skill_contract(
    payload: SkillPlanPayload,
    skill: Any,
    *,
    moment: datetime,
    timezone: str,
    workday_calendar: str = "CN",
) -> tuple[SkillInvocationContract, dict[str, Any], list[str]]:
    """校验默认入口的调用契约，并返回按首次触发渲染后的 input/argv。"""
    contract = _invocation_contract(skill)
    try:
        validate_skill_invocation(
            contract,
            input_data=payload.input,
            argv=payload.argv,
            phase="shape",
        )
    except SkillInvocationError as exc:
        raise _invocation_app_error(exc) from exc
    rendered_input = render_input_template(payload.input, moment, timezone, workday_calendar)
    rendered_argv = render_argv(list(payload.argv), moment, timezone, workday_calendar)
    try:
        validate_skill_invocation(
            contract,
            input_data=rendered_input,
            argv=rendered_argv,
            phase="rendered",
        )
    except SkillInvocationError as exc:
        raise _invocation_app_error(exc) from exc
    return contract, rendered_input, rendered_argv


def _dispatch_request(
    body: ScheduleDraftRequest,
    identity: DraftIdentity,
    payload: SchedulePayload,
    *,
    deadline_at: datetime,
    scheduled_at: datetime,
    calendar: str,
    rendered_input: Mapping[str, Any],
    rendered_argv: list[str],
) -> AdmissionRequest:
    base: dict[str, Any] = {
        "tenant_id": identity.tenant_id,
        "agent_id": identity.agent_id,
        "actor_user_id": identity.owner_user_id,
        "mode": derive_schedule_mode(payload),
        "schedule_revision_id": None,
        "deadline_at": deadline_at,
        "delivery_intent": str(body.delivery.intent),
        "delivery_channel": (
            body.delivery.route.channel if body.delivery.route is not None else None
        ),
        "validate_skill_args": True,
    }
    if isinstance(payload, ReminderPayload):
        return AdmissionRequest(**base)
    if isinstance(payload, SkillPlanPayload):
        return AdmissionRequest(
            **base,
            skill_id=payload.skill_id,
            plan_input=dict(rendered_input),
            argv=tuple(rendered_argv),
            window=payload.window.model_dump(mode="json"),
        )
    assert isinstance(payload, AgentTurnPayload)
    prompt, window = render_agent_turn(
        payload.prompt, scheduled_at, body.recurrence.timezone, calendar
    )
    return AdmissionRequest(
        **base,
        tool_allowlist=tuple(payload.allowlist_entries()),
        prompt=prompt,
        window=window,
        context={"prompt_hash": snapshot_hash({"prompt": payload.prompt})},
    )


class ScheduleDraftPreflight:
    """静态 Preflight：一次只读依赖解析 + 纯函数校验（不执行业务、不产生副作用）。"""

    def __init__(
        self,
        client: ScheduleMaterialsProtocol | None,
        *,
        quota: ScheduleQuota,
        settings: PlatformSettings,
        now: datetime,
    ) -> None:
        self._client = client
        self._quota = quota
        self._settings = settings
        self._now = now

    async def run(
        self, body: ScheduleDraftRequest, *, identity: DraftIdentity
    ) -> PreflightResult:
        mode = str(derive_schedule_mode(body.payload))
        try:
            result = await self._run(body, identity=identity)
        except AppError as exc:
            record_outcome(
                SCHEDULE_PREFLIGHT_METRIC,
                "FAILED",
                {"mode": mode, "code": str(exc.code)},
            )
            logger.warning(
                "schedule_preflight_failed",
                extra={"mode": mode, "code": str(exc.code)},
            )
            raise
        record_outcome(
            SCHEDULE_PREFLIGHT_METRIC,
            "PASSED",
            {"mode": mode, "code": "OK"},
        )
        logger.info(
            "schedule_preflight_passed",
            extra={"mode": mode, "dependencies": list(result.dependencies)},
        )
        return result

    async def _run(
        self, body: ScheduleDraftRequest, *, identity: DraftIdentity
    ) -> PreflightResult:
        rule = recurrence_rule(body)
        first_fire_at = _first_fire(rule, self._now)
        check_min_interval(rule, first_fire_at, self._quota)
        delivery = resolve_delivery_intent(body.delivery.intent)
        ensure_delivery_target(body)
        materials = await self._materials(body, identity)
        dependencies = check_plan_materials(body.payload, materials)
        labels = _dependency_labels(body.payload, materials)
        payload = body.payload
        rendered_input: dict[str, Any] = {}
        rendered_argv: list[str] = []
        contract: SkillInvocationContract | None = None
        if isinstance(payload, SkillPlanPayload):
            skill = _skill_of(payload, materials)
            contract, rendered_input, rendered_argv = check_skill_contract(
                payload,
                skill,
                moment=first_fire_at,
                timezone=body.recurrence.timezone,
                workday_calendar=self._settings.locale.workday_calendar,
            )
        deadline_at = self._now + timedelta(
            hours=self._settings.task.default_deadline_hours
        )
        outcome = build_snapshot(
            materials,
            _dispatch_request(
                body,
                identity,
                payload,
                deadline_at=deadline_at,
                scheduled_at=first_fire_at,
                calendar=self._settings.locale.workday_calendar,
                rendered_input=rendered_input,
                rendered_argv=rendered_argv,
            ),
            self._settings,
        )
        if not outcome.accepted:
            assert outcome.error is not None
            raise AppError(
                ErrorCode.SCHEDULE_ADMISSION_FAILED,
                data={
                    "admission_code": outcome.error.code,
                    "repair": outcome.error.repair,
                },
            )
        check: dict[str, Any] = {
            "status": "PASSED",
            "checked_at": self._now.isoformat(),
            "occurrence_at": first_fire_at.isoformat(),
            "invocation": contract.invocation if contract is not None else None,
            "contract_version": contract.version if contract is not None else None,
            "dependencies": list(dependencies),
            "snapshot_hash": outcome.snapshot_hash,
            "snapshot_bytes": outcome.snapshot_bytes,
        }
        if isinstance(payload, SkillPlanPayload):
            check["rendered"] = {
                "input": rendered_input,
                "argv": rendered_argv,
                "window": payload.window.model_dump(mode="json"),
            }
        elif isinstance(payload, AgentTurnPayload):
            check["rendered"] = {"tools_allow": list(payload.tools_allow)}
        return PreflightResult(
            first_fire_at=first_fire_at,
            delivery=delivery,
            dependencies=dependencies,
            dependency_labels=labels,
            budget=_budget(body),
            budget_source=budget_source(payload),
            dispatch_check=check,
        )

    async def _materials(
        self, body: ScheduleDraftRequest, identity: DraftIdentity
    ) -> ScheduleAdmissionMaterials:
        if self._client is None:
            # 没有依赖源就无法证明依赖可用：显式失败，绝不假装「没有依赖」。
            raise AppError(
                ErrorCode.SCHEDULE_ADMISSION_FAILED,
                data={"admission_code": "RESOLVE_UNAVAILABLE", "repair": "RETRY_LATER"},
            )
        payload = body.payload
        request = ScheduleAdmissionRequest(
            agent_id=identity.agent_id,
            actor_user_id=identity.owner_user_id,
            mode=derive_schedule_mode(payload),
            skill_id=payload.skill_id if isinstance(payload, SkillPlanPayload) else None,
            tool_allowlist=(
                payload.allowlist_entries() if isinstance(payload, AgentTurnPayload) else []
            ),
        )
        try:
            return await self._client.resolve_schedule_materials(identity.tenant_id, request)
        except ScheduleMaterialsError as exc:
            raise materials_error(identity.tenant_id, exc, request) from None


def budget_source(payload: SchedulePayload) -> str:
    return BUDGET_SOURCE_PLATFORM if isinstance(payload, AgentTurnPayload) else BUDGET_SOURCE_NONE


def _budget(body: ScheduleDraftRequest) -> dict[str, Any]:
    """具体数值在 admission 时从 PlatformSettings 解析；Draft 阶段不写猜测值。"""
    return {}


def draft_what(body: ScheduleDraftRequest) -> str:
    payload = body.payload
    if isinstance(payload, ReminderPayload):
        return payload.text
    if isinstance(payload, AgentTurnPayload):
        return payload.prompt
    return body.instruction


def _as_utc_iso(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).isoformat()
    except ValueError:
        return value


def _config_context(value: Any) -> Any:
    """`context.source` 是来源审计，不是用户配置：不进差异、也不触发执行取消。

    `session_conversation_id=None` 只是缺省值；不能让空值在 UPDATE 差异里制造一条假变更。
    """
    if not isinstance(value, Mapping):
        return value
    return {
        key: item
        for key, item in value.items()
        if key != "source"
        and not (key == "session_conversation_id" and item is None)
    }


def _payload_tools(value: Any) -> dict[str, Any]:
    """从 payload 派生工具面：AGENT_TURN 空列表 = 跟随 owner；其它 kind 没有工具。"""
    payload = parse_schedule_payload(value)
    if isinstance(payload, AgentTurnPayload):
        return {"tools_allow": list(payload.tools_allow) or ["*"]}
    return {"tools_allow": []}


def update_diff(
    payload: Mapping[str, Any], *, schedule: TaskSchedule, revision: TaskScheduleRevision | None
) -> list[dict[str, Any]]:
    """UPDATE 预览的差异：不可变 Revision 的当前配置 vs 本次 Draft 载荷。"""
    if revision is None:
        return []
    after = payload.get("recurrence") or {}
    before: dict[str, Any] = {
        "name": schedule.name,
        "payload": revision.payload_json,
        "session_target": revision.session_target,
        "delivery_intent": revision.delivery_intent,
        "tools": revision.tools_policy_json,
        "policy": SchedulePolicy.model_validate(
            revision.schedule_policy or {}
        ).model_dump(mode="json"),
        "recurrence": {
            "kind": revision.recurrence_kind,
            "cron": revision.cron_expr,
            "run_at": _as_utc_iso(revision.run_at.isoformat() if revision.run_at else None),
            "timezone": revision.timezone,
        },
        "context": _config_context(revision.context_json),
    }
    current: dict[str, Any] = {
        "name": payload.get("name") or schedule.name,
        "payload": payload.get("payload"),
        "session_target": payload.get("session_target"),
        "delivery_intent": (payload.get("delivery") or {}).get("intent"),
        "tools": _payload_tools(payload.get("payload")),
        "policy": SchedulePolicy.model_validate(payload.get("policy") or {}).model_dump(
            mode="json"
        ),
        "recurrence": {
            "kind": after.get("kind"),
            "cron": after.get("cron"),
            "run_at": _as_utc_iso(after.get("run_at")),
            "timezone": after.get("timezone"),
        },
        "context": _config_context(payload.get("context")),
    }
    entries = [
        {"field": name, "before": before[name], "after": current[name]}
        for name in DIFF_FIELDS
        if before[name] != current[name]
    ]
    entries.extend(
        {
            "field": f"policy.{name}",
            "before": before["policy"].get(name),
            "after": current["policy"].get(name),
        }
        for name in POLICY_DIFF_FIELDS
        if before["policy"].get(name) != current["policy"].get(name)
    )
    return entries


def effective_name(body: ScheduleDraftRequest) -> str:
    if body.name and body.name.strip():
        return body.name
    return (body.instruction.strip() or body.instruction)[:160]


def build_preview(
    body: ScheduleDraftRequest,
    result: PreflightResult,
    *,
    destination: ScheduleDestination,
    diff: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """确认卡片数据：payload/session/投递/工具/预算来源 + 何时、首次触发、依赖。"""
    tools = body.resolved_tools()
    preview: dict[str, Any] = {
        "mode": str(derive_schedule_mode(body.payload)),
        "payload": body.payload.model_dump(mode="json"),
        "session_target": str(body.session_target),
        "what": draft_what(body),
        "effective_name": effective_name(body),
        "recurrence": body.recurrence.model_dump(mode="json"),
        "first_fire_at": result.first_fire_at.isoformat(),
        "timezone": body.recurrence.timezone,
        "delivery": str(result.delivery),
        "destination": destination.model_dump(mode="json"),
        "tools_allow": list(tools.tools_allow),
        "policy": body.policy.model_dump(mode="json"),
        "budget_source": result.budget_source,
        "dependencies": list(result.dependencies),
        "dependency_labels": list(result.dependency_labels),
        "budget": dict(result.budget),
    }
    if result.dispatch_check is not None:
        preview["dispatch_check"] = result.dispatch_check
    if diff is not None:
        preview["diff"] = diff
    return preview


def _effective_draft_status(draft: TaskScheduleDraft) -> str:
    """读面单查询派生的有效状态；无派生列（新建/盘上读取）时退回列值。"""
    derived = getattr(draft, "effective_status", None)
    return str(derived) if derived is not None else draft.status


def draft_response(draft: TaskScheduleDraft) -> dict[str, Any]:
    """API-01 响应体（`ScheduleDraftResponse` 同形）；状态使用单查询派生结果。"""
    return {
        "draft_id": str(draft.id),
        "draft_hash": draft.draft_hash,
        "status": _effective_draft_status(draft),
        "preview": draft.preview_json,
        "expires_at": draft.expires_at.isoformat(),
    }


async def load_draft(
    session: AsyncSession, draft_id: uuid.UUID, *, identity: DraftIdentity
) -> dict[str, Any]:
    """API-01 读面：按 id 取回**本人 + 本 agent** 的 Draft（跨用户/跨租户一律 404）。

    确认端点需要 Draft 的 hash 与预览：聊天入口只拿到用户给的 id，必须由服务端按
    同一条事实读出 hash，绝不接受客户端自报 hash。
    """
    draft = await owned_draft(
        session,
        draft_id,
        tenant_id=identity.tenant_id,
        owner_user_id=identity.owner_user_id,
    )
    if draft.agent_id != identity.agent_id:
        raise AppError(ErrorCode.SCHEDULE_NOT_FOUND)
    return draft_response(draft)


async def owned_draft(
    session: AsyncSession,
    draft_id: uuid.UUID,
    *,
    tenant_id: str,
    owner_user_id: uuid.UUID,
) -> TaskScheduleDraft:
    """按 tenant + owner 单查询读取 Draft，并派生有效状态（不单独取 PG 时钟）。"""
    effective_status = case(
        (
            (TaskScheduleDraft.status == DRAFT_STATUS_PENDING)
            & (TaskScheduleDraft.expires_at <= func.now()),
            DRAFT_STATUS_EXPIRED,
        ),
        else_=TaskScheduleDraft.status,
    ).label("effective_status")
    row = (
        await session.execute(
            select(TaskScheduleDraft, effective_status).where(
                TaskScheduleDraft.id == draft_id,
                TaskScheduleDraft.tenant_id == tenant_id,
                TaskScheduleDraft.owner_user_id == owner_user_id,
                TaskScheduleDraft.is_deleted.is_(False),
            )
        )
    ).one_or_none()
    if row is None:
        raise AppError(ErrorCode.SCHEDULE_NOT_FOUND)
    draft = cast(TaskScheduleDraft, row[0])
    setattr(draft, "effective_status", str(row[1]))  # noqa: B010 - transient read-face status
    return draft


class ScheduleDraftService:
    """创建 Draft 的应用服务：Preflight → 落一条 PENDING Draft → 返回预览（不 commit）。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        materials_client: ScheduleMaterialsProtocol | None,
        settings: PlatformSettings,
        now: datetime,
    ) -> None:
        self._session = session
        self._materials = materials_client
        self._settings = settings
        self._now = now

    async def create(
        self, body: ScheduleDraftRequest, *, identity: DraftIdentity, idempotency_key: str
    ) -> dict[str, Any]:
        target, revision = (
            await self._update_target(body, identity)
            if body.kind is DraftKind.UPDATE
            else (None, None)
        )
        if target is not None and "delivery" not in body.model_fields_set:
            if revision is None:
                raise _delivery_error("DELIVERY_ROUTE_UNAVAILABLE")
            delivery = await self._base_delivery(revision, identity)
            body = body.model_copy(update={"delivery": delivery})
        scan_draft_secrets(body)
        quota = ScheduleQuota.from_settings(self._settings)
        if body.kind is DraftKind.CREATE:
            # UPDATE 不新增名额；只有 CREATE 在确认后才占一个 Schedule。
            await ensure_schedule_capacity(
                self._session,
                tenant_id=identity.tenant_id,
                owner_user_id=identity.owner_user_id,
                quota=quota,
            )
        result = await ScheduleDraftPreflight(
            self._materials,
            quota=quota,
            settings=self._settings,
            now=self._now,
        ).run(body, identity=identity)
        payload = draft_payload(body, delivery=result.delivery)
        if body.kind is DraftKind.UPDATE and not payload.get("name") and target is not None:
            payload["name"] = target.name  # UPDATE 缺省沿用原名
        draft = await self._persist(
            body,
            identity,
            payload=payload,
            result=result,
            target=target,
            revision=revision,
            idempotency_key=idempotency_key,
        )
        return draft_response(draft)

    async def _persist(
        self,
        body: ScheduleDraftRequest,
        identity: DraftIdentity,
        *,
        payload: dict[str, Any],
        result: PreflightResult,
        target: TaskSchedule | None,
        revision: TaskScheduleRevision | None,
        idempotency_key: str,
    ) -> TaskScheduleDraft:
        """落一条 PENDING Draft：hash、预览与过期时刻与载荷同源。"""
        diff = (
            update_diff(payload, schedule=target, revision=revision)
            if target is not None
            else None
        )
        if revision and diff is not None and revision.delivery_intent == "PUSH" and body.delivery.route:
            old_hash = await self._session.scalar(select(DeliveryRoute.route_hash).where(
                DeliveryRoute.id == revision.delivery_route_id,
                DeliveryRoute.tenant_id == identity.tenant_id,
                DeliveryRoute.platform_user_id == identity.owner_user_id,
            ))
            if old_hash != compute_route_hash(
                identity.tenant_id, identity.owner_user_id, body.delivery.route
            ):
                diff.append({"field": "delivery_target", "before": None, "after": None})
        route = body.delivery.route
        current = bool(route and route.channel == identity.entry_channel
                       and delivery_target_key(route) == body.source_target_key)
        destination = await destination_for(
            self._session, identity.tenant_id, identity.owner_user_id, identity.agent_id,
            route, current=current,
        )
        draft = TaskScheduleDraft(
            id=uuid.uuid4(),
            tenant_id=identity.tenant_id,
            owner_user_id=identity.owner_user_id,
            agent_id=identity.agent_id,
            kind=str(body.kind),
            base_schedule_id=target.id if target is not None else None,
            base_config_version=body.base_config_version,
            draft_hash=schedule_draft_hash(payload),
            payload_json=payload,
            preview_json=build_preview(
                body.model_copy(update={"name": payload.get("name")}), result,
                diff=diff, destination=destination,
            ),
            status=DRAFT_STATUS_PENDING,
            expires_at=self._now
            + timedelta(seconds=self._settings.schedule.confirmation_ttl_sec),
            idempotency_key=idempotency_key,
        )
        self._session.add(draft)
        await self._session.flush()
        return draft

    async def _base_delivery(
        self, revision: TaskScheduleRevision, identity: DraftIdentity,
    ) -> DeliveryPlan:
        if revision.delivery_intent == "NONE":
            return DeliveryPlan(intent=DeliveryIntent.NONE)
        route = await self._session.scalar(select(DeliveryRoute).where(
            DeliveryRoute.id == revision.delivery_route_id,
            DeliveryRoute.tenant_id == identity.tenant_id,
            DeliveryRoute.platform_user_id == identity.owner_user_id,
            DeliveryRoute.status == "ACTIVE",
            DeliveryRoute.is_deleted.is_(False),
        ))
        if route is None or revision.delivery_intent != "PUSH":
            raise _delivery_error("DELIVERY_ROUTE_UNAVAILABLE")
        try:
            value = DeliveryRouteInput.model_validate(route.route_json)
        except ValidationError as exc:
            raise _delivery_error("DELIVERY_ROUTE_UNAVAILABLE") from exc
        if compute_route_hash(identity.tenant_id, identity.owner_user_id, value) != route.route_hash:
            raise _delivery_error("DELIVERY_ROUTE_UNAVAILABLE")
        if not await is_bound(
            self._session, identity.tenant_id, identity.owner_user_id, identity.agent_id, value
        ):
            raise _delivery_error("DELIVERY_ROUTE_UNAVAILABLE")
        return DeliveryPlan(intent=DeliveryIntent.PUSH, route=value)

    async def _update_target(
        self, body: ScheduleDraftRequest, identity: DraftIdentity
    ) -> tuple[TaskSchedule, TaskScheduleRevision | None]:
        """UPDATE 目标复核：同租户 + 同 owner + 同 agent，否则一律 404。"""
        schedule = await self._session.scalar(
            select(TaskSchedule).where(
                TaskSchedule.id == body.base_schedule_id,
                TaskSchedule.tenant_id == identity.tenant_id,
                TaskSchedule.is_deleted.is_(False),
            )
        )
        if (
            schedule is None
            or schedule.owner_user_id != identity.owner_user_id
            or schedule.agent_id != identity.agent_id
        ):
            raise AppError(ErrorCode.SCHEDULE_NOT_FOUND)
        if schedule.config_version != body.base_config_version:
            raise AppError(ErrorCode.SCHEDULE_VERSION_CONFLICT)
        revision = None
        if schedule.current_revision_id is not None:
            revision = await self._session.scalar(select(TaskScheduleRevision).where(
                TaskScheduleRevision.id == schedule.current_revision_id,
                TaskScheduleRevision.tenant_id == identity.tenant_id,
                TaskScheduleRevision.schedule_id == schedule.id,
                TaskScheduleRevision.is_deleted.is_(False),
            ))
        return schedule, revision


__all__ = [
    "BUDGET_SOURCE_NONE",
    "BUDGET_SOURCE_PLATFORM",
    "DIFF_FIELDS",
    "DRAFT_HASH_PREFIX",
    "DRAFT_STATUS_PENDING",
    "DraftIdentity",
    "PreflightResult",
    "ScheduleDraftPreflight",
    "ScheduleDraftService",
    "budget_source",
    "build_preview",
    "check_min_interval",
    "check_agent_turn",
    "check_plan_materials",
    "check_skill_plan",
    "draft_payload",
    "draft_response",
    "draft_what",
    "ensure_delivery_target",
    "load_draft",
    "materials_error",
    "owned_draft",
    "parse_draft_request",
    "recurrence_rule",
    "resolve_delivery_intent",
    "scan_draft_secrets",
    "schedule_draft_hash",
    "secret_category",
    "update_diff",
]
