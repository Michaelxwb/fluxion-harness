"""Outbound runner Bot snapshot races: set_bots during cursor loading must not kill the loop."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from muad_contracts.im import outbound_stream_key_for
from muad_im_connector.outbound import OutboundRunner

pytestmark = pytest.mark.unit

TENANT = "tenant-snapshot"
BOT = "bot-snapshot"


class _BlockingRedis:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.get_keys: list[str] = []
        self.xreads: list[Any] = []
        self.xread_calls = 0
        self.wait_in_xread = False
        self.xread_started = asyncio.Event()

    async def get(self, key: str) -> str:
        self.get_keys.append(key)
        if len(self.get_keys) == 1:
            self.started.set()
            await self.release.wait()
        return "0-0"

    async def xread(self, streams: Any, *, count: int, block: int) -> list[Any]:
        self.xread_calls += 1
        self.xreads.append(streams)
        if self.wait_in_xread:
            self.xread_started.set()
            await self.release.wait()
            return []
        await asyncio.sleep(0.01)
        return []


class _CountingKey(tuple):
    comparisons = 0

    def __eq__(self, other: object) -> bool:
        type(self).comparisons += 1
        return super().__eq__(other)

    def __hash__(self) -> int:
        return super().__hash__()


def _runner(redis: _BlockingRedis) -> OutboundRunner:
    return OutboundRunner(
        redis,  # type: ignore[arg-type]
        executor=object(),  # type: ignore[arg-type]
        leases=object(),  # type: ignore[arg-type]
        batch=8,
        max_age_sec=600,
        max_attempts=2,
    )


async def test_bot_set_cleared_during_cursor_load_keeps_runner_alive() -> None:
    redis = _BlockingRedis()
    runner = _runner(redis)
    runner.set_bots(((TENANT, BOT),))
    task = asyncio.create_task(runner._run_commands())
    try:
        await asyncio.wait_for(redis.started.wait(), timeout=1)
        runner.set_bots(())
        redis.release.set()
        await asyncio.sleep(0.05)
        assert not task.done(), f"出站任务不应退出: {task.exception()!r}"
    finally:
        runner.stop()
        redis.release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_replaced_bot_during_cursor_load_uses_new_snapshot() -> None:
    redis = _BlockingRedis()
    runner = _runner(redis)
    runner.set_bots(((TENANT, "bot-a"),))
    task = asyncio.create_task(runner._run_commands())
    try:
        await asyncio.wait_for(redis.started.wait(), timeout=1)
        runner.set_bots(((TENANT, "bot-b"),))
        redis.release.set()
        await asyncio.sleep(0.05)
        assert not task.done(), f"出站任务不应退出: {task.exception()!r}"
        assert ("tenant-snapshot", "bot-a") not in runner._cursors
        assert ("tenant-snapshot", "bot-b") in runner._cursors
        target = outbound_stream_key_for(TENANT, "bot-b")
        assert any(target in streams for streams in redis.xreads)
    finally:
        runner.stop()
        redis.release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_ready_bot_classification_is_not_quadratic_in_bot_count() -> None:
    redis = _BlockingRedis()
    redis.wait_in_xread = True
    runner = _runner(redis)
    keys = tuple(_CountingKey((TENANT, f"bot-{index:04d}")) for index in range(100))
    runner._bots = keys  # type: ignore[assignment]
    runner._cursors = {key: "0-0" for key in keys}
    _CountingKey.comparisons = 0
    task = asyncio.create_task(runner._run_commands())
    try:
        await asyncio.wait_for(redis.xread_started.wait(), timeout=1)
        assert _CountingKey.comparisons <= len(keys) * 2
    finally:
        runner.stop()
        redis.release.set()
        await asyncio.gather(task, return_exceptions=True)
