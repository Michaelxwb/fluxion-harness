from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

from muad_agent_core.adjudication import normalize_risk
from muad_agent_core.sandbox import (
    WorkspaceDeleting,
    WorkspaceLease,
    WorkspaceQuotaExceeded,
    WorkspaceStore,
    WorkspaceUnavailable,
    workspace_layout_from_settings,
)
from muad_agent_core.skill import (
    SkillArtifactResolver,
    SkillExecutionError,
    SkillExecutionRequest,
    SkillExecutionResult,
    SkillExecutionStatus,
    SkillExecutor,
    build_sandboxed_skill_executor,
)
from muad_agent_core.skill.draft_shell import DraftShellArchive
from muad_agent_core.skill.result_profiles import RESULT_INVALID
from muad_agent_core.skill.review_archive import load_review_archive, review_target
from muad_agent_core.skill.sandboxed import frozen_script
from muad_artifact_store import SkillArtifactCacheError
from muad_common import SharedSettings, process_settings
from muad_contracts import ArtifactPurpose, TriggerType, WaitKind
from muad_contracts.egress_identity import egress_operation_key
from muad_contracts.skill_invocation import validate_platform_keys, validate_skill_argv
from muad_contracts.skill_results import FrozenReviewDraft, SkillResultProfile, frozen_skill_result_contract
from muad_contracts.snapshot import task_execution_timeout
from muad_logging import get_logger
from muad_logging.redaction import redact_text
from muad_platform_sdk.platform_transport import PlatformBudgetScope
from muad_platform_sdk.shared_redis import MeteringUnavailable, SharedLimitExceeded
from muad_platform_sdk.skill_access import SkillPlatformContext
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..application.agentic.outputs import RegisteredSkillOutput
from ..application.batch_fanout import (
    BATCH_PLAN_KEY,
    BATCH_REF_KEY,
    PARKED_NOT_BEFORE,
    TASK_TYPE_BATCH,
    BatchFanoutProtocol,
    BatchFanoutStaleError,
    BatchPlan,
    BatchPlanError,
    FanoutSummary,
)
from ..application.skill_command_adjudication import (
    SkillCommandAdjudicatorProtocol,
    raise_run_effective_risk,
)
from ..infrastructure.models.task import TaskExecution
from ..infrastructure.task_artifact_client import TaskArtifactClient
from ..metrics import (
    SANDBOX_OUTPUT_LIMIT_METRIC,
    SANDBOX_TIMEOUT_METRIC,
    SKILL_EXECUTION_METRIC,
    SKILL_OUTPUT_PATH_INVALID_METRIC,
    record_outcome,
)
from .egress_execution import execute_task_skill_with_egress
from .skill_outputs import register_skill_outputs

logger = get_logger("muad_agent_worker.worker.executor")

#: 剩余时间已经不够一秒时不再把它夹成 0：给子进程一个能正常启动/收尾的下限。
MIN_EXECUTION_TIMEOUT_SEC = 1.0
SKILL_ARTIFACT_KEYS = ("artifact_id", "storage_key", "checksum")
VALID_SKILL_SOURCES = frozenset({"SYSTEM", "ADMIN", "USER"})
# 确定性失败：重跑结果不会变（快照/计划/制品本身有问题），不消耗重试预算直接 FAILED。
NON_RETRYABLE_CODES = frozenset(
    {
        "SKILL_SNAPSHOT_MISSING",
        "BATCH_PLAN_INVALID",
        "BATCH_FANOUT_STALE",
        "BATCH_FANOUT_UNAVAILABLE",
        "SKILL_ARTIFACT_UNAVAILABLE",
        "SKILL_ARTIFACT_INTEGRITY_ERROR",
        "SKILL_RESULT_INVALID",
        "LOCAL_BUDGET_EXHAUSTED",
        "REMINDER_TEXT_MISSING",
        "TASK_TYPE_UNSUPPORTED",
    }
)
# 传给 Skill 子进程的 Task 上下文（环境变量，不改动 Skill 的 stdin 输入契约）。
ENV_TASK_ID = "MUAD_TASK_ID"
ENV_TASK_IDEMPOTENCY_KEY = "MUAD_TASK_IDEMPOTENCY_KEY"
ENV_TASK_ATTEMPT = "MUAD_TASK_ATTEMPT"
ENV_TASK_EXTERNAL_REF = "MUAD_TASK_EXTERNAL_REF"


class TaskExecutionError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool | None = None,
        platform_sessions: dict[str, object] | None = None,
        result: dict[str, object] | None = None,
        evidence_preview: str = "",
        output_truncated: bool | None = None,
        failure_layer: str | None = None,
        exit_code: int | None = None,
        diagnostic: Mapping[str, Any] | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = code not in NON_RETRYABLE_CODES if retryable is None else retryable
        self.detail = dict(detail) if detail else None
        self.platform_sessions = platform_sessions
        self.result = result
        self.evidence_preview = evidence_preview
        self.output_truncated = output_truncated
        self.failure_layer = failure_layer
        self.exit_code = exit_code
        self.diagnostic = dict(diagnostic) if diagnostic else None


def platform_summary(report: dict[str, object]) -> str:
    platforms = report.get("platforms")
    parts: list[str] = []
    for item in platforms if isinstance(platforms, list) else []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "")
        available = item.get("available")
        if available is True:
            parts.append(f"{key}=ok")
            continue
        if available is False:
            error = item.get("error")
            err = error if isinstance(error, dict) else {}
            detail = err.get("detail")
            det = detail if isinstance(detail, dict) else {}
            status = det.get("http_status")
            message = det.get("message")
            suffix = f"(http={status})" if status is not None else ""
            if isinstance(message, str) and message:
                suffix += f" {message[:80]}"
            parts.append(f"{key}={err.get('code') or 'ERROR'}{suffix}")
            continue
        reason = item.get("reason")
        parts.append(f"{key}=not_checked" + (f"({reason})" if reason else ""))
    return ("platform_sessions: " + "; ".join(parts))[:300]


def task_env(task: TaskExecution) -> dict[str, str]:
    """Skill 据此做副作用幂等（`idempotency_key` 在 reclaim/重试间恒定）与外部轮询续接。

    `MUAD_TASK_EXTERNAL_REF` 是上次 `WAITING_EXTERNAL` 落库的 `wait_payload_json.external_ref`
    （v2 的唯一等待载体）；首次执行为 `{}`。
    """
    wait_payload = task.wait_payload_json if isinstance(task.wait_payload_json, Mapping) else {}
    external_ref = wait_payload.get("external_ref")
    return {
        ENV_TASK_ID: str(task.id),
        ENV_TASK_IDEMPOTENCY_KEY: task.idempotency_key,
        ENV_TASK_ATTEMPT: str(task.attempt),
        ENV_TASK_EXTERNAL_REF: json.dumps(external_ref or {}, ensure_ascii=False),
    }


class TaskExecutorProtocol(Protocol):
    async def execute(self, task: TaskExecution) -> dict[str, Any]: ...


def frozen_skill(task: TaskExecution) -> Mapping[str, Any]:
    """取出快照里与本 Task `skill_artifact_id` 对应的冻结 skill 条目。

    只认 Task 自己的 `execution_snapshot_json`，不查 current 定义——冻结的意义就是
    执行结果不随 Skill/Binding 的后续变更而漂移。按 artifact 精确匹配而不是取第一个，
    快照里即使混入其它 Skill 也不会执行错对象。
    """
    snapshot = task.execution_snapshot_json or {}
    skills = snapshot.get("skills") or []
    expected = str(task.skill_artifact_id)
    entry = next(
        (item for item in skills if isinstance(item, Mapping) and str(item.get("artifact_id")) == expected),
        None,
    )
    if entry is None:
        raise TaskExecutionError(
            "SKILL_SNAPSHOT_MISSING", f"execution snapshot has no frozen skill for artifact {expected}"
        )
    missing = [key for key in SKILL_ARTIFACT_KEYS if not entry.get(key)]
    if missing:
        raise TaskExecutionError("SKILL_SNAPSHOT_MISSING", f"frozen skill missing {missing}")
    return cast(Mapping[str, Any], entry)


def frozen_argv(task: TaskExecution) -> tuple[str, ...]:
    try:
        return validate_skill_argv(task.execution_snapshot_json.get("argv", ()))
    except ValueError as exc:
        raise TaskExecutionError("SKILL_SNAPSHOT_INVALID", str(exc), retryable=False) from exc


def frozen_skill_input(task: TaskExecution) -> dict[str, Any]:
    """本次执行只把**业务 input** 交给 stdin（design §10.6）。

    Fire 写下的 SKILL_PLAN 信封（`kind/mode/skill_id/context/window`）是控制字段，业务
    payload 在 `input`；立即任务的 `input_json` 本身就是业务 payload，原样交给 stdin。
    旧 Scheduled 任务的 `input` 缺省按空对象处理，不回退成整个信封。
    """
    payload = task.input_json if isinstance(task.input_json, Mapping) else {}
    # BATCH 子任务的 input_json 已经是扇出项本身；它继承父任务的 SCHEDULED 触发方式，
    # 但不能按 Fire 信封再解一层，否则子任务会拿到空输入并重新扇出（递归爆炸）。
    if task.parent_id is not None:
        return dict(payload)
    if task.trigger_type != str(TriggerType.SCHEDULED):
        return dict(payload)
    business = payload.get("input")
    if business is None:
        return {}
    if not isinstance(business, Mapping):
        raise TaskExecutionError(
            "SKILL_SNAPSHOT_INVALID",
            "scheduled execution input must be a JSON object",
            retryable=False,
        )
    return dict(business)


def frozen_source(skill: Mapping[str, Any]) -> str:
    """冻结的 Skill 来源决定 policy；缺失/非法一律拒绝执行（RULE-snapshot-001）。"""
    source = skill.get("source")
    if not isinstance(source, str) or not source.strip():
        raise TaskExecutionError(
            "SKILL_SNAPSHOT_MISSING", "frozen skill is missing source", retryable=False
        )
    normalized = source.strip().upper()
    if normalized not in VALID_SKILL_SOURCES:
        raise TaskExecutionError(
            "SKILL_SOURCE_INVALID", f"invalid frozen skill source: {source!r}", retryable=False
        )
    return normalized


@dataclass(frozen=True, slots=True)
class FrozenWorkspace:
    tenant_id: str
    user_id: str
    agent_id: str


def frozen_workspace_identity(task: TaskExecution, skill: Mapping[str, Any]) -> FrozenWorkspace:
    """从冻结 Snapshot 取 tenant/user/Agent 归属；不信任 Task 行的可变列。"""
    raw = skill.get("workspace")
    if not isinstance(raw, Mapping):
        raise TaskExecutionError(
            "SKILL_SNAPSHOT_MISSING", "frozen skill is missing workspace", retryable=False
        )
    tenant_id = raw.get("tenant_id")
    user_id = raw.get("user_id")
    agent_id = raw.get("agent_id")
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise TaskExecutionError(
            "SKILL_SNAPSHOT_MISSING", "frozen workspace tenant is missing", retryable=False
        )
    if not isinstance(user_id, str) or not user_id.strip():
        raise TaskExecutionError(
            "SKILL_SNAPSHOT_MISSING", "frozen workspace user is missing", retryable=False
        )
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise TaskExecutionError(
            "SKILL_SNAPSHOT_MISSING", "frozen workspace agent is missing", retryable=False
        )
    if tenant_id != task.tenant_id:
        raise TaskExecutionError(
            "SKILL_SNAPSHOT_MISSING", "frozen workspace tenant does not match task", retryable=False
        )
    return FrozenWorkspace(tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)


def frozen_workspace(task: TaskExecution, skill: Mapping[str, Any], *,
                     settings: SharedSettings | None = None) -> Path:
    identity = frozen_workspace_identity(task, skill)
    try:
        layout = workspace_layout_from_settings(settings or process_settings())
        return layout.workspace_dir(
            tenant_id=identity.tenant_id,
            user_id=identity.user_id,
            agent_id=identity.agent_id,
        )
    except ValueError as exc:
        raise TaskExecutionError(
            "SKILL_SNAPSHOT_MISSING", f"invalid frozen workspace: {exc}", retryable=False
        ) from exc


async def apply_worker_result_contract(
    request: SkillExecutionRequest, task: TaskExecution, skill: Mapping[str, Any],
    settings: SharedSettings, stack: AsyncExitStack, *, require_pinned: bool,
) -> SkillExecutionRequest:
    metadata = skill.get("frontmatter")
    if not isinstance(metadata, Mapping):
        metadata = skill
    try:
        request = replace(request, script=frozen_script(request.ready_dir, metadata))
    except SkillExecutionError as exc:
        raise TaskExecutionError(exc.code, exc.message, retryable=False) from exc
    try:
        contract = frozen_skill_result_contract(metadata, checksum=str(skill["checksum"]))
    except (ValueError, ValidationError) as exc:
        raise TaskExecutionError(RESULT_INVALID, "Invalid frozen result contract") from exc
    if contract is None:
        return request
    if contract.profile is not SkillResultProfile.SKILL_REVIEW:
        return replace(request, result_contract=contract)

    pinned = None
    if require_pinned:
        try:
            pinned = FrozenReviewDraft.model_validate(task.execution_snapshot_json.get("review_draft"))
        except ValidationError as exc:
            raise TaskExecutionError(RESULT_INVALID, "Review requires a frozen draft reference") from exc

    async def load_archive(key: str) -> DraftShellArchive:
        return await load_review_archive(
            key, tenant_id=task.tenant_id, owner_user_id=str(task.actor_user_id),
            agent_id=str(task.agent_id), settings=settings,
        )

    target = await stack.enter_async_context(
        review_target(request.argv, load_archive, settings=settings, pinned=pinned)
    )
    return replace(request, result_contract=contract, review_target=target)


def skill_result_facts(result: SkillExecutionResult) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    if result.execution_started is not None:
        facts["execution_started"] = result.execution_started
    if result.profile_failure_cause is not None:
        facts["profile_failure_cause"] = result.profile_failure_cause.value
    if result.execution_status is None:
        return facts
    facts.update(
        {
            "execution_status": result.execution_status.value,
            "business_status": (
                result.business_conclusion.value
                if result.business_conclusion is not None
                else None
            ),
            "error_code": result.result_error_code,
            "exit_code": result.exit_code,
        }
    )
    return facts


class SkillTaskExecutor:
    """按冻结 Snapshot 执行 Skill。

    经 SkillArtifactCache 把 artifact 落到本地缓存、校验 checksum 并等 READY 落盘后
    再从本地目录执行；NFS 只作为权威源被读取一次，绝不在其上直接执行 Python。
    """

    def __init__(
        self,
        resolver: SkillArtifactResolver,
        executor: SkillExecutor | None = None,
        fanout: BatchFanoutProtocol | None = None,
        workspace_store: WorkspaceStore | None = None,
        sessions: async_sessionmaker[AsyncSession] | None = None,
        settings: SharedSettings | None = None,
        artifacts: TaskArtifactClient | None = None,
        command_adjudicator: SkillCommandAdjudicatorProtocol | None = None,
    ) -> None:
        self._resolver = resolver
        self._settings = settings or process_settings()
        self._sessions = sessions
        self._executor = executor or build_sandboxed_skill_executor(self._settings)
        self._fanout = fanout
        self._workspace_store = workspace_store
        #: 技能执行前的 argv 送审（TASK-012）；None 表示不审（旧行为）。
        self._command_adjudicator = command_adjudicator
        #: SKILL_OUTPUT_DIR 产物由 Runtime 登记为用户文件或内部工具结果。
        self._artifacts = artifacts

    async def execute(self, task: TaskExecution) -> dict[str, Any]:
        if task.task_type == TASK_TYPE_BATCH:
            # reclaim 后不重跑 Skill：已有 Child 的 Parent 只等待 fan-in。
            return self._batch_envelope(task)
        skill = frozen_skill(task)
        source = frozen_source(skill)
        lease = None
        if self._workspace_store is None:
            workspace = frozen_workspace(task, skill, settings=self._settings)
        else:
            identity = frozen_workspace_identity(task, skill)
            lease = await self._acquire_workspace(task, identity)
            workspace = lease.workspace_dir
        try:
            return await self._run_skill(task, skill, source, workspace)
        finally:
            if lease is not None:
                await self._finish_workspace(lease)

    async def _ready_skill(
        self,
        skill: Mapping[str, Any],
        source: str,
    ) -> Path:
        try:
            ready_dir = await self._resolver.ensure(
                artifact_id=str(skill["artifact_id"]),
                storage_key=str(skill["storage_key"]),
                checksum=str(skill["checksum"]),
            )
        except SkillArtifactCacheError as exc:
            if exc.code == "SKILL_ARTIFACT_INTEGRITY_ERROR":
                # checksum 不匹配是安全事件：拒绝执行并留下可聚合的告警（RULE-skill-001）。
                logger.warning(
                    "skill_artifact_integrity_error skill_id=%s artifact_id=%s",
                    skill.get("skill_id"),
                    skill.get("artifact_id"),
                )
                record_outcome(SKILL_EXECUTION_METRIC, "FAILED", {"source": source})
            raise TaskExecutionError(exc.code, f"skill artifact rejected: {exc.code}") from exc
        return ready_dir

    @staticmethod
    def _risk_level(skill: Mapping[str, Any]) -> str:
        raw = skill.get("risk_level")
        return normalize_risk(raw if isinstance(raw, str) else None)

    def _require_isolation_for_high_risk(self, skill: Mapping[str, Any]) -> None:
        """RULE-D7：高危 skill 禁止非隔离执行；dev-unsafe/disabled 直接失败，不回落宿主。"""
        if self._risk_level(skill) != "high":
            return
        mode = str(getattr(self._settings, "sandbox_mode", "bwrap")).strip().lower()
        if mode != "bwrap":
            raise TaskExecutionError(
                "SANDBOX_UNAVAILABLE",
                f"high-risk skill requires bwrap isolation (sandbox_mode={mode})",
                retryable=False,
            )

    def _skill_request(self, task: TaskExecution, skill: Mapping[str, Any], source: str,
                       workspace: Path, ready_dir: Path) -> SkillExecutionRequest:
        return SkillExecutionRequest(
            ready_dir=ready_dir, input=frozen_skill_input(task), argv=frozen_argv(task),
            timeout_sec=self._execution_timeout(task), source=source, workspace_dir=workspace,
            execution_id=str(task.id), env=task_env(task),
            task_attempt=task.attempt,
            risk_level=self._risk_level(skill),
            platform_context=task_platform_context(task, skill, settings=self._settings),
        )

    async def _raise_run_effective_risk(
        self, task: TaskExecution, skill: Mapping[str, Any]
    ) -> None:
        """A1：送审前先抬升来源 Run 的 effective_risk（粘性/前向，只升不降）。"""
        run_id = getattr(task, "source_run_id", None)
        if run_id is None or self._sessions is None:
            return
        raw_risk = skill.get("risk_level")
        risk = raw_risk if isinstance(raw_risk, str) else None
        try:
            async with self._sessions() as session:
                await raise_run_effective_risk(
                    session, run_id, risk, tenant_id=task.tenant_id
                )
                await session.commit()
        except LookupError:
            logger.warning(
                "run_effective_risk_raise_missing_run run_id=%s task_id=%s",
                run_id,
                task.id,
            )

    async def _run_skill(self, task: TaskExecution, skill: Mapping[str, Any], source: str,
                         workspace: Path) -> dict[str, Any]:
        # A1：先抬升 Run 风险（粘性/前向），再对技能 argv 送审（无人值守一律拒）。
        await self._raise_run_effective_risk(task, skill)
        # TASK-012：执行前对技能 argv 送审；需人工审核的一律拒（无人值守），不执行脚本。
        if self._command_adjudicator is not None:
            decision = await self._command_adjudicator(
                task, frozen_argv(task), frozen_skill_input(task)
            )
            if not decision.allowed:
                raise TaskExecutionError(
                    decision.error_code or "COMMAND_BLOCKED",
                    decision.reason or "command blocked by adjudication",
                    retryable=False,
                )
        # TASK-008：高危 skill 禁止非隔离执行（dev-unsafe/disabled 不回落宿主）。
        self._require_isolation_for_high_risk(skill)
        ready_dir = await self._ready_skill(skill, source)
        request = self._skill_request(task, skill, source, workspace, ready_dir)
        key = skill.get("key")
        skill_key = key if isinstance(key, str) and key.strip() else None
        try:
            async with AsyncExitStack() as stack:
                request = await apply_worker_result_contract(
                    request, task, skill, self._settings, stack, require_pinned=True,
                )
                result = await execute_task_skill_with_egress(
                    self._executor, request, task=task, skill_key=skill_key, settings=self._settings,
                    sessions=self._sessions,
                    operation_key=egress_operation_key("TASK_SKILL", str(task.id)),
                )
        except SkillExecutionError as exc:
            if exc.code in {"LOCAL_BUDGET_EXHAUSTED", "EGRESS_CLIENT_UNSUPPORTED", RESULT_INVALID,
                            "EGRESS_SCOPE_CONFLICT", "EGRESS_STOP_UNCONFIRMED"}:
                raise TaskExecutionError(exc.code, exc.message, retryable=False) from exc
            raise TaskExecutionError("SKILL_EXECUTION_FAILED", exc.message) from exc
        except SharedLimitExceeded as exc:
            code = "LOCAL_BUDGET_EXHAUSTED" if exc.kind == "TOTAL" else "LOCAL_RATE_LIMITED"
            raise TaskExecutionError(code, str(exc), retryable=False) from exc
        except MeteringUnavailable:
            raise TaskExecutionError("EGRESS_METERING_UNAVAILABLE", "shared metering unavailable",
                                     retryable=False) from None
        return await self._finish_skill_result(task, source, result)

    async def _finish_skill_result(self, task: TaskExecution, source: str,
                                   result: SkillExecutionResult) -> dict[str, Any]:
        self._record_result(source, result)
        registration_failures: list[dict[str, str]] = []
        registered = await self._register_outputs(
            task, result, failures=registration_failures
        )
        payload = dict(result.result) if result.result else {}
        plan = self._parse_plan(payload) if result.execution_status is None else None
        if plan is not None:
            if self._fanout is None:
                raise TaskExecutionError(
                    "BATCH_FANOUT_UNAVAILABLE", "batch plan returned but fan-out is not configured"
                )
            try:
                summary = await self._fanout.fan_out(task, plan)
            except BatchFanoutStaleError as exc:
                # 父任务已经不归本次执行所有：不写任何东西，等 CAS 拦下收尾。
                raise TaskExecutionError(exc.code, str(exc)) from exc
            return self._batch_envelope(task, summary)
        effective_status = str(result.status)
        if (
            result.status is SkillExecutionStatus.SUCCEEDED
            and result.output_notice
            in {"SKILL_STDOUT_LIMIT", "SANDBOX_OUTPUT_LIMIT", "SKILL_OUTPUT_PATH_INVALID"}
        ):
            effective_status = str(SkillExecutionStatus.FAILED)
        return {
            "status": effective_status,
            **skill_result_facts(result),
            # `is not None` 而不是真值判断：脚本打印 `{}` 是**一个合法的结构化结果**，
            # 用真值判断会把它折成 `None`，随后 `interpret_execution` 的 stdout 兜底
            # 就把 `"{}"` 当成文本结果覆盖掉它（"空对象优先于 stdout"这条保证会失效）。
            "result": dict(result.result) if result.result is not None else None,
            "stdout": result.stdout,
            "stderr": redact_text(result.stderr),
            "duration_ms": result.duration_ms,
            "exit_code": result.exit_code,
            "outputs": [item.as_payload() for item in registered],
            "required_count": len(result.outputs),
            "all_required_registered": bool(result.outputs)
            and len(registered) == len(result.outputs)
            and not registration_failures,
            "registration_failures": registration_failures,
            "output_notice": result.output_notice,
            "output_truncated": result.output_truncated,
        }

    async def _register_outputs(
        self,
        task: TaskExecution,
        result: SkillExecutionResult,
        *,
        failures: list[dict[str, str]] | None = None,
    ) -> tuple[RegisteredSkillOutput, ...]:
        """Agentic 的异步操作子任务只登记内部源文件。"""
        purpose: ArtifactPurpose = (
            "TOOL_RESULT" if task.parent_id is not None and task.source_operation_id is not None else "OUTPUT"
        )
        return await register_skill_outputs(
            self._artifacts, task, result, purpose=purpose, failures=failures
        )

    async def _acquire_workspace(
        self, task: TaskExecution, identity: FrozenWorkspace
    ) -> WorkspaceLease:
        assert self._workspace_store is not None
        try:
            return await self._workspace_store.acquire(
                tenant_id=identity.tenant_id,
                user_id=identity.user_id,
                agent_id=identity.agent_id,
                execution_id=str(task.id),
                run_id=str(task.source_run_id or ""),
                task_id=str(task.id),
                lease_sec=max(60.0, self._execution_timeout(task) + 30.0),
            )
        except WorkspaceQuotaExceeded as exc:
            raise TaskExecutionError(
                "WORKSPACE_QUOTA_EXCEEDED", str(exc), retryable=False
            ) from exc
        except WorkspaceDeleting as exc:
            raise TaskExecutionError(
                "WORKSPACE_DELETING", str(exc), retryable=False
            ) from exc
        except WorkspaceUnavailable as exc:
            raise TaskExecutionError("WORKSPACE_UNAVAILABLE", str(exc)) from exc

    async def _finish_workspace(self, lease: WorkspaceLease) -> None:
        assert self._workspace_store is not None
        try:
            await self._workspace_store.finish(lease)
        except Exception as exc:  # noqa: BLE001 - 释放失败不得覆盖执行结果
            logger.warning(
                "skill_workspace_release_failed execution_id=%s error=%s",
                lease.record.execution_id,
                type(exc).__name__,
            )

    def _record_result(self, source: str, result: SkillExecutionResult) -> None:
        labels = {"source": source}
        record_outcome(SKILL_EXECUTION_METRIC, result.status.value, labels)
        if result.output_notice in {
            "SKILL_OUTPUT_PATH_INVALID",
            "SANDBOX_OUTPUT_LIMIT",
            "SKILL_STDOUT_LIMIT",
        }:
            metric = (
                SKILL_OUTPUT_PATH_INVALID_METRIC
                if result.output_notice == "SKILL_OUTPUT_PATH_INVALID"
                else SANDBOX_OUTPUT_LIMIT_METRIC
            )
            record_outcome(metric, result.output_notice, labels)
        if result.status is SkillExecutionStatus.TIMED_OUT:
            record_outcome(SANDBOX_TIMEOUT_METRIC, result.status.value, labels)

    def _parse_plan(self, payload: Mapping[str, Any]) -> BatchPlan | None:
        try:
            return BatchPlan.parse(payload.get(BATCH_PLAN_KEY))
        except BatchPlanError as exc:
            raise TaskExecutionError(exc.code, str(exc)) from exc

    def _execution_timeout(self, task: TaskExecution) -> float:
        """Skill 超时 = `min(快照冻结的单次上限, 到 deadline 的剩余时间)`（评审 #8）。

        单次上限只认 Task 快照 `budget.execution_timeout_sec`，不读进程环境——创建边界
        （Runtime 提交 / Schedule 触发 / 平台设置）已经冻结了它，执行期不再回头取配置。

        不夹这一下，deadline 只剩 10 秒的任务照样能再跑满整个单次上限——超时的副作用真实
        发生了，只是最后被写成 FAILED 而已；夹住它，过期之后执行器主动收手。
        """
        try:
            configured = task_execution_timeout(task.execution_snapshot_json)
        except ValueError as exc:
            raise TaskExecutionError("SKILL_SNAPSHOT_MISSING", str(exc), retryable=False) from exc
        remaining = (task.deadline_at - datetime.now(UTC)).total_seconds()
        return max(
            MIN_EXECUTION_TIMEOUT_SEC,
            min(configured, remaining),
        )

    def _batch_envelope(self, task: TaskExecution, summary: FanoutSummary | None = None) -> dict[str, Any]:
        """Parent 以 `WAITING_EXTERNAL(BATCH_FANIN)` 收尾：等 Child 终态在 fan-in 里聚合。"""
        batch = (
            summary.as_ref()
            if summary is not None
            else dict((task.wait_payload_json or {}).get(BATCH_REF_KEY) or {})
        )
        return {
            "status": str(SkillExecutionStatus.SUCCEEDED),
            "result": {
                "wait": {
                    "wait_kind": WaitKind.BATCH_FANIN.value,
                    BATCH_REF_KEY: batch,
                    "not_before": PARKED_NOT_BEFORE.isoformat(),
                }
            },
            "stdout": "",
            "stderr": "",
            "duration_ms": 0,
            "exit_code": 0,
        }


def _skill_platform_keys(skill: Mapping[str, object]) -> object:
    """Read the frozen platform declaration.

    Schedule snapshots freeze `SnapshotSkill` (platforms live under `frontmatter`);
    immediate task snapshots carry a top-level `platforms` list. A present top-level
    value wins so an explicit empty declaration is not silently replaced.
    """
    if "platforms" in skill:
        return skill["platforms"]
    frontmatter = skill.get("frontmatter")
    return frontmatter.get("platforms", []) if isinstance(frontmatter, Mapping) else []


def task_platform_context(
    task: TaskExecution,
    skill: Mapping[str, Any],
    *,
    budget_scope: PlatformBudgetScope | None = None,
    settings: SharedSettings | None = None,
) -> SkillPlatformContext:
    try:
        keys = validate_platform_keys(_skill_platform_keys(skill), allow_empty=True)
    except ValueError as exc:
        raise TaskExecutionError(
            "SKILL_PLATFORMS_INVALID", "Invalid Skill platforms", retryable=False,
        ) from exc
    settings = settings or process_settings()
    return SkillPlatformContext(
        tenant_id=task.tenant_id,
        actor_user_id=str(task.actor_user_id),
        execution_id=str(task.id),
        execution_type="TASK",
        platform_keys=keys,
        console_url=settings.console_platform_url,
        redis_url=settings.redis_url,
        redis_mode=settings.redis_mode,
        redis_cluster_seeds=settings.redis_cluster_seeds,
        service_token=settings.internal_service_token,
        budget_scope=budget_scope,
    )
