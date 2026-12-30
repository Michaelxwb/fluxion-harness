"""图片请求仅在同一轮传输重试中复用，取消不能绕过线程限额。"""

import asyncio
import base64
import threading
import time
from dataclasses import replace
from io import BytesIO

import httpx
import pytest
from muad_agent_core.agent import (
    AgentPolicy,
    AgentRunner,
    AgentRunRequest,
    RunnerCancelled,
    RunnerDeadlineExceeded,
)
from muad_agent_core.model import (
    ImagePart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelRole,
    ModelUnavailableError,
    OpenAICompatibleProvider,
    model_images,
)
from muad_agent_core.model.attempts import ModelAttempt
from muad_agent_core.model.errors import ModelNotSentError
from muad_agent_core.model.model_images import ImageProvider
from muad_agent_core.tools import ToolRegistry
from muad_common import SharedSettings
from PIL import Image

pytestmark = pytest.mark.no_datastore


def _request() -> ModelRequest:
    buf = BytesIO()
    Image.new("RGB", (16, 5000)).save(buf, "PNG")
    part = ImagePart("image/png", base64.b64encode(buf.getvalue()).decode())
    return ModelRequest("vision", (ModelMessage(ModelRole.USER, ("read", part)),))


async def test_retry_reuses_tiles_and_deadline_only_within_call() -> None:
    calls: list[ModelRequest] = []
    outcomes: list[str] = []

    async def send(request: ModelRequest) -> ModelResponse:
        calls.append(request)
        if len(calls) == 1:
            raise ModelNotSentError("rejected before dispatch")
        return ModelResponse("ok", "stop")

    provider = ImageProvider(
        send, "vision", "", SharedSettings, lambda label, n: outcomes.append(label), ValueError
    )
    request = AgentRunRequest(model_id="vision", instructions="read", messages=_request().messages)
    result = await AgentRunner(provider=provider, registry=ToolRegistry()).run(request)
    assert result.final_text == "ok"
    assert len(calls) == 2
    assert calls[0].messages is calls[1].messages
    assert calls[0].attempt.call_attempt_id != calls[1].attempt.call_attempt_id
    assert calls[0].attempt.logical_call_id == calls[1].attempt.logical_call_id
    assert calls[0].timeout_sec > calls[1].timeout_sec > 0
    assert outcomes == ["tile"]
    await provider.complete(_request())
    assert outcomes == ["tile", "tile"]


async def test_text_bypasses_settings_and_thread_pool() -> None:
    request = ModelRequest("text", (ModelMessage(ModelRole.USER, "text"),))

    async def send(actual: ModelRequest) -> ModelResponse:
        assert actual is request
        return ModelResponse("ok", "stop")

    def forbidden() -> SharedSettings:
        raise AssertionError("unexpected image config lookup")

    provider = ImageProvider(send, "text", "", forbidden, lambda *_: None, ValueError)
    assert (await provider.complete(request)).content == "ok"


async def test_processing_and_transport_share_timeout() -> None:
    sent: list[float] = []

    def slow_record(label: str, count: int) -> None:
        time.sleep(0.12)

    async def slow_http(request: httpx.Request) -> httpx.Response:
        sent.append(request.extensions["timeout"]["read"])
        await asyncio.sleep(0.15)
        return httpx.Response(200, json={"choices": [{"message": {"content": "late"}}]})

    inner = OpenAICompatibleProvider(
        base_url="https://example.invalid", model="vision", api_key=None,
        transport=httpx.MockTransport(slow_http),
    )
    provider = ImageProvider(inner.complete, "vision", "", SharedSettings, slow_record, ValueError)
    try:
        with pytest.raises(ModelUnavailableError, match="timed out"):
            await provider.complete(replace(_request(), timeout_sec=0.21))
    finally:
        await inner.aclose()
    assert len(sent) == 1 and 0 < sent[0] < 0.10


async def test_model_started_hook_consumes_request_budget() -> None:
    async def send(request: ModelRequest) -> ModelResponse:
        raise AssertionError("late request dispatched")

    async def started(_attempt: ModelAttempt) -> None:
        await asyncio.sleep(0.12)

    provider = ImageProvider(send, "vision", "", SharedSettings, lambda *_: None, ValueError)
    req = AgentRunRequest(
        model_id="vision", instructions="read", messages=_request().messages,
        policy=AgentPolicy(deadline_ms=100),
    )
    with pytest.raises(RunnerDeadlineExceeded):
        await AgentRunner(provider=provider, registry=ToolRegistry()).run(req, on_model_started=started)


async def test_runner_cancel_event_stops_dispatch_while_thread_finishes() -> None:
    entered, release = threading.Event(), threading.Event()
    cancelled = asyncio.Event()

    def block(label: str, count: int) -> None:
        entered.set()
        assert release.wait(5)

    async def forbidden(request: ModelRequest) -> ModelResponse:
        raise AssertionError("dispatched after cancel")

    provider = ImageProvider(forbidden, "vision", "", SharedSettings, block, ValueError)
    req = AgentRunRequest(model_id="vision", instructions="read", messages=_request().messages)
    runner = AgentRunner(provider=provider, registry=ToolRegistry())
    task = asyncio.create_task(runner.run(req, cancel_event=cancelled))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        cancelled.set()
        with pytest.raises(RunnerCancelled):
            await asyncio.wait_for(task, 1)
    finally:
        release.set()
        await asyncio.wrap_future(model_images._pool(1).submit(lambda: None))


async def test_cancelled_decode_holds_slot_and_queued_timeout_never_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MODEL_IMAGES", '{"concurrency":1}')
    entered, release = threading.Event(), threading.Event()

    def block(label: str, count: int) -> None:
        entered.set()
        assert release.wait(5)

    async def forbidden(request: ModelRequest) -> ModelResponse:
        raise AssertionError("cancelled image request dispatched")

    provider = ImageProvider(forbidden, "vision", "", SharedSettings, block, ValueError)
    request = _request()
    running = asyncio.create_task(provider.complete(request))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        waiting = asyncio.create_task(provider.complete(replace(request, timeout_sec=0.1)))
        queued = asyncio.create_task(provider.complete(request))
        await asyncio.sleep(0)
        assert not queued.done()
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        with pytest.raises(ModelUnavailableError, match="timed out"):
            await waiting
    finally:
        release.set()
        await asyncio.wrap_future(model_images._pool(1).submit(lambda: None))


def test_exif_rotation_precedes_cropping() -> None:
    buf = BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (8688, 32), "red").save(buf, "PNG", exif=exif)
    part = ImagePart("image/png", base64.b64encode(buf.getvalue()).decode())
    request = ModelRequest("vision", (ModelMessage(ModelRole.USER, (part,)),))
    destination = model_images.Destination("vision", "", False)
    policy = SharedSettings().model_images.resolve("vision")
    result = model_images.prepare_images(request, destination, policy, [part]).request
    parts = [p for p in result.messages[0].content if isinstance(p, ImagePart)]
    assert len(parts) == 5
    with Image.open(BytesIO(base64.b64decode(parts[0].data_base64))) as tile:
        assert tile.size == (32, 1801)
        assert tile.getpixel((31, 1800)) == (255, 0, 0)
