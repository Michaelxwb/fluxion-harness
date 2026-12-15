"""Outbound runner survives Redis failures without exiting its consume loop."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from muad_contracts.im import DeliveryCommand, DeliveryKind, outbound_stream_key_for
from muad_im_connector.outbound import OutboundRunner

pytestmark = pytest.mark.unit

TENANT = "tenant-resilience"
BOT = "bot-resilience"


class _FlakyRedis:
    def __init__(self) -> None:
        self.get_calls = 0
        self.exists_calls = 0
        self.xread_calls = 0
        self.get_failures = 0
        self.exists_failures = 0
        self.responses: list[Any] = []

    async def get(self, key: str) -> str:
        self.get_calls += 1
        if self.get_failures:
            self.get_failures -= 1
            raise ConnectionError("redis cursor read failed")
        return "0-0"

    async def exists(self, key: str) -> int:
        self.exists_calls += 1
        if self.exists_failures:
            self.exists_failures -= 1
            raise ConnectionError("redis exists failed")
        return 0

    async def xread(self, streams: Any, *, count: int, block: int) -> list[Any]:
        self.xread_calls += 1
        if self.responses:
            return self.responses.pop(0)
        await asyncio.sleep(0.01)
        return []


def _runner(redis: _FlakyRedis) -> OutboundRunner:
    return OutboundRunner(
        redis,  # type: ignore[arg-type]
        executor=object(),  # type: ignore[arg-type]
        leases=object(),  # type: ignore[arg-type]
        batch=8,
        max_age_sec=600,
        max_attempts=2,
    )


async def test_runner_survives_cursor_load_redis_error() -> None:
    redis = _FlakyRedis()
    redis.get_failures = 1
    runner = _runner(redis)
    runner.set_bots(((TENANT, BOT),))
    task = asyncio.create_task(runner._run_commands())
    try:
        await asyncio.sleep(0.1)
        assert not task.done(), f"出站循环不应因游标读取失败退出: {task.exception()!r}"
        assert redis.get_calls >= 1
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_runner_survives_entry_redis_error_and_continues_looping() -> None:
    command = DeliveryCommand(
        command_id=uuid.uuid4(),
        channel="WECOM",
        tenant_id=TENANT,
        bot_id=BOT,
        run_id=uuid.uuid4(),
        external_user_id="user-1",
        kind=DeliveryKind.TEXT,
        text="hello",
        created_at=datetime.now(UTC),
    )
    stream_key = outbound_stream_key_for(TENANT, BOT)
    redis = _FlakyRedis()
    redis.responses = [
        [(stream_key, [("1-0", {"event": command.model_dump_json()})])],
    ]
    redis.exists_failures = 1
    runner = _runner(redis)
    runner.set_bots(((TENANT, BOT),))
    runner._cursors[(TENANT, BOT)] = "0-0"
    task = asyncio.create_task(runner._run_commands())
    try:
        async with asyncio.timeout(2):
            while redis.exists_calls < 1:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        assert not task.done(), f"出站循环不应因条目 Redis 失败退出: {task.exception()!r}"
        assert redis.exists_calls >= 1
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
