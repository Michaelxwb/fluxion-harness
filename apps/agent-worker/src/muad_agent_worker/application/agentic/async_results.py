"""Worker 异步操作的消费水位。初读、等待前检查、补扫与恢复共用同一合并规则。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from muad_contracts import (
    OperationStatus,
    OperationWatermark,
    TaskToolOperationList,
    TaskToolOperationRecoveryView,
    TaskToolOperationView,
)

from ...infrastructure.task_operation_client import PAGE_SIZE, TaskOperationError, operation_result_content
from .suspension import TERMINAL_OPERATION_VALUES, pending_payload


class OperationReader(Protocol):
    """Runtime API-30 的只读面（`TaskOperationClient` 结构上满足它）。"""

    async def get(
        self, *, tenant_id: str, actor_user_id: UUID, operation_id: UUID
    ) -> TaskToolOperationView: ...

    async def get_recovery(
        self,
        *,
        tenant_id: str,
        actor_user_id: UUID,
        execution_id: UUID,
        call_id: str,
    ) -> TaskToolOperationRecoveryView: ...

    async def list_operations(
        self,
        *,
        tenant_id: str,
        actor_user_id: UUID,
        execution_id: UUID,
        ready: bool | None = None,
        page: int = 1,
        page_size: int = PAGE_SIZE,
    ) -> TaskToolOperationList: ...


@dataclass(frozen=True, slots=True)
class DeclaredCall:
    """只保留原声明身份与准备指纹，不携带可被意外重放的模型参数。"""

    call_id: str
    tool_name: str
    prepared_args_hash: str | None


def watermarks_from_payload(payload: Mapping[str, Any] | None) -> tuple[OperationWatermark, ...]:
    """从落库的 `wait_payload_json` 读回每个调用自己的水位。

    写入端（`interpret_execution` / `pending_payload`）已保证 `operations[]` 是非空对象数组，
    这里只是读回；非对象项忽略——坏载荷的后果是"没有水位可推进"（补扫只轮转、不改事实）。
    """
    if not isinstance(payload, Mapping):
        return ()
    entries = payload.get("operations")
    if not isinstance(entries, list):
        return ()
    return tuple(
        OperationWatermark.model_validate(entry) for entry in entries if isinstance(entry, Mapping)
    )


def payload_from_watermarks(watermarks: Sequence[OperationWatermark]) -> dict[str, object]:
    """水位 → `wait_payload_json`：与 `suspension.pending_payload` 同一形状，一个来源。"""
    return pending_payload(watermarks)


def settled(watermark: OperationWatermark) -> bool:
    """调用已收到有效结果或确认取消。"""
    return watermark.status.value in TERMINAL_OPERATION_VALUES


def all_settled(watermarks: Sequence[OperationWatermark]) -> bool:
    """**全部**调用终态才继续——部分完成不等于可以恢复模型回合。"""
    return bool(watermarks) and all(settled(item) for item in watermarks)


def _conflict(reason: str) -> TaskOperationError:
    return TaskOperationError(reason, code="TOOL_RESULT_BINDING_MISMATCH")


def merge_watermark(previous: OperationWatermark, incoming: OperationWatermark) -> OperationWatermark:
    """对账持久水位与新事实。墓碑可以没有收件，不能抹去已经消费的证据。"""
    if previous.call_id != incoming.call_id or previous.operation_id != incoming.operation_id:
        raise _conflict("operation identity changed")
    if incoming.receipt_seq and incoming.receipt_seq == previous.receipt_seq:
        if (incoming.consumed_event_id, incoming.status) != (previous.consumed_event_id, previous.status):
            raise _conflict("conflicting operation receipt")
        return previous
    if previous.status is OperationStatus.CANCELLED:
        return previous
    if incoming.status is OperationStatus.CANCELLED and not incoming.receipt_seq:
        return previous.model_copy(update={"status": OperationStatus.CANCELLED})
    if incoming.receipt_seq <= previous.receipt_seq:
        return previous
    if previous.consumed_event_id is not None and incoming.consumed_event_id == previous.consumed_event_id:
        raise _conflict("operation event sequence changed")
    return incoming


def watermark_of(
    view: TaskToolOperationView, previous: OperationWatermark | None = None,
) -> OperationWatermark:
    """只有实际收件或已确认取消才能结束等待。迟到回执只留在 Runtime 收件箱。"""
    result = view.result
    late = view.status is OperationStatus.LATE or (result is not None and result.late)
    status, sequence, event = view.status, 0, None
    if late:
        if view.cancel_requested:
            status = OperationStatus.CANCELLED
        elif status is not OperationStatus.CANCELLED:
            status = OperationStatus.LATE
    elif result is not None:
        if status is OperationStatus.CANCELLED and result.terminal_status.value != status.value:
            raise _conflict("result contradicts cancellation")
        status = OperationStatus(result.terminal_status.value)
        sequence, event = result.task_event_seq, result.event_id
    elif status in (OperationStatus.COMPLETED, OperationStatus.FAILED):
        raise _conflict("terminal operation has no receipt")
    current = OperationWatermark(
        operation_id=view.operation_id, call_id=view.source_tool_call_id, status=status,
        receipt_seq=sequence, consumed_event_id=event,
    )
    return current if previous is None else merge_watermark(previous, current)


def result_content(view: TaskToolOperationView, mark: OperationWatermark) -> str | None:
    """按已接受事件取正文。取消墓碑使用稳定错误码，不合成事件或确认未知写入。"""
    if mark.status is OperationStatus.CANCELLED:
        return '{"error": {"code": "TASK_CANCELLED", "message": "异步任务已取消"}}'
    if not settled(mark):
        return None
    if view.result is None or view.result.late or view.result.event_id != mark.consumed_event_id:
        raise _conflict("missing accepted operation receipt")
    return operation_result_content(view.result)


def verify_bindings(
    watermarks: Sequence[OperationWatermark], views: Mapping[str, TaskToolOperationView],
) -> None:
    """在任何补建或推进之前，按调用和操作两个方向校验。"""
    by_id = {mark.operation_id: mark.call_id for mark in watermarks}
    if len(by_id) != len(watermarks) or len({mark.call_id for mark in watermarks}) != len(watermarks):
        raise _conflict("duplicate operation watermark")
    for key, view in views.items():
        if key != view.source_tool_call_id or by_id.get(view.operation_id, key) != key:
            raise _conflict("operation call changed")
    for mark in watermarks:
        current = views.get(mark.call_id)
        if current is not None and mark.operation_id != current.operation_id:
            raise _conflict("call operation changed")


def advance_watermarks(
    watermarks: Sequence[OperationWatermark], views: Mapping[str, TaskToolOperationView],
) -> tuple[OperationWatermark, ...]:
    """只推进本次等待的集合，不扩大到历史操作。"""
    verify_bindings(watermarks, views)
    return tuple(
        watermark_of(found, mark) if (found := views.get(mark.call_id)) is not None else mark
        for mark in watermarks
    )


def views_by_call(views: Sequence[TaskToolOperationView]) -> dict[str, TaskToolOperationView]:
    indexed = {view.source_tool_call_id: view for view in views}
    if len(indexed) != len(views) or len({view.operation_id for view in views}) != len(views):
        raise _conflict("duplicate operation or call")
    return indexed


async def read_operations(
    operations: OperationReader,
    *,
    tenant_id: str,
    actor_user_id: UUID,
    execution_id: UUID,
    waiting: Sequence[OperationWatermark] = (),
    on_page: Callable[[], None] | None = None,
) -> dict[str, TaskToolOperationView]:
    """恢复读取全部。等待前检查和补扫只保留原集合，仍验证每个已读页的身份与连续性。"""
    wanted = {mark.call_id: mark.operation_id for mark in waiting}
    ids = set(wanted.values())
    if len(wanted) != len(waiting) or len(ids) != len(waiting):
        raise _conflict("duplicate operation watermark")
    calls: set[str] = set()
    seen: set[UUID] = set()
    found: dict[str, TaskToolOperationView] = {}
    total = None
    page = 1
    while True:
        listing = await operations.list_operations(
            tenant_id=tenant_id, actor_user_id=actor_user_id, execution_id=execution_id,
            page=page, page_size=PAGE_SIZE,
        )
        if total is None:
            total = listing.total
        if (
            listing.page != page or listing.page_size != PAGE_SIZE or listing.total != total
            or len(listing.items) != min(PAGE_SIZE, total - len(seen))
        ):
            raise _conflict("inconsistent operation page")
        for call, view in views_by_call(listing.items).items():
            key = view.operation_id
            if view.owner.task_execution_id != execution_id:
                raise _conflict("operation owner changed")
            if call in calls or key in seen:
                raise _conflict("duplicate operation or call")
            calls.add(call)
            seen.add(key)
            if wanted and (call in wanted or key in ids) and wanted.get(call) != key:
                raise _conflict("operation identity changed")
            if not wanted or call in wanted:
                found[call] = view
        if on_page is not None:
            on_page()
        if len(seen) == total or (wanted and len(found) == len(wanted)):
            return found
        page += 1


__all__ = [
    "DeclaredCall",
    "OperationReader",
    "advance_watermarks",
    "all_settled",
    "merge_watermark",
    "payload_from_watermarks",
    "result_content",
    "read_operations",
    "settled",
    "verify_bindings",
    "views_by_call",
    "watermark_of",
    "watermarks_from_payload",
]
