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
from collections.abc import Awaitable, Callable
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
from muad_im_connector.lease import BotLease, RedisLeaseManager
from muad_im_connector.outbound import (
    CommandExecutor,
    CommandStatus,
    OutboundRunner,
    ReceiptSettlementPending,
    route_of,
)
from muad_im_connector.reply_store import ReplyStore
from muad_im_core import InboundPublisher, PublishOutcome
from muad_im_gateway.channels.base import ARTIFACT_TOO_SMALL, ArtifactDeliveryError
from muad_message_delivery import delivery_fingerprint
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
) -> tuple[RedisLeaseManager, BotLease]:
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

    async def send_active(
        self,
        route: DeliveryRouteInput,
        message: DeliveryMessage,
        *,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if before_send is not None:
            await before_send()
        assert self.actives is not None
        self.actives.append(message.text)

    async def send_reply_text(
        self,
        route: DeliveryRouteInput,
        reply_ref: str,
        text: str,
        *,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if before_send is not None:
            await before_send()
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
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if before_send is not None:
            await before_send()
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
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[str, str | None]:
        if before_send is not None:
            await before_send()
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

        async def send_active(
            self,
            route: DeliveryRouteInput,
            message: DeliveryMessage,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            if before_send is not None:
                await before_send()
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
    assert not await store.finished_kind(**target)
    await store.remember_message(**target, reply_ref="late-callback", epoch=lease.epoch)
    assert await store.resolve_message(**target) is None
    assert channel.streams == []

    channel.reject = False
    retry = terminal.model_copy(update={"command_id": uuid.uuid4()})
    assert (await executor.execute(retry)).status is CommandStatus.DEGRADED
    assert await store.finished_kind(**target)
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


async def test_expired_run_after_question_delivers_terminal_once(redis: Redis) -> None:
    manager, lease = await _lease(redis)
    store = ReplyStore(redis)
    channel = WindowedRecordingChannel()
    executor = CommandExecutor(adapter=channel, leases=manager, replies=store, owner_id=manager.owner_id)
    message_id = "expired-question"
    target = {"tenant_id": TENANT, "bot_id": BOT, "message_id": message_id}
    await store.remember_message(**target, reply_ref="req-original", epoch=lease.epoch)
    run_id = uuid.uuid4()
    question = _command(
        DeliveryKind.TERMINAL, message_id=message_id, run_id=run_id, text="请选择",
        delivery_key=f"run:{run_id}:message:{uuid.uuid4()}", payload={"question": True},
    )
    assert (await executor.execute(question)).status is CommandStatus.DELIVERED
    assert await store.finished_kind(**target) == "question"
    terminal = _command(
        DeliveryKind.TERMINAL, message_id=message_id, run_id=run_id,
        delivery_key=f"run:{run_id}:terminal", text="执行未完成，等待已过期",
    )
    assert (await executor.execute(terminal)).status is CommandStatus.DEGRADED
    replay = terminal.model_copy(update={"command_id": uuid.uuid4()})
    assert (await executor.execute(replay)).status is CommandStatus.DEGRADED
    assert channel.actives == [terminal.text]
    assert channel.streams is not None and len(channel.streams) == 1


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
    assert not await store.finished_kind(**target)

    late = _command(DeliveryKind.DELTA, message_id=message_id, text="late")
    assert (await executor.execute(late)).status is CommandStatus.ACCEPTED
    run_id = uuid.uuid4()
    terminal = _command(DeliveryKind.TERMINAL, message_id=message_id, run_id=run_id,
                        delivery_key=f"run:{run_id}:terminal", text="done")
    result = await executor.execute(terminal)
    assert result.status is CommandStatus.DEGRADED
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
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            await super().send_reply_stream(
                route, reply_ref, stream_id, text, finish=finish, before_send=before_send
            )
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

    async def get_run(self, run_id: uuid.UUID, *, tenant_id: str) -> dict[str, object]:
        self.calls.append((run_id, tenant_id))
        if self.status == "UNAVAILABLE":
            raise TimeoutError("status unavailable")
        if self.status == "CANCEL_REQUESTED":
            return {"status": "RUNNING", "cancel_requested": True}
        return {"status": self.status}


class _WindowClockStore(ReplyStore):
    """只控制时间源；窗口起点用真实 Redis TIME，所有判断、状态写入和索引均在 Redis 执行。"""

    now_ms: int | None = None

    async def server_time_ms(self) -> int:
        return self.now_ms if self.now_ms is not None else await super().server_time_ms()

    async def _eval(self, script: str, key: str, *args: str | int | float) -> int:
        if self.now_ms is not None:
            seconds, ms = divmod(self.now_ms, 1000)
            script = script.replace("redis.call('TIME')", f"{{{seconds}, {ms * 1000}}}")
        return await super()._eval(script, key, *args)


@dataclass
class _WindowCase:
    store: _WindowClockStore
    manager: RedisLeaseManager
    lease: BotLease
    channel: WindowedRecordingChannel
    executor: CommandExecutor
    target: dict[str, str]
    notice: DeliveryCommand
    frame: DeliveryCommand


@pytest.fixture
async def window_case(redis: Redis) -> _WindowCase:
    manager, lease = await _lease(redis, ttl=20)
    store = _WindowClockStore(redis)
    channel = WindowedRecordingChannel()
    channel.stream_window_sec = 600
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=store, owner_id=manager.owner_id,
        run_reader=FixedRunReader("RUNNING"), frame_min_interval_sec=0,
    )
    message_id = f"window-{uuid.uuid4()}"
    target = {"tenant_id": TENANT, "bot_id": BOT, "message_id": message_id}
    await store.remember_message(**target, reply_ref="req-original", epoch=lease.epoch)
    fields = {"message_id": message_id, "run_id": uuid.uuid4(), "stream_id": "original-stream"}
    return _WindowCase(
        store, manager, lease, channel, executor, target,
        _command(DeliveryKind.BIND_REPLY_WINDOW, text="Keep waiting.", **fields),
        _command(DeliveryKind.DELTA, text="客户甲.xlsx / OK", **fields),
    )


@pytest.mark.parametrize("bind_first", [True, False])
async def test_window_index_requires_both_facts_and_preserves_first_binding_on_replay(
    redis: Redis, window_case: _WindowCase, bind_first: bool,
) -> None:
    case = window_case
    key = case.store.message_key(**case.target)
    index = reply_handoff_index_key(TENANT, BOT)
    message_id = case.target["message_id"]
    first, second = (case.notice, case.frame) if bind_first else (case.frame, case.notice)
    assert not await redis.hexists(key, "stream_started_ms")
    await case.executor.execute(first)
    assert await redis.zscore(index, message_id) is None
    assert bool(await redis.hexists(key, "stream_started_ms")) != bind_first
    await case.executor.execute(second)
    original = await redis.hgetall(key)
    origin = int(original["stream_started_ms"])
    assert int(original["stream_deadline_ms"]) == origin + 600_000
    assert float(original["expires_at"]) * 1000 > origin + 600_000
    assert await redis.zscore(index, message_id) == origin + 595_000

    # 新消费实例重放另一种文案，且确认重复到达。Redis 保留首次绑定、回调及窗口时间。
    replay_store = ReplyStore(redis)
    replay = CommandExecutor(
        adapter=case.channel, leases=case.manager, replies=replay_store,
        owner_id=case.manager.owner_id, run_reader=FixedRunReader("RUNNING"),
    )
    changed = case.notice.model_copy(update={"command_id": uuid.uuid4(), "text": "另一种文案"})
    await replay.execute(changed)
    await replay._acknowledge_stream_frame(case.frame, origin, case.lease, case.frame.text)
    saved = await redis.hgetall(key)
    assert DeliveryCommand.model_validate_json(saved["handoff_binding"]) == case.notice
    assert saved["reply_ref"] == "req-original"
    for field in ("stream_started_ms", "stream_deadline_ms", "expires_at"):
        assert saved[field] == original[field]
    assert await redis.zscore(index, message_id) == origin + 595_000


@pytest.mark.parametrize("acknowledged", [False, True])
async def test_window_later_ack_does_not_restart_initial_attempt(
    redis: Redis, window_case: _WindowCase, acknowledged: bool,
) -> None:
    case = window_case
    await case.executor.execute(case.notice)
    origin = await case.store.start_stream_window(
        **case.target, reply_ref="req-original", epoch=case.lease.epoch, window_sec=600,
    )
    assert origin is not None
    key = case.store.message_key(**case.target)
    assert not await redis.hexists(key, "stream_acknowledged")
    case.store.now_ms = origin + 2_000
    if acknowledged:
        assert (await case.executor.execute(case.frame)).status is CommandStatus.DELIVERED
    score = await redis.zscore(reply_handoff_index_key(TENANT, BOT), case.target["message_id"])
    assert score == (origin + 595_000 if acknowledged else None)
    assert int(await redis.hget(key, "stream_started_ms")) == origin
    assert int(await redis.hget(key, "stream_deadline_ms")) == origin + 600_000
    if not acknowledged:
        case.store.now_ms = origin + 599_999
        assert await case.store.reserve_handoff(case.notice, case.lease.epoch) == 0


@pytest.mark.parametrize("elapsed, budget", [
    (594_999, None), (595_000, 5_000), (599_999, 1), (600_000, 0),
])
async def test_window_due_scan_and_reservation_are_distinct_from_delivery(
    redis: Redis, window_case: _WindowCase, elapsed: int, budget: int | None,
) -> None:
    case = window_case
    await case.executor.execute(case.notice)
    await case.executor.execute(case.frame)
    key = case.store.message_key(**case.target)
    case.store.now_ms = int(await redis.hget(key, "stream_started_ms")) + elapsed
    due = await case.store.due_handoffs(TENANT, BOT, now_ms=case.store.now_ms, limit=100)
    assert (case.target["message_id"] in due) == (budget is not None)
    if budget is not None:
        assert await case.store.reserve_handoff(case.notice, case.lease.epoch) == budget
        assert await case.store.reserve_handoff(case.notice, case.lease.epoch) == 0
    assert await redis.hget(key, "handoff_state") == ("pending" if budget else None)
    assert case.channel.streams == [("req-original", "original-stream", case.frame.text, False)]


@pytest.mark.parametrize("late_binding", [False, True])
@pytest.mark.parametrize("elapsed", [596_000, 600_000])
async def test_window_late_binding_or_ack_keeps_only_the_remaining_time(
    redis: Redis, window_case: _WindowCase, late_binding: bool, elapsed: int,
) -> None:
    case = window_case
    origin = await case.store.start_stream_window(
        **case.target, reply_ref="req-original", epoch=case.lease.epoch, window_sec=600,
    )
    assert origin is not None
    if late_binding:
        await case.executor._acknowledge_stream_frame(case.frame, origin, case.lease, case.frame.text)
    else:
        await case.executor.execute(case.notice)
    index = reply_handoff_index_key(TENANT, BOT)
    message_id = case.target["message_id"]
    assert await redis.zscore(index, message_id) is None
    case.store.now_ms = origin + elapsed
    if late_binding:
        await case.executor.execute(case.notice)
    else:
        await case.executor._acknowledge_stream_frame(case.frame, origin, case.lease, case.frame.text)
    assert await redis.zscore(index, message_id) == origin + 595_000
    due = await case.store.due_handoffs(TENANT, BOT, now_ms=case.store.now_ms, limit=100)
    assert message_id in due
    assert await case.store.reserve_handoff(case.notice, case.lease.epoch) == 600_000 - elapsed


@pytest.mark.parametrize("lost_lease", [True, False])
async def test_window_notice_does_not_reopen_after_terminal_or_lease_takeover(
    redis: Redis, window_case: _WindowCase, lost_lease: bool,
) -> None:
    case = window_case
    await case.executor.execute(case.notice)
    await case.executor.execute(case.frame)
    if lost_lease:
        assert await case.manager.release(case.lease)
        replacement = RedisLeaseManager(redis, owner_id="replacement", ttl_sec=20)
        assert await replacement.acquire(TENANT, BOT) is not None
    else:
        terminal = case.frame.model_copy(update={
            "command_id": uuid.uuid4(), "kind": DeliveryKind.TERMINAL, "text": "done",
            "delivery_key": f"run:{case.frame.run_id}:terminal",
        })
        assert (await case.executor.execute(terminal)).status is CommandStatus.DELIVERED
    before = list(case.channel.streams or [])
    await case.executor.handoff_once(**case.target)
    assert case.channel.streams == before
    assert case.channel.actives == []


@pytest.mark.parametrize("run_status", [
    "RUNNING", "WAITING_TOOL", "COMPLETED", "WAITING_INPUT", "QUEUED",
    "CANCELLED", "CANCEL_REQUESTED", "UNAVAILABLE",
])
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
    if run_status not in {"RUNNING", "WAITING_TOOL"}:
        assert channel.streams == [("req-original", "original-stream", "visible text", False)]
        return
    assert channel.streams == [
        ("req-original", "original-stream", "visible text", False),
        ("req-original", "original-stream", f"visible text\n\n{notice}", True),
    ]
    assert await store.handoff_state(tenant_id=TENANT, bot_id=BOT, message_id=message_id) == "closed"
    assert not await store.finished_kind(tenant_id=TENANT, bot_id=BOT, message_id=message_id)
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
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            await super().send_reply_stream(
                route, reply_ref, stream_id, text, finish=finish, before_send=before_send
            )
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
        tenant_id=TENANT, bot_id=BOT, message_id="stale-message", reply_ref="stale-callback",
        epoch=lease.epoch
    )
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    command = _command(
        DeliveryKind.TEXT, reply_ref="stale-callback", epoch=lease.epoch - 1, text="old"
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
    second_command = _command(
        DeliveryKind.TEXT,
        text="second",
        bot_id=other_bot,
        delivery_key=key,
        target_key="WECOM:second",
        epoch=other_lease.epoch,
    )
    second = await executor.execute(second_command)

    assert first.status is CommandStatus.DELIVERED
    assert second.status is CommandStatus.DELIVERED
    assert channel.actives == ["first", "second"], "两个目标都必须真实发送"

    replay_command = first_command.model_copy(update={"command_id": uuid.uuid4()})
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
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> tuple[str, str | None]:
            result = await super().deliver_artifact_with_target(
                route,
                artifact,
                tenant_id=tenant_id,
                run_id=run_id,
                reply_ref=reply_ref,
                file_only=file_only,
                before_send=before_send,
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
        await _assert_identity_fenced(executor, upgraded)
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
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> tuple[str, str | None]:
            await super().deliver_artifact_with_target(
                route,
                artifact,
                tenant_id=tenant_id,
                run_id=run_id,
                reply_ref=reply_ref,
                file_only=file_only,
                before_send=before_send,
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
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> tuple[str, str | None]:
            await super().deliver_artifact_with_target(
                route,
                artifact,
                tenant_id=tenant_id,
                run_id=run_id,
                reply_ref=reply_ref,
                file_only=file_only,
                before_send=before_send,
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
    command = _command(
        DeliveryKind.TEXT,
        text="must-not-send",
        delivery_key=key,
        target_key=target,
        delivery_epoch=2,
        epoch=lease.epoch,
    )
    mapping["ordered_fingerprint"] = delivery_fingerprint(command)
    await redis.hset(replies.delivery_key(TENANT, key, target), mapping=mapping)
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

        async def send_active(
            self,
            route: DeliveryRouteInput,
            message: DeliveryMessage,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            if before_send is not None:
                await before_send()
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
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None and receipt["phase"] == "final"
        assert receipt["status"] == "FAILED" and receipt["dispatched"] == "1"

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
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> tuple[str, str | None]:
            entered.set()
            await asyncio.Event().wait()
            if before_send is not None:
                await before_send()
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
    receipt_key = replies.delivery_key(TENANT, key, target)
    try:
        async with asyncio.timeout(5):
            await entered.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None and receipt["phase"] == "intent"
        assert receipt["delivery_epoch"] == "1"
        assert receipt["status"] == "UNKNOWN"

        # While the intent is live, a duplicate command only waits.
        replay = await executor.execute(
            command.model_copy(update={"command_id": uuid.uuid4()})
        )
        assert replay.status is CommandStatus.RETRY
        assert replay.code == "DELIVERY_IN_FLIGHT"
        assert channel.actives == ["hello"]

        # Once the abandoned intent deadline passes, the outcome stays unknown.
        await redis.hset(receipt_key, "intent_deadline_ms", "1")
        expired = await executor.execute(
            command.model_copy(update={"command_id": uuid.uuid4()})
        )
        assert expired.status is CommandStatus.UNKNOWN
        assert channel.actives == ["hello"]
        assert channel.artifacts == []
    finally:
        runner.stop()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await redis.delete(receipt_key)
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
    assert await replies.start_delivery_attempt(
        tenant_id=TENANT, delivery_key=key, target_key=target, fingerprint=delivery_fingerprint(old),
        owner="seed-owner", delivery_epoch=5, command_id="seed-command",
        bot_lease_epoch=lease.epoch,
    )
    assert await replies.finish_delivery_attempt(
        tenant_id=TENANT, delivery_key=key, target_key=target, fingerprint=delivery_fingerprint(old),
        owner="seed-owner", delivery_epoch=5,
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
        dispatched=True,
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
    command = _command(
        DeliveryKind.TEXT,
        text=text,
        attachments=tuple(_artifact_ref(f"v{index}.pdf") for index in range(attachment_count)),
        delivery_key=key,
        target_key=target,
        delivery_epoch=2,
        epoch=lease.epoch,
    )
    mapping["ordered_fingerprint"] = delivery_fingerprint(command)
    await redis.hset(replies.delivery_key(TENANT, key, target), mapping=mapping)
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


async def test_final_receipt_failure_recovers_settlement_and_does_not_block_next(
    redis: Redis,
) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    stream_key = outbound_stream_key_for(TENANT, BOT)
    await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())

    class _FailFinishOnceStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.fail_once = True

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            if self.fail_once:
                self.fail_once = False
                raise ConnectionError("finish write failed")
            return await super().finish_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    replies = _FailFinishOnceStore(redis)
    channel = RecordingChannel()
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    first = _command(
        DeliveryKind.TEXT, text="1", delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:finish-first", delivery_epoch=1, epoch=lease.epoch,
    )
    second = _command(
        DeliveryKind.TEXT, text="2", delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:finish-second", delivery_epoch=1, epoch=lease.epoch,
    )
    for command in (first, second):
        await redis.xadd(
            stream_key, {"event": command.model_dump_json()}, maxlen=1000, approximate=True
        )
    task = asyncio.create_task(runner.run_forever())
    try:
        async with asyncio.timeout(6):
            while not (
                await redis.exists(command_result_key(first.command_id))
                and await redis.exists(command_result_key(second.command_id))
            ):
                await asyncio.sleep(0.05)
        first_result = json.loads(await redis.get(command_result_key(first.command_id)))
        second_result = json.loads(await redis.get(command_result_key(second.command_id)))
        assert first_result["status"] == "DELIVERED"
        assert second_result["status"] == "DELIVERED"
        assert channel.actives == ["1", "2"]
        assert runner._pending_settles == {}
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=first.delivery_key, target_key=first.target_key
        )
        assert receipt is not None and receipt["status"] == "DELIVERED"
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.delete(
            stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key(),
            replies.delivery_key(TENANT, first.delivery_key, first.target_key),
            replies.delivery_key(TENANT, second.delivery_key, second.target_key),
        )
        await manager.release(lease)


async def test_pending_settlement_is_not_revived_after_bot_loss(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    runner_holder: list[OutboundRunner] = []

    class _LostBotStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.fail_after_drop = False

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            if self.fail_after_drop:
                runner_holder[0].set_bots(())
                raise ConnectionError("finish write failed after bot loss")
            raise ConnectionError("finish write failed")

    replies = _LostBotStore(redis)
    channel = RecordingChannel()
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner_holder.append(runner)
    runner.set_bots(((TENANT, BOT),))
    command = _command(
        DeliveryKind.TEXT, text="lost", delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:lost-bot", delivery_epoch=1, epoch=lease.epoch,
    )
    second_command = _command(
        DeliveryKind.TEXT, text="lost-2", delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:lost-bot-2", delivery_epoch=1, epoch=lease.epoch,
    )
    fields = {"event": command.model_dump_json()}
    second_fields = {"event": second_command.model_dump_json()}
    try:
        with pytest.raises(ReceiptSettlementPending):
            await runner._handle_entry((TENANT, BOT), "1-0", fields)
        assert len(runner._pending_settles) == 1
        runner.set_bots(())
        assert runner._pending_settles == {}

        runner.set_bots(((TENANT, BOT),))
        replies.fail_after_drop = True
        with pytest.raises(ReceiptSettlementPending):
            await runner._handle_entry((TENANT, BOT), "2-0", second_fields)
        assert runner._pending_settles == {}, "Bot 失权后不得重新写入 pending 缓存"
    finally:
        await redis.delete(
            replies.delivery_key(TENANT, command.delivery_key, command.target_key),
            replies.delivery_key(
                TENANT, second_command.delivery_key, second_command.target_key
            ),
        )
        await manager.release(lease)


async def test_twenty_attachment_dispatch_uses_single_start_and_finish(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)

    class _TrackingStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.start_calls = 0
            self.finish_calls = 0

        async def start_delivery_attempt(self, **kwargs: object) -> bool:
            self.start_calls += 1
            return await super().start_delivery_attempt(**kwargs)  # type: ignore[arg-type]

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            self.finish_calls += 1
            return await super().finish_delivery_attempt(**kwargs)  # type: ignore[arg-type]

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
        assert replies.finish_calls == 1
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

        def register_script(self, script: str):
            real = self._inner.register_script(script)

            async def call(*args: object, **kwargs: object) -> object:
                if not self.failed:
                    self.failed = True
                    raise ConnectionError("dead-letter write failed")
                return await real(*args, **kwargs)  # type: ignore[misc]

            return call

    class _AlwaysRejectedChannel(RecordingChannel):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def send_active(
            self,
            route: DeliveryRouteInput,
            message: DeliveryMessage,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            if before_send is not None:
                await before_send()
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
        async with asyncio.timeout(5):
            while await redis.xlen(outbound_dead_stream_key()) != 1:
                await asyncio.sleep(0.05)
        result = json.loads(await redis.get(command_result_key(command.command_id)))
        assert result["status"] == "FAILED"
        assert channel.attempts == 1
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())
        await manager.release(lease)


async def test_rejected_atomic_attempt_stops_before_channel(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)

    async def _reject_start(**kwargs: object) -> bool:
        return False

    replies.start_delivery_attempt = _reject_start  # type: ignore[method-assign]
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


async def test_lease_takeover_before_send_fences_and_new_owner_reclaims(redis: Redis) -> None:
    manager_a = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=10.0)
    manager_b = RedisLeaseManager(redis, owner_id="owner-b", ttl_sec=10.0)
    lease_a = await manager_a.acquire(TENANT, BOT)
    assert lease_a is not None
    real_store = ReplyStore(redis)
    entered = asyncio.Event()
    resume = asyncio.Event()

    class _PausingStore(ReplyStore):
        async def start_delivery_attempt(self, **kwargs: object) -> bool:
            entered.set()
            await resume.wait()
            return await super().start_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    channel_a, channel_b = RecordingChannel(), RecordingChannel()
    executor_a = CommandExecutor(
        adapter=channel_a, leases=manager_a, replies=_PausingStore(redis),
        owner_id=manager_a.owner_id,
    )
    executor_b = CommandExecutor(
        adapter=channel_b, leases=manager_b, replies=real_store,
        owner_id=manager_b.owner_id,
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:lease-takeover"
    command = _command(
        DeliveryKind.TEXT, text="hello", attachments=(_artifact_ref("t.pdf"),),
        delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease_a.epoch,
    )
    try:
        task_a = asyncio.create_task(executor_a.execute(command))
        async with asyncio.timeout(5):
            await entered.wait()
        assert await manager_a.release(lease_a) is True
        lease_b = await manager_b.acquire(TENANT, BOT)
        assert lease_b is not None and lease_b.epoch > lease_a.epoch
        resume.set()
        result_a = await task_a
        assert result_a.status is CommandStatus.FENCED
        assert result_a.code == "LEASE_LOST"
        assert channel_a.actives == []
        assert channel_a.artifacts == []
        receipt = await real_store.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None
        assert receipt["phase"] == "aborted"
        assert receipt["dispatched"] == "0"
        assert receipt["delivery_epoch"] == "1"

        result_b = await executor_b.execute(
            command.model_copy(update={"epoch": lease_b.epoch})
        )
        assert result_b.status is CommandStatus.DELIVERED
        assert channel_b.actives == ["hello"]
        assert len(channel_b.artifacts or ()) == 1
        receipt = await real_store.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None and receipt["status"] == "DELIVERED"
    finally:
        resume.set()
        await manager_b.release(await manager_b.read(TENANT, BOT))  # type: ignore[arg-type]


async def test_lease_takeover_before_attachment_freezes_unknown_with_evidence(
    redis: Redis,
) -> None:
    manager_a = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=10.0)
    manager_b = RedisLeaseManager(redis, owner_id="owner-b", ttl_sec=10.0)
    lease_a = await manager_a.acquire(TENANT, BOT)
    assert lease_a is not None
    replies = ReplyStore(redis)

    class _TakeoverOnSecondAttachment(RecordingChannel):
        async def deliver_artifact_with_target(
            self,
            route: DeliveryRouteInput,
            artifact: AttachmentRef,
            *,
            tenant_id: str,
            run_id: str | None,
            reply_ref: str | None,
            file_only: bool = False,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> tuple[str, str | None]:
            if len(self.artifacts or ()) == 1:
                assert await manager_a.release(lease_a) is True
                acquired = await manager_b.acquire(TENANT, BOT)
                assert acquired is not None
            return await super().deliver_artifact_with_target(
                route, artifact, tenant_id=tenant_id, run_id=run_id,
                reply_ref=reply_ref, file_only=file_only, before_send=before_send,
            )

    channel = _TakeoverOnSecondAttachment()
    executor = CommandExecutor(
        adapter=channel, leases=manager_a, replies=replies, owner_id=manager_a.owner_id,
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:mid-message-fence"
    command = _command(
        DeliveryKind.TEXT,
        text="hello",
        attachments=(_artifact_ref("a.pdf"), _artifact_ref("b.pdf")),
        delivery_key=key,
        target_key=target,
        delivery_epoch=1,
        epoch=lease_a.epoch,
    )
    try:
        result = await executor.execute(command)
        assert result.status is CommandStatus.UNKNOWN
        assert [(part.kind, part.ordinal, part.status) for part in result.parts] == [
            ("TEXT", 0, "DELIVERED"),
            ("ATTACHMENT", 1, "DELIVERED"),
            ("ATTACHMENT", 2, "CANCELLED"),
        ]
        assert channel.actives == ["hello"]
        assert len(channel.artifacts or ()) == 1
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None
        assert receipt["phase"] == "final" and receipt["status"] == "UNKNOWN"
        assert receipt["blocking"] == "1"
    finally:
        live = await manager_b.read(TENANT, BOT)
        if live is not None:
            await manager_b.release(live)


async def test_concurrent_in_flight_intent_waits_then_replays_final(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    entered = asyncio.Event()
    release = asyncio.Event()

    class _BlockingChannel(RecordingChannel):
        async def send_active(
            self,
            route: DeliveryRouteInput,
            message: DeliveryMessage,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            if before_send is not None:
                await before_send()
            entered.set()
            await release.wait()
            assert self.actives is not None
            self.actives.append(message.text)

    channel = _BlockingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id,
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:inflight"
    command = _command(
        DeliveryKind.TEXT, text="once", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease.epoch,
    )
    duplicate = command.model_copy(update={"command_id": uuid.uuid4()})
    try:
        task = asyncio.create_task(executor.execute(command))
        async with asyncio.timeout(5):
            await entered.wait()
        waiting = await executor.execute(duplicate)
        assert waiting.status is CommandStatus.RETRY
        assert waiting.code == "DELIVERY_IN_FLIGHT"
        release.set()
        result = await task
        assert result.status is CommandStatus.DELIVERED
        replay = await executor.execute(duplicate)
        assert replay.status is CommandStatus.DELIVERED
        assert channel.actives == ["once"]
    finally:
        release.set()
        await manager.release(lease)


async def test_dead_letter_ack_loss_keeps_single_entry(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    stream_key = outbound_stream_key_for(TENANT, BOT)
    await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())

    class _LostAckDeadLetterRedis:
        def __init__(self, inner: Redis) -> None:
            self._inner = inner
            self.lost = False

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def register_script(self, script: str):
            real = self._inner.register_script(script)

            async def call(*args: object, **kwargs: object) -> object:
                outcome = await real(*args, **kwargs)  # type: ignore[misc]
                if not self.lost:
                    self.lost = True
                    raise ConnectionError("dead-letter ack lost")
                return outcome

            return call

    class _RejectedChannel(RecordingChannel):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def send_active(
            self,
            route: DeliveryRouteInput,
            message: DeliveryMessage,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            if before_send is not None:
                await before_send()
            self.attempts += 1
            raise SendRejected("40008")

    channel = _RejectedChannel()
    runner = OutboundRunner(
        _LostAckDeadLetterRedis(redis),  # type: ignore[arg-type]
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=ReplyStore(redis),
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    command = _command(
        DeliveryKind.TEXT, text="reject me",
        delivery_key=f"execution:{uuid.uuid4()}:final", target_key="WECOM:ack-loss",
        delivery_epoch=1, epoch=lease.epoch,
    )
    await redis.xadd(
        stream_key, {"event": command.model_dump_json()}, maxlen=1000, approximate=True
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        async with asyncio.timeout(5):
            while await redis.xlen(outbound_dead_stream_key()) != 1:
                await asyncio.sleep(0.05)
        async with asyncio.timeout(5):
            while not await redis.exists(outbound_cursor_key(TENANT, BOT)):
                await asyncio.sleep(0.05)
        assert channel.attempts == 1
        assert await redis.xlen(outbound_dead_stream_key()) == 1
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())
        await manager.release(lease)


async def test_no_epoch_same_command_replays_failed_without_resending(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)

    class _RejectOnceChannel(RecordingChannel):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def send_active(
            self,
            route: DeliveryRouteInput,
            message: DeliveryMessage,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            if before_send is not None:
                await before_send()
            self.attempts += 1
            if self.attempts == 1:
                raise SendRejected("40008")
            assert self.actives is not None
            self.actives.append(message.text)

    channel = _RejectOnceChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id,
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:no-epoch"
    command = _command(
        DeliveryKind.TEXT, text="receipt", delivery_key=key, target_key=target,
        delivery_epoch=None, epoch=lease.epoch,
    )
    try:
        first = await executor.execute(command)
        assert first.status is CommandStatus.FAILED
        assert channel.attempts == 1
        # Simulate settlement loss (command_result_key missing) then same command re-executes.
        replay = await executor.execute(command)
        assert replay.status is CommandStatus.FAILED
        assert channel.attempts == 1

        retry = command.model_copy(update={"command_id": uuid.uuid4()})
        delivered = await executor.execute(retry)
        assert delivered.status is CommandStatus.DELIVERED
        assert channel.attempts == 2
        assert channel.actives == ["receipt"]
    finally:
        await manager.release(lease)


async def test_corrupt_receipt_and_result_are_observable(
    redis: Redis, caplog: pytest.LogCaptureFixture
) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id,
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:corrupt"
    receipt_key = replies.delivery_key(TENANT, key, target)
    await redis.hset(receipt_key, mapping={"phase": "final", "status": "DELIVERED"})
    command = _command(
        DeliveryKind.TEXT, text="must-not-send", delivery_key=key, target_key=target,
        delivery_epoch=2, epoch=lease.epoch,
    )
    try:
        with caplog.at_level("WARNING"):
            result = await executor.execute(command)
        assert result.status is CommandStatus.UNKNOWN
        assert channel.actives == []
        assert "connector_delivery_receipt_corrupt" in caplog.text

        runner = OutboundRunner(
            redis, executor=executor, leases=manager, batch=8, max_age_sec=600,
        )
        await redis.set(command_result_key(command.command_id), "not-json")
        caplog.clear()
        with caplog.at_level("WARNING"):
            await runner._ensure_existing_dead_letter(command, {"event": "x"})
        assert "connector_outbound_result_corrupt" in caplog.text
    finally:
        await manager.release(lease)


async def test_no_delivery_key_send_is_fenced_after_lease_takeover(redis: Redis) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    manager_a = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=10.0)
    manager_b = RedisLeaseManager(redis, owner_id="owner-b", ttl_sec=10.0)
    lease_a = await manager_a.acquire(TENANT, BOT)
    assert lease_a is not None
    entered = asyncio.Event()
    resume = asyncio.Event()

    class _PausingStore(ReplyStore):
        async def resolve_message(self, **kwargs: object):
            entered.set()
            await resume.wait()
            return await super().resolve_message(**kwargs)  # type: ignore[arg-type]

    replies = _PausingStore(redis)
    await replies.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id="m-no-key",
        reply_ref="req-no-key", epoch=lease_a.epoch,
    )
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager_a, replies=replies, owner_id=manager_a.owner_id,
    )
    command = _command(
        DeliveryKind.TEXT, message_id="m-no-key", text="hello", epoch=lease_a.epoch,
    )
    try:
        task = asyncio.create_task(executor.execute(command))
        async with asyncio.timeout(5):
            await entered.wait()
        assert await manager_a.release(lease_a) is True
        lease_b = await manager_b.acquire(TENANT, BOT)
        assert lease_b is not None
        resume.set()
        result = await task
        assert result.status is CommandStatus.FENCED
        assert result.code == "LEASE_LOST"
        assert channel.actives == [] and channel.replies == []
    finally:
        resume.set()
        live = await manager_b.read(TENANT, BOT)
        if live is not None:
            await manager_b.release(live)


async def test_stream_frame_without_delivery_key_is_fenced_after_takeover(redis: Redis) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    manager_a = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=10.0)
    manager_b = RedisLeaseManager(redis, owner_id="owner-b", ttl_sec=10.0)
    lease_a = await manager_a.acquire(TENANT, BOT)
    assert lease_a is not None
    entered = asyncio.Event()
    resume = asyncio.Event()

    class _PausingStore(ReplyStore):
        async def resolve_message(self, **kwargs: object):
            entered.set()
            await resume.wait()
            return await super().resolve_message(**kwargs)  # type: ignore[arg-type]

    replies = _PausingStore(redis)
    await replies.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id="m-delta",
        reply_ref="req-delta", epoch=lease_a.epoch,
    )
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager_a, replies=replies, owner_id=manager_a.owner_id,
        frame_min_interval_sec=0,
    )
    command = _command(
        DeliveryKind.DELTA, message_id="m-delta", stream_id="s-1", text="chunk",
        epoch=lease_a.epoch,
    )
    try:
        task = asyncio.create_task(executor.execute(command))
        async with asyncio.timeout(5):
            await entered.wait()
        assert await manager_a.release(lease_a) is True
        lease_b = await manager_b.acquire(TENANT, BOT)
        assert lease_b is not None
        resume.set()
        result = await task
        assert result.status is CommandStatus.FENCED
        assert result.code == "LEASE_LOST"
        assert channel.streams == []
    finally:
        resume.set()
        live = await manager_b.read(TENANT, BOT)
        if live is not None:
            await manager_b.release(live)


async def test_result_write_failure_recovers_settlement_without_resending(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    stream_key = outbound_stream_key_for(TENANT, BOT)
    await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())

    class _FailOnceResultRunner(OutboundRunner):
        fail = True

        async def _write_result(self, result: object) -> None:
            if self.fail:
                self.fail = False
                raise ConnectionError("result write failed")
            await super()._write_result(result)  # type: ignore[arg-type]

    channel = RecordingChannel()
    runner = _FailOnceResultRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=ReplyStore(redis),
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    command = _command(DeliveryKind.TEXT, text="hello", epoch=lease.epoch)
    await redis.xadd(
        stream_key, {"event": command.model_dump_json()}, maxlen=1000, approximate=True
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        async with asyncio.timeout(6):
            while not await redis.exists(command_result_key(command.command_id)):
                await asyncio.sleep(0.05)
        result = json.loads(await redis.get(command_result_key(command.command_id)))
        assert result["status"] == "DELIVERED"
        assert channel.actives == ["hello"]
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.delete(
            stream_key, outbound_cursor_key(TENANT, BOT),
            outbound_dead_stream_key(),
            ReplyStore.delivery_key(TENANT, f"command:{command.command_id}"),
        )
        await manager.release(lease)


async def test_no_delivery_key_text_has_persistent_identity_and_replays(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id,
    )
    command = _command(DeliveryKind.TEXT, text="hello", epoch=lease.epoch)
    try:
        first = await executor.execute(command)
        assert first.status is CommandStatus.DELIVERED
        assert channel.actives == ["hello"]
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=f"command:{command.command_id}"
        )
        assert receipt is not None and receipt["status"] == "DELIVERED"
        replay = await executor.execute(command)
        assert replay.status is CommandStatus.DELIVERED
        assert channel.actives == ["hello"]
    finally:
        await redis.delete(
            replies.delivery_key(TENANT, f"command:{command.command_id}")
        )
        await manager.release(lease)


async def test_offline_bot_still_replays_completed_receipt(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id,
    )
    key = f"execution:{uuid.uuid4()}:final"
    command = _command(
        DeliveryKind.TEXT, text="hello", delivery_key=key,
        target_key="WECOM:offline", delivery_epoch=1, epoch=lease.epoch,
    )
    try:
        first = await executor.execute(command)
        assert first.status is CommandStatus.DELIVERED
        channel.ready = False
        replay = await executor.execute(command)
        assert replay.status is CommandStatus.DELIVERED
        assert replay.code == first.code
        assert channel.actives == ["hello"]
    finally:
        await manager.release(lease)


async def test_pre_send_definite_failure_replays_same_command_without_retry(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)

    class _TooSmallChannel(RecordingChannel):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def deliver_artifact_with_target(
            self,
            route: DeliveryRouteInput,
            artifact: AttachmentRef,
            *,
            tenant_id: str,
            run_id: str | None,
            reply_ref: str | None,
            file_only: bool = False,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> tuple[str, str | None]:
            self.attempts += 1
            raise ArtifactDeliveryError(ARTIFACT_TOO_SMALL)

    channel = _TooSmallChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id,
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:pre-send-fail"
    command = _command(
        DeliveryKind.ARTIFACT, text="", attachments=(_artifact_ref("tiny.pdf"),),
        delivery_key=key, target_key=target, delivery_epoch=1, epoch=lease.epoch,
    )
    try:
        first = await executor.execute(command)
        assert first.status is CommandStatus.FAILED
        assert channel.attempts == 1
        replay = await executor.execute(command)
        assert replay.status is CommandStatus.FAILED
        assert channel.attempts == 1
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None
        assert receipt["phase"] == "final" and receipt["status"] == "FAILED"
        assert receipt["dispatched"] == "0"
    finally:
        await manager.release(lease)


async def test_lease_superseded_intent_degrades_immediately_without_waiting_deadline(
    redis: Redis,
) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    manager_a = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=10.0)
    manager_b = RedisLeaseManager(redis, owner_id="owner-b", ttl_sec=10.0)
    lease_a = await manager_a.acquire(TENANT, BOT)
    assert lease_a is not None
    entered = asyncio.Event()
    release = asyncio.Event()

    class _BlockingChannel(RecordingChannel):
        async def send_active(
            self,
            route: DeliveryRouteInput,
            message: DeliveryMessage,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            if before_send is not None:
                await before_send()
            entered.set()
            await release.wait()
            assert self.actives is not None
            self.actives.append(message.text)

    replies = ReplyStore(redis)
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:superseded"
    command = _command(
        DeliveryKind.TEXT, text="slow", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease_a.epoch,
    )
    executor_a = CommandExecutor(
        adapter=_BlockingChannel(), leases=manager_a, replies=replies,
        owner_id=manager_a.owner_id,
    )
    channel_b = RecordingChannel()
    executor_b = CommandExecutor(
        adapter=channel_b, leases=manager_b, replies=replies, owner_id=manager_b.owner_id,
    )
    task_a = asyncio.create_task(executor_a.execute(command))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
        assert await manager_a.release(lease_a) is True
        lease_b = await manager_b.acquire(TENANT, BOT)
        assert lease_b is not None and lease_b.epoch > lease_a.epoch
        result_b = await executor_b.execute(
            command.model_copy(update={"epoch": lease_b.epoch})
        )
        assert result_b.status is CommandStatus.UNKNOWN
        assert result_b.detail == "delivery attempt superseded"
        assert channel_b.actives == []
    finally:
        release.set()
        task_a.cancel()
        await asyncio.gather(task_a, return_exceptions=True)
        live = await manager_b.read(TENANT, BOT)
        if live is not None:
            await manager_b.release(live)


async def test_rejected_reply_then_fence_fallback_is_retryable(redis: Redis) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    manager_a = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=10.0)
    manager_b = RedisLeaseManager(redis, owner_id="owner-b", ttl_sec=10.0)
    lease_a = await manager_a.acquire(TENANT, BOT)
    assert lease_a is not None
    replies = ReplyStore(redis)
    await replies.remember_message(
        tenant_id=TENANT, bot_id=BOT, message_id="m-fallback",
        reply_ref="req-fallback", epoch=lease_a.epoch,
    )

    class _ReplyRejectedThenTakeover(RecordingChannel):
        async def send_reply_text(
            self,
            route: DeliveryRouteInput,
            reply_ref: str,
            text: str,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            if before_send is not None:
                await before_send()
            raise SendRejected("40008")

        async def send_active(
            self,
            route: DeliveryRouteInput,
            message: DeliveryMessage,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            assert await manager_a.release(lease_a) is True
            assert await manager_b.acquire(TENANT, BOT) is not None
            if before_send is not None:
                await before_send()

    channel = _ReplyRejectedThenTakeover()
    executor = CommandExecutor(
        adapter=channel, leases=manager_a, replies=replies, owner_id=manager_a.owner_id,
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:fallback-fence"
    command = _command(
        DeliveryKind.TEXT, text="hello", message_id="m-fallback", reply_ref="req-fallback",
        delivery_key=key, target_key=target, delivery_epoch=1, epoch=lease_a.epoch,
    )
    try:
        result = await executor.execute(command)
        assert result.status is CommandStatus.FENCED
        assert result.code == "LEASE_LOST"
        assert channel.actives == []
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None and receipt["phase"] == "aborted"
    finally:
        live = await manager_b.read(TENANT, BOT)
        if live is not None:
            await manager_b.release(live)


async def test_lease_switch_during_intent_renewal_still_fences_send(redis: Redis) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    manager_a = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=10.0)
    manager_b = RedisLeaseManager(redis, owner_id="owner-b", ttl_sec=10.0)
    lease_a = await manager_a.acquire(TENANT, BOT)
    assert lease_a is not None
    clock_values = [0.0, 200.0]

    def clock() -> float:
        return clock_values.pop(0) if clock_values else 200.0

    class _RenewSwitchesLeaseStore(ReplyStore):
        async def renew_delivery_intent(self, **kwargs: object) -> bool:
            assert await manager_a.release(lease_a) is True
            assert await manager_b.acquire(TENANT, BOT) is not None
            return await super().renew_delivery_intent(**kwargs)  # type: ignore[arg-type]

    replies = _RenewSwitchesLeaseStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager_a, replies=replies, owner_id=manager_a.owner_id,
        clock=clock, frame_min_interval_sec=0,
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:renew-race"
    command = _command(
        DeliveryKind.TEXT, text="hello", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease_a.epoch,
    )
    try:
        result = await executor.execute(command)
        assert result.status is CommandStatus.FENCED
        assert result.code == "LEASE_LOST"
        assert channel.actives == []
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None and receipt["phase"] == "aborted"
    finally:
        live = await manager_b.read(TENANT, BOT)
        if live is not None:
            await manager_b.release(live)


async def test_pending_cache_drops_stale_lease_cycle_but_finalizes_receipt(
    redis: Redis,
) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    manager = RedisLeaseManager(redis, owner_id="owner-a", ttl_sec=10.0)
    lease = await manager.acquire(TENANT, BOT)
    assert lease is not None
    acquired: list[object] = []

    class _AbaStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.switched = False

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            if not self.switched:
                self.switched = True
                assert await manager.release(lease) is True  # type: ignore[arg-type]
                renewed = await manager.acquire(TENANT, BOT)
                assert renewed is not None and renewed.epoch > lease.epoch
                acquired.append(renewed)
                raise ConnectionError("final write failed after lease ABA")
            return await super().finish_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    replies = _AbaStore(redis)
    channel = RecordingChannel()
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:aba"
    command = _command(
        DeliveryKind.TEXT, text="hello", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease.epoch,
    )
    try:
        with pytest.raises(ReceiptSettlementPending):
            await runner._handle_entry(
                (TENANT, BOT), "1-0", {"event": command.model_dump_json()}
            )
        assert runner._pending_settles == {}
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None
        assert receipt["phase"] == "final" and receipt["status"] == "DELIVERED"
        assert channel.actives == ["hello"]
    finally:
        await redis.delete(
            replies.delivery_key(TENANT, key, target),
            lease_key(TENANT, BOT),
        )
        current = await manager.read(TENANT, BOT)
        if current is not None:
            await manager.release(current)


async def test_shared_cursor_is_monotonic_and_ignores_stale_batch(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id,
    )
    runner = OutboundRunner(
        redis, executor=executor, leases=manager, batch=8, max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    cursor_key = outbound_cursor_key(TENANT, BOT)
    bot_key = (TENANT, BOT)
    await redis.set(cursor_key, "2-0")
    runner._cursors[bot_key] = "2-0"
    try:
        assert await runner._advance(bot_key, "1-0") is False
        assert await redis.get(cursor_key) == "2-0"
        assert runner._cursors[bot_key] == "2-0"
        assert await runner._advance(bot_key, "3-0") is True
        assert await redis.get(cursor_key) == "3-0"
        assert runner._cursors[bot_key] == "3-0"

        # A stale batch (older than the shared cursor) stops after the first entry.
        stream_key = outbound_stream_key_for(TENANT, BOT)
        await redis.set(cursor_key, "2-0")
        runner._cursors[bot_key] = "2-0"
        duplicate = _command(DeliveryKind.TEXT, text="dup", delivery_key=f"execution:{uuid.uuid4()}:final")
        fresh = _command(DeliveryKind.TEXT, text="fresh", delivery_key=f"execution:{uuid.uuid4()}:final")
        await redis.set(command_result_key(duplicate.command_id), json.dumps({"status": "DELIVERED"}))
        await runner._drain(
            [(stream_key, [
                ("1-0", {"event": duplicate.model_dump_json()}),
                ("3-0", {"event": fresh.model_dump_json()}),
            ])],
            runner._stream_bots,
        )
        assert not await redis.exists(command_result_key(fresh.command_id))
        assert channel.actives == []
        assert await redis.get(cursor_key) == "2-0"
    finally:
        await redis.delete(
            cursor_key, command_result_key(duplicate.command_id),
            replies.delivery_key(TENANT, duplicate.delivery_key or ""),
            replies.delivery_key(TENANT, fresh.delivery_key or ""),
        )
        await manager.release(lease)


async def test_expired_command_replays_completed_receipt_instead_of_expiring(
    redis: Redis,
) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id,
    )
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:expired-replay"
    delivered = _command(
        DeliveryKind.TEXT, text="hello", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease.epoch,
    )
    assert (await executor.execute(delivered)).status is CommandStatus.DELIVERED
    assert channel.actives == ["hello"]
    stale_command = delivered.model_copy(
        update={
            "command_id": uuid.uuid4(),
            "delivery_epoch": 2,
            "created_at": datetime(2020, 1, 1, tzinfo=UTC),
        }
    )
    stream_key = outbound_stream_key_for(TENANT, BOT)
    await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())
    runner = OutboundRunner(
        redis, executor=executor, leases=manager, batch=8, max_age_sec=60,
    )
    runner.set_bots(((TENANT, BOT),))
    await redis.xadd(
        stream_key, {"event": stale_command.model_dump_json()}, maxlen=1000, approximate=True
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        async with asyncio.timeout(5):
            while not await redis.exists(command_result_key(stale_command.command_id)):
                await asyncio.sleep(0.05)
        result = json.loads(await redis.get(command_result_key(stale_command.command_id)))
        assert result["status"] == "DELIVERED"
        assert channel.actives == ["hello"]
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.delete(
            stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key(),
            replies.delivery_key(TENANT, key, target),
        )
        await manager.release(lease)


async def test_pending_settlement_recovers_after_stream_entry_trimmed(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)

    class _FailTwiceStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.failures = 2

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            if self.failures:
                self.failures -= 1
                raise ConnectionError("finish write failed")
            return await super().finish_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    replies = _FailTwiceStore(redis)
    first_id: list[uuid.UUID] = []

    class _OrderCheckingChannel(RecordingChannel):
        async def send_active(
            self,
            route: DeliveryRouteInput,
            message: DeliveryMessage,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            if message.text == "2" and first_id:
                assert await redis.exists(command_result_key(first_id[0]))
            await super().send_active(route, message, before_send=before_send)

    channel = _OrderCheckingChannel()
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    stream_key = outbound_stream_key_for(TENANT, BOT)
    await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())
    first = _command(
        DeliveryKind.TEXT, text="1", delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:trim-1", delivery_epoch=1, epoch=lease.epoch,
    )
    second = _command(
        DeliveryKind.TEXT, text="2", delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:trim-2", delivery_epoch=1, epoch=lease.epoch,
    )
    first_id.append(first.command_id)
    first_entry = await redis.xadd(
        stream_key, {"event": first.model_dump_json()}, maxlen=1000, approximate=True
    )
    await redis.xadd(
        stream_key, {"event": second.model_dump_json()}, maxlen=1000, approximate=True
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        async with asyncio.timeout(5):
            while "1" not in channel.actives or not runner._pending_settles:
                await asyncio.sleep(0.02)
        await redis.xdel(stream_key, first_entry)
        async with asyncio.timeout(8):
            while not (
                await redis.exists(command_result_key(first.command_id))
                and await redis.exists(command_result_key(second.command_id))
            ):
                await asyncio.sleep(0.05)
        assert channel.actives == ["1", "2"]
        assert runner._pending_settles == {}
        first_result = json.loads(await redis.get(command_result_key(first.command_id)))
        second_result = json.loads(await redis.get(command_result_key(second.command_id)))
        assert first_result["status"] == "DELIVERED"
        assert second_result["status"] == "DELIVERED"
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.delete(
            stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key(),
            replies.delivery_key(TENANT, first.delivery_key, first.target_key),
            replies.delivery_key(TENANT, second.delivery_key, second.target_key),
        )
        await manager.release(lease)


def test_select_ready_bots_never_consumes_bot_with_pending_settlement() -> None:
    runner = OutboundRunner(
        object(),  # type: ignore[arg-type]
        executor=object(),  # type: ignore[arg-type]
        leases=object(),  # type: ignore[arg-type]
    )
    bot_a, bot_b = (TENANT, BOT), (TENANT, "other-bot")
    runner.set_bots((bot_a, bot_b))
    runner._pending_settles[bot_a] = object()  # type: ignore[assignment]
    runner._retry_after[bot_a] = 0.0
    ready, _ = runner._select_ready_bots((bot_a, bot_b), 100.0)
    assert ready == [bot_b]


async def test_multi_bot_pending_blocks_that_bot_and_preserves_order(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    other_bot = "e2e-connector-bot-2"
    other_lease = await manager.acquire(TENANT, other_bot)
    assert other_lease is not None

    class _SlowFailureStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.fail_a = True
            self.slow_b = True

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            target = kwargs.get("target_key")
            if target == "WECOM:multi-a" and self.fail_a:
                raise ConnectionError("A finish failed")
            if target == "WECOM:multi-b" and self.slow_b:
                self.slow_b = False
                await asyncio.sleep(1.1)
            return await super().finish_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    replies = _SlowFailureStore(redis)
    a1_id: list[uuid.UUID] = []

    class _OrderChannel(RecordingChannel):
        async def send_active(
            self,
            route: DeliveryRouteInput,
            message: DeliveryMessage,
            *,
            before_send: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            if message.text == "A2" and a1_id:
                assert await redis.exists(command_result_key(a1_id[0]))
            await super().send_active(route, message, before_send=before_send)

    channel = _OrderChannel(bots=(other_bot,))
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT), (TENANT, other_bot)))
    stream_a = outbound_stream_key_for(TENANT, BOT)
    stream_b = outbound_stream_key_for(TENANT, other_bot)
    await redis.delete(
        stream_a, stream_b, outbound_cursor_key(TENANT, BOT),
        outbound_cursor_key(TENANT, other_bot), outbound_dead_stream_key(),
    )
    a1 = _command(
        DeliveryKind.TEXT, text="A1", delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:multi-a", delivery_epoch=1, epoch=lease.epoch,
    )
    a2 = _command(
        DeliveryKind.TEXT, text="A2", delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:multi-a2", delivery_epoch=1, epoch=lease.epoch,
    )
    b1 = _command(
        DeliveryKind.TEXT, text="B1", bot_id=other_bot, external_user_id="user-2",
        delivery_key=f"execution:{uuid.uuid4()}:final",
        target_key="WECOM:multi-b", delivery_epoch=1, epoch=other_lease.epoch,
    )
    a1_id.append(a1.command_id)
    for stream_key, command in ((stream_a, a1), (stream_a, a2), (stream_b, b1)):
        await redis.xadd(
            stream_key, {"event": command.model_dump_json()}, maxlen=1000, approximate=True
        )
    task = asyncio.create_task(runner.run_forever())
    try:
        async with asyncio.timeout(5):
            while "B1" not in channel.actives:
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.3)
        assert "A2" not in channel.actives, "A 有未完成结算时不得消费其后续命令"
        replies.fail_a = False
        async with asyncio.timeout(6):
            while "A2" not in channel.actives:
                await asyncio.sleep(0.05)
        assert channel.actives.index("A1") < channel.actives.index("A2")
        assert runner._pending_settles == {}
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.delete(
            stream_a, stream_b, outbound_cursor_key(TENANT, BOT),
            outbound_cursor_key(TENANT, other_bot), outbound_dead_stream_key(),
            command_result_key(a1.command_id), command_result_key(a2.command_id),
            command_result_key(b1.command_id),
            replies.delivery_key(TENANT, a1.delivery_key, a1.target_key),
            replies.delivery_key(TENANT, a2.delivery_key, a2.target_key),
            replies.delivery_key(TENANT, b1.delivery_key, b1.target_key),
        )
        await manager.release(lease)
        await manager.release(other_lease)


async def test_lease_read_failure_keeps_pending_without_settling(redis: Redis) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    fail_read = [False]

    class _FailingReadLeaseManager(RedisLeaseManager):
        async def read(self, tenant_id: str, bot_id: str):
            if fail_read[0]:
                raise ConnectionError("lease read failed")
            return await super().read(tenant_id, bot_id)

    manager = _FailingReadLeaseManager(redis, owner_id="owner-lease-fail", ttl_sec=10.0)
    lease = await manager.acquire(TENANT, BOT)
    assert lease is not None

    class _FailOnceStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.fail = True

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            if self.fail:
                self.fail = False
                raise ConnectionError("finish failed")
            return await super().finish_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    replies = _FailOnceStore(redis)
    channel = RecordingChannel()
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:lease-read-fail"
    command = _command(
        DeliveryKind.TEXT, text="hello", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease.epoch,
    )
    entry_id = "1-0"
    fields = {"event": command.model_dump_json()}
    try:
        with pytest.raises(ReceiptSettlementPending):
            await runner._handle_entry((TENANT, BOT), entry_id, fields)
        assert (TENANT, BOT) in runner._pending_settles
        fail_read[0] = True
        with pytest.raises(ConnectionError):
            await runner._resume_pending((TENANT, BOT))
        assert (TENANT, BOT) in runner._pending_settles
        assert not await redis.exists(command_result_key(command.command_id))
        assert await redis.get(outbound_cursor_key(TENANT, BOT)) is None
        fail_read[0] = False
        assert await runner._resume_pending((TENANT, BOT)) is True
        assert runner._pending_settles == {}
        assert json.loads(await redis.get(command_result_key(command.command_id)))["status"] == "DELIVERED"
    finally:
        await redis.delete(
            outbound_cursor_key(TENANT, BOT), command_result_key(command.command_id),
            replies.delivery_key(TENANT, key, target),
            lease_key(TENANT, BOT),
        )
        current = await manager.read(TENANT, BOT)
        if current is not None:
            await manager.release(current)


async def test_pending_resume_respects_retry_backoff_window(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    attempts = [0]

    class _CountingFailStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.always_fail = True

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            attempts[0] += 1
            if self.always_fail:
                raise ConnectionError("finish failed")
            return await super().finish_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    replies = _CountingFailStore(redis)
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=RecordingChannel(), leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:backoff"
    command = _command(
        DeliveryKind.TEXT, text="hello", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease.epoch,
    )
    try:
        with pytest.raises(ReceiptSettlementPending):
            await runner._handle_entry(
                (TENANT, BOT), "1-0", {"event": command.model_dump_json()}
            )
        assert attempts[0] == 1
        runner._retry_after[(TENANT, BOT)] = time.monotonic() + 60
        for _ in range(10):
            await runner._resume_pending_bots(((TENANT, BOT),))
        assert attempts[0] == 1, "退避窗口内不得重复恢复 pending"
        runner._retry_after[(TENANT, BOT)] = 0.0
        await runner._resume_pending_bots(((TENANT, BOT),))
        assert attempts[0] == 2
        await runner._resume_pending_bots(((TENANT, BOT),))
        assert attempts[0] == 2, "失败后再次进入退避窗口，不应立刻重试"
        replies.always_fail = False
        runner._retry_after[(TENANT, BOT)] = 0.0
        await runner._resume_pending_bots(((TENANT, BOT),))
        assert attempts[0] == 3
        assert (TENANT, BOT) not in runner._pending_settles
    finally:
        await redis.delete(
            outbound_cursor_key(TENANT, BOT), command_result_key(command.command_id),
            replies.delivery_key(TENANT, key, target),
        )
        await manager.release(lease)


async def test_bot_removal_finalizes_in_flight_attempt_receipt(redis: Redis) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    manager = RedisLeaseManager(redis, owner_id="owner-remove", ttl_sec=10.0)
    lease = await manager.acquire(TENANT, BOT)
    assert lease is not None

    class _FailOnceStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.fail = True

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            if self.fail:
                self.fail = False
                raise ConnectionError("finish failed")
            return await super().finish_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    replies = _FailOnceStore(redis)
    channel = RecordingChannel()
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:boot-removal"
    command = _command(
        DeliveryKind.TEXT, text="hello", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease.epoch,
    )
    try:
        with pytest.raises(ReceiptSettlementPending):
            await runner._handle_entry(
                (TENANT, BOT), "1-0", {"event": command.model_dump_json()}
            )
        assert (TENANT, BOT) in runner._pending_settles
        runner.set_bots(())
        assert runner._pending_settles == {}
        assert len(runner._stale_attempts) == 1
        await runner._finalize_stale_attempts()
        assert runner._stale_attempts == []
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None
        assert receipt["phase"] == "final" and receipt["status"] == "DELIVERED"
    finally:
        await redis.delete(
            replies.delivery_key(TENANT, key, target), lease_key(TENANT, BOT),
        )
        current = await manager.read(TENANT, BOT)
        if current is not None:
            await manager.release(current)


async def test_cache_pending_rechecks_bot_after_async_lease_read(redis: Redis) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    runner_holder: list[OutboundRunner] = []

    class _RemovingReadManager(RedisLeaseManager):
        def __init__(self, client: Redis) -> None:
            super().__init__(client, owner_id="owner-race", ttl_sec=10.0)
            self.arm = False

        async def read(self, tenant_id: str, bot_id: str):
            if self.arm:
                self.arm = False
                runner_holder[0].set_bots(())
                raise ConnectionError("lease read failed after removal")
            return await super().read(tenant_id, bot_id)

    manager = _RemovingReadManager(redis)
    lease = await manager.acquire(TENANT, BOT)
    assert lease is not None

    class _FailOnceStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.fail = True

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            if self.fail:
                self.fail = False
                raise ConnectionError("finish failed")
            return await super().finish_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    replies = _FailOnceStore(redis)
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=RecordingChannel(), leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner_holder.append(runner)
    runner.set_bots(((TENANT, BOT),))
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:cache-race"
    command = _command(
        DeliveryKind.TEXT, text="hello", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease.epoch,
    )
    try:
        # Arm the removal race only for the pending-cache lease check after execute.
        original_cache = runner._cache_pending

        async def armed_cache(bot_key, pending):  # type: ignore[no-untyped-def]
            manager.arm = True
            return await original_cache(bot_key, pending)

        runner._cache_pending = armed_cache  # type: ignore[method-assign]
        with pytest.raises(ReceiptSettlementPending):
            await runner._handle_entry(
                (TENANT, BOT), "1-0", {"event": command.model_dump_json()}
            )
        assert runner._pending_settles == {}
        assert runner._stale_attempts == []
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None
        assert receipt["phase"] == "final" and receipt["status"] == "DELIVERED"
    finally:
        await redis.delete(
            replies.delivery_key(TENANT, key, target), lease_key(TENANT, BOT),
        )
        current = await manager.read(TENANT, BOT)
        if current is not None:
            await manager.release(current)


async def test_runner_with_zero_bots_still_finalizes_stale_attempt(redis: Redis) -> None:
    manager, lease = await _lease(redis, ttl=10.0)

    class _FailOnceStore(ReplyStore):
        def __init__(self, client: Redis) -> None:
            super().__init__(client)
            self.fail = True

        async def finish_delivery_attempt(self, **kwargs: object) -> bool:
            if self.fail:
                self.fail = False
                raise ConnectionError("finish failed")
            return await super().finish_delivery_attempt(**kwargs)  # type: ignore[arg-type]

    replies = _FailOnceStore(redis)
    channel = RecordingChannel()
    runner = OutboundRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    stream_key = outbound_stream_key_for(TENANT, BOT)
    await redis.delete(stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key())
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:zero-bots-stale"
    command = _command(
        DeliveryKind.TEXT, text="hello", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease.epoch,
    )
    await redis.xadd(
        stream_key, {"event": command.model_dump_json()}, maxlen=1000, approximate=True
    )
    task = asyncio.create_task(runner.run_forever())
    try:
        async with asyncio.timeout(5):
            while not runner._pending_settles:
                await asyncio.sleep(0.01)
        runner.set_bots(())
        assert runner._bots == ()
        assert len(runner._stale_attempts) == 1
        async with asyncio.timeout(5):
            while runner._stale_attempts:
                await asyncio.sleep(0.02)
        receipt = await replies.delivery_receipt(
            tenant_id=TENANT, delivery_key=key, target_key=target
        )
        assert receipt is not None
        assert receipt["phase"] == "final" and receipt["status"] == "DELIVERED"
        assert channel.actives == ["hello"]
        assert runner._pending_settles == {}
    finally:
        runner.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.delete(
            stream_key, outbound_cursor_key(TENANT, BOT), outbound_dead_stream_key(),
            replies.delivery_key(TENANT, key, target),
        )
        await manager.release(lease)


async def test_advance_rejects_stale_lease_epoch_from_execution_context(redis: Redis) -> None:
    await redis.delete(lease_key(TENANT, BOT), lease_epoch_key(TENANT, BOT))
    manager = RedisLeaseManager(redis, owner_id="owner-epoch-advance", ttl_sec=10.0)
    lease = await manager.acquire(TENANT, BOT)
    assert lease is not None
    acquired: list[object] = []

    class _AbaAfterResultRunner(OutboundRunner):
        async def _write_result(self, result: object) -> None:
            await super()._write_result(result)  # type: ignore[arg-type]
            assert await manager.release(lease) is True  # type: ignore[arg-type]
            renewed = await manager.acquire(TENANT, BOT)
            assert renewed is not None and renewed.epoch > lease.epoch
            acquired.append(renewed)

    replies = ReplyStore(redis)
    channel = RecordingChannel()
    runner = _AbaAfterResultRunner(
        redis,
        executor=CommandExecutor(
            adapter=channel, leases=manager, replies=replies,
            owner_id=manager.owner_id,
        ),
        leases=manager,
        batch=8,
        max_age_sec=600,
    )
    runner.set_bots(((TENANT, BOT),))
    cursor_key = outbound_cursor_key(TENANT, BOT)
    await redis.delete(cursor_key)
    stream_key = outbound_stream_key_for(TENANT, BOT)
    key = f"execution:{uuid.uuid4()}:final"
    target = "WECOM:epoch-advance"
    command = _command(
        DeliveryKind.TEXT, text="hello", delivery_key=key, target_key=target,
        delivery_epoch=1, epoch=lease.epoch,
    )
    try:
        await runner._drain(
            [(stream_key, [("1-0", {"event": command.model_dump_json()})])],
            runner._stream_bots,
        )
        assert channel.actives == ["hello"]
        assert await redis.exists(command_result_key(command.command_id))
        assert await redis.get(cursor_key) is None, "旧租约周期不得推进共享游标"
        assert runner._cursors.get((TENANT, BOT)) is None
    finally:
        await redis.delete(
            cursor_key, command_result_key(command.command_id),
            replies.delivery_key(TENANT, key, target),
            lease_key(TENANT, BOT),
        )
        current = await manager.read(TENANT, BOT)
        if current is not None:
            await manager.release(current)


async def _assert_identity_fenced(executor: CommandExecutor, original: DeliveryCommand) -> None:
    a, b = original.attachments
    for change in (
        {"attachments": (b, a)},
        {"attachments": (a, _artifact_ref("changed.pdf"))},
        {"external_user_id": "other-user"},
        {"file_only": True},
        {"text": ""},
    ):
        other = original.model_copy(update={**change, "command_id": uuid.uuid4()})
        for result in (await executor.execute(other), await executor.replay_expired(other)):
            assert result is not None and result.status is CommandStatus.FAILED
            assert result.code == "IDEMPOTENCY_MISMATCH" and not result.parts


@pytest.mark.parametrize("phase", ["intent", "final"])
async def test_ordered_identity_survives_gateway_marker_loss(redis: Redis, phase: str) -> None:
    manager, lease = await _lease(redis, ttl=10.0)
    replies = ReplyStore(redis)
    channel = RecordingChannel()
    executor = CommandExecutor(
        adapter=channel, leases=manager, replies=replies, owner_id=manager.owner_id
    )
    key = f"execution:{uuid.uuid4()}:final"
    command = _command(
        DeliveryKind.TEXT, text="before", attachments=(_artifact_ref("a"), _artifact_ref("b")),
        delivery_key=key, delivery_epoch=1, epoch=lease.epoch,
    )
    receipt_key = replies.delivery_key(TENANT, key)
    try:
        if phase == "intent":
            assert await replies.start_delivery_attempt(
                tenant_id=TENANT, delivery_key=key, fingerprint=delivery_fingerprint(command),
                owner="seed", delivery_epoch=1, command_id=str(command.command_id),
                bot_lease_epoch=lease.epoch,
            )
        else:
            result = await executor.execute(command)
            assert result.status is CommandStatus.DELIVERED and len(result.parts) == 3
        record = await redis.hgetall(receipt_key)
        replay = command.model_copy(
            update={"command_id": uuid.uuid4(), "text": "after", "delivery_epoch": 2}
        )
        await _assert_identity_fenced(executor, replay)
        same = await executor.execute(replay)
        if phase == "intent":
            assert same.status is CommandStatus.RETRY
        else:
            assert same.parts == result.parts
        assert record == await redis.hgetall(receipt_key)
        await redis.hdel(receipt_key, "ordered_fingerprint")
        assert (await executor.execute(replay)).status is CommandStatus.UNKNOWN
        expired = await executor.replay_expired(replay)
        assert expired is not None and expired.status is CommandStatus.UNKNOWN
        assert len(channel.artifacts or ()) == (2 if phase == "final" else 0)
    finally:
        await redis.delete(receipt_key)
        await manager.release(lease)
