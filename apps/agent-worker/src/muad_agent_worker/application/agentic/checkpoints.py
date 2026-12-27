"""Kernel 的回合 checkpoint 与等待判定（`ExecutionEventPort` 的 Worker 实现）。

四条口径：

- **落库形状由 Kernel 给出**：`RunnerCheckpoint.as_state()` 是唯一序列化，本模块只负责把它写进
  `task.task_execution_checkpoint`；恢复/等待按 `(execution_id, checkpoint_no DESC)` 读最新行；
- **受租约栅栏保护**：只有仍持有该 `lease_epoch` 且租约未过期的执行方可以写 checkpoint；
  失约即 `AgenticLeaseLost`（`RunnerCancelled` 的子类），Kernel 据此停止本地执行；
- **停止本地执行 ≠ 写终态**：终态由 WorkerLoop 的 CAS 收口；本模块从不写 Execution 状态；
- 等待状态（`WAITING_EXTERNAL` / `WAITING_HUMAN`）**不在执行期写**——那时的写入必然与心跳续租
  抢同一行。Kernel 把挂起边界的 checkpoint 交给执行器，由 WorkerLoop 在停下心跳之后一次事务写入。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from muad_agent_core.agent.continuation import ExecutionEventBatch, RunnerCheckpoint, WaitDecision
from muad_contracts import OperationWatermark
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..execution_lease import ExecutionIdentity
from ..task_events import persist_checkpoint
from .events import TaskEventSink

CHECKPOINT_SCHEMA_VERSION = 1


def checkpoint_state(progress: RunnerCheckpoint) -> dict[str, Any]:
    """checkpoint 的持久形态：Kernel 的 `as_state()` 加上版本号。"""
    return {"schema_version": CHECKPOINT_SCHEMA_VERSION, **progress.as_state()}


def checkpoint_from_state(state: Mapping[str, Any] | None) -> RunnerCheckpoint:
    """从落库形态恢复 checkpoint：缺失/坏形状按空 checkpoint（恢复重新开始，不臆造进度）。"""
    if not isinstance(state, Mapping):
        return RunnerCheckpoint()
    pending = tuple(
        OperationWatermark.model_validate(entry)
        for entry in state.get("pending_tool_calls") or ()
        if isinstance(entry, Mapping)
    )
    failure_state = state.get("failure_state")
    return RunnerCheckpoint(
        call_attempt_id=UUID(str(state["call_attempt_id"])) if state.get("call_attempt_id") else None,
        turns=_count(state.get("turns")),
        tool_calls=_count(state.get("tool_calls")),
        input_tokens=_optional_count(state.get("input_tokens")),
        output_tokens=_optional_count(state.get("output_tokens")),
        consumed_event_seq=_count(state.get("consumed_event_seq")),
        pending_tool_calls=pending,
        failure_state=dict(failure_state) if isinstance(failure_state, Mapping) else None,
    )


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _optional_count(value: Any) -> int | None:
    return None if value is None else _count(value)


class TaskCheckpointStore:
    """`ExecutionEventPort` 的 Worker 实现（回合 checkpoint + 结果注入 + 等待判定）。"""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        identity: ExecutionIdentity,
        *,
        events: TaskEventSink | None = None,
    ) -> None:
        self._factory = factory
        self._identity = identity
        self._events = events

    async def drain_ready(self, cursor: int, limit: int) -> ExecutionEventBatch:
        """Worker 没有独立入站事件流：异步结果在**恢复时**替换进对应 `call_id` 的 tool 消息。

        这一点与 Runtime 不同（它的 canonical_event 会在轮次之间追加消息）：Task 的结果属于
        Task-owned 操作收件箱，恢复由 `load_resume_state` 一次性注入，Kernel 这里没有新消息。
        """
        return ExecutionEventBatch((), cursor)

    async def checkpoint(self, checkpoint: RunnerCheckpoint) -> None:
        await self.persist(checkpoint)

    async def try_wait(self, checkpoint: RunnerCheckpoint, *, assistant_text: str) -> WaitDecision:
        """Worker 不在这个入口进入等待：`WAITING_TOOL` 由工具级挂起（ASYNC 提交）表达。

        工具级挂起在完整回合收口时就已经收口了整个执行（lease 由 WorkerLoop 释放），
        所以走到这里的只有"没有待定操作"的收口：落 checkpoint 后结束。
        """
        await self.persist(checkpoint)
        return WaitDecision.FINISH

    async def persist(self, checkpoint: RunnerCheckpoint) -> None:
        """普通回合与待写完成组一起提交。无事件端口的独立写入保留原租约栅栏。"""
        state = checkpoint_state(checkpoint)
        if self._events is not None:
            await self._events.flush_checkpoint(self._identity, state)
            return
        await persist_checkpoint(self._factory, self._identity, state)


__all__ = [
    "TaskCheckpointStore",
    "checkpoint_from_state",
    "checkpoint_state",
]
