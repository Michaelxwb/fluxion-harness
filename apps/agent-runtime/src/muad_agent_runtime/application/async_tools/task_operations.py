from __future__ import annotations

from datetime import UTC, datetime
from functools import cache
from typing import cast
from uuid import UUID, uuid4

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    CompletionMode,
    OperationStatus,
    TaskStatus,
    TaskToolOperationCancelRequest,
    TaskToolOperationCancelResponse,
    TaskToolOperationOwner,
    TaskToolOperationRecoveryView,
    TaskToolOperationResult,
    TaskToolOperationSubmitRequest,
    TaskToolOperationView,
    TerminalStatus,
)
from pydantic import JsonValue, TypeAdapter
from sqlalchemy import (
    ColumnElement,
    Integer,
    Nullable,
    Select,
    String,
    Subquery,
    Uuid,
    and_,
    bindparam,
    false,
    func,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from ...infrastructure.models.async_tools import ToolOperation, ToolResultInbox
from ..tool_result_receipts import INBOX_TASK_EVENT, OP_TERMINAL
from .operations import add_cancel_command
from .task_facts import TASK_OWNER, require_task_execution

JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
#: cancel-before-submit 的 tombstone 里 `input_hash`/`task_snapshot_hash` 的占位符：
#: 此时还没有调用内容，提交到达后再补真实身份；比较时显式识别，不当作真实指纹。
TASK_OPERATION_TOMBSTONE_HASH = "sha256:" + "0" * 64
TERMINAL_EXECUTION = (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)
_RESULT_COLUMNS = load_only(
    ToolResultInbox.event_id, ToolResultInbox.receipt_event_id, ToolResultInbox.task_event_seq,
    ToolResultInbox.payload_json, ToolResultInbox.late, raiseload=True,
)
_NEWEST_RESULT = (ToolResultInbox.create_time.desc(), ToolResultInbox.id.desc())


async def _lock_identity(
    session: AsyncSession, *, tenant_id: str, task_execution_id: UUID, source_tool_call_id: str
) -> None:
    """同一调用身份串行化：并发重试不能各插一条 operation（partial unique 只是兜底）。"""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
        {"identity": f"{tenant_id}:tool-operation:task:{task_execution_id}:{source_tool_call_id}"},
    )


async def _find_by_call(
    session: AsyncSession,
    *,
    tenant_id: str,
    task_execution_id: UUID,
    source_tool_call_id: str,
    for_update: bool = False,
) -> ToolOperation | None:
    statement = select(ToolOperation).where(
        ToolOperation.tenant_id == tenant_id,
        ToolOperation.owner_task_execution_id == task_execution_id,
        ToolOperation.source_tool_call_id == source_tool_call_id,
        ToolOperation.is_deleted.is_(False),
    )
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    return cast(ToolOperation | None, await session.scalar(statement))


def _recorded_input_hash(operation: ToolOperation) -> str | None:
    """已记录的真实输入指纹；tombstone（取消先于提交）尚未记录。"""
    return None if operation.input_hash == TASK_OPERATION_TOMBSTONE_HASH else operation.input_hash


def _fill_submission(operation: ToolOperation, request: TaskToolOperationSubmitRequest) -> None:
    """取消先于提交：补齐调用身份，但绝不复活终态（状态保持 CANCELLED）。"""
    operation.input_hash = request.input_hash
    operation.completion_mode = request.completion_mode
    operation.submission_json = JSON_OBJECT.validate_python(request.model_dump(mode="json"))
    operation.update_time = datetime.now(UTC)


async def submit(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_user_id: UUID,
    request: TaskToolOperationSubmitRequest,
) -> TaskToolOperationView:
    """按调用身份创建/找回 operation；重试返回同一行，换参数显式失败。"""
    task_execution_id = request.owner.task_execution_id
    facts = await require_task_execution(
        session, tenant_id=tenant_id, task_execution_id=task_execution_id, actor_user_id=actor_user_id
    )
    await _lock_identity(
        session,
        tenant_id=tenant_id,
        task_execution_id=task_execution_id,
        source_tool_call_id=request.source_tool_call_id,
    )
    existing = await _find_by_call(
        session,
        tenant_id=tenant_id,
        task_execution_id=task_execution_id,
        source_tool_call_id=request.source_tool_call_id,
        for_update=True,
    )
    if existing is not None:
        recorded = _recorded_input_hash(existing)
        if recorded is not None and recorded != request.input_hash:
            raise AppError(ErrorCode.TOOL_OPERATION_INPUT_MISMATCH)
        if recorded is None:
            _fill_submission(existing, request)
            await session.flush()
        return await view(session, existing)
    if facts.cancel_requested or facts.status in TERMINAL_EXECUTION:
        # 执行侧已取消/终态：不再种新 operation（否则留下永远不会被消费的等待）。
        raise AppError(ErrorCode.TASK_OPERATION_CANCELLED)
    now = datetime.now(UTC)
    operation = ToolOperation(
        id=uuid4(),
        tenant_id=tenant_id,
        owner_type=TASK_OWNER,
        run_id=None,
        owner_task_execution_id=task_execution_id,
        actor_user_id=actor_user_id,
        source_tool_call_id=request.source_tool_call_id,
        completion_mode=request.completion_mode,
        status=OperationStatus.SUBMITTED,
        # Task owner 没有提交快照：结果到达时按子 Task 的 `snapshot_hash` 校验并改写这一列。
        task_snapshot_hash=request.input_hash,
        input_hash=request.input_hash,
        submission_json=JSON_OBJECT.validate_python(request.model_dump(mode="json")),
        submitted_at=now,
        update_time=now,
    )
    session.add(operation)
    await session.flush()
    return await view(session, operation)


async def cancel(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_user_id: UUID,
    request: TaskToolOperationCancelRequest,
) -> TaskToolOperationCancelResponse:
    """先持久化取消意图，再投递控制命令；提交回执丢失或尚未提交都能落墓碑。"""
    task_execution_id = request.owner.task_execution_id
    await require_task_execution(
        session, tenant_id=tenant_id, task_execution_id=task_execution_id, actor_user_id=actor_user_id
    )
    await _lock_identity(
        session,
        tenant_id=tenant_id,
        task_execution_id=task_execution_id,
        source_tool_call_id=request.source_tool_call_id,
    )
    operation = await _find_by_call(
        session,
        tenant_id=tenant_id,
        task_execution_id=task_execution_id,
        source_tool_call_id=request.source_tool_call_id,
        for_update=True,
    )
    now = datetime.now(UTC)
    if operation is None:
        operation = ToolOperation(
            id=uuid4(),
            tenant_id=tenant_id,
            owner_type=TASK_OWNER,
            run_id=None,
            owner_task_execution_id=task_execution_id,
            actor_user_id=actor_user_id,
            source_tool_call_id=request.source_tool_call_id,
            completion_mode=CompletionMode.JOIN,
            status=OperationStatus.CANCELLED,
            cancel_requested=True,
            task_snapshot_hash=TASK_OPERATION_TOMBSTONE_HASH,
            input_hash=TASK_OPERATION_TOMBSTONE_HASH,
            submission_json={
                "cancel_intent": {
                    "source_tool_call_id": request.source_tool_call_id,
                    "actor_user_id": str(actor_user_id),
                }
            },
            completed_at=now,
            update_time=now,
        )
        session.add(operation)
        await session.flush()
    elif operation.status not in OP_TERMINAL:
        operation.cancel_requested, operation.status, operation.update_time = (
            True,
            OperationStatus.CANCELLED,
            now,
        )
        operation.completed_at = now
    elif operation.cancel_requested:
        return TaskToolOperationCancelResponse(
            operation_id=operation.id,
            status=OperationStatus(operation.status),
            cancel_requested=True,
        )
    else:
        # 已终态（如结果已到）不写取消标记：迟到取消不得改写终态事实。
        return TaskToolOperationCancelResponse(
            operation_id=operation.id,
            status=OperationStatus(operation.status),
            cancel_requested=False,
        )
    await add_cancel_command(session, operation, now)
    await session.flush()
    return TaskToolOperationCancelResponse(
        operation_id=operation.id,
        status=OperationStatus(operation.status),
        cancel_requested=operation.cancel_requested,
    )


def _matches_result(operation: ToolOperation | type[ToolOperation]) -> ColumnElement[bool]:
    """旧操作的终态指针可能为空或过期，按收件自身的完整归属匹配。"""
    return and_(
        ToolResultInbox.tenant_id == operation.tenant_id,
        ToolResultInbox.operation_id == operation.id,
        ToolResultInbox.task_execution_id == operation.owner_task_execution_id,
        ToolResultInbox.task_id == operation.task_id,
        ToolResultInbox.receipt_event_type == INBOX_TASK_EVENT,
        ToolResultInbox.is_deleted == false(),
    )


async def view(session: AsyncSession, operation: ToolOperation) -> TaskToolOperationView:
    """读模型：operation 事实 + 至多一份就绪结果；读取本身不改任何行。"""
    inbox = None
    if operation.task_id is not None:
        inbox = await session.scalar(
            select(ToolResultInbox).options(_RESULT_COLUMNS)
            .where(_matches_result(operation)).order_by(*_NEWEST_RESULT).limit(1)
        )
    return _operation_view(operation, inbox, operation.submission_json.get("tool_name"))


def _operation_view(
    operation: ToolOperation, inbox: ToolResultInbox | None, tool_name: JsonValue,
) -> TaskToolOperationView:
    assert operation.owner_task_execution_id is not None
    return TaskToolOperationView(
        operation_id=operation.id,
        owner=TaskToolOperationOwner(task_execution_id=operation.owner_task_execution_id),
        source_tool_call_id=operation.source_tool_call_id,
        tool_name=tool_name if isinstance(tool_name, str) else None,
        completion_mode=operation.completion_mode,
        status=OperationStatus(operation.status),
        cancel_requested=operation.cancel_requested,
        task_id=operation.task_id,
        result=None if inbox is None else _result_view(inbox),
    )


def _result_view(inbox: ToolResultInbox) -> TaskToolOperationResult:
    payload = inbox.payload_json
    return TaskToolOperationResult(
        event_id=inbox.event_id,
        task_event_id=inbox.receipt_event_id,
        task_event_seq=inbox.task_event_seq,
        terminal_status=TerminalStatus(str(payload["terminal_status"])),
        completed_at=datetime.fromisoformat(str(payload["completed_at"])),
        late=inbox.late,
        result=cast(dict[str, JsonValue] | None, payload.get("result")),
        error_code=cast(str | None, payload.get("error_code")),
        error_message=cast(str | None, payload.get("error_message")),
    )


def _with_results(
    operations: Subquery,
) -> Select[tuple[ToolOperation, ToolResultInbox | None, JsonValue]]:
    """一次关联后按操作取最新有效收件。只投影工具名，不加载冻结入参。"""
    op = aliased(ToolOperation, operations)
    order = (op.create_time, op.id)
    return (
        select(op, Nullable(ToolResultInbox), operations.c.tool_name)
        .outerjoin(ToolResultInbox, _matches_result(op))
        .options(
            load_only(
                op.owner_task_execution_id, op.source_tool_call_id, op.completion_mode,
                op.status, op.cancel_requested, op.task_id, raiseload=True,
            ),
            _RESULT_COLUMNS,
        )
        .distinct(*order)
        .order_by(*order, *_NEWEST_RESULT)
    )


@cache
def _list_queries(
    ready: bool | None,
) -> tuple[Select[tuple[int]], Select[tuple[ToolOperation, ToolResultInbox | None, JsonValue]]]:
    """仅复用三种查询结构，每次执行重新绑定租户、父执行和页边界。"""
    limit = bindparam("page_size", type_=Integer())
    offset = bindparam("page_offset", type_=Integer())
    owner = (
        ToolOperation.tenant_id == bindparam("tenant_id", type_=String()),
        ToolOperation.owner_task_execution_id == bindparam("task_execution_id", type_=Uuid()),
        ToolOperation.is_deleted == false(),
    )
    count = select(func.count()).select_from(ToolOperation).where(*owner)
    operations = select(
        ToolOperation.id, ToolOperation.create_time, ToolOperation.tenant_id,
        ToolOperation.owner_task_execution_id, ToolOperation.source_tool_call_id,
        ToolOperation.completion_mode, ToolOperation.status, ToolOperation.cancel_requested,
        ToolOperation.task_id, ToolOperation.submission_json["tool_name"].label("tool_name"),
    ).where(*owner)
    if ready is None:
        # 先限操作页，空页不扫收件箱，多收件也不会挤掉下一项。
        limited = operations.order_by(ToolOperation.create_time, ToolOperation.id).limit(limit).offset(offset)
        return count, _with_results(limited.subquery())

    received = select(ToolResultInbox.id).where(_matches_result(ToolOperation)).exists()
    count = count.where(received if ready else ~received)
    result_id = ToolResultInbox.operation_id
    page = (
        _with_results(operations.subquery())
        .where(result_id.is_not(None) if ready else result_id.is_(None))
        .limit(limit).offset(offset)
    )
    return count, page


async def list_operations(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_user_id: UUID,
    task_execution_id: UUID,
    ready: bool | None = None,
    limit: int,
    offset: int,
) -> tuple[list[TaskToolOperationView], int]:
    """按 owner 列 operation（周期补扫/崩后重建等待的入口）；`ready` 只过滤结果是否已就绪。

    读取不改任何行：调用方按自己的消费水位（checkpoint/wait_payload）判定已消费哪些结果。
    """
    await require_task_execution(
        session, tenant_id=tenant_id, task_execution_id=task_execution_id, actor_user_id=actor_user_id
    )
    count, page = _list_queries(ready)
    owner = {"tenant_id": tenant_id, "task_execution_id": task_execution_id}
    total = await session.scalar(count, owner)
    rows = await session.execute(page, {**owner, "page_size": limit, "page_offset": offset})
    return [_operation_view(operation, inbox, tool) for operation, inbox, tool in rows], int(total or 0)


async def get_recovery(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_user_id: UUID,
    task_execution_id: UUID,
    call_id: str,
) -> TaskToolOperationRecoveryView:
    """Owner 恢复视图：只返回该执行该调用的冻结参数与身份。"""
    await require_task_execution(
        session,
        tenant_id=tenant_id,
        task_execution_id=task_execution_id,
        actor_user_id=actor_user_id,
    )
    operation = await _find_by_call(
        session,
        tenant_id=tenant_id,
        task_execution_id=task_execution_id,
        source_tool_call_id=call_id,
        for_update=False,
    )
    if operation is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    submission = operation.submission_json or {}
    raw_arguments = submission.get("arguments") if isinstance(submission, dict) else None
    arguments = dict(raw_arguments) if isinstance(raw_arguments, dict) else {}
    raw_tool_name = submission.get("tool_name") if isinstance(submission, dict) else None
    tool_name = raw_tool_name if isinstance(raw_tool_name, str) else None
    return TaskToolOperationRecoveryView(
        operation_id=operation.id,
        status=operation.status,
        task_id=operation.task_id,
        tool_name=tool_name,
        arguments=arguments,
        input_hash=operation.input_hash,
    )


async def get_operation(
    session: AsyncSession, *, tenant_id: str, actor_user_id: UUID, operation_id: UUID
) -> TaskToolOperationView:
    """按 operation id 读取；只服务 TASK owner，归属按 Execution 行复核。"""
    operation = await session.scalar(
        select(ToolOperation).where(
            ToolOperation.id == operation_id,
            ToolOperation.tenant_id == tenant_id,
            ToolOperation.owner_type == TASK_OWNER,
            ToolOperation.owner_task_execution_id.is_not(None),
            ToolOperation.is_deleted.is_(False),
        )
    )
    if operation is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    await require_task_execution(
        session,
        tenant_id=tenant_id,
        task_execution_id=cast(UUID, operation.owner_task_execution_id),
        actor_user_id=actor_user_id,
    )
    return await view(session, operation)
