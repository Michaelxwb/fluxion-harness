"""Runtime integration tests use real HTTP and keep their two distinct bind orders."""

import asyncio
import socket
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

LISTEN_TIMEOUT_SEC = 15.0


@asynccontextmanager
async def _running(
    server: uvicorn.Server, timeout: float, listener: socket.socket | None = None,
) -> AsyncIterator[asyncio.Task[None]]:
    async def serve() -> None:
        try:
            await server.serve(sockets=[listener] if listener is not None else None)
        except SystemExit as exc:
            # Uvicorn exits the process on a bind failure, even inside a background task.
            raise RuntimeError(f"HTTP listener failed on port {server.config.port}") from exc

    task = asyncio.create_task(serve())
    failure = None
    try:
        yield task
    except BaseException as exc:
        failure = exc
        raise
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except (Exception, asyncio.CancelledError) as exc:
            if server.started:
                for bound in server.servers:
                    bound.close()
            if failure is None:
                raise
            if failure is not exc:
                failure.add_note(f"HTTP shutdown failed: {exc!r}")


@asynccontextmanager
async def serve_admission(app: FastAPI) -> AsyncIterator[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(config)
    async with _running(server, LISTEN_TIMEOUT_SEC) as task:
        deadline = time.monotonic() + LISTEN_TIMEOUT_SEC
        while not server.started and time.monotonic() < deadline:
            if task.done():
                await task
                break
            await asyncio.sleep(0.02)
        assert server.started, f"设置源未在超时内监听 {port}"
        yield f"http://127.0.0.1:{port}"


@asynccontextmanager
async def serve_bound(app: FastAPI) -> AsyncIterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = int(listener.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="error", lifespan="off"))
        async with _running(server, 10, listener) as task:
            for _ in range(200):
                if server.started:
                    break
                if task.done():
                    await task
                    break
                await asyncio.sleep(0.01)
            assert server.started, f"HTTP probe did not start on port {port}"
            yield f"http://127.0.0.1:{port}"
