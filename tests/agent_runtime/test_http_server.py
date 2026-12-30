"""Real sockets must be released even on error, cancellation or stalled shutdown."""

import asyncio
import socket
from urllib.parse import urlsplit

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from tests.agent_runtime import http_server


def _assert_closed(url: str) -> None:
    port = urlsplit(url).port
    assert port is not None
    with socket.socket() as sock:
        sock.settimeout(1)
        assert sock.connect_ex(("127.0.0.1", port)) != 0


@pytest.mark.parametrize("prebound", [True, False])
async def test_cancellation_releases_listener_and_task(prebound: bool) -> None:
    start = http_server.serve_bound if prebound else http_server.serve_admission
    listening = asyncio.Event()
    before = asyncio.all_tasks()
    url = ""

    async def request() -> None:
        nonlocal url
        async with start(FastAPI()) as url, httpx.AsyncClient(trust_env=False) as client:
            assert (await client.get(f"{url}/openapi.json")).status_code == 200
            listening.set()
            await asyncio.Event().wait()

    async with asyncio.TaskGroup() as group:
        task = group.create_task(request())
        await asyncio.wait_for(listening.wait(), timeout=5)
        task.cancel()
    assert task.cancelled()
    _assert_closed(url)
    assert not asyncio.all_tasks() - before


async def test_bind_error_surfaces_without_exiting_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    before = asyncio.all_tasks()
    original = uvicorn.Server.serve
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()

        async def collide(server: uvicorn.Server, sockets: list[socket.socket] | None = None) -> None:
            server.config.port = held.getsockname()[1]
            await original(server, sockets=sockets)

        monkeypatch.setattr(uvicorn.Server, "serve", collide)
        with pytest.raises(RuntimeError, match=str(held.getsockname()[1])) as error:
            async with http_server.serve_admission(FastAPI()):
                pytest.fail("expected a bind failure")
        assert isinstance(error.value.__cause__, SystemExit)
    assert not asyncio.all_tasks() - before


async def test_shutdown_timeout_preserves_first_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stall(server: uvicorn.Server, sockets: list[socket.socket] | None = None) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(uvicorn.Server, "shutdown", stall)
    monkeypatch.setattr(http_server, "LISTEN_TIMEOUT_SEC", 0.5)
    before = asyncio.all_tasks()
    with pytest.raises(ValueError, match="seed failed") as error:
        async with http_server.serve_admission(FastAPI()) as url:
            raise ValueError("seed failed")
    assert "TimeoutError" in error.value.__notes__[0]
    _assert_closed(url)
    assert not asyncio.all_tasks() - before
