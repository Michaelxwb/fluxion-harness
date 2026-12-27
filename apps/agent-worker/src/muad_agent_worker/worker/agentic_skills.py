"""Agentic 的 Skill 工具执行者：SYNC 直接跑沙箱，ASYNC 走 Task-owned 操作协议。

- **SYNC**：与 Skill 任务同一条执行边界（冻结 artifact → 本地缓存校验 → 沙箱子进程 → egress
  预算/审计）。工具参数在边界就拆成 `input`（只走 stdin）与 `argv`（追加到脚本）；返回值取
  结构化 result（缺省回落 stdout）。
- **ASYNC**：提交给 Runtime API-30（调用身份 `(tenant, execution, call_id)` 唯一），先做
  ready-check；未就绪才把水位交给挂起端口——**结果先到、等待后到**的丢唤醒由这一步消除。
- 工具失败带稳定 `code`（`TaskExecutionError`），由 Kernel 转成同形的工具错误消息；未授权/未知
  工具在注册表层就被拦住，根本到不了这里。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from muad_agent_core.sandbox import (
    WorkspaceDeleting,
    WorkspaceLease,
    WorkspaceQuotaExceeded,
    WorkspaceStore,
    WorkspaceUnavailable,
    workspace_layout_from_settings,
)
from muad_agent_core.skill import (
    OutputRegistrationRecord,
    SkillArtifactResolver,
    SkillContractError,
    SkillExecutionError,
    SkillExecutionRequest,
    SkillExecutionResult,
    SkillExecutionStatus,
    SkillExecutor,
    apply_output_report,
    guard_skill_invocation,
    output_registration_report,
)
from muad_agent_core.tools import ToolResult, skill_result_outcome
from muad_api import AppError
from muad_artifact_store import SkillArtifactCacheError
from muad_common import SharedSettings
from muad_contracts import (
    CompletionMode,
    ResolvedAgent,
    ResolvedModel,
    ResolvedSkill,
    SkillExecutionMode,
    SkillSource,
    SnapshotSkill,
    TaskStatus,
    TaskToolOperationOwner,
    TaskType,
    TriggerType,
    WorkspaceRef,
    build_task_snapshot,
    snapshot_hash,
)
from muad_contracts.egress_identity import egress_operation_key
from muad_contracts.skill_invocation import validate_skill_argv
from muad_logging import get_logger
from muad_platform_sdk.host_egress_execution import HostEgressExecution
from muad_platform_sdk.shared_redis import MeteringUnavailable, SharedLimitExceeded
from muad_platform_sdk.skill_access import SkillPlatformContext
from muad_skill_sdk.skill_package import SkillPackage, SkillPackageError, locate_package_root
from muad_skill_sdk.skill_resources import (
    MAX_INLINE_SKILL_BYTES,
    MAX_RESOURCE_PAGE_LINES,
    RESOURCE_PAGE_BYTES,
    ResourceNotTextError,
    line_page,
    resolve_resource,
    resource_index,
)
from sqlalchemy import false, select, true
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..application.agentic.async_dispatch import AsyncCallDispatcher
from ..application.agentic.outputs import RegisteredSkillOutput
from ..application.agentic.suspension import AgenticSuspension
from ..application.execution_lease import ExecutionIdentity
from ..application.runtime_operations import lock_operation
from ..application.skill_command_adjudication import (
    raised_effective_risk,
    task_effective_risk,
)
from ..application.submissions import SubmissionEndpoint, submission_fingerprint
from ..application.task_events import EntityType, TaskEventSeed, TaskEventType, append_events
from ..application.terminal_tasks import lock_task_ancestors
from ..infrastructure.models.task import TaskExecution
from ..infrastructure.task_artifact_client import TaskArtifactClient
from ..infrastructure.task_operation_client import (
    TaskOperationClient,
    TaskOperationError,
)
from .egress_execution import execute_task_skill_with_egress
from .executor import (
    TaskExecutionError,
    apply_worker_result_contract,
    skill_result_facts,
    task_env,
    task_platform_context,
)
from .skill_outputs import register_skill_outputs

logger = get_logger("muad_agent_worker.worker.agentic_skills")

VALID_SKILL_SOURCES = frozenset({"SYSTEM", "ADMIN", "USER"})
ASYNC_RECEIPT_KEY = "async_operation"
MIN_TOOL_TIMEOUT_SEC = 1.0


class AgenticSkillTools:
    """把冻结 Skill 变成模型工具：SYNC 执行、ASYNC 提交并挂起。"""

    def __init__(
        self,
        *,
        task: TaskExecution,
        resolver: SkillArtifactResolver,
        executor: SkillExecutor,
        settings: SharedSettings,
        sessions: async_sessionmaker[AsyncSession] | None,
        suspension: AgenticSuspension,
        operations: TaskOperationClient | None,
        workspace_store: WorkspaceStore | None = None,
        artifacts: TaskArtifactClient | None = None,
        create_async_child: bool = True,
        skills: Mapping[UUID, SnapshotSkill] | None = None,
        egress: HostEgressExecution | None = None,
    ) -> None:
        self._task = task
        self._resolver = resolver
        self._executor = executor
        self._settings = settings
        self._sessions = sessions
        self._suspension = suspension
        self._operations = operations
        self._workspace_store = workspace_store
        self._artifacts = artifacts
        self._create_async_child = create_async_child
        self._skills = dict(skills or {})
        self._egress = egress
        self._dispatcher = (
            AsyncCallDispatcher(operations, ensure_child=self._ensure_child_from_recovery)
            if operations is not None
            else None
        )

    async def call(
        self,
        skill: SnapshotSkill,
        tool_name: str,
        input: Mapping[str, Any],
        argv: Sequence[str],
        *,
        call_id: str,
        args_hash: str | None = None,
    ) -> str | ToolResult:
        try:
            guard_skill_invocation(skill.frontmatter, input_data=input, argv=argv)
        except SkillContractError as exc:
            raise TaskExecutionError(
                "SKILL_INVOCATION_INVALID",
                exc.message,
                retryable=exc.retryable,
                detail=exc.detail,
            ) from exc
        if skill.execution_mode == "ASYNC":
            return await self._submit(tool_name, input, argv, call_id, args_hash=args_hash)
        return await self._execute(skill, input, argv, call_id)

    async def _execute(
        self, skill: SnapshotSkill, input: Mapping[str, Any], argv: Sequence[str], call_id: str
    ) -> str | ToolResult:
        source = skill.source.strip().upper()
        if source not in VALID_SKILL_SOURCES:
            raise TaskExecutionError("SKILL_SOURCE_INVALID", f"invalid frozen skill source: {source!r}")
        lease: WorkspaceLease | None = None
        try:
            workspace, lease = await self._workspace()
            ready_dir = await self._ready(skill)
            request = SkillExecutionRequest(
                ready_dir=ready_dir,
                input=dict(input),
                argv=tuple(argv),
                timeout_sec=self._timeout(),
                source=source,
                workspace_dir=workspace,
                execution_id=str(self._task.id),
                task_attempt=self._task.attempt,
                env=task_env(self._task),
                risk_level=skill.risk_level,
                platform_context=self._platform_context(skill),
            )
            async with AsyncExitStack() as stack:
                request = await apply_worker_result_contract(
                    request, self._task, skill.model_dump(mode="json"), self._settings, stack,
                    require_pinned=False,
                )
                result = await execute_task_skill_with_egress(
                    self._executor, request, task=self._task, skill_key=self._skill_key(skill),
                    settings=self._settings, sessions=self._sessions,
                    operation_key=egress_operation_key("TOOL_CALL", call_id), egress=self._egress,
                )
        except SkillExecutionError as exc:
            message = exc.message
            if exc.platform_sessions:
                message = f"{message}; {_platform_summary(exc.platform_sessions)}"
            raise TaskExecutionError(
                exc.code if exc.code == "SKILL_RESULT_INVALID" else "SKILL_EXECUTION_FAILED",
                message,
                platform_sessions=exc.platform_sessions,
            ) from exc
        except SharedLimitExceeded as exc:
            code = "LOCAL_BUDGET_EXHAUSTED" if exc.kind == "TOTAL" else "LOCAL_RATE_LIMITED"
            raise TaskExecutionError(code, str(exc), retryable=False) from exc
        except MeteringUnavailable:
            raise TaskExecutionError(
                "EGRESS_METERING_UNAVAILABLE", "shared metering unavailable", retryable=False
            ) from None
        finally:
            if lease is not None:
                await self._release(lease)
        registration_failures: list[dict[str, str]] = []
        outputs = await register_skill_outputs(
            self._artifacts,
            self._task,
            result,
            purpose="TOOL_RESULT",
            failures=registration_failures,
        )
        return _result_text(
            result,
            outputs=outputs,
            registration_failures=registration_failures,
            call_id=call_id,
        )

    async def _submit(
        self, tool_name: str, input: Mapping[str, object], argv: Sequence[str],
        call_id: str, *, args_hash: str | None = None,
    ) -> str:
        if self._dispatcher is None or self._operations is None:
            raise TaskExecutionError(
                "ASYNC_OPERATION_UNAVAILABLE", "async operations are not configured", retryable=False
            )
        arguments = {"input": dict(input), "argv": list(argv)}
        task = self._task
        try:
            view = await self._operations.submit(
                tenant_id=task.tenant_id, actor_user_id=task.actor_user_id, execution_id=task.id,
                call_id=call_id, tool_name=tool_name, arguments=arguments, input_hash=args_hash,
            )
            state = await self._dispatcher.ensure(
                view, tenant_id=task.tenant_id, actor_user_id=task.actor_user_id, execution_id=task.id,
                call_id=call_id, tool_name=tool_name, submitted=arguments, prepared_hash=args_hash,
            )
        except TaskOperationError as exc:
            raise TaskExecutionError(exc.code, str(exc)) from exc
        if state.content is not None:
            self._suspension.clear_operation(call_id)
            return state.content
        self._suspension.stage_operation(state.mark)
        return json.dumps(
            {ASYNC_RECEIPT_KEY: {
                "operation_id": str(state.mark.operation_id),
                "status": state.mark.status.value,
                "tool_name": tool_name,
            }},
            ensure_ascii=False,
        )

    async def load_skill(self, skill_key: str) -> str:
        skill = next((item for item in self._skills.values() if item.key == skill_key), None)
        if skill is None:
            raise TaskExecutionError("SKILL_NOT_EFFECTIVE", f"skill is not effective: {skill_key}")
        root = await self._package_root(skill)
        try:
            package = await asyncio.to_thread(SkillPackage.load, root)
        except SkillPackageError as exc:
            raise TaskExecutionError("SKILL_PACKAGE_INVALID", exc.message) from exc
        resources, index_truncated = await asyncio.to_thread(resource_index, root)
        raw = package.instructions.encode("utf-8")
        data: dict[str, object] = {
            "manifest": {"key": skill.key, "name": skill.frontmatter.get("name", skill.key)},
            "instructions": raw[:MAX_INLINE_SKILL_BYTES].decode("utf-8", errors="ignore"),
            "resources": resources,
        }
        if len(raw) > MAX_INLINE_SKILL_BYTES or package.instructions_truncated:
            data["instructions_ref"] = {"skill_key": skill_key, "path": "SKILL.md"}
            data["instructions_truncated"] = True
        if index_truncated:
            data["resource_index_truncated"] = True
        return json.dumps(data, ensure_ascii=False)

    async def read_skill_resource(
        self,
        skill_key: str,
        relative: str,
        *,
        offset_line: int = 0,
        limit_lines: int = MAX_RESOURCE_PAGE_LINES,
    ) -> str:
        skill = next((item for item in self._skills.values() if item.key == skill_key), None)
        if skill is None:
            raise TaskExecutionError("SKILL_NOT_EFFECTIVE", f"skill is not effective: {skill_key}")
        root = (await self._package_root(skill)).resolve()
        try:
            target = resolve_resource(root, relative)
        except ValueError as exc:
            raise TaskExecutionError(
                "SKILL_RESOURCE_NOT_FOUND", f"resource is not readable: {relative}"
            ) from exc
        try:
            content, next_line, truncated, total_lines = await asyncio.to_thread(
                line_page,
                target,
                offset_line=offset_line,
                limit_lines=limit_lines,
                byte_limit=RESOURCE_PAGE_BYTES,
            )
        except ResourceNotTextError as exc:
            raise TaskExecutionError(
                "SKILL_RESOURCE_NOT_TEXT", f"resource is not UTF-8 text: {relative}"
            ) from exc
        except OSError as exc:
            raise TaskExecutionError(
                "SKILL_RESOURCE_NOT_FOUND", f"resource is not readable: {relative}"
            ) from exc
        return json.dumps(
            {
                "path": relative,
                "content": content,
                "next_offset_line": next_line,
                "truncated": truncated,
                "total_lines": total_lines,
            },
            ensure_ascii=False,
        )

    async def search_skills(self, query: str) -> str:
        term = query.casefold().strip()
        matches = [
            {"key": skill.key, "name": skill.frontmatter.get("name", skill.key)}
            for skill in self._skills.values()
            if not term or term in skill.key.casefold()
            or term in str(skill.frontmatter.get("name", "")).casefold()
        ]
        return json.dumps({"total_matches": len(matches), "skills": matches}, ensure_ascii=False)

    async def ensure_child(
        self,
        *,
        call_id: str,
        operation_id: UUID,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> UUID | None:
        return await self._ensure_child_from_recovery(
            call_id, operation_id, tool_name, arguments
        )

    async def _ensure_child_from_recovery(
        self,
        call_id: str,
        operation_id: UUID,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> UUID | None:
        if not self._create_async_child:
            return None
        skill_id = _skill_id_from_tool_name(tool_name)
        skill = self._skills.get(skill_id) if skill_id is not None else None
        if skill is None or skill.execution_mode != "ASYNC":
            raise TaskExecutionError(
                "ASYNC_OPERATION_UNAVAILABLE",
                f"frozen skill is not available for recovery: {tool_name}",
            )
        raw_input = arguments.get("input")
        if not isinstance(raw_input, Mapping) or arguments.keys() - {"input", "argv"}:
            raise TaskExecutionError("TOOL_OPERATION_INPUT_MISMATCH", "invalid frozen skill arguments")
        input_data = dict(raw_input)
        raw_argv = arguments.get("argv")
        try:
            argv = validate_skill_argv(raw_argv) if raw_argv is not None else ()
            guard_skill_invocation(skill.frontmatter, input_data=input_data, argv=argv)
        except ValueError as exc:
            raise TaskExecutionError("SKILL_INVOCATION_INVALID", str(exc), retryable=False) from exc
        return await self._ensure_child_task(
            skill,
            input_data,
            argv,
            call_id=call_id,
            operation_id=operation_id,
            tool_name=tool_name,
        )

    async def _ensure_child_task(
        self, skill: SnapshotSkill, input: Mapping[str, object], argv: Sequence[str],
        *, call_id: str, operation_id: UUID, tool_name: str,
    ) -> UUID | None:
        """直建和补建与取消持有同一操作锁。操作、子执行及排队事件只能一起提交。"""
        if self._sessions is None:
            raise TaskExecutionError(
                "ASYNC_OPERATION_UNAVAILABLE", "async skill child task needs a session factory"
            )
        task = self._task
        identity = ExecutionIdentity.from_task(task)
        key = f"task-operation:{operation_id}:submit"
        values = self._child_values(skill, input, argv, uuid4(), call_id, operation_id, key)
        fingerprint = submission_fingerprint(
            endpoint=SubmissionEndpoint.TASKS, tenant_id=task.tenant_id, actor_user_id=task.actor_user_id,
            target_id=operation_id, action={
                "parent_id": str(task.id), "call_id": call_id, "tool_name": tool_name,
                "input": dict(input), "snapshot_hash": values["snapshot_hash"],
            },
        )
        async with self._sessions.begin() as session:
            with session.no_autoflush:
                try:
                    operation = await lock_operation(
                        session, task.tenant_id, operation_id,
                        owner=TaskToolOperationOwner(task_execution_id=task.id),
                        source_tool_call_id=call_id, actor_user_id=task.actor_user_id,
                    )
                except AppError as exc:
                    raise TaskExecutionError(exc.code, str(exc), retryable=False) from exc
                if operation.cancel_requested:
                    return None
                if operation.submission_hash is not None and operation.submission_hash != fingerprint:
                    raise TaskExecutionError("TOOL_OPERATION_INPUT_MISMATCH", "mismatch", retryable=False)
                await lock_task_ancestors(session, task)
                now = await identity.lock_active(session)
                if operation.task_id is not None:
                    if not operation.submission_hash or operation.completion_mode != CompletionMode.JOIN:
                        raise TaskExecutionError("TOOL_RESULT_BINDING_MISMATCH", "invalid child binding")
                    return await self._existing_child(session, values, operation.task_id)
                if operation.submission_hash is not None or operation.completion_mode is not None:
                    raise TaskExecutionError("TOOL_RESULT_BINDING_MISMATCH", "missing child", retryable=False)
                child_id = await self._insert_child(session, values, now)
                operation.task_id, operation.submission_hash = child_id, fingerprint
                operation.completion_mode, operation.update_time = CompletionMode.JOIN, now
                return child_id

    async def _insert_child(
        self, session: AsyncSession, values: dict[str, object], now: datetime,
    ) -> UUID:
        child_id = await session.scalar(
            pg_insert(TaskExecution).values(**values, not_before=now)
            .on_conflict_do_nothing(
                index_elements=[TaskExecution.tenant_id, TaskExecution.idempotency_key],
                index_where=TaskExecution.is_deleted == false(),
            )
            .returning(TaskExecution.id)
        )
        if child_id is None:
            return await self._existing_child(session, values, None)
        queued = TaskEventSeed(
            tenant_id=self._task.tenant_id, entity_type=EntityType.EXECUTION,
            entity_id=child_id, event_type=TaskEventType.QUEUED,
            payload={"idempotency_key": values["idempotency_key"]}, occurred_at=now,
        )
        key = (self._task.tenant_id, queued.entity_type, child_id)
        await append_events(session, [queued], new_entities=[key])
        return child_id

    async def _existing_child(
        self, session: AsyncSession, values: Mapping[str, object], bound_id: UUID | None,
    ) -> UUID:
        """幂等键只用于找行。绑定、指纹和子身份必须全部相符，缺件不可另建。"""
        row_id = await session.scalar(
            select(TaskExecution.id).where(
                TaskExecution.id == bound_id if bound_id is not None else true(),
                TaskExecution.tenant_id == self._task.tenant_id,
                TaskExecution.idempotency_key == values["idempotency_key"],
                TaskExecution.parent_id == self._task.id,
                TaskExecution.root_id == values["root_id"],
                TaskExecution.agent_id == self._task.agent_id,
                TaskExecution.actor_user_id == self._task.actor_user_id,
                TaskExecution.source_run_id.is_(None),
                TaskExecution.source_operation_id == values["source_operation_id"],
                TaskExecution.source_tool_call_id == values["source_tool_call_id"],
                TaskExecution.completion_mode == CompletionMode.JOIN,
                TaskExecution.task_type == TaskType.SKILL.value,
                TaskExecution.skill_id == values["skill_id"],
                TaskExecution.skill_artifact_id == values["skill_artifact_id"],
                TaskExecution.skill_execution_mode == SkillExecutionMode.ASYNC.value,
                TaskExecution.input_json == values["input_json"],
                TaskExecution.snapshot_hash == values["snapshot_hash"],
                TaskExecution.is_deleted.is_(False),
            ).with_for_update()
        )
        if row_id is None:
            raise TaskExecutionError("TOOL_RESULT_BINDING_MISMATCH", "invalid child", retryable=False)
        return row_id

    def _child_values(
        self, skill: SnapshotSkill, input: Mapping[str, Any], argv: Sequence[str],
        child_id: UUID, call_id: str, operation_id: UUID, idempotency_key: str,
    ) -> dict[str, object]:
        snapshot = _child_task_snapshot(self._task, skill, argv)
        return {
            "id": child_id,
            "tenant_id": self._task.tenant_id,
            "parent_id": self._task.id,
            "root_id": self._task.root_id or self._task.id,
            "source_operation_id": operation_id,
            "source_tool_call_id": call_id,
            "completion_mode": CompletionMode.JOIN,
            "agent_id": self._task.agent_id,
            "actor_user_id": self._task.actor_user_id,
            "task_type": TaskType.SKILL.value,
            "skill_id": skill.skill_id,
            "skill_artifact_id": skill.artifact_id,
            "skill_execution_mode": skill.execution_mode,
            "trigger_type": TriggerType.IMMEDIATE.value,
            "status": TaskStatus.QUEUED.value,
            "input_json": dict(input),
            "execution_snapshot_schema_version": snapshot["schema_version"],
            "execution_snapshot_json": snapshot,
            "snapshot_hash": snapshot_hash(snapshot),
            "idempotency_key": idempotency_key,
            "priority": self._task.priority,
            "attempt": 0,
            "max_attempts": 1,
            "deadline_at": self._task.deadline_at,
        }

    async def _workspace(self) -> tuple[Any, WorkspaceLease | None]:
        if self._workspace_store is None:
            layout = workspace_layout_from_settings(self._settings)
            return (
                layout.workspace_dir(
                    tenant_id=self._task.tenant_id,
                    user_id=str(self._task.actor_user_id),
                    agent_id=str(self._task.agent_id),
                ),
                None,
            )
        try:
            lease = await self._workspace_store.acquire(
                tenant_id=self._task.tenant_id,
                user_id=str(self._task.actor_user_id),
                agent_id=str(self._task.agent_id),
                execution_id=str(self._task.id),
                run_id=str(self._task.source_run_id or ""),
                task_id=str(self._task.id),
                lease_sec=max(60.0, self._timeout() + 30.0),
            )
        except WorkspaceQuotaExceeded as exc:
            raise TaskExecutionError("WORKSPACE_QUOTA_EXCEEDED", str(exc), retryable=False) from exc
        except WorkspaceDeleting as exc:
            raise TaskExecutionError("WORKSPACE_DELETING", str(exc), retryable=False) from exc
        except WorkspaceUnavailable as exc:
            raise TaskExecutionError("WORKSPACE_UNAVAILABLE", str(exc)) from exc
        return lease.workspace_dir, lease

    async def _release(self, lease: WorkspaceLease) -> None:
        assert self._workspace_store is not None
        try:
            await self._workspace_store.finish(lease)
        except Exception as exc:  # noqa: BLE001 - 释放失败不得覆盖执行结果
            logger.warning("agentic_skill_workspace_release_failed", extra={"error": type(exc).__name__})

    async def _ready(self, skill: SnapshotSkill) -> Any:
        try:
            return await self._resolver.ensure(
                artifact_id=str(skill.artifact_id),
                storage_key=skill.storage_key,
                checksum=skill.checksum,
            )
        except SkillArtifactCacheError as exc:
            raise TaskExecutionError(exc.code, f"skill artifact rejected: {exc.code}") from exc

    async def _package_root(self, skill: SnapshotSkill) -> Path:
        """缓存是 zip 原样解包，可能带一层包装目录；定位规则与导入/运行时共用。"""
        ready_dir = Path(await self._ready(skill))
        try:
            root, _ = await asyncio.to_thread(locate_package_root, ready_dir)
        except SkillPackageError as exc:
            raise TaskExecutionError("SKILL_PACKAGE_INVALID", exc.message) from exc
        except OSError as exc:
            raise TaskExecutionError(
                "SKILL_ARTIFACT_UNAVAILABLE", f"skill artifact is unreadable: {exc}"
            ) from exc
        return root

    def _timeout(self) -> float:
        remaining = (self._task.deadline_at - datetime.now(UTC)).total_seconds()
        return max(MIN_TOOL_TIMEOUT_SEC, remaining)

    def _skill_key(self, skill: SnapshotSkill) -> str | None:
        return skill.key or str(skill.skill_id)

    def _platform_context(self, skill: SnapshotSkill) -> SkillPlatformContext:
        return task_platform_context(self._task, skill.frontmatter, settings=self._settings)


def _platform_summary(report: dict[str, object]) -> str:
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


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _skill_id_from_tool_name(name: str) -> UUID | None:
    parts = name.split("::")
    if len(parts) != 3 or parts[0] != "skill":
        return None
    try:
        return UUID(parts[1])
    except ValueError:
        return None


def _child_task_snapshot(
    task: TaskExecution, skill: SnapshotSkill, argv: Sequence[str]
) -> dict[str, Any]:
    """子 Task 的 SKILL 快照：单 Skill + 冻结 workspace，与立即 Skill 任务同形。"""
    raw = _mapping(task.execution_snapshot_json)
    agent_raw = _mapping(raw.get("agent"))
    model_raw = _mapping(raw.get("model"))
    model_json = _mapping(model_raw.get("model_json"))
    agent = ResolvedAgent(
        id=UUID(str(agent_raw.get("id"))),
        key=str(agent_raw.get("key") or "task-agent"),
        revision=int(agent_raw.get("revision") or 1),
        instructions=str(agent_raw.get("instructions") or ""),
        runtime_config=dict(_mapping(agent_raw.get("runtime_config"))),
    )
    model = ResolvedModel(
        id=UUID(str(model_raw.get("id"))),
        revision=int(model_raw.get("revision") or 1),
        protocol="OPENAI",
        model_id=str(model_json.get("model_id") or "unknown"),
        base_url=str(model_json.get("base_url") or ""),
        params=dict(_mapping(model_json.get("params"))),
    )
    key = skill.key or str(skill.skill_id)
    resolved = ResolvedSkill(
        skill_id=skill.skill_id,
        artifact_id=skill.artifact_id,
        key=key,
        name=str(skill.frontmatter.get("name") or key),
        risk_level=cast(Literal["high", "normal"], skill.risk_level),
        description=str(skill.frontmatter.get("description") or ""),
        version=skill.version,
        checksum=skill.checksum,
        storage_key=skill.storage_key,
        execution_mode=SkillExecutionMode(skill.execution_mode),
        frontmatter=dict(skill.frontmatter),
        source=SkillSource(skill.source),
    )
    snapshot = build_task_snapshot(
        agent=agent,
        model=model,
        skill=resolved,
        workspace=WorkspaceRef(
            tenant_id=task.tenant_id,
            user_id=task.actor_user_id,
            agent_id=task.agent_id,
        ),
        argv=tuple(argv),
    )
    # 父任务前向窗口 + 当前 skill 风险合成子任务继承的 effective_risk（高危 skill 粘性传播）。
    inherited = raised_effective_risk(task_effective_risk(task), skill.risk_level)
    if inherited is not None:
        snapshot["effective_risk"] = inherited
    return snapshot


def _registration_records(
    result: SkillExecutionResult,
    outputs: Sequence[RegisteredSkillOutput],
    registration_failures: Sequence[Mapping[str, str]],
) -> tuple[OutputRegistrationRecord, ...]:
    by_path = {
        Path(item.relative_path).as_posix(): item
        for item in outputs
    }
    failures = {
        Path(str(item.get("relative_path") or "")).as_posix(): str(
            item.get("error_code") or "OUTPUT_NOT_REGISTERED"
        )
        for item in registration_failures
    }
    records: list[OutputRegistrationRecord] = []
    for output in result.outputs:
        key = Path(output.relative_path).as_posix()
        registered = by_path.get(key)
        if registered is not None:
            records.append(
                OutputRegistrationRecord(
                    relative_path=output.relative_path,
                    checksum=registered.checksum,
                    artifact_id=str(registered.artifact_id),
                    version=str(registered.version),
                )
            )
        else:
            records.append(
                OutputRegistrationRecord(
                    relative_path=output.relative_path,
                    checksum=output.checksum,
                    error_code=failures.get(key) or "OUTPUT_NOT_REGISTERED",
                )
            )
    return tuple(records)


def _result_text(
    result: SkillExecutionResult,
    *,
    outputs: Sequence[RegisteredSkillOutput] = (),
    registration_failures: Sequence[Mapping[str, str]] = (),
    call_id: str = "",
) -> str | ToolResult:
    outcome = skill_result_outcome(
        status=result.status.value,
        exit_code=result.exit_code,
        stdout=result.stdout,
        stderr=result.stderr,
        result=result.result,
        execution_status=result.execution_status,
        business_conclusion=result.business_conclusion,
        result_error_code=result.result_error_code,
        output_truncated=result.output_truncated,
        execution_started=result.execution_started,
        output_notice=result.output_notice,
        profile_failure_cause=(
            result.profile_failure_cause.value
            if result.profile_failure_cause is not None
            else None
        ),
    )
    report = output_registration_report(
        result,
        _registration_records(result, outputs, registration_failures),
        tool_call_id=call_id,
    )
    outcome = apply_output_report(outcome, report)
    output_payload = [item.as_payload() for item in outputs]
    if outcome.is_failure or result.status is not SkillExecutionStatus.SUCCEEDED:
        # 失败结果交给模型决定是否重试；不要在这里抛 TaskExecutionError，否则模型看不到。
        payload: dict[str, Any] = {
            "status": result.status.value,
            **skill_result_facts(result),
            "stdout": result.stdout,
            "stderr": result.stderr,
            "result": result.result,
            "output_notice": result.output_notice,
            "output_truncated": result.output_truncated,
            "outputs": output_payload,
            "required_count": report.required_count,
            "all_required_registered": report.all_required_registered,
            "registration_failures": [dict(item) for item in report.failures],
            "artifact_refs": [item.as_payload() for item in report.artifact_refs],
        }
        if outcome.evidence.diagnostic:
            payload["diagnostic"] = dict(outcome.evidence.diagnostic)
        if outcome.error_code:
            payload["error"] = {
                "code": outcome.error_code,
                "message": outcome.error_message,
                "retryable": outcome.retryable,
            }
            payload["error_code"] = outcome.error_code
        return ToolResult(json.dumps(payload, ensure_ascii=False), outcome=outcome)
    if result.execution_status is not None:
        payload = {
            **skill_result_facts(result),
            "status": result.status.value,
            "result": result.result,
        }
        if output_payload:
            payload["outputs"] = output_payload
        return ToolResult(json.dumps(payload, ensure_ascii=False), outcome=outcome)
    if result.result is not None:
        payload = dict(result.result)
        if output_payload:
            payload["outputs"] = output_payload
        return json.dumps(payload, ensure_ascii=False)
    if output_payload:
        return json.dumps(
            {"status": result.status.value, "stdout": result.stdout, "outputs": output_payload},
            ensure_ascii=False,
        )
    return result.stdout


__all__ = ["ASYNC_RECEIPT_KEY", "AgenticSkillTools"]
