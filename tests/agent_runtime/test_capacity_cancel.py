"""Cancellation while waiting for model capacity must stop the wait promptly."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from muad_agent_core.agent import RunnerCancelled
from muad_agent_runtime.application.context_settings import PoolExecutionPolicy
from muad_agent_runtime.application.executor import PooledModelProvider, _Emitted

pytestmark = pytest.mark.unit


async def test_cancelled_provider_stops_before_capacity_retry() -> None:
    event = asyncio.Event()
    event.set()
    allocator = AsyncMock()
    provider = PooledModelProvider(
        scope=Mock(deadline_at=datetime.now(UTC) + timedelta(minutes=1),
                   policy=PoolExecutionPolicy(60, 1.0, 8, 1, 30, 1)),
        allocator=allocator, capacity=AsyncMock(), credentials=AsyncMock(),
        provider_factory=Mock(), model="test", cancel_event=event,
    )
    with pytest.raises(RunnerCancelled):
        await provider._allocate((), 0, uuid.uuid4())
    allocator.allocate.assert_not_awaited()


async def test_cancelled_pool_call_stops_its_inflight_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = object.__new__(PooledModelProvider)
    started, closed = asyncio.Event(), asyncio.Event()

    async def blocked_call(*args: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(provider, "_call", blocked_call)
    task = asyncio.create_task(provider._call_until_lost(  # noqa: SLF001
        None, None, None, _Emitted(), asyncio.Event()
    ))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set(), "cancel must wait for the physical provider call to stop"
