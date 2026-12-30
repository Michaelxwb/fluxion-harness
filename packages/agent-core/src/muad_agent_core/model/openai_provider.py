from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
from muad_logging import get_logger
from muad_platform_sdk.types import SecretValue

from ..tools.registry import ToolDefinition
from .budget import MAX_MODEL_REQUEST_MS
from .errors import ModelRequestError, ModelUnavailableError, ProviderRateLimited, ProviderRejected
from .provider import (
    DeltaCallback,
    ImagePart,
    ModelContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelToolCall,
    ModelUsage,
)


def _render_content(content: ModelContent) -> str | list[dict[str, Any]]:
    """把消息内容渲染成供应商可收的形态。

    **`str` 必须原样返回字符串**（而不是包装成单元素数组）：纯文本路径的请求体要保持逐字节
    不变（S-03/B-06）——供应商对两种形态的接受度也不一致，无谓地改成数组是自找回归。
    """
    if isinstance(content, str):
        return content
    parts: list[dict[str, Any]] = []
    for item in content:
        if isinstance(item, str):
            parts.append({"type": "text", "text": item})
        elif isinstance(item, ImagePart):
            parts.append({"type": "image_url", "image_url": {"url": item.data_url()}})
        else:  # pragma: no cover - 类型系统已封闭，留作防御
            raise TypeError(f"unsupported model content part: {type(item)!r}")
    return parts


CHAT_COMPLETIONS_PATH = "/chat/completions"
#: 官方 Chat Completions 端点：新式模型（o 系列等）只认 max_completion_tokens。
OPENAI_OFFICIAL_BASE_URL = "https://api.openai.com/v1"
RATE_LIMIT_STATUS = 429
SERVER_ERROR_STATUS = 500
#: 单次请求 I/O 超时不再独立取默认：由预算层级的上限派生（见 `model/budget.py`）。
DEFAULT_TIMEOUT_SEC = MAX_MODEL_REQUEST_MS / 1000.0
# Allow an already finished HTTP/1.1 response to return its connection to the pool.
# This grace is inside the request budget and never extends it.
_DONE_DRAIN_SEC = 0.005
logger = get_logger(__name__)


@dataclass(slots=True)
class _StreamProgress:
    """Per-call diagnostics only. Never retain message, reasoning or tool payloads here."""

    limit: float
    started: float = field(default_factory=time.monotonic)
    phase: str = "HEADERS"
    first_text_ms: int | None = None

    async def deliver(self, text: str, on_delta: DeltaCallback) -> None:
        if self.first_text_ms is None:
            self.first_text_ms = self.elapsed_ms()
        self.phase = "DELIVERING"
        await on_delta(text)
        self.phase = "BODY"

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)


def _rejection_detail(response: httpx.Response) -> str:
    """上游 4xx 的安全原因（只取 type/code/param，不透传 message/正文）。"""
    try:
        payload = response.json()
    except ValueError:
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return ""
    parts = [
        f"{name}={error[name]}"
        for name in ("type", "code", "param")
        if isinstance(error.get(name), (str, int)) and error.get(name) not in ("", None)
    ]
    return f" ({', '.join(parts)})" if parts else ""


class OpenAICompatibleProvider:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: SecretValue | str | None,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key.value if isinstance(api_key, SecretValue) else api_key
        self._timeout_sec = timeout_sec
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_sec, transport=transport)

    def _total_timeout_sec(self, request: ModelRequest) -> float:
        requested = request.timeout_sec if request.timeout_sec is not None else self._timeout_sec
        return min(requested, MAX_MODEL_REQUEST_MS / 1000.0)

    async def complete(self, request: ModelRequest) -> ModelResponse:
        try:
            async with asyncio.timeout(self._total_timeout_sec(request)):
                response = await self._post(request)
                return self._parse(response)
        except TimeoutError as exc:
            raise ModelUnavailableError("model request timed out") from exc

    async def stream(self, request: ModelRequest, on_delta: DeltaCallback) -> ModelResponse:
        """SSE 流式调用：逐块回调文本增量，最终返回组装后的完整响应。"""
        limit = self._total_timeout_sec(request)
        progress = _StreamProgress(limit)
        deadline = asyncio.timeout(limit)
        try:
            async with deadline:
                return await self._stream_once(request, on_delta, progress)
        except (TimeoutError, httpx.TimeoutException) as exc:
            logger.warning("model_stream_timeout", extra={
                "call_attempt_id": str(request.attempt.call_attempt_id),
                "purpose": request.attempt.purpose,
                "timeout_source": "TOTAL" if deadline.expired() else type(exc).__name__,
                "timeout_ms": int(limit * 1000), "elapsed_ms": progress.elapsed_ms(),
                "phase": progress.phase, "first_text_ms": progress.first_text_ms,
            })
            raise ModelUnavailableError("model request timed out") from exc
        except httpx.TransportError as exc:
            raise ModelUnavailableError(f"model transport error: {type(exc).__name__}") from exc

    async def _stream_once(
        self, request: ModelRequest, on_delta: DeltaCallback, progress: _StreamProgress
    ) -> ModelResponse:
        payload = self._payload(request)
        payload["stream"] = True
        async with self._client.stream(
            "POST",
            f"{self._base_url}{CHAT_COMPLETIONS_PATH}",
            json=payload,
            headers=self._headers(),
            **self._timeout_kwargs(request),
        ) as response:
            progress.phase = "BODY"
            if response.is_error:
                await response.aread()
                self._check_response(response)
            if "text/event-stream" in response.headers.get("content-type", ""):
                return await self._parse_stream(response, on_delta, progress, request)
            await response.aread()
            parsed = self._parse(response)
            if parsed.content:
                await progress.deliver(parsed.content, on_delta)
            return parsed

    @staticmethod
    async def _drain_done(lines: AsyncIterator[str], progress: _StreamProgress) -> None:
        """Consume only the SSE separator and HTTP end, without waiting out a stuck transport."""
        if progress.started + progress.limit - time.monotonic() <= _DONE_DRAIN_SEC:
            return
        try:
            async with asyncio.timeout(_DONE_DRAIN_SEC):
                if await anext(lines, None) == "":
                    await anext(lines, None)
        except (TimeoutError, httpx.TransportError) as exc:
            # The logical answer is already complete. The response context closes the transport.
            logger.debug("model_stream_done_close", extra={"error_type": type(exc).__name__})

    async def _stream_chunks(
        self, response: httpx.Response, progress: _StreamProgress,
    ) -> AsyncIterator[dict[str, object]]:
        lines = response.aiter_lines()
        async for line in lines:
            if not line.startswith("data:"):
                continue
            raw = line[len("data:") :].strip()
            if not raw:
                continue
            if raw == "[DONE]":
                progress.phase = "DONE"
                await self._drain_done(lines, progress)
                return
            try:
                chunk = json.loads(raw)
            except ValueError as exc:
                raise ModelRequestError("model stream chunk is not valid JSON") from exc
            if isinstance(chunk, dict):
                yield chunk

    async def _parse_stream(
        self,
        response: httpx.Response,
        on_delta: DeltaCallback,
        progress: _StreamProgress,
        request: ModelRequest,
    ) -> ModelResponse:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: dict[int, dict[str, Any]] = {}
        finish_reason = ""
        usage_fields: dict[str, object] = {}
        observed = ModelUsage()
        async for chunk in self._stream_chunks(response, progress):
            usage = chunk.get("usage")
            if isinstance(usage, dict):
                usage_fields.update(usage)
                observed = self._usage(usage_fields)
                if request.observe_usage:
                    request.observe_usage(observed)
            choices = chunk.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                continue
            choice = choices[0]
            reason = choice.get("finish_reason")
            if isinstance(reason, str) and reason:
                finish_reason = reason
            delta = choice.get("delta")
            if isinstance(delta, dict):
                text = delta.get("content")
                if isinstance(text, str) and text:
                    content_parts.append(text)
                    await progress.deliver(text, on_delta)
                reasoning = delta.get("reasoning_content")
                if isinstance(reasoning, str) and reasoning:
                    reasoning_parts.append(reasoning)
                self._accumulate_tool_calls(tool_calls, delta.get("tool_calls"))
            if finish_reason:
                progress.phase = "FINISH"
        return ModelResponse(
            content="".join(content_parts),
            # EOF alone must never promote a truncated stream to a successful answer.
            finish_reason=finish_reason or ("stop" if progress.phase == "DONE" else ""),
            tool_calls=self._assembled_tool_calls(tool_calls),
            input_tokens=observed.input_tokens,
            output_tokens=observed.output_tokens,
            cached_tokens=observed.cached_tokens,
            reasoning_content="".join(reasoning_parts) or None,
        )

    @staticmethod
    def _accumulate_tool_calls(
        accumulator: dict[int, dict[str, Any]], raw: Any
    ) -> None:
        if not isinstance(raw, list):
            return
        for item in raw:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            if not isinstance(index, int):
                index = len(accumulator)
            entry = accumulator.setdefault(index, {"id": "", "name": "", "arguments": ""})
            call_id = item.get("id")
            if isinstance(call_id, str) and call_id:
                entry["id"] = call_id
            function = item.get("function")
            if isinstance(function, dict):
                name = function.get("name")
                if isinstance(name, str) and name:
                    entry["name"] = name
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    entry["arguments"] += arguments

    def _assembled_tool_calls(
        self, accumulator: dict[int, dict[str, Any]]
    ) -> tuple[ModelToolCall, ...]:
        calls: list[ModelToolCall] = []
        for index in sorted(accumulator):
            entry = accumulator[index]
            if not entry["name"]:
                continue
            calls.append(
                ModelToolCall(
                    id=entry["id"],
                    name=entry["name"],
                    arguments=self._arguments(entry["arguments"] or "{}"),
                )
            )
        return tuple(calls)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _post(self, request: ModelRequest) -> httpx.Response:
        try:
            response = await self._client.post(
                f"{self._base_url}{CHAT_COMPLETIONS_PATH}",
                json=self._payload(request),
                headers=self._headers(),
                **self._timeout_kwargs(request),
            )
        except httpx.TimeoutException as exc:
            raise ModelUnavailableError("model request timed out") from exc
        except httpx.TransportError as exc:
            raise ModelUnavailableError(f"model transport error: {type(exc).__name__}") from exc
        self._check_response(response)
        return response

    def _check_response(self, response: httpx.Response) -> None:
        status = response.status_code
        if status == RATE_LIMIT_STATUS:
            raise ProviderRateLimited("model rate limited", retry_after=self._retry_after(response))
        if status >= SERVER_ERROR_STATUS or status == 408:
            raise ModelUnavailableError(f"model server error: {status}")
        if status >= 400:
            raise ProviderRejected(f"model request rejected: {status}{_rejection_detail(response)}")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    @staticmethod
    def _timeout_kwargs(request: ModelRequest) -> dict[str, Any]:
        """逐请求 I/O 超时：只有调用方给了才覆盖。

        `timeout=None` 在 httpx 里是**禁用超时**，不是"用 client 的默认值"，所以没给就一个键都不传。
        值类型留 `Any`：httpx 的 `post`/`stream` 是多重载，`dict[str, float]` 展开会让重载解析失败。
        """
        return {} if request.timeout_sec is None else {"timeout": request.timeout_sec}

    def _payload(self, request: ModelRequest) -> dict[str, Any]:
        return self.request_payload(request, self._model, self._base_url)

    @staticmethod
    def output_budget_field(model_id: str, base_url: str) -> str:
        if model_id.lower().startswith("gpt") or base_url.rstrip("/") == OPENAI_OFFICIAL_BASE_URL:
            return "max_completion_tokens"
        return "max_tokens"

    @classmethod
    def request_payload(cls, request: ModelRequest, model_id: str, base_url: str) -> dict[str, Any]:
        """供发送端和请求体预算检查共用同一份协议转换。"""
        payload: dict[str, Any] = {
            "model": model_id,
            "messages": cls._messages(request.messages),
        }
        payload.update(request.params)
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        if request.tools:
            payload["tools"] = [cls._tool(definition) for definition in request.tools]
        # 判定用的小写副本：模型名在请求体里必须原样保留，只有比对不区分大小写。
        model = model_id.lower()
        # 内部预占仍使用 max_tokens，输出预算字段名在这里按上游契约换算：
        # GPT 系列（包括经代理/网关访问，如自建 OpenAI 兼容网关）与官方端点的
        # 新式模型都只认 max_completion_tokens；其余模型沿用 max_tokens。
        if "max_tokens" in payload:
            field = cls.output_budget_field(model, base_url)
            if field != "max_tokens":
                payload[field] = payload.pop("max_tokens")
        # gpt-6-luna 在 /chat/completions 下不允许「函数工具 + 推理强度」并存，
        # 带工具时必须显式声明不推理；这与走官方还是走网关无关。
        if model == "gpt-6-luna" and payload.get("tools"):
            payload["reasoning_effort"] = "none"
        return payload

    @classmethod
    def _messages(cls, messages: tuple[ModelMessage, ...]) -> list[dict[str, Any]]:
        """Provider IDs are scoped to their assistant turn. Keep each result paired with its declaration."""
        result = []
        aliases: dict[str, str] = {}
        for message in messages:
            payload = cls._message(message)
            if message.tool_calls:
                aliases.clear()
                occupied = {call.id for call in message.tool_calls}
                for call, wire in zip(message.tool_calls, payload["tool_calls"], strict=True):
                    if call.provider_id and call.provider_id not in occupied:
                        aliases[call.id] = wire["id"] = call.provider_id
                        occupied.add(call.provider_id)
            elif message.tool_call_id in aliases:
                payload["tool_call_id"] = aliases.pop(message.tool_call_id)
            result.append(payload)
        return result

    @staticmethod
    def _message(message: ModelMessage) -> dict[str, Any]:
        payload: dict[str, Any] = {"role": str(message.role), "content": _render_content(message.content)}
        if message.tool_call_id is not None:
            payload["tool_call_id"] = message.tool_call_id
        if message.reasoning_content is not None:
            # 思考模式要求：带 tool_calls 的 assistant 消息必须把思维链原样回传
            payload["reasoning_content"] = message.reasoning_content
        if message.tool_calls:
            payload["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(dict(call.arguments), ensure_ascii=False),
                    },
                }
                for call in message.tool_calls
            ]
        return payload

    @staticmethod
    def _tool(definition: ToolDefinition) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": definition.model_name or definition.name,
                "description": definition.description,
                "parameters": dict(definition.input_schema),
            },
        }

    def _parse(self, response: httpx.Response) -> ModelResponse:
        try:
            payload = response.json()
        except ValueError as exc:
            raise ModelRequestError("model response is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ModelRequestError("model response payload is not an object")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelRequestError("model response has no choices")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise ModelRequestError("model response choice is not an object")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ModelRequestError("model response has no message")
        content = message.get("content")
        reasoning = message.get("reasoning_content")
        finish_reason = choice.get("finish_reason")
        observed = self._usage(payload.get("usage"))
        return ModelResponse(
            content=content if isinstance(content, str) else "",
            finish_reason=finish_reason if isinstance(finish_reason, str) else "",
            tool_calls=self._tool_calls(message.get("tool_calls")),
            input_tokens=observed.input_tokens,
            output_tokens=observed.output_tokens,
            cached_tokens=observed.cached_tokens,
            reasoning_content=reasoning if isinstance(reasoning, str) and reasoning else None,
        )

    @staticmethod
    def _tool_calls(raw: Any) -> tuple[ModelToolCall, ...]:
        if not isinstance(raw, list):
            return ()
        calls: list[ModelToolCall] = []
        for item in raw:
            if not isinstance(item, dict):
                raise ModelRequestError("model tool call is not an object")
            function = item.get("function")
            if not isinstance(function, dict):
                raise ModelRequestError("model tool call has no function")
            name = function.get("name")
            if not isinstance(name, str) or not name:
                raise ModelRequestError("model tool call has no name")
            call_id = item.get("id")
            calls.append(
                ModelToolCall(
                    id=call_id if isinstance(call_id, str) else "",
                    name=name,
                    arguments=OpenAICompatibleProvider._arguments(function.get("arguments")),
                )
            )
        return tuple(calls)

    @staticmethod
    def _arguments(raw: Any) -> dict[str, Any]:
        if raw is None or raw == "":
            return {}
        if isinstance(raw, dict):
            return dict(raw)
        if not isinstance(raw, str):
            raise ModelRequestError("model tool call arguments are not a string")
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ModelRequestError("model tool call arguments are not valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ModelRequestError("model tool call arguments are not an object")
        return parsed

    @staticmethod
    def _usage(raw: object) -> ModelUsage:
        def count(value: object) -> int | None:
            if type(value) is int and 0 <= value <= 2_147_483_647:
                return value
            return None

        if not isinstance(raw, dict):
            return ModelUsage()
        inputs = count(raw.get("prompt_tokens"))
        outputs = count(raw.get("completion_tokens"))
        details = raw.get("prompt_tokens_details")
        nested = count(details.get("cached_tokens")) if isinstance(details, dict) else None
        direct = count(raw.get("prompt_cache_hit_tokens"))
        hits = direct if direct is not None else nested
        if hits is not None and (inputs is None or hits > inputs or nested not in (None, hits)):
            logger.warning("invalid model cache usage")
            hits = None
        return ModelUsage(inputs, outputs, hits)

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        raw = response.headers.get("Retry-After")
        if raw is None:
            return None
        try:
            value = float(raw)
        except ValueError:
            return None
        return value if math.isfinite(value) and value >= 0 else None
