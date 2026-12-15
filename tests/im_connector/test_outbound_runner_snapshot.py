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
        self.responses: list[Any] = []

    async def get(self, key: str) -> str:
        self.get_keys.append(key)
        if len(self.get_keys) == 1:
            self.started.set()
            await self.release.wait()
        return "0-0"

    async def xread(self, streams: Any, *, count: int, block: int) -> list[Any]:
        self.xread_calls += 1
        self.xreads.append(streams)
        if self.responses:
            return self.responses.pop(0)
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
    runner.set_bots(keys)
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

async def test_removed_then_reintroduced_bot_during_cursor_load_keeps_cursors() -> None:
    redis = _BlockingRedis()
    runner = _runner(redis)
    bot_a = (TENANT, "bot-a")
    bot_b = (TENANT, "bot-b")
    runner.set_bots((bot_a, bot_b))
    runner._cursors[bot_a] = "0-0"
    task = asyncio.create_task(runner._run_commands())
    try:
        await asyncio.wait_for(redis.started.wait(), timeout=1)
        runner.set_bots((bot_b,))
        assert bot_a not in runner._cursors
        runner.set_bots((bot_a, bot_b))
        redis.release.set()
        await asyncio.sleep(0.05)
        assert not task.done(), f"出站任务不应退出: {task.exception()!r}"
        assert bot_a in runner._cursors and bot_b in runner._cursors
        target_a = outbound_stream_key_for(*bot_a)
        assert any(target_a in streams for streams in redis.xreads)
    finally:
        runner.stop()
        redis.release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_stream_reverse_lookup_is_linear_in_bot_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_im_connector import outbound as outbound_module

    real_key = outbound_module.outbound_stream_key_for
    calls = 0

    def counting_key(tenant: str, bot: str) -> str:
        nonlocal calls
        calls += 1
        return real_key(tenant, bot)

    monkeypatch.setattr(outbound_module, "outbound_stream_key_for", counting_key)
    count = 60
    bots = tuple((TENANT, f"bot-{index:03d}") for index in range(count))
    response = [(real_key(tenant, bot), []) for tenant, bot in bots]
    redis = _BlockingRedis()
    redis.wait_in_xread = True
    redis.responses = [response]
    runner = _runner(redis)
    runner.set_bots(bots)
    runner._cursors = {key: "0-0" for key in bots}
    calls = 0
    task = asyncio.create_task(runner._run_commands())
    try:
        await asyncio.wait_for(redis.xread_started.wait(), timeout=1)
        assert calls <= len(bots) * 3 + 10
    finally:
        runner.stop()
        redis.release.set()
        await asyncio.gather(task, return_exceptions=True)

