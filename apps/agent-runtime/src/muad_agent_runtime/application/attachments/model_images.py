"""主模型发送前统一处理本轮、历史和工具消息，保持存储与重放引用不变。"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import cast

import httpx
from muad_agent_core.model import (
    DeltaCallback,
    ImagePart,
    ModelMessage,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelRole,
    OpenAICompatibleProvider,
    StreamingModelProvider,
)
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import process_settings
from muad_common.model_images import ImagePolicy
from muad_logging import get_logger
from PIL import Image

from ...metrics import MODEL_IMAGES_TOTAL, record_counter
from .image_preprocessor import Source, allocate, checked_source, render

logger = get_logger(__name__)


@lru_cache(maxsize=1)
def _pool(workers: int) -> ThreadPoolExecutor:
    # 取消等待不会中止已在执行的 Pillow 操作，固定线程数仍能限制并发解码。
    return ThreadPoolExecutor(max_workers=workers, thread_name_prefix="model-image")


def _parts(request: ModelRequest) -> list[ImagePart]:
    return [
        part
        for message in request.messages
        if not isinstance(message.content, str)
        for part in message.content
        if isinstance(part, ImagePart)
    ]


def _message(message: ModelMessage, groups: Iterator[list[ImagePart]]) -> ModelMessage:
    if isinstance(message.content, str):
        return message
    content: list[str | ImagePart] = []
    for item in message.content:
        if isinstance(item, str):
            content.append(item)
            continue
        group = next(groups)
        for i, part in enumerate(group, 1):
            if len(group) > 1:
                content.append(f"[Tile {i}/{len(group)} in order. Ignore overlap.]")
            content.append(part)
    return replace(message, content=tuple(content))


def _replace(request: ModelRequest, groups: list[list[ImagePart]]) -> ModelRequest:
    items = iter(groups)
    return replace(request, messages=tuple(_message(m, items) for m in request.messages))


@dataclass(frozen=True)
class Destination:
    model: str
    base_url: str
    stream: bool

    def size(self, request: ModelRequest) -> int:
        payload = OpenAICompatibleProvider.request_payload(request, self.model, self.base_url)
        if self.stream:
            payload["stream"] = True
        return len(httpx.Request("POST", "https://localhost/", json=payload).content)


def _byte_budget(
    request: ModelRequest, destination: Destination, policy: ImagePolicy, counts: list[int]
) -> int:
    # 先算去掉 base64 后的完整请求开销，JPEG 的 MIME 长度覆盖支持的最长期望类型。
    empty = ImagePart("image/jpeg", "")
    overhead = destination.size(_replace(request, [[empty] * n for n in counts]))
    available = (policy.request_bytes - overhead) // 4 * 3 - 2 * sum(counts)
    budget = min(policy.total_bytes, available)
    if budget < sum(counts):
        raise AppError(ErrorCode.MODEL_IMAGE_LIMIT)
    return budget


def _group_size(group: list[ImagePart]) -> int:
    return sum(len(p.data_base64) // 4 * 3 - p.data_base64[-2:].count("=") for p in group)


def _render_groups(
    sources: list[Source], counts: list[int], policy: ImagePolicy, budget: int
) -> list[list[ImagePart]]:
    groups: list[list[ImagePart]] = [[] for _ in sources]
    remaining = sum(counts)
    # 优先保留小图，大图共享剩余预算。避免每张小图都被强制压到平均配额。
    for i in sorted(range(len(sources)), key=lambda j: sources[j].size / counts[j]):
        source, count = sources[i], counts[i]
        limit = min(policy.max_bytes, budget // remaining)
        group = render(source, count, policy, limit)
        groups[i] = group
        used = _group_size(group)
        budget -= used
        remaining -= count
        strategy = "tile" if count > 1 else "original" if group[0] == source.part else "resize"
        record_counter(MODEL_IMAGES_TOTAL, labels={"strategy": strategy})
        if strategy != "original" or count < source.wanted(policy):
            logger.info(
                "model_image_preprocessed",
                extra={
                    "width": source.width,
                    "height": source.height,
                    "strategy": strategy,
                    "output_count": count,
                    "output_bytes": used,
                    "input_bytes": source.size,
                    "requested_count": source.wanted(policy),
                },
            )
    return groups


def prepare_images(
    request: ModelRequest, destination: Destination, policy: ImagePolicy, parts: list[ImagePart]
) -> ModelRequest:
    if not policy.enabled:
        raise AppError(ErrorCode.MODEL_IMAGE_UNSUPPORTED)
    if len(parts) > policy.max_blocks:
        raise AppError(ErrorCode.MODEL_IMAGE_LIMIT)
    if destination.model.lower().startswith("deepseek-") and any(
        message.role == ModelRole.ASSISTANT
        and not isinstance(message.content, str)
        and any(isinstance(item, ImagePart) for item in message.content)
        for message in request.messages
    ):
        raise AppError(ErrorCode.MODEL_IMAGE_UNSUPPORTED)
    sources = [checked_source(part, policy) for part in parts]
    counts = allocate(sources, policy)
    if destination.model.lower().startswith("deepseek-") and sum(counts) >= 15:
        policy = policy.model_copy(update={"max_side": min(policy.max_side, 4096)})
    if (
        all(n == 1 for n in counts)
        and all(s.size <= policy.max_bytes and s.length <= policy.max_side for s in sources)
        and all(s.mime == s.part.media_type and s.wanted(policy) == 1 for s in sources)
        and sum(s.size for s in sources) <= policy.total_bytes
        and sum(len(s.part.data_base64) for s in sources) <= policy.request_bytes
        and destination.size(request) <= policy.request_bytes
    ):
        record_counter(MODEL_IMAGES_TOTAL, len(parts), {"strategy": "original"})
        return request
    budget = _byte_budget(request, destination, policy, counts)
    try:
        groups = _render_groups(sources, counts, policy, budget)
    except Image.DecompressionBombError as exc:
        raise AppError(ErrorCode.MODEL_IMAGE_LIMIT) from exc
    except (OSError, ValueError, SyntaxError, OverflowError) as exc:
        raise AppError(ErrorCode.MODEL_IMAGE_INVALID) from exc
    result = _replace(request, groups)
    if destination.size(result) > policy.request_bytes:
        raise AppError(ErrorCode.MODEL_IMAGE_LIMIT)
    return result


@dataclass(frozen=True)
class ImageProvider:
    inner: ModelProvider
    estimate: Callable[[ModelRequest], int]
    model: str
    base_url: str

    async def _prepare(self, request: ModelRequest, stream: bool) -> ModelRequest:
        parts = _parts(request)
        if not parts:
            return request
        settings = process_settings()
        config = settings.model_images
        policy = config.resolve(self.model)
        window = policy.context_tokens or settings.model_context_window_min_tokens
        space = window - (request.max_tokens or 0) - self.estimate(request)
        # 每片除了视觉 token 还可能带一行顺序与重叠提示。
        blocks = min(policy.max_blocks, space // (policy.tokens_per_image + 96))
        if blocks < len(parts):
            record_counter(MODEL_IMAGES_TOTAL, labels={"strategy": "rejected"})
            raise AppError(ErrorCode.MODEL_IMAGE_LIMIT)
        policy = policy.model_copy(update={"max_blocks": blocks})
        destination = Destination(self.model, self.base_url, stream)
        try:
            return await asyncio.get_running_loop().run_in_executor(
                _pool(config.concurrency),
                contextvars.copy_context().run,
                prepare_images,
                request,
                destination,
                policy,
                parts,
            )
        except AppError as exc:
            record_counter(MODEL_IMAGES_TOTAL, labels={"strategy": "rejected"})
            logger.warning("model_image_rejected", extra={"error_code": exc.code, "image_count": len(parts)})
            raise

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return await self.inner.complete(await self._prepare(request, False))

    async def stream(self, request: ModelRequest, on_delta: DeltaCallback) -> ModelResponse:
        if not hasattr(self.inner, "stream"):
            return await self.complete(request)
        return await cast(StreamingModelProvider, self.inner).stream(
            await self._prepare(request, True), on_delta
        )
