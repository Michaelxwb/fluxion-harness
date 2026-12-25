from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from muad_api import ApiResponse, AppError, ok, paginate
from muad_api.error_codes import ErrorCode
from muad_api.security import require_internal_service
from muad_contracts import CreateTaskRequest, TaskStatus, TaskType, TriggerType
from muad_logging import get_logger
from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..application.submissions import (
    ENDPOINT_CREATE_TASK,
    IDEMPOTENCY_HEADER,
    TaskSubmissionService,
    resolve_idempotency_key,
    submission_fingerprint,
)
from ..application.task_command_preflight import (
    payload_adjudication_settings,
    payload_skill_risk,
    scan_task_payload,
)
from ..application.task_service import TERMINAL_STATUSES, TaskService
from ..infrastructure.db import get_session
from ..infrastructure.models.task import TaskEvent, TaskExecution, TaskHumanInteraction
from .deps import (
    ActorUserId,
    PlatformSettingsClientDep,
    ensure_tenant_consistent,
    get_tenant_id,
)

# 内部业务路由与 `/internal/admin/*` 同一门控（2026-10-06 评审 #1）：租户与 actor 都来自
# 请求头，只有确认调用方是受信服务（Runtime/Console）才谈得上「可信上下文」——此前这些
# 路由完全无门控，任何能连上 Worker 端口、知道目标租户/任务 id 的调用方都能读、建、取消。
router = APIRouter(
    prefix="/internal/tasks",
    tags=["tasks"],
    dependencies=[Depends(require_internal_service)],
)

logger = get_logger(__name__)

TenantId = Annotated[str, Depends(get_tenant_id)]
Session = Annotated[AsyncSession, Depends(get_session)]


async def _publish_wakeup(request: Request) -> None:
    """提交事务已提交后再发 wakeup hint；失败只告警，不影响任务（PG 扫描仍可推进）。"""
    notifier = getattr(request.app.state, "wakeup_notifier", None)
    if notifier is None:
        return
    try:
        await notifier.notify()
    except Exception:
        logger.warning("task_wakeup_hint_failed")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _skill_name(task: TaskExecution) -> str:
    snapshot = task.execution_snapshot_json or {}
    skills = snapshot.get("skills") if isinstance(snapshot, dict) else None
    if isinstance(skills, list) and skills:
        first = skills[0]
        if isinstance(first, dict):
            value = first.get("name") or first.get("key")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return f"{task.task_type} {str(task.id)[:8]}"


def _result_counts(task: TaskExecution) -> dict[str, int]:
    row = task.result_json if isinstance(task.result_json, dict) else {}
    counts: dict[str, int] = {}
    for key in ("total", "succeeded", "failed", "cancelled"):
        value = row.get(key)
        counts[key] = value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
    return counts


def _partial_failure(task: TaskExecution, counts: dict[str, int]) -> bool:
    row = task.result_json if isinstance(task.result_json, dict) else {}
    return (
        task.status == TaskStatus.COMPLETED.value
        and task.task_type == TaskType.BATCH.value
        and row.get("mode") == "BEST_EFFORT"
        and counts.get("failed", 0) > 0
    )


def _payload(
    task: TaskExecution,
    progress: tuple[int, int] | None = None,
    *,
    has_artifacts: bool = False,
) -> dict[str, Any]:
    """Task 摘要（设计 §3.4「Task 摘要字段」）。

    `progress` 是 `(子任务总数, 已终态数)`；列表接口由 `child_progress()` 一次 GROUP BY
    取回整页，详情接口直接用已加载的 `children` 长度。缺省 0 表示没有子任务。
    """
    counts = _result_counts(task)
    return {
        "task_id": str(task.id),
        "tenant_id": task.tenant_id,
        "agent_id": str(task.agent_id),
        "actor_user_id": str(task.actor_user_id),
        "schedule_id": str(task.schedule_id) if task.schedule_id else None,
        "source_run_id": str(task.source_run_id) if task.source_run_id else None,
        "source_operation_id": str(task.source_operation_id) if task.source_operation_id else None,
        "source_tool_call_id": task.source_tool_call_id,
        "snapshot_hash": task.snapshot_hash,
        "task_type": task.task_type,
        "skill_name": _skill_name(task),
        "skill_id": str(task.skill_id) if task.skill_id else None,
        "skill_artifact_id": str(task.skill_artifact_id) if task.skill_artifact_id else None,
        "skill_execution_mode": task.skill_execution_mode,
        "status": task.status,
        "trigger_type": task.trigger_type,
        "schedule_fire_id": str(task.schedule_fire_id) if task.schedule_fire_id else None,
        "scheduled_at": _iso(task.scheduled_at),
        # 等待载荷只在真正等待外部结果时对外可见；其余状态下它是内部事实
        # （Human 续接会把 pending payload 留在行上，但那时它不是"正在等待"）。
        "wait_kind": task.wait_kind,
        "wait_payload": (
            task.wait_payload_json if task.status == "WAITING_EXTERNAL" else None
        ),
        "input": task.input_json,
        "result": task.result_json,
        "result_artifact_id": (
            str(task.result_artifact_id) if task.result_artifact_id else None
        ),
        "error_code": task.error_code,
        "error_message": task.error_message,
        "failure_class": task.failure_class,
        "attempt": task.attempt,
        "max_attempts": task.max_attempts,
        "cancel_requested": task.cancel_requested,
        "deadline_at": task.deadline_at.isoformat(),
        "not_before": task.not_before.isoformat(),
        "create_time": task.create_time.isoformat(),
        "update_time": task.update_time.isoformat(),
        "started_at": _iso(task.started_at),
        "finished_at": _iso(task.finished_at),
        "child_total": progress[0] if progress else 0,
        "child_finished": progress[1] if progress else 0,
        "counts": counts,
        "partial_failure": _partial_failure(task, counts),
        "has_artifacts": has_artifacts,
    }


def _event_payload(event: TaskEvent) -> dict[str, Any]:
    return {
        "seq": event.seq,
        "event_type": event.event_type,
        "payload": event.payload_json,
        "trace_id": event.trace_id,
        "create_time": event.create_time.isoformat(),
    }


def _child_payload(task: TaskExecution) -> dict[str, Any]:
    return {
        "task_id": str(task.id),
        "status": task.status,
        "item_key": task.item_key,
        "create_time": task.create_time.isoformat(),
    }


def detail_payload(
    task: TaskExecution,
    events: list[TaskEvent],
    children: list[TaskExecution],
    *,
    pending_human: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Task 详情 = 摘要 + 设计 §3.4「Task 详情额外字段」+ Timeline + 子任务。"""
    statuses = Counter(child.status for child in children)
    done = sum(statuses[status] for status in TERMINAL_STATUSES)
    payload = _payload(task, (len(children), done))
    if children and task.task_type == TaskType.BATCH.value and task.status in TERMINAL_STATUSES:
        counts = {
            "total": len(children),
            "succeeded": statuses[TaskStatus.COMPLETED.value],
            "failed": statuses[TaskStatus.FAILED.value],
            "cancelled": statuses[TaskStatus.CANCELLED.value],
        }
        payload.update(counts=counts, partial_failure=_partial_failure(task, counts))
    payload.update(
        parent_id=str(task.parent_id) if task.parent_id else None,
        root_id=str(task.root_id) if task.root_id else None,
        item_key=task.item_key,
        result_artifact_id=str(task.result_artifact_id) if task.result_artifact_id else None,
        execution_snapshot=task.execution_snapshot_json,
        execution_snapshot_schema_version=task.execution_snapshot_schema_version,
        snapshot_hash=task.snapshot_hash,
        lease_owner=task.lease_owner,
        lease_until=_iso(task.lease_until),
        heartbeat_at=_iso(task.heartbeat_at),
        timeline=[_event_payload(event) for event in events],
        children=[_child_payload(child) for child in children],
        pending_human=pending_human,
    )
    return payload


async def list_payloads(
    service: TaskService, tenant_id: str, items: list[TaskExecution]
) -> list[dict[str, Any]]:
    """整页 Task 摘要，子任务进度/产物存在性各用一次查询（不做逐行查询）。"""
    ids = [task.id for task in items]
    progress = await service.child_progress(tenant_id, ids)
    artifacts = await service.artifact_presence(tenant_id, ids)
    return [
        _payload(task, progress.get(task.id), has_artifacts=artifacts.get(task.id, False))
        for task in items
    ]


async def _publish_cancel_hint(
    request: Request, task_id: uuid.UUID, status: str, cancel_requested: bool
) -> None:
    """RUNNING 协作取消在 PG 提交后写 `muad:task:cancel:{task_id}` hint；失败只告警（PG 仍权威）。"""
    if status != str(TaskStatus.RUNNING) or not cancel_requested:
        return
    hints = getattr(request.app.state, "cancel_hints", None)
    if hints is None:
        return
    try:
        await hints.mark(task_id)
    except Exception:
        logger.warning("task_cancel_hint_failed", extra={"task_id": str(task_id)})


@router.post("")
async def create_task(
    body: CreateTaskRequest,
    request: Request,
    session: Session,
    settings_client: PlatformSettingsClientDep,
) -> ApiResponse[Any]:
    ensure_tenant_consistent(request, body.tenant_id)
    command_decision = scan_task_payload(
        body.execution_snapshot,
        settings=payload_adjudication_settings(body.execution_snapshot),
        skill_risk=payload_skill_risk(body.execution_snapshot),
    )
    if command_decision is not None:
        # RULE-05：显式声明的命令在受理期拒绝；动态生成的命令由运行期审核兜底。
        raise AppError(
            ErrorCode.COMMON_VALIDATION_ERROR,
            data={"reason": "TASK_COMMAND_BLOCKED", "decision": command_decision},
        )
    submissions = TaskSubmissionService(session)
    idempotency_key = resolve_idempotency_key(request.headers.get(IDEMPOTENCY_HEADER), body.idempotency_key)
    fingerprint = submission_fingerprint(
        endpoint=ENDPOINT_CREATE_TASK,
        tenant_id=body.tenant_id,
        actor_user_id=body.actor_user_id,
        action=body,
    )

    async def replay() -> ApiResponse[Any] | None:
        row = await submissions.find_replay(
            tenant_id=body.tenant_id,
            idempotency_key=idempotency_key,
            endpoint=ENDPOINT_CREATE_TASK,
            fingerprint=fingerprint,
        )
        if row is None:
            return None
        return ok(request.app.state.message_catalog, row.response_json)

    already = await replay()
    if already is not None:
        return already

    try:
        async with session.begin_nested():
            task = await TaskService(session, settings_client=settings_client).create(body)
            response = _admission_payload(task)
            await submissions.record_in(
                tenant_id=body.tenant_id,
                idempotency_key=idempotency_key,
                endpoint=ENDPOINT_CREATE_TASK,
                actor_user_id=body.actor_user_id,
                request_fingerprint=fingerprint,
                response=response,
                task_id=task.id,
            )
    except IntegrityError:
        # 并发落败者：首次提交已由赢家落库，读取其结果重放。
        already = await replay()
        if already is None:
            raise
        return already
    await session.commit()
    await _publish_wakeup(request)
    return ok(request.app.state.message_catalog, response)


def _admission_payload(task: TaskExecution) -> dict[str, JsonValue]:
    return {
        "task_id": str(task.id),
        "status": task.status,
        "source_run_id": str(task.source_run_id) if task.source_run_id else None,
        "source_operation_id": str(task.source_operation_id) if task.source_operation_id else None,
        "source_tool_call_id": task.source_tool_call_id,
        "actor_user_id": str(task.actor_user_id),
        "snapshot_hash": task.snapshot_hash,
    }


@router.get("")
async def list_tasks(
    request: Request,
    tenant_id: TenantId,
    session: Session,
    caller_actor: ActorUserId,
    status: Annotated[TaskStatus | None, Query()] = None,
    trigger_type: Annotated[TriggerType | None, Query()] = None,
    agent_id: Annotated[uuid.UUID | None, Query()] = None,
    agent_ids: Annotated[str | None, Query()] = None,
    background_only: bool = False,
    actor_user_id: Annotated[uuid.UUID | None, Query()] = None,
    skill_id: Annotated[uuid.UUID | None, Query()] = None,
    schedule_id: Annotated[uuid.UUID | None, Query()] = None,
    keyword: Annotated[str | None, Query(max_length=64)] = None,
    start_time: Annotated[datetime | None, Query()] = None,
    end_time: Annotated[datetime | None, Query()] = None,
    deadline_from: Annotated[datetime | None, Query()] = None,
    deadline_to: Annotated[datetime | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ApiResponse[Any]:
    service = TaskService(session)
    parsed_agent_ids: tuple[uuid.UUID, ...] | None = None
    if agent_ids:
        try:
            parsed_agent_ids = tuple(
                uuid.UUID(part.strip()) for part in agent_ids.split(",") if part.strip()
            )
        except ValueError as exc:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc
        if not parsed_agent_ids:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    items, total = await service.list(
        tenant_id,
        status=status,
        trigger_type=trigger_type,
        agent_id=agent_id,
        agent_ids=parsed_agent_ids,
        background_only=background_only,
        # Runtime 代表用户查询时只能看到自己的 Task，忽略 query 里的 actor。
        actor_user_id=caller_actor or actor_user_id,
        skill_id=skill_id,
        schedule_id=schedule_id,
        keyword=keyword,
        start_time=start_time,
        end_time=end_time,
        deadline_from=deadline_from,
        deadline_to=deadline_to,
        page=page,
        page_size=page_size,
    )
    return ok(
        request.app.state.message_catalog,
        paginate(
            items=await list_payloads(service, tenant_id, items),
            page=page,
            page_size=page_size,
            total=total,
        ),
    )


@router.get("/{task_id}")
async def get_task(
    task_id: uuid.UUID,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    caller_actor: ActorUserId,
) -> ApiResponse[Any]:
    task, events, children = await TaskService(session).detail(tenant_id, task_id, actor_user_id=caller_actor)
    pending_human = None
    if task.status == str(TaskStatus.WAITING_HUMAN):
        interaction = await session.scalar(
            select(TaskHumanInteraction).where(
                TaskHumanInteraction.execution_id == task.id,
                TaskHumanInteraction.tenant_id == tenant_id,
                TaskHumanInteraction.status == "OPEN",
                TaskHumanInteraction.is_deleted.is_(False),
            )
        )
        if interaction is not None:
            pending_human = {
                "interaction_id": str(interaction.id),
                "question": interaction.question,
                "input_schema": interaction.input_schema,
                "deadline_at": interaction.deadline_at.isoformat(),
            }
    return ok(
        request.app.state.message_catalog,
        detail_payload(task, events, children, pending_human=pending_human),
    )


@router.post("/{task_id}/cancel")
async def cancel_task(
    task_id: uuid.UUID,
    request: Request,
    tenant_id: TenantId,
    session: Session,
    caller_actor: ActorUserId,
) -> ApiResponse[Any]:
    status, cancel_requested = await TaskService(session).cancel(
        tenant_id, task_id, actor_user_id=caller_actor
    )
    await session.commit()
    await _publish_cancel_hint(request, task_id, status, cancel_requested)
    return ok(
        request.app.state.message_catalog,
        {"task_id": str(task_id), "status": status, "cancel_requested": cancel_requested},
    )
