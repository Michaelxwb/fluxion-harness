"""Runtime 侧的 Task owner 只读事实：归属复核与回执绑定。

表所有权仍在 Worker 的 `task` schema；Runtime 只按租户读这几列，用于**复核**调用方声明的
归属（tenant/actor/状态）与回执身份，不写、不缓存、不据此外推业务状态。跨 schema 引用是
逻辑 UUID，不建物理 FK（`tool_result_inbox.receipt_event_id` 同理）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast
from uuid import UUID

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import CompletionMode, TaskStatus, ToolResultRequest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ...infrastructure.models.async_tools import ToolOperation

TASK_OWNER = "TASK"
#: Task 结果回执挂载的实体类型：终态事件永远属于被执行的那个 Execution。
TASK_EVENT_ENTITY = "EXECUTION"

_TASK_EXECUTION_SQL = text(
    "SELECT actor_user_id, status, cancel_requested FROM task.task_execution "
    "WHERE tenant_id = :tenant_id AND id = :task_execution_id AND is_deleted = false"
)
_RECEIPT_EVENT_SQL = text(
    "SELECT e.id FROM task.task_execution t JOIN task.task_event e "
    "ON e.tenant_id = t.tenant_id AND e.entity_type = :entity_type AND e.entity_id = t.id "
    "AND e.seq = :seq AND e.is_deleted = false "
    "WHERE t.tenant_id = :tenant AND t.id = :child AND t.is_deleted = false "
    "AND t.actor_user_id = :actor AND t.parent_id = :parent AND t.source_run_id IS NULL "
    "AND t.source_operation_id = :operation AND t.source_tool_call_id = :call "
    "AND t.completion_mode = :mode AND t.snapshot_hash = :snapshot AND t.status = :status "
    "AND (e.event_type = t.status OR (t.status = 'FAILED' AND e.event_type = 'DEADLINE_EXCEEDED'))"
)


@dataclass(frozen=True, slots=True)
class TaskExecutionFacts:
    actor_user_id: UUID
    status: TaskStatus
    cancel_requested: bool


async def read_task_execution(
    session: AsyncSession, *, tenant_id: str, task_execution_id: UUID
) -> TaskExecutionFacts | None:
    """不存在/软删/跨租户一律 `None`（同一响应形状，不泄漏是否存在）。"""
    row = (
        await session.execute(
            _TASK_EXECUTION_SQL, {"tenant_id": tenant_id, "task_execution_id": task_execution_id}
        )
    ).first()
    if row is None:
        return None
    return TaskExecutionFacts(
        actor_user_id=cast(UUID, row.actor_user_id),
        status=TaskStatus(str(row.status)),
        cancel_requested=bool(row.cancel_requested),
    )


async def require_receipt_event(
    session: AsyncSession, operation: ToolOperation, request: ToolResultRequest,
) -> UUID:
    """首次绑定从已锁操作证明子执行和终态事件，返回源事件主键。"""
    event_id = await session.scalar(_RECEIPT_EVENT_SQL, {
        "entity_type": TASK_EVENT_ENTITY, "seq": request.task_event_seq,
        "tenant": operation.tenant_id, "child": request.task_id, "actor": operation.actor_user_id,
        "parent": operation.owner_task_execution_id, "operation": operation.id,
        "call": operation.source_tool_call_id, "mode": CompletionMode.JOIN.value,
        "snapshot": request.task_snapshot_hash, "status": request.terminal_status.value,
    })
    if not isinstance(event_id, UUID):
        raise AppError(ErrorCode.TOOL_RESULT_BINDING_MISMATCH)
    return event_id


async def require_task_execution(
    session: AsyncSession, *, tenant_id: str, task_execution_id: UUID, actor_user_id: UUID
) -> TaskExecutionFacts:
    """归属只认 Execution 行：租户不符即 404，操作者不符即无权（body 不是信任来源）。"""
    facts = await read_task_execution(
        session, tenant_id=tenant_id, task_execution_id=task_execution_id
    )
    if facts is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    if facts.actor_user_id != actor_user_id:
        raise AppError(ErrorCode.TASK_ACCESS_DENIED)
    return facts
