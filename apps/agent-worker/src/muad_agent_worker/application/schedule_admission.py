"""每次 Fire 的 Admission：解析依赖 → 冻结 Snapshot v4（design §2.3.4 / §3.5.5 / §3.5.7）。

三条硬约束：

1. **每次 Fire 重新解析**当前依赖，不沿用创建时的定义；失败分类为永久/临时，永久失败
   写显式 `FAILED_ADMISSION` 与 Schedule 的 attention/ended 结果，**不建**可执行 Execution；
2. 快照是**依赖范围内**的完整非密钥 JSON：靠它本身就能恢复执行（不重新解析当前配置），
   创建后不可变；大小超过 `ScheduleSettings.max_snapshot_bytes` 明确拒绝，不截断；
3. 记忆只读：准入读一次、冻结实际注入块；读取失败降级为空块 + `degraded`，不阻断任务。

本模块是纯组装与校验：网络 IO 只在 `admit()` 里发生（调用方保证在 Schedule 行锁外），
落库函数只操作调用方传入的 Session，不自己开事务。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from muad_agent_core.adjudication import AdjudicationConfigResolver
from muad_agent_core.calendar import WorkdayCalendar
from muad_agent_core.memory.language import memory_language
from muad_agent_core.memory.memory_render import render_memory
from muad_agent_core.memory.selection import (
    MemoryRecord,
    QueryContext,
    QueryScopeState,
    select_memory,
)
from muad_agent_core.prompt import render_time_variables
from muad_agent_core.skill import SkillInvocationError, validate_skill_invocation
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    SCHEDULE_SNAPSHOT_SCHEMA_VERSION,
    TASK_PROMPT_TEMPLATE_VERSION,
    AgentTurnPayload,
    ScheduleAdmissionMaterials,
    ScheduleAdmissionRequest,
    ScheduleMode,
    SchedulePayload,
    ScheduleSnapshotInvalid,
    ScheduleSnapshotTooLarge,
    SkillInvocationContract,
    SkillPlanPayload,
    SnapshotAgent,
    SnapshotBudget,
    SnapshotGrants,
    SnapshotMcpServer,
    SnapshotMemory,
    SnapshotModel,
    SnapshotSkill,
    SnapshotTool,
    ToolAllowlistEntry,
    build_schedule_snapshot,
    canonical_json,
    derive_schedule_mode,
    frozen_retry_safety,
    parse_schedule_payload,
    schedule_snapshot_hash,
)
from muad_contracts.enums import OUTBOUND_CHANNELS
from muad_contracts.memory import MemoryCardinality, MemoryPriority, ScopeState
from muad_contracts.platform_settings import PlatformSettings
from muad_logging import get_logger
from pydantic import ValidationError
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ..infrastructure.models.task import (
    DeliveryRoute,
    ScheduleFire,
    TaskSchedule,
    TaskScheduleRevision,
)
from ..metrics import TASK_SNAPSHOT_BYTES_METRIC, record_gauge, structured_log_fields
from ..scheduler.client import ScheduleMaterialsError, ScheduleMaterialsProtocol
from ..scheduler.templates import (
    prompt_window,
    render_argv,
    render_input_template,
    validate_input_template,
    validate_prompt_template,
)

logger = get_logger(__name__)

#: 临时错误：下一次 occurrence 可能自愈。
TRANSIENT_ADMISSION_CODES = frozenset({"RESOLVE_UNAVAILABLE", "DB_TIMEOUT", "NETWORK_TIMEOUT"})

#: 用户修复动作（稳定键，界面文案由 Console 负责）。
REPAIR_ACTIONS: dict[str, str] = {
    "AGENT_MISSING": "UPDATE_SCHEDULE_DEPENDENCY",
    "AGENT_DISABLED": "ENABLE_AGENT",
    "GRANT_REVOKED": "RESTORE_AGENT_GRANT",
    "SKILL_MISSING": "UPDATE_SCHEDULE_DEPENDENCY",
    "SKILL_DISABLED": "UPDATE_SCHEDULE_DEPENDENCY",
    "ARTIFACT_MISSING": "REIMPORT_SKILL",
    "ARTIFACT_INVALID": "REIMPORT_SKILL",
    "WILDCARD_NOT_SUPPORTED": "PROVIDE_TOOL_NAME",
    "MODEL_MISSING": "CONFIGURE_AGENT_MODEL",
    "MODEL_DISABLED": "CONFIGURE_AGENT_MODEL",
    "CREDENTIAL_MISSING": "RESTORE_MODEL_CREDENTIAL",
    "TOOL_MISSING": "RESTORE_TOOL_GRANT",
    "TOOL_REVOKED": "RESTORE_TOOL_GRANT",
    "SKILL_CONTRACT_MISSING": "REIMPORT_SKILL",
    "SKILL_ARGS_INVALID": "FIX_SCHEDULE_ARGV",
    "ADJUDICATOR_TOOL_MISSING": "UPDATE_SCHEDULE_DEPENDENCY",
    "SCHEMA_INCOMPATIBLE": "UPDATE_SCHEDULE_DEPENDENCY",
    "ASYNC_OPERATION_UNAVAILABLE": "REIMPORT_SKILL",
    "SNAPSHOT_TOO_LARGE": "REDUCE_SCHEDULE_DEPENDENCIES",
    "SCHEDULE_DELIVERY_UNSUPPORTED": "CHANGE_DELIVERY_INTENT",
    "RESOLVE_UNAVAILABLE": "RETRY_LATER",
}
PERMANENT_ADMISSION_CODES = frozenset(REPAIR_ACTIONS).difference(TRANSIENT_ADMISSION_CODES)

# 同一原因按 Console 解析到的依赖类型可能有不同的修复动作。
_ALTERNATE_REPAIRS = {
    "AGENT_MISSING": "ENABLE_AGENT",
    "GRANT_REVOKED": "UPDATE_SCHEDULE_DEPENDENCY",
    "SCHEMA_INCOMPATIBLE": "RESTORE_TOOL_GRANT",
}

#: 主动投递（PUSH）能力来自**共享契约**的通道词表，核心域不得写死渠道名
#: （`tests/architecture/test_channel_neutrality.py`）：OUTBOUND_CHANNELS 之外的入口只在任务中心 pull。

#: 记忆 taxonomy 的版本身份（本仓所有写入点都用 1）。
MEMORY_TAXONOMY_VERSION = 1
SNAPSHOT_HASH_PREFIX = "sha256:"


@dataclass(frozen=True, slots=True)
class AdmissionError:
    code: str
    permanent: bool
    repair: str


@dataclass(frozen=True, slots=True)
class RevisionDelivery:
    """Revision 与当前冻结路由的唯一查询结果（渠道校验不额外往返）。"""

    revision: TaskScheduleRevision
    delivery_channel: str | None
    route_active: bool


# Fire 和 Resume 都在查询会话外使用修订，禁止隐式补查预览及其他未选字段。
ADMISSION_REVISION_COLUMNS = load_only(
    TaskScheduleRevision.id,
    TaskScheduleRevision.mode,
    TaskScheduleRevision.recurrence_kind,
    TaskScheduleRevision.cron_expr,
    TaskScheduleRevision.run_at,
    TaskScheduleRevision.timezone,
    TaskScheduleRevision.schedule_policy,
    TaskScheduleRevision.payload_kind,
    TaskScheduleRevision.payload_json,
    TaskScheduleRevision.context_json,
    TaskScheduleRevision.session_target,
    TaskScheduleRevision.delivery_intent,
    raiseload=True,
)


async def load_revision_delivery(
    session: AsyncSession,
    *,
    tenant_id: str,
    schedule_id: UUID,
    revision_id: UUID,
) -> RevisionDelivery | None:
    """一次 LEFT JOIN 取出 Revision 与当前 ACTIVE 路由通道。"""
    row = (
        await session.execute(
            select(TaskScheduleRevision, DeliveryRoute.channel)
            .options(ADMISSION_REVISION_COLUMNS)
            .select_from(TaskScheduleRevision)
            .outerjoin(
                DeliveryRoute,
                and_(
                    DeliveryRoute.tenant_id == TaskScheduleRevision.tenant_id,
                    DeliveryRoute.id == TaskScheduleRevision.delivery_route_id,
                    DeliveryRoute.is_deleted.is_(False),
                    DeliveryRoute.status == "ACTIVE",
                ),
            )
            .where(
                TaskScheduleRevision.id == revision_id,
                TaskScheduleRevision.tenant_id == tenant_id,
                TaskScheduleRevision.schedule_id == schedule_id,
                TaskScheduleRevision.is_deleted.is_(False),
            )
        )
    ).first()
    if row is None:
        return None
    revision, channel = row
    return RevisionDelivery(
        revision=revision,
        delivery_channel=channel if isinstance(channel, str) and channel else None,
        route_active=channel is not None,
    )


def delivery_error_for_revision(
    revision: TaskScheduleRevision,
    *,
    delivery_channel: str | None,
    route_active: bool,
) -> AdmissionError | None:
    """PUSH 必须有 ACTIVE 且属于出站通道词表的冻结路由。"""
    if revision.delivery_intent != "PUSH":
        return None
    if not route_active or not delivery_channel or delivery_channel not in OUTBOUND_CHANNELS:
        return AdmissionError(
            "SCHEDULE_DELIVERY_UNSUPPORTED",
            True,
            REPAIR_ACTIONS["SCHEDULE_DELIVERY_UNSUPPORTED"],
        )
    return None


@dataclass(frozen=True, slots=True)
class AdmissionOutcome:
    """一次 Admission 的结果：要么有可落库的快照，要么有显式失败原因。"""

    snapshot: dict[str, Any] | None = None
    snapshot_hash: str | None = None
    snapshot_bytes: int = 0
    error: AdmissionError | None = None
    memory_degraded: bool = False

    @property
    def accepted(self) -> bool:
        return self.error is None


@dataclass(frozen=True, slots=True)
class AdmissionRequest:
    """这次要执行什么（来自不可变 Revision，不在准入时读 Schedule 配置）。"""

    tenant_id: str
    agent_id: UUID
    actor_user_id: UUID
    mode: ScheduleMode
    schedule_revision_id: UUID | None = None
    skill_id: UUID | None = None
    tool_allowlist: tuple[ToolAllowlistEntry, ...] = ()
    budget: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    deadline_at: datetime | None = None
    #: 调用方解析出的投递事实：`delivery_channel` 来自 `task.delivery_route.channel`。
    delivery_intent: str | None = None
    delivery_channel: str | None = None
    #: SKILL_PLAN 本次 occurrence 的渲染事实（design §10.6）：`input` 只走 stdin，`argv`
    #: 追加到脚本，`window` 是数据窗口。预检与恢复按下一次计划槽渲染，只有 Fire 落快照。
    plan_input: dict[str, Any] = field(default_factory=dict)
    argv: tuple[str, ...] = ()
    window: dict[str, Any] | None = None
    #: AGENT_TURN 在准入时一次渲染并冻结的 prompt；Fire 只读，不再二次渲染。
    prompt: str | None = None
    #: 有实际计划槽时校验渲染后的契约参数。
    validate_skill_args: bool = False


def classify_failure(code: str, data: dict[str, Any] | None = None) -> AdmissionError:
    """Console/传输错误 → 永久/临时 + 用户修复动作。

    未登记的新错误码按**临时**处理（下一次 occurrence 再试），避免一次未知错误把用户
    的任务直接判死；连续临时失败由调度侧按阈值升级。
    """
    payload = data or {}
    resolved = payload.get("admission_code", code)
    if not isinstance(resolved, str) or resolved not in PERMANENT_ADMISSION_CODES:
        if not isinstance(resolved, str) or resolved not in TRANSIENT_ADMISSION_CODES:
            resolved = "RESOLVE_UNAVAILABLE"
        return AdmissionError(resolved, False, "RETRY_LATER")
    repair = REPAIR_ACTIONS[resolved]
    alternate = _ALTERNATE_REPAIRS.get(resolved)
    if alternate and payload.get("repair") == alternate:
        repair = alternate
    return AdmissionError(resolved, True, repair)


def delivery_capability_error(
    delivery_intent: str | None, channel: str | None
) -> AdmissionError | None:
    """投递意图与渠道能力匹配（design §3.5.5）；渠道未解析时不做假设。"""
    if delivery_intent != "PUSH" or channel is None:
        return None
    if channel in OUTBOUND_CHANNELS:
        return None
    return AdmissionError(
        "SCHEDULE_DELIVERY_UNSUPPORTED", True, REPAIR_ACTIONS["SCHEDULE_DELIVERY_UNSUPPORTED"]
    )


def _canonical_hash(value: Any) -> str:
    return SNAPSHOT_HASH_PREFIX + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class AdmissionRejected(Exception):
    """Revision 本身不可受理（永久错误，重试无意义）。"""

    def __init__(self, error: AdmissionError) -> None:
        super().__init__(error.code)
        self.error = error


def _revision_error(
    tenant_id: str, revision_id: UUID, source: str, error_type: str, path: str
) -> AdmissionRejected:
    error = classify_failure("SCHEMA_INCOMPATIBLE")
    logger.warning(
        "schedule_revision_invalid",
        extra=structured_log_fields(
            tenant_id=tenant_id, revision_id=str(revision_id), code=error.code,
            source=source, error_type=error_type, reason=path,
        ),
    )
    return AdmissionRejected(error)


def render_agent_turn(
    prompt: str, scheduled_at: datetime, timezone: str, calendar: str
) -> tuple[str, dict[str, Any]]:
    try:
        rendered = render_time_variables(
            prompt, at=scheduled_at, timezone=timezone,
            workday_calendar=WorkdayCalendar(calendar),
        )
    except ValueError:
        raise AppError(ErrorCode.SCHEDULE_PARAMETER_INCOMPLETE) from None
    return rendered, prompt_window(prompt, scheduled_at, timezone, calendar)


def _render_payload(
    payload: SchedulePayload, scheduled_at: datetime | None, timezone: str, calendar: str
) -> tuple[dict[str, Any], tuple[str, ...], str | None, dict[str, Any] | None]:
    if isinstance(payload, SkillPlanPayload):
        argv = list(payload.argv)
        validate_input_template({"input": payload.input, "argv": argv})
        window = payload.window.model_dump(mode="json")
        if scheduled_at is None:
            return dict(payload.input), tuple(argv), None, window
        return (
            render_input_template(payload.input, scheduled_at, timezone, calendar),
            tuple(render_argv(argv, scheduled_at, timezone, calendar)),
            None,
            window,
        )
    if isinstance(payload, AgentTurnPayload):
        if scheduled_at is not None:
            prompt, window = render_agent_turn(payload.prompt, scheduled_at, timezone, calendar)
            return {}, (), prompt, window
        validate_prompt_template(payload.prompt)
    return {}, (), None, None


def admission_request_from_revision(
    revision: TaskScheduleRevision,
    *,
    tenant_id: str,
    agent_id: UUID,
    actor_user_id: UUID,
    deadline_at: datetime | None = None,
    scheduled_at: datetime | None = None,
    workday_calendar: str = "CN",
    delivery_channel: str | None = None,
) -> AdmissionRequest:
    """把不可变 Revision 的 payload 解析成准入请求；结构不合法即 `SCHEMA_INCOMPATIBLE`。

    `scheduled_at` 是本次 occurrence 的计划时刻：SKILL_PLAN 用它按 Revision 的 IANA 时区渲染
    `{{fire_date}}` 等变量，然后随快照一起冻结。恢复时使用下一个可触发槽，已到终点则只校验模板。
    """
    try:
        payload = parse_schedule_payload(revision.payload_json)
    except ValidationError:
        raise _revision_error(
            tenant_id, revision.id, "revision", "invalid_payload", "/payload_json"
        ) from None
    mode = derive_schedule_mode(payload)
    if payload.kind != revision.payload_kind or mode.value != revision.mode:
        raise _revision_error(tenant_id, revision.id, "revision", "mode_mismatch", "/mode")
    try:
        plan_input, argv, prompt, window = _render_payload(
            payload, scheduled_at, revision.timezone, workday_calendar
        )
    except (AppError, ValueError):
        raise _revision_error(
            tenant_id, revision.id, "template", "invalid_template", "/payload_json"
        ) from None
    agentic = payload if isinstance(payload, AgentTurnPayload) else None
    return AdmissionRequest(
        tenant_id=tenant_id, agent_id=agent_id, actor_user_id=actor_user_id, mode=mode,
        schedule_revision_id=revision.id, deadline_at=deadline_at,
        delivery_intent=revision.delivery_intent, delivery_channel=delivery_channel,
        validate_skill_args=scheduled_at is not None,
        skill_id=payload.skill_id if isinstance(payload, SkillPlanPayload) else None,
        plan_input=plan_input, argv=argv, prompt=prompt, window=window,
        tool_allowlist=tuple(agentic.allowlist_entries()) if agentic else (),
        context={"prompt_hash": _canonical_hash({"prompt": agentic.prompt})} if agentic else {},
    )


def allowlist_key(entry: ToolAllowlistEntry) -> str:
    if entry.source == "MCP":
        return f"MCP:{entry.server_key}:{entry.tool_name}"
    return f"SKILL:{entry.skill_id}:{entry.tool_name}"


def build_memory_snapshot(
    materials: ScheduleAdmissionMaterials, settings: PlatformSettings
) -> SnapshotMemory:
    """只读记忆块：按 LIST 语义选偏好并渲染一次，冻结实际注入内容。"""
    memory = materials.memory
    if memory is None or memory.degraded:
        return SnapshotMemory(
            taxonomy_version=memory.taxonomy_version if memory is not None else MEMORY_TAXONOMY_VERSION,
            revision=memory.revision if memory is not None else 0,
            block={},
            degraded=True,
        )
    records = [
        MemoryRecord(
            memory_key=candidate.memory_key,
            memory_kind=candidate.memory_kind,
            predicate=candidate.predicate,
            scope_state=ScopeState(candidate.scope_state),
            scope=dict(candidate.scope),
            content=dict(candidate.content),
            title=candidate.title,
            summary=candidate.summary,
            tags=tuple(candidate.tags),
            cardinality=MemoryCardinality(candidate.cardinality),
            priority=MemoryPriority(candidate.priority),
            author=candidate.author,
            version=candidate.version,
            updated_at=candidate.updated_at,
            expires_at=candidate.expires_at,
            enabled=candidate.enabled,
        )
        for candidate in memory.candidates
    ]
    # 定时任务没有用户 query ⇒ LIST 口径：只走偏好车道，不做检索打分。
    selected = select_memory(
        records,
        QueryContext(query=None, now=memory.as_of, scope_state=QueryScopeState.ABSENT),
        top_k=settings.memory.max_injected_memories,
        min_score=settings.learning.retrieval_min_score,
        inject_inferred=settings.memory.inject_inferred,
        preference_items=settings.learning.retrieval_preference_items,
    )
    rendered = render_memory(
        (item.record for item in selected),
        max_records=settings.memory.max_injected_memories,
        max_bytes=settings.memory.max_injected_bytes,
    )
    entries = [
        {
            "memory_key": item.record.memory_key,
            "version": item.record.version,
            "memory_kind": item.record.memory_kind,
            "predicate": item.record.predicate,
            "title": item.record.title,
        }
        for item in selected
        if item.record.memory_key in rendered.included_keys
    ]
    return SnapshotMemory(
        taxonomy_version=memory.taxonomy_version,
        revision=memory.revision,
        payload_hash=_canonical_hash([[item["memory_key"], item["version"]] for item in entries]),
        block={
            "entries": entries,
            "rendered_text": rendered.text,
            # Runner 用它裁决默认回复语言；与 entries 同源，不解析 rendered_text。
            "language": memory_language(item.record for item in selected),
        },
        degraded=False,
    )


def _snapshot_skills(
    materials: ScheduleAdmissionMaterials, *, workspace: dict[str, str]
) -> list[SnapshotSkill]:
    return [
        SnapshotSkill(
            skill_id=skill.skill_id,
            key=skill.key,
            risk_level=skill.risk_level,
            artifact_id=skill.artifact_id,
            version=skill.version,
            checksum=skill.checksum,
            storage_key=skill.storage_key,
            source=str(skill.source),
            execution_mode=str(skill.execution_mode),
            frontmatter=dict(skill.frontmatter),
            workspace=workspace,
        )
        for skill in materials.skills
    ]


def _snapshot_tools(materials: ScheduleAdmissionMaterials) -> list[SnapshotTool]:
    return [
        SnapshotTool(
            source=tool.source,
            tool_name=tool.tool_name,
            input_schema=dict(tool.input_schema),
            schema_hash=_canonical_hash(tool.input_schema),
            catalog_revision=tool.catalog_revision,
            retry_safety=tool.retry_safety,
            skill_id=tool.skill_id,
            artifact_id=tool.artifact_id,
            checksum=tool.checksum,
            execution_mode=tool.execution_mode,
        )
        for tool in materials.tools
    ]


def _material_allowlist(materials: ScheduleAdmissionMaterials) -> list[str]:
    """`follow owner`：快照允许清单取 Console 展开后的全部工具材料。"""
    keys: list[str] = []
    for tool in materials.tools:
        if tool.source == "MCP" and tool.server_key:
            keys.append(f"MCP:{tool.server_key}:{tool.tool_name}")
        elif tool.source == "SKILL" and tool.skill_id is not None:
            keys.append(f"SKILL:{tool.skill_id}:{tool.tool_name}")
    return keys


def _snapshot_mcp(materials: ScheduleAdmissionMaterials) -> list[SnapshotMcpServer]:
    """MCP 只冻结非密定义：`secret_header` 指出凭据头名，值恢复时按凭据解析。"""
    return [
        SnapshotMcpServer(
            server_id=server.mcp_server_id,
            key=server.key,
            endpoint=server.endpoint,
            headers=dict(server.headers),
            secret_header=server.secret_header,
            catalog_revision=server.catalog_revision or None,
            catalog_hash=server.catalog_hash,
            definitions=list(server.definitions),
            capabilities=[dict(item) for item in server.capabilities if isinstance(item, dict)],
        )
        for server in materials.mcp_servers
    ]


def _snapshot_budget(
    materials: ScheduleAdmissionMaterials,
    request: AdmissionRequest,
    settings: PlatformSettings,
) -> SnapshotBudget:
    """预算唯一来源是 `PlatformSettings.agent`；旧 payload/Revision budget 不参与。

    `max_tokens=0` 表示执行级累计不限制；单次请求仍由模型参数约束。
    """
    agent = settings.agent
    budget = materials.agent.runtime_config.get("budget", {})
    if not isinstance(budget, dict):
        raise ScheduleSnapshotInvalid("invalid_schema", "/agent/runtime_config/budget")
    retry_safety = frozen_retry_safety(budget)
    return SnapshotBudget(
        max_steps=agent.max_turns,
        max_tool_calls=agent.max_tool_calls,
        max_tokens=0,
        max_model_retries=agent.max_model_retries,
        max_identical_failures=agent.max_identical_failures,
        deadline_ms=agent.deadline_ms,
        execution_timeout_sec=settings.task.execution_timeout_sec,
        deadline_at=request.deadline_at,
        retry_safety=str(retry_safety),
    )


def _mcp_capability_error(
    materials: ScheduleAdmissionMaterials,
) -> AdmissionError | None:
    """声明了能力（如 COMMAND_ADJUDICATOR）但 tool 不在该 server catalog → fail-closed。

    配置驱动、不认具体 server/工具名：只有当 server 声明了 capability 时才校验其 `tool`
    必须在冻结 catalog 中；缺失即拒绝准入，避免运行时静默"审核官不存在"。
    """
    for server in materials.mcp_servers:
        catalog = {str(item.get("name")) for item in server.definitions if isinstance(item, dict)}
        for raw in server.capabilities:
            if not isinstance(raw, dict):
                continue
            tool = raw.get("tool")
            if isinstance(tool, str) and tool and tool not in catalog:
                return AdmissionError(
                    "ADJUDICATOR_TOOL_MISSING",
                    True,
                    REPAIR_ACTIONS["ADJUDICATOR_TOOL_MISSING"],
                )
    return None


def _skill_contract_error(
    materials: ScheduleAdmissionMaterials, request: AdmissionRequest
) -> AdmissionError | None:
    """Occurrence admission validates the current default-entrypoint contract."""
    if (
        not request.validate_skill_args
        or request.mode is not ScheduleMode.SKILL
        or request.skill_id is None
    ):
        return None
    skill = next(
        (item for item in materials.skills if item.skill_id == request.skill_id), None
    )
    if skill is None:
        return AdmissionError("SKILL_MISSING", True, REPAIR_ACTIONS["SKILL_MISSING"])
    frontmatter = skill.frontmatter if isinstance(skill.frontmatter, Mapping) else {}
    raw = frontmatter.get("invocation_contract")
    if raw is None:
        return AdmissionError(
            "SKILL_CONTRACT_MISSING",
            True,
            REPAIR_ACTIONS["SKILL_CONTRACT_MISSING"],
        )
    try:
        contract = SkillInvocationContract.model_validate(raw)
    except ValidationError:
        return AdmissionError(
            "SKILL_CONTRACT_MISSING",
            True,
            REPAIR_ACTIONS["SKILL_CONTRACT_MISSING"],
        )
    try:
        validate_skill_invocation(
            contract,
            input_data=request.plan_input,
            argv=request.argv,
            phase="rendered",
        )
    except SkillInvocationError:
        return AdmissionError(
            "SKILL_ARGS_INVALID",
            True,
            REPAIR_ACTIONS["SKILL_ARGS_INVALID"],
        )
    return None


def _snapshot_model(materials: ScheduleAdmissionMaterials, policy: Mapping[str, Any]) -> SnapshotModel:
    model = materials.model
    return SnapshotModel(
        id=model.id,
        revision=model.revision,
        deployment_id=model.deployment_id,
        policy_hash=_canonical_hash(policy),
        model_json={
            "model_id": model.model_id,
            "protocol": model.protocol,
            "params": dict(model.params),
            **({"base_url": model.base_url} if model.base_url else {}),
        },
        pool_members=list(model.pool_members),
        summary_model=model.summary_model,
    )


def _assemble_snapshot(
    materials: ScheduleAdmissionMaterials, request: AdmissionRequest,
    settings: PlatformSettings, memory: SnapshotMemory | None,
) -> dict[str, Any]:
    policy = dict(materials.policy)
    policy["adjudication"] = AdjudicationConfigResolver.resolve().frozen_payload()
    return build_schedule_snapshot(
        mode=request.mode,
        agent=SnapshotAgent(
            id=materials.agent.id,
            key=materials.agent.key,
            revision=materials.agent.revision,
            instructions=materials.agent.instructions,
            runtime_config=dict(materials.agent.runtime_config),
        ),
        model=_snapshot_model(materials, policy),
        max_snapshot_bytes=settings.schedule.max_snapshot_bytes,
        policy=policy,
        skills=_snapshot_skills(
            materials,
            workspace={
                "tenant_id": request.tenant_id,
                "user_id": str(request.actor_user_id),
                "agent_id": str(request.agent_id),
            },
        ),
        tools=_snapshot_tools(materials),
        mcp=_snapshot_mcp(materials),
        memory=memory,
        budget=_snapshot_budget(materials, request, settings),
        allowlist=(
            _material_allowlist(materials)
            if request.mode is ScheduleMode.AGENTIC and not request.tool_allowlist
            else [allowlist_key(entry) for entry in request.tool_allowlist]
        ),
        prompt_template={"version": TASK_PROMPT_TEMPLATE_VERSION, "source": "agent.instructions"},
        context={
            **request.context,
            **({"prompt": request.prompt} if request.prompt is not None else {}),
        },
        grants=SnapshotGrants(
            agent_access=materials.grants.agent_access,
            skill_grants=list(materials.grants.skill_ids),
            mcp_grants=list(materials.grants.mcp_server_ids),
        ),
        plan_input=request.plan_input,
        argv=request.argv,
        window=request.window,
    )


def build_snapshot(
    materials: ScheduleAdmissionMaterials, request: AdmissionRequest, settings: PlatformSettings
) -> AdmissionOutcome:
    """组装 Snapshot v4：模式形状、无密钥、字节上限一次校验（纯函数）。"""
    contract_error = _skill_contract_error(materials, request)
    if contract_error is not None:
        return AdmissionOutcome(error=contract_error)
    capability_error = _mcp_capability_error(materials)
    if capability_error is not None:
        return AdmissionOutcome(error=capability_error)
    try:
        memory = (
            build_memory_snapshot(materials, settings) if request.mode is ScheduleMode.AGENTIC else None
        )
        snapshot = _assemble_snapshot(materials, request, settings, memory)
    except ScheduleSnapshotTooLarge:
        logger.warning(
            "schedule_snapshot_too_large",
            extra=structured_log_fields(
                tenant_id=request.tenant_id, source="snapshot_build", error_type="too_large",
                reason="/snapshot_bytes", code="SNAPSHOT_TOO_LARGE",
            ),
        )
        return AdmissionOutcome(error=classify_failure("SNAPSHOT_TOO_LARGE"))
    except (ScheduleSnapshotInvalid, ValidationError) as exc:
        invalid = ScheduleSnapshotInvalid.from_validation(exc) if isinstance(exc, ValidationError) else exc
        logger.warning(
            "schedule_snapshot_invalid",
            extra=structured_log_fields(
                tenant_id=request.tenant_id, source="snapshot_build", error_type=invalid.reason,
                reason=invalid.path, code=invalid.code,
                revision_id=str(request.schedule_revision_id) if request.schedule_revision_id else None,
            ),
        )
        return AdmissionOutcome(error=classify_failure(invalid.code))
    snapshot_bytes = int(snapshot["snapshot_bytes"])
    record_gauge(TASK_SNAPSHOT_BYTES_METRIC, snapshot_bytes)
    return AdmissionOutcome(
        snapshot=snapshot,
        snapshot_hash=schedule_snapshot_hash(snapshot),
        snapshot_bytes=snapshot_bytes,
        memory_degraded=bool(memory.degraded) if memory is not None else False,
    )


def materials_failure(tenant_id: str, exc: ScheduleMaterialsError) -> AdmissionError:
    error = classify_failure(exc.code, exc.data)
    logger.warning(
        "schedule_admission_materials_failed",
        extra=structured_log_fields(
            tenant_id=tenant_id, source="materials", error_type="resolve_failed",
            code=error.code, permanent=error.permanent, reason=error.code,
        ),
    )
    return error


class ScheduleAdmissionService:
    """每次 Fire 的受理入口：一次网络取数（锁外）+ 纯组装。"""

    def __init__(self, client: ScheduleMaterialsProtocol, *, settings: PlatformSettings) -> None:
        self._client = client
        self.settings = settings

    async def admit(
        self, request: AdmissionRequest, *, retry_transient_once: bool = False
    ) -> AdmissionOutcome:
        """`retry_transient_once` 只给 ONCE 用：同一次 Admission 内一次有界重试。"""
        delivery_error = delivery_capability_error(
            request.delivery_intent, request.delivery_channel
        )
        if delivery_error is not None:
            return AdmissionOutcome(error=delivery_error)
        attempts = 2 if retry_transient_once else 1
        outcome = AdmissionOutcome()
        for _attempt in range(attempts):
            outcome = await self._attempt(request)
            if outcome.accepted or outcome.error is None or outcome.error.permanent:
                return outcome
        return outcome

    async def _attempt(self, request: AdmissionRequest) -> AdmissionOutcome:
        payload = ScheduleAdmissionRequest(
            agent_id=request.agent_id,
            actor_user_id=request.actor_user_id,
            mode=request.mode,
            skill_id=request.skill_id,
            tool_allowlist=list(request.tool_allowlist),
        )
        try:
            materials = await self._client.resolve_schedule_materials(request.tenant_id, payload)
        except ScheduleMaterialsError as exc:
            return AdmissionOutcome(error=materials_failure(request.tenant_id, exc))
        outcome = build_snapshot(materials, request, self.settings)
        if outcome.memory_degraded:
            logger.warning(
                "schedule_memory_degraded",
                extra={"tenant_id": request.tenant_id, "reason": "MEMORY_READ_FAILED"},
            )
        return outcome


def execution_snapshot_columns(outcome: AdmissionOutcome) -> dict[str, Any]:
    """Execution 行的快照列：与 Execution 同一事务写入，之后只读。"""
    if outcome.snapshot is None or outcome.snapshot_hash is None:
        raise ValueError("an accepted admission outcome is required")
    return {
        "execution_snapshot_schema_version": SCHEDULE_SNAPSHOT_SCHEMA_VERSION,
        "execution_snapshot_json": outcome.snapshot,
        "snapshot_hash": outcome.snapshot_hash,
        "snapshot_bytes": outcome.snapshot_bytes,
    }


async def record_admission_failure(
    session: AsyncSession,
    *,
    fire: ScheduleFire,
    schedule: TaskSchedule,
    error: AdmissionError,
    is_once: bool,
    moment: datetime,
) -> None:
    """把失败写成显式台账：Fire `FAILED_ADMISSION`；绝不建"假执行"的 Execution。

    永久失败：ONCE `ENDED(ADMISSION_FAILED)`；CRON `NEEDS_ATTENTION`（有修复动作可恢复）。
    临时失败：只记 Fire，Schedule 保持原状态，由调度侧按连续失败阈值升级。
    """
    fire.status = "FAILED_ADMISSION"
    fire.admission_error_code = error.code
    if not error.permanent:
        return
    if is_once:
        schedule.status = "ENDED"
        schedule.end_reason = "ADMISSION_FAILED"
        schedule.ended_at = moment
        schedule.next_fire_at = None
        schedule.attention_reason = None
        schedule.attention_since = None
        return
    schedule.status = "NEEDS_ATTENTION"
    schedule.attention_reason = error.code[:64]
    schedule.attention_since = moment


__all__ = [
    "ADMISSION_REVISION_COLUMNS",
    "AdmissionError",
    "AdmissionOutcome",
    "AdmissionRejected",
    "AdmissionRequest",
    "PERMANENT_ADMISSION_CODES",
    "RevisionDelivery",
    "delivery_error_for_revision",
    "load_revision_delivery",
    "REPAIR_ACTIONS",
    "ScheduleAdmissionService",
    "TRANSIENT_ADMISSION_CODES",
    "admission_request_from_revision",
    "allowlist_key",
    "build_memory_snapshot",
    "build_snapshot",
    "classify_failure",
    "materials_failure",
    "delivery_capability_error",
    "execution_snapshot_columns",
    "record_admission_failure",
    "render_agent_turn",
]
