"""把冻结快照装配成一次真实 Agentic 执行（Kernel + 全部宿主端口）。

装配顺序就是 design §3.2.4 的步骤：快照 → 模型池/容量 → 工具目录（allowlist + 冻结授权）→
只读记忆 → 事件/checkpoint/挂起端口 → 压缩/整轮外置 → Kernel。

**这里没有第二个循环**：执行只调用 `AgentRunner.run`。宿主差异只体现在端口实现里：
模型来自容量租约、事件写 task_event、checkpoint 写 task_execution_checkpoint、挂起交给
WorkerLoop 落等待状态。
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from muad_agent_core.adjudication import (
    COMMAND_ADJUDICATOR,
    READ_EFFECTIVE_RISK_SQL,
    AdjudicationBackend,
    AdjudicationBackendKind,
    AdjudicationConfigResolver,
    AdjudicationMode,
)
from muad_agent_core.agent import (
    AgentPolicy,
    AgentRunner,
    AgentRunRequest,
    AgentRunResult,
    AgentRunStatus,
    Verifier,
)
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.agent.recovery import (
    CallFacts,
    RecoveryFold,
    fold_events,
    history_messages,
    replay_failure_state,
)
from muad_agent_core.agent.recovery import active_skills as folded_active_skills
from muad_agent_core.agent.termination import FailureState
from muad_agent_core.calendar import CalendarUnavailable, WorkdayCalendar
from muad_agent_core.context.compactor import split_groups
from muad_agent_core.context.plan import RunInput
from muad_agent_core.hooks import HookContext, HookPipeline
from muad_agent_core.model import (
    ModelMessage,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelRole,
    ModelUsage,
)
from muad_agent_core.model.attempt_recovery import AttemptEvent, ModelRecovery, recover_attempts
from muad_agent_core.model.errors import ModelOutcomeUnknown
from muad_agent_core.model.provider import float_param, int_param
from muad_agent_core.prompt import PromptSkill, resolve_zone
from muad_agent_core.sandbox import WorkspaceShellRunner, WorkspaceStore
from muad_agent_core.skill import SkillArtifactResolver, SkillExecutor
from muad_agent_core.tools import ToolExecutionPipeline
from muad_agent_core.tools.result_budget import derive_tool_result_budget
from muad_agent_tools.shared.attachments import (
    ATTACHMENT_NOT_FOUND,
    AttachmentExtractor,
    AttachmentReadTools,
    AttachmentToolError,
    ResolvedAttachment,
    TextCursor,
    resolve_file_attachment,
)
from muad_api import AppError
from muad_common import SharedSettings
from muad_contracts import (
    ModelAttemptFact,
    ModelAttemptRef,
    OperationStatus,
    OperationWatermark,
    TaskAttemptCheck,
    TaskCapacityOwner,
    TaskToolOperationView,
)
from muad_contracts.platform_settings import PlatformSettingsClient
from muad_logging import get_logger
from muad_platform_sdk.egress_audit_store import EgressAuditIdentity
from muad_platform_sdk.host_egress_execution import HostEgressExecution
from sqlalchemy import literal, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ...infrastructure.console_credentials import ConsoleCredentialClient
from ...infrastructure.mcp_artifact_writer import TaskMcpArtifactWriter
from ...infrastructure.mcp_audit import DatabaseMcpAudit
from ...infrastructure.models.task import TaskEvent, TaskExecution, TaskExecutionCheckpoint
from ...infrastructure.task_artifact_client import TaskArtifactClient, TaskArtifactError
from ...infrastructure.task_capacity_client import TaskCapacityClient, TaskCapacityError
from ...infrastructure.task_operation_client import (
    TaskOperationClient,
    TaskOperationError,
)
from ...infrastructure.tool_call_audit import DatabaseToolCallAudit
from ...metrics import CONTEXT_COMPACTION_METRIC, record_document_parse, record_outcome
from ..execution_lease import ExecutionIdentity
from ..platform_settings import resolve_platform_settings
from ..skill_command_adjudication import raise_run_effective_risk
from ..task_events import EntityType, TaskEventType
from ..task_outputs import load_task_outputs
from .artifacts import TaskArtifactRoundWriter
from .async_dispatch import AsyncCallDispatcher, EnsureChild
from .async_results import (
    OperationReader,
    merge_watermark,
    read_operations,
    verify_bindings,
    watermarks_from_payload,
)
from .cancellation import CancellationProbe
from .checkpoints import TaskCheckpointStore, checkpoint_from_state
from .compaction import SummaryGenerator, TaskContextCompactor, compaction_settings
from .errors import AgenticError
from .events import TaskEventSink
from .mcp import (
    McpServerRuntime,
    McpToolBox,
    build_mcp_adjudicator,
    declares_role,
)
from .model import CapacityModelPool, ModelTarget, ProviderFactory
from .output_tools import ListOutputsTool
from .scheduled_turn import ScheduledTurn, base_messages, task_run_input
from .session_context import SessionContextReader
from .snapshot import FrozenAgenticExecution
from .suspension import AgenticSuspension, SuspensionBoundary
from .task_query import DbTaskQuery
from .tools import (
    AgenticToolRegistry,
    ScheduledPlatformTools,
    SkillToolRunner,
    build_registry,
    skill_tool_name,
    task_adjudication_settings,
)
from .turn_result import NO_CHANGE, ResultRecorder, user_visible_text
from .workspace import WorkspaceAccess, WorkspaceShellTool

logger = get_logger("muad_agent_worker.application.agentic.run")

#: 确定性失败码：直接落终态，不消耗重试预算。
TASK_BUDGET_EXCEEDED = "TASK_BUDGET_EXCEEDED"
TASK_NO_PROGRESS = "TASK_NO_PROGRESS"


@dataclass(frozen=True, slots=True)
class AgenticDependencies:
    """一次 Agentic 执行需要的外部事实（装配根注入；这里不构造自建客户端）。"""

    settings: SharedSettings
    sessions: async_sessionmaker[AsyncSession]
    artifact_resolver: SkillArtifactResolver
    skill_executor: SkillExecutor
    #: 执行开始时读一次平台默认语言；None = 直构/测试不追加语言段。
    settings_client: PlatformSettingsClient | None = None
    capacity: TaskCapacityClient | None = None
    credentials: ConsoleCredentialClient | None = None
    operations: TaskOperationClient | None = None
    artifacts: TaskArtifactClient | None = None
    mcp_http: httpx.AsyncClient | None = None
    workspace_store: WorkspaceStore | None = None
    workspace_shell: WorkspaceShellRunner | None = None
    #: 会话目标上下文（`current`/`session:<id>`/`main`）；缺席时只执行 isolated 语义并留痕。
    session_context: SessionContextReader | None = None
    #: `current_time` 的时钟注入点（生产走系统时钟）。
    clock: Callable[[], datetime] | None = None
    #: 模型传输缝（生产留空 = OpenAI 兼容 provider）；契约/单测注入脚本化 provider。
    provider_factory: ProviderFactory | None = None
    #: 中断事件观察者（`ON_INTERRUPT` Hook）：挂起事实的可观测出口，不改变 Kernel 行为。
    on_interrupt: Callable[[dict[str, object]], Awaitable[None]] | None = None


@dataclass(frozen=True, slots=True)
class AgenticOutcome:
    """一次执行的中立结论（挂起边界与 checkpoint 一起交给 WorkerLoop 落库）。"""

    status: AgentRunStatus
    final_text: str
    turns: int
    tool_calls: int
    usage: ModelUsage
    boundary: SuspensionBoundary | None = None
    last_failure: dict[str, str] | None = None
    #: `record_result` 的结构化结论（`no_change/progress/done/blocked/needs_attention`）。
    result_status: str | None = None


def agent_policy(frozen: FrozenAgenticExecution) -> AgentPolicy:
    """只读冻结快照：`PlatformSettings.agent` 的值已在 admission 写入 budget。

    期限取「agent 预算」与「Task 绝对 deadline」的较早值；运行时配置不覆盖冻结值。
    """
    budget = frozen.snapshot.budget
    defaults = AgentPolicy()
    remaining_ms = max(1, int((frozen.deadline_at - datetime.now(UTC)).total_seconds() * 1000))
    budget_ms = budget.deadline_ms or remaining_ms
    return AgentPolicy(
        max_turns=budget.max_steps or defaults.max_turns,
        max_tool_calls=budget.max_tool_calls or defaults.max_tool_calls,
        deadline_ms=min(remaining_ms, budget_ms),
        max_model_retries=budget.max_model_retries or defaults.max_model_retries,
        max_identical_failures=budget.max_identical_failures or defaults.max_identical_failures,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def prompt_skills(frozen: FrozenAgenticExecution) -> tuple[PromptSkill, ...]:
    skills: list[PromptSkill] = []
    for entry in frozen.snapshot.skills:
        frontmatter = entry.frontmatter
        name = frontmatter.get("name")
        description = frontmatter.get("description")
        label = frontmatter.get("platform_label")
        skills.append(
            PromptSkill(
                key=entry.key,
                name=name if isinstance(name, str) and name else str(entry.skill_id),
                description=description if isinstance(description, str) else "",
                platform_label=label if isinstance(label, str) and label else None,
            )
        )
    return tuple(skills)


def build_verifier(contract: Mapping[str, Any]) -> Verifier | None:
    """输出契约：只认"最终答案必须是符合冻结 JSON schema 的 JSON"这一条明确规则。"""
    schema = contract.get("json_schema")
    if not isinstance(schema, Mapping):
        return None

    async def verify(candidate: str) -> tuple[bool, str]:
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError):
            return False, "最终答案不是合法 JSON"
        import jsonschema

        try:
            jsonschema.validate(instance=parsed, schema=dict(schema))
        except jsonschema.ValidationError as exc:
            return False, f"不符合输出契约：{exc.message}"
        return True, ""

    return verify


def _attachment_tools(deps: AgenticDependencies, frozen: FrozenAgenticExecution) -> AttachmentReadTools:
    from muad_artifact_store import NfsArtifactStore

    store = NfsArtifactStore(deps.settings.artifact_root)

    async def resolve(
        artifact_id: str, offset: int, limit: int, cursor: TextCursor | None
    ) -> ResolvedAttachment:
        assert deps.artifacts is not None
        try:
            ref = await deps.artifacts.read(
                tenant_id=frozen.tenant_id,
                execution_id=frozen.execution_id,
                artifact_id=artifact_id,
            )
        except TaskArtifactError as exc:
            raise AttachmentToolError(
                ATTACHMENT_NOT_FOUND, "附件不存在或不可访问"
            ) from exc
        return await resolve_file_attachment(
            artifact_id=artifact_id, media_type=ref.media_type, filename=ref.filename or "",
            kind=ref.kind, size=ref.size, resolve_path=lambda: store.resolve(ref.storage_key),
            offset=offset, limit=limit, cursor=cursor,
        )

    return AttachmentReadTools(
        resolve, extractor=AttachmentExtractor(observer=record_document_parse)
    )


async def _mcp_servers(
    frozen: FrozenAgenticExecution,
    deps: AgenticDependencies,
    target: ModelTarget,
    *,
    include: set[UUID],
) -> dict[UUID, McpServerRuntime]:
    """冻结 server 的定义 + 按 API-09 解析的认证值（每次执行解析一次，不缓存）。

    `include` 把"不在工具 allowlist、但执行期仍需认证的 server"（如命令审核官）一并解析，
    否则审核官 server 未进池、`McpToolBox.call` 无法调用它。
    """
    allowlisted = {
        key.split(":", 2)[1] for key in frozen.allowlist if key.startswith("MCP:")
    }
    # 只为 allowlist 或显式 include 里真的出现的 server 解析认证值。
    servers = {
        server.server_id: server
        for server in frozen.snapshot.mcp
        if server.key in allowlisted or server.server_id in include
    }
    if not servers or deps.credentials is None:
        return {}
    member = target.members[0]
    resolved = await deps.credentials.resolve(
        tenant_id=frozen.tenant_id,
        actor_user_id=frozen.actor_user_id,
        execution_id=frozen.execution_id,
        model_id=target.model_id,
        deployment_id=member.deployment_id,
        credential_id=member.credential_id,
        expected_revision=member.revision,
        mcp_server_ids=tuple(servers),
    )
    return {
        server_id: McpServerRuntime(server=server, auth_secret=resolved.mcp_secrets.get(server_id))
        for server_id, server in servers.items()
    }


@dataclass(frozen=True, slots=True)
class _PlatformDefaults:
    reply_locale: str | None
    workday_calendar: WorkdayCalendar


async def _platform_defaults(
    deps: AgenticDependencies, tenant_id: str
) -> _PlatformDefaults:
    """Read locale/calendar once at execution start; degrade without blocking."""
    fallback = _PlatformDefaults(reply_locale=None, workday_calendar=WorkdayCalendar("CN"))
    if deps.settings_client is None:
        return fallback
    try:
        snapshot = await deps.settings_client.fetch_snapshot(tenant_id=tenant_id)
        settings = resolve_platform_settings(
            snapshot,
            batch_platform_limit=deps.settings.batch_platform_limit,
        )
        try:
            calendar = WorkdayCalendar(settings.locale.workday_calendar)
        except CalendarUnavailable as exc:
            logger.warning(
                "agentic_workday_calendar_invalid tenant=%s region=%s error=%s",
                tenant_id,
                settings.locale.workday_calendar,
                exc,
            )
            return _PlatformDefaults(
                reply_locale=settings.locale.default_locale,
                workday_calendar=fallback.workday_calendar,
            )
        return _PlatformDefaults(
            reply_locale=settings.locale.default_locale,
            workday_calendar=calendar,
        )
    except AppError as exc:
        logger.warning(
            "agentic_platform_defaults_unavailable tenant=%s code=%s",
            tenant_id,
            exc.code,
        )
        return fallback


async def _effective_risk_bridge(
    deps: AgenticDependencies, frozen: FrozenAgenticExecution
) -> tuple[str | None, Callable[[str], Awaitable[str]] | None]:
    """F12：AGENTIC 父 Run 的 `effective_risk` 抬升**持久化 + 续跑读回**。

    - 无 `source_run_id`（非 Run 触发）或无可写会话时不做持久化，仅内存前向窗口
      （`persist=None`），与 SKILL 路径的降级口径一致；
    - 有 Run 时：`resumed` 从 `run_record` 读回上次已抬升的权威值（Human 恢复后不降级）；
      `persist` 写回 `run_record.effective_risk`（与 `_run_skill`/runtime 共用同一 SQL）。
    """
    run_id = getattr(frozen.task, "source_run_id", None)
    session_factory = deps.sessions
    if run_id is None or session_factory is None:
        return None, None
    tenant_id = frozen.tenant_id

    async def _read() -> str | None:
        # F12：读回失败（DB 抖动/Run 缺失）不能中断执行——降级为 None（退回快照继承值）+ warning。
        try:
            async with session_factory() as session:
                value = await session.scalar(
                    text(READ_EFFECTIVE_RISK_SQL),
                    {"run_id": run_id, "tenant_id": tenant_id},
                )
        except Exception:  # noqa: BLE001 - 降级不中断；失败可见（warning 日志）
            logger.warning(
                "adjudication: read effective_risk failed for run %s; degrade to snapshot", run_id,
                exc_info=True,
            )
            return None
        return str(value) if value is not None else None

    async def _persist(skill_risk: str) -> str:
        async with session_factory() as session:
            value = await raise_run_effective_risk(
                session, run_id, skill_risk, tenant_id=tenant_id
            )
            await session.commit()
        return value

    return await _read(), _persist


@dataclass(frozen=True, slots=True)
class _AgenticTurn:
    """一次执行共用冻结目标、平台默认值、挂起端口和结果记录，恢复时重新装配。"""

    deps: AgenticDependencies
    frozen: FrozenAgenticExecution
    target: ModelTarget
    scheduled: ScheduledTurn | None
    defaults: _PlatformDefaults
    suspension: AgenticSuspension
    recorder: ResultRecorder = field(default_factory=ResultRecorder)

    def _platform_tools(self) -> ScheduledPlatformTools | None:
        if self.scheduled is None:
            return None
        task = self.frozen.task
        return ScheduledPlatformTools(
            zone=resolve_zone(self.scheduled.timezone),
            result_recorder=self.recorder,
            clock=self.deps.clock or _utc_now,
            workday_calendar=self.defaults.workday_calendar,
            task_query=DbTaskQuery(
                self.deps.sessions, tenant_id=task.tenant_id,
                actor_user_id=task.actor_user_id, agent_id=task.agent_id,
            ),
        )

    async def _mcp_tools(self) -> tuple[McpToolBox | None, AdjudicationBackend | None]:
        frozen, deps = self.frozen, self.deps
        settings = task_adjudication_settings(frozen) or AdjudicationConfigResolver.resolve()
        adjudicators = []
        if settings.mode is not AdjudicationMode.OFF and settings.backend is AdjudicationBackendKind.MCP:
            adjudicators = [
                server for server in frozen.snapshot.mcp if declares_role(server, COMMAND_ADJUDICATOR)
            ]
        servers = await _mcp_servers(
            frozen, deps, self.target, include={server.server_id for server in adjudicators},
        )
        if not servers or deps.mcp_http is None:
            return None, None
        audit = EgressAuditIdentity(frozen.tenant_id, frozen.actor_user_id, None, frozen.execution_id)
        writer = None
        if deps.artifacts is not None:
            writer = TaskMcpArtifactWriter(
                deps.artifacts, tenant_id=frozen.tenant_id, execution_id=frozen.execution_id,
            )
        box = McpToolBox(
            servers, deps.mcp_http, audit=DatabaseMcpAudit(deps.sessions, audit), artifact_writer=writer,
        )
        if not adjudicators:
            return box, None
        secrets = {sid: runtime.auth_secret for sid, runtime in servers.items()}
        return box, build_mcp_adjudicator(adjudicators, secrets, box)

    async def tools(
        self, skill_runner_factory: Callable[[AgenticSuspension], SkillToolRunner] | None,
        workspace_egress: HostEgressExecution | None,
    ) -> AgenticToolRegistry:
        frozen, deps = self.frozen, self.deps
        platform = self._platform_tools()
        box, adjudicator = await self._mcp_tools()
        # 工具和内核共用挂起端口，防止异步提交后又跑一轮模型。
        skills = skill_runner_factory(self.suspension) if skill_runner_factory is not None else None
        attachments = _attachment_tools(deps, frozen) if deps.artifacts is not None else None
        outputs = ListOutputsTool(deps.sessions, frozen.task)
        workspace = None
        if deps.workspace_shell is not None:
            workspace = WorkspaceShellTool(
                runner=deps.workspace_shell,
                access=WorkspaceAccess(deps.settings, deps.sessions, workspace_egress),
                artifacts=deps.artifacts, task=frozen.task, locale=self.defaults.reply_locale,
            )
        risk, persist = await _effective_risk_bridge(deps, frozen)
        return build_registry(
            frozen, mcp=box, skills=skills, platform=platform, attachments=attachments,
            human=None if frozen.scheduled else self.suspension,  # 定时任务无人回答，不注册提问工具。
            mcp_adjudicator=adjudicator, resumed_effective_risk=risk, persist_effective_risk=persist,
            audit_writer=DatabaseToolCallAudit(
                deps.sessions, tenant_id=frozen.tenant_id, task_id=frozen.execution_id,
            ),
            outputs=outputs, workspace=workspace,
        )

    async def runner(
        self, tools: AgenticToolRegistry, pool: CapacityModelPool,
        summary: ModelTarget | None, checkpoints: TaskCheckpointStore,
    ) -> AgentRunner:
        hooks = HookPipeline()
        _observe_interrupts(hooks, self.deps)
        provider = _BudgetedProvider(await pool.provider(self.target), self.frozen.snapshot.budget.max_tokens)
        compactor, writer = _compaction_ports(self.frozen, self.deps, pool, summary)
        return AgentRunner(
            provider=provider, registry=tools.registry, hooks=hooks,
            tool_pipeline=ToolExecutionPipeline(registry=tools.registry, policy=tools.policy),
            tool_round_results=writer, context_compactor=compactor,
            runtime_events=checkpoints, tool_suspension=self.suspension,
            answer_verifier=build_verifier(self.frozen.output_contract), verification_max_attempts=1,
        )

    def request(self, resume: ResumeState | None) -> AgentRunRequest:
        frozen, scheduled, target = self.frozen, self.scheduled, self.target
        messages = base_messages(frozen, scheduled)
        if resume is not None:
            messages += resume.messages
        run_input = task_run_input(frozen, scheduled)
        material_end, head_end = _worker_history_meta(messages, run_input)
        return AgentRunRequest(
            model_id=target.model_name, instructions=frozen.instructions,
            messages=messages, run_input=run_input,
            material_scan_end_seq=material_end, head_end_seq=head_end,
            skills=prompt_skills(frozen), active_skills=resume.active_skills if resume is not None else (),
            policy=agent_policy(frozen), reply_locale=self.defaults.reply_locale,
            reply_timezone=scheduled.timezone if scheduled is not None else None,
            memory_language=frozen.memory_language,
            temperature=float_param(target.params, "temperature"),
            max_tokens=int_param(target.params, "max_tokens"),
            params=dict(target.params), deadline_at=frozen.deadline_at,
        )

    async def outcome(self, result: AgentRunResult, denied: Sequence[str]) -> AgenticOutcome:
        status = self.recorder.status
        if denied:
            # 审核拒绝时保留已生成的正文与拒绝摘要，不能让后续文字把任务改判为成功。
            raise AgenticError(
                "COMMAND_BLOCKED", "adjudication denied tool call(s): " + ", ".join(denied[:5]),
                retryable=False, result=_denied_partial_result(result, denied, result_status=status),
            )
        text = result.final_text
        if result.status is AgentRunStatus.COMPLETED:
            text = user_visible_text(text, status=status)
            if not text.strip() and status != NO_CHANGE:
                # 仅产出文件也是成功，终态只投递附件。
                if not await _has_output_artifacts(self.deps, self.frozen.task):
                    raise AgenticError("AGENTIC_EMPTY_RESULT", "agentic execution produced no answer")
                text = ""
            if status is None and self.scheduled is not None:
                status = "done"
        return AgenticOutcome(
            status=result.status, final_text=text, turns=result.turns, tool_calls=result.tool_calls,
            usage=result.usage, boundary=self.suspension.take(), last_failure=result.last_failure,
            result_status=status if result.status is AgentRunStatus.COMPLETED else None,
        )


async def execute_agentic(
    deps: AgenticDependencies,
    frozen: FrozenAgenticExecution,
    *,
    scheduled: ScheduledTurn | None,
    identity: ExecutionIdentity,
    workspace_egress: HostEgressExecution | None = None,
    skill_runner_factory: Callable[[AgenticSuspension], SkillToolRunner] | None = None,
    resume: ResumeState | None = None,
) -> AgenticOutcome:
    """跑一次执行：装配 → Kernel.run → 交回中立结论（挂起边界或最终文本）。"""
    if deps.capacity is None or deps.credentials is None:
        raise AgenticError("MODEL_UNAVAILABLE", "agentic model pool is not configured")
    target = ModelTarget.from_snapshot(frozen.snapshot.model)
    if deps.mcp_http is None:
        raise AgenticError("MODEL_UNAVAILABLE", "agentic model transport is not configured")
    pool = CapacityModelPool(
        capacity=deps.capacity, credentials=deps.credentials, tenant_id=frozen.tenant_id,
        actor_user_id=frozen.actor_user_id, execution_id=frozen.execution_id,
        deadline_at=frozen.deadline_at, http_client=deps.mcp_http, provider_factory=deps.provider_factory,
    )
    summary = ModelTarget.summary_from_snapshot(frozen.snapshot.model)
    events = TaskEventSink(
        deps.sessions, identity=identity, model=target, deadline_at=frozen.deadline_at, summary=summary,
    )
    checkpoints = TaskCheckpointStore(deps.sessions, identity, events=events)
    turn = _AgenticTurn(
        deps, frozen, target, scheduled, defaults=await _platform_defaults(deps, frozen.tenant_id),
        suspension=AgenticSuspension(execution_id=frozen.execution_id),
    )
    tools = await turn.tools(skill_runner_factory, workspace_egress)
    runner = await turn.runner(tools, pool, summary, checkpoints)
    request = turn.request(resume)
    async with CancellationProbe(deps.sessions, identity=identity) as probe:
        try:
            result = await _run_kernel(runner, request, events, probe, resume.checkpoint if resume else None)
        except BaseException:
            try:
                await events.flush()
            except Exception as exc:  # noqa: BLE001 —— 保留原异常并留痕未提交事件失败
                logger.warning(
                    "task_event_flush_failed_after_kernel_error", extra={"error_type": type(exc).__name__},
                )
            raise
        await events.flush()
    return await turn.outcome(result, tools.denied)


def _denied_partial_result(
    result: AgentRunResult, denied: Sequence[str], *, result_status: str | None
) -> dict[str, object]:
    """审核拒绝前的部分结果：报告正文与拒绝摘要随失败一起落库，不整单丢弃。

    拒绝是任务级失败，但已生成的正文仍有交付价值：终态 `result_json` 保留它，
    任务中心/投递正文都能看到"做到哪一步、为什么停"。
    """
    text = user_visible_text(result.final_text, status=result_status)
    if not text.strip():
        text = "部分工具调用因审核被拒绝，执行已中止，未生成完整报告。"
    return {
        "text": text,
        "denied": list(denied),
        "turns": result.turns,
        "tool_calls": result.tool_calls,
        "usage": {
            "input_tokens": result.usage.input_tokens,
            "output_tokens": result.usage.output_tokens,
        },
        "partial": True,
    }


async def _has_output_artifacts(deps: AgenticDependencies, task: TaskExecution) -> bool:
    """文件-only 成功：本执行或直接子任务已登记 OUTPUT。"""
    try:
        async with deps.sessions() as session:
            outputs = await load_task_outputs(
                session,
                tenant_id=task.tenant_id,
                task_id=task.id,
                limit=1,
                include_children=True,
            )
    except Exception as exc:  # noqa: BLE001 - 查询失败必须显式失败，不能当空结果或成功
        logger.warning(
            "agentic_output_lookup_failed task=%s error=%s",
            task.id,
            type(exc).__name__,
        )
        raise AgenticError(
            "OUTPUT_LOOKUP_FAILED", "failed to load task outputs"
        ) from exc
    return bool(outputs)


def _observe_interrupts(hooks: HookPipeline, deps: AgenticDependencies) -> None:
    observer = deps.on_interrupt
    if observer is None:
        return

    async def record(context: HookContext) -> None:
        await observer(dict(context.payload))

    hooks.register("on_interrupt", record)


async def _run_kernel(
    runner: AgentRunner,
    request: AgentRunRequest,
    events: TaskEventSink,
    probe: CancellationProbe,
    checkpoint: RunnerCheckpoint | None,
) -> AgentRunResult:
    return await runner.run(
        request,
        is_cancelled=probe.is_cancelled,
        cancel_event=probe.cancel_event,
        on_model_started=events.on_model_started,
        on_model_completed=events.on_model_completed,
        on_assistant_turn=events.on_assistant_turn,
        on_tool_prepared=events.on_tool_prepared,
        on_tool_completed=events.on_tool_completed,
        checkpoint=checkpoint,
    )


def _worker_history_meta(
    messages: Sequence[ModelMessage], run_input: RunInput
) -> tuple[int, int | None]:
    """Worker has no durable summary coverage: all older is material; keep first task goal."""
    groups = split_groups(messages)
    material_end = max((message.source_event_seq or 0 for message in messages), default=0)
    head_end = None
    for index, group in enumerate(groups):
        if not any(message.role.value == "user" for message in group):
            continue
        if any(message.message_id == run_input.message_id for message in group):
            break
        end = max(message.source_event_seq or 0 for message in group)
        if index + 1 < len(groups):
            end = max(
                end,
                max(message.source_event_seq or 0 for message in groups[index + 1]),
            )
        head_end = end or None
        break
    return material_end, head_end


def _compaction_ports(
    frozen: FrozenAgenticExecution, deps: AgenticDependencies, pool: CapacityModelPool,
    summary_target: ModelTarget | None,
) -> tuple[TaskContextCompactor, TaskArtifactRoundWriter | None]:
    settings = compaction_settings(frozen.snapshot.policy)
    writer = None
    if deps.artifacts is not None:
        writer = TaskArtifactRoundWriter(
            deps.artifacts, derive_tool_result_budget(settings),
            tenant_id=frozen.tenant_id, execution_id=frozen.execution_id,
        )
    summary: SummaryGenerator | None = None
    if settings.summary.enabled:
        if summary_target is not None:
            summary = SummaryGenerator(
                _LazyProvider(pool, summary_target),
                model_name=summary_target.model_name,
                max_tokens=int_param(summary_target.params, "max_tokens"),
            )
        elif frozen.snapshot.model.summary_model is not None:
            logger.warning(
                "agentic_summary_target_unavailable",
                extra={"execution_id": str(frozen.execution_id)},
            )
            record_outcome(CONTEXT_COMPACTION_METRIC, "SKIPPED", {"layer": "summary"})
    compactor = TaskContextCompactor(
        settings, tenant_id=frozen.tenant_id, execution_id=frozen.execution_id,
        summary=summary, artifacts=deps.artifacts,
    )
    return compactor, writer


class _LazyProvider:
    """摘要 provider 延迟到第一次调用再建（没有摘要需求就不解析凭据/预占容量）。"""

    def __init__(self, pool: CapacityModelPool, target: ModelTarget) -> None:
        self._pool, self._target = pool, target
        self._inner: ModelProvider | None = None

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if self._inner is None:
            self._inner = await self._pool.provider(self._target)
        return await self._inner.complete(request)


class _BudgetedProvider:
    """冻结 `max_tokens` 的执行级硬预算：累计超限即停，不发起下一回合。"""

    def __init__(self, inner: ModelProvider, limit: int | None) -> None:
        self._inner = inner
        self._limit = limit if limit and limit > 0 else None
        self._used = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        response = await self._inner.complete(request)
        self._used += (response.input_tokens or 0) + (response.output_tokens or 0)
        if self._limit is not None and self._used > self._limit:
            raise AgenticError(
                TASK_BUDGET_EXCEEDED,
                f"token budget exhausted: {self._used}/{self._limit}",
                retryable=False,
            )
        return response


@dataclass(frozen=True, slots=True)
class ResumeState:
    """恢复同一个执行：宿主落库的 checkpoint、事件历史和未终态调用。基础消息统一在执行时装配。"""

    checkpoint: RunnerCheckpoint
    messages: tuple[ModelMessage, ...]
    pending: tuple[OperationWatermark, ...] = ()
    active_skills: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FoldedHistory:
    """事件重建出来的历史、声明与恢复所需的预算/止损事实。"""

    messages: tuple[ModelMessage, ...]
    facts: RecoveryFold
    active_skills: tuple[str, ...] = ()
    consumed_event_seq: int = 0
    model_events: tuple[AttemptEvent, ...] = ()


async def _check_attempts(
    frozen: FrozenAgenticExecution, capacity: TaskCapacityClient | None,
    events: tuple[AttemptEvent, ...], checkpoint: RunnerCheckpoint,
) -> ModelRecovery:
    async def verify(refs: tuple[ModelAttemptRef, ...]) -> dict[UUID, ModelAttemptFact]:
        if capacity is None:
            raise ModelOutcomeUnknown()
        try:
            return await capacity.verify(
                tenant_id=frozen.tenant_id, actor_user_id=frozen.actor_user_id,
                request=TaskAttemptCheck(
                    owner=TaskCapacityOwner(task_execution_id=frozen.execution_id), attempts=refs,
                ),
            )
        except TaskCapacityError as exc:
            raise ModelOutcomeUnknown() from exc

    result = await recover_attempts(events, verify, checkpoint=checkpoint.call_attempt_id)
    if result.skip_summary:
        logger.warning("task_summary_outcome_unknown", extra={"execution_id": str(frozen.execution_id)})
        record_outcome(CONTEXT_COMPACTION_METRIC, "FAILED", {"layer": "summary"})
    return result


async def load_resume_state(
    sessions: async_sessionmaker[AsyncSession],
    frozen: FrozenAgenticExecution,
    *,
    operations: OperationReader | None,
    capacity: TaskCapacityClient | None = None,
    ensure_child: EnsureChild | None = None,
) -> ResumeState | None:
    """从事件历史恢复。检查点提供预算和等待集合，补扫可能已在执行行推进各自水位。"""
    task = frozen.task
    async_tools = _async_skill_tools(frozen)
    checkpoint, folded = await _history_from_events(sessions, task, async_tools=async_tools)
    if checkpoint is None and not folded.messages and not folded.model_events:
        return None
    checkpoint = checkpoint or RunnerCheckpoint()
    recovery = await _check_attempts(frozen, capacity, folded.model_events, checkpoint)
    pending = checkpoint.pending_tool_calls
    messages = folded.messages
    handoffs: set[str] = set()
    if operations is not None and (folded.facts.calls or pending):
        views = await _read_resume_operations(operations, task, pending)
        if views is not None:
            messages, pending, handoffs = await _resolve_calls(
                task, folded, pending, views, async_tools,
                AsyncCallDispatcher(operations, ensure_child=ensure_child),
            )
    failure = checkpoint.failure_state
    if folded.consumed_event_seq:
        state = replay_failure_state(
            folded.facts, max_identical_failures=agent_policy(frozen).max_identical_failures,
            verified_handoffs=handoffs,
        )
        failure = None if state == FailureState() else state.as_payload()
    return ResumeState(
        checkpoint=replace(
            checkpoint, pending_tool_calls=pending, model_retry=recovery.retry,
            skip_summary=recovery.skip_summary, failure_state=failure,
            turns=max(checkpoint.turns, len(folded.facts.turns)),
            tool_calls=max(checkpoint.tool_calls, folded.facts.attempts),
            consumed_event_seq=max(checkpoint.consumed_event_seq, folded.consumed_event_seq),
            used_call_ids=frozenset(call.declaration.call_id for call in folded.facts.calls),
        ),
        messages=messages, pending=pending, active_skills=folded.active_skills,
    )


async def _read_resume_operations(
    operations: OperationReader, task: TaskExecution, pending: Sequence[OperationWatermark],
) -> dict[str, TaskToolOperationView] | None:
    try:
        return await read_operations(
            operations, tenant_id=task.tenant_id,
            actor_user_id=task.actor_user_id, execution_id=task.id,
        )
    except TaskOperationError as exc:
        if not pending:
            raise AgenticError(
                "TOOL_OPERATION_UNAVAILABLE", f"operation read failed: {exc.code}", retryable=True,
            ) from exc
        logger.warning(
            "agentic_resume_operation_read_failed",
            extra={"execution_id": str(task.id), "code": exc.code},
        )
        return None


def _bound_skill(
    call: CallFacts, name: str | None, async_tools: Mapping[str, tuple[str, str]],
) -> bool:
    """Only the frozen Skill and prepared identity can release an unresolved write."""
    prepared = call.prepared
    if not name or name not in async_tools or not prepared or prepared.source != "SKILL":
        return False
    if not prepared.args_hash or prepared.tool_name != call.declaration.tool_name:
        return False
    if prepared.tool_name != "execute":
        return name == prepared.tool_name
    key, tool = async_tools[name]
    return (prepared.skill_key or "").strip() == key and prepared.skill_tool in (None, "", tool)


async def _resolve_calls(
    task: TaskExecution, folded: FoldedHistory, pending: Sequence[OperationWatermark],
    views: Mapping[str, TaskToolOperationView], async_tools: Mapping[str, tuple[str, str]],
    dispatcher: AsyncCallDispatcher,
) -> tuple[tuple[ModelMessage, ...], tuple[OperationWatermark, ...], set[str]]:
    declared = {c.declaration.call_id: c for c in folded.facts.calls}
    if len(declared) != len(folded.facts.calls):
        counts = Counter(c.declaration.call_id for c in folded.facts.calls)
        duplicates = {key for key, n in counts.items() if n > 1}
        if duplicates.intersection(views):
            raise AgenticError("TOOL_OPERATION_INPUT_MISMATCH", "ambiguous declaration", retryable=False)
    verify_bindings(pending, views)
    waiting = {mark.call_id: mark for mark in pending}
    for mark in watermarks_from_payload(task.wait_payload_json):
        previous = waiting.get(mark.call_id)
        if previous is not None:
            waiting[mark.call_id] = merge_watermark(previous, mark)
    replacements: dict[str, str] = {}
    handoffs: set[str] = set()
    for call_id, view in views.items():
        call = declared.get(call_id)
        if call is None:
            continue
        bound = _bound_skill(call, view.tool_name, async_tools)
        if call.prepared and view.tool_name and not bound:
            raise AgenticError("TOOL_OPERATION_INPUT_MISMATCH", "operation tool changed", retryable=False)
        state = await dispatcher.ensure(
            view, tenant_id=task.tenant_id, actor_user_id=task.actor_user_id, execution_id=task.id,
            call_id=call_id, previous=waiting.get(call_id),
            prepared_hash=call.prepared.args_hash if call.prepared else None,
            tool_name=view.tool_name if bound else None,
        )
        if state.content is None:
            waiting[call_id] = state.mark
        else:
            waiting.pop(call_id, None)
            replacements[call_id] = state.content
            if (
                bound and state.mark.consumed_event_id is not None
                and state.mark.status is not OperationStatus.CANCELLED
            ):
                handoffs.add(call_id)
    # fold 已为每条声明保留唯一工具消息。仅在原位置替换，孤立回执不追加到历史中。
    messages = tuple(
        replace(message, content=replacements[message.tool_call_id])
        if message.role is ModelRole.TOOL and message.tool_call_id in replacements else message
        for message in folded.messages
    )
    return messages, tuple(waiting[key] for key in sorted(waiting)), handoffs


def _async_skill_tools(frozen: FrozenAgenticExecution) -> dict[str, tuple[str, str]]:
    """冻结快照里所有 ASYNC Skill 的注册工具名：崩后重建只对它们按调用身份重提交。"""
    skills = {entry.skill_id: entry for entry in frozen.snapshot.skills}
    names: dict[str, tuple[str, str]] = {}
    for tool in frozen.snapshot.tools:
        skill = skills.get(tool.skill_id) if tool.skill_id is not None else None
        if (
            tool.source == "SKILL"
            and tool.skill_id is not None
            and skill is not None
            and skill.execution_mode == "ASYNC"
        ):
            names[skill_tool_name(tool.skill_id, tool.tool_name)] = (skill.key, tool.tool_name)
    return names


async def _history_from_events(
    sessions: async_sessionmaker[AsyncSession],
    task: TaskExecution,
    *,
    async_tools: Collection[str] = (),
) -> tuple[RunnerCheckpoint | None, FoldedHistory]:
    """用同一条语句读取回合事实与最新检查点，避免两次读取跨越提交。"""
    events = select(TaskEvent.event_type, TaskEvent.payload_json, TaskEvent.seq).where(
        TaskEvent.tenant_id == task.tenant_id,
        TaskEvent.entity_type == EntityType.EXECUTION.value,
        TaskEvent.entity_id == task.id,
        TaskEvent.event_type.in_((
            TaskEventType.ASSISTANT_TURN.value, TaskEventType.TOOL_CALL.value, TaskEventType.MODEL_CALL.value,
        )),
        TaskEvent.is_deleted.is_(False),
    )
    # 事件序号和类型均非空。检查点独占末行，避免每条事件重复携带整份检查点。
    latest = (
        select(literal(None), TaskExecutionCheckpoint.state_json, literal(None))
        .where(
            TaskExecutionCheckpoint.tenant_id == task.tenant_id,
            TaskExecutionCheckpoint.execution_id == task.id,
        )
        .order_by(TaskExecutionCheckpoint.checkpoint_no.desc()).limit(1)
    )
    async with sessions() as session:
        rows = list((await session.execute(events.union_all(latest).order_by("seq"))).tuples())
    checkpoint = checkpoint_from_state(rows.pop()[1]) if rows and rows[-1][0] is None else None
    return checkpoint, _fold_events(rows, async_tools=async_tools)


def _fold_events(
    rows: Sequence[tuple[str, Mapping[str, object], int]],
    *,
    async_tools: Collection[str] = (),
) -> FoldedHistory:
    """事件 → 合法历史：保留**所有** assistant 声明，每个声明都有显式结果。"""
    fold = fold_events([{"event_type": kind, "payload": payload or {}} for kind, payload, _ in rows])
    messages = history_messages(fold, async_tools=async_tools)
    return FoldedHistory(
        messages,
        fold,
        model_events=tuple(
            (kind, payload or {}) for kind, payload, _ in rows
            if kind in (TaskEventType.MODEL_CALL.value, TaskEventType.ASSISTANT_TURN.value)
        ),
        active_skills=folded_active_skills(fold),
        consumed_event_seq=rows[-1][2] if rows else 0,
    )


__all__ = [
    "AgenticDependencies",
    "AgenticOutcome",
    "ResumeState",
    "TASK_BUDGET_EXCEEDED",
    "TASK_NO_PROGRESS",
    "agent_policy",
    "base_messages",
    "build_verifier",
    "execute_agentic",
    "load_resume_state",
    "prompt_skills",
]
