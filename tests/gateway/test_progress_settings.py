"""B-03：IM 展示节拍由平台设置提供，回复生命周期内固定（ADR-04）。

不得 Mock 的真实边界：**真实 Gateway 回复生命周期取值函数**（`resolve_reply_settings`，
走真实 `parse_platform_settings`，下界 `ge=1.0` 由 schema 单一来源把住）与**真实内部约定**
（client 打到 `GET /internal/v1/platform-settings`，带服务身份 + `X-Caller-Service: gateway`）。
不 mock 设置源本身：快照一律经真实解析缝取值。

三句断言（design §2.5.2 B-03）：

① 下界 `1.0` 接受、更小被拒（取值边界）；
② 一条回复内多次 tick 节拍不变——每一条回复只在**生命周期开始**取一次快照，
   整个回复期间 `iter_with_ticks` 拿到的节拍是同一个值，绝不每 tick 重取；
③ 下一条消息用新值——新快照立即对下一条入站消息生效，回复渲染的 locale 也随之切换。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fakes import FakeConsoleClient, FakeRuntimeClient, make_envelope, resolved_response
from muad_api import AppError
from muad_api.catalog import MessageCatalog
from muad_api.error_codes import ErrorCode
from muad_api.metrics import render_metrics
from muad_contracts import DeliveryRouteInput
from muad_contracts.im import DeliveryKind
from muad_im_gateway.application import inbound
from muad_im_gateway.application.inbound import InboundPipeline
from muad_im_gateway.application.platform_settings import resolve_reply_settings
from muad_im_gateway.application.ports import PlatformSettingsSnapshot
from muad_im_gateway.application.sse import SseEvent
from muad_im_gateway.channels.fake import FakeChannelAdapter
from muad_im_gateway.channels.routed import RoutedChannelAdapter
from muad_im_gateway.infrastructure.dedupe import NullDedupeStore
from muad_im_gateway.infrastructure.platform_settings_client import (
    PLATFORM_SETTINGS_PATH,
    ConsolePlatformSettingsClient,
)


def _snapshot(settings: dict[str, object], *, revision: int = 1) -> PlatformSettingsSnapshot:
    return PlatformSettingsSnapshot(revision=revision, settings=settings)


class FakePlatformSettingsClient:
    """按调用次数返回预设快照序列（最后一条重复使用）；记录取了几次。"""

    def __init__(self, snapshots: list[PlatformSettingsSnapshot]) -> None:
        self._snapshots = snapshots
        self.calls: list[str] = []

    async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
        index = min(len(self.calls), len(self._snapshots) - 1)
        self.calls.append(tenant_id)
        return self._snapshots[index]


@pytest.fixture
def recorded_intervals(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """记录每条回复实际交给 `iter_with_ticks` 的节拍（真实函数照常运行，不改写行为）。"""
    recorded: list[float] = []
    real = inbound.iter_with_ticks

    async def spy(events, *, interval):  # type: ignore[no-untyped-def]
        recorded.append(interval)
        async for item in real(events, interval=interval):
            yield item

    monkeypatch.setattr(inbound, "iter_with_ticks", spy)
    return recorded


def _pipeline(catalog, console, runtime, settings_client) -> InboundPipeline:  # type: ignore[no-untyped-def]
    # 正文合并窗口取得比任何计时节拍都大：读取循环的醒来节拍 = min(计时, 正文窗口)，
    # 这样本文件测到的 interval 就是**这条回复快照里的计时值**（否则会恒为正文窗口）。
    return InboundPipeline(
        dedupe=NullDedupeStore(),
        console=console,
        runtime=runtime,
        catalog=catalog,
        settings_client=settings_client,
        tenant_id="tenant-1",
        delta_flush_interval_sec=30.0,
        runtime_reconnect_attempts=1,
        runtime_reconnect_delay_sec=0.0,
    )


def _run_events() -> list[SseEvent]:
    return [
        SseEvent("run.created", {"run_id": "run-1"}),
        SseEvent("run.completed", {"status": "COMPLETED", "final_text": "答案"}),
    ]


def test_b03_interval_floor_accepts_one_and_rejects_below() -> None:
    """① 取值边界：`ge=1.0` 由真实 schema 把住——`1.0` 接受，更小被拒。"""
    accepted = resolve_reply_settings(_snapshot({"im": {"progress_interval_sec": 1.0}}))
    assert accepted.progress_interval_sec == 1.0

    with pytest.raises(AppError):
        resolve_reply_settings(_snapshot({"im": {"progress_interval_sec": 0.5}}))
    with pytest.raises(AppError):
        resolve_reply_settings(_snapshot({"im": {"progress_interval_sec": 0.0}}))


def test_b03_defaults_when_tenant_has_no_record() -> None:
    """无记录（revision 0）等价于 schema 默认：2.0 秒 / zh-CN。"""
    reply = resolve_reply_settings(PlatformSettingsSnapshot(revision=0))
    assert (reply.locale, reply.progress_interval_sec) == ("zh-CN", 2.0)


async def test_b03_one_fetch_per_reply_and_next_message_uses_new_value(
    catalog, recorded_intervals
) -> None:
    """②③ 每条回复只在生命周期开始取一次快照；下一条消息用新快照的节拍。"""
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(_run_events())
    settings_client = FakePlatformSettingsClient(
        [
            _snapshot({"im": {"progress_interval_sec": 1.0}}),
            _snapshot({"im": {"progress_interval_sec": 5.0}}),
        ]
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(catalog, console, runtime, settings_client)

    await pipeline.handle(adapter, make_envelope("第一条", message_id="msg-a"))
    await pipeline.handle(adapter, make_envelope("第二条", message_id="msg-b"))

    # 回复期间不重取（两条消息 ⇒ 两次取；tick 不会触发第三次取）
    assert settings_client.calls == ["tenant-1", "tenant-1"]
    # 一条回复内 `iter_with_ticks` 只被调用一次、节拍取自该回复的快照；下一条用新值
    assert recorded_intervals == [1.0, 5.0]


async def test_b03_tick_is_the_smaller_of_progress_and_delta_window(
    catalog, recorded_intervals
) -> None:
    """读取循环的醒来节拍取**更小的那个**：正文要快，计时要省。

    正文此前只在下一条增量到来时才可能被冲出去，模型一思考/一跑工具就整段挂在缓冲里
    （实测：只收一个 delta 后静默 1.2 秒，客户端一个正文帧都没收到）。所以正文的合并窗口
    必须能单独驱动读取循环；而计时节拍仍按快照里的值节流（见上一条用例）。
    """
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(_run_events())
    settings_client = FakePlatformSettingsClient([_snapshot({"im": {"progress_interval_sec": 5.0}})])
    adapter = FakeChannelAdapter()
    pipeline = InboundPipeline(
        dedupe=NullDedupeStore(),
        console=console,
        runtime=runtime,
        catalog=catalog,
        settings_client=settings_client,
        tenant_id="tenant-1",
        delta_flush_interval_sec=0.25,
    )

    await pipeline.handle(adapter, make_envelope("hi", message_id="msg-tick"))

    assert recorded_intervals == [0.25]


def test_b03_status_tick_tolerates_jitter_against_its_own_cadence() -> None:
    """节流窗口与读取循环的醒来节拍同值：抖动 0.1s 的那一拍必须照发。

    回归：窗口等于节拍时，`now - last` 永远差一点点不到节拍，状态行实际变成 4 秒一刷
    （实测 `已执行 00:00 → 00:04`）。
    """
    from muad_im_gateway.application.inbound import PROGRESS_THROTTLE_TOLERANCE_SEC, _status_due

    assert PROGRESS_THROTTLE_TOLERANCE_SEC > 0
    assert _status_due(101.9, 100.0, 2.0), "标称节拍那一拍必须发"
    assert not _status_due(101.0, 100.0, 2.0), "明显太近的仍要节流"


async def test_b03_reply_render_locale_comes_from_snapshot(catalog) -> None:
    """③ 回复渲染的 locale 取自平台设置快照，且逐条消息切换（不再读启动 settings）。"""
    console = FakeConsoleClient()
    console.resolve_error = AppError(str(ErrorCode.COMMON_INTERNAL_ERROR))
    runtime = FakeRuntimeClient()
    settings_client = FakePlatformSettingsClient(
        [
            _snapshot({"locale": {"default_locale": "en-US"}}),
            _snapshot({"locale": {"default_locale": "zh-CN"}}),
        ]
    )
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(catalog, console, runtime, settings_client)

    await pipeline.handle(adapter, make_envelope("hi", message_id="msg-a"))
    await pipeline.handle(adapter, make_envelope("你好", message_id="msg-b"))

    expected = catalog.message(str(ErrorCode.COMMON_INTERNAL_ERROR), "en-US")
    assert adapter.sent[-2][1].text == expected
    assert adapter.sent[-1][1].text == catalog.message(str(ErrorCode.COMMON_INTERNAL_ERROR), "zh-CN")
    assert expected != adapter.sent[-1][1].text, "两条消息的 locale 必须真的不同"


def _gateway_failed_total() -> float:
    line_prefix = 'platform_settings_fetch_total{caller="gateway",result="failed"}'
    for line in render_metrics().splitlines():
        if line.startswith(line_prefix):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


async def test_b03_client_uses_internal_contract_and_records_failed_metric() -> None:
    """client 打真实内部契约：路径、服务身份与 `X-Caller-Service: gateway`；失败记在调用方侧。"""
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["headers"] = dict(request.headers)
        return httpx.Response(500, json={"error": {"code": str(ErrorCode.COMMON_INTERNAL_ERROR)}})

    before = _gateway_failed_total()
    client = ConsolePlatformSettingsClient(
        "http://console", service_token="tok", transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(AppError):
            await client.fetch_snapshot(tenant_id="tenant-1")
    finally:
        await client.aclose()

    headers = seen["headers"]
    assert seen["path"] == PLATFORM_SETTINGS_PATH == "/internal/v1/platform-settings"
    assert headers["x-internal-service"] == "tok"
    assert headers["x-tenant-id"] == "tenant-1"
    assert headers["x-caller-service"] == "gateway"
    assert _gateway_failed_total() == before + 1, "取快照失败必须由调用方记 failed 计数"


@pytest.mark.parametrize(("channel", "has_window"), [("WECOM", True), ("WEBCHAT", False), ("MSSWWEB", False)])
async def test_reply_window_registration_is_scoped_to_the_wecom_route(channel: str, has_window: bool) -> None:
    sink = AsyncMock()
    route = DeliveryRouteInput(channel=channel, bot_id="bot-1", external_user_id="user-1")
    reply = RoutedChannelAdapter(channel, sink=sink).open_reply(route, "message")
    run_id = str(uuid4())
    reply.bind_run(run_id)
    await reply.register_reply_window("window notice")
    assert reply.has_reply_window is has_window
    assert sink.enqueue.await_count == int(has_window)
    if has_window:
        payload = sink.enqueue.await_args.kwargs
        assert (payload["kind"], payload["message_id"], payload["run_id"]) == (
            DeliveryKind.BIND_REPLY_WINDOW, "message", run_id,
        )


def _window_pipeline(
    catalog: MessageCatalog, runtime: FakeRuntimeClient, entry: str = "en-US",
) -> tuple[InboundPipeline, AsyncMock]:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    settings = FakePlatformSettingsClient([_snapshot({"locale": {"default_locale": entry}})])
    sink = AsyncMock()
    sink.await_result.return_value = {"status": "DELIVERED"}
    return _pipeline(catalog, console, runtime, settings), sink


def _commands(sink: AsyncMock) -> list[dict[str, Any]]:
    return [call.kwargs for call in sink.enqueue.await_args_list]


@pytest.mark.unit
@pytest.mark.parametrize(
    "entry, locale, notice, phase",
    [("zh-CN", "en-US", "WeCom", "Thinking"), ("en-US", "zh-CN", "企微", "思考中")],
)
async def test_window_waits_for_locale_and_binding_during_long_queue(
    catalog: MessageCatalog, monkeypatch: pytest.MonkeyPatch,
    entry: str, locale: str, notice: str, phase: str,
) -> None:
    run_id = str(uuid4())
    started = datetime.now(UTC) - timedelta(seconds=650)
    runtime = FakeRuntimeClient([
        SseEvent("run.created", {}, run_id, 1, started.isoformat()),
        SseEvent("run.stage", {"stage": "QUEUED"}, run_id, 2),
        SseEvent("run.reply_locale", {"reply_locale": locale}, run_id, 3),
        SseEvent("model.started", {}, run_id, 4),
        SseEvent("run.completed", {"final_text": "OK"}, run_id, 5),
    ])
    pipeline, sink = _window_pipeline(catalog, runtime, entry)

    async def with_ticks(
        events: AsyncIterator[SseEvent], *, interval: float,
    ) -> AsyncIterator[SseEvent | None]:
        async for event in events:
            if event.type == "run.reply_locale":
                for _ in range(3):
                    yield None
                    await asyncio.sleep(0)
                    sink.enqueue.assert_not_awaited()
            yield event
            if event.type == "run.reply_locale":
                assert [cmd["kind"] for cmd in _commands(sink)] == [DeliveryKind.BIND_REPLY_WINDOW]

    monkeypatch.setattr(inbound, "iter_with_ticks", with_ticks)
    adapter = RoutedChannelAdapter("WECOM", sink=sink)
    assert await pipeline.handle(adapter, make_envelope("3", message_id="queued"))
    binding, status = _commands(sink)
    assert binding["text"].startswith(notice)
    assert status["kind"] == DeliveryKind.DELTA and status["status"]
    assert phase in status["text"] and "10:" in status["text"]
    assert binding["message_id"] == status["message_id"] == "queued"
    assert binding["run_id"] == status["run_id"] == run_id
    assert binding["stream_id"] == status["stream_id"]


@pytest.mark.unit
@pytest.mark.parametrize("invalid", [False, True])
@pytest.mark.parametrize("first", [
    SseEvent("model.started", {}),
    SseEvent("tool.started", {"tool_call_id": "c1"}),
    SseEvent("run.waiting_tool", {}),
    SseEvent("run.resumed", {}),
    SseEvent("message.delta", {"delta": "客户甲"}),
    SseEvent("artifact.created", {"preview": "客户甲"}),
])
async def test_window_legacy_activity_binds_once_before_output_and_keeps_late_locale(
    catalog: MessageCatalog, invalid: bool, first: SseEvent, caplog: pytest.LogCaptureFixture,
) -> None:
    run_id = str(uuid4())
    events = [
        SseEvent("run.created", {}, run_id, 1),
        SseEvent("message.delta", {"delta": ""}, run_id, 2),
        SseEvent("artifact.created", {"preview": "  "}, run_id, 3),
    ]
    if invalid:
        events.append(SseEvent("run.reply_locale", {"reply_locale": "fr-FR"}, run_id, 4))
    events += [
        first,
        SseEvent("run.reply_locale", {"reply_locale": "zh-CN"}, run_id, 5),
        SseEvent("task.accepted", {}, run_id, 6),
    ]
    pipeline, sink = _window_pipeline(catalog, FakeRuntimeClient(events))
    assert await pipeline.handle(RoutedChannelAdapter("WECOM", sink=sink), make_envelope("3"))
    binding, *outputs = _commands(sink)
    assert binding["kind"] == DeliveryKind.BIND_REPLY_WINDOW
    assert binding["text"].startswith("WeCom")
    assert all(cmd["kind"] != DeliveryKind.BIND_REPLY_WINDOW for cmd in outputs)
    texts = [cmd.get("text") for cmd in outputs]
    assert "任务已受理，完成后会通知你" in texts
    if first.type in {"message.delta", "artifact.created"}:
        assert texts.count("客户甲") == 1
    assert "reply_locale_after_window_registration" in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize("end", [
    SseEvent("run.completed", {"final_text": "done"}),
    SseEvent("run.failed", {"error_code": "MODEL_UNAVAILABLE"}),
    SseEvent("run.stage", {"stage": "WAITING_INPUT"}),
    SseEvent("task.accepted", {}),
])
async def test_window_no_activity_needs_no_binding_or_preparing_frame(
    catalog: MessageCatalog, end: SseEvent,
) -> None:
    runtime = FakeRuntimeClient([SseEvent("run.created", {}, str(uuid4()), 1), end])
    pipeline, sink = _window_pipeline(catalog, runtime)
    assert await pipeline.handle(RoutedChannelAdapter("WECOM", sink=sink), make_envelope())
    commands = _commands(sink)
    if end.type == "task.accepted":
        assert [cmd["kind"] for cmd in commands] == [DeliveryKind.TEXT]
        assert commands[0]["text"] == "Task accepted. You will be notified when it finishes."
    else:
        assert commands == []


@pytest.mark.unit
@pytest.mark.parametrize("rejected", [True, False])
async def test_window_rejection_or_disconnection_before_locale_is_one_independent_receipt(
    catalog: MessageCatalog, rejected: bool,
) -> None:
    run_id = str(uuid4())
    runtime = FakeRuntimeClient([SseEvent("run.created", {}, run_id, 1)])
    if rejected:
        runtime.run_error = AppError(str(ErrorCode.COMMON_VALIDATION_ERROR))
    pipeline, sink = _window_pipeline(catalog, runtime)
    await pipeline.handle(RoutedChannelAdapter("WECOM", sink=sink), make_envelope())
    assert runtime.open_calls == ([] if rejected else [(run_id, 1)])
    receipt, = _commands(sink)
    assert receipt["kind"] in {DeliveryKind.TEXT, DeliveryKind.TERMINAL}
    assert receipt["text"] == (
        "Request validation failed" if rejected
        else "The service was interrupted. Please resend your message."
    )


@pytest.mark.unit
async def test_window_ignores_foreign_and_stale_frames_before_registration(
    catalog: MessageCatalog,
) -> None:
    run_id, foreign = str(uuid4()), str(uuid4())
    runtime = FakeRuntimeClient([
        SseEvent("run.created", {}, run_id, 1),
        SseEvent("model.started", {}, foreign, 99),
        SseEvent("message.delta", {"delta": "foreign"}, foreign, 100),
        SseEvent("run.completed", {}, foreign, 101),
    ])
    runtime.reconnect_events = [
        SseEvent("run.reply_locale", {"reply_locale": "en-US"}, run_id, 2),
        SseEvent("message.delta", {"delta": "body"}, run_id, 3),
        SseEvent("message.delta", {"delta": "duplicate"}, run_id, 3),
        SseEvent("run.completed", {"final_text": "body"}, run_id, 4),
    ]
    pipeline, sink = _window_pipeline(catalog, runtime, "zh-CN")
    assert await pipeline.handle(RoutedChannelAdapter("WECOM", sink=sink), make_envelope("3"))
    assert runtime.open_calls == [(run_id, 1)]
    binding, body = _commands(sink)
    assert binding["kind"] == DeliveryKind.BIND_REPLY_WINDOW
    assert binding["text"].startswith("WeCom")
    assert body["kind"] == DeliveryKind.DELTA and body["text"] == "body"


@pytest.mark.unit
async def test_window_registration_failure_keeps_body_and_terminal_receipt(
    catalog: MessageCatalog, caplog: pytest.LogCaptureFixture,
) -> None:
    run_id = str(uuid4())
    runtime = FakeRuntimeClient([
        SseEvent("run.created", {}, run_id, 1),
        SseEvent("run.reply_locale", {"reply_locale": "en-US"}, run_id, 2),
        SseEvent("message.delta", {"delta": "客户甲"}, run_id, 3),
        SseEvent("task.accepted", {}, run_id, 4),
    ])
    pipeline, sink = _window_pipeline(catalog, runtime, "zh-CN")

    async def enqueue(**kwargs: Any) -> str:
        if kwargs["kind"] == DeliveryKind.BIND_REPLY_WINDOW:
            raise ConnectionError("transport unavailable")
        return "command-id"

    sink.enqueue.side_effect = enqueue
    assert await pipeline.handle(RoutedChannelAdapter("WECOM", sink=sink), make_envelope())
    commands = _commands(sink)
    assert sum(cmd["kind"] == DeliveryKind.BIND_REPLY_WINDOW for cmd in commands) == 1
    assert "reply_window_registration_failed" in caplog.text
    assert [cmd.get("text") for cmd in commands if not cmd.get("status")][1:3] == [
        "客户甲", "Task accepted. You will be notified when it finishes.",
    ]
    assert commands[-1]["kind"] == DeliveryKind.TERMINAL


@pytest.mark.unit
@pytest.mark.parametrize("cut", [1, 2])
async def test_window_replay_preserves_original_identity_and_new_answer_binds_separately(
    catalog: MessageCatalog, cut: int,
) -> None:
    run_id = str(uuid4())
    frames = [
        SseEvent("run.created", {}, run_id, 1),
        SseEvent("run.reply_locale", {"reply_locale": "en-US"}, run_id, 2),
        SseEvent("run.reply_locale", {"reply_locale": "en-US"}, run_id, 3),
        SseEvent("run.stage", {"stage": "WAITING_INPUT"}, run_id, 4),
    ]
    runtime = FakeRuntimeClient(frames[:cut])
    runtime.reconnect_events = frames[cut:]
    pipeline, sink = _window_pipeline(catalog, runtime, "zh-CN")
    adapter = RoutedChannelAdapter("WECOM", sink=sink)
    original = make_envelope("Please reply in English", message_id="initial")
    assert await pipeline.handle(adapter, original)
    assert runtime.open_calls == [(run_id, cut)]
    assert runtime.run_keys == ["initial"]
    runtime.events = frames
    assert await pipeline.handle(adapter, original)
    runtime.events = [
        SseEvent("run.created", {}, run_id, 5),
        SseEvent("run.reply_locale", {"reply_locale": "zh-CN"}, run_id, 6),
        SseEvent("model.started", {}, run_id, 7),
        SseEvent("run.completed", {"final_text": "答案"}, run_id, 8),
    ]
    assert await pipeline.handle(adapter, make_envelope("3", message_id="answer"))
    bindings = [cmd for cmd in _commands(sink) if cmd["kind"] == DeliveryKind.BIND_REPLY_WINDOW]
    first, replay, answer = bindings
    assert first == replay
    assert first["text"].startswith("WeCom") and answer["text"].startswith("企微")
    assert first["message_id"] == "initial" and answer["message_id"] == "answer"
    assert first["stream_id"] != answer["stream_id"]
    assert first["run_id"] == answer["run_id"] == run_id


async def test_wecom_status_receipt_uses_the_original_terminal_command_once() -> None:
    sink = AsyncMock()
    sink.await_result.return_value = {"status": "DELIVERED"}
    route = DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="user")
    reply = RoutedChannelAdapter("WECOM", sink=sink).open_reply(route, "message")
    await reply.reply_once("attachment")
    await reply.update_status("working")
    await reply.reply_once("done")
    await reply.finish()
    await reply.send("late")
    commands = [call.kwargs for call in sink.enqueue.await_args_list]
    assert [command["kind"] for command in commands] == [
        DeliveryKind.TEXT, DeliveryKind.DELTA, DeliveryKind.TERMINAL, DeliveryKind.TEXT,
    ]
    assert commands[2]["stream_id"] == commands[1]["stream_id"]
    assert commands[2]["text"] == "done"
    assert sink.await_result.await_count == 3


@pytest.mark.parametrize("force", [False, True])
async def test_routed_progress_waits_for_ordered_enqueue_only(force: bool) -> None:
    accepted = asyncio.Event()
    started = asyncio.Event()
    status, body, terminal = uuid4(), uuid4(), uuid4()

    async def enqueue(**fields: object) -> UUID:
        if fields.get("status"):
            started.set()
            await accepted.wait()
            return status
        return body if fields["kind"] == DeliveryKind.DELTA else terminal

    sink = AsyncMock()
    sink.enqueue.side_effect = enqueue
    sink.await_result.return_value = {"status": "DELIVERED"}
    route = DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="u")
    reply = RoutedChannelAdapter("WECOM", sink=sink).open_reply(route, "message")
    tick = asyncio.create_task(reply.update_status("running", force=force))
    await asyncio.wait_for(started.wait(), timeout=1)
    assert not tick.done()
    accepted.set()
    await tick
    sink.await_result.assert_not_awaited()
    await reply.stream("body")
    await reply.finish()
    await reply.update_status("stale")
    commands = _commands(sink)
    assert [(c["kind"], c.get("text")) for c in commands] == [
        (DeliveryKind.DELTA, "running"), (DeliveryKind.DELTA, "body"), (DeliveryKind.TERMINAL, None)
    ]
    assert commands[0]["priority"] is force
    assert len({c["stream_id"] for c in commands}) == 1
    sink.await_result.assert_awaited_once()
    assert sink.await_result.await_args.args == (terminal,)


async def test_status_enqueue_error_is_visible_and_does_not_change_receipt_kind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink, receipt = AsyncMock(), uuid4()
    sink.enqueue.side_effect = [OSError("offline"), receipt]
    sink.await_result.return_value = {"status": "DELIVERED"}
    route = DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="u")
    reply = RoutedChannelAdapter("WECOM", sink=sink).open_reply(route, "message")
    await reply.update_status("running")
    assert "routed_status_enqueue_failed" in caplog.text
    await reply.reply_once("notice")
    assert _commands(sink)[-1]["kind"] == DeliveryKind.TEXT
    sink.await_result.assert_awaited_once()
    assert sink.await_result.await_args.args == (receipt,)
