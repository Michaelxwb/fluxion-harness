"""ToolRegistry 的冻结装配：**只构造 allowlist 内、且冻结授权仍成立**的工具。

三层，顺序固定，缺一层都不算"授权过"：

1. **allowlist**（Snapshot `allowlist`）：快照里没有的工具名根本不注册——模型看不到它；
2. **有效能力**（Snapshot `grants`）：`agent_access` 为假、Skill 不在 `skill_grants`、
   MCP server 不在 `mcp_grants` 的工具即使出现在 allowlist 也不注册；
3. **每次调用的冻结 Tool Policy**：注册表之外的名字被管线拒绝（`TOOL_NOT_ALLOWED`），
   未授权工具不产生任何外部请求。

工具 schema 只取自快照（`tools[].input_schema` / MCP `definitions`）：不在执行期查 catalog，
也不因为当前配置变化而扩展。

`ask_user` 是 Kernel 的平台内置工具（不属于用户可选的 allowlist）：它不产生外部副作用，
只把"向用户提问"暂存到挂起端口，由 WorkerLoop 在回合边界写入 Human interaction。它和
外部工具一样受 `agent_access` 门控。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from muad_agent_core.adjudication import (
    AdjudicationBackend,
    AdjudicationBackendKind,
    AdjudicationConfigResolver,
    AdjudicationPolicy,
    AdjudicationSettings,
    BuiltinVerifyAdjudicationBackend,
    DomainDecision,
    RiskDomainResolver,
    RunContext,
    backend_adjudicator_ref,
    build_so_backend,
    normalize_risk,
)
from muad_agent_core.calendar import WorkdayCalendar
from muad_agent_core.time_tools import TimeToolSet
from muad_agent_core.tools import (
    ArtifactRef,
    PreparedToolCall,
    ToolCall,
    ToolCapability,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolNotFoundError,
    ToolPolicyDecision,
    ToolRegistry,
    ToolResult,
    static_write_targets,
)
from muad_agent_core.tools.pipeline import compute_args_hash
from muad_agent_tools.shared.execute import execute_definition
from muad_contracts import (
    SnapshotSkill,
    SnapshotTool,
    ToolRetrySafety,
)
from muad_contracts.skill_invocation import validate_skill_argv
from muad_logging import get_logger
from muad_skill_sdk.skill_resources import MAX_RESOURCE_PAGE_LINES, RESOURCE_PAGE_LINES

from .mcp import (
    McpToolBox,
    McpToolError,
    frozen_mcp_tool_schema,
    mcp_tool_name,
    mcp_tool_trust,
)
from .output_tools import LIST_OUTPUTS_TOOL, ListOutputsTool
from .skill_router import SkillExecutionRouter
from .snapshot import FrozenAgenticExecution
from .turn_result import RECORD_RESULT_ALLOWLIST_KEY, RECORD_RESULT_TOOL, ResultRecorder
from .workspace import WorkspaceShellTool

TOOL_NOT_ALLOWED = "TOOL_NOT_ALLOWED"
EXECUTE_TOOL = "execute"
#: Skill 工具没有服务端 input schema：入参是任意 JSON，不能把“未知 schema”当成“禁止参数”。
FREE_FORM_TOOL_SCHEMA = {"type": "object", "additionalProperties": True}
ASK_USER_TOOL = "ask_user"
ASK_USER_ALLOWLIST_KEY = "PLATFORM:ask_user"
ASK_USER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["question"],
    "properties": {
        "question": {"type": "string", "minLength": 1, "maxLength": 2000},
        "input_schema": {"type": "object"},
    },
    "additionalProperties": False,
}


class SkillToolRunner(Protocol):
    """SYNC/ASYNC Skill 工具的执行者（异步提交与挂起由它自己完成）。

    `input` 只走 stdin，`argv` 追加到脚本；两者在工具边界就分开，执行者不得再从 `input`
    里猜参数。
    """

    async def call(
        self,
        skill: SnapshotSkill,
        tool_name: str,
        input: Mapping[str, Any],
        argv: Sequence[str],
        *,
        call_id: str,
        args_hash: str | None = None,
    ) -> str | ToolResult: ...


class TaskQueryPort(Protocol):
    """Read-only task facts for the scheduled agent; already owner/agent scoped."""

    async def list_tasks(self, *, limit: int) -> list[dict[str, Any]]: ...

    async def get_task(self, task_id: UUID) -> dict[str, Any] | None: ...


class HumanInputPort(Protocol):
    """把"向用户提问"暂存到挂起端口的窄接口（Worker 的 AgenticSuspension 实现它）。"""

    def stage_human(
        self,
        *,
        question: str,
        input_schema: Mapping[str, object] | None,
        deadline_at: datetime,
    ) -> None: ...


def allowlist_key(
    source: str, *, tool_name: str, server_key: str | None = None, skill_id: UUID | None = None
) -> str:
    if source == "MCP":
        return f"MCP:{server_key}:{tool_name}"
    return f"SKILL:{skill_id}:{tool_name}"


@dataclass(frozen=True, slots=True)
class RegisteredTool:
    name: str
    allowlist_key: str
    source: str
    skill_id: UUID | None = None
    server_id: UUID | None = None


class AuditWriterProtocol(Protocol):
    """任务审核裁决落库 writer（TASK-013）：`record` 是旁路，失败不得抛出。"""

    async def record(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        tool_kind: str,
        allowed: bool,
        audit: Mapping[str, Any],
        decided_text: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        args_hash: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        latency_ms: int | None = None,
    ) -> None: ...


class TaskAdjudicationPolicy(Protocol):
    """任务通道审核策略协议：白名单通过后逐调用裁决。"""

    async def __call__(self, call: PreparedToolCall) -> ToolPolicyDecision: ...


class AgenticToolRegistry:
    """装配结果：注册表 + 允许清单 + 每次调用的策略。

    任务通道的安全边界有两层：先过冻结白名单，再过命令审核（无人值守：
    命中 block/review/unavailable 一律拒绝，不挂起等人）。
    """

    def __init__(
        self,
        registry: ToolRegistry,
        allowed: Mapping[str, RegisteredTool],
        adjudication: TaskAdjudicationPolicy | None = None,
        *,
        audit_writer: AuditWriterProtocol | None = None,
    ) -> None:
        self.registry = registry
        self.allowed = dict(allowed)
        self.adjudication = adjudication
        self._audit_writer = audit_writer
        # 审核拒绝记录：任务通道里出现即判任务失败（不再让 agent 用文字“收尾”成 COMPLETED）。
        self.denied: list[str] = []

    def allowlist_decision(self, call: PreparedToolCall) -> ToolPolicyDecision:
        entry = self.allowed.get(call.tool_name)
        if entry is None:
            return ToolPolicyDecision(False, "tool is not in the frozen allowlist", TOOL_NOT_ALLOWED)
        return ToolPolicyDecision(True)

    def policy(
        self, call: PreparedToolCall
    ) -> ToolPolicyDecision | Awaitable[ToolPolicyDecision]:
        # 白名单先于审核：不在冻结白名单里的工具绝不触达审核后端。
        allowlist = self.allowlist_decision(call)
        if not allowlist.allowed or self.adjudication is None:
            return allowlist
        return self._adjudicated(call)

    async def _adjudicated(self, call: PreparedToolCall) -> ToolPolicyDecision:
        assert self.adjudication is not None
        decision = await self.adjudication(call)
        if not decision.allowed:
            self.denied.append(f"{call.tool_name}:{decision.error_code or 'DENIED'}")
        audit = decision.audit
        if audit is None:
            return decision
        # 结构化日志 + 落库（`runtime.tool_call_audit`，TASK-013）；字段与表三列对齐。
        # `diagnostic_json` 结构为 {"adjudication": {"mode": ...}, ...}（audit.build_audit），
        # mode 在嵌套的 adjudication 段里，不是顶层键。
        diagnostic = audit.get("diagnostic_json") or {}
        adjudication_diag = diagnostic.get("adjudication") if isinstance(diagnostic, dict) else None
        mode = adjudication_diag.get("mode") if isinstance(adjudication_diag, dict) else None
        if decision.allowed:
            _LOGGER.info(
                "task command adjudication allowed tool=%s call_id=%s decision=%s mode=%s"
                " adjudicator=%s final_hash=%s",
                call.tool_name,
                call.call_id,
                audit.get("adjudication_decision"),
                mode,
                audit.get("adjudicator_ref"),
                audit.get("final_command_hash"),
            )
        else:
            _LOGGER.warning(
                "task command adjudication denied tool=%s call_id=%s decision=%s mode=%s"
                " code=%s adjudicator=%s final_hash=%s reason=%s",
                call.tool_name,
                call.call_id,
                audit.get("adjudication_decision"),
                mode,
                decision.error_code,
                audit.get("adjudicator_ref"),
                audit.get("final_command_hash"),
                decision.reason,
            )
        await self._record_audit(call, decision, audit)
        return decision

    async def _record_audit(
        self, call: PreparedToolCall, decision: ToolPolicyDecision, audit: Mapping[str, Any]
    ) -> None:
        """把裁决事实落 `runtime.tool_call_audit`（TASK-013）；writer 是旁路，失败不抛出。"""
        if self._audit_writer is None:
            return
        entry = self.allowed.get(call.tool_name)
        await self._audit_writer.record(
            tool_call_id=call.call_id,
            tool_name=call.tool_name,
            tool_kind=getattr(entry, "source", "TOOL"),
            allowed=decision.allowed,
            audit=audit,
            arguments=call.arguments,
            args_hash=call.args_hash,
            error_code=decision.error_code,
            error_message="" if decision.allowed else decision.reason,
        )


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ScheduledPlatformTools:
    """AGENT_TURN 的定时上下文平台工具：可信时间 + 结构化结果记录。

    `zone` 来自冻结 Revision 的 IANA 时区；`clock` 只用于测试注入，生产走系统时钟。
    """

    zone: ZoneInfo
    result_recorder: ResultRecorder
    clock: Callable[[], datetime] = _utc_now
    task_query: TaskQueryPort | None = None
    workday_calendar: WorkdayCalendar = field(default_factory=lambda: WorkdayCalendar("CN"))

    def register(
        self,
        registry: ToolRegistry,
        allowed: dict[str, RegisteredTool],
        *,
        current_time: bool,
        task_query: bool = False,
    ) -> None:
        if current_time:
            TimeToolSet(
                zone=self.zone,
                clock=self.clock,
                workday_calendar=self.workday_calendar,
            ).register(registry)
            allowed["current_time"] = RegisteredTool(
                "current_time", "PLATFORM:current_time", "PLATFORM"
            )
        if task_query and self.task_query is not None:
            _register_task_query(registry, allowed, self.task_query)
        self.result_recorder.register(registry)
        allowed[RECORD_RESULT_TOOL] = RegisteredTool(
            RECORD_RESULT_TOOL, RECORD_RESULT_ALLOWLIST_KEY, "PLATFORM"
        )


def _register_task_query(
    registry: ToolRegistry,
    allowed: dict[str, RegisteredTool],
    query: TaskQueryPort,
) -> None:
    """Owner-scoped read-only task facts; list is bounded, get is exact-id only."""

    async def list_tasks(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raw_limit = arguments.get("limit", 10)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            return ToolResult(
                json.dumps({"status": "INVALID", "error": "limit must be an integer"})
            )
        limit = max(1, min(raw_limit, 20))
        items = await query.list_tasks(limit=limit)
        return ToolResult(json.dumps({"tasks": items}, ensure_ascii=False, default=str))

    async def get_task(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        raw = arguments.get("task_id")
        try:
            task_id = UUID(str(raw))
        except (TypeError, ValueError):
            return ToolResult(
                json.dumps({"status": "INVALID", "error": "task_id must be a UUID"})
            )
        item = await query.get_task(task_id)
        return ToolResult(
            json.dumps(
                {"status": "FOUND", "task": item} if item is not None else {"status": "NOT_FOUND"},
                ensure_ascii=False,
                default=str,
            )
        )

    for name, description, schema, handler in (
        (
            "list_tasks",
            "List this creator's recent tasks (bounded, newest first). Use it to inspect "
            "previous scheduled executions; task summaries only.",
            {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "additionalProperties": False,
            },
            list_tasks,
        ),
        (
            "get_task",
            "Read one task by id, scoped to this creator and agent. Returns a bounded summary.",
            {
                "type": "object",
                "properties": {"task_id": {"type": "string"}},
                "required": ["task_id"],
                "additionalProperties": False,
            },
            get_task,
        ),
    ):
        registry.register(
            ToolDefinition(
                name=name,
                description=description,
                input_schema=schema,
                effect=ToolEffect.READ,
                handler=handler,
            )
        )
        allowed[name] = RegisteredTool(name, f"PLATFORM:{name}", "PLATFORM")


_LOGGER = get_logger(__name__)


def task_adjudication_settings(
    frozen: FrozenAgenticExecution | None,
) -> AdjudicationSettings | None:
    """从任务快照读取冻结的审核设置；无分段时返回 None（回退 env）。"""
    if frozen is None:
        return None
    snapshot = getattr(frozen, "snapshot", None)
    policy = getattr(snapshot, "policy", None)
    section = policy.get("adjudication") if isinstance(policy, Mapping) else None
    if not isinstance(section, Mapping):
        return None
    return AdjudicationConfigResolver.resolve(section)


def _frozen_effective_risk(frozen: FrozenAgenticExecution | None) -> str | None:
    """任务快照继承的 effective_risk 上下文（子任务传播）；无则 None。"""
    if frozen is None:
        return None
    snapshot = getattr(frozen, "snapshot", None)
    context = getattr(snapshot, "context", None)
    if isinstance(context, Mapping):
        value = context.get("effective_risk")
        if value in ("high", "normal"):
            return str(value)
    task = getattr(frozen, "task", None)
    raw = getattr(task, "execution_snapshot_json", None)
    if isinstance(raw, Mapping):
        value = raw.get("effective_risk")
        if value in ("high", "normal"):
            return str(value)
    return None


def _raise_local_risk(current: str | None, skill_risk: str) -> str:
    """任务通道本地前向窗口：high 优先、只升不降（与 Run SQL CASE 同口径）。"""
    if current == "high" or skill_risk == "high":
        return "high"
    return "normal"


def _frozen_skills(frozen: FrozenAgenticExecution | None) -> dict[str, SnapshotSkill]:
    if frozen is None:
        return {}
    snapshot = getattr(frozen, "snapshot", None)
    items = getattr(snapshot, "skills", None) or ()
    return {item.key: item for item in items if isinstance(item, SnapshotSkill)}


@dataclass(slots=True)
class _TaskScopeAdjudicationPolicy:
    """任务通道作用域审核策略：逐调用解析域/风险/前向窗口，再委托冻结设置的 policy。

    任务通道固定无人值守（review/block/unavailable → 拒）。未配置审核官
    （`backend_unavailable=True`）时 normal 仍走 `base`（未配置=不审），
    high/前向窗口内的调用改走 `backend=None` 的 policy 按 `on_unavailable` 处置。
    """

    policy: AdjudicationPolicy
    base: Callable[[PreparedToolCall], ToolPolicyDecision]
    skills: Mapping[str, SnapshotSkill]
    effective_risk: str | None = None
    backend_unavailable: bool = False
    resolver: RiskDomainResolver = field(default_factory=RiskDomainResolver)
    #: F12：把 skill 抬升落 `run_record.effective_risk`（与 runtime/SKILL 同口径），
    #: 入参是本次 skill 风险，返回 SQL 抬升后的权威值；None 表示无 Run 可写（仅内存前向窗口）。
    persist_effective_risk: Callable[[str], Awaitable[str]] | None = None

    @property
    def backend(self) -> AdjudicationBackend | None:
        return self.policy.backend

    @property
    def adjudicator_ref(self) -> str:
        return self.policy.adjudicator_ref

    def _is_skill_call(self, call: PreparedToolCall) -> bool:
        if call.tool_name == "execute" and call.arguments.get("target") == "skill":
            return True
        # 读高危 skill 的指令/资源同样属于 skill 域：在这里提前抬升，
        # 后续工具调用才会按抬升后的 effective_risk 归入 skill 域。
        return call.tool_name in {"load_skill", "read_skill_resource"} and (
            call.arguments.get("skill_key") is not None
        )

    def _skill_risk(self, call: PreparedToolCall) -> str | None:
        raw_key = call.arguments.get("skill_key")
        skill = self.skills.get(str(raw_key)) if raw_key is not None else None
        return skill.risk_level if skill is not None else None

    def _decide(self, call: PreparedToolCall) -> DomainDecision:
        return self.resolver.resolve(
            call.tool_name,
            call.arguments,
            RunContext(
                channel="task",
                effective_risk=self.effective_risk,
                skill_risk=self._skill_risk(call),
            ),
        )

    async def __call__(self, call: PreparedToolCall) -> ToolPolicyDecision:
        decision = self._decide(call)
        if self._is_skill_call(call):
            # A1 先升再审：任务内前向窗口只升不降，后续调用读取新的 effective_risk。
            # 用 skill 自身声明风险抬升（缺失/非法 fail-safe high），不能用 decision.risk：
            # RiskDomainResolver 只在 execute+target=skill 时读 skill_risk，
            # load_skill/read_skill_resource 会落到 task 通道判成 normal，等于没抬升。
            skill_risk = normalize_risk(self._skill_risk(call))
            if self.persist_effective_risk is not None:
                try:
                    # F12：落 run_record.effective_risk，续跑/Human 恢复时读回，避免「恢复即降级」。
                    self.effective_risk = await self.persist_effective_risk(skill_risk)
                except Exception:  # noqa: BLE001 - 降级必须不中断执行；失败可见（warning 日志）
                    _LOGGER.warning(
                        "adjudication: persist effective_risk failed for %s; "
                        "degrade to in-memory forward window",
                        call.tool_name,
                        exc_info=True,
                    )
                    self.effective_risk = _raise_local_risk(self.effective_risk, skill_risk)
            else:
                self.effective_risk = _raise_local_risk(self.effective_risk, skill_risk)
        forced = self.effective_risk == "high"
        if self.backend_unavailable and not forced and decision.risk != "high":
            base_result = self.base(call)
            if hasattr(base_result, "__await__"):
                base_result = await base_result
            if not base_result.allowed:
                return base_result
            # F13：未配置审核官时正常放行（E-02）也必须落 `tool_call_audit`——复用 policy 的统一
            # 组装点产出 execute_unreviewed/backend_fail_open 的审计+指标，不再只记指标而丢审计。
            return self.policy.unreviewed_unavailable(call, risk_level=decision.risk)
        policy = replace(
            self.policy,
            domain=decision.domain,
            risk_level=decision.risk,
            forced_high=forced,
            intent_unknown=decision.intent_unknown,
            unattended=True,
        )
        return await policy(call)


def _build_task_adjudication(
    registry: ToolRegistry,
    *,
    frozen: FrozenAgenticExecution | None = None,
    base_policy: Callable[[PreparedToolCall], ToolPolicyDecision],
    mcp_adjudicator: AdjudicationBackend | None = None,
    resumed_effective_risk: str | None = None,
    persist_effective_risk: Callable[[str], Awaitable[str]] | None = None,
) -> _TaskScopeAdjudicationPolicy:
    """任务通道审核策略：白名单先过，再按无人值守与域档位收敛。"""
    # 优先使用任务快照冻结的设置；旧快照无分段时回退当前环境。
    settings = task_adjudication_settings(frozen) or AdjudicationConfigResolver.resolve()
    backend: AdjudicationBackend | None = None
    backend_unavailable = False
    if settings.backend is AdjudicationBackendKind.SO:
        # build_so_backend 是惰性构造：路径空/库缺失都不抛，真正可用性在调用点判定。
        backend = build_so_backend(
            settings.so_path, timeout_seconds=settings.so_timeout_seconds
        )
    elif settings.backend is AdjudicationBackendKind.BUILTIN:
        backend = BuiltinVerifyAdjudicationBackend()
    elif settings.backend is AdjudicationBackendKind.MCP:
        # 由 run.py 从冻结 MCP catalog 里按 COMMAND_ADJUDICATOR 角色解析并装好；没有则不可用。
        backend = mcp_adjudicator
        backend_unavailable = backend is None
        if backend_unavailable:
            _LOGGER.warning(
                "task adjudication backend=mcp has no COMMAND_ADJUDICATOR server; "
                "normal calls unreviewed, high risk fail-closed"
            )
    else:
        backend_unavailable = True
        _LOGGER.warning(
            "task adjudication backend=%s not wired; normal calls unreviewed, "
            "high risk fail-closed",
            settings.backend.value,
        )

    def resolve_definition(name: str) -> ToolDefinition | None:
        try:
            return registry.get(name)
        except ToolNotFoundError:
            return None

    policy = AdjudicationPolicy(
        base_policy=base_policy,
        backend=backend,
        adjudicator_ref=(
            backend_adjudicator_ref(backend) if backend is not None else "task:unavailable"
        ),
        resolve_definition=resolve_definition,
        settings=settings,
        unattended=True,
    )
    _LOGGER.info(
        "task adjudication configured backend=%s ref=%s mode=%s mode_task=%s on_unavailable=%s",
        settings.backend.value,
        policy.adjudicator_ref,
        settings.mode.value,
        settings.mode_task.value if settings.mode_task is not None else "inherit",
        settings.on_unavailable.value,
    )
    # 续跑/恢复优先用 run_record 已抬升的权威值（F12）；否则退回快照继承值。
    seeded_effective_risk = (
        resumed_effective_risk
        if resumed_effective_risk in ("high", "normal")
        else _frozen_effective_risk(frozen)
    )
    return _TaskScopeAdjudicationPolicy(
        policy=policy,
        base=base_policy,
        skills=_frozen_skills(frozen),
        effective_risk=seeded_effective_risk,
        backend_unavailable=backend_unavailable,
        persist_effective_risk=persist_effective_risk,
    )


def build_registry(
    frozen: FrozenAgenticExecution,
    *,
    mcp: McpToolBox | None,
    skills: SkillToolRunner | None,
    human: HumanInputPort | None = None,
    platform: ScheduledPlatformTools | None = None,
    attachments: Any = None,
    mcp_adjudicator: AdjudicationBackend | None = None,
    audit_writer: AuditWriterProtocol | None = None,
    outputs: ListOutputsTool | None = None,
    workspace: WorkspaceShellTool | None = None,
    resumed_effective_risk: str | None = None,
    persist_effective_risk: Callable[[str], Awaitable[str]] | None = None,
) -> AgenticToolRegistry:
    """按快照构造注册表；未注册 = 模型看不到、调用即 `unknown tool`。"""
    snapshot = frozen.snapshot
    allowlist = set(snapshot.allowlist)
    grants = snapshot.grants
    registry = ToolRegistry()
    allowed: dict[str, RegisteredTool] = {}
    if not grants.agent_access:
        return AgenticToolRegistry(registry, allowed, audit_writer=audit_writer)
    mcp_ids = set(grants.mcp_grants)
    _register_mcp(frozen, registry, allowed, allowlist, mcp_ids, mcp)
    _register_execute(frozen, registry, allowed, skills, workspace)
    if platform is not None and frozen.scheduled:
        configured = frozen.tools_allow
        follows_owner = not configured or "*" in configured
        current_time = follows_owner or "PLATFORM:current_time" in configured
        task_query = follows_owner or any(
            f"PLATFORM:{name}" in configured for name in ("list_tasks", "get_task")
        )
        platform.register(
            registry, allowed, current_time=current_time, task_query=task_query
        )
    if human is not None:
        _register_human(registry, allowed, human, deadline_at=frozen.deadline_at)
    if attachments is not None:
        attachments.register(registry)
        for name in ("read_attachment", "view_image"):
            allowed[name] = RegisteredTool(name, f"PLATFORM:{name}", "PLATFORM")
    result = AgenticToolRegistry(registry, allowed, audit_writer=audit_writer)
    result.adjudication = _build_task_adjudication(
        registry,
        frozen=frozen,
        base_policy=result.allowlist_decision,
        mcp_adjudicator=mcp_adjudicator,
        resumed_effective_risk=resumed_effective_risk,
        persist_effective_risk=persist_effective_risk,
    )
    if outputs is not None:
        outputs.register(registry)
        allowed[LIST_OUTPUTS_TOOL] = RegisteredTool(
            LIST_OUTPUTS_TOOL, f"PLATFORM:{LIST_OUTPUTS_TOOL}", "PLATFORM"
        )
    return result


def _register_human(
    registry: ToolRegistry,
    allowed: dict[str, RegisteredTool],
    human: HumanInputPort,
    *,
    deadline_at: datetime,
) -> None:
    """平台内置提问工具：不依赖外部 allowlist，但受 `agent_access` 门控。"""

    async def ask(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        question = arguments.get("question")
        if not isinstance(question, str) or not question.strip():
            return ToolResult(
                json.dumps(
                    {"status": "INVALID", "error": "question must be a non-empty string"},
                    ensure_ascii=False,
                )
            )
        input_schema = arguments.get("input_schema")
        if input_schema is not None and not isinstance(input_schema, Mapping):
            return ToolResult(
                json.dumps(
                    {"status": "INVALID", "error": "input_schema must be an object"},
                    ensure_ascii=False,
                )
            )
        try:
            human.stage_human(
                question=question.strip(),
                input_schema=input_schema,
                deadline_at=deadline_at,
            )
        except ValueError as exc:
            # 同一回合已有 ASYNC 操作时不能混两种挂起：把拒绝交回模型，不中断整次执行。
            return ToolResult(
                json.dumps({"status": "UNAVAILABLE", "error": str(exc)}, ensure_ascii=False)
            )
        return ToolResult(json.dumps({"status": "QUESTION_PENDING"}, ensure_ascii=False))

    registry.register(
        ToolDefinition(
            name=ASK_USER_TOOL,
            description=(
                "Ask the user for missing information or confirmation. The execution pauses at "
                "the end of this turn and resumes with the user's answer."
            ),
            input_schema=ASK_USER_SCHEMA,
            effect=ToolEffect.READ,
            handler=ask,
        )
    )
    allowed[ASK_USER_TOOL] = RegisteredTool(ASK_USER_TOOL, ASK_USER_ALLOWLIST_KEY, "PLATFORM")


WORKSPACE_WRITE_TARGET = "workspace"


def _workspace_write_target(task_id: UUID) -> str:
    """workspace 的写入身份由宿主执行决定，不接受模型传入的 skill_key。"""
    return f"{WORKSPACE_WRITE_TARGET}:{task_id}"


def _register_mcp(
    frozen: FrozenAgenticExecution,
    registry: ToolRegistry,
    allowed: dict[str, RegisteredTool],
    allowlist: set[str],
    mcp_ids: set[UUID],
    mcp: McpToolBox | None,
) -> None:
    if mcp is None:
        return
    for server in frozen.snapshot.mcp:
        if server.server_id not in mcp_ids:
            continue
        # 声明为裁决角色（如 COMMAND_ADJUDICATOR）的工具不暴露给模型：审核由平台在执行前强制做，
        # 否则模型会“自审自述、审完不执行”。与 chat 侧 `_model_visible_mcp_servers` 保持一致。
        adjudicator_tools = {
            str(cap.get("tool"))
            for cap in getattr(server, "capabilities", ())
            if isinstance(cap, dict) and cap.get("role") and cap.get("tool")
        }
        for definition in server.definitions:
            tool_name = definition.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                continue
            if tool_name in adjudicator_tools:
                continue
            key = allowlist_key("MCP", tool_name=tool_name, server_key=server.key)
            if key not in allowlist:
                continue
            schema = frozen_mcp_tool_schema(server, tool_name)
            if schema is None:
                continue
            trust = mcp_tool_trust(tuple(frozen.snapshot.tools), tool_name)
            # SnapshotTool is keyed by name. The server-scoped definition must corroborate replay safety.
            retry_safety = (
                _retry_safety(trust) if trust and definition.get("retry_safety") == trust.retry_safety
                else ToolRetrySafety.NON_RETRYABLE
            )
            name = mcp_tool_name(server.key, tool_name)
            registry.register(
                ToolDefinition(
                    name=name,
                    description=str(definition.get("description") or tool_name),
                    input_schema=schema,
                    effect=ToolEffect.READ,
                    retry_safety=retry_safety,
                    write_targets=static_write_targets(f"mcp:{server.key}"),
                    handler=_mcp_handler(mcp, server.server_id, tool_name, retry_safety),
                    capabilities=frozenset({ToolCapability.MCP_CALL}),
                )
            )
            allowed[name] = RegisteredTool(name, key, "MCP", server_id=server.server_id)


def _mcp_handler(
    mcp: McpToolBox,
    server_id: UUID,
    tool_name: str,
    retry_safety: ToolRetrySafety,
) -> Any:
    async def call(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        try:
            result = await mcp.call(
                server_id,
                tool_name,
                arguments,
                retry_safety=retry_safety,
                call_id=call.call_id,
            )
        except McpToolError as exc:
            raise ToolError(
                exc.code,
                str(exc),
                retryable=exc.retryable,
                retry_after=exc.retry_after,
                status_code=exc.status_code,
                sent=exc.sent,
                outcome_known=exc.outcome_known,
            ) from exc
        return ToolResult(
            result.text,
            artifacts=tuple(
                ArtifactRef(
                    artifact_id=str(item.artifact_id),
                    media_type=item.media_type,
                    filename=item.filename,
                    size=len(item.data),
                )
                for item in result.artifacts
                if item.artifact_id
            ),
        )

    return call


def _register_execute(
    frozen: FrozenAgenticExecution,
    registry: ToolRegistry,
    allowed: dict[str, RegisteredTool],
    skills: SkillToolRunner | None,
    workspace: WorkspaceShellTool | None = None,
) -> None:
    """One model-facing entry: execute(target=skill|workspace)."""
    if skills is None and workspace is None:
        return
    router = (
        SkillExecutionRouter(
            skills=frozen.snapshot.skills,
            tools=frozen.snapshot.tools,
            allowlist=frozen.snapshot.allowlist,
            skill_grants=frozen.snapshot.grants.skill_grants,
        )
        if skills is not None
        else None
    )

    async def execute_skill(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        if skills is None or router is None:
            raise ToolError("SKILL_NOT_EFFECTIVE", "no skill is effective")
        route = router.resolve(arguments.get("skill_key"), arguments.get("tool"))
        input_value = router.validate_input(route, arguments.get("input"))
        argv = router.validate_argv(arguments.get("argv"))
        try:
            content = await skills.call(
                route.skill,
                skill_tool_name(route.skill.skill_id, route.tool.tool_name),
                input_value,
                argv,
                call_id=call.call_id,
                args_hash=compute_args_hash(arguments),
            )
        except ToolError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", None)
            if not isinstance(code, str) or not code:
                raise
            raise ToolError(
                code,
                str(exc),
                retryable=bool(getattr(exc, "retryable", False)),
            ) from exc
        return content if isinstance(content, ToolResult) else ToolResult(content)

    def write_targets(arguments: Mapping[str, Any]) -> frozenset[str]:
        if arguments.get("target") == "workspace":
            return frozenset({_workspace_write_target(frozen.task.id)})
        key = arguments.get("skill_key")
        return frozenset({f"skill:{key}" if isinstance(key, str) and key else "skill"})

    registry.register(execute_definition(
        skill=execute_skill if skills is not None else None,
        workspace=workspace.execute if workspace else None,
        platforms=bool(workspace and workspace.supports_platforms),
        multi_tool=True, write_targets=write_targets,
    ))
    allowed[EXECUTE_TOOL] = RegisteredTool(
        EXECUTE_TOOL,
        "SKILL:execute" if skills is not None else "PLATFORM:execute",
        "SKILL" if skills is not None else "PLATFORM",
    )

    if hasattr(skills, "load_skill"):
        instruction_skills = cast(Any, skills)

        async def load_skill(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
            key = arguments.get("skill_key")
            if not isinstance(key, str) or not key:
                raise ToolError("COMMON_VALIDATION_ERROR", "skill_key must be a non-empty string")
            return ToolResult(await instruction_skills.load_skill(key))

        async def read_resource(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
            key = arguments.get("skill_key")
            path = arguments.get("path")
            if not isinstance(key, str) or not key or not isinstance(path, str) or not path:
                raise ToolError("COMMON_VALIDATION_ERROR", "skill_key and path are required")
            offset_line = arguments.get("offset_line", 0)
            limit_lines = arguments.get("limit_lines", RESOURCE_PAGE_LINES)
            if type(offset_line) is not int or offset_line < 0:
                raise ToolError("COMMON_VALIDATION_ERROR", "offset_line must be non-negative")
            if type(limit_lines) is not int or not 1 <= limit_lines <= MAX_RESOURCE_PAGE_LINES:
                raise ToolError(
                    "COMMON_VALIDATION_ERROR",
                    f"limit_lines must be in 1..{MAX_RESOURCE_PAGE_LINES}.",
                )
            return ToolResult(
                await instruction_skills.read_skill_resource(
                    key, path, offset_line=offset_line, limit_lines=limit_lines
                )
            )

        async def search(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
            query = arguments.get("query", "")
            if not isinstance(query, str):
                raise ToolError("COMMON_VALIDATION_ERROR", "query must be a string")
            return ToolResult(await instruction_skills.search_skills(query))

        registry.register(
            ToolDefinition(
                name="load_skill",
                description="Load a frozen skill's instructions.",
                input_schema={
                    "type": "object",
                    "required": ["skill_key"],
                    "additionalProperties": False,
                    "properties": {"skill_key": {"type": "string"}},
                },
                effect=ToolEffect.READ,
                handler=load_skill,
                externalizable_result=False,
                capabilities=frozenset({ToolCapability.SKILL_INSTRUCTIONS}),
            )
        )
        registry.register(
            ToolDefinition(
                name="read_skill_resource",
                description="Read one text resource from a frozen skill.",
                input_schema={
                    "type": "object",
                    "required": ["skill_key", "path"],
                    "additionalProperties": False,
                    "properties": {
                        "skill_key": {"type": "string"},
                        "path": {"type": "string"},
                        "offset_line": {"type": "integer", "minimum": 0},
                        "limit_lines": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_RESOURCE_PAGE_LINES,
                        },
                    },
                },
                effect=ToolEffect.READ,
                handler=read_resource,
                externalizable_result=False,
                capabilities=frozenset({ToolCapability.SKILL_RESOURCE}),
            )
        )
        registry.register(
            ToolDefinition(
                name="search_skills",
                description="Search the frozen skill catalog by key or name.",
                input_schema={
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"query": {"type": "string"}},
                },
                effect=ToolEffect.READ,
                handler=search,
                capabilities=frozenset({ToolCapability.SKILL_CATALOG}),
            )
        )
        allowed["load_skill"] = RegisteredTool("load_skill", "PLATFORM:load_skill", "PLATFORM")
        allowed["read_skill_resource"] = RegisteredTool(
            "read_skill_resource", "PLATFORM:read_skill_resource", "PLATFORM"
        )
        allowed["search_skills"] = RegisteredTool("search_skills", "PLATFORM:search_skills", "PLATFORM")


def _skill_tool_schema(tool: SnapshotTool) -> dict[str, Any]:
    """Skill 工具的入参信封：`input` 只写 stdin，`argv` 追加到脚本。

    `input` 保留冻结的业务 schema；没有 schema 时是任意 JSON 对象。两者分开是因为
    argparse 参数与 stdin 文档是两种契约，混在一起时脚本无法区分。
    """
    business = dict(tool.input_schema) or dict(FREE_FORM_TOOL_SCHEMA)
    return {
        "type": "object",
        "properties": {
            "input": business,
            "argv": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Business CLI arguments appended after the script.",
            },
        },
        "additionalProperties": False,
    }


def _parse_skill_arguments(
    arguments: Mapping[str, Any],
) -> tuple[dict[str, Any], tuple[str, ...]] | ToolError:
    """把模型参数拆成 `(input, argv)`；形状不对时返回 typed 工具失败。"""
    if "input" in arguments:
        raw_input = arguments["input"]
    else:
        raw_input = {}
    if not isinstance(raw_input, Mapping):
        return ToolError("COMMON_VALIDATION_ERROR", "input must be an object")
    raw_argv = arguments.get("argv", [])
    try:
        argv = validate_skill_argv(raw_argv)
    except ValueError as exc:
        return ToolError("COMMON_VALIDATION_ERROR", str(exc))
    return dict(raw_input), argv


def _skill_handler(runner: SkillToolRunner, skill: SnapshotSkill, tool_name: str) -> Any:
    async def call(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        parsed = _parse_skill_arguments(arguments)
        if isinstance(parsed, ToolError):
            raise parsed
        input_value, argv = parsed
        try:
            content = await runner.call(
                skill,
                tool_name,
                input_value,
                argv,
                call_id=call.call_id,
                args_hash=compute_args_hash(arguments),
            )
        except ToolError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", None)
            if not isinstance(code, str) or not code:
                raise
            raise ToolError(
                code,
                str(exc),
                retryable=bool(getattr(exc, "retryable", False)),
            ) from exc
        return content if isinstance(content, ToolResult) else ToolResult(content)

    return call


def skill_tool_name(skill_id: UUID, tool_name: str) -> str:
    return f"skill::{skill_id}::{tool_name}"


def _retry_safety(tool: SnapshotTool | None) -> ToolRetrySafety:
    if tool is None or not tool.retry_safety:
        return ToolRetrySafety.NON_RETRYABLE
    try:
        return ToolRetrySafety(tool.retry_safety)
    except ValueError:
        return ToolRetrySafety.NON_RETRYABLE


def policy_for(
    agentic: AgenticToolRegistry,
) -> Callable[[PreparedToolCall], ToolPolicyDecision | Awaitable[ToolPolicyDecision]]:
    return agentic.policy


__all__ = [
    "AgenticToolRegistry",
    "RegisteredTool",
    "ScheduledPlatformTools",
    "SkillToolRunner",
    "TOOL_NOT_ALLOWED",
    "allowlist_key",
    "build_registry",
    "policy_for",
    "skill_tool_name",
]
