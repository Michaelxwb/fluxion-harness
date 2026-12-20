"""TASK-016: Worker wake hints broadcast to all loops and replace idle sleep with bounded wait.

真实边界：隔离 Redis Pub/Sub（6.2.x）上的多 waiter 广播；真实 PostgreSQL 上的工作循环
空闲等待由注入的 wake hint 驱动，同时保留轮询超时兜底。
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import httpx
import pytest
from muad_agent_worker.delivery.message_outbox import TaskMessageOutboxLoop
from muad_agent_worker.delivery.service import DeliveryLoop
from muad_agent_worker.infrastructure.wakeup_hint import (
    RedisWakeupListener,
    create_wakeup_listener,
    create_wakeup_notifier,
)
from muad_agent_worker.results.dispatcher import ResultDispatcher
from muad_agent_worker.worker.service import WorkerLoop
from muad_common import SharedSettings

from agent_worker.conftest import TenantContext

pytestmark = pytest.mark.integration


class _RecordingWakeup:
    def __init__(self) -> None:
        self.timeouts: list[float] = []
        self.called = asyncio.Event()

    async def wait(self, timeout: float) -> None:
        self.timeouts.append(timeout)
        self.called.set()
        await asyncio.sleep(0.01)

    async def aclose(self) -> None:
        return None


async def _stop(task: asyncio.Task[Any]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_redis_wakeup_listener_broadcasts_to_every_waiter() -> None:
    listener = await create_wakeup_listener(os.environ["REDIS_URL"])
    notifier = await create_wakeup_notifier(os.environ["REDIS_URL"])
    if not isinstance(listener, RedisWakeupListener):
        await listener.aclose()
        await notifier.aclose()
        pytest.fail("REDIS_URL unavailable: real Redis is required for wakeup hint test")
    try:
        await asyncio.sleep(0.25)
        started = time.monotonic()
        first = asyncio.create_task(listener.wait(10))
        second = asyncio.create_task(listener.wait(10))
        await asyncio.sleep(0.1)
        await notifier.notify()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=3)
        assert time.monotonic() - started < 3

        local_started = time.monotonic()
        local_waiter = asyncio.create_task(listener.wait(10))
        await asyncio.sleep(0.05)
        listener.notify()
        await asyncio.wait_for(local_waiter, timeout=2)
        assert time.monotonic() - local_started < 2
    finally:
        await listener.aclose()
        await notifier.aclose()


async def test_worker_claim_and_delivery_loops_wait_on_wake_hint(
    tenant: TenantContext,
) -> None:
    settings = SharedSettings(worker_poll_interval_sec=7, delivery_poll_interval_sec=7)
    hint = _RecordingWakeup()
    worker = WorkerLoop(
        tenant.session_factory,
        settings,
        wakeup=hint,
        instance_id="wake-worker",
    )
    task = asyncio.create_task(worker.run_forever())
    try:
        await asyncio.wait_for(hint.called.wait(), timeout=5)
        assert hint.timeouts and hint.timeouts[-1] == 7
    finally:
        await _stop(task)

    delivery_hint = _RecordingWakeup()
    delivery = DeliveryLoop(
        tenant.session_factory,
        settings,
        wakeup=delivery_hint,
    )
    task = asyncio.create_task(delivery.run_forever())
    try:
        await asyncio.wait_for(delivery_hint.called.wait(), timeout=5)
        assert delivery_hint.timeouts and delivery_hint.timeouts[-1] == 7
    finally:
        await _stop(task)


async def test_message_outbox_and_result_dispatcher_wait_on_wake_hint(
    tenant: TenantContext,
) -> None:
    settings = SharedSettings(delivery_poll_interval_sec=6, async_tool_dispatch_poll_sec=6)
    outbox_hint = _RecordingWakeup()
    outbox = TaskMessageOutboxLoop(
        tenant.session_factory,
        object(),
        settings,
        wakeup=outbox_hint,
    )
    task = asyncio.create_task(outbox.run_forever())
    try:
        await asyncio.wait_for(outbox_hint.called.wait(), timeout=5)
        assert outbox_hint.timeouts and outbox_hint.timeouts[-1] == 6
    finally:
        await _stop(task)

    result_hint = _RecordingWakeup()
    client = httpx.AsyncClient()
    try:
        dispatcher = ResultDispatcher(
            tenant.session_factory,
            client,
            "http://127.0.0.1:9",
            wakeup=result_hint,
        )
        task = asyncio.create_task(dispatcher.run_forever())
        try:
            await asyncio.wait_for(result_hint.called.wait(), timeout=5)
            assert result_hint.timeouts
        finally:
            await _stop(task)
    finally:
        await client.aclose()
