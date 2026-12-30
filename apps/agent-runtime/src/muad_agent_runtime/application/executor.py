from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import random
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, TypedDict, Unpack, cast

import httpx
from muad_agent_core.adjudication import AdjudicationMode
from muad_agent_core.adjudication.audit import adjudication_columns, merge_adjudication_diagnostic
from muad_agent_core.adjudication.domain_resolver import (
    DomainDecision,
    RiskDomainResolver,
    RunContext,
)
from muad_agent_core.agent import (
    AgentPolicy,
    AgentRunner,
    AgentRunRequest,
    RunnerCancelled,
    RunnerEmptyReply,
    ToolSuspensionPort,
)
from muad_agent_core.agent.continuation import ExecutionEventPort, RunnerCheckpoint
from muad_agent_core.agent.runner import AgentRunResult, AgentRunStatus
from muad_agent_core.calendar import WorkdayCalendar
from muad_agent_core.context.plan import MessageOrigin, RunInput
from muad_agent_core.failures import SKILL_NOT_EFFECTIVE, skill_not_effective_message
from muad_agent_core.hooks import HookPipeline
from muad_agent_core.messages import agent_message
from muad_agent_core.model import (
    DeltaCallback,
    ModelBudget,
    ModelContent,
    ModelMessage,
    ModelProvider,
    ModelRequest,
    ModelRequestError,
    ModelResponse,
    ModelRole,
    ModelToolCall,
    ModelUnavailableError,
    OpenAICompatibleProvider,
    StreamingModelProvider,
    text_of,
)
from muad_agent_core.model.attempts import ModelAttempt, rejection_proof
from muad_agent_core.model.errors import ModelOutcomeUnknown, ProviderRateLimited
from muad_agent_core.model.image_preprocessor import ImageError
from muad_agent_core.model.model_images import (
    ImageProvider,
    input_tokens_for_reservation,
    prepared_images,
)
from muad_agent_core.model.provider import ModelUsage, float_param, int_param
from muad_agent_core.prompt import PromptSkill, prompt_skill
from muad_agent_core.prompt.builder import SkillCatalog
from muad_agent_core.prompt.unattended import resolve_zone
from muad_agent_core.sandbox import WorkspaceShellRunner, WorkspaceStore, workspace_layout_from_settings
from muad_agent_core.skill import DraftShellRunner
from muad_agent_core.tools import (
    DEFAULT_PARALLEL_LIMIT,
    ArtifactRef,
    ArtifactRole,
    AssistantTurn,
    ExecutionOutcome,
    PreparedCall,
    ToolCall,
    ToolCapability,
    ToolCompleted,
    ToolDefinition,
    ToolPolicy,
    ToolRegistry,
    ToolResult,
)
from muad_agent_core.tools.outcome import strip_nul
from muad_agent_core.tools.pipeline import (
    PreparedToolCall,
    ToolExecutionAudit,
    ToolExecutionPipeline,
    ToolPolicyDecision,
)
from muad_agent_core.tools.registry import ToolHandler
from muad_agent_core.tools.result import completed_event
from muad_agent_core.tools.result_budget import (
    RoundCandidate,
    ToolResultBudget,
    derive_tool_result_budget,
    preview_head_tail,
    select_round_persists,
)
from muad_agent_tools.runtime.exports import (
    register_execution_export_tool,
    register_skill_package_export_tool,
)
from muad_agent_tools.runtime.questions import ask_user_definition
from muad_agent_tools.runtime.tasks import (
    CONFIRM_SCHEDULE_DRAFT_TOOL,
    DRAFT_SCHEDULE_TOOL,
    DRAFT_SCHEDULE_UPDATE_TOOL,
    PROMOTE_RUN_TOOL,
    REJECT_SCHEDULE_DRAFT_TOOL,
)
from muad_agent_tools.runtime.usage_export import UsageExportTool, register_usage_export_tool
from muad_agent_tools.shared.execute import SESSION_MANAGER_LIST_COMMAND
from muad_agent_tools.shared.time_tools import TimeToolSet
from muad_api import AppError
from muad_api.context import current_locale, current_trace_id
from muad_api.error_codes import ErrorCode
from muad_artifact_store import SkillArtifactCache
from muad_common import SharedSettings, process_settings
from muad_contracts import (
    OUTBOUND_CHANNELS,
    CapacityReason,
    DeliveryRouteInput,
    PreparedCallEvent,
    ResolveCredentialsRequest,
    ResolvedAgent,
    ResolvedMcpServer,
    ResolvedModel,
    ResolvedSkill,
    RuntimeExecutionRef,
)
from muad_contracts.egress_budget import EffectiveEgressBudget
from muad_contracts.memory import MemoryResumeRef
from muad_contracts.model_pool import (
    ModelCallOwner,
    ModelCallSettlement,
    ModelTokenUsage,
    RemoteCompletionProof,
    RunCallOwner,
    SelectedModelCredential,
)
from muad_contracts.platform_settings import (
    ArtifactSettings,
    CompactionSettings,
    LocaleSettings,
    MemoryPolicySettings,
    PlatformSettingsClient,
    TaskSettings,
)
from muad_logging import get_logger
from muad_logging.redaction import redact_text
from muad_platform_sdk.host_egress_execution import HostEgressExecution
from muad_platform_sdk.skill_access import SkillPlatformContext
from muad_platform_sdk.types import SecretValue
from pydantic import JsonValue, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.audit_writer import RuntimeAuditWriter, ToolCallAuditEntry
from ..infrastructure.console_client import ConsoleExecutionExportClient
from ..infrastructure.db import SessionFactoryProvider, get_session_factory
from ..infrastructure.gateway_delivery_client import GatewayDeliveryClient
from ..infrastructure.model_config_reader import MemberRef
from ..metrics import (
    CONTEXT_SUMMARY_METRIC,
    MODEL_CALL_SECONDS,
    MODEL_INVOCATIONS_METRIC,
    NUL_REPLACEMENTS_TOTAL,
    REPLY_DELTA_METRIC,
    RUN_STAGE_PROJECTION_METRIC,
    SKILL_CATALOG_TRUNCATED_METRIC,
    TOOL_CALLS_METRIC,
    record_counter,
    record_latency,
    record_model_images,
    record_outcome,
)
from .adjudication import (
    COMMAND_ADJUDICATOR,
    AdjudicationBackend,
    AdjudicationBackendKind,
    AdjudicationConfigResolver,
    AdjudicationPolicy,
    AdjudicationSettings,
    BuiltinVerifyAdjudicationBackend,
    McpAdjudicationBackend,
    approved_call_ids,
    backend_adjudicator_ref,
    build_so_backend,
    find_role,
    rejected_call_ids,
)
from .async_tools.continuation_service import ExecutionIdentity
from .attachments.archive_tools import ArchiveToolSet
from .attachments.output_service import (
    OutputArtifactWriter,
    OutputScope,
    SkillOutputArtifactRegistrar,
)
from .attachments.tool_results import ArtifactResultWriter, reference_payload
from .attachments.tools import AttachmentToolSet
from .attachments.workspace_inputs import WorkspaceInputPolicy, WorkspaceInputs
from .context_compaction import RuntimeContextCompactor, SummaryRunner, make_summary_runner
from .context_settings import FrozenLearning, PoolExecutionPolicy
from .draft_authorization import DraftActionAuthorization
from .draft_shell import build_draft_shell_runner, build_draft_tools
from .draft_tools import SkillDraftTools
from .egress_execution import run_egress, run_platform_trace_loader, run_trace_observer
from .export_ports import (
    RuntimeArtifactWritePort,
    RuntimeDeliveryPort,
    RuntimeExecutionLookupPort,
    RuntimeSkillCatalogPort,
)
from .human_question import HumanQuestion
from .local_skill_supervisor import (
    InlineSkillWindow,
    LocalSkillSuspension,
    LocalSkillWaitConfig,
    RuntimeToolSuspension,
    local_skill_supervisor,
)
from .mcp_runtime_adapter import (
    McpRuntimeAdapter,
    McpServerDefinition,
    McpToolDefinition,
    RuntimeMcpArtifactWriter,
)
from .memory_observability import memory_audit_preview
from .memory_queries import MemoryReadScope
from .memory_runtime import RunMemory, create_run_memory
from .memory_tools import memory_write_enabled
from .model_allocator import (
    ModelAllocation,
    ModelAllocationRequest,
    ModelAllocator,
    ModelDispatchPolicy,
    WorkloadName,
)
from .model_call_trace import ModelCallTrace
from .model_capacity_service import ModelCapacityService, SuccessReplayPending
from .model_completion_evidence import AuditCallback
from .ports import CredentialsClient, ResolveClient
from .run_effective_risk import next_effective_risk, raise_effective_risk
from .run_events import DeltaWindow, delta_payload, delta_window_from_settings
from .schedule_draft_events import DraftReply
from .skill_tools import (
    DraftShellContext,
    TaskSubmissionProtocol,
    WorkspaceShellContext,
    build_default_skill_cache,
    build_skill_registry,
)
from .suspension_slot import SuspensionSlot
from .task_client import TaskSubmissionContext, WorkerTaskClient
from .task_family import SKILL_TOOLS, skill_family, skill_key_for_call
from .task_tools import BackgroundTaskToolSet
from .workspace_shell import build_workspace_shell_runner, build_workspace_store

logger = get_logger(__name__)

CancelCheck = Callable[[], Awaitable[bool]]
MESSAGE_DELTA_EVENT = "message.delta"
#: 新代替换边界：已产生部分正文后的重试显式分代时先落这条持久 snapshot（整组替换语义）。
MESSAGE_SNAPSHOT_EVENT = "message.snapshot"
MODEL_STARTED_EVENT = "model.started"
MODEL_COMPLETED_EVENT = "model.completed"
TOOL_STARTED_EVENT = "tool.started"
TOOL_COMPLETED_EVENT = "tool.completed"
# 一个 assistant 回合（含 tool_calls 与思维链）原样落库；历史重建靠它产出**合法**的消息序列
ASSISTANT_TURN_EVENT = "assistant.turn"
CANCEL_POLL_INTERVAL_SEC = 1.0
#: 取消探测持续异常时的有界退避倍率上限（相对正常轮询间隔），避免 DB 故障期间放大查询压力。
CANCEL_POLL_BACKOFF_MAX_FACTOR = 32
# 内容投递类工具（`externalizable_result=False`）的内联上限：**不是无限直通**。
# 超过它仍然外置，否则一个超大 SKILL.md 会直接打爆上下文；这也把「渐进式披露」从建议变成
# 硬约束（正文放 SKILL.md / 大段规范放 references）。取值与 `MAX_RESOURCE_BYTES`（单次资源
# 读取上限）对齐：工具本就被允许读这么大的正文，就不该在返回路上被截断。
MAX_INLINE_RESULT_BYTES = 256 * 1024
PROVIDER_NAME = "openai-compatible"
MCP_TOOL_PREFIX = "mcp::"
#: 资源池单次调用的**有界**重选次数：轮换竞争导致"确定未发送"后重新选择成员
POOL_RESELECTION_LIMIT = 3
#: 额度暂不可用时的重试间隔（秒）：冻结等待预算内的有界退避，不是无限自旋
POOL_CAPACITY_RETRY_INTERVAL_SEC = 0.25

@dataclass(frozen=True, slots=True)
class ExecutorEvent:
    type: str
    data: dict[str, Any]
    seq: int | None = None
    timestamp: str | None = None
    #: 非 delta 事件进入同一个边界组时共享；组尾事件标记 `group_last=True`。
    group_id: str | None = None
    group_last: bool = False


@dataclass(frozen=True, slots=True)
class _QueuedGroup:
    events: tuple[ExecutorEvent, ...]
    committed: asyncio.Future[None]


def _delta_event(text: str, *, reply_generation: int) -> ExecutorEvent:
    """合并后的正文增量：载荷形状由 canonical 契约定义（含生成代号，多代按代替换）。"""
    return ExecutorEvent(
        type=MESSAGE_DELTA_EVENT, data=delta_payload(text, reply_generation=reply_generation)
    )


def _snapshot_event(reply_generation: int) -> ExecutorEvent:
    """新代边界：以**空正文**整组替换旧代（`reply_generation` 之后的 delta 从零重建本代）。"""
    return ExecutorEvent(type=MESSAGE_SNAPSHOT_EVENT, data={"reply_generation": reply_generation, "text": ""})


@dataclass(frozen=True, slots=True)
class ExecutorRunContext:
    tenant_id: str
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    user_id: uuid.UUID
    delivery_route: DeliveryRouteInput | None = None
    #: 入口 surface 原值（`ChannelContext.type`）：Draft 的投递能力由 Worker 按共享词表判定，
    #: Runtime 只透传，不在这里点名任何渠道。
    entry_channel: str | None = None
    #: 入口账号逻辑 UUID（`ChannelContext.entry_id`）：只写进 Draft 的 `source` 审计。
    entry_id: uuid.UUID | None = None
    submission_id: uuid.UUID | None = None
    memory_resume_ref: MemoryResumeRef | None = None
    task_family: str | None = None


def _with_current_turn(history: tuple[ModelMessage, ...], current: ModelMessage) -> tuple[ModelMessage, ...]:
    """把**当前轮**放进要发给模型的消息序列。

    消息序列来自**会话事件回放**，而本轮的 `USER_MESSAGE` 在 Run 建立时就写进去了 ⇒ 历史末尾
    已经是这一轮的用户消息，**不能直接追加**（同一句话会出现两次）。

    - 当前消息**带内联内容**（图片内容块，设计 AD-3-B）时：替换末尾那条用户消息 —— 这正是
      "图片直发模型"能否成立的关键一步；历史里那份只有文本引用，不经替换图像块永远发不出去。
    - 当前消息是纯文本（含文档轮次）时：历史原样使用，行为与改造前逐字节一致（零回归面）。
    """
    if not history:
        return (current,)
    if isinstance(current.content, str):
        return history
    if history[-1].role == ModelRole.USER:
        return (*history[:-1], current)
    return (*history, current)


@dataclass(frozen=True, slots=True)
class ExecutorCredentials:
    """执行期内存凭据：MCP auth secret 不参与 repr/序列化。"""

    mcp_secrets: Mapping[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class ExecutionDefaults:
    """一个 Run 的执行期平台默认（`agent` / `memory` / `artifact` / `locale` 四组里 Run 用到的叶）。

    由 Run 创建边界从**本次取到的平台设置快照**解析一次，冻结进 `policy_json`；执行期只读这份
    冻结值——不在每轮模型调用、每次工具执行里重新取设置（NFR-PERF-01）。resume 从已冻结的
    `policy_json` 读回，配置变更只影响后续新 Run（`harness-snapshot#RULE-snapshot-001`）。

    只装 Run 真正消费的叶：`artifact` 带归档上限和可选的工作区输入策略（`retention_days`/
    `cleanup_batch_size` 属 Console 清理，操作边界取，不进 Run 快照）；`locale` 带
    `default_locale`（Agent 默认回复语言）与 `default_timezone`（`current_time`/记忆展示）。
    """

    egress_budget: EffectiveEgressBudget = field(default_factory=EffectiveEgressBudget)
    agent_policy: AgentPolicy = field(default_factory=AgentPolicy)
    memory_policy: MemoryPolicySettings = field(default_factory=MemoryPolicySettings)
    learning: FrozenLearning = field(default_factory=FrozenLearning)
    max_archive_files: int = field(default_factory=lambda: ArtifactSettings().max_archive_files)
    workspace_inputs: WorkspaceInputPolicy | None = None
    #: None = 旧 policy_json 没有该叶；调用方不追加语言段，收尾回落默认语言。
    locale: str | None = None
    timezone: str = field(default_factory=lambda: LocaleSettings().default_timezone)
    workday_calendar: str = field(default_factory=lambda: LocaleSettings().workday_calendar)
    task_execution_timeout_sec: int = field(default_factory=lambda: TaskSettings().execution_timeout_sec)
    egress_enabled: bool = False


@dataclass(frozen=True, slots=True)
class ExecutorRequest:
    agent: ResolvedAgent
    model: ResolvedModel
    input_text: str
    is_cancel_requested: CancelCheck
    #: 当前消息的内容。默认用 `input_text`；带图片时由调用方给出内容块（设计 AD-3-B：
    #: 只有**当前消息**的图片内联，历史轮次只留文本引用）。
    input_content: ModelContent | None = None
    #: Only trusted upload metadata can set this flag. It never grants access to an artifact.
    has_inbound_attachments: bool = False
    #: 本轮入站消息的稳定身份；历史 USER_MESSAGE 与 ContextPlan 的 run_input 共用它。
    input_message_id: str | None = None
    #: 交互用户消息命中工作区清理触发词：仅该 Run 跳过配额准入。
    workspace_maintenance: bool = False
    #: 受理事实绑定的一次 Draft 确认/拒绝；工具注册与目标都只消费这一份结果。
    draft_action: DraftActionAuthorization | None = None
    draft_reply: DraftReply = field(default_factory=DraftReply, compare=False)
    accepted_tasks: dict[str, uuid.UUID] = field(default_factory=dict, compare=False)
    skills: tuple[ResolvedSkill, ...] = ()
    mcp_servers: tuple[ResolvedMcpServer, ...] = ()
    history: tuple[ModelMessage, ...] = ()
    #: 历史装配的 seq 元数据；由 history loader 注入，逐层传给 ContextPlan。
    covered_seq: int = 0
    material_scan_end_seq: int = 0
    head_end_seq: int | None = None
    earlier_records: int | None = 0
    #: 未确认的任务线索提示；只作为 SYSTEM 数据块进入受保护前缀，不授予权限。
    resume_hint: str | None = None
    active_skills: tuple[str, ...] = ()
    credentials: ExecutorCredentials = ExecutorCredentials()
    run_context: ExecutorRunContext | None = None
    #: 本次 Run **冻结**的压缩配置（来自 `policy_json`）；None = 不压缩。
    compaction: CompactionSettings | None = None
    #: 本次 Run **冻结**的审核开关与降级矩阵（来自 `policy_json`）；None = 默认 ENFORCE+FAIL_CLOSED。
    adjudication: AdjudicationSettings | None = None
    #: Run 已调 skill 的最高风险（前向窗口）：续跑/恢复时从 `run_record.effective_risk` 读回。
    effective_risk: str | None = None
    #: 无人值守（定时/批量）：review 一律 deny 不挂起（design §3.5.2 情况 B）。
    unattended: bool = False
    #: 冻结的摘要模型定义。直连需要携带实时凭据，池化调用按预占的成员经 API-09 取凭据。None =
    #: 摘要层本轮不跑；**没有"退回主模型"这个分支**（ADR-06）。
    summary_model: ResolvedModel | None = None
    #: 摘要模型的**冻结**非密钥成员引用（`policy_json.summary_model_members`）。None = 旧行/直构
    #: 路径：摘要不启用池链路，按既有直连语义跑；`()` 是合法冻结事实（该模型当前没有成员）。
    summary_model_members: tuple[MemberRef, ...] | None = None
    #: 本次 Run **冻结**的执行期平台默认（来自 `policy_json`）；None = schema 默认。
    execution: ExecutionDefaults | None = None
    #: 仅 Draft 创建时按需读取当前平台默认时区；None = 直构/单测用冻结值兜底。
    settings_client: PlatformSettingsClient | None = None
    checkpoint: RunnerCheckpoint | None = None
    runtime_events: ExecutionEventPort | None = None
    deadline_at: datetime | None = None
    event_batch_size: int = 16
    #: 冻结的 Run 内并行上限（`policy_json.async_tools.parallel_limit`，QUALITY-03 默认 4）。
    parallel_limit: int = DEFAULT_PARALLEL_LIMIT
    context_cursor: int | None = None
    inline_calls: set[str] = field(default_factory=set)
    execution_identity: ExecutionIdentity | None = None
    inline_window: InlineSkillWindow | None = None
    #: 本次 Run 冻结的模型池执行策略（`policy_json` 的 `model_pool` + `capacity` 段）。
    #: None = 旧行/直构路径：不启用资源池链路，也不补新默认（TASK-024 的读回口径）。
    pool: PoolExecutionPolicy | None = None
    #: 冻结的非密钥成员引用与权重（`policy_json.model_members`）。空元组是**合法冻结事实**
    #: （该模型当前确实没有成员）——仍然走池链路，由分配器按 `CREDENTIAL_MISSING` 明确失败。
    model_members: tuple[MemberRef, ...] | None = None
    #: API-09 受信解析客户端（密钥只进调用内存）；None = 测试/本地装配，不启用池链路。
    credentials_client: CredentialsClient | None = None
    #: 失败路径读取当前 Skill invocation contract；只用于校验 allowed_values。
    resolve_client: ResolveClient | None = None
    #: 消费者退出后仍把队列中已确认事件落成事实的宿主端口（Runtime→canonical_event；直构单测可为 None）。
    persist_drained_events: Callable[[Sequence[ExecutorEvent]], Awaitable[None]] | None = None
    freeze_reply_locale: Callable[[str | None], Awaitable[str | None]] | None = None
    previous_attribution: Mapping[str, object] | None = field(default=None, repr=False)


def execution_defaults_for(request: ExecutorRequest) -> ExecutionDefaults:
    """本次 Run 生效的执行期平台默认：注入的冻结值为准，缺失时回落 schema 默认。"""
    return request.execution if request.execution is not None else ExecutionDefaults()


def agent_policy_for(request: ExecutorRequest) -> AgentPolicy:
    """执行期 AgentPolicy：平台设置（冻结后注入）为基，Agent runtime_config 覆盖优先级更高。

    `execution.agent_policy` 由 Run 创建边界从平台设置快照冻结（五叶：`max_turns` /
    `max_tool_calls` / `deadline_ms` / `max_model_retries` / `max_identical_failures`），
    经 `ExecutorRequest` 显式传入；缺失时回落 schema 默认。
    """
    base = request.execution.agent_policy if request.execution is not None else AgentPolicy()
    return AgentPolicy.from_runtime_config(request.agent.runtime_config, base=base)


class RunExecutor(Protocol):
    def run(self) -> AsyncGenerator[ExecutorEvent, None]: ...


ExecutorFactory = Callable[[ExecutorRequest], Awaitable[RunExecutor]]

#: 平台默认语言下的清理入口；只用于设置维护 Run，不解析具体文件。
WORKSPACE_CLEANUP_TRIGGERS = frozenset(
    {"清理", "清理工作区", "clean", "clean up workspace", "cleanup"}
)

#: 维护 Run 的系统提示：平台指令，不是用户可见文案。
WORKSPACE_MAINTENANCE_HINT = (
    "Workspace maintenance mode: the workspace is over quota. Use execute with "
    "target=\"workspace\" to inspect and delete only files the user explicitly confirms. "
    "List the files first and ask the user before deleting. Do not touch paths outside "
    "the workspace, and do not run unrelated tasks in this run. Usage is refreshed when "
    "the run ends."
)


_ATTACHMENT_SELECTION = (
    "Before opening any uploads, resolve the requested files using metadata alone. "
    "If several files share a name and the choice is unclear, first ask which one by size or "
    "upload order. Do not preview, search or run a script on either. Analyzing a file does not "
    "imply comparing all versions. Honor an explicit selection or comparison in the requested order. "
    "If the user defers or only uploads, acknowledge and wait. Never open unrelated files. "
    "If a required file is missing, stop without probing other files. Ask only for an identified "
    "missing file by name. Never search the host for uploads. "
    "For headers or samples use read_attachment first. For example matches use search_attachment "
    "first with limit equal to the number requested, even after using a script on the same file. "
    "Report offsets and whether more matches exist. Never infer row counts from a sample. "
    "If parsing fails, report total, checked and unchecked as unknown unless independently verified. "
    "For batch work or a requested pause, stdout can be lost. Before the first wait the script "
    "must also save <output>.progress.json with target, checked, unchecked and verdict counts. "
    "For status questions reuse verified results without rerunning or resending. If needed, "
    "use read_workspace_file on saved progress only. Report confirmed progress, requested "
    "results and what remains unknown. Never guess why evidence is missing. Refer to uploads "
    "by filename. Omit internal IDs (even shortened), paths and raw logs from status replies."
)
_PREVIEW_ONLY = (
    "This environment cannot give scripts access to original uploads. For a full check or export, "
    "explain this limitation in the reply language before any tool call or clarification. Offer "
    "preview or search and wait for the user to choose. Do not attempt a partial substitute. "
    "Do not claim full coverage or ask users to re-upload a valid file, move files, provide paths "
    "or change the server. "
)


def _host_commands_blocked(request: ExecutorRequest, settings: SharedSettings) -> bool:
    return request.has_inbound_attachments and settings.sandbox_mode == "dev-unsafe"


def _request_hints(request: ExecutorRequest) -> tuple[ModelMessage, ...]:
    hints = [request.resume_hint] if request.resume_hint else []
    if request.workspace_maintenance and not _host_commands_blocked(request, process_settings()):
        hints.append(WORKSPACE_MAINTENANCE_HINT)
    elif request.has_inbound_attachments and not request.unattended:
        available = _workspace_inputs(request, process_settings()) is not None
        hints.append(("" if available else _PREVIEW_ONLY) + _ATTACHMENT_SELECTION)
    return tuple(ModelMessage(role=ModelRole.SYSTEM, content=hint) for hint in hints)


def is_workspace_cleanup_trigger(text: str) -> bool:
    """One explicit dialogue entry; no file paths/confirm syntax is parsed here."""
    normalized = text.strip().rstrip("。.!！").casefold()
    return normalized in WORKSPACE_CLEANUP_TRIGGERS


class _ExecutorEventEmitter:
    """runner 回调 → 执行器事件：增量走**有界窗口**，结构边界与终态前先 flush（顺序不破）。

    - 字节到界在回调内即刻入队（`push` 等当前组提交确认：canonical 写入先于完整回合 checkpoint）；
    - 非增量事件（model.started/completed、工具、assistant.turn）是正文的结构性边界：先落库缓冲正文；
    - 时间到界由读取循环 `yield`（见 `AgentRunnerExecutor._consume_queue`）；
    - **分代**（TASK-062）：回合在已产生正文后失败时，重试回合先落 `message.snapshot` 替换边界
      再继续本代 delta；回合之外到达的迟到输出被 fence（不并入任何一代正文）。
    """

    def __init__(
        self,
        *,
        queue: asyncio.Queue[_QueuedGroup | None],
        window: DeltaWindow,
        request: ExecutorRequest,
        model_trace: ModelCallTrace | None,
        memory: RunMemory | None = None,
    ) -> None:
        self._queue = queue
        self._closed = False
        self._window = window
        self._request = request
        self._memory = memory
        # 分代账本是**流正确性**设施：没有注入审计账本时也要存在（audit_enabled=False）。
        self._model_trace = model_trace if model_trace is not None else ModelCallTrace(audit_enabled=False)
        self._generation = self._model_trace.reply_generation
        self.delta_emitted = False
        self._group: list[ExecutorEvent] = []
        self._group_lock = asyncio.Lock()
        # call_id -> skill key：只在对应工具成功完成后切换任务族（与 Run 族判定同源）。
        self._skill_keys: dict[str, str] = {}
        self._turn_calls: tuple[str, ...] = ()
        self._locale = execution_defaults_for(request).locale
        self.receipt_text: str = ""

    async def freeze_reply_locale(self, default: str | None) -> str | None:
        freeze = self._request.freeze_reply_locale
        self._locale = await freeze(default) if freeze else default
        return self._locale

    def reply_published(self) -> bool:
        """原入口以 task.accepted 结束回复时，完整的后台提交轮无需再向模型询问。"""
        if self._request.draft_reply.published:
            return True
        context = self._request.run_context
        tasks = self._request.accepted_tasks
        if (
            not tasks or not self._turn_calls or self._request.unattended
            or context is None or context.entry_channel not in OUTBOUND_CHANNELS
            or context.delivery_route is None
            or not all(key in tasks for key in self._turn_calls)
        ):
            return False
        ids = agent_message("finalization.list_separator", self._locale).join(
            str(tasks[key]) for key in self._turn_calls
        )
        self.receipt_text = agent_message("finalization.background_accepted", self._locale, task_ids=ids)
        return True

    @property
    def generation(self) -> int:
        """当前生效的回复生成代号（正文事件按它落载荷）。"""
        return self._generation

    async def _submit(self, events: tuple[ExecutorEvent, ...]) -> None:
        if self._closed:
            raise asyncio.CancelledError("event consumer closed")
        item = _QueuedGroup(events, asyncio.get_running_loop().create_future())
        self._queue.put_nowait(item)
        await item.committed

    async def push(self, event: ExecutorEvent) -> None:
        await self._submit((event,))

    def reject(self, item: _QueuedGroup, *, unsubmitted: bool) -> None:
        self._closed = True
        item.committed.cancel()
        if unsubmitted:
            self._group.extend(e for e in item.events if e.type == TOOL_COMPLETED_EVENT)

    def close(self) -> None:
        self._closed = True
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if item is not None:
                self.reject(item, unsubmitted=True)

    def completions(self) -> tuple[ExecutorEvent, ...]:
        return tuple(event for event in self._group if event.type == TOOL_COMPLETED_EVENT)

    def drain_delta(self) -> ExecutorEvent | None:
        """窗口合并文本 → 当前代号的增量事件；空窗口返回 None（不产出空事件）。"""
        merged = self._window.drain()
        if merged is None:
            return None
        return _delta_event(merged, reply_generation=self._generation)

    async def flush_deltas(self) -> None:
        """到界/结构边界/终态的增量 flush：合并文本先入队落库，调用方再继续。"""
        event = self.drain_delta()
        if event is not None:
            await self.push(event)

    async def flush_group(self) -> None:
        """把已缓冲的边界组原子提交；消费者确认持久化后才返回（副作用前必须完成）。"""
        async with self._group_lock:
            if self._closed:
                raise asyncio.CancelledError("event consumer closed")
            if not self._group:
                return
            events, self._group = self._group, []
            group_id = uuid.uuid4().hex
            await self._submit(tuple(
                replace(event, group_id=group_id, group_last=i == len(events) - 1)
                for i, event in enumerate(events)
            ))

    async def emit(self, event: ExecutorEvent) -> None:
        if self._closed:
            if event.type == TOOL_COMPLETED_EVENT:
                self._group.append(event)
                return
            raise asyncio.CancelledError("event consumer closed")
        if event.type != MESSAGE_DELTA_EVENT:
            await self.flush_deltas()
            async with self._group_lock:
                if self._closed and event.type != TOOL_COMPLETED_EVENT:
                    raise asyncio.CancelledError("event consumer closed")
                self._group.append(event)
            return
        await self.push(event)

    async def on_delta(self, text: str) -> None:
        if not self._model_trace.accepts_output():
            # 旧尝试迟到输出：回合已结束/被取代 —— fence，不并入任何一代正文（design §3.6）。
            record_outcome(REPLY_DELTA_METRIC, "fenced")
            logger.warning(
                "reply_delta_fenced",
                extra={
                    "run_id": str(self._request.run_context.run_id)
                    if self._request.run_context is not None
                    else None,
                    "reply_generation": self._generation,
                },
            )
            return
        self._model_trace.note_delta()
        self.delta_emitted = True
        empty = not self._window.pending_bytes
        merged = self._window.add(text)
        if empty and merged is None and self._window.pending_bytes:
            self._queue.put_nowait(None)  # Recompute the first pending delta's deadline.
        if merged is not None:
            record_outcome(REPLY_DELTA_METRIC, "emitted")
            await self.push(_delta_event(merged, reply_generation=self._generation))

    async def on_model_started(self, attempt: ModelAttempt) -> None:
        model = self._request.summary_model if attempt.purpose == "SUMMARY" else self._request.model
        if model is None:
            raise ModelOutcomeUnknown()
        opened = self._model_trace.begin(attempt.call_attempt_id)
        await self.flush_deltas()  # 旧代缓冲先落库（按旧代号），再切换新代
        if opened.supersedes:
            self._generation = opened.generation
            await self.emit(_snapshot_event(self._generation))
        data = {**opened.event_fields, **attempt.started(model.id, self._request.deadline_at)}
        await self.emit(ExecutorEvent(type=MODEL_STARTED_EVENT, data=data))
        await self.flush_group()

    async def on_model_completed(self, attempt: ModelAttempt) -> None:
        self._model_trace.close_round()
        data = {**self._model_trace.event_fields(), **attempt.completed()}
        await self.emit(ExecutorEvent(type=MODEL_COMPLETED_EVENT, data=data))

    async def on_tool_prepared(self, prepared: PreparedCall) -> None:
        data = PreparedCallEvent(
            tool_call_id=prepared.call.call_id,
            name=prepared.call.name,
            model_name=prepared.call.model_name or prepared.call.name,
            args_hash=prepared.args_hash,
            args_preview=(
                _input_preview(prepared.call.name, prepared.call.arguments) or dict(prepared.args_preview)
            ),
            source=prepared.source,
            skill_id=str(prepared.skill_id) if prepared.skill_id is not None else None,
            skill_key=prepared.skill_key,
            tool_name=prepared.tool_name,
            execution_mode=prepared.execution_mode,
            retry_safety=str(prepared.retry_safety),
            effect=prepared.effect,
            write_targets=tuple(sorted(prepared.write_targets)),
            write_operation_key=prepared.write_operation_key,
            read_scope=prepared.read_operation.scope if prepared.read_operation else None,
            read_parameters_hash=prepared.read_operation.parameters_hash if prepared.read_operation else None,
        ).model_dump(mode="json")
        await self.emit(ExecutorEvent(type=TOOL_STARTED_EVENT, data=data))
        await self.flush_group()

    async def on_assistant_turn(self, turn: AssistantTurn) -> None:
        """把带 tool_calls 的 assistant 回合**原样**落事件，供后续 Run 重建合法历史。

        只有带 `tool_calls` 的回合需要落：纯文本回合已由 run 结束时的 `ASSISTANT_MESSAGE`
        承载；而思考模式**只**在带 tool_calls 时要求回传 `reasoning_content`（实测），
        所以纯文本回合的思维链不必存。
        """
        message = turn.message
        # 多工具回合须等所有调用结束才释放槽，提前交接还会抢占后续人工提问。
        if (window := self._request.inline_window) is not None:
            window.single_call_id = turn.calls[0].call_id if len(turn.calls) == 1 else None
        if not message.tool_calls:
            return
        self._turn_calls = tuple(call.call_id for call in turn.calls)
        self._request.accepted_tasks.clear()
        self._request.draft_reply.standalone = len(turn.calls) == 1 and turn.calls[0].name in {
            DRAFT_SCHEDULE_TOOL, DRAFT_SCHEDULE_UPDATE_TOOL, PROMOTE_RUN_TOOL,
        }
        for call in turn.calls:
            key = skill_key_for_call(call.name, call.arguments)
            if key is not None:
                self._skill_keys[call.call_id] = key
        data = turn.as_event().model_dump(mode="json")
        await self.emit(ExecutorEvent(type=ASSISTANT_TURN_EVENT, data=data))

    async def on_tool_completed(self, completed: ToolCompleted) -> None:
        if completed.nul_count:
            context = self._request.run_context
            record_counter(NUL_REPLACEMENTS_TOTAL, completed.nul_count, {"layer": "tool"})
            logger.warning(
                "tool_result_nul_sanitized",
                extra={
                    "run_id": str(context.run_id) if context else None,
                    "tool_name": completed.tool_name,
                    "nul_count": completed.nul_count,
                },
            )
        data = completed_event(completed).model_dump(mode="json", exclude_none=True)
        if completed.tool_call_id in self._request.inline_calls:
            data["inline_only"] = True
            self._request.inline_calls.discard(completed.tool_call_id)
        first_artifact = next(
            (item for item in completed.artifacts if item.role == ArtifactRole.RESULT),
            None,
        )
        reference_id = (
            first_artifact.artifact_id
            if first_artifact is not None
            else _reference_artifact_id(completed.content)
        )
        if reference_id is not None:
            data["artifact_id"] = reference_id
        skill_key = self._skill_keys.pop(completed.tool_call_id, None)
        if completed.status != "OK":
            self._request.accepted_tasks.pop(completed.tool_call_id, None)
        elif skill_key is not None and completed.tool_name in SKILL_TOOLS and self._memory is not None:
            self._memory.loader.set_task_family(skill_family(skill_key))
        if reference_id is None and completed.content:
            # 跨 Run 历史只读有界预览或外置引用，预览与正文相同时由存储层去重。
            settings = tool_result_budget(self._request)
            data["preview"] = preview_head_tail(
                completed.content,
                head_bytes=settings.preview_head_bytes,
                tail_bytes=settings.preview_tail_bytes,
            )
        if (
            completed.tool_name in {CONFIRM_SCHEDULE_DRAFT_TOOL, REJECT_SCHEDULE_DRAFT_TOOL}
            and completed.status == "OK"
        ):
            self.receipt_text = _receipt_message(completed.content)
        await self.emit(ExecutorEvent(type=TOOL_COMPLETED_EVENT, data=data))


def _receipt_message(content: str) -> str:
    """Draft 确认/拒绝工具回执里的用户可见文本；坏形状不猜测。

    未外置的结果是原始 JSON；超过预览阈值时 Executor 把它包成
    `{"artifact": {..., "preview": "<原始 JSON>"}}`（真实模型/微信链路走这条）。
    两种形状都只读取本地化 message，解析失败返回空串由上层保守失败。
    """
    try:
        payload = json.loads(content)
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    nested: object = payload
    artifact = payload.get("artifact")
    if isinstance(artifact, dict) and isinstance(artifact.get("preview"), str):
        try:
            nested = json.loads(artifact["preview"])
        except ValueError:
            return ""
    message = nested.get("message") if isinstance(nested, dict) else None
    return message if isinstance(message, str) else ""


def _reference_artifact_id(content: str) -> str | None:
    """兼容宿主自己写出的引用 JSON；非法 id 交给 canonical 列校验拒绝，不在这里猜。"""
    if not content.startswith("{"):
        return None
    try:
        payload = json.loads(content)
    except ValueError:
        return None
    artifact = payload.get("artifact") if isinstance(payload, dict) else None
    raw = artifact.get("artifact_id") if isinstance(artifact, dict) else None
    return raw if isinstance(raw, str) else None


_OWNER_VALUES = frozenset({"USER", "ADMIN", "NONE"})
_MESSAGE_SOURCES = frozenset({"PLATFORM", "CATALOG", "LOCAL"})
_GATE_REASONS = frozenset({"BLOCKED_ATTEMPT", "UNVERIFIED_WRITE", "RETRY_GUARDED"})
_OUTPUT_NOTICES = frozenset(
    {
        "SKILL_STDOUT_LIMIT",
        "SANDBOX_OUTPUT_LIMIT",
        "SKILL_OUTPUT_PATH_INVALID",
        "SANDBOX_START_FAILED",
    }
)
_PROFILE_FAILURE_CAUSES = frozenset({"CONTRACT", "TRUNCATION"})


def _audit_diagnostic(outcome: ExecutionOutcome | None) -> dict[str, Any] | None:
    """Project the public diagnostic onto the audit allowlist, bounded by construction."""
    raw = outcome.evidence.diagnostic if outcome is not None else None
    if not isinstance(raw, Mapping):
        return None
    diagnostic: dict[str, Any] = {}
    detail = raw.get("detail")
    if isinstance(detail, Mapping) and detail:
        diagnostic["detail"] = dict(detail)
    owner = raw.get("action_owner")
    if isinstance(owner, str) and owner in _OWNER_VALUES:
        diagnostic["action_owner"] = owner
    hint_known = raw.get("hint_known")
    if isinstance(hint_known, bool):
        diagnostic["hint_known"] = hint_known
    source = raw.get("message_source")
    if isinstance(source, str) and source in _MESSAGE_SOURCES:
        diagnostic["message_source"] = source
    gate = raw.get("gate_reason")
    if isinstance(gate, str) and gate in _GATE_REASONS:
        diagnostic["gate_reason"] = gate
    for key in ("trigger_tool_call_id", "source_tool_call_id", "source_attempt"):
        value = raw.get(key)
        if isinstance(value, str) and 0 < len(value) <= 128:
            diagnostic[key] = value
    notice = raw.get("output_notice")
    if isinstance(notice, str) and notice in _OUTPUT_NOTICES:
        diagnostic["output_notice"] = notice
    truncated = raw.get("output_truncated")
    if isinstance(truncated, bool):
        diagnostic["output_truncated"] = truncated
    cause = raw.get("profile_failure_cause")
    if isinstance(cause, str) and cause in _PROFILE_FAILURE_CAUSES:
        diagnostic["profile_failure_cause"] = cause
    result_code = raw.get("result_error_code")
    if isinstance(result_code, str) and _safe_code(result_code):
        diagnostic["result_error_code"] = result_code
    required_count = raw.get("required_count")
    if isinstance(required_count, int) and not isinstance(required_count, bool) and required_count >= 0:
        diagnostic["required_count"] = required_count
    all_registered = raw.get("all_required_registered")
    if isinstance(all_registered, bool):
        diagnostic["all_required_registered"] = all_registered
    failures = raw.get("registration_failures")
    if isinstance(failures, (list, tuple)) and 0 < len(failures) <= 32:
        projected: list[dict[str, str]] = []
        for item in failures:
            if not isinstance(item, Mapping):
                continue
            relative_path = item.get("relative_path")
            error_code = item.get("error_code")
            if (
                isinstance(relative_path, str)
                and isinstance(error_code, str)
                and _safe_code(error_code)
            ):
                projected.append(
                    {
                        "relative_path": redact_text(relative_path)[:512],
                        "error_code": error_code,
                    }
                )
        if projected:
            diagnostic["registration_failures"] = projected
    return diagnostic or None


def _safe_code(value: str) -> bool:
    return 0 < len(value) <= 128 and all(
        char.isupper() or char.isdigit() or char in {"_", "-"} for char in value
    )


def _control_facts(
    outcome: ExecutionOutcome | None,
) -> tuple[bool | None, str | None, str | None, dict[str, Any] | None]:
    """Return (retryable, retry_disposition, agent_disposition, diagnostic) for one row."""
    if outcome is None or not outcome.is_failure:
        return None, None, None, None
    return (
        outcome.retryable if outcome.control.outcome_known else None,
        outcome.control.retry_disposition.value,
        outcome.control.agent_disposition.value,
        _audit_diagnostic(outcome),
    )


class _FlushableEventPort:
    """在 checkpoint/try_wait/drain_ready 前先 flush 当前边界事件组的端口代理。"""

    def __init__(self, inner: ExecutionEventPort) -> None:
        self._inner = inner
        self._flush: Callable[[], Awaitable[None]] | None = None

    def set_flush(self, flush: Callable[[], Awaitable[None]] | None) -> None:
        self._flush = flush

    async def flush_pending(self) -> None:
        if self._flush is not None:
            await self._flush()

    async def drain_ready(self, cursor: int, limit: int) -> Any:
        await self.flush_pending()
        return await self._inner.drain_ready(cursor, limit)

    async def checkpoint(self, checkpoint: RunnerCheckpoint) -> None:
        await self.flush_pending()
        await self._inner.checkpoint(checkpoint)

    async def try_wait(self, checkpoint: RunnerCheckpoint, *, assistant_text: str) -> Any:
        await self.flush_pending()
        return await self._inner.try_wait(checkpoint, assistant_text=assistant_text)


def flushable_event_port(port: ExecutionEventPort) -> _FlushableEventPort:
    """Return the shared flush-before-checkpoint wrapper for a runtime event port."""
    if isinstance(port, _FlushableEventPort):
        return port
    return _FlushableEventPort(port)


def _bound_draft_tool(action: DraftActionAuthorization | None) -> ModelToolCall | None:
    if action is None:
        return None
    name = CONFIRM_SCHEDULE_DRAFT_TOOL if action.action == "CONFIRM" else REJECT_SCHEDULE_DRAFT_TOOL
    return ModelToolCall(id=f"draft_{uuid.uuid4().hex}", name=name)


class AgentRunnerExecutor:
    def __init__(
        self,
        *,
        runner: AgentRunner,
        request: ExecutorRequest,
        close: Callable[[], Awaitable[None]] | None = None,
        model_trace: ModelCallTrace | None = None,
        delta_window: DeltaWindow | None = None,
        memory: RunMemory | None = None,
        egress: HostEgressExecution | None = None,
        cancel_event: asyncio.Event | None = None,
        event_port: _FlushableEventPort | None = None,
        persist_drained_events: Callable[[Sequence[ExecutorEvent]], Awaitable[None]] | None = None,
    ) -> None:
        self._runner = runner
        self._request = request
        self._close = close
        self._persist_drained_events = (
            persist_drained_events
            if persist_drained_events is not None
            else request.persist_drained_events
        )
        self._model_trace = model_trace
        self._memory = memory
        self._egress = egress
        self._cancel_event = cancel_event or asyncio.Event()
        self._event_port = (
            event_port
            if event_port is not None
            else (
                request.runtime_events
                if isinstance(request.runtime_events, _FlushableEventPort)
                else None
            )
        )
        # 有界合并窗口：装配根显式注入（`default_executor_factory`）；直构调用点按启动设置
        # 取值——窗口参数是每进程容量配置（design §3.7），不在调用点另立第二份默认。
        self._delta_window = (
            delta_window if delta_window is not None else delta_window_from_settings(process_settings())
        )

    async def run(self) -> AsyncGenerator[ExecutorEvent, None]:
        queue: asyncio.Queue[_QueuedGroup | None] = asyncio.Queue()
        cancelled = self._cancel_event
        poller = asyncio.create_task(self._poll_cancel(cancelled))
        emitter = _ExecutorEventEmitter(
            queue=queue,
            window=self._delta_window,
            request=self._request,
            model_trace=self._model_trace,
            memory=self._memory,
        )
        task = asyncio.create_task(self._execute(cancelled, emitter))
        task.add_done_callback(lambda _: queue.put_nowait(None))
        pending_error: BaseException | None = None
        try:
            async with contextlib.aclosing(self._consume_queue(task, queue, emitter)) as stream:
                async for event in stream:
                    yield event
        except BaseException as exc:
            pending_error = exc
            raise
        finally:
            try:
                emitter.close()
                cleanup_cancel = await self._cleanup_execution(poller, task, emitter)
            except BaseException as exc:
                if pending_error is None:
                    raise
                context = self._request.run_context
                logger.warning(
                    "executor_cleanup_failed",
                    extra={
                        "run_id": str(context.run_id) if context is not None else None,
                        "error_type": type(exc).__name__,
                    },
                )
            else:
                if pending_error is None and cleanup_cancel is not None:
                    raise cleanup_cancel

    async def _cleanup_execution(
        self,
        poller: asyncio.Task[None],
        task: asyncio.Task[AgentRunResult | None],
        emitter: _ExecutorEventEmitter,
    ) -> asyncio.CancelledError | None:
        """收口期间到达的取消先记录并完成清理；无既有取消时再由调用方继续传播首次取消。"""
        captured: list[asyncio.CancelledError] = []
        poller.cancel()
        try:
            try:
                await self._settle_cleanup_task(poller, captured)
            except Exception as exc:  # noqa: BLE001 —— 取消探测失败只能降级告警，不得跳过执行清理
                context = self._request.run_context
                logger.warning(
                    "cancel_probe_failed",
                    extra={
                        "run_id": str(context.run_id) if context is not None else None,
                        "error_type": type(exc).__name__,
                    },
                )
        finally:
            try:
                try:
                    if task.done():
                        if not task.cancelled():
                            task.exception()  # Already propagated by the consumer, or superseded by close.
                    else:
                        task.cancel()
                        await self._settle_cleanup_task(task, captured)
                finally:
                    if events := emitter.completions():
                        await self._settle_cleanup_task(asyncio.create_task(self._drain(events)), captured)
            finally:
                if self._close is not None:
                    close_task = asyncio.ensure_future(self._close())
                    await self._settle_cleanup_task(close_task, captured)
        return captured[0] if captured else None

    @staticmethod
    async def _settle_cleanup_task[T](
        task: asyncio.Future[T], captured: list[asyncio.CancelledError]
    ) -> None:
        """等待清理任务完成；外层连续取消时仅记录首次取消，不中断清理或覆盖原取消。"""
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                if task.cancelled():
                    break
                if not captured:
                    captured.append(exc)
                if task.done():
                    break
                continue
        with contextlib.suppress(asyncio.CancelledError):
            task.result()

    async def _drain(self, events: tuple[ExecutorEvent, ...]) -> None:
        if self._persist_drained_events is not None:
            try:
                await self._persist_drained_events(events)
            except (Exception, asyncio.CancelledError) as exc:
                logger.warning("drained_events_persist_failed", extra={"error_type": type(exc).__name__})

    async def _consume_queue(
        self, task: asyncio.Task[AgentRunResult | None], queue: asyncio.Queue[_QueuedGroup | None],
        emitter: _ExecutorEventEmitter,
    ) -> AsyncGenerator[ExecutorEvent, None]:
        window = self._delta_window
        while not task.done() or not queue.empty():
            if window.due() and (due := emitter.drain_delta()) is not None:
                yield due
                continue
            try:
                async with asyncio.timeout(window.remaining_seconds()):
                    item = await queue.get()
            except TimeoutError:
                continue
            if item is None:
                continue
            submitted = False
            try:
                for index, event in enumerate(item.events):
                    submitted = index == len(item.events) - 1
                    yield event
            except BaseException:
                emitter.reject(item, unsubmitted=not submitted)
                raise
            if not item.committed.done():
                item.committed.set_result(None)
        async for event in self._terminal_events(task, emitter):
            yield event

    async def _terminal_events(
        self, task: asyncio.Task[AgentRunResult | None], emitter: _ExecutorEventEmitter,
    ) -> AsyncIterator[ExecutorEvent]:
        failure: Exception | None = None
        try:
            await task
            result = task.result()
        except Exception as exc:  # noqa: BLE001 —— 失败同样先 flush 已产生正文，再上抛原异常
            failure = exc
            result = None
        merged = emitter.drain_delta()
        if merged is not None:
            # 终态前 flush：已产生的正文必须先落库，终态行（含失败终态）才排在它之后。
            yield merged
        if failure is not None:
            if isinstance(failure, RunnerEmptyReply) and emitter.receipt_text.strip():
                # 确认/拒绝工具已经产出用户可见回执；模型最后一轮空正文不能把回执丢掉。
                # 这不是“成功但没说话”：回执就是本轮的可见结论。
                yield ExecutorEvent(
                    type="runner.outcome",
                    data={
                        "status": str(AgentRunStatus.COMPLETED),
                        "final_text": emitter.receipt_text,
                        "termination": None,
                        "receipt_text": emitter.receipt_text,
                    },
                )
                return
            raise failure
        if (
            result is not None
            and result.status == AgentRunStatus.COMPLETED
        ):
            text = result.reply_append if emitter.delta_emitted else result.final_text
            if text:
                yield _delta_event(text, reply_generation=emitter.generation)
        if result is not None:
            yield ExecutorEvent(
                type="runner.outcome",
                data={
                    "status": str(result.status),
                    "final_text": result.final_text,
                    "call_attempt_id": str(result.call_attempt_id) if result.call_attempt_id else None,
                    "preview_published": self._request.draft_reply.published,
                    "termination": (
                        result.termination.as_payload() if result.termination is not None else None
                    ),
                    "receipt_text": emitter.receipt_text,
                },
            )

    async def _execute(
        self, cancelled: asyncio.Event, emitter: _ExecutorEventEmitter
    ) -> AgentRunResult | None:
        try:
            if self._egress is not None:
                return await self._egress.run(lambda: self._run_agent(cancelled, emitter))
            return await self._run_agent(cancelled, emitter)
        except RunnerCancelled:
            return None

    async def _run_agent(self, cancelled: asyncio.Event, emitter: _ExecutorEventEmitter) -> AgentRunResult:
        if self._event_port is not None:
            self._event_port.set_flush(emitter.flush_group)
        try:
            request = self._build_run_request()
            result = await self._runner.run(
                replace(
                    request, reply_published=emitter.reply_published,
                    freeze_reply_locale=emitter.freeze_reply_locale if request.freeze_reply_locale else None,
                ),
                is_cancelled=cancelled.is_set,
                cancel_event=cancelled,
                on_delta=emitter.on_delta,
                on_model_started=emitter.on_model_started,
                on_model_completed=emitter.on_model_completed,
                on_tool_prepared=emitter.on_tool_prepared,
                on_assistant_turn=emitter.on_assistant_turn,
                on_tool_completed=emitter.on_tool_completed,
                checkpoint=self._request.checkpoint,
                context_cursor=self._request.context_cursor,
            )
        except BaseException:
            try:
                await emitter.flush_group()
            except (Exception, asyncio.CancelledError) as exc:
                logger.warning(
                    "run_event_group_flush_failed",
                    extra={"error_type": type(exc).__name__},
                )
            raise
        else:
            await emitter.flush_group()
            return result
        finally:
            if self._event_port is not None:
                self._event_port.set_flush(None)

    def _build_run_request(self) -> AgentRunRequest:
        params = dict(self._request.model.params)
        message_id = self._request.input_message_id
        current = ModelMessage(
            role=ModelRole.USER,
            content=self._request.input_content or self._request.input_text,
            message_id=message_id,
            origin=MessageOrigin.USER_INPUT.value,
        )
        hints = _request_hints(self._request)
        messages = _with_current_turn(tuple(self._request.history), current)
        if hints:
            messages = (*hints, *messages)
        run_input = (
            RunInput(
                message_id=message_id,
                content=text_of(current.content),
                origin=MessageOrigin.USER_INPUT,
            )
            if message_id
            else None
        )
        defaults = execution_defaults_for(self._request)
        return AgentRunRequest(
            bound_tool=_bound_draft_tool(self._request.draft_action),
            reply_published=lambda: self._request.draft_reply.published,
            model_id=self._request.model.model_id,
            instructions=self._request.agent.instructions,
            skills=self._catalog_skills(),
            messages=messages,
            run_input=run_input,
            covered_seq=self._request.covered_seq,
            material_scan_end_seq=self._request.material_scan_end_seq,
            head_end_seq=self._request.head_end_seq,
            earlier_records=self._request.earlier_records,
            active_skills=self._request.active_skills,
            policy=agent_policy_for(self._request),
            reply_locale=defaults.locale,
            freeze_reply_locale=self._request.freeze_reply_locale,
            reply_timezone=defaults.timezone,
            temperature=float_param(params, "temperature"),
            max_tokens=int_param(params, "max_tokens"),
            params=params,
            deadline_at=self._request.deadline_at,
        )

    def _catalog_skills(self) -> tuple[PromptSkill, ...]:
        """在装配请求时报告首个被截断的条目，保留完整的检索范围。"""
        if not self._request.skills:
            return ()
        catalog = SkillCatalog(prompt_skill(skill) for skill in self._request.skills)
        visible = len(catalog.lines)
        dropped = len(catalog) - visible
        if dropped:
            record_counter(SKILL_CATALOG_TRUNCATED_METRIC, dropped)
            logger.warning(
                "skill_catalog_truncated",
                extra={
                    "agent_key": self._request.agent.key,
                    "dropped_count": dropped,
                    # 丢弃规则是"取前缀"，所以第一个被丢的就是边界：报它一条即可定位，
                    # 不必把可能上百个 key 全打进日志。
                    "first_dropped_skill": catalog[visible].key,
                },
            )
        return catalog

    async def _poll_cancel(self, cancelled: asyncio.Event) -> None:
        failures = 0
        while not cancelled.is_set():
            try:
                if await self._request.is_cancel_requested():
                    cancelled.set()
                    return
            except Exception as exc:  # noqa: BLE001 —— 瞬时探测失败立即告警，有界退避后继续探测
                failures += 1
                context = self._request.run_context
                logger.warning(
                    "cancel_probe_failed",
                    extra={
                        "run_id": str(context.run_id) if context is not None else None,
                        "error_type": type(exc).__name__,
                        "consecutive_failures": failures,
                    },
                )
                delay = CANCEL_POLL_INTERVAL_SEC * min(
                    1 << min(failures - 1, 16),
                    CANCEL_POLL_BACKOFF_MAX_FACTOR,
                )
            else:
                failures = 0
                delay = CANCEL_POLL_INTERVAL_SEC
            await asyncio.sleep(delay)


class ModelAttemptLedger:
    """一次 Run 的模型调用尝试序号：资源池的每次尝试与上游发送共享同一序号。

    每次上游尝试的 provider 都是新建的（按解析出的 Key/连接重建），实例内的计数器会归零；
    逐 attempt 审计要求跨尝试连续，因此序号由本账本统一发放（只增不减）。
    """

    def __init__(self) -> None:
        self._next = 0

    def take(self) -> int:
        index = self._next
        self._next += 1
        return index


class _ModelAuditKwargs(TypedDict):
    audit_id: uuid.UUID | None
    provider: str
    model: str
    attempt: int
    retry_reason: str | None
    input_tokens: int | None
    output_tokens: int | None
    cached_tokens: int | None
    dispatched: bool | None
    latency_ms: int | None
    status: str
    error_code: str | None


def _model_audit_callback(
    writer: RuntimeAuditWriter, **kwargs: Unpack[_ModelAuditKwargs]
) -> AuditCallback:
    async def write(session: AsyncSession) -> None:
        await writer.record_model_invocation(session=session, **kwargs)

    return write


class AuditedModelProvider:
    """逐 attempt 模型审计：成功/重试/失败都落 model_invocation_audit。

    `audit_sink` 非空时只收集回调，由持有完成证据事务的调用方在同一 PG 事务里落审计；
    独立/Probe 调用不传 sink，保持原 AuditBatcher/AuditWriter 提交路径。
    """

    def __init__(
        self,
        inner: ModelProvider,
        writer: RuntimeAuditWriter,
        *,
        model: str,
        provider: str = PROVIDER_NAME,
        model_trace: ModelCallTrace | None = None,
        ledger: ModelAttemptLedger | None = None,
        audit_sink: list[AuditCallback] | None = None,
    ) -> None:
        self._inner = inner
        self._writer = writer
        self._model = model
        self._provider = provider
        self._attempt = 0
        self._model_trace = model_trace
        self._ledger = ledger
        self._audit_sink = audit_sink

    def bind(self, inner: ModelProvider) -> None:
        """换绑底层 provider：资源池每次尝试按解析出的 Key/连接重建，尝试计数保持连续。"""
        self._inner = inner

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return await self._invoke(request, None)

    async def stream(
        self,
        request: ModelRequest,
        on_delta: Callable[[str], Awaitable[None]],
    ) -> ModelResponse:
        return await self._invoke(request, on_delta)

    async def aclose(self) -> None:
        closer = getattr(self._inner, "aclose", None)
        if closer is not None:
            await closer()

    async def _invoke(
        self,
        request: ModelRequest,
        on_delta: Callable[[str], Awaitable[None]] | None,
    ) -> ModelResponse:
        started = time.monotonic()
        emitted = _Emitted()
        audit_id = request.attempt.call_attempt_id
        try:
            observed_request = replace(request, observe_usage=emitted.observe)
            response = await self._call_inner(observed_request, on_delta, emitted)
        except Exception as exc:
            await self._record_failure_for(started, emitted, exc, audit_id)
            raise
        finally:
            emitted.closed = True
        await self._record(
            started,
            audit_id=audit_id,
            status="OK" if response.finish_reason else "ERROR",
            retry_reason=None if response.finish_reason else "UNAVAILABLE",
            error_code=None,
            message=None,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            cached_tokens=response.cached_tokens,
        )
        self._attempt = 0
        return response

    async def _record_failure_for(
        self, started: float, emitted: _Emitted, exc: Exception, audit_id: uuid.UUID,
    ) -> None:
        """只有明确限流才按可重试拒绝留痕。"""
        if isinstance(exc, ProviderRateLimited):
            status, retry_reason, message = "RETRY", "RATE_LIMITED", str(exc)
        elif isinstance(exc, ModelUnavailableError):
            status, retry_reason, message = "ERROR", "UNAVAILABLE", str(exc)
        else:
            status, retry_reason, message = "ERROR", None, "model invocation failed"
        code = str(ErrorCode.MODEL_UNAVAILABLE) if status == "RETRY" else str(ErrorCode.COMMON_INTERNAL_ERROR)
        if isinstance(exc, ModelRequestError):
            # 4xx 是**不可重试的请求被拒**：Run 最终只会拿到归一化的 MODEL_UNAVAILABLE，
            # 必须在这里留下安全原因（上游 status + type/code/param；不落 message/正文）。
            logger.warning(
                "model_request_rejected",
                extra={
                    "provider": self._provider,
                    "model": self._model,
                    "reason": str(exc),
                },
            )
        self._note_partial_output(emitted)
        await self._record(
            started, audit_id=audit_id,
            status=status,
            retry_reason=retry_reason,
            error_code=code,
            message=message,
            input_tokens=emitted.usage.input_tokens,
            output_tokens=emitted.usage.output_tokens,
            cached_tokens=emitted.usage.cached_tokens,
        )

    async def _call_inner(
        self,
        request: ModelRequest,
        on_delta: Callable[[str], Awaitable[None]] | None,
        emitted: _Emitted,
    ) -> ModelResponse:
        """一次尝试的上游调用：正文经**尝试围栏**外发（尝试结束后到达的迟到输出被丢）。"""
        if on_delta is None or not hasattr(self._inner, "stream"):
            return await self._inner.complete(request)
        streamer = cast(StreamingModelProvider, self._inner)

        async def tracked(text: str) -> None:
            if emitted.closed:
                return  # 该尝试已结束：迟到输出不得并入正文（design §3.6）
            emitted.value = True
            await on_delta(text)

        return await streamer.stream(request, tracked)

    def _note_partial_output(self, emitted: _Emitted) -> None:
        """已产生正文后的失败：账本据此在下一次 `begin` 显式分代（design §3.6）。"""
        if emitted.value and self._model_trace is not None:
            self._model_trace.note_failure_after_output()

    async def _record(
        self,
        started: float,
        *,
        audit_id: uuid.UUID,
        status: str,
        retry_reason: str | None,
        error_code: str | None,
        message: str | None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_tokens: int | None = None,
    ) -> None:
        attempt = self._ledger.take() if self._ledger is not None else self._attempt
        self._attempt += 1
        audit_kwargs: _ModelAuditKwargs = {
            "audit_id": audit_id,
            "provider": self._provider,
            "model": self._model,
            "attempt": attempt,
            "retry_reason": retry_reason,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": cached_tokens,
            "dispatched": True if status == "OK" or input_tokens is not None else None,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "status": status,
            "error_code": error_code,
        }
        if self._audit_sink is not None:
            self._audit_sink.append(_model_audit_callback(self._writer, **audit_kwargs))
        else:
            await self._writer.record_model_invocation(**audit_kwargs)
        record_outcome(
            MODEL_INVOCATIONS_METRIC,
            status,
            {"provider": self._provider, "model": self._model},
        )


ProviderFactory = Callable[[SelectedModelCredential], ModelProvider]
SettlementOutcome = Literal["SUCCEEDED", "FAILED", "NOT_SENT", "UNKNOWN"]


@dataclass(frozen=True, slots=True)
class PoolCallScope:
    """一次模型池调用范围：冻结策略 + 非密钥成员引用 + 调用归属（都不含密钥）。

    `run_id` 是**解析/审计关联**的执行引用（`RuntimeExecutionRef(type="RUN", id=...)`）：Run 自己
    的调用与它的摘要都指向该 Run，提炼 job 指向来源 Run；`owner` 才是容量归属（Run / memory job /
    探针），两者对提炼 job 不同。`workload` 决定调度份额（交互不受份额门限制，后台按冻结权重让路
    并在老化后放行）。
    """

    tenant_id: str
    model_id: uuid.UUID
    run_id: uuid.UUID
    lease_owner: str
    policy: PoolExecutionPolicy
    members: tuple[MemberRef, ...]
    deadline_at: datetime
    owner: ModelCallOwner
    workload: WorkloadName


@dataclass(slots=True)
class _Emitted:
    """本回合是否已经把正文外发；`closed` 标记该尝试已结束——此后的迟到输出被 fence。"""

    value: bool = False
    closed: bool = False
    usage: ModelUsage = field(default_factory=ModelUsage)

    def observe(self, usage: ModelUsage) -> None:
        self.usage = usage


class _RotationRace(Exception):
    """轮换竞争：预占提交后解析出的 Key 身份与预占不一致（该预占必须按"确定未发送"释放）。"""


@dataclass(frozen=True, slots=True)
class _PoolAttempt:
    """一次资源池尝试：调度结果 + 已按冻结引用核验过身份与版本的当前密钥。"""

    allocation: ModelAllocation
    credential: SelectedModelCredential


def _pool_scope_for(request: ExecutorRequest) -> PoolCallScope | None:
    """本次 Run 是否走资源池链路：冻结池策略 + 非密钥成员 + 归属 + 受信解析客户端 + 期限。

    `model_members` 为空元组是**合法冻结事实**（该模型当前确实没有成员）⇒ 仍然启用池链路，
    由分配器按 `CREDENTIAL_MISSING` 明确失败，绝不回退到过渡解析的定义内密钥。
    缺受信解析客户端（测试/本地装配）或旧行（`model_members`/`model_pool` 缺键，读回 None、
    不补新默认）时退回直连 provider——那是这些调用点既有的冻结语义。
    """
    context, identity = request.run_context, request.execution_identity
    if (
        request.pool is None
        or request.model_members is None
        or request.credentials_client is None
        or context is None
        or identity is None
        or request.deadline_at is None
    ):
        return None
    return PoolCallScope(
        tenant_id=context.tenant_id,
        model_id=request.model.id,
        run_id=context.run_id,
        lease_owner=identity.owner,
        policy=request.pool,
        members=request.model_members,
        deadline_at=request.deadline_at,
        owner=RunCallOwner(run_id=context.run_id),
        workload="INTERACTIVE",
    )


def _summary_pool_scope_for(request: ExecutorRequest) -> PoolCallScope | None:
    """摘要调用的池化范围：冻结摘要模型 + 它的**冻结成员引用** + 后台份额。

    摘要与主调用共享同一物理资源上限（design §3.2/§3.3）：物理额度、计量身份与结算规则完全
    相同，只有工作负载份额是 `BACKGROUND`（高峰让路、老化后放行）。缺冻结成员事实（旧行/测试
    直构）时返回 None ⇒ 该层按既有直连语义跑，不补新默认。
    """
    context, identity, model = request.run_context, request.execution_identity, request.summary_model
    if (
        request.pool is None
        or request.summary_model_members is None
        or request.credentials_client is None
        or context is None
        or identity is None
        or model is None
        or request.deadline_at is None
    ):
        return None
    return PoolCallScope(
        tenant_id=context.tenant_id,
        model_id=model.id,
        run_id=context.run_id,
        lease_owner=identity.owner,
        policy=request.pool,
        members=request.summary_model_members,
        deadline_at=request.deadline_at,
        owner=RunCallOwner(run_id=context.run_id),
        workload="BACKGROUND",
    )


def reserved_tokens_for(request: ModelRequest, *, policy: PoolExecutionPolicy) -> int:
    """预占 = ceil(保守输入估算 × 冻结倍率) + 本次**实际发送**的最大输出预算（design §3.7）。"""
    max_tokens = request.max_tokens
    if max_tokens is None or max_tokens < 1:
        # 启用池时输出预算必须显式填写：不读未发送的同义字段，也不猜一个上限。
        # 这是**模型配置**缺失（不是用户请求参数错误），必须用独立错误码明示给用户与运维：
        # 落成 COMMON_VALIDATION_ERROR 会让 IM 用户看到「请求参数校验失败」，而实际要改的是模型定义。
        raise AppError(ErrorCode.MODEL_OUTPUT_BUDGET_INVALID)
    estimate = input_tokens_for_reservation(request, process_settings)
    return max(math.ceil(estimate * policy.input_estimate_multiplier) + max_tokens, 1)


def _usage_of(response: ModelResponse) -> ModelTokenUsage | None:
    """实际 usage：两个计数都在才算已知（缺一即保守保留预占，不假定供方未计费）。"""
    if response.input_tokens is None or response.output_tokens is None:
        return None
    return ModelTokenUsage(input_tokens=response.input_tokens, output_tokens=response.output_tokens)


async def _aclose_provider(provider: ModelProvider) -> None:
    """关闭一次尝试的上游 provider（每次尝试独立建连接池，谁造谁收）。"""
    closer = getattr(provider, "aclose", None)
    if closer is not None:
        await closer()


class PooledModelProvider:
    """把真实模型调用接入物理资源池（design §3.2/§3.3/§3.6）。

    每次上游尝试都是一条完整链路，两个短事务之间不持锁、锁内不联网：

    1. **短事务外**读冻结成员的**非密钥**候选元信息（当前 Key 计量身份/版本/额度组/冻结权重）；
    2. `ModelAllocator` 在池锁内选择成员并预占；**提交之后**才解析密钥；
    3. 按所选 `deployment_id`+`credential_id`+`expected_revision` 走 API-09 解析当前密钥，并
       校验返回的 `key_resource_id` 与预占一致；轮换竞争（409/身份不一致）按"确定未发送"释放
       该预占并**有界重选**——绝不拿新 Key 消费旧 Key 的槽位；
    4. 发上游期间按心跳续租；失约立即停手（取消本地调用），不把停手伪装成远端已结束；
    5. 结算按证据分档：成功按**实际 usage** 释放多余预占；远端已应答的失败释放槽位但保留
       token 预占（失败不假定供方未计费）；传输层失败/断流一律 UNKNOWN 保留占用；
    6. 无法核实远端结论时停止重发，保留占用及已经输出的代次。
    """

    def __init__(
        self,
        *,
        scope: PoolCallScope,
        allocator: ModelAllocator,
        capacity: ModelCapacityService,
        credentials: CredentialsClient,
        provider_factory: ProviderFactory,
        model: str,
        audit_writer: RuntimeAuditWriter | None = None,
        model_trace: ModelCallTrace | None = None,
        provider_name: str = PROVIDER_NAME,
        heartbeat_sec: float | None = None,
        reselection_limit: int = POOL_RESELECTION_LIMIT,
        wait_since: datetime | None = None,
        cancel_event: asyncio.Event | None = None,
        ledger: ModelAttemptLedger | None = None,
        session_factory_provider: SessionFactoryProvider = get_session_factory,
    ) -> None:
        self._scope = scope
        self._cancel_event = cancel_event
        self._allocator = allocator
        self._capacity = capacity
        self._credentials = credentials
        self._provider_factory = provider_factory
        self._model = model
        self._provider_name = provider_name
        self._audit_writer = audit_writer
        self._trace = model_trace
        self._heartbeat_sec = (
            heartbeat_sec if heartbeat_sec is not None else float(process_settings().model_call_heartbeat_sec)
        )
        self._reselection_limit = reselection_limit
        #: 本段模型等待起点：同一执行片段内的重试不刷新该预算（design §3.2/§3.7）
        self._wait_since = wait_since if wait_since is not None else datetime.now(UTC)
        #: 模型等待的持久阶段投影（B-236）：是否已写 WAITING_MODEL、原因与等待起点
        self._model_wait_stage = False
        self._model_wait_reason: str | None = None
        self._model_wait_queued_at: datetime | None = None
        #: 逐 attempt 审计序号账本：同一 Run 的主调用与摘要共用一份（序号不重复）
        self._ledger = ledger if ledger is not None else ModelAttemptLedger()
        self._session_factory_provider = session_factory_provider
        self._audited: AuditedModelProvider | None = None
        self._pending_audits: list[AuditCallback] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return await self._invoke(request, None)

    async def stream(self, request: ModelRequest, on_delta: DeltaCallback) -> ModelResponse:
        return await self._invoke(request, on_delta)

    async def aclose(self) -> None:
        """无常驻连接：每次尝试的上游 provider 在 `_send` 的 finally 里关闭。"""

    async def _invoke(self, request: ModelRequest, on_delta: DeltaCallback | None) -> ModelResponse:
        try:
            reserved_tokens = reserved_tokens_for(request, policy=self._scope.policy)
        except AppError as exc:
            if exc.code == ErrorCode.MODEL_OUTPUT_BUDGET_INVALID:
                # 配置缺陷必须有可定位的痕迹：错误码会以 RUN_FAILED 回给用户，日志带上模型与 Run。
                logger.warning(
                    "model_output_budget_invalid",
                    extra={
                        "tenant_id": self._scope.tenant_id,
                        "model_id": str(self._scope.model_id),
                        "run_id": str(self._scope.run_id),
                    },
                )
            raise
        emitted = _Emitted()
        started = time.monotonic()
        try:
            if images := prepared_images(request):
                images.remaining()
                try:
                    async with asyncio.timeout_at(images.deadline):
                        attempt = await self._select_and_reserve(reserved_tokens, request.attempt)
                except TimeoutError as exc:
                    raise ModelUnavailableError("model request timed out") from exc
            else:
                attempt = await self._select_and_reserve(reserved_tokens, request.attempt)
            upstream_started = time.monotonic()
            try:
                return await self._send(attempt, request, on_delta, emitted)
            finally:
                record_latency(
                    MODEL_CALL_SECONDS,
                    time.monotonic() - upstream_started,
                    {"stage": "upstream"},
                )
        except Exception:
            # 已产生正文后的失败：账本据此在下次 begin 显式分代（design §3.6）。
            # 重试与否由 `AgentRunner` 的重试预算裁决（可重试错误才重试；其余上抛即终态）。
            if emitted.value:
                self._note_partial_output()
            raise
        finally:
            record_latency(MODEL_CALL_SECONDS, time.monotonic() - started, {"stage": "total"})

    @property
    def _dispatch_policy(self) -> ModelDispatchPolicy:
        """冻结策略 → 分配器输入（`policy_hash` 由同一 `dispatch_policy_hash` 唯一确定）。"""
        policy = self._scope.policy
        return ModelDispatchPolicy.frozen(
            dispatch_epoch_sec=policy.dispatch_epoch_sec,
            interactive_weight=policy.interactive_weight,
            background_weight=policy.background_weight,
            aging_interval_sec=policy.aging_interval_sec,
        )

    async def _select_and_reserve(
        self, reserved_tokens: int, attempt: ModelAttempt,
    ) -> _PoolAttempt:
        """选择 + 预占 → 按冻结引用解析 Key；轮换竞争按未发送释放并有界重选。"""
        reselects = 0
        while True:
            reserve_started = time.monotonic()
            allocation = await self._allocate(self._scope.members, reserved_tokens, attempt.call_attempt_id)
            if allocation.reused or allocation.call_attempt_id != attempt.call_attempt_id:
                raise ModelOutcomeUnknown()
            attempt.reserved = True
            record_latency(
                MODEL_CALL_SECONDS,
                time.monotonic() - reserve_started,
                {"stage": "reserve"},
            )
            project_started = time.monotonic()
            try:
                await self._project_model_running()
            except asyncio.CancelledError:
                await self._release_unsent(allocation, reason="PROJECT_CANCELLED", error_code="CANCELLED")
                raise
            record_latency(
                MODEL_CALL_SECONDS,
                time.monotonic() - project_started,
                {"stage": "project_running"},
            )
            credentials_started = time.monotonic()
            try:
                credential = await self._resolve_selected(allocation)
            except _RotationRace:
                attempt.confirm("NOT_SENT")
                if reselects >= self._reselection_limit:
                    raise AppError(ErrorCode.MODEL_CREDENTIAL_CHANGED) from None
                reselects += 1
                await attempt.reselect()
                continue
            finally:
                record_latency(
                    MODEL_CALL_SECONDS,
                    time.monotonic() - credentials_started,
                    {"stage": "credentials"},
                )
            return _PoolAttempt(allocation=allocation, credential=credential)

    async def _allocate(
        self, candidates: Sequence[Any], reserved_tokens: int, attempt_id: uuid.UUID,
    ) -> ModelAllocation:
        """在冻结等待预算内退避重试，受限时将等待原因投影到 WAITING_MODEL。"""
        wait_until = min(
            self._wait_since + timedelta(seconds=self._scope.policy.model_wait_timeout_sec),
            self._scope.deadline_at,
        )
        deadline = self._scope.deadline_at
        while True:
            if self._cancel_event is not None and self._cancel_event.is_set():
                raise RunnerCancelled("cancelled while waiting for model capacity")
            if datetime.now(UTC) >= deadline:
                raise AppError(ErrorCode.MODEL_WAIT_TIMEOUT)
            allocate_started = time.monotonic()
            try:
                allocation = await self._allocator.allocate(
                    tenant_id=self._scope.tenant_id,
                    lease_owner=self._scope.lease_owner,
                    model_id=self._scope.model_id,
                    request=ModelAllocationRequest(
                        call_attempt_id=attempt_id,
                        owner=self._scope.owner,
                        workload=self._scope.workload,
                        deadline_at=self._scope.deadline_at,
                        reserved_tokens=reserved_tokens,
                        wait_since=self._wait_since,
                    ),
                    candidates=candidates,
                    policy=self._dispatch_policy,
                )
            except AppError as exc:
                data = exc.data if isinstance(exc.data, Mapping) else {}
                reason = CapacityReason.parse(data.get("reason"))
                if (exc.code != str(ErrorCode.MODEL_CAPACITY_UNAVAILABLE)
                        or not reason.denied or reason == CapacityReason.REQUEST_TOO_LARGE):
                    raise
                retry_started = time.monotonic()
                await self._project_model_wait(exc, wait_until=wait_until)
                await self._wait_for_capacity(wait_until)
                record_latency(
                    MODEL_CALL_SECONDS,
                    time.monotonic() - retry_started,
                    {"stage": "retry_wait"},
                )
                if datetime.now(UTC) >= wait_until:
                    raise  # 保留最后的容量拒因，禁止在预算到期后再申请一次。
                continue
            record_latency(MODEL_CALL_SECONDS, time.monotonic() - allocate_started, {"stage": "allocate"})
            return allocation

    async def _wait_for_capacity(self, until: datetime) -> None:
        remaining = (until - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return
        delay = min(remaining, POOL_CAPACITY_RETRY_INTERVAL_SEC * random.uniform(0.8, 1.2))
        if self._cancel_event is None:
            await asyncio.sleep(delay)
            return
        try:
            async with asyncio.timeout(delay):
                await self._cancel_event.wait()
        except TimeoutError:
            return
        raise RunnerCancelled("cancelled while waiting for model capacity")

    async def _project_model_wait(self, exc: AppError, *, wait_until: datetime) -> None:
        """额度受限：把 WAITING_MODEL 投影落库（同原因重试不重复写；失败降级可见）。"""
        from .execution_status import normalized_queue_reason, persist_model_wait

        if not isinstance(self._scope.owner, RunCallOwner):
            return
        data = exc.data if isinstance(exc.data, Mapping) else {}
        raw = normalized_queue_reason(data.get("reason"))
        reason = "WORKLOAD_SHARE" if raw == "WORKLOAD_SHARE" else "NO_CAPACITY"
        if self._model_wait_stage and reason == self._model_wait_reason:
            return
        if self._model_wait_queued_at is None:
            self._model_wait_queued_at = datetime.now(UTC)
        try:
            await persist_model_wait(
                self._session_factory_provider,
                tenant_id=self._scope.tenant_id,
                run_id=self._scope.run_id,
                lease_owner=self._scope.lease_owner,
                reason=reason,
                queued_at=self._model_wait_queued_at,
                deadline_at=wait_until,
            )
        except (SQLAlchemyError, ValueError) as failure:
            record_outcome(RUN_STAGE_PROJECTION_METRIC, "failed", {"stage": "WAITING_MODEL"})
            logger.warning(
                "run_stage_projection_failed",
                extra={
                    "run_id": str(self._scope.run_id),
                    "stage": "WAITING_MODEL",
                    "error": type(failure).__name__,
                },
            )
        else:
            record_outcome(RUN_STAGE_PROJECTION_METRIC, "ok", {"stage": "WAITING_MODEL"})
        self._model_wait_stage, self._model_wait_reason = True, reason

    async def _project_model_running(self) -> None:
        """额度恢复：清排队投影并写 `RUNNING`（只在等待过时执行；失败降级可见）。"""
        from .execution_status import persist_model_running

        if not self._model_wait_stage:
            return
        self._model_wait_stage = False
        if not isinstance(self._scope.owner, RunCallOwner):
            return
        try:
            await persist_model_running(
                self._session_factory_provider,
                tenant_id=self._scope.tenant_id,
                run_id=self._scope.run_id,
                lease_owner=self._scope.lease_owner,
            )
        except SQLAlchemyError as failure:
            record_outcome(RUN_STAGE_PROJECTION_METRIC, "failed", {"stage": "RUNNING"})
            logger.warning(
                "run_stage_projection_failed",
                extra={
                    "run_id": str(self._scope.run_id),
                    "stage": "RUNNING",
                    "error": type(failure).__name__,
                },
            )
        else:
            record_outcome(RUN_STAGE_PROJECTION_METRIC, "ok", {"stage": "RUNNING"})

    async def _resolve_selected(self, allocation: ModelAllocation) -> SelectedModelCredential:
        """按冻结引用解析所选成员的当前密钥，并校验身份与预占一致（design §3.3 调用链）。"""
        member = allocation.member
        payload = ResolveCredentialsRequest(
            execution_ref=RuntimeExecutionRef(type="RUN", id=self._scope.run_id),
            model_id=self._scope.model_id,
            deployment_id=member.deployment_id,
            credential_id=member.credential_id,
            expected_revision=member.credential_revision,
        )
        try:
            data = await self._credentials.resolve_credentials(
                tenant_id=self._scope.tenant_id,
                payload=payload.model_dump(mode="json"),
                trace_id=current_trace_id() or "",
            )
            credential = SelectedModelCredential.model_validate(data.get("model"))
        except asyncio.CancelledError:
            await self._release_unsent(allocation, reason="RESOLVE_CANCELLED", error_code="CANCELLED")
            raise
        except AppError as exc:
            if exc.code != str(ErrorCode.MODEL_CREDENTIAL_CHANGED):
                await self._release_unsent(allocation, reason="RESOLVE_FAILED", error_code=exc.code)
                raise
            await self._release_unsent(allocation, reason="CREDENTIAL_CHANGED", error_code=exc.code)
            raise _RotationRace from exc
        except (ValidationError, AttributeError) as exc:
            await self._release_unsent(
                allocation, reason="RESOLVE_INVALID", error_code=str(ErrorCode.COMMON_INTERNAL_ERROR)
            )
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc
        except Exception:
            await self._release_unsent(
                allocation, reason="RESOLVE_FAILED", error_code=str(ErrorCode.COMMON_INTERNAL_ERROR)
            )
            raise
        if (
            credential.model_id != self._scope.model_id
            or credential.credential_revision != member.credential_revision
            or credential.quota_group_id != member.quota_group_id
            or credential.deployment_id != member.deployment_id
            or credential.credential_id != member.credential_id
            or credential.key_resource_id != member.key_resource_id
        ):
            await self._release_unsent(
                allocation, reason="KEY_IDENTITY_MISMATCH", error_code=str(ErrorCode.MODEL_CREDENTIAL_CHANGED)
            )
            raise _RotationRace
        return credential

    async def _release_unsent(self, allocation: ModelAllocation, *, reason: str, error_code: str) -> None:
        """确定未发送：释放该预占，并把该 attempt 审计与 NOT_SENT 证据同事务提交。"""
        if allocation.reused:
            # REUSED 由同 attempt 其他请求创建，可能已经派发；不能按未发送释放，交给过期/UNKNOWN 对账。
            logger.warning(
                "model_call_reused_unsent_release_skipped",
                extra={"run_id": str(self._scope.run_id), "reason": reason},
            )
            return
        audit = self._attempt_audit_callback(
            audit_id=allocation.call_attempt_id, status="RETRY", retry_reason=reason, error_code=error_code
        )
        release = await self._capacity.release_unsent(
            tenant_id=self._scope.tenant_id,
            call_attempt_id=allocation.call_attempt_id,
            epoch=allocation.lease_epoch,
            lease_owner=allocation.lease_owner,
            routing=allocation.routing,
            audit=audit,
        )

        if release.state != "SETTLED":
            raise ModelOutcomeUnknown()

    def _attempt_audit_callback(
        self, *, audit_id: uuid.UUID, status: str, retry_reason: str, error_code: str
    ) -> AuditCallback | None:
        if self._audit_writer is None:
            return None
        return _model_audit_callback(
            self._audit_writer,
            audit_id=audit_id,
            provider=self._provider_name,
            model=self._model,
            attempt=self._ledger.take(),
            retry_reason=retry_reason,
            input_tokens=None,
            output_tokens=None,
            cached_tokens=None,
            dispatched=False if retry_reason != "LEASE_LOST" else None,
            latency_ms=None,
            status=status,
            error_code=error_code,
        )

    async def _record_attempt(
        self, *, audit_id: uuid.UUID, status: str, retry_reason: str, error_code: str,
    ) -> None:
        """逐 attempt 审计：资源池的每次尝试（含失去租约）都有自己的审计行与尝试序号。"""
        callback = self._attempt_audit_callback(
            audit_id=audit_id, status=status, retry_reason=retry_reason, error_code=error_code
        )
        if callback is not None:
            self._pending_audits.append(callback)

    def _audited_for(self, inner: ModelProvider) -> ModelProvider:
        """把每次尝试的上游 provider 接到同一个审计包装上（尝试序号跨尝试连续）。"""
        if self._audit_writer is None:
            return inner
        if self._audited is None:
            self._audited = AuditedModelProvider(
                inner,
                self._audit_writer,
                model=self._model,
                provider=self._provider_name,
                model_trace=self._trace,
                ledger=self._ledger,
                audit_sink=self._pending_audits,
            )
        else:
            self._audited.bind(inner)
        return self._audited

    async def _prepare_dispatch(self, attempt: _PoolAttempt, request: ModelRequest) -> ModelRequest:
        images = prepared_images(request)
        if images is None:
            return request
        try:
            return await images.for_endpoint(request, attempt.credential.base_url)
        except ImageError as exc:
            record_model_images("rejected")
            await self._release_unsent(attempt.allocation, reason="IMAGE_LIMIT", error_code=exc.code)
            raise AppError(exc.code) from exc
        except (asyncio.CancelledError, Exception) as exc:
            code = "MODEL_UNAVAILABLE" if isinstance(exc, ModelUnavailableError) else "CANCELLED"
            await self._release_unsent(attempt.allocation, reason="IMAGE_PREPARE_FAILED", error_code=code)
            raise

    async def _send(
        self,
        attempt: _PoolAttempt,
        request: ModelRequest,
        on_delta: DeltaCallback | None,
        emitted: _Emitted,
    ) -> ModelResponse:
        """发上游（带续租心跳）并按证据结算；上游 provider 每次尝试独立创建并关闭。"""
        allocation = attempt.allocation
        request = await self._prepare_dispatch(attempt, request)
        if self._cancel_event is not None and self._cancel_event.is_set():
            await self._release_unsent(allocation, reason="CANCELLED", error_code="CANCELLED")
            request.attempt.confirm("NOT_SENT")
            raise RunnerCancelled("cancelled before model send")
        if min(allocation.lease_until, self._scope.deadline_at) <= datetime.now(UTC):
            await self._release_unsent(
                allocation,
                reason="LEASE_EXPIRED",
                error_code=str(ErrorCode.MODEL_CALL_LEASE_LOST),
            )
            request.attempt.confirm("NOT_SENT")
            raise ModelUnavailableError("model call lease expired before send")
        inner = self._provider_factory(attempt.credential)
        provider = self._audited_for(inner)
        lost, stop = asyncio.Event(), asyncio.Event()
        renewer = asyncio.create_task(self._renew_loop(attempt.allocation, stop=stop, lost=lost))
        try:
            response = await self._call_until_lost(provider, request, on_delta, emitted, lost)
        except asyncio.CancelledError:
            await self._mark_unknown_quietly(attempt.allocation)
            raise
        except Exception as exc:
            proof = rejection_proof(exc)
            await self._settle(
                allocation, outcome="FAILED" if proof else "UNKNOWN", usage=None, proof=proof,
            )
            if proof:
                limited = isinstance(exc, ProviderRateLimited)
                request.attempt.confirm("RATE_LIMITED" if limited else "REJECTED")
            raise
        finally:
            stop.set()
            emitted.closed = True  # 本尝试结束：此后的迟到输出不得并入正文
            renewer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renewer
            await _aclose_provider(inner)
        await self._settle_response(attempt.allocation, response)
        request.attempt.confirm("SUCCEEDED")
        return response

    def _note_partial_output(self) -> None:
        """已产生正文后的失败：账本据此在下一次 `begin` 显式分代（design §3.6）。"""
        if self._trace is not None:
            self._trace.note_failure_after_output()

    async def _call_until_lost(
        self,
        provider: ModelProvider,
        request: ModelRequest,
        on_delta: DeltaCallback | None,
        emitted: _Emitted,
        lost: asyncio.Event,
    ) -> ModelResponse:
        """发上游并监听失约：续租失败立即停手，本地调用取消（远端未知仍保留 UNKNOWN 占额）。"""
        call = asyncio.create_task(self._call(provider, request, on_delta, emitted))
        lost_wait = asyncio.create_task(lost.wait())
        try:
            done, _ = await asyncio.wait({call, lost_wait}, return_when=asyncio.FIRST_COMPLETED)
            if call in done:
                return await call
            call.cancel()
            emitted.closed = True  # 停手即围栏：被放弃尝试的迟到输出不得并入正文
            with contextlib.suppress(asyncio.CancelledError):
                await call
            # 被取消的调用不会走审计包装的错误分支：停手本身必须留一条 attempt 审计
            await self._record_attempt(
                audit_id=request.attempt.call_attempt_id, status="ERROR",
                retry_reason="LEASE_LOST",
                error_code=str(ErrorCode.MODEL_CALL_LEASE_LOST),
            )
            raise ModelUnavailableError("model call lease lost")
        finally:
            # 外层取消时 asyncio.wait 不会取消子任务；必须先停掉物理请求再关闭 provider。
            call.cancel()
            lost_wait.cancel()
            await asyncio.gather(call, lost_wait, return_exceptions=True)

    async def _call(
        self,
        provider: ModelProvider,
        request: ModelRequest,
        on_delta: DeltaCallback | None,
        emitted: _Emitted,
    ) -> ModelResponse:
        streamer = getattr(provider, "stream", None)
        if on_delta is None or streamer is None:
            return await provider.complete(request)

        async def tracked(text: str) -> None:
            if emitted.closed:
                return  # 尝试已结束/被放弃：迟到输出被 fence（design §3.6）
            emitted.value = True
            await on_delta(text)

        return await cast(StreamingModelProvider, provider).stream(request, tracked)

    async def _renew_loop(
        self, allocation: ModelAllocation, *, stop: asyncio.Event, lost: asyncio.Event
    ) -> None:
        """调用期间续租心跳：成功更新本地 lease_until；失约或控制不可达超过已知有效期即停手。"""
        known_until = allocation.lease_until
        while not stop.is_set():
            remaining = (known_until - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                self._lease_lost(lost, allocation, code=str(ErrorCode.MODEL_CALL_LEASE_LOST))
                return
            try:
                await asyncio.wait_for(
                    stop.wait(), timeout=min(self._heartbeat_sec, remaining)
                )
                return
            except TimeoutError:
                pass
            now = datetime.now(UTC)
            if now >= known_until:
                self._lease_lost(lost, allocation, code=str(ErrorCode.MODEL_CALL_LEASE_LOST))
                return
            try:
                async with asyncio.timeout((known_until - now).total_seconds()):
                    renewal = await self._capacity.renew(
                        tenant_id=self._scope.tenant_id,
                        call_attempt_id=allocation.call_attempt_id,
                        epoch=allocation.lease_epoch,
                        lease_owner=allocation.lease_owner,
                        deadline_at=self._scope.deadline_at,
                        routing=allocation.routing,
                    )
            except TimeoutError:
                self._lease_lost(lost, allocation, code=str(ErrorCode.MODEL_CALL_LEASE_LOST))
                return
            except AppError as exc:
                if exc.code == ErrorCode.MODEL_CALL_LEASE_LOST:
                    self._lease_lost(lost, allocation, code=exc.code)
                    return
                logger.warning(
                    "model_call_renew_failed",
                    extra={"run_id": str(self._scope.run_id), "code": exc.code},
                )
                continue
            except Exception as exc:  # noqa: BLE001 —— 心跳是后台任务，瞬时故障有界重试
                logger.warning(
                    "model_call_renew_failed",
                    extra={"run_id": str(self._scope.run_id), "error": type(exc).__name__},
                )
                continue
            if renewal.lease_until > known_until:
                known_until = renewal.lease_until
                allocation.lease_until = known_until

    def _lease_lost(
        self, lost: asyncio.Event, allocation: ModelAllocation, *, code: str
    ) -> None:
        del allocation
        logger.warning(
            "model_call_lease_lost",
            extra={"run_id": str(self._scope.run_id), "code": code},
        )
        record_outcome(
            MODEL_INVOCATIONS_METRIC,
            "LEASE_LOST",
            {"provider": self._provider_name, "model": self._model},
        )
        lost.set()

    async def _settle_response(self, allocation: ModelAllocation, response: ModelResponse) -> None:
        """按响应结算：有收尾信号才算远端确认结束；缺 usage 一律保守保留预占。"""
        if not response.finish_reason:
            # 断流：连接结束但没有收尾信号 ⇒ 无法确认远端结束，保留 UNKNOWN 占用
            logger.warning(
                "model_stream_truncated",
                extra={"run_id": str(self._scope.run_id), "model": self._model},
            )
            record_outcome(
                MODEL_INVOCATIONS_METRIC,
                "UNKNOWN",
                {"provider": self._provider_name, "model": self._model},
            )
            await self._settle(allocation, outcome="UNKNOWN", usage=None, proof=None)
            raise ModelOutcomeUnknown()
        await self._settle(
            allocation,
            outcome="SUCCEEDED",
            usage=_usage_of(response),
            proof=RemoteCompletionProof(
                kind="PROVIDER_CONFIRMED",
                reference=f"{self._provider_name}:{response.finish_reason}",
                completed_at=datetime.now(UTC),
            ),
        )

    async def _mark_unknown_quietly(self, allocation: ModelAllocation) -> None:
        """取消/异常退出：无法确认远端结束 ⇒ UNKNOWN 保留占用（绝不当作"未发送"释放）。"""
        try:
            await self._capacity.mark_unknown(
                tenant_id=self._scope.tenant_id,
                call_attempt_id=allocation.call_attempt_id,
                epoch=allocation.lease_epoch,
                lease_owner=allocation.lease_owner,
                routing=allocation.routing,
                audit=self._take_pending_audit(),
            )
        except (AppError, SQLAlchemyError) as exc:
            logger.warning(
                "model_call_unknown_mark_failed",
                extra={
                    "run_id": str(self._scope.run_id),
                    "code": exc.code if isinstance(exc, AppError) else type(exc).__name__,
                },
            )

    def _take_pending_audit(self) -> AuditCallback | None:
        if not self._pending_audits:
            return None
        pending = list(self._pending_audits)
        self._pending_audits.clear()
        audit = pending[0] if len(pending) == 1 else None

        async def write(session: Any) -> None:
            for callback in pending:
                await callback(session)

        if audit is not None:
            return audit
        return write

    async def _settle(
        self,
        allocation: ModelAllocation,
        *,
        outcome: SettlementOutcome,
        usage: ModelTokenUsage | None,
        proof: RemoteCompletionProof | None,
    ) -> None:
        """结算未确认时禁止重发。已提交的完整成功回复不依赖 Redis 释放槽位。"""
        try:
            release = await self._capacity.settle(
                tenant_id=self._scope.tenant_id,
                call_attempt_id=allocation.call_attempt_id,
                settlement=ModelCallSettlement(
                    epoch=allocation.lease_epoch,
                    lease_owner=allocation.lease_owner,
                    outcome=outcome,
                    usage=usage,
                    remote_completion=proof,
                ),
                routing=allocation.routing,
                audit=self._take_pending_audit(),
            )
            if outcome != "UNKNOWN" and release.state != "SETTLED":
                raise ModelOutcomeUnknown()
        except (AppError, SQLAlchemyError) as exc:
            logger.warning(
                "model_call_settle_failed",
                extra={
                    "run_id": str(self._scope.run_id),
                    "code": exc.code if isinstance(exc, AppError) else type(exc).__name__,
                },
            )
            record_outcome(
                MODEL_INVOCATIONS_METRIC,
                "SETTLE_FAILED",
                {"provider": self._provider_name, "model": self._model},
            )
            if isinstance(exc, SuccessReplayPending) and outcome == "SUCCEEDED":
                return
            raise ModelOutcomeUnknown() from exc


def _tool_kind(name: str) -> str:
    return "MCP" if name.startswith(MCP_TOOL_PREFIX) else "SKILL"


def _args_hash(arguments: Mapping[str, Any]) -> str:
    canonical = json.dumps(dict(arguments), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _tool_error_code(exc: BaseException) -> str:
    """工具异常 → `tool_call_audit.error_code`。

    不只是 `AppError`：各工具自己的错误类型（`AttachmentToolError`/`ArchiveToolError`/
    `SkillToolError`/`MemoryToolError`…）**一律带 `.code`**，此前却统统落进兜底、被记成
    `COMMON_INTERNAL_ERROR` —— 于是"附件不存在""ZIP 超限"和"运行时真炸了"在审计里长得
    一模一样，按错误码做的统计也就没有意义（2026-10-03 review）。

    无 `.code` 的异常才是真的意外，保持兜底码。
    """
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    return str(ErrorCode.COMMON_INTERNAL_ERROR)


@dataclass(frozen=True, slots=True)
class _RoundCall:
    """本回合一次调用的缓冲：判定要用的工具定义 + 审计要用的字段。"""

    definition: ToolDefinition
    status: str
    error_code: str | None
    started_wall: datetime
    latency_ms: int
    args_hash: str
    args_preview: dict[str, Any]
    outcome: ExecutionOutcome | None = None
    #: 审核元数据（来自 `ToolExecutionAudit.audit`）：审计三列 + adjudication 诊断。
    audit: Mapping[str, Any] | None = None


class ToolCallRecorder:
    """工具执行统一包装：**整轮批次预算** + 审计 + 把产物 id 交给上层报事件。

    判定单元是**回合**而不是单条调用（design ADR-04）：单条超阈值要落盘，多条**合计**超整轮预算
    也要落盘 —— 后者只有把本轮全部结果放在一起看才算得出。所以 `__call__` 不再逐条外置，改为把
    结果与审计字段缓存进本回合缓冲；回合末由 `finish_round` 一次性判定、批量落盘（失败整批回滚）、
    把被外置的结果换成引用，再逐条写审计行。产物 id 因此赶得上 `tool.completed`（它进了
    canonical 行，历史重建靠它把产物找回来）。
    """

    def __init__(
        self,
        *,
        context: ExecutorRunContext,
        audit_writer: RuntimeAuditWriter | None,
        artifact_writer: ArtifactResultWriter | None,
        settings: ToolResultBudget | None = None,
        inline_calls: set[str] | None = None,
        credential_canaries: tuple[str, ...] = (),
    ) -> None:
        self._context = context
        self._audit = audit_writer
        self._artifacts = artifact_writer
        self._settings = settings or derive_tool_result_budget()
        self._round: dict[str, _RoundCall] = {}
        self._inline_calls = inline_calls
        self._deferred = False
        self._credential_canaries = credential_canaries
        self._previews: dict[str, dict[str, JsonValue]] = {}
        self._prepared_meta: dict[str, dict[str, JsonValue]] = {}

    async def _safe_record_audit(self, **kwargs: Any) -> None:
        """审计写失败只告警，不能反过来影响工具执行结果。

        必须落在 **`ToolCallRecorder`**（本回合缓冲的持有者，也是 `record`/`_flush_audit` 的调用方）
        上：`record` 用 `self._safe_record_audit(...)` 落审计行，`self._audit` 只在本类 `__init__` 里
        赋值。曾错放到 `AgentRunnerExecutor`（它没有 `_audit`），使每次落审计都抛
        `AttributeError`，被 `runner` 吞成 `tool_round_results_failed` warning，导致整轮审计行与
        产物外置全丢。
        """
        audit = self._audit
        if audit is None:
            return
        try:
            await audit.record_tool_call(**kwargs)
        except Exception:
            logger.warning("tool call audit write failed", exc_info=True)

    def prepare(self, call: PreparedToolCall) -> None:
        self._previews[call.call_id] = _preview_args(
            call.arguments,
            tool_name=call.tool_name,
            args_hash=call.args_hash,
            status="PREPARED",
            canaries=self._credential_canaries,
        )
        self._prepared_meta[call.call_id] = {
            "tool_name": call.tool_name,
            "prepared_args_hash": call.args_hash,
            "started_at": datetime.now(UTC).isoformat(),
        }

    def prepare_adjudication(self, call_id: str, audit: Mapping[str, JsonValue]) -> None:
        # Local handoff snapshots the call before the handler returns DEFERRED.
        meta = self._prepared_meta.get(call_id)
        if meta is not None:
            meta["adjudication"] = dict(audit)

    def deferred_audit_snapshot(self, call_id: str) -> dict[str, Any] | None:
        """Metadata for a deferred (local Skill) call; final audit is written at result commit."""
        preview = self._previews.get(call_id)
        meta = self._prepared_meta.get(call_id)
        if preview is None or meta is None:
            return None
        return {
            **meta,
            "tool_kind": _tool_kind(str(meta["tool_name"])),
            "args_preview_json": dict(preview),
        }

    def mark_deferred_handed_off(self, call_id: str) -> None:
        self._deferred = True
        self._previews.pop(call_id, None)
        self._prepared_meta.pop(call_id, None)

    async def __call__(
        self,
        definition: ToolDefinition,
        arguments: Mapping[str, Any],
        handler: ToolHandler,
        *,
        call: ToolCall,
    ) -> ToolResult:
        """执行一次工具并**只做缓冲**：落盘与否要等本轮结果到齐（ADR-04）。"""
        registry = ToolRegistry()
        registry.register(replace(definition, handler=handler))
        pipeline = ToolExecutionPipeline(registry=registry, audit=self)
        prepared = pipeline.prepare(
            call_id=call.call_id, tool_name=definition.name, arguments=arguments
        )
        return (await pipeline.execute(prepared)).result

    async def record(self, event: ToolExecutionAudit) -> None:
        call = event.prepared
        if event.status == "DEFERRED":
            self._previews.pop(call.call_id, None)
            self._prepared_meta.pop(call.call_id, None)
            return
        status = (
            "OK"
            if event.status == "SUCCEEDED"
            else "DENY"
            if event.status == "POLICY_DENIED"
            else "PENDING_REVIEW"
            if event.status == "PENDING_REVIEW"
            else "ERROR"
        )
        previous = self._round.get(call.call_id)
        # A transport retry reuses the prepared call and publishes one final ToolResult.
        preview = (
            previous.args_preview
            if previous is not None
            else self._previews.pop(call.call_id, None)
        )
        if preview is None:
            preview = _preview_args(
                call.arguments,
                tool_name=call.tool_name,
                args_hash=call.args_hash,
                status="PREPARED",
                canaries=self._credential_canaries,
            )
        self._prepared_meta.pop(call.call_id, None)
        if call.tool_name == "remember":
            preview["status"] = status
        record_outcome(
            TOOL_CALLS_METRIC, status, {"kind": _tool_kind(call.tool_name), "tool": call.tool_name}
        )
        if event.definition is None or status in ("DENY", "PENDING_REVIEW"):
            if self._audit is not None:
                retryable, retry_disposition, agent_disposition, diagnostic = _control_facts(
                    event.outcome
                )
                adjudication = adjudication_columns(event.audit)
                merged_diagnostic = merge_adjudication_diagnostic(diagnostic, event.audit)
                diagnostic = dict(merged_diagnostic) if merged_diagnostic is not None else None
                await self._safe_record_audit(
                    tool_call_id=call.call_id,
                    tool_name=call.tool_name,
                    tool_kind=_tool_kind(call.tool_name),
                    prepared_args_hash=call.args_hash,
                    args_preview_json=preview,
                    status=status,
                    start_time=event.started_at,
                    end_time=datetime.now(UTC),
                    latency_ms=event.latency_ms,
                    error_code=event.error_code,
                    error_message=(
                        event.outcome.error_message if event.outcome else None
                    ),
                    business_status=(
                        str(event.outcome.business_status) if event.outcome else None
                    ),
                    failure_layer=str(event.outcome.failure_layer) if event.outcome else None,
                    execution_status=(
                        event.outcome.execution_status.value
                        if event.outcome and event.outcome.execution_status else None
                    ),
                    exit_code=event.outcome.exit_code if event.outcome else None,
                    output_truncated=(
                        event.outcome.evidence.output_truncated if event.outcome else None
                    ),
                    evidence_preview=event.outcome.evidence.preview if event.outcome else None,
                    retryable=retryable,
                    retry_disposition=retry_disposition,
                    agent_disposition=agent_disposition,
                    diagnostic_json=diagnostic,
                    **adjudication,
                )
            return
        self._round[call.call_id] = _RoundCall(
            definition=event.definition,
            status=status,
            error_code=event.error_code,
            started_wall=event.started_at,
            latency_ms=event.latency_ms,
            args_hash=call.args_hash,
            args_preview=preview,
            outcome=event.outcome,
            audit=event.audit,
        )

    async def finish_round(self, results: Sequence[ToolResult]) -> Sequence[ToolResult]:
        """整轮判定 → 批量落盘 → 替换内容 → 逐条写审计行。返回与入参**等长同序**的结果。"""
        if not results:
            return tuple(results)
        call_ids = [result.call_id for result in results]
        contents = [result.content for result in results]
        if self._deferred:
            if self._inline_calls is not None:
                self._inline_calls.update(
                    key for key, record in self._round.items()
                    if not record.definition.externalizable_result
                )
            await self._flush_audit(call_ids, {})
            self._deferred = False
            return tuple(results)
        selected = self._select(call_ids, contents)
        references, audit_written = await self._persist(call_ids, contents, selected)
        if not audit_written:
            await self._flush_audit(call_ids, references)
        replaced: list[ToolResult] = []
        for result, call_id in zip(results, call_ids, strict=True):
            reference = references.get(call_id)
            if reference is None:
                replaced.append(result)
                continue
            replaced.append(
                replace(
                    result,
                    content=reference_payload(reference),
                    artifacts=(
                        *result.artifacts,
                        ArtifactRef(
                            artifact_id=str(reference["artifact_id"]),
                            media_type="text/plain",
                            checksum=str(reference["checksum"]),
                            size=int(reference["size"]),
                        ),
                    ),
                )
            )
        return tuple(replaced)

    def _select(self, call_ids: list[str], contents: list[str]) -> set[int]:
        """本回合要外置的下标：内容投递类按内联上限**单条**判定且不进整轮预算，其余走整轮选取。"""
        forced: set[int] = set()
        candidates: list[RoundCandidate] = []
        for index, (call_id, content) in enumerate(zip(call_ids, contents, strict=True)):
            record = self._round.get(call_id)
            size = len(content.encode("utf-8"))
            if record is not None and not record.definition.externalizable_result:
                # 内容投递类工具（`load_skill` / `read_skill_resource`）的返回**就是要给模型读的
                # 正文**，按 8KB 截成预览等于把工具废掉（2026-10-01 事故：8320 字节的
                # `load_skill` 返回值被外置，模型只拿到 400 字符预览，而且**没有任何报错**，
                # 两侧行为差异直到与另一产品对比才暴露）。
                if size > MAX_INLINE_RESULT_BYTES:
                    forced.add(index)
                continue
            candidates.append(RoundCandidate(call_id, size))
        chosen = set(
            select_round_persists(
                candidates,
                persist_threshold_bytes=self._settings.persist_threshold_bytes,
                round_budget_bytes=self._settings.round_budget_bytes,
            )
        )
        forced.update(index for index, call_id in enumerate(call_ids) if call_id in chosen)
        return forced

    async def _persist(
        self, call_ids: list[str], contents: list[str], selected: set[int]
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """批量落盘并尽量把工具审计批插到同一事务；落盘失败回退内联且审计仍单独批写。"""
        if not selected or self._artifacts is None:
            return {}, False
        payload = [
            (call_ids[index], self._tool_name(call_ids[index]), contents[index]) for index in sorted(selected)
        ]
        try:
            async with get_session_factory()() as session:

                async def write_audit(
                    audit_session: Any, references: Mapping[str, Mapping[str, Any]]
                ) -> None:
                    entries = self._audit_entries(call_ids, references)
                    if entries and self._audit is not None:
                        await self._write_audit_entries(entries, session=audit_session)

                references = await self._artifacts.persist_round_results_with_session(
                    session,
                    tenant_id=self._context.tenant_id,
                    conversation_id=self._context.conversation_id,
                    run_id=self._context.run_id,
                    task_id=None,
                    results=payload,
                    preview_head_bytes=self._settings.preview_head_bytes,
                    preview_tail_bytes=self._settings.preview_tail_bytes,
                    before_commit=write_audit,
                )
            self._drop_audit_round(call_ids)
            return references, True
        except Exception as exc:  # noqa: BLE001 —— 退化后正文照旧内联，Run 不受失败外置影响
            logger.warning(
                "tool_round_persist_failed",
                extra={"run_id": str(self._context.run_id), "error": str(exc)},
            )
            return {}, False

    def _tool_name(self, call_id: str) -> str:
        record = self._round.get(call_id)
        return record.definition.name if record is not None else ""

    def _audit_entries(
        self, call_ids: Sequence[str], references: Mapping[str, Mapping[str, Any]]
    ) -> list[ToolCallAuditEntry]:
        entries: list[ToolCallAuditEntry] = []
        for call_id in call_ids:
            record = self._round.get(call_id)
            if record is None or self._audit is None:
                continue
            reference = references.get(call_id)
            outcome = record.outcome
            retryable, retry_disposition, agent_disposition, diagnostic = _control_facts(outcome)
            adjudication = adjudication_columns(record.audit)
            merged_diagnostic = merge_adjudication_diagnostic(diagnostic, record.audit)
            diagnostic = dict(merged_diagnostic) if merged_diagnostic is not None else None
            entries.append(
                ToolCallAuditEntry(
                    tool_call_id=call_id,
                    tool_name=record.definition.name,
                    tool_kind=_tool_kind(record.definition.name),
                    prepared_args_hash=record.args_hash,
                    args_preview_json=record.args_preview,
                    status=record.status,
                    start_time=record.started_wall,
                    end_time=datetime.now(UTC),
                    latency_ms=record.latency_ms,
                    error_code=record.error_code,
                    error_message=(
                        outcome.error_message if outcome else None
                    ),
                    artifact_id=uuid.UUID(str(reference["artifact_id"])) if reference else None,
                    business_status=str(outcome.business_status) if outcome else None,
                    failure_layer=str(outcome.failure_layer) if outcome else None,
                    execution_status=(
                        outcome.execution_status.value
                        if outcome and outcome.execution_status else None
                    ),
                    exit_code=outcome.exit_code if outcome else None,
                    output_truncated=outcome.evidence.output_truncated if outcome else None,
                    evidence_preview=outcome.evidence.preview if outcome else None,
                    retryable=retryable,
                    retry_disposition=retry_disposition,
                    agent_disposition=agent_disposition,
                    diagnostic_json=diagnostic,
                    # 无审核（非 external / 未触发）时 `adjudication_columns` 返回空 dict，
                    # 这些列必须保持 NULL，不能硬下标。
                    adjudication_decision=adjudication.get("adjudication_decision"),
                    adjudicator_ref=adjudication.get("adjudicator_ref"),
                    final_command_hash=adjudication.get("final_command_hash"),
                    risk_level=adjudication.get("risk_level"),
                )
            )
        return entries

    def _drop_audit_round(self, call_ids: Sequence[str]) -> None:
        for call_id in call_ids:
            self._round.pop(call_id, None)

    async def _write_audit_entries(
        self, entries: Sequence[ToolCallAuditEntry], *, session: Any | None = None
    ) -> None:
        if self._audit is None:
            return
        if session is not None:
            outcomes = await self._audit.record_tool_calls(entries, session=session)
        else:
            async with get_session_factory()() as owned:
                async with owned.begin():
                    outcomes = await self._audit.record_tool_calls(entries, session=owned)
        for outcome in outcomes:
            if outcome.error is not None:
                logger.warning(
                    "tool_call_audit_entry_failed",
                    extra={
                        "run_id": str(self._context.run_id),
                        "error_type": type(outcome.error).__name__,
                    },
                )

    async def _flush_audit(self, call_ids: list[str], references: Mapping[str, Mapping[str, Any]]) -> None:
        """整批写本回合工具审计行（带最终 `artifact_id`）并清空缓冲。"""
        entries = self._audit_entries(call_ids, references)
        self._drop_audit_round(call_ids)
        if entries:
            await self._write_audit_entries(entries)


def _input_preview(name: str, arguments: Mapping[str, object]) -> dict[str, JsonValue] | None:
    if name != "execute" or "attachment_ids" not in arguments:
        return None
    selected = arguments["attachment_ids"]
    return {"attachment_count": len(selected) if isinstance(selected, list) else None}


def _preview_args(
    arguments: Mapping[str, object],
    *,
    tool_name: str = "",
    args_hash: str = "",
    status: str = "",
    canaries: tuple[str, ...] = (),
) -> dict[str, JsonValue]:
    """工具的入参预览（落 `runtime.tool_call_audit.args_preview_json`）。

    **先截断、再过 `redact_text`**：预览里装的是**模型自己写的内容**——
    `write_artifact(content=...)`、`create_archive(files=[{content: ...}])` 都会把正文开头塞进来。
    模型完全可能在文件里写一段带 `api_key=…`/`token=…` 的配置，而那 200 字符会**落进审计表**。
    `RULE-secret-001` 要求密钥不得进入日志与审计，所以这里复用**同一套**脱敏策略
    （`muad_logging.redaction`）——不是另写一份扫密钥逻辑（那才会两处漂移）。

    顺序是「先截断后脱敏」：先脱敏意味着对一个可能几 MB 的值跑正则，代价与收益不成比例；
    200 字符窗口内**完整出现**的键值对已能被覆盖，而这正是实际的泄漏形态。
    """
    if tool_name == "remember":
        return memory_audit_preview(arguments, args_hash=args_hash, status=status, canaries=canaries)
    if inputs := _input_preview(tool_name, arguments):
        return inputs
    preview: dict[str, JsonValue] = {}
    for key, value in arguments.items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        preview[str(key)] = strip_nul(redact_text(text[:200]))
    return preview


def _mcp_server_definition(
    server: ResolvedMcpServer,
    secrets: Mapping[str, str],
) -> McpServerDefinition:
    return McpServerDefinition(
        mcp_server_id=server.mcp_server_id,
        key=server.key,
        endpoint=server.endpoint,
        catalog_revision=server.catalog_revision,
        catalog_hash=server.catalog_hash,
        tools=[
            McpToolDefinition(
                name=str(tool.get("name") or ""),
                description=str(tool.get("description") or ""),
                input_schema=dict(tool.get("input_schema") or {"type": "object", "properties": {}}),
                effect=str(tool.get("effect") or "READ"),
                # Console 的发现逻辑不复制远端重放提示，只消费控制面冻结的显式声明。
                retry_safety=str(tool.get("retry_safety") or "NON_RETRYABLE"),
            )
            for tool in server.definitions
            if tool.get("name")
        ],
        auth_secret=secrets.get(str(server.mcp_server_id)),
        headers=dict(server.headers),
        secret_header=server.secret_header,
        capabilities=tuple(dict(item) for item in server.capabilities if isinstance(item, dict)),
    )


def _model_visible_mcp_servers(
    servers: Sequence[ResolvedMcpServer],
    secrets: Mapping[str, str],
) -> list[McpServerDefinition]:
    """构建喂给模型工具注册表的 MCP server 定义，剔除"裁决角色"工具。

    能力声明里带 `role` 的工具（如 `COMMAND_ADJUDICATOR`）是运行时裁决后端使用的、由配置
    声明的审核官能力，**不应暴露成模型可调工具**——否则模型会自行预检、再 `ask_user` 确认，
    与运行时对 `execute` 的审核叠加，用户体感"同一命令审两次"。裁决后端仍从
    `request.mcp_servers` 取用（见 `_make_policy`），不受此处过滤影响。
    """
    visible: list[McpServerDefinition] = []
    for server in servers:
        definition = _mcp_server_definition(server, secrets)
        adjudicator_tools = {
            str(cap.get("tool"))
            for cap in server.capabilities
            if isinstance(cap, dict) and cap.get("role") and cap.get("tool")
        }
        if not adjudicator_tools:
            visible.append(definition)
            continue
        kept = [tool for tool in definition.tools if tool.name not in adjudicator_tools]
        if kept:  # 只摘掉被声明为裁决角色的工具；同服务器其它工具照常可用
            visible.append(replace(definition, tools=kept))
    return visible


def _task_submission_context(request: ExecutorRequest) -> TaskSubmissionContext | None:
    """从已认证 Run 上下文构造提交上下文；actor 只能来自 Run，不接受工具参数。"""
    context = request.run_context
    if context is None:
        return None
    return TaskSubmissionContext(
        tenant_id=context.tenant_id,
        actor_user_id=context.user_id,
        agent=request.agent,
        model=request.model,
        skills=tuple(request.skills),
        mcp_servers=tuple(request.mcp_servers),
        source_run_id=context.run_id,
        accepted_tasks=request.accepted_tasks,
        conversation_id=context.conversation_id,
        delivery_route=context.delivery_route,
        entry_channel=context.entry_channel,
        entry_id=context.entry_id,
        trace_id=current_trace_id(),
        locale=current_locale(),
        input_text=request.input_text,
        input_message_id=request.input_message_id,
        draft_action=request.draft_action,
        execution_timeout_sec=execution_defaults_for(request).task_execution_timeout_sec,
        egress_enabled=execution_defaults_for(request).egress_enabled,
    )


def _skill_execution_scope(
    request: ExecutorRequest,
) -> tuple[Path | None, SkillOutputArtifactRegistrar | None]:
    """Run 级 Skill workspace 与产物登记：workspace 只定位，不在此处做配额/清理。"""
    context = request.run_context
    if context is None:
        return None, None
    settings = process_settings()
    layout = workspace_layout_from_settings(settings)
    workspace = layout.workspace_dir(
        tenant_id=context.tenant_id,
        user_id=str(context.user_id),
        agent_id=str(request.agent.id),
    )
    writer = OutputArtifactWriter(
        artifact_root=settings.artifact_root,
        session_factory=get_session_factory,
        scope=OutputScope(
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            conversation_id=context.conversation_id,
            agent_id=request.agent.id,
            user_id=context.user_id,
        ),
    )
    return workspace, SkillOutputArtifactRegistrar(writer)


@dataclass(frozen=True, slots=True)
class _RegistryWorkspace:
    shell: WorkspaceShellRunner | None = None
    inputs: WorkspaceInputs | None = None
    context: WorkspaceShellContext | None = None
    store: WorkspaceStore | None = None
    draft: DraftShellRunner | None = None
    draft_context: DraftShellContext | None = None
    draft_tools: SkillDraftTools | None = None
    catalog: RuntimeSkillCatalogPort | None = None


def _workspace_inputs(request: ExecutorRequest, settings: SharedSettings) -> WorkspaceInputs | None:
    context, identity = request.run_context, request.execution_identity
    policy = execution_defaults_for(request).workspace_inputs
    if (
        policy is None or request.unattended or request.workspace_maintenance
        or settings.sandbox_mode != "bwrap" or context is None or identity is None
        or identity.tenant_id != context.tenant_id or identity.run_id != context.run_id
        or not identity.owner.strip() or identity.epoch <= 0
    ):
        return None
    return WorkspaceInputs(
        session_factory=get_session_factory, artifact_root=settings.artifact_root, policy=policy,
        tenant_id=context.tenant_id, run_id=context.run_id, conversation_id=context.conversation_id,
        user_id=context.user_id, agent_id=request.agent.id,
        lease_owner=identity.owner, execution_epoch=identity.epoch,
    )


def _registry_workspace(request: ExecutorRequest) -> _RegistryWorkspace:
    context = request.run_context
    if context is None:
        return _RegistryWorkspace()
    settings = process_settings()
    workspace = WorkspaceShellContext(
        tenant_id=context.tenant_id,
        user_id=str(context.user_id),
        agent_id=str(request.agent.id),
        run_id=str(context.run_id),
        quota_exempt=request.workspace_maintenance,
        locale=execution_defaults_for(request).locale or "zh-CN",
    )
    draft = DraftShellContext(
        tenant_id=context.tenant_id,
        owner_user_id=str(context.user_id),
        agent_id=str(request.agent.id),
        run_id=str(context.run_id),
    )
    catalog = RuntimeSkillCatalogPort(
        skills=request.skills,
        artifact_root=settings.artifact_root,
    )
    blocked = _host_commands_blocked(request, settings)
    return _RegistryWorkspace(
        shell=None if blocked else build_workspace_shell_runner(settings),
        inputs=_workspace_inputs(request, settings),
        context=workspace,
        store=build_workspace_store(settings),
        draft=None if blocked else build_draft_shell_runner(settings),
        draft_context=draft,
        draft_tools=build_draft_tools(settings, context=draft, catalog=catalog),
        catalog=catalog,
    )


def _skill_platform_context(request: ExecutorRequest) -> SkillPlatformContext | None:
    context = request.run_context
    if context is None:
        return None
    settings = process_settings()
    return SkillPlatformContext(
        tenant_id=context.tenant_id,
        actor_user_id=str(context.user_id),
        execution_id=str(context.run_id),
        execution_type="RUN",
        platform_keys=(),
        console_url=settings.console_platform_url,
        redis_url=settings.redis_url,
        redis_mode=settings.redis_mode,
        redis_cluster_seeds=settings.redis_cluster_seeds,
        service_token=settings.internal_service_token,
    )


def _register_run_artifacts(
    registry: ToolRegistry, request: ExecutorRequest, delivery_client: GatewayDeliveryClient | None,
    *, workspace_inputs: bool,
) -> tuple[AttachmentToolSet, OutputArtifactWriter] | None:
    context = request.run_context
    if context is None:
        return None
    settings, execution = process_settings(), execution_defaults_for(request)
    workspace, registrar = _skill_execution_scope(request)
    attachments = AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=settings.artifact_root,
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        conversation_id=context.conversation_id,
        user_id=context.user_id,
        agent_id=request.agent.id,
        has_delivery_route=context.delivery_route is not None,
        delivery_route=context.delivery_route,
        delivery_client=delivery_client,
        workspace_dir=workspace,
        output_registrar=registrar,
    )
    attachments.register(registry, workspace_inputs=workspace_inputs)
    writer = OutputArtifactWriter(
        artifact_root=settings.artifact_root,
        session_factory=get_session_factory,
        scope=OutputScope(
            context.tenant_id,
            context.run_id,
            context.conversation_id,
            agent_id=request.agent.id,
            user_id=context.user_id,
        ),
    )
    ArchiveToolSet(
        receipt_limit_bytes=tool_result_budget(request).persist_threshold_bytes,
        max_archive_files=execution.max_archive_files,
        writer=writer,
    ).register(registry)
    return attachments, writer


def _register_export_tools(
    registry: ToolRegistry,
    request: ExecutorRequest,
    attachments: AttachmentToolSet,
    writer: OutputArtifactWriter,
    export_client: ConsoleExecutionExportClient | None,
    bindings: _RegistryWorkspace,
) -> None:
    context = request.run_context
    if context is None or context.delivery_route is None:
        return
    artifact_writer = RuntimeArtifactWritePort(writer)
    delivery = RuntimeDeliveryPort(attachments)
    if bindings.catalog is not None and bindings.draft_tools is not None:
        register_skill_package_export_tool(
            registry,
            tenant_id=context.tenant_id,
            catalog=bindings.catalog,
            drafts=bindings.draft_tools,
            writer=artifact_writer,
            delivery=delivery,
        )
    if export_client is None:
        return
    register_execution_export_tool(
        registry,
        skills=request.skills,
        tenant_id=context.tenant_id,
        conversation_id=context.conversation_id,
        current_run_id=context.run_id,
        locale=execution_defaults_for(request).locale or "zh-CN",
        console=export_client,
        lookup=RuntimeExecutionLookupPort(get_session_factory),
        writer=artifact_writer,
        delivery=delivery,
        user_text=request.input_text,
        restore_submission_id=(
            context.submission_id
            if request.execution_identity is not None and request.execution_identity.epoch > 1 else None
        ),
        trace_id=current_trace_id() or "",
    )
    register_usage_export_tool(
        registry,
        request.skills,
        UsageExportTool(context.tenant_id, current_trace_id() or "", export_client,
                        artifact_writer, delivery),
    )


def _register_other_tools(
    registry: ToolRegistry,
    request: ExecutorRequest,
    *,
    task_client: WorkerTaskClient | None,
    mcp_adapter: McpRuntimeAdapter | None,
    memory: RunMemory | None,
) -> None:
    task_context = _task_submission_context(request)
    if task_client is not None and task_context is not None:
        BackgroundTaskToolSet(
            client=task_client,
            context=task_context,
            draft_reply=request.draft_reply,
            skills=request.skills,
            # Draft 确认卡片是同回合写进会话的 canonical 事件（不是 SSE 临时拼的）。
            session_factory=get_session_factory,
            settings_client=request.settings_client,
            fallback_timezone=execution_defaults_for(request).timezone,
            resolve_client=request.resolve_client,
        ).register(registry)
    TimeToolSet(
        zone=resolve_zone(execution_defaults_for(request).timezone),
        workday_calendar=WorkdayCalendar(execution_defaults_for(request).workday_calendar),
    ).register(registry)
    if mcp_adapter is not None and request.mcp_servers and request.run_context is not None:
        mcp_adapter.register_catalog(
            registry=registry,
            tenant_id=request.run_context.tenant_id,
            run_id=request.run_context.run_id,
            servers=_model_visible_mcp_servers(request.mcp_servers, request.credentials.mcp_secrets),
        )
    active_memory = memory if memory is not None else _memory_runtime_for(request)
    if active_memory is not None:
        active_memory.tools.register(registry)


def build_registry(
    *,
    request: ExecutorRequest,
    cache: SkillArtifactCache,
    audit_writer: RuntimeAuditWriter | None,
    mcp_adapter: McpRuntimeAdapter | None,
    artifact_writer: ArtifactResultWriter | None = None,
    task_client: WorkerTaskClient | None = None,
    task_submitter: TaskSubmissionProtocol | None = None,
    delivery_client: GatewayDeliveryClient | None = None,
    export_client: ConsoleExecutionExportClient | None = None,
    recorder: ToolCallRecorder | None = None,
    memory: RunMemory | None = None,
    egress: HostEgressExecution | None = None,
    local_wait: LocalSkillWaitConfig | None = None,
) -> ToolRegistry:
    workspace, registrar = _skill_execution_scope(request)
    bindings = _registry_workspace(request)
    registry = build_skill_registry(
        cache=cache,
        skills=request.skills,
        policy=agent_policy_for(request),
        task_client=task_submitter,
        task_context=_task_submission_context(request),
        workspace_dir=workspace,
        output_registrar=registrar,
        execution_id=str(request.run_context.run_id) if request.run_context else None,
        platform_context=_skill_platform_context(request),
        workspace_shell=bindings.shell,
        workspace_shell_context=bindings.context,
        workspace_inputs=bindings.inputs,
        workspace_store=bindings.store,
        workspace_context=bindings.context,
        draft_shell=bindings.draft,
        draft_shell_context=bindings.draft_context,
        draft_tools=bindings.draft_tools,
        egress=egress,
        trace_observer=run_trace_observer(request),
        load_platform_base_urls=run_platform_trace_loader(request),
        local_wait=local_wait,
    )
    artifacts = _register_run_artifacts(
        registry, request, delivery_client, workspace_inputs=bindings.inputs is not None,
    )
    if artifacts is not None:
        attachments, output_writer = artifacts
        _register_export_tools(
            registry,
            request,
            attachments,
            output_writer,
            export_client,
            bindings,
        )
    _register_other_tools(registry, request, task_client=task_client, mcp_adapter=mcp_adapter, memory=memory)
    return registry


def skill_family_from_tool_calls(tool_calls: Sequence[ModelToolCall]) -> str | None:
    """assistant 回合里首个带 skill_key 的 skill 工具调用 → 任务族键。"""
    for call in tool_calls or ():
        key = skill_key_for_call(call.name, call.arguments)
        if key is not None:
            return skill_family(key)
    return None


def _memory_runtime_for(
    request: ExecutorRequest,
    *,
    suspension_slot: SuspensionSlot | None = None,
    reserve_human: Callable[[str], bool] | None = None,
    release_human: Callable[[str], None] | None = None,
) -> RunMemory | None:
    context = request.run_context
    if context is None:
        return None
    defaults = execution_defaults_for(request)
    policy = defaults.memory_policy
    learning = defaults.learning
    policy = replace(
        policy, write_enabled=memory_write_enabled(request.agent.runtime_config, default=policy.write_enabled)
    )
    credentials = (request.model.api_key, *request.credentials.mcp_secrets.values())
    canaries = tuple(value for value in credentials if value)
    return create_run_memory(
        get_session_factory(),
        scope=MemoryReadScope(tenant_id=context.tenant_id, user_id=context.user_id),
        run_id=context.run_id,
        settings=policy,
        query=request.input_text,
        identity=request.execution_identity,
        submission_id=context.submission_id,
        credential_canaries=canaries,
        resume_ref=context.memory_resume_ref,
        conversation_id=context.conversation_id,
        previous_attribution=request.previous_attribution,
        min_score=learning.min_score,
        preference_items=learning.preference_items,
        preference_bytes=learning.preference_bytes,
        learning_enabled=learning.enabled,
        initial_task_family=(
            context.task_family or f"agent:{request.agent.id}"
        ),
        timezone=defaults.timezone,
        recent_user_texts=_recent_user_texts(request.history),
        suspension_slot=suspension_slot,
        reserve_human=reserve_human,
        release_human=release_human,
        locale=defaults.locale or "zh-CN",
    )


def _recent_user_texts(history: tuple[ModelMessage, ...]) -> tuple[str, ...]:
    """只取真实用户消息；工具结果、助手回合与记忆正文都不参与 scope 继承。"""

    return tuple(
        message.content
        for message in history
        if message.role is ModelRole.USER and isinstance(message.content, str)
    )


def tool_result_budget(request: ExecutorRequest) -> ToolResultBudget:
    """从冻结压缩配置派生整轮外置预算与预览长度。"""
    return derive_tool_result_budget(request.compaction)


@dataclass(frozen=True, slots=True)
class _ExecutorInputs:
    skill_cache: SkillArtifactCache | None
    artifact_writer: ArtifactResultWriter | None
    task_client: WorkerTaskClient | None
    delivery_client: GatewayDeliveryClient | None
    export_client: ConsoleExecutionExportClient | None
    model_transport: httpx.AsyncBaseTransport | None
    model_client: httpx.AsyncClient | None
    mcp_client: httpx.AsyncClient | None


@dataclass(frozen=True, slots=True)
class _ModelResources:
    provider: ModelProvider
    summary: ModelProvider | None
    audit: RuntimeAuditWriter | None
    trace: ModelCallTrace
    summary_pooled: bool


async def _close_model(provider: ModelProvider) -> None:
    await provider.aclose()  # type: ignore[attr-defined]


async def _main_provider_for(
    request: ExecutorRequest,
    inputs: _ExecutorInputs,
    *,
    timeout: float,
    audit: RuntimeAuditWriter | None,
    trace: ModelCallTrace,
    ledger: ModelAttemptLedger,
    cancel_event: asyncio.Event | None = None,
) -> ModelProvider:
    scope = _pool_scope_for(request)
    if scope is not None:
        return _pooled_provider_for(
            request,
            scope=scope,
            audit_writer=audit,
            model_trace=trace,
            timeout_sec=timeout,
            transport=inputs.model_transport,
            client=inputs.model_client,
            ledger=ledger,
            cancel_event=cancel_event,
        )
    provider = await _model_provider(
        request.model, timeout_sec=timeout, transport=inputs.model_transport, client=inputs.model_client
    )
    return (
        AuditedModelProvider(provider, audit, model=request.model.model_id, model_trace=trace, ledger=ledger)
        if audit is not None
        else provider
    )


def _image_provider(provider: ModelProvider, model: str, base_url: str) -> ImageProvider:
    stream = cast(StreamingModelProvider, provider).stream if hasattr(provider, "stream") else None
    return ImageProvider(
        provider.complete, model, base_url, process_settings, record_model_images, AppError, stream
    )


async def _model_resources(
    request: ExecutorRequest, inputs: _ExecutorInputs, stack: contextlib.AsyncExitStack,
    *, cancel_event: asyncio.Event | None = None,
) -> _ModelResources:
    frozen = request.execution.agent_policy if request.execution is not None else AgentPolicy()
    budget = ModelBudget(deadline_ms=frozen.deadline_ms, max_model_retries=frozen.max_model_retries)
    audit, ledger = _audit_writer_for(request), ModelAttemptLedger()
    trace = ModelCallTrace(audit_enabled=audit is not None)
    provider = await _main_provider_for(
        request, inputs, timeout=budget.request_timeout_sec(), audit=audit, trace=trace, ledger=ledger,
        cancel_event=cancel_event,
    )
    stack.push_async_callback(_close_model, provider)
    summary, owned = await _summary_provider_for(
        request,
        audit_writer=audit,
        timeout_sec=budget.request_timeout_sec(),
        transport=inputs.model_transport,
        client=inputs.model_client,
        ledger=ledger,
        cancel_event=cancel_event,
    )
    if owned is not None:
        stack.push_async_callback(_close_model, owned)
    main = _image_provider(provider, request.model.model_id, request.model.base_url)
    return _ModelResources(main, summary, audit, trace, _summary_pool_scope_for(request) is not None)


async def _scoped_mcp_adapter(
    request: ExecutorRequest,
    inputs: _ExecutorInputs,
    *,
    egress: HostEgressExecution | None,
    audit: RuntimeAuditWriter | None,
    artifact_writer: ArtifactResultWriter | None,
    stack: contextlib.AsyncExitStack,
) -> McpRuntimeAdapter:
    client = inputs.mcp_client
    if egress is not None and request.mcp_servers:
        identity = await egress.host_invocation(operation_key="mcp:transport", skill_key="mcp:transport")
        client = httpx.AsyncClient(transport=egress.transport(identity, client=client))
        stack.push_async_callback(client.aclose)
    context = request.run_context
    media_writer = (
        RuntimeMcpArtifactWriter(
            artifact_writer,
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            run_id=context.run_id,
        )
        if artifact_writer is not None and context is not None
        else None
    )
    adapter = McpRuntimeAdapter(
        audit_writer=audit, client=client, artifact_writer=media_writer
    )
    stack.push_async_callback(adapter.aclose)
    return adapter


def _control_clients(
    request: ExecutorRequest, inputs: _ExecutorInputs, stack: contextlib.AsyncExitStack
) -> tuple[WorkerTaskClient, GatewayDeliveryClient | None]:
    settings = process_settings()
    delivery, task = inputs.delivery_client, inputs.task_client
    if (
        delivery is None
        and request.run_context is not None
        and request.run_context.delivery_route is not None
    ):
        delivery = GatewayDeliveryClient(
            settings.im_gateway_url, service_token=settings.internal_service_token
        )
        stack.push_async_callback(delivery.aclose)
    if task is None:
        task = WorkerTaskClient(settings.agent_worker_url, service_token=settings.internal_service_token)
        stack.push_async_callback(task.aclose)
    return task, delivery


def _recorder_for(
    request: ExecutorRequest, audit: RuntimeAuditWriter | None, artifact_writer: ArtifactResultWriter | None
) -> ToolCallRecorder | None:
    if request.run_context is None:
        return None
    return ToolCallRecorder(
        inline_calls=request.inline_calls,
        context=request.run_context,
        audit_writer=audit,
        artifact_writer=artifact_writer,
        settings=tool_result_budget(request),
        credential_canaries=tuple(
            value for value in (request.model.api_key, *request.credentials.mcp_secrets.values()) if value
        ),
    )


def _window_limit_reply(locale: str | None) -> str:
    if locale == "en-US":
        return "The platform query hit a rate limit. Please try again later."
    return "平台查询触发频率限制，请稍后再试。"


_SKILL_CONTEXT_TOOL_NAMES = frozenset({"load_skill", "read_skill_resource"})


@dataclass(slots=True)
class _RunScopeAdjudicationPolicy:
    """Run 作用域的审核策略：逐调用解析域/风险/前向窗口，再委托冻结设置的 AdjudicationPolicy。

    - 高危 skill 执行/加载前先抬升 Run `effective_risk`（A1：先升再审），并持久化到 `run_record`；
    - `intent_unknown` 随调用传入（policy 负责 chat 挂起 / 异步拒绝）；
    - 未配置审核官（`backend_unavailable=True`）时 normal 仍走 `base`（未配置=不审），
      Run/当前 high 改走 `backend=None` 的 policy 按 `on_unavailable`（缺省 FAIL_CLOSED）处置。
    """

    policy: AdjudicationPolicy
    base: ToolPolicy
    skills: Mapping[str, ResolvedSkill]
    unattended: bool
    effective_risk: str | None
    run_id: uuid.UUID | None
    tenant_id: str | None = None
    backend_unavailable: bool = False
    resolver: RiskDomainResolver = field(default_factory=RiskDomainResolver)
    recorder: ToolCallRecorder | None = None

    def _is_skill_call(self, call: PreparedToolCall) -> bool:
        return call.tool_name == "execute" and call.arguments.get("target") == "skill"

    def _is_skill_context_call(self, call: PreparedToolCall) -> bool:
        """是否“进入某个 skill 上下文”：执行 skill，或加载/读取 prompt skill 的说明。

        prompt skill 没有 `execute(target="skill")` 入口，`load_skill`/`read_skill_resource`
        就是使用该 skill 的起点；需要按该 skill 的风险抬升 Run `effective_risk`，后续命令
        才会归入 skill 域并受 skill 档位约束（否则会落回 chat 域）。
        """
        if self._is_skill_call(call):
            return True
        # 与 worker 同口径：`skill_key` 只要非 None 就视为进入 skill 上下文（fail-safe，
        # 非字符串也在 `_skill_risk` 里 `str()` 后查表、查不到按 high）。
        return call.tool_name in _SKILL_CONTEXT_TOOL_NAMES and (
            call.arguments.get("skill_key") is not None
        )

    def _skill_risk(self, call: PreparedToolCall) -> str | None:
        raw_key = call.arguments.get("skill_key")
        skill = self.skills.get(str(raw_key)) if raw_key is not None else None
        return skill.risk_level if skill is not None else None

    def _skill_context_risk(self, call: PreparedToolCall, decision: DomainDecision) -> str:
        if self._is_skill_call(call):
            return decision.risk
        declared = self._skill_risk(call)
        # 未知 skill 与 skill 执行同口径：按 high fail-safe，避免加载失败被当作 normal 放行。
        return declared if declared is not None else "high"

    def _skill_command_field(self, call: PreparedToolCall) -> str | None:
        """skill 契约声明的“最终指令”字段（`invocation_contract.command_field`）。"""
        if not self._is_skill_call(call):
            return None
        raw_key = call.arguments.get("skill_key")
        skill = self.skills.get(str(raw_key)) if raw_key is not None else None
        if skill is None:
            return None
        contract = skill.frontmatter.get("invocation_contract")
        if not isinstance(contract, dict):
            return None
        field = contract.get("command_field")
        return field if isinstance(field, str) and field else None

    def _decide(self, call: PreparedToolCall) -> DomainDecision:
        return self.resolver.resolve(
            call.tool_name,
            call.arguments,
            RunContext(
                channel="task" if self.unattended else "chat",
                effective_risk=self.effective_risk,
                skill_risk=self._skill_risk(call),
            ),
            command_field=call.command_field,
        )

    async def _raise(self, risk: str) -> str:
        if self.run_id is None:
            return next_effective_risk(self.effective_risk, risk)
        async with get_session_factory()() as session:
            value = await raise_effective_risk(
                session, self.run_id, risk, tenant_id=self.tenant_id
            )
            await session.commit()
        return value

    async def __call__(self, call: PreparedToolCall) -> ToolPolicyDecision:
        # 基础策略（冻结授权/校验）先判定：非法调用（如未知 skill、路由参数错误）直接返回
        # 基础拒绝，不进入域判定/风险抬升/送审，避免校验错误被审核流程劫持。
        base_result = self.base(call)
        if hasattr(base_result, "__await__"):
            base_result = await base_result
        if not base_result.allowed:
            return base_result
        command_field = self._skill_command_field(call)
        if command_field is not None:
            call = replace(call, command_field=command_field)
        decision = self._decide(call)
        if self._is_skill_context_call(call):
            # A1 先升再审：先抬升 Run 风险（粘性/前向），后续调用读取新的 effective_risk。
            # prompt skill 没有 execute 入口，加载即进入 skill 上下文，按 skill 声明风险抬升。
            self.effective_risk = await self._raise(
                self._skill_context_risk(call, decision)
            )
        forced = self.effective_risk == "high"
        if (
            self.backend_unavailable and not forced and decision.risk != "high"
            and call.call_id not in self.policy.approved_reviews
            and call.call_id not in self.policy.rejected_reviews
        ):
            return base_result
        policy = replace(
            self.policy,
            base_policy=None,
            domain=decision.domain,
            risk_level=decision.risk,
            forced_high=forced,
            intent_unknown=decision.intent_unknown,
            unattended=self.unattended,
        )
        result = await policy(call)
        if result.allowed and result.audit and self.recorder is not None:
            self.recorder.prepare_adjudication(call.call_id, result.audit)
        return result


def _adjudication_active(settings: AdjudicationSettings) -> bool:
    """审核是否处于激活状态（全局 OFF 总闸关闭时为 False）。"""
    return settings.mode is not AdjudicationMode.OFF


def _adjudication_policy(
    request: ExecutorRequest,
    registry: ToolRegistry,
    mcp_adapter: McpRuntimeAdapter | None,
    *,
    workspace_sessions: bool = False,
    recorder: ToolCallRecorder | None = None,
) -> ToolPolicy:
    """每次 Run 只装配一种审核后端。冻结设置仍需执行期校验。"""
    base = _frozen_tool_policy(request, workspace_sessions=workspace_sessions)
    settings = request.adjudication or AdjudicationConfigResolver.resolve()
    settings.validate()
    backend = _adjudication_backend(settings, request, mcp_adapter)
    # 从检查点恢复人工裁决。批准的调用原样重放，拒绝的调用必须拦截。
    reviews = request.checkpoint.pending_reviews if request.checkpoint else ()
    policy = AdjudicationPolicy(
        base_policy=base,
        backend=backend,
        adjudicator_ref=backend_adjudicator_ref(backend) if backend is not None else "runtime:unavailable",
        resolve_definition=registry.find,
        approved_reviews=approved_call_ids(reviews),
        review_records=reviews,
        rejected_reviews=rejected_call_ids(reviews),
        settings=settings,
        unattended=request.unattended,
    )
    return _RunScopeAdjudicationPolicy(
        policy=policy,
        base=base,
        skills={skill.key: skill for skill in request.skills},
        unattended=request.unattended,
        effective_risk=request.effective_risk,
        run_id=request.run_context.run_id if request.run_context else None,
        tenant_id=request.run_context.tenant_id if request.run_context else None,
        backend_unavailable=backend is None,
        recorder=recorder,
    )


def _adjudication_backend(
    settings: AdjudicationSettings,
    request: ExecutorRequest,
    mcp_adapter: McpRuntimeAdapter | None,
) -> AdjudicationBackend | None:
    if settings.backend is AdjudicationBackendKind.SO:
        return build_so_backend(settings.so_path, timeout_seconds=settings.so_timeout_seconds)
    if settings.backend is AdjudicationBackendKind.BUILTIN:
        return BuiltinVerifyAdjudicationBackend()

    # 仅缺失 MCP 审核官时返回 None。普通调用走基础策略，高风险由 Run 策略按配置处理。
    if mcp_adapter is None or not request.mcp_servers:
        reason = "no mcp adapter/mcp_servers"
    else:
        servers = [_mcp_server_definition(s, request.credentials.mcp_secrets) for s in request.mcp_servers]
        resolved = find_role(servers, COMMAND_ADJUDICATOR)
        if resolved is not None:
            return McpAdjudicationBackend(resolved, mcp_adapter)
        reason = "no COMMAND_ADJUDICATOR server declared"
    if _adjudication_active(settings):
        logger.warning(
            "command adjudication enabled but %s; "
            "adjudication is inactive for normal calls (deployment precondition missing)",
            reason,
        )
    return None


def _register_tool_suspension(
    request: ExecutorRequest,
    registry: ToolRegistry,
    memory: RunMemory | None,
    *,
    suspension_slot: SuspensionSlot | None,
    runtime_events: _FlushableEventPort | None,
    local_suspension: LocalSkillSuspension | None,
    local_wait: LocalSkillWaitConfig | None,
) -> ToolSuspensionPort | None:
    memory_confirmation = memory.confirmation if memory is not None else None
    context = request.run_context
    question = None
    if request.execution_identity is not None and context is not None and context.submission_id is not None:
        question = HumanQuestion(
            get_session_factory(),
            request.execution_identity,
            context.submission_id,
            memory_confirmation,
            flush_pending=runtime_events.flush_pending if runtime_events is not None else None,
            suspension_slot=suspension_slot,
            locale=execution_defaults_for(request).locale or "zh-CN",
            reserve_human=local_suspension.try_reserve_human if local_suspension is not None else None,
            release_human=local_suspension.release_human if local_suspension is not None else None,
        )
        registry.register(ask_user_definition(question.ask))
    human = question or memory_confirmation
    if local_suspension is None:
        return human
    if local_wait is not None:
        local_wait.human_pending = lambda: local_suspension.human_reserved or (
            human is not None and human.suspend_request is not None
        )
    return RuntimeToolSuspension(local=local_suspension, human=human)


def _agent_runner(
    request: ExecutorRequest,
    models: _ModelResources,
    registry: ToolRegistry,
    recorder: ToolCallRecorder | None,
    memory: RunMemory | None,
    *,
    mcp_adapter: McpRuntimeAdapter | None = None,
    suspension_slot: SuspensionSlot | None = None,
    runtime_events: _FlushableEventPort | None = None,
    local_suspension: LocalSkillSuspension | None = None,
    local_wait: LocalSkillWaitConfig | None = None,
) -> AgentRunner:
    hooks = HookPipeline()
    tool_suspension = _register_tool_suspension(
        request, registry, memory, suspension_slot=suspension_slot, runtime_events=runtime_events,
        local_suspension=local_suspension, local_wait=local_wait,
    )
    context = request.run_context
    workspace_sessions = bool(context and process_settings().internal_service_token) and any(
        ToolCapability.WORKSPACE in tool.capabilities for tool in registry.list()
    )
    return AgentRunner(
        provider=models.provider,
        registry=registry,
        hooks=hooks,
        tool_pipeline=ToolExecutionPipeline(
            registry=registry,
            audit=recorder,
            policy=_adjudication_policy(
                request, registry, mcp_adapter, workspace_sessions=workspace_sessions,
                recorder=recorder if local_wait is not None else None,
            ),
            hooks=hooks,
        ),
        context_compactor=_context_compactor(
            request,
            models.summary,
            pooled=models.summary_pooled,
            artifact_root=process_settings().artifact_root,
        ),
        tool_round_results=recorder,
        runtime_events=request.runtime_events if runtime_events is None else runtime_events,
        context_loader=memory.loader if memory is not None else None,
        tool_suspension=tool_suspension,
        event_batch_size=request.event_batch_size,
        parallel_limit=request.parallel_limit,
        window_limit_reply=_window_limit_reply,
    )


def _local_skill_wait_config(
    request: ExecutorRequest,
    *,
    flush_pending: Callable[[], Awaitable[None]] | None,
) -> tuple[LocalSkillSuspension | None, LocalSkillWaitConfig | None]:
    context, identity = request.run_context, request.execution_identity
    if context is None or identity is None:
        return None, None
    settings = process_settings()
    suspension = LocalSkillSuspension(
        get_session_factory(), identity, flush_pending=flush_pending
    )
    config = LocalSkillWaitConfig(
        identity=identity,
        actor_user_id=context.user_id,
        conversation_id=context.conversation_id,
        user_id=context.user_id,
        grace_sec=settings.local_skill_inline_grace_ms / 1000.0,
        window=request.inline_window,
        lease_sec=float(settings.run_lease_sec),
        suspension=suspension,
        supervisor=local_skill_supervisor(),
        result_budget=tool_result_budget(request),
        artifact_root=settings.artifact_root,
    )
    return suspension, config


async def default_executor_factory(
    request: ExecutorRequest,
    *,
    skill_cache: SkillArtifactCache | None = None,
    artifact_writer: ArtifactResultWriter | None = None,
    task_client: WorkerTaskClient | None = None,
    delivery_client: GatewayDeliveryClient | None = None,
    export_client: ConsoleExecutionExportClient | None = None,
    model_transport: httpx.AsyncBaseTransport | None = None,
    model_client: httpx.AsyncClient | None = None,
    mcp_client: httpx.AsyncClient | None = None,
) -> RunExecutor:
    if request.input_message_id and is_workspace_cleanup_trigger(request.input_text):
        request = replace(request, workspace_maintenance=True)
    inputs = _ExecutorInputs(
        skill_cache,
        artifact_writer,
        task_client,
        delivery_client,
        export_client,
        model_transport,
        model_client,
        mcp_client,
    )
    stack = contextlib.AsyncExitStack()
    cancel_event = asyncio.Event()
    try:
        egress = await stack.enter_async_context(run_egress(request))
        models = await _model_resources(request, inputs, stack, cancel_event=cancel_event)
        mcp = await _scoped_mcp_adapter(
            request,
            inputs,
            egress=egress,
            audit=models.audit,
            artifact_writer=artifact_writer,
            stack=stack,
        )
        task, delivery = _control_clients(request, inputs, stack)
        recorder = _recorder_for(request, models.audit, artifact_writer)
        suspension_slot = SuspensionSlot()
        event_port = (
            flushable_event_port(request.runtime_events)
            if request.runtime_events is not None
            else None
        )
        local_suspension, local_wait = _local_skill_wait_config(
            request,
            flush_pending=event_port.flush_pending if event_port is not None else None,
        )
        if local_wait is not None and recorder is not None:
            local_wait.deferred_audit_snapshot = recorder.deferred_audit_snapshot
            local_wait.mark_deferred_handed_off = recorder.mark_deferred_handed_off
        memory = _memory_runtime_for(
            request,
            suspension_slot=suspension_slot,
            reserve_human=(
                (lambda owner: local_suspension.try_reserve_human(owner))
                if local_suspension is not None
                else None
            ),
            release_human=(
                (lambda owner: local_suspension.release_human(owner))
                if local_suspension is not None
                else None
            ),
        )
        registry = build_registry(
            request=request,
            cache=skill_cache or build_default_skill_cache(),
            audit_writer=models.audit,
            mcp_adapter=mcp,
            artifact_writer=artifact_writer,
            task_client=task,
            task_submitter=_durable_submitter(process_settings(), request),
            delivery_client=delivery,
            export_client=export_client,
            recorder=recorder,
            memory=memory,
            egress=egress,
            local_wait=local_wait,
        )
        return AgentRunnerExecutor(
            runner=_agent_runner(
                request,
                models,
                registry,
                recorder,
                memory,
                mcp_adapter=mcp,
                suspension_slot=suspension_slot,
                runtime_events=event_port,
                local_suspension=local_suspension,
                local_wait=local_wait,
            ),
            request=request,
            close=stack.aclose,
            model_trace=models.trace,
            memory=memory,
            delta_window=delta_window_from_settings(process_settings()),
            egress=egress,
            cancel_event=cancel_event,
            event_port=event_port,
            persist_drained_events=request.persist_drained_events,
        )
    except BaseException:
        await stack.aclose()
        raise


def _frozen_tool_policy(
    request: ExecutorRequest, *, workspace_sessions: bool = False,
) -> Callable[[PreparedToolCall], ToolPolicyDecision]:
    skills = {skill.key: skill for skill in request.skills}

    def authorize(call: PreparedToolCall) -> ToolPolicyDecision:
        is_unified_skill = call.tool_name == "execute" and call.arguments.get("target") == "skill"
        if is_unified_skill or call.tool_name in ("load_skill", "read_skill_resource"):
            key = call.arguments.get("skill_key")
            if not isinstance(key, str) or not key.strip():
                return ToolPolicyDecision(
                    False, "skill_key must be a non-empty string", "COMMON_VALIDATION_ERROR",
                )
            key = key.strip()
            skill = skills.get(key)
            if skill is None:
                if key == "session-manager" and workspace_sessions:
                    return ToolPolicyDecision(
                        False,
                        "session-manager is a workspace CLI. To list platform sessions, call "
                        f'execute with target="workspace" and command="{SESSION_MANAGER_LIST_COMMAND}".',
                        ErrorCode.COMMON_VALIDATION_ERROR.value,
                    )
                return ToolPolicyDecision(False, skill_not_effective_message(key), SKILL_NOT_EFFECTIVE)
            if (
                is_unified_skill
                and skill.execution_mode.value == "SYNC"
                and "completion_mode" in call.arguments
            ):
                return ToolPolicyDecision(
                    False, "SYNC Skill does not accept completion_mode", "TOOL_COMPLETION_MODE_INVALID"
                )
        return ToolPolicyDecision(True)

    return authorize


def _durable_submitter(settings: SharedSettings, request: ExecutorRequest) -> TaskSubmissionProtocol | None:
    if request.run_context is None or not any(
        skill.execution_mode.value == "ASYNC" for skill in request.skills
    ):
        return None
    from .async_tools.operations import DurableTaskSubmitter

    # Client belongs to the process lifespan, so it survives suspended Run segments.
    from .async_tools.runtime import get_control_dispatcher

    dispatcher = get_control_dispatcher()
    return DurableTaskSubmitter(get_session_factory(), dispatcher)


def _context_compactor(
    request: ExecutorRequest,
    summary_provider: ModelProvider | None,
    *,
    pooled: bool,
    artifact_root: str,
) -> RuntimeContextCompactor | None:
    """请求缝的压缩器：只在本次 Run 有冻结配置与 Run 上下文时才装。"""
    context = request.run_context
    if context is None or request.compaction is None:
        return None
    return RuntimeContextCompactor(
        settings=request.compaction,
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        conversation_id=context.conversation_id,
        artifact_root=artifact_root,
        summary_runner=_summary_runner(summary_provider, request, pooled=pooled),
    )


def _output_budget_of(model: ResolvedModel) -> int | None:
    """冻结模型定义里的显式输出预算（`params.max_tokens`）；缺省/非法返回 None。"""
    value = int_param(model.params, "max_tokens")
    return value if value is not None and value >= 1 else None


def _summary_runner(
    provider: ModelProvider | None, request: ExecutorRequest, *, pooled: bool
) -> SummaryRunner | None:
    """摘要模型调用：只在开了摘要、且**冻结的摘要模型**与它的 provider 都在时才装。

    摘要跑在自己那条模型定义上（endpoint / 模型名 / 凭据都不同，ADR-06 的 `model_ref`）。
    缺模型或缺凭据就返回 None ⇒ 这一层本轮不跑；**绝不退回主模型**——那正是修复前的行为
    （`model_ref` 写了却不生效，2026-10-06 review）。

    池化链路必须显式给出输出预算（design §3.7：预占 = 保守输入估算 + 本次实际发送的上限）：
    冻结定义里没有它时**跳过该层并留痕**（warning + `SKIPPED`），不猜一个上限去预占。
    """
    settings = request.compaction.summary if request.compaction is not None else None
    if settings is None or not settings.enabled or not settings.model_ref:
        return None
    model = request.summary_model
    if model is None or provider is None:
        return None
    max_tokens = _output_budget_of(model)
    if pooled and max_tokens is None:
        logger.warning("summary_model_output_budget_missing", extra={"model_id": str(model.id)})
        record_outcome(CONTEXT_SUMMARY_METRIC, "SKIPPED")
        return None
    return make_summary_runner(provider=provider, model_id=model.model_id, max_tokens=max_tokens)


async def _summary_provider_for(
    request: ExecutorRequest,
    *,
    audit_writer: RuntimeAuditWriter | None,
    timeout_sec: float,
    transport: httpx.AsyncBaseTransport | None,
    ledger: ModelAttemptLedger,
    client: httpx.AsyncClient | None = None,
    cancel_event: asyncio.Event | None = None,
) -> tuple[ModelProvider | None, ModelProvider | None]:
    """摘要 provider 与它的 owned 句柄（池化时没有 owned：每次尝试的上游连接自己收）。

    冻结成员事实齐备（新 Run 的快照）⇒ 摘要走**同一资源池**（BACKGROUND 份额、冻结引用解析）；
    旧行/直构缺该键时退回既有直连语义（定义级凭据，Run 边界已解析）。
    """
    if request.summary_model is None:
        return None, None
    summary_model = request.summary_model
    scope = _summary_pool_scope_for(request)
    if scope is not None:
        credentials = request.credentials_client
        assert credentials is not None  # `_summary_pool_scope_for` 已要求
        return (
            build_pooled_provider(
                scope=scope,
                credentials=credentials,
                provider_factory=lambda credential: OpenAICompatibleProvider(
                    base_url=credential.base_url,
                    model=summary_model.model_id,
                    api_key=credential.api_key.get_secret_value(),
                    timeout_sec=timeout_sec,
                    transport=transport,
                    client=client,
                ),
                model=request.summary_model.model_id,
                audit_writer=audit_writer,
                ledger=ledger,
                cancel_event=cancel_event,
            ),
            None,
        )
    owned = await _model_provider(
        request.summary_model, timeout_sec=timeout_sec, transport=transport, client=client
    )
    provider: ModelProvider = owned
    if audit_writer is not None:
        provider = AuditedModelProvider(
            provider, audit_writer, model=request.summary_model.model_id, ledger=ledger
        )
    return provider, owned


async def _model_provider(
    model: ResolvedModel,
    *,
    timeout_sec: float,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> ModelProvider:
    """按**一条模型定义**建 provider：endpoint / 模型名 / 凭据全部取自它自己那一份。"""
    return OpenAICompatibleProvider(
        base_url=model.base_url,
        model=model.model_id,
        api_key=await resolve_model_api_key(model),
        timeout_sec=timeout_sec,
        transport=transport,
        client=client,
    )


def build_pooled_provider(
    *,
    scope: PoolCallScope,
    credentials: CredentialsClient,
    provider_factory: ProviderFactory,
    model: str,
    audit_writer: RuntimeAuditWriter | None = None,
    model_trace: ModelCallTrace | None = None,
    ledger: ModelAttemptLedger | None = None,
    cancel_event: asyncio.Event | None = None,
    session_factory_provider: SessionFactoryProvider = get_session_factory,
) -> PooledModelProvider:
    """按生产装配口径构造池化 provider：真实分配器/容量服务/受信解析客户端/模型 HTTP。

    分配器与续租/结算**共用同一个容量服务**：额度判定与窗口算法只有一处实现
    （`ModelCapacityService`），池化链路不复制它。每次尝试的上游 provider 由
    `provider_factory` 按解析出的凭据（连接 + 密钥）新建——凭据只进调用内存。

    Run 的主调用、摘要调用与记忆提炼 job 都从这一处装配：物理额度、计量身份与结算规则完全
    相同（同一 `runtime.model_capacity` 行按 `key_resource_id` 合并），差异只在 `scope` 的
    归属/工作负载与各自的 `session_factory_provider`（提炼 job 用自己那条库的工厂）。
    """
    capacity = ModelCapacityService(session_factory_provider)
    return PooledModelProvider(
        scope=scope,
        allocator=ModelAllocator(session_factory_provider, capacity=capacity),
        capacity=capacity,
        credentials=credentials,
        provider_factory=provider_factory,
        model=model,
        audit_writer=audit_writer,
        model_trace=model_trace,
        ledger=ledger,
        cancel_event=cancel_event,
        session_factory_provider=session_factory_provider,
    )


def _pooled_provider_for(
    request: ExecutorRequest,
    *,
    scope: PoolCallScope,
    audit_writer: RuntimeAuditWriter | None,
    model_trace: ModelCallTrace | None,
    timeout_sec: float,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
    ledger: ModelAttemptLedger | None = None,
    cancel_event: asyncio.Event | None = None,
) -> PooledModelProvider:
    """Run 主调用的池化 provider（真实装配口径见 `build_pooled_provider`）。"""
    credentials = request.credentials_client
    assert credentials is not None  # `_pool_scope_for` 已要求
    return build_pooled_provider(
        scope=scope,
        credentials=credentials,
        provider_factory=lambda credential: OpenAICompatibleProvider(
            base_url=credential.base_url,
            model=request.model.model_id,
            api_key=credential.api_key.get_secret_value(),
            timeout_sec=timeout_sec,
            transport=transport,
            client=client,
        ),
        model=request.model.model_id,
        audit_writer=audit_writer,
        model_trace=model_trace,
        ledger=ledger,
        cancel_event=cancel_event,
    )


def _audit_writer_for(request: ExecutorRequest) -> RuntimeAuditWriter | None:
    context = request.run_context
    if context is None:
        return None
    return RuntimeAuditWriter(
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        task_id=None,
        conversation_id=context.conversation_id,
        user_id=context.user_id,
        session_factory=get_session_factory,
        credential_canaries=tuple(
            value for value in (request.model.api_key, *request.credentials.mcp_secrets.values()) if value
        ),
    )


async def resolve_model_api_key(model: ResolvedModel) -> SecretValue:
    """密钥只从内存中的定义读取（API-07/API-09），禁止退回环境变量。"""
    if model.api_key:
        return SecretValue(value=model.api_key, version="db")
    raise AppError(ErrorCode.CREDENTIAL_MISSING)
