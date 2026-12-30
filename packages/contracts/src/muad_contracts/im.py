"""统一 IM 入站/出站契约（TASK-006；design §3.4.2）。

只描述**渠道中立**的事实：渠道私有取件/回复协议留在 Connector adapter，核心域看不到。
所有模型 `extra="forbid"`；route/shard key 由显式字段稳定派生，禁止随机或进程内状态。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator

from .canonical import ensure_strict_json
from .channel import AttachmentFailure, AttachmentRef
from .tasks import ContractModel

__all__ = [
    "ChannelCapabilities",
    "ConnectorLease",
    "DeliveryCommand",
    "DeliveryKind",
    "InboundEvent",
    "StopCommand",
    "is_stop_command",
    "STOP_RETENTION_SEC",
    "INBOUND_GROUP",
    "command_result_key",
    "delivery_receipt_key",
    "inbound_batch_key",
    "inbound_batch_member_key",
    "inbound_batch_pending_key",
    "inbound_dedupe_key",
    "inbound_stream_key",
    "inbound_stream_key_for_shard",
    "lease_epoch_key",
    "lease_key",
    "outbound_cursor_key",
    "outbound_stream_key",
    "outbound_dead_seen_key",
    "outbound_dead_stream_key",
    "outbound_stream_key_for",
    "route_key",
    "shard_for",
]


class DeliveryKind(StrEnum):
    """出站命令的公开语义（adapter 决定具体协议投递方式）。"""

    TEXT = "TEXT"
    DELTA = "DELTA"
    BIND_REPLY_WINDOW = "BIND_REPLY_WINDOW"
    TERMINAL = "TERMINAL"
    ARTIFACT = "ARTIFACT"


def message_stream_id(bot_id: str, message_id: str) -> str:
    """一条入站消息的**确定性** stream id（渠道中立的稳定身份）。

    回复会话与终态收尾必须落在同一条流上：Gateway 的实时增量与 Runtime 投递泵的终态
    都由它派生，Connector 重启/换副本后仍能写回原消息的气泡。`bot_id` 租户间全局唯一
    （`uq_bot_account_bot_id`），(bot_id, message_id) 足以稳定派生。
    """
    digest = hashlib.sha256(f"{bot_id}:{message_id}".encode()).hexdigest()
    return digest[:32]


INBOUND_GROUP = "im-ingress"
STOP_RETENTION_SEC = 86_400


def is_stop_command(text: str) -> bool:
    return text.strip() == "/stop"


class StopCommand(ContractModel):
    """Only the original channel message identifies a stop across retries and rebinding."""

    channel: str = Field(min_length=1)
    bot_id: str = Field(min_length=1)
    message_id: str = Field(min_length=1)
    received_at: AwareDatetime | None
    verify_only: bool

    def key(self, tenant_id: str) -> str:
        identity = json.dumps([tenant_id, self.channel, self.bot_id, self.message_id], separators=(",", ":"))
        return "stop:" + hashlib.sha256(identity.encode()).hexdigest()


class InboundEvent(ContractModel):
    """Connector → 统一核心的入站事实（已规范化，不含渠道取件凭据）。"""

    event_id: UUID
    channel: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    bot_id: str = Field(min_length=1)
    external_message_id: str = Field(min_length=1)
    external_conversation_id: str | None = None
    external_user_id: str = Field(min_length=1)
    text: str = ""
    #: 已由 Connector 落共享存储的附件（渠道私有取件凭据不出 Connector）；空表示无附件。
    attachments: tuple[AttachmentRef, ...] = ()
    #: 未取件附件的不透明计数键：Gateway 可据此知道"来过几个媒体项"，键本身不含 URL/密钥。
    attachment_keys: tuple[str, ...] = ()
    #: 取件失败（键 + 渠道中立原因码）：Gateway 用它与"本地取件失败"同一个出口反馈/审计。
    attachment_failures: tuple[AttachmentFailure, ...] = ()
    unsupported_media: str | None = None
    reply_ref: str | None = None
    received_at: datetime
    trace_id: str = ""
    #: 批次合并事件：附件必须全部成功才允许创建 Run；默认 false 保持单帧/旧生产者语义。
    require_complete_attachments: bool = False


class DeliveryCommand(ContractModel):
    """统一核心 → Connector 的出站命令（幂等 identity + fencing epoch）。"""

    command_id: UUID
    channel: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    bot_id: str = Field(min_length=1)
    run_id: UUID | None = None
    #: 发起该 Run 的**入站消息身份**（契约层的渠道中立字段）：Connector 据此找回
    #: 本条消息自己的 reply target（`muad:im:reply:message:*`），而不是退化成"本路由最新回调"。
    #: 后台任务/主动投递没有入站消息，为空时由 Connector 按 route 解析。
    message_id: str | None = None
    external_conversation_id: str | None = None
    external_user_id: str = Field(min_length=1)
    kind: DeliveryKind
    text: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    #: 产物命令必填：与文本同样从受信解析结果构造，不含渠道取件凭据。
    artifact: AttachmentRef | None = None
    #: 一条消息多个附件：Connector 逐条发送/降级，消息级状态由 Runtime `message_delivery`
    #: 按“全部成功/部分降级/失败”归类；这里只表达渠道中立的附件引用。
    attachments: tuple[AttachmentRef, ...] = ()
    file_only: bool = False
    #: 会话内回复目标；epoch/过期不匹配时 Connector 必须降级主动发送并回报 DEGRADED。
    reply_ref: str | None = None
    stream_id: str | None = None
    #: 逻辑投递键与投递租约身份（终态命令必填）：Connector 按
    #: (tenant, delivery_key, target_key) 做持久去重与 fencing；`epoch` 仍是 bot 连接
    #: 租约，两者不得混用。
    delivery_key: str | None = None
    #: 渠道中立的稳定目标身份：同一逻辑投递键可扇出到多个目标，Connector 的持久去重
    #: 必须按 (tenant, delivery_key, target_key) 区分，否则第二个收件目标会被当成回放。
    target_key: str | None = Field(default=None, max_length=160)
    delivery_attempt_id: UUID | None = None
    delivery_epoch: int | None = None
    epoch: int = Field(default=0, ge=0)
    created_at: datetime

    @field_validator("artifact")
    @classmethod
    def _artifact_required_for_artifact_kind(
        cls, value: AttachmentRef | None, info: Any
    ) -> AttachmentRef | None:
        if info.data.get("kind") == DeliveryKind.ARTIFACT and value is None:
            raise ValueError("artifact is required when kind=ARTIFACT")
        return value

    @field_validator("payload", mode="before")
    @classmethod
    def _strict_payload(cls, value: dict[str, Any]) -> dict[str, Any]:
        return ensure_strict_json(value)


class ChannelCapabilities(ContractModel):
    """一个通道/租户组合的能力清单；路由与 UI 只依赖这里，不猜渠道名。"""

    channel: str = Field(min_length=1)
    text: bool = True
    streaming: bool = False
    media: bool = False
    max_text_bytes: int = Field(gt=0)
    features: tuple[str, ...] = ()


class ConnectorLease(ContractModel):
    """Connector 对 bot 传输所有权的 fencing 事实。"""

    channel: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    bot_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    epoch: int = Field(ge=1)
    expires_at: datetime


def _canonical(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def route_key(
    *,
    channel: str,
    tenant_id: str,
    bot_id: str,
    external_conversation_id: str | None,
    external_user_id: str,
) -> str:
    """稳定路由键：同输入跨进程/重启一致，不含随机数或时间。"""
    return _canonical(
        {
            "bot_id": bot_id,
            "channel": channel,
            "external_conversation_id": external_conversation_id or "",
            "external_user_id": external_user_id,
            "tenant_id": tenant_id,
        }
    )


def shard_for(key: str, shards: int) -> int:
    """稳定分片：sha256(key) 对 shards 取模；shards 必须为正整数。"""
    if shards < 1:
        raise ValueError("shards must be positive")
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % shards


def inbound_stream_key_for_shard(shard: int, *, stop: bool = False) -> str:
    """入站 Stream key：`{inbound}` 是字面 hash tag，32 个 shard 同 slot。

    生产者与消费者都必须调用这一处，禁止在任何一侧手写前缀。
    """
    if shard < 0:
        raise ValueError("shard must be non-negative")
    lane = "stop:" if stop else ""
    return f"muad:im.inbound:{{inbound}}:{lane}{shard}"


def inbound_stream_key(event: InboundEvent, *, shards: int = 32) -> str:
    key = route_key(
        channel=event.channel,
        tenant_id=event.tenant_id,
        bot_id=event.bot_id,
        external_conversation_id=event.external_conversation_id,
        external_user_id=event.external_user_id,
    )
    return inbound_stream_key_for_shard(shard_for(key, shards), stop=is_stop_command(event.text))


def outbound_stream_key_for(tenant_id: str, bot_id: str) -> str:
    """按 **bot** 分流出站命令：`{tenant_id}` 是字面 hash tag，同租户 bot 同 slot。"""
    if not tenant_id or not bot_id:
        raise ValueError("tenant_id and bot_id are required")
    return f"muad:im.outbound:{{{tenant_id}}}:{bot_id}"


def outbound_stream_key(command: DeliveryCommand) -> str:
    """按 **bot** 分流出站命令。

    不能用全局 shard：bot lease 是逐 bot 的，两个 Connector 可能各自持有同一 shard 里的不同
    bot；只有"每个 bot 一条 stream + 只读自己拥有的 bot"才能保证命令不会被非 owner 抢走。
    """
    return outbound_stream_key_for(command.tenant_id, command.bot_id)


def outbound_dead_stream_key() -> str:
    """出站死信流（单 key，不参与 hash tag 契约）。"""
    return "muad:im.outbound:dead"


def outbound_dead_seen_key(identity: str) -> str:
    """死信去重标记键：以死信 Stream 全名作 hash tag，与 Stream 落在同一 Redis Cluster slot。"""
    if not identity:
        raise ValueError("dead-letter identity is required")
    return f"muad:im.outbound:{{muad:im.outbound:dead}}:seen:{identity}"


def command_result_key(command_id: UUID | str) -> str:
    return f"muad:im:outbound:result:{command_id}"


def delivery_receipt_key(tenant_id: str, delivery_key: str, target_key: str | None = None) -> str:
    """Connector 仲裁和 Gateway 核实必须指向同一租户、同一目标的回执。"""
    identity = f"{tenant_id}:{delivery_key}"
    if target_key is not None:
        identity = f"{identity}:{target_key}"
    return f"muad:im:delivery:{{{identity}}}"


def outbound_cursor_key(tenant_id: str, bot_id: str) -> str:
    return f"muad:connector:outbound-cursor:{tenant_id}:{bot_id}"


def inbound_dedupe_key(tenant_id: str, bot_id: str, message_id: str) -> str:
    return f"muad:connector:inbound:{tenant_id}:{bot_id}:{message_id}"


def inbound_batch_key(tenant_id: str, bot_id: str, batch_id: str) -> str:
    """Connector 批次 journal：同 bot 的批次与成员映射落在同一 hash tag。"""
    return f"muad:connector:inbound-batch:{{{tenant_id}:{bot_id}}}:{batch_id}"


def inbound_batch_member_key(tenant_id: str, bot_id: str, message_id: str) -> str:
    return f"muad:connector:inbound-batch-member:{{{tenant_id}:{bot_id}}}:{message_id}"


def inbound_batch_pending_key(tenant_id: str, bot_id: str) -> str:
    return f"muad:connector:bot:{{{tenant_id}:{bot_id}}}:inbound-pending"


def lease_key(tenant_id: str, bot_id: str) -> str:
    """bot 租约 key：与 epoch 共用字面 hash tag `{tenant_id:bot_id}`，保证 Lua 同 slot。"""
    if not tenant_id or not bot_id:
        raise ValueError("tenant_id and bot_id are required")
    return f"muad:connector:bot:{{{tenant_id}:{bot_id}}}:lease"


def reply_handoff_index_key(tenant_id: str, bot_id: str) -> str:
    return f"muad:connector:bot:{{{tenant_id}:{bot_id}}}:reply-handoffs"


def lease_epoch_key(tenant_id: str, bot_id: str) -> str:
    """lease epoch 计数器（不随 lease 过期删除）：保证 fencing token 单调。"""
    if not tenant_id or not bot_id:
        raise ValueError("tenant_id and bot_id are required")
    return f"muad:connector:bot:{{{tenant_id}:{bot_id}}}:epoch"
