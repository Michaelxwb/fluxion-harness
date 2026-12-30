"""TASK-006（functional）：Gateway 等待态、SSE 断流重连与终态主动投递。

真实边界：生产 `InboundPipeline` + 生产 `ExecutionProgress`/`StreamRenderer`/SSE 解析；
Runtime 以带 canonical seq 的事件源替身模拟"等待 → 断流 → 按 `after_seq` 重连"，
断言不重复 POST、不重置预算、终态只出一次。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

import pytest
from fakes import FakeConsoleClient, FakeRuntimeClient, make_envelope, resolved_response
from muad_api.catalog import MessageCatalog
from muad_contracts import DeliveryRouteInput, RunRequest
from muad_im_gateway.application.inbound import InboundPipeline
from muad_im_gateway.application.progress import ExecutionProgress, ProgressPhase
from muad_im_gateway.application.sse import SseEvent, iter_sse_events
from muad_im_gateway.channels.base import ChannelAdapterUnavailable
from muad_im_gateway.channels.fake import FakeChannelAdapter
from muad_im_gateway.infrastructure.dedupe import InMemoryDedupeStore
from test_inbound import _LocaleSettingsClient

WAITING_TEXT = "等待任务结果"
BROKEN_STREAM_TEXT = "服务暂时中断，请重发消息"


class RecordingSession:
    """回复会话替身：记录状态/正文/收尾，可注入单个写入失败。"""

    def __init__(self, *, fail_stream: bool = False, fail_finish: bool = False) -> None:
        self.statuses: list[str] = []
        self.streamed: list[str] = []
        self.texts: list[str] = []
        self.finished = 0
        self.bound_run: str | None = None
        self.fail_stream = fail_stream
        self.fail_finish = fail_finish
        self._closed = False

    def bind_run(self, run_id: str) -> None:
        self.bound_run = run_id

    async def update_status(self, text: str, *, force: bool = False) -> None:
        self.statuses.append(text)

    async def stream(self, text: str) -> None:
        if self.fail_stream:
            raise ChannelAdapterUnavailable("stream gone")
        self.streamed.append(text)

    async def send(self, text: str) -> None:
        self.texts.append(text)

    async def reply_once(self, text: str) -> None:
        self.texts.append(text)

    async def finish(self) -> None:
        if self.fail_finish:
            raise ChannelAdapterUnavailable("finish gone")
        if not self._closed:  # 真实会话的终帧是幂等的
            self._closed = True
            self.finished += 1


class SessionAdapter(FakeChannelAdapter):
    """实现可选回复会话能力的渠道。"""

    def __init__(self, session: RecordingSession) -> None:
        super().__init__()
        self.session = session
        self.opened: list[str] = []

    def open_reply(self, route: DeliveryRouteInput, message_id: str) -> RecordingSession:
        self.opened.append(message_id)
        return self.session


class ExpiredSessionAdapter(FakeChannelAdapter):
    """声明了回复会话能力、但本条消息的回调已过期（开不出会话）。"""

    def open_reply(self, route: DeliveryRouteInput, message_id: str) -> RecordingSession:
        raise ChannelAdapterUnavailable("inbound callback context expired")


def _pipeline(
    catalog: MessageCatalog,
    runtime: FakeRuntimeClient,
    *,
    dedupe: InMemoryDedupeStore | None = None,
    attempts: int = 0,
    entry_locale: str | None = None,
    tenant_id: str = "tenant-waiting",
    flush_interval: float = 0.0,
) -> InboundPipeline:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    return InboundPipeline(
        dedupe=dedupe if dedupe is not None else InMemoryDedupeStore(),
        console=console,
        runtime=runtime,
        catalog=catalog,
        tenant_id=tenant_id,
        settings_client=_LocaleSettingsClient(entry_locale) if entry_locale else None,
        delta_flush_interval_sec=flush_interval,
        runtime_reconnect_attempts=attempts,
        runtime_reconnect_delay_sec=0.0,
    )


async def _wait_until(predicate: Any, *, what: str, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(what)


def test_waiting_tool_pauses_elapsed_and_resumed_starts_new_segment() -> None:
    """run.waiting 停本段计时、不伪造活动；run.resumed 开新段；总耗时按起止另算。"""
    now = [100.0]
    state = ExecutionProgress(clock=lambda: now[0])
    state.apply(SseEvent("run.created", {}))
    now[0] += 3.4
    state.apply(SseEvent("model.started", {}))
    assert state.phase is ProgressPhase.THINKING
    now[0] += 1.2
    state.apply(SseEvent("run.waiting_tool", {"status": "WAITING_TOOL"}))
    assert state.phase is ProgressPhase.WAITING_TOOL
    assert state.active, "等待不是终态：状态展示仍活着"
    assert state.elapsed_seconds == 4

    now[0] += 3600  # 等了一小时
    assert state.elapsed_seconds == 4, "等待空档不得计入执行计时"
    assert state.total_seconds == 3604, "总耗时按起止另算（含等待）"

    state.apply(SseEvent("run.resumed", {"execution_epoch": 2}))
    assert state.phase is ProgressPhase.THINKING
    now[0] += 2.0
    assert state.elapsed_seconds == 6, "接续后的新执行段继续累计"
    state.apply(SseEvent("run.completed", {"status": "COMPLETED", "final_text": "ok"}))
    now[0] += 100
    assert state.elapsed_seconds == 6
    assert state.total_seconds == 3606
    assert not state.active


async def test_sse_parser_keeps_waiting_and_async_metadata_event_types() -> None:
    """等待/接续与异步工具轮廓是已知事件：解析器不得静默丢弃（否则 seq 断档、重连失准）。"""
    steps = [
        "tool.submission_pending",
        "tool.submitted",
        "tool.result.received",
        "run.waiting_tool",
        "tool.result",
        "run.resumed",
    ]
    raw = "".join(
        "event: {type}\ndata: {payload}\n\n".format(
            type=event_type,
            payload=json.dumps(
                {
                    "run_id": "run-1",
                    "seq": index,
                    "timestamp": "2026-10-08T00:00:00+00:00",
                    "type": event_type,
                    "data": {},
                }
            ),
        )
        for index, event_type in enumerate(steps, start=1)
    )

    async def chunks():  # type: ignore[no-untyped-def]
        yield raw

    events = [event async for event in iter_sse_events(chunks())]
    assert [event.type for event in events] == steps
    assert [event.seq for event in events] == [1, 2, 3, 4, 5, 6]


async def test_waiting_keeps_reply_open_and_resume_streams_final_answer_once(
    catalog: MessageCatalog,
) -> None:
    release = asyncio.Event()

    class WaitingRuntime(FakeRuntimeClient):
        async def create_run(
            self,
            request: RunRequest, *, tenant_id: str,
            trace_id: str = "",
            idempotency_key: str | None = None,
            on_admitted: Callable[[str], Awaitable[None]] | None = None,
            replay_only: bool = False,
            on_sending: Callable[[], None] | None = None,
        ):
            self.run_requests.append(request)
            if on_admitted is not None:
                await on_admitted("run-wait")
            yield SseEvent("run.created", {"run_id": "run-wait"}, seq=1)
            yield SseEvent("model.started", {}, seq=2)
            yield SseEvent("tool.started", {"tool_call_id": "c1"}, seq=3)
            yield SseEvent("run.waiting_tool", {"status": "WAITING_TOOL"}, seq=4)
            await release.wait()
            yield SseEvent("run.resumed", {"execution_epoch": 2}, seq=5)
            yield SseEvent("message.delta", {"delta": "最终"}, seq=6)
            yield SseEvent("run.completed", {"status": "COMPLETED", "final_text": "最终答案"}, seq=7)

    session = RecordingSession()
    adapter = SessionAdapter(session)
    pipeline = _pipeline(catalog, WaitingRuntime())
    task = asyncio.create_task(pipeline.handle(adapter, make_envelope("检查任务")))
    try:
        await _wait_until(
            lambda: any(WAITING_TEXT in status for status in session.statuses),
            what="等待态未呈现（状态帧缺失）",
        )
        assert session.finished == 0, "等待阶段不得发完成帧"
        assert session.streamed == [], "等待阶段不得输出正文"
        assert session.bound_run == "run-wait"
        release.set()
        assert await asyncio.wait_for(task, timeout=5.0) is True
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    assert session.finished == 1, "终态只收尾一次"
    assert session.texts == []
    assert "".join(session.streamed).endswith("最终")


async def test_broken_stream_reconnects_from_confirmed_seq_without_creating_run(
    catalog: MessageCatalog,
) -> None:
    class DroppingRuntime(FakeRuntimeClient):
        async def create_run(
            self,
            request: RunRequest, *, tenant_id: str,
            trace_id: str = "",
            idempotency_key: str | None = None,
            on_admitted: Callable[[str], Awaitable[None]] | None = None,
            replay_only: bool = False,
            on_sending: Callable[[], None] | None = None,
        ):
            self.run_requests.append(request)
            if on_admitted is not None:
                await on_admitted("run-drop")
            yield SseEvent("run.created", {"run_id": "run-drop"}, seq=1)
            yield SseEvent("model.started", {}, seq=2)
            yield SseEvent("run.waiting_tool", {"status": "WAITING_TOOL"}, seq=3)
            # 等待期 socket 断开：流在这里结束（非终态、非等待输入）

    runtime = DroppingRuntime()
    runtime.reconnect_events = [
        SseEvent("run.resumed", {"execution_epoch": 2}, seq=4),
        SseEvent("message.delta", {"delta": "恢复答案"}, seq=5),
        SseEvent("run.completed", {"status": "COMPLETED", "final_text": "恢复答案"}, seq=6),
    ]
    session = RecordingSession()
    adapter = SessionAdapter(session)
    pipeline = _pipeline(catalog, runtime, attempts=2)

    assert await pipeline.handle(adapter, make_envelope("断流任务")) is True
    assert runtime.open_calls == [("run-drop", 3)], "重连必须从最后**已确认**的 seq 之后回放"
    assert len(runtime.run_requests) == 1, "重连不得重复 POST 创建 Run"
    assert session.finished == 1
    assert "恢复答案" in "".join(session.streamed)


@pytest.mark.unit
@pytest.mark.parametrize("cut", [1, 2])
@pytest.mark.parametrize(
    "entry, decided, thinking, waiting, broken",
    [
        ("en-US", "zh-CN", "思考中", WAITING_TEXT, BROKEN_STREAM_TEXT),
        (
            "zh-CN", "en-US", "Thinking", "Waiting for task result",
            "The service was interrupted. Please resend your message.",
        ),
    ],
)
async def test_reply_locale_survives_reconnect_and_tool_resume(
    catalog: MessageCatalog, cut: int, entry: str, decided: str,
    thinking: str, waiting: str, broken: str,
) -> None:
    events = [
        SseEvent("run.created", {}, run_id="same", seq=1),
        SseEvent("run.reply_locale", {"reply_locale": decided}, run_id="same", seq=2),
    ]
    runtime = FakeRuntimeClient(events[:cut])
    runtime.reconnect_events = [
        *events[cut:],
        events[1],
        SseEvent("run.reply_locale", {"reply_locale": entry}, run_id="same", seq=3),
        SseEvent("model.started", {"reply_locale": entry}, seq=4),
        SseEvent("tool.started", {"tool_call_id": "c1"}, seq=5),
        SseEvent("run.waiting_tool", {}, seq=6),
        SseEvent("run.resumed", {}, seq=7),
        SseEvent("message.delta", {"delta": "File: "}, seq=8),
        SseEvent("message.delta", {"delta": "客户甲.xlsx"}, seq=9),
    ]
    session = RecordingSession()
    pipeline = _pipeline(catalog, runtime, attempts=1, entry_locale=entry)
    assert await pipeline.handle(SessionAdapter(session), make_envelope("3"))
    assert runtime.open_calls == [("same", cut)]
    assert len(runtime.run_requests) == 1
    assert thinking in session.statuses[2] and waiting in session.statuses[4]
    assert len(session.statuses) == 7  # 两次准备、思考、执行、等待、接续、失败
    assert session.streamed == ["File: ", "客户甲.xlsx"]
    assert session.texts == [broken]


@pytest.mark.unit
@pytest.mark.parametrize("decided", [False, True])
async def test_only_first_valid_bound_locale_drives_model_free_receipts(
    catalog: MessageCatalog, decided: bool,
) -> None:
    zh: dict[str, Any] = {"reply_locale": "zh-CN"}
    events = [
        SseEvent("run.created", zh, run_id="same", seq=1),
        SseEvent("run.reply_locale", zh, run_id="foreign", seq=99),
        SseEvent("run.reply_locale", zh, seq=98),
        SseEvent("run.reply_locale", zh, run_id="same", seq=1),
    ]
    if decided:
        events.append(SseEvent("run.reply_locale", zh, run_id="same", seq=2))
    invalid: list[dict[str, Any]] = [
        {}, {"reply_locale": ""}, {"reply_locale": "fr-FR"}, {"reply_locale": None}
    ]
    events.extend(
        SseEvent("run.reply_locale", data, run_id="same", seq=seq)
        for seq, data in enumerate(invalid, start=3)
    )
    events.append(SseEvent("task.accepted", zh, run_id="same", seq=7))
    session = RecordingSession()
    pipeline = _pipeline(catalog, FakeRuntimeClient(events), entry_locale="en-US")
    assert await pipeline.handle(SessionAdapter(session), make_envelope("3"))
    expected = (
        "任务已受理，完成后会通知你" if decided
        else "Task accepted. You will be notified when it finishes."
    )
    assert session.texts == [expected]
    assert session.streamed == []


@pytest.mark.unit
async def test_parallel_tenants_and_followups_do_not_share_language_or_drop_buffered_deltas(
    catalog: MessageCatalog,
) -> None:
    async def submit_twice(tenant: str, entry: str, first: str) -> list[str]:
        runtime = FakeRuntimeClient()
        pipeline = _pipeline(
            catalog, runtime, entry_locale=entry, tenant_id=tenant, flush_interval=60,
        )
        receipts = []
        for offset, locale in ((0, first), (5, entry)):
            runtime.events = [
                SseEvent("run.created", {}, run_id="same", seq=offset + 1),
                SseEvent("message.delta", {"delta": "客户甲"}, seq=offset + 2),
                SseEvent("run.reply_locale", {"reply_locale": locale}, "same", offset + 3),
                SseEvent("message.delta", {"delta": " - OK"}, seq=offset + 4),
                SseEvent("task.accepted", {}, seq=offset + 5),
            ]
            session = RecordingSession()
            envelope = make_envelope("3", message_id=f"msg-{offset}")
            assert await pipeline.handle(SessionAdapter(session), envelope)
            assert session.streamed == ["客户甲 - OK"]
            receipts.extend(session.texts)
        assert runtime.run_keys == ["msg-0", "msg-5"]
        return receipts

    en = "Task accepted. You will be notified when it finishes."
    zh = "任务已受理，完成后会通知你"
    assert await asyncio.gather(
        submit_twice("tenant-a", "en-US", "zh-CN"),
        submit_twice("tenant-b", "zh-CN", "en-US"),
    ) == [[zh, en], [en, zh]]


async def test_reconnect_exhaustion_reports_broken_stream_once(catalog: MessageCatalog) -> None:
    runtime = FakeRuntimeClient(
        [
            SseEvent("run.created", {"run_id": "run-x"}, seq=1),
            SseEvent("message.delta", {"delta": "半句"}, seq=2),
        ]
    )
    session = RecordingSession()
    adapter = SessionAdapter(session)
    pipeline = _pipeline(catalog, runtime, attempts=2)

    assert await pipeline.handle(adapter, make_envelope("断流")) is True
    assert [call[0] for call in runtime.open_calls] == ["run-x", "run-x"]
    assert session.texts.count(BROKEN_STREAM_TEXT) == 1
    assert session.finished == 1


async def test_lost_reply_session_leaves_terminal_to_the_pump(
    catalog: MessageCatalog,
) -> None:
    """回复会话失效不再由 Gateway 主动兜底：终态只由持久投递泵发送。"""
    runtime = FakeRuntimeClient(
        [
            SseEvent("run.created", {"run_id": "run-final"}, seq=1),
            SseEvent("message.delta", {"delta": "半句"}, seq=2),
            SseEvent("run.completed", {"status": "COMPLETED", "final_text": "完整答案"}, seq=3),
        ]
    )
    session = RecordingSession(fail_stream=True)
    adapter = SessionAdapter(session)
    pipeline = _pipeline(catalog, runtime)

    assert await pipeline.handle(adapter, make_envelope("兜底")) is True
    # Gateway 不再主动发送终态、不占投递键；持久投递泵按稳定键负责唯一一次真实发送。
    assert adapter.sent_active == ()


async def test_expired_reply_session_leaves_terminal_to_the_pump(
    catalog: MessageCatalog,
) -> None:
    """回调过期同样不触发 Gateway 主动投递：终态交给持久投递链。"""
    runtime = FakeRuntimeClient(
        [
            SseEvent("run.created", {"run_id": "run-expired"}, seq=1),
            SseEvent("message.delta", {"delta": "半句"}, seq=2),
            SseEvent("run.completed", {"status": "COMPLETED", "final_text": "过期答案"}, seq=3),
        ]
    )
    adapter = ExpiredSessionAdapter()
    dedupe = InMemoryDedupeStore()
    pipeline = _pipeline(catalog, runtime, dedupe=dedupe)

    assert await pipeline.handle(adapter, make_envelope("过期")) is True
    assert adapter.sent_active == ()
    assert adapter.streamed == () and adapter.sent == ()
