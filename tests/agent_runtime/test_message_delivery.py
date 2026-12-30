"""TASK-003：`runtime.message_delivery` + 通用租约 + 消息级投递泵。

真实边界（不 mock 存储或租约）：

- 隔离 PostgreSQL（`async_tool_datastore`）：真实表、唯一约束、行锁、PG 服务端时钟；
- 真实 `MessageDeliveryService` / `TenantMessageDelivery` 与 `DeliveryLeaseProtocol`；
- 真实 `MessageDeliveryPump`（只把 Gateway 发送器换成脚本化 sender）；
- 真实 Run 终态写入路径：`write_run_notification(..., push_messages=True)` 同事务写
  `message_delivery`，入箱行收窄为 `NOT_REQUIRED`（不再产生 channel push）。

覆盖：幂等入队、重复 reserve、崩溃接管/epoch fencing、超时 UNKNOWN、降级 DEGRADED、
NOT_SENT 退避、显式重发新 message_id、终态正文 + 多附件快照、UNKNOWN 不自动重发。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.channel_notifications import (
    DELIVERY_NOT_REQUIRED,
    KIND_RUN_COMPLETED,
    KIND_RUN_WAITING_INPUT,
    write_run_notification,
)
from muad_agent_runtime.application.delivery_lease import DeliveryPolicy
from muad_agent_runtime.application.message_delivery import (
    DELIVERY_ATTEMPTS_EXHAUSTED,
    MESSAGE_DEGRADED,
    MESSAGE_DELIVERED,
    MESSAGE_FAILED,
    MESSAGE_PENDING,
    MESSAGE_UNKNOWN,
    MessageDeliveryPayload,
    MessageDeliveryReceipt,
    MessageDeliveryService,
    TenantMessageDelivery,
    delivery_target_key,
    enqueue_message_delivery,
)
from muad_agent_runtime.application.message_delivery_pump import (
    DELIVERY_PAYLOAD_INVALID,
    DeliveryPumpPolicy,
    GatewayMessageDeliverySender,
    MessageDeliveryIntent,
    MessageDeliveryPump,
    MessageSendOutcome,
)
from muad_agent_runtime.application.message_delivery_wake import message_delivery_wake_hub
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.gateway_delivery_client import GatewayDeliveryClient
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    ChannelNotification,
    Conversation,
    MessageDelivery,
    MessageDeliveryAttempt,
    RunRecord,
)
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    AttachmentRef,
    ChannelContext,
    DeliveryRequest,
    DeliveryResponse,
    DeliveryRouteInput,
    RunStatus,
)
from muad_contracts.platform_settings import PlatformSettingsSnapshot
from muad_message_delivery import run_terminal_key, run_waiting_delivery_key
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration

ENTRY_ID = uuid.uuid4()
BOT_ID = "bot-message-delivery"
EXTERNAL_USER_ID = "external-message-delivery"
FINAL_TEXT = "终态正文：文件已生成"
BACKOFF_BASE_SEC = 5
_SEQ = count(1)


@dataclass(frozen=True, slots=True)
class MessageTenant:
    tenant_id: str
    agent_id: uuid.UUID
    user_id: uuid.UUID


class MessageSettings:
    def __init__(self, *, backoff_base_sec: int = BACKOFF_BASE_SEC) -> None:
        self._backoff_base_sec = backoff_base_sec

    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        return PlatformSettingsSnapshot(
            revision=0,
            settings={
                "task": {"delivery_backoff_base_sec": self._backoff_base_sec},
                "webchat": {"notification_retention_days": 30},
            },
        )


@pytest.fixture
async def delivery_runtime(
    async_tool_datastore: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    monkeypatch.setenv("DATABASE_URL", async_tool_datastore["database_url"])
    monkeypatch.setenv("REDIS_URL", async_tool_datastore["redis_url"])
    monkeypatch.setenv("ARTIFACT_ROOT", str(tmp_path))
    monkeypatch.setenv("CONSOLE_PLATFORM_URL", "http://127.0.0.1:9")
    await runtime_db.dispose_engine()
    try:
        yield runtime_db.get_session_factory()
    finally:
        await runtime_db.dispose_engine()


@pytest.fixture
def tenant() -> MessageTenant:
    return MessageTenant(
        tenant_id=f"message-{uuid.uuid4().hex[:12]}",
        agent_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
    )


def _route() -> DeliveryRouteInput:
    return DeliveryRouteInput(
        channel="WECOM",
        bot_id=BOT_ID,
        external_user_id=EXTERNAL_USER_ID,
        external_conversation_id="thread-1",
    )


def _attachment(filename: str = "result.txt") -> AttachmentRef:
    return AttachmentRef(
        storage_key=f"artifacts/{uuid.uuid4().hex}.txt",
        kind="DOCUMENT",
        media_type="text/plain",
        size=12,
        filename=filename,
        checksum="sha256:" + uuid.uuid4().hex,
        artifact_id=uuid.uuid4(),
    )


def _policy() -> DeliveryPolicy:
    return DeliveryPolicy(backoff_base_sec=BACKOFF_BASE_SEC, replay_retention_days=30)


def _pump_policy(*, max_attempts: int = 1, timeout_sec: float = 1.0) -> DeliveryPumpPolicy:
    return DeliveryPumpPolicy(
        concurrency=1,
        timeout_sec=timeout_sec,
        lease_sec=5,
        poll_sec=0.01,
        batch_size=8,
        retry_base_sec=0.01,
        retry_cap_sec=0.02,
        max_attempts=max_attempts,
    )


class ScriptedSender:
    """记录发出去的意图，按脚本返回结局（可模拟超时/降级）。"""

    def __init__(self, outcomes: list[MessageSendOutcome] | None = None) -> None:
        self._outcomes = list(outcomes or [MessageSendOutcome(MESSAGE_DELIVERED)])
        self.intents: list[MessageDeliveryIntent] = []

    async def send(
        self,
        intent: MessageDeliveryIntent,
        *,
        attempt_id: uuid.UUID,
        lease_epoch: int,
    ) -> MessageSendOutcome:
        self.intents.append(intent)
        if not self._outcomes:
            return MessageSendOutcome(MESSAGE_DELIVERED)
        return self._outcomes.pop(0)


class SleepingSender:
    async def send(
        self,
        intent: MessageDeliveryIntent,
        *,
        attempt_id: uuid.UUID,
        lease_epoch: int,
    ) -> MessageSendOutcome:
        await asyncio.sleep(0.2)
        return MessageSendOutcome(MESSAGE_DELIVERED)


@dataclass(frozen=True, slots=True)
class _Enqueued:
    id: uuid.UUID
    message_key: str
    target_key: str
    owner_id: uuid.UUID


async def _enqueue(
    factory: async_sessionmaker[AsyncSession],
    tenant: MessageTenant,
    *,
    key: str | None = None,
    target_key: str | None = None,
    text: str = "正文",
    attachments: tuple[AttachmentRef, ...] = (),
) -> _Enqueued:
    message_key = key or f"run:{uuid.uuid4()}:terminal"
    owner_id = uuid.uuid4()
    async with factory() as session, session.begin():
        await enqueue_message_delivery(
            session,
            tenant_id=tenant.tenant_id,
            owner_type="RUN",
            owner_id=owner_id,
            message_key=message_key,
            kind="TERMINAL",
            target_key=target_key or delivery_target_key(_route()),
            route=_route(),
            payload=MessageDeliveryPayload(
                text=text, attachments=attachments, status="COMPLETED"
            ),
            agent_id=tenant.agent_id,
            platform_user_id=tenant.user_id,
        )
        row = await session.scalar(
            sa.select(MessageDelivery).where(
                MessageDelivery.tenant_id == tenant.tenant_id,
                MessageDelivery.message_key == message_key,
            )
        )
    assert row is not None
    return _Enqueued(
        id=row.id,
        message_key=row.message_key,
        target_key=row.target_key,
        owner_id=owner_id,
    )


async def _row(
    factory: async_sessionmaker[AsyncSession], delivery_id: uuid.UUID
) -> MessageDelivery:
    async with factory() as session:
        row = await session.get(MessageDelivery, delivery_id)
    assert row is not None
    return row


async def _attempts(
    factory: async_sessionmaker[AsyncSession], delivery_id: uuid.UUID
) -> list[MessageDeliveryAttempt]:
    async with factory() as session:
        rows = await session.scalars(
            sa.select(MessageDeliveryAttempt)
            .where(MessageDeliveryAttempt.delivery_id == delivery_id)
            .order_by(MessageDeliveryAttempt.attempt_no)
        )
        return list(rows)


@dataclass(frozen=True, slots=True)
class _RunRef:
    """`write_run_notification` 需要的最小 Run 事实（脱离 Session 后仍可读）。"""

    id: uuid.UUID
    tenant_id: str
    conversation_id: uuid.UUID
    user_id: uuid.UUID
    agent_id: uuid.UUID
    input_message_id: str | None
    channel_json: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _RunSeed:
    conversation_id: uuid.UUID
    run: _RunRef
    terminal_event_id: uuid.UUID
    interrupt_id: uuid.UUID


async def _seed_run(
    factory: async_sessionmaker[AsyncSession],
    tenant: MessageTenant,
    *,
    attachments: tuple[AttachmentRef, ...] = (),
) -> _RunSeed:
    now = datetime.now(UTC)
    conversation_id, run_id = uuid.uuid4(), uuid.uuid4()
    terminal_event_id = uuid.uuid4()
    channel_json = ChannelContext(
        type="WECOM",
        entry_id=ENTRY_ID,
        bot_id=BOT_ID,
        external_user_id=EXTERNAL_USER_ID,
        external_conversation_id="thread-1",
    ).model_dump(mode="json")
    async with factory() as session, session.begin():
        session.add(
            Conversation(
                id=conversation_id,
                tenant_id=tenant.tenant_id,
                user_id=tenant.user_id,
                agent_id=tenant.agent_id,
                status="ACTIVE",
                last_seq=2,
                channel_account_id=ENTRY_ID,
                last_message_at=now,
            )
        )
        await session.flush()
        session.add(
            RunRecord(
                id=run_id,
                tenant_id=tenant.tenant_id,
                conversation_id=conversation_id,
                user_id=tenant.user_id,
                agent_id=tenant.agent_id,
                status=RunStatus.COMPLETED,
                input_text="seed",
                input_message_id="msg-message-delivery",
                trace_id=f"message-delivery-{uuid.uuid4().hex}",
                start_time=now,
                deadline_at=now + timedelta(seconds=600),
                channel_json=channel_json,
            )
        )
        await session.flush()
        seq = next(_SEQ)
        session.add(
            CanonicalEvent(
                id=uuid.uuid4(),
                tenant_id=tenant.tenant_id,
                conversation_id=conversation_id,
                run_id=run_id,
                seq=seq,
                event_type="ASSISTANT_MESSAGE",
                payload_json={
                    "text": FINAL_TEXT,
                    "attachments": [
                        item.model_dump(mode="json") for item in attachments
                    ],
                },
            )
        )
        session.add(
            CanonicalEvent(
                id=terminal_event_id,
                tenant_id=tenant.tenant_id,
                conversation_id=conversation_id,
                run_id=run_id,
                seq=seq + 1,
                stream_type="run.completed",
                event_type="RUN_COMPLETED",
                payload_json={
                    "status": "COMPLETED",
                    "final_text": FINAL_TEXT,
                },
            )
        )
    return _RunSeed(
        conversation_id=conversation_id,
        run=_RunRef(
            id=run_id,
            tenant_id=tenant.tenant_id,
            conversation_id=conversation_id,
            user_id=tenant.user_id,
            agent_id=tenant.agent_id,
            input_message_id="msg-message-delivery",
            channel_json=channel_json,
        ),
        terminal_event_id=terminal_event_id,
        interrupt_id=uuid.uuid4(),
    )


# --------------------------------------------------------------------------------------
# 1. 幂等入队与稳定身份
# --------------------------------------------------------------------------------------


async def test_enqueue_is_idempotent_for_the_same_message_and_target(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    owner_id = uuid.uuid4()
    message_key = run_terminal_key(owner_id)
    target_key = delivery_target_key(_route())
    wake = message_delivery_wake_hub().register()

    async def enqueue(session: AsyncSession, text: str) -> MessageDeliveryReceipt:
        return await enqueue_message_delivery(
            session, tenant_id=tenant.tenant_id, owner_type="RUN", owner_id=owner_id,
            message_key=message_key, kind="TERMINAL", target_key=target_key, route=_route(),
            payload=MessageDeliveryPayload(text=text, status="COMPLETED"),
            agent_id=tenant.agent_id, platform_user_id=tenant.user_id,
        )

    async with delivery_runtime.begin() as session:
        with capture_sql(runtime_db.get_engine()) as sql:
            first = await enqueue(session, "正文")
        assert len(sql) == 1 and "INSERT INTO runtime.message_delivery" in sql[0]
        assert first.created and first.status == MESSAGE_PENDING and not wake.is_set()
        assert (first.message_key, first.target_key) == (message_key, target_key)
    assert wake.is_set()
    wake.clear()
    async with delivery_runtime.begin() as session:
        await session.execute(
            sa.update(MessageDelivery).where(MessageDelivery.id == first.id).values(status=MESSAGE_DELIVERED)
        )
        with capture_sql(runtime_db.get_engine()) as sql:
            second = await enqueue(session, "正文")
        assert len(sql) == 2 and "FROM runtime.message_delivery" in sql[1]
        assert second.id == first.id and not second.created and second.status == MESSAGE_DELIVERED
    assert not wake.is_set()
    async with delivery_runtime.begin() as session:
        with pytest.raises(AppError) as conflict:
            await enqueue(session, "另一份正文")
    assert conflict.value.code == ErrorCode.COMMON_CONFLICT
    async with delivery_runtime() as session:
        count = await session.scalar(
            sa.select(sa.func.count())
            .select_from(MessageDelivery)
            .where(
                MessageDelivery.tenant_id == tenant.tenant_id,
                MessageDelivery.message_key == message_key,
            )
        )
    assert count == 1


# --------------------------------------------------------------------------------------
# 2. reserve/renew/ack：降级、幂等回执、失约即停手
# --------------------------------------------------------------------------------------


async def test_degraded_is_success_and_replayed_without_resending(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    row = await _enqueue(delivery_runtime, tenant)
    service = MessageDeliveryService(runtime_db.get_session_factory, _policy())
    attempt_id = uuid.uuid4()
    lease = await service.reserve(
        tenant_id=tenant.tenant_id,
        message_key=row.message_key,
        target_key=row.target_key,
        attempt_id=attempt_id,
        lease_sec=5,
    )
    assert lease.state == "DELIVERING" and lease.lease_epoch == 1
    renewed = await service.renew(
        tenant_id=tenant.tenant_id,
        delivery_id=row.id,
        message_key=row.message_key,
        target_key=row.target_key,
        attempt_id=attempt_id,
        epoch=lease.lease_epoch,
        lease_sec=5,
    )
    assert renewed.lease_until is not None and renewed.lease_until >= lease.lease_until

    confirmation = await service.ack(
        tenant_id=tenant.tenant_id,
        delivery_id=row.id,
        message_key=row.message_key,
        target_key=row.target_key,
        attempt_id=attempt_id,
        epoch=lease.lease_epoch,
        outcome="DEGRADED",
        result={"fallback_url": "https://example.test/f/1", "code": "ARTIFACT_DEGRADED"},
    )
    assert confirmation.state == MESSAGE_DEGRADED
    stored = await _row(delivery_runtime, row.id)
    assert stored.status == MESSAGE_DEGRADED
    assert stored.fallback_url == "https://example.test/f/1"
    assert stored.delivered_at is not None
    attempts = await _attempts(delivery_runtime, row.id)
    assert [item.status for item in attempts] == [MESSAGE_DEGRADED]

    replay = await service.reserve(
        tenant_id=tenant.tenant_id,
        message_key=row.message_key,
        target_key=row.target_key,
        attempt_id=uuid.uuid4(),
        lease_sec=5,
    )
    assert replay.lease_until is None
    assert replay.receipt is not None and replay.receipt.outcome == "DEGRADED"

    repeated = await service.ack(
        tenant_id=tenant.tenant_id,
        delivery_id=row.id,
        message_key=row.message_key,
        target_key=row.target_key,
        attempt_id=attempt_id,
        epoch=1,
        outcome="DEGRADED",
        result={"fallback_url": "https://example.test/f/1"},
    )
    assert repeated.reused is True
    assert (await _row(delivery_runtime, row.id)).status == MESSAGE_DEGRADED


async def test_epoch_fencing_and_crash_takeover(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    row = await _enqueue(delivery_runtime, tenant)
    service = MessageDeliveryService(runtime_db.get_session_factory, _policy())
    first, second = uuid.uuid4(), uuid.uuid4()
    results = await asyncio.gather(
        service.reserve(
            tenant_id=tenant.tenant_id,
            message_key=row.message_key,
            target_key=row.target_key,
            attempt_id=first,
            lease_sec=5,
        ),
        service.reserve(
            tenant_id=tenant.tenant_id,
            message_key=row.message_key,
            target_key=row.target_key,
            attempt_id=second,
            lease_sec=5,
        ),
        return_exceptions=True,
    )
    granted = [item for item in results if not isinstance(item, Exception)]
    denied = [item for item in results if isinstance(item, Exception)]
    assert len(granted) == 1 and len(denied) == 1
    assert isinstance(denied[0], AppError)
    assert denied[0].code == ErrorCode.DELIVERY_LEASE_LOST
    # 找到持有租约的 attempt：重放同一 attempt 不推进 epoch，另一 attempt 被拒。
    stored = await _row(delivery_runtime, row.id)
    holder = first if stored.lease_owner == str(first) else second
    loser = second if holder == first else first

    # 模拟崩溃：租约过期后新 attempt 接管，epoch/attempt 单调前进。
    async with delivery_runtime() as session, session.begin():
        await session.execute(
            sa.update(MessageDelivery)
            .where(MessageDelivery.id == row.id)
            .values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
        )
    takeover = uuid.uuid4()
    taken = await service.reserve(
        tenant_id=tenant.tenant_id,
        message_key=row.message_key,
        target_key=row.target_key,
        attempt_id=takeover,
        lease_sec=5,
    )
    assert taken.lease_epoch == 2 and taken.attempt == 2

    with pytest.raises(AppError) as stale:
        await service.ack(
            tenant_id=tenant.tenant_id,
            delivery_id=row.id,
            message_key=row.message_key,
            target_key=row.target_key,
            attempt_id=loser,
            epoch=1,
            outcome="DELIVERED",
            result=None,
        )
    assert stale.value.code == ErrorCode.DELIVERY_LEASE_LOST
    assert (await _row(delivery_runtime, row.id)).status == "DELIVERING"


async def test_not_sent_backs_off_and_unknown_is_not_auto_resent(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    service = MessageDeliveryService(runtime_db.get_session_factory, _policy())
    row = await _enqueue(delivery_runtime, tenant)
    attempt_id = uuid.uuid4()
    lease = await service.reserve(
        tenant_id=tenant.tenant_id,
        message_key=row.message_key,
        target_key=row.target_key,
        attempt_id=attempt_id,
        lease_sec=5,
    )
    pending = await service.ack(
        tenant_id=tenant.tenant_id,
        delivery_id=row.id,
        message_key=row.message_key,
        target_key=row.target_key,
        attempt_id=attempt_id,
        epoch=lease.lease_epoch,
        outcome="NOT_SENT",
        result={"reason": "connect_refused"},
    )
    assert pending.state == MESSAGE_PENDING
    stored = await _row(delivery_runtime, row.id)
    assert stored.next_attempt_at > datetime.now(UTC)
    assert [item.status for item in await _attempts(delivery_runtime, row.id)] == [
        MESSAGE_PENDING
    ]

    unknown_row = await _enqueue(delivery_runtime, tenant)
    unknown_attempt = uuid.uuid4()
    unknown_lease = await service.reserve(
        tenant_id=tenant.tenant_id,
        message_key=unknown_row.message_key,
        target_key=unknown_row.target_key,
        attempt_id=unknown_attempt,
        lease_sec=5,
    )
    await service.ack(
        tenant_id=tenant.tenant_id,
        delivery_id=unknown_row.id,
        message_key=unknown_row.message_key,
        target_key=unknown_row.target_key,
        attempt_id=unknown_attempt,
        epoch=unknown_lease.lease_epoch,
        outcome="UNKNOWN",
        result={"reason": "timeout"},
    )
    # 即使到期时间已过，UNKNOWN 也不进入领取集合，reserve 也不再授租约。
    async with delivery_runtime() as session, session.begin():
        await session.execute(
            sa.update(MessageDelivery)
            .where(MessageDelivery.id == unknown_row.id)
            .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    pump = MessageDeliveryPump(
        runtime_db.get_session_factory,
        TenantMessageDelivery(runtime_db.get_session_factory, MessageSettings()),
        ScriptedSender(),
        _pump_policy(),
    )
    assert await pump.claim_due(limit=10) == []
    replay = await service.reserve(
        tenant_id=tenant.tenant_id,
        message_key=unknown_row.message_key,
        target_key=unknown_row.target_key,
        attempt_id=uuid.uuid4(),
        lease_sec=5,
    )
    assert replay.lease_until is None and replay.state == MESSAGE_UNKNOWN


async def test_explicit_resend_uses_a_new_message_key(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    run_id = uuid.uuid4()
    first = await _enqueue(
        delivery_runtime, tenant, key=run_terminal_key(run_id)
    )
    # 显式“再发一次”是新的消息身份：同一 Run 的 message_id 不同，允许再次发送。
    resend_key = f"run:{run_id}:message:{uuid.uuid4()}"
    second = await _enqueue(delivery_runtime, tenant, key=resend_key)
    assert first.id != second.id
    assert first.message_key != second.message_key


# --------------------------------------------------------------------------------------
# 3. 投递泵：真实领取 + 多附件快照 + 超时 UNKNOWN
# --------------------------------------------------------------------------------------


async def test_pump_delivers_payload_with_multiple_attachments(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    first, second = _attachment("a.txt"), _attachment("b.txt")
    row = await _enqueue(
        delivery_runtime,
        tenant,
        text=FINAL_TEXT,
        attachments=(first, second),
    )
    sender = ScriptedSender([MessageSendOutcome(MESSAGE_DELIVERED)])
    pump = MessageDeliveryPump(
        runtime_db.get_session_factory,
        TenantMessageDelivery(runtime_db.get_session_factory, MessageSettings()),
        sender,
        _pump_policy(),
    )
    assert await pump.run_once() == 1
    await pump.drain()

    assert len(sender.intents) == 1
    intent = sender.intents[0]
    assert intent.payload.text == FINAL_TEXT
    assert [item.artifact_id for item in intent.payload.attachments] == [
        first.artifact_id,
        second.artifact_id,
    ]
    stored = await _row(delivery_runtime, row.id)
    assert stored.status == MESSAGE_DELIVERED
    assert stored.delivered_at is not None
    assert [item.status for item in await _attempts(delivery_runtime, row.id)] == [
        MESSAGE_DELIVERED
    ]


async def test_pump_quarantines_invalid_payload_without_blocking_valid_batch(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    bad_id = uuid.uuid4()
    async with delivery_runtime() as session, session.begin():
        session.add(
            MessageDelivery(
                id=bad_id,
                tenant_id=tenant.tenant_id,
                owner_type="RUN",
                owner_id=uuid.uuid4(),
                message_key=f"run:{uuid.uuid4()}:terminal",
                kind="TERMINAL",
                target_key=delivery_target_key(_route()),
                route_json=_route().model_dump(mode="json"),
                payload_json={},
                status=MESSAGE_PENDING,
                agent_id=tenant.agent_id,
                platform_user_id=tenant.user_id,
            )
        )
    good = await _enqueue(delivery_runtime, tenant)
    sender = ScriptedSender()
    pump = MessageDeliveryPump(
        runtime_db.get_session_factory,
        TenantMessageDelivery(runtime_db.get_session_factory, MessageSettings()),
        sender,
        _pump_policy(),
    )

    claimed = await pump.claim_due(limit=10)

    assert [intent.delivery_id for intent in claimed] == [good.id], (
        "坏载荷只能淘汰自己，不能阻塞同批合法投递"
    )
    bad = await _row(delivery_runtime, bad_id)
    assert bad.status == MESSAGE_FAILED
    assert bad.last_error_code == DELIVERY_PAYLOAD_INVALID
    assert bad.attempt_count == 0, "没有真实发送尝试，不能伪造 attempt"
    assert bad.last_error_message
    assert await _attempts(delivery_runtime, bad_id) == []

    assert [intent.delivery_id for intent in await pump.claim_due(limit=10)] == [good.id]
    assert await pump.run_once() == 1
    await pump.drain()
    assert (await _row(delivery_runtime, good.id)).status == MESSAGE_DELIVERED


async def test_pump_timeout_becomes_unknown_and_stops_retrying(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    row = await _enqueue(delivery_runtime, tenant)
    pump = MessageDeliveryPump(
        runtime_db.get_session_factory,
        TenantMessageDelivery(runtime_db.get_session_factory, MessageSettings()),
        SleepingSender(),
        _pump_policy(timeout_sec=0.05, max_attempts=1),
    )
    assert await pump.run_once() == 1
    await pump.drain()

    stored = await _row(delivery_runtime, row.id)
    assert stored.status == MESSAGE_UNKNOWN
    assert stored.last_error_code == "timeout"
    assert stored.attempt_count == 1
    assert await pump.claim_due(limit=10) == []


async def test_pump_releases_slot_after_send_error_and_retries_next_tick(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    row = await _enqueue(delivery_runtime, tenant)
    calls = 0

    def send(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"code": "0", "data": {
            "accepted": True, "delivered": True, "deduplicated": False,
        }})

    client = GatewayDeliveryClient("http://gateway.test", transport=httpx.MockTransport(send))
    sender = GatewayMessageDeliverySender(client)
    pump = MessageDeliveryPump(
        runtime_db.get_session_factory,
        TenantMessageDelivery(runtime_db.get_session_factory, MessageSettings()),
        sender,
        _pump_policy(max_attempts=2),
    )

    assert await pump.run_once() == 1
    await pump.drain()
    stored = await _row(delivery_runtime, row.id)
    assert stored.status == MESSAGE_PENDING, "连接失败只回库排期，不占槽重试"
    assert stored.attempt_count == 1

    async with delivery_runtime() as session, session.begin():
        await session.execute(
            sa.update(MessageDelivery)
            .where(MessageDelivery.id == row.id)
            .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    assert await pump.run_once() == 1
    await pump.drain()
    stored = await _row(delivery_runtime, row.id)
    assert stored.status == MESSAGE_DELIVERED
    assert calls == 2
    await client.aclose()


async def test_pump_settles_exhausted_pending_without_lease(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    row = await _enqueue(delivery_runtime, tenant)
    async with delivery_runtime() as session, session.begin():
        await session.execute(
            sa.update(MessageDelivery)
            .where(MessageDelivery.id == row.id)
            .values(attempt_count=2, lease_until=None, next_attempt_at=datetime.now(UTC))
        )
    pump = MessageDeliveryPump(
        runtime_db.get_session_factory,
        TenantMessageDelivery(runtime_db.get_session_factory, MessageSettings()),
        ScriptedSender(),
        _pump_policy(max_attempts=2),
    )

    assert await pump.claim_due(limit=10) == []

    stored = await _row(delivery_runtime, row.id)
    assert stored.status == MESSAGE_FAILED
    assert stored.last_error_code == DELIVERY_ATTEMPTS_EXHAUSTED
    assert stored.attempt_count == 2
    assert await _attempts(delivery_runtime, row.id) == []


# --------------------------------------------------------------------------------------
# 4. Run 终态写入路径：message_delivery 是唯一 Run push
# --------------------------------------------------------------------------------------


async def test_run_terminal_push_is_written_to_message_delivery_not_channel_push(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    attachment = _attachment("report.pdf")
    seed = await _seed_run(delivery_runtime, tenant, attachments=(attachment,))
    async with delivery_runtime() as session, session.begin():
        receipt = await write_run_notification(
            session,
            run=seed.run,
            kind=KIND_RUN_COMPLETED,
            delivery_key=run_terminal_key(seed.run.id),
            event_id=seed.terminal_event_id,
            push_messages=True,
        )
        row = await session.scalar(
            sa.select(MessageDelivery).where(
                MessageDelivery.tenant_id == tenant.tenant_id,
                MessageDelivery.message_key == run_terminal_key(seed.run.id),
            )
        )
        notification = await session.get(ChannelNotification, receipt.id) if receipt else None
    assert row is not None
    assert row.owner_type == "RUN" and row.owner_id == seed.run.id
    assert row.payload_json["text"] == FINAL_TEXT
    assert row.payload_json["attachments"][0]["artifact_id"] == str(attachment.artifact_id)
    assert row.message_id == "msg-message-delivery"
    assert row.agent_id == tenant.agent_id
    assert notification is not None
    assert notification.delivery_state == DELIVERY_NOT_REQUIRED

    # 同一终态重放：message_delivery 幂等，不新增行。
    async with delivery_runtime() as session, session.begin():
        await write_run_notification(
            session,
            run=seed.run,
            kind=KIND_RUN_COMPLETED,
            delivery_key=run_terminal_key(seed.run.id),
            event_id=seed.terminal_event_id,
            push_messages=True,
        )
    async with delivery_runtime() as session:
        count = await session.scalar(
            sa.select(sa.func.count())
            .select_from(MessageDelivery)
            .where(
                MessageDelivery.tenant_id == tenant.tenant_id,
                MessageDelivery.message_key == run_terminal_key(seed.run.id),
            )
        )
    assert count == 1


async def test_terminal_push_reads_only_latest_visible_attachments_in_one_statement(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    seed = await _seed_run(delivery_runtime, tenant, attachments=(_attachment("old.txt"),))
    current = _attachment("current.txt").model_dump(mode="json")
    async with delivery_runtime.begin() as session:
        for seq, run_id, deleted, item in (
            (1001, seed.run.id, False, current),
            (1002, seed.run.id, True, _attachment("deleted.txt").model_dump(mode="json")),
            (1003, uuid.uuid4(), False, _attachment("other.txt").model_dump(mode="json")),
        ):
            session.add(CanonicalEvent(
                tenant_id=tenant.tenant_id, conversation_id=seed.conversation_id, run_id=run_id,
                seq=seq, event_type="ASSISTANT_MESSAGE", is_deleted=deleted,
                payload_json={"text": "其他正文", "attachments": [{}, item]},
            ))
        await session.flush()
        with capture_sql(runtime_db.get_engine()) as sql:
            await write_run_notification(
                session, run=seed.run, kind=KIND_RUN_COMPLETED,
                delivery_key=run_terminal_key(seed.run.id), event_id=seed.terminal_event_id,
            )
        assert len([s for s in sql if "FROM runtime.canonical_event" in s]) == 1
        payload = await session.scalar(sa.select(MessageDelivery.payload_json).where(
            MessageDelivery.tenant_id == tenant.tenant_id, MessageDelivery.owner_id == seed.run.id,
        ))
        assert payload is not None and payload["text"] == FINAL_TEXT
        assert payload["attachments"] == [current]


async def test_waiting_question_rejects_a_different_run_event(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    seed = await _seed_run(delivery_runtime, tenant)
    other = await _seed_run(delivery_runtime, tenant)
    async with delivery_runtime.begin() as session:
        with pytest.raises(AppError) as failed:
            await write_run_notification(
                session, run=seed.run, kind=KIND_RUN_WAITING_INPUT,
                delivery_key=run_waiting_delivery_key(seed.run.id, seed.interrupt_id),
                event_id=other.terminal_event_id,
            )
        assert failed.value.code == ErrorCode.COMMON_INTERNAL_ERROR
        assert await session.scalar(sa.select(MessageDelivery.id).where(
            MessageDelivery.tenant_id == tenant.tenant_id, MessageDelivery.owner_id == seed.run.id,
        )) is None


async def test_waiting_question_on_deleted_conversation_does_not_raise(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    seed = await _seed_run(delivery_runtime, tenant)
    async with delivery_runtime() as session, session.begin():
        await session.execute(
            sa.update(Conversation)
            .where(Conversation.id == seed.conversation_id)
            .values(is_deleted=True)
        )
    async with delivery_runtime() as session, session.begin():
        receipt = await write_run_notification(
            session,
            run=seed.run,
            kind=KIND_RUN_WAITING_INPUT,
            delivery_key=run_waiting_delivery_key(seed.run.id, seed.interrupt_id),
            event_id=seed.terminal_event_id,
            push_messages=True,
        )
    assert receipt is None


async def test_run_waiting_push_is_human_question_with_stable_key(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    seed = await _seed_run(delivery_runtime, tenant, attachments=(_attachment(),))
    async with delivery_runtime() as session, session.begin():
        with capture_sql(runtime_db.get_engine()) as sql:
            await write_run_notification(
                session,
                run=seed.run,
                kind=KIND_RUN_WAITING_INPUT,
                delivery_key=run_waiting_delivery_key(seed.run.id, seed.interrupt_id),
                event_id=seed.terminal_event_id,
                push_messages=True,
            )
        assert sum(s.count("FROM runtime.canonical_event") for s in sql) == 1
        row = await session.scalar(
            sa.select(MessageDelivery).where(
                MessageDelivery.tenant_id == tenant.tenant_id,
                MessageDelivery.owner_id == seed.run.id,
                MessageDelivery.kind == "HUMAN_QUESTION",
            )
        )
    assert row is not None
    assert row.message_key == f"run:{seed.run.id}:message:{seed.interrupt_id}"
    assert row.status == MESSAGE_PENDING
    assert row.payload_json["attachments"] == []
    assert row.payload_json["interrupt_id"] == str(seed.interrupt_id)


async def test_human_question_finishes_the_original_reply_stream() -> None:
    requests: list[DeliveryRequest] = []

    class Transport:
        async def deliver(self, request: DeliveryRequest) -> DeliveryResponse:
            requests.append(request)
            return DeliveryResponse(accepted=True, delivered=True, deduplicated=False)

    run_id, interrupt_id = uuid.uuid4(), uuid.uuid4()
    route = DeliveryRouteInput(channel="WECOM", bot_id=BOT_ID, external_user_id=EXTERNAL_USER_ID)
    key = f"run:{run_id}:message:{interrupt_id}"
    intent = MessageDeliveryIntent(
        uuid.uuid4(), "test", key, delivery_target_key(route), "HUMAN_QUESTION", "RUN", run_id,
        route, MessageDeliveryPayload(text="请回复客户 ID"), 0, "original-stream", None, None,
    )

    sender = GatewayMessageDeliverySender(Transport())
    result = await sender.send(intent, attempt_id=uuid.uuid4(), lease_epoch=1)

    assert result.outcome == MESSAGE_DELIVERED
    assert requests[0].delivery_key == key
    assert requests[0].message_id == "original-stream"
    assert requests[0].message.type == "question"
    assert requests[0].message.text == "请回复客户 ID"


async def test_task_question_carries_owner_id_and_original_stream() -> None:
    requests: list[DeliveryRequest] = []

    class Transport:
        async def deliver(self, request: DeliveryRequest) -> DeliveryResponse:
            requests.append(request)
            return DeliveryResponse(accepted=True, delivered=True, deduplicated=False)

    task_id, interaction_id = uuid.uuid4(), uuid.uuid4()
    route = DeliveryRouteInput(channel="WECOM", bot_id=BOT_ID, external_user_id=EXTERNAL_USER_ID)
    key = f"human:{interaction_id}"
    intent = MessageDeliveryIntent(
        uuid.uuid4(),
        "test",
        key,
        delivery_target_key(route),
        "HUMAN_QUESTION",
        "TASK",
        task_id,
        route,
        MessageDeliveryPayload(text="请回复项目编号"),
        0,
        "task-source-stream",
        None,
        None,
    )

    sender = GatewayMessageDeliverySender(Transport())
    result = await sender.send(intent, attempt_id=uuid.uuid4(), lease_epoch=1)

    assert result.outcome == MESSAGE_DELIVERED
    assert requests[0].task_id == task_id
    assert requests[0].delivery_key == key
    assert requests[0].message_id == "task-source-stream"
    assert requests[0].message.type == "question"


@pytest.mark.parametrize("case", ["invalid_json", "invalid_contract", "placeholder", "proxy", "raised"])
async def test_uncertain_gateway_ack_never_resends(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant, case: str
) -> None:
    def send(request: httpx.Request) -> httpx.Response:
        if case == "raised":
            raise RuntimeError("response handling failed")
        if case == "invalid_json":
            return httpx.Response(200, content=b"{")
        if case == "invalid_contract":
            return httpx.Response(200, json={"code": "0", "data": {}})
        if case == "proxy":
            return httpx.Response(502, content=b"Bad Gateway")
        return httpx.Response(200, json={"code": "0", "data": {
            "accepted": True, "delivered": False, "deduplicated": False,
        }})

    row = await _enqueue(delivery_runtime, tenant)
    client = GatewayDeliveryClient("http://gateway.test", transport=httpx.MockTransport(send))
    pump = MessageDeliveryPump(
        runtime_db.get_session_factory,
        TenantMessageDelivery(runtime_db.get_session_factory, MessageSettings()),
        GatewayMessageDeliverySender(client),
        _pump_policy(max_attempts=2),
    )
    try:
        assert await pump.run_once() == 1
        await pump.drain()
        assert (await _row(delivery_runtime, row.id)).status == MESSAGE_UNKNOWN
        assert await pump.run_once() == 0
    finally:
        await pump.close()
        await client.aclose()


async def test_expired_lease_is_settled_unknown_without_a_new_send(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    enqueued = await _enqueue(delivery_runtime, tenant)
    service = TenantMessageDelivery(lambda: delivery_runtime, MessageSettings())
    attempt_id = uuid.uuid4()
    lease = await service.reserve(
        tenant_id=tenant.tenant_id,
        message_key=enqueued.message_key,
        target_key=enqueued.target_key,
        attempt_id=attempt_id,
        lease_sec=5,
    )
    assert lease.lease_until is not None
    async with delivery_runtime() as session, session.begin():
        await session.execute(
            sa.update(MessageDelivery)
            .where(MessageDelivery.id == enqueued.id)
            .values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
        )

    sender = ScriptedSender([MessageSendOutcome(MESSAGE_DELIVERED)])
    pump = MessageDeliveryPump(
        lambda: delivery_runtime, service, sender, _pump_policy()
    )
    try:
        assert await pump.claim_due(limit=1) == []
    finally:
        await pump.close()

    row = await _row(delivery_runtime, enqueued.id)
    assert row.status == MESSAGE_UNKNOWN
    assert row.last_error_code == "DELIVERY_LEASE_EXPIRED"
    attempts = await _attempts(delivery_runtime, enqueued.id)
    assert [(item.attempt_no, item.status) for item in attempts] == [(1, MESSAGE_UNKNOWN)]
    assert sender.intents == [], "expired lease must not trigger a new send"


async def test_late_ack_after_expiry_cannot_overwrite_unknown(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant
) -> None:
    enqueued = await _enqueue(delivery_runtime, tenant)
    service = TenantMessageDelivery(lambda: delivery_runtime, MessageSettings())
    attempt_id = uuid.uuid4()
    lease = await service.reserve(
        tenant_id=tenant.tenant_id,
        message_key=enqueued.message_key,
        target_key=enqueued.target_key,
        attempt_id=attempt_id,
        lease_sec=5,
    )
    assert lease.lease_until is not None
    async with delivery_runtime() as session, session.begin():
        await session.execute(
            sa.update(MessageDelivery)
            .where(MessageDelivery.id == enqueued.id)
            .values(
                status=MESSAGE_UNKNOWN,
                lease_until=datetime.now(UTC) - timedelta(seconds=1),
                last_error_code="DELIVERY_LEASE_EXPIRED",
            )
        )
    with pytest.raises(AppError) as exc:
        await service.ack(
            tenant_id=tenant.tenant_id,
            delivery_id=enqueued.id,
            message_key=enqueued.message_key,
            target_key=enqueued.target_key,
            attempt_id=attempt_id,
            epoch=lease.lease_epoch,
            outcome="DELIVERED",
            result=None,
        )
    assert exc.value.code == ErrorCode.DELIVERY_LEASE_LOST
    row = await _row(delivery_runtime, enqueued.id)
    assert row.status == MESSAGE_UNKNOWN


@pytest.mark.parametrize("expired", [False, True])
async def test_unknown_reconciles_only_the_original_attempt_after_pump_restart(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant, expired: bool,
) -> None:
    row = await _enqueue(delivery_runtime, tenant)
    service = MessageDeliveryService(lambda: delivery_runtime, _policy())
    attempt = uuid.uuid4()
    lease = await service.reserve(
        tenant_id=tenant.tenant_id, message_key=row.message_key, target_key=row.target_key,
        attempt_id=attempt,
    )
    if expired:
        async with delivery_runtime.begin() as session:
            await session.execute(sa.update(MessageDelivery).where(MessageDelivery.id == row.id)
                                  .values(lease_until=datetime.now(UTC) - timedelta(seconds=1)))
    else:
        await service.ack(
            tenant_id=tenant.tenant_id, delivery_id=row.id, message_key=row.message_key,
            target_key=row.target_key, attempt_id=attempt, epoch=lease.lease_epoch,
            outcome=MESSAGE_UNKNOWN, result={"reason": "timeout"},
        )
    requests: list[httpx.Request] = []

    def receipt(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"code": "0", "data": {
            "accepted": True, "delivered": True, "deduplicated": True, "outcome": "DELIVERED",
        }})

    client = GatewayDeliveryClient("http://gateway.test", transport=httpx.MockTransport(receipt))
    pump = MessageDeliveryPump(
        lambda: delivery_runtime, service, GatewayMessageDeliverySender(client), _pump_policy(),
    )
    try:
        assert await pump.run_once() == 0
        await pump.drain()
    finally:
        await pump.close()
        await client.aclose()
    assert [req.url.path for req in requests] == ["/internal/deliveries/receipt"]
    body = DeliveryRequest.model_validate_json(requests[0].content)
    assert (body.delivery_attempt_id, body.delivery_epoch) == (attempt, lease.lease_epoch)
    assert (body.tenant_id, body.delivery_key, body.target_key) == (
        tenant.tenant_id, row.message_key, row.target_key,
    )
    stored = await _row(delivery_runtime, row.id)
    assert stored.status == MESSAGE_DELIVERED and stored.delivered_at and stored.attempt_count == 1
    assert stored.delivery_result and stored.delivery_result["outcome"] == MESSAGE_DELIVERED
    [original] = await _attempts(delivery_runtime, row.id)
    assert original.status == MESSAGE_DELIVERED and original.error_code is None
    assert original.result_json and original.result_json["initial_receipt"]["outcome"] == MESSAGE_UNKNOWN


async def test_unverified_receipts_do_not_overwrite_newer_evidence_or_block_next_page(
    delivery_runtime: async_sessionmaker[AsyncSession], tenant: MessageTenant,
) -> None:
    service = MessageDeliveryService(lambda: delivery_runtime, _policy())
    rows = [await _enqueue(delivery_runtime, tenant, attachments=files)
            for files in ((), (_attachment(),), (), ())]
    for row in rows:
        attempt = uuid.uuid4()
        lease = await service.reserve(
            tenant_id=tenant.tenant_id, message_key=row.message_key, target_key=row.target_key,
            attempt_id=attempt,
        )
        await service.ack(
            tenant_id=tenant.tenant_id, delivery_id=row.id, message_key=row.message_key,
            target_key=row.target_key, attempt_id=attempt, epoch=lease.lease_epoch,
            outcome=MESSAGE_UNKNOWN, result={"reason": "timeout"},
        )
    calls: list[str] = []

    async def receipt(request: httpx.Request) -> httpx.Response:
        body = DeliveryRequest.model_validate_json(request.content)
        calls.append(body.delivery_key)
        if body.delivery_key == rows[0].message_key:
            async with delivery_runtime.begin() as session:
                await session.execute(sa.update(MessageDeliveryAttempt).where(
                    MessageDeliveryAttempt.delivery_id == rows[0].id,
                ).values(result_json={"reason": "newer evidence"}))
        if body.delivery_key == rows[2].message_key:
            raise httpx.ConnectError("unavailable")
        return httpx.Response(200, json={"code": "0", "data": {
            "accepted": True, "delivered": True, "deduplicated": True, "outcome": "DELIVERED",
        }})

    client = GatewayDeliveryClient("http://gateway.test", transport=httpx.MockTransport(receipt))
    pump = MessageDeliveryPump(
        lambda: delivery_runtime, service, GatewayMessageDeliverySender(client), _pump_policy(),
    )
    try:
        for _ in rows:
            assert await pump.run_once() == 0
            await pump.drain()
    finally:
        await pump.close()
        await client.aclose()
    assert calls == [row.message_key for row in rows]
    stored = [await _row(delivery_runtime, row.id) for row in rows]
    assert [item.status for item in stored] == [MESSAGE_UNKNOWN] * 3 + [MESSAGE_DELIVERED]
    assert all(item.attempt_count == 1 for item in stored)
