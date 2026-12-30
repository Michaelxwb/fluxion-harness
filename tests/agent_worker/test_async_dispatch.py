"""同一操作在提交、补建和消费中的身份与取消边界。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from muad_agent_worker.application.agentic.async_dispatch import AsyncCallDispatcher, AsyncCallState
from muad_agent_worker.application.agentic.async_results import (
    advance_watermarks,
    all_settled,
    result_content,
    views_by_call,
    watermark_of,
)
from muad_agent_worker.infrastructure.task_operation_client import TaskOperationError
from muad_contracts import (
    CompletionMode,
    OperationStatus,
    TaskToolOperationList,
    TaskToolOperationOwner,
    TaskToolOperationRecoveryView,
    TaskToolOperationResult,
    TaskToolOperationView,
    TerminalStatus,
)

pytestmark = pytest.mark.unit


class _Operations:
    def __init__(self) -> None:
        self.execution_id = uuid4()
        self.view = TaskToolOperationView(
            operation_id=uuid4(),
            owner=TaskToolOperationOwner(task_execution_id=self.execution_id),
            source_tool_call_id="call-1",
            tool_name="skill::s::run",
            completion_mode=CompletionMode.JOIN,
            status=OperationStatus.SUBMITTED,
            cancel_requested=False,
        )
        self.recovery = TaskToolOperationRecoveryView(
            operation_id=self.view.operation_id, status=self.view.status, tool_name=self.view.tool_name,
            arguments={"input": {"q": "frozen"}, "argv": []}, input_hash="sha256:frozen",
        )
        self.ensured: list[tuple[str, UUID, str, Mapping[str, object]]] = []
        self.reads = 0

    async def get_recovery(self, **_: object) -> TaskToolOperationRecoveryView:
        self.reads += 1
        return self.recovery

    async def get(self, **_: object) -> TaskToolOperationView:
        raise AssertionError("unexpected duplicate GET")

    async def list_operations(self, **_: object) -> TaskToolOperationList:
        raise AssertionError("unexpected list")

    async def child(self, call: str, op: UUID, name: str, args: Mapping[str, object]) -> UUID:
        self.ensured.append((call, op, name, args))
        return uuid4()

    async def ensure(self) -> AsyncCallState:
        return await AsyncCallDispatcher(self, ensure_child=self.child).ensure(
            self.view, tenant_id="t", actor_user_id=uuid4(), execution_id=self.execution_id,
            call_id="call-1", tool_name="skill::s::run", prepared_hash="sha256:frozen",
        )


def _result(*, late: bool = False) -> TaskToolOperationResult:
    return TaskToolOperationResult(
        event_id=uuid4(), task_event_id=uuid4(), task_event_seq=7,
        terminal_status=TerminalStatus.COMPLETED, completed_at=datetime.now(UTC),
        late=late, result={"text": "real result"},
    )


async def test_ensure_fills_missing_child_from_recovery_view() -> None:
    ops = _Operations()
    state = await ops.ensure()
    assert ops.ensured == [
        ("call-1", ops.view.operation_id, "skill::s::run", {"input": {"q": "frozen"}, "argv": []})
    ]
    assert state.task_id is not None and state.content is None
    assert ops.reads == 1


@pytest.mark.parametrize("stage", ["cancelled", "requested", "accepted", "received", "during"])
async def test_racing_cancel_never_creates_a_child_or_a_receipt(stage: str) -> None:
    ops = _Operations()
    if stage == "during":
        ops.recovery = ops.recovery.model_copy(update={"status": OperationStatus.CANCELLED})
    else:
        change = {
            "cancelled": {"status": OperationStatus.CANCELLED},
            "requested": {"cancel_requested": True},
            "accepted": {"task_id": uuid4()},
            "received": {"status": OperationStatus.RESULT_RECEIVED, "result": _result()},
        }
        ops.view = ops.view.model_copy(update=change[stage])
    state = await ops.ensure()
    assert not ops.ensured and ops.reads == (1 if stage == "during" else 0)
    if stage == "received":
        assert "real result" in str(state.content)
    elif stage in ("cancelled", "during"):
        assert "TASK_CANCELLED" in str(state.content)
        assert state.mark.receipt_seq == 0 and state.mark.consumed_event_id is None
    else:
        assert state.content is None and not all_settled([state.mark])


@pytest.mark.parametrize("field", ["operation_id", "input_hash", "tool_name", "actor", "call"])
async def test_recovery_requires_original_identity_and_prepared_input(field: str) -> None:
    ops = _Operations()
    if field == "actor":
        ops.execution_id = uuid4()
    elif field == "call":
        ops.view = ops.view.model_copy(update={"source_tool_call_id": "other"})
    else:
        value = uuid4() if field == "operation_id" else "other"
        ops.recovery = ops.recovery.model_copy(update={field: value})
    with pytest.raises(TaskOperationError):
        await ops.ensure()
    assert not ops.ensured


def test_conflicting_receipts_or_rebound_operations_are_rejected() -> None:
    view = _Operations().view
    result = _result()
    current = watermark_of(view.model_copy(update={"result": result}))
    other = view.model_copy(update={"source_tool_call_id": "other"})
    failed = result.model_copy(update={"terminal_status": TerminalStatus.FAILED})
    conflicting = [
        view.model_copy(update={"operation_id": uuid4()}), other,
        view.model_copy(update={"result": result.model_copy(update={"event_id": uuid4()})}),
        view.model_copy(update={"result": failed}),
    ]
    for conflict in conflicting:
        with pytest.raises(TaskOperationError):
            advance_watermarks([current], views_by_call([conflict]))
    with pytest.raises(TaskOperationError):
        views_by_call([view, other])


def test_late_is_evidence_only_and_cancellation_preserves_consumption() -> None:
    view = _Operations().view
    previous = watermark_of(view)
    late = view.model_copy(update={"status": OperationStatus.LATE, "result": _result(late=True)})
    assert watermark_of(late, previous) == previous
    assert not all_settled([watermark_of(late)])
    assert result_content(late, watermark_of(late)) is None
    cancelled = late.model_copy(update={"cancel_requested": True})
    mark = watermark_of(cancelled, previous)
    assert all_settled([mark]) and mark.status is OperationStatus.CANCELLED
    assert mark.receipt_seq == 0 and mark.consumed_event_id is None
    assert "TASK_CANCELLED" in str(result_content(cancelled, mark))
    assert "real result" not in str(result_content(cancelled, mark))
    assert watermark_of(late, mark) == mark
    consumed = watermark_of(view.model_copy(update={"result": _result()}))
    preserved = watermark_of(cancelled, consumed)
    assert preserved.consumed_event_id == consumed.consumed_event_id
    assert preserved.receipt_seq == consumed.receipt_seq
