"""出站流式帧的合并节拍：状态帧与正文帧共享一个最小时距（企微限 30 条/分钟）。

为什么必须合并：每帧携带的是**累积全文**，窗口内少发几帧不会丢字；而超限会被企微服务端
限流成「攒着一次刷」，实测表现为「状态行一直在跳」「最后才蹦出一整段」。
终态/独立文本/文件是各自独立的事实，永远不被合并。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from muad_contracts import DeliveryRouteInput
from muad_contracts.im import DeliveryCommand, DeliveryKind
from muad_im_connector.outbound import CommandExecutor, CommandStatus

TENANT = "tenant-pacing"
BOT = "bot-pacing"
#: 正文缓冲按 Run 累积（`_buffer_key`）：同一段回复的多帧必须带同一个 run_id。
RUN = uuid.uuid4()


@dataclass(frozen=True)
class _Lease:
    owner_id: str
    epoch: int


class _Leases:
    def __init__(self, owner_id: str = "owner-1") -> None:
        self._owner_id = owner_id

    async def read(self, tenant_id: str, bot_id: str) -> _Lease:
        return _Lease(owner_id=self._owner_id, epoch=1)


@dataclass(frozen=True)
class _Target:
    reply_ref: str = "req-1"
    epoch: int = 1
    expires_at: float = 0.0


class _Replies:
    def __init__(self) -> None:
        self.streams: list[tuple[str, str]] = []
        self.finished: list[str] = []
        self.finished_flag = False
        self.message_missing = False

    async def resolve_message(self, **_: object) -> _Target | None:
        return None if self.message_missing else _Target()

    async def delivery_receipt(self, **_: object) -> None:
        return None

    async def start_delivery_attempt(self, **_: object) -> bool:
        return True

    async def renew_delivery_intent(self, **_: object) -> bool:
        return True

    async def finish_delivery_attempt(self, **_: object) -> bool:
        return True

    async def abort_delivery_attempt(self, **_: object) -> bool:
        return True

    async def finished_kind(self, **_: object) -> str | None:
        return "terminal" if self.finished_flag else None

    async def remember_stream(self, *, stream_id: str, last_text: str, **_: object) -> None:
        self.streams.append((stream_id, last_text))

    async def mark_finished(self, *, message_id: str, **_: object) -> None:
        self.finished.append(message_id)


class _Channel:
    def __init__(self) -> None:
        self.statuses: list[tuple[str, str]] = []
        self.frames: list[tuple[str, bool]] = []
        self.actives: list[str] = []

    def has_bot(self, bot_id: str) -> bool:
        return True

    def route_key(self, route: DeliveryRouteInput) -> str:
        return f"{route.bot_id}:{route.external_user_id}"

    async def send_status(
        self, route: DeliveryRouteInput, reply_ref: str, stream_id: str, status: str, body: str,
        *, before_send: object = None,
    ) -> None:
        self.statuses.append((status, body))

    async def send_reply_stream(
        self, route: DeliveryRouteInput, reply_ref: str, stream_id: str, text: str, *, finish: bool,
        before_send: object = None,
    ) -> None:
        self.frames.append((text, finish))

    async def send_active(
        self, route: DeliveryRouteInput, message: object, *, before_send: object = None
    ) -> None:
        self.actives.append(getattr(message, "text", ""))


def _command(kind: DeliveryKind, *, message_id: str = "m-1", **overrides: object) -> DeliveryCommand:
    values: dict[str, object] = {
        "command_id": uuid.uuid4(),
        "channel": "WECOM",
        "tenant_id": TENANT,
        "bot_id": BOT,
        "run_id": RUN,
        "message_id": message_id,
        "external_user_id": "user-1",
        "external_conversation_id": "chat-1",
        "kind": kind,
        "text": "hello",
        "stream_id": "stream-1",
        "created_at": datetime.now(UTC),
    }
    values.update(overrides)
    return DeliveryCommand(**values)  # type: ignore[arg-type]


def _executor(now: list[float], interval: float = 2.0) -> tuple[CommandExecutor, _Channel, _Replies]:
    channel, replies = _Channel(), _Replies()
    executor = CommandExecutor(
        adapter=channel,  # type: ignore[arg-type]
        leases=_Leases(),  # type: ignore[arg-type]
        replies=replies,  # type: ignore[arg-type]
        owner_id="owner-1",
        frame_min_interval_sec=interval,
        clock=lambda: now[0],
    )
    return executor, channel, replies


async def test_delta_within_window_is_merged_into_the_next_frame() -> None:
    now = [100.0]
    executor, channel, _ = _executor(now)

    first = await executor.execute(_command(DeliveryKind.DELTA, text="你"))
    now[0] += 0.5
    second = await executor.execute(_command(DeliveryKind.DELTA, text="好"))
    assert first.status is CommandStatus.DELIVERED
    assert second.status is CommandStatus.DELIVERED
    assert second.detail == "delta coalesced"
    assert channel.frames == [("你", False)], "窗口内的增量不发，等下一帧带全文"

    now[0] += 2.0
    await executor.execute(_command(DeliveryKind.DELTA, text="！"))
    assert channel.frames[-1] == ("你好！", False), "被合并的字必须出现在下一帧里，不能丢"


async def test_frame_at_the_nominal_cadence_is_never_swallowed_by_jitter() -> None:
    """节拍器与网关标称节拍同频（2s）：抖动 0.1s 以内的那一拍必须照发。

    回归：窗口等于节拍时，`now - last` 永远差一点点不到 2.0s，实测吞掉一半状态刷新
    （`00:00 → 00:04 → 00:08`）。
    """
    now = [100.0]
    executor, channel, _ = _executor(now)

    await executor.execute(_command(DeliveryKind.DELTA, payload={"status": True}, text="00:00"))
    now[0] += 1.9
    await executor.execute(_command(DeliveryKind.DELTA, payload={"status": True}, text="00:02"))
    assert [status for status, _ in channel.statuses] == ["00:00", "00:02"]


async def test_status_and_delta_share_one_budget() -> None:
    now = [100.0]
    executor, channel, _ = _executor(now)

    await executor.execute(
        _command(DeliveryKind.DELTA, payload={"status": True}, text="🔵 思考中 · 已执行 00:00")
    )
    now[0] += 1.0
    merged = await executor.execute(_command(DeliveryKind.DELTA, text="正文"))
    assert merged.detail == "delta coalesced"
    assert channel.statuses == [("🔵 思考中 · 已执行 00:00", "")]
    assert channel.frames == []


async def test_terminal_is_never_merged_and_carries_the_full_text() -> None:
    now = [100.0]
    executor, channel, replies = _executor(now)

    await executor.execute(_command(DeliveryKind.DELTA, text="你"))
    now[0] += 0.5
    await executor.execute(_command(DeliveryKind.DELTA, text="好"))
    # 持久投递链的终态带 delivery_key：正文是完整替换，不再叠加已流出的增量。
    terminal = await executor.execute(
        _command(DeliveryKind.TERMINAL, text="你好", delivery_key="run:x:terminal")
    )
    assert terminal.status is CommandStatus.DELIVERED
    assert channel.frames[-1] == ("你好", True), "终态永远照发，且是完整正文"
    assert replies.finished == ["m-1"]


async def test_body_frames_keep_the_latest_status_line_until_terminal() -> None:
    """正文帧也带上状态行：否则「正在回复」随正文出现就消失，只剩最后一片状态。"""
    now = [100.0]
    executor, channel, _ = _executor(now)

    await executor.execute(
        _command(DeliveryKind.DELTA, payload={"status": True}, text="🔵 思考中 · 已执行 00:00")
    )
    now[0] += 2.0
    await executor.execute(_command(DeliveryKind.DELTA, text="正文"))
    assert channel.frames[-1] == ("🔵 思考中 · 已执行 00:00\n\n正文", False)

    terminal = await executor.execute(
        _command(DeliveryKind.TERMINAL, text="正文", delivery_key="run:x:terminal")
    )
    assert terminal.status is CommandStatus.DELIVERED
    assert channel.frames[-1] == ("正文", True), "终态是完整替换，不能把状态行留在回答里"


async def test_coalesced_status_still_updates_the_next_body_frame() -> None:
    """被合并的状态帧也要更新缓存：下一帧正文带最新计时，而不是冻结在旧值。"""
    now = [100.0]
    executor, channel, _ = _executor(now)

    await executor.execute(
        _command(DeliveryKind.DELTA, payload={"status": True}, text="🔵 思考中 · 已执行 00:00")
    )
    now[0] += 1.0
    await executor.execute(_command(DeliveryKind.DELTA, text="正文"))
    now[0] += 0.5
    await executor.execute(
        _command(DeliveryKind.DELTA, payload={"status": True}, text="🔵 思考中 · 已执行 00:01")
    )
    now[0] += 0.5
    await executor.execute(_command(DeliveryKind.DELTA, text="续"))
    assert channel.frames[-1] == (
        "🔵 思考中 · 已执行 00:01\n\n正文续",
        False,
    )


async def test_different_messages_do_not_share_the_budget() -> None:
    now = [100.0]
    executor, channel, _ = _executor(now)

    await executor.execute(
        _command(DeliveryKind.DELTA, message_id="m-1", run_id=uuid.uuid4(), text="一")
    )
    await executor.execute(
        _command(DeliveryKind.DELTA, message_id="m-2", run_id=uuid.uuid4(), text="二")
    )
    assert [text for text, _ in channel.frames] == ["一", "二"]


async def test_pacing_can_be_disabled_for_other_deployments() -> None:
    now = [100.0]
    executor, channel, _ = _executor(now, interval=0.0)

    await executor.execute(_command(DeliveryKind.DELTA, text="一"))
    await executor.execute(_command(DeliveryKind.DELTA, text="二"))
    assert [text for text, _ in channel.frames] == ["一", "一二"]


async def test_priority_status_bypasses_the_shared_frame_budget() -> None:
    """阶段变化（准备中→思考中→执行中）是少量事实，不能被 2s 节拍吞掉。"""
    now = [100.0]
    executor, channel, _ = _executor(now)

    await executor.execute(
        _command(DeliveryKind.DELTA, payload={"status": True}, text="🔵 准备中")
    )
    now[0] += 0.5
    await executor.execute(
        _command(
            DeliveryKind.DELTA,
            payload={"status": True, "priority": True},
            text="🔵 思考中",
        )
    )
    assert [status for status, _ in channel.statuses] == ["🔵 准备中", "🔵 思考中"]


async def test_delivery_terminal_keeps_newer_buffer_text() -> None:
    """持久链终态若带旧正文，但缓冲区已含更新的确认结果，不能把新结果覆盖掉。"""
    now = [100.0]
    executor, channel, _ = _executor(now)

    await executor.execute(
        _command(DeliveryKind.DELTA, text="记忆已保存。请确认是否保存这条偏好。")
    )
    now[0] += 2.1
    await executor.execute(
        _command(
            DeliveryKind.TERMINAL,
            text="请确认是否保存这条偏好。",
            delivery_key="run:x:terminal",
        )
    )
    assert channel.frames[-1] == ("记忆已保存。请确认是否保存这条偏好。", True)


async def test_missing_message_target_is_expired_and_active_send_finishes_stream() -> None:
    executor, channel, replies = _executor([100.0])
    replies.message_missing = True

    result = await executor.execute(_command(DeliveryKind.TERMINAL, text="最终答案"))

    assert result.status is CommandStatus.DEGRADED
    assert result.code == "REPLY_REF_EXPIRED"
    assert channel.actives == ["最终答案"]
    assert channel.frames == []
    assert replies.finished and replies.finished[0] == "m-1"


async def test_question_replaces_intermediate_model_text() -> None:
    executor, channel, _ = _executor([100.0])
    await executor.execute(_command(DeliveryKind.DELTA, text="我先整理一下信息"))
    result = await executor.execute(
        _command(DeliveryKind.TERMINAL, text="请选择区域", payload={"question": True})
    )
    assert result.status is CommandStatus.DELIVERED
    assert channel.frames[-1] == ("请选择区域", True)
    assert not channel.actives


async def test_late_question_after_finished_stream_is_actively_sent_not_false_success() -> None:
    """原回复流已关闭时，迟到提问必须走主动发送；不能返回 DELIVERED 而实际零发送。"""
    now = [100.0]
    executor, channel, replies = _executor(now)
    replies.finished_flag = True

    result = await executor.execute(
        _command(
            DeliveryKind.TERMINAL,
            text="请选择导出范围",
            payload={"question": True},
        )
    )

    assert result.status is CommandStatus.DEGRADED
    assert result.code == "REPLY_REF_EXPIRED"
    assert channel.actives == ["请选择导出范围"]
    assert channel.frames == []


async def test_late_text_after_finished_stream_is_actively_sent_not_dropped() -> None:
    """独立文本在流关闭后必须主动发送；静默 ACCEPTED 会让 Gateway 误 ACK。"""
    now = [100.0]
    executor, channel, replies = _executor(now)
    replies.finished_flag = True

    result = await executor.execute(
        _command(DeliveryKind.TEXT, text="这次回答没有生效：问题已结束")
    )

    assert result.status is CommandStatus.DEGRADED
    assert result.code == "REPLY_REF_EXPIRED"
    assert channel.actives == ["这次回答没有生效：问题已结束"]


async def test_late_receipt_after_finished_stream_is_actively_sent() -> None:
    """错误回执在流关闭后也要主动发送，并如实返回 DEGRADED。"""
    now = [100.0]
    executor, channel, replies = _executor(now)
    replies.finished_flag = True

    result = await executor.execute(
        _command(
            DeliveryKind.TERMINAL,
            text="这次回答没有生效",
            delivery_key="gateway:error:m-1",
            payload={"receipt": True},
        )
    )

    assert result.status is CommandStatus.DEGRADED
    assert result.code == "REPLY_REF_EXPIRED"
    assert channel.actives == ["这次回答没有生效"]
