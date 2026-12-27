from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fakes import FakeConsoleClient, FakeRuntimeClient, make_envelope, resolved_response
from muad_api import AppError
from muad_api.catalog import MessageCatalog
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    ChannelResolveRequest,
    ChannelResolveResponse,
    DeliveryMessage,
    DeliveryRouteInput,
    delivery_target_key,
)
from muad_contracts.im import DeliveryKind, InboundEvent, message_stream_id
from muad_contracts.platform_settings import NullPlatformSettingsClient, PlatformSettingsSnapshot
from muad_im_gateway.application.inbound import (
    DEDUPE_TTL_SEC,
    DELTA_FLUSH_INTERVAL_SEC,
    InboundPipeline,
)
from muad_im_gateway.application.inbound_ownership import Entry, Shard
from muad_im_gateway.application.inbound_streams import MAX_ATTEMPTS, InboundStreamConsumer, _Delivery
from muad_im_gateway.application.runtime_client import SseEvent
from muad_im_gateway.channels.base import ChannelAdapterUnavailable, ChannelRegistry
from muad_im_gateway.channels.fake import FakeChannelAdapter
from muad_im_gateway.channels.routed import OutboundReplySession
from muad_im_gateway.infrastructure.dedupe import (
    DEDUPE_VALUE,
    DedupeStore,
    DedupeStoreError,
    InMemoryDedupeStore,
    NullDedupeStore,
)

BROKEN_STREAM_TEXT = "服务暂时中断，请重发消息"


class _BrokenSendAdapter(FakeChannelAdapter):
    async def send(self, route: DeliveryRouteInput, message: DeliveryMessage) -> None:
        raise ChannelAdapterUnavailable("sdk missing")

    async def stream(self, route: DeliveryRouteInput, chunks) -> None:  # type: ignore[no-untyped-def]
        async for _chunk in chunks:
            pass
        raise ChannelAdapterUnavailable("sdk missing")


class _FinalizingAdapter(FakeChannelAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.finished: list[DeliveryRouteInput] = []

    async def finish_stream(self, route: DeliveryRouteInput) -> None:
        self.finished.append(route)


class _BrokenDedupeStore:
    """Redis 不可用：**每个方法**都抛（含占位）。"""

    async def reserve(self, key: str, ttl_sec: int) -> str | None:
        raise DedupeStoreError("redis down")

    async def mark(self, key: str, owner: str, value: str, ttl_sec: int) -> bool:
        raise DedupeStoreError("redis down")

    async def release(self, key: str, owner: str) -> bool:
        raise DedupeStoreError("redis down")

    async def renew(self, key: str, owner: str, ttl_sec: int) -> bool:
        raise DedupeStoreError("redis down")

    async def aclose(self) -> None:
        return None


class _RecordingDedupeStore:
    """记录"占位 → 受理"两次写入，用来钉住键的形态与 TTL。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.accepted: list[tuple[str, str, int]] = []

    async def reserve(self, key: str, ttl_sec: int) -> str | None:
        self.calls.append((key, ttl_sec))
        return "owner-1"

    async def mark(self, key: str, owner: str, value: str, ttl_sec: int) -> bool:
        self.accepted.append((key, value, ttl_sec))
        return True

    async def release(self, key: str, owner: str) -> bool:
        return True

    async def renew(self, key: str, owner: str, ttl_sec: int) -> bool:
        return True

    async def aclose(self) -> None:
        return None


def _pipeline(
    console: FakeConsoleClient,
    runtime: FakeRuntimeClient,
    *,
    catalog: MessageCatalog,
    dedupe: DedupeStore | None = None,
    delta_flush_interval_sec: float = DELTA_FLUSH_INTERVAL_SEC,
    settings_client: Any = None,
    runtime_reconnect_attempts: int = 0,
) -> InboundPipeline:
    return InboundPipeline(
        dedupe=dedupe if dedupe is not None else InMemoryDedupeStore(),
        console=console,
        runtime=runtime,
        catalog=catalog,
        tenant_id="tenant-1",
        settings_client=settings_client,
        delta_flush_interval_sec=delta_flush_interval_sec,
        runtime_reconnect_attempts=runtime_reconnect_attempts,
        runtime_reconnect_delay_sec=0.0,
    )


class _LocaleSettingsClient:
    def __init__(self, locale: str) -> None:
        self._locale = locale

    async def fetch_snapshot(self, **kwargs: Any) -> PlatformSettingsSnapshot:
        return PlatformSettingsSnapshot(
            revision=1, settings={"locale": {"default_locale": self._locale}}
        )


def _sent_texts(adapter: FakeChannelAdapter) -> list[str]:
    return [message.text for _route, message in adapter.sent]


def _streamed_chunks(adapter: FakeChannelAdapter) -> list[tuple[str, ...]]:
    return [chunks for _route, chunks in adapter.streamed]


@pytest.mark.parametrize("text", ["消息", "/new", "/skills", "/stop"])
@pytest.mark.parametrize("missing", ["platform_user_id", "agent_id"])
async def test_unbound_message_prompts_bind(catalog: MessageCatalog, text: str, missing: str) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response().model_copy(update={missing: None, "bound": False})
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    assert await pipeline.handle(adapter, make_envelope(text)) is True
    assert len(console.resolve_calls) == 1

    assert _sent_texts(adapter) == ["请先使用 /bind <绑定码> 完成身份绑定"]
    assert not runtime.run_requests and not runtime.cancel_calls and not runtime.conversations


@pytest.mark.parametrize("text", ["消息", "/new", "/skills", "/stop"])
async def test_unauthorized_message_replies_denied(catalog: MessageCatalog, text: str) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response(bound=True, authorized=False)
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    assert await pipeline.handle(adapter, make_envelope(text)) is True
    assert len(console.resolve_calls) == 1

    assert _sent_texts(adapter) == ["当前账号未获得该智能体使用权限"]
    assert not runtime.run_requests and not runtime.cancel_calls and not runtime.conversations


@pytest.mark.parametrize("text", ["你好", "/new arg", "/confirm"])
async def test_authorized_message_dispatches_run(catalog: MessageCatalog, text: str) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(
        [
            SseEvent(type="run.created", data={"run_id": "run-1", "resumed": False}),
            SseEvent(type="message.delta", data={"delta": "你"}),
            SseEvent(type="message.delta", data={"delta": "好"}),
            SseEvent(type="run.completed", data={"status": "COMPLETED", "final_text": "你好"}),
        ]
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text=text))

    assert len(runtime.run_requests) == 1
    request = runtime.run_requests[0]
    assert request.agent_id == console.resolve_response.agent_id
    assert request.platform_user_id == console.resolve_response.platform_user_id
    assert request.channel.bot_id == "bot-1"
    assert request.channel.external_conversation_id == "conv-1"
    assert request.message.id == "msg-1"
    assert request.message.text == text
    assert _streamed_chunks(adapter) == [("你好",)]
    assert _sent_texts(adapter) == []


async def test_run_completed_does_not_finalize_the_bot_stream(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(
        [
            SseEvent(type="run.created", data={"run_id": "run-1"}),
            SseEvent(type="message.delta", data={"delta": "你好"}),
            SseEvent(type="run.completed", data={"status": "COMPLETED", "final_text": "你好"}),
        ]
    )
    adapter = _FinalizingAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope())

    assert _streamed_chunks(adapter) == [("你好",)]
    # 机器人终态：正文与收尾帧由持久投递链发送，Gateway 不在这里 finish。
    assert adapter.finished == []


async def test_delta_throttle_coalesces_within_interval(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    first, second, third = "a" * 30, "b" * 30, "c" * 30
    runtime = FakeRuntimeClient(
        [
            SseEvent(type="run.created", data={"run_id": "run-1"}),
            SseEvent(type="message.delta", data={"delta": first}),
            SseEvent(type="message.delta", data={"delta": second}),
            SseEvent(type="message.delta", data={"delta": third}),
            SseEvent(type="run.completed", data={"status": "COMPLETED", "final_text": "done"}),
        ]
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope())

    # 时间维度节流（design §3.4.1）：间隔内的连续 delta 合并，收尾一次性送出
    assert _streamed_chunks(adapter) == [(first + second + third,)]


async def test_delta_throttle_flushes_each_delta_when_interval_elapsed(
    catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(
        [
            SseEvent(type="run.created", data={"run_id": "run-1"}),
            SseEvent(type="message.delta", data={"delta": "a"}),
            SseEvent(type="message.delta", data={"delta": "b"}),
            SseEvent(type="run.completed", data={"status": "COMPLETED", "final_text": "ab"}),
        ]
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog, delta_flush_interval_sec=0.0)

    await pipeline.handle(adapter, make_envelope())

    # 间隔为 0 时每个 delta 各出一片（节流只由间隔决定，不按字符数硬切）
    assert _streamed_chunks(adapter) == [("a",), ("b",)]


async def test_task_accepted_path_sends_message_and_ends(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(
        [
            SseEvent(type="run.created", data={"run_id": "run-1"}),
            SseEvent(type="message.delta", data={"delta": "部分输出"}),
            SseEvent(
                type="task.accepted",
                data={
                    "task_id": "task-1",
                    "status": "QUEUED",
                    "delivery_mode": "FINAL_ONLY",
                    "message": "任务已受理，完成后会通知你",
                },
            ),
            SseEvent(type="message.delta", data={"delta": "应当被忽略"}),
        ]
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope())

    assert _streamed_chunks(adapter) == [("部分输出",)]
    assert _sent_texts(adapter) == ["任务已受理，完成后会通知你"]


async def test_waiting_stage_flushes_delta_without_prompt_copy(catalog: MessageCatalog) -> None:
    """等待态由 `run.stage` 驱动；旧中断事件被忽略，问题正文由持久投递唯一发送。"""
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(
        [
            SseEvent(type="run.created", data={"run_id": "run-9"}),
            SseEvent(type="message.delta", data={"delta": "分析中"}),
            SseEvent(
                type="interrupt.required",
                data={"prompt": "是否继续？", "options": ["继续", "取消"]},
            ),
            SseEvent(type="run.stage", data={"stage": "WAITING_INPUT"}),
        ]
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope())

    assert _streamed_chunks(adapter) == [("分析中",)]
    assert _sent_texts(adapter) == []


class _HangingWaitingRuntime(FakeRuntimeClient):
    """等待输入后流保持打开：旧实现会在 stage 后继续等“下一条非 stage 事件”。"""

    async def create_run(self, request, **kwargs):  # type: ignore[no-untyped-def]
        await kwargs["on_admitted"](self._run_id())
        for event in self.events:
            yield event
        await asyncio.Event().wait()


async def test_waiting_input_stage_unsubscribes_immediately_after_the_prompt(
    catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = _HangingWaitingRuntime(
        [
            SseEvent(type="run.created", data={"run_id": "run-waiting-prompt"}),
            SseEvent(type="message.completed", data={"text": "请选择", "seq": 2}),
            SseEvent(type="run.stage", data={"stage": "WAITING_INPUT"}),
        ]
    )
    adapter = FakeChannelAdapter()

    await asyncio.wait_for(
        _pipeline(console, runtime, catalog=catalog).handle(adapter, make_envelope()),
        timeout=1.0,
    )

    assert _sent_texts(adapter) == [], "等待阶段不抢发问题正文；持久投递负责它"


async def test_stream_ending_without_terminal_event_replies_broken(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(
        [
            SseEvent(type="run.created", data={"run_id": "run-1"}),
            SseEvent(type="message.delta", data={"delta": "半句"}),
        ]
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope())

    assert _streamed_chunks(adapter) == [("半句",)]
    assert _sent_texts(adapter) == [BROKEN_STREAM_TEXT]


async def test_persisted_waiting_stage_does_not_emit_a_broken_stream_notice(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient([
        SseEvent(type="run.created", data={"run_id": "run-waiting"}),
        SseEvent(type="message.snapshot", data={"text": "请回复客户 ID"}),
        SseEvent(type="run.stage", data={"stage": "WAITING_INPUT"}),
    ])
    adapter = FakeChannelAdapter()

    await _pipeline(console, runtime, catalog=catalog).handle(adapter, make_envelope())

    assert _sent_texts(adapter) == []


class _RecordingOutboundSink:
    def __init__(self) -> None:
        self.commands: list[dict[str, Any]] = []

    async def enqueue(self, **kwargs: Any) -> Any:
        self.commands.append(kwargs)
        return uuid4()

    async def await_result(self, command_id: Any, *, timeout_sec: float) -> dict[str, str]:
        return {"status": "DELIVERED"}


class _BrokenReceiptSink(_RecordingOutboundSink):
    """回执入队失败开关：用来验证业务拒绝已确定时只重试回执、不重跑业务。"""

    broken = True

    async def enqueue(self, **kwargs: Any) -> Any:
        if kwargs.get("receipt") is True and self.broken:
            raise RuntimeError("delivery store down")
        return await super().enqueue(**kwargs)


class _RoutedAdapter(FakeChannelAdapter):
    def __init__(self, *, sink: _RecordingOutboundSink | None = None) -> None:
        super().__init__("WECOM")
        self.sink = sink or _RecordingOutboundSink()
        self.sessions: list[OutboundReplySession] = []

    def open_reply(self, route: DeliveryRouteInput, message_id: str) -> OutboundReplySession:
        session = OutboundReplySession(self.sink, route, message_id=message_id)
        self.sessions.append(session)
        return session


async def test_routed_waiting_input_leaves_stream_open_for_durable_question(
    catalog: MessageCatalog,
) -> None:
    """问题正文由持久投递替换同一条流；Gateway 不能抢先 finish，否则问题会被丢弃。"""
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient([
        SseEvent(type="run.created", data={"run_id": "run-question"}),
        SseEvent(type="message.delta", data={"delta": "半句"}),
        SseEvent(type="run.stage", data={"stage": "WAITING_INPUT"}),
    ])
    adapter = _RoutedAdapter()

    await _pipeline(console, runtime, catalog=catalog).handle(adapter, make_envelope())

    kinds = [command["kind"] for command in adapter.sink.commands]
    assert DeliveryKind.TERMINAL not in kinds
    assert adapter.sessions and adapter.sessions[0]._closed  # noqa: SLF001 - 断言本地会话已释放


async def test_run_failed_uses_catalog_error_code(tmp_path: Path) -> None:
    messages_file = tmp_path / "messages.yaml"
    messages_file.write_text(
        "codes:\n"
        '  "0":\n'
        "    http_status: 200\n"
        "    messages:\n"
        "      zh-CN: 成功\n"
        "      en-US: Success\n"
        "  COMMON_INTERNAL_ERROR:\n"
        "    http_status: 500\n"
        "    messages:\n"
        "      zh-CN: 系统内部错误\n"
        "      en-US: Internal server error\n"
        "  MODEL_UNAVAILABLE:\n"
        "    http_status: 503\n"
        "    messages:\n"
        "      zh-CN: 服务暂时繁忙，请稍后重试\n"
        "      en-US: The model is temporarily unavailable\n",
        encoding="utf-8",
    )
    custom_catalog = MessageCatalog(messages_file)
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(
        [
            SseEvent(type="run.created", data={"run_id": "run-1"}),
            SseEvent(type="run.failed", data={"status": "FAILED", "error_code": "MODEL_UNAVAILABLE"}),
        ]
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=custom_catalog)

    await pipeline.handle(adapter, make_envelope())

    # 机器人终态正文由持久投递链（Gateway 投递 API）按错误码渲染；Pipeline 不再发送。
    assert _sent_texts(adapter) == []


async def test_run_busy_error_envelope_replies_catalog_text(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    runtime.run_error = AppError(ErrorCode.RUN_BUSY)
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    accepted = await pipeline.handle(adapter, make_envelope())

    assert accepted is True, "已回复 RUN_BUSY 的消息必须消费，不能靠平台重投再处理一次"
    assert _sent_texts(adapter) == [
        "上一条还在处理，这条暂未处理。稍后回复可能和新问题无关；可稍后重发，或发 /stop 停止。"
    ]


async def test_run_busy_reply_failure_keeps_the_message_retryable(
    catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    runtime.run_error = AppError(ErrorCode.RUN_BUSY)
    adapter = _BrokenSendAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    accepted = await pipeline.handle(adapter, make_envelope())

    assert accepted is None, "RUN_BUSY 文案没发出去时必须保留重投资格"


async def test_human_input_invalid_consumes_the_message_after_clarify_reply(
    catalog: MessageCatalog,
) -> None:
    """E-01：等待中的严格问题收到普通文本，回执本身必须被消费（否则会重投到死信）。"""
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    runtime.run_error = AppError(
        ErrorCode.HUMAN_INPUT_INVALID,
        data={
            "question": "周末去公园还是看电影？（严格单选，只能选 1 或 2）",
            "options": [
                {"number": 1, "label": "去公园"},
                {"number": 2, "label": "看电影"},
            ],
            "allow_custom": False,
            "multi_select": False,
        },
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    accepted = await pipeline.handle(adapter, make_envelope())

    assert accepted is True
    assert _sent_texts(adapter) == [
        "我还在等你回答：周末去公园还是看电影？（严格单选，只能选 1 或 2）\n"
        "1. 去公园\n"
        "2. 看电影\n"
        "回复编号或选项内容；也可以直接说你的答案。\n"
        "发「/stop」可结束本次操作，然后继续提问。"
    ]


async def test_human_input_clarify_send_failure_keeps_the_message_retryable(
    catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    runtime.run_error = AppError(
        ErrorCode.HUMAN_INPUT_INVALID,
        data={
            "question": "周末去公园还是看电影？",
            "options": [{"number": 1, "label": "去公园"}],
        },
    )
    adapter = _BrokenSendAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    accepted = await pipeline.handle(adapter, make_envelope())

    assert accepted is None


async def test_error_with_rendered_message_uses_it_not_placeholder(catalog: MessageCatalog) -> None:
    """外部平台通道回执必须透传上游已渲染好的文案，不能重渲染 `{limit}` 原样发给用户。"""
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    # runtime 转发错误时带的是已渲染 msg（rendered_message），而非裸 code + 参数
    runtime.run_error = AppError(
        ErrorCode.ATTACHMENT_COUNT_EXCEEDED,
        rendered_message="一次最多接收 5 个附件，请分批重新发送；本次未处理",
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope())

    assert _sent_texts(adapter) == ["一次最多接收 5 个附件，请分批重新发送；本次未处理"]


async def test_console_resolve_failure_replies_internal_error(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_error = AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope())

    assert _sent_texts(adapter) == ["系统内部错误"]
    assert runtime.run_requests == []


async def test_duplicate_message_is_ignored(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient([])
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)
    envelope = make_envelope(message_id="dup-1")

    await pipeline.handle(adapter, envelope)
    await pipeline.handle(adapter, envelope)

    assert len(console.resolve_calls) == 1
    assert len(runtime.run_requests) == 1


async def test_dedupe_failure_degrades_to_at_least_once(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient([])
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog, dedupe=_BrokenDedupeStore())

    await pipeline.handle(adapter, make_envelope())

    assert len(runtime.run_requests) == 1


async def test_dedupe_key_uses_channel_and_message_id_with_ttl(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient([])
    adapter = FakeChannelAdapter()
    store = _RecordingDedupeStore()
    pipeline = _pipeline(console, runtime, catalog=catalog, dedupe=store)

    await pipeline.handle(adapter, make_envelope(message_id="msg-42"))

    # 占位在入口占（TTL 600s），受理之后才升级成终值 —— 键的形态与 TTL 两处一致
    assert store.calls == [("muad:im:dedupe:WECOM:msg-42", 600)]
    assert store.accepted == [("muad:im:dedupe:WECOM:msg-42", DEDUPE_VALUE, 600)]


async def test_null_dedupe_store_stays_at_least_once(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient([])
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog, dedupe=NullDedupeStore())
    envelope = make_envelope(message_id="null-1")

    await pipeline.handle(adapter, envelope)
    await pipeline.handle(adapter, envelope)

    assert len(runtime.run_requests) == 2


async def test_bind_success(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text="/bind ABC123"))

    assert _sent_texts(adapter) == ["绑定成功"]
    assert len(console.bind_calls) == 1
    assert console.bind_calls[0].bind_code == "ABC123"


async def test_bind_invalid_code(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.bind_error = AppError(ErrorCode.BIND_CODE_INVALID)
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text="/bind BAD"))

    assert _sent_texts(adapter) == ["绑定码无效"]


async def test_bind_expired_code(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.bind_error = AppError(ErrorCode.BIND_CODE_EXPIRED)
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text="/bind OLD"))

    assert _sent_texts(adapter) == ["绑定码已过期"]


class _LostBindReservation(InMemoryDedupeStore):
    async def mark(self, key: str, owner: str, value: str, ttl_sec: int) -> bool:
        return False


@pytest.mark.unit
@pytest.mark.parametrize("store", [NullDedupeStore, _BrokenDedupeStore, _LostBindReservation])
async def test_bind_rejection_does_not_reply_without_confirmed_dedupe(
    catalog: MessageCatalog, store: type[DedupeStore],
) -> None:
    console = FakeConsoleClient()
    console.bind_error = AppError(ErrorCode.BIND_CODE_EXPIRED)
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, FakeRuntimeClient(), catalog=catalog, dedupe=store())

    assert not await pipeline.handle(adapter, make_envelope(text="/bind OLD"))
    assert _sent_texts(adapter) == []


@pytest.mark.unit
async def test_bind_rejection_send_failure_keeps_business_terminal(
    catalog: MessageCatalog, caplog: pytest.LogCaptureFixture,
) -> None:
    console = FakeConsoleClient()
    console.bind_error = AppError(ErrorCode.BIND_CODE_INVALID)
    runtime = FakeRuntimeClient()
    dedupe = InMemoryDedupeStore()
    first = _pipeline(console, runtime, catalog=catalog, dedupe=dedupe)
    second = _pipeline(console, runtime, catalog=catalog, dedupe=dedupe)
    message = make_envelope(text="/bind BAD", message_id="bind-with-lost-reply")
    adapter = FakeChannelAdapter()

    assert await first.handle(_BrokenSendAdapter(), message)
    assert "channel_send_unavailable" in caplog.text
    assert await second.handle(adapter, message)
    assert len(console.bind_calls) == 1
    assert _sent_texts(adapter) == []

    console.bind_error = None
    assert await second.handle(adapter, make_envelope(text="/bind NEW", message_id="new-bind"))
    assert _sent_texts(adapter) == ["绑定成功"]


async def test_bind_without_code_shows_usage(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text="/bind"))

    assert _sent_texts(adapter) == ["用法：/bind <绑定码>"]
    assert console.bind_calls == []


async def test_stop_with_active_run_accepted(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text="/stop"))

    assert _sent_texts(adapter) == ["正在停止当前任务…"]
    assert runtime.cancel_calls == [
        (console.resolve_response.agent_id, console.resolve_response.platform_user_id)
    ]


async def test_command_receipts_follow_the_tenant_locale(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(
        console,
        runtime,
        catalog=catalog,
        settings_client=_LocaleSettingsClient("en-US"),
    )

    await pipeline.handle(adapter, make_envelope(text="/bind", message_id="en-bind"))
    await pipeline.handle(adapter, make_envelope(text="/stop", message_id="en-stop"))
    await pipeline.handle(adapter, make_envelope(text="/skills", message_id="en-skills"))

    assert _sent_texts(adapter) == [
        "Usage: /bind <binding-code>",
        "Stopping the current task…",
        "No skills are available.",
    ]


async def test_stop_without_active_run(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    runtime.cancel_error = AppError(ErrorCode.NO_ACTIVE_RUN)
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text="/stop"))

    assert _sent_texts(adapter) == ["当前没有执行中的任务"]


async def test_new_command_creates_conversation(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text="/new"))

    assert _sent_texts(adapter) == ["已创建新会话"]
    assert runtime.conversations == [
        (console.resolve_response.agent_id, console.resolve_response.platform_user_id)
    ]


async def test_skills_failure_replies_unavailable(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    console.skills_error = AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text="/skills"))

    assert _sent_texts(adapter) == ["技能列表暂不可用"]


async def test_skills_success_lists_effective_catalog(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    console.skills = [
        {
            "skill_id": str(uuid4()),
            "key": "policy-check",
            "name": "policy-check",
            "platform_label": "设备策略检查",
            "description": "检查客户设备策略",
        }
    ]
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text="/skills"))

    # 设计 §3.4.2：name/platform_label/description 都可见，且不含 SKILL.md 全文
    # 排版（2026-10-01 改善）：条数抬头 → 名称加粗独占一行 → 描述另起一行
    assert _sent_texts(adapter) == [
        "**可用技能（1）**\n\n**设备策略检查（policy-check）**\n检查客户设备策略"
    ]


async def test_skills_empty_catalog_reply(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope(text="/skills"))

    assert _sent_texts(adapter) == ["暂无可用技能"]


async def test_channel_adapter_failure_does_not_crash(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(
        [
            SseEvent(type="run.created", data={"run_id": "run-1"}),
            SseEvent(type="message.delta", data={"delta": "x"}),
            SseEvent(type="run.completed", data={"status": "COMPLETED", "final_text": "x"}),
        ]
    )
    adapter = _BrokenSendAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    await pipeline.handle(adapter, make_envelope())
    await pipeline.handle(adapter, make_envelope(text="/bind CODE"))

    assert len(runtime.run_requests) == 1


async def test_consume_loop_survives_handler_crash(catalog: MessageCatalog) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient([])
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)
    original_resolve = console.resolve
    calls = {"count": 0}

    async def flaky_resolve(
        request: ChannelResolveRequest,
        tenant_id: str,
    ) -> ChannelResolveResponse:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("boom")
        return await original_resolve(request, tenant_id)

    console.resolve = flaky_resolve  # type: ignore[method-assign]
    consume_task = asyncio.create_task(pipeline.consume(adapter))
    try:
        await adapter.push(make_envelope("第一条", message_id="m-1"))
        await adapter.push(make_envelope("第二条", message_id="m-2"))
        for _ in range(100):
            if runtime.run_requests:
                break
            await asyncio.sleep(0.01)
    finally:
        consume_task.cancel()
        with suppress(asyncio.CancelledError):
            await consume_task

    assert len(runtime.run_requests) == 1
    assert runtime.run_requests[0].message.id == "m-2"


class _OrderedAdapter(FakeChannelAdapter):
    """非状态能力渠道（设计 §3.2「保留原回复路径」）：把出站动作记进**同一条时间线**。"""

    def __init__(self) -> None:
        super().__init__()
        self.actions: list[str] = []

    async def stream(self, route: DeliveryRouteInput, chunks) -> None:  # type: ignore[no-untyped-def]
        self.actions.append("stream:" + "".join([chunk async for chunk in chunks]))

    async def send(self, route: DeliveryRouteInput, message: DeliveryMessage) -> None:
        self.actions.append("text:" + message.text)

    async def finish_stream(self, route: DeliveryRouteInput) -> None:
        self.actions.append("finish")


class _MidStreamFailingRuntime(FakeRuntimeClient):
    """先产出正文再以 AppError 中断——真实网关遇到的是**运行中**失败，不是建 Run 就失败。"""

    def __init__(self, events: list[SseEvent], error: AppError) -> None:
        super().__init__(events)
        self._failure = error

    async def create_run(
        self,
        request,  # type: ignore[no-untyped-def]
        *,
        tenant_id: str,
        trace_id: str = "",
        idempotency_key: str | None = None,
        on_admitted: Callable[[str], Awaitable[None]] | None = None,
        replay_only: bool = False,
        on_sending: Callable[[], None] | None = None,
    ):
        self.run_requests.append(request)
        if on_admitted is not None:
            await on_admitted(self._run_id())
        for event in self.events:
            yield event
        raise self._failure


async def test_app_error_keeps_partial_body_before_the_error_text(catalog: MessageCatalog) -> None:
    """流内错误按断流处理：正文尾段先落、流先收尾，随后给"重发"文案。

    等待期断流不是取消：Run 已受理（run_id 已到），先按已确认 seq 重连；本管道关闭重连
    （attempts=0）时才就地报"服务暂时中断"。顺序仍是：正文尾段 → 收尾 → 错误文案。
    """
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = _MidStreamFailingRuntime(
        [
            SseEvent(type="run.created", data={"run_id": "run-1"}),
            SseEvent(type="message.delta", data={"delta": "半句"}),
        ],
        AppError(ErrorCode.RUN_BUSY),
    )
    adapter = _OrderedAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog, delta_flush_interval_sec=1000.0)

    await pipeline.handle(adapter, make_envelope())

    assert adapter.actions == [
        "stream:半句",
        "finish",
        "text:服务暂时中断，请重发消息",
    ]



async def test_dependency_failure_before_acceptance_keeps_the_message_retryable(
    catalog: MessageCatalog,
) -> None:
    """受理**之前**的依赖故障不得把消息标成"处理过了"（2026-10-06）。

    原实现是"看一眼就写 10 分钟去重键"，而它发生在设置获取、授权解析、附件落盘、Runtime 受理
    **之前**：设置源一抖，这条消息就被永久标记成处理过，平台重投直接被去重跳过 —— 用户既没有
    Run，也收不到任何反馈（实测 `runtime_submissions=0`、`user_feedback=0`，键 TTL 还剩 600 秒）。
    """

    class _FailingSettings:
        async def fetch_snapshot(self, **kwargs: Any) -> Any:
            raise AppError(str(ErrorCode.COMMON_INTERNAL_ERROR))

    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient([])
    adapter = FakeChannelAdapter()
    store = InMemoryDedupeStore()
    pipeline = _pipeline(
        console, runtime, catalog=catalog, dedupe=store, settings_client=_FailingSettings()
    )
    envelope = make_envelope(message_id="transient")

    accepted = await pipeline.handle(adapter, envelope)

    assert accepted is False, "受理前的依赖故障必须保持可重投"
    assert runtime.run_requests == []
    assert _sent_texts(adapter), "依赖故障也必须让用户看见（此前只落一条 unexpected 日志）"

    # 依赖恢复后重投同一条消息：必须能真正被处理（占位已被释放）
    pipeline._settings_client = NullPlatformSettingsClient()  # noqa: SLF001 - 模拟依赖恢复
    await pipeline.handle(adapter, envelope)
    assert len(runtime.run_requests) == 1, "受理前的失败不该让重投被去重跳过"
    assert store is not None  # 键最终落成"已受理"
    value = await store.get_value("muad:im:dedupe:WECOM:transient")
    assert value is not None and value != "in-flight:"


async def test_idle_tick_flushes_the_buffered_delta(catalog: MessageCatalog) -> None:
    """正文不能"等下一条增量"才出去（2026-10-06）。

    实测：只收到一个 delta 后保持 SSE 打开 1.2 秒（合并窗口 50ms）、期间经历多次真实 tick，
    客户端**一个正文帧都没收到** —— tick 只更新了计时状态，从没冲过正文缓冲。模型一思考、
    一跑工具，用户的等待就变成了"什么都没发生"。
    """
    gate = asyncio.Event()
    buffered = asyncio.Event()

    class _GatedRuntime(FakeRuntimeClient):
        async def create_run(
            self,
            request: Any,
            *,
            tenant_id: str,
            trace_id: str = "",
            idempotency_key: str | None = None,
            on_admitted: Callable[[str], Awaitable[None]] | None = None,
            replay_only: bool = False,
            on_sending: Callable[[], None] | None = None,
        ) -> AsyncIterator[SseEvent]:
            if on_sending is not None:
                on_sending()
            self.run_requests.append(request)
            if on_admitted is not None:
                await on_admitted("run-idle")
            yield SseEvent("run.created", {"run_id": "run-idle"})
            yield SseEvent("message.delta", {"delta": "缓冲的正文"})
            buffered.set()
            await gate.wait()
            yield SseEvent("run.completed", {"status": "COMPLETED", "final_text": "缓冲的正文"})

    runtime = _GatedRuntime()
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)
    task = asyncio.create_task(pipeline.handle(adapter, make_envelope(message_id="idle-delta")))
    try:
        await buffered.wait()
        deadline = asyncio.get_running_loop().time() + 5.0
        while not adapter.streamed and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        assert adapter.streamed, "静默期间正文必须已经出去（否则要等下一条模型增量）"
        assert "缓冲的正文" in adapter.streamed[0][1]
    finally:
        gate.set()
        if not task.done():
            await asyncio.wait_for(task, timeout=5.0)


class _ReceiptStore(InMemoryDedupeStore):
    unavailable = False

    async def get_value(self, key: str) -> str | None:
        if self.unavailable:
            raise DedupeStoreError("read unavailable")
        return await super().get_value(key)


@pytest.mark.parametrize("read_unavailable", [False, True])
async def test_reclaimed_receipt_replays_original_admission_key(
    catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch, read_unavailable: bool,
) -> None:
    from muad_im_gateway.channels import routed

    monkeypatch.setattr(routed, "FINISH_ATTEMPTS", 1)
    now = 0.0

    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    runtime.run_error = AppError(ErrorCode.RUN_BUSY)
    adapter = _RoutedAdapter(sink=_BrokenReceiptSink())
    store = _ReceiptStore(clock=lambda: now)
    pipeline = _pipeline(console, runtime, catalog=catalog, dedupe=store)
    redis = AsyncMock()
    registry = ChannelRegistry()
    registry.register(adapter)
    consumer = InboundStreamConsumer(
        redis, registry=registry, pipeline=pipeline, shards=1, max_inflight=1,
    )
    event = InboundEvent(
        event_id=uuid4(), channel=adapter.name, tenant_id="tenant-1", bot_id="bot-1",
        external_message_id="receipt-reclaim", external_user_id="user-1",
        text="请处理", received_at=datetime.now(UTC),
    )
    redis.mget.return_value = ["owner", "1"]
    shard = Shard("inbound", "owner", "1-0", "", False)
    entry = _Delivery(Entry(shard, "1-0", {"event": event.model_dump_json()}, True))
    await consumer._process(entry)
    redis.eval.assert_not_awaited()
    adapter.sink.broken = False
    if read_unavailable:
        store.unavailable = True
        for attempt in range(MAX_ATTEMPTS + 1):
            now = float(attempt + 1)
            await consumer._process(entry)
        assert runtime.run_keys == [event.external_message_id]
        redis.eval.assert_not_awaited()
        redis.xadd.assert_not_awaited()

    store.unavailable = False
    now = DEDUPE_TTL_SEC + 1
    await consumer._process(entry)
    redis.eval.assert_awaited_once()
    assert redis.eval.await_args.args[-2:] == ("im-ingress", "1-0")
    assert runtime.run_keys == [event.external_message_id] * 2
    receipts = [command for command in adapter.sink.commands if command.get("receipt")]
    assert len(receipts) == 1
    assert receipts[0]["delivery_key"] == f"gateway:error:{event.external_message_id}"


async def test_run_busy_receipt_is_persisted_terminally_with_a_stable_delivery_key(
    catalog: MessageCatalog,
) -> None:
    """业务拒绝已确定：终态回执入队即 ACK，Connector 重试/去重，不回跑原消息。"""
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient()
    runtime.run_error = AppError(ErrorCode.RUN_BUSY)
    adapter = _RoutedAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)
    envelope = make_envelope(message_id="busy-receipt-1")

    accepted = await pipeline.handle(adapter, envelope)

    assert accepted is True
    assert adapter.sink.commands, "RUN_BUSY 回执必须入队"
    command = adapter.sink.commands[-1]
    assert command["kind"] is DeliveryKind.TERMINAL
    assert command["receipt"] is True
    assert command["delivery_key"] == "gateway:error:busy-receipt-1"
    assert command["text"].startswith("上一条还在处理")

    calls = len(runtime.run_requests)
    await pipeline.handle(adapter, envelope)
    assert len(runtime.run_requests) == calls, "已 ACK 的同一条消息不能再次执行"


async def test_english_busy_and_settings_failure_feedback(catalog: MessageCatalog) -> None:
    class InterruptibleSettings(_LocaleSettingsClient):
        unavailable = False

        async def fetch_snapshot(self, **kwargs: Any) -> PlatformSettingsSnapshot:
            if self.unavailable:
                raise AppError(str(ErrorCode.COMMON_INTERNAL_ERROR))
            return await super().fetch_snapshot(**kwargs)

    settings = InterruptibleSettings("en-US")
    pipeline = _pipeline(FakeConsoleClient(), FakeRuntimeClient(), catalog=catalog, settings_client=settings)
    adapter = FakeChannelAdapter()
    await pipeline._refuse_overloaded(adapter, make_envelope())
    assert _sent_texts(adapter) == [catalog.message("CHANNEL_BUSY", "en-US")]
    settings.unavailable = True
    await pipeline.handle(adapter, make_envelope())
    assert _sent_texts(adapter)[-1] == catalog.message(str(ErrorCode.COMMON_INTERNAL_ERROR), "en-US")


def _reply_route(bot_id: str, user_id: str) -> DeliveryRouteInput:
    return DeliveryRouteInput(
        channel="WECOM", bot_id=bot_id, external_user_id=user_id,
        external_conversation_id="chat-1",
    )


async def test_reply_once_delivery_identity_is_isolated_per_bot_and_target() -> None:
    sink = _RecordingOutboundSink()
    route_a = _reply_route("bot-a", "user-a")
    route_b = _reply_route("bot-b", "user-b")
    session_a = OutboundReplySession(sink, route_a, message_id="same-message-id")
    session_b = OutboundReplySession(sink, route_b, message_id="same-message-id")
    await session_a.reply_once("hello")
    await session_b.reply_once("hello")
    assert len(sink.commands) == 2
    first, second = sink.commands
    assert first["delivery_key"] != second["delivery_key"]
    assert first["target_key"] == delivery_target_key(route_a)
    assert second["target_key"] == delivery_target_key(route_b)
    assert first["target_key"] != second["target_key"]
    assert message_stream_id("bot-a", "same-message-id") in first["delivery_key"]
    assert message_stream_id("bot-b", "same-message-id") in second["delivery_key"]


async def test_reply_once_retry_reuses_key_and_confirmed_same_text_gets_new_key() -> None:
    route = _reply_route("bot-a", "user-a")

    class _SequenceSink(_RecordingOutboundSink):
        def __init__(self, outcomes: list[dict[str, str] | None]) -> None:
            super().__init__()
            self._outcomes = list(outcomes)

        async def await_result(self, command_id: Any, *, timeout_sec: float) -> Any:
            return self._outcomes.pop(0)

    sink = _SequenceSink([None, {"status": "DELIVERED"}, {"status": "DELIVERED"}])
    session = OutboundReplySession(sink, route, message_id="m-retry")
    with pytest.raises(ChannelAdapterUnavailable):
        await session.reply_once("test")
    await session.reply_once("test")
    await session.reply_once("test")
    assert len(sink.commands) == 3
    keys = [command["delivery_key"] for command in sink.commands]
    assert keys[0] == keys[1], "确认丢失后的同一回复重试必须沿用原交付身份"
    assert keys[2] != keys[1], "已确认后的第二次相同正文是独立回复"
    assert all(command["target_key"] == delivery_target_key(route) for command in sink.commands)


async def test_reply_once_rebuilt_session_reuses_same_business_identity() -> None:
    route = _reply_route("bot-a", "user-a")

    class _FailThenSucceedSink(_RecordingOutboundSink):
        def __init__(self, outcome: dict[str, str] | None) -> None:
            super().__init__()
            self._outcome = outcome

        async def await_result(self, command_id: Any, *, timeout_sec: float) -> Any:
            return self._outcome

    first_sink = _FailThenSucceedSink(None)
    first = OutboundReplySession(first_sink, route, message_id="m-rebuild")
    with pytest.raises(ChannelAdapterUnavailable):
        await first.reply_once("test")
    second_sink = _FailThenSucceedSink({"status": "DELIVERED"})
    second = OutboundReplySession(second_sink, route, message_id="m-rebuild")
    await second.reply_once("test")
    assert first_sink.commands[0]["delivery_key"] == second_sink.commands[0]["delivery_key"]


async def test_reply_once_cancelled_wait_reuses_delivery_key() -> None:
    route = _reply_route("bot-a", "user-a")

    class _CancelledWaitSink(_RecordingOutboundSink):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.block_first = True

        async def await_result(self, command_id: Any, *, timeout_sec: float) -> Any:
            if self.block_first:
                self.block_first = False
                self.started.set()
                await asyncio.Event().wait()
            return {"status": "DELIVERED"}

    sink = _CancelledWaitSink()
    session = OutboundReplySession(sink, route, message_id="m-cancel")
    task = asyncio.create_task(session.reply_once("test"))
    await sink.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await session.reply_once("test")
    assert len(sink.commands) == 2
    assert sink.commands[0]["delivery_key"] == sink.commands[1]["delivery_key"]


@pytest.mark.parametrize("text", ["消息", "/stop"])
async def test_unknown_admission_rechecks_owner_before_reply(catalog: MessageCatalog, text: str) -> None:
    console, runtime = FakeConsoleClient(), FakeRuntimeClient()
    pipeline = _pipeline(console, runtime, catalog=catalog)
    adapter, envelope = FakeChannelAdapter(), make_envelope(text)
    seen = await pipeline._reserve_seen(envelope, False)
    assert seen is not None
    await pipeline._defer_admission(seen)
    console.resolve_error = AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    assert await pipeline.handle(adapter, envelope) is None
    assert not _sent_texts(adapter)
    console.resolve_error = None
    console.resolve_response = resolved_response(authorized=False)
    result = await pipeline.handle(adapter, envelope)
    if text == "/stop":
        assert result is True
        assert _sent_texts(adapter) == ["当前账号未获得该智能体使用权限"]
    else:
        assert result is None and not _sent_texts(adapter)
    assert len(console.resolve_calls) == 2
    assert not runtime.run_requests and not runtime.cancel_calls


async def test_stop_reclaim_unknown_and_reply_failure_preserve_original_command(
    catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    console, runtime = FakeConsoleClient(), FakeRuntimeClient()
    console.resolve_response = resolved_response()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)
    envelope = make_envelope(" /stop ")
    runtime.cancel_error = AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    assert await pipeline.handle_stream_event(adapter, envelope) is None
    assert not runtime.stop_commands[0].verify_only and not _sent_texts(adapter)
    runtime.cancel_error = None
    monkeypatch.setattr(adapter, "send", AsyncMock(side_effect=ChannelAdapterUnavailable("down")))
    assert await pipeline.handle_stream_event(adapter, envelope) is True
    assert runtime.stop_commands[1].verify_only
    assert runtime.stop_commands[0].key("tenant-1") == runtime.stop_commands[1].key("tenant-1")
    assert await pipeline.handle_stream_event(adapter, envelope, reclaimed=True) is True
    assert len(runtime.cancel_calls) == 2
    other = envelope.model_copy(update={"bot_id": "bot-2"})
    assert await pipeline.handle_stream_event(adapter, other, reclaimed=True) is True
    assert runtime.stop_commands[-1].verify_only and len(runtime.cancel_calls) == 3
    console.resolve_response = console.resolve_response.model_copy(update={"authorized": False})
    denied = make_envelope("/stop", message_id="denied")
    await pipeline.handle_stream_event(adapter, denied, reclaimed=True)
    assert len(runtime.cancel_calls) == 3


async def test_route_lock_keeps_waiters_and_reclaims_idle_sources(catalog: MessageCatalog) -> None:
    import gc

    pipeline = _pipeline(FakeConsoleClient(), FakeRuntimeClient(), catalog=catalog)
    envelope = make_envelope()
    lock = pipeline._route_lock(envelope)
    await lock.acquire()
    waiter = asyncio.create_task(pipeline._route_lock(envelope).acquire())
    await asyncio.sleep(0)
    assert pipeline._route_lock(envelope) is lock
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert pipeline._route_lock(envelope) is lock
    lock.release()
    del lock, waiter
    for i in range(10_000):
        async with pipeline._route_lock(make_envelope(external_user_id=str(i))):
            assert len(pipeline._route_locks) <= 2
    await asyncio.sleep(0)
    gc.collect()
    assert not pipeline._route_locks
