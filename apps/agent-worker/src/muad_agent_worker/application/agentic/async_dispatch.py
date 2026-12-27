"""首次提交与恢复共享派发条件。恢复绝不重发提交或使用模型原始参数。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from uuid import UUID

from muad_contracts import CompletionMode, OperationStatus, OperationWatermark, TaskToolOperationView

from ...infrastructure.task_operation_client import TaskOperationError
from .async_results import OperationReader, result_content, watermark_of

EnsureChild = Callable[[str, UUID, str, Mapping[str, object]], Awaitable[UUID | None]]


@dataclass(frozen=True, slots=True)
class AsyncCallState:
    mark: OperationWatermark
    content: str | None
    task_id: UUID | None


def _verify_view(view: TaskToolOperationView, execution_id: UUID, call_id: str) -> None:
    if (
        view.owner.task_execution_id != execution_id or view.source_tool_call_id != call_id
        or view.completion_mode is not CompletionMode.JOIN
    ):
        raise TaskOperationError("operation identity changed", code="TOOL_RESULT_BINDING_MISMATCH")


class AsyncCallDispatcher:
    """以 Runtime 返回的操作为锚点。只有 SUBMITTED 且尚未取消时才可尝试建子。"""

    def __init__(self, operations: OperationReader, *, ensure_child: EnsureChild | None) -> None:
        self._operations = operations
        self._ensure_child = ensure_child

    async def ensure(
        self, view: TaskToolOperationView, *, tenant_id: str, actor_user_id: UUID,
        execution_id: UUID, call_id: str, tool_name: str | None, prepared_hash: str | None,
        previous: OperationWatermark | None = None, submitted: Mapping[str, object] | None = None,
    ) -> AsyncCallState:
        _verify_view(view, execution_id, call_id)
        mark = watermark_of(view, previous)
        child_id = view.task_id
        if (
            self._ensure_child is not None and not view.cancel_requested
            and mark.status is OperationStatus.SUBMITTED
            and view.status is OperationStatus.SUBMITTED and view.result is None and child_id is None
        ):
            if not tool_name or tool_name != view.tool_name:
                raise TaskOperationError("operation tool changed", code="TOOL_OPERATION_INPUT_MISMATCH")
            if submitted is None:
                recovery = await self._operations.get_recovery(
                    tenant_id=tenant_id, actor_user_id=actor_user_id,
                    execution_id=execution_id, call_id=call_id,
                )
                if recovery.operation_id != view.operation_id:
                    raise TaskOperationError("operation changed", code="TOOL_RESULT_BINDING_MISMATCH")
                if recovery.status is OperationStatus.CANCELLED:
                    view = view.model_copy(update={"status": recovery.status, "task_id": recovery.task_id})
                elif recovery.status is not OperationStatus.SUBMITTED or recovery.task_id is not None:
                    view = await self._operations.get(
                        tenant_id=tenant_id, actor_user_id=actor_user_id, operation_id=view.operation_id,
                    )
                    _verify_view(view, execution_id, call_id)
                elif (
                    not prepared_hash or recovery.input_hash != prepared_hash
                    or recovery.tool_name != tool_name
                ):
                    raise TaskOperationError(
                        "operation differs from the prepared call", code="TOOL_OPERATION_INPUT_MISMATCH",
                    )
                else:
                    submitted = recovery.arguments
                child_id, mark = view.task_id, watermark_of(view, mark)
            if submitted is not None:
                child_id = await self._ensure_child(call_id, view.operation_id, tool_name, submitted)
        return AsyncCallState(mark, result_content(view, mark), child_id)


__all__ = ["AsyncCallDispatcher", "AsyncCallState", "EnsureChild"]
