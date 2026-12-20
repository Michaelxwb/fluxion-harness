"""TASK-004 · Draft 预览是普通助手消息：持久、可重建、幂等。

真实边界：真实 `publish_schedule_draft_preview`（真实 `EventWriter` 在会话行锁内分配 seq）、
真实 `public_events` 投影、真实 `WebchatHistoryService` 历史分页、真实 PostgreSQL；不 mock 存储。

关键断言（design §3.3 / §4.1）：

1. 预览是一条普通 `ASSISTANT_MESSAGE` + `message.completed`：正文由 Draft DTO 渲染，
   canonical payload 额外保存 `draft_id`/`draft_hash`/`expires_at`，公开投影只取正文。
2. 同一 (Run, Draft, hash) 的重放拿回原 seq，不新增消息行。
3. 它不是 Run 的 `confirmation.required`：不产生 Run interrupt。
4. 未登记的私有流类型默认不公开。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.public_events import (
    project_public_fact,
    project_public_stream_event,
)
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.schedule_draft_events import (
    ScheduleDraftPreview,
    draft_preview_source_event_id,
    publish_schedule_draft_preview,
)
from muad_agent_runtime.application.webchat_history import HistoryScope, WebchatHistoryService
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    MessageDelivery,
    RunInterrupt,
    RunRecord,
)
from muad_contracts import DeliveryRouteInput, delivery_target_key
from muad_contracts.enums import RunStatus
from muad_contracts.scheduling import ScheduleDiffEntry, SchedulePreview
from muad_contracts.webchat import WebchatHistoryMessage

from agent_runtime.conftest import TenantContext

pytestmark = pytest.mark.integration

#: 本套件的入口（WEBCHAT 稳定入口账号；历史核属维度之一，不建 Console 行）。
ENTRY = uuid.uuid4()
BASE_TIME = datetime(2026, 11, 15, 9, 0, 0, tzinfo=UTC)


async def _seed_conversation(tenant: TenantContext) -> uuid.UUID:
    conversation_id = uuid.uuid4()
    async with get_session_factory()() as session:
        session.add(
            Conversation(
                id=conversation_id,
                tenant_id=tenant.tenant_id,
                user_id=tenant.platform_user_id,
                agent_id=tenant.agent_id,
                title="Draft 预览会话",
                status="ACTIVE",
                last_seq=0,
                channel_account_id=ENTRY,
                last_message_at=BASE_TIME,
                create_time=BASE_TIME,
                update_time=BASE_TIME,
                is_deleted=False,
            )
        )
        await session.commit()
    return conversation_id


async def _seed_run(tenant: TenantContext, conversation_id: uuid.UUID) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with get_session_factory()() as session:
        session.add(
            RunRecord(
                id=run_id,
                tenant_id=tenant.tenant_id,
                conversation_id=conversation_id,
                user_id=tenant.platform_user_id,
                agent_id=tenant.agent_id,
                status=RunStatus.COMPLETED,
                input_text="每天 9 点提醒我开周会",
                trace_id="draft-preview-trace",
                start_time=BASE_TIME,
                end_time=BASE_TIME,
                create_time=BASE_TIME,
                update_time=BASE_TIME,
            )
        )
        await session.commit()
    return run_id


@pytest.fixture
async def conversation(tenant: TenantContext) -> AsyncIterator[uuid.UUID]:
    yield await _seed_conversation(tenant)


@pytest.fixture
async def run_id(tenant: TenantContext, conversation: uuid.UUID) -> uuid.UUID:
    return await _seed_run(tenant, conversation)


def _card(**overrides: object) -> ScheduleDraftPreview:
    payload: dict[str, object] = {
        "draft_id": uuid.uuid4(),
        "draft_hash": "sha256:" + "a" * 64,
        "kind": "CREATE",
        "expires_at": datetime(2026, 11, 16, 1, 0, 0, tzinfo=UTC),
        "preview": SchedulePreview.model_validate(
            {
                "mode": "REMINDER",
                "payload": {"kind": "REMINDER", "text": "开周会"},
                "session_target": "isolated",
                "what": "开周会",
                "effective_name": "开周会",
                "recurrence": {"kind": "CRON", "cron": "0 9 * * *", "timezone": "Asia/Shanghai"},
                "destination": {"kind": "NONE"},
                "first_fire_at": "2026-11-16T01:00:00+00:00",
                "timezone": "Asia/Shanghai",
                "delivery": "NONE",
                "tools_allow": [],
                "budget_source": "NONE",
                "dependencies": [],
                "budget": {},
                "diff": [],
            }
        ),
    }
    payload.update(overrides)
    return ScheduleDraftPreview(**payload)


async def _publish(
    tenant: TenantContext,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    card: ScheduleDraftPreview,
    *,
    route: DeliveryRouteInput | None = None,
) -> int:
    return await publish_schedule_draft_preview(
        get_session_factory,
        tenant_id=tenant.tenant_id,
        conversation_id=conversation_id,
        run_id=run_id,
        card=card,
        locale="zh-CN",
        route=route,
        agent_id=tenant.agent_id,
        platform_user_id=tenant.platform_user_id,
    )


async def _rows(tenant_id: str) -> list[CanonicalEvent]:
    async with get_session_factory()() as session:
        rows = await session.scalars(
            sa.select(CanonicalEvent)
            .where(CanonicalEvent.tenant_id == tenant_id)
            .order_by(CanonicalEvent.seq)
        )
        return list(rows.all())


async def _history(tenant: TenantContext, conversation_id: uuid.UUID):
    scope = HistoryScope(
        tenant_id=tenant.tenant_id,
        user_id=tenant.platform_user_id,
        agent_id=tenant.agent_id,
        entry_id=ENTRY,
    )
    async with get_session_factory()() as session:
        return await WebchatHistoryService(session).list_messages(
            scope, conversation_id, page=1, page_size=20, through_seq=None
        )


async def test_draft_preview_is_a_persisted_assistant_message(
    tenant: TenantContext, conversation: uuid.UUID, run_id: uuid.UUID
) -> None:
    card = _card()
    seq = await _publish(tenant, conversation, run_id, card)

    rows = await _rows(tenant.tenant_id)
    assert len(rows) == 1
    row = rows[0]
    assert row.seq == seq
    assert row.event_type == "ASSISTANT_MESSAGE"
    assert row.stream_type == "message.completed"
    text = row.payload_json["text"]
    assert "开周会" in text
    assert "CRON 0 9 * * *" in text
    assert "首次触发" in text
    # 01:00Z 是上海 09:00；展示必须落在调度时区的墙钟上，而不是 UTC。
    assert "2026-11-16 09:00 (Asia/Shanghai)" in text
    assert "回复「确认」" in text
    # 内部确认元数据只留在 canonical 载荷里，公开投影只取正文。
    assert row.payload_json["draft_id"] == str(card.draft_id)
    assert row.payload_json["draft_hash"] == card.draft_hash
    assert row.payload_json["expires_at"] == card.expires_at.isoformat()

    history_fact = project_public_fact(row, {})
    assert isinstance(history_fact, WebchatHistoryMessage)
    assert history_fact.text == text
    # 消息行归历史；SSE 侧不重复投影同一条消息。
    assert project_public_stream_event(row, {}) is None

    page = await _history(tenant, conversation)
    assert page.through_seq == seq
    assert page.total == 1
    (item,) = page.items
    assert item.seq == seq
    assert item.role == "ASSISTANT"
    assert item.text == text


WECOM_ROUTE = DeliveryRouteInput(
    channel="WECOM",
    bot_id="bot-preview",
    external_user_id="external-user-preview",
    external_conversation_id="external-conversation-preview",
)


async def _deliveries(tenant_id: str) -> list[MessageDelivery]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                sa.select(MessageDelivery).where(MessageDelivery.tenant_id == tenant_id)
            )
        )


async def test_preview_is_enqueued_on_the_conversation_route(
    tenant: TenantContext, conversation: uuid.UUID, run_id: uuid.UUID
) -> None:
    card = _card()
    await _publish(tenant, conversation, run_id, card, route=WECOM_ROUTE)

    (delivery,) = await _deliveries(tenant.tenant_id)
    (event,) = await _rows(tenant.tenant_id)
    assert delivery.owner_type == "RUN" and delivery.owner_id == run_id
    assert delivery.kind == "ASSISTANT"
    assert delivery.target_key == delivery_target_key(WECOM_ROUTE)
    assert delivery.payload_json["text"] == event.payload_json["text"]
    assert delivery.status == "PENDING"
    assert delivery.route_json["channel"] == "WECOM"


async def test_webchat_preview_is_not_pushed_outbound(
    tenant: TenantContext, conversation: uuid.UUID, run_id: uuid.UUID
) -> None:
    await _publish(tenant, conversation, run_id, _card())

    assert await _deliveries(tenant.tenant_id) == []


async def test_republishing_replays_the_same_delivery_row(
    tenant: TenantContext, conversation: uuid.UUID, run_id: uuid.UUID
) -> None:
    card = _card()
    await _publish(tenant, conversation, run_id, card, route=WECOM_ROUTE)
    await _publish(tenant, conversation, run_id, card, route=WECOM_ROUTE)

    (delivery,) = await _deliveries(tenant.tenant_id)
    assert delivery.kind == "ASSISTANT"
    assert len(await _rows(tenant.tenant_id)) == 1


async def test_each_preview_gets_its_own_delivery_key(
    tenant: TenantContext, conversation: uuid.UUID, run_id: uuid.UUID
) -> None:
    first = _card()
    second = _card(draft_id=uuid.uuid4())
    await _publish(tenant, conversation, run_id, first, route=WECOM_ROUTE)
    await _publish(tenant, conversation, run_id, second, route=WECOM_ROUTE)

    rows = await _deliveries(tenant.tenant_id)
    assert len(rows) == 2
    assert {row.message_key for row in rows} == {
        f"run:{run_id}:message:{draft_id}"
        for draft_id in (
            draft_preview_source_event_id(
                run_id=run_id, draft_id=first.draft_id, draft_hash=first.draft_hash
            ),
            draft_preview_source_event_id(
                run_id=run_id, draft_id=second.draft_id, draft_hash=second.draft_hash
            ),
        )
    }


async def test_update_preview_shows_the_diff(
    tenant: TenantContext, conversation: uuid.UUID, run_id: uuid.UUID
) -> None:
    preview = _card().preview.model_copy(
        update={
            "diff": [
                ScheduleDiffEntry(
                    field="recurrence",
                    before={"cron": "0 9 * * *"},
                    after={"cron": "0 10 * * *"},
                )
            ]
        }
    )
    card = _card(kind="UPDATE", preview=preview)
    await _publish(tenant, conversation, run_id, card)

    (row,) = await _rows(tenant.tenant_id)
    text = row.payload_json["text"]
    assert "变更" in text
    assert "0 9 * * *" in text and "0 10 * * *" in text


async def test_republishing_the_same_draft_replays_the_same_row(
    tenant: TenantContext, conversation: uuid.UUID, run_id: uuid.UUID
) -> None:
    card = _card()
    first = await _publish(tenant, conversation, run_id, card)
    retry = await _publish(tenant, conversation, run_id, card)

    assert retry == first
    assert len(await _rows(tenant.tenant_id)) == 1


async def test_draft_preview_replays_after_a_reconnect_by_seq(
    tenant: TenantContext, conversation: uuid.UUID, run_id: uuid.UUID
) -> None:
    """重连按 `after_seq` 重放持久行：预览不是一次性的 SSE 帧。"""
    first = _card()
    second = _card(draft_id=uuid.uuid4())
    await _publish(tenant, conversation, run_id, first)
    await _publish(tenant, conversation, run_id, second)

    async with get_session_factory()() as session:
        replayed = await EventWriter(session).list_events(
            conversation, tenant_id=tenant.tenant_id, after_seq=1
        )
    assert [row.payload_json["draft_id"] for row in replayed] == [str(second.draft_id)]


async def test_draft_preview_is_not_the_run_confirmation_channel(
    tenant: TenantContext, conversation: uuid.UUID, run_id: uuid.UUID
) -> None:
    await _publish(tenant, conversation, run_id, _card())

    async with get_session_factory()() as session:
        interrupts = await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunInterrupt)
            .where(RunInterrupt.tenant_id == tenant.tenant_id)
        )
    assert interrupts == 0, "Draft 预览不得制造 Run interrupt"


async def test_private_lookalike_stream_is_never_projected(
    tenant: TenantContext, conversation: uuid.UUID, run_id: uuid.UUID
) -> None:
    async with get_session_factory()() as session:
        await EventWriter(session).append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation,
            run_id=run_id,
            event_type="SCHEDULE_DRAFT_READY",
            stream_type="schedule.draft.private",
            payload={"draft_id": str(uuid.uuid4()), "text": "私有预览"},
        )
        await session.commit()

    (row,) = await _rows(tenant.tenant_id)
    assert project_public_fact(row, {}) is None
    assert project_public_stream_event(row, {}) is None
    page = await _history(tenant, conversation)
    assert page.items == [], "未登记的私有类型不能进入历史"
