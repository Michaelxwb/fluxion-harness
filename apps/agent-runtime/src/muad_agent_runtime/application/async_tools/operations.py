"""Reserve immutable tool intentions under the Run lock before any HTTP."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

from muad_agent_core.tools import ToolError
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    RETRY_SAFETY_POLICY_KEY,
    TASK_SNAPSHOT_SCHEMA_VERSION,
    AsyncToolPolicy,
    CompletionMode,
    ControlCommand,
    CreateTaskRequest,
    OperationErrorPhase,
    OperationKind,
    OperationStatus,
    ResolvedSkill,
    RunStatus,
    RuntimeOperationInput,
    TaskStatus,
    TaskType,
    ToolRetrySafety,
    ToolSubmissionReceipt,
    canonical_json,
    frozen_retry_safety,
    snapshot_hash,
    task_retry_safety,
)
from muad_contracts.canonical import ensure_strict_json
from muad_contracts.skill_invocation import validate_skill_argv
from pydantic import JsonValue, TypeAdapter
from sqlalchemy import false, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ...infrastructure.db_clock import database_now
from ...infrastructure.models.async_tools import ToolControlOutbox, ToolOperation
from ...infrastructure.models.runtime import RunRecord, RuntimeSnapshot
from ...infrastructure.runtime_snapshot_store import (
    RuntimeSnapshotStore,
    RuntimeSnapshotUnavailable,
    snapshot_from_columns,
)
from ..run_events import EventWriter
from ..runtime_wakeup import arm_runtime_wakeup_on_commit
from ..skill_invocation_guard import SkillContractError, guard_skill_invocation
from ..task_client import TaskSubmissionContext, build_task_snapshot
from ..tool_result_receipts import OP_TERMINAL, lock_run_source
from ..worker_errors import WorkerResponseError

if TYPE_CHECKING:
    from .control_dispatcher import ControlDispatcher

SUBMISSION_UNCONFIRMED = "SUBMISSION_UNCONFIRMED"
JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
#: 仍占用 per-Run 后台任务并发的 operation 状态；结果已收到/已物化/终态不再占。
ACTIVE_OPERATION_STATUSES = (
    OperationStatus.SUBMIT_PENDING,
    OperationStatus.SUBMITTED,
    OperationStatus.TASK_ACCEPTED,
    OperationStatus.RUNNING,
)


async def _source(session: AsyncSession, context: TaskSubmissionContext) -> tuple[RunRecord, RuntimeSnapshot]:
    run = await session.scalar(
        select(RunRecord).where(
            RunRecord.id == context.source_run_id,
            RunRecord.tenant_id == context.tenant_id,
            RunRecord.is_deleted.is_(False),
        )
    )
    if run is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    run, _ = await lock_run_source(session, context.tenant_id, run)
    if run.user_id != context.actor_user_id or run.agent_id != context.agent.id:
        raise AppError(ErrorCode.FORBIDDEN)
    if run.snapshot_id is None:
        raise AppError(ErrorCode.RUN_CHECKPOINT_INVALID)
    try:
        row = await RuntimeSnapshotStore(session).load_columns(
            run.snapshot_id,
            context.tenant_id,
            ("id", "skill_catalog_json", "policy_json"),
        )
    except RuntimeSnapshotUnavailable as exc:
        raise AppError(ErrorCode.RUN_CHECKPOINT_INVALID) from exc
    if row is None:
        raise AppError(ErrorCode.RUN_CHECKPOINT_INVALID)
    return run, snapshot_from_columns(row, tenant_id=context.tenant_id)


def _authorize(snapshot: RuntimeSnapshot, skill: ResolvedSkill) -> None:
    frozen = next((row for row in snapshot.skill_catalog_json if row.get("key") == skill.key), None)
    if frozen is None or ResolvedSkill.model_validate(frozen) != skill:
        raise AppError(ErrorCode.FORBIDDEN)


async def _capacity(session: AsyncSession, run: RunRecord, policy: AsyncToolPolicy) -> None:
    count = await session.scalar(
        select(func.count())
        .select_from(ToolOperation)
        .where(
            ToolOperation.tenant_id == run.tenant_id,
            ToolOperation.run_id == run.id,
            ToolOperation.operation_kind == OperationKind.TASK,
            ToolOperation.is_deleted.is_(False),
            ToolOperation.status.in_(ACTIVE_OPERATION_STATUSES),
        )
    )
    if (count or 0) >= policy.pending_operation_limit:
        raise AppError(ErrorCode.TOOL_OPERATION_CAPACITY_EXCEEDED)


def _submission(
    context: TaskSubmissionContext,
    skill: ResolvedSkill,
    input_data: dict[str, JsonValue],
    run: RunRecord,
    policy: AsyncToolPolicy,
    mode: CompletionMode,
    call_id: str,
    retry_safety: ToolRetrySafety | None,
    argv: tuple[str, ...] = (),
) -> CreateTaskRequest:
    operation_id = uuid4()
    snapshot, _ = build_task_snapshot(context, skill, argv=argv)
    snapshot["egress_enabled"] = context.egress_enabled
    budget = JSON_OBJECT.validate_python(snapshot["budget"])
    budget.update({"max_attempts": 1, "async_tools": policy.model_dump(mode="json")})
    # 冻结一次（design §3.6）：可信 retry_safety 只认 Owner 侧工具声明，未知/未声明/非法一律
    # NON_RETRYABLE；覆盖 runtime_config 混入的同名键与提示字段，重试/恢复不刷新、不重解析。
    budget[RETRY_SAFETY_POLICY_KEY] = frozen_retry_safety(
        {RETRY_SAFETY_POLICY_KEY: retry_safety}
    ).value
    if mode is CompletionMode.JOIN:
        if run.deadline_at is None:
            raise AppError(ErrorCode.RUN_CHECKPOINT_INVALID)
        budget["run_deadline_at"] = run.deadline_at.isoformat()
    snapshot["budget"] = budget
    route = context.delivery_route if mode is CompletionMode.DETACH else None
    return CreateTaskRequest(
        tenant_id=run.tenant_id,
        agent_id=run.agent_id,
        actor_user_id=run.user_id,
        source_run_id=run.id,
        runtime_operation=RuntimeOperationInput(
            operation_id=operation_id,
            source_run_id=run.id,
            source_tool_call_id=call_id,
            completion_mode=mode,
        ),
        task_type=TaskType.SKILL,
        skill_id=skill.skill_id,
        skill_artifact_id=skill.artifact_id,
        skill_execution_mode=skill.execution_mode,
        input=input_data,
        execution_snapshot=snapshot,
        execution_snapshot_schema_version=TASK_SNAPSHOT_SCHEMA_VERSION,
        snapshot_hash=snapshot_hash(snapshot),
        idempotency_key=f"runtime-op:{operation_id}:submit",
        delivery_route=route,
    )


async def reserve_operation(
    factory: async_sessionmaker[AsyncSession], context: TaskSubmissionContext, *,
    skill: ResolvedSkill,
    input_data: Mapping[str, object],
    call_id: str,
    completion_mode: CompletionMode,
    retry_safety: ToolRetrySafety | None = None,
    argv: tuple[str, ...] = (),
    claim_submit: Callable[[ToolControlOutbox], None] | None = None,
) -> ToolOperation:
    data = JSON_OBJECT.validate_python(ensure_strict_json(dict(input_data)))
    try:
        guard_skill_invocation(skill.frontmatter, input_data=data, argv=argv)
    except SkillContractError as exc:
        raise ToolError(
            "SKILL_INVOCATION_INVALID",
            exc.message,
            detail=exc.detail,
            diagnostic=exc.diagnostic,
            retryable=exc.retryable,
        ) from exc
    argv = validate_skill_argv(argv)
    fingerprint = _input_hash(skill, data, completion_mode, argv=argv)
    async with factory() as session, session.begin():
        run, snapshot = await _source(session, context)
        _authorize(snapshot, skill)
        existing = await session.scalar(
            select(ToolOperation).where(
                ToolOperation.run_id == run.id,
                ToolOperation.tenant_id == run.tenant_id,
                ToolOperation.source_tool_call_id == call_id,
                ToolOperation.is_deleted.is_(False),
            )
        )
        if existing is not None:
            if existing.input_hash != fingerprint:
                raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
            session.expunge(existing)
            return existing
        if run.status != RunStatus.RUNNING or run.cancel_requested:
            raise AppError(ErrorCode.RUN_BUSY)
        now = await database_now(session)
        if run.deadline_at is None or run.deadline_at <= now:
            raise AppError(ErrorCode.RUN_CHECKPOINT_INVALID)
        policy = AsyncToolPolicy.model_validate(snapshot.policy_json.get("async_tools", {}))
        await _capacity(session, run, policy)
        body = _submission(context, skill, data, run, policy, completion_mode, call_id, retry_safety, argv)
        operation = await _insert_operation(session, body, fingerprint, now=now, claim_submit=claim_submit)
        session.expunge(operation)
    return operation


def frozen_operation_retry_safety(operation: ToolOperation) -> ToolRetrySafety:
    """读取**已冻结**操作策略里的可信 retry_safety（重试/恢复的唯一读口径）。

    只读提交时冻进 `execution_snapshot.budget` 的那一个值：不重新 tools/list、不猜任何提示
    字段（`readOnlyHint` 等从不参与）。缺失/形状不对/非法取值一律 NON_RETRYABLE——与
    `task_retry_safety` 同一口径（本函数只是"从操作行取快照"的那一步）。
    """
    snapshot = operation.submission_json.get("execution_snapshot")
    return task_retry_safety(snapshot if isinstance(snapshot, Mapping) else {})


def _input_hash(
    skill: ResolvedSkill, data: dict[str, JsonValue], mode: CompletionMode, *, argv: tuple[str, ...] = ()
) -> str:
    payload = {"skill": skill.model_dump(mode="json"), "input": data, "mode": mode.value, "argv": list(argv)}
    return "sha256:" + sha256(canonical_json(payload).encode()).hexdigest()


async def _insert_operation(
    session: AsyncSession, body: CreateTaskRequest, fingerprint: str, *, now: datetime,
    claim_submit: Callable[[ToolControlOutbox], None] | None,
) -> ToolOperation:
    source = body.runtime_operation
    assert source is not None
    operation = ToolOperation(
        id=source.operation_id,
        tenant_id=body.tenant_id,
        run_id=source.source_run_id,
        actor_user_id=body.actor_user_id,
        source_tool_call_id=source.source_tool_call_id,
        completion_mode=source.completion_mode,
        status=OperationStatus.SUBMIT_PENDING,
        task_snapshot_hash=body.snapshot_hash,
        input_hash=fingerprint,
        submission_json=JSON_OBJECT.validate_python(body.model_dump(mode="json")),
    )
    session.add(operation)
    await session.flush()
    command = ToolControlOutbox(
        tenant_id=body.tenant_id, operation_id=operation.id,
        command=ControlCommand.SUBMIT, not_before=now, attempts=0,
    )
    # 即时提交先持有首发租约，避免其他实例在提交后抢走命令，使本轮误报待受理。
    if claim_submit is not None:
        claim_submit(command)
    session.add(command)
    await session.flush()
    if claim_submit is None:
        arm_runtime_wakeup_on_commit(session, "control")
    else:
        session.expunge(command)
    return operation


async def cancel_operations(session: AsyncSession, run: RunRecord, *, now: datetime) -> None:
    operations = list(
        await session.scalars(
            select(ToolOperation)
            .where(
                ToolOperation.run_id == run.id,
                ToolOperation.tenant_id == run.tenant_id,
                ToolOperation.is_deleted.is_(False),
                ToolOperation.status.not_in(OP_TERMINAL),
                # 只有任务内部的 JOIN 属于 Run 生命周期；已提交的 DETACH 后台任务独立执行。
                ToolOperation.completion_mode == CompletionMode.JOIN,
            )
            .order_by(ToolOperation.id)
            .with_for_update()
        )
    )
    for operation in operations:
        operation.cancel_requested, operation.status, operation.update_time = (
            True,
            OperationStatus.CANCELLED,
            now,
        )
        if operation.operation_kind != OperationKind.LOCAL_SKILL:
            await add_cancel_command(session, operation, now)


async def add_cancel_command(session: AsyncSession, operation: ToolOperation, now: datetime) -> None:
    from sqlalchemy.dialects.postgresql import insert

    inserted = await session.scalar(
        insert(ToolControlOutbox)
        .values(
            tenant_id=operation.tenant_id,
            operation_id=operation.id,
            command=ControlCommand.CANCEL_OPERATION,
            not_before=now,
        )
        .on_conflict_do_nothing(
            index_elements=[ToolControlOutbox.operation_id, ToolControlOutbox.command],
            index_where=ToolControlOutbox.is_deleted == false(),
        )
        .returning(ToolControlOutbox.id)
    )
    if inserted is not None:
        arm_runtime_wakeup_on_commit(session, "control")


def _submission_error(row: ToolOperation, locale: str) -> AppError:
    code = row.error_code
    if row.error_phase == OperationErrorPhase.SUBMIT and code is not None and code != SUBMISSION_UNCONFIRMED:
        return WorkerResponseError({"code": code}, locale, outcome_known=True, sent=True)
    return AppError(code or ErrorCode.COMMON_INTERNAL_ERROR)


class DurableTaskSubmitter:
    def __init__(self, factory: async_sessionmaker[AsyncSession], dispatcher: ControlDispatcher) -> None:
        self._factory, self._dispatcher = factory, dispatcher

    async def submit_task(
        self,
        context: TaskSubmissionContext,
        *,
        skill: ResolvedSkill,
        input_data: Mapping[str, object],
        call_id: str,
        completion_mode: CompletionMode,
        retry_safety: ToolRetrySafety | None = None,
        argv: tuple[str, ...] = (),
    ) -> dict[str, JsonValue]:
        first_claim: ToolControlOutbox | None = None

        def claim_submit(command: ToolControlOutbox) -> None:
            nonlocal first_claim
            self._dispatcher.lease_command(command, command.not_before)
            first_claim = command

        operation = await reserve_operation(
            self._factory, context, skill=skill, input_data=input_data, call_id=call_id,
            completion_mode=completion_mode, retry_safety=retry_safety, argv=argv, claim_submit=claim_submit,
        )
        try:
            async with asyncio.timeout(5):
                await self._dispatcher.dispatch_operation(operation.id, claim=first_claim)
        except TimeoutError:
            # Attempt was committed before IO; the leased outbox remains recoverable.
            self._dispatcher.report_pending_timeout()
        return await self._receipt(context, operation)

    async def _receipt(
        self, context: TaskSubmissionContext, operation: ToolOperation,
    ) -> dict[str, JsonValue]:
        async with self._factory() as session:
            row = await session.get(ToolOperation, operation.id)
            assert row is not None
            if row.status == OperationStatus.FAILED:
                raise _submission_error(row, context.locale)
            task_status = await _admitted_status(session, row) if row.task_id else None
            receipt = ToolSubmissionReceipt(
                status="SUBMITTED" if row.task_id else "SUBMISSION_PENDING",
                operation_id=row.id,
                task_id=row.task_id,
                task_status=task_status,
                completion_mode=row.completion_mode,
            )
            result = JSON_OBJECT.validate_python(receipt.model_dump(mode="json"))
            if (
                row.completion_mode == CompletionMode.DETACH and row.task_id is not None
                and row.submitted_at is not None and not row.cancel_requested
                and row.status not in (OperationStatus.LATE, OperationStatus.CANCELLED)
            ):
                context.accepted_tasks[row.source_tool_call_id] = row.task_id
        if receipt.task_id is None:
            result["pending_reason"] = "DURABLE_ADMISSION_UNCONFIRMED"
            await _record_pending(self._factory, context, operation)
        return result


async def _record_pending(
    factory: async_sessionmaker[AsyncSession], context: TaskSubmissionContext, operation: ToolOperation
) -> None:
    from uuid import NAMESPACE_URL, uuid5


    async with factory() as session, session.begin():
        run, _ = await _source(session, context)
        current = await session.scalar(
            select(ToolOperation)
            .where(
                ToolOperation.id == operation.id,
                ToolOperation.tenant_id == run.tenant_id,
                ToolOperation.is_deleted.is_(False),
            )
            .with_for_update()
        )
        if (
            current is not None
            and current.status == OperationStatus.SUBMIT_PENDING
            and not run.cancel_requested
        ):
            await EventWriter(session).append(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                event_type="TOOL_SUBMISSION_PENDING",
                stream_type="tool.submission_pending",
                source_event_id=uuid5(NAMESPACE_URL, f"muad:tool-operation:{operation.id}:pending"),
                payload={
                    "event_version": 1,
                    "operation_id": str(operation.id),
                    "task_id": None,
                    "completion_mode": operation.completion_mode.value,
                    "reason": "DURABLE_ADMISSION_UNCONFIRMED",
                },
            )


async def _admitted_status(session: AsyncSession, operation: ToolOperation) -> TaskStatus:
    from ...infrastructure.models.async_tools import ToolResultInbox
    from ...infrastructure.models.runtime import CanonicalEvent

    inbox = await session.scalar(
        select(ToolResultInbox).where(
            ToolResultInbox.operation_id == operation.id,
            ToolResultInbox.tenant_id == operation.tenant_id,
            ToolResultInbox.is_deleted.is_(False),
        )
    )
    if inbox is not None:
        return TaskStatus(str(inbox.payload_json["terminal_status"]))
    event = await session.scalar(
        select(CanonicalEvent)
        .where(
            CanonicalEvent.run_id == operation.run_id,
            CanonicalEvent.tenant_id == operation.tenant_id,
            CanonicalEvent.event_type == "TOOL_TASK_ACCEPTED",
            CanonicalEvent.is_deleted.is_(False),
            CanonicalEvent.payload_json["operation_id"].astext == str(operation.id),
        )
        .order_by(CanonicalEvent.seq.desc())
        .limit(1)
    )
    if event is None:
        raise AppError(ErrorCode.RUN_CHECKPOINT_INVALID)
    return TaskStatus(str(event.payload_json["task_status"]))
