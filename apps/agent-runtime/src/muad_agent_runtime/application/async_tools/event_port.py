"""Durable runtime input consumed only at complete model/tool round boundaries."""

import time

from muad_agent_core.agent.continuation import ExecutionEventBatch, RunnerCheckpoint, WaitDecision
from muad_agent_core.model import ModelMessage, ModelRole

from ...infrastructure.db import SessionFactory
from ...metrics import RUN_CHECKPOINT_SECONDS, record_latency
from ..attachments.tool_results import ArtifactResultWriter
from .continuation_service import ExecutionIdentity, checkpoint_execution, try_wait
from .materialization import drain_results, external_data


class DurableRuntimeEventPort:
    def __init__(
        self,
        factory: SessionFactory,
        identity: ExecutionIdentity,
        *,
        writer: ArtifactResultWriter | None = None,
    ) -> None:
        self._factory, self._identity, self._writer = factory, identity, writer

    async def drain_ready(self, cursor: int, limit: int) -> ExecutionEventBatch:
        selected, has_more = await drain_results(
            self._factory, self._identity, cursor, writer=self._writer, limit=limit
        )
        messages = tuple(
            ModelMessage(ModelRole.USER, external_data(row.event_type, row.payload_json or {}))
            for row in selected
        )
        return ExecutionEventBatch(messages, selected[-1].seq if selected else cursor, has_more)

    async def checkpoint(self, checkpoint: RunnerCheckpoint) -> None:
        started = time.monotonic()
        try:
            await checkpoint_execution(self._factory, self._identity, checkpoint)
        finally:
            record_latency(RUN_CHECKPOINT_SECONDS, time.monotonic() - started)

    async def try_wait(self, checkpoint: RunnerCheckpoint, *, assistant_text: str) -> WaitDecision:
        started = time.monotonic()
        try:
            return await try_wait(self._factory, self._identity, checkpoint, assistant_text=assistant_text)
        finally:
            record_latency(RUN_CHECKPOINT_SECONDS, time.monotonic() - started)
