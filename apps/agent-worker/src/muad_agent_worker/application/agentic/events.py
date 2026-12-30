"""Agentic 回合的审计事件（`task.task_event`）。

三条口径：

- **一条事实一行**：每次模型调用一条 `MODEL_CALL`，每个 assistant 回合一条 `ASSISTANT_TURN`，
  每次工具调用一条 `TOOL_CALL`（开始与结束各一条，`state` 区分）；payload 使用共享 v2 契约。
- **`tool_call_id` 稳定**：它是模型回合里的调用 id，工具重试/恢复后仍是同一个 id；事件与
  checkpoint 的待定水位按同一个键对齐。
- **写失败即失败**：恢复要按这些事件重建历史，静默丢一条等于把"当时发生了什么"抹掉。写库
  异常照常上抛，由 WorkerLoop 的失败/重试路径收口。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from muad_agent_core.agent import RunnerPersistenceError
from muad_agent_core.model.attempts import ModelAttempt
from muad_agent_core.model.errors import ModelOutcomeUnknown
from muad_agent_core.tools import AssistantTurn, PreparedCall, ToolCompleted
from muad_agent_core.tools.outcome import tool_event_outcome
from muad_contracts import (
    PreparedCallEvent,
    ToolCompletedEvent,
    ToolEventArtifact,
    ToolEventFollowUp,
)
from muad_contracts.tool_events import confirmed_event_group
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..execution_lease import AgenticLeaseLost, ExecutionIdentity
from ..task_events import (
    EntityType,
    TaskEventBatcher,
    TaskEventLeaseLost,
    TaskEventSeed,
    TaskEventType,
)
from .model import ModelTarget


class TaskEventSink:
    """把 Kernel 的回合回调缓冲为边界组，经 `TaskEventBatcher.submit_group` 单事务落库。"""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        *,
        identity: ExecutionIdentity,
        model: ModelTarget,
        deadline_at: datetime,
        summary: ModelTarget | None = None,
        batcher: TaskEventBatcher | None = None,
    ) -> None:
        self._model = model
        self._summary = summary
        self._deadline = deadline_at
        self._identity = identity
        self._batcher = batcher or TaskEventBatcher(factory)
        self._pending: list[TaskEventSeed] = []
        self._lock = asyncio.Lock()
        self._closed_by: type[RunnerPersistenceError | AgenticLeaseLost] | None = None

    async def flush(self) -> None:
        async with self._lock:
            await self._flush_locked()

    async def flush_checkpoint(self, identity: ExecutionIdentity, state: Mapping[str, object]) -> None:
        if identity != self._identity:
            raise ValueError("checkpoint belongs to another execution or lease")
        async with self._lock:
            await self._flush_locked(state)

    def _check_open(self) -> None:
        if self._closed_by:
            raise self._closed_by("task event submission closed")

    async def _flush_locked(self, checkpoint: Mapping[str, object] | None = None) -> None:
        self._check_open()
        if not self._pending and checkpoint is None:
            return
        try:
            seqs = await self._batcher.submit_group(
                self._identity, tuple(self._pending), checkpoint=checkpoint,
            )
            if self._pending and not confirmed_event_group(seqs, len(self._pending)):
                raise ValueError("incomplete task event acknowledgement")
        except asyncio.CancelledError:
            self._closed_by = RunnerPersistenceError
            raise
        except (AgenticLeaseLost, TaskEventLeaseLost) as exc:
            self._closed_by = AgenticLeaseLost
            if isinstance(exc, AgenticLeaseLost):
                raise
            raise AgenticLeaseLost("task event lease lost") from exc
        except Exception as exc:
            # A rejected summary start must not be replayed with the main request.
            if checkpoint is None and all(
                seed.event_type is TaskEventType.MODEL_CALL and seed.payload.get("purpose") == "SUMMARY"
                for seed in self._pending
            ):
                self._pending.clear()
            else:
                self._closed_by = RunnerPersistenceError
            raise RunnerPersistenceError("task event submission unconfirmed") from exc
        self._pending.clear()

    async def on_model_started(self, attempt: ModelAttempt) -> None:
        target = self._summary if attempt.purpose == "SUMMARY" else self._model
        if target is None:
            raise ModelOutcomeUnknown()
        await self._append(
            TaskEventType.MODEL_CALL,
            {"state": "STARTED", "model_id": target.model_name,
             **attempt.started(target.model_id, self._deadline)},
            flush=True,
        )

    async def on_model_completed(self, attempt: ModelAttempt) -> None:
        target = self._summary if attempt.purpose == "SUMMARY" else self._model
        if target is None:
            raise ModelOutcomeUnknown()
        await self._append(
            TaskEventType.MODEL_CALL,
            {"state": "COMPLETED", "model_id": target.model_name, **attempt.completed()},
            flush=False,
        )

    async def on_assistant_turn(self, turn: AssistantTurn) -> None:
        """原样记下 assistant 回合：恢复要按它重建"带 tool_calls 的那一轮"。"""
        await self._append(TaskEventType.ASSISTANT_TURN, turn.as_event().model_dump(mode="json"), flush=False)

    async def on_tool_prepared(self, prepared: PreparedCall) -> None:
        await self._append(
            TaskEventType.TOOL_CALL,
            PreparedCallEvent(
                tool_call_id=prepared.call.call_id,
                name=prepared.call.name,
                model_name=prepared.call.model_name or prepared.call.name,
                args_hash=prepared.args_hash,
                args_preview=dict(prepared.args_preview),
                source=prepared.source,
                skill_id=str(prepared.skill_id) if prepared.skill_id is not None else None,
                skill_key=prepared.skill_key,
                tool_name=prepared.tool_name,
                execution_mode=prepared.execution_mode,
                retry_safety=str(prepared.retry_safety),
                effect=prepared.effect,
                write_targets=tuple(sorted(prepared.write_targets)),
                write_operation_key=prepared.write_operation_key,
            ).model_dump(mode="json"),
            flush=True,
        )

    async def on_tool_completed(self, completed: ToolCompleted) -> None:
        await self._append(
            TaskEventType.TOOL_CALL,
            ToolCompletedEvent(
                tool_call_id=completed.tool_call_id,
                tool_name=completed.tool_name,
                status=completed.status,
                handler_entered=completed.handler_entered,
                attempt=completed.attempt,
                outcome=tool_event_outcome(completed.outcome),
                content=completed.content,
                artifacts=[
                    ToolEventArtifact(
                        artifact_id=item.artifact_id,
                        role=str(item.role),
                        media_type=item.media_type,
                        filename=item.filename,
                        checksum=item.checksum,
                        size=item.size,
                    )
                    for item in completed.artifacts
                ],
                follow_ups=[
                    ToolEventFollowUp(
                        kind=item.kind,
                        artifact_id=item.artifact_id,
                        media_type=item.media_type,
                        text=item.text,
                    )
                    for item in completed.follow_ups
                ],
            ).model_dump(mode="json"),
            flush=False,
        )

    async def _append(
        self, event_type: TaskEventType, payload: dict[str, Any], *, flush: bool
    ) -> None:
        async with self._lock:
            self._check_open()
            self._pending.append(
                TaskEventSeed(
                    tenant_id=self._identity.tenant_id,
                    entity_type=EntityType.EXECUTION,
                    entity_id=self._identity.execution_id,
                    event_type=event_type,
                    payload=payload,
                    occurred_at=datetime.now(UTC),
                )
            )
            if flush:
                await self._flush_locked()


__all__ = ["TaskEventSink"]
