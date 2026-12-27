"""TASK-020：ASYNC 多 operation 的等待、恢复与补扫（真实 PG + 真实并发会话）。

真实验证边界：

- **真实 PostgreSQL**（隔离租户）：等待行、`task_execution_checkpoint`、`task_event`、claim
  与补扫的行锁都是真行；并发用**真的并发会话**（两个连接同时扫同一行）。
- **生产代码**：`AgenticTaskExecutor` / `WorkerLoop._wait` / `WorkerLoop._supervise_task` /
  `AsyncResultSweeper` / `TaskClaimer` / `load_resume_state` 全部是生产实现。
- **替身只在网络边界**：模型 provider 是脚本化传输；Runtime API-30 的 operation 读写是内存里的
  同形实现（调用身份唯一、`input_hash` 冲突、结果按 `event_id` 幂等——它的真实语义由 TASK-007
  的验收覆盖）。Worker 的等待状态、水位与 checkpoint 一律真落库。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.model import ModelMessage, ModelResponse, ModelRole, ModelToolCall
from muad_agent_core.tools import (
    AssistantTurn,
    ExecutionOutcome,
    PreparedCall,
    ToolCall,
    ToolCompleted,
    not_applicable_outcome,
    tool_exception_outcome,
)
from muad_agent_core.tools.pipeline import compute_args_hash
from muad_agent_worker.application.agentic.async_results import (
    advance_watermarks,
    all_settled,
    payload_from_watermarks,
    read_operations,
    watermark_of,
)
from muad_agent_worker.application.agentic.checkpoints import (
    TaskCheckpointStore,
)
from muad_agent_worker.application.agentic.errors import AgenticError
from muad_agent_worker.application.agentic.events import TaskEventSink
from muad_agent_worker.application.agentic.model import ModelTarget
from muad_agent_worker.application.agentic.run import (
    AgenticDependencies,
    ResumeState,
    load_resume_state,
)
from muad_agent_worker.application.agentic.snapshot import FrozenAgenticExecution, load_frozen_execution
from muad_agent_worker.application.execution_lease import ExecutionIdentity
from muad_agent_worker.infrastructure.models.task import TaskEvent, TaskExecution
from muad_agent_worker.infrastructure.task_operation_client import (
    PAGE_SIZE,
    TaskOperationClient,
    TaskOperationError,
)
from muad_agent_worker.worker.agentic_executor import AgenticTaskExecutor
from muad_agent_worker.worker.agentic_skills import AgenticSkillTools
from muad_agent_worker.worker.async_sweep import AsyncResultSweeper
from muad_agent_worker.worker.claimer import TaskClaimer
from muad_agent_worker.worker.dispatch import TaskTypeExecutor
from muad_agent_worker.worker.execution_outcomes import OutcomeKind, TaskOutcome, interpret_execution
from muad_agent_worker.worker.executor import TaskExecutionError
from muad_agent_worker.worker.reminder import ReminderExecutor
from muad_agent_worker.worker.service import WorkerLoop
from muad_contracts import (
    CompletionMode,
    OperationStatus,
    OperationWatermark,
    TaskStatus,
    TaskToolOperationList,
    TaskToolOperationOwner,
    TaskToolOperationRecoveryView,
    TaskToolOperationResult,
    TaskToolOperationView,
    TerminalStatus,
    ToolRetrySafety,
    WaitKind,
)
from sqlalchemy import select

from agent_worker.conftest import RecordingNotifier, TenantContext
from agent_worker.helpers import capture_statements
from agent_worker.test_scheduled_v2_agentic_adapter import (
    ACTOR_ID,
    STAGING_TOOL,
    WORKER_INSTANCE,
    RecordingCapacity,
    RecordingCredentials,
    StubResolver,
    agentic_snapshot,
    insert_task,
)
from tests.kernel_adapter_contract import ScriptedModelProvider, text_reply, tool_call_reply


def _event_model() -> ModelTarget:
    return ModelTarget(uuid.uuid4(), "gpt-test", "OPENAI", {}, ())


pytestmark = pytest.mark.integration

RECEIPT = '{"async_operation": {"operation_id": "00000000-0000-4000-8000-000000000009"}}'


def staging_call(call_id: str, query: str = "本周") -> ModelToolCall:
    return ModelToolCall(
        call_id,
        "execute",
        {
            "target": "skill",
            "skill_key": "deliver",
            "tool": "deliver_report",
            "input": {"q": query},
            "argv": [],
        },
    )


# ---------------------------------------------------------------------------
# Runtime API-30 的内存同形实现（只替身网络边界）
# ---------------------------------------------------------------------------


@dataclass
class _Operation:
    operation_id: uuid.UUID
    call_id: str
    tool_name: str
    input_hash: str
    arguments: dict[str, Any] = field(default_factory=dict)
    execution_id: uuid.UUID | None = None
    result: TaskToolOperationResult | None = None


class MemoryOperations:
    """调用身份唯一 + `input_hash` 冲突 + 结果按 `event_id` 幂等（与 API-30 同口径）。"""

    def __init__(self) -> None:
        self.submits: list[tuple[str, str, dict[str, Any]]] = []
        self.operations: dict[str, _Operation] = {}
        self.unavailable = False
        #: 下一次读取 operation 列表**之前**/之后把结果补上：两种到达时序。
        self.complete_before_read: list[str] = []
        self.complete_after_read: list[str] = []
        self._sequence = 0
        self.cancelled: set[str] = set()
        self.cancel_before_read: set[str] = set()
        self.recoveries: list[str] = []
        self.pages: list[tuple[uuid.UUID, int]] = []

    async def submit(
        self,
        *,
        tenant_id: str,
        actor_user_id: uuid.UUID,
        execution_id: uuid.UUID,
        call_id: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        completion_mode: CompletionMode = CompletionMode.JOIN,
        input_hash: str | None = None,
    ) -> TaskToolOperationView:
        self.submits.append((call_id, tool_name, dict(arguments)))
        fingerprint = input_hash or compute_args_hash(arguments)
        existing = self.operations.get(call_id)
        if existing is not None:
            if existing.input_hash != fingerprint:
                raise TaskOperationError("input mismatch", code="TOOL_OPERATION_INPUT_MISMATCH")
            existing.execution_id = execution_id
            return self._view(existing, completion_mode)
        created = _Operation(
            uuid.uuid4(),
            call_id,
            tool_name,
            fingerprint,
            arguments=dict(arguments),
            execution_id=execution_id,
        )
        self.operations[call_id] = created
        return self._view(created, completion_mode)

    async def list_operations(
        self,
        *,
        tenant_id: str,
        actor_user_id: uuid.UUID,
        execution_id: uuid.UUID,
        ready: bool | None = None,
        page: int = 1,
        page_size: int = 100,
    ) -> TaskToolOperationList:
        self.pages.append((execution_id, page))
        if self.unavailable:
            raise TaskOperationError("runtime unavailable", code="GATEWAY_TIMEOUT")
        self.cancelled.update(self.cancel_before_read)
        self.cancel_before_read.clear()
        for call_id in self.complete_before_read:
            self.complete(call_id)
        self.complete_before_read.clear()
        items = [
            self._view(op, CompletionMode.JOIN)
            for op in self.operations.values() if op.execution_id == execution_id
        ]
        for call_id in self.complete_after_read:
            self.complete(call_id)
        self.complete_after_read.clear()
        if ready is not None:
            items = [item for item in items if (item.result is not None) == ready]
        offset = (page - 1) * page_size
        return TaskToolOperationList(
            items=items[offset:offset + page_size], page=page, page_size=page_size, total=len(items),
        )

    async def get_recovery(
        self,
        *,
        tenant_id: str,
        actor_user_id: uuid.UUID,
        execution_id: uuid.UUID,
        call_id: str,
    ) -> TaskToolOperationRecoveryView:
        self.recoveries.append(call_id)
        operation = self.operations.get(call_id)
        if operation is None:
            from muad_agent_worker.infrastructure.task_operation_client import TaskOperationError

            raise TaskOperationError("not found", code="COMMON_NOT_FOUND")
        view = self._view(operation, CompletionMode.JOIN)
        return TaskToolOperationRecoveryView(
            operation_id=operation.operation_id,
            status=view.status,
            task_id=view.task_id,
            tool_name=operation.tool_name,
            arguments=dict(operation.arguments),
            input_hash=operation.input_hash,
        )

    async def get(
        self, *, tenant_id: str, actor_user_id: uuid.UUID, operation_id: uuid.UUID
    ) -> TaskToolOperationView:
        for operation in self.operations.values():
            if operation.operation_id == operation_id:
                return self._view(operation, CompletionMode.JOIN)
        raise TaskOperationError("operation not found", code="COMMON_NOT_FOUND")

    def complete(
        self,
        call_id: str,
        text: str | None = None,
        *,
        error_code: str | None = None,
        late: bool = False,
    ) -> None:
        operation = self.operations[call_id]
        self._sequence += 1
        operation.result = TaskToolOperationResult(
            event_id=uuid.uuid4(),
            task_event_id=uuid.uuid4(),
            task_event_seq=self._sequence,
            terminal_status=TerminalStatus.FAILED if error_code else TerminalStatus.COMPLETED,
            completed_at=datetime.now(UTC),
            late=late,
            result=None if error_code else {"text": text or f"{call_id}-结果"},
            error_code=error_code,
        )

    def _view(self, operation: _Operation, mode: CompletionMode) -> TaskToolOperationView:
        result = operation.result
        cancelled = operation.call_id in self.cancelled
        status = OperationStatus.CANCELLED if cancelled else OperationStatus.SUBMITTED
        if result is not None:
            status = (
                OperationStatus.LATE if result.late else OperationStatus(result.terminal_status.value)
            )
        return TaskToolOperationView(
            operation_id=operation.operation_id,
            owner=TaskToolOperationOwner(task_execution_id=operation.execution_id),
            source_tool_call_id=operation.call_id,
            tool_name=operation.tool_name,
            completion_mode=mode,
            status=status,
            cancel_requested=cancelled,
            result=result,
        )


class ScriptedFactory:
    def __init__(self) -> None:
        self.script: list[ModelResponse] = []
        self._active: list[ModelResponse] | None = None
        self.provider: ScriptedModelProvider | None = None

    def __call__(self, **_: Any) -> ScriptedModelProvider:
        # A new lease segment continues the scripted conversation until the test supplies another one.
        if self.provider is None or self._active is not self.script:
            self._active = self.script
            self.provider = ScriptedModelProvider(self.script)
        return self.provider


@dataclass
class AsyncHarness:
    tenant: TenantContext
    operations: MemoryOperations
    factory: ScriptedFactory
    http: httpx.AsyncClient
    executor: AgenticTaskExecutor

    @property
    def model_calls(self) -> int:
        return self.factory.provider.call_count if self.factory.provider is not None else 0

    def last_tool_messages(self) -> dict[str, str]:
        assert self.factory.provider is not None and self.factory.provider.requests
        messages = self.factory.provider.requests[-1].messages
        return {
            str(message.tool_call_id): message.content
            for message in messages
            if message.role is ModelRole.TOOL
        }

    async def outcome(self, task: TaskExecution) -> TaskOutcome:
        envelope = await self.executor.execute(task)
        return interpret_execution(envelope, now=datetime.now(UTC))


def build_harness(tenant: TenantContext, http: httpx.AsyncClient) -> AsyncHarness:
    operations = MemoryOperations()
    factory = ScriptedFactory()
    deps = AgenticDependencies(
        settings=tenant.settings,
        sessions=tenant.session_factory,
        artifact_resolver=StubResolver(),  # type: ignore[arg-type]
        skill_executor=object(),  # type: ignore[arg-type]
        capacity=RecordingCapacity(),  # type: ignore[arg-type]
        credentials=RecordingCredentials(),  # type: ignore[arg-type]
        operations=operations,  # type: ignore[arg-type]
        artifacts=None,
        mcp_http=http,
        provider_factory=factory,
    )

    def skill_runner(frozen: FrozenAgenticExecution, suspension: Any, egress) -> AgenticSkillTools:
        return AgenticSkillTools(
            task=frozen.task,
            resolver=StubResolver(),  # type: ignore[arg-type]
            executor=object(),  # type: ignore[arg-type]
            settings=tenant.settings,
            sessions=tenant.session_factory,
            suspension=suspension,
            operations=operations,  # type: ignore[arg-type]
            workspace_store=None,
            create_async_child=False,
            egress=egress,
        )

    return AsyncHarness(
        tenant=tenant,
        operations=operations,
        factory=factory,
        http=http,
        executor=AgenticTaskExecutor(deps=deps, skill_runner=skill_runner),
    )


@pytest.fixture
async def harness(tenant: TenantContext) -> AsyncHarness:
    http = httpx.AsyncClient()
    try:
        yield build_harness(tenant, http)
    finally:
        await http.aclose()


def worker_loop(harness: AsyncHarness) -> WorkerLoop:
    """生产 WorkerLoop：等待状态与补扫都走真实现，只有 AGENTIC 执行器被注入。"""
    return WorkerLoop(
        harness.tenant.session_factory,
        harness.tenant.settings,
        instance_id=WORKER_INSTANCE,
        operations=harness.operations,  # type: ignore[arg-type]
        executor=TaskTypeExecutor(
            reminder=ReminderExecutor(),
            skill=object(),  # type: ignore[arg-type]
            agentic=harness.executor,
        ),
    )


def sweeper(harness: AsyncHarness, *, batch_size: int = 32) -> AsyncResultSweeper:
    return AsyncResultSweeper(
        harness.tenant.session_factory,
        harness.operations,  # type: ignore[arg-type]
        interval_sec=1.0,
        batch_size=batch_size,
    )


async def fetch(tenant: TenantContext, task_id: uuid.UUID) -> TaskExecution:
    async with tenant.session_factory() as session:
        row = await session.get(TaskExecution, task_id)
    assert row is not None
    return row


async def operations_of(task: TaskExecution) -> dict[str, dict[str, Any]]:
    return {
        str(entry["call_id"]): dict(entry)
        for entry in (task.wait_payload_json or {}).get("operations") or []
    }


async def execution_events(tenant: TenantContext, task_id: uuid.UUID) -> list[TaskEvent]:
    async with tenant.session_factory() as session:
        return list(
            await session.scalars(
                select(TaskEvent)
                .where(
                    TaskEvent.tenant_id == tenant.tenant_id,
                    TaskEvent.entity_id == task_id,
                    TaskEvent.entity_type == "EXECUTION",
                )
                .order_by(TaskEvent.seq)
            )
        )


async def seed_turn_boundary(
    tenant: TenantContext,
    task: TaskExecution,
    *,
    call_id: str = "call-1",
    arguments: Mapping[str, Any] | None = None,
    receipt: str | None = None,
) -> TaskExecution:
    """造一个真实的"回合边界崩溃现场"：assistant 事件 + 可选 tool 结果事件 + checkpoint。"""
    sink = TaskEventSink(
        tenant.session_factory,
        identity=ExecutionIdentity.from_task(task),
        model=_event_model(), deadline_at=datetime.now(UTC),
    )
    message = ModelMessage(
        role=ModelRole.ASSISTANT,
        content="",
        tool_calls=(
            ModelToolCall(
                call_id,
                STAGING_TOOL,
                dict(arguments or {"input": {"q": "本周"}, "argv": []}),
            ),
        ),
    )
    await sink.on_assistant_turn(
        AssistantTurn(
            message,
            (
                ToolCall(
                    call_id,
                    STAGING_TOOL,
                    STAGING_TOOL,
                    dict(arguments or {"input": {"q": "本周"}, "argv": []}),
                ),
            ),
        )
    )
    if receipt is not None:
        await sink.on_tool_prepared(
            PreparedCall(
                call=ToolCall(
                    call_id,
                    STAGING_TOOL,
                    STAGING_TOOL,
                    dict(arguments or {"input": {"q": "本周"}, "argv": []}),
                ),
                args_hash="sha256:test",
                args_preview={},
                source="SKILL",
                tool_name=STAGING_TOOL,
                retry_safety=ToolRetrySafety.NON_RETRYABLE,
            )
        )
        await sink.on_tool_completed(
            ToolCompleted(
                tool_call_id=call_id,
                tool_name=STAGING_TOOL,
                status="SUCCEEDED",
                outcome=not_applicable_outcome(),
                content=receipt,
            )
        )
    await sink.flush()
    store = TaskCheckpointStore(
        tenant.session_factory,
        ExecutionIdentity(task.tenant_id, task.id, WORKER_INSTANCE, task.lease_epoch),
    )
    await store.persist(RunnerCheckpoint(turns=1, tool_calls=1))
    return await fetch(tenant, task.id)


async def test_no_checkpoint_recovery_rebuilds_counters_and_failure_state(
    harness: AsyncHarness,
) -> None:
    """没有 checkpoint 也要从事件恢复轮次、工具计数与不可重试失败。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    sink = TaskEventSink(
        tenant.session_factory,
        identity=ExecutionIdentity.from_task(task),
        model=_event_model(), deadline_at=datetime.now(UTC),
    )
    call = ToolCall("call-1", "write_tool", "write_tool", {"value": 1})
    await sink.on_assistant_turn(
        AssistantTurn(
            ModelMessage(
                role=ModelRole.ASSISTANT,
                content="",
                tool_calls=(ModelToolCall("call-1", "write_tool", {"value": 1}),),
            ),
            (call,),
        )
    )
    await sink.on_tool_prepared(
        PreparedCall(
            call=call,
            args_hash=compute_args_hash(call.arguments),
            args_preview={},
            source="PLATFORM",
            tool_name="write_tool",
            retry_safety=ToolRetrySafety.NON_RETRYABLE,
        )
    )
    await sink.on_tool_completed(
        ToolCompleted(
            tool_call_id="call-1",
            tool_name="write_tool",
            status="ERROR",
            outcome=tool_exception_outcome(
                code="PLATFORM_AUTH_REJECTED",
                message="rejected",
                retryable=False,
            ),
            content="rejected",
        )
    )
    await sink.flush()

    resume = await load_resume_state(tenant.session_factory, load_frozen_execution(task), operations=None)

    assert resume is not None
    assert resume.checkpoint.turns == 1
    assert resume.checkpoint.tool_calls == 1
    assert resume.checkpoint.failure_state is not None
    assert resume.checkpoint.failure_state["no_progress"] is False
    assert resume.checkpoint.failure_state["unknown_write_targets"] == []
    assert resume.checkpoint.failure_state["blocked_attempts"] == [
        f"write_tool:{compute_args_hash(call.arguments)}"
    ]
    assert resume.checkpoint.failure_state["last_failure"]["code"] == "PLATFORM_AUTH_REJECTED"


# ---------------------------------------------------------------------------
# 水位：纯计算口径（乱序 / 重复 / 迟到不推回）
# ---------------------------------------------------------------------------


def test_watermarks_are_per_call_and_never_regress() -> None:
    first = OperationWatermark(
        operation_id=uuid.uuid4(), call_id="call-1", status=OperationStatus.SUBMITTED
    )
    second = OperationWatermark(
        operation_id=uuid.uuid4(), call_id="call-2", status=OperationStatus.SUBMITTED
    )
    result = TaskToolOperationResult(
        event_id=uuid.uuid4(),
        task_event_id=uuid.uuid4(),
        task_event_seq=7,
        terminal_status=TerminalStatus.COMPLETED,
        completed_at=datetime.now(UTC),
        late=False,
        result={"text": "ok"},
    )
    views = {
        "call-2": TaskToolOperationView(
            operation_id=second.operation_id,
            owner=TaskToolOperationOwner(task_execution_id=uuid.uuid4()),
            source_tool_call_id="call-2",
            completion_mode=CompletionMode.JOIN,
            status=OperationStatus.COMPLETED,
            cancel_requested=False,
            result=result,
        )
    }
    advanced = advance_watermarks((first, second), views)
    assert advanced[0] == first, "一个调用早到的结果不能推进另一个调用的水位"
    assert advanced[1].consumed_event_id == result.event_id
    assert not all_settled(advanced)
    # 重复读到同一个 event_id：水位不变（按 event_id 幂等）。
    assert advance_watermarks(advanced, views) == advanced
    # 迟到的旧结果（更小的 receipt_seq）不得把水位推回去。
    stale = TaskToolOperationResult(
        event_id=uuid.uuid4(),
        task_event_id=uuid.uuid4(),
        task_event_seq=3,
        terminal_status=TerminalStatus.COMPLETED,
        completed_at=datetime.now(UTC),
        late=False,
        result={"text": "old"},
    )
    stale_views = {
        "call-2": views["call-2"].model_copy(update={"result": stale}),
    }
    assert advance_watermarks(advanced, stale_views) == advanced


# ---------------------------------------------------------------------------
# 多 operation：同回合两条调用，各自水位、全部终态才续接
# ---------------------------------------------------------------------------


async def test_two_operations_keep_independent_watermarks_and_resume_only_when_all_settle(
    harness: AsyncHarness, monkeypatch: pytest.MonkeyPatch, notifier: RecordingNotifier,
) -> None:
    from muad_agent_worker.application.agentic import snapshot

    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.QUEUED, attempt=0)
    parse = Mock(wraps=snapshot.load_schedule_snapshot)
    monkeypatch.setattr(snapshot, "load_schedule_snapshot", parse)
    harness.factory.script = [
        tool_call_reply(staging_call("call-1", "A"), staging_call("call-2", "B")),
        text_reply("已合并"),
    ]
    worker = worker_loop(harness)
    assert await worker.run_once() == task.id

    parse.assert_called_once()
    waiting = await fetch(tenant, task.id)
    assert waiting.status == str(TaskStatus.WAITING_EXTERNAL)
    assert waiting.wait_kind == WaitKind.ASYNC_OPERATION.value
    assert waiting.lease_owner is None
    watermarks = (await operations_of(waiting)).values()
    assert {entry["call_id"] for entry in watermarks} == {"call-1", "call-2"}
    assert all(entry["status"] == OperationStatus.SUBMITTED.value for entry in watermarks)

    # 结果乱序：call-2 先到。只推进它自己，执行仍不可续接。
    harness.operations.complete("call-2", "结果B")
    sweep = AsyncResultSweeper(tenant.session_factory, harness.operations, interval_sec=1, notifier=notifier)
    assert await sweep.sweep() == 1
    assert notifier.calls == []
    partial = await operations_of(await fetch(tenant, task.id))
    assert partial["call-2"]["status"] == OperationStatus.COMPLETED.value
    assert partial["call-1"]["status"] == OperationStatus.SUBMITTED.value
    assert await TaskClaimer(tenant.session_factory, tenant.settings).claim_one(WORKER_INSTANCE) is None

    # call-1 到齐：两条都终态，claim 才按 EXTERNAL 续接（不消耗业务重试）。
    harness.operations.complete("call-1", "结果A")
    assert await sweep.sweep() == 1
    assert await sweep.sweep() == 0
    assert notifier.calls == ["claim"]
    settled = await operations_of(await fetch(tenant, task.id))
    assert all(entry["status"] == OperationStatus.COMPLETED.value for entry in settled.values())

    harness.factory.script = [text_reply("已合并")]
    assert await worker.run_once() == task.id
    assert parse.call_count == 2
    finished = await fetch(tenant, task.id)
    assert finished.status == str(TaskStatus.COMPLETED)
    assert finished.attempt == 1 and finished.resume_count == 1
    contents = harness.last_tool_messages()
    assert "结果A" in contents["call-1"] and "结果B" in contents["call-2"]


async def test_partial_failure_resumes_with_each_call_result_in_place(harness: AsyncHarness) -> None:
    tenant = harness.tenant
    await insert_task(tenant, agentic_snapshot(), status=TaskStatus.QUEUED, attempt=0)
    harness.factory.script = [
        tool_call_reply(staging_call("call-1", "A"), staging_call("call-2", "B")),
        text_reply("已按失败处理"),
    ]
    worker = worker_loop(harness)
    await worker.run_once()

    harness.operations.complete("call-1", "结果A")
    harness.operations.complete("call-2", error_code="SKILL_EXECUTION_FAILED")
    assert await sweeper(harness).sweep() == 1

    await worker.run_once()
    contents = harness.last_tool_messages()
    assert "结果A" in contents["call-1"]
    assert "SKILL_EXECUTION_FAILED" in contents["call-2"], "部分失败不得丢另一个已到的结果"


async def test_second_suspension_keeps_the_first_result_in_history(harness: AsyncHarness) -> None:
    """两轮异步提交：第一轮的结果在第二次挂起之后仍在历史里（不是提交回执）。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.QUEUED, attempt=0)
    harness.factory.script = [tool_call_reply(staging_call("call-1", "A")), text_reply("第一轮")]
    worker = worker_loop(harness)
    await worker.run_once()

    harness.operations.complete("call-1", "结果A")
    assert await sweeper(harness).sweep() == 1
    # 第二段：模型看到第一轮的真实结果后再提交一个异步调用（新 provider，按段消费脚本）。
    harness.factory.script = [tool_call_reply(staging_call("call-2", "B")), text_reply("第二轮")]
    await worker.run_once()

    second = await fetch(tenant, task.id)
    assert second.status == str(TaskStatus.WAITING_EXTERNAL)
    assert set(await operations_of(second)) == {"call-2"}
    harness.operations.complete("call-2", "结果B")
    assert await sweeper(harness).sweep() == 1
    harness.factory.script = [text_reply("两轮都完成")]
    await worker.run_once()

    assert (await fetch(tenant, task.id)).status == str(TaskStatus.COMPLETED)
    contents = harness.last_tool_messages()
    assert "结果A" in contents["call-1"], "第一次挂起的结果必须在第二次恢复后仍在历史里"
    assert "结果B" in contents["call-2"]


# ---------------------------------------------------------------------------
# 进入等待前的就绪检查
# ---------------------------------------------------------------------------


async def test_ready_result_continues_in_the_same_lease(harness: AsyncHarness) -> None:
    """结果在等待前就绪：不写 `WAITING_EXTERNAL`、不释放租约、不消耗 resume。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.QUEUED, attempt=0)
    harness.factory.script = [tool_call_reply(staging_call("call-1")), text_reply("已确认")]
    harness.operations.complete_before_read.append("call-1")

    assert await worker_loop(harness).run_once() == task.id
    finished = await fetch(tenant, task.id)
    assert finished.status == str(TaskStatus.COMPLETED)
    assert finished.resume_count == 0 and finished.attempt == 1
    assert finished.wait_kind is None and finished.wait_payload_json is None
    events = [event.event_type for event in await execution_events(tenant, task.id)]
    assert events.count("CLAIMED") == 1
    assert "WAITING_EXTERNAL" not in events
    assert "结果" in harness.last_tool_messages()["call-1"]
    assert harness.model_calls == 2
    assert [key for key, _, _ in harness.operations.submits] == ["call-1"]


async def test_result_arriving_after_the_ready_check_is_recovered_by_the_sweep(
    harness: AsyncHarness,
) -> None:
    """就绪检查与等待写入之间到达的结果由**持久补扫**兜底（没有 hint 也能前进）。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.QUEUED, attempt=0)
    harness.factory.script = [tool_call_reply(staging_call("call-1")), text_reply("已确认")]
    harness.operations.complete_after_read.append("call-1")

    worker = worker_loop(harness)
    await worker.run_once()
    waiting = await fetch(tenant, task.id)
    assert waiting.status == str(TaskStatus.WAITING_EXTERNAL)
    assert (await operations_of(waiting))["call-1"]["status"] == OperationStatus.SUBMITTED.value

    # 丢了 hint / Redis 不可用 / 进程重启：一个全新的补扫器照样推进（默认 NullWakeupListener）。
    assert await sweeper(harness).sweep() == 1
    advanced = await operations_of(await fetch(tenant, task.id))
    assert advanced["call-1"]["status"] == OperationStatus.COMPLETED.value
    assert advanced["call-1"]["consumed_event_id"]

    harness.factory.script = [text_reply("已确认")]
    await worker.run_once()
    finished = await fetch(tenant, task.id)
    assert finished.status == str(TaskStatus.COMPLETED)
    assert finished.resume_count == 1 and finished.attempt == 1
    assert "结果" in harness.last_tool_messages()["call-1"]


async def test_unreadable_inbox_keeps_waiting_and_the_sweep_retries(harness: AsyncHarness) -> None:
    """Runtime 读不到时按"仍有未终态"处理：等待照样落库，补扫下一次继续。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.QUEUED, attempt=0)
    harness.factory.script = [tool_call_reply(staging_call("call-1")), text_reply("已确认")]
    worker = worker_loop(harness)
    harness.operations.unavailable = True
    await worker.run_once()
    waiting = await fetch(tenant, task.id)
    assert waiting.status == str(TaskStatus.WAITING_EXTERNAL)
    assert (await operations_of(waiting))["call-1"]["status"] == OperationStatus.SUBMITTED.value

    harness.operations.unavailable = False
    harness.operations.complete("call-1")
    assert await sweeper(harness).sweep() == 1
    harness.factory.script = [text_reply("已确认")]
    await worker.run_once()
    assert (await fetch(tenant, task.id)).status == str(TaskStatus.COMPLETED)


# ---------------------------------------------------------------------------
# 崩溃窗口：提交前/提交后、checkpoint 前/后
# ---------------------------------------------------------------------------


async def test_crash_before_checkpoint_without_operation_does_not_replay(
    harness: AsyncHarness,
) -> None:
    """回合边界崩溃、没有任何 prepared/operation：声明补 NOT_EXECUTED，不重新提交、不重放参数。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    crashed = await seed_turn_boundary(tenant, task)
    harness.factory.script = [text_reply("恢复后继续")]

    outcome = await harness.outcome(crashed)
    assert outcome.kind is OutcomeKind.COMPLETED
    assert harness.operations.submits == [], "声明窗口不得当成首次执行"
    assert harness.operations.operations == {}
    assert harness.model_calls == 1
    tool_messages = harness.last_tool_messages()
    assert "TOOL_NOT_EXECUTED" in tool_messages["call-1"]

async def test_crash_after_the_receipt_replaces_it_without_resubmitting(
    harness: AsyncHarness,
) -> None:
    """回合收口后、checkpoint 前崩溃：事件里是提交回执，恢复时换成真实结果，不重提交。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    await harness.operations.submit(
        tenant_id=tenant.tenant_id,
        actor_user_id=task.actor_user_id,
        execution_id=task.id,
        call_id="call-1",
        tool_name=STAGING_TOOL,
        arguments={"input": {"q": "本周"}, "argv": []},
    )
    harness.operations.complete("call-1", "真实结果")
    harness.operations.submits.clear()
    crashed = await seed_turn_boundary(tenant, task, receipt=RECEIPT)
    harness.factory.script = [text_reply("已确认")]

    outcome = await harness.outcome(crashed)
    assert outcome.kind is OutcomeKind.COMPLETED
    assert harness.operations.submits == [], "回执已落库的调用不得重提交"
    assert "真实结果" in harness.last_tool_messages()["call-1"]


async def test_recovery_with_changed_arguments_fails_explicitly(harness: AsyncHarness) -> None:
    """同一调用身份换了参数：显式 `TOOL_OPERATION_INPUT_MISMATCH`，不静默开第二个调用。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    await harness.operations.submit(
        tenant_id=tenant.tenant_id,
        actor_user_id=task.actor_user_id,
        execution_id=task.id,
        call_id="call-1",
        tool_name=STAGING_TOOL,
        arguments={"input": {"q": "崩溃前的参数"}, "argv": []},
    )
    harness.operations.submits.clear()
    crashed = await seed_turn_boundary(tenant, task, arguments={"input": {"q": "换过的参数"}, "argv": []})

    with pytest.raises(TaskExecutionError) as failure:
        await harness.executor.execute(crashed)
    assert failure.value.code == "TOOL_OPERATION_INPUT_MISMATCH"
    assert len(harness.operations.operations) == 1


async def _append_tool_result(
    sink: TaskEventSink,
    call_id: str,
    *,
    code: str | None = None,
    retryable: bool = False,
    outcome: ExecutionOutcome | None = None,
) -> None:
    call = ToolCall(call_id, "write_tool", "write_tool", {"value": call_id})
    await sink.on_assistant_turn(
        AssistantTurn(
            ModelMessage(
                role=ModelRole.ASSISTANT,
                content="",
                tool_calls=(ModelToolCall(call_id, "write_tool", {"value": call_id}),),
            ),
            (call,),
        )
    )
    await sink.on_tool_prepared(
        PreparedCall(
            call=call,
            args_hash=compute_args_hash(call.arguments),
            args_preview={},
            source="PLATFORM",
            tool_name="write_tool",
            retry_safety=ToolRetrySafety.NON_RETRYABLE,
        )
    )
    await sink.on_tool_completed(
        ToolCompleted(
            tool_call_id=call_id,
            tool_name="write_tool",
            status="ERROR" if code else "SUCCEEDED",
            outcome=outcome or (
                tool_exception_outcome(code=code, message="rejected", retryable=retryable)
                if code
                else not_applicable_outcome()
            ),
            content="rejected" if code else "ok",
        )
    )
    await sink.flush()


async def _failure_state_from_events(harness: AsyncHarness, task: TaskExecution) -> Any:
    from muad_agent_worker.application.agentic.run import load_resume_state

    resume = await load_resume_state(
        harness.tenant.session_factory,
        load_frozen_execution(task),
        operations=None,
    )
    assert resume is not None
    return resume.checkpoint.failure_state


async def test_recovery_clears_failure_counter_after_a_normal_tool_result(harness: AsyncHarness) -> None:
    """已知正常的非业务结果打断同一工具的失败序列。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    sink = TaskEventSink(
        tenant.session_factory,
        identity=ExecutionIdentity.from_task(task),
        model=_event_model(), deadline_at=datetime.now(UTC),
    )
    await _append_tool_result(sink, "call-1", code="PLATFORM_TIMEOUT", retryable=True)
    await _append_tool_result(sink, "call-2")
    await _append_tool_result(sink, "call-3", code="PLATFORM_TIMEOUT", retryable=True)

    state = await _failure_state_from_events(harness, task)

    assert state is not None
    assert state["no_progress"] is False
    assert sum(state["identical_failures"].values()) == 1


@pytest.mark.parametrize("code", ["TOOL_NOT_EXECUTED", "TOOL_BUDGET_EXHAUSTED"])
async def test_unexecuted_results_preserve_the_original_failure(harness: AsyncHarness, code: str) -> None:
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    sink = TaskEventSink(
        tenant.session_factory, identity=ExecutionIdentity.from_task(task),
            model=_event_model(), deadline_at=datetime.now(UTC),
    )
    await _append_tool_result(sink, "failed", code="PLATFORM_AUTH_REJECTED")
    before = await _failure_state_from_events(harness, task)
    call = ToolCall("skipped", "write_tool", "write_tool", {})
    await sink.on_assistant_turn(AssistantTurn(
        ModelMessage(ModelRole.ASSISTANT, "", tool_calls=(ModelToolCall(call.call_id, call.name, {}),)),
        (call,),
    ))
    await sink.on_tool_completed(ToolCompleted(
        tool_call_id=call.call_id, tool_name=call.name, status="ERROR", content="not executed",
        outcome=tool_exception_outcome(code=code, message="not executed", retryable=False),
    ))
    await sink.flush()
    assert await _failure_state_from_events(harness, task) == before


async def test_recovery_restores_the_identical_failure_threshold(harness: AsyncHarness) -> None:
    """恢复后按已记录的工具失败收尾。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    sink = TaskEventSink(
        tenant.session_factory,
        identity=ExecutionIdentity.from_task(task),
        model=_event_model(), deadline_at=datetime.now(UTC),
    )
    await _append_tool_result(sink, "call-1", code="PLATFORM_TIMEOUT", retryable=True)
    await _append_tool_result(sink, "call-2", code="PLATFORM_TIMEOUT", retryable=True)

    state = await _failure_state_from_events(harness, task)
    assert state is not None and state["no_progress"] is True

    harness.factory.script = [text_reply("平台超时，本次任务没有完成。")]
    with pytest.raises(TaskExecutionError) as stopped:
        await harness.outcome(await fetch(tenant, task.id))

    assert stopped.value.code == "TASK_NO_PROGRESS"
    assert "PLATFORM_TIMEOUT" in str(stopped.value)
    assert harness.model_calls == 0


async def test_recovery_preserves_host_owned_tool_failure(harness: AsyncHarness) -> None:
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    sink = TaskEventSink(
        tenant.session_factory, identity=ExecutionIdentity.from_task(task),
            model=_event_model(), deadline_at=datetime.now(UTC),
    )
    await _append_tool_result(sink, "source", code="PLATFORM_AUTH_REJECTED")
    gate = tool_exception_outcome(code="TOOL_RETRY_UNSAFE", message="Retry blocked", retryable=False)
    gate = replace(gate, evidence=replace(gate.evidence, diagnostic={
        "gate_reason": "BLOCKED_ATTEMPT",
        "source_tool_call_id": "source",
        "action_owner": "NONE",
        "hint_known": True,
    }))
    await _append_tool_result(sink, "blocked", code="TOOL_RETRY_UNSAFE", outcome=gate)
    await _append_tool_result(sink, "trigger", code="TOOL_RETRY_UNSAFE", outcome=gate)

    state = await _failure_state_from_events(harness, task)
    assert state is not None
    assert state["no_progress_source_call_id"] == "source"
    assert state["last_failure"]["action_owner"] == "NONE"
    assert state["last_failure"]["hint_known"] is True

    with pytest.raises(TaskExecutionError) as stopped:
        await harness.outcome(await fetch(tenant, task.id))

    assert stopped.value.code == "AGENTIC_EXECUTION_FAILED"
    assert "TOOL_FAILURE" in str(stopped.value)
    assert harness.model_calls == 0


async def test_recovery_compares_the_prepared_hash_not_the_assistant_arguments(
    harness: AsyncHarness,
) -> None:
    """Hook 改写后的 B 是执行事实；恢复不得用 assistant 里的 A 重算指纹。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    prepared_arguments = {"input": {"q": "B"}, "argv": []}
    assistant_arguments = {"input": {"q": "A"}, "argv": []}
    await harness.operations.submit(
        tenant_id=tenant.tenant_id,
        actor_user_id=task.actor_user_id,
        execution_id=task.id,
        call_id="call-1",
        tool_name=STAGING_TOOL,
        arguments=prepared_arguments,
    )
    harness.operations.submits.clear()

    sink = TaskEventSink(
        tenant.session_factory,
        identity=ExecutionIdentity.from_task(task),
        model=_event_model(), deadline_at=datetime.now(UTC),
    )
    await sink.on_assistant_turn(
        AssistantTurn(
            ModelMessage(
                role=ModelRole.ASSISTANT,
                content="",
                tool_calls=(ModelToolCall("call-1", STAGING_TOOL, assistant_arguments),),
            ),
            (ToolCall("call-1", STAGING_TOOL, STAGING_TOOL, assistant_arguments),),
        )
    )
    await sink.on_tool_prepared(
        PreparedCall(
            call=ToolCall("call-1", STAGING_TOOL, STAGING_TOOL, prepared_arguments),
            args_hash=compute_args_hash(prepared_arguments),
            args_preview={},
            source="SKILL",
            tool_name=STAGING_TOOL,
            retry_safety=ToolRetrySafety.NON_RETRYABLE,
        )
    )
    children: list[tuple[str, Mapping[str, Any]]] = []

    async def ensure_child(
        call_id: str, operation_id: uuid.UUID, tool_name: str, arguments: Mapping[str, Any]
    ) -> uuid.UUID:
        children.append((call_id, dict(arguments)))
        return uuid.uuid4()

    resume = await load_resume_state(
        tenant.session_factory,
        load_frozen_execution(await fetch(tenant, task.id)),
        operations=harness.operations,
        ensure_child=ensure_child,
    )

    assert resume is not None
    assert children == [("call-1", prepared_arguments)]


async def test_checkpoint_failure_state_does_not_mask_newer_events(harness: AsyncHarness) -> None:
    """checkpoint 的空状态字典不是"最新事实"，后续不可重试失败必须覆盖它。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    store = TaskCheckpointStore(
        tenant.session_factory,
        ExecutionIdentity(task.tenant_id, task.id, WORKER_INSTANCE, task.lease_epoch),
    )
    await store.persist(
        RunnerCheckpoint(
            turns=1,
            tool_calls=1,
            failure_state={
                "last_failure": None,
                "identical_failures": {},
                "no_progress": False,
            },
        )
    )

    sink = TaskEventSink(
        tenant.session_factory,
        identity=ExecutionIdentity.from_task(task),
        model=_event_model(), deadline_at=datetime.now(UTC),
    )
    call = ToolCall("call-1", "write_tool", "write_tool", {"value": 1})
    await sink.on_assistant_turn(
        AssistantTurn(
            ModelMessage(
                role=ModelRole.ASSISTANT,
                content="",
                tool_calls=(ModelToolCall("call-1", "write_tool", {"value": 1}),),
            ),
            (call,),
        )
    )
    await sink.on_tool_prepared(
        PreparedCall(
            call=call,
            args_hash=compute_args_hash(call.arguments),
            args_preview={},
            source="PLATFORM",
            tool_name="write_tool",
            retry_safety=ToolRetrySafety.NON_RETRYABLE,
        )
    )
    await sink.on_tool_completed(
        ToolCompleted(
            tool_call_id="call-1",
            tool_name="write_tool",
            status="ERROR",
            outcome=tool_exception_outcome(
                code="PLATFORM_AUTH_REJECTED",
                message="rejected",
                retryable=False,
            ),
            content="rejected",
        )
    )
    await sink.flush()

    resume = await load_resume_state(
        tenant.session_factory, load_frozen_execution(await fetch(tenant, task.id)), operations=None
    )

    assert resume is not None
    assert resume.checkpoint.failure_state is not None
    assert resume.checkpoint.failure_state["no_progress"] is False
    assert resume.checkpoint.failure_state["unknown_write_targets"] == []
    assert resume.checkpoint.failure_state["blocked_attempts"] == [
        f"write_tool:{compute_args_hash(call.arguments)}"
    ]
    assert resume.checkpoint.failure_state["last_failure"]["code"] == "PLATFORM_AUTH_REJECTED"


async def test_resume_state_reports_pending_and_ready_per_call(harness: AsyncHarness) -> None:
    """恢复读模型：已终态的调用直接给出结果正文，未终态的进 `pending`（按 `call_id`）。"""
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    await harness.operations.submit(
        tenant_id=tenant.tenant_id,
        actor_user_id=task.actor_user_id,
        execution_id=task.id,
        call_id="call-1",
        tool_name=STAGING_TOOL,
        arguments={"input": {"q": "A"}, "argv": []},
    )
    await harness.operations.submit(
        tenant_id=tenant.tenant_id,
        actor_user_id=task.actor_user_id,
        execution_id=task.id,
        call_id="call-2",
        tool_name=STAGING_TOOL,
        arguments={"input": {"q": "B"}, "argv": []},
    )
    harness.operations.complete("call-1", "结果A")
    crashed = await seed_turn_boundary(tenant, task, arguments={"input": {"q": "A"}, "argv": []})
    checkpoint = RunnerCheckpoint(
        turns=1,
        tool_calls=2,
        pending_tool_calls=(
            OperationWatermark(
                operation_id=harness.operations.operations["call-2"].operation_id,
                call_id="call-2",
                status=OperationStatus.SUBMITTED,
            ),
        ),
    )
    store = TaskCheckpointStore(
        tenant.session_factory,
        ExecutionIdentity(crashed.tenant_id, crashed.id, WORKER_INSTANCE, crashed.lease_epoch),
    )
    await store.persist(checkpoint)
    refreshed = await fetch(tenant, task.id)

    resume = await load_resume_state(
        tenant.session_factory, load_frozen_execution(refreshed), operations=harness.operations
    )
    assert isinstance(resume, ResumeState)
    assert [item.call_id for item in resume.pending] == ["call-2"]
    tool_messages = {
        str(message.tool_call_id): message.content
        for message in resume.messages
        if message.role is ModelRole.TOOL
    }
    assert "结果A" in tool_messages["call-1"]


# ---------------------------------------------------------------------------
# 迟到结果与补扫边界
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("terminal", [False, True])
async def test_late_result_after_terminal_execution_is_recorded_never_resumed(
    harness: AsyncHarness, terminal: bool,
) -> None:
    tenant = harness.tenant
    task_id = uuid.uuid4()
    await harness.operations.submit(
        tenant_id=tenant.tenant_id,
        actor_user_id=ACTOR_ID,
        execution_id=task_id,
        call_id="call-1",
        tool_name=STAGING_TOOL,
        arguments={"input": {"q": "本周"}, "argv": []},
    )
    operation_id = harness.operations.operations["call-1"].operation_id
    payload = payload_from_watermarks([
        OperationWatermark(operation_id=operation_id, call_id="call-1", status=OperationStatus.SUBMITTED),
    ])
    waiting = await insert_task(
        tenant, agentic_snapshot(), id=task_id, status=TaskStatus.WAITING_EXTERNAL,
        wait_kind=WaitKind.ASYNC_OPERATION.value, wait_payload_json=payload,
    )
    # 候选读到之后、行锁之前执行被取消：补扫看到的是"已终态 + 结果已就绪"。
    stale_candidate = await fetch(tenant, waiting.id)
    async with tenant.session_factory() as session, session.begin():
        row = await session.get(TaskExecution, waiting.id)
        assert row is not None
        if terminal:
            row.status = str(TaskStatus.CANCELLED)
        row.cancel_requested = True
    harness.operations.complete("call-1", "迟到结果", late=terminal)

    assert await sweeper(harness)._sweep_one(stale_candidate, datetime.now(UTC)) == (False, False)
    stored = await fetch(tenant, waiting.id)
    assert stored.status == ("CANCELLED" if terminal else "WAITING_EXTERNAL")
    assert stored.wait_payload_json == payload, "迟到结果不改等待水位"
    if not terminal:
        return
    assert await TaskClaimer(tenant.session_factory, tenant.settings).claim_one(WORKER_INSTANCE) is None
    assert await sweeper(harness)._sweep_one(stale_candidate, datetime.now(UTC)) == (False, False)
    async with tenant.session_factory() as session:
        late_events = list(
            await session.scalars(
                select(TaskEvent).where(
                    TaskEvent.entity_type == "ASYNC",
                    TaskEvent.entity_id == operation_id,
                    TaskEvent.event_type == "RESULT_RECEIVED",
                )
            )
        )
    assert len(late_events) == 1 and late_events[0].payload_json["late"] is True


async def test_concurrent_sweeps_advance_a_shared_row_exactly_once(
    harness: AsyncHarness,
) -> None:
    """两个补扫器同时扫同一行（真实并发会话）：行锁让水位只推进一次。"""
    tenant = harness.tenant
    task_id = uuid.uuid4()
    calls = []
    for call_id in ("call-1", "call-2"):
        await harness.operations.submit(
            tenant_id=tenant.tenant_id,
            actor_user_id=ACTOR_ID,
            execution_id=task_id,
            call_id=call_id,
            tool_name=STAGING_TOOL,
            arguments={"input": {"q": call_id}, "argv": []},
        )
        harness.operations.complete(call_id, f"{call_id}-结果")
        calls.append(
            OperationWatermark(
                operation_id=harness.operations.operations[call_id].operation_id,
                call_id=call_id,
                status=OperationStatus.SUBMITTED,
            )
        )
    task = await insert_task(
        tenant,
        agentic_snapshot(),
        id=task_id,
        status=TaskStatus.WAITING_EXTERNAL,
        wait_kind=WaitKind.ASYNC_OPERATION.value,
        wait_payload_json=payload_from_watermarks(calls),
        lease_owner=None,
        lease_until=None,
    )
    first, second = sweeper(harness), sweeper(harness)
    counts = await asyncio.gather(first.sweep(), second.sweep())
    assert sum(counts) == 1, counts
    advanced = await operations_of(await fetch(tenant, task.id))
    assert all(entry["status"] == OperationStatus.COMPLETED.value for entry in advanced.values())


async def test_sweep_is_bounded_and_rotates_across_tenants(harness: AsyncHarness) -> None:
    """每拍有界、处理过的行排到队尾：任何租户的积压都不会把别的租户饿死。"""
    tenant = harness.tenant
    base = datetime.now(UTC) - timedelta(minutes=10)
    created: list[TaskExecution] = []
    for index, owner_tenant in enumerate((tenant.tenant_id, tenant.tenant_id, "test-other-tenant")):
        operation = OperationWatermark(
            operation_id=uuid.uuid4(),
            call_id=f"call-{index}",
            status=OperationStatus.SUBMITTED,
        )
        task = await insert_task(
            tenant,
            agentic_snapshot(),
            status=TaskStatus.WAITING_EXTERNAL,
            tenant_id=owner_tenant,
            wait_kind=WaitKind.ASYNC_OPERATION.value,
            wait_payload_json=payload_from_watermarks([operation]),
            lease_owner=None,
            lease_until=None,
            update_time=base + timedelta(seconds=index),
        )
        created.append(task)
    pump = sweeper(harness, batch_size=2)
    ids = [task.id for task in created]
    harness.operations.unavailable = True
    with capture_statements() as sql:
        assert await pump.sweep() == 0
        harness.operations.unavailable = False
        assert await pump.sweep() == 0
        assert await pump.sweep() == 0
        assert await sweeper(harness, batch_size=2).sweep() == 0
    assert [key for key, _ in harness.operations.pages] == ids + ids[:2] * 2
    assert len(sql) == 4
    assert all("FOR UPDATE" not in statement and "UPDATE task." not in statement for statement in sql)
    for index, key in enumerate(ids):
        assert (await fetch(tenant, key)).update_time == base + timedelta(seconds=index)


@pytest.mark.parametrize("stage", ["first", "ready", "waiting", "late"])
async def test_cancellation_ends_only_the_declared_wait_without_replay(
    harness: AsyncHarness, stage: str,
) -> None:
    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.QUEUED, attempt=0)
    if stage == "first":
        harness.operations.cancelled.add("call-1")
    elif stage == "ready":
        harness.operations.cancel_before_read.add("call-1")
    harness.factory.script = [tool_call_reply(staging_call("call-1")), text_reply("已确认")]
    worker = worker_loop(harness)
    assert await worker.run_once() == task.id
    if stage in ("waiting", "late"):
        assert (await fetch(tenant, task.id)).status == "WAITING_EXTERNAL"
        harness.operations.cancelled.add("call-1")
        if stage == "late":
            harness.operations.complete("call-1", "不应被消费", late=True)
        assert sum(await asyncio.gather(sweeper(harness).sweep(), sweeper(harness).sweep())) == 1
        stored = (await operations_of(await fetch(tenant, task.id)))["call-1"]
        assert stored["status"] == "CANCELLED"
        assert stored["receipt_seq"] == 0 and stored["consumed_event_id"] is None
        assert harness.model_calls == 1
        assert await worker.run_once() == task.id
    finished = await fetch(tenant, task.id)
    assert finished.status == "COMPLETED"
    assert finished.resume_count == int(stage in ("waiting", "late"))
    assert len(harness.operations.submits) == 1 and not harness.operations.recoveries
    assert harness.model_calls == 2
    message = harness.last_tool_messages()["call-1"]
    assert "TASK_CANCELLED" in message and "不应被消费" not in message


async def _history(reader: MemoryOperations, task: TaskExecution) -> None:
    for index in range(PAGE_SIZE):
        key = f"past-{index}"
        await reader.submit(
            tenant_id=task.tenant_id, actor_user_id=task.actor_user_id, execution_id=task.id,
            call_id=key, tool_name=STAGING_TOOL, arguments={"input": {}, "argv": []},
        )
        reader.complete(key)


@pytest.mark.parametrize("early", [True, False])
async def test_pending_operation_after_a_page_of_history(harness: AsyncHarness, early: bool) -> None:
    task = await insert_task(harness.tenant, agentic_snapshot(), status=TaskStatus.QUEUED, attempt=0)
    ops = harness.operations
    await _history(ops, task)
    harness.factory.script = [tool_call_reply(staging_call("last")), text_reply("已确认")]
    worker = worker_loop(harness)
    if early:
        ops.complete_before_read.append("last")
    assert await worker.run_once() == task.id
    assert ops.pages[:2] == [(task.id, 1), (task.id, 2)]
    if not early:
        waiting = await fetch(harness.tenant, task.id)
        assert list(await operations_of(waiting)) == ["last"]
        pump = sweeper(harness)
        with capture_statements() as sql, patch(
            "muad_agent_worker.worker.async_sweep.mark_loop_progress"
        ) as progress:
            assert await pump.sweep() == 0
        assert len(sql) == 1 and "FOR UPDATE" not in sql[0]
        assert progress.call_count == 3
        ops.complete("last")
        assert await pump.sweep() == 1
        saved = (await operations_of(await fetch(harness.tenant, task.id)))["last"]
        receipt = ops.operations["last"].result
        assert receipt and saved["consumed_event_id"] == str(receipt.event_id)
        assert saved["receipt_seq"] == PAGE_SIZE + 1
        assert await worker.run_once() == task.id
    finished = await fetch(harness.tenant, task.id)
    assert finished.status == "COMPLETED" and finished.resume_count == int(not early)
    assert ops.pages[-2:] == [(task.id, 1), (task.id, 2)]
    assert list(harness.last_tool_messages()) == ["last"]
    assert "last-结果" in harness.last_tool_messages()["last"]
    assert not ops.recoveries


@pytest.mark.parametrize("drift", ["page", "size", "total", "short", "call", "operation", "owner", "lost"])
async def test_page_drift_cannot_trigger_child_creation(harness: AsyncHarness, drift: str) -> None:
    task = await insert_task(harness.tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    ops = harness.operations
    await _history(ops, task)
    last = await ops.submit(
        tenant_id=task.tenant_id, actor_user_id=task.actor_user_id, execution_id=task.id,
        call_id="last", tool_name=STAGING_TOOL, arguments={"input": {}, "argv": []},
    )
    first = await ops.list_operations(
        tenant_id=task.tenant_id, actor_user_id=task.actor_user_id, execution_id=task.id,
    )
    baseline = first.items[0]
    other = TaskToolOperationOwner(task_execution_id=uuid.uuid4())
    faults = {
        "page": {"page": 1}, "size": {"page_size": 1}, "total": {"total": PAGE_SIZE + 2},
        "short": {"items": []},
        "call": {"items": [last.model_copy(update={"source_tool_call_id": baseline.source_tool_call_id})]},
        "operation": {"items": [last.model_copy(update={"operation_id": baseline.operation_id})]},
        "owner": {"items": [last.model_copy(update={"owner": other})]},
    }
    page = first.model_copy(update={"page": 2, "items": [last], **faults.get(drift, {})})
    pages = AsyncMock(side_effect=[first, first, TaskOperationError("lost") if drift == "lost" else page])
    with patch.object(ops, "list_operations", pages):
        prefix = await read_operations(
            ops, tenant_id=task.tenant_id, actor_user_id=task.actor_user_id,
            execution_id=task.id, waiting=[watermark_of(baseline)],
        )
        assert list(prefix) == [baseline.source_tool_call_id] and pages.await_count == 1
        task = await seed_turn_boundary(harness.tenant, task, arguments={"input": {}, "argv": []})
        with pytest.raises(AgenticError, match="operation read failed"):
            await load_resume_state(
                harness.tenant.session_factory, load_frozen_execution(task), operations=ops,
            )
    assert pages.await_count == 3 and not ops.recoveries and len(ops.submits) == PAGE_SIZE + 1


async def test_list_page_has_a_total_deadline() -> None:
    async def stalled(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        pytest.fail("page deadline not enforced")

    async with httpx.AsyncClient(transport=httpx.MockTransport(stalled)) as http:
        client = TaskOperationClient("http://runtime", http, timeout_sec=0.02)
        with pytest.raises(TaskOperationError, match="TimeoutError"):
            await client.list_operations(tenant_id="test", actor_user_id=ACTOR_ID, execution_id=uuid.uuid4())


async def test_sweep_only_visits_new_arrivals_after_wrap(harness: AsyncHarness) -> None:
    async def create() -> uuid.UUID:
        mark = OperationWatermark(
            operation_id=uuid.uuid4(), call_id="a", status=OperationStatus.SUBMITTED,
        )
        task = await insert_task(
            harness.tenant, agentic_snapshot(), status=TaskStatus.WAITING_EXTERNAL,
            wait_kind=WaitKind.ASYNC_OPERATION.value, wait_payload_json=payload_from_watermarks([mark]),
            lease_owner=None, lease_until=None,
        )
        return task.id

    pump = sweeper(harness, batch_size=2)
    before = [await create() for _ in range(3)]
    await pump.sweep()
    after = await create()
    await pump.sweep()
    assert [key for key, _ in harness.operations.pages] == before
    await pump.sweep()
    await pump.sweep()
    assert [key for key, _ in harness.operations.pages] == before * 2 + [after]
    await pump.sweep()
    assert [key for key, _ in harness.operations.pages[-2:]] == before[:2]


async def test_consumed_first_page_never_reenters_pending_on_recovery(harness: AsyncHarness) -> None:
    tenant, ops = harness.tenant, harness.operations
    task = await insert_task(tenant, agentic_snapshot())
    await _history(ops, task)
    sink = TaskEventSink(
        tenant.session_factory, identity=ExecutionIdentity.from_task(task),
            model=_event_model(), deadline_at=datetime.now(UTC),
    )
    args = {"input": {}, "argv": []}
    calls = tuple(ToolCall(key, STAGING_TOOL, STAGING_TOOL, args) for key in ops.operations)
    message = ModelMessage(
        role=ModelRole.ASSISTANT, content="",
        tool_calls=tuple(ModelToolCall(call.call_id, STAGING_TOOL, args) for call in calls),
    )
    await sink.on_assistant_turn(AssistantTurn(message, calls))
    for call in calls:
        await sink.on_tool_completed(ToolCompleted(
            tool_call_id=call.call_id, tool_name=STAGING_TOOL, status="SUCCEEDED",
            outcome=not_applicable_outcome(), content=f"{call.call_id}-结果",
        ))
    await sink.flush()
    await ops.submit(
        tenant_id=task.tenant_id, actor_user_id=task.actor_user_id, execution_id=task.id,
        call_id="last", tool_name=STAGING_TOOL, arguments=args,
    )
    refreshed = await seed_turn_boundary(tenant, task, call_id="last", arguments=args, receipt=RECEIPT)
    state = await load_resume_state(tenant.session_factory, load_frozen_execution(refreshed), operations=ops)
    assert state is not None and [mark.call_id for mark in state.pending] == ["last"]
    assert ops.pages == [(task.id, 1), (task.id, 2)] and not ops.recoveries
    messages = [msg for msg in state.messages if msg.role is ModelRole.TOOL]
    assert len(messages) == PAGE_SIZE + 1
    assert all(f"past-{index}-结果" in msg.content for index, msg in enumerate(messages[:-1]))


@pytest.mark.parametrize("state", ["ACTIVE", "UNVERIFIED", "UNKNOWN", "NOT_SENT", "SUCCEEDED"])
async def test_model_takeover_without_checkpoint_checks_before_tools(
    harness: AsyncHarness, state: str,
) -> None:
    from muad_agent_core.model.attempts import ModelAttempt
    from muad_agent_core.model.errors import ModelOutcomeUnknown
    from muad_contracts import ModelAttemptFact

    tenant = harness.tenant
    task = await insert_task(tenant, agentic_snapshot(), status=TaskStatus.RUNNING)
    frozen = load_frozen_execution(task)
    sink = TaskEventSink(
        tenant.session_factory, identity=ExecutionIdentity.from_task(task),
        model=ModelTarget.from_snapshot(frozen.snapshot.model), deadline_at=frozen.deadline_at,
    )
    item = ModelAttempt()
    await sink.on_model_started(item)
    capacity, operations = AsyncMock(), AsyncMock()
    fact = {"state": state} if state not in ("NOT_SENT", "SUCCEEDED") else {
        "state": "SETTLED", "outcome": state,
    }
    capacity.verify.return_value = {item.call_attempt_id: ModelAttemptFact.model_validate(fact)}
    read = load_resume_state(tenant.session_factory, frozen, operations=operations, capacity=capacity)
    if state == "NOT_SENT":
        resume = await read
        assert resume and resume.checkpoint.model_retry
        assert resume.checkpoint.model_retry.logical_call_id == item.logical_call_id
        assert resume.checkpoint.model_retry.spent == 1
    else:
        with pytest.raises(ModelOutcomeUnknown):
            await read
    operations.list_operations.assert_not_awaited()
    capacity.verify.assert_awaited_once()
    check = capacity.verify.await_args.kwargs["request"]
    assert check.owner.task_execution_id == task.id
    assert check.attempts[0].deadline_at == frozen.deadline_at
    assert check.attempts[0].call_attempt_id == item.call_attempt_id
