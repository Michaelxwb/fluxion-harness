"""以真实服务引擎和隔离 PostgreSQL 验证连接池隔离、超时及释放。"""

from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from muad_agent_runtime.infrastructure import db as runtime
from muad_agent_worker.infrastructure import db as worker
from muad_common import reset_settings_cache
from muad_console_platform.infrastructure import db as console
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.pool import QueuePool

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, (10, 50, 50)),
        ({"DB_POOL_SIZE": "12"}, (10, 12, 12)),
        ({"CONSOLE_DB_POOL_SIZE": "3"}, (3, 50, 50)),
    ],
)
async def test_defaults_and_overrides(
    env: dict[str, str], expected: tuple[int, int, int], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    for key in ("DB_POOL_SIZE", "CONSOLE_DB_POOL_SIZE"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    reset_settings_cache()
    services = (console, runtime, worker)
    try:
        for service, size in zip(services, expected, strict=True):
            engine = service.get_engine()
            assert engine.pool.size() == size
            async with engine.connect() as connection:
                assert await connection.scalar(text("SELECT 1")) == 1
    finally:
        for service in services:
            await service.dispose_engine()
        reset_settings_cache()


async def test_console_exhaustion_does_not_block_agent_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONSOLE_DB_POOL_SIZE", "1")
    monkeypatch.setenv("CONSOLE_DB_MAX_OVERFLOW", "0")
    monkeypatch.setenv("CONSOLE_DB_POOL_TIMEOUT_SEC", "0.1")
    monkeypatch.setenv("DB_POOL_SIZE", "2")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "1")
    monkeypatch.setenv("DB_POOL_TIMEOUT_SEC", "3")
    reset_settings_cache()
    try:
        engine = console.get_engine()
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.timeout() == 0.1
        async with engine.connect():
            with pytest.raises(PoolTimeout):
                async with engine.connect():
                    pytest.fail("Console 满池时不应额外签出连接")
            async with runtime.get_engine().connect() as r, worker.get_engine().connect() as w:
                assert await r.scalar(text("SELECT 1")) == await w.scalar(text("SELECT 1")) == 1
                for service in (runtime, worker):
                    pool = service.get_engine().pool
                    assert isinstance(pool, QueuePool)
                    assert (pool.size(), pool._max_overflow, pool.timeout()) == (2, 1, 3)
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT 1")) == 1
    finally:
        for service in (console, runtime, worker):
            await service.dispose_engine()
        reset_settings_cache()


async def test_console_default_burst_and_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    for key in ("CONSOLE_DB_POOL_SIZE", "CONSOLE_DB_MAX_OVERFLOW"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CONSOLE_DB_POOL_TIMEOUT_SEC", "0.1")
    reset_settings_cache()
    try:
        engine = console.get_engine()
        pool = engine.pool
        assert isinstance(pool, QueuePool)
        assert pool.size() == 10
        async with AsyncExitStack() as stack:
            for _ in range(20):
                await stack.enter_async_context(engine.connect())
            assert pool.overflow() == 10
            with pytest.raises(PoolTimeout):
                await stack.enter_async_context(engine.connect())
        assert pool.checkedin() == 10
        assert pool.overflow() == 0
    finally:
        await console.dispose_engine()
        reset_settings_cache()
