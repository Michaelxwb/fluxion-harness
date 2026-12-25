"""模型图片的字节、几何覆盖、真实 HTTP 边界和配置回归。"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest
import yaml
from muad_agent_core.failures import failure_hint
from muad_agent_core.model import ImagePart, ModelMessage, ModelRequest, ModelRole, OpenAICompatibleProvider
from muad_agent_runtime.application.attachments.image_preprocessor import allocate, checked_source, regions
from muad_agent_runtime.application.attachments.inbound import PersistedAttachment, build_current_content
from muad_agent_runtime.application.attachments.model_images import Destination, ImageProvider, prepare_images
from muad_agent_runtime.application.context_settings import PoolExecutionPolicy
from muad_agent_runtime.application.executor import conservative_input_estimate, reserved_tokens_for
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
    dest = Destination(req.model_id, "https://example.invalid", False)
    result = prepare_images(req, dest, ImagePolicy.model_validate(options), [part])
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
    with pytest.raises(AppError) as exc:
        _prepare(_part(20, 20), **options)
    assert exc.value.code == code
    for locale in ("zh-CN", "en-US"):
        assert failure_hint(code, locale=locale).known


def test_invalid_image_does_not_disclose_data() -> None:
    with pytest.raises(AppError) as exc:
        _prepare(ImagePart("image/png", "not-a-valid-image"))
    assert exc.value.code == "MODEL_IMAGE_INVALID"
    assert "not-a-valid-image" not in str(exc.value)


def test_whole_request_includes_text_and_base64() -> None:
    part = _part(500, 400)
    dest = Destination("deepseek-flash", "https://example.invalid", True)
    request = _request(part)
    limit = dest.size(request) - 500
    policy = ImagePolicy.model_validate({"request_bytes": limit})
    changed = prepare_images(request, dest, policy, [part])
    assert dest.size(changed) <= limit
    assert request == _request(part)
    with pytest.raises(AppError):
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
    provider = ImageProvider(inner, conservative_input_estimate, request.model_id, url)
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
    prepared = prepare_images(request, destination, ImagePolicy.model_validate({}), [part])
    assert destination.size(prepared) == len(received[0])
    content = json.loads(received[0])["messages"][0]["content"]
    assert sum(p["type"] == "image_url" for p in content) == 5
    assert request == _request(part)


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
    result = prepare_images(request, dest, policy, parts)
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
    inner = OpenAICompatibleProvider(base_url=url, model=req.model_id, api_key=None)
    provider = ImageProvider(inner, conservative_input_estimate, req.model_id, url)
    try:
        prepared = await provider._prepare(req, True)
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
        text = _request()
        assert await provider._prepare(text, True) is text
    finally:
        await inner.aclose()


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
    provider = ImageProvider(inner, conservative_input_estimate, "deepseek-flash", url)
    try:
        with pytest.raises(AppError, match="MODEL_IMAGE_INVALID"):
            await provider._prepare(_request(ImagePart("image/png", "invalid", "artifact")), False)
    finally:
        await inner.aclose()
    samples = {line for line in registry.render().splitlines() if line.startswith("model_images_total")}
    assert samples == {
        f'model_images_total{{outcome="{value}"}} 1' for value in ("original", "resize", "tile", "rejected")
    }
