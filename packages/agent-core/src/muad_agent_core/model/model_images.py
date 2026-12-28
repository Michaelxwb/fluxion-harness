"""主模型发送前统一处理本轮、历史和工具消息，保持存储与重放引用不变。"""

from __future__ import annotations

import asyncio
import contextvars
import json
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Literal

import httpx
from muad_common import SharedSettings
from muad_common.model_images import ImagePolicy
from muad_logging import get_logger
from PIL import Image

from ..context.compactor import estimate_messages_tokens
from .budget import MAX_MODEL_REQUEST_MS
from .errors import ModelUnavailableError
from .image_preprocessor import ImageError, Source, allocate, checked_source, render
from .openai_provider import OpenAICompatibleProvider
from .provider import (
    DeltaCallback,
    ImagePart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelRole,
)

logger = get_logger(__name__)


def conservative_input_estimate(request: ModelRequest) -> int:
    """未知 tokenizer 的保守输入估算（design §3.7）：UTF-8 字节量 + 协议开销。

    按"1 token ≈ 1 字节"计（英文约 4 字节/token、中文约 1.5 字节/token，取字节数即高估），
    每条消息再加协议开销（role/字段名/分隔符），工具定义按同一口径计入。这是**保守估算**，
    不是精确 TPM：实际偏差由容量报告核对，真实供方额度仍需资源声明。
    """
    total = estimate_messages_tokens(request.messages)
    for definition in request.tools:
        total += len(definition.name.encode("utf-8"))
        total += len(definition.description.encode("utf-8"))
        total += len(
            json.dumps(dict(definition.input_schema), ensure_ascii=False, sort_keys=True).encode("utf-8")
        )
    return total


ModelImageOutcome = Literal["original", "resize", "tile", "rejected"]
Recorder = Callable[[ModelImageOutcome, int], None]
Send = Callable[[ModelRequest], Awaitable[ModelResponse]]


@lru_cache(maxsize=1)
def _pool(workers: int) -> ThreadPoolExecutor:
    return ThreadPoolExecutor(max_workers=workers, thread_name_prefix="model-image")


@lru_cache(maxsize=1)
def _slots(loop: asyncio.AbstractEventLoop, workers: int) -> asyncio.BoundedSemaphore:
    # 等待者受宿主执行槽限制。只给拿到额度的调用提交工作，避免取消后堆积线程池队列。
    return asyncio.BoundedSemaphore(workers)


def has_images(request: ModelRequest) -> bool:
    for message in request.messages:
        if not isinstance(message.content, str) and any(isinstance(p, ImagePart) for p in message.content):
            return True
    return False


def _parts(request: ModelRequest) -> list[ImagePart]:
    return [
        part
        for message in request.messages
        if not isinstance(message.content, str)
        for part in message.content
        if isinstance(part, ImagePart)
    ]


def _marker(index: int, count: int) -> str:
    return f"[Tile {index}/{count} in order. Ignore overlap.]"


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
                content.append(_marker(i, len(group)))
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
    record: Recorder | None = None

    def size(self, request: ModelRequest) -> int:
        payload = OpenAICompatibleProvider.request_payload(request, self.model, self.base_url.rstrip("/"))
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
        raise ImageError("MODEL_IMAGE_LIMIT")
    return budget


def _group_size(group: list[ImagePart]) -> int:
    return sum(len(p.data_base64) // 4 * 3 - p.data_base64[-2:].count("=") for p in group)


def _render_groups(
    sources: list[Source], counts: list[int], policy: ImagePolicy, budget: int, record: Recorder | None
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
        strategy: ModelImageOutcome = (
            "tile" if count > 1 else "original" if group[0] == source.part else "resize"
        )
        if record:
            record(strategy, 1)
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


@dataclass(frozen=True, slots=True)
class PreparedImages:
    request: ModelRequest
    size: int
    extra_tokens: int


def prepare_images(
    request: ModelRequest, destination: Destination, policy: ImagePolicy, parts: list[ImagePart]
) -> PreparedImages:
    if not policy.enabled:
        raise ImageError("MODEL_IMAGE_UNSUPPORTED")
    if len(parts) > policy.max_blocks:
        raise ImageError("MODEL_IMAGE_LIMIT")
    if destination.model.lower().startswith("deepseek-") and any(
        message.role == ModelRole.ASSISTANT
        and not isinstance(message.content, str)
        and any(isinstance(item, ImagePart) for item in message.content)
        for message in request.messages
    ):
        raise ImageError("MODEL_IMAGE_UNSUPPORTED")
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
        and (size := destination.size(request)) <= policy.request_bytes
    ):
        if destination.record:
            destination.record("original", len(parts))
        return PreparedImages(request, size, len(parts) * policy.tokens_per_image)
    budget = _byte_budget(request, destination, policy, counts)
    try:
        groups = _render_groups(sources, counts, policy, budget, destination.record)
    except Image.DecompressionBombError as exc:
        raise ImageError("MODEL_IMAGE_LIMIT") from exc
    except (OSError, ValueError, SyntaxError, OverflowError) as exc:
        raise ImageError("MODEL_IMAGE_INVALID") from exc
    result = _replace(request, groups)
    size = destination.size(result)
    if size > policy.request_bytes:
        raise ImageError("MODEL_IMAGE_LIMIT")
    markers = sum(len(_marker(i, n)) for n in counts if n > 1 for i in range(1, n + 1))
    return PreparedImages(result, size, markers + sum(counts) * policy.tokens_per_image)


async def _run_bounded(
    workers: int, request: ModelRequest, destination: Destination, policy: ImagePolicy, parts: list[ImagePart]
) -> PreparedImages:
    loop = asyncio.get_running_loop()
    slots = _slots(loop, workers)
    await slots.acquire()
    try:
        future = loop.run_in_executor(
            _pool(workers), contextvars.copy_context().run, prepare_images,
            request, destination, policy, parts,
        )
    except BaseException:
        slots.release()
        raise

    def finished(done: asyncio.Future[PreparedImages]) -> None:
        slots.release()
        if not done.cancelled():
            done.exception()  # 取消等待后也要消费迟到的线程异常。

    future.add_done_callback(finished)
    return await asyncio.shield(future)


@dataclass(slots=True)
class ImageCall:
    """一次含图调用。重试沿用截止时间，缓存只在本轮内有效。"""

    deadline: float
    check: Callable[[], None] | None = None
    cancel_event: asyncio.Event | None = None
    original: ModelRequest | None = None
    prepared: PreparedImages | None = None
    destination: Destination | None = None
    policy: ImagePolicy | None = None
    workers: int = 1
    input_tokens: int = 0

    def remaining(self) -> float:
        if self.check:
            self.check()
        remaining = self.deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise ModelUnavailableError("model request timed out")
        return remaining

    async def for_endpoint(self, request: ModelRequest, base_url: str) -> ModelRequest:
        """只有输出预算字段变长时，才需按实际协议重新适配包体。"""
        assert self.destination and self.original and self.policy and self.prepared
        target = self.destination
        field = OpenAICompatibleProvider.output_budget_field
        growth = len(field(target.model, base_url)) - len(field(target.model, target.base_url))
        if self.prepared.size + growth > self.policy.request_bytes:
            self.remaining()
            actual = replace(target, base_url=base_url, record=None)
            prepared = await self.wait(
                _run_bounded(self.workers, self.original, actual, self.policy, _parts(self.original))
            )
            self.prepared = prepared
            self.destination = actual
            request = replace(request, messages=prepared.request.messages)
        return replace(request, timeout_sec=self.remaining())

    async def wait[T](self, operation: Awaitable[T]) -> T:
        """仅包围可中断的准备工作。容量和审计由宿主按派发证据收尾。"""
        try:
            async with asyncio.timeout_at(self.deadline):
                if self.cancel_event is None:
                    return await operation
                pending = asyncio.ensure_future(operation)
                cancelled = asyncio.create_task(self.cancel_event.wait())
                try:
                    await asyncio.wait((pending, cancelled), return_when=asyncio.FIRST_COMPLETED)
                    self.remaining()
                    return await pending
                finally:
                    cancelled.cancel()
                    if not pending.done():
                        pending.cancel()
                    await asyncio.gather(pending, cancelled, return_exceptions=True)
        except TimeoutError as exc:
            raise ModelUnavailableError("model request timed out") from exc


_current: contextvars.ContextVar[ImageCall | None] = contextvars.ContextVar("image_call", default=None)


@contextmanager
def image_call(
    timeout: float | None, check: Callable[[], None] | None = None, cancel_event: asyncio.Event | None = None
) -> Iterator[ImageCall]:
    active = _current.get()
    if check is None and active is not None:
        yield active
        return
    limit = MAX_MODEL_REQUEST_MS / 1000
    duration = min(limit, timeout) if timeout is not None else limit
    call = ImageCall(asyncio.get_running_loop().time() + duration, check, cancel_event)
    token = _current.set(call)
    try:
        yield call
    finally:
        _current.reset(token)
        # 子任务可能比本轮活得更久，释放原图、送模副本和 Runner 状态。
        call.original = call.prepared = call.check = None


def prepared_images(request: ModelRequest) -> ImageCall | None:
    call = _current.get()
    if call and call.prepared and call.prepared.request.messages is request.messages:
        return call
    return None


def input_tokens_for_reservation(request: ModelRequest, settings: Callable[[], SharedSettings]) -> int:
    if call := prepared_images(request):
        return call.input_tokens
    estimate = conservative_input_estimate(request)
    parts = _parts(request)
    if parts:
        estimate += len(parts) * settings().model_images.resolve(request.model_id).tokens_per_image
    return estimate


@dataclass(frozen=True, slots=True)
class ImageProvider:
    send: Send
    model: str
    base_url: str
    settings: Callable[[], SharedSettings]
    record: Recorder
    error: Callable[[str], Exception]
    stream_send: Callable[[ModelRequest, DeltaCallback], Awaitable[ModelResponse]] | None = None

    async def _prepare(self, call: ImageCall, request: ModelRequest, stream: bool) -> ModelRequest:
        if call.original and call.original.messages == request.messages and call.prepared:
            return replace(request, messages=call.prepared.request.messages, timeout_sec=call.remaining())
        parts = _parts(request)
        settings = self.settings()
        config = settings.model_images
        policy = config.resolve(self.model)
        try:
            if not policy.enabled:
                raise ImageError("MODEL_IMAGE_UNSUPPORTED")
            window = policy.context_tokens or settings.model_context_window_min_tokens
            estimate = conservative_input_estimate(request)
            space = window - (request.max_tokens or 0) - estimate
            blocks = min(policy.max_blocks, space // (policy.tokens_per_image + 96))
            if blocks < len(parts):
                raise ImageError("MODEL_IMAGE_LIMIT")
            destination = Destination(self.model, self.base_url, stream, self.record)
            call.policy = policy.model_copy(update={"max_blocks": blocks})
            call.workers = config.concurrency
            prepared = await call.wait(_run_bounded(call.workers, request, destination, call.policy, parts))
        except ImageError as exc:
            self.record("rejected", 1)
            logger.warning("model_image_rejected", extra={"error_code": exc.code, "image_count": len(parts)})
            raise self.error(exc.code) from exc
        call.original, call.prepared, call.destination = request, prepared, destination
        call.input_tokens = estimate + prepared.extra_tokens
        return replace(prepared.request, timeout_sec=call.remaining())

    async def _invoke(self, request: ModelRequest, send: Send, stream: bool) -> ModelResponse:
        if not has_images(request):
            return await send(request)
        with image_call(request.timeout_sec) as call:
            call.remaining()
            return await send(await self._prepare(call, request, stream))

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return await self._invoke(request, self.send, False)

    async def stream(self, request: ModelRequest, on_delta: DeltaCallback) -> ModelResponse:
        stream = self.stream_send
        if stream is None:
            return await self.complete(request)
        return await self._invoke(request, lambda prepared: stream(prepared, on_delta), True)
