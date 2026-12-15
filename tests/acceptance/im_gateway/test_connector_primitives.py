"""TASK-007 基元验收：真实 Redis 上的 lease / reply store / inbound / outbound。

真实边界：
- 真实 Redis（本会话独立 DB）执行 Lua 与 Stream；不是进程内字典替身；
- 真实 `InboundPublisher`/`CommandExecutor`/`OutboundRunner` 代码路径；
- 渠道侧只替换 SDK 客户端（`RecordingChannel`），Redis/Stream/lease 全是真的。

S-05 的**双进程**接管在 `test_connector_lease.py`；本文件先把原子语义与失败分支钉死。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from muad_common import SharedSettings
from muad_contracts import AttachmentRef, DeliveryMessage, DeliveryRouteInput
from muad_contracts.im import (
    DeliveryCommand,
    DeliveryKind,
    InboundEvent,
    command_result_key,
    inbound_stream_key_for_shard,
    lease_epoch_key,
    lease_key,
    outbound_cursor_key,
    outbound_dead_stream_key,
    outbound_stream_key_for,
    reply_handoff_index_key,
)
from muad_im_connector.channels.outcomes import SendOutcomeUnknown, SendRejected
from muad_im_connector.lease import RedisLeaseManager
from muad_im_connector.outbound import (
    CommandExecutor,
    CommandStatus,
    OutboundRunner,
    route_of,
)
from muad_im_connector.reply_store import ReplyStore
from muad_im_core import InboundPublisher, PublishOutcome
from redis.asyncio import Redis

pytestmark = pytest.mark.integration

TENANT = "e2e-connector"
BOT = "e2e-connector-bot"


@pytest.fixture
async def redis() -> Redis:
    url = SharedSettings().redis_url or os.environ.get("REDIS_URL")
    assert url, "REDIS_URL 必须存在（acceptance conftest 提供隔离 DB）"
    client = Redis.from_url(url, decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


def _event(message_id: str, text: str = "hi") -> InboundEvent:
    return InboundEvent(
        event_id=uuid.uuid4(),
        channel="WECOM",
        tenant_id=TENANT,
        bot_id=BOT,
        external_message_id=message_id,
        external_user_id="user-1",
        external_conversation_id="chat-1",
        text=text,
        received_at=datetime.now(UTC),
        reply_ref=f"req-{message_id}",
    )


def _command(kind: DeliveryKind, **overrides: object) -> DeliveryCommand:
    values: dict[str, object] = {
        "command_id": uuid.uuid4(),
        "channel": "WECOM",
        "tenant_id": TENANT,
        "bot_id": BOT,
        "run_id": uuid.uuid4(),
        "external_user_id": "user-1",
        "external_conversation_id": "chat-1",
        "kind": kind,
        "text": "hello",
        "created_at": datetime.now(UTC),
    }
    values.update(overrides)
    return DeliveryCommand(**values)  # type: ignore[arg-type]


async def _lease(
    redis: Redis, owner: str = "owner-a", ttl: float = 5.0, epoch: int | None = None
) -> tuple[RedisLeaseManager, object]:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    if epoch is not None:
        await redis.set(lease_epoch_key(TENANT, BOT), epoch)
    manager = RedisLeaseManager(redis, owner_id=owner, ttl_sec=ttl)
    lease = await manager.acquire(TENANT, BOT)
    assert lease is not None
    return manager, lease


async def test_lease_has_single_owner_and_monotonic_epoch(redis: Redis) -> None:
    a = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=5.0)
    b = RedisLeaseManager(redis, owner_id="owner-b", ttl_sec=5.0)
    lease_a = await a.acquire(TENANT, BOT)
    assert lease_a is not None
    assert await b.acquire(TENANT, BOT) is None, "同一 bot 不得出现第二个 owner"
    assert await a.renew(lease_a) is not None
    assert await b.renew(lease_a) is None, "别人的 lease 不能续"
    await a.release(lease_a)
    lease_b = await b.acquire(TENANT, BOT)
    assert lease_b is not None
    assert lease_b.epoch > lease_a.epoch, "释放/过期后 epoch 必须单调递增"
    assert await a.acquire(TENANT, BOT) is None
    await b.release(lease_b)


async def test_expired_lease_is_taken_over_with_higher_epoch(redis: Redis) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    a = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=1.0)
    b = RedisLeaseManager(redis, owner_id="owner-b", ttl_sec=1.0)
    lease_a = await a.acquire(TENANT, BOT)
    assert lease_a is not None
    await asyncio.sleep(1.1)
    lease_b = await b.acquire(TENANT, BOT)
    assert lease_b is not None
    assert lease_b.epoch > lease_a.epoch
    assert await a.renew(lease_a) is None, "旧 owner 不得续租/继续发送"


async def test_reply_store_ttl_and_epoch_are_shared_across_processes(redis: Redis) -> None:
    writer = ReplyStore(redis, message_ttl_sec=1)
    reader = ReplyStore(redis, message_ttl_sec=1)
    await writer.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id="m-1", reply_ref="req-1", epoch=7
    )
    target = await reader.resolve_message(tenant_id=TENANT, bot_id=BOT, message_id="m-1")
    assert target is not None and target.reply_ref == "req-1" and target.epoch == 7
    ref = await reader.resolve_ref(tenant_id=TENANT, bot_id=BOT, reply_ref="req-1")
    assert ref is not None and ref.epoch == 7
    await writer.bind_run(
        tenant_id=TENANT,
        run_id="run-1",
        reply_ref="req-1",
        epoch=7,
        bot_id=BOT,
        external_user_id="user-1",
        external_conversation_id="chat-1",
    )
    run = await reader.resolve_run(tenant_id=TENANT, run_id="run-1")
    assert run is not None and run.reply_ref == "req-1"
    await asyncio.sleep(1.1)
    assert (
        await reader.resolve_message(tenant_id=TENANT, bot_id=BOT, message_id="m-1")
        is None
    ), "过期 reply_ref 必须显式消失（调用方据此降级），不能永远可用"


async def test_inbound_publish_is_deduplicated_and_redelivery_republishes_after_crash(
    redis: Redis,
) -> None:
    publisher = InboundPublisher(
        redis, shards=4, stream_maxlen=1000, lost_after_sec=1, pause_before_xadd_sec=0
    )
    event = _event("msg-dedupe")
    assert await publisher.publish(event) is PublishOutcome.PUBLISHED
    assert await publisher.publish(event) is PublishOutcome.DUPLICATE
    from muad_contracts.im import inbound_stream_key

    stream_key = inbound_stream_key(event, shards=4)
    assert await redis.xlen(stream_key) == 1

    # 模拟"标记已写、XADD 前崩溃"：RECEIVED 值；重投必须允许再次发布。
    key = f"muad:connector:inbound:{TENANT}:{BOT}:msg-crash"
    await redis.set(key, f"RECEIVED:{time.time()}", ex=60)
    crash_event = _event("msg-crash")
    assert await publisher.publish(crash_event) is PublishOutcome.PUBLISHED
    assert (await redis.get(key) or "").startswith("PUBLISHED:")


async def test_inbound_sweep_marks_stale_received_as_lost_and_never_creates_run(
    redis: Redis, caplog: pytest.LogCaptureFixture
) -> None:
    publisher = InboundPublisher(
        redis, shards=4, stream_maxlen=1000, lost_after_sec=1, pause_before_xadd_sec=0
    )
    key = f"muad:connector:inbound:{TENANT}:{BOT}:msg-lost"
    await redis.set(key, f"RECEIVED:{time.time() - 5}", ex=60)
    result = await publisher.sweep_lost()
    assert result.lost == 1
    assert (await redis.get(key) or "").startswith("LOST:")
    assert "connector_inbound_lost" in caplog.text
    # 没有 Stream 记录：没有用户可见 Run 被假装创建。
    assert await redis.xlen(inbound_stream_key_for_shard(0)) == 0


@dataclass
class RecordingChannel:
    bot: str = BOT
    bots: tuple[str, ...] = ()
    ready: bool = True
    replies: list[tuple[str, str]] | None = None
    streams: list[tuple[str, str, str, bool]] | None = None
    actives: list[str] | None = None
    artifacts: list[tuple[AttachmentRef, str | None]] | None = None

    def __post_init__(self) -> None:
        self.replies = []
        self.streams = []
        self.actives = []
        self.artifacts = []

    def has_bot(self, bot_id: str) -> bool:
        return self.ready and bot_id in {self.bot, *self.bots}

    def route_key(self, route: DeliveryRouteInput) -> str:
        return f"{route.bot_id}:{route.external_user_id}"

    async def send_active(self, route: DeliveryRouteInput, message: DeliveryMessage) -> None:
        assert self.actives is not None
        self.actives.append(message.text)

    async def send_reply_text(
        self, route: DeliveryRouteInput, reply_ref: str, text: str
    ) -> None:
        assert self.replies is not None
        self.replies.append((reply_ref, text))

    async def send_reply_stream(
        self,
        route: DeliveryRouteInput,
        reply_ref: str,
        stream_id: str,
        text: str,
        *,
        finish: bool,
    ) -> None:
        assert self.streams is not None
        self.streams.append((reply_ref, stream_id, text, finish))

    async def deliver_artifact_with_target(
        self,
        route: DeliveryRouteInput,
        artifact: AttachmentRef,
        *,
        tenant_id: str,
        run_id: str | None,
        reply_ref: str | None,
        file_only: bool = False,
    ) -> tuple[str, str | None]:
        assert self.artifacts is not None
        self.artifacts.append((artifact, reply_ref))
        return "DELIVERED", None


class WindowedRecordingChannel(RecordingChannel):
    stream_window_sec = 4


async def test_windowed_reply_keeps_original_target_past_initial_ttl(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=20.0)
    store = ReplyStore(redis, message_ttl_sec=1)
    channel = WindowedRecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=store, owner_id=manager.owner_id,
        frame_min_interval_sec=0,
    )
    target = {"tenant_id": TENANT, "bot_id": BOT, "message_id": "window-retained"}
    await store.remember_message(**target, reply_ref="req-original", epoch=lease.epoch)
    run_id = uuid.uuid4()
    first = _command(DeliveryKind.DELTA, message_id=target["message_id"], run_id=run_id,
                     stream_id="window", text="前文")
    assert (await executor.execute(first)).status is CommandStatus.DELIVERED
    key = store.message_key(**target)
    initial = await redis.hgetall(key)
    assert initial["stream_acknowledged"] == "1"

    await asyncio.sleep(1.1)
    await store.remember_message(**target, reply_ref="req-redelivery", epoch=lease.epoch)
    fresh = await store.resolve_message(**target)
    assert fresh is not None and fresh.reply_ref == "req-original"
    next_frame = first.model_copy(update={"text": "后文"})
    assert (await executor.execute(next_frame)).status is CommandStatus.DELIVERED
    saved = await redis.hgetall(key)
    assert saved["stream_started_ms"] == initial["stream_started_ms"]
    assert saved["stream_deadline_ms"] == initial["stream_deadline_ms"]
    assert saved["expires_at"] == initial["expires_at"]
    assert channel.streams == [
        ("req-original", "window", "前文", False),
        ("req-original", "window", "前文后文", False),
    ]


async def test_windowed_reply_rejects_hard_cutoff_and_uses_original_chat(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=20.0)
    store = ReplyStore(redis, message_ttl_sec=5)
    channel = WindowedRecordingChannel()
    channel.stream_window_sec = 1
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=store, owner_id=manager.owner_id,
        frame_min_interval_sec=0,
    )
    target = {"tenant_id": TENANT, "bot_id": BOT, "message_id": "window-expired"}
    await store.remember_message(**target, reply_ref="req-original", epoch=lease.epoch)
    run_id = uuid.uuid4()
    frame = _command(DeliveryKind.DELTA, message_id=target["message_id"], run_id=run_id,
                     stream_id="window", text="begin")
    assert (await executor.execute(frame)).status is CommandStatus.DELIVERED

    await asyncio.sleep(1.1)
    expires_at = await redis.hget(store.message_key(**target), "expires_at")
    assert float(expires_at) > time.time()
    assert await store.resolve_message(**target) is None
    assert (await executor.execute(frame)).code == "REPLY_REF_EXPIRED"
    terminal = _command(DeliveryKind.TERMINAL, message_id=target["message_id"], run_id=run_id,
                        delivery_key=f"run:{run_id}:terminal", text="done")
    assert (await executor.execute(terminal)).status is CommandStatus.DEGRADED
    assert channel.streams == [("req-original", "window", "begin", False)]
    assert channel.actives == ["done"]


async def test_missing_target_stays_closed_if_active_delivery_is_rejected(redis: Redis) -> None:
    class RejectOnceChannel(WindowedRecordingChannel):
        reject = True

        async def send_active(self, route: DeliveryRouteInput, message: DeliveryMessage) -> None:
            if self.reject:
                raise SendRejected("active send rejected")
            await super().send_active(route, message)

    manager, lease = await _lease(redis)
    store = ReplyStore(redis)
    channel = RejectOnceChannel()
    executor = CommandExecutor(adapter=channel, leases=manager, replies=store, owner_id=manager.owner_id)
    run_id = uuid.uuid4()
    message_id = "target-missing-on-terminal"
    target = {"tenant_id": TENANT, "bot_id": BOT, "message_id": message_id}
    terminal = _command(
        DeliveryKind.TERMINAL, message_id=message_id, run_id=run_id,
        delivery_key=f"run:{run_id}:terminal", text="final result",
    )

    assert (await executor.execute(terminal)).status is CommandStatus.FAILED
    assert not await store.is_finished(**target)
    await store.remember_message(**target, reply_ref="late-callback", epoch=lease.epoch)
    assert await store.resolve_message(**target) is None
    assert channel.streams == []

    channel.reject = False
    assert (await executor.execute(terminal)).status is CommandStatus.DEGRADED
    assert await store.is_finished(**target)
    assert channel.actives == ["final result"]


async def test_windowed_reply_cannot_borrow_another_target_after_takeover(redis: Redis) -> None:
    manager, old_lease = await _lease(redis, ttl=20.0)
    store = ReplyStore(redis)
    message_id = "window-old-epoch"
    await store.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id=message_id,
        reply_ref="req-before-takeover", epoch=old_lease.epoch,
    )
    assert await manager.release(old_lease)
    replacement = RedisLeaseManager(redis, owner_id="replacement", ttl_sec=20.0)
    lease = await replacement.acquire(TENANT, BOT)
    assert lease is not None and lease.epoch > old_lease.epoch

    await store.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id="window-other-message",
        reply_ref="req-other-message", epoch=lease.epoch,
    )
    await store.remember_message(
        tenant_id="different-tenant", bot_id=BOT, message_id=message_id,
        reply_ref="req-other-tenant", epoch=lease.epoch,
    )
    channel = WindowedRecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=replacement, replies=store, owner_id=replacement.owner_id,
    )
    result = await executor.execute(_command(DeliveryKind.DELTA, message_id=message_id))
    assert result.code == "REPLY_REF_EXPIRED"
    assert channel.streams == []
    receipt = _command(DeliveryKind.TEXT, message_id=message_id, text="附件批次未处理")
    assert (await executor.execute(receipt)).status is CommandStatus.DELIVERED
    assert channel.replies == [("req-before-takeover", "附件批次未处理")]
    assert channel.actives == []


async def test_window_start_is_preserved_before_first_ack(redis: Redis) -> None:
    _, lease = await _lease(redis)
    store = ReplyStore(redis)
    target = {"tenant_id": TENANT, "bot_id": BOT, "message_id": "window-no-ack"}
    await store.remember_message(**target, reply_ref="req-original", epoch=lease.epoch)
    options = {"reply_ref": "req-original", "epoch": lease.epoch, "window_sec": 600}
    first_attempt = await store.start_stream_window(**target, **options)
    assert first_attempt is not None
    key = store.message_key(**target)
    assert await redis.hget(key, "stream_acknowledged") is None
    assert await store.start_stream_window(**target, **options) == first_attempt
    await store.acknowledge_stream(**target, started_ms=first_attempt, epoch=lease.epoch)
    assert await redis.hget(key, "stream_acknowledged") == "1"


async def test_handoff_close_preserves_first_terminal_delivery(redis: Redis) -> None:
    manager, lease = await _lease(redis)
    store = ReplyStore(redis)
    channel = WindowedRecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=store, owner_id=manager.owner_id,
    )
    message_id = "handoff-closed"
    target = {"tenant_id": TENANT, "bot_id": BOT, "message_id": message_id}
    await store.remember_message(**target, reply_ref="req-original", epoch=lease.epoch)
    await redis.hset(store.message_key(**target), "handoff_state", "closed")
    assert not await store.is_finished(**target)

    late = _command(DeliveryKind.DELTA, message_id=message_id, text="late")
    assert (await executor.execute(late)).status is CommandStatus.ACCEPTED
    run_id = uuid.uuid4()
    terminal = _command(DeliveryKind.TERMINAL, message_id=message_id, run_id=run_id,
                        delivery_key=f"run:{run_id}:terminal", text="done")
    result = await executor.execute(terminal)
    assert result.status is CommandStatus.DEGRADED
    await executor.remember_delivery(terminal, result)
    replay = terminal.model_copy(update={"command_id": uuid.uuid4()})
    assert (await executor.execute(replay)).status is CommandStatus.DEGRADED
    assert channel.streams == []
    assert channel.actives == ["done"]


@pytest.mark.parametrize("ack_unknown", [False, True])
async def test_windowed_terminal_distinguishes_rejection_from_unknown(
    redis: Redis, ack_unknown: bool,
) -> None:
    class FailedAckChannel(WindowedRecordingChannel):
        async def send_reply_stream(
            self, route: DeliveryRouteInput, reply_ref: str, stream_id: str,
            text: str, *, finish: bool,
        ) -> None:
            await super().send_reply_stream(route, reply_ref, stream_id, text, finish=finish)
            if ack_unknown:
                raise SendOutcomeUnknown("ack lost")
            raise SendRejected("846608")

    manager, lease = await _lease(redis)
    store = ReplyStore(redis)
    channel = FailedAckChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=store, owner_id=manager.owner_id,
    )
    message_id = f"terminal-failed-{ack_unknown}"
    await store.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id=message_id, reply_ref="req-original", epoch=lease.epoch,
    )
    run_id = uuid.uuid4()
    terminal = _command(DeliveryKind.TERMINAL, message_id=message_id, run_id=run_id,
                        delivery_key=f"run:{run_id}:terminal", text="done")
    result = await executor.execute(terminal)
    assert result.status is (CommandStatus.UNKNOWN if ack_unknown else CommandStatus.DEGRADED)
    await executor.remember_delivery(terminal, result)
    replay = terminal.model_copy(
        update={"command_id": uuid.uuid4(), "delivery_epoch": 1 if ack_unknown else 0},
    )
    assert (await executor.execute(replay)).status is result.status
    assert channel.streams is not None and len(channel.streams) == 1
    assert channel.actives == ([] if ack_unknown else ["done"])


class FixedRunReader:
    def __init__(self, status: str) -> None:
        self.status = status
        self.calls: list[tuple[uuid.UUID, str]] = []

    async def get_run(self, run_id: uuid.UUID, *, tenant_id: str) -> dict[str, str]:
        self.calls.append((run_id, tenant_id))
        return {"status": self.status}


@pytest.mark.parametrize("run_status", ["RUNNING", "COMPLETED", "WAITING_INPUT"])
async def test_due_window_notice_uses_original_stream_and_live_run_state(
    redis: Redis, run_status: str,
) -> None:
    manager, lease = await _lease(redis, ttl=20)
    store = ReplyStore(redis)
    channel = WindowedRecordingChannel()
    channel.stream_window_sec = 600
    reader = FixedRunReader(run_status)
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=store, owner_id=manager.owner_id, run_reader=reader,
    )
    run_id = uuid.uuid4()
    message_id = f"notice-{run_status}"
    command_fields = {"message_id": message_id, "run_id": run_id, "stream_id": "original-stream"}
    redis_key = store.message_key(TENANT, BOT, message_id)
    index = reply_handoff_index_key(TENANT, BOT)
    await store.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id=message_id, reply_ref="req-original", epoch=lease.epoch,
    )
    initial = _command(DeliveryKind.DELTA, text="visible text", **command_fields)
    assert (await executor.execute(initial)).status is CommandStatus.DELIVERED
    notice = (
        "企微流式回复即将达到 10 分钟上限，任务将在后台继续执行，完成后会在本会话发送结果，"
        "请勿重复发起新对话。如需终止，请发送 /stop"
    )
    registration = _command(DeliveryKind.BIND_REPLY_WINDOW, text=notice, **command_fields)
    assert (await executor.execute(registration)).status is CommandStatus.ACCEPTED
    origin = int(await redis.hget(redis_key, "stream_started_ms"))
    assert await redis.zscore(index, message_id) == origin + 595_000

    runner = OutboundRunner(redis, executor=executor, leases=manager)
    runner.set_bots(((TENANT, BOT),))
    await runner._dispatch_handoffs()
    assert reader.calls == []
    await redis.zadd(index, {message_id: await store.server_time_ms()})
    await runner._dispatch_handoffs()
    await runner._dispatch_handoffs()
    assert reader.calls == [(run_id, TENANT)]
    if run_status != "RUNNING":
        assert channel.streams == [("req-original", "original-stream", "visible text", False)]
        return
    assert channel.streams == [
        ("req-original", "original-stream", "visible text", False),
        ("req-original", "original-stream", f"visible text\n\n{notice}", True),
    ]
    assert await store.handoff_state(tenant_id=TENANT, bot_id=BOT, message_id=message_id) == "closed"
    assert not await store.is_finished(tenant_id=TENANT, bot_id=BOT, message_id=message_id)
    finish = _command(DeliveryKind.TERMINAL, text="complete", **command_fields)
    assert (await executor.execute(finish)).status is CommandStatus.DEGRADED
    assert channel.actives == ["complete"]


async def test_notice_bound_before_first_frame_is_scheduled_on_ack(redis: Redis) -> None:
    manager, lease = await _lease(redis)
    store = ReplyStore(redis)
    channel = WindowedRecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=store, owner_id=manager.owner_id,
        run_reader=FixedRunReader("RUNNING"),
    )
    run_id = uuid.uuid4()
    message_id = "bind-before-ack"
    command_fields = {"message_id": message_id, "run_id": run_id, "stream_id": "original-stream"}
    await store.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id=message_id, reply_ref="req-original", epoch=lease.epoch,
    )
    await executor.execute(_command(DeliveryKind.BIND_REPLY_WINDOW, text="continue", **command_fields))
    index = reply_handoff_index_key(TENANT, BOT)
    assert await redis.zscore(index, message_id) is None
    await executor.execute(_command(DeliveryKind.DELTA, text="body", **command_fields))
    assert await redis.zscore(index, message_id) is not None


async def test_unknown_handoff_waits_for_hard_expiry_before_sending_result(redis: Redis) -> None:
    class LostNoticeAckChannel(WindowedRecordingChannel):
        async def send_reply_stream(
            self, route: DeliveryRouteInput, reply_ref: str, stream_id: str,
            text: str, *, finish: bool,
        ) -> None:
            await super().send_reply_stream(route, reply_ref, stream_id, text, finish=finish)
            if finish:
                raise SendOutcomeUnknown("notice acknowledgement lost")

    manager, lease = await _lease(redis)
    store = ReplyStore(redis)
    channel = LostNoticeAckChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=store, owner_id=manager.owner_id,
        run_reader=FixedRunReader("RUNNING"),
    )
    message_id = "unknown-notice"
    fields = {"message_id": message_id, "run_id": uuid.uuid4(), "stream_id": "original-stream"}
    await store.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id=message_id, reply_ref="req-original", epoch=lease.epoch,
    )
    await executor.execute(_command(DeliveryKind.DELTA, text="body", **fields))
    await executor.execute(_command(DeliveryKind.BIND_REPLY_WINDOW, text="notice", **fields))
    await executor.handoff_once(TENANT, BOT, message_id)
    assert await store.handoff_state(tenant_id=TENANT, bot_id=BOT, message_id=message_id) == "unknown"
    terminal = _command(
        DeliveryKind.TERMINAL, text="done", delivery_key=f"run:{fields['run_id']}:terminal", **fields,
    )
    assert (await executor.execute(terminal)).status is CommandStatus.RETRY
    assert channel.actives == []

    deadline = await store.server_time_ms() - 1
    await redis.hset(store.message_key(TENANT, BOT, message_id), "stream_deadline_ms", deadline)
    assert (await executor.execute(terminal)).status is CommandStatus.DEGRADED
    assert channel.actives == ["done"]


async def test_text_with_valid_reply_ref_uses_in_session_reply(redis: Redis) -> None:
    manager, lease = await _lease(redis)
    replies = ReplyStore(redis)
    await replies.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id="m-1", reply_ref="req-1", epoch=lease.epoch
    )
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    command = _command(
        DeliveryKind.TEXT, reply_ref="req-1", epoch=lease.epoch, text="answer"
    )
    result = await executor.execute(command)
    assert result.status is CommandStatus.DELIVERED
    assert channel.replies == [("req-1", "answer")]
    assert channel.actives == []


async def test_expired_reply_ref_degrades_to_active_send(redis: Redis) -> None:
    manager, lease = await _lease(redis)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    command = _command(
        DeliveryKind.TEXT, reply_ref="req-expired", epoch=lease.epoch, text="answer"
    )
    result = await executor.execute(command)
    assert result.status is CommandStatus.DEGRADED
    assert result.code == "REPLY_REF_EXPIRED"
    assert channel.actives == ["answer"], "过期回调必须走主动发送，不能丢内容"
    assert channel.replies == [], "不得把消息挂到别的 req_id 上"


async def test_stale_epoch_is_degraded_and_not_sent_to_old_callback(redis: Redis) -> None:
    manager, lease = await _lease(redis, epoch=10)
    assert lease.epoch == 11
    replies = ReplyStore(redis)
    await replies.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id="m-1", reply_ref="req-1", epoch=lease.epoch
    )
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    command = _command(
        DeliveryKind.TEXT, reply_ref="req-1", epoch=lease.epoch - 1, text="old"
    )
    result = await executor.execute(command)
    assert result.status is CommandStatus.DEGRADED
    assert channel.replies == []
    assert channel.actives == ["old"]


async def test_stream_deltas_without_reply_ref_are_buffered_and_sent_once(redis: Redis) -> None:
    manager, lease = await _lease(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel,
        leases=manager,
        replies=ReplyStore(redis),
        owner_id=manager.owner_id,
    )
    run_id = uuid.uuid4()
    first = await executor.execute(
        _command(DeliveryKind.DELTA, run_id=run_id, text="你", epoch=lease.epoch)
    )
    second = await executor.execute(
        _command(DeliveryKind.DELTA, run_id=run_id, text="好", epoch=lease.epoch)
    )
    terminal = await executor.execute(
        _command(DeliveryKind.TERMINAL, run_id=run_id, text="！", epoch=lease.epoch)
    )
    assert first.status is CommandStatus.ACCEPTED
    assert second.status is CommandStatus.ACCEPTED
    assert terminal.status is CommandStatus.DELIVERED
    assert channel.actives == ["你好！"], "没有回调时只能在终态主动发送一次"


async def test_same_delivery_key_fans_out_to_each_target(redis: Redis) -> None:
    """同一 delivery_key 扇出到两个 bot：回执必须按 target_key 分开。

    回归：回执键只看 (tenant, delivery_key) 时，第二个 bot 的命令命中第一条的回执，
    Connector 直接重放 DELIVERED 而不再发送——Gateway/Runtime 两侧都显示已送达。
    """
    manager, lease = await _lease(redis)
    other_bot = "e2e-connector-bot-2"
    other_lease = await manager.acquire(TENANT, other_bot)
    assert other_lease is not None
    replies = ReplyStore(redis)
    key = f"execution:{uuid.uuid4()}:final"
    channel = RecordingChannel(bots=(other_bot,))
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )

    first_command = _command(
        DeliveryKind.TEXT,
        text="first",
        delivery_key=key,
        target_key="WECOM:first",
        epoch=lease.epoch,
    )
    first = await executor.execute(first_command)
    await executor.remember_delivery(first_command, first)
    second_command = _command(
        DeliveryKind.TEXT,
        text="second",
        bot_id=other_bot,
        delivery_key=key,
        target_key="WECOM:second",
        epoch=other_lease.epoch,
    )
    second = await executor.execute(second_command)
    await executor.remember_delivery(second_command, second)

    assert first.status is CommandStatus.DELIVERED
    assert second.status is CommandStatus.DELIVERED
    assert channel.actives == ["first", "second"], "两个目标都必须真实发送"

    replay_command = _command(
        DeliveryKind.TEXT,
        text="first",
        delivery_key=key,
        target_key="WECOM:first",
        epoch=lease.epoch,
    )
    replay = await executor.execute(replay_command)
    assert replay.status is CommandStatus.DELIVERED
    assert channel.actives == ["first", "second"], "同一目标的重放不得再次发送"

    for target_key in ("WECOM:first", "WECOM:second"):
        assert (
            await replies.delivery_receipt(
                tenant_id=TENANT, delivery_key=key, target_key=target_key
            )
            is not None
        ), f"{target_key} 必须有独立回执"


async def test_outbound_runner_consumes_command_and_writes_result(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    await replies.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id="m-1", reply_ref="req-1", epoch=lease.epoch
    )
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    runner = OutboundRunner(
        redis, executor=executor, leases=manager, batch=8, max_age_sec=600
    )
    runner.set_bots(((TENANT, BOT),))
    command = _command(DeliveryKind.TEXT, reply_ref="req-1", epoch=lease.epoch, text="runner")
    await redis.xadd(
        outbound_stream_key_for(TENANT, BOT),
        {"event": command.model_dump_json()},
        maxlen=1000,
        approximate=True,
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        deadline = time.monotonic() + 5
        result_key = command_result_key(command.command_id)
        while time.monotonic() < deadline and not await redis.exists(result_key):
            await asyncio.sleep(0.05)
        assert await redis.exists(result_key), "OutboundRunner 必须回写结果"
        payload = await redis.get(result_key)
        assert payload is not None
        assert json.loads(payload)["status"] == "DELIVERED"
        assert channel.replies == [("req-1", "runner")]
        assert await redis.get(f"muad:connector:outbound-cursor:{TENANT}:{BOT}")
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.release(lease)


async def test_outbound_runner_fences_when_not_owner(redis: Redis) -> None:
    manager, lease = await _lease(redis, owner="owner-a", ttl=5.0)
    executor = CommandExecutor(
        adapter=RecordingChannel(),
        leases=manager,
        replies=ReplyStore(redis),
        owner_id="owner-b",
    )
    command = _command(DeliveryKind.TEXT, text="no")
    result = await executor.execute(command)
    assert result.status is CommandStatus.FENCED
    assert result.code == "LEASE_LOST"


async def test_route_of_preserves_external_conversation() -> None:
    command = _command(DeliveryKind.TEXT)
    route = route_of(command)
    assert route.external_conversation_id == "chat-1"
    assert route.bot_id == BOT


async def test_outbound_runner_deduplicates_same_command_id(redis: Redis) -> None:
    """同一条命令在 Stream 里出现两次（至少一次投递）：只允许执行一次。"""
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    await replies.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id="m-dup", reply_ref="req-dup", epoch=lease.epoch
    )
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    runner = OutboundRunner(
        redis, executor=executor, leases=manager, batch=8, max_age_sec=600
    )
    runner.set_bots(((TENANT, BOT),))
    command = _command(
        DeliveryKind.TEXT, reply_ref="req-dup", epoch=lease.epoch, text="only-once"
    )
    for _ in range(2):
        await redis.xadd(
            outbound_stream_key_for(TENANT, BOT),
            {"event": command.model_dump_json()},
            maxlen=1000,
            approximate=True,
        )
    task = asyncio.create_task(runner.run_forever())
    try:
        result_key = command_result_key(command.command_id)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not await redis.exists(result_key):
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.5)
        assert channel.replies == [("req-dup", "only-once")], (
            f"同 command_id 只允许发送一次；实际 {channel.replies}"
        )
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.release(lease)


async def test_artifact_command_with_expired_reply_degrades(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=ReplyStore(redis), owner_id=manager.owner_id
    )
    artifact = AttachmentRef(
        storage_key="run/r/a.pdf",
        kind="DOCUMENT",
        media_type="application/pdf",
        size=10,
        checksum="b" * 64,
        artifact_id=uuid.uuid4(),
    )
    command = DeliveryCommand(
        command_id=uuid.uuid4(),
        channel="WECOM",
        tenant_id=TENANT,
        bot_id=BOT,
        run_id=uuid.uuid4(),
        external_user_id="user-1",
        external_conversation_id="chat-1",
        kind=DeliveryKind.ARTIFACT,
        artifact=artifact,
        reply_ref="req-missing",
        epoch=lease.epoch,
        created_at=datetime.now(UTC),
    )
    result = await executor.execute(command)
    assert result.status is CommandStatus.DEGRADED
    assert result.code == "REPLY_REF_EXPIRED"
    assert channel.artifacts == [(artifact, None)], "过期回调时产物必须主动发送"


async def test_outbound_runner_retries_until_bot_connection_is_ready(redis: Redis) -> None:
    """bot 已拿到 lease 但连接还在握手：命令必须留在 Stream，不能写 FAILED。"""
    manager, lease = await _lease(redis, ttl=10.0)
    await redis.delete(
        outbound_cursor_key(TENANT, BOT),
        outbound_stream_key_for(TENANT, BOT),
        outbound_dead_stream_key(),
    )
    channel = RecordingChannel(ready=False)
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel,
            leases=manager,
            replies=ReplyStore(redis),
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    command = _command(DeliveryKind.TEXT, text="wait-connection", epoch=lease.epoch)
    await redis.xadd(
        outbound_stream_key_for(TENANT, BOT),
        {"event": command.model_dump_json()},
        maxlen=1000,
        approximate=True,
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        await asyncio.sleep(0.6)
        assert not await redis.exists(command_result_key(command.command_id))
        assert not await redis.exists(outbound_cursor_key(TENANT, BOT))
        assert await redis.xlen(outbound_dead_stream_key()) == 0
        assert channel.actives == []
        channel.ready = True
        result_key = command_result_key(command.command_id)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and not await redis.exists(result_key):
            await asyncio.sleep(0.1)
        assert await redis.exists(result_key)
        assert json.loads(await redis.get(result_key))["status"] == "DELIVERED"
        assert channel.actives == ["wait-connection"]
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.release(lease)


async def test_outbound_runner_ready_bot_is_not_starved_by_backoff_bot(redis: Redis) -> None:
    """一个 bot 退避重试时，排在前面的它不得阻断同批其他已就绪 bot 的命令。"""
    backoff_bot = "a-backoff-bot"
    ready_bot = "z-ready-bot"
    manager = RedisLeaseManager(redis, owner_id="owner-two-bots", ttl_sec=10.0)
    await redis.delete(outbound_dead_stream_key())
    for bot_id in (backoff_bot, ready_bot):
        await redis.delete(
            lease_key(TENANT, bot_id), lease_epoch_key(TENANT, bot_id),
            outbound_stream_key_for(TENANT, bot_id), outbound_cursor_key(TENANT, bot_id),
        )
    leases = [await manager.acquire(TENANT, bot_id) for bot_id in (backoff_bot, ready_bot)]
    assert all(lease is not None for lease in leases)

    class ReadyOnly(RecordingChannel):
        def has_bot(self, bot_id: str) -> bool:
            return bot_id == ready_bot

    channel = ReadyOnly(bot=ready_bot, ready=True)
    executor = CommandExecutor(
        adapter=channel,
        leases=manager,
        replies=ReplyStore(redis),
        owner_id=manager.owner_id,
    )
    runner = OutboundRunner(
        redis, executor=executor, leases=manager, batch=8, max_age_sec=600
    )
    runner.set_bots(((TENANT, backoff_bot), (TENANT, ready_bot)))
    blocked = _command(DeliveryKind.TEXT, bot_id=backoff_bot, text="blocked")
    ready = _command(DeliveryKind.TEXT, bot_id=ready_bot, text="ready")
    for bot_id, command in ((backoff_bot, blocked), (ready_bot, ready)):
        await redis.xadd(
            outbound_stream_key_for(TENANT, bot_id),
            {"event": command.model_dump_json()},
            maxlen=1000,
            approximate=True,
        )
    task = asyncio.create_task(runner.run_forever())
    try:
        result_key = command_result_key(ready.command_id)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and not await redis.exists(result_key):
            await asyncio.sleep(0.05)
        assert await redis.exists(result_key)
        assert json.loads(await redis.get(result_key))["status"] == "DELIVERED"
        assert channel.actives == ["ready"]
        assert not await redis.exists(command_result_key(blocked.command_id))
        assert not await redis.exists(outbound_cursor_key(TENANT, backoff_bot))
        assert await redis.xlen(outbound_dead_stream_key()) == 0
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for lease in leases:
            if lease is not None:
                await manager.release(lease)


async def test_outbound_runner_backoff_bot_does_not_throttle_ready_bot_throughput(
    redis: Redis,
) -> None:
    """健康 bot 有积压时不能被另一个长期退避 bot 的全局 1s sleep 拖慢。"""
    backoff_bot = "a-backoff-bot"
    ready_bot = "z-ready-bot"
    manager = RedisLeaseManager(redis, owner_id="owner-throughput", ttl_sec=10.0)
    await redis.delete(outbound_dead_stream_key())
    for bot_id in (backoff_bot, ready_bot):
        await redis.delete(
            lease_key(TENANT, bot_id), lease_epoch_key(TENANT, bot_id),
            outbound_stream_key_for(TENANT, bot_id), outbound_cursor_key(TENANT, bot_id),
        )
    leases = [await manager.acquire(TENANT, bot_id) for bot_id in (backoff_bot, ready_bot)]
    assert all(lease is not None for lease in leases)

    class ReadyOnly(RecordingChannel):
        def has_bot(self, bot_id: str) -> bool:
            return bot_id == ready_bot

    channel = ReadyOnly(bot=ready_bot, ready=True)
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=ReplyStore(redis), owner_id=manager.owner_id
    )
    runner = OutboundRunner(
        redis, executor=executor, leases=manager, batch=1, max_age_sec=600
    )
    runner.set_bots(((TENANT, backoff_bot), (TENANT, ready_bot)))
    blocked = _command(DeliveryKind.TEXT, bot_id=backoff_bot, text="blocked")
    await redis.xadd(
        outbound_stream_key_for(TENANT, backoff_bot),
        {"event": blocked.model_dump_json()},
        maxlen=1000,
        approximate=True,
    )
    ready_commands = [
        _command(DeliveryKind.TEXT, bot_id=ready_bot, text=f"ready-{index}")
        for index in range(5)
    ]
    for command in ready_commands:
        await redis.xadd(
            outbound_stream_key_for(TENANT, ready_bot),
            {"event": command.model_dump_json()},
            maxlen=1000,
            approximate=True,
        )
    task = asyncio.create_task(runner.run_forever())
    started = time.monotonic()
    try:
        result_keys = [command_result_key(command.command_id) for command in ready_commands]
        deadline = started + 2.5
        while time.monotonic() < deadline:
            if all([await redis.exists(key) for key in result_keys]):
                break
            await asyncio.sleep(0.02)
        assert all([await redis.exists(key) for key in result_keys]), "健康 bot 积压应连续消费"
        assert time.monotonic() - started < 2.5
        assert channel.actives == [f"ready-{index}" for index in range(5)]
        assert not await redis.exists(command_result_key(blocked.command_id))
        assert await redis.xlen(outbound_dead_stream_key()) == 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        runner.stop()
        for lease in leases:
            if lease is not None:
                await manager.release(lease)


def _artifact_ref(name: str) -> AttachmentRef:
    return AttachmentRef(
        storage_key=f"outbound/{name}",
        kind="DOCUMENT",
        media_type="application/pdf",
        size=1,
        filename=name,
        checksum="sha256:" + "a" * 64,
        artifact_id=uuid.uuid4(),
    )


async def test_partial_failed_receipt_replays_parts_and_blocks_resend(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)

    class _RejectSecondAttachment(RecordingChannel):
        async def deliver_artifact_with_target(
            self,
            route: DeliveryRouteInput,
            artifact: AttachmentRef,
            *,
            tenant_id: str,
            run_id: str | None,
            reply_ref: str | None,
            file_only: bool = False,
        ) -> tuple[str, str | None]:
            result = await super().deliver_artifact_with_target(
                route,
                artifact,
                tenant_id=tenant_id,
                run_id=run_id,
                reply_ref=reply_ref,
                file_only=file_only,
            )
            if len(self.artifacts or ()) == 2:
                raise SendRejected("40008")
            return result

    channel = _RejectSecondAttachment()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    first_attachment, second_attachment = _artifact_ref("a.pdf"), _artifact_ref("b.pdf")
    command = _command(
        DeliveryKind.TEXT,
        text="正文",
        attachments=(first_attachment, second_attachment),
        delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:target",
        delivery_epoch=1,
        epoch=lease.epoch,
    )
    try:
        first = await executor.execute(command)
        assert first.status is CommandStatus.FAILED
        assert len(first.parts) == 3
        assert channel.actives == ["正文"]

        await executor.remember_delivery(command, first)
        replay = await executor.execute(command)
        assert replay.status is CommandStatus.FAILED
        assert replay.parts == first.parts
        assert channel.actives == ["正文"]

        upgraded = command.model_copy(
            update={"command_id": uuid.uuid4(), "delivery_epoch": 2}
        )
        replay_upgraded = await executor.execute(upgraded)
        assert replay_upgraded.status is CommandStatus.FAILED
        assert replay_upgraded.parts == first.parts
        assert channel.actives == ["正文"]
        assert len(channel.artifacts or ()) == 2
    finally:
        await manager.release(lease)


async def test_degraded_receipt_replays_fallback_url_and_parts(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)

    class _DegradedLinkChannel(RecordingChannel):
        async def deliver_artifact_with_target(
            self,
            route: DeliveryRouteInput,
            artifact: AttachmentRef,
            *,
            tenant_id: str,
            run_id: str | None,
            reply_ref: str | None,
            file_only: bool = False,
        ) -> tuple[str, str | None]:
            await super().deliver_artifact_with_target(
                route,
                artifact,
                tenant_id=tenant_id,
                run_id=run_id,
                reply_ref=reply_ref,
                file_only=file_only,
            )
            return "DEGRADED", "https://example.invalid/link"

    channel = _DegradedLinkChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    command = _command(
        DeliveryKind.TEXT,
        text="正文",
        attachments=(_artifact_ref("c.pdf"),),
        delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:target",
        delivery_epoch=1,
        epoch=lease.epoch,
    )
    try:
        first = await executor.execute(command)
        assert first.status is CommandStatus.DEGRADED
        assert first.fallback_url == "https://example.invalid/link"
        assert len(first.parts) == 2

        await executor.remember_delivery(command, first)
        replay = await executor.execute(command)
        assert replay.status is CommandStatus.DEGRADED
        assert replay.fallback_url == first.fallback_url
        assert replay.parts == first.parts
        assert channel.actives == ["正文"]
        assert len(channel.artifacts or ()) == 1
    finally:
        await manager.release(lease)


async def test_failed_receipt_without_dispatched_parts_allows_higher_epoch_retry(
    redis: Redis,
) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)

    class _RejectAllAttachments(RecordingChannel):
        async def deliver_artifact_with_target(
            self,
            route: DeliveryRouteInput,
            artifact: AttachmentRef,
            *,
            tenant_id: str,
            run_id: str | None,
            reply_ref: str | None,
            file_only: bool = False,
        ) -> tuple[str, str | None]:
            await super().deliver_artifact_with_target(
                route,
                artifact,
                tenant_id=tenant_id,
                run_id=run_id,
                reply_ref=reply_ref,
                file_only=file_only,
            )
            raise SendRejected("40008")

    channel = _RejectAllAttachments()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    command = _command(
        DeliveryKind.TEXT,
        text="",
        attachments=(_artifact_ref("x.pdf"), _artifact_ref("y.pdf")),
        delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:target",
        delivery_epoch=1,
        epoch=lease.epoch,
    )
    try:
        first = await executor.execute(command)
        assert first.status is CommandStatus.FAILED
        assert first.parts
        assert all(part.status in {"FAILED", "CANCELLED"} for part in first.parts)
        await executor.remember_delivery(command, first)

        upgraded = command.model_copy(
            update={"command_id": uuid.uuid4(), "delivery_epoch": 2}
        )
        replay = await executor.execute(upgraded)
        assert replay.status is CommandStatus.FAILED
        assert len(channel.artifacts or ()) == 2
    finally:
        await manager.release(lease)


@pytest.mark.parametrize(
    "mapping",
    [
        {"delivery_epoch": "1", "status": "FAILED"},
        {"delivery_epoch": "bad", "status": "FAILED", "parts": "[]"},
        {
            "delivery_epoch": "1",
            "status": "FAILED",
            "parts": '[{"kind":"ATTACHMENT","ordinal":1,"status":"UNKNOWN"}]',
        },
    ],
)
async def test_corrupt_or_insufficient_receipt_is_unknown_and_blocks_resend(
    redis: Redis, mapping: dict[str, str]
) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:corrupt"
    await redis.hset(replies.delivery_key(TENANT, key, target), mapping=mapping)
    command = _command(
        DeliveryKind.TEXT,
        text="must-not-send",
        delivery_key=key,
        target_key=target,
        delivery_epoch=2,
        epoch=lease.epoch,
    )
    try:
        result = await executor.execute(command)
        assert result.status is CommandStatus.UNKNOWN
        assert channel.actives == []
    finally:
        await manager.release(lease)


async def test_outbound_runner_failed_delivery_releases_placement_for_retry(
    redis: Redis,
) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    stream_key = outbound_stream_key_for(TENANT, BOT)
    await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())

    class _FailOnceActiveChannel(RecordingChannel):
        def __init__(self) -> None:
            super().__init__()
            self.failed = False

        async def send_active(self, route: DeliveryRouteInput, message: DeliveryMessage) -> None:
            if not self.failed:
                self.failed = True
                raise SendRejected("40008")
            assert self.actives is not None
            self.actives.append(message.text)

    channel = _FailOnceActiveChannel()
    replies = ReplyStore(redis)
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:placement"
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    first = _command(
        DeliveryKind.TEXT,
        text="first",
        delivery_key=key,
        target_key=target,
        delivery_epoch=1,
        epoch=lease.epoch,
    )
    await redis.xadd(
        stream_key, {"event": first.model_dump_json()}, maxlen=1000, approximate=True
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        async with asyncio.timeout(5):
            while not await redis.exists(command_result_key(first.command_id)):
                await asyncio.sleep(0.05)
        first_result = json.loads(await redis.get(command_result_key(first.command_id)))
        assert first_result["status"] == "FAILED"
        placement_key = replies.delivery_inflight_key(TENANT, key, target)
        assert not await redis.exists(placement_key)

        second = first.model_copy(
            update={"command_id": uuid.uuid4(), "delivery_epoch": 2, "text": "second"}
        )
        await redis.xadd(
            stream_key, {"event": second.model_dump_json()}, maxlen=1000, approximate=True
        )
        async with asyncio.timeout(5):
            while not await redis.exists(command_result_key(second.command_id)):
                await asyncio.sleep(0.05)
        second_result = json.loads(await redis.get(command_result_key(second.command_id)))
        assert second_result["status"] == "DELIVERED"
        assert channel.actives == ["second"]
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.release(lease)


async def test_delivered_receipt_blocks_higher_epoch_resend(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    command = _command(
        DeliveryKind.TEXT,
        text="once",
        delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:target",
        delivery_epoch=1,
        epoch=lease.epoch,
    )
    try:
        first = await executor.execute(command)
        assert first.status is CommandStatus.DELIVERED
        assert channel.actives == ["once"]

        await executor.remember_delivery(command, first)
        upgraded = command.model_copy(
            update={"command_id": uuid.uuid4(), "delivery_epoch": 2}
        )
        replay = await executor.execute(upgraded)
        assert replay.status is CommandStatus.DELIVERED
        assert channel.actives == ["once"]
    finally:
        await manager.release(lease)


async def test_outbound_runner_lost_owner_does_not_write_result_or_cursor(redis: Redis) -> None:
    await redis.delete(
        f"muad:connector:outbound-cursor:{TENANT}:{BOT}",
        outbound_stream_key_for(TENANT, BOT),
        lease_key(TENANT, BOT),
        lease_epoch_key(TENANT, BOT),
    )
    owner = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=10.0)
    lease = await owner.acquire(TENANT, BOT)
    assert lease is not None
    loser = RedisLeaseManager(redis, owner_id="owner-b", ttl_sec=10.0)
    channel = RecordingChannel()
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=loser, replies=ReplyStore(redis), owner_id="owner-b"
        ),
        leases=loser,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    command = _command(DeliveryKind.TEXT, text="not-mine", epoch=lease.epoch)
    await redis.xadd(
        outbound_stream_key_for(TENANT, BOT),
        {"event": command.model_dump_json()},
        maxlen=1000,
        approximate=True,
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        await asyncio.sleep(0.6)
        assert not await redis.exists(command_result_key(command.command_id))
        assert not await redis.exists(f"muad:connector:outbound-cursor:{TENANT}:{BOT}")
        assert channel.actives == []
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await owner.release(lease)


async def test_runner_cancel_during_attachment_keeps_receipt_and_blocks_resend(
    redis: Redis,
) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:cancel-during-attachment"
    entered = asyncio.Event()

    class _BlockingAttachmentChannel(RecordingChannel):
        async def deliver_artifact_with_target(
            self,
            route: DeliveryRouteInput,
            artifact: AttachmentRef,
            *,
            tenant_id: str,
            run_id: str | None,
            reply_ref: str | None,
            file_only: bool = False,
        ) -> tuple[str, str | None]:
            entered.set()
            await asyncio.Event().wait()
            return "DELIVERED", None

    channel = _BlockingAttachmentChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    runner = OutboundRunner(
        redis,
        executor=executor,
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    await redis.delete(
        outbound_stream_key_for(TENANT, BOT),
        outbound_cursor_key(TENANT, BOT),
        outbound_dead_stream_key(),
    )
    command = _command(
        DeliveryKind.TEXT,
        text="hello",
        attachments=(_artifact_ref("cancel.pdf"),),
        delivery_key=key,
        target_key=target,
        delivery_epoch=1,
        epoch=lease.epoch,
    )
    await redis.xadd(
        outbound_stream_key_for(TENANT, BOT),
        {"event": command.model_dump_json()},
        maxlen=1000,
        approximate=True,
    )
    task = asyncio.create_task(runner.run_forever())
    placement_key = replies.delivery_inflight_key(TENANT, key, target)
    receipt_key = replies.delivery_key(TENANT, key, target)
    try:
        async with asyncio.timeout(5):
            await entered.wait()
        assert await redis.exists(placement_key) == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        assert await redis.exists(placement_key) == 1
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None and receipt["status"] == "UNKNOWN"
        assert receipt["delivery_epoch"] == "1"
        parts = json.loads(receipt["parts"])
        assert parts[0]["kind"] == "TEXT" and parts[0]["status"] == "DELIVERED"

        replay = await executor.execute(
            command.model_copy(update={"command_id": uuid.uuid4()})
        )
        assert replay.status is CommandStatus.UNKNOWN
        assert channel.actives == ["hello"]
    finally:
        runner.stop()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await redis.delete(placement_key, receipt_key)
        await manager.release(lease)


async def test_stale_receipt_replay_does_not_lower_epoch_or_allow_resend(
    redis: Redis,
) -> None:
    from muad_contracts import DeliveryPart

    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    runner = OutboundRunner(
        redis,
        executor=executor,
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:stale-epoch"
    await replies.remember_delivery(
        tenant_id=TENANT,
        delivery_key=key,
        target_key=target,
        delivery_epoch=5,
        status="FAILED",
        code="40008",
        detail="rejected before dispatch",
        parts=(
            DeliveryPart(
                kind="ATTACHMENT",
                ordinal=1,
                status="FAILED",
                reason_code="40008",
            ),
            DeliveryPart(
                kind="ATTACHMENT",
                ordinal=2,
                status="CANCELLED",
                reason_code="NOT_ATTEMPTED",
            ),
        ),
    )
    attachments = (_artifact_ref("stale-x.pdf"), _artifact_ref("stale-y.pdf"))
    old = _command(
        DeliveryKind.TEXT,
        text="",
        attachments=attachments,
        delivery_key=key,
        target_key=target,
        delivery_epoch=2,
        epoch=lease.epoch,
    )
    stale = old.model_copy(update={"command_id": uuid.uuid4(), "delivery_epoch": 3})
    stream_key = outbound_stream_key_for(TENANT, BOT)
    await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())
    await redis.xadd(
        stream_key, {"event": old.model_dump_json()}, maxlen=1000, approximate=True
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        async with asyncio.timeout(5):
            while not await redis.exists(command_result_key(old.command_id)):
                await asyncio.sleep(0.05)
        assert json.loads(await redis.get(command_result_key(old.command_id)))["status"] == "FAILED"
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None and receipt["delivery_epoch"] == "5"

        await redis.xadd(
            stream_key, {"event": stale.model_dump_json()}, maxlen=1000, approximate=True
        )
        async with asyncio.timeout(5):
            while not await redis.exists(command_result_key(stale.command_id)):
                await asyncio.sleep(0.05)
        assert json.loads(await redis.get(command_result_key(stale.command_id)))["status"] == "FAILED"
        assert channel.artifacts == []
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.release(lease)


def _stored_part(kind: str, ordinal: int, status: str) -> dict[str, object]:
    return {"kind": kind, "ordinal": ordinal, "status": status, "reason_code": None}


@pytest.mark.parametrize(
    ("status", "text", "attachment_count", "parts", "fallback_url"),
    [
        (
            "FAILED",
            "hello",
            2,
            [_stored_part("ATTACHMENT", 1, "FAILED")],
            None,
        ),
        (
            "DELIVERED",
            "hello",
            2,
            [
                _stored_part("TEXT", 0, "DELIVERED"),
                _stored_part("ATTACHMENT", 1, "FAILED"),
                _stored_part("ATTACHMENT", 2, "DELIVERED"),
            ],
            None,
        ),
        (
            "DEGRADED",
            "",
            1,
            [_stored_part("ATTACHMENT", 1, "DEGRADED")],
            None,
        ),
        ("RETRY", "hello", 0, [], None),
        (
            "FAILED",
            "hello",
            1,
            [_stored_part("ATTACHMENT", 1, "FAILED")],
            None,
        ),
        (
            "FAILED",
            "hello",
            1,
            [
                _stored_part("ATTACHMENT", 0, "FAILED"),
                _stored_part("TEXT", 1, "CANCELLED"),
            ],
            None,
        ),
    ],
)
async def test_incomplete_or_contradictory_receipt_blocks_resend(
    redis: Redis,
    status: str,
    text: str,
    attachment_count: int,
    parts: list[dict[str, object]],
    fallback_url: str | None,
) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = f"WECOM:receipt-{uuid.uuid4()}"
    mapping: dict[str, str] = {
        "delivery_epoch": "1",
        "status": status,
        "code": "MANUAL",
        "detail": "manual receipt",
        "parts": json.dumps(parts),
    }
    if fallback_url is not None:
        mapping["fallback_url"] = fallback_url
    await redis.hset(replies.delivery_key(TENANT, key, target), mapping=mapping)
    command = _command(
        DeliveryKind.TEXT,
        text=text,
        attachments=tuple(_artifact_ref(f"v{index}.pdf") for index in range(attachment_count)),
        delivery_key=key,
        target_key=target,
        delivery_epoch=2,
        epoch=lease.epoch,
    )
    try:
        result = await executor.execute(command)
        assert result.status is CommandStatus.UNKNOWN
        assert channel.actives == []
        assert channel.artifacts == []
    finally:
        await manager.release(lease)


async def test_stale_executor_cannot_send_after_takeover(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    real_store = ReplyStore(redis)
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:atomic-takeover"
    entered = asyncio.Event()
    release = asyncio.Event()

    class _PausingStore(ReplyStore):
        async def start_delivery_attempt(self, **kwargs: object) -> int:
            entered.set()
            await release.wait()
            return await super().start_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    store_a = _PausingStore(redis)
    channel_a = RecordingChannel()
    channel_b = RecordingChannel()
    executor_a = CommandExecutor(
        adapter=channel_a, leases=manager, replies=store_a, owner_id=manager.owner_id
    )
    executor_b = CommandExecutor(
        adapter=channel_b, leases=manager, replies=real_store, owner_id=manager.owner_id
    )
    first = _command(
        DeliveryKind.TEXT,
        text="hello",
        delivery_key=key,
        target_key=target,
        delivery_epoch=2,
        epoch=lease.epoch,
    )
    second = first.model_copy(update={"command_id": uuid.uuid4(), "delivery_epoch": 3})
    try:
        task_a = asyncio.create_task(executor_a.execute(first))
        async with asyncio.timeout(5):
            await entered.wait()
        result_b = await executor_b.execute(second)
        assert result_b.status is CommandStatus.DELIVERED
        assert channel_b.actives == ["hello"]
        release.set()
        result_a = await task_a
        assert result_a.status is CommandStatus.DELIVERED
        assert channel_a.actives == []
        receipt = await real_store.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None
        assert receipt["delivery_epoch"] == "3"
        assert receipt["delivery_owner"]
    finally:
        release.set()
        await manager.release(lease)


async def test_progress_persistence_failure_keeps_sent_evidence_and_stops(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)

    class _FailingProgressStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.fail_once = True

        async def record_delivery_part(self, **kwargs: object) -> bool:
            if self.fail_once:
                self.fail_once = False
                raise ConnectionError("progress write failed")
            return await super().record_delivery_part(**kwargs)  # type: ignore[arg-type]

    replies = _FailingProgressStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:progress-failure"
    command = _command(
        DeliveryKind.TEXT,
        text="hello",
        attachments=(_artifact_ref("p1.pdf"), _artifact_ref("p2.pdf")),
        delivery_key=key,
        target_key=target,
        delivery_epoch=1,
        epoch=lease.epoch,
    )
    try:
        result = await executor.execute(command)
        assert result.status is CommandStatus.UNKNOWN
        assert [(part.kind, part.ordinal, part.status) for part in result.parts] == [
            ("TEXT", 0, "DELIVERED")
        ]
        assert channel.actives == ["hello"]
        assert channel.artifacts == []
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None and receipt["status"] == "UNKNOWN"
        assert [part["kind"] for part in json.loads(receipt["parts"])] == ["TEXT"]
        replay = await executor.execute(
            command.model_copy(update={"command_id": uuid.uuid4()})
        )
        assert replay.status is CommandStatus.UNKNOWN
        assert channel.actives == ["hello"]
        assert channel.artifacts == []
    finally:
        await manager.release(lease)


async def test_twenty_attachment_progress_writes_stay_incremental(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)

    class _TrackingStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.start_calls = 0
            self.remember_calls = 0
            self.progress_calls = 0
            self.part_bytes = 0

        async def record_delivery_part(self, **kwargs: object) -> bool:
            self.progress_calls += 1
            part = kwargs["part"]
            self.part_bytes += len(
                json.dumps(part.model_dump(mode="json"), separators=(",", ":"))  # type: ignore[union-attr]
            )
            return await super().record_delivery_part(**kwargs)  # type: ignore[arg-type]

        async def remember_delivery(self, **kwargs: object) -> bool:
            if kwargs.get("atomic_start"):
                self.start_calls += 1
            elif kwargs.get("atomic_part") is None:
                self.remember_calls += 1
                parts = kwargs.get("parts") or ()
                self.part_bytes += len(
                    json.dumps(
                        [part.model_dump(mode="json") for part in parts],  # type: ignore[union-attr]
                        separators=(",", ":"),
                    )
                )
            return await super().remember_delivery(**kwargs)  # type: ignore[arg-type]

    replies = _TrackingStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:twenty"
    attachments = tuple(_artifact_ref(f"many-{index}.pdf") for index in range(20))
    command = _command(
        DeliveryKind.TEXT,
        text="hello",
        attachments=attachments,
        delivery_key=key,
        target_key=target,
        delivery_epoch=1,
        epoch=lease.epoch,
    )
    try:
        result = await executor.execute(command)
        assert result.status is CommandStatus.DELIVERED
        assert len(result.parts) == 21
        assert replies.start_calls == 1
        assert replies.progress_calls == 20
        assert replies.remember_calls == 1
        assert replies.part_bytes < 8_000
        raw = await redis.hgetall(replies.delivery_key(TENANT, key, target))
        assert not any(name.startswith("part:") for name in raw)
    finally:
        await manager.release(lease)


async def test_dead_letter_failure_is_retried_without_resending(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    stream_key = outbound_stream_key_for(TENANT, BOT)
    await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())

    class _FlakyDeadLetterRedis:
        def __init__(self, inner: Redis) -> None:
            self._inner = inner
            self.failed = False

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        async def xadd(self, name: str, *args: object, **kwargs: object):  # type: ignore[override]
            if name == outbound_dead_stream_key() and not self.failed:
                self.failed = True
                raise ConnectionError("dead-letter xadd failed")
            return await self._inner.xadd(name, *args, **kwargs)

    class _AlwaysRejectedChannel(RecordingChannel):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def send_active(self, route: DeliveryRouteInput, message: DeliveryMessage) -> None:
            self.attempts += 1
            raise SendRejected("40008")

    channel = _AlwaysRejectedChannel()
    executor = CommandExecutor(
        adapter=channel,
        leases=manager,
        replies=ReplyStore(redis),
        owner_id=manager.owner_id,
    )
    runner = OutboundRunner(
        _FlakyDeadLetterRedis(redis),  # type: ignore[arg-type]
        executor=executor,
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:dead-letter"
    command = _command(
        DeliveryKind.TEXT,
        text="reject me",
        delivery_key=key,
        target_key=target,
        delivery_epoch=1,
        epoch=lease.epoch,
    )
    await redis.xadd(
        stream_key, {"event": command.model_dump_json()}, maxlen=1000, approximate=True
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        async with asyncio.timeout(5):
            while not await redis.exists(command_result_key(command.command_id)):
                await asyncio.sleep(0.05)
        result = json.loads(await redis.get(command_result_key(command.command_id)))
        assert result["status"] == "FAILED"
        assert channel.attempts == 1
        assert await redis.xlen(outbound_dead_stream_key()) == 1
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())
        await manager.release(lease)


async def test_rejected_atomic_attempt_stops_before_channel(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)

    async def _reject_remember(**kwargs: object) -> bool:
        return False

    replies.remember_delivery = _reject_remember  # type: ignore[method-assign]
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    command = _command(
        DeliveryKind.TEXT,
        text="must-not-send",
        delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:rejected",
        delivery_epoch=2,
        epoch=lease.epoch,
    )
    try:
        result = await executor.execute(command)
        assert result.status is CommandStatus.RETRY
        assert channel.actives == []
        assert channel.artifacts == []
    finally:
        await manager.release(lease)
