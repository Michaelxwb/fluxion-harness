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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol, cast

from muad_contracts import (
    AttachmentRef,
    DeliveryMessage,
    DeliveryRouteInput,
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
from muad_im_gateway.channels.base import ATTACHMENT_TOO_LARGE, ArtifactDeliveryError
from muad_logging import get_logger
from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster

from .lease import BotLease, RedisLeaseManager
from .metrics import (
    record_outbound,
)
from .reply_store import ReplyStore

logger = get_logger(__name__)

RESULT_TTL_SEC = 600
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
RESULT_CODE_REPLY_EXPIRED = "REPLY_REF_EXPIRED"
RESULT_CODE_REPLY_FAILED = "REPLY_SEND_FAILED"
RESULT_CODE_LEASE_LOST = "LEASE_LOST"
RESULT_CODE_FENCED = "FENCED"
RESULT_CODE_CHANNEL_UNAVAILABLE = "CHANNEL_UNAVAILABLE"
RESULT_CODE_EXECUTION_FAILED = "COMMAND_EXECUTION_FAILED"
RESULT_CODE_EXPIRED = "COMMAND_EXPIRED"
RESULT_CODE_BAD_PAYLOAD = "COMMAND_PAYLOAD_INVALID"


class CommandStatus(StrEnum):
    ACCEPTED = "ACCEPTED"
    DELIVERED = "DELIVERED"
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
    #: 适配器产出的路由不透明串：网关写交付审计时用它（不自己拼渠道形状）。
    route_key: str = ""

    @property
    def terminal(self) -> bool:
        return self.status in (
            CommandStatus.DELIVERED,
            CommandStatus.DEGRADED,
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
    ) -> None:
        self._adapter = adapter
        self._leases = leases
        self._replies = replies
        self._owner_id = owner_id
        self._buffers: dict[str, list[str]] = {}
        #: 每条流最近一次状态行：正文帧也要带上它，否则「正在回复」行会随正文帧消失。
        self._statuses: dict[str, str] = {}
        self._frame_min_interval_sec = frame_min_interval_sec
        self._clock = clock
        self._last_frame_at: dict[tuple[str, str, str], float] = {}

    def _paced(self, command: DeliveryCommand, *, force: bool = False) -> bool:
        """本帧是否可以立刻发送；`False` = 离上一帧太近，合并进下一帧（内容不丢）。

        只约束「同一会话的流式刷新」：状态帧与正文帧共享一个最小时距，因为企微对同一会话
        的回复与主动推送合计限 30 条/分钟。终态/文本/文件不走这里。
        """
        if self._frame_min_interval_sec <= 0:
            return True
        key = (
            command.tenant_id,
            command.bot_id,
            command.message_id or command.stream_id or "",
        )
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

    async def execute(self, command: DeliveryCommand) -> CommandResult:
        # 逻辑投递键的持久仲裁：同一 (tenant, delivery_key) 的已送达/降级结果直接重放，
        # 不管 command_id 是新的还是旧的；旧投递 epoch 的命令不得重新获得发送资格。
        if command.delivery_key:
            receipt = await self._replies.delivery_receipt(
                tenant_id=command.tenant_id,
                delivery_key=command.delivery_key,
                target_key=command.target_key,
            )
            if receipt is not None:
                stored_epoch = int(receipt.get("delivery_epoch") or 0)
                if command.delivery_epoch is None or stored_epoch >= command.delivery_epoch:
                    return self._result(
                        command,
                        CommandStatus(receipt.get("status") or CommandStatus.FAILED.value),
                        code=str(receipt.get("code") or ""),
                        detail=str(receipt.get("detail") or "delivery receipt replay"),
                        epoch=0,
                    )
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
            # 连接还没建好（快照已拿到 lease，SDK 仍在握手）：不能写 FAILED 让调用方以为
            # 永久失败；命令留在 Stream 里由下一轮重试。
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
        reply_ref, reply_problem = await self._usable_reply(command, lease)
        route = route_of(command)
        try:
            if command.attachments:
                return await self._message(
                    command, route, reply_ref, reply_problem, lease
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
        except ArtifactDeliveryError as exc:
            return self._result(
                command, CommandStatus.FAILED, code=exc.code, epoch=lease.epoch
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 渠道任意异常都要变成诚实失败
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
        return self._result(
            command,
            CommandStatus.FAILED,
            code=RESULT_CODE_EXECUTION_FAILED,
            detail=f"unsupported kind {command.kind}",
            epoch=lease.epoch,
        )

    async def _usable_reply(
        self, command: DeliveryCommand, lease: BotLease
    ) -> tuple[str | None, str]:
        """判断回复目标是否可用；不可用时返回原因（调用方据此 DEGRADED）。

        Gateway 的请求面**不认识 reply_ref**（那是 Connector 的 reply store），它只带
        入站消息身份与 route。所以这里按 owner 自己的存储解析：
        ① 命令显式带 reply_ref（Worker/直投路径）→ 校验 epoch/存在性；
        ② 带 `message_id` → 该条消息自己的回调（精确，不会被同会话后来的消息顶掉）；
        ③ 只有 route → 本路由最新回调（后台任务等没有入站消息的投递）。
        """
        if not command.reply_ref and command.message_id:
            target = await self._replies.resolve_message(
                tenant_id=command.tenant_id,
                bot_id=command.bot_id,
                message_id=command.message_id,
            )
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
        if command.message_id and await self._replies.is_finished(
            tenant_id=command.tenant_id,
            bot_id=command.bot_id,
            message_id=command.message_id,
        ):
            return self._result(
                command, CommandStatus.ACCEPTED, detail="stream already finished", epoch=lease.epoch
            )
        key = self._buffer_key(command)
        body = "".join(self._buffers.get(key, ()))
        # 状态被节拍合并时也要更新缓存：下一帧正文会带上最新的状态行。
        self._statuses[key] = command.text
        if not self._paced(command, force=bool(command.payload.get("priority"))):
            return self._result(
                command, CommandStatus.DELIVERED, detail="status coalesced", epoch=lease.epoch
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
        if command.message_id and await self._replies.is_finished(
            tenant_id=command.tenant_id,
            bot_id=command.bot_id,
            message_id=command.message_id,
        ):
            return self._result(
                command, CommandStatus.ACCEPTED, detail="stream already finished", epoch=lease.epoch
            )
        key = self._buffer_key(command)
        # 正文累积：渠道流式帧的内容是**累积值**（客户端每帧整体重绘），与旧 ReplySession
        # 同口径；只发最后一段会把前文从客户端抹掉。
        self._buffers.setdefault(key, []).append(command.text)
        if reply_ref is not None:
            if not self._paced(command, force=bool(command.payload.get("priority"))):
                return self._result(
                    command, CommandStatus.DELIVERED, detail="delta coalesced", epoch=lease.epoch
                )
            body = "".join(self._buffers[key])
            status = self._statuses.get(key, "")
            try:
                await self._adapter.send_reply_stream(
                    route,
                    reply_ref,
                    command.stream_id or key,
                    f"{status}\n\n{body}" if status else body,
                    finish=False,
                )
                return self._result(command, CommandStatus.DELIVERED, epoch=lease.epoch)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "connector_reply_stream_failed command_id=%s error=%s",
                    command.command_id,
                    type(exc).__name__,
                )
                reply_problem = RESULT_CODE_REPLY_FAILED
        return self._result(
            command,
            CommandStatus.DEGRADED if reply_problem else CommandStatus.ACCEPTED,
            code=reply_problem,
            detail="buffered for active send",
            epoch=lease.epoch,
        )

    async def _terminal(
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
            # 活跃会话已经收过尾：普通终态不得再开一帧覆盖气泡；但**提问/错误回执**不能
            # 因此被静默判成功——原流关闭时改用主动发送，并如实标 DEGRADED。
            if (command.payload.get("question") or command.payload.get("receipt")) and command.text:
                await self._adapter.send_active(
                    route, DeliveryMessage(text=command.text)
                )
                return self._result(
                    command,
                    CommandStatus.DEGRADED,
                    code=RESULT_CODE_REPLY_EXPIRED,
                    detail="question active send (stream already finished)",
                    epoch=lease.epoch,
                )
            return self._result(
                command, CommandStatus.DELIVERED, detail="stream already finished", epoch=lease.epoch
            )
        key = self._buffer_key(command)
        self._statuses.pop(key, None)
        buffered = "".join(self._buffers.pop(key, []))
        # 持久投递链的终态是**完整替换**（不能把 final_text 追加到已流出的增量后面，
        # 否则正文会重复）；空正文时用已流出的增量收尾。Gateway 自己的收尾命令仍沿用
        # “缓冲 + 命令正文”的既有口径（等待输入等非终态场景）。
        if command.payload.get("question"):
            # 问题要在同一条流里替换临时状态，但问题之前已经流出的正文不能丢。
            text = (
                f"{buffered}\n\n{command.text}"
                if buffered and command.text and command.text not in buffered
                else (command.text or buffered)
            )
        elif command.delivery_key:
            text = (
                buffered
                if buffered and command.text and command.text in buffered
                else (command.text or buffered)
            )
        else:
            text = buffered + command.text
        stream_id = command.stream_id or (
            message_stream_id(command.bot_id, command.message_id)
            if command.message_id
            else key
        )
        if reply_ref is not None:
            try:
                await self._adapter.send_reply_stream(
                    route,
                    reply_ref,
                    stream_id,
                    text,
                    finish=True,
                )
                await self._replies.remember_stream(
                    tenant_id=command.tenant_id,
                    run_id=str(command.run_id or key),
                    stream_id=stream_id,
                    last_text=text,
                    epoch=lease.epoch,
                )
                if command.message_id:
                    await self._replies.mark_finished(
                        tenant_id=command.tenant_id,
                        bot_id=command.bot_id,
                        message_id=command.message_id,
                    )
                return self._result(command, CommandStatus.DELIVERED, epoch=lease.epoch)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "connector_reply_terminal_failed command_id=%s error=%s",
                    command.command_id,
                    type(exc).__name__,
                )
                reply_problem = RESULT_CODE_REPLY_FAILED
        if text:
            if reply_problem == RESULT_CODE_REPLY_EXPIRED and command.message_id:
                # 原目标已过期：先关掉已知消息的流，再主动发送，迟到 delta 不能重开气泡。
                await self._replies.mark_finished(
                    tenant_id=command.tenant_id,
                    bot_id=command.bot_id,
                    message_id=command.message_id,
                )
            await self._adapter.send_active(route, DeliveryMessage(text=text))
        if command.message_id:
            await self._replies.mark_finished(
                tenant_id=command.tenant_id,
                bot_id=command.bot_id,
                message_id=command.message_id,
            )
        status = CommandStatus.DEGRADED if reply_problem else CommandStatus.DELIVERED
        return self._result(
            command,
            status,
            code=reply_problem,
            detail="active send (terminal)",
            epoch=lease.epoch,
        )

    async def _message(
        self,
        command: DeliveryCommand,
        route: DeliveryRouteInput,
        reply_ref: str | None,
        reply_problem: str,
        lease: BotLease,
    ) -> CommandResult:
        """一条消息多个附件：正文按既有语义发送，附件逐条发送/降级。

        消息级状态由 Runtime `message_delivery` 判定；这里只如实回报：任一附件可降级 ⇒
        DEGRADED（带首个取件链接），任一附件失败 ⇒ FAILED（不谎报成功）。
        """
        text_result: CommandResult | None = None
        if command.kind is DeliveryKind.TERMINAL:
            text_result = await self._terminal(
                command, route, reply_ref, reply_problem, lease
            )
        elif command.text.strip():
            text_result = await self._text(
                command, route, reply_ref, reply_problem, lease
            )
        if text_result is not None and text_result.status is CommandStatus.FAILED:
            return text_result
        degraded = (
            text_result is not None and text_result.status is CommandStatus.DEGRADED
        )
        fallback_url = text_result.fallback_url if text_result is not None else None
        code = text_result.code if text_result is not None else ""
        for attachment in command.attachments:
            scoped = command.model_copy(
                update={
                    "kind": DeliveryKind.ARTIFACT,
                    "artifact": attachment,
                    "attachments": (),
                }
            )
            result = await self._artifact(
                scoped, route, reply_ref, reply_problem, lease
            )
            if result.status is CommandStatus.FAILED:
                return result
            if result.status is CommandStatus.DEGRADED:
                degraded = True
                fallback_url = fallback_url or result.fallback_url
                code = code or result.code
        return self._result(
            command,
            CommandStatus.DEGRADED if degraded else CommandStatus.DELIVERED,
            code=code,
            detail="message with attachments",
            epoch=lease.epoch,
            fallback_url=fallback_url,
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
            return self._result(
                command,
                CommandStatus.FAILED,
                code=RESULT_CODE_EXECUTION_FAILED,
                detail="artifact is missing",
                epoch=lease.epoch,
            )
        outcome, fallback_url = await self._adapter.deliver_artifact_with_target(
            route,
            artifact,
            tenant_id=command.tenant_id,
            run_id=str(command.run_id) if command.run_id else None,
            reply_ref=reply_ref,
            file_only=command.file_only,
        )
        if outcome == "DEGRADED":
            return self._result(
                command,
                CommandStatus.DEGRADED,
                code=(
                    "ARTIFACT_DEGRADED"
                    if reply_ref is not None
                    else RESULT_CODE_REPLY_EXPIRED
                ),
                detail="artifact degraded",
                epoch=lease.epoch,
                fallback_url=fallback_url,
            )
        status = (
            CommandStatus.DEGRADED
            if reply_problem and not command.file_only
            else CommandStatus.DELIVERED
        )
        return self._result(
            command,
            status,
            code=reply_problem if status is CommandStatus.DEGRADED else "",
            detail="artifact sent" if status is CommandStatus.DELIVERED else "active artifact send",
            epoch=lease.epoch,
            fallback_url=fallback_url,
        )

    def _buffer_key(self, command: DeliveryCommand) -> str:
        return str(command.run_id or command.stream_id or command.command_id)

    async def remember_delivery(
        self, command: DeliveryCommand, result: CommandResult
    ) -> None:
        """把终态/降级的真实发送结果按 (tenant, delivery_key, target_key) 持久化。

        同一逻辑投递键可以扇出到多个目标；目标身份不进键，第二个收件人会被当成回放
        而永远收不到内容。失败（FAILED/RETRY/FENCED/EXPIRED）不冻结：它们必须允许
        后续尝试重新获得发送资格。
        """
        if not command.delivery_key:
            return
        if result.status not in (CommandStatus.DELIVERED, CommandStatus.DEGRADED):
            return
        await self._replies.remember_delivery(
            tenant_id=command.tenant_id,
            delivery_key=command.delivery_key,
            target_key=command.target_key,
            delivery_epoch=command.delivery_epoch or 0,
            status=result.status.value,
            code=result.code,
            detail=result.detail,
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
    ) -> CommandResult:
        return CommandResult(
            command_id=str(command.command_id),
            status=status,
            code=code,
            detail=detail,
            epoch=epoch,
            fallback_url=fallback_url,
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
        max_attempts: int = 3,
    ) -> None:
        if batch < 1 or max_age_sec < 1 or max_attempts < 1:
            raise ValueError("outbound limits must be positive")
        self._redis = redis
        self._executor = executor
        self._leases = leases
        self._batch = batch
        self._max_age = max_age_sec
        self._max_attempts = max_attempts
        self._bots: tuple[tuple[str, str], ...] = ()
        self._cursors: dict[tuple[str, str], str] = {}
        self._attempts: dict[str, int] = {}
        self._stopped = asyncio.Event()

    def set_bots(self, bots: tuple[tuple[str, str], ...]) -> None:
        self._bots = tuple(sorted(set(bots)))
        self._cursors = {
            key: cursor for key, cursor in self._cursors.items() if key in self._bots
        }
        self._attempts = {
            key: value for key, value in self._attempts.items()
            if any(key.startswith(f"{tenant}:{bot}:") for tenant, bot in self._bots)
        }

    async def run_forever(self) -> None:
        while not self._stopped.is_set():
            if not self._bots:
                await self._sleep(1.0)
                continue
            await self._ensure_cursors()
            streams = {
                outbound_stream_key_for(tenant, bot): self._cursors[(tenant, bot)]
                for tenant, bot in self._bots
            }
            try:
                response = await cast(
                    Awaitable[Any],
                    self._redis.xread(
                        cast(Any, streams), count=self._batch, block=1000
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
            if await self._drain(response):
                continue
            # RETRY（连接未就绪）或可重试失败：退避 1s，避免在握手窗口里空转。
            await self._sleep(1.0)

    def stop(self) -> None:
        self._stopped.set()

    async def _ensure_cursors(self) -> None:
        for tenant, bot in self._bots:
            key = (tenant, bot)
            if key in self._cursors:
                continue
            stored = await self._redis.get(outbound_cursor_key(tenant, bot))
            self._cursors[key] = _text(stored) or "0-0"

    async def _drain(self, response: list[Any]) -> bool:
        """处理一批消息；返回 False 表示遇到需要重试的失败（调用方稍后从同一 cursor 重读）。"""
        for stream_key, entries in response:
            key = self._bot_of_stream(_text(stream_key))
            if key is None:
                continue
            for entry_id, fields in entries:
                outcome = await self._handle_entry(key, _text(entry_id), _fields(fields))
                if outcome == "retry":
                    return False
                await self._advance(key, _text(entry_id))
        return True

    async def _handle_entry(
        self, bot_key: tuple[str, str], entry_id: str, fields: dict[str, str]
    ) -> str:
        tenant_id, bot_id = bot_key
        raw = fields.get("event", "")
        try:
            command = DeliveryCommand.model_validate_json(raw)
        except Exception as exc:  # noqa: BLE001 - 坏载荷必须进 dead-letter
            logger.error(
                "connector_outbound_bad_payload tenant=%s bot=%s entry=%s error=%s",
                tenant_id,
                bot_id,
                entry_id,
                type(exc).__name__,
            )
            await self._dead_letter(fields, f"{RESULT_CODE_BAD_PAYLOAD}: {type(exc).__name__}", 1)
            record_outbound("FAILED", "bad_payload")
            return "advance"
        result_key = command_result_key(command.command_id)
        if await self._redis.exists(result_key):
            record_outbound("DUPLICATE", "result_exists")
            return "advance"
        age = time.time() - command.created_at.timestamp()
        if age > self._max_age:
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
        result = await self._executor.execute(command)
        await self._executor.remember_delivery(command, result)
        if result.status is CommandStatus.RETRY:
            record_outbound("RETRY", result.code)
            return "retry"
        if result.status is CommandStatus.FENCED and result.code == RESULT_CODE_LEASE_LOST:
            # 已经失权：命令留给新 owner；不写结果、不推进 cursor，避免把新 owner 的
            # 进度覆盖掉（cursor 是 bot 级共享键）。
            record_outbound("FENCED", result.code)
            return "retry"
        attempt_key = f"{tenant_id}:{bot_id}:{command.command_id}"
        attempts = self._attempts.get(attempt_key, 0) + 1
        self._attempts[attempt_key] = attempts
        if result.status is CommandStatus.FENCED:
            await self._write_result(result)
            self._attempts.pop(attempt_key, None)
            record_outbound(result.status.value, result.code)
            return "advance"
        if (
            result.status is CommandStatus.FAILED
            and result.code != ATTACHMENT_TOO_LARGE
            and attempts < self._max_attempts
        ):
            logger.warning(
                "connector_outbound_retry command_id=%s attempt=%s code=%s",
                command.command_id,
                attempts,
                result.code,
            )
            return "retry"
        self._attempts.pop(attempt_key, None)
        await self._write_result(result)
        if result.status is CommandStatus.FAILED:
            await self._dead_letter(fields, result.code or "failed", attempts)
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

    async def _dead_letter(self, fields: dict[str, str], error: str, attempts: int) -> None:
        await self._redis.xadd(
            outbound_dead_stream_key(),
            cast(Any, {**fields, "error": error, "attempts": str(attempts)}),
            maxlen=10_000,
            approximate=True,
        )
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

    def _bot_of_stream(self, stream_key: str) -> tuple[str, str] | None:
        for tenant, bot in self._bots:
            if stream_key == outbound_stream_key_for(tenant, bot):
                return tenant, bot
        return None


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
