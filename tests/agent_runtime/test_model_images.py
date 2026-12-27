"""模型图片的字节、几何覆盖、真实 HTTP 边界和配置回归。"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from muad_agent_core.failures import failure_hint
from muad_agent_core.model import (
    ImagePart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelRole,
    OpenAICompatibleProvider,
)
from muad_agent_core.model.image_preprocessor import ImageError, allocate, checked_source, regions
from muad_agent_core.model.model_images import Destination, conservative_input_estimate, prepare_images
from muad_agent_runtime.application.attachments.inbound import PersistedAttachment, build_current_content
from muad_agent_runtime.application.context_settings import PoolExecutionPolicy
from muad_agent_runtime.application.executor import PooledModelProvider, _image_provider, reserved_tokens_for
from muad_agent_runtime.metrics import record_model_images
from muad_api import AppError, metrics
from muad_common import SharedSettings
from muad_common.model_images import ImagePolicy, ModelImages
from PIL import Image
from pydantic import ValidationError

pytestmark = pytest.mark.no_datastore


def _part(w: int, h: int) -> ImagePart:
    with BytesIO() as buf, Image.new("RGB", (w, h), "white") as image:
        image.putpixel((0, 0), (255, 0, 0))
        image.putpixel((w - 1, h - 1), (0, 0, 255))
        image.save(buf, "PNG")
        return ImagePart("image/png", base64.b64encode(buf.getvalue()).decode(), "artifact")


def _request(*images: ImagePart) -> ModelRequest:
    return ModelRequest("deepseek-flash", (ModelMessage(role=ModelRole.USER, content=("read", *images)),))


def _prepare(part: ImagePart, **options: object) -> list[ImagePart]:
    req = _request(part)
    dest = Destination(req.model_id, "https://example.invalid", False, record_model_images)
    result = prepare_images(req, dest, ImagePolicy.model_validate(options), [part]).request
    assert req == _request(part)
    return [i for i in result.messages[0].content if isinstance(i, ImagePart)]


def _size(part: ImagePart) -> tuple[int, int]:
    with Image.open(BytesIO(base64.b64decode(part.data_base64))) as image:
        return image.size


def test_settings_inherit_and_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "MODEL_IMAGES",
        json.dumps(
            {
                "defaults": {"max_side": 10000, "long_ratio": 4},
                "models": {"custom": {"long_side": 3000}, "deepseek-flash": {"max_blocks": 8}},
            }
        ),
    )
    cfg = SharedSettings().model_images
    assert cfg.resolve("custom").long_ratio == 4
    assert cfg.resolve("custom").long_side == 3000
    assert cfg.resolve("custom").max_side == 10000
    assert cfg.resolve("deepseek-flash").max_side == 8192
    assert cfg.resolve("deepseek-flash").max_blocks == 8
    assert ModelImages.model_validate({}).defaults.tile_side == 1920


@pytest.mark.parametrize("value", [{"tile_side": 80}, {"overlap": 4096}, {"shrink_factor": 1}, {"typo": 2}])
def test_invalid_config(value: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        ModelImages.model_validate({"defaults": value})


def test_original_bytes_and_boundaries() -> None:
    for w, h in [(1024, 4096), (240, 320), (120, 100)]:
        part = _part(w, h)
        assert _prepare(part) == [part]
    assert len(_prepare(_part(1000, 4097))) == 3
    assert len(_prepare(_part(1500, 4500))) == 3
    assert len(_prepare(_part(1501, 4500))) == 1
    assert _size(_prepare(_part(120, 100), max_side=60)[0]) == (60, 50)
    edge = _part(8192, 10)
    assert _prepare(edge, long_side=9000) == [edge]
    assert _size(_prepare(_part(8193, 10), long_side=9000)[0]) == (8192, 9)


@pytest.mark.parametrize("horizontal", [True, False])
def test_long_screenshot_preserves_edges_and_overlap(horizontal: bool) -> None:
    part = _part(8688, 834) if horizontal else _part(834, 8688)
    source = checked_source(part, ImagePolicy.model_validate({}))
    tiles = _prepare(part)
    assert len(tiles) == 5
    boxes = regions(source, 5, 80)
    axis = 0 if horizontal else 1
    assert [b[axis] for b in boxes] == [0, 1721, 3443, 5164, 6886]
    assert all(a[axis + 2] - b[axis] == 80 for a, b in zip(boxes[:-1], boxes[1:], strict=True))
    with Image.open(BytesIO(base64.b64decode(part.data_base64))) as original:
        for box, tile in zip(boxes, tiles, strict=True):
            assert tile.artifact_id == part.artifact_id
            with Image.open(BytesIO(base64.b64decode(tile.data_base64))) as actual:
                assert actual.tobytes() == original.crop(box).tobytes()


def test_fair_budget_and_tile_scaling() -> None:
    policy = ImagePolicy.model_validate({"max_blocks": 5})
    source = checked_source(_part(100, 8688), policy)
    other = checked_source(_part(80, 80), policy)
    assert allocate([source, source, other], policy) == [2, 2, 1]
    tiles = _prepare(source.part, max_tiles=2, tile_pixels=200000)
    assert len(tiles) == 2
    for tile in tiles:
        w, h = _size(tile)
        assert w * h <= 200000


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ({"enabled": False}, "MODEL_IMAGE_UNSUPPORTED"),
        ({"max_pixels": 100}, "MODEL_IMAGE_LIMIT"),
        ({"request_bytes": 100}, "MODEL_IMAGE_LIMIT"),
        ({"total_bytes": 10}, "MODEL_IMAGE_LIMIT"),
        ({"max_bytes": 10}, "MODEL_IMAGE_LIMIT"),
    ],
)
def test_rejection_is_actionable(options: dict[str, object], code: str) -> None:
    with pytest.raises(ImageError) as exc:
        _prepare(_part(20, 20), **options)
    assert exc.value.code == code
    for locale in ("zh-CN", "en-US"):
        assert failure_hint(code, locale=locale).known


def test_invalid_image_does_not_disclose_data() -> None:
    with pytest.raises(ImageError) as exc:
        _prepare(ImagePart("image/png", "not-a-valid-image"))
    assert exc.value.code == "MODEL_IMAGE_INVALID"
    assert "not-a-valid-image" not in str(exc.value)


def test_whole_request_includes_text_and_base64() -> None:
    part = _part(500, 400)
    dest = Destination("deepseek-flash", "https://example.invalid", True)
    request = _request(part)
    limit = dest.size(request) - 500
    policy = ImagePolicy.model_validate({"request_bytes": limit})
    changed = prepare_images(request, dest, policy, [part]).request
    assert dest.size(changed) <= limit
    assert request == _request(part)
    with pytest.raises(ImageError):
        prepare_images(replace(request, params={"test": "x" * limit}), dest, policy, [part])


async def _reply(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, received: list[bytes]) -> None:
    headers = await reader.readuntil(b"\r\n\r\n")
    length = next(
        int(line.split(b":")[1])
        for line in headers.lower().splitlines()
        if line.startswith(b"content-length:")
    )
    received.append(await reader.readexactly(length))
    body = b'{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}'
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n" + body)
    await writer.drain()
    writer.close()
    await writer.wait_closed()


@pytest.mark.parametrize("stream", [False, True])
async def test_images_on_real_http(stream: bool) -> None:
    received: list[bytes] = []
    server = await asyncio.start_server(lambda r, w: _reply(r, w, received), "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
    part = _part(100, 8688)
    request = _request(part)
    inner = OpenAICompatibleProvider(base_url=url, model=request.model_id, api_key=None)
    provider = _image_provider(inner, request.model_id, url)
    deltas: list[str] = []

    async def collect(text: str) -> None:
        deltas.append(text)

    async with server:
        try:
            if stream:
                await provider.stream(request, collect)
                assert deltas == ["ok"]
            else:
                assert (await provider.complete(request)).content == "ok"
        finally:
            await inner.aclose()
    assert len(received) == 1
    destination = Destination(request.model_id, url, stream)
    prepared = prepare_images(request, destination, ImagePolicy.model_validate({}), [part]).request
    assert destination.size(prepared) == len(received[0])
    content = json.loads(received[0])["messages"][0]["content"]
    assert sum(p["type"] == "image_url" for p in content) == 5
    assert request == _request(part)


@pytest.mark.parametrize("official", [False, True])
async def test_selected_endpoint_budget_reuses_reservation_and_sizes_off_loop(
    monkeypatch: pytest.MonkeyPatch, official: bool,
) -> None:
    request = replace(_request(_part(500, 400)), max_tokens=100)
    configured = Destination(request.model_id, "https://proxy.invalid/v1", False)
    actual = replace(configured, base_url="https://api.openai.com/v1/" if official else "https://b.invalid")
    limit = configured.size(request)
    monkeypatch.setenv("MODEL_IMAGES", json.dumps({"defaults": {"request_bytes": limit}}))
    original_size = Destination.size
    owner = threading.get_ident()
    checks: list[str] = []

    def size(destination: Destination, item: ModelRequest) -> int:
        assert threading.get_ident() != owner
        checks.append(destination.base_url)
        return original_size(destination, item)

    monkeypatch.setattr(Destination, "size", size)
    inner, capacity = AsyncMock(), AsyncMock()
    inner.complete.return_value = ModelResponse("ok", "stop")
    pool = PooledModelProvider(
        scope=Mock(tenant_id="test", deadline_at=datetime.now(UTC) + timedelta(minutes=1),
                   policy=PoolExecutionPolicy(60, 1.0, 8, 1, 30, 1)),
        allocator=AsyncMock(), capacity=capacity, credentials=AsyncMock(),
        provider_factory=lambda _: inner, model=request.model_id,
    )
    capacity.settle.return_value.state = "SETTLED"
    allocation = Mock(
        lease_until=datetime.now(UTC) + timedelta(minutes=1), lease_epoch=1, lease_owner="test", reused=False,
    )
    select = AsyncMock(return_value=Mock(allocation=allocation, credential=Mock(base_url=actual.base_url)))
    monkeypatch.setattr(pool, "_select_and_reserve", select)
    await _image_provider(pool, request.model_id, configured.base_url).complete(request)
    select.assert_awaited_once()
    inner.complete.assert_awaited_once()
    sent = inner.complete.await_args.args[0]
    assert original_size(actual, sent) <= limit
    assert (sent.messages != request.messages) == official
    assert (actual.base_url in checks) == official
    capacity.settle.assert_awaited_once()
    capacity.release_unsent.assert_not_awaited()


def test_inline_limit_keeps_extra_images_as_references(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_IMAGES", '{"max_inline_images":1}')
    attachments = [
        PersistedAttachment(uuid.uuid4(), "IMAGE", "image/png", f"{i}.png", 10, str(i)) for i in range(2)
    ]
    content = build_current_content("read", attachments=attachments, read_bytes=lambda k: k.encode())
    assert isinstance(content, tuple)
    assert sum(isinstance(item, ImagePart) for item in content) == 1
    assert "1.png" in str(content[0])


def test_deepseek_many_images_use_lower_limit() -> None:
    part = _part(5000, 20)
    parts = [part] * 15
    request = _request(*parts)
    dest = Destination("deepseek-flash", "https://example.invalid", False)
    policy = ImagePolicy.model_validate({"long_side": 6000, "max_blocks": 15})
    result = prepare_images(request, dest, policy, parts).request
    sizes = [_size(p) for p in result.messages[0].content if isinstance(p, ImagePart)]
    assert sizes == [(4096, 16)] * 15


async def test_model_override_limits_history_and_current_and_reserves_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "MODEL_IMAGES", '{"models":{"deepseek-flash":{"max_blocks":3,"tokens_per_image":500}}}'
    )
    part = _part(64, 8688)
    first = _request(part)
    req = replace(first, messages=first.messages * 2, max_tokens=50)
    url = "https://example.invalid"
    inner = AsyncMock()
    inner.complete.return_value = ModelResponse("ok", "stop")
    provider = _image_provider(inner, req.model_id, url)
    await provider.complete(req)
    prepared = inner.complete.await_args.args[0]
    counts = [sum(isinstance(p, ImagePart) for p in msg.content) for msg in prepared.messages]
    assert counts == [2, 1]
    pool = PoolExecutionPolicy(60, 1.0, 8, 1, 30, 1)
    assert reserved_tokens_for(prepared, policy=pool) == conservative_input_estimate(prepared) + 1500 + 50
    monkeypatch.setenv("MODEL_IMAGES", '{"defaults":{"context_tokens":100}}')
    with pytest.raises(AppError, match="MODEL_IMAGE_LIMIT"):
        await provider.complete(req)
    monkeypatch.setenv("MODEL_IMAGES", '{"defaults":{"enabled":false}}')
    with pytest.raises(AppError, match="MODEL_IMAGE_UNSUPPORTED"):
        await provider.complete(req)
    inner.complete.assert_awaited_once()


def test_runtime_configmap_injects_image_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    base = Path(__file__).resolve().parents[2] / "deploy/k8s/base"
    config = yaml.safe_load((base / "configmap.yaml").read_text(encoding="utf-8"))
    documents = yaml.safe_load_all((base / "agent-runtime.yaml").read_text(encoding="utf-8"))
    deployment = next(doc for doc in documents if doc["kind"] == "Deployment")
    runtime = deployment["spec"]["template"]["spec"]["containers"][0]
    assert {"configMapRef": {"name": config["metadata"]["name"]}} in runtime["envFrom"]
    raw = config["data"]["MODEL_IMAGES"]
    assert isinstance(raw, str)
    monkeypatch.setenv("MODEL_IMAGES", raw)
    assert SharedSettings().model_images == ModelImages.model_validate({})


async def test_image_metrics_report_only_fixed_outcomes(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "REGISTRY", registry)
    monkeypatch.setenv("MODEL_IMAGES", "{}")
    _prepare(_part(32, 32))
    _prepare(_part(32, 32), max_side=16)
    _prepare(_part(32, 5000))
    url = "https://example.invalid"
    inner = OpenAICompatibleProvider(base_url=url, model="deepseek-flash", api_key=None)
    provider = _image_provider(inner, "deepseek-flash", url)
    try:
        with pytest.raises(AppError, match="MODEL_IMAGE_INVALID"):
            await provider.complete(_request(ImagePart("image/png", "invalid", "artifact")))
    finally:
        await inner.aclose()
    samples = {line for line in registry.render().splitlines() if line.startswith("model_images_total")}
    assert samples == {
        f'model_images_total{{outcome="{value}"}} 1' for value in ("original", "resize", "tile", "rejected")
    }


@pytest.mark.parametrize("reason", ["REQUEST_TOO_LARGE", "CONTROL_UNAVAILABLE", "absent", "KEY_BUSY"])
async def test_capacity_wait_stops_on_permanent_denial_unknown_or_cancel(
    reason: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_core.agent import RunnerCancelled
    from muad_api import ErrorCode

    cancelled = asyncio.Event()
    allocator = AsyncMock()
    fail = AppError(ErrorCode.MODEL_CAPACITY_UNAVAILABLE, data={"reason": reason})
    allocator.allocate.side_effect = fail
    pool = PooledModelProvider(
        scope=Mock(tenant_id="test", deadline_at=datetime.now(UTC) + timedelta(minutes=1),
                   policy=PoolExecutionPolicy(60, 1.0, 8, 1, 30, 1)),
        allocator=allocator, capacity=AsyncMock(), credentials=AsyncMock(),
        provider_factory=AsyncMock(), model="test", cancel_event=cancelled,
    )
    projection = AsyncMock(side_effect=lambda *args, **kwargs: cancelled.set())
    monkeypatch.setattr(pool, "_project_model_wait", projection)
    async with asyncio.timeout(0.15):
        with pytest.raises(RunnerCancelled if reason == "KEY_BUSY" else AppError):
            await pool._allocate((), 100, uuid.uuid4())
    assert projection.await_count == int(reason == "KEY_BUSY")
    allocator.allocate.assert_awaited_once()


async def test_old_segment_may_allocate_but_cannot_keep_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    from muad_api import ErrorCode

    allocator = AsyncMock()
    pool = PooledModelProvider(
        scope=Mock(tenant_id="test", deadline_at=datetime.now(UTC) + timedelta(minutes=1),
                   policy=PoolExecutionPolicy(60, 1.0, 8, 1, 30, 1)),
        allocator=allocator, capacity=AsyncMock(), credentials=AsyncMock(), model="test",
        provider_factory=AsyncMock(), wait_since=datetime.now(UTC) - timedelta(minutes=5),
    )
    monkeypatch.setattr(pool, "_project_model_wait", AsyncMock())
    assert await pool._allocate((), 100, uuid.uuid4()) is allocator.allocate.return_value
    allocator.allocate.side_effect = AppError(
        ErrorCode.MODEL_CAPACITY_UNAVAILABLE, data={"reason": "KEY_BUSY"},
    )
    with pytest.raises(AppError) as error:
        await pool._allocate((), 100, uuid.uuid4())
    assert error.value is allocator.allocate.side_effect
    assert error.value.data == {"reason": "KEY_BUSY"}
    assert allocator.allocate.await_count == 2
