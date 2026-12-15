"""Connector 出站命令消费：按 bot 流读取、幂等执行、fencing 与降级回报。

为什么按 bot 分流（`muad:im.outbound:{tenant}:{bot_id}`）：bot lease 是逐 bot 的，两个 Connector
可以各自持有同一 shard 里的不同 bot；只要命令进入共享 shard，非 owner 就可能读到别人的命令。
按 bot 分流后，Connector 只读自己持有 lease 的 bot 流，命令归属由键本身保证。

诚实结局（design §3.3 / E-04）：

- `DELIVERED`：按要求送达（会话内回复或主动发送）；
- `DEGRADED`：reply_ref 过期/epoch 失配/会话内发送失败，改走主动发送——用户确实收到了内容，
  但形态与请求不同；结果里带原因码，调用方可写 DEGRADED 审计；
- `FENCED`：本进程已不是该 bot 的 owner，**不发送**，命令留给新 owner；
- `FAILED` / `EXPIRED`：显式失败，绝不假装成功。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, Protocol, cast, runtime_checkable
from uuid import UUID
from weakref import WeakValueDictionary

from muad_contracts import (
    AttachmentRef,
    DeliveryMessage,
    DeliveryPart,
    DeliveryPartStatus,
    DeliveryResponse,
    DeliveryRouteInput,
    RunStatus,
)
from muad_contracts.im import (
    DeliveryCommand,
    DeliveryKind,
    command_result_key,
    message_stream_id,
    outbound_cursor_key,
    outbound_dead_stream_key,
    outbound_stream_key_for,
)
from muad_im_gateway.channels.base import ArtifactDeliveryError, ChannelBotNotFound
from muad_logging import get_logger
from muad_message_delivery import aggregate_parts, judge_response, validate_parts
from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster

from .channels.outcomes import ChannelNotReady, SendOutcomeUnknown, SendRejected
from .lease import BotLease, RedisLeaseManager
from .metrics import (
    record_outbound,
)
from .reply_store import ReplyHandoff, ReplyStore

logger = get_logger(__name__)

RESULT_TTL_SEC = 600
OUTBOUND_RETRY_BACKOFF_SEC = 1.0
HANDOFF_LEAD_SEC = 5
HANDOFF_POLL_SEC = 0.5
HANDOFF_STATE_TIMEOUT_SEC = 1.0
HANDOFF_BATCH = 16
#: 出站流式帧（状态 + 正文）的**最小时距**。企微限「同一会话回复+主动推送合计 30 条/分钟」，
#: 每帧携带的都是累积全文，所以把窗口内的增量合并掉不丢内容，只少刷几次。
#: 终态、独立文本、文件不受此限（它们各自是一次事实，不能被吞）。
FRAME_MIN_INTERVAL_SEC = 2.0
#: 与网关标称节拍同频时，投递抖动会让每一拍都「差一点不到 2s」而被判合并——实测会吞掉
#: 一半的状态刷新（`00:00 → 00:04 → 00:08`）。窗口留一点容差，标称节拍永不自我吞没。
FRAME_PACING_TOLERANCE_SEC = 0.25
#: 节拍表超过该规模才回收：一条会话同时只有一两条活跃消息，正常不会走到这里。
PACING_ENTRIES_SOFT_CAP = 1024
PACING_STALE_SEC = 60.0
COMMAND_MARKER_PREFIX = "muad:connector:cmd"
STREAM_MAXLEN = 100_000
RESULT_CODE_OUTCOME_UNKNOWN = "IM_DELIVERY_OUTCOME_UNKNOWN"
RESULT_CODE_REPLY_EXPIRED = "REPLY_REF_EXPIRED"
RESULT_CODE_REPLY_FAILED = "REPLY_SEND_FAILED"
RESULT_CODE_LEASE_LOST = "LEASE_LOST"
RESULT_CODE_FENCED = "FENCED"
RESULT_CODE_CHANNEL_UNAVAILABLE = "CHANNEL_UNAVAILABLE"
RESULT_CODE_EXECUTION_FAILED = "COMMAND_EXECUTION_FAILED"
RESULT_CODE_EXPIRED = "COMMAND_EXPIRED"
RESULT_CODE_BAD_PAYLOAD = "COMMAND_PAYLOAD_INVALID"
RESULT_CODE_DELIVERY_IN_FLIGHT = "DELIVERY_IN_FLIGHT"


class CommandStatus(StrEnum):
    ACCEPTED = "ACCEPTED"
    DELIVERED = "DELIVERED"
    UNKNOWN = "UNKNOWN"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"
    FENCED = "FENCED"
    EXPIRED = "EXPIRED"
    DUPLICATE = "DUPLICATE"
    #: 非终态：bot 连接尚未就绪；命令留在 Stream 里，下一次 XREAD 重试（不写结果、不前进 cursor）。
    RETRY = "RETRY"


@dataclass(frozen=True, slots=True)
class CommandResult:
    command_id: str
    status: CommandStatus
    code: str = ""
    detail: str = ""
    epoch: int = 0
    fallback_url: str | None = None
    #: 有界分项证据：正文（存在时序号 0）与附件（从 1 起）。
    parts: tuple[DeliveryPart, ...] = ()
    #: 适配器产出的路由不透明串：网关写交付审计时用它（不自己拼渠道形状）。
    route_key: str = ""

    @property
    def terminal(self) -> bool:
        return self.status in (
            CommandStatus.DELIVERED,
            CommandStatus.DEGRADED,
            CommandStatus.UNKNOWN,
            CommandStatus.FAILED,
            CommandStatus.EXPIRED,
        )

    def payload(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "status": self.status.value,
            "code": self.code,
            "detail": self.detail,
            "epoch": self.epoch,
            "fallback_url": self.fallback_url,
            "parts": [part.model_dump(mode="json") for part in self.parts],
            "route_key": self.route_key,
            "at": datetime.now(UTC).isoformat(),
        }


class ConnectorChannelPort(Protocol):
    """Connector 需要的渠道能力：只含"发出去"与连接存在性，不暴露 SDK 类型。"""

    def has_bot(self, bot_id: str) -> bool: ...

    async def send_active(self, route: DeliveryRouteInput, message: DeliveryMessage) -> None: ...

    async def send_status(
        self,
        route: DeliveryRouteInput,
        reply_ref: str,
        stream_id: str,
        status: str,
        body: str,
    ) -> None:
        """状态帧：**不是正文**（由适配器决定如何标记，例如企微的 `<think>` 段）。"""
        ...

    async def send_reply_text(
        self, route: DeliveryRouteInput, reply_ref: str, text: str
    ) -> None: ...

    async def send_reply_stream(
        self,
        route: DeliveryRouteInput,
        reply_ref: str,
        stream_id: str,
        text: str,
        *,
        finish: bool,
    ) -> None: ...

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
        """返回 `(outcome, fallback_url)`；outcome 是渠道中立的 DELIVERED/DEGRADED。"""
        ...

    def route_key(self, route: DeliveryRouteInput) -> str:
        """把一条路由压成**可读的不透明串**（交付审计用；形状由适配器决定）。"""
        ...


@runtime_checkable
class WindowedReplyChannel(Protocol):
    @property
    def stream_window_sec(self) -> int: ...


@runtime_checkable
class StreamPreviewLimit(Protocol):
    @property
    def stream_preview_bytes(self) -> int: ...


class RunReader(Protocol):
    async def get_run(self, run_id: UUID, *, tenant_id: str) -> dict[str, Any]: ...


def route_of(command: DeliveryCommand) -> DeliveryRouteInput:
    return DeliveryRouteInput(
        channel=command.channel,
        bot_id=command.bot_id,
        external_user_id=command.external_user_id,
        external_conversation_id=command.external_conversation_id,
    )


class CommandExecutor:
    """把一条命令翻译成渠道动作；所有降级都在这里显式留原因。"""

    def __init__(
        self,
        *,
        adapter: ConnectorChannelPort,
        leases: RedisLeaseManager,
        replies: ReplyStore,
        owner_id: str,
        frame_min_interval_sec: float = FRAME_MIN_INTERVAL_SEC,
        clock: Callable[[], float] = time.monotonic,
        run_reader: RunReader | None = None,
    ) -> None:
        self._adapter = adapter
        self._leases = leases
        self._replies = replies
        self._owner_id = owner_id
        self._buffers: dict[str, list[str]] = {}
        #: 每条流最近一次状态行：正文帧也要带上它，否则「正在回复」行会随正文帧消失。
        self._statuses: dict[str, str] = {}
        self._frame_min_interval_sec = frame_min_interval_sec
        self._stream_window_sec = (
            adapter.stream_window_sec if isinstance(adapter, WindowedReplyChannel) else None
        )
        self._run_reader = run_reader
        self._window_locks: WeakValueDictionary[tuple[str, str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._clock = clock
        self._last_frame_at: dict[tuple[str, str, str], float] = {}

    @staticmethod
    def _pacing_key(command: DeliveryCommand) -> tuple[str, str, str]:
        return (
            command.tenant_id,
            command.bot_id,
            command.message_id or command.stream_id or "",
        )

    def _restore_pacing(
        self, command: DeliveryCommand, previous: float | None
    ) -> None:
        key = self._pacing_key(command)
        if previous is None:
            self._last_frame_at.pop(key, None)
        else:
            self._last_frame_at[key] = previous

    def _paced(self, command: DeliveryCommand, *, force: bool = False) -> bool:
        """本帧是否可以立刻发送；`False` = 离上一帧太近，合并进下一帧（内容不丢）。

        只约束「同一会话的流式刷新」：状态帧与正文帧共享一个最小时距，因为企微对同一会话
        的回复与主动推送合计限 30 条/分钟。终态/文本/文件不走这里。
        """
        if self._frame_min_interval_sec <= 0:
            return True
        key = self._pacing_key(command)
        now = self._clock()
        last = self._last_frame_at.get(key)
        if (
            not force
            and last is not None
            and now - last < self._frame_min_interval_sec - FRAME_PACING_TOLERANCE_SEC
        ):
            return False
        self._last_frame_at[key] = now
        if len(self._last_frame_at) > PACING_ENTRIES_SOFT_CAP:
            horizon = now - PACING_STALE_SEC
            for stale in [item for item, at in self._last_frame_at.items() if at < horizon]:
                del self._last_frame_at[stale]
        return True

    def _clear_stream(self, command: DeliveryCommand) -> None:
        key = self._buffer_key(command)
        self._buffers.pop(key, None)
        self._statuses.pop(key, None)

    def _known_failure(
        self, command: DeliveryCommand, exc: Exception, lease: BotLease
    ) -> CommandResult | None:
        if isinstance(exc, ArtifactDeliveryError):
            return self._result(command, CommandStatus.FAILED, code=exc.code, epoch=lease.epoch)
        if isinstance(exc, SendRejected):
            return self._result(command, CommandStatus.FAILED, code=exc.code, epoch=lease.epoch)
        if isinstance(exc, SendOutcomeUnknown):
            return self._result(
                command,
                CommandStatus.UNKNOWN,
                code=RESULT_CODE_OUTCOME_UNKNOWN,
                epoch=lease.epoch,
            )
        if isinstance(exc, (ChannelNotReady, ChannelBotNotFound)):
            return self._result(
                command,
                CommandStatus.RETRY,
                code=RESULT_CODE_CHANNEL_UNAVAILABLE,
                detail=type(exc).__name__,
                epoch=lease.epoch,
            )
        return None

    @property
    def handoff_enabled(self) -> bool:
        return self._stream_window_sec is not None and self._run_reader is not None

    @property
    def handoff_store(self) -> ReplyStore:
        return self._replies

    def _window_lock(self, tenant_id: str, bot_id: str, message_id: str) -> asyncio.Lock:
        key = (tenant_id, bot_id, message_id)
        lock = self._window_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._window_locks[key] = lock
        return lock

    async def execute(self, command: DeliveryCommand) -> CommandResult:
        if self.handoff_enabled and command.message_id:
            async with self._window_lock(command.tenant_id, command.bot_id, command.message_id):
                return await self._execute(command)
        return await self._execute(command)

    async def _execute(self, command: DeliveryCommand) -> CommandResult:
        replayed = await self._receipt_replay(command)
        if replayed is not None:
            return replayed
        lease_or_result = await self._resolve_lease(command)
        if isinstance(lease_or_result, CommandResult):
            return lease_or_result
        lease = lease_or_result
        reply_ref, reply_problem = await self._usable_reply(command, lease)
        owner: str | None = None
        if command.delivery_key:
            owner = uuid.uuid4().hex
            started = await self._start_attempt(command, owner)
            if started != 1:
                blocked = await self._receipt_replay(command)
                if blocked is not None:
                    return blocked
                record_outbound("RETRY", "DELIVERY_DISPATCH_NOT_ELIGIBLE")
                return self._result(
                    command,
                    CommandStatus.RETRY,
                    code=RESULT_CODE_DELIVERY_IN_FLIGHT,
                    detail="delivery dispatch not eligible",
                    epoch=lease.epoch,
                )
        result = await self._run_command(
            command, route_of(command), reply_ref, reply_problem, lease, owner
        )
        if command.delivery_key and owner is not None:
            if result.status in _NO_RECEIPT_STATUSES:
                await self._clear_attempt(command, owner)
            else:
                persisted = await self.remember_delivery(
                    command, result, delivery_owner=owner
                )
                if not persisted:
                    logger.warning(
                        "connector_delivery_receipt_rejected command_id=%s",
                        command.command_id,
                    )
                    blocked = await self._receipt_replay(command)
                    if blocked is not None:
                        result = blocked
            await self._release_placement(command, owner)
        return result

    async def _start_attempt(self, command: DeliveryCommand, owner: str) -> int:
        allowed = await self._replies.start_delivery_attempt(
            tenant_id=command.tenant_id,
            delivery_key=command.delivery_key or "",
            target_key=command.target_key,
            owner=owner,
            delivery_epoch=command.delivery_epoch or 0,
            code=RESULT_CODE_OUTCOME_UNKNOWN,
            detail="delivery attempt started",
        )
        if allowed != 1:
            record_outbound("RETRY", "DELIVERY_DISPATCH_NOT_ELIGIBLE")
        return allowed

    async def _save_progress(
        self, command: DeliveryCommand, owner: str | None, part: DeliveryPart
    ) -> bool:
        if not command.delivery_key or owner is None:
            return True
        try:
            recorded = await self._replies.record_delivery_part(
                tenant_id=command.tenant_id,
                delivery_key=command.delivery_key,
                target_key=command.target_key,
                owner=owner,
                delivery_epoch=command.delivery_epoch or 0,
                part=part,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 持久化失败保留已有证据并停止后续派发
            logger.warning(
                "connector_delivery_progress_failed command_id=%s error=%s",
                command.command_id,
                type(exc).__name__,
            )
            record_outbound("UNKNOWN", "DELIVERY_PERSIST_FAILED")
            return False
        if not recorded:
            logger.warning(
                "connector_delivery_progress_rejected command_id=%s",
                command.command_id,
            )
            record_outbound("UNKNOWN", "DELIVERY_INTENT_LOST")
            return False
        return True

    async def _clear_attempt(self, command: DeliveryCommand, owner: str) -> None:
        if not command.delivery_key:
            return
        await self._replies.clear_delivery_attempt(
            tenant_id=command.tenant_id,
            delivery_key=command.delivery_key,
            target_key=command.target_key,
            delivery_epoch=command.delivery_epoch or 0,
            owner=owner,
        )

    async def _release_placement(
        self, command: DeliveryCommand, owner: str
    ) -> None:
        if not command.delivery_key:
            return
        try:
            await self._replies.release_delivery(
                tenant_id=command.tenant_id,
                delivery_key=command.delivery_key,
                target_key=command.target_key,
                owner=owner,
            )
        except Exception as exc:  # noqa: BLE001 - 结果已持久化，占位过期兜底
            logger.warning(
                "connector_outbound_release_failed command_id=%s error=%s",
                command.command_id,
                type(exc).__name__,
            )

    async def _receipt_replay(self, command: DeliveryCommand) -> CommandResult | None:
        if not command.delivery_key:
            return None
        receipt = await self._replies.delivery_receipt(
            tenant_id=command.tenant_id,
            delivery_key=command.delivery_key,
            target_key=command.target_key,
        )
        if receipt is None:
            return None
        parsed = self._parse_receipt(command, receipt)
        if parsed is None:
            return self._result(
                command,
                CommandStatus.UNKNOWN,
                code=RESULT_CODE_OUTCOME_UNKNOWN,
                detail="delivery receipt corrupt",
                epoch=0,
            )
        stored, stored_epoch, blocks_new_epoch = parsed
        if blocks_new_epoch:
            return stored
        if command.delivery_epoch is None:
            return stored if stored_epoch > 0 else None
        return stored if stored_epoch >= command.delivery_epoch else None

    def _parse_receipt(
        self, command: DeliveryCommand, receipt: Mapping[str, Any]
    ) -> tuple[CommandResult, int, bool] | None:
        try:
            epoch, status, parts, fallback_url = _decode_receipt(receipt)
            judged = _validate_stored_receipt(
                command, status, parts, fallback_url, str(receipt.get("code") or "")
            )
        except (ValueError, TypeError, json.JSONDecodeError):
            return None
        blocks_new_epoch = status in {
            CommandStatus.DELIVERED,
            CommandStatus.DEGRADED,
            CommandStatus.UNKNOWN,
        } or any(
            part.status in {"DELIVERED", "DEGRADED", "UNKNOWN"}
            for part in judged.parts
        )
        result = self._result(
            command,
            status,
            code=str(receipt.get("code") or ""),
            detail=str(receipt.get("detail") or "delivery receipt replay"),
            epoch=0,
            fallback_url=fallback_url or None,
            parts=judged.parts,
        )
        return result, epoch, blocks_new_epoch

    async def _resolve_lease(self, command: DeliveryCommand) -> BotLease | CommandResult:
        lease = await self._leases.read(command.tenant_id, command.bot_id)
        if lease is None or lease.owner_id != self._owner_id:
            return self._result(
                command,
                CommandStatus.FENCED,
                code=RESULT_CODE_LEASE_LOST,
                detail="bot lease is not owned by this connector",
                epoch=lease.epoch if lease else 0,
            )
        if not self._adapter.has_bot(command.bot_id):
            return self._result(
                command,
                CommandStatus.RETRY,
                code=RESULT_CODE_CHANNEL_UNAVAILABLE,
                detail="bot connection is not ready",
                epoch=lease.epoch,
            )
        if command.epoch and command.epoch > lease.epoch:
            return self._result(
                command,
                CommandStatus.FENCED,
                code=RESULT_CODE_FENCED,
                detail=f"command epoch {command.epoch} > owner epoch {lease.epoch}",
                epoch=lease.epoch,
            )
        return lease

    async def _run_command(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str | None,
        reply_problem: str,
        lease: BotLease,
        owner: str | None = None,
    ) -> CommandResult:
        try:
            return await self._dispatch_command(
                command, route, reply_ref, reply_problem, lease, owner
            )
        except (ArtifactDeliveryError, SendRejected, SendOutcomeUnknown,
                ChannelNotReady, ChannelBotNotFound) as exc:
            failure = self._known_failure(command, exc, lease)
            assert failure is not None
            return failure
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 渠道任意异常都要变成诚实失败
            return self._internal_failure(command, exc, lease)

    async def _dispatch_command(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str | None,
        reply_problem: str,
        lease: BotLease,
        owner: str | None = None,
    ) -> CommandResult:
        if command.kind is DeliveryKind.BIND_REPLY_WINDOW:
            return await self._bind_handoff(command, lease)
        if command.attachments:
            return await self._message(
                command, route, reply_ref, reply_problem, lease, owner
            )
        if command.kind is DeliveryKind.TEXT:
            return await self._text(command, route, reply_ref, reply_problem, lease)
        if command.kind is DeliveryKind.DELTA:
            if bool(command.payload.get("status")):
                return await self._status(command, route, reply_ref, lease)
            return await self._delta(command, route, reply_ref, reply_problem, lease)
        if command.kind is DeliveryKind.TERMINAL:
            return await self._terminal(command, route, reply_ref, reply_problem, lease)
        if command.kind is DeliveryKind.ARTIFACT:
            return await self._artifact(command, route, reply_ref, reply_problem, lease)
        return self._result(
            command,
            CommandStatus.FAILED,
            code=RESULT_CODE_EXECUTION_FAILED,
            detail=f"unsupported kind {command.kind}",
            epoch=lease.epoch,
        )

    def _internal_failure(
        self, command: DeliveryCommand, exc: Exception, lease: BotLease
    ) -> CommandResult:
        logger.warning(
            "connector_command_failed command_id=%s kind=%s error=%s: %s",
            command.command_id,
            command.kind,
            type(exc).__name__,
            exc,
        )
        return self._result(
            command,
            CommandStatus.FAILED,
            code=RESULT_CODE_CHANNEL_UNAVAILABLE,
            detail=type(exc).__name__,
            epoch=lease.epoch,
        )

    async def _usable_reply(
        self, command: DeliveryCommand, lease: BotLease
    ) -> tuple[str | None, str]:
        """判断回复目标是否可用；不可用时返回原因（调用方据此 DEGRADED）。

        Gateway 的请求面**不认识 reply_ref**（那是 Connector 的 reply store），它只带
        入站消息身份与 route。所以这里按 owner 自己的存储解析：
        带 `message_id` 时查原消息回调，显式传入的回调和 epoch 也要匹配。
        Connector 接管后，Gateway 的单次回执仍可使用已保存的原消息回调。
        """
        if command.message_id and (not command.reply_ref or self._stream_window_sec is not None):
            target = await self._replies.resolve_message(
                tenant_id=command.tenant_id,
                bot_id=command.bot_id,
                message_id=command.message_id,
            )
            if self._stream_window_sec is not None:
                # 附件批次恢复会在新租约下重发 Gateway 的原消息单次回执。
                requires_current_target = (
                    command.kind is not DeliveryKind.TEXT or bool(command.reply_ref or command.epoch)
                )
                if (
                    target is None
                    or (requires_current_target and target.epoch != lease.epoch)
                    or (command.epoch and command.epoch != lease.epoch)
                    or (command.reply_ref and command.reply_ref != target.reply_ref)
                ):
                    return None, RESULT_CODE_REPLY_EXPIRED
            if target is not None:
                return target.reply_ref, ""
            return None, RESULT_CODE_REPLY_EXPIRED
        if not command.reply_ref:
            # **没有原消息/显式回调就不借用“本路由最新回调”**：那会把后台投递挂到同会话
            # 后来的那条消息上（甚至开出第二个气泡）。确认原目标不可用 ⇒ 只走主动发送。
            return None, ""
        if command.epoch and command.epoch < lease.epoch:
            return None, RESULT_CODE_REPLY_EXPIRED
        target = await self._replies.resolve_ref(
            tenant_id=command.tenant_id,
            bot_id=command.bot_id,
            reply_ref=command.reply_ref,
        )
        if target is None:
            return None, RESULT_CODE_REPLY_EXPIRED
        if command.epoch and target.epoch and command.epoch != target.epoch:
            return None, RESULT_CODE_REPLY_EXPIRED
        return command.reply_ref, ""

    async def _handoff_state(self, command: DeliveryCommand) -> str:
        if self._stream_window_sec is None or not command.message_id:
            return ""
        return await self._replies.handoff_state(
            tenant_id=command.tenant_id, bot_id=command.bot_id, message_id=command.message_id,
        )

    async def _begin_stream_frame(
        self, command: DeliveryCommand, reply_ref: str, lease: BotLease,
    ) -> int | None:
        if self._stream_window_sec is None or command.message_id is None:
            return 0
        return await self._replies.start_stream_window(
            tenant_id=command.tenant_id, bot_id=command.bot_id,
            message_id=command.message_id, reply_ref=reply_ref,
            epoch=lease.epoch, window_sec=self._stream_window_sec,
        )

    async def _acknowledge_stream_frame(
        self, command: DeliveryCommand, started_ms: int, lease: BotLease, body: str,
    ) -> None:
        if started_ms == 0 or command.message_id is None:
            return
        try:
            ready = await self._replies.acknowledge_stream(
                tenant_id=command.tenant_id, bot_id=command.bot_id,
                message_id=command.message_id, started_ms=started_ms, epoch=lease.epoch, body=body,
            )
            if ready:
                await self._index_handoff(command, ready)
        except Exception as exc:  # noqa: BLE001 - the channel already acknowledged the frame
            logger.warning(
                "connector_stream_ack_persist_failed command_id=%s error=%s",
                command.command_id, type(exc).__name__,
            )

    async def _bind_handoff(self, command: DeliveryCommand, lease: BotLease) -> CommandResult:
        if (
            self.handoff_enabled and command.message_id and command.run_id
            and command.stream_id and command.text
        ):
            ready = await self._replies.bind_handoff(command, lease.epoch)
            if ready:
                await self._index_handoff(command, ready)
        return self._result(command, CommandStatus.ACCEPTED, epoch=lease.epoch)

    async def _index_handoff(self, command: DeliveryCommand, started_ms: int) -> None:
        if command.message_id is None or self._stream_window_sec is None:
            return
        lead_sec = min(HANDOFF_LEAD_SEC, self._stream_window_sec // 2)
        due_ms = started_ms + (self._stream_window_sec - lead_sec) * 1000
        await self._replies.index_handoff(
            tenant_id=command.tenant_id, bot_id=command.bot_id, message_id=command.message_id,
            started_ms=started_ms, due_ms=due_ms,
        )

    async def handoff_once(self, tenant_id: str, bot_id: str, message_id: str) -> None:
        async with self._window_lock(tenant_id, bot_id, message_id):
            try:
                candidate = await self._replies.load_handoff(tenant_id, bot_id, message_id)
            except ValueError as exc:
                logger.warning("connector_handoff_binding_invalid error=%s", type(exc).__name__)
                candidate = None
            if candidate is not None:
                await self._send_handoff_if_running(candidate)
            await self._replies.forget_handoff(tenant_id, bot_id, message_id)

    async def _send_handoff_if_running(self, candidate: ReplyHandoff) -> None:
        command = candidate.command
        lease = await self._current_handoff_lease(candidate)
        if lease is None or not await self._run_is_active(command):
            return
        lease = await self._current_handoff_lease(candidate)
        if lease is None:
            return
        reply_ref, _ = await self._usable_reply(command, lease)
        if reply_ref is None or command.stream_id is None:
            return
        budget_ms = await self._replies.reserve_handoff(command, lease.epoch)
        if budget_ms <= 0:
            return
        body = candidate.displayed_body
        text = f"{body}\n\n{command.text}" if body else command.text
        outcome = await self._send_handoff_frame(command, reply_ref, command.stream_id, text, budget_ms)
        await self._replies.settle_handoff(command, lease.epoch, outcome)
        if outcome == "closed":
            key = self._buffer_key(command)
            self._statuses.pop(key, None)
            self._buffers.pop(key, None)
        record_outbound("reply_handoff", outcome)
        logger.info("connector_reply_handoff run_id=%s outcome=%s", command.run_id, outcome)

    async def _current_handoff_lease(self, candidate: ReplyHandoff) -> BotLease | None:
        command = candidate.command
        lease = await self._leases.read(command.tenant_id, command.bot_id)
        if lease is None or lease.owner_id != self._owner_id or lease.epoch != candidate.epoch:
            return None
        return lease if self._adapter.has_bot(command.bot_id) else None

    async def _run_is_active(self, command: DeliveryCommand) -> bool:
        if self._run_reader is None or command.run_id is None:
            return False
        try:
            async with asyncio.timeout(HANDOFF_STATE_TIMEOUT_SEC):
                run = await self._run_reader.get_run(command.run_id, tenant_id=command.tenant_id)
        except Exception as exc:  # noqa: BLE001 - a notice requires a positively known Run state
            logger.warning("connector_handoff_state_unavailable run_id=%s error=%s",
                           command.run_id, type(exc).__name__)
            record_outbound("reply_handoff", "run_state_unavailable")
            return False
        return (
            run.get("status") in {RunStatus.RUNNING, RunStatus.WAITING_TOOL}
            and not run.get("cancel_requested")
        )

    async def _send_handoff_frame(
        self, command: DeliveryCommand, reply_ref: str, stream_id: str, text: str, budget_ms: int,
    ) -> Literal["closed", "rejected", "unknown"]:
        try:
            async with asyncio.timeout(budget_ms / 1000):
                await self._adapter.send_reply_stream(
                    route_of(command), reply_ref, stream_id, text, finish=True,
                )
        except SendRejected:
            return "rejected"
        except Exception as exc:  # noqa: BLE001 - wait until the hard deadline before active delivery
            logger.warning("connector_handoff_ack_unavailable run_id=%s error=%s",
                           command.run_id, type(exc).__name__)
            return "unknown"
        return "closed"

    def _stream_preview(self, body: str) -> str:
        if self.handoff_enabled and isinstance(self._adapter, StreamPreviewLimit):
            cap = self._adapter.stream_preview_bytes
            return body.encode("utf-8")[:cap].decode("utf-8", errors="ignore")
        return body

    async def _status(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str | None,
        lease: BotLease,
    ) -> CommandResult:
        """状态帧：不是正文，不进入正文缓冲；没有可用回调时**可丢**（不主动发一条噪音）。"""
        if reply_ref is None:
            return self._result(
                command, CommandStatus.ACCEPTED, detail="status dropped (no reply target)",
                epoch=lease.epoch,
            )
        if await self._handoff_state(command) in {"closed", "pending", "unknown"}:
            return self._result(
                command, CommandStatus.ACCEPTED, detail="stream handed off", epoch=lease.epoch,
            )
        if command.message_id and await self._replies.is_finished(
            tenant_id=command.tenant_id,
            bot_id=command.bot_id,
            message_id=command.message_id,
        ):
            return self._result(
                command, CommandStatus.ACCEPTED, detail="stream already finished", epoch=lease.epoch
            )
        key = self._buffer_key(command)
        body = self._stream_preview("".join(self._buffers.get(key, ())))
        # 状态被节拍合并时也要更新缓存：下一帧正文会带上最新的状态行。
        self._statuses[key] = command.text
        if not self._paced(command, force=bool(command.payload.get("priority"))):
            return self._result(
                command, CommandStatus.DELIVERED, detail="status coalesced", epoch=lease.epoch
            )
        started_ms = await self._begin_stream_frame(command, reply_ref, lease)
        if started_ms is None:
            return self._result(
                command, CommandStatus.ACCEPTED, code=RESULT_CODE_REPLY_EXPIRED, epoch=lease.epoch
            )
        try:
            await self._adapter.send_status(
                route, reply_ref, command.stream_id or key, command.text, body
            )
        except Exception as exc:  # noqa: BLE001 - 状态可丢；下一个 tick 带最新阶段重来
            logger.warning(
                "connector_status_failed command_id=%s error=%s",
                command.command_id,
                type(exc).__name__,
            )
            return self._result(
                command, CommandStatus.ACCEPTED, code=RESULT_CODE_REPLY_FAILED,
                detail="status dropped", epoch=lease.epoch,
            )
        await self._acknowledge_stream_frame(command, started_ms, lease, body)
        return self._result(command, CommandStatus.DELIVERED, epoch=lease.epoch)

    async def _text(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str | None,
        reply_problem: str,
        lease: BotLease,
    ) -> CommandResult:
        if command.message_id and await self._replies.is_finished(
            tenant_id=command.tenant_id,
            bot_id=command.bot_id,
            message_id=command.message_id,
        ):
            # 该消息的流已经关闭：独立文本不能假装送达，也不重开原气泡；用主动发送
            # 落一条新消息，并如实标记 DEGRADED（回执 ACK 依赖这个真实结论）。
            await self._adapter.send_active(
                route, DeliveryMessage(text=command.text)
            )
            return self._result(
                command,
                CommandStatus.DEGRADED,
                code=RESULT_CODE_REPLY_EXPIRED,
                detail="text active send (stream already finished)",
                epoch=lease.epoch,
            )
        if reply_ref is not None:
            try:
                await self._adapter.send_reply_text(route, reply_ref, command.text)
                return self._result(command, CommandStatus.DELIVERED, epoch=lease.epoch)
            except (ChannelNotReady, ChannelBotNotFound, SendOutcomeUnknown):
                raise
            except Exception as exc:  # noqa: BLE001 - 会话回调失效时降级主动发送
                logger.warning(
                    "connector_reply_text_failed command_id=%s error=%s",
                    command.command_id,
                    type(exc).__name__,
                )
                reply_problem = RESULT_CODE_REPLY_FAILED
        await self._adapter.send_active(route, DeliveryMessage(text=command.text))
        status = CommandStatus.DEGRADED if reply_problem else CommandStatus.DELIVERED
        return self._result(
            command, status, code=reply_problem, detail="active send", epoch=lease.epoch
        )

    async def _delta(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str | None,
        reply_problem: str,
        lease: BotLease,
    ) -> CommandResult:
        if await self._handoff_state(command) in {"closed", "pending", "unknown"}:
            return self._result(
                command, CommandStatus.ACCEPTED, detail="stream handed off", epoch=lease.epoch,
            )
        if command.message_id and await self._replies.is_finished(
            tenant_id=command.tenant_id,
            bot_id=command.bot_id,
            message_id=command.message_id,
        ):
            return self._result(
                command, CommandStatus.ACCEPTED, detail="stream already finished", epoch=lease.epoch
            )
        key = self._buffer_key(command)
        buffers = self._buffers.setdefault(key, [])
        buffers.append(command.text)
        if reply_ref is not None:
            sent = await self._send_delta_stream(
                command, route, reply_ref, key, buffers, lease
            )
            if sent is not None:
                return sent
            reply_problem = RESULT_CODE_REPLY_FAILED
        return self._result(
            command,
            CommandStatus.DEGRADED if reply_problem else CommandStatus.ACCEPTED,
            code=reply_problem,
            detail="buffered for active send",
            epoch=lease.epoch,
        )

    async def _send_delta_stream(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str,
        key: str,
        buffers: list[str],
        lease: BotLease,
    ) -> CommandResult | None:
        previous_frame_at = self._last_frame_at.get(self._pacing_key(command))
        if not self._paced(command, force=bool(command.payload.get("priority"))):
            return self._result(
                command, CommandStatus.DELIVERED, detail="delta coalesced", epoch=lease.epoch
            )
        started_ms = await self._begin_stream_frame(command, reply_ref, lease)
        if started_ms is None:
            return self._result(
                command, CommandStatus.ACCEPTED, code=RESULT_CODE_REPLY_EXPIRED,
                detail="buffered for active send", epoch=lease.epoch,
            )
        body = self._stream_preview("".join(buffers))
        status = self._statuses.get(key, "")
        try:
            await self._adapter.send_reply_stream(
                route,
                reply_ref,
                command.stream_id or key,
                f"{status}\n\n{body}" if status else body,
                finish=False,
            )
            await self._acknowledge_stream_frame(command, started_ms, lease, body)
            return self._result(command, CommandStatus.DELIVERED, epoch=lease.epoch)
        except (ChannelNotReady, ChannelBotNotFound):
            buffers.pop()
            if not buffers:
                self._buffers.pop(key, None)
            self._restore_pacing(command, previous_frame_at)
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "connector_reply_stream_failed command_id=%s error=%s",
                command.command_id,
                type(exc).__name__,
            )
            return None

    async def _terminal(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str | None,
        reply_problem: str,
        lease: BotLease,
    ) -> CommandResult:
        if command.message_id and await self._replies.is_finished(
            tenant_id=command.tenant_id, bot_id=command.bot_id, message_id=command.message_id,
        ):
            return await self._finished_terminal(command, route, lease)
        handoff = await self._handoff_state(command)
        if handoff in {"pending", "unknown"} and reply_ref is not None:
            return self._result(command, CommandStatus.RETRY, epoch=lease.epoch)
        if handoff == "closed":
            reply_ref, reply_problem = None, RESULT_CODE_REPLY_EXPIRED

        key = self._buffer_key(command)
        buffered = "".join(self._buffers.get(key, ()))
        text = self._terminal_text(command, buffered)
        stream_id = command.stream_id or (
            message_stream_id(command.bot_id, command.message_id) if command.message_id else key
        )
        if reply_ref is not None:
            result = await self._send_terminal_stream(command, route, reply_ref, stream_id, text, lease)
            if result is not None:
                self._clear_stream(command)
                return result
            reply_problem = RESULT_CODE_REPLY_FAILED

        try:
            if text:
                if (
                    self._stream_window_sec is not None
                    and command.message_id
                    and reply_problem == RESULT_CODE_REPLY_EXPIRED
                ):
                    await self._replies.mark_reply_unavailable(
                        tenant_id=command.tenant_id, bot_id=command.bot_id, message_id=command.message_id,
                    )
                await self._adapter.send_active(route, DeliveryMessage(text=text))
        except SendOutcomeUnknown:
            self._clear_stream(command)
            return self._unknown_terminal(command, lease)
        except (ChannelNotReady, ChannelBotNotFound, asyncio.CancelledError):
            raise
        except Exception:
            self._clear_stream(command)
            raise
        if not await self._record_terminal(command):
            self._clear_stream(command)
            return self._unknown_terminal(command, lease)
        self._clear_stream(command)
        status = CommandStatus.DEGRADED if reply_problem else CommandStatus.DELIVERED
        return self._result(
            command, status, code=reply_problem, detail="active send (terminal)", epoch=lease.epoch,
        )

    async def _finished_terminal(
        self, command: DeliveryCommand, route: DeliveryRouteInput, lease: BotLease,
    ) -> CommandResult:
        if (command.payload.get("question") or command.payload.get("receipt")) and command.text:
            try:
                await self._adapter.send_active(route, DeliveryMessage(text=command.text))
            except SendOutcomeUnknown:
                return self._unknown_terminal(command, lease)
            return self._result(
                command, CommandStatus.DEGRADED, code=RESULT_CODE_REPLY_EXPIRED,
                detail="question active send (stream already finished)", epoch=lease.epoch,
            )
        return self._result(
            command, CommandStatus.DELIVERED, detail="stream already finished", epoch=lease.epoch,
        )

    @staticmethod
    def _terminal_text(command: DeliveryCommand, buffered: str) -> str:
        if command.payload.get("question"):
            if buffered and command.text and command.text not in buffered:
                return f"{buffered}\n\n{command.text}"
            return command.text or buffered
        if command.delivery_key:
            return buffered if command.text and command.text in buffered else command.text or buffered
        return buffered + command.text

    async def _send_terminal_stream(
        self, command: DeliveryCommand, route: DeliveryRouteInput, reply_ref: str,
        stream_id: str, text: str, lease: BotLease,
    ) -> CommandResult | None:
        try:
            await self._adapter.send_reply_stream(route, reply_ref, stream_id, text, finish=True)
        except SendOutcomeUnknown:
            return self._unknown_terminal(command, lease)
        except (ChannelNotReady, ChannelBotNotFound):
            raise
        except Exception as exc:  # noqa: BLE001 - distinguish rejection from an uncertain send
            if self._stream_window_sec is not None and not isinstance(exc, SendRejected):
                return self._unknown_terminal(command, lease)
            logger.warning(
                "connector_reply_terminal_failed command_id=%s error=%s",
                command.command_id, type(exc).__name__,
            )
            return None
        if not await self._record_terminal(command):
            return self._unknown_terminal(command, lease)
        try:
            await self._replies.remember_stream(
                tenant_id=command.tenant_id, run_id=str(command.run_id or self._buffer_key(command)),
                stream_id=stream_id, last_text=text, epoch=lease.epoch,
            )
        except Exception as exc:  # noqa: BLE001 - final frame and close marker are already confirmed
            logger.warning(
                "connector_terminal_snapshot_failed command_id=%s error=%s",
                command.command_id, type(exc).__name__,
            )
        return self._result(command, CommandStatus.DELIVERED, epoch=lease.epoch)

    async def _record_terminal(self, command: DeliveryCommand) -> bool:
        if command.message_id:
            try:
                await self._replies.mark_finished(
                    tenant_id=command.tenant_id, bot_id=command.bot_id, message_id=command.message_id,
                )
            except Exception as exc:  # noqa: BLE001 - acknowledgement has already arrived
                logger.warning(
                    "connector_terminal_record_failed command_id=%s error=%s",
                    command.command_id, type(exc).__name__,
                )
                return False
        return True

    def _unknown_terminal(self, command: DeliveryCommand, lease: BotLease) -> CommandResult:
        return self._result(
            command, CommandStatus.UNKNOWN, code=RESULT_CODE_OUTCOME_UNKNOWN, epoch=lease.epoch,
        )

    async def _message(
        self, command: DeliveryCommand, route: DeliveryRouteInput,
        reply_ref: str | None, reply_problem: str, lease: BotLease,
        owner: str | None = None,
    ) -> CommandResult:
        """一条消息多个附件：正文先发，分项证据逐项记录；部分失败/未知不再整条重发。"""
        parts: list[DeliveryPart] = []
        text_result = await self._message_text(
            command, route, reply_ref, reply_problem, lease
        )
        if text_result is not None:
            part = _evidence_part("TEXT", 0, text_result)
            if part is not None:
                parts.append(part)
            if text_result.status in _MESSAGE_STOP_STATUSES:
                return self._message_failure(command, lease, text_result, parts, 1)
            if part is not None and not await self._save_progress(command, owner, part):
                return self._persistence_failure(command, lease, parts)
        if await self._handoff_state(command) == "closed" or (
            text_result is not None and text_result.detail == "active send (terminal)"
        ):
            reply_ref = None
        fallback_url = text_result.fallback_url if text_result is not None else None
        code = text_result.code if text_result is not None else ""
        for index, attachment in enumerate(command.attachments, start=1):
            result = await self._attachment_command(
                command, route, reply_ref, reply_problem, lease, attachment
            )
            if result.status is CommandStatus.RETRY and any(
                part.status in {"DELIVERED", "DEGRADED"} for part in parts
            ):
                return self._partial_failure(
                    command, lease, parts, index, fallback_url, result
                )
            part = _evidence_part("ATTACHMENT", index, result)
            if part is not None:
                parts.append(part)
            if result.status in _MESSAGE_STOP_STATUSES:
                return self._message_failure(command, lease, result, parts, index + 1)
            if result.status is CommandStatus.DEGRADED:
                fallback_url = fallback_url or result.fallback_url
                code = code or result.code
            if index < len(command.attachments):
                if part is not None and not await self._save_progress(
                    command, owner, part
                ):
                    return self._persistence_failure(command, lease, parts)
        return self._message_result(command, lease, parts, reply_problem, fallback_url, code)

    def _persistence_failure(
        self,
        command: DeliveryCommand,
        lease: BotLease,
        parts: list[DeliveryPart],
    ) -> CommandResult:
        return self._result(
            command,
            CommandStatus.UNKNOWN,
            code=RESULT_CODE_OUTCOME_UNKNOWN,
            detail="delivery progress persistence failed",
            epoch=lease.epoch,
            parts=tuple(parts),
        )

    async def _message_text(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str | None,
        reply_problem: str,
        lease: BotLease,
    ) -> CommandResult | None:
        if command.kind is DeliveryKind.TERMINAL:
            return await self._terminal(command, route, reply_ref, reply_problem, lease)
        if command.text.strip():
            return await self._text(command, route, reply_ref, reply_problem, lease)
        return None

    async def _attachment_command(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str | None,
        reply_problem: str,
        lease: BotLease,
        attachment: AttachmentRef,
    ) -> CommandResult:
        scoped = command.model_copy(
            update={
                "kind": DeliveryKind.ARTIFACT,
                "artifact": attachment,
                "attachments": (),
            }
        )
        return await self._artifact(scoped, route, reply_ref, reply_problem, lease)

    def _message_result(
        self,
        command: DeliveryCommand,
        lease: BotLease,
        parts: list[DeliveryPart],
        reply_problem: str,
        fallback_url: str | None,
        code: str,
    ) -> CommandResult:
        aggregated = aggregate_parts(parts)
        overall = {
            "DEGRADED": CommandStatus.DEGRADED,
            "DELIVERED": CommandStatus.DELIVERED,
            "UNKNOWN": CommandStatus.UNKNOWN,
            "FAILED": CommandStatus.FAILED,
            "CANCELLED": CommandStatus.FAILED,
        }.get(aggregated or "", CommandStatus.UNKNOWN)
        if overall is CommandStatus.DELIVERED and reply_problem:
            overall = CommandStatus.DEGRADED
            code = code or reply_problem
        return self._result(
            command,
            overall,
            code=code,
            detail="message with attachments",
            epoch=lease.epoch,
            fallback_url=fallback_url,
            parts=tuple(parts),
        )

    def _message_failure(
        self,
        command: DeliveryCommand,
        lease: BotLease,
        result: CommandResult,
        parts: list[DeliveryPart],
        next_attachment: int,
    ) -> CommandResult:
        return self._result(
            command,
            result.status,
            code=result.code,
            detail=result.detail,
            epoch=lease.epoch,
            fallback_url=result.fallback_url,
            parts=tuple(parts + _cancelled_attachments(command, next_attachment)),
        )

    def _partial_failure(
        self,
        command: DeliveryCommand,
        lease: BotLease,
        parts: list[DeliveryPart],
        index: int,
        fallback_url: str | None,
        result: CommandResult,
    ) -> CommandResult:
        return self._result(
            command,
            CommandStatus.FAILED,
            code=result.code,
            detail=result.detail,
            epoch=lease.epoch,
            fallback_url=fallback_url,
            parts=tuple(parts + _cancelled_attachments(command, index)),
        )

    def _artifact_result(
        self,
        command: DeliveryCommand,
        *,
        status: CommandStatus,
        part_status: DeliveryPartStatus,
        epoch: int,
        code: str = "",
        detail: str = "",
        fallback_url: str | None = None,
    ) -> CommandResult:
        return self._result(
            command,
            status,
            code=code,
            detail=detail,
            epoch=epoch,
            fallback_url=fallback_url,
            parts=(
                DeliveryPart(
                    kind="ATTACHMENT",
                    ordinal=1,
                    status=part_status,
                    reason_code=code or None,
                ),
            ),
        )

    async def _artifact(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str | None,
        reply_problem: str,
        lease: BotLease,
    ) -> CommandResult:
        artifact = command.artifact
        if artifact is None:
            return self._artifact_result(
                command,
                status=CommandStatus.FAILED,
                part_status="FAILED",
                code=RESULT_CODE_EXECUTION_FAILED,
                detail="artifact is missing",
                epoch=lease.epoch,
            )
        try:
            outcome, fallback_url = await self._adapter.deliver_artifact_with_target(
                route,
                artifact,
                tenant_id=command.tenant_id,
                run_id=str(command.run_id) if command.run_id else None,
                reply_ref=reply_ref,
                file_only=command.file_only,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one execution boundary for single/multi
            return self._artifact_failure(command, exc, lease)
        return self._artifact_outcome(
            command, outcome, fallback_url, reply_ref, reply_problem, lease
        )

    def _artifact_outcome(
        self,
        command: DeliveryCommand,
        outcome: str,
        fallback_url: str | None,
        reply_ref: str | None,
        reply_problem: str,
        lease: BotLease,
    ) -> CommandResult:
        if outcome == "DEGRADED":
            code = (
                "ARTIFACT_DEGRADED"
                if reply_ref is not None
                else RESULT_CODE_REPLY_EXPIRED
            )
            return self._artifact_result(
                command,
                status=CommandStatus.DEGRADED,
                part_status="DEGRADED",
                code=code,
                detail="artifact degraded",
                fallback_url=fallback_url,
                epoch=lease.epoch,
            )
        status = (
            CommandStatus.DEGRADED
            if reply_problem and not command.file_only
            else CommandStatus.DELIVERED
        )
        return self._artifact_result(
            command,
            status=status,
            part_status="DELIVERED",
            code=reply_problem if status is CommandStatus.DEGRADED else "",
            detail="artifact sent" if status is CommandStatus.DELIVERED else "active artifact send",
            fallback_url=fallback_url,
            epoch=lease.epoch,
        )

    def _artifact_failure(
        self, command: DeliveryCommand, exc: Exception, lease: BotLease
    ) -> CommandResult:
        mapped = self._known_failure(command, exc, lease)
        if mapped is None:
            logger.warning(
                "connector_attachment_failed command_id=%s error=%s",
                command.command_id,
                type(exc).__name__,
            )
            mapped = self._result(
                command,
                CommandStatus.FAILED,
                code=RESULT_CODE_CHANNEL_UNAVAILABLE,
                detail=type(exc).__name__,
                epoch=lease.epoch,
            )
        return self._artifact_result(
            command,
            status=mapped.status,
            part_status=_part_status(mapped.status) or "FAILED",
            code=mapped.code,
            detail=mapped.detail,
            epoch=lease.epoch,
        )

    def _buffer_key(self, command: DeliveryCommand) -> str:
        return str(command.run_id or command.stream_id or command.command_id)

    async def remember_delivery(
        self,
        command: DeliveryCommand,
        result: CommandResult,
        *,
        delivery_owner: str | None = None,
    ) -> bool:
        """把终态/降级的真实发送结果按 (tenant, delivery_key, target_key) 持久化。

        同一逻辑投递键可以扇出到多个目标；目标身份不进键，第二个收件人会被当成回放
        而永远收不到内容。已派发分项或结果未知的交付冻结；只有确认完全未派发的
        FAILED 才允许更高 epoch 重新获得发送资格。
        """
        if not command.delivery_key:
            return True
        if result.status not in (
            CommandStatus.DELIVERED,
            CommandStatus.DEGRADED,
            CommandStatus.UNKNOWN,
            CommandStatus.FAILED,
        ):
            return True
        return await self._replies.remember_delivery(
            tenant_id=command.tenant_id,
            delivery_key=command.delivery_key,
            target_key=command.target_key,
            delivery_epoch=command.delivery_epoch or 0,
            status=result.status.value,
            code=result.code,
            detail=result.detail,
            fallback_url=result.fallback_url,
            parts=result.parts,
            delivery_owner=delivery_owner,
        )

    def _result(
        self,
        command: DeliveryCommand,
        status: CommandStatus,
        *,
        code: str = "",
        detail: str = "",
        epoch: int = 0,
        fallback_url: str | None = None,
        parts: tuple[DeliveryPart, ...] = (),
    ) -> CommandResult:
        return CommandResult(
            command_id=str(command.command_id),
            status=status,
            code=code,
            detail=detail,
            epoch=epoch,
            fallback_url=fallback_url,
            parts=parts,
            route_key=self._route_key(command),
        )

    def _route_key(self, command: DeliveryCommand) -> str:
        """审计用的路由串：适配器产不出也不能把一次**已完成的发送**改成失败。"""
        try:
            return self._adapter.route_key(route_of(command))
        except Exception as exc:  # noqa: BLE001 - 观测字段不得影响投递结论
            logger.warning(
                "connector_route_key_unavailable command_id=%s error=%s",
                command.command_id,
                type(exc).__name__,
            )
            return ""


class OutboundRunner:
    """按 bot 流消费命令；cursor 持久化让接管者能续读未处理命令。"""

    def __init__(
        self,
        redis: Redis | RedisCluster,
        *,
        executor: CommandExecutor,
        leases: RedisLeaseManager,
        batch: int = 64,
        max_age_sec: int = 600,
    ) -> None:
        if batch < 1 or max_age_sec < 1:
            raise ValueError("outbound limits must be positive")
        self._redis = redis
        self._executor = executor
        self._leases = leases
        self._batch = batch
        self._max_age = max_age_sec
        self._bots: tuple[tuple[str, str], ...] = ()
        self._bot_set: frozenset[tuple[str, str]] = frozenset()
        self._bot_streams: dict[tuple[str, str], str] = {}
        self._stream_bots: dict[str, tuple[str, str]] = {}
        self._cursors: dict[tuple[str, str], str] = {}
        self._retry_after: dict[tuple[str, str], float] = {}
        self._stopped = asyncio.Event()

    def set_bots(self, bots: tuple[tuple[str, str], ...]) -> None:
        new_bots = tuple(sorted(set(bots)))
        if new_bots == self._bots:
            return
        self._bots = new_bots
        self._bot_set = frozenset(new_bots)
        self._bot_streams = {
            key: outbound_stream_key_for(*key) for key in new_bots
        }
        self._stream_bots = {
            stream_key: key for key, stream_key in self._bot_streams.items()
        }
        self._cursors = {
            key: cursor for key, cursor in self._cursors.items() if key in self._bot_set
        }
        self._retry_after = {
            key: deadline for key, deadline in self._retry_after.items()
            if key in self._bot_set
        }

    async def run_forever(self) -> None:
        if not self._executor.handoff_enabled:
            await self._run_commands()
            return
        async with asyncio.TaskGroup() as group:
            group.create_task(self.run_handoffs(), name="connector.reply_handoffs")
            await self._run_commands()

    def _select_ready_bots(
        self, bots: tuple[tuple[str, str], ...], now: float
    ) -> tuple[list[tuple[str, str]], float | None]:
        ready: list[tuple[str, str]] = []
        next_retry: float | None = None
        for key in bots:
            deadline = self._retry_after.get(key, 0.0)
            if deadline <= now:
                ready.append(key)
            elif next_retry is None or deadline < next_retry:
                next_retry = deadline
        return ready, next_retry

    async def _run_commands(self) -> None:
        while not self._stopped.is_set():
            bots = self._bots
            if not bots:
                await self._sleep(1.0)
                continue
            try:
                await self._ensure_cursors(bots)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Redis 故障不退出出站循环
                logger.warning(
                    "connector_outbound_cursor_load_failed error=%s", type(exc).__name__
                )
                await self._sleep(1.0)
                continue
            if self._bots is not bots:
                continue
            stream_bots = self._stream_bots
            now = time.monotonic()
            ready, next_retry = self._select_ready_bots(bots, now)
            if not ready:
                if next_retry is not None:
                    delay = next_retry - now
                    if delay > 0:
                        await self._sleep(delay)
                continue
            streams = {
                self._bot_streams[key]: self._cursors[key] for key in ready
            }
            block_ms = 1000
            if next_retry is not None:
                remaining = max(0.0, next_retry - time.monotonic())
                block_ms = max(1, min(1000, int(remaining * 1000)))
            try:
                response = await cast(
                    Awaitable[Any],
                    self._redis.xread(
                        cast(Any, streams), count=self._batch, block=block_ms
                    ),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Redis 抖动不退出循环
                logger.warning("connector_outbound_xread_failed error=%s", type(exc).__name__)
                await self._sleep(1.0)
                continue
            if not response:
                continue
            await self._drain(response, stream_bots)

    async def run_handoffs(self) -> None:
        while not self._stopped.is_set():
            if self._bots and self._executor.handoff_enabled:
                try:
                    await self._dispatch_handoffs()
                except Exception as exc:  # noqa: BLE001 - recover pending deadlines on the next poll
                    logger.warning("connector_handoff_poll_failed error=%s", type(exc).__name__)
            await self._sleep(HANDOFF_POLL_SEC)

    async def _dispatch_handoffs(self) -> None:
        store = self._executor.handoff_store
        now_ms = await store.server_time_ms()
        due: list[tuple[str, str, str]] = []
        for tenant_id, bot_id in self._bots:
            entries = await store.due_handoffs(
                tenant_id, bot_id, now_ms=now_ms, limit=HANDOFF_BATCH - len(due),
            )
            due.extend((tenant_id, bot_id, message_id) for message_id in entries)
            if len(due) >= HANDOFF_BATCH:
                break
        results = await asyncio.gather(
            *(self._executor.handoff_once(*target) for target in due),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                logger.warning("connector_handoff_attempt_failed error=%s", type(result).__name__)

    def stop(self) -> None:
        self._stopped.set()

    async def _ensure_cursors(
        self, bots: tuple[tuple[str, str], ...] | None = None
    ) -> None:
        snapshot = self._bots if bots is None else bots
        loaded: dict[tuple[str, str], str] = {}
        for tenant, bot in snapshot:
            key = (tenant, bot)
            if key in self._cursors or key in loaded:
                continue
            stored = await self._redis.get(outbound_cursor_key(tenant, bot))
            if self._bots is not snapshot:
                return
            loaded[key] = _text(stored) or "0-0"
        if self._bots is not snapshot:
            return
        self._cursors.update(loaded)

    async def _drain(
        self, response: list[Any], stream_bots: Mapping[str, tuple[str, str]]
    ) -> None:
        """处理一批消息；某 bot 需重试时只停止该 bot 的 Stream 并记录其独立退避时间。"""
        for stream_key, entries in response:
            key = stream_bots.get(_text(stream_key))
            if key is None:
                continue
            for entry_id, fields in entries:
                try:
                    outcome = await self._handle_entry(key, _text(entry_id), _fields(fields))
                    if outcome == "retry":
                        if key in self._bot_set:
                            self._retry_after[key] = (
                                time.monotonic() + OUTBOUND_RETRY_BACKOFF_SEC
                            )
                        break
                    await self._advance(key, _text(entry_id))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 单条基础设施失败不杀死循环
                    logger.warning(
                        "connector_outbound_entry_failed tenant=%s bot=%s error=%s",
                        key[0],
                        key[1],
                        type(exc).__name__,
                    )
                    if key in self._bot_set:
                        self._retry_after[key] = (
                            time.monotonic() + OUTBOUND_RETRY_BACKOFF_SEC
                        )
                    break

    async def _handle_entry(
        self, bot_key: tuple[str, str], entry_id: str, fields: dict[str, str]
    ) -> str:
        command = await self._decode_entry(bot_key, entry_id, fields)
        if command is None:
            return "advance"
        early = await self._preflight_entry(command, fields)
        if early is not None:
            return early
        result = await self._executor.execute(command)
        return await self._settle_entry(command, fields, result)

    async def _decode_entry(
        self, bot_key: tuple[str, str], entry_id: str, fields: dict[str, str]
    ) -> DeliveryCommand | None:
        tenant_id, bot_id = bot_key
        try:
            return DeliveryCommand.model_validate_json(fields.get("event", ""))
        except Exception as exc:  # noqa: BLE001 - 坏载荷必须进 dead-letter
            logger.error(
                "connector_outbound_bad_payload tenant=%s bot=%s entry=%s error=%s",
                tenant_id,
                bot_id,
                entry_id,
                type(exc).__name__,
            )
            await self._dead_letter(fields, f"{RESULT_CODE_BAD_PAYLOAD}: {type(exc).__name__}")
            record_outbound("FAILED", "bad_payload")
            return None

    async def _preflight_entry(
        self, command: DeliveryCommand, fields: dict[str, str]
    ) -> str | None:
        if await self._redis.exists(command_result_key(command.command_id)):
            await self._ensure_existing_dead_letter(command, fields)
            record_outbound("DUPLICATE", "result_exists")
            return "advance"
        age = time.time() - command.created_at.timestamp()
        if age <= self._max_age:
            return None
        await self._write_result(
            CommandResult(
                command_id=str(command.command_id),
                status=CommandStatus.EXPIRED,
                code=RESULT_CODE_EXPIRED,
                detail=f"command age {age:.0f}s exceeds {self._max_age}s",
            )
        )
        record_outbound("EXPIRED", "age")
        return "advance"

    async def _ensure_existing_dead_letter(
        self, command: DeliveryCommand, fields: dict[str, str]
    ) -> None:
        raw = await self._redis.get(command_result_key(command.command_id))
        if raw is None:
            return
        try:
            payload = json.loads(_text(raw))
        except ValueError:
            return
        if isinstance(payload, dict) and payload.get("status") == CommandStatus.FAILED.value:
            await self._dead_letter(
                fields,
                str(payload.get("code") or "failed"),
                command_id=str(command.command_id),
            )

    async def _settle_entry(
        self,
        command: DeliveryCommand,
        fields: dict[str, str],
        result: CommandResult,
    ) -> str:
        if result.status is CommandStatus.RETRY:
            record_outbound("RETRY", result.code)
            return "retry"
        if result.status is CommandStatus.FENCED and result.code == RESULT_CODE_LEASE_LOST:
            record_outbound("FENCED", result.code)
            return "retry"
        if result.status is CommandStatus.FAILED:
            await self._dead_letter(
                fields,
                result.code or "failed",
                command_id=str(command.command_id),
            )
        await self._write_result(result)
        record_outbound(result.status.value, result.code)
        return "advance"

    async def _write_result(self, result: CommandResult) -> None:
        payload = json.dumps(result.payload(), ensure_ascii=False)
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.set(command_result_key(result.command_id), payload, ex=RESULT_TTL_SEC)
            pipe.set(
                f"{COMMAND_MARKER_PREFIX}:{result.command_id}", "1", ex=RESULT_TTL_SEC
            )
            await pipe.execute()

    async def _dead_letter(
        self, fields: dict[str, str], error: str, *, command_id: str | None = None
    ) -> None:
        marker = (
            f"{COMMAND_MARKER_PREFIX}:dead:{command_id}" if command_id else None
        )
        if marker is not None and await self._redis.exists(marker):
            return
        await self._redis.xadd(
            outbound_dead_stream_key(),
            cast(Any, {**fields, "error": error}),
            maxlen=10_000,
            approximate=True,
        )
        if marker is not None:
            await self._redis.set(marker, "1", ex=RESULT_TTL_SEC)
        record_outbound("DEAD_LETTER", error)

    async def _advance(self, key: tuple[str, str], entry_id: str) -> None:
        # cursor 是 bot 级共享键：只有当前 owner 才能写。旧 owner 在失权瞬间写 cursor
        # 会让新 owner 跳过尚未执行的命令。
        lease = await self._leases.read(*key)
        if lease is None or lease.owner_id != self._leases.owner_id:
            return
        self._cursors[key] = entry_id
        await self._redis.set(outbound_cursor_key(*key), entry_id)

    async def _sleep(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stopped.wait(), timeout=seconds)

def _decode_receipt(
    receipt: Mapping[str, Any],
) -> tuple[int, CommandStatus, tuple[DeliveryPart, ...], str | None]:
    if "delivery_epoch" not in receipt or "parts" not in receipt:
        raise ValueError("receipt is missing required fields")
    epoch = int(receipt["delivery_epoch"])
    if epoch < 0:
        raise ValueError("negative delivery epoch")
    status = CommandStatus(str(receipt.get("status") or ""))
    if status not in _STORED_RECEIPT_STATUSES:
        raise ValueError("receipt has non-terminal status")
    raw_parts = json.loads(str(receipt["parts"]))
    if not isinstance(raw_parts, list):
        raise ValueError("receipt parts must be a list")
    parts = validate_parts(
        tuple(DeliveryPart.model_validate(item) for item in raw_parts)
    )
    fallback_url = receipt.get("fallback_url")
    if fallback_url is not None and not isinstance(fallback_url, str):
        raise ValueError("invalid fallback url")
    return epoch, status, parts, fallback_url


def _validate_stored_receipt(
    command: DeliveryCommand,
    status: CommandStatus,
    parts: tuple[DeliveryPart, ...],
    fallback_url: str | None,
    error_code: str,
) -> Any:
    expected_attachments, expected_text = _expected_receipt_evidence(command)
    response = DeliveryResponse(
        accepted=status in _SUCCESSFUL_RECEIPT_STATUSES,
        delivered=status in _SUCCESSFUL_RECEIPT_STATUSES,
        deduplicated=False,
        outcome=cast(Any, status.value),
        error_code=error_code or None,
        fallback_url=fallback_url or None,
        parts=list(parts),
    )
    judged = judge_response(
        response,
        expected_attachments=expected_attachments,
        expected_text=expected_text,
        require_complete=True,
    )
    if judged.outcome not in _JUDGEMENTS_BY_RECEIPT_STATUS[status]:
        raise ValueError("receipt evidence does not match its status")
    return judged


def _expected_receipt_evidence(command: DeliveryCommand) -> tuple[int, bool]:
    if command.kind is DeliveryKind.ARTIFACT and not command.attachments:
        return 1, False
    if command.attachments:
        has_text = bool(command.text.strip()) or command.kind is DeliveryKind.TERMINAL
        return len(command.attachments), has_text
    return 0, bool(command.text.strip())


def _part_status(status: CommandStatus) -> DeliveryPartStatus | None:
    mapping: dict[CommandStatus, DeliveryPartStatus] = {
        CommandStatus.DELIVERED: "DELIVERED",
        CommandStatus.DEGRADED: "DEGRADED",
        CommandStatus.FAILED: "FAILED",
        CommandStatus.UNKNOWN: "UNKNOWN",
        CommandStatus.RETRY: "CANCELLED",
        CommandStatus.FENCED: "CANCELLED",
        CommandStatus.EXPIRED: "CANCELLED",
    }
    return mapping.get(status)


_STORED_RECEIPT_STATUSES = frozenset(
    {
        CommandStatus.DELIVERED,
        CommandStatus.DEGRADED,
        CommandStatus.UNKNOWN,
        CommandStatus.FAILED,
    }
)
_SUCCESSFUL_RECEIPT_STATUSES = frozenset(
    {CommandStatus.DELIVERED, CommandStatus.DEGRADED}
)
_JUDGEMENTS_BY_RECEIPT_STATUS: dict[CommandStatus, frozenset[str]] = {
    CommandStatus.DELIVERED: frozenset({"DELIVERED"}),
    CommandStatus.DEGRADED: frozenset({"DEGRADED"}),
    CommandStatus.UNKNOWN: frozenset({"UNKNOWN"}),
    CommandStatus.FAILED: frozenset({"FAILED", "CANCELLED"}),
}


_NO_RECEIPT_STATUSES = frozenset(
    {
        CommandStatus.ACCEPTED,
        CommandStatus.RETRY,
        CommandStatus.FENCED,
        CommandStatus.EXPIRED,
        CommandStatus.DUPLICATE,
    }
)


_MESSAGE_STOP_STATUSES = frozenset(
    {
        CommandStatus.FAILED,
        CommandStatus.UNKNOWN,
        CommandStatus.RETRY,
        CommandStatus.FENCED,
        CommandStatus.EXPIRED,
    }
)


def _evidence_part(
    kind: Literal["TEXT", "ATTACHMENT"], ordinal: int, result: CommandResult
) -> DeliveryPart | None:
    if kind == "ATTACHMENT" and result.parts:
        source = result.parts[0]
        status: DeliveryPartStatus | None = source.status
        reason_code = source.reason_code
    else:
        status = _part_status(result.status)
        reason_code = result.code or None
    if status is None:
        return None
    return DeliveryPart(
        kind=kind, ordinal=ordinal, status=status, reason_code=reason_code
    )


def _cancelled_attachments(command: DeliveryCommand, start: int) -> list[DeliveryPart]:
    return [
        DeliveryPart(
            kind="ATTACHMENT",
            ordinal=index,
            status="CANCELLED",
            reason_code="NOT_ATTEMPTED",
        )
        for index in range(start, len(command.attachments) + 1)
    ]


def _fields(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {_text(key): _text(value) for key, value in raw.items()}


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


__all__ = [
    "CommandExecutor",
    "CommandResult",
    "CommandStatus",
    "ConnectorChannelPort",
    "OutboundRunner",
    "route_of",
]
