"""One transactional terminal CAS, event, JOIN publication and PUSH delivery boundary.

锁序（设计 §3.3.12/§3.5.3）：`runtime_operation → Schedule → Fire → root Execution →
parent`。立即任务没有 operation 之外的调度行，就从 operation 开始；任何路径都不得先
锁 Execution 再回头取 operation 锁。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from muad_agent_core.tools.outcome import bounded_preview
from muad_contracts import (
    MAX_TOOL_ERROR_MESSAGE_CHARS,
    CompletionMode,
    RunToolOperationOwner,
    TaskStatus,
    TaskToolOperationOwner,
    TerminalStatus,
    ToolResultRequest,
    canonical_json,
)
from muad_logging import get_logger
from muad_logging.redaction import redact_text, redact_value
from pydantic import JsonValue, TypeAdapter
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from sqlalchemy.sql.elements import ColumnElement

from ..infrastructure.models.runtime_operations import RuntimeOperation, RuntimeResultOutbox
from ..infrastructure.models.task import (
    ScheduleFire,
    TaskEvent,
    TaskExecution,
    TaskSchedule,
)
from ..metrics import (
    TASK_EXECUTION_DURATION_SECONDS_METRIC,
    TASK_FAILURE_EVIDENCE_DEGRADED_METRIC,
    TASKS_METRIC,
    increment,
    record_gauge,
    record_outcome,
)
from .task_events import TaskEventType, transition_with_event
from .task_message_outbox import enqueue_task_message_outbox

logger = get_logger(__name__)

NON_TERMINAL = (
    TaskStatus.QUEUED.value,
    TaskStatus.RUNNING.value,
    TaskStatus.WAITING_EXTERNAL.value,
    TaskStatus.WAITING_HUMAN.value,
)
JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
RESULT_STATUS_KEY = "result_status"
RESULT_TEXT_KEY = "text"
NO_CHANGE_STATUS = "no_change"
MAX_REMEMBERED_RESULT_CHARS = 4000


@dataclass(frozen=True, slots=True)
class TerminalChange:
    status: TerminalStatus
    result: dict[str, JsonValue] | None = None
    #: 结果发件的有界投影（大结果外置引用/预览）；任务行仍保存完整 `result`。
    outbox_result: dict[str, JsonValue] | None = None
    error_code: str | None = None
    error_message: str | None = None
    result_artifact_id: UUID | None = None
    cancel_requested: bool = False
    #: 失败分类（`FailureClass`，如 `HUMAN_TIMEOUT`）：终态写入的唯一出口，调用方只给事实。
    failure_class: str | None = None
    #: Worker 失败证据（TaskOutcome/TaskExecutionError 的脱敏有界投影）。
    evidence_preview: str = ""
    output_truncated: bool | None = None
    failure_layer: str | None = None
    exit_code: int | None = None
    #: 判定码被改写（如 NON_RETRYABLE → TASK_RESULT_UNVERIFIED）前的原始失败码。
    source_error_code: str | None = None
    #: 脱敏有界的工具诊断（output_notice/output_truncated/registration_failures 等）。
    diagnostic: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class LeaseFence:
    """执行者终态写入的 owner/epoch 栅栏；时间判定在锁定行后取 PG 实际时间。"""

    owner: str
    epoch: int
    require_not_cancelled: bool = False
    require_cancel_requested: bool = False
    require_deadline: bool = False


async def _lock_row(
    session: AsyncSession, model: type[TaskSchedule] | type[ScheduleFire], row_id: UUID, tenant_id: str
) -> None:
    await session.execute(
        select(model.id)
        .where(model.id == row_id, model.tenant_id == tenant_id, model.is_deleted.is_(False))
        .with_for_update()
    )


async def _lock_root_predecessors(session: AsyncSession, root: TaskExecution) -> None:
    if root.source_operation_id is not None:
        await session.execute(
            select(RuntimeOperation.id)
            .where(
                RuntimeOperation.tenant_id == root.tenant_id,
                RuntimeOperation.operation_id == root.source_operation_id,
                RuntimeOperation.is_deleted.is_(False),
            )
            .with_for_update()
        )
    if root.schedule_id is not None:
        await _lock_row(session, TaskSchedule, root.schedule_id, root.tenant_id)
    if root.schedule_fire_id is not None:
        await _lock_row(session, ScheduleFire, root.schedule_fire_id, root.tenant_id)


async def lock_task_ancestors(session: AsyncSession, task: TaskExecution) -> None:
    """建子时由 lock_active 锁定当前执行。根任务复用领取时的不可变来源，避免重读和重复取锁。"""
    if (task.root_id or task.parent_id or task.id) == task.id:
        await _lock_root_predecessors(session, task)
    else:
        await lock_task_tree(session, task)


async def lock_task_tree(session: AsyncSession, task: TaskExecution) -> None:
    """统一锁入口：operation → Schedule → Fire → root → parent。"""
    root_id = task.root_id or task.parent_id or task.id
    root = await session.scalar(
        select(TaskExecution).options(load_only(
            TaskExecution.tenant_id, TaskExecution.source_operation_id,
            TaskExecution.schedule_id, TaskExecution.schedule_fire_id,
        )).where(
            TaskExecution.id == root_id,
            TaskExecution.tenant_id == task.tenant_id,
            TaskExecution.is_deleted.is_(False),
        )
    )
    if root is None:
        return
    await _lock_root_predecessors(session, root)
    await session.execute(
        select(TaskExecution.id)
        .where(
            TaskExecution.id == root_id,
            TaskExecution.tenant_id == task.tenant_id,
            TaskExecution.is_deleted.is_(False),
        )
        .with_for_update()
    )
    if task.parent_id is not None and task.parent_id != root_id:
        await session.execute(
            select(TaskExecution.id)
            .where(
                TaskExecution.id == task.parent_id,
                TaskExecution.tenant_id == task.tenant_id,
                TaskExecution.is_deleted.is_(False),
            )
            .with_for_update()
        )


def _failure_evidence_payload(task: TaskExecution, change: TerminalChange) -> dict[str, Any]:
    """失败证据有界、脱敏后并入 TaskEvent；构造失败只降级为空证据。"""
    fields: dict[str, Any] = {}
    if change.error_message:
        message = _bounded_error_message(task, change.error_message)
        if message:
            fields["error_message"] = message
    if change.failure_layer:
        fields["failure_layer"] = change.failure_layer
    if change.exit_code is not None:
        fields["exit_code"] = change.exit_code
    if change.output_truncated is not None:
        fields["output_truncated"] = change.output_truncated
    if change.source_error_code:
        fields["source_error_code"] = change.source_error_code
    if change.evidence_preview:
        fields["evidence_preview"] = bounded_preview(change.evidence_preview)
    if change.diagnostic:
        fields["diagnostic"] = dict(redact_value(dict(change.diagnostic)))
    return fields


def _event_payload(
    task: TaskExecution,
    change: TerminalChange,
    event_payload: dict[str, JsonValue] | None,
) -> dict[str, JsonValue]:
    payload: dict[str, Any] = {"attempt": task.attempt}
    if event_payload:
        payload.update(event_payload)
        payload.pop("result_reference", None)
    if change.error_code is not None and "error_code" not in payload:
        payload["error_code"] = change.error_code
    try:
        evidence = _failure_evidence_payload(task, change)
    except Exception as exc:  # noqa: BLE001 - 证据构造失败不得让终态事务失败
        logger.warning(
            "task_failure_evidence_degraded",
            extra={"task_id": str(task.id), "error_type": type(exc).__name__},
        )
        increment(TASK_FAILURE_EVIDENCE_DEGRADED_METRIC)
        return payload
    for key, value in evidence.items():
        payload.setdefault(key, value)
    return payload


def _bounded_error_message(task: TaskExecution, value: str | None) -> str | None:
    """原样正文的模型/发件投影：脱敏后按协议上限截断，截断事实可见。"""
    if value is None:
        return None
    redacted = redact_text(value)
    if len(redacted) <= MAX_TOOL_ERROR_MESSAGE_CHARS:
        return redacted
    logger.warning(
        "error_message_truncated",
        extra={
            "task_id": str(task.id),
            "original_chars": len(redacted),
            "truncated_chars": MAX_TOOL_ERROR_MESSAGE_CHARS,
        },
    )
    return redacted[: MAX_TOOL_ERROR_MESSAGE_CHARS - 1] + "…"


def _task_owned_result(change: TerminalChange) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """子 Task 的信封解包：模型只该看到 Skill 的结构化结果，而不是执行器元数据。"""
    if change.status is not TerminalStatus.COMPLETED:
        return None, change.error_code, change.error_message
    if change.outbox_result is not None:
        return dict(change.outbox_result), None, None
    payload = change.result
    if isinstance(payload, Mapping) and "status" in payload:
        status = str(payload.get("status"))
        if status != "SUCCEEDED":
            return (
                None,
                str(payload.get("error_code") or status or "SKILL_EXECUTION_FAILED"),
                str(payload.get("stderr") or ""),
            )
        inner = payload.get("result")
        return (dict(inner) if isinstance(inner, Mapping) else {}), None, None
    return (dict(payload) if isinstance(payload, Mapping) else {}), None, None


def has_result_owner(task: TaskExecution) -> bool:
    if task.source_operation_id is None:
        return False
    if task.parent_id is None:
        return task.source_run_id is not None
    return task.source_run_id is None and task.completion_mode is CompletionMode.JOIN


def result_values(task: TaskExecution, change: TerminalChange, event: TaskEvent) -> dict[str, object]:
    """The same terminal event must produce an identical outbox entry on every path."""
    if not has_result_owner(task) or task.source_operation_id is None:
        raise ValueError("terminal event has no operation owner")
    owner: TaskToolOperationOwner | RunToolOperationOwner
    if task.parent_id is not None:
        owner = TaskToolOperationOwner(task_execution_id=task.parent_id)
        result, code, message = _task_owned_result(change)
    elif task.source_run_id is not None:
        owner = RunToolOperationOwner(run_id=task.source_run_id)
        result = change.outbox_result if change.outbox_result is not None else change.result
        code, message = change.error_code, change.error_message
    else:
        raise ValueError("terminal event has no source Run")
    payload = ToolResultRequest(
        event_id=uuid5(NAMESPACE_URL, f"muad:task-result:{task.tenant_id}:{task.id}:{event.seq}"),
        operation_id=task.source_operation_id,
        task_id=task.id,
        task_event_seq=event.seq,
        owner=owner,
        actor_user_id=task.actor_user_id,
        task_snapshot_hash=task.snapshot_hash,
        terminal_status=change.status,
        completed_at=event.occurred_at.astimezone(UTC),
        result=result if change.status is TerminalStatus.COMPLETED else None,
        error_code=code or ("TASK_CANCELLED" if change.status is TerminalStatus.CANCELLED else None),
        error_message=_bounded_error_message(task, message),
    )
    body = JSON_OBJECT.validate_python(redact_value(payload.model_dump(mode="json")))
    return {
        "tenant_id": task.tenant_id, "task_id": task.id, "task_event_id": event.id,
        "operation_id": payload.operation_id, "task_snapshot_hash": task.snapshot_hash,
        "event_id": payload.event_id, "payload_json": body, "not_before": event.occurred_at,
        "payload_hash": "sha256:" + sha256(canonical_json(body).encode()).hexdigest(),
    }


def _terminal_values(
    change: TerminalChange, moment: datetime, stored_error: str | None
) -> dict[str, object]:
    return {
        "status": change.status.value,
        "result_json": change.result,
        "error_code": change.error_code,
        "error_message": stored_error,
        "result_artifact_id": change.result_artifact_id,
        "failure_class": change.failure_class,
        "finished_at": moment,
        "cancel_requested": change.cancel_requested or TaskExecution.cancel_requested,
        "lease_owner": None,
        "lease_until": None,
        # 终态不再"等待中"：`wait_kind` 与契约（仅 WAITING_EXTERNAL 有效）保持一致。
        # 载荷保留：取消路径在终态之后仍按 `wait_payload_json.operations[]` 发远端取消意图。
        "wait_kind": None,
        "update_time": moment,
    }


def _terminal_conditions(
    task: TaskExecution, fence: LeaseFence | None, conditions: Sequence[ColumnElement[bool]],
) -> Sequence[ColumnElement[bool]]:
    if fence is None:
        return (TaskExecution.status.in_(NON_TERMINAL), *conditions)
    now_expr = func.clock_timestamp()
    locked = (
        select(
            TaskExecution.id,
            TaskExecution.lease_until,
            TaskExecution.deadline_at,
            TaskExecution.cancel_requested,
        )
        .where(
            TaskExecution.id == task.id,
            TaskExecution.tenant_id == task.tenant_id,
            TaskExecution.is_deleted.is_(False),
            TaskExecution.status == str(TaskStatus.RUNNING),
            TaskExecution.lease_owner == fence.owner,
            TaskExecution.lease_epoch == fence.epoch,
            *conditions,
        )
        .with_for_update()
        .cte("locked")
        .prefix_with("MATERIALIZED")
    )
    outer_conditions: list[ColumnElement[bool]] = [
        TaskExecution.id == locked.c.id,
        locked.c.lease_until > now_expr,
    ]
    if fence.require_not_cancelled:
        outer_conditions.append(locked.c.cancel_requested.is_(False))
    if fence.require_cancel_requested:
        outer_conditions.append(locked.c.cancel_requested.is_(True))
    if fence.require_deadline:
        outer_conditions.append(
            locked.c.deadline_at.is_(None) | (locked.c.deadline_at > now_expr)
        )
    return outer_conditions


async def write_terminal(
    session: AsyncSession,
    task: TaskExecution,
    change: TerminalChange,
    moment: datetime,
    *,
    conditions: Sequence[ColumnElement[bool]] = (),
    event_type: TaskEventType | None = None,
    event_payload: dict[str, JsonValue] | None = None,
    lease_fence: LeaseFence | None = None,
) -> bool:
    """状态 CAS + finished_at + TaskEvent + JOIN outbox + PUSH 意图，同一事务。"""
    await lock_task_tree(session, task)
    stored_error = None if change.error_message is None else redact_text(change.error_message)
    event = await transition_with_event(
        session, task, values=_terminal_values(change, moment, stored_error),
        conditions=_terminal_conditions(task, lease_fence, conditions),
        event_type=event_type or TaskEventType(change.status.value), moment=moment,
        payload=lambda: _event_payload(task, change, event_payload),
    )
    if event is None:
        return False
    await session.flush()  # outbox 与 delivery 都要看到已落库的事件/实体行。
    await publish_results(session, [task], change, [event])
    await _publish_message(session, task, change, moment)
    await _remember_meaningful_result(session, task, change)
    await session.flush()
    _record_terminal(task, change, moment)
    return True


async def _publish_message(
    session: AsyncSession, task: TaskExecution, change: TerminalChange, moment: datetime,
) -> None:
    try:
        async with session.begin_nested():
            await enqueue_task_message_outbox(
                session, task, moment, status=change.status, result=change.result
            )
    except Exception as exc:  # noqa: BLE001 - 发件箱失败不得回滚已验证的终态
        logger.warning(
            "task_message_outbox_write_failed",
            extra={"task_id": str(task.id), "error_type": type(exc).__name__},
        )


def _record_terminal(task: TaskExecution, change: TerminalChange, moment: datetime) -> None:
    record_outcome(TASKS_METRIC, change.status.value, {"type": task.task_type})
    if task.started_at is not None:
        record_gauge(
            TASK_EXECUTION_DURATION_SECONDS_METRIC,
            max(0.0, (moment - task.started_at).total_seconds()),
            {"type": task.task_type},
        )


def _result_status(result: Mapping[str, JsonValue] | None) -> str | None:
    if not isinstance(result, Mapping):
        return None
    value = result.get(RESULT_STATUS_KEY)
    return value if isinstance(value, str) and value else None


async def _remember_meaningful_result(
    session: AsyncSession, task: TaskExecution, change: TerminalChange
) -> None:
    """Persist the last meaningful scheduled result; ``no_change`` never overwrites it.

    The Schedule row is already locked by ``lock_task_tree``. Older occurrences finishing
    later must not replace a newer recorded result, so ``scheduled_at`` is monotonic.
    """
    if task.schedule_id is None or change.status is not TerminalStatus.COMPLETED:
        return
    status = _result_status(change.result)
    if status is None or status == NO_CHANGE_STATUS:
        return
    result = change.result or {}
    text = result.get(RESULT_TEXT_KEY)
    if not isinstance(text, str):
        text = ""
    if len(text) > MAX_REMEMBERED_RESULT_CHARS:
        text = text[: MAX_REMEMBERED_RESULT_CHARS - 1] + "…"
    stored = {
        "status": status,
        "text": text,
        "scheduled_at": (
            task.scheduled_at.astimezone(UTC).isoformat()
            if task.scheduled_at is not None
            else None
        ),
    }
    previous = await session.scalar(
        select(TaskSchedule.last_result_json).where(
            TaskSchedule.id == task.schedule_id,
            TaskSchedule.tenant_id == task.tenant_id,
            TaskSchedule.is_deleted.is_(False),
        )
    )
    previous_at = previous.get("scheduled_at") if isinstance(previous, Mapping) else None
    if (
        isinstance(previous_at, str)
        and isinstance(stored["scheduled_at"], str)
        and previous_at >= stored["scheduled_at"]
    ):
        return
    await session.execute(
        update(TaskSchedule)
        .where(
            TaskSchedule.id == task.schedule_id,
            TaskSchedule.tenant_id == task.tenant_id,
            TaskSchedule.is_deleted.is_(False),
        )
        .values(last_result_json=stored)
    )


async def publish_results(
    session: AsyncSession, tasks: Sequence[TaskExecution], change: TerminalChange,
    events: Sequence[TaskEvent],
) -> None:
    """Keep terminal state even if outbox publication fails. Pair RETURNING rows by identity."""
    by_task = {(event.tenant_id, event.entity_id): event for event in events}
    rows: list[dict[str, object]] = []
    pending: list[TaskEvent] = []
    for task in tasks:
        if not has_result_owner(task):
            if task.parent_id is None and task.source_run_id is not None:
                logger.warning("task_result_publish_not_applicable", extra={"task_id": str(task.id)})
            continue
        event = by_task[task.tenant_id, task.id]
        try:
            rows.append(result_values(task, change, event))
            pending.append(event)
        except Exception as exc:  # noqa: BLE001 - 仅本条投影失败，保留同批其他发件
            _publish_failed(event, exc)
            if change.outbox_result is not None:
                await _retain_reference(session, event, change.outbox_result)
    if not rows:
        return
    try:
        async with session.begin_nested():
            await session.execute(pg_insert(RuntimeResultOutbox).values(rows))
    except Exception as exc:  # noqa: BLE001 - 保留终态，回传由补扫或定向修复恢复
        for event in pending:
            _publish_failed(event, exc)
            if change.outbox_result is not None:
                await _retain_reference(session, event, change.outbox_result)


def _publish_failed(event: TaskEvent, exc: Exception) -> None:
    logger.warning("task_result_publish_failed", extra={
        "tenant_id": event.tenant_id, "task_id": str(event.entity_id),
        "task_event_id": str(event.id), "error_type": type(exc).__name__,
    })


async def _retain_reference(
    session: AsyncSession, event: TaskEvent, projection: Mapping[str, JsonValue]
) -> None:
    """Only an externalized artifact identity cannot be derived from the persisted task."""
    artifact = projection.get("artifact")
    try:
        if isinstance(artifact, dict):
            checksum = artifact["checksum"]
            if not isinstance(checksum, str) or len(checksum) != 71:
                raise ValueError("invalid result artifact checksum")
            reference = {
                "artifact_id": str(UUID(str(artifact["artifact_id"]))),
                "checksum": checksum, "size": artifact["size"],
            }
        elif projection.get("truncated") is True:
            reference = {"size": projection["original_bytes"]}
        else:
            return
        size = reference["size"]
        if type(size) is not int or size < 0:
            raise ValueError("invalid result reference size")
        async with session.begin_nested():
            await session.execute(
                update(TaskEvent)
                .where(TaskEvent.id == event.id, TaskEvent.tenant_id == event.tenant_id)
                .values(payload_json={**event.payload_json, "result_reference": reference})
            )
    except Exception as exc:  # noqa: BLE001 - 发件证据失败仍不得回滚业务
        logger.warning("task_result_reference_failed", extra={
            "task_event_id": str(event.id), "error_type": type(exc).__name__,
        })
