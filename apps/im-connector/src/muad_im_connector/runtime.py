"""Connector 运行时：快照 → 逐 bot 租约 → 连接/入站/出站生命周期。

职责链：

1. 每拍拉取 Console bot 快照（复用 Gateway 已验证的分页/不完整不发布语义）；
2. 对每个启用的目标通道 bot 尝试租约；**只有 owner** 才把条目交给 `WeComAdapter`；
3. 入站原始消息（含 reply_ref）写回复存储后发布到 `im.inbound`；
4. 出站按 bot 流消费；命令执行由 `CommandExecutor` 负责 fencing/降级；
5. 租约丢失立即从快照移除该 bot → 适配器断开连接；新 owner 在 TTL 后接管。

This module deliberately keeps channel-specific SDK/类型 out of the orchestration: the adapter
implements `ConnectorChannelPort`, and the runtime only sees bot snapshots and opaque messages.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Protocol

from muad_contracts import AttachmentFailure, AttachmentRef, BotSnapshotItem, ChannelEnvelope
from muad_contracts.im import (
    InboundEvent,
    inbound_stream_key,
    inbound_stream_key_for_shard,
    is_stop_command,
    shard_for,
)
from muad_im_core import (
    BatchFrame,
    BatchJournal,
    BatchSettings,
    BotSnapshotCache,
    InboundBatchCoordinator,
    InboundPublisher,
    PublishOutcome,
)
from muad_im_core.inbound_batch import FRAME_MEDIA, FRAME_TEXT, BatchLease
from muad_im_core.ingress import InboundLeaseLost
from muad_im_gateway.application.attachment_gate import (
    ATTACHMENT_COUNT_EXCEEDED,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_MESSAGE,
    AttachmentCandidate,
    evaluate_gate,
)
from muad_im_gateway.application.inbound_attachments import (
    AttachmentConflictError,
    InboundAttachmentStore,
)
from muad_im_gateway.channels.base import (
    ATTACHMENT_FETCH_FAILED,
    AttachmentFetchError,
    AttachmentSource,
    FetchedAttachment,
)
from muad_logging import get_logger
from redis.exceptions import ResponseError

from .channels.wecom.sdk_port import (
    WeComInboundMessage,
)
from .lease import BotLease, RedisLeaseManager
from .metrics import record_inbound, record_lease, record_snapshot, set_owned_bots
from .outbound import ConnectorChannelPort, OutboundRunner
from .platform_settings import (
    ConnectorBatchSettings,
    ConnectorPlatformSettings,
    default_batch_settings,
)
from .reply_store import ReplyStore

logger = get_logger(__name__)

#: 这些前缀单独成批。Gateway 仍把 /confirm 和带参数的 /new 作为普通文本处理。
COMMAND_PREFIXES = ("/bind", "/new", "/stop", "/skills", "/memory", "/confirm")


def _is_command(text: str) -> bool:
    stripped = text.strip()
    return any(
        stripped == prefix or stripped.startswith(f"{prefix} ") for prefix in COMMAND_PREFIXES
    )


class ConnectorAdapterPort(ConnectorChannelPort, Protocol):
    """Connector 运行时需要的适配器能力（企微长连接 / HTTP 探针同形）。

    继承出站端口（`send_*`/`has_bot`）：同一个适配器对象同时被 runtime 与 CommandExecutor 使用。
    """

    name: str

    def set_raw_sink(
        self, sink: Callable[[WeComInboundMessage], None] | None
    ) -> None: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def apply_snapshot(self, items: Sequence[BotSnapshotItem]) -> None: ...

    async def drop_bot(self, bot_id: str) -> None: ...

    @property
    def connection_states(self) -> Mapping[str, object]: ...


@dataclass(frozen=True, slots=True)
class OwnedBot:
    tenant_id: str
    item: BotSnapshotItem
    lease: BotLease
    valid_until: float


class ConnectorRuntime:
    def __init__(
        self,
        *,
        tenant_id: str,
        handled_channels: frozenset[str],
        adapter: ConnectorAdapterPort,
        leases: RedisLeaseManager,
        replies: ReplyStore,
        publisher: InboundPublisher,
        outbound: OutboundRunner,
        snapshot: BotSnapshotCache,
        renew_sec: float,
        attachment_concurrency: int,
        platform_settings: ConnectorPlatformSettings | None = None,
        batch_journal: BatchJournal | None = None,
        attachment_store: InboundAttachmentStore | None = None,
        max_attachment_bytes: int = MAX_ATTACHMENT_BYTES,
        inbound_queue_size: int = 10_000,
    ) -> None:
        if renew_sec <= 0 or attachment_concurrency < 1 or inbound_queue_size < 1:
            raise ValueError("renewal, attachment concurrency and inbound capacity must be positive")
        self._tenant_id = tenant_id
        self._channels = handled_channels
        self._adapter = adapter
        self._leases = leases
        self._replies = replies
        self._publisher = publisher
        self._outbound = outbound
        self._snapshot = snapshot
        self._renew_sec = renew_sec
        self._platform_settings = platform_settings
        self._configure_inbound(batch_journal, attachment_store, max_attachment_bytes,
                                inbound_queue_size, attachment_concurrency)
        self._owned: dict[tuple[str, str], OwnedBot] = {}
        self._items: tuple[BotSnapshotItem, ...] = ()
        self._tasks: list[asyncio.Task[None]] = []
        self._stopped = asyncio.Event()
        self._ready = False
        # 快照回调与续租循环都会改 `_owned`：串行化，避免一个循环把另一个刚取得的 lease
        # 当成"不在 kept 里"释放掉（实测两进程都会因此反复掉线/重连）。
        self._state_lock = asyncio.Lock()
        # 连接建立可能阻塞 10s（SDK 握手超时）：应用快照必须与续租解耦，否则 lease 会在
        # 握手期间过期，两个 Connector 互相抢连接（实测 5s TTL 下必然发生）。
        self._apply_event = asyncio.Event()
        self._desired_items: tuple[BotSnapshotItem, ...] = ()
        #: 抢不到 lease 的 bot 退避到下一窗口再试：稳态下 loser 不应该每秒对每个 bot 打 Redis。
        self._retry_after: dict[tuple[str, str], float] = {}
        self._retiring: set[tuple[str, str]] = set()

    def _configure_inbound(
        self, journal: BatchJournal | None, store: InboundAttachmentStore | None,
        max_bytes: int, capacity: int, concurrency: int,
    ) -> None:
        self._batch_coordinator = (
            InboundBatchCoordinator(journal=journal, publish=self._publish_once,
                                    capacity=capacity, lease=self._inbound_lease)
            if journal is not None
            else None
        )
        #: 入站附件落盘（设计 §3.2.1 ⑤）：**字节只在内持有连接的角色里取**，落共享存储后
        #: 上行只给 `AttachmentRef`（上层不接触 URL/aes_key）。
        self._attachment_store = store
        self._max_attachment_bytes = max_bytes
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=capacity)
        self._streams: dict[str, deque[tuple[WeComInboundMessage, int]]] = {}
        self._queued = 0
        self._preparing: dict[str, asyncio.Event] = {}
        self._stream_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._stream_retry: dict[str, float] = {}
        self._media_slots = asyncio.Semaphore(concurrency)
        self._media_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._recovered: dict[tuple[str, str], int] = {}

    # ---- lifecycle ------------------------------------------------------------
    async def start(self) -> None:
        await self._adapter.start()
        swept = await self._publisher.sweep_lost()
        if swept.lost:
            record_inbound("lost", swept.lost)
            logger.error("connector_inbound_lost_on_startup lost=%s", swept.lost)
        await self._snapshot.refresh()
        self._ready = self._snapshot.is_ready()
        self._tasks = [
            asyncio.create_task(self._snapshot.run_forever(), name="connector.snapshot"),
            asyncio.create_task(self._lease_loop(), name="connector.lease"),
            asyncio.create_task(self._apply_loop(), name="connector.apply"),
            asyncio.create_task(self._inbound_loop(), name="connector.inbound"),
            asyncio.create_task(self._outbound.run_forever(), name="connector.outbound"),
        ]
        for task in self._tasks:
            task.add_done_callback(self._critical_done)

    def _critical_done(self, task: asyncio.Task[None]) -> None:
        error = None if task.cancelled() else task.exception()
        if not self._stopped.is_set():
            record_inbound("failed")
            logger.error("connector_loop_stopped task=%s error=%s", task.get_name(),
                         type(error).__name__ if error else "cancelled_or_finished")

    async def stop(self) -> None:
        self._stopped.set()
        await self._cancel_tasks(tuple(self._tasks))
        await self._cancel_tasks(tuple(self._media_tasks.values()))
        if self._batch_coordinator is not None:
            try:
                await asyncio.wait_for(self._batch_coordinator.flush_all(), timeout=5.0)
            except TimeoutError:
                record_inbound("failed")
                logger.warning("connector_batch_shutdown_timeout")
        await self._release(tuple(self._owned))
        self._outbound.stop()
        set_owned_bots(0)
        await self._adapter.stop()

    # ---- readiness ------------------------------------------------------------
    @property
    def owned_bots(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self._owned))

    @property
    def ready(self) -> bool:
        return (self._ready and self._snapshot.is_ready()
                and all(not task.done() for task in self._tasks)
                and (self._batch_coordinator is None or self._batch_coordinator.healthy))

    def readiness_detail(self) -> dict[str, object]:
        return {
            "owned_bots": [f"{tenant}:{bot}" for tenant, bot in self.owned_bots],
            "snapshot_revision": self._snapshot.revision,
            "inbound_tasks": {task.get_name(): not task.done() for task in self._tasks},
            "attachment_tasks": len(self._media_tasks),
            "pending_batches": self._batch_coordinator.pending_count if self._batch_coordinator else 0,
            "connection_states": {
                bot_id: getattr(state, "value", state)
                for bot_id, state in self._adapter.connection_states.items()
            },
            # 未 CONNECTED 的 bot 只在**持有连接的角色**里可见（Gateway 的 readyz 不该报
            # 自己没连的 bot）。适配器没声明该能力时为空。
            "degraded_bots": dict(getattr(self._adapter, "degraded_bots", {}) or {}),
        }

    # ---- snapshot / lease -----------------------------------------------------
    async def on_snapshot(self, items: tuple[BotSnapshotItem, ...]) -> None:
        self._items = tuple(items)
        record_snapshot("ok")
        await self._reconcile()

    async def _reconcile(self) -> None:
        async with self._state_lock:
            previous = set(self._owned)
            await self._reconcile_locked()
            removed = previous - self._owned.keys()
        await self._retire(removed, disconnect=False)
        # 连接建立放到独立 worker：续租循环绝不能被 SDK 握手阻塞。
        self._apply_event.set()

    async def _retire(self, keys: set[tuple[str, str]], *, disconnect: bool) -> None:
        # 清理可能等待取件任务和连接退出，期间仅阻止同一 bot 重新取租。
        self._retiring.update(keys)
        try:
            for tenant_id, bot_id in keys:
                await self._drop_inbound_bot(tenant_id, bot_id)
                if disconnect:
                    await self._adapter.drop_bot(bot_id)
        finally:
            self._retiring.difference_update(keys)

    async def _release(self, keys: Sequence[tuple[str, str]]) -> None:
        # Revoke the entire snapshot before waiting for the first Redis release.
        leases = [self._owned.pop(key).lease for key in keys]
        for lease in leases:
            try:
                released = await self._leases.release(lease)
            except Exception as exc:  # noqa: BLE001 - local ownership is gone, Redis TTL is the fallback
                logger.warning("connector_lease_release_failed tenant=%s bot=%s epoch=%s error=%s",
                               lease.tenant_id, lease.bot_id, lease.epoch, type(exc).__name__)
                continue
            logger.info("connector_lease_released tenant=%s bot=%s owner=%s epoch=%s released=%s",
                        lease.tenant_id, lease.bot_id, lease.owner_id, lease.epoch, released)
            record_lease("released")

    async def _reconcile_locked(self) -> None:
        desired = {
            (self._tenant_id, item.bot_id): item
            for item in self._items
            if item.channel in self._channels and item.enabled
        }
        await self._release(tuple(self._owned.keys() - desired.keys()))
        for key, item in desired.items():
            current = self._owned.get(key)
            if current is not None:
                self._owned[key] = replace(current, item=item)
                continue
            now = time.monotonic()
            if key in self._retiring or now < self._retry_after.get(key, 0.0):
                continue
            lease = await self._leases.acquire(*key)
            if lease is None:
                self._retry_after[key] = now + max(1.0, self._leases.ttl_sec / 3)
                logger.debug(
                    "connector_lease_busy tenant=%s bot=%s owner=%s",
                    key[0],
                    key[1],
                    self._leases.owner_id,
                )
                continue
            self._retry_after.pop(key, None)
            record_lease("acquired")
            logger.info(
                "connector_lease_acquired tenant=%s bot=%s owner=%s epoch=%s",
                key[0],
                key[1],
                self._leases.owner_id,
                lease.epoch,
            )
            self._owned[key] = OwnedBot(self._tenant_id, item, lease, now + self._leases.ttl_sec)
        self._desired_items = tuple(self._owned[key].item for key in desired if key in self._owned)
        self._outbound.set_bots(tuple(self._owned))
        set_owned_bots(len(self._owned))

    async def _lease_loop(self) -> None:
        while not self._stopped.is_set():
            await self._sleep(self._renew_sec)
            if self._stopped.is_set():
                return
            lost: list[tuple[str, str]] = []
            async with self._state_lock:
                for key, owned in tuple(self._owned.items()):
                    # Start the local TTL before the request. Redis TIME remains authoritative.
                    valid_until = time.monotonic() + self._leases.ttl_sec
                    renewed = await self._leases.renew(owned.lease)
                    if renewed is None:
                        del self._owned[key]
                        self._retry_after.pop(key, None)
                        lost.append(key)
                        record_lease("lost")
                        logger.error(
                            "connector_lease_lost tenant=%s bot=%s epoch=%s",
                            key[0],
                            key[1],
                            owned.lease.epoch,
                        )
                        continue
                    if time.monotonic() >= owned.valid_until:
                        self._recovered.pop(key, None)
                    self._owned[key] = replace(owned, lease=renewed, valid_until=valid_until)
                    record_lease("renewed")
            # 失权立即断开，不能等下一次 apply（旧连接多活一秒就可能重复入站）。
            await self._retire(set(lost), disconnect=True)
            # 重试获取已过期但未归属的 bot（另一个 Connector 崩溃后的接管路径）。
            await self._reconcile()
            if lost:
                logger.warning("connector_owned_after_reconcile lost=%s", lost)

    async def _apply_loop(self) -> None:
        while not self._stopped.is_set():
            await self._apply_event.wait()
            if self._stopped.is_set():
                return
            self._apply_event.clear()
            expected_epochs = {
                (self._tenant_id, item.bot_id): epoch
                for item in self._desired_items
                if (epoch := self._inbound_epoch(self._tenant_id, item.bot_id)) is not None
            }
            try:
                # 恢复先于建连：旧连接已随失权断开，此时不会有新入站；
                # 恢复发布后的回执由 outbound 在连接未就绪时保持 RETRY。
                await self._recover_batches(tuple(expected_epochs))
                if self._stopped.is_set():
                    return
                # 恢复期间可能失权或换 epoch：只提交仍是当前租约的 bot，避免旧快照重新建连。
                live_items = tuple(
                    item
                    for item in self._desired_items
                    if (epoch := self._inbound_epoch(self._tenant_id, item.bot_id)) is not None
                    and expected_epochs.get((self._tenant_id, item.bot_id)) == epoch
                )
                await self._adapter.apply_snapshot(live_items)
            except Exception as exc:  # noqa: BLE001 - 连接失败由适配器退避，下一拍重试
                logger.warning(
                    "connector_apply_snapshot_failed error=%s: %s",
                    type(exc).__name__,
                    exc,
                )

    # ---- inbound --------------------------------------------------------------
    async def _inbound_loop(self) -> None:
        async with asyncio.TaskGroup() as workers:
            while not self._stopped.is_set():
                stream = await self._queue.get()
                workers.create_task(self._drain_stream(stream))

    async def _drain_stream(self, stream: str) -> None:
        pending = self._streams[stream]
        try:
            while pending and not self._stopped.is_set():
                message, epoch = pending[0]
                try:
                    if self._has_inbound_lease(message.bot_id, epoch):
                        await self._ordered_inbound(message, epoch)
                except Exception as exc:  # noqa: BLE001 - 单条坏消息不能停掉整个入站循环
                    record_inbound("failed")
                    logger.exception("connector_inbound_failed bot_id=%s message_id=%s error=%s",
                                     message.bot_id, message.message_id, type(exc).__name__)
                pending.popleft()
                self._queued -= 1
        finally:
            self._queued -= len(self._streams.pop(stream))
            self._queue.task_done()

    async def _ordered_inbound(self, message: WeComInboundMessage, epoch: int) -> None:
        route = self._batch_frame(message).route
        if is_stop_command(message.text):
            # Do not overtake an earlier frame while its reply target or batch is still being registered.
            if earlier := self._preparing.get(route):
                await earlier.wait()
            if self._has_inbound_lease(message.bot_id, epoch):
                await self._publish_inbound(message)
            return
        self._preparing[route] = ready = asyncio.Event()
        try:
            await self._publish_inbound(message)
        finally:
            ready.set()
            del self._preparing[route]

    async def _publish_inbound(self, message: WeComInboundMessage) -> None:
        epoch = self._inbound_epoch(self._tenant_id, message.bot_id)
        if epoch is None:
            record_inbound("failed")
            logger.warning("connector_inbound_without_lease bot_id=%s message_id=%s",
                           message.bot_id, message.message_id)
            return
        values = await self._platform_values()
        if not self._has_inbound_lease(message.bot_id, epoch):
            return
        await self._replies.remember_message(
            tenant_id=self._tenant_id,
            bot_id=message.bot_id,
            message_id=message.message_id,
            external_user_id=message.external_user_id,
            external_conversation_id=message.external_conversation_id,
            reply_ref=message.reply_id or None,
            epoch=epoch,
            ttl_sec=values.reply_target_ttl_sec,
        )
        if not self._has_inbound_lease(message.bot_id, epoch):
            return
        coordinator = self._batch_coordinator
        frame = self._batch_frame(message)
        on_retry = self._preparing.get(frame.publication_route)
        if coordinator is None or _is_command(message.text.strip()) or message.unsupported_media is not None:
            if coordinator is not None:
                await coordinator.flush_route(frame, "command", on_retry=on_retry)
            await self._publish_event(message, epoch)
            return
        settings = BatchSettings(values.quiet_ms, values.max_wait_ms, values.max_attachments)
        registered = await coordinator.register(
            frame, settings, wait_for_media=message.wait_for_media, on_retry=on_retry,
        )
        if not self._has_inbound_lease(message.bot_id, epoch):
            return
        if not registered:
            record_inbound("duplicate")
            return
        if message.media:
            await self._schedule_media(message, frame)

    def _inbound_lease(self, tenant_id: str, bot_id: str) -> BatchLease | None:
        owned = self._owned.get((tenant_id, bot_id))
        if owned is None or time.monotonic() >= owned.valid_until:
            return None
        return BatchLease(owned.lease.owner_id, owned.lease.epoch)

    def _inbound_epoch(self, tenant_id: str, bot_id: str) -> int | None:
        lease = self._inbound_lease(tenant_id, bot_id)
        return lease.epoch if lease is not None else None

    def _has_inbound_lease(self, bot_id: str, epoch: int) -> bool:
        if self._inbound_epoch(self._tenant_id, bot_id) == epoch:
            return True
        record_inbound("failed")
        logger.warning("connector_inbound_lease_changed bot_id=%s epoch=%s", bot_id, epoch)
        return False

    async def _schedule_media(self, message: WeComInboundMessage, frame: BatchFrame) -> None:
        coordinator = self._batch_coordinator
        assert coordinator is not None
        if len(self._media_tasks) >= self._queue.maxsize:
            logger.error("connector_attachment_capacity_exceeded message_id=%s", message.message_id)
            record_inbound("failed")
            await coordinator.fail(frame, ATTACHMENT_FETCH_FAILED)
            return
        task = asyncio.create_task(self._complete_media(message, frame),
                                   name=f"connector.media:{message.message_id}")
        key = (frame.bot_id, frame.message_id)
        self._media_tasks[key] = task
        task.add_done_callback(lambda done: self._media_done(key, done))

    async def _complete_media(self, message: WeComInboundMessage, frame: BatchFrame) -> None:
        coordinator = self._batch_coordinator
        assert coordinator is not None
        remaining = coordinator.remaining(frame)
        if not remaining:
            return
        try:
            async with asyncio.timeout(remaining):
                async with self._media_slots:
                    if not coordinator.remaining(frame):
                        return
                    event = await self._event_for(message)
            # 物化完成后释放取件名额。批次锁内裁决迟到，避免超时打断 journal 写入。
            await coordinator.complete(event)
        except TimeoutError:
            await coordinator.fail(frame, "ATTACHMENT_FETCH_TIMEOUT")
        except Exception as exc:  # noqa: BLE001 - translate unexpected per-member failures
            record_inbound("failed")
            logger.error("connector_attachment_failed message_id=%s error=%s",
                         message.message_id, type(exc).__name__)
            await coordinator.fail(frame, ATTACHMENT_FETCH_FAILED)

    def _media_done(self, key: tuple[str, str], task: asyncio.Task[None]) -> None:
        if self._media_tasks.get(key) is task:
            del self._media_tasks[key]
        if not task.cancelled() and (error := task.exception()) is not None:
            record_inbound("failed")
            logger.error("connector_attachment_task_failed error=%s", type(error).__name__)

    @staticmethod
    async def _cancel_tasks(tasks: Sequence[asyncio.Task[None]]) -> None:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _drop_inbound_bot(self, tenant_id: str, bot_id: str) -> None:
        await self._cancel_tasks(tuple(t for (bot, _), t in self._media_tasks.items() if bot == bot_id))
        if self._batch_coordinator is not None:
            await self._batch_coordinator.suspend_bot(tenant_id, bot_id)
        self._recovered.pop((tenant_id, bot_id), None)

    async def _recover_batches(
        self, keys: Sequence[tuple[str, str]] | None = None
    ) -> None:
        if self._batch_coordinator is None:
            return
        candidates = tuple(self._owned) if keys is None else tuple(keys)
        for key in candidates:
            epoch = self._inbound_epoch(*key)
            if epoch is None or self._recovered.get(key) == epoch:
                continue
            await self._batch_coordinator.recover(*key)
            if self._inbound_epoch(*key) == epoch:
                self._recovered[key] = epoch
            else:
                await self._batch_coordinator.suspend_bot(*key)

    def _batch_frame(self, message: WeComInboundMessage) -> BatchFrame:
        return BatchFrame(
            channel=self._adapter.name,
            tenant_id=self._tenant_id,
            bot_id=message.bot_id,
            external_user_id=message.external_user_id,
            external_conversation_id=message.external_conversation_id,
            message_id=message.message_id,
            kind=FRAME_MEDIA if message.media else FRAME_TEXT,
            text=message.text,
            reply_ref=message.reply_id or None,
            media_count=len(message.media),
            expected_media_count=message.expected_media_count,
            received_at=message.received_at,
        )

    async def _platform_values(self) -> ConnectorBatchSettings:
        if self._platform_settings is None:
            return default_batch_settings()
        return await self._platform_settings.batch(self._tenant_id)

    async def _event_for(self, message: WeComInboundMessage) -> InboundEvent:
        attachments, failures = await self._materialize_attachments(message)
        return InboundEvent(
            event_id=uuid.uuid4(),
            channel=self._adapter.name,
            tenant_id=self._tenant_id,
            bot_id=message.bot_id,
            external_message_id=message.message_id,
            external_conversation_id=message.external_conversation_id,
            external_user_id=message.external_user_id,
            text=message.text,
            attachments=attachments,
            attachment_keys=tuple(failure.key for failure in failures),
            attachment_failures=failures,
            unsupported_media=message.unsupported_media,
            reply_ref=message.reply_id or None,
            received_at=message.received_at,
        )

    async def _publish_event(self, message: WeComInboundMessage, epoch: int) -> None:
        event = await self._event_for(message)
        for attempt in range(3):
            if self._stopped.is_set():
                raise asyncio.CancelledError
            if not self._has_inbound_lease(event.bot_id, epoch):
                return
            try:
                await self._publish_once(event)
            except InboundLeaseLost:
                record_inbound("failed")
                logger.warning("connector_inbound_lease_changed bot_id=%s epoch=%s", event.bot_id, epoch)
                return
            except Exception as exc:  # noqa: BLE001 - Redis 抖动不能吞消息
                record_inbound("failed")
                logger.error(
                    "connector_inbound_publish_failed message_id=%s error=%s",
                    event.external_message_id,
                    type(exc).__name__,
                )
                if not self._has_inbound_lease(event.bot_id, epoch):
                    return
                frame = self._batch_frame(message)
                if not is_stop_command(message.text) and (ready := self._preparing.get(frame.route)):
                    ready.set()
                if self._batch_coordinator is not None:
                    await self._batch_coordinator.defer(frame, event)
                    return
                if attempt == 2:
                    raise
                await self._sleep(2.0**attempt)
                continue
            return

    async def _publish_once(self, event: InboundEvent, member_ids: Sequence[str] | None = None) -> None:
        epoch = self._inbound_epoch(event.tenant_id, event.bot_id)
        if epoch is None:
            raise InboundLeaseLost
        stream = inbound_stream_key(event, shards=self._publisher.shards)
        async with self._stream_locks[stream]:
            # A full stream permits one probe per retry interval, including background batch timers.
            if (delay := self._stream_retry.get(stream, 0.0) - time.monotonic()) > 0:
                await self._sleep(delay)
            if self._inbound_epoch(event.tenant_id, event.bot_id) != epoch:
                raise InboundLeaseLost
            try:
                await self._append_event(event, member_ids, epoch, stream in self._stream_retry)
            except ResponseError as exc:
                if str(exc) == "INBOUND_FULL":
                    self._stream_retry[stream] = time.monotonic() + 1.0
                raise
            self._stream_retry.pop(stream, None)

    async def _append_event(
        self, event: InboundEvent, member_ids: Sequence[str] | None, epoch: int, retry: bool,
    ) -> None:
        # Commands bypass the PUBLISHING journal write. Delayed probes must renew the ownership check.
        if not member_ids or retry:
            current = await self._leases.read(event.tenant_id, event.bot_id)
            if current is None or current.epoch != epoch or current.owner_id != self._leases.owner_id:
                raise InboundLeaseLost
        if event.attachment_failures and member_ids:
            # 命令、第二段文字或超限可能提前封批，已无归属的取件不能继续占用名额。
            for message_id in member_ids:
                task = self._media_tasks.get((event.bot_id, message_id))
                if task is not None:
                    task.cancel()
        outcome = await self._publisher.publish(
            event, dedupe_ids=member_ids,
            lease_valid=lambda: self._inbound_epoch(event.tenant_id, event.bot_id) == epoch,
        )
        record_inbound("published" if outcome is PublishOutcome.PUBLISHED else "duplicate")

    async def _materialize_attachments(
        self, message: WeComInboundMessage
    ) -> tuple[tuple[AttachmentRef, ...], tuple[AttachmentFailure, ...]]:
        """取件 + 门控 + 落共享存储；失败逐项翻译成渠道中立原因码（不静默丢）。

        与 Gateway 原先的本地取件完全同序：数量上限先行（超出的不下载）→ 下载/解密 →
        类型/体积门控 → 原子落盘。区别只是执行者换成了持有长连接的 Connector。
        """
        store = self._attachment_store
        if store is None or not message.media:
            return (), ()
        adapter = self._adapter
        if not isinstance(adapter, AttachmentSource):
            return (), tuple(
                AttachmentFailure(key=f"{message.message_id}#{index}",
                                  code=ATTACHMENT_FETCH_FAILED)
                for index in range(len(message.media))
            )
        envelope = _media_envelope(adapter.name, message)
        refs: list[AttachmentRef] = []
        failures: list[AttachmentFailure] = []
        fetched: list[tuple[int, FetchedAttachment]] = []
        limit = min(len(message.media), MAX_ATTACHMENTS_PER_MESSAGE)
        for index in range(len(message.media)):
            key = f"{message.message_id}#{index}"
            if index >= limit:
                failures.append(AttachmentFailure(key=key, code=ATTACHMENT_COUNT_EXCEEDED))
                continue
            try:
                content = await adapter.fetch_attachment(
                    envelope, index, max_bytes=self._max_attachment_bytes
                )
            except AttachmentFetchError as exc:
                logger.warning(
                    "connector_attachment_fetch_failed message_id=%s index=%s code=%s",
                    message.message_id,
                    index,
                    exc.code,
                )
                failures.append(AttachmentFailure(key=key, code=exc.code))
                continue
            fetched.append((index, content))
        decision = evaluate_gate(
            [
                AttachmentCandidate(
                    media_type=content.media_type,
                    size=len(content.data),
                    filename=content.filename,
                )
                for _index, content in fetched
            ]
        )
        rejected = {rejection.index: rejection.code for rejection in decision.rejected}
        for position, (index, content) in enumerate(fetched):
            key = f"{message.message_id}#{index}"
            code = rejected.get(position)
            if code is not None:
                failures.append(AttachmentFailure(key=key, code=code, media_type=content.media_type))
                continue
            try:
                refs.append(
                    store.persist(
                        token=message.message_id,
                        index=index,
                        content=content,
                        source_channel=adapter.name,
                    )
                )
            except (AttachmentConflictError, OSError) as exc:
                logger.error(
                    "connector_attachment_persist_failed message_id=%s index=%s error=%s",
                    message.message_id,
                    index,
                    type(exc).__name__,
                )
                failures.append(AttachmentFailure(key=key, code=ATTACHMENT_FETCH_FAILED))
        return tuple(refs), tuple(failures)

    # ---- helpers --------------------------------------------------------------
    def raw_sink(self, message: WeComInboundMessage) -> None:
        """适配器回调 → 有界队列；队满时显式失败（不静默丢）。"""
        if self._stopped.is_set():
            record_inbound("failed")
            logger.warning("connector_inbound_after_stop message_id=%s", message.message_id)
            return
        epoch = self._inbound_epoch(self._tenant_id, message.bot_id)
        if epoch is None:
            record_inbound("failed")
            logger.warning("connector_inbound_without_lease bot_id=%s", message.bot_id)
            return
        shard = shard_for(self._batch_frame(message).route, self._publisher.shards)
        stream = inbound_stream_key_for_shard(shard, stop=is_stop_command(message.text))
        pending = self._streams.get(stream)
        # Count queued and active frames together. A single stream cannot consume the last other slot.
        per_stream = max(1, self._queue.maxsize - 1)
        if self._queued >= self._queue.maxsize or (pending and len(pending) >= per_stream):
            logger.critical(
                "connector_inbound_queue_full bot_id=%s message_id=%s",
                message.bot_id,
                message.message_id,
            )
            record_inbound("failed")
            return
        if pending is None:
            self._queue.put_nowait(stream)
            pending = self._streams[stream] = deque()
        pending.append((message, epoch))
        self._queued += 1

    async def _sleep(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stopped.wait(), timeout=seconds)


def _media_envelope(channel: str, message: WeComInboundMessage) -> ChannelEnvelope:
    """适配器按 (bot_id, message_id) 查找取件引用。"""
    return ChannelEnvelope(
        channel=channel,
        bot_id=message.bot_id,
        external_user_id=message.external_user_id,
        external_conversation_id=message.external_conversation_id,
        message_id=message.message_id,
        text="",
    )


async def drain_inbound(
    runtime: ConnectorRuntime, messages: Iterable[WeComInboundMessage]
) -> None:
    """测试辅助：把消息逐个投递到 runtime 队列并等待发布（不改变生产路径）。"""
    for message in messages:
        runtime.raw_sink(message)
    await asyncio.sleep(0)
