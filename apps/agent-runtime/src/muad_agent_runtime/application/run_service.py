from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Coroutine, Mapping, Sequence
from contextlib import aclosing
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, cast

import sqlalchemy as sa
from muad_agent_core.adjudication.resolver import AdjudicationConfigResolver
from muad_agent_core.adjudication.settings import AdjudicationSettings
from muad_agent_core.agent import (
    AgentPolicy,
    RunnerEmptyReply,
    RunnerModelError,
    RunnerShutdown,
    RunnerVerificationExhausted,
)
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.agent.recovery import prepared_fact
from muad_agent_core.agent.runner import AgentRunStatus, RunnerDeadlineExceeded
from muad_agent_core.agent.termination import TerminationReason, TerminationSnapshot
from muad_agent_core.model import ModelMessage
from muad_agent_core.model.errors import ModelOutcomeUnknown
from muad_agent_core.sandbox.workspace import workspace_layout_from_settings
from muad_api import AppError
from muad_api.activity_messages import activity_messages
from muad_api.context import current_locale, current_trace_id
from muad_api.error_codes import ErrorCode
from muad_api.errors import TERMINAL_RUN_ADMISSION_ERRORS
from muad_artifact_store import NfsArtifactStore
from muad_common import TickBatcher, TickEntry, process_settings
from muad_common.db_counters import db_stage, db_stage_scope
from muad_common.db_errors import is_unique_violation
from muad_common.tick_batcher import Renewal, RenewalBatch, drain_renewals, probe_cancel_hints
from muad_contracts import (
    OUTBOUND_CHANNELS,
    AsyncToolPolicy,
    CancelSource,
    ChannelContext,
    CompletionMode,
    OperationStatus,
    ResolvedAgent,
    ResolveDefinitionRequest,
    ResolveDefinitionResponse,
    ResolvedMcpServer,
    ResolvedModel,
    ResolvedSkill,
    ResolveModelRequest,
    RunRequest,
    RunStatus,
    tool_waiting_reason,
)
from muad_contracts.egress_budget import EffectiveEgressBudget, resolve_egress_budget
from muad_contracts.im import STOP_RETENTION_SEC
from muad_contracts.memory import MemoryResumeRef
from muad_contracts.platform_settings import (
    AgentSettings,
    ArtifactSettings,
    CompactionSettings,
    LocaleSettings,
    MemoryPolicySettings,
    PlatformSettings,
    PlatformSettingsClient,
    PlatformSettingsError,
    PlatformSettingsSnapshot,
    WebchatSettings,
    compaction_payload,
    default_compaction_settings,
    parse_platform_settings,
    validate_task_execution_timeout,
)
from muad_contracts.tool_events import confirmed_event_group
from muad_contracts.webchat import WebchatExecutionStatus
from muad_logging import get_logger
from muad_message_delivery import run_message_key, run_terminal_key
from muad_platform_sdk.egress_source_authority import (
    SourceCancellationRequested,
    SourceDeadlineReached,
    SourceLeaseEnded,
)
from pydantic import ValidationError
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import (
    DisconnectionError,
    IntegrityError,
    SQLAlchemyError,
)
from sqlalchemy.exc import (
    TimeoutError as SQLAlchemyTimeoutError,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..infrastructure.cancel_hint import CancelHintStore, NullCancelHintStore
from ..infrastructure.db import get_session_factory
from ..infrastructure.db_clock import database_now
from ..infrastructure.model_config_reader import MemberRef, ModelConfigReader
from ..infrastructure.models.async_tools import RunContinuation, ToolOperation
from ..infrastructure.models.runtime import (
    UNIQUE_RUN_SUBMISSION_INDEX,
    Artifact,
    CanonicalEvent,
    ChannelUpload,
    Conversation,
    RunInterrupt,
    RunRecord,
    RunSubmission,
    RuntimeSnapshot,
    ToolCallAudit,
)
from ..infrastructure.notification_publisher import get_notification_publisher, invalidate_notifications
from ..infrastructure.runtime_snapshot_store import (
    RuntimeSnapshotStore,
    RuntimeSnapshotUnavailable,
    snapshot_content_hash,
    snapshot_content_values,
    snapshot_from_columns,
)
from ..metrics import (
    AGENT_RUNS_METRIC,
    CHANNEL_DELIVERY_FAILURE_METRIC,
    CONTEXT_SUMMARY_METRIC,
    RUN_ADMISSION_CREATE_STAGE_SECONDS,
    RUN_ADMISSION_METRIC,
    RUN_ADMISSION_STAGE_SECONDS,
    RUN_BATCH_ENTRIES_METRIC,
    RUN_BATCH_OPS_METRIC,
    RUN_BATCH_TICK_METRIC,
    RUN_CONSUME_SECONDS,
    RUN_FINALIZE_SECONDS,
    RUN_LEASE_RENEW_FAILURES_TOTAL,
    RUN_LEASE_RENEW_SECONDS,
    RUN_PERSIST_EVENT_SECONDS,
    RUN_POST_COMMIT_NOTICE_FAILURES_TOTAL,
    RUN_QUEUE_TIMEOUT_METRIC,
    RUN_RECLAIM_METRIC,
    record_counter,
    record_latency,
    record_outcome,
    record_reason,
)
from .adjudication.card import COMMAND_REVIEW_INTERRUPT
from .async_tools.continuation_service import (
    ExecutionIdentity,
    ExecutionLeaseLost,
    ExecutionLifecycle,
    ExecutionStopReason,
    LaunchCandidate,
    bind_execution_lifecycle,
    claim_candidate,
    current_execution_lifecycle,
    ensure_execution,
    renew_execution,
    reset_execution_lifecycle,
)
from .async_tools.supervisor import ClaimedExecution, ExecutionSupervisor
from .attachments.final_media import FinalMediaRegistrar
from .attachments.inbound import (
    INBOUND_ARTIFACT_TYPES,
    InboundBatch,
    PersistedAttachment,
    attachment_payload,
    build_current_content,
)
from .attachments.output_service import (
    OUTPUT_ARTIFACT_TYPE,
    OutputArtifactWriter,
    OutputScope,
    SkillOutputArtifactRegistrar,
)
from .attachments.reference import attachment_ref
from .attachments.workspace_inputs import WorkspaceInputPolicy
from .channel_conversations import (
    CONVERSATION_ARCHIVED,
    ConversationScope,
    conversation_scope_of,
    create_entry_conversation,
    enforce_conversation_limit,
    load_explicit_conversation_with_active_run,
    lock_conversation_scope,
    lock_pointer,
    precheck_pointer_active_run,
    process_web_surface_channels,
    promote_archived_conversation,
    record_user_message,
    register_pointer,
    resolve_pointer_conversation,
    resolve_source_conversation,
    scope_of,
)
from .channel_notification_queries import KIND_SUMMARIES
from .channel_notifications import (
    KIND_RUN_COMPLETED,
    NotificationKind,
    RunNotificationReceipt,
    write_run_notification,
)
from .channel_uploads import (
    resolve_message_uploads,
    upload_limits_from_settings,
)
from .context_builder import ActiveSkillContext, DbBackedContextBuilder, LoadedHistory, SkillRecovery
from .context_settings import (
    LEARNING_POLICY_KEY,
    PoolExecutionPolicy,
    compaction_settings_of,
    frozen_learning_payload,
    learning_of,
    pool_execution_policy_of,
    pool_policy_payload,
    resolve_compaction_settings,
    resolve_pool_execution_policy,
)
from .conversation_policy import (
    assert_conversation_live,
    conversation_policy_from_settings,
)
from .delivery_routes import delivery_route_of
from .dispatch_history import VERIFIED_WRITES
from .draft_authorization import DraftActionAuthorization, resolve_draft_action
from .dto import CancelActiveRequest, RunWaitSummary, run_cancel_view
from .event_batcher import EventBatchEntry, get_event_batcher
from .event_tail_hub import (
    MISSING_RUN_STATUS,
    TERMINAL_RUN_STATUSES,
    CanonicalEventView,
    EventTailHub,
    event_view,
    get_event_tail_hub,
)
from .execution_status import project_execution_status
from .executor import (
    MAX_INLINE_RESULT_BYTES,
    ExecutionDefaults,
    ExecutorCredentials,
    ExecutorEvent,
    ExecutorFactory,
    ExecutorRequest,
    ExecutorRunContext,
    RunExecutor,
    default_executor_factory,
    flushable_event_port,
    is_workspace_cleanup_trigger,
)
from .finalization import (
    EvidenceStatus,
    FinalizationFacts,
    build_finalization_facts,
    render_cancelled,
    render_finalization,
    render_pending_failure,
    tool_call_record,
)
from .finalization.maintenance import (
    partial_submission_reply,
    submission_reply_locale,
    with_deadline_write_evidence,
    write_maintenance_failure,
)
from .human_input_parser import (
    HumanInputInvalid,
    human_input_closed_data,
    human_input_invalid_data,
    options_of,
    parse_human_input,
)
from .human_input_resolution import (
    ANSWERED,
    CANCELLED,
    EXPIRED,
)
from .local_skill_supervisor import InlineSkillWindow
from .memory_confirmation_resume import (
    PendingConfirmation,
    consume_confirmation,
    prepare_confirmation,
)
from .memory_resume import MemoryResumeService, resume_decision
from .message_delivery import (
    MESSAGE_KIND_HUMAN_QUESTION,
    MessageDeliveryPayload,
    enqueue_message_delivery,
)
from .ports import (
    AdmissionMaterialsClient,
    ComposedAdmissionMaterialsClient,
    CredentialsClient,
    ResolveClient,
)
from .reply_locale import freeze_reply_locale
from .run_admission import (
    QUEUE_STAGE_WAITING_RUNTIME,
    AdmissionPolicy,
    AdmissionPolicyService,
    AdmissionPolicyStaleError,
    CapacitySnapshot,
    parse_capacity,
    queue_deadline,
    release_admission_in,
)
from .run_cancellation import (
    CANCEL_EVENT,
    INTERRUPT_WAITING,
    RUN_COMPLETED_EVENT,
    finalize_cancelled_run,
)
from .run_deadline import expire_run
from .run_effective_risk import inherited_effective_risk
from .run_events import FAILURE_RECEIPT_KEY, RUN_STAGE_EVENT, RUN_STAGE_STREAM_TYPE, EventAppend, EventWriter
from .run_resume import (
    ensure_human_resume,
    lock_human_resume,
    resolve_generic_interrupts,
    transition_human_resume,
)
from .run_submission import (
    ENDPOINT_CANCEL_ACTIVE,
    ENDPOINT_CREATE_CONVERSATION,
    ENDPOINT_CREATE_RUN,
    SUBMISSION_CLOSED,
    SUBMISSION_REJECTED,
    ReplayedRunRejection,
    RunSubmissionService,
    stop_submission_id,
    submission_fingerprint,
)
from .task_family import read_run_task_family
from .tool_result_receipts import OP_TERMINAL

logger = get_logger(__name__)

ACTIVE_RUN_STATUSES = (RunStatus.CREATED, RunStatus.RUNNING, RunStatus.WAITING_INPUT, RunStatus.WAITING_TOOL)

#: 方案 C 有限快速恢复固定预算（不从心跳/租约窗口推导；测试可注入缩短）。
_DB_RECOVERY_TOTAL_BUDGET_SEC = 2.0
_DB_RECOVERY_RETRY_DELAY_SEC = 0.1
_DB_RECOVERY_CLEANUP_RESERVE_SEC = 1.0
_POST_COMMIT_NOTICE_BUDGET_SEC = 1.0
_HEARTBEAT_RECOVERY_MAX_ATTEMPTS = 3
_HEARTBEAT_RECOVERY_RETRY_SEC = 0.2
_HEARTBEAT_RECOVERY_BUDGET_SEC = 1.0


_CONNECTION_SQLSTATES = frozenset({"57P01", "57P02", "57P03"})
_ASYNC_CONNECTION_ERRORS = frozenset(
    {"CannotConnectNowError", "ConnectionDoesNotExistError", "ConnectionFailureError"}
)


def _is_connection_error_evidence(exc: BaseException) -> bool:
    module = type(exc).__module__
    name = type(exc).__name__
    if module.startswith("asyncpg") and name in _ASYNC_CONNECTION_ERRORS:
        return True
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if isinstance(sqlstate, str):
        return sqlstate.startswith("08") or sqlstate in _CONNECTION_SQLSTATES
    return False


def is_transient_db_error(exc: BaseException) -> bool:
    """只识别有明确连接失效证据的数据库瞬时错误；普通 DB 错误/业务异常不重试。"""
    if isinstance(
        exc,
        (
            ExecutionLeaseLost,
            AppError,
            IntegrityError,
            asyncio.CancelledError,
            TimeoutError,
            SQLAlchemyTimeoutError,
        ),
    ):
        return False
    if isinstance(exc, DisconnectionError):
        return True
    if isinstance(
        exc,
        (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, ConnectionRefusedError),
    ):
        return True
    if _is_connection_error_evidence(exc):
        return True
    if isinstance(exc, SQLAlchemyError):
        if getattr(exc, "connection_invalidated", False):
            return True
        orig = getattr(exc, "orig", None)
        if isinstance(orig, BaseException) and orig is not exc:
            return is_transient_db_error(orig)
        return False
    cause = exc.__cause__
    if isinstance(cause, BaseException) and cause is not exc:
        return is_transient_db_error(cause)
    return False


async def run_terminal_once_with_fast_retry[T](
    operation: Callable[[], Awaitable[T]],
    *,
    run_id: uuid.UUID,
    operation_name: str,
) -> T:
    """成功/失败终态写入：首次尝试 + 剩余固定预算内最多一次快速重试。

    预算覆盖首次尝试、唯一重试、池/DB/锁等待与取消清理：为 wait_for 取消后的
    Session 回滚/连接释放预留固定时间；超过总预算只记录告警，不提前释放仍在清理的槽。
    """
    started = time.monotonic()
    deadline = started + _DB_RECOVERY_TOTAL_BUDGET_SEC
    reserve = min(_DB_RECOVERY_CLEANUP_RESERVE_SEC, _DB_RECOVERY_TOTAL_BUDGET_SEC * 0.5)
    attempt = 0
    try:
        while True:
            attempt += 1
            remaining = deadline - reserve - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("terminal recovery budget exhausted")
            try:
                return await asyncio.wait_for(operation(), timeout=remaining)
            except Exception as exc:
                remaining = deadline - reserve - time.monotonic()
                if not is_transient_db_error(exc) or attempt >= 2 or remaining <= 0:
                    raise
                logger.warning(
                    "run_terminal_retry",
                    extra={
                        "run_id": str(run_id),
                        "operation": operation_name,
                        "attempt": attempt,
                        "error_type": type(exc).__name__,
                    },
                )
                delay = min(_DB_RECOVERY_RETRY_DELAY_SEC, max(0.0, remaining / 2))
                if delay > 0:
                    await asyncio.sleep(delay * random.uniform(0.5, 1.0))
    finally:
        elapsed = time.monotonic() - started
        if elapsed > _DB_RECOVERY_TOTAL_BUDGET_SEC:
            logger.warning(
                "terminal_recovery_budget_exceeded",
                extra={
                    "run_id": str(run_id),
                    "operation": operation_name,
                    "elapsed_ms": int(elapsed * 1000),
                },
            )
def _effective_waiting(
    rows: Sequence[RunInterrupt], now: datetime
) -> list[RunInterrupt]:
    """Waiting on the user only while the interrupt is still answerable (not expired)."""
    return [
        row
        for row in rows
        if row.status == "WAITING"
        and (row.expires_at is None or row.expires_at > now)
    ]


def _human_input_closed_outcome(
    row: RunInterrupt, now: datetime | None = None
) -> str:
    if now is not None and row.expires_at is not None and row.expires_at <= now:
        return EXPIRED
    if row.status == "RESOLVED":
        return ANSWERED
    if row.status == "CANCELLED":
        reason = (row.resolution_json or {}).get("reason")
        return EXPIRED if reason == "RUN_DEADLINE_EXCEEDED" else CANCELLED
    if row.status == "EXPIRED":
        return EXPIRED
    return ANSWERED


def _raise_expected_interrupt_closed(
    row: RunInterrupt | None, now: datetime
) -> NoReturn:
    """The admission-time interrupt is no longer answerable; never fall through to a new one."""
    if row is not None and row.interrupt_type == "MEMORY_CONFIRMATION":
        raise AppError(ErrorCode.MEMORY_CONFIRMATION_EXPIRED)
    if row is not None:
        raise AppError(
            ErrorCode.HUMAN_INPUT_CLOSED,
            data=human_input_closed_data(row, _human_input_closed_outcome(row, now)),
        )
    raise AppError(
        ErrorCode.HUMAN_INPUT_CLOSED,
        data={"reason": EXPIRED, "question": ""},
    )


PROMPT_TEMPLATE_VERSION = "1"
#: `policy_json` 里冻结的审核开关段（mode/on_unavailable/enabled/backend），随 Run 冻结。
ADJUDICATION_POLICY_KEY = "adjudication"


def snapshot_policy(
    compaction: CompactionSettings | None = None,
    execution: ExecutionDefaults | None = None,
    summary_model: ResolvedModel | None = None,
    pool: PoolExecutionPolicy | None = None,
    members: Sequence[MemberRef] | None = None,
    summary_members: Sequence[MemberRef] | None = None,
    adjudication: AdjudicationSettings | None = None,
) -> dict[str, Any]:
    """Run 侧 execution snapshot 的执行期策略——`policy_json` 的唯一构建口径。

    `agent` 分组五叶（`max_turns` / `max_tool_calls` / `deadline_ms` / `max_model_retries` /
    `max_identical_failures`）、完整 `memory` 分组、`artifact.max_archive_files`、`locale.default_locale` /
    `locale.default_timezone`、`task.execution_timeout_sec` 与压缩配置一并冻结在这里：配置变更
    只影响后续新 Run，在飞的 Run 用的是它自己那一份冻结值
    （`harness-snapshot#RULE-snapshot-001` 的"Run 侧等价载体"）。

    **模型池语义与非密钥执行策略**同样冻在这里（B-224）：

    - `model_pool`：路由五叶 + `dispatch_policy_hash`（与 TASK-023 同一函数，唯一口径）；
    - `capacity`：Run 创建时冻结的模型等待预算（准入/排队叶属 TASK-029/030 的边界）；
    - `model_members`：成员的非密钥引用与权重（`deployment_id` / `credential_id` / `weight`）；
      Key 明文、去重指纹、由其派生的计量身份与 `credential_revision` 都**不进快照**——调用
      凭据实时经 API-09 按冻结引用解析。输出预算就是 `model_json.params` 里真正发送的
      `max_tokens`（TASK-019 起写入即要求正整数），不在这里另存一份。
    - `members=None` 表示调用点没有成员事实可冻结（直构/历史路径）——**不写空列表冒充**；
      `[]` 才是"该模型当前确实没有成员"的冻结事实。

    `summary_model` 是 `compaction.summary.model_ref` 指向的那条模型定义**解析后的结果**（ADR-06）：
    摘要要打到自己那个 endpoint / 凭据上，所以在 Run 创建边界解析一次、连同非密钥字段一起冻进
    本快照（`api_key` 剥离，认证走 API-09 实时读）。**它的成员引用**（`summary_model_members`）
    走与主模型同一口径冻结：摘要调用与主调用共享物理资源上限，冻结的是非密钥关系与权重，
    实际 Key 与在飞额度实时协调（`members=None` 与 `[]` 的区别同主模型）。

    `artifact.retention_days` / `artifact.cleanup_batch_size` **不进本快照**：它们属 Console
    清理（一条 CLI 操作，不是 Run），在操作边界从平台设置取。
    """
    settings = compaction if compaction is not None else default_compaction_settings()
    defaults = execution if execution is not None else ExecutionDefaults()
    agent = defaults.agent_policy
    memory = defaults.memory_policy
    policy: dict[str, Any] = {
        "async_tools": AsyncToolPolicy().model_dump(mode="json"),
        "max_turns": agent.max_turns,
        "max_tool_calls": agent.max_tool_calls,
        "deadline_ms": agent.deadline_ms,
        "max_model_retries": agent.max_model_retries,
        "max_identical_failures": agent.max_identical_failures,
        "memory": asdict(memory),
        "artifact": {"max_archive_files": defaults.max_archive_files},
        "locale": {
            "default_locale": defaults.locale or LocaleSettings().default_locale,
            "default_timezone": defaults.timezone,
        },
        "compaction": compaction_payload(settings),
        "task": {"execution_timeout_sec": defaults.task_execution_timeout_sec},
        "egress": {
            "enabled": defaults.egress_enabled,
        },
    }
    if defaults.workspace_inputs is not None:
        policy["artifact"]["workspace_inputs"] = defaults.workspace_inputs.to_snapshot()
    frozen_pool = pool if pool is not None else resolve_pool_execution_policy(None)
    policy.update(pool_policy_payload(frozen_pool))
    if members is not None:
        policy[MODEL_MEMBERS_POLICY_KEY] = [frozen_member_payload(member) for member in members]
    if summary_model is not None:
        # 只在真的解析出摘要模型时写这个键：老快照没有它 ⇔ 该 Run 的摘要层没跑（`summary_model_of`
        # 读回 None），语义与"配置里没开摘要"一致。
        policy["summary_model"] = _snapshot_model(summary_model)
    if summary_members is not None:
        policy[SUMMARY_MODEL_MEMBERS_POLICY_KEY] = [
            frozen_member_payload(member) for member in summary_members
        ]
    if adjudication is not None:
        # 审核开关随 Run 冻结：只影响新 Run，之后改环境变量不影响已建/在飞 Run。
        policy[ADJUDICATION_POLICY_KEY] = adjudication.frozen_payload()
    return policy


def frozen_member_payload(member: MemberRef) -> dict[str, Any]:
    """一名成员被冻结成**恰三键**：非密钥身份 + 权重（每一项都参与 content_hash）。"""
    return {
        "deployment_id": str(member.deployment_id),
        "credential_id": str(member.credential_id),
        "weight": member.weight,
    }


def frozen_model_members_of(policy: Mapping[str, Any] | None) -> tuple[MemberRef, ...] | None:
    """从**已冻结**的 `policy_json` 还原成员非密钥引用；缺该键（旧行/直构路径）返回 None。

    形状坏（键集不符 / 引用非 UUID / 权重非正整数）显式抛 `PlatformSettingsError`：冻结数据
    是 Run 的执行语义，宁可失败也不按猜出的值解释。旧行**不补新默认**——返回 None 而不是
    当前库里的成员事实。
    """
    return _frozen_members_section(policy, MODEL_MEMBERS_POLICY_KEY)


def frozen_summary_members_of(policy: Mapping[str, Any] | None) -> tuple[MemberRef, ...] | None:
    """从**已冻结**的 `policy_json` 还原**摘要模型**的成员非密钥引用；缺该键返回 None。

    与主模型同一读回口径（同一形状校验、同样不补新默认）：摘要调用与主调用共享物理资源上限，
    冻结的只是非密钥关系与权重，实际 Key 实时经受信接口解析。
    """
    return _frozen_members_section(policy, SUMMARY_MODEL_MEMBERS_POLICY_KEY)


def _frozen_members_section(policy: Mapping[str, Any] | None, key: str) -> tuple[MemberRef, ...] | None:
    entries = (policy or {}).get(key)
    if entries is None:
        return None
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        raise PlatformSettingsError(f"frozen {key} must be a list")
    return tuple(_frozen_member(entry) for entry in entries)


def _frozen_member(entry: Any) -> MemberRef:
    if not isinstance(entry, Mapping) or set(entry) != set(FROZEN_MEMBER_KEYS):
        raise PlatformSettingsError("frozen model member must carry exactly its non-secret keys")
    weight = entry["weight"]
    if isinstance(weight, bool) or not isinstance(weight, int) or weight <= 0:
        raise PlatformSettingsError("frozen model member weight must be a positive integer")
    try:
        return MemberRef(
            deployment_id=uuid.UUID(str(entry["deployment_id"])),
            credential_id=uuid.UUID(str(entry["credential_id"])),
            weight=weight,
        )
    except (ValueError, AttributeError) as exc:
        raise PlatformSettingsError("frozen model member references must be UUIDs") from exc


def summary_model_of(policy: Mapping[str, Any] | None) -> ResolvedModel | None:
    """从**已冻结**的 `policy_json` 还原摘要模型（resume 与执行期都走这条）。

    没有这个键（未开摘要 / 解析失败 / 本需求上线前创建的行）⇒ 返回 None：摘要层本轮不跑。
    **绝不**退回主模型——那正是修复前的行为（配置写了却不生效）。
    """
    if not isinstance(policy, Mapping):
        return None
    section = policy.get("summary_model")
    if not isinstance(section, Mapping):
        return None
    try:
        return ResolvedModel.model_validate(dict(section))
    except ValidationError:
        return None


def adjudication_settings_of(policy: Mapping[str, Any] | None) -> AdjudicationSettings | None:
    """从**已冻结**的 `policy_json` 还原审核开关（resume 与执行期都走这条）。

    没有这个段（本需求上线前创建的行 / 配置里没开审核）⇒ 返回 None：执行器边界回退
    `AdjudicationConfigResolver.resolve()`（`_adjudication_policy`，解析后即 validate）。
    `parse` 是全函数——段内非法值收敛为最严默认（ENFORCE + FAIL_CLOSED），故这里不吞异常。
    冻结语义保证改环境变量只影响
    后续新 Run，在飞 Run 用它自己那份。
    """
    if not isinstance(policy, Mapping):
        return None
    section = policy.get(ADJUDICATION_POLICY_KEY)
    if not isinstance(section, Mapping) or not section:
        return None
    return AdjudicationSettings.parse(dict(section))


def _section(policy: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = policy.get(key)
    return value if isinstance(value, Mapping) else {}


def _frozen_int(source: Mapping[str, Any], key: str, default: int) -> int:
    value = source.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _frozen_str(source: Mapping[str, Any], key: str, default: str) -> str:
    value = source.get(key)
    return value if isinstance(value, str) and value else default


def _optional_str(value: object) -> str | None:
    """Old policy rows may not carry a leaf at all; keep that distinct from a default."""
    return value if isinstance(value, str) and value else None


def _frozen_memory_policy(policy: Mapping[str, Any]) -> MemoryPolicySettings:
    section = _section(policy, "memory")
    if set(section) != set(asdict(MemoryPolicySettings())):
        raise PlatformSettingsError("snapshot memory policy must contain every schema leaf")
    return parse_platform_settings({"memory": dict(section)}).memory


async def _conversation_has_uploads(session: AsyncSession, run: RunRecord) -> bool:
    uploads = sa.select(Artifact.id).where(
        Artifact.tenant_id == run.tenant_id, Artifact.conversation_id == run.conversation_id,
        Artifact.run_id.is_not(None), Artifact.task_id.is_(None), Artifact.is_deleted.is_(False),
        Artifact.artifact_type.in_(INBOUND_ARTIFACT_TYPES),
    )
    return bool(await session.scalar(sa.select(uploads.exists())))


def _frozen_workspace_inputs(artifact: Mapping[str, object]) -> WorkspaceInputPolicy | None:
    if "workspace_inputs" not in artifact:
        return None
    try:
        return WorkspaceInputPolicy.from_snapshot(artifact["workspace_inputs"])
    except ValueError:
        logger.warning("invalid_frozen_workspace_inputs")
        return None


def execution_defaults_of(policy: Mapping[str, Any] | None) -> ExecutionDefaults:
    """Restore the frozen execution policy; incomplete memory snapshots are invalid.

    Maintenance drains legacy in-flight Runs before deployment. Historical terminal snapshots
    stay unchanged for audit and do not participate in resume or consolidation.
    """
    if not isinstance(policy, Mapping):
        return ExecutionDefaults()
    agent_defaults = AgentSettings()
    return ExecutionDefaults(
        agent_policy=AgentPolicy(
            max_turns=_frozen_int(policy, "max_turns", agent_defaults.max_turns),
            max_tool_calls=_frozen_int(policy, "max_tool_calls", agent_defaults.max_tool_calls),
            deadline_ms=_frozen_int(policy, "deadline_ms", agent_defaults.deadline_ms),
            max_model_retries=_frozen_int(policy, "max_model_retries", agent_defaults.max_model_retries),
            max_identical_failures=_frozen_int(
                policy, "max_identical_failures", agent_defaults.max_identical_failures
            ),
        ),
        egress_budget=EffectiveEgressBudget.model_validate(policy.get("egress_budget", {})),
        memory_policy=_frozen_memory_policy(policy),
        task_execution_timeout_sec=validate_task_execution_timeout(
            _section(policy, "task").get("execution_timeout_sec")
        ),
        learning=learning_of(policy),
        workspace_inputs=_frozen_workspace_inputs(_section(policy, "artifact")),
        max_archive_files=_frozen_int(
            _section(policy, "artifact"),
            "max_archive_files",
            ArtifactSettings().max_archive_files,
        ),
        locale=_optional_str(_section(policy, "locale").get("default_locale")),
        timezone=_frozen_str(
            _section(policy, "locale"),
            "default_timezone",
            LocaleSettings().default_timezone,
        ),
        workday_calendar=_frozen_str(
            _section(policy, "locale"),
            "workday_calendar",
            LocaleSettings().workday_calendar,
        ),
        egress_enabled=bool(_section(policy, "egress").get("enabled", False)),
    )


def _execution_and_learning(parsed: PlatformSettings) -> tuple[ExecutionDefaults, dict[str, object]]:
    """冻结完整学习设置，执行器与快照共用这一份投影。"""
    agent = parsed.agent
    learning = frozen_learning_payload(parsed.learning)
    execution = ExecutionDefaults(
        agent_policy=AgentPolicy(
            max_turns=agent.max_turns,
            max_tool_calls=agent.max_tool_calls,
            deadline_ms=agent.deadline_ms,
            max_model_retries=agent.max_model_retries,
            max_identical_failures=agent.max_identical_failures,
        ),
        memory_policy=parsed.memory,
        task_execution_timeout_sec=parsed.task.execution_timeout_sec,
        learning=learning_of({LEARNING_POLICY_KEY: learning}),
        max_archive_files=parsed.artifact.max_archive_files,
        locale=parsed.locale.default_locale,
        timezone=parsed.locale.default_timezone,
        workday_calendar=parsed.locale.workday_calendar,
        egress_enabled=parsed.egress.enabled,
    )
    return execution, learning


#: 「无平台设置时」的 schema 默认策略快照（导入期求值一次）。它不是运行期动态默认源：
#: 新 Run 的 `policy_json` 一律由 Run 创建边界取到的平台快照 + Agent 覆盖解析后冻结（`_create_run`）。
DEFAULT_POLICY: dict[str, Any] = snapshot_policy()
RUN_ABANDONED = "RUN_ABANDONED"
#: 初始排队期限到期（与领取竞争同一状态 CAS）：超时后不得再调用模型。
RUN_QUEUE_TIMEOUT = "RUN_QUEUE_TIMEOUT"
ASSISTANT_MESSAGE_EVENT = "ASSISTANT_MESSAGE"
RUN_CREATED_EVENT = "run.created"
RUN_FAILED_EVENT = "run.failed"
INTERRUPT_RESOLVED = "RESOLVED"
TERMINAL_STREAM_TYPES = (RUN_COMPLETED_EVENT, RUN_FAILED_EVENT)


@dataclass(frozen=True, slots=True)
class _AdmissionMaterials:
    """受理边界（写事务外）取齐的 Console 材料：定义、设置快照、摘要模型与凭据。

    写事务内只允许纯计算与 DB 读写；网络材料一律在这里一次取齐。凭据只进内存、不落快照。
    """

    run_id: uuid.UUID
    resolved: ResolveDefinitionResponse
    settings: PlatformSettingsSnapshot
    compaction: CompactionSettings
    model: ResolvedModel
    summary_model: ResolvedModel | None
    mcp_secrets: dict[str, str]


@dataclass(frozen=True, slots=True)
class _AdmissionRequest:
    request: RunRequest
    key: str
    fingerprint: str


@dataclass(frozen=True, slots=True)
class _AdmissionWrite:
    submission: RunSubmission
    attachments: tuple[PersistedAttachment, ...] = ()
    replayed: bool = False
    clarify: bool = False


@dataclass(frozen=True, slots=True)
class _Creation:
    run: RunRecord
    snapshot: RuntimeSnapshot
    policy: AdmissionPolicy
    execution: ExecutionDefaults
    uploads: tuple[ChannelUpload, ...]
    pool: PoolExecutionPolicy
    members: tuple[MemberRef, ...]
    summary_members: tuple[MemberRef, ...] | None


STREAM_BUSINESS_TYPES: dict[str, str] = {
    RUN_CREATED_EVENT: "RUN_CREATED",
    # 正文流事件的**业务名**按 Console 词表归类（内容流不进运行轮廓，与 token 级增量同类）；
    # 行的精确身份仍是 `stream_type`（`message.delta`/`message.snapshot`），公开投影按它分派。
    "message.delta": "ASSISTANT_DELTA",
    "message.snapshot": "ASSISTANT_DELTA",
    "model.started": "MODEL_CALL_STARTED",
    "model.completed": "MODEL_CALL_COMPLETED",
    "tool.started": "TOOL_CALL_STARTED",
    "tool.completed": "TOOL_CALL",
    "assistant.turn": "ASSISTANT_TURN",
    "skill.loaded": "SKILL_LOADED",
    "artifact.created": "ARTIFACT_CREATED",
    "interrupt.required": "INTERRUPT_REQUIRED",
    "task.accepted": "TASK_ACCEPTED",
    RUN_COMPLETED_EVENT: ASSISTANT_MESSAGE_EVENT,
    RUN_FAILED_EVENT: "RUN_FAILED",
}

#: `policy_json` 里冻结的成员段：非密钥引用 + 权重（Key/指纹/计量身份不在其中）
MODEL_MEMBERS_POLICY_KEY = "model_members"
#: 摘要模型的成员段：与主模型同一冻结口径（摘要调用与主调用共享物理资源上限）
SUMMARY_MODEL_MEMBERS_POLICY_KEY = "summary_model_members"
#: 一名冻结成员允许携带的全部键；多一个（例如 `key_resource_id`）就是泄漏，显式拒绝
FROZEN_MEMBER_KEYS = ("deployment_id", "credential_id", "weight")


@dataclass(frozen=True)
class RunStart:
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    resumed: bool
    events: AsyncIterator[ExecutorEvent]
    #: 受理事实：新 Run / 重放 / 续跑后的真实 Run 状态（202 直接用它，不再回读 Run）。
    status: RunStatus
    #: 受理事务里已持久化的阶段投影；202 响应头直接带回，避免 Gateway 另发 get_run。
    execution_status: Any | None = None


@dataclass(frozen=True)
class FinalState:
    status: str
    error_code: str | None


@dataclass(frozen=True, slots=True)
class SegmentResult:
    outcome: AgentRunStatus = AgentRunStatus.COMPLETED
    final_text: str = ""
    failure: Exception | None = None
    #: 执行器是否给出了终态（`runner.outcome`）。取消/中断时执行器不产终态，此时 outcome
    #: 保持默认 COMPLETED、正文为空——那不是"成功但没有正文"，不能套空正文失败判定。
    terminal_seen: bool = True
    #: Kernel 的终止事实；异常出口从 `RunnerError.termination` 取同一份快照。
    snapshot: TerminationSnapshot | None = None
    #: 确认/拒绝工具的用户可见回执：模型没有正文时兜底成一条可见回答。
    receipt_text: str = ""
    preview_published: bool = False
    call_attempt_id: uuid.UUID | None = None


def _track_dispatch(event: ExecutorEvent) -> None:
    lifecycle = current_execution_lifecycle()
    if lifecycle is None or lifecycle.dispatches is None:
        return
    if event.type == "assistant.turn":
        lifecycle.dispatches.declare(
            call["id"] for call in event.data.get("tool_calls", ()) if isinstance(call, dict) and "id" in call
        )
        return
    key = event.data.get("tool_call_id")
    if not isinstance(key, str) or not key:
        lifecycle.dispatches = None
    elif event.type == "tool.started":
        lifecycle.dispatches.start(prepared_fact(key, event.data))
    elif event.data.get("state") == "COMPLETED":
        lifecycle.dispatches.complete(key, event.data)


def _terminal_status(target: RunStatus) -> dict[str, object]:
    # Only a fully committed execution reaches successful finalization. An interrupted run has no proof.
    lifecycle = current_execution_lifecycle()
    writes = lifecycle.dispatches if lifecycle else None
    result: dict[str, object] = {"status": str(target)}
    if target == RunStatus.COMPLETED and writes is not None and not (writes.pending or writes.earlier):
        result[VERIFIED_WRITES] = True
    return result


def _check_event_boundary(pending: Sequence[ExecutorEvent], event: ExecutorEvent) -> None:
    if pending and pending[0].group_id != event.group_id:
        raise AppError(ErrorCode.RUN_EVENT_PERSISTENCE_FAILED)
    if event.group_id is None:
        if event.group_last:
            raise AppError(ErrorCode.RUN_EVENT_PERSISTENCE_FAILED)
    elif not event.group_id or event.seq is not None or event.type == "runner.outcome":
        raise AppError(ErrorCode.RUN_EVENT_PERSISTENCE_FAILED)


@dataclass(frozen=True, slots=True)
class _AdmissionPrecheck:
    run_id: uuid.UUID | None
    waiting: bool = False
    has_question: bool = False
    interrupt_id: uuid.UUID | None = None


@dataclass(slots=True)
class _AdmissionTiming:
    started: float
    precheck: float = 0.0
    materials: float = 0.0
    wait: float = 0.0
    claim_ms: int = 0
    resolve_ms: int = 0

    def record(self, tenant_id: str) -> None:
        t_precheck, t_materials = self.precheck, self.materials
        claim_ms, wait_seconds = self.claim_ms, self.wait
        t_write = time.monotonic() - self.started - t_precheck - t_materials - wait_seconds
        record_latency(RUN_ADMISSION_STAGE_SECONDS, t_precheck, {"stage": "precheck"})
        record_latency(RUN_ADMISSION_STAGE_SECONDS, t_materials, {"stage": "materials"})
        record_latency(RUN_ADMISSION_STAGE_SECONDS, wait_seconds, {"stage": "wait"})
        record_latency(RUN_ADMISSION_STAGE_SECONDS, claim_ms / 1000.0, {"stage": "claim"})
        record_latency(
            RUN_ADMISSION_STAGE_SECONDS,
            max(0.0, t_write - claim_ms / 1000.0),
            {"stage": "write"},
        )
        if t_precheck + t_materials + wait_seconds + t_write > 1.0:
            logger.warning(
                "admission_stage_slow",
                extra={
                    "tenant_id": tenant_id,
                    "precheck_ms": int(t_precheck * 1000),
                    "materials_ms": int(t_materials * 1000),
                    "wait_ms": int(wait_seconds * 1000),
                    "write_ms": int(t_write * 1000),
                    "claim_ms": claim_ms,
                    "resolve_ms": self.resolve_ms,
                },
            )


@dataclass(slots=True)
class _ConsumeTiming:
    """执行器消费耗时。失败或取消前的持久化等待也归入 persist。"""

    started: float
    persist_seconds: float = 0.0
    event_seen: bool = False
    delta_seen: bool = False

    def observe(self, run: RunRecord, event_type: str) -> bool:
        if not self.event_seen:
            self.event_seen = True
            self.first_event(run, event_type)
        if event_type != "message.delta" or self.delta_seen:
            return False
        self.delta_seen = True
        self.first_delta(run)
        return True

    def first_event(self, run: RunRecord, event_type: str) -> None:
        elapsed = time.monotonic() - self.started
        record_latency(RUN_CONSUME_SECONDS, elapsed, {"stage": "first_event"})
        elapsed_ms = int(elapsed * 1000)
        if elapsed_ms > 5000:
            logger.warning(
                "run_first_event_slow",
                extra={
                    "tenant_id": run.tenant_id,
                    "run_id": str(run.id),
                    "event_type": event_type,
                    "elapsed_ms": elapsed_ms,
                },
            )

    def first_delta(self, run: RunRecord) -> None:
        elapsed_ms = int((time.monotonic() - self.started) * 1000)
        if elapsed_ms > 5000:
            logger.warning(
                "run_first_delta_slow",
                extra={"tenant_id": run.tenant_id, "run_id": str(run.id), "elapsed_ms": elapsed_ms},
            )

    async def persist(self, operation: Awaitable[object]) -> None:
        started = time.monotonic()
        try:
            await operation
        finally:
            elapsed = time.monotonic() - started
            self.persist_seconds += elapsed
            record_latency(RUN_PERSIST_EVENT_SECONDS, elapsed)

    def finish(self) -> None:
        total = time.monotonic() - self.started
        record_latency(RUN_CONSUME_SECONDS, total, {"stage": "total"})
        record_latency(RUN_CONSUME_SECONDS, self.persist_seconds, {"stage": "persist"})
        record_latency(RUN_CONSUME_SECONDS, total - self.persist_seconds, {"stage": "wait"})


@dataclass(frozen=True, slots=True)
class _TailStop:
    """追尾停止判定：`stop` 为真即结束流；`event` 非空则先产出（缺终态行时按 Run 记录合成）。"""

    stop: bool
    event: ExecutorEvent | None = None


def _executor_event(row: CanonicalEventView) -> ExecutorEvent:
    """已提交 canonical 行 → 执行器事件（只搬运事实；公开白名单投影属 SSE 接缝）。"""
    data = dict(row.payload_json or {})
    if row.stream_type == RUN_STAGE_STREAM_TYPE:
        data = WebchatExecutionStatus.restore_fields(data)
    return ExecutorEvent(
        type=str(row.stream_type),
        data=data,
        seq=int(row.seq),
        timestamp=row.create_time.isoformat() if row.create_time else None,
    )


def _utcnow() -> datetime:
    """进程墙钟：只用于事件时间戳等展示字段；业务期限一律取 PG 时钟（`database_now`）。"""
    return datetime.now(UTC)


def _event_artifact_id(data: Mapping[str, Any]) -> uuid.UUID | None:
    """流事件载荷里的产物 id → canonical 行的 `artifact_id` **列**（design ADR-05）。

    重建历史时按**列**取回产物（预览 + 引用 JSON），所以这一步必须把 id 提上来：此前只写在
    `payload_json` 里，列恒为 NULL，于是外置过的工具结果跨 Run 重建时退化成 `[tool:名称]`。
    工具返回的引用 JSON 是**模型自己写的内容**，不是可信 UUID：解析失败按"没有产物"处理并留
    一条警告 —— 一个坏 id 不该让整条 Run 挂掉。
    """
    raw = data.get("artifact_id")
    if raw is None:
        return None
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError, AttributeError):
        logger.warning("event_artifact_id_invalid", extra={"artifact_id": str(raw)[:64]})
        return None


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def build_snapshot(
    *,
    tenant_id: str,
    resolved: ResolveDefinitionResponse,
    compaction: CompactionSettings | None = None,
    execution: ExecutionDefaults | None = None,
    summary_model: ResolvedModel | None = None,
    learning: Mapping[str, Any] | None = None,
    pool: PoolExecutionPolicy | None = None,
    members: Sequence[MemberRef] | None = None,
    summary_members: Sequence[MemberRef] | None = None,
) -> RuntimeSnapshot:
    # 未显式传入时按「无平台设置」（`platform_overrides={}`）合并 Agent 覆盖——仅用于不经过
    # Run 创建边界的直构调用点；生产路径由 `_create_run` 在取到平台快照后显式传入。
    settings = (
        compaction
        if compaction is not None
        else resolve_compaction_settings(resolved.agent.runtime_config, platform_overrides={})
    )
    defaults = execution if execution is not None else ExecutionDefaults()
    effective = replace(defaults, agent_policy=AgentPolicy.from_runtime_config(
        resolved.agent.runtime_config, base=defaults.agent_policy,
    ))
    policy = snapshot_policy(
        settings,
        effective,
        summary_model,
        pool,
        members,
        summary_members,
        # 冻结面板同样走 resolver：与启动期一致地 validate，避免运行期才暴露非法配置。
        adjudication=AdjudicationConfigResolver.resolve(),
    )
    policy["egress_budget"] = resolve_egress_budget(
        resolved.agent.runtime_config.get("egress_budget", {})
    ).model_dump(mode="json")
    policy["learning"] = dict(learning or {})
    from muad_contracts import AsyncToolPolicy

    policy["async_tools"] = AsyncToolPolicy.model_validate(
        resolved.agent.runtime_config.get("async_tools", {})
    ).model_dump(mode="json")
    snapshot = RuntimeSnapshot(
        tenant_id=tenant_id,
        schema_version=1,
        agent_revision=resolved.agent.revision,
        model_revision=resolved.model.revision,
        agent_json=resolved.agent.model_dump(mode="json"),
        model_json=_snapshot_model(resolved.model),
        skill_catalog_json=[skill.model_dump(mode="json") for skill in resolved.skills],
        mcp_catalog_json=[server.model_dump(mode="json") for server in resolved.mcp_servers],
        policy_json=policy,
        prompt_template_version=PROMPT_TEMPLATE_VERSION,
        content_hash="",
    )
    snapshot.content_hash = snapshot_content_hash(snapshot_content_values(snapshot))
    return snapshot


def entry_channel_of(channel_json: dict[str, Any] | None) -> str | None:
    """Run 的入口 surface 原值；它不是投递能力，能力由 Worker 用共享通道词表判定。"""
    if not channel_json:
        return None
    channel = channel_json.get("type")
    return channel if isinstance(channel, str) and channel else None


def entry_id_of(channel_json: dict[str, Any] | None) -> uuid.UUID | None:
    """Run 的入口账号逻辑 UUID（`ChannelContext.entry_id`）：Draft 的 `source` 只作审计。"""
    if not channel_json:
        return None
    raw = channel_json.get("entry_id")
    if raw is None:
        return None
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        logger.warning("run_channel_entry_id_invalid")
        return None


def _snapshot_model(model: Any) -> dict[str, Any]:
    """Snapshot/hash 中的模型信息剥离认证字段（api_key 只走 API-09 实时读取）。"""
    data: dict[str, Any] = model.model_dump(mode="json")
    data.pop("api_key", None)
    return data


def _snapshot_hash(resolved: ResolveDefinitionResponse, policy: dict[str, Any]) -> str:
    return snapshot_content_hash(
        {
            "schema_version": 1,
            "agent_revision": resolved.agent.revision,
            "model_revision": resolved.model.revision,
            "agent_json": resolved.agent.model_dump(mode="json"),
            "model_json": _snapshot_model(resolved.model),
            "skill_catalog_json": [skill.model_dump(mode="json") for skill in resolved.skills],
            "mcp_catalog_json": [server.model_dump(mode="json") for server in resolved.mcp_servers],
            "policy_json": policy,
            "prompt_template_version": PROMPT_TEMPLATE_VERSION,
        }
    )


def _segment_input(run: RunRecord, source: sa.Subquery) -> sa.ColumnElement[dict[str, object]]:
    scope = (
        CanonicalEvent.tenant_id == run.tenant_id,
        CanonicalEvent.run_id == run.id,
        CanonicalEvent.is_deleted.is_(False),
    )
    last_wait = (
        sa.select(sa.func.coalesce(sa.func.max(CanonicalEvent.seq), 0))
        .where(*scope, CanonicalEvent.event_type == "RUN_WAITING_TOOL")
        .correlate(None)
        .scalar_subquery()
    )
    return (
        sa.select(CanonicalEvent.payload_json)
        .where(
            *scope, CanonicalEvent.submission_id == source.c.id,
            CanonicalEvent.event_type == "USER_MESSAGE", CanonicalEvent.seq > last_wait,
        )
        .order_by(CanonicalEvent.seq.desc())
        .limit(1)
        .correlate(source)
        .scalar_subquery()
    )


async def read_segment_start(
    session: AsyncSession, run: RunRecord, submission_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, ExecutorEvent | None, Mapping[str, object] | None]:
    """自动续跑从同一提交读取创建事件和等待后的输入。指定提交时只复核创建事件。"""
    if submission_id is None:
        source = (
            sa.select(RunSubmission.id)
            .where(
                RunSubmission.tenant_id == run.tenant_id, RunSubmission.run_id == run.id,
                RunSubmission.is_deleted.is_(False),
            )
            .order_by(RunSubmission.create_time.desc(), RunSubmission.id)
            .limit(1)
            .subquery()
        )
    else:
        source = sa.select(sa.literal(submission_id, type_=sa.Uuid()).label("id")).subquery()
    statement = (
        sa.select(
            source.c.id, CanonicalEvent.payload_json, CanonicalEvent.seq, CanonicalEvent.create_time,
            _segment_input(run, source) if submission_id is None else sa.null(),
        )
        .select_from(source)
        .outerjoin(CanonicalEvent, sa.and_(
            CanonicalEvent.tenant_id == run.tenant_id, CanonicalEvent.run_id == run.id,
            CanonicalEvent.submission_id == source.c.id, CanonicalEvent.event_type == "RUN_CREATED",
            CanonicalEvent.is_deleted.is_(False),
        ))
        .order_by(CanonicalEvent.seq)
        .limit(1)
    )
    key, payload, seq, created_at, current = (await session.execute(statement)).one()
    if seq is None:
        return key, None, current
    if not isinstance(payload, dict):
        # 预读必须先交回提交 ID，异常由已知提交的起始事件复核路径结算。
        if submission_id is None:
            return key, None, current
        raise ValueError("RUN_CREATED payload must be an object")
    return key, ExecutorEvent(
        type=RUN_CREATED_EVENT, data=payload, seq=seq, timestamp=created_at.isoformat(),
    ), current


def _executor_terminal_event(
    event_type: str, data: dict[str, Any], seq: int
) -> ExecutorEvent:
    return ExecutorEvent(
        type=event_type,
        data=data,
        seq=seq,
        timestamp=_utcnow().isoformat(),
    )


def _synthetic_terminal(status: RunStatus, error_code: str | None, seq: int) -> ExecutorEvent:
    if status == RunStatus.FAILED:
        return _executor_terminal_event(
            RUN_FAILED_EVENT, {"status": str(status), "error_code": error_code}, seq
        )
    return _executor_terminal_event(
        RUN_COMPLETED_EVENT, {"status": str(status), "final_text": ""}, seq
    )


@dataclass(frozen=True, slots=True)
class _TerminalCommit:
    event: ExecutorEvent
    target: RunStatus
    wake: bool = True
    receipt: RunNotificationReceipt | None = None
    record_metric: bool = True


@dataclass(frozen=True, slots=True)
class _ReapCandidate:
    id: uuid.UUID
    tenant_id: str
    conversation_id: uuid.UUID


async def reap_abandoned_runs(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        rows = (
            await session.execute(
                sa.select(RunRecord.id, RunRecord.tenant_id, RunRecord.conversation_id)
                .where(
                    RunRecord.status == RunStatus.RUNNING,
                    RunRecord.lease_until < sa.func.now(),
                    RunRecord.is_deleted.is_(False),
                )
                .order_by(RunRecord.lease_until, RunRecord.id)
                .limit(128)
            )
        ).all()
        candidates = [
            _ReapCandidate(
                id=row.id,
                tenant_id=row.tenant_id,
                conversation_id=row.conversation_id,
            )
            for row in rows
        ]
    reaped = 0
    for candidate in candidates:
        reaped += await _reap_one(session_factory, candidate)
    if reaped:
        record_counter(RUN_RECLAIM_METRIC, reaped)
    return reaped


async def _reap_one(factory: async_sessionmaker[AsyncSession], candidate: _ReapCandidate) -> int:
    from .async_tools.operations import cancel_operations
    from .tool_result_receipts import lock_run_source

    async with factory() as session, session.begin():
        run, _ = await lock_run_source(
            session, candidate.tenant_id, candidate, with_continuation=False
        )
        now = await database_now(session)
        if run.status != RunStatus.RUNNING or run.lease_until is None or run.lease_until >= now:
            return 0
        await cancel_operations(session, run, now=now)
        changed = await session.scalar(
            sa.update(RunRecord)
            .where(
                RunRecord.id == run.id,
                RunRecord.tenant_id == run.tenant_id,
                RunRecord.is_deleted.is_(False),
                RunRecord.status == RunStatus.RUNNING,
                RunRecord.lease_until < now,
            )
            .values(
                status=RunStatus.FAILED,
                error_code=RUN_ABANDONED,
                end_time=now,
                lease_owner=None,
                lease_until=None,
                queue_stage=None,
                update_time=now,
            )
            .returning(RunRecord.id)
        )
        if changed is None:
            return 0
        # 接管后的终态释放：与回收同事务，重复回收不再递减（CAS 幂等）。
        await release_admission_in(session, run=run)
        seq = await write_maintenance_failure(session, run, RUN_ABANDONED)
        await session.execute(sa.update(RunSubmission).where(
            RunSubmission.tenant_id == run.tenant_id, RunSubmission.run_id == run.id,
            RunSubmission.status == "OPEN", RunSubmission.is_deleted.is_(False),
        ).values(status=SUBMISSION_CLOSED, last_seq=seq, update_time=now,
                 terminal_result_json={"status": "FAILED", "error_code": RUN_ABANDONED}))
    await get_event_tail_hub().publish(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        state_change=True,
    )
    return 1


async def expire_queued_runs(session_factory: async_sessionmaker[AsyncSession], *, limit: int = 128) -> int:
    """初始排队期限到期的 Run：CAS 置 FAILED/RUN_QUEUE_TIMEOUT 并释放份额（§3.2）。

    与「领取」竞争同一行状态 CAS：领取胜出即清 `queue_stage` ⇒ 本扫描不再命中；本扫描胜出
    ⇒ 领取的 `starting` 判定失败 ⇒ 超时后绝不调用模型。候选限定「从未被领取过」
    （`execution_epoch == 0` 且 `queue_stage` 非空）：只约束首次领取前的等待，已开跑/续跑/
    人工恢复的 Run 不会被旧排队期限误杀（后续模型等待另受等待预算与 Run 绝对期限约束）。
    """
    async with session_factory() as session:
        candidates = list(
            await session.scalars(
                sa.select(RunRecord)
                .where(
                    RunRecord.queue_stage.is_not(None),
                    RunRecord.status == RunStatus.CREATED,
                    RunRecord.execution_epoch == 0,
                    RunRecord.queue_deadline_at.is_not(None),
                    RunRecord.queue_deadline_at <= sa.func.now(),
                    RunRecord.is_deleted.is_(False),
                )
                .order_by(RunRecord.queue_deadline_at, RunRecord.id)
                .limit(limit)
            )
        )
    expired = 0
    for candidate in candidates:
        expired += await _expire_queued_one(session_factory, candidate)
    return expired


async def _expire_queued_one(factory: async_sessionmaker[AsyncSession], candidate: RunRecord) -> int:
    from .tool_result_receipts import lock_run_source

    run_id, tenant_id = candidate.id, candidate.tenant_id
    async with factory() as session, session.begin():
        run, _ = await lock_run_source(session, tenant_id, candidate)
        changed = await session.scalar(
            sa.update(RunRecord)
            .where(
                RunRecord.id == run.id,
                RunRecord.tenant_id == run.tenant_id,
                RunRecord.is_deleted.is_(False),
                RunRecord.status == RunStatus.CREATED,
                RunRecord.execution_epoch == 0,
                RunRecord.queue_stage.is_not(None),
                RunRecord.queue_deadline_at.is_not(None),
                RunRecord.queue_deadline_at <= sa.func.now(),
            )
            .values(
                status=RunStatus.FAILED,
                error_code=RUN_QUEUE_TIMEOUT,
                error_message=RUN_QUEUE_TIMEOUT,
                queue_stage=None,
                queue_reason=RUN_QUEUE_TIMEOUT,
                end_time=sa.func.now(),
                lease_owner=None,
                lease_until=None,
                update_time=sa.func.now(),
            )
            .returning(RunRecord.id)
        )
        if changed is None:
            return 0
        await release_admission_in(session, run=run)
        await _close_queued_run(session, run)
    record_counter(RUN_QUEUE_TIMEOUT_METRIC)
    logger.warning("run_queue_timeout", extra={"run_id": str(run_id), "tenant_id": tenant_id})
    return 1


async def _close_queued_run(session: AsyncSession, run: RunRecord) -> None:
    """排队过期的收尾（与终态更新同事务）：RUN_FAILED 事件 + 用户通知 + 关闭仍 OPEN 的提交。

    终态 Run 不得留下可被继续领取的 OPEN 提交，否则重放/领取路径会读到半开的旧提交。
    """
    terminal_event_id = uuid.uuid4()
    # 排队期间会话可能已被删除：终态仍要写（读路径按 is_deleted 隐藏），否则 Run 卡在活跃态。
    seq = await EventWriter(session, allow_deleted_conversation=True).append(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        event_type="RUN_FAILED",
        stream_type=RUN_FAILED_EVENT,
        payload={"status": str(RunStatus.FAILED), "error_code": RUN_QUEUE_TIMEOUT},
        event_id=terminal_event_id,
    )
    # 排队超时也是用户可见的终态：通知与终态同一事务（design §3.6）。
    await write_run_notification(
        session,
        run=run,
        kind=KIND_RUN_COMPLETED,
        delivery_key=run_terminal_key(run.id),
        event_id=terminal_event_id,
        push_messages=True,
    )
    submission_id = await session.scalar(
        sa.select(RunSubmission.id).where(
            RunSubmission.tenant_id == run.tenant_id,
            RunSubmission.run_id == run.id,
            RunSubmission.status == "OPEN",
            RunSubmission.is_deleted.is_(False),
        )
    )
    if submission_id is None:
        return
    await RunSubmissionService(get_session_factory).finalize_in(
        session,
        submission_id,
        status=SUBMISSION_CLOSED,
        last_seq=int(seq),
        terminal_result_json={"status": str(RunStatus.FAILED), "error_code": RUN_QUEUE_TIMEOUT},
    )


def _creation_fingerprint(request: RunRequest, tenant_id: str) -> str:
    return submission_fingerprint(
        endpoint=ENDPOINT_CREATE_RUN,
        key_payload={
            # `tenant_id` 与 `endpoint` 是 RULE-api-002 要求的两个判别键
            "tenant_id": tenant_id,
            "agent_id": str(request.agent_id),
            "platform_user_id": str(request.platform_user_id),
            "conversation_id": str(request.conversation_id) if request.conversation_id else None,
            "channel": request.channel.type,
            "message_type": request.message.type,
            "message_text": request.message.text,
            # 附件与投递路由**都是请求语义的一部分**：同一个 key 换了附件、或换了接收方，
            # 就不是同一个请求 —— 必须撞 `IDEMPOTENCY_MISMATCH`，而不是把新附件悄悄丢掉、
            # 或把回复发给上一个人（2026-10-06 review）。附件取存储键 + 校验和（字节的稳定
            # 标识），路由取 `delivery_route_of` 用的那三个判别字段。
            "attachments": sorted(
                [ref.storage_key, ref.checksum, str(ref.kind), ref.media_type, ref.size]
                for ref in request.message.attachments
            ),
            # 暂存上传引用（upload_id 是不透明 UUID）：同 key 换上传就是另一个请求；
            # 指纹只含 upload_id，不含权威元信息——那些在受理时从登记行读取。
            "upload_ids": sorted(str(upload_id) for upload_id in request.message.upload_ids),
            "route": {
                "entry_id": str(request.channel.entry_id),
                "bot_id": request.channel.bot_id,
                "external_user_id": request.channel.external_user_id,
                "external_conversation_id": request.channel.external_conversation_id,
            },
        },
        message_id=request.message.id,
    )


def _credential_canaries(
    model: ResolvedModel,
    summary: ResolvedModel | None,
    secrets: Mapping[str, str],
) -> tuple[str, ...]:
    values = (model.api_key, summary.api_key if summary else None, *secrets.values())
    return tuple(value for value in values if value)


#: 每进程同时进行的准入上限：把写事务占用的 DB 连接数封顶，池的其余连接留给执行与调度。
#: 800 用户实测：200 个并发准入各持连接约 4s，把单 Pod 200 的池占满，准入在 claim_in
#: 排队 26s（正是 30s 客户端超时的来源）。超出闸门的请求在 asyncio 排队、不占连接。
ADMISSION_CONCURRENCY_LIMIT = 64


_stream_scope_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def stream_scope_gate() -> asyncio.Semaphore:
    """SSE 打开前的短 DB 段闸门：并发上限 = 本进程 DB 池总容量。

    100 条流同时打开时，先让请求在**应用层**排队，而不是让 100 个请求同时撞 pool
    的 1s pool_timeout（后者会变成 500）。闸门内只做 load run / cursor 校验，随后立即
    释放 Session 返回 StreamingResponse；流内追尾走 EventTailHub 的独立短事务。
    """
    loop = asyncio.get_running_loop()
    gate = _stream_scope_gates.get(loop)
    if gate is None:
        settings = process_settings()
        # 留一条连接给正在执行的 Run/维护循环；SSE 打开段永远不超过池容量的其余部分。
        gate = asyncio.Semaphore(max(1, settings.db_pool_size + settings.db_max_overflow - 1))
        _stream_scope_gates[loop] = gate
    return gate


class AdmissionQueueFull(RuntimeError):
    """准入闸门后的排队已到上限：调用方必须显式拒绝（429），不能无限等待。"""


@dataclass(frozen=True, slots=True)
class AdmissionGateStats:
    inflight: int
    waiting: int
    limit: int
    queue_limit: int


class BoundedAdmissionGate:
    """有界准入闸门：`limit` 个在飞 + `queue_limit` 个等待，超出立即拒绝。"""

    def __init__(self, limit: int, queue_limit: int) -> None:
        if limit < 1 or queue_limit < 0:
            raise ValueError("invalid admission gate budget")
        self._limit = limit
        self._queue_limit = queue_limit
        self._semaphore = asyncio.Semaphore(limit)
        self._inflight = 0
        self._waiting = 0
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> BoundedAdmissionGate:
        wait = False
        async with self._lock:
            if self._inflight >= self._limit:
                if self._waiting >= self._queue_limit:
                    raise AdmissionQueueFull("admission queue is full")
                self._waiting += 1
                wait = True
            else:
                self._inflight += 1
        if wait:
            await self._semaphore.acquire()
            async with self._lock:
                self._waiting -= 1
                self._inflight += 1
        else:
            await self._semaphore.acquire()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self._semaphore.release()
        async with self._lock:
            self._inflight -= 1

    @property
    def stats(self) -> AdmissionGateStats:
        return AdmissionGateStats(
            inflight=self._inflight,
            waiting=self._waiting,
            limit=self._limit,
            queue_limit=self._queue_limit,
        )


_process_admission_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, BoundedAdmissionGate] = (
    weakref.WeakKeyDictionary()
)


def process_admission_gate(limit: int | None = None, queue_limit: int | None = None) -> BoundedAdmissionGate:
    """取当前事件循环的准入闸门（与执行/调度共享同一个 DB 池）。

    在飞准入不得超过本进程池容量：`pool + overflow` 是硬上限，admission gate 比它更大时
    只会把请求堆在 SQLAlchemy 的排队里（preflight 也拒绝这种配置）。
    """
    settings = process_settings()
    if limit is None:
        limit = max(
            1,
            min(
                ADMISSION_CONCURRENCY_LIMIT,
                settings.db_pool_size + settings.db_max_overflow,
            ),
        )
    if queue_limit is None:
        queue_limit = settings.runtime_admission_queue_limit
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return BoundedAdmissionGate(limit, queue_limit)
    gate = _process_admission_gates.get(loop)
    if gate is None:
        gate = BoundedAdmissionGate(limit, queue_limit)
        _process_admission_gates[loop] = gate
    return gate


def admission_gate_stats() -> AdmissionGateStats:
    try:
        gate = process_admission_gate()
    except RuntimeError:
        return AdmissionGateStats(0, 0, ADMISSION_CONCURRENCY_LIMIT, 0)
    return gate.stats


def reset_admission_gates() -> None:
    """测试专用：清理当前事件循环的闸门缓存。"""
    try:
        _process_admission_gates.pop(asyncio.get_running_loop(), None)
    except RuntimeError:
        return


#: 取消探测的 PG 兜底间隔：Redis 提示是快路径，PG 只在提示命中或间隔到时读一次。
CANCEL_DB_FALLBACK_SEC = 5.0


def _log_launch_failure(task: asyncio.Task[None]) -> None:
    """后台启动任务失败必须留痕（不得静默丢失）：被取消是正常收尾。"""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.warning("run_launch_failed", extra={"error_type": type(error).__name__})


class _CancelProbe:
    """单 Run 的取消探测节流：每个 250ms 节拍只问 Redis，PG 每 `CANCEL_DB_FALLBACK_SEC` 兜底一次。

    旧实现每个节拍都开一个 DB 会话（800 个 Run ≈ 3,200 次/秒）：会话 churn 耗尽连接池，
    SQLAlchemy 的阻塞式取连接把事件循环冻住（实测 14s 的 idle-in-transaction 停顿、准入
    写事务 P50 4.5s）。DB 仍是权威事实：Redis 提示命中立即用 PG 确认，未命中按间隔兜底；
    Redis 不可用时退化为纯兜底（取消检测 ≤5s），不影响正确性。
    """

    def __init__(
        self,
        *,
        hint_set: Callable[[], Awaitable[bool]],
        check_db: Callable[[], Awaitable[bool]],
        fallback_sec: float = CANCEL_DB_FALLBACK_SEC,
    ) -> None:
        self._hint_set = hint_set
        self._check_db = check_db
        self._fallback_sec = fallback_sec
        self._last_db_check = float("-inf")

    async def check(self) -> bool:
        if not await self._hint_set():
            now = time.monotonic()
            if now - self._last_db_check < self._fallback_sec:
                return False
        # 只有成功返回的 PG 核对才推进兜底节流；失败由外层探测按有界退避重试，
        # 不能被这里的节流误判为一次成功探测。
        decision = await self._check_db()
        self._last_db_check = time.monotonic()
        return decision


@dataclass(slots=True)
class _CancelCheck:
    identity: ExecutionIdentity
    future: asyncio.Future[bool]


def _cancel_verdict(
    identity: ExecutionIdentity,
    row: Any,
    moment: datetime,
) -> bool:
    """进程级批量取消判定：与 `_cancel_state_in_db`/`ensure_execution` 同一口径。"""
    if row is None:
        return True
    (
        run_id,
        tenant_id,
        status,
        is_deleted,
        cancel_requested,
        lease_owner,
        execution_epoch,
        lease_until,
        deadline_at,
    ) = row[:9]
    if (
        is_deleted
        or run_id != identity.run_id
        or tenant_id != identity.tenant_id
        or cancel_requested
    ):
        return True
    if (
        str(status) != str(RunStatus.RUNNING)
        or lease_owner != identity.owner
        or int(execution_epoch) != identity.epoch
        or lease_until is None
        or lease_until <= moment
        or (deadline_at is not None and deadline_at <= moment)
    ):
        return True
    return False


class CancelProbeCoordinator:
    """进程级取消探测合批：活跃 Run 的 PG 兜底检查合并为一次 `IN (...)` 查询。

    Redis hint 仍逐 Run 即时生效；hint 未命中时的 PG 兜底按进程活跃集合批量执行，
    结果按 Run 身份/epoch/lease/deadline 逐条判定，失败显式回传给全部等待者。
    """

    def __init__(self) -> None:
        self._pending: list[_CancelCheck] = []
        self._task: asyncio.Task[None] | None = None

    async def check(self, identity: ExecutionIdentity) -> bool:
        loop = asyncio.get_running_loop()
        check = _CancelCheck(identity=identity, future=loop.create_future())
        self._pending.append(check)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._flush(), name="cancel-probe-batch")
        return await check.future

    async def _flush(self) -> None:
        # 让同一事件循环节拍内的并发探测先入队，再合并为一条查询。
        await asyncio.sleep(0)
        while self._pending:
            batch, self._pending = self._pending, []
            try:
                results = await asyncio.wait_for(
                    self._query(batch), timeout=CANCEL_PROBE_QUERY_TIMEOUT_SEC
                )
            except asyncio.CancelledError:
                for item in batch:
                    if not item.future.done():
                        item.future.cancel()
                raise
            except Exception as exc:  # noqa: BLE001 - 显式回传给每个等待者
                for item in batch:
                    if not item.future.done():
                        item.future.set_exception(exc)
                continue
            for item, verdict in zip(batch, results, strict=True):
                if not item.future.done():
                    item.future.set_result(verdict)

    async def _query(self, batch: list[_CancelCheck]) -> list[bool]:
        if not batch:
            return []
        identities = {
            (item.identity.tenant_id, item.identity.run_id): item.identity
            for item in batch
        }.values()
        conditions = [
            sa.and_(
                RunRecord.tenant_id == identity.tenant_id,
                RunRecord.id == identity.run_id,
            )
            for identity in identities
        ]
        async with get_session_factory()() as session:
            rows = (
                await session.execute(
                    sa.select(
                        RunRecord.id,
                        RunRecord.tenant_id,
                        RunRecord.status,
                        RunRecord.is_deleted,
                        RunRecord.cancel_requested,
                        RunRecord.lease_owner,
                        RunRecord.execution_epoch,
                        RunRecord.lease_until,
                        RunRecord.deadline_at,
                        sa.func.statement_timestamp(),
                    ).where(sa.or_(*conditions))
                )
            ).all()
        by_key = {(row[1], row[0]): tuple(row) for row in rows}
        moment = tuple(rows[0])[9] if rows else None
        verdicts = []
        for item in batch:
            row = by_key.get((item.identity.tenant_id, item.identity.run_id))
            if row is not None and row[3]:
                row = None
            if row is None:
                verdicts.append(True)
                continue
            assert moment is not None
            verdicts.append(_cancel_verdict(item.identity, row, moment))
        return verdicts


_CANCEL_COORDINATOR: CancelProbeCoordinator | None = None


def cancel_probe_coordinator() -> CancelProbeCoordinator:
    global _CANCEL_COORDINATOR
    if _CANCEL_COORDINATOR is None:
        _CANCEL_COORDINATOR = CancelProbeCoordinator()
    return _CANCEL_COORDINATOR


#: FEAT-19：取消 hint / 续租进程级批处理节拍与有界分块（不新增平台配置）。
RUN_TICK_INTERVAL_SEC = 0.25
RUN_RENEW_BATCH_SIZE = 64
RUN_RENEW_TICK_BUDGET_SEC = 1.0
RUN_CANCEL_HINT_TIMEOUT_SEC = 0.2
RUN_CANCEL_CONFIRM_TIMEOUT_SEC = 0.5
RUN_RENEW_QUERY_TIMEOUT_SEC = 1.0
RUN_RENEW_FALLBACK_CONCURRENCY = 8
RUN_RENEW_FALLBACK_RESERVE_SEC = 0.25
CANCEL_PROBE_QUERY_TIMEOUT_SEC = 0.5


@dataclass(slots=True)
class _RunBatchEntry:
    run_id: uuid.UUID
    tenant_id: str
    identity: ExecutionIdentity
    hint_store: CancelHintStore
    lease_sec: int
    hint: bool = False
    cancelled: bool = False
    last_hint_at: float = 0.0


type _RenewRequest = Renewal[ExecutionIdentity, bool]


@dataclass(frozen=True, slots=True)
class BatchRunRenewRequest:
    tenant_id: str
    run_id: uuid.UUID
    owner: str
    epoch: int
    lease_sec: float


_RENEW_RUNS_BATCH_SQL = sa.text(
    """
    WITH requested AS (
        SELECT item ->> 'tenant_id' AS tenant_id,
               (item ->> 'run_id')::uuid AS run_id,
               item ->> 'owner' AS owner,
               (item ->> 'epoch')::integer AS epoch,
               (item ->> 'lease_sec')::double precision AS lease_sec
        FROM jsonb_array_elements(CAST(:payload AS jsonb)) AS item
    ), locked AS MATERIALIZED (
        SELECT r.id, r.tenant_id, r.lease_owner, r.execution_epoch, r.lease_until,
               r.deadline_at, req.owner AS expected_owner, req.epoch AS expected_epoch,
               req.lease_sec
        FROM requested req
        JOIN runtime.run_record r
          ON r.tenant_id = req.tenant_id AND r.id = req.run_id
        WHERE r.is_deleted = false
          AND r.status = 'RUNNING'
          AND r.lease_owner = req.owner
          AND r.execution_epoch = req.epoch
        ORDER BY r.tenant_id, r.id
        FOR UPDATE OF r
    ), renewed AS (
        UPDATE runtime.run_record r
        SET lease_until = clock_timestamp() + make_interval(secs => l.lease_sec),
            heartbeat_at = clock_timestamp(),
            update_time = clock_timestamp()
        FROM locked l
        WHERE r.id = l.id AND r.tenant_id = l.tenant_id
          AND l.lease_until > clock_timestamp()
          AND (l.deadline_at IS NULL OR l.deadline_at > clock_timestamp())
        RETURNING r.id, r.tenant_id
    )
    SELECT l.tenant_id AS tenant_id, l.id AS run_id,
           l.expected_owner AS owner, l.expected_epoch AS epoch,
           (rn.id IS NOT NULL) AS renewed
    FROM locked l
    LEFT JOIN renewed rn ON rn.id = l.id AND rn.tenant_id = l.tenant_id
    ORDER BY l.tenant_id, l.id
    """
)


async def renew_runs_batch(
    requests: Sequence[BatchRunRenewRequest],
) -> dict[tuple[str, uuid.UUID, str, int], bool]:
    """Renew active Runs in bounded batches with deterministic row lock order (PG clock)."""
    if not requests:
        return {}
    payload = json.dumps(
        [
            {
                "tenant_id": request.tenant_id,
                "run_id": str(request.run_id),
                "owner": request.owner,
                "epoch": request.epoch,
                "lease_sec": request.lease_sec,
            }
            for request in requests
        ]
    )
    factory = get_session_factory()
    async with factory() as session, session.begin():
        rows = (await session.execute(_RENEW_RUNS_BATCH_SQL, {"payload": payload})).all()
    results: dict[tuple[str, uuid.UUID, str, int], bool] = {
        (request.tenant_id, request.run_id, request.owner, request.epoch): False
        for request in requests
    }
    for row in rows:
        key = (row.tenant_id, row.run_id, row.owner, int(row.epoch))
        if key in results:
            results[key] = bool(row.renewed)
    return results


class RunTickCoordinator:
    """Runtime process-local batch control: Redis hint MGET + chunked PG lease renewal."""

    def __init__(self) -> None:
        self._pending_renewals: list[_RenewRequest] = []
        self._batcher: TickBatcher[_RunBatchEntry] = TickBatcher(
            interval_sec=RUN_TICK_INTERVAL_SEC,
            tick=self._on_tick,
            name="runtime-run-control",
        )
        self.redis_operations = 0
        self.pg_operations = 0
        self._closed = False

    def register(
        self,
        run: RunRecord,
        *,
        hint_store: CancelHintStore,
        lease_sec: int,
    ) -> None:
        if run.lease_owner is None:
            return
        entry = _RunBatchEntry(
            run_id=run.id,
            tenant_id=run.tenant_id,
            identity=ExecutionIdentity.of(run),
            hint_store=hint_store,
            lease_sec=lease_sec,
        )
        self._batcher.register(run.id, entry)

    def unregister(self, run_id: uuid.UUID) -> None:
        self._batcher.unregister(run_id)

    async def hinted_or_cancelled(self, run_id: uuid.UUID) -> bool:
        entry = self._batcher.get(run_id)
        return entry is not None and (entry.value.hint or entry.value.cancelled)

    async def confirm_cancel(self, run_id: uuid.UUID, identity: ExecutionIdentity) -> bool:
        registered = self._batcher.get(run_id)
        entry = registered.value if registered is not None else None
        if entry is not None and entry.identity == identity and entry.cancelled:
            return True
        verdict = await cancel_probe_coordinator().check(identity)
        if verdict and entry is not None and entry.identity == identity:
            entry.cancelled = True
        return verdict

    async def renew(
        self,
        identity: ExecutionIdentity,
        *,
        lease_sec: int,
        deadline: float | None = None,
    ) -> bool:
        if self._closed:
            raise RuntimeError("run tick coordinator is closed")
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        async with asyncio.timeout_at(deadline):
            if deadline is not None and deadline <= asyncio.get_running_loop().time():
                raise TimeoutError("renewal deadline expired")
            self._pending_renewals.append(
                Renewal(
                    identity=identity,
                    lease_sec=lease_sec,
                    future=future,
                    deadline=deadline,
                )
            )
            self._batcher.wake()
            return await future

    async def _on_tick(self, entries: tuple[TickEntry[_RunBatchEntry], ...]) -> None:
        now = time.monotonic()
        due = [
            entry.value for entry in entries
            if self._batcher.get(entry.key) is entry
            and (
                entry.value.last_hint_at == 0.0
                or now - entry.value.last_hint_at >= self._batcher.interval_sec
            )
        ]
        if due:
            await self._tick_hints(due, now)
        await self._tick_renewals()

    async def _tick_hints(self, active: list[_RunBatchEntry], started_at: float) -> None:
        for item in active:
            item.last_hint_at = started_at
        hits, redis_ops, failed = await probe_cancel_hints(
            ((item.hint_store, item.run_id) for item in active
             if not isinstance(item.hint_store, NullCancelHintStore)),
            lambda store, ids: store.is_set_many(ids),
            timeout=RUN_CANCEL_HINT_TIMEOUT_SEC,
            failure_log="run_cancel_hint_batch_failed",
        )
        for item in active:
            item.hint = item.run_id in hits
        hit_entries = [entry for entry in active if entry.hint and not entry.cancelled]
        pg_ops = int(bool(hit_entries))
        if hit_entries and not await self._confirm_hints(hit_entries):
            failed = True
        if redis_ops:
            self.redis_operations += redis_ops
            record_counter(RUN_BATCH_OPS_METRIC, redis_ops, {"mode": "cancel_hint", "kind": "redis"})
        if pg_ops:
            self.pg_operations += pg_ops
            record_counter(RUN_BATCH_OPS_METRIC, pg_ops, {"mode": "cancel_hint", "kind": "pg"})
        record_counter(RUN_BATCH_ENTRIES_METRIC, len(active), {"mode": "cancel_hint"})
        record_counter(
            RUN_BATCH_TICK_METRIC,
            1,
            {"mode": "cancel_hint", "status": "failed" if failed else "ok"},
        )

    @staticmethod
    async def _confirm_hints(hit_entries: list[_RunBatchEntry]) -> bool:
        try:
            verdicts = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        cancel_probe_coordinator().check(entry.identity)
                        for entry in hit_entries
                    ),
                    return_exceptions=True,
                ),
                timeout=RUN_CANCEL_CONFIRM_TIMEOUT_SEC,
            )
        except Exception as exc:  # noqa: BLE001 - bounded degradation to next tick
            logger.warning(
                "run_cancel_confirm_failed",
                extra={"error_type": type(exc).__name__},
            )
            return False
        failed = False
        for entry, verdict in zip(hit_entries, verdicts, strict=True):
            if isinstance(verdict, BaseException):
                failed = True
                logger.warning(
                    "run_cancel_confirm_failed",
                    extra={"error_type": type(verdict).__name__},
                )
            elif verdict:
                entry.cancelled = True
        return not failed

    async def _tick_renewals(self) -> None:
        if self._pending_renewals:
            await drain_renewals(
                self._pending_renewals, RUN_RENEW_BATCH_SIZE, RUN_RENEW_TICK_BUDGET_SEC,
                self._renew_chunk, self._batcher.wake,
            )

    async def _renew_chunk(self, chunk: list[_RenewRequest]) -> None:
        async def batch(items: list[_RenewRequest]) -> dict[tuple[str, uuid.UUID, str, int], bool]:
            return await renew_runs_batch([
                BatchRunRenewRequest(
                    tenant_id=r.identity.tenant_id, run_id=r.identity.run_id,
                    owner=r.identity.owner, epoch=r.identity.epoch, lease_sec=float(r.lease_sec),
                ) for r in items
            ])

        policy = RenewalBatch(
            key=lambda r: (r.identity.tenant_id, r.identity.run_id, r.identity.owner, r.identity.epoch),
            batch=batch,
            single=lambda r: renew_execution(get_session_factory(), r.identity, lease_sec=r.lease_sec),
            missing=False,
            budget=RUN_RENEW_TICK_BUDGET_SEC,
            query_timeout=RUN_RENEW_QUERY_TIMEOUT_SEC,
            reserve=RUN_RENEW_FALLBACK_RESERVE_SEC,
            concurrency=RUN_RENEW_FALLBACK_CONCURRENCY,
        )
        operations, count, ok = await policy.run(chunk, self._pending_renewals)
        self.pg_operations += operations
        record_counter(RUN_BATCH_OPS_METRIC, operations, {"mode": "renew", "kind": "pg"})
        record_counter(RUN_BATCH_ENTRIES_METRIC, count, {"mode": "renew"})
        record_counter(
            RUN_BATCH_TICK_METRIC, 1, {"mode": "renew", "status": "ok" if ok else "failed"},
        )

    async def aclose(self) -> None:
        self._closed = True
        for request in self._pending_renewals:
            if not request.future.done():
                request.future.cancel()
        self._pending_renewals.clear()
        await self._batcher.aclose()


_RUN_TICK_COORDINATORS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, RunTickCoordinator] = (
    weakref.WeakKeyDictionary()
)


def run_tick_coordinator() -> RunTickCoordinator:
    loop = asyncio.get_running_loop()
    coordinator = _RUN_TICK_COORDINATORS.get(loop)
    if coordinator is None:
        coordinator = RunTickCoordinator()
        _RUN_TICK_COORDINATORS[loop] = coordinator
    return coordinator


async def rebuild_run_tick_coordinator() -> None:
    """Test helper: close the current loop's coordinator so no background task leaks."""
    loop = asyncio.get_running_loop()
    coordinator = _RUN_TICK_COORDINATORS.pop(loop, None)
    if coordinator is not None:
        await coordinator.aclose()


_RUN_OUTPUT_ATTACHMENTS_SQL = sa.text(
    """
    WITH latest AS (
        SELECT DISTINCT ON (a.logical_file_id)
            a.id, a.version, a.storage_key, a.media_type, a.size, a.checksum, a.metadata_json,
            a.logical_file_id
        FROM runtime.artifact a
        WHERE a.tenant_id = :tenant_id
          AND a.run_id = :run_id
          AND a.artifact_type = :artifact_type
          AND a.is_deleted = false
        ORDER BY a.logical_file_id, a.version DESC
    )
    SELECT l.id, l.version, l.storage_key, l.media_type, l.size, l.checksum, l.metadata_json
    FROM latest l
    WHERE NOT EXISTS (
        SELECT 1
        FROM runtime.canonical_event e
        WHERE e.tenant_id = :tenant_id
          AND e.run_id = :run_id
          AND e.event_type = 'ARTIFACT_CREATED'
          AND e.artifact_id = l.id
          AND e.is_deleted = false
    )
    AND NOT EXISTS (
        SELECT 1
        FROM runtime.message_delivery d
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE
                WHEN jsonb_typeof(d.payload_json -> 'attachments') = 'array'
                THEN d.payload_json -> 'attachments'
                ELSE '[]'::jsonb
            END
        ) AS att(value)
        WHERE d.tenant_id = :tenant_id
          AND d.owner_type = 'RUN'
          AND d.owner_id = :run_id
          AND d.kind = 'ARTIFACT'
          AND d.status IN ('PENDING','DELIVERING','UNKNOWN','DELIVERED','DEGRADED')
          AND d.is_deleted = false
          AND att.value ->> 'artifact_id' = l.id::text
    )
    ORDER BY l.logical_file_id
    """
)


async def _parallel_reads[A, B](
    first: Coroutine[Any, Any, A], second: Coroutine[Any, Any, B],
) -> tuple[A, B]:
    """Cancel and drain both reads on failure, preserving the caller's original exception."""
    left, right = asyncio.create_task(first), asyncio.create_task(second)
    try:
        a, b = await asyncio.gather(left, right)
        return a, b
    except BaseException:
        left.cancel()
        right.cancel()
        await asyncio.gather(left, right, return_exceptions=True)
        raise


class RunService:
    def __init__(
        self,
        session: AsyncSession,
        resolve_client: ResolveClient,
        instance_id: str,
        settings_client: PlatformSettingsClient,
        executor_factory: ExecutorFactory = default_executor_factory,
        cancel_hints: CancelHintStore | None = None,
        credentials_client: CredentialsClient | None = None,
        materials_client: AdmissionMaterialsClient | None = None,
        submissions: RunSubmissionService | None = None,
        context_builder: DbBackedContextBuilder | None = None,
        *,
        supervisor: ExecutionSupervisor,
        admission: AdmissionPolicyService | None = None,
        artifact_root: str | None = None,
        tail_hub: EventTailHub | None = None,
    ) -> None:
        self._session = session
        self._supervisor = supervisor
        self._replayed_family: tuple[ExecutionIdentity, str] | None = None
        self._resolve_client = resolve_client
        self._instance_id = instance_id
        self._executor_factory = executor_factory
        self._cancel_hints = cancel_hints or NullCancelHintStore()
        self._launch_tasks: set[asyncio.Task[None]] = set()
        self._credentials_client = credentials_client
        # 受理边界的一次取数（定义 + 设置快照 + 当前认证值）：生产注入合并端点客户端；未注入
        # 时按同一语义组合既有三个端口（同一结果，只是多两次往返——仅用于无 HTTP 的装配与测试）。
        self._materials_client: AdmissionMaterialsClient = (
            materials_client if materials_client is not None
            else ComposedAdmissionMaterialsClient(resolve_client, settings_client, credentials_client)
        )
        # 新 Run 在创建边界冻结设置。无设置源的调用方显式传 NullPlatformSettingsClient()。
        self._settings_client: PlatformSettingsClient = settings_client
        # 全局准入（TASK-029/030）：策略版本应用与 USER→TENANT 计数都在 Run 创建事务内完成，
        # 与设置源同一份快照；显式注入用于测试或替换装配。
        self._admission = admission or AdmissionPolicyService(get_session_factory, settings_client)
        self._submissions = submissions or RunSubmissionService(get_session_factory)
        self._context_builder = context_builder or DbBackedContextBuilder(session_factory=get_session_factory)
        self._settings = process_settings()
        # 共享事件追尾（ADR-02）：同进程按会话共享上游读取、提交后唤醒、超时按 PG 有界补查。
        # 写入方与追尾方必须是**同一份**唤醒状态；显式注入用于测试或替换装配。会话工厂按
        # 本模块的 `get_session_factory` 绑定（与其它共享服务同源，测试可替换）。
        self._tail_hub = tail_hub or get_event_tail_hub(get_session_factory)
        # 共享 artifact store 根：Run 独立不可变制品（暂存上传受理）与内联图片读取共用；
        # 显式注入用于测试隔离，生产装配回落 `process_settings().artifact_root`。
        fallback_root = Path(self._settings.artifact_root)
        self._artifact_root = Path(artifact_root) if artifact_root is not None else fallback_root

    def detach(self, instance: object) -> None:
        """把已加载的 ORM 行移出 Session，避免 `release_session()` 的 close 让它过期。

        幂等：行可能来自别的 Session（续跑/重放路径），不在本 Session 里就什么也不做 ——
        `expunge` 对未登记实例会抛 `InvalidRequestError`。
        """
        if instance in self._session:
            self._session.expunge(instance)

    async def release_session(self) -> None:
        """SSE 路由返回 StreamingResponse 前释放请求级 Session。

        流内追尾用 `EventTailHub`/独立短事务，不依赖这条连接；提前关闭让 1000 条长流
        不再各占一条 PG 连接（idle-in-tx 的来源）。`get_session` 的收尾只在仍有事务时 commit。
        需要在关闭后继续读的行必须先 `detach`：`close()` 会让留在 Session 里的 ORM 行过期，
        之后读属性会抛 `DetachedInstanceError`。
        """
        if self._session.in_transaction():
            await self._session.rollback()
        await self._session.close()

    @db_stage_scope("admission")
    async def start(
        self,
        request: RunRequest,
        tenant_id: str,
        idempotency_key: str | None = None,
    ) -> RunStart:
        """受理入口：幂等重放优先；新提交在建 Run 的事务内完成全局准入与计数占位。

        读到更低设置版本（`AdmissionPolicyStaleError`）时退出事务后**重取一次**有效配置，
        绝不按旧阈值放行；重取仍低即显式失败（§3.7）。
        """
        key = idempotency_key or request.message.id
        fingerprint = _creation_fingerprint(request, tenant_id)
        gate_started = time.monotonic()
        try:
            async with process_admission_gate():
                gate_ms = int((time.monotonic() - gate_started) * 1000)
                record_latency(RUN_ADMISSION_STAGE_SECONDS, gate_ms / 1000.0, {"stage": "gate"})
                for attempt in range(self._admission.stale_refresh_attempts + 1):
                    attempt_started = time.monotonic()
                    try:
                        started = await self._admit(request, tenant_id, key, fingerprint)
                        elapsed = time.monotonic() - attempt_started
                        if elapsed > 1.0:
                            logger.warning(
                                "admission_slow",
                                extra={
                                    "tenant_id": tenant_id,
                                    "attempt": attempt,
                                    "gate_ms": gate_ms,
                                    "elapsed_ms": int(elapsed * 1000),
                                },
                            )
                        return started
                    except AdmissionPolicyStaleError:
                        # 先退出事务（连同未提交的 Run/会话）再重取，事务内不联网。
                        await self._session.rollback()
                        logger.warning(
                            "admission_policy_stale_on_create",
                            extra={"tenant_id": tenant_id, "attempt": attempt},
                        )
                        continue
        except AdmissionQueueFull as exc:
            record_outcome(RUN_ADMISSION_METRIC, "QUEUE_FULL")
            logger.warning(
                "admission_queue_full",
                extra={
                    "tenant_id": tenant_id,
                    "limit": process_admission_gate().stats.limit,
                },
            )
            raise AppError(ErrorCode.RUN_CAPACITY_EXCEEDED) from exc
        raise AppError(ErrorCode.PLATFORM_SETTINGS_UNAVAILABLE)

    async def record_rejected_admission(
        self, request: RunRequest, tenant_id: str, idempotency_key: str | None,
        error: AppError, response_status: int,
    ) -> RunStart | None:
        # The connector will retry with this same key if it cannot queue the receipt.
        try:
            await self._session.rollback()
            replay = await self._submissions.record_rejection_in(
                self._session,
                tenant_id=tenant_id,
                key=idempotency_key or request.message.id,
                actor_user_id=request.platform_user_id,
                conversation_id=request.conversation_id,
                fingerprint=_creation_fingerprint(request, tenant_id),
                error=error,
                response_status=response_status,
            )
            await self._session.commit()
        except SQLAlchemyError as exc:
            # 业务结论已经确定：结论落库失败不能把它变成 500，也不能吃掉连接器的重试预算。
            await self._session.rollback()
            record_outcome(RUN_ADMISSION_METRIC, "REJECTION_PERSIST_FAILED")
            logger.warning(
                "admission_rejection_persist_failed",
                extra={
                    "tenant_id": tenant_id,
                    "code": error.code,
                    "error_type": type(exc).__name__,
                },
            )
            return None
        if replay is None:
            return None
        self._assert_replay_owner(replay, request.platform_user_id, request.conversation_id)
        return await self._replay_start(replay)

    async def replay_admission(
        self, request: RunRequest, tenant_id: str, idempotency_key: str | None,
    ) -> RunStart | None:
        """核对丢失的受理响应。缺证时不触发新建、续跑或裁决。"""
        return await self._find_submission(
            request, tenant_id, idempotency_key or request.message.id,
            _creation_fingerprint(request, tenant_id),
        )

    async def _find_submission(
        self, request: RunRequest, tenant_id: str, key: str, fingerprint: str,
    ) -> RunStart | None:
        replay = await self._submissions.find_replay_in(
            self._session,
            tenant_id=tenant_id,
            idempotency_key=key,
            endpoint=ENDPOINT_CREATE_RUN,
            fingerprint=fingerprint,
        )
        if replay is not None:
            self._assert_replay_owner(replay, request.platform_user_id, request.conversation_id)
            return await self._replay_start(replay)
        return None

    async def _precheck_active(self, request: RunRequest, tenant_id: str) -> _AdmissionPrecheck:
        """只允许预检时同一执行中的同一问题消费本条消息。"""
        if request.conversation_id is not None:
            _, active = await self._resolve_conversation(request, tenant_id)
        else:
            active = await precheck_pointer_active_run(self._session, scope_of(request, tenant_id))
        if active is None or active.status != RunStatus.WAITING_INPUT:
            return _AdmissionPrecheck(active.id if active else None)
        now = await database_now(self._session)
        waiting = _effective_waiting(await self._run_interrupts(active), now)
        return _AdmissionPrecheck(
            active.id, waiting=True, has_question=bool(waiting),
            interrupt_id=waiting[0].id if len(waiting) == 1 else None,
        )

    async def _admit(self, request: RunRequest, tenant_id: str, key: str, fingerprint: str) -> RunStart:
        """重放预检、事务外获取材料，再以原提交身份核对活跃执行。"""
        timing = _AdmissionTiming(time.monotonic())
        started = await self._find_submission(request, tenant_id, key, fingerprint)
        if started is not None:
            return started
        original = await self._precheck_active(request, tenant_id)
        await self._session.rollback()
        timing.precheck = time.monotonic() - timing.started
        materials_started = time.monotonic()
        materials = None if original.run_id else await self._admission_materials(request, tenant_id)
        timing.materials = time.monotonic() - materials_started
        claim_started = time.monotonic()
        replay = await self._submissions.claim_in(
            self._session, tenant_id=tenant_id, idempotency_key=key,
            endpoint=ENDPOINT_CREATE_RUN, fingerprint=fingerprint,
        )
        timing.claim_ms = int((time.monotonic() - claim_started) * 1000)
        if replay is not None:
            self._assert_replay_owner(replay, request.platform_user_id, request.conversation_id)
            return await self._replay_start(replay)
        return await self._admit_current(request, tenant_id, key, fingerprint, original, materials, timing)

    async def _admit_current(
        self, request: RunRequest, tenant_id: str, key: str, fingerprint: str,
        original: _AdmissionPrecheck, materials: _AdmissionMaterials | None, timing: _AdmissionTiming,
    ) -> RunStart:
        admission = _AdmissionRequest(request, key, fingerprint)
        waited = False
        while True:
            resolve_started = time.monotonic()
            conversation, active = await self._resolve_conversation(request, tenant_id)
            timing.resolve_ms = int((time.monotonic() - resolve_started) * 1000)
            if active is None and materials is None:
                # 原执行刚结束。释放指针和连接后再取 Console 材料，随后重读会话。
                await self._session.rollback()
                materials_started = time.monotonic()
                materials = await self._admission_materials(request, tenant_id)
                timing.materials += time.monotonic() - materials_started
                continue
            if active is not None or waited:
                replay = await self._find_submission(request, tenant_id, key, fingerprint)
                if replay is not None:
                    return replay
            if active is None:
                assert materials is not None
                result = await self._create_run(admission, tenant_id, conversation, materials)
                timing.record(tenant_id)
                return result
            if waited or active.id != original.run_id:
                raise AppError(ErrorCode.RUN_BUSY)
            self.detach(conversation)
            wait_started = time.monotonic()
            resumed = await self._resume_active(active, admission, original)
            timing.wait += time.monotonic() - wait_started
            if resumed is not None:
                return resumed
            waited = True

    async def _admission_materials(self, request: RunRequest, tenant_id: str) -> _AdmissionMaterials:
        """受理边界取齐的全部**非 DB**材料：一次 Console 请求取回定义、设置快照与认证值。

        调用方必须已结束当前事务（`_admit` 的预检后 `rollback`）：这里只发网络请求，不持有
        任何数据库连接。这是"设置/凭据在业务操作边界取一次"的同一边界，不引入进程内缓存。
        """
        t0 = time.monotonic()
        run_id = uuid.uuid4()
        materials = await self._materials_client.fetch_admission_materials(
            tenant_id=tenant_id,
            agent_id=request.agent_id,
            actor_user_id=request.platform_user_id,
            execution_id=run_id,
            channel=request.channel.type,
            trace_id=current_trace_id() or "",
        )
        t1 = time.monotonic()
        resolved = materials.definition
        compaction = resolve_compaction_settings(
            resolved.agent.runtime_config,
            platform_overrides=materials.settings.settings.get("compaction"),
            model_context_window_min_tokens=self._settings.model_context_window_min_tokens,
        )
        summary_model = await self._resolve_summary_model(
            tenant_id, compaction, run_id=run_id, actor_user_id=request.platform_user_id
        )
        if summary_model is not None:
            summary_model = await self._summary_model_with_credentials(
                run_id, tenant_id, request.platform_user_id, summary_model
            )
        t2 = time.monotonic()
        if t2 - t0 > 1.0:
            logger.warning(
                "admission_materials_slow",
                extra={
                    "tenant_id": tenant_id,
                    "fetch_ms": int((t1 - t0) * 1000),
                    "summary_ms": int((t2 - t1) * 1000),
                },
            )
        return _AdmissionMaterials(
            run_id=run_id,
            resolved=resolved,
            settings=materials.settings,
            compaction=compaction,
            model=materials.model,
            summary_model=summary_model,
            mcp_secrets=dict(materials.mcp_secrets),
        )

    async def _resume_active(
        self, active: RunRecord, admission: _AdmissionRequest, original: _AdmissionPrecheck,
    ) -> RunStart | None:
        """只有预检时同一 Run 的同一题可消费这条消息。旧 Run 结束时按新消息受理。"""
        run_id, tenant_id = active.id, active.tenant_id
        if active.status == RunStatus.WAITING_INPUT:
            if not original.waiting:
                raise AppError(ErrorCode.RUN_BUSY)
            now = await database_now(self._session)
            effective = _effective_waiting(await self._run_interrupts(active), now)
            if not original.has_question:
                if effective:
                    raise AppError(ErrorCode.RUN_BUSY)
                if active.deadline_at is not None and active.deadline_at <= now:
                    # 卡片和 Run 都已到期，先收尾，以免旧唯一约束挡住新消息。
                    self.detach(active)
                    await self._session.rollback()
                    if await expire_run(get_session_factory(), tenant_id=tenant_id, run_id=run_id):
                        return None
                    remaining = await self._read_run_status(run_id, tenant_id)
                    if remaining is None or remaining in TERMINAL_RUN_STATUSES:
                        return None
                    raise AppError(ErrorCode.RUN_BUSY)
            elif admission.request.message.upload_ids and effective:
                # 答题不承载暂存上传；已失效卡片恢复的普通消息才允许附件。
                raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        else:
            # 终态等待期间不占连接或行锁。
            self.detach(active)
            await self._session.rollback()
            status = await self._await_run_boundary(
                run_id, tenant_id, conversation_id=active.conversation_id
            )
            if status is None or status in TERMINAL_RUN_STATUSES:
                return None
            if status != RunStatus.WAITING_INPUT or not original.waiting or not original.has_question:
                raise AppError(ErrorCode.RUN_BUSY)
            active = await self._load_run(run_id, tenant_id)
        return await self._resume_run(active, admission, original)

    async def _await_run_boundary(
        self,
        run_id: uuid.UUID,
        tenant_id: str,
        *,
        conversation_id: uuid.UUID,
    ) -> RunStatus | None:
        """有界等待终态：先读一次；仍活跃时等一次提交后唤醒，收到提示再复核。

        预算仍是配置上限；不持锁/连接、不逐请求轮询。提示丢失时最多等到预算耗尽，
        不会因为固定 sleep 把已经提交的终态拖慢。
        """
        budget_ms = max(0, int(self._settings.run_finalization_wait_ms))
        deadline = asyncio.get_running_loop().time() + budget_ms / 1000
        # 先登记再读状态：终态提交的提示即使落在首读与等待之间也不会丢。
        async with self._tail_hub.change_waiter(
            tenant_id=tenant_id, conversation_id=conversation_id
        ) as waiter:
            status = await self._read_run_status(run_id, tenant_id)
            while status == RunStatus.RUNNING:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                await waiter.wait(remaining)
                waiter.reset()
                status = await self._read_run_status(run_id, tenant_id)
            return status

    async def _read_run_status(
        self, run_id: uuid.UUID, tenant_id: str
    ) -> RunStatus | None:
        async with get_session_factory()() as session:
            raw = await session.scalar(
                sa.select(RunRecord.status).where(
                    RunRecord.id == run_id,
                    RunRecord.tenant_id == tenant_id,
                    RunRecord.is_deleted.is_(False),
                )
            )
        return None if raw is None else RunStatus(raw)

    async def tail_run_events(
        self,
        run_id: uuid.UUID,
        tenant_id: str,
        *,
        after_seq: int = 0,
    ) -> RunStart:
        """API-04：按已确认 canonical seq 重放/续跟既有 Run 的持久事件流。

        游标先分型：超前（`CURSOR_AHEAD`）与已过期（`CURSOR_EXPIRED`）显式失败，不静默夹取；
        只读持久事件，不重新执行、不分配新序号、不重新 resolve 配置；终态排空后关闭。
        """
        after = max(0, after_seq)
        async with stream_scope_gate():
            conversation_id, status = await self._tail_hub.check_run_cursor(
                tenant_id=tenant_id, run_id=run_id, after_seq=after
            )
        return RunStart(
            run_id=run_id,
            conversation_id=conversation_id,
            resumed=True,
            status=status,
            events=self._tail_events(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                run_id=run_id,
                after_seq=after,
                terminal_at_open=status in TERMINAL_RUN_STATUSES,
            ),
        )

    async def cancel_run(self, run_id: uuid.UUID, tenant_id: str) -> RunRecord:
        run = await self._load_run(run_id, tenant_id)
        return await self._cancel(run, origin="api.cancel_run")

    async def cancel_active(
        self, request: CancelActiveRequest, tenant_id: str, key: str,
    ) -> dict[str, object] | None:
        command = request.command
        if key != command.key(tenant_id):
            raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
        fingerprint = submission_fingerprint(
            endpoint=ENDPOINT_CANCEL_ACTIVE, message_id=key,
            key_payload={"tenant_id": tenant_id, **request.model_dump(mode="json", exclude={"command"})},
        )
        await self._submissions.lock_identity(
            self._session, tenant_id=tenant_id, idempotency_key=key, endpoint=ENDPOINT_CANCEL_ACTIVE,
        )
        prior = await self._submissions.find_replay_in(
            self._session, tenant_id=tenant_id, idempotency_key=key,
            endpoint=ENDPOINT_CANCEL_ACTIVE, fingerprint=fingerprint,
        )
        if prior is not None:
            return self._stop_decision(prior)
        if command.verify_only or command.received_at is None or not (
            timedelta(0) <= _utcnow() - command.received_at < timedelta(seconds=STOP_RETENTION_SEC)
        ):
            logger.warning("stop_original_decision_unavailable")
            return None
        return await self._decide_stop(request, tenant_id, key, fingerprint)

    @staticmethod
    def _stop_decision(row: RunSubmission) -> dict[str, object] | None:
        result = row.terminal_result_json
        if (
            not row.is_deleted
            and row.run_id is None
            and row.conversation_id is None
            and isinstance(result, dict)
        ):
            if row.status == SUBMISSION_REJECTED and row.response_status == 404 and result == {
                "code": str(ErrorCode.NO_ACTIVE_RUN)
            }:
                raise AppError(ErrorCode.NO_ACTIVE_RUN)
            if (
                row.status == SUBMISSION_CLOSED
                and row.response_status == 200
                and (
                    result.get("status") in (RunStatus.CANCELLED, "CANCELLING")
                    and isinstance(result.get("run_id"), str)
                )
            ):
                try:
                    target = uuid.UUID(result["run_id"])
                except ValueError:
                    logger.warning("stop_invalid_target")
                    return None
                return {"run_id": str(target), "status": result["status"]}
        logger.warning("stop_incomplete_decision")
        return None

    async def _decide_stop(
        self, request: CancelActiveRequest, tenant_id: str, key: str, fingerprint: str,
    ) -> dict[str, object] | None:
        run = await self._active_run_for(
            request.agent_id, request.platform_user_id, tenant_id, request.source
        )
        cooperative = None
        if run is not None:
            run, cooperative = await self._cancel_in(
                run, origin=f"api.cancel_active:{request.source.entry_id}"
            )
        applied = run is not None and cooperative is not None
        row = RunSubmission(
            id=stop_submission_id(key),
            tenant_id=tenant_id,
            actor_user_id=request.platform_user_id,
            endpoint=ENDPOINT_CANCEL_ACTIVE,
            idempotency_key=key,
            request_fingerprint=fingerprint,
            status=SUBMISSION_CLOSED if applied else SUBMISSION_REJECTED,
            response_status=200 if applied else 404,
            terminal_result_json=(
                run_cancel_view(run)
                if run is not None and applied
                else {"code": str(ErrorCode.NO_ACTIVE_RUN)}
            ),
        )
        self._session.add(row)
        await self._session.commit()
        if run is not None and cooperative is not None:
            await self._notify_cancel(run, cooperative)
        return self._stop_decision(row)

    async def _active_run_for(
        self,
        agent_id: uuid.UUID,
        platform_user_id: uuid.UUID,
        tenant_id: str,
        source: CancelSource,
    ) -> RunRecord | None:
        """来源 → 活跃 Run：核属到具体会话再取该会话的活跃 Run（只读定位，不建会话）。"""
        scope = ConversationScope(
            tenant_id=tenant_id,
            user_id=platform_user_id,
            agent_id=agent_id,
            entry_id=source.entry_id,
            external_thread_id=source.external_thread_id,
        )
        conversation = await resolve_source_conversation(
            self._session, scope, conversation_id=source.conversation_id
        )
        if conversation is None:
            return None
        return await self._active_run(conversation.id)

    async def get_run(
        self,
        run_id: uuid.UUID,
        tenant_id: str,
    ) -> tuple[RunRecord, RuntimeSnapshot | None, RunWaitSummary]:
        # 读路径用独立短 Session：调用方（状态/回执）不需要与后续网络调用共享连接。
        async with get_session_factory()() as session:
            return await self._get_run_in(session, run_id, tenant_id)

    async def _get_run_in(
        self,
        session: AsyncSession,
        run_id: uuid.UUID,
        tenant_id: str,
    ) -> tuple[RunRecord, RuntimeSnapshot | None, RunWaitSummary]:
        run_row = (
            await session.execute(
                sa.select(
                    RunRecord.id,
                    RunRecord.tenant_id,
                    RunRecord.conversation_id,
                    RunRecord.user_id,
                    RunRecord.agent_id,
                    RunRecord.snapshot_id,
                    RunRecord.status,
                    RunRecord.cancel_requested,
                    RunRecord.trace_id,
                    RunRecord.error_code,
                    RunRecord.error_message,
                    RunRecord.start_time,
                    RunRecord.end_time,
                    RunRecord.deadline_at,
                    RunRecord.queue_stage,
                    RunRecord.queue_reason,
                    RunRecord.queued_at,
                    RunRecord.queue_deadline_at,
                ).where(
                    RunRecord.id == run_id,
                    RunRecord.tenant_id == tenant_id,
                    RunRecord.is_deleted.is_(False),
                )
            )
        ).mappings().first()
        if run_row is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        run = RunRecord(**dict(run_row))
        snapshot = None
        if run.snapshot_id is not None:
            try:
                row = await RuntimeSnapshotStore(session).load_columns(
                    run.snapshot_id,
                    run.tenant_id,
                    (
                        "id",
                        "schema_version",
                        "agent_revision",
                        "model_revision",
                        "prompt_template_version",
                        "content_hash",
                        "mcp_catalog_json",
                    ),
                )
            except RuntimeSnapshotUnavailable as exc:
                raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc
            if row is None:
                raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
            snapshot = snapshot_from_columns(row, tenant_id=run.tenant_id)
        return run, snapshot, await self._wait_summary(run, session=session)

    async def get_run_scope(self, run_id: uuid.UUID, tenant_id: str, *, user_id: uuid.UUID) -> dict[str, Any]:
        """API-07 打开流的一步归属解析：Run 归属 + 该 Run 的会话入口/Agent，**一次 JOIN（≤2 SQL）**。

        只取核属所需的列（不读 snapshot / 不聚合等待摘要）：会话由已核属的 Run 行确定，
        调用方不能拿任意 `conversation_id` 去做入口解析（design §3.5.1 NFR-PERF-09）。
        """
        async with get_session_factory()() as session:
            row = (
                await session.execute(
                    sa.select(
                        RunRecord.id.label("run_id"),
                        RunRecord.conversation_id.label("conversation_id"),
                        RunRecord.user_id.label("user_id"),
                        Conversation.channel_account_id.label("entry_id"),
                        Conversation.agent_id.label("agent_id"),
                    )
                    .join(Conversation, Conversation.id == RunRecord.conversation_id)
                    .where(
                        RunRecord.id == run_id,
                        RunRecord.tenant_id == tenant_id,
                        RunRecord.is_deleted.is_(False),
                        Conversation.tenant_id == tenant_id,
                        Conversation.is_deleted.is_(False),
                    )
                )
            ).one_or_none()
        if row is None or row.user_id != user_id or row.entry_id is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return {
            "run": {
                "run_id": str(row.run_id),
                "conversation_id": str(row.conversation_id),
                "user_id": str(row.user_id),
            },
            "conversation": {
                "conversation_id": str(row.conversation_id),
                "entry_id": str(row.entry_id),
                "agent_id": str(row.agent_id),
            },
        }

    async def _wait_summary(self, run: RunRecord, *, session: AsyncSession | None = None) -> RunWaitSummary:
        """API-05：等待起点/原因与异步操作计数；只读，一次聚合 + 一次检查点读取。"""
        active = session or self._session
        # pending_join_count 只算 JOIN；pending_submission_count 含 DETACH（提交受理前都属于待提交）。
        join_count, submission_count = (
            await active.execute(
                sa.select(
                    sa.func.count().filter(
                        ToolOperation.completion_mode == CompletionMode.JOIN,
                        ToolOperation.status.not_in(OP_TERMINAL),
                    ),
                    sa.func.count().filter(
                        ToolOperation.status == OperationStatus.SUBMIT_PENDING,
                    ),
                ).where(
                    ToolOperation.tenant_id == run.tenant_id,
                    ToolOperation.run_id == run.id,
                    ToolOperation.is_deleted == sa.false(),
                )
            )
        ).one()
        continuation_row = (
            await active.execute(
                sa.select(RunContinuation.ready, RunContinuation.wait_generation).where(
                    RunContinuation.tenant_id == run.tenant_id,
                    RunContinuation.run_id == run.id,
                    RunContinuation.is_deleted == sa.false(),
                )
            )
        ).first()
        resume_ready = bool(continuation_row[0]) if continuation_row is not None else False
        wait_generation = int(continuation_row[1]) if continuation_row is not None else 0
        return RunWaitSummary(
            waiting_since=await self._waiting_since(run, session=active),
            waiting_reason=tool_waiting_reason(
                run.status,
                resume_ready=resume_ready,
                pending_submission_count=int(submission_count),
                pending_join_count=int(join_count),
            ),
            pending_join_count=int(join_count),
            pending_submission_count=int(submission_count),
            continuation_count=wait_generation,
        )

    async def _waiting_since(self, run: RunRecord, *, session: AsyncSession | None = None) -> datetime | None:
        """等待起点：WAITING_TOOL 取最近一次 `RUN_WAITING_TOOL` 事件，WAITING_INPUT 取等待中断。"""
        active = session or self._session
        if run.status == RunStatus.WAITING_TOOL:
            return cast(
                datetime | None,
                await active.scalar(
                    sa.select(sa.func.max(CanonicalEvent.create_time)).where(
                        CanonicalEvent.tenant_id == run.tenant_id,
                        CanonicalEvent.run_id == run.id,
                        CanonicalEvent.event_type == "RUN_WAITING_TOOL",
                        CanonicalEvent.is_deleted.is_(False),
                    )
                ),
            )
        if run.status == RunStatus.WAITING_INPUT:
            return cast(
                datetime | None,
                await active.scalar(
                    sa.select(sa.func.max(RunInterrupt.create_time)).where(
                        RunInterrupt.tenant_id == run.tenant_id,
                        RunInterrupt.run_id == run.id,
                        RunInterrupt.status == "WAITING",
                        RunInterrupt.is_deleted.is_(False),
                    )
                ),
            )
        return None

    async def create_conversation(
        self,
        agent_id: uuid.UUID,
        platform_user_id: uuid.UUID,
        tenant_id: str,
        idempotency_key: str | None = None,
        *,
        channel: ChannelContext,
        client_ref: str | None = None,
    ) -> Conversation:
        """建会话也走准入闸门：瞬时突发下先有界排队/拒绝，不让 Console/DB 超时冒成 500。"""
        try:
            async with process_admission_gate():
                return await self._create_conversation(
                    agent_id,
                    platform_user_id,
                    tenant_id,
                    idempotency_key,
                    channel=channel,
                    client_ref=client_ref,
                )
        except AdmissionQueueFull as exc:
            record_outcome(RUN_ADMISSION_METRIC, "QUEUE_FULL")
            raise AppError(ErrorCode.RUN_CAPACITY_EXCEEDED) from exc

    async def _create_conversation(
        self,
        agent_id: uuid.UUID,
        platform_user_id: uuid.UUID,
        tenant_id: str,
        idempotency_key: str | None = None,
        *,
        channel: ChannelContext,
        client_ref: str | None = None,
    ) -> Conversation:
        """创建会话只切换入口指针，不取消旧 Run。竞争落败须回滚会话与指针。"""
        scope = ConversationScope(
            tenant_id=tenant_id, user_id=platform_user_id, agent_id=agent_id,
            entry_id=channel.entry_id, external_thread_id=channel.external_thread_id,
        )
        # 只有携带 client_ref 才传关键字：既有调用/测试桩的 `(self, scope)` 形状保持不变。
        open_kwargs = {} if client_ref is None else {"client_ref": client_ref}
        if not idempotency_key:
            conversation = await self._open_entry_conversation(scope, **open_kwargs)
            try:
                await self._session.commit()
            except IntegrityError as exc:
                await self._session.rollback()
                # 并发同 client_ref 落败：部分唯一索引保证只有一方成功。
                if client_ref is not None:
                    raise AppError(ErrorCode.COMMON_CONFLICT) from exc
                raise
            return conversation

        fingerprint = submission_fingerprint(
            endpoint=ENDPOINT_CREATE_CONVERSATION,
            key_payload={
                "tenant_id": tenant_id,
                "agent_id": str(agent_id),
                "platform_user_id": str(platform_user_id),
                "entry_id": str(channel.entry_id),
                "external_thread_id": channel.external_thread_id,
                # 只有携带时才进指纹：既有创建请求的指纹保持不变（重放不因升级失效）。
                **({"client_ref": client_ref} if client_ref is not None else {}),
            },
        )
        replay = await self._find_conversation_replay(scope, idempotency_key, fingerprint)
        if replay is not None:
            return replay
        conversation = await self._open_entry_conversation(scope, **open_kwargs)
        try:
            await self._submissions.record_in(
                self._session, tenant_id=tenant_id, idempotency_key=idempotency_key,
                endpoint=ENDPOINT_CREATE_CONVERSATION, actor_user_id=platform_user_id,
                run_id=None, conversation_id=conversation.id, request_fingerprint=fingerprint,
            )
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            if not is_unique_violation(exc, UNIQUE_RUN_SUBMISSION_INDEX):
                raise
            replay = await self._find_conversation_replay(scope, idempotency_key, fingerprint)
            if replay is None:
                raise AppError(ErrorCode.COMMON_CONFLICT) from exc
            return replay
        return conversation

    async def _open_entry_conversation(
        self, scope: ConversationScope, *, client_ref: str | None = None
    ) -> Conversation:
        """结束预检事务，并行读取设置与授权定义，随后按入口、指针、会话的顺序加锁。"""
        await self._session.rollback()
        trace_id = current_trace_id()
        snapshot, _ = await _parallel_reads(
            self._settings_client.fetch_snapshot(tenant_id=scope.tenant_id, trace_id=trace_id),
            self._resolve_client.resolve(
                # 建会话不经渠道，不为定义解析编造通道名。
                ResolveDefinitionRequest(agent_id=scope.agent_id, actor_user_id=scope.user_id),
                tenant_id=scope.tenant_id,
                trace_id=trace_id,
            ),
        )
        policy = conversation_policy_from_settings(snapshot.settings)
        await lock_conversation_scope(self._session, scope)
        await lock_pointer(self._session, scope)
        now = await database_now(self._session)
        missing = await enforce_conversation_limit(
            self._session, scope, policy, now=now, extra_slots=1
        )
        if missing:
            await self._session.rollback()
            raise AppError(ErrorCode.CONVERSATION_LIMIT_REACHED)
        if client_ref is not None:
            # 部分唯一索引是硬约束；这里先给出确定的业务冲突（不返回他人的会话内容）。
            await self._assert_client_ref_available(scope.tenant_id, client_ref)
        conversation = await create_entry_conversation(
            self._session, scope, last_message_at=now, client_ref=client_ref
        )
        if scope.entry_id is not None:
            await register_pointer(self._session, scope, conversation.id)
        return conversation

    async def _assert_client_ref_available(self, tenant_id: str, client_ref: str) -> None:
        """同租户活跃会话的 client_ref 必须唯一（与 `uq_conversation_tenant_client_ref` 同口径）。"""
        existing = await self._session.scalar(
            sa.select(Conversation.id)
            .where(
                Conversation.tenant_id == tenant_id,
                Conversation.client_ref == client_ref,
                Conversation.is_deleted.is_(False),
            )
            .limit(1)
        )
        if existing is not None:
            raise AppError(ErrorCode.COMMON_CONFLICT)

    async def _find_conversation_replay(
        self, scope: ConversationScope, idempotency_key: str, fingerprint: str,
    ) -> Conversation | None:
        replay = await self._submissions.find_replay_in(
            self._session, tenant_id=scope.tenant_id, idempotency_key=idempotency_key,
            endpoint=ENDPOINT_CREATE_CONVERSATION, fingerprint=fingerprint,
        )
        if replay is None:
            return None
        if replay.conversation_id is None or replay.actor_user_id != scope.user_id:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        # 创建回执固定到原入口和线程，即使同一用户在另一入口也可阅读该会话。
        conversation = await self._session.scalar(
            sa.select(Conversation).where(
                Conversation.id == replay.conversation_id,
                Conversation.tenant_id == scope.tenant_id,
                Conversation.user_id == scope.user_id,
                Conversation.agent_id == scope.agent_id,
                Conversation.channel_account_id == scope.entry_id,
                sa.func.coalesce(Conversation.external_thread_id, "") == scope.external_thread_id,
                Conversation.is_deleted.is_(False),
            )
        )
        if conversation is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return conversation

    async def reap_abandoned(self) -> int:
        return await reap_abandoned_runs(get_session_factory())

    def _assert_replay_owner(
        self,
        submission: RunSubmission,
        actor_user_id: uuid.UUID,
        conversation_id: uuid.UUID | None,
    ) -> None:
        if submission.actor_user_id != actor_user_id:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        if conversation_id is not None and submission.conversation_id != conversation_id:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)

    async def _load_run(self, run_id: uuid.UUID, tenant_id: str) -> RunRecord:
        return await self._load_run_in(self._session, run_id, tenant_id)

    async def _load_run_in(self, session: AsyncSession, run_id: uuid.UUID, tenant_id: str) -> RunRecord:
        run = await session.scalar(
            sa.select(RunRecord).where(
                RunRecord.id == run_id,
                RunRecord.tenant_id == tenant_id,
                RunRecord.is_deleted.is_(False),
            )
        )
        if run is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return run

    async def _load_snapshot(self, run: RunRecord) -> RuntimeSnapshot:
        if run.snapshot_id is None:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        try:
            row = await RuntimeSnapshotStore(self._session).load_columns(
                run.snapshot_id,
                run.tenant_id,
                (
                    "id",
                    "agent_json",
                    "model_json",
                    "skill_catalog_json",
                    "mcp_catalog_json",
                    "policy_json",
                ),
            )
        except RuntimeSnapshotUnavailable as exc:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc
        if row is None:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        return snapshot_from_columns(row, tenant_id=run.tenant_id)

    async def _resolve_conversation(
        self, request: RunRequest, tenant_id: str
    ) -> tuple[Conversation, RunRecord | None]:
        """会话解析（design §3.4 API-06 / ADR-07）：

        - 显式 `conversation_id`：核 tenant/user/agent/**entry** 同时归属，缺失即显式拒绝；
        - 无显式会话的入口：按 (tenant,user,agent,入口,外线线程) 锁内切换当前指针。
        """
        if request.conversation_id is not None:
            return await load_explicit_conversation_with_active_run(
                self._session,
                conversation_scope_of(request, tenant_id),
                request.conversation_id,
                active_statuses=ACTIVE_RUN_STATUSES,
            )
        return await resolve_pointer_conversation(self._session, scope_of(request, tenant_id))

    async def _resolve_message_uploads(
        self, request: RunRequest, tenant_id: str, webchat: WebchatSettings
    ) -> tuple[ChannelUpload, ...]:
        """暂存上传核属（B-253）：upload_ids 只作不透明引用，权威元信息从登记行读取。"""
        if not request.message.upload_ids:
            return ()
        return await resolve_message_uploads(
            self._session,
            tenant_id=tenant_id,
            user_id=request.platform_user_id,
            entry_id=request.channel.entry_id,
            text=request.message.text,
            upload_ids=request.message.upload_ids,
            limits=upload_limits_from_settings(webchat),
        )

    async def _active_run(self, conversation_id: uuid.UUID) -> RunRecord | None:
        run: RunRecord | None = await self._session.scalar(
            sa.select(RunRecord)
            .where(
                RunRecord.conversation_id == conversation_id,
                RunRecord.status.in_(ACTIVE_RUN_STATUSES),
                RunRecord.is_deleted.is_(False),
            )
            .limit(1)
        )
        return run

    async def _commit_admission(
        self, run: RunRecord, admission: _AdmissionRequest, *, resumed: bool,
        persist: Callable[[InboundBatch], Awaitable[_AdmissionWrite]],
    ) -> _AdmissionWrite | RunStart:
        """仅正常新写入交回调用者启动。并发重放或核实提交后直接返回回执。"""
        tenant_id, run_id = run.tenant_id, run.id
        batch = InboundBatch(self._artifact_root)
        try:
            written = await persist(batch)
            verified = await batch.commit(
                self._session, written.submission, self._submissions, get_session_factory
            )
        except IntegrityError as exc:
            batch.discard()
            await self._session.rollback()
            winner = await self._find_submission(
                admission.request, tenant_id, admission.key, admission.fingerprint
            )
            if winner is not None:
                return winner
            raise AppError(ErrorCode.RUN_BUSY) from exc
        except (AppError, SQLAlchemyError) as exc:
            batch.discard()
            await self._session.rollback()
            if resumed and isinstance(exc, SQLAlchemyError):
                logger.warning(
                    "human_resume_transaction_failed",
                    extra={"tenant_id": tenant_id, "run_id": str(run_id), "error_type": type(exc).__name__},
                )
                raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from None
            raise
        except BaseException:
            batch.discard()
            raise
        if written.replayed:
            return await self._replay_start(written.submission)
        if verified is None:
            return written
        # 提交异常后只用独立会话的事实。CREATED 交给已有扫描与租约领取，禁止重启执行。
        await self._wake_tail(verified.run.tenant_id, verified.run.conversation_id, state_change=True)
        if verified.run.status == RunStatus.CREATED:
            self._supervisor.request_scan()
        return self._accepted_start(
            verified.run, verified.submission, resumed=resumed, clarify=written.clarify
        )

    def _accepted_start(
        self, run: RunRecord, submission: RunSubmission, *, resumed: bool, clarify: bool = False,
    ) -> RunStart:
        return RunStart(
            run_id=run.id,
            conversation_id=run.conversation_id,
            resumed=resumed,
            status=RunStatus(run.status),
            events=self._submission_events(submission) if clarify else self._replay_events(submission),
            execution_status=project_execution_status(run),
        )

    async def _write_inbound(
        self, run: RunRecord, admission: _AdmissionRequest, batch: InboundBatch,
        uploads: Sequence[ChannelUpload], settings: MemoryPolicySettings, *, resumed: bool,
        mark: Callable[[str], None] | None = None,
    ) -> _AdmissionWrite:
        """在受理事务内记录本次提交、产物和首条消息，事件携带历史回放用的紧凑引用。"""
        submission = await self._submissions.record_in(
            self._session,
            tenant_id=run.tenant_id,
            idempotency_key=admission.key,
            endpoint=ENDPOINT_CREATE_RUN,
            actor_user_id=run.user_id,
            run_id=run.id,
            conversation_id=run.conversation_id,
            request_fingerprint=admission.fingerprint,
        )
        if mark:
            mark("submission")
        message = admission.request.message
        persisted = await batch.persist(
            self._session, run, message.attachments, uploads, str(admission.request.channel.type),
        )
        if mark:
            mark("attachments")
        payload: dict[str, object] = {"message_id": message.id, "attachments": attachment_payload(persisted)}
        if resumed:
            payload["resumed"] = True
        elif message.received_at is not None:
            payload["received_at"] = message.received_at.isoformat()
        submission.first_seq = await MemoryResumeService().append_inbound(
            self._session, run, text=message.text, settings=settings,
            payload=payload, submission_id=submission.id,
        )
        return _AdmissionWrite(submission, persisted)

    async def _create_run(
        self, admission: _AdmissionRequest, tenant_id: str, conversation: Conversation,
        materials: _AdmissionMaterials,
    ) -> RunStart:
        started = time.monotonic()
        marks: list[tuple[str, float]] = []

        def mark(name: str) -> None:
            marks.append((name, time.monotonic() - started))

        # 同一 PG 时刻冻结受理、绝对期限和排队窗口。
        now = await database_now(self._session)
        mark("first_stmt")
        creation = await self._prepare_creation(
            admission.request, tenant_id, conversation, materials, now, mark
        )

        async def persist(batch: InboundBatch) -> _AdmissionWrite:
            return await self._persist_creation(
                admission, conversation, creation, now, batch, mark
            )

        result = await self._commit_admission(creation.run, admission, resumed=False, persist=persist)
        if isinstance(result, RunStart):
            return result
        mark("commit")
        mark("wake_head")
        await self._wake_tail(tenant_id, conversation.id, state_change=True)
        mark("wake")
        mark("history_deferred")
        self._record_creation_latency(marks, tenant_id)
        self._launch_creation(creation, materials, result)
        return self._accepted_start(creation.run, result.submission, resumed=False)

    async def _prepare_conversation(
        self, request: RunRequest, tenant_id: str, conversation: Conversation,
        snapshot_settings: PlatformSettingsSnapshot, now: datetime,
    ) -> None:
        # 只有显式续聊（webchat）或归档恢复需要 webchat 策略；指针入口的 IM 连续性不解析它。
        conversation_policy = (
            conversation_policy_from_settings(snapshot_settings.settings)
            if request.conversation_id is not None or conversation.status == CONVERSATION_ARCHIVED
            else None
        )
        if request.conversation_id is not None and conversation_policy is not None:
            # 显式续聊只接受未失效会话；指针入口的连续性由最近活动选择，不在这里改写。
            assert_conversation_live(
                conversation_policy,
                last_message_at=conversation.last_message_at,
                create_time=conversation.create_time,
                now=now,
            )
        if conversation.status == CONVERSATION_ARCHIVED and conversation_policy is not None:
            # 跨 Web 入口续聊时，会话上限与归档仍按**创建来源入口**收敛；本次 Run 的渠道
            # 只决定投递来源，不把会话挪到发送入口。
            conversation_scope = scope_of(request, tenant_id)
            if (
                request.channel.type in process_web_surface_channels()
                and conversation.channel_account_id is not None
            ):
                conversation_scope = replace(
                    conversation_scope, entry_id=conversation.channel_account_id
                )
            overage = await promote_archived_conversation(
                self._session,
                conversation,
                conversation_scope,
                conversation_policy,
                now=now,
            )
            if overage:
                # 继续历史优先于上限：其余活跃会话都有在执行的 Run，等下一次新建时收敛。
                logger.warning(
                    "conversation_limit_continuation_overage",
                    extra={
                        "tenant_id": tenant_id,
                        "conversation_id": str(conversation.id),
                        "overage": overage,
                    },
                )

    async def _prepare_creation(
        self, request: RunRequest, tenant_id: str, conversation: Conversation,
        materials: _AdmissionMaterials, now: datetime, mark: Callable[[str], None],
    ) -> _Creation:
        # Console 设置与凭据均在写事务外取齐；模型与摘要共享同一份设置及成员读取。
        settings = materials.settings
        await self._prepare_conversation(request, tenant_id, conversation, settings, now)
        capacity = parse_capacity(settings)
        # 会话与容量错误优先。完整文档仅供本次尝试使用，修订倒退后随新材料重新校验。
        parsed = parse_platform_settings(settings.settings)
        execution, learning = _execution_and_learning(parsed)
        if (
            self._settings.sandbox_mode == "bwrap" and not request.unattended
            and not is_workspace_cleanup_trigger(request.message.text or "")
        ):
            execution = replace(execution, workspace_inputs=WorkspaceInputPolicy())
        uploads = await self._resolve_message_uploads(request, tenant_id, parsed.webchat)
        pool = resolve_pool_execution_policy(parsed)
        resolved = materials.resolved
        summary_model = materials.summary_model
        model_ids = tuple(
            dict.fromkeys([resolved.model.id] + ([summary_model.id] if summary_model is not None else []))
        )
        member_refs = await ModelConfigReader(self._session).read_member_refs_many(
            tenant_id=tenant_id, model_ids=model_ids
        )
        members = member_refs.get(resolved.model.id, ())
        # 摘要模型（`compaction.summary.model_ref`）已在受理边界解析（ADR-06）；它的成员引用
        # 在此冻结（与主模型同一口径）：摘要调用与主调用共享物理资源上限。
        summary_members = None if summary_model is None else member_refs.get(summary_model.id, ())
        # 先应用策略版本，插入 Run 后再预留用户计数。过旧版本由 start 退出事务重取。
        policy = await self._admission.apply_policy_in(self._session, tenant_id=tenant_id, capacity=capacity)
        mark("policy")
        run = await self._new_run_record(
            request, tenant_id, conversation, materials, now, capacity, execution
        )
        snapshot = self._build_snapshot(
            tenant_id, resolved, materials.compaction, execution, summary_model,
            learning, pool, members, summary_members,
        )
        return _Creation(run, snapshot, policy, execution, uploads, pool, members, summary_members)

    async def _new_run_record(
        self, request: RunRequest, tenant_id: str, conversation: Conversation,
        materials: _AdmissionMaterials, now: datetime,
        capacity: CapacitySnapshot, execution: ExecutionDefaults,
    ) -> RunRecord:
        # 初始排队投影在此冻结（与绝对期限同一份 `now`）：`queue_deadline = min(受理+配置,
        # 原 Run 绝对 deadline)`，只约束开始执行前的等待；领取/终态由各自的 CAS 清空 stage。
        deadline_at = now + timedelta(
            milliseconds=AgentPolicy.from_runtime_config(
                materials.resolved.agent.runtime_config, base=execution.agent_policy
            ).deadline_ms
        )
        # 续跑继承（会话级前向窗口）：同一会话最近一次非空 effective_risk 带到新 Run，
        # 避免“中断后继续”丢回 chat 域；只读取历史，不修改旧 Run。
        inherited_risk = await inherited_effective_risk(
            self._session, tenant_id=tenant_id, conversation_id=conversation.id
        )
        return RunRecord(
            id=materials.run_id,
            tenant_id=tenant_id,
            conversation_id=conversation.id,
            effective_risk=inherited_risk,
            user_id=request.platform_user_id,
            agent_id=request.agent_id,
            status=RunStatus.CREATED,
            input_text=request.message.text,
            input_message_id=request.message.id,
            trace_id=current_trace_id() or uuid.uuid4().hex,
            start_time=now,
            deadline_at=deadline_at,
            queue_stage=QUEUE_STAGE_WAITING_RUNTIME,
            queued_at=now,
            queue_deadline_at=queue_deadline(now, capacity.queue_wait_timeout_sec, deadline_at),
            cancel_requested=False,
            execution_epoch=0,
            channel_json=request.channel.model_dump(mode="json"),
            unattended=request.unattended,
        )

    async def _persist_creation(
        self, admission: _AdmissionRequest, conversation: Conversation, creation: _Creation,
        now: datetime, batch: InboundBatch, mark: Callable[[str], None],
    ) -> _AdmissionWrite:
        run = creation.run
        run.snapshot_id = (await RuntimeSnapshotStore(self._session).insert_shared(creation.snapshot)).id
        self._session.add(run)
        await self._session.flush()
        mark("inserts")
        written = await self._write_inbound(
            run, admission, batch, creation.uploads, creation.execution.memory_policy,
            resumed=False, mark=mark,
        )
        mark("memory")
        await self._append_creation_events(run, written.submission)
        mark("events")
        conversation.last_run_id = run.id
        conversation.update_time = now
        message = admission.request.message
        assert creation.execution.locale is not None  # 只有历史快照可能缺少语言。
        record_user_message(
            conversation, text=message.text, has_attachments=bool(message.attachments),
            locale=creation.execution.locale, at=now,
        )
        mark("conversation")
        await self._admission.reserve_counts_in(
            self._session, tenant_id=run.tenant_id, user_id=run.user_id,
            policy=creation.policy, exclude_run_id=run.id,
        )
        mark("counts")
        return written

    async def _append_creation_events(self, run: RunRecord, submission: RunSubmission) -> None:
        # RUN_CREATED 与排队阶段投影一次分配 seq、一次追加（少一次 last_seq 往返）。
        await self._event_writer().append_many(
            (
                EventAppend(
                    tenant_id=run.tenant_id,
                    conversation_id=run.conversation_id,
                    run_id=run.id,
                    # 业务事件类型取映射表（`RUN_CREATED`），不是 SSE 流类型：
                    # 执行段按业务类型判重，写错会再落一条 `run.created`。
                    event_type=STREAM_BUSINESS_TYPES[RUN_CREATED_EVENT],
                    stream_type=RUN_CREATED_EVENT,
                    submission_id=submission.id,
                    source_event_id=uuid.uuid5(uuid.NAMESPACE_URL, f"muad:run-start:{submission.id}"),
                    payload={
                        "conversation_id": str(run.conversation_id),
                        "resumed": False,
                        "trace_id": run.trace_id,
                    },
                ),
                EventAppend(
                    tenant_id=run.tenant_id,
                    conversation_id=run.conversation_id,
                    run_id=run.id,
                    event_type=RUN_STAGE_EVENT,
                    stream_type=RUN_STAGE_STREAM_TYPE,
                    payload=project_execution_status(run).model_dump(mode="json"),
                ),
            )
        )

    @staticmethod
    def _record_creation_latency(marks: list[tuple[str, float]], tenant_id: str) -> None:
        previous = 0.0
        for name, elapsed in marks:
            record_latency(
                RUN_ADMISSION_CREATE_STAGE_SECONDS,
                max(0.0, elapsed - previous),
                {"stage": name},
            )
            previous = elapsed
        if marks and marks[-1][1] > 1.0:
            logger.warning(
                "admission_write_slow",
                extra={
                    "tenant_id": tenant_id,
                    **{f"{name}_ms": int(elapsed * 1000) for name, elapsed in marks},
                },
            )

    def _launch_creation(
        self, creation: _Creation, materials: _AdmissionMaterials, written: _AdmissionWrite,
    ) -> None:
        run, snapshot = creation.run, creation.snapshot
        resolved, compaction = materials.resolved, materials.compaction
        submission = written.submission

        async def load_history() -> LoadedHistory:
            # 历史是执行材料，不是受理事实：放到后台 launch 任务里读，202 不再等它。
            return await self._load_history(
                run.conversation_id,
                run.tenant_id,
                run.user_id,
                budget_tokens=compaction.history_budget_tokens,
                current_message_id=run.input_message_id,
            )

        stream = self._stream_run(
            run=run,
            agent=resolved.agent,
            model=materials.model,
            skills=tuple(resolved.skills),
            mcp_servers=tuple(resolved.mcp_servers),
            mcp_secrets=materials.mcp_secrets,
            history_loader=load_history,
            submission_id=submission.id,
            resumed=False,
            start_committed=True,
            current_attachments=written.attachments,
            compaction=compaction,
            policy_json=snapshot.policy_json,
            execution=execution_defaults_of(snapshot.policy_json),
            summary_model=materials.summary_model,
            pool=creation.pool,
            members=creation.members,
            summary_members=creation.summary_members,
            adjudication=adjudication_settings_of(snapshot.policy_json),
        )
        self._start_launch_task(run, stream, submission_id=submission.id)

    async def _resume_run(
        self, run: RunRecord, admission: _AdmissionRequest, original: _AdmissionPrecheck,
    ) -> RunStart:
        """快照和凭据在锁外读取，写事务复查原问题身份与期限。"""
        request = admission.request
        snapshot, human_id = await self._prepare_resume(run, request, original)
        agent, model, skills, servers = self._frozen_definitions(snapshot)
        model, summary_model, secrets = await self._runtime_credentials(
            run.id, run.tenant_id, run.user_id, model, servers,
            summary_model=summary_model_of(snapshot.policy_json),
        )
        execution = execution_defaults_of(snapshot.policy_json)
        uploads: tuple[ChannelUpload, ...] = ()
        if request.message.upload_ids:
            settings = await self._settings_client.fetch_snapshot(
                tenant_id=run.tenant_id, trace_id=current_trace_id() or ""
            )
            webchat = parse_platform_settings(settings.settings).webchat
            uploads = await self._resolve_message_uploads(request, run.tenant_id, webchat)

        async def persist(batch: InboundBatch) -> _AdmissionWrite:
            return await self._persist_human_resume(
                run, admission, original, human_id, execution.memory_policy,
                _credential_canaries(model, summary_model, secrets), uploads, batch,
            )

        result = await self._commit_admission(run, admission, resumed=True, persist=persist)
        if isinstance(result, RunStart):
            return result
        await self._wake_tail(run.tenant_id, run.conversation_id, state_change=True)
        if not result.clarify:
            stream = self._stream_run(
                run=run, agent=agent, model=model, skills=skills, mcp_servers=servers,
                mcp_secrets=secrets, submission_id=result.submission.id, resumed=True,
                compaction=compaction_settings_of(snapshot.policy_json), policy_json=snapshot.policy_json,
                execution=execution, summary_model=summary_model, current_text=request.message.text,
                current_attachments=result.attachments, pool=pool_execution_policy_of(snapshot.policy_json),
                members=frozen_model_members_of(snapshot.policy_json),
                summary_members=frozen_summary_members_of(snapshot.policy_json),
                adjudication=adjudication_settings_of(snapshot.policy_json),
            )
            self._start_launch_task(run, stream, submission_id=result.submission.id)
        return self._accepted_start(run, result.submission, resumed=True, clarify=result.clarify)

    async def _prepare_resume(
        self, run: RunRecord, request: RunRequest, original: _AdmissionPrecheck,
    ) -> tuple[RuntimeSnapshot, uuid.UUID | None]:
        interrupts = await self._run_interrupts(run)
        if original.interrupt_id is not None:
            self._check_expected_interrupt(
                interrupts, original.interrupt_id, await database_now(self._session)
            )
        snapshot = await self._resume_snapshot(
            run,
            human_input_pending=any(
                row.interrupt_type == "HUMAN_INPUT" and row.status == "WAITING"
                for row in interrupts
            ),
        )
        expected_human_id = await self._preflight_human_resume(
            run,
            request.message.text,
            interrupts=interrupts,
            accept_option_ids=request.channel.type in process_web_surface_channels(),
            expected_interrupt_id=original.interrupt_id,
        )
        # 快照/原 Run 已读进内存：后面的凭据解析是网络调用，不得让连接停在 idle-in-tx。
        # 先把关闭后仍要读的行移出 Session，否则 `close()` 会让它们过期。
        self.detach(run)
        self.detach(snapshot)
        await self.release_session()
        return snapshot, expected_human_id

    async def _resume_snapshot(
        self, run: RunRecord, *, human_input_pending: bool = False
    ) -> RuntimeSnapshot:
        """resume 前置：等待态与绝对期限在**锁内**复核，再取本 Run 自己那份冻结快照。"""
        ensure_human_resume(
            run,
            await database_now(self._session),
            human_input_pending=human_input_pending,
        )
        return await self._load_snapshot(run)

    async def _run_interrupts(self, run: RunRecord) -> list[RunInterrupt]:
        return list(
            await self._session.scalars(
                sa.select(RunInterrupt)
                .where(
                    RunInterrupt.tenant_id == run.tenant_id,
                    RunInterrupt.run_id == run.id,
                    RunInterrupt.conversation_id == run.conversation_id,
                    RunInterrupt.is_deleted.is_(False),
                )
                .order_by(RunInterrupt.id)
            )
        )

    async def _preflight_human_resume(
        self,
        run: RunRecord,
        input_text: str,
        *,
        interrupts: list[RunInterrupt],
        accept_option_ids: bool,
        expected_interrupt_id: uuid.UUID | None = None,
    ) -> uuid.UUID | None:
        """Validate the answer and return the exact human interrupt it was written for."""
        now = await database_now(self._session)
        pending = [
            row
            for row in interrupts
            if row.interrupt_type == "HUMAN_INPUT"
            and row.status == "WAITING"
            and (row.expires_at is None or row.expires_at > now)
        ]
        if expected_interrupt_id is not None:
            expected = next(
                (row for row in interrupts if row.id == expected_interrupt_id), None
            )
            if expected is None:
                _raise_expected_interrupt_closed(None, now)
            if expected.interrupt_type == "HUMAN_INPUT":
                if not pending or pending[0].id != expected.id:
                    raise AppError(
                        ErrorCode.HUMAN_INPUT_CLOSED,
                        data=human_input_closed_data(
                            expected, _human_input_closed_outcome(expected, now)
                        ),
                    )
            elif expected.interrupt_type == "MEMORY_CONFIRMATION":
                # 记忆路径由持久化事务复核同一中断；这里只拒绝已经不可答的旧行。
                if expected.status != "WAITING" or (
                    expected.expires_at is not None and expected.expires_at <= now
                ):
                    raise AppError(ErrorCode.MEMORY_CONFIRMATION_EXPIRED)
                if pending:
                    raise AppError(
                        ErrorCode.HUMAN_INPUT_INVALID,
                        data=human_input_invalid_data(pending[0]),
                    )
            elif expected.interrupt_type == COMMAND_REVIEW_INTERRUPT:
                # 审核转人工：`pending` 仅含 HUMAN_INPUT，不能用来判"唯一可答"（否则 COMMAND_REVIEW
                # 自身永远 not pending 被误判为已结束）。只校验自身仍 WAITING 且未过期；若同时存在
                # 未答的 HUMAN_INPUT 问答，说明不是当前唯一待答，予以拒绝。已受理/过期由 persistence 复核。
                if (
                    expected.status != INTERRUPT_WAITING
                    or (expected.expires_at is not None and expected.expires_at <= now)
                    or pending
                ):
                    raise AppError(
                        ErrorCode.HUMAN_INPUT_CLOSED,
                        data=human_input_closed_data(
                            expected, _human_input_closed_outcome(expected, now)
                        ),
                    )
                # 校验通过：返回该审核中断自身 id，供下游精确 resolve 这一条（而非全部 waiting）。
                return expected.id
            else:
                _raise_expected_interrupt_closed(expected, now)
        if pending:
            if len(pending) > 1:
                raise AppError(
                    ErrorCode.HUMAN_INPUT_INVALID,
                    data=human_input_invalid_data(pending[0]),
                )
            row = pending[0]
            meta = row.proposal_json or {}
            try:
                parse_human_input(
                    input_text,
                    options_of(row.options_json),
                    allow_custom=bool(meta.get("allow_custom")),
                    multi_select=bool(meta.get("multi_select")),
                    accept_option_ids=accept_option_ids,
                )
            except HumanInputInvalid as exc:
                # 普通提问宽松消费：任何非空文本都是回答，由模型结合题干解释。
                if not input_text.strip():
                    raise AppError(
                        ErrorCode.HUMAN_INPUT_INVALID,
                        data=human_input_invalid_data(row),
                    ) from exc
            return row.id
        return None

    @staticmethod
    def _frozen_definitions(
        snapshot: RuntimeSnapshot,
    ) -> tuple[ResolvedAgent, ResolvedModel, tuple[ResolvedSkill, ...], tuple[ResolvedMcpServer, ...]]:
        """冻结快照 → 本 Run 的定义：resume 只读它自己那一份，不重新 resolve 任何配置。"""
        return (
            ResolvedAgent.model_validate(snapshot.agent_json),
            ResolvedModel.model_validate(snapshot.model_json),
            tuple(ResolvedSkill.model_validate(item) for item in snapshot.skill_catalog_json),
            tuple(ResolvedMcpServer.model_validate(item) for item in snapshot.mcp_catalog_json),
        )

    async def _persist_human_resume(
        self, run: RunRecord, admission: _AdmissionRequest, original: _AdmissionPrecheck,
        human_id: uuid.UUID | None, settings: MemoryPolicySettings, credential_canaries: tuple[str, ...],
        uploads: Sequence[ChannelUpload], batch: InboundBatch,
    ) -> _AdmissionWrite:
        await self._submissions.lock_identity(
            self._session, tenant_id=run.tenant_id, idempotency_key=admission.key,
            endpoint=ENDPOINT_CREATE_RUN,
        )
        # 同键胜者已消费原问题，重放必须在再次判题和发布附件之前。
        replay = await self._submissions.find_replay_in(
            self._session, tenant_id=run.tenant_id, idempotency_key=admission.key,
            endpoint=ENDPOINT_CREATE_RUN, fingerprint=admission.fingerprint,
        )
        if replay is not None:
            self._assert_replay_owner(replay, run.user_id, run.conversation_id)
            return _AdmissionWrite(replay, replayed=True)
        interrupts = await lock_human_resume(self._session, run)
        now = await database_now(self._session)
        waiting = self._resume_targets(interrupts, original, human_id, now)
        message = admission.request.message
        # run 在凭据解析前已被 detach，终态投递需要本次消息 ID，显式同步内存和行。
        await self._session.execute(
            sa.update(RunRecord)
            .where(
                RunRecord.id == run.id, RunRecord.tenant_id == run.tenant_id, RunRecord.is_deleted.is_(False),
            )
            .values(input_message_id=message.id)
        )
        run.input_message_id = message.id
        pending, clarify = self._resume_confirmation(
            interrupts, message.text, now, human_id, original.interrupt_id
        )
        written = await self._write_inbound(run, admission, batch, uploads, settings, resumed=True)
        await self._append_submission_start(self._session, run, written.submission.id, resumed=True)
        if clarify:
            assert original.interrupt_id is not None
            await self._append_memory_clarify(run, written.submission, interrupt_id=original.interrupt_id)
        else:
            await self._resolve_resume_answer(
                run, written.submission.id, waiting, admission.request, pending,
                settings, credential_canaries,
            )
        # 续聊只更新活动时间，不改首条标题。
        await self._session.execute(
            sa.update(Conversation)
            .where(Conversation.id == run.conversation_id)
            .values(last_message_at=sa.func.now())
        )
        return replace(written, clarify=True) if clarify else written

    @staticmethod
    def _check_expected_interrupt(
        interrupts: Sequence[RunInterrupt], expected_id: uuid.UUID, now: datetime,
    ) -> None:
        expected = next((row for row in interrupts if row.id == expected_id), None)
        if (
            expected is None or expected.status != "WAITING"
            or (expected.expires_at is not None and expected.expires_at <= now)
        ):
            _raise_expected_interrupt_closed(expected, now)

    def _resume_targets(
        self, interrupts: list[RunInterrupt], original: _AdmissionPrecheck,
        human_id: uuid.UUID | None, now: datetime,
    ) -> list[RunInterrupt]:
        """防止凭据读取期间出现的新问题消费旧消息；命中人工问题只解这一条。"""
        if original.interrupt_id is not None:
            self._check_expected_interrupt(interrupts, original.interrupt_id, now)
        waiting = _effective_waiting(interrupts, now)
        if not original.has_question and any(
            row.interrupt_type in ("HUMAN_INPUT", "MEMORY_CONFIRMATION") for row in waiting
        ):
            raise AppError(ErrorCode.RUN_BUSY)
        pending = [row for row in waiting if row.interrupt_type == "HUMAN_INPUT"]
        if len(pending) > 1:
            raise AppError(ErrorCode.HUMAN_INPUT_INVALID, data=human_input_invalid_data(pending[0]))
        if human_id is None:
            if pending:
                raise AppError(
                    ErrorCode.HUMAN_INPUT_CLOSED, data=human_input_closed_data(pending[0], "SUPERSEDED"),
                )
            return waiting
        expected = next((row for row in interrupts if row.id == human_id), None)
        if expected is None:
            raise AppError(ErrorCode.HUMAN_INPUT_CLOSED, data={"reason": "SUPERSEDED", "question": ""})
        if (
            expected.interrupt_type not in ("HUMAN_INPUT", COMMAND_REVIEW_INTERRUPT)
            or expected not in waiting
            or (expected.interrupt_type == "HUMAN_INPUT" and pending and pending[0].id != human_id)
        ):
            raise AppError(
                ErrorCode.HUMAN_INPUT_CLOSED,
                data=human_input_closed_data(expected, _human_input_closed_outcome(expected, now)),
            )
        return [expected]

    @staticmethod
    def _resume_confirmation(
        interrupts: list[RunInterrupt], input_text: str, now: datetime,
        expected_human_id: uuid.UUID | None, expected_interrupt_id: uuid.UUID | None,
    ) -> tuple[PendingConfirmation | None, bool]:
        # 绑定复核在行锁之后：原提议身份必须与**锁内读到的**那一份一致，否则显式拒绝且不消费。
        # 这条消息是 HUMAN_INPUT 的答案时绝不能再去消费记忆候选（两种题型互不解释）。
        clarify = False
        try:
            pending = (
                None
                if expected_human_id is not None
                else prepare_confirmation(interrupts, input_text, now=now)
            )
        except AppError as exc:
            # 受理时观察到的就是这条待确认：动词无法识别不是协议错误，而是一次普通回复。
            if (
                exc.code != ErrorCode.MEMORY_CONFIRMATION_INVALID
                or expected_human_id is not None
                or expected_interrupt_id is None
            ):
                raise
            pending, clarify = None, True
        if (
            not clarify
            and expected_interrupt_id is not None
            and (pending is None or pending.interrupt.id != expected_interrupt_id)
            and any(
                row.interrupt_type == "MEMORY_CONFIRMATION"
                for row in interrupts
                if row.id == expected_interrupt_id
            )
        ):
            raise AppError(ErrorCode.MEMORY_CONFIRMATION_INVALID)
        return pending, clarify

    async def _resolve_resume_answer(
        self, run: RunRecord, submission_id: uuid.UUID, waiting: list[RunInterrupt],
        request: RunRequest, pending: PendingConfirmation | None,
        settings: MemoryPolicySettings, credential_canaries: tuple[str, ...],
    ) -> None:
        if pending is not None:
            await consume_confirmation(
                self._session, run, pending, submission_id=submission_id,
                settings=settings, credential_canaries=credential_canaries,
            )
        else:
            await resolve_generic_interrupts(
                self._session, run, waiting, request.message.text, submission_id=submission_id,
                accept_option_ids=request.channel.type in process_web_surface_channels(),
            )
        await transition_human_resume(self._session, run)

    def _start_launch_task(
        self, run: RunRecord, stream: AsyncIterator[ExecutorEvent], *, submission_id: uuid.UUID
    ) -> None:
        """后台启动本地领取/消费：claim 与执行槽排队不计入受理响应时间。

        800 用户实测：内联 `claim_and_submit` 在准入响应里占约 14s（写事务分段只剩 2s）。
        领取仍由本实例发起（跑在后台任务里），失败显式留痕；Pod 退出时任务被取消，未领取的
        Run 由续跑泵按租约接管。
        """
        # 会话操作必须发生在请求会话仍打开时：后台任务里会话可能已随响应关闭
        candidate = LaunchCandidate.of(run, submission_id)
        self.detach(run)
        task = asyncio.create_task(
            cast(Coroutine[Any, Any, None], self._launch_execution(run, stream, candidate)),
            name=f"launch:{run.id}",
        )
        self._launch_tasks.add(task)
        task.add_done_callback(self._launch_tasks.discard)
        task.add_done_callback(_log_launch_failure)

    def _on_launch_full(self, run_id: uuid.UUID) -> None:
        settings = self._settings
        if settings.local_skill_pressure_grace_ms < settings.local_skill_inline_grace_ms:
            self._supervisor.note_queued(run_id, ttl_sec=settings.local_skill_inline_grace_ms / 1000)

    @db_stage_scope("turn")
    async def _launch_execution(
        self, run: RunRecord, stream: AsyncIterator[ExecutorEvent], candidate: LaunchCandidate
    ) -> None:
        from muad_api.context import TRACE_CORRELATION_FIELDS, context_scope

        launched_at = time.monotonic()

        async def consume() -> None:
            fields = {name: "" for name in TRACE_CORRELATION_FIELDS}
            fields.update(
                trace_id=run.trace_id,
                run_id=str(run.id),
                conversation_id=str(run.conversation_id),
                platform_user_id=str(run.user_id),
                agent_id=str(run.agent_id),
                snapshot_id=str(run.snapshot_id or ""),
            )
            with context_scope(tenant_id=run.tenant_id, caller_service="agent-runtime", **fields):
                async for _ in stream:
                    pass

        async def claim(excluded: frozenset[uuid.UUID]) -> ClaimedExecution | None:
            if candidate.id in excluded:
                self._supervisor.defer_if_active(candidate.id, self._supervisor.request_scan)
                return None
            claimed = await claim_candidate(
                get_session_factory(), candidate, self._instance_id, self._settings.run_lease_sec
            )
            if claimed is None:
                return None
            run.status, run.execution_epoch = claimed.status, claimed.execution_epoch
            run.lease_owner, run.lease_until = claimed.lease_owner, claimed.lease_until
            return ClaimedExecution(run.id, claimed.execution_epoch, consume)

        with db_stage("turn:claim"):
            admitted = await self._supervisor.claim_and_submit(
                claim, on_full=lambda: self._on_launch_full(candidate.id)
            )
        elapsed_ms = int((time.monotonic() - launched_at) * 1000)
        if elapsed_ms > 5000:
            logger.warning(
                "run_launch_slow",
                extra={
                    "tenant_id": run.tenant_id,
                    "run_id": str(run.id),
                    "elapsed_ms": elapsed_ms,
                    "claimed": admitted,
                },
            )

    async def _append_memory_clarify(
        self, run: RunRecord, submission: RunSubmission, *, interrupt_id: uuid.UUID
    ) -> None:
        """无效确认动词：等待态不变，只回一条指引用回复。

        有持久出站能力的入口把这条指引当作**等待提示**投递：同事务写一条
        `message_delivery`（问题形态，绑定发起本次提交的入站消息），由投递泵替换临时状态
        气泡并收尾该消息的回复流；入队失败只降级为日志+指标，不回滚已经写好的回复。
        """
        text = activity_messages(current_locale()).fixed("memory_confirmation_clarify")
        source_event_id = uuid.uuid5(
            uuid.NAMESPACE_URL, f"muad:memory-clarify:{submission.id}"
        )
        await EventWriter(self._session).append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            submission_id=submission.id,
            event_type="ASSISTANT_MESSAGE",
            stream_type="message.completed",
            payload={"text": text},
            source_event_id=source_event_id,
        )
        # 状态没变，也要把当前阶段写回持久投影：文本入口的订阅循环靠 `run.stage` 判定
        # 「仍在等待」并退订，否则会一直重连 tail 一条不会再动的等待态 Run。
        await EventWriter(self._session).append_run_stage(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            status=project_execution_status(run),
        )
        route = delivery_route_of(run.channel_json)
        if route is None or route.channel not in OUTBOUND_CHANNELS:
            return
        try:
            async with self._session.begin_nested():
                await enqueue_message_delivery(
                    self._session,
                    tenant_id=run.tenant_id,
                    owner_type="RUN",
                    owner_id=run.id,
                    message_key=run_message_key(run.id, source_event_id),
                    kind=MESSAGE_KIND_HUMAN_QUESTION,
                                route=route,
                    payload=MessageDeliveryPayload(
                        text=text, interrupt_id=str(interrupt_id)
                    ),
                    message_id=run.input_message_id,
                    agent_id=run.agent_id,
                    platform_user_id=run.user_id,
                )
        except Exception:  # noqa: BLE001 - 入队失败不能把已受理的消息回滚
            record_reason(CHANNEL_DELIVERY_FAILURE_METRIC, "memory_clarify_enqueue_failed")
            logger.warning("memory_clarify_delivery_failed run_id=%s", run.id, exc_info=True)

    async def _append_submission_start(
        self, session: AsyncSession, run: RunRecord, submission_id: uuid.UUID, *, resumed: bool
    ) -> int:
        return await EventWriter(session).append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            submission_id=submission_id,
            event_type="RUN_CREATED",
            stream_type=RUN_CREATED_EVENT,
            source_event_id=uuid.uuid5(uuid.NAMESPACE_URL, f"muad:run-start:{submission_id}"),
            payload={
                "conversation_id": str(run.conversation_id),
                "resumed": resumed,
                "trace_id": run.trace_id,
            },
        )

    async def _append_run_stage(self, run: RunRecord) -> int:
        """把当前持久阶段投影写成 `run.stage` 事件（与行状态同一事务、同一词表；B-236）。"""
        from .execution_status import project_execution_status

        return await self._event_writer().append_run_stage(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            status=project_execution_status(run),
        )

    async def _runtime_credentials(
        self,
        run_id: uuid.UUID,
        tenant_id: str,
        actor_user_id: uuid.UUID,
        model: ResolvedModel,
        mcp_servers: Sequence[ResolvedMcpServer],
        *,
        summary_model: ResolvedModel | None = None,
    ) -> tuple[ResolvedModel, ResolvedModel | None, dict[str, str]]:
        """只共享本次 API-09 读取的同一模型凭据，跨段按冻结的模型 ID 重新取。"""
        if self._credentials_client is None:
            return model, summary_model, {}
        primary = self._model_credentials(run_id, tenant_id, actor_user_id, model, mcp_servers)
        if summary_model is not None and summary_model.id != model.id:
            (model, secrets), summary_model = await _parallel_reads(
                primary, self._summary_model_with_credentials(run_id, tenant_id, actor_user_id, summary_model)
            )
        else:
            model, secrets = await primary
            if summary_model is not None:
                summary_model = summary_model.model_copy(update={"api_key": model.api_key})
        return model, summary_model, secrets

    async def _model_credentials(
        self,
        run_id: uuid.UUID,
        tenant_id: str,
        actor_user_id: uuid.UUID,
        model: ResolvedModel,
        mcp_servers: Sequence[ResolvedMcpServer],
    ) -> tuple[ResolvedModel, dict[str, str]]:
        assert self._credentials_client is not None
        data = await self._credentials_client.resolve_credentials(
            tenant_id=tenant_id,
            payload={
                "execution_ref": {"type": "RUN", "id": str(run_id)},
                "actor_user_id": str(actor_user_id),
                "model_id": str(model.id),
                "mcp_server_ids": [str(server.mcp_server_id) for server in mcp_servers],
            },
            trace_id=current_trace_id(),
        )
        model_data = data.get("model") or {}
        api_key = model_data.get("api_key")
        if not api_key:
            raise AppError(ErrorCode.CREDENTIAL_MISSING)
        secrets = {
            str(item.get("mcp_server_id")): str(item["auth_secret"])
            for item in data.get("mcp_servers") or []
            if item.get("auth_secret")
        }
        return model.model_copy(update={"api_key": str(api_key)}), secrets

    async def _summary_model_with_credentials(
        self,
        run_id: uuid.UUID,
        tenant_id: str,
        actor_user_id: uuid.UUID,
        summary_model: ResolvedModel,
    ) -> ResolvedModel | None:
        """给摘要模型取一次凭据；取不到就**关掉这一层**（RULE-04），不让 Run 失败。"""
        try:
            resolved, _ = await self._model_credentials(run_id, tenant_id, actor_user_id, summary_model, ())
        except Exception as exc:
            logger.warning(
                "summary_model_credential_missing",
                extra={"run_id": str(run_id), "model_id": str(summary_model.id), "error": type(exc).__name__},
            )
            record_outcome(CONTEXT_SUMMARY_METRIC, "SKIPPED")
            return None
        return resolved

    async def _resolve_summary_model(
        self,
        tenant_id: str,
        compaction: CompactionSettings,
        *,
        run_id: uuid.UUID,
        actor_user_id: uuid.UUID,
    ) -> ResolvedModel | None:
        """解析 `compaction.summary.model_ref` 指向的模型（ADR-06：既有 `model_definition` 主键）。

        **解析失败不让 Run 失败**（RULE-04：压缩是尽力而为）：记 warning + 指标后返回 None，
        该 Run 的摘要层就不跑。**绝不退回主模型**——那正是修复前的行为（配置写了却不生效，
        2026-10-06 review）。解析出的非密钥字段随 `policy_json` 冻结，resume 读回同一份。
        """
        settings = compaction.summary
        if not settings.enabled or not settings.model_ref:
            return None
        try:
            request = ResolveModelRequest(model_id=uuid.UUID(settings.model_ref), actor_user_id=actor_user_id)
            resolved = await self._resolve_client.resolve_model(
                request, tenant_id=tenant_id, trace_id=current_trace_id() or ""
            )
        except (AppError, ValueError) as exc:
            logger.warning(
                "summary_model_unresolved",
                extra={"run_id": str(run_id), "error": type(exc).__name__},
            )
            record_outcome(CONTEXT_SUMMARY_METRIC, "SKIPPED")
            return None
        return resolved.model

    async def _cancel(self, run: RunRecord, *, origin: str = "unknown") -> RunRecord:
        run, cooperative = await self._cancel_in(run, origin=origin)
        if cooperative is not None:
            await self._session.commit()
            await self._notify_cancel(run, cooperative)
            await self._session.refresh(run)
        return run

    async def _cancel_in(self, run: RunRecord, *, origin: str) -> tuple[RunRecord, bool | None]:
        from .async_tools.operations import cancel_operations
        from .tool_result_receipts import lock_run_source

        run, _ = await lock_run_source(self._session, run.tenant_id, run)
        if run.status in TERMINAL_RUN_STATUSES:
            return run, None
        # 取消是可观测性关键点：记录「谁在什么状态下取消」是定位「确认后被兜底逻辑误取消」
        # 这类竞态的唯一抓手——上游看到的只是一个终态，没有这条日志就无法区分是用户主动
        # 取消、API 取消，还是续跑泵在 WAITING_INPUT→RUNNING 的接管窗口里误杀。
        logger.info(
            "run_cancelled",
            extra={
                "run_id": str(run.id),
                "conversation_id": str(run.conversation_id),
                "tenant_id": run.tenant_id,
                "status_before": str(run.status),
                "origin": origin,
            },
        )
        now = await database_now(self._session)
        await cancel_operations(self._session, run, now=now)
        # 未开始执行（CREATED 排队 / WAITING_*）：直接 CAS 终态并释放份额；执行中才走协作取消。
        cooperative = run.status not in (
            RunStatus.CREATED,
            RunStatus.WAITING_INPUT,
            RunStatus.WAITING_TOOL,
        )
        if cooperative:
            await self._session.execute(
                sa.update(RunRecord)
                .where(
                    RunRecord.id == run.id,
                    RunRecord.tenant_id == run.tenant_id,
                    RunRecord.is_deleted.is_(False),
                    RunRecord.status.in_((RunStatus.CREATED, RunStatus.RUNNING)),
                )
                .values(cancel_requested=True, update_time=now)
            )
        else:
            await finalize_cancelled_run(self._session, run, now, expected_status=run.status)
        return run, cooperative

    async def _notify_cancel(self, run: RunRecord, cooperative: bool) -> None:
        self._supervisor.forget_queued(run.id)
        if cooperative:
            await self._safe_set_cancel_hint(run.id)
        else:
            # 取消事件与终态已提交，立即唤醒订阅方。
            await self._wake_tail(run.tenant_id, run.conversation_id, state_change=True)

    async def _safe_set_cancel_hint(self, run_id: uuid.UUID) -> None:
        try:
            await self._cancel_hints.set(run_id)
        except Exception:
            # Redis 仅加速通道，失败不阻塞取消（DB cancel_requested 为权威事实）
            logger.warning("cancel_hint_set_failed", extra={"run_id": str(run_id)})

    async def _load_history(
        self,
        conversation_id: uuid.UUID,
        tenant_id: str,
        user_id: uuid.UUID,
        *,
        budget_tokens: int,
        current_message_id: str | None = None,
    ) -> LoadedHistory:
        """Read canonical history; the executor owns request-time memory refresh."""
        return await self._context_builder.load_history(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            user_id=user_id,
            budget_tokens=budget_tokens,
            current_message_id=current_message_id,
        )

    def _build_snapshot(
        self,
        tenant_id: str,
        resolved: ResolveDefinitionResponse,
        compaction: CompactionSettings | None = None,
        execution: ExecutionDefaults | None = None,
        summary_model: ResolvedModel | None = None,
        learning: Mapping[str, Any] | None = None,
        pool: PoolExecutionPolicy | None = None,
        members: Sequence[MemberRef] | None = None,
        summary_members: Sequence[MemberRef] | None = None,
    ) -> RuntimeSnapshot:
        return build_snapshot(
            tenant_id=tenant_id,
            resolved=resolved,
            compaction=compaction,
            execution=execution,
            summary_model=summary_model,
            learning=learning,
            pool=pool,
            members=members,
            summary_members=summary_members,
        )

    def _event_writer(self) -> EventWriter:
        return EventWriter(self._session)

    def _cancel_probe_check(self, run: RunRecord) -> Any:
        """构造批次化取消探测回调：进程内全部活跃 Run 合并为一条 PG 兜底查询。"""
        identity = ExecutionIdentity.of(run)
        coordinator = run_tick_coordinator()
        return lambda: coordinator.confirm_cancel(run.id, identity)

    async def _cancel_state_in_db(self, run: RunRecord) -> bool:
        """PG 权威判定：Run 仍存在、未请求取消、执行身份仍有效（失约即停）。"""
        async with get_session_factory()() as session:
            row = await session.scalar(
                sa.select(RunRecord).where(
                    RunRecord.id == run.id,
                    RunRecord.tenant_id == run.tenant_id,
                    RunRecord.is_deleted.is_(False),
                )
            )
            if row is None or row.cancel_requested:
                return True
            try:
                ensure_execution(row, ExecutionIdentity.of(run), await database_now(session))
            except ExecutionLeaseLost:
                return True
        return False

    async def _load_inbound_attachments(
        self, run: RunRecord, ids: Collection[uuid.UUID] | None = None,
    ) -> tuple[PersistedAttachment, ...]:
        query = sa.select(Artifact).where(
            Artifact.run_id == run.id,
            Artifact.tenant_id == run.tenant_id,
            Artifact.is_deleted.is_(False),
            Artifact.artifact_type.in_(INBOUND_ARTIFACT_TYPES),
        )
        if ids is not None:
            query = query.where(Artifact.id.in_(ids))
        async with get_session_factory()() as session:
            rows = tuple(await session.scalars(query))
        return tuple(_persisted_from_row(row) for row in rows)

    def _read_artifact_bytes(self, storage_key: str) -> bytes:
        return NfsArtifactStore(self._artifact_root).resolve(storage_key).read_bytes()

    @db_stage_scope("bg:lease")
    async def _renew_lease_loop(
        self,
        run: RunRecord,
        *,
        lifecycle: ExecutionLifecycle | None = None,
        execution_task: asyncio.Task[Any] | None = None,
    ) -> None:
        """续租心跳：瞬时 DB 故障有界快速恢复；持续失败或确定失权时停止执行。"""
        active = lifecycle or current_execution_lifecycle() or ExecutionLifecycle()
        while True:
            await asyncio.sleep(self._settings.run_heartbeat_sec)
            if active.stop_reason is not None or active.terminal_committed:
                return
            deadline = asyncio.get_running_loop().time() + _HEARTBEAT_RECOVERY_BUDGET_SEC
            outcome, pending = await self._renew_lease_round(run, deadline=deadline)
            if outcome == "renewed":
                continue
            # 只有明确未续租才可能是主动交还。耗尽预算时不能等同一个故障库提交。
            if outcome == "lost" and active.yield_in_progress:
                try:
                    async with asyncio.timeout_at(deadline):
                        await active.wait_for_yield_resolution()
                except TimeoutError:
                    outcome = "exhausted"
            protected = active.protected_from_heartbeat_loss
            if not protected:
                active.request_stop(
                    ExecutionStopReason.LEASE_LOST
                    if outcome == "lost"
                    else ExecutionStopReason.HEARTBEAT_EXHAUSTED
                )
                if execution_task is not None and not execution_task.done():
                    execution_task.cancel()
            if pending is not None:
                await self._cancel_renew_task(pending)
            return

    async def _cancel_renew_task(self, task: asyncio.Task[bool]) -> None:
        started = time.monotonic()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - 清理失败只记录，不覆盖已完成心跳裁决
            logger.warning(
                "run_lease_renew_cleanup_failed",
                extra={"error_type": type(exc).__name__},
            )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if elapsed_ms >= 1:
            logger.info(
                "run_lease_renew_cleanup_elapsed",
                extra={"elapsed_ms": elapsed_ms},
            )

    async def _wait_renew_attempt(
        self, task: asyncio.Task[bool], timeout: float
    ) -> bool:
        try:
            done, _pending = await asyncio.wait({task}, timeout=timeout)
        except asyncio.CancelledError:
            await self._cancel_renew_task(task)
            raise
        return bool(done)

    def _renew_error_outcome(
        self,
        run: RunRecord,
        exc: Exception,
        *,
        attempt: int,
        deadline: float,
    ) -> tuple[str, asyncio.Task[bool] | None] | None:
        record_counter(RUN_LEASE_RENEW_FAILURES_TOTAL)
        logger.warning(
            "run_lease_renew_failed",
            extra={
                "run_id": str(run.id),
                "error": type(exc).__name__,
                "attempt": attempt,
            },
        )
        if (
            not is_transient_db_error(exc)
            or attempt >= _HEARTBEAT_RECOVERY_MAX_ATTEMPTS
            or deadline - asyncio.get_running_loop().time() <= 0
        ):
            return "exhausted", None
        return None

    async def _renew_lease_round(
        self, run: RunRecord, *, deadline: float
    ) -> tuple[str, asyncio.Task[bool] | None]:
        """一次心跳周期内的有界快速恢复；返回结论与需回收的遗留 DB 任务。

        截止时间到达时立即返回（不等待被取消 DB 操作的清理），由调用方先停止业务执行，
        再回收 DB 任务清理；业务停止硬预算与资源清理实际耗时分开计量。
        """
        attempt = 0
        while True:
            attempt += 1
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return "exhausted", None
            task = asyncio.create_task(self._renew_lease(run, deadline=deadline))
            renew_started = time.monotonic()
            try:
                done = await self._wait_renew_attempt(task, remaining)
            finally:
                record_latency(
                    RUN_LEASE_RENEW_SECONDS, time.monotonic() - renew_started
                )
            if not done:
                record_counter(RUN_LEASE_RENEW_FAILURES_TOTAL)
                return "exhausted", task
            try:
                renewed = task.result()
            except Exception as exc:  # noqa: BLE001 —— 心跳异常不得直接带走整条流
                outcome = self._renew_error_outcome(
                    run, exc, attempt=attempt, deadline=deadline
                )
                if outcome is not None:
                    return outcome
                remaining = deadline - asyncio.get_running_loop().time()
                delay = min(_HEARTBEAT_RECOVERY_RETRY_SEC, max(0.0, remaining))
                if delay > 0:
                    await asyncio.sleep(delay * random.uniform(0.5, 1.0))
                continue
            if renewed:
                return "renewed", None
            record_counter(RUN_LEASE_RENEW_FAILURES_TOTAL)
            return "lost", None

    async def _renew_lease(
        self, run: RunRecord, *, deadline: float | None = None
    ) -> bool:
        return await run_tick_coordinator().renew(
            ExecutionIdentity.of(run),
            lease_sec=self._settings.run_lease_sec,
            deadline=deadline,
        )

    def _reply_locale_resolver(
        self, run: RunRecord, submission_id: uuid.UUID
    ) -> Callable[[str | None], Awaitable[str | None]]:
        async def resolve(default: str | None) -> str | None:
            async with get_session_factory().begin() as session:
                locale = await freeze_reply_locale(session, run, submission_id, default)
            if locale is not None:
                await self._wake_tail(run.tenant_id, run.conversation_id)
            return locale

        return resolve

    async def _build_executor(
        self, run: RunRecord, agent: ResolvedAgent, model: ResolvedModel,
        skills: Sequence[ResolvedSkill], mcp_servers: Sequence[ResolvedMcpServer],
        mcp_secrets: dict[str, str], history: LoadedHistory | None, *,
        policy_json: Mapping[str, object] | None = None, compaction: CompactionSettings | None = None,
        execution: ExecutionDefaults | None = None, summary_model: ResolvedModel | None = None,
        current_text: str | None = None, current_attachments: tuple[PersistedAttachment, ...] | None = None,
        submission_id: uuid.UUID, draft_action: DraftActionAuthorization | None = None,
        memory_resume_ref: MemoryResumeRef | None = None, resume_hint: str | None = None,
        pool: PoolExecutionPolicy | None = None, members: Sequence[MemberRef] | None = None,
        summary_members: Sequence[MemberRef] | None = None, adjudication: AdjudicationSettings | None = None,
    ) -> RunExecutor:
        text = run.input_text if current_text is None else current_text
        # 续跑显式传本次新落的附件，不能重复内联上轮图片。
        attachments = (
            await self._load_inbound_attachments(run) if current_attachments is None else current_attachments
        )

        async def persist_drained_events(events: Sequence[ExecutorEvent]) -> None:
            await self._persist_event_group(run, submission_id, events)

        request = ExecutorRequest(
            agent=agent, model=model, input_text=text, input_message_id=run.input_message_id,
            has_inbound_attachments=bool(attachments),
            freeze_reply_locale=self._reply_locale_resolver(run, submission_id), draft_action=draft_action,
            input_content=build_current_content(
                text, attachments=attachments, read_bytes=self._read_artifact_bytes,
            ),
            is_cancel_requested=_CancelProbe(
                hint_set=lambda: run_tick_coordinator().hinted_or_cancelled(run.id),
                check_db=self._cancel_probe_check(run),
            ).check,
            skills=tuple(skills), mcp_servers=tuple(mcp_servers), resume_hint=resume_hint,
            compaction=compaction, execution=execution, settings_client=self._settings_client,
            summary_model=summary_model, deadline_at=run.deadline_at, unattended=run.unattended,
            adjudication=adjudication, effective_risk=run.effective_risk,
            execution_identity=ExecutionIdentity.of(run),
            credentials=ExecutorCredentials(mcp_secrets=mcp_secrets),
            pool=pool, model_members=None if members is None else tuple(members),
            summary_model_members=None if summary_members is None else tuple(summary_members),
            credentials_client=self._credentials_client, resolve_client=self._resolve_client,
            persist_drained_events=persist_drained_events,
            run_context=ExecutorRunContext(
                tenant_id=run.tenant_id, run_id=run.id, conversation_id=run.conversation_id,
                user_id=run.user_id, delivery_route=delivery_route_of(run.channel_json),
                entry_channel=entry_channel_of(run.channel_json), entry_id=entry_id_of(run.channel_json),
                submission_id=submission_id, memory_resume_ref=memory_resume_ref, task_family=run.task_family,
            ),
        )
        return await self._executor_factory(await self._restore_request(run, request, history, policy_json))

    async def _restore_request(
        self, run: RunRecord, request: ExecutorRequest, history: LoadedHistory | None,
        policy_json: Mapping[str, object] | None,
    ) -> ExecutorRequest:
        from muad_agent_core.tools.result_budget import derive_tool_result_budget

        from .async_tools.materialization import materialize_local_round
        from .attachments.tool_results import ArtifactResultWriter
        from .execution_checkpoint import execution_checkpoint

        delayed: dict[uuid.UUID, dict[str, Any]] = {}
        previous: dict[str, object] | None = {} if run.execution_epoch > 1 else None
        skill_recovery = SkillRecovery()
        factory = get_session_factory()
        async with factory() as session:
            progress, raw_port, async_policy = await execution_checkpoint(
                factory, run, delayed=delayed, policy_json=policy_json, skills=skill_recovery,
                previous_attribution=previous, read_session=session,
            )
            # 物化涉及文件和独立写事务，先归还读连接，再按已提交的结果装配历史。
            restored: dict[str, str] = {}
            if delayed:
                await session.rollback()
                restored = await materialize_local_round(
                    factory, run, delayed, ArtifactResultWriter(self._artifact_root),
                    derive_tool_result_budget(request.compaction), MAX_INLINE_RESULT_BYTES,
                )
            history = await self._restored_history(
                run, history, progress, request.compaction, delayed.keys(), read_session=session,
            )
        skill_context = (
            await self._context_builder.load_skill_context(
                tenant_id=run.tenant_id, conversation_id=run.conversation_id,
                run_id=run.id, restoring=delayed.keys(), skills=skill_recovery,
            )
            if run.execution_epoch > 1 else ActiveSkillContext()
        )
        messages = skill_context.merge(history.messages)
        grace_sec = self._settings.local_skill_pressure_grace_ms / 1000
        return replace(
            request, history=_restore_delayed_messages(messages, restored, delayed) if restored else messages,
            has_inbound_attachments=request.has_inbound_attachments or history.has_inbound_attachments,
            active_skills=skill_context.keys, previous_attribution=previous,
            run_context=self._restored_run_context(run, request.run_context, skill_recovery),
            covered_seq=history.covered_seq, material_scan_end_seq=history.material_scan_end_seq,
            head_end_seq=history.head_end_seq, earlier_records=history.earlier_records,
            inline_window=InlineSkillWindow(self._supervisor, grace_sec),
            checkpoint=progress, runtime_events=flushable_event_port(raw_port),
            event_batch_size=async_policy.event_batch_size, parallel_limit=async_policy.parallel_limit,
        )

    def _restored_run_context(
        self, run: RunRecord, context: ExecutorRunContext | None, skills: SkillRecovery,
    ) -> ExecutorRunContext | None:
        self._replayed_family = None
        if skills.first_family is None or context is None:
            return context
        self._replayed_family = (ExecutionIdentity.of(run), skills.first_family)
        return replace(context, task_family=skills.first_family)

    async def _restored_history(
        self,
        run: RunRecord,
        history: LoadedHistory | None,
        progress: RunnerCheckpoint,
        compaction: CompactionSettings | None,
        restoring: Collection[uuid.UUID],
        *, read_session: AsyncSession | None = None,
    ) -> LoadedHistory:
        if run.execution_epoch > 1 or history is None:
            budget = compaction or default_compaction_settings()
            history = await self._context_builder.load_history(
                tenant_id=run.tenant_id, conversation_id=run.conversation_id, user_id=run.user_id,
                budget_tokens=budget.history_budget_tokens, current_message_id=run.input_message_id,
                unconsumed_run_id=run.id, consumed_event_seq=progress.consumed_event_seq,
                restoring=restoring, read_session=read_session,
            )
        # A trimmed history must not re-enable host commands in a conversation with uploads.
        if history.has_inbound_attachments or self._settings.sandbox_mode != "dev-unsafe":
            return history
        if await _conversation_has_uploads(read_session or self._session, run):
            return replace(history, has_inbound_attachments=True)
        return history

    async def _stream_run(
        self,
        *,
        run: RunRecord,
        agent: ResolvedAgent,
        model: ResolvedModel,
        skills: Sequence[ResolvedSkill],
        mcp_servers: Sequence[ResolvedMcpServer],
        mcp_secrets: dict[str, str],
        history: LoadedHistory | Sequence[ModelMessage] | None = None,
        history_loader: Callable[[], Awaitable[LoadedHistory]] | None = None,
        submission_id: uuid.UUID,
        resumed: bool,
        policy_json: Mapping[str, object] | None = None,
        compaction: CompactionSettings | None = None,
        execution: ExecutionDefaults | None = None,
        summary_model: ResolvedModel | None = None,
        current_text: str | None = None,
        current_attachments: tuple[PersistedAttachment, ...] | None = None,
        pool: PoolExecutionPolicy | None = None,
        members: Sequence[MemberRef] | None = None,
        summary_members: Sequence[MemberRef] | None = None,
        adjudication: AdjudicationSettings | None = None,
        start_event: ExecutorEvent | None = None,
        start_committed: bool = False,
        heartbeat_task: asyncio.Task[None] | None = None,
        lifecycle: ExecutionLifecycle | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        # 租约心跳必须覆盖**领取后的全部准备阶段**（history/凭据/executor 构建），不能只在
        # 执行器循环里：100 用户实测准备阶段可超过 30s lease，Reaper 会把仍在准备的 Run 判成
        # RUN_ABANDONED。心跳与执行器分离后，准备再慢也不会失约。
        active = lifecycle or current_execution_lifecycle() or ExecutionLifecycle()
        token = bind_execution_lifecycle(active)
        control_coordinator = run_tick_coordinator()
        control_coordinator.register(
            run,
            hint_store=self._cancel_hints,
            lease_sec=self._settings.run_lease_sec,
        )
        owns_heartbeat = heartbeat_task is None
        heartbeat = heartbeat_task or asyncio.create_task(
            cast(
                Coroutine[Any, Any, None],
                self._renew_lease_loop(
                    run, lifecycle=active, execution_task=asyncio.current_task()
                ),
            )
        )
        try:
            if history_loader is not None:
                with db_stage("turn:history"):
                    history = await history_loader()
            elif history is not None and not isinstance(history, LoadedHistory):
                history = LoadedHistory(messages=tuple(history))
            # 新建直领的 RUN_CREATED 已随受理提交，后台只驱动执行，客户端从事件表回放。
            if start_event is None and not start_committed:
                with db_stage("turn:start"):
                    start_event = await self._start_segment_event(run, submission_id, resumed)
            if start_event is not None:
                yield start_event
            try:
                draft_resolution = await resolve_draft_action(
                    get_session_factory,
                    tenant_id=run.tenant_id,
                    conversation_id=run.conversation_id,
                    run_id=run.id,
                    submission_id=submission_id,
                    input_text=run.input_text if current_text is None else current_text,
                    input_message_id=run.input_message_id,
                    channel=entry_channel_of(run.channel_json),
                    route=delivery_route_of(run.channel_json),
                )
            except SQLAlchemyError as exc:
                yield await self._timed_finalize(
                    self._finalize_failed(run, submission_id, exc, agent_key=agent.key)
                )
                return
            if draft_resolution.preview_blocked:
                text = activity_messages(current_locale()).fixed("schedule_draft_preview_blocked")
                yield await self._timed_finalize(
                    self._finalize_run(run, submission_id, text, agent_key=agent.key)
                )
                return
            with db_stage("turn:resume"):
                resume = await resume_decision(get_session_factory(), run, submission_id=submission_id)

            async def build() -> RunExecutor:
                with db_stage("turn:build"):
                    return await self._build_executor(
                        run,
                        agent,
                        model,
                        skills,
                        mcp_servers,
                        mcp_secrets,
                        history,
                        policy_json=policy_json,
                        compaction=compaction,
                        execution=execution,
                        summary_model=summary_model,
                        current_text=current_text,
                        current_attachments=current_attachments,
                        submission_id=submission_id,
                        draft_action=draft_resolution.authorization,
                        memory_resume_ref=resume.reference,
                        resume_hint=resume.hint,
                        pool=pool,
                        members=members,
                        summary_members=summary_members,
                        adjudication=adjudication,
                    )

            with db_stage("turn:segment"):
                result = await self._run_segment(run, submission_id, agent.key, build)
            if result is not None:
                terminal = await self._finish_segment(run, submission_id, agent.key, result)
                if terminal is not None:
                    yield terminal
        finally:
            try:
                if owns_heartbeat:
                    await active.stop_heartbeat(heartbeat)
            finally:
                control_coordinator.unregister(run.id)
                reset_execution_lifecycle(token)

    async def _start_segment_event(
        self, run: RunRecord, submission_id: uuid.UUID, resumed: bool
    ) -> ExecutorEvent:
        async with get_session_factory()() as session:
            _, existing, _ = await read_segment_start(session, run, submission_id)
            if existing is not None:
                return existing
        return await self._persist_event(
            run,
            submission_id,
            RUN_CREATED_EVENT,
            {"conversation_id": str(run.conversation_id), "resumed": resumed, "trace_id": run.trace_id},
            flush_now=True,
        )

    async def _run_segment(
        self,
        run: RunRecord,
        submission_id: uuid.UUID,
        agent_key: str,
        build: Callable[[], Awaitable[RunExecutor]],
    ) -> SegmentResult | None:
        # 租约心跳已由 `_stream_run` 在准备阶段之前启动并覆盖到这里；这里只负责执行。
        try:
            return cast(
                SegmentResult | None,
                await self._consume_executor(run, submission_id, await build()),
            )
        except (ExecutionLeaseLost, SourceCancellationRequested, SourceLeaseEnded) as exc:
            return await self._lease_lost_segment(run, exc)
        except SourceDeadlineReached as exc:
            return SegmentResult(failure=RunnerDeadlineExceeded(str(exc)))
        except asyncio.CancelledError:
            lifecycle = current_execution_lifecycle()
            if lifecycle is not None and (
                lifecycle.stop_reason is not None or lifecycle.protected_from_heartbeat_loss
            ):
                raise
            await self._finalize_failed(
                run, submission_id, RunnerShutdown("runtime shutdown"), agent_key=agent_key
            )
            raise
        except Exception as exc:
            logger.exception(
                "run_segment_failed",
                extra={
                    "run_id": str(run.id),
                    "exception_type": type(exc).__name__,
                },
            )
            return SegmentResult(
                failure=exc,
                snapshot=getattr(exc, "termination", None),
            )

    async def _lease_lost_segment(
        self, run: RunRecord, exc: Exception
    ) -> SegmentResult | None:
        # 任期仍有效才能收尾；真正失权后只能由维护回收方写终态。
        async with get_session_factory()() as session:
            current = await session.scalar(sa.select(RunRecord).where(RunRecord.id == run.id))
            if current is None:
                return None
            if not (current.cancel_requested or isinstance(exc, SourceLeaseEnded)):
                return None
            try:
                ensure_execution(current, ExecutionIdentity.of(run), await database_now(session))
            except ExecutionLeaseLost:
                logger.debug("run_segment_owner_unavailable", extra={"run_id": str(run.id)})
                return None
            return SegmentResult(
                failure=None if current.cancel_requested else exc,
                terminal_seen=False,
            )

    @db_stage_scope("turn")
    async def _consume_executor(
        self, run: RunRecord, submission_id: uuid.UUID, executor: RunExecutor
    ) -> SegmentResult:
        text, outcome = "", AgentRunStatus.COMPLETED
        terminal_seen = preview_published = False
        attempt = None
        snapshot: TerminationSnapshot | None = None
        receipt_text = ""
        timing = _ConsumeTiming(time.monotonic())
        pending_group: list[ExecutorEvent] = []
        try:
            async with aclosing(executor.run()) as events:
                async for event in events:
                    _check_event_boundary(pending_group, event)
                    if event.type in ("assistant.turn", "tool.started", "tool.completed"):
                        _track_dispatch(event)
                    is_first_delta = timing.observe(run, event.type)
                    if event.type == "runner.outcome":
                        outcome = AgentRunStatus(event.data["status"])
                        text = str(event.data.get("final_text", text))
                        snapshot = TerminationSnapshot.from_payload(event.data.get("termination"))
                        receipt_text = str(event.data.get("receipt_text") or "")
                        preview_published = event.data.get("preview_published") is True
                        attempt = event.data.get("call_attempt_id")
                        terminal_seen = True
                        continue
                    if event.type == "message.delta":
                        text += str(event.data.get("delta", ""))
                    if event.group_id is not None:
                        pending_group.append(event)
                        if event.group_last:
                            write_group = self._persist_event_group(run, submission_id, pending_group)
                            await timing.persist(write_group)
                            pending_group = []
                    elif event.seq is None:
                        write = self._persist_event(
                            run, submission_id, event.type, event.data, flush_now=is_first_delta
                        )
                        await timing.persist(write)
                if pending_group:
                    raise AppError(ErrorCode.RUN_EVENT_PERSISTENCE_FAILED)
        finally:
            timing.finish()
        return SegmentResult(
            outcome, text, terminal_seen=terminal_seen, snapshot=snapshot,
            receipt_text=receipt_text, preview_published=preview_published,
            call_attempt_id=uuid.UUID(attempt) if attempt else None,
        )

    async def _timed_finalize(self, finalize: Awaitable[ExecutorEvent]) -> ExecutorEvent:
        """终态收尾计时：终态事件/通知/记忆入队的整段事务耗时（容量诊断，成功失败都记）。"""
        started = time.monotonic()
        try:
            return await finalize
        finally:
            record_latency(RUN_FINALIZE_SECONDS, time.monotonic() - started)

    @staticmethod
    def _segment_failure(result: SegmentResult) -> Exception | None:
        if result.failure is not None:
            return result.failure
        if result.outcome == AgentRunStatus.BUDGET_EXCEEDED:
            return RunnerBudgetExceeded("frozen budget exhausted")
        if result.outcome == AgentRunStatus.NO_PROGRESS:
            return RunnerNoProgress("identical tool failures reached the configured limit")
        if result.outcome == AgentRunStatus.TOOL_FAILURE:
            return RunnerToolFailureUnresolved("tool failure remained unresolved")
        if (
            result.outcome == AgentRunStatus.COMPLETED and not result.preview_published
            and result.terminal_seen and not result.final_text.strip() and not result.receipt_text.strip()
        ):
            return RunnerEmptyReply("empty reply")
        return None

    async def _finish_segment(
        self, run: RunRecord, submission_id: uuid.UUID, agent_key: str, result: SegmentResult
    ) -> ExecutorEvent | None:
        lifecycle = current_execution_lifecycle()
        if lifecycle is not None and lifecycle.stop_reason is not None:
            return None
        failure = self._segment_failure(result)
        if failure is not None:
            return await self._timed_finalize(
                self._finalize_failed(
                    run, submission_id, failure, agent_key=agent_key, snapshot=result.snapshot,
                )
            )
        if result.outcome in (AgentRunStatus.WAITING_TOOL, AgentRunStatus.WAITING_INPUT):
            return None
        if result.preview_published and result.outcome == AgentRunStatus.COMPLETED:
            # None 表示本轮的助手消息及出站意图均已由预览事务持久化。
            return await self._timed_finalize(
                self._finalize_run(run, submission_id, None, agent_key=agent_key)
            )
        final_text = (
            result.final_text if result.final_text.strip() else result.receipt_text
        )
        # 取消时流式正文只作为 message.delta 存在、从未落为消息，而公开历史只投影
        # USER_MESSAGE/ASSISTANT_MESSAGE；把已生成正文带给收尾，取消分支据此补一条消息，
        # 否则刷新后半截回答整体消失。预览事务已落库时不再补，避免重复气泡。
        # 范围：仅"执行器正常返回后才确认取消"；执行器抛错或租约丢失走 _finalize_failed，
        # 那里的正文由已落事件重建，不在这里补。
        settled_text = result.final_text.strip()
        partial_text = settled_text if settled_text and not result.preview_published else None
        if result.outcome == AgentRunStatus.COMPLETED:
            final_text = await self._apply_final_media(run, final_text)
            final_text = await self._drop_repeated_preview(run, final_text)
            if result.snapshot is not None and result.snapshot.failure_state.failure_pending:
                final_text = await self._append_pending_failure(
                    run, result.snapshot, final_text, submission_id=submission_id
                )
        return await self._timed_finalize(
            self._finalize_run(
                run,
                submission_id,
                final_text,
                agent_key=agent_key,
                partial_text=partial_text,
                call_attempt_id=result.call_attempt_id,
            )
        )

    async def _append_pending_failure(
        self, run: RunRecord, snapshot: TerminationSnapshot, final_text: str, *, submission_id: uuid.UUID,
    ) -> str:
        """正常完成时仍有未解决失败：宿主补一段确定性说明，不信任模型一定会写。"""
        facts = build_finalization_facts(error_code=None, snapshot=snapshot)
        async with get_session_factory()() as session:
            locale = await submission_reply_locale(session, run, submission_id)
        disclosure = render_pending_failure(facts, locale=locale)
        if not disclosure or disclosure in final_text:
            return final_text
        base = final_text.rstrip()
        return f"{base}\n\n{disclosure}" if base else disclosure

    async def _wake_tail(
        self,
        tenant_id: str,
        conversation_id: uuid.UUID,
        *,
        state_change: bool = False,
        committed_delta: CanonicalEvent | None = None,
    ) -> None:
        """提交后唤醒（ADR-02）：已提交正文仅供本进程复用，跨进程只发轻量提示。

        `state_change` 只用于真正改变 Run 状态/可答状态的提交；普通流事件不唤醒受理等待者。
        提示丢失/Redis 故障只退化为超时补查，绝不改变写入结果，也不向上抛。
        """
        await self._tail_hub.publish(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            state_change=state_change,
            committed_delta=committed_delta,
        )

    async def _persist_event(
        self,
        run: RunRecord,
        submission_id: uuid.UUID,
        sse_type: str,
        data: dict[str, Any],
        *,
        flush_now: bool = False,
    ) -> ExecutorEvent:
        """提交一条 canonical 事件：交给进程级 batcher 跨 Run 合并，Future 在 COMMIT 后返回 seq。"""
        tenant_id = run.tenant_id
        conversation_id = run.conversation_id
        entry = EventBatchEntry(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            run_id=run.id,
            identity=ExecutionIdentity.of(run),
            event_type=STREAM_BUSINESS_TYPES.get(sse_type, sse_type),
            payload=data,
            submission_id=submission_id,
            stream_type=sse_type,
            artifact_id=_event_artifact_id(data),
            flush_now=flush_now,
            on_commit=lambda delta: self._wake_tail(tenant_id, conversation_id, committed_delta=delta),
        )
        try:
            seq = await get_event_batcher(get_session_factory).submit(entry)
            if type(seq) is not int or seq < 1:
                raise AppError(ErrorCode.RUN_EVENT_PERSISTENCE_FAILED)
        except SQLAlchemyError as exc:
            raise AppError(
                ErrorCode.RUN_EVENT_PERSISTENCE_FAILED, data={"event_type": entry.event_type},
            ) from exc
        return ExecutorEvent(type=sse_type, data=data, seq=int(seq), timestamp=_utcnow().isoformat())

    async def _persist_event_group(
        self,
        run: RunRecord,
        submission_id: uuid.UUID | None,
        events: Sequence[ExecutorEvent],
    ) -> None:
        """把一批边界事件作为一个原子组提交（同事务锁源、连续 seq、一次唤醒）。"""
        if not events:
            return
        tenant_id = run.tenant_id
        conversation_id = run.conversation_id
        identity = ExecutionIdentity.of(run)
        entries = tuple(
            EventBatchEntry(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                run_id=run.id,
                identity=identity,
                event_type=STREAM_BUSINESS_TYPES.get(event.type, event.type),
                payload=event.data,
                submission_id=submission_id,
                stream_type=event.type,
                artifact_id=_event_artifact_id(event.data),
                on_commit=lambda delta: self._wake_tail(tenant_id, conversation_id, committed_delta=delta),
            )
            for event in events
        )
        try:
            seqs = await get_event_batcher(get_session_factory).submit_group(entries)
        except SQLAlchemyError as exc:
            raise AppError(
                ErrorCode.RUN_EVENT_PERSISTENCE_FAILED,
                data={"event_type": entries[-1].event_type},
            ) from exc
        if not confirmed_event_group(seqs, len(entries)):
            raise AppError(
                ErrorCode.RUN_EVENT_PERSISTENCE_FAILED,
                data={"event_type": entries[-1].event_type},
            )

    async def _lock_terminal_source(
        self,
        session: AsyncSession,
        run: RunRecord,
        *,
        map_missing_to_not_found: bool,
    ) -> tuple[RunRecord, datetime, ExecutionIdentity] | ExecutorEvent:
        from .tool_result_receipts import lock_run_source

        try:
            row, _ = await lock_run_source(
                session, run.tenant_id, run, with_continuation=False
            )
        except AppError as exc:
            if map_missing_to_not_found and exc.code == ErrorCode.TOOL_RESULT_BINDING_MISMATCH:
                raise AppError(ErrorCode.COMMON_NOT_FOUND) from exc
            raise
        if row.status in TERMINAL_RUN_STATUSES:
            return await self._terminal_event(session, row)
        identity = ExecutionIdentity.of(run)
        now = await database_now(session)
        ensure_execution(row, identity, now)
        return row, now, identity

    async def _apply_terminal_run_update(
        self,
        session: AsyncSession,
        *,
        identity: ExecutionIdentity,
        target: RunStatus,
        now: datetime,
        extra_values: Mapping[str, Any] | None = None,
    ) -> uuid.UUID | None:
        values: dict[str, Any] = {
            "status": target,
            "end_time": now,
            "update_time": now,
            "lease_owner": None,
            "lease_until": None,
            "queue_stage": None,
            "admission_released_at": sa.func.coalesce(RunRecord.admission_released_at, now),
        }
        if extra_values:
            values.update(extra_values)
        updated = await session.execute(
            sa.update(RunRecord)
            .where(
                RunRecord.id == identity.run_id,
                RunRecord.tenant_id == identity.tenant_id,
                RunRecord.is_deleted.is_(False),
                RunRecord.status == RunStatus.RUNNING,
                RunRecord.lease_owner == identity.owner,
                RunRecord.execution_epoch == identity.epoch,
                RunRecord.lease_until > sa.func.statement_timestamp(),
                (
                    RunRecord.deadline_at.is_(None)
                    | (RunRecord.deadline_at > sa.func.statement_timestamp())
                ),
            )
            .values(**values)
            .returning(RunRecord.id)
        )
        return updated.scalar_one_or_none()

    async def _resolve_terminal_update_miss(
        self, session: AsyncSession, run: RunRecord
    ) -> ExecutorEvent:
        await session.rollback()
        fresh = await session.scalar(
            sa.select(RunRecord).where(
                RunRecord.id == run.id,
                RunRecord.tenant_id == run.tenant_id,
                RunRecord.is_deleted.is_(False),
            )
        )
        if fresh is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        if fresh.status in TERMINAL_RUN_STATUSES:
            return await self._terminal_event(session, fresh)
        raise ExecutionLeaseLost(
            "terminal update rejected: lease, owner, epoch or deadline changed"
        )

    async def _finalize_run(
        self,
        run: RunRecord,
        submission_id: uuid.UUID,
        final_text: str | None,
        *,
        agent_key: str,
        partial_text: str | None = None,
        call_attempt_id: uuid.UUID | None = None,
    ) -> ExecutorEvent:
        lifecycle = await self._begin_terminal_intent()
        # 只有携带 partial_text 才传关键字：既有测试桩
        # `(self, run, submission_id, final_text, *, agent_key, call_attempt_id)` 形状保持不变。
        partial_kwargs = {} if partial_text is None else {"partial_text": partial_text}
        commit: _TerminalCommit = await run_terminal_once_with_fast_retry(
            lambda: self._finalize_run_once(
                run,
                submission_id,
                final_text,
                agent_key=agent_key,
                call_attempt_id=call_attempt_id,
                **partial_kwargs,
            ),
            run_id=run.id,
            operation_name="run_completed",
        )
        if lifecycle is not None:
            lifecycle.mark_terminal_committed()
        await self._complete_terminal_commit(run, commit, agent_key=agent_key)
        return commit.event

    async def _begin_terminal_intent(self) -> ExecutionLifecycle | None:
        lifecycle = current_execution_lifecycle()
        if lifecycle is not None:
            if lifecycle.stop_reason is not None:
                raise ExecutionLeaseLost("execution stopped; terminal settlement skipped")
            if not lifecycle.claim_terminal_intent():
                raise ExecutionLeaseLost("terminal settlement already attempted for this epoch")
        return lifecycle

    def _replayed_commit(self, event: ExecutorEvent) -> _TerminalCommit:
        target = RunStatus.FAILED
        if event.type == RUN_COMPLETED_EVENT:
            status = event.data.get("status")
            target = RunStatus(str(status)) if status in {"COMPLETED", "CANCELLED"} else RunStatus.COMPLETED
        return _TerminalCommit(event=event, target=target, wake=False, record_metric=False)

    async def _complete_terminal_commit(
        self, run: RunRecord, commit: _TerminalCommit, *, agent_key: str
    ) -> None:
        if commit.receipt is not None and commit.receipt.created:
            await self._bounded_post_commit(
                run,
                "notification",
                self._publish_terminal_notification(run, commit.receipt),
            )
        if commit.wake:
            await self._bounded_post_commit(
                run,
                "wake",
                self._wake_tail(run.tenant_id, run.conversation_id, state_change=True),
            )
        if commit.record_metric:
            record_outcome(AGENT_RUNS_METRIC, str(commit.target), {"agent": agent_key})

    async def _bounded_post_commit(
        self, run: RunRecord, stage: str, operation: Awaitable[None]
    ) -> None:
        try:
            await asyncio.wait_for(operation, timeout=_POST_COMMIT_NOTICE_BUDGET_SEC)
        except Exception as exc:  # noqa: BLE001 - 提交后提示失败不得改变终态
            if stage == "notification":
                invalidate_notifications(run.tenant_id, run.user_id)
            record_counter(RUN_POST_COMMIT_NOTICE_FAILURES_TOTAL)
            logger.warning(
                "run_post_commit_notice_failed",
                extra={
                    "run_id": str(run.id),
                    "stage": stage,
                    "error_type": type(exc).__name__,
                },
            )

    async def _publish_terminal_notification(
        self, run: RunRecord, receipt: RunNotificationReceipt
    ) -> None:
        await get_notification_publisher().publish(
            tenant_id=run.tenant_id,
            user_id=run.user_id,
            notification_id=receipt.id,
            seq=receipt.seq,
            notification={
                "id": str(receipt.id),
                "seq": receipt.seq,
                "entry_id": str(receipt.entry_id),
                "agent_id": str(run.agent_id),
                "conversation_id": str(receipt.conversation_id),
                "run_id": str(receipt.run_id),
                "task_id": None if receipt.task_id is None else str(receipt.task_id),
                "event_id": None if receipt.event_id is None else str(receipt.event_id),
                "kind": receipt.kind,
                "summary": KIND_SUMMARIES[cast(NotificationKind, receipt.kind)],
                "attachments": [],
                "created_at": receipt.created_at.isoformat(),
                "read_at": None,
            },
        )

    @db_stage_scope("finalize")
    async def _finalize_run_once(
        self,
        run: RunRecord,
        submission_id: uuid.UUID,
        final_text: str | None,
        *,
        agent_key: str,
        partial_text: str | None = None,
        call_attempt_id: uuid.UUID | None = None,
    ) -> _TerminalCommit:
        async with get_session_factory()() as session:
            claim = await self._lock_terminal_source(
                session, run, map_missing_to_not_found=True
            )
            if isinstance(claim, ExecutorEvent):
                return self._replayed_commit(claim)
            row, now, identity = claim
            return await self._finalize_run_in_session(
                session,
                run=run,
                row=row,
                now=now,
                identity=identity,
                submission_id=submission_id,
                final_text=final_text,
                partial_text=partial_text,
                call_attempt_id=call_attempt_id,
            )

    async def _finalize_run_in_session(
        self,
        session: AsyncSession,
        *,
        run: RunRecord,
        row: RunRecord,
        now: datetime,
        identity: ExecutionIdentity,
        submission_id: uuid.UUID,
        final_text: str | None,
        partial_text: str | None = None,
        call_attempt_id: uuid.UUID | None = None,
    ) -> _TerminalCommit:
        applied = await self._apply_success_terminal_row(
            session, run=run, row=row, now=now, identity=identity, submission_id=submission_id
        )
        if isinstance(applied, _TerminalCommit):
            return applied
        target, locale = applied
        seq, payload, terminal_event_id = await self._append_success_terminal(
            session,
            row=row,
            target=target,
            now=now,
            locale=locale,
            final_text=final_text, call_attempt_id=call_attempt_id,
            submission_id=submission_id,
            partial_text=partial_text,
        )
        await self._submissions.finalize_in(
            session,
            submission_id,
            status=SUBMISSION_CLOSED,
            last_seq=seq,
            terminal_result_json=_terminal_status(target),
            now=now,
        )
        receipt = await self._write_success_notification(
            session, row=row, target=target, terminal_event_id=terminal_event_id,
            already_published=final_text is None and not row.cancel_requested,
        )
        if target == RunStatus.COMPLETED:
            from .memory_job_enqueue import enqueue_completed

            await enqueue_completed(session, row, through_seq=seq)
        await session.commit()
        event = _executor_terminal_event(RUN_COMPLETED_EVENT, payload, seq)
        return _TerminalCommit(event=event, target=target, receipt=receipt)

    async def _apply_success_terminal_row(
        self,
        session: AsyncSession,
        *,
        run: RunRecord,
        row: RunRecord,
        now: datetime,
        identity: ExecutionIdentity,
        submission_id: uuid.UUID,
    ) -> tuple[RunStatus, str | None] | _TerminalCommit:
        from .async_tools.operations import cancel_operations

        cancelled = row.cancel_requested
        locale = await submission_reply_locale(session, row, submission_id) if cancelled else None
        if cancelled:
            await cancel_operations(session, row, now=now)
        target = RunStatus.CANCELLED if cancelled else RunStatus.COMPLETED
        # Only a committed success in this execution's replay is final. New calls can
        # still change the agent fallback, so derive it at settlement as before.
        replayed = self._replayed_family
        task_family = (
            replayed[1] if replayed is not None and replayed[0] == identity
            else await read_run_task_family(session, row)
        )
        release_needed = row.admission_released_at is None
        updated_id = await self._apply_terminal_run_update(
            session,
            identity=identity,
            target=target,
            now=now,
            extra_values={"task_family": task_family} if row.task_family != task_family else None,
        )
        if updated_id is None:
            missed = await self._resolve_terminal_update_miss(session, run)
            return self._replayed_commit(missed)
        if release_needed:
            await release_admission_in(session, run=row, terminal_released=True)
        return target, locale

    async def _append_success_terminal(
        self,
        session: AsyncSession,
        *,
        row: RunRecord,
        target: RunStatus,
        now: datetime,
        locale: str | None,
        final_text: str | None,
        submission_id: uuid.UUID,
        partial_text: str | None = None,
        call_attempt_id: uuid.UUID | None = None,
    ) -> tuple[int, dict[str, Any], uuid.UUID]:
        cancelled = target == RunStatus.CANCELLED
        terminal_event_id = uuid.uuid4()
        entries: list[EventAppend] = []
        if final_text is None and not cancelled:
            payload: dict[str, Any] = {"status": str(target), "final_text": ""}
        else:
            assistant_payload, payload = await self._success_payloads(
                session, row=row, target=target, cancelled=cancelled,
                locale=locale, final_text=final_text or "",
            )
            if not cancelled and call_attempt_id:
                assistant_payload["call_attempt_id"] = str(call_attempt_id)
            if cancelled and partial_text:
                # 取消 run 的正文只以 message.delta 存在、从未落为消息；公开历史只投影
                # USER_MESSAGE/ASSISTANT_MESSAGE，缺这一条会让半截回答刷新后消失。
                # CANCEL 事件与固定"已停止"文案保持不变（CANCEL 不参与公开消息投影，
                # 所以取消终态是两条事件：这条正文消息 + CANCEL；正文消息不带 attachments）。
                entries.append(EventAppend(
                    tenant_id=row.tenant_id, conversation_id=row.conversation_id, run_id=row.id,
                    event_type=ASSISTANT_MESSAGE_EVENT, payload={"text": partial_text},
                    submission_id=submission_id,
                ))
            entries.append(EventAppend(
                tenant_id=row.tenant_id, conversation_id=row.conversation_id, run_id=row.id,
                event_type=CANCEL_EVENT if cancelled else ASSISTANT_MESSAGE_EVENT,
                payload=assistant_payload, submission_id=submission_id,
            ))
        entries.append(EventAppend(
            tenant_id=row.tenant_id, conversation_id=row.conversation_id, run_id=row.id,
            event_type="RUN_COMPLETED", payload=payload, submission_id=submission_id,
            stream_type=RUN_COMPLETED_EVENT, event_id=terminal_event_id,
        ))
        seqs = await EventWriter(session, allow_deleted_conversation=cancelled).append_many(
            entries, last_message_at=now if target == RunStatus.COMPLETED else None,
        )
        return int(seqs[-1]), payload, terminal_event_id

    async def _success_payloads(
        self,
        session: AsyncSession,
        *,
        row: RunRecord,
        target: RunStatus,
        cancelled: bool,
        locale: str | None,
        final_text: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        cancelled_text = (
            render_cancelled(locale=locale, run_id=str(row.id)) if cancelled else ""
        )
        assistant_payload: dict[str, Any] = (
            {"reason": "cancelled", "final_text": cancelled_text}
            if cancelled
            else {"text": final_text}
        )
        if not cancelled:
            attachments = await self._run_output_attachments(
                session, tenant_id=row.tenant_id, run_id=row.id
            )
            if attachments:
                assistant_payload["attachments"] = attachments
        payload: dict[str, Any] = {
            "status": str(target),
            "final_text": cancelled_text if cancelled else final_text,
        }
        if cancelled:
            payload["reason"] = "cancelled"
        return assistant_payload, payload

    async def _write_success_notification(
        self,
        session: AsyncSession,
        *,
        row: RunRecord,
        target: RunStatus,
        terminal_event_id: uuid.UUID,
        already_published: bool,
    ) -> RunNotificationReceipt | None:
        detached = (
            not already_published
            and target == RunStatus.COMPLETED
            and await _submitted_detached_task(session, row)
        )
        return await write_run_notification(
            session,
            run=row,
            kind=KIND_RUN_COMPLETED,
            delivery_key=run_terminal_key(row.id),
            event_id=terminal_event_id,
            push_messages=not already_published and not detached,
            publish_inline=True,
        )

    async def _finalization_facts(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        run_id: uuid.UUID,
        error_code: str | None,
        snapshot: TerminationSnapshot | None,
    ) -> FinalizationFacts:
        """读取本 Run 的审计事实并构建 facts；读取失败标记 UNKNOWN，不伪造「无失败」。"""
        rows: Sequence[RowMapping] = ()
        # Success and budget-only finalization never reads failure controls. Keep the
        # hot/long-run query identical to the baseline and pay for controls only on a
        # run that actually stopped on an unresolved tool failure.
        include_control = snapshot is not None and snapshot.reason in {
            TerminationReason.NO_PROGRESS,
            TerminationReason.TOOL_FAILURE,
        }
        columns: list[Any] = [
            ToolCallAudit.tool_name,
            ToolCallAudit.tool_call_id,
            ToolCallAudit.status,
            ToolCallAudit.business_status,
            ToolCallAudit.failure_layer,
            ToolCallAudit.error_code,
            ToolCallAudit.exit_code,
            ToolCallAudit.output_truncated,
            ToolCallAudit.evidence_preview,
        ]
        if include_control:
            columns.extend(
                [
                    ToolCallAudit.retryable,
                    ToolCallAudit.retry_disposition,
                    ToolCallAudit.agent_disposition,
                    ToolCallAudit.diagnostic_json,
                ]
            )
        columns.append(ToolCallAudit.start_time)
        try:
            async with session.begin_nested():
                rows = (
                    await session.execute(
                        sa.select(*columns)
                        .where(
                            ToolCallAudit.tenant_id == tenant_id,
                            ToolCallAudit.run_id == run_id,
                            ToolCallAudit.is_deleted.is_(False),
                        )
                        .order_by(ToolCallAudit.start_time, ToolCallAudit.create_time)
                    )
                ).mappings().all()
        except SQLAlchemyError:
            logger.exception(
                "finalization_audit_read_failed",
                extra={"tenant_id": tenant_id, "run_id": str(run_id)},
            )
            facts = build_finalization_facts(error_code=error_code, snapshot=snapshot)
            return replace(
                facts,
                evidence_status=EvidenceStatus.UNKNOWN,
                evidence_incomplete=True,
            )
        records = []
        for row in rows:
            started = row["start_time"]
            records.append(
                tool_call_record(
                    {
                        **row,
                        "occurred_at": started.isoformat() if started is not None else "",
                    }
                )
            )
        return build_finalization_facts(
            error_code=error_code,
            snapshot=snapshot,
            tool_calls=records,
        )

    async def _finalize_failed(
        self,
        run: RunRecord,
        submission_id: uuid.UUID,
        exc: Exception,
        *,
        agent_key: str,
        snapshot: TerminationSnapshot | None = None,
    ) -> ExecutorEvent:
        lifecycle = await self._begin_terminal_intent()
        commit: _TerminalCommit = await run_terminal_once_with_fast_retry(
            lambda: self._finalize_failed_once(
                run,
                submission_id,
                exc,
                agent_key=agent_key,
                snapshot=snapshot,
            ),
            run_id=run.id,
            operation_name="run_failed",
        )
        if lifecycle is not None:
            lifecycle.mark_terminal_committed()
        await self._complete_terminal_commit(run, commit, agent_key=agent_key)
        return commit.event

    async def _finalize_failed_once(
        self,
        run: RunRecord,
        submission_id: uuid.UUID,
        exc: Exception,
        *,
        agent_key: str,
        snapshot: TerminationSnapshot | None = None,
    ) -> _TerminalCommit:
        code = _error_code_for(exc)
        async with get_session_factory()() as session:
            claim = await self._lock_terminal_source(
                session, run, map_missing_to_not_found=False
            )
            if isinstance(claim, ExecutorEvent):
                return self._replayed_commit(claim)
            current, now, identity = claim
            return await self._finalize_failed_in_session(
                session,
                run=run,
                current=current,
                now=now,
                identity=identity,
                submission_id=submission_id,
                code=code,
                snapshot=snapshot,
            )

    async def _finalize_failed_in_session(
        self,
        session: AsyncSession,
        *,
        run: RunRecord,
        current: RunRecord,
        now: datetime,
        identity: ExecutionIdentity,
        submission_id: uuid.UUID,
        code: str,
        snapshot: TerminationSnapshot | None,
    ) -> _TerminalCommit:
        facts, final_text, delta, generation = await self._prepare_failed_terminal(
            session, current=current, now=now, submission_id=submission_id,
            code=code, snapshot=snapshot,
        )
        applied = await self._apply_failed_terminal_row(
            session, run=run, current=current, now=now, identity=identity, code=code
        )
        if applied is not None:
            return applied
        payload = {
            "status": str(RunStatus.FAILED),
            "error_code": code,
            "finalization": facts.to_payload(),
            "final_text": final_text,
        }
        seq, terminal_event_id = await self._append_failed_terminal(
            session,
            current=current,
            payload=payload,
            final_text=final_text,
            delta=delta,
            generation=generation,
            submission_id=submission_id,
        )
        await self._close_failed_terminal(
            session,
            current=current,
            submission_id=submission_id,
            code=code,
            seq=seq,
            terminal_event_id=terminal_event_id,
            now=now,
        )
        await session.commit()
        event = _executor_terminal_event(RUN_FAILED_EVENT, payload, seq)
        return _TerminalCommit(event=event, target=RunStatus.FAILED)

    async def _close_failed_terminal(
        self,
        session: AsyncSession,
        *,
        current: RunRecord,
        submission_id: uuid.UUID,
        code: str,
        seq: int,
        terminal_event_id: uuid.UUID,
        now: datetime,
    ) -> None:
        await self._submissions.finalize_in(
            session,
            submission_id,
            status=SUBMISSION_CLOSED,
            last_seq=seq,
            terminal_result_json={"status": str(RunStatus.FAILED), "error_code": code},
            now=now,
        )
        await write_run_notification(
            session,
            run=current,
            kind=KIND_RUN_COMPLETED,
            delivery_key=run_terminal_key(current.id),
            event_id=terminal_event_id,
            push_messages=True,
        )

    async def _prepare_failed_terminal(
        self,
        session: AsyncSession,
        *,
        current: RunRecord,
        now: datetime,
        submission_id: uuid.UUID,
        code: str,
        snapshot: TerminationSnapshot | None,
    ) -> tuple[FinalizationFacts, str, str, int]:
        from .async_tools.operations import cancel_operations

        await cancel_operations(session, current, now=now)
        facts = await self._finalization_facts(
            session,
            tenant_id=current.tenant_id,
            run_id=current.id,
            error_code=code,
            snapshot=snapshot,
        )
        facts = await with_deadline_write_evidence(session, current, facts)
        final_text, delta, generation = await self._failed_final_text(
            session, current=current, submission_id=submission_id, facts=facts
        )
        return facts, final_text, delta, generation

    async def _apply_failed_terminal_row(
        self,
        session: AsyncSession,
        *,
        run: RunRecord,
        current: RunRecord,
        now: datetime,
        identity: ExecutionIdentity,
        code: str,
    ) -> _TerminalCommit | None:
        release_needed = current.admission_released_at is None
        updated_id = await self._apply_terminal_run_update(
            session,
            identity=identity,
            target=RunStatus.FAILED,
            now=now,
            extra_values={"error_code": code, "error_message": code},
        )
        if updated_id is None:
            missed = await self._resolve_terminal_update_miss(session, run)
            return self._replayed_commit(missed)
        if release_needed:
            await release_admission_in(session, run=current, terminal_released=True)
        return None

    async def _failed_final_text(
        self,
        session: AsyncSession,
        *,
        current: RunRecord,
        submission_id: uuid.UUID,
        facts: FinalizationFacts,
    ) -> tuple[str, str, int]:
        locale = await submission_reply_locale(session, current, submission_id)
        partial, generation = await partial_submission_reply(session, current, submission_id)
        submitted = await _tasks_for_failure_receipt(
            session, current, submission_id, facts.termination.error_code,
        )
        suffix = render_finalization(
            facts, locale=locale, include_technical=False, submitted_task_ids=submitted,
        )
        delta = f"\n\n{suffix}" if partial else suffix
        return partial + delta, delta, generation

    async def _append_failed_terminal(
        self,
        session: AsyncSession,
        *,
        current: RunRecord,
        payload: dict[str, Any],
        final_text: str,
        delta: str,
        generation: int,
        submission_id: uuid.UUID,
    ) -> tuple[int, uuid.UUID]:
        attachments = await self._run_output_attachments(
            session, tenant_id=current.tenant_id, run_id=current.id
        )
        terminal_event_id = uuid.uuid4()
        seqs = await EventWriter(session).append_many(
            [
                EventAppend(
                    tenant_id=current.tenant_id,
                    conversation_id=current.conversation_id,
                    run_id=current.id,
                    event_type="ASSISTANT_MESSAGE",
                    payload={"text": final_text, "attachments": attachments, FAILURE_RECEIPT_KEY: True},
                    submission_id=submission_id,
                ),
                EventAppend(
                    tenant_id=current.tenant_id,
                    conversation_id=current.conversation_id,
                    run_id=current.id,
                    event_type="ASSISTANT_DELTA",
                    stream_type="message.delta",
                    payload={"reply_generation": generation, "delta": delta},
                    submission_id=submission_id,
                ),
                EventAppend(
                    tenant_id=current.tenant_id,
                    conversation_id=current.conversation_id,
                    run_id=current.id,
                    event_type="RUN_FAILED",
                    payload=payload,
                    submission_id=submission_id,
                    stream_type=RUN_FAILED_EVENT,
                    event_id=terminal_event_id,
                ),
            ]
        )
        return int(seqs[-1]), terminal_event_id

    async def _terminal_event(self, session: AsyncSession, run: RunRecord) -> ExecutorEvent:
        """已有终态（并发收尾/Reaper）：返回已持久化的终态事件或按 Run 记录合成。"""
        row = (
            await session.execute(
                sa.select(
                    CanonicalEvent.stream_type,
                    CanonicalEvent.payload_json,
                    CanonicalEvent.seq,
                    CanonicalEvent.create_time,
                )
                .where(
                    CanonicalEvent.tenant_id == run.tenant_id,
                    CanonicalEvent.run_id == run.id,
                    CanonicalEvent.is_deleted.is_(False),
                    CanonicalEvent.stream_type.in_(TERMINAL_STREAM_TYPES),
                )
                .order_by(CanonicalEvent.seq.desc())
                .limit(1)
            )
        ).first()
        if row is not None:
            return ExecutorEvent(
                type=str(row.stream_type),
                data=dict(row.payload_json or {}),
                seq=int(row.seq),
                timestamp=row.create_time.isoformat() if row.create_time else None,
            )
        last_seq = await session.scalar(
            sa.select(Conversation.last_seq).where(
                Conversation.id == run.conversation_id,
                Conversation.tenant_id == run.tenant_id,
                Conversation.is_deleted.is_(False),
            )
        )
        return _synthetic_terminal(run.status, run.error_code, int(last_seq or 0))

    async def _replay_start(self, submission: RunSubmission) -> RunStart:
        """幂等重放：回执带上重放 Run 的**当前**状态与阶段投影，Gateway 不再回读 Run。"""
        if submission.status == SUBMISSION_REJECTED:
            result = submission.terminal_result_json or {}
            code = result.get("code")
            if not isinstance(code, str) or code not in TERMINAL_RUN_ADMISSION_ERRORS:
                raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
            raise ReplayedRunRejection(
                code, message_args=result.get("message_args"), data=result.get("data")
            )
        if submission.run_id is None or submission.conversation_id is None:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        run = await self._load_run(submission.run_id, submission.tenant_id)
        return RunStart(
            run_id=submission.run_id,
            conversation_id=submission.conversation_id,
            resumed=False,
            status=RunStatus(run.status),
            events=self._replay_events(submission),
            execution_status=project_execution_status(run),
        )

    async def _drop_repeated_preview(self, run: RunRecord, text: str) -> str:
        """预览已作为独立消息发布；模型逐字复述时只保留简短的生成回执。

        预览正文由工具侧按同一份卡片渲染并落库，模型拿到的回执里带着预览字段，偶尔会
        整段复述。这里只在正文**逐字等于**本 Run 已发布的预览时替换，不做相似度猜测。
        """
        activity = activity_messages(current_locale())
        titles = (
            activity.fixed("schedule_draft_preview_title"),
            activity.fixed("schedule_draft_preview_title_update"),
        )
        if not text.strip().startswith(titles):
            return text
        async with get_session_factory()() as session:
            published = await session.scalar(
                sa.select(CanonicalEvent.id)
                .where(
                    CanonicalEvent.tenant_id == run.tenant_id,
                    CanonicalEvent.run_id == run.id,
                    CanonicalEvent.event_type == "ASSISTANT_MESSAGE",
                    CanonicalEvent.stream_type == "message.completed",
                    CanonicalEvent.payload_json["draft_id"].astext.isnot(None),
                    CanonicalEvent.payload_json["text"].astext == text,
                    CanonicalEvent.is_deleted.is_(False),
                )
                .limit(1)
            )
        if published is None:
            return text
        return activity.fixed("schedule_draft_preview_sent")

    async def _apply_final_media(self, run: RunRecord, text: str) -> str:
        """只处理最终助手文本；工具/Skill stdout 不经过这里。"""
        settings = self._settings
        layout = workspace_layout_from_settings(settings)
        workspace = layout.workspace_dir(
            tenant_id=run.tenant_id,
            user_id=str(run.user_id),
            agent_id=str(run.agent_id),
        )
        writer = OutputArtifactWriter(
            artifact_root=self._artifact_root,
            session_factory=get_session_factory,
            scope=OutputScope(
                tenant_id=run.tenant_id,
                run_id=run.id,
                conversation_id=run.conversation_id,
                agent_id=run.agent_id,
                user_id=run.user_id,
            ),
        )
        registrar = FinalMediaRegistrar(
            workspace_dir=workspace,
            registrar=SkillOutputArtifactRegistrar(writer),
        )
        return await registrar.apply(text)

    async def _run_output_attachments(
        self, session: AsyncSession, *, tenant_id: str, run_id: uuid.UUID
    ) -> list[dict[str, Any]]:
        """Run 终态消息的附件：单查询取每个逻辑文件最新版本，排除已显式交付的产物。"""
        rows = await session.scalars(
            sa.select(Artifact).from_statement(_RUN_OUTPUT_ATTACHMENTS_SQL),
            {"tenant_id": tenant_id, "run_id": run_id, "artifact_type": OUTPUT_ARTIFACT_TYPE},
        )
        return [attachment_ref(row).model_dump(mode="json") for row in rows]

    def _replay_events(self, submission: RunSubmission) -> AsyncIterator[ExecutorEvent]:
        """重放已持久化事件并接续未结束流；不调用 LLM/Tool，不分配新序号。

        **在调用时就把 ORM 行上的值抄成普通变量**：SSE 路由返回 `StreamingResponse` 前会
        释放请求级 Session（TASK-003 的短 Session），生成器随后才被消费；直接读
        `submission.xxx` 会触发 `DetachedInstanceError`（所有字段都已是过期属性）。
        """
        tenant_id = submission.tenant_id
        conversation_id = submission.conversation_id
        run_id = submission.run_id
        first_seq = submission.first_seq
        return self._replay_events_from_values(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            run_id=run_id,
            first_seq=first_seq,
        )

    async def _replay_events_from_values(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID | None,
        run_id: uuid.UUID | None,
        first_seq: int | None,
    ) -> AsyncIterator[ExecutorEvent]:
        if conversation_id is None or run_id is None:
            return
        async for event in self._tail_events(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            run_id=run_id,
            after_seq=(first_seq or 1) - 1,
        ):
            yield event

    def _submission_events(self, submission: RunSubmission) -> AsyncIterator[ExecutorEvent]:
        """只回放本次提交已持久的事件。

        `clarify` 提交不改变 Run 状态（仍是 `WAITING_INPUT`），按 `_replay_events` 那样
        tail 会一直等到用户下一次确认；这里读到本提交的持久行就结束。
        """
        return self._persisted_submission_events(
            tenant_id=submission.tenant_id,
            conversation_id=submission.conversation_id,
            run_id=submission.run_id,
            submission_id=submission.id,
        )

    async def _persisted_submission_events(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID | None,
        run_id: uuid.UUID | None,
        submission_id: uuid.UUID,
    ) -> AsyncIterator[ExecutorEvent]:
        if conversation_id is None or run_id is None:
            return
        async with get_session_factory()() as session:
            rows = list(
                await session.scalars(
                    sa.select(CanonicalEvent)
                    .where(
                        CanonicalEvent.tenant_id == tenant_id,
                        CanonicalEvent.conversation_id == conversation_id,
                        CanonicalEvent.run_id == run_id,
                        CanonicalEvent.submission_id == submission_id,
                        CanonicalEvent.stream_type.is_not(None),
                        CanonicalEvent.is_deleted.is_(False),
                    )
                    .order_by(CanonicalEvent.seq)
                )
            )
        for row in rows:
            yield _executor_event(event_view(row))

    async def _tail_events(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
        after_seq: int,
        terminal_at_open: bool = False,
    ) -> AsyncIterator[ExecutorEvent]:
        """共享追尾（ADR-02）：注册唤醒 → 读水位 → 按页追到水位 → 等待或超时补查。

        - 上游读取按会话共享（`EventTailHub`）：订阅者数量不线性放大查询；
        - 只产出已提交行，按 seq 严格递增（`seq <= 游标` 不重复投递；过滤跳号合法）；
        - 读取会话在 yield 之前关闭（慢 SSE 不占数据库连接；design §3.6）；
        - 心跳由 HTTP 层产出、不经过本游标（心跳不推进业务游标）。
        """
        cursor = max(0, after_seq)
        stream = self._tail_hub.tail(
            tenant_id=tenant_id, conversation_id=conversation_id, after_seq=cursor, run_id=run_id,
        )
        async with aclosing(stream):
            async for batch in stream:
                if batch.rows:
                    cursor = batch.rows[-1].seq
                delivered = False
                for row in batch.rows:
                    if row.run_id != run_id or row.stream_type is None:
                        continue
                    delivered = True
                    yield _executor_event(row)
                    if row.stream_type in TERMINAL_STREAM_TYPES:
                        return
                # 未追平的空批表示缺口，末段可能已被清理。只能按实际消费位置核对终态。
                if batch.rows and not batch.caught_up:
                    continue
                if terminal_at_open:
                    stop = await self._terminal_tail_stop(cursor, run_id, tenant_id)
                elif (
                    delivered
                    and self._tail_hub.cached_run_status(tenant_id, run_id) not in TERMINAL_RUN_STATUSES
                ):
                    continue
                else:
                    stop = await self._tail_stop(cursor, run_id, tenant_id)
                if stop.event is not None:
                    yield stop.event
                if stop.stop:
                    return

    async def _tail_stop(self, cursor: int, run_id: uuid.UUID, tenant_id: str) -> _TailStop:
        """追平后只在共享缓存缺失时批量刷新，活跃 Run 空闲轮不查库。"""
        status = self._tail_hub.cached_run_status(tenant_id, run_id)
        if status is None:
            await self._tail_hub.refresh_run_states(
                force=False, tenant_id=tenant_id, run_id=run_id
            )
            status = self._tail_hub.cached_run_status(tenant_id, run_id)
        if status == MISSING_RUN_STATUS:
            return _TailStop(stop=True)
        if status is not None and status not in TERMINAL_RUN_STATUSES:
            return _TailStop(stop=False)
        return await self._terminal_tail_stop(cursor, run_id, tenant_id)

    async def _terminal_tail_stop(
        self, cursor: int, run_id: uuid.UUID, tenant_id: str
    ) -> _TailStop:
        """同一快照复核 Run 及尚未投递的行。已读区间只需区分是否已有持久终态。"""
        last = (
            sa.select(CanonicalEvent.seq)
            .where(
                CanonicalEvent.tenant_id == tenant_id,
                CanonicalEvent.conversation_id == RunRecord.conversation_id,
                CanonicalEvent.run_id == run_id,
                CanonicalEvent.is_deleted.is_(False),
                CanonicalEvent.stream_type.is_not(None),
                sa.or_(
                    CanonicalEvent.seq > cursor,
                    CanonicalEvent.stream_type.in_(TERMINAL_STREAM_TYPES),
                ),
            )
            .order_by(CanonicalEvent.seq.desc())
            .limit(1)
            .scalar_subquery()
        )
        async with get_session_factory()() as session:
            result = await session.execute(
                sa.select(RunRecord.conversation_id, RunRecord.status, RunRecord.error_code, last)
                .where(
                    RunRecord.id == run_id,
                    RunRecord.tenant_id == tenant_id,
                    RunRecord.is_deleted.is_(False),
                )
            )
            row = result.tuples().one_or_none()
        if row is None:
            return _TailStop(stop=True)
        conversation_id, status, error_code, seq = row
        if status not in TERMINAL_RUN_STATUSES:
            return _TailStop(stop=False)
        if seq is None:
            return _TailStop(stop=True, event=_synthetic_terminal(status, error_code, cursor))
        if seq > cursor:
            self._tail_hub.advance_watermark(tenant_id, conversation_id, seq)
            return _TailStop(stop=False)
        return _TailStop(stop=True)


def _bound_detached_task_ids(run: RunRecord) -> sa.Select[tuple[uuid.UUID | None]]:
    """只信任调度器或结果回执绑定的任务编号，不能从模型的工具参数推断。"""
    return sa.select(ToolOperation.task_id).where(
        ToolOperation.tenant_id == run.tenant_id,
        ToolOperation.run_id == run.id,
        ToolOperation.completion_mode == CompletionMode.DETACH,
        ToolOperation.task_id.is_not(None),
        ToolOperation.is_deleted == sa.false(),
    )


async def _submitted_detached_task(session: AsyncSession, run: RunRecord) -> bool:
    """DETACH 的结果由任务自己投递，成功的 Run 终态不再重复外发。"""
    return await session.scalar(_bound_detached_task_ids(run).limit(1)) is not None


async def _tasks_for_failure_receipt(
    session: AsyncSession, run: RunRecord, submission_id: uuid.UUID, error_code: str | None,
) -> tuple[uuid.UUID, ...]:
    """续答沿用 Run。以本次提交的工具启动事件定位后台任务，排除旧轮次和迟到受理。"""
    if error_code not in {
        ErrorCode.MODEL_CALL_OUTCOME_UNKNOWN, ErrorCode.MODEL_UNAVAILABLE, ErrorCode.MODEL_EMPTY_REPLY,
    }:
        return ()
    calls = sa.select(CanonicalEvent.payload_json["tool_call_id"].astext).where(
        CanonicalEvent.tenant_id == run.tenant_id,
        CanonicalEvent.conversation_id == run.conversation_id,
        CanonicalEvent.run_id == run.id,
        CanonicalEvent.submission_id == submission_id,
        CanonicalEvent.event_type == "TOOL_CALL_STARTED",
        CanonicalEvent.is_deleted.is_(False),
    )
    tasks = _bound_detached_task_ids(run).where(
        ToolOperation.actor_user_id == run.user_id,
        ToolOperation.source_tool_call_id.in_(calls),
        ToolOperation.status.not_in((
            OperationStatus.SUBMIT_PENDING, OperationStatus.LATE,
            OperationStatus.CANCELLED, OperationStatus.FAILED,
        )),
    ).order_by(ToolOperation.create_time, ToolOperation.id)
    return tuple(task for task in await session.scalars(tasks) if task is not None)


def _error_code_for(exc: Exception) -> str:
    if isinstance(exc, SourceLeaseEnded):
        return RUN_ABANDONED
    if isinstance(exc, RunnerNoProgress):
        return str(ErrorCode.RUN_NO_PROGRESS)
    if isinstance(exc, RunnerToolFailureUnresolved):
        return str(ErrorCode.RUN_TOOL_FAILURE_UNRESOLVED)
    if isinstance(exc, RunnerBudgetExceeded):
        return str(ErrorCode.RUN_BUDGET_EXCEEDED)
    if isinstance(exc, RunnerDeadlineExceeded):
        return "RUN_DEADLINE_EXCEEDED"
    if isinstance(exc, RunnerShutdown):
        return "RUN_SHUTDOWN"
    if isinstance(exc, RunnerVerificationExhausted):
        return str(ErrorCode.VERIFICATION_EXHAUSTED)
    if isinstance(exc, RunnerEmptyReply):
        return str(ErrorCode.MODEL_EMPTY_REPLY)
    if isinstance(exc, AppError):
        return str(exc.code)
    if isinstance(exc, ModelOutcomeUnknown):
        return str(ErrorCode.MODEL_CALL_OUTCOME_UNKNOWN)
    if isinstance(exc, RunnerModelError):
        return str(ErrorCode.MODEL_UNAVAILABLE)
    return str(ErrorCode.COMMON_INTERNAL_ERROR)


class RunnerBudgetExceeded(RuntimeError):
    pass


class RunnerNoProgress(RuntimeError):
    """同一 (工具, 错误码) 连续失败达到上限：确定性失败原地打转，主动停止。"""


class RunnerToolFailureUnresolved(RuntimeError):
    """工具失败未解决，模型不能继续改用其他执行方式。"""


def _persisted_from_row(row: Artifact) -> PersistedAttachment:
    """`artifact` 行 → 引用结构。kind 直接取落库时写进 metadata 的原值。"""
    metadata = row.metadata_json or {}
    filename = metadata.get("filename")
    return PersistedAttachment(
        artifact_id=row.id,
        kind=str(metadata.get("kind") or "OTHER"),
        media_type=row.media_type,
        filename=filename if isinstance(filename, str) else None,
        size=row.size,
        storage_key=row.storage_key,
    )


def _restore_delayed_messages(
    messages: tuple[ModelMessage, ...], restored: dict[str, str],
    delayed: dict[uuid.UUID, dict[str, Any]],
) -> tuple[ModelMessage, ...]:
    from muad_agent_core.agent.recovery import follow_up_messages

    result = list(messages)
    insert_at = 0
    for index, message in enumerate(messages):
        key = message.source_event_id
        if key is not None and key in restored:
            result[index] = replace(message, content=restored[key])
            insert_at = index + 1
    if insert_at:
        result[insert_at:insert_at] = [
            message for item in delayed.values()
            for message in follow_up_messages(item.get("follow_ups") or ())
        ]
    return tuple(result)
