"""Draft 确认/拒绝的授权只来自受理事实：动作、消息与预览一次绑定。

真实边界：真实 PostgreSQL 的 `runtime.run_submission` / `runtime.canonical_event`。不 mock
存储；不重跑整个执行器，只验证解析器的 fail-closed 判据。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.draft_authorization import (
    DraftActionResolution,
    draft_action_hint,
    resolve_draft_action,
)
from muad_agent_runtime.application.message_delivery import run_message_key
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    MessageDelivery,
    MessageDeliveryAttempt,
    RunRecord,
    RunSubmission,
)
from muad_contracts import DeliveryRouteInput, delivery_target_key
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.async_tool_submissions import seed_submission

pytestmark = pytest.mark.integration
INGRESS = datetime(2026, 1, 1, tzinfo=UTC)


def test_draft_action_hint_names_the_bound_tool() -> None:
    """绑定后模型必须先执行工具；提示里不得留出“凭对话印象回答”的空间。"""
    confirm = draft_action_hint("CONFIRM")
    reject = draft_action_hint("REJECT")

    assert "confirm_schedule_draft" in confirm
    assert "reject_schedule_draft" not in confirm
    assert "reject_schedule_draft" in reject
    assert "confirm_schedule_draft" not in reject
    for hint in (confirm, reject):
        assert "不要凭对话印象回答" in hint


@dataclass(frozen=True, slots=True)
class _Seeded:
    factory: Any
    run: Any
    submission_id: uuid.UUID
    draft_id: uuid.UUID
    draft_hash: str
    preview_run_id: uuid.UUID
    preview_source_event_id: uuid.UUID


async def _seed(
    engine,
    *,
    resumed: bool = False,
    include_start: bool = True,
    preview: bool = True,
    preview_before_previous: bool = False,
    second_preview: bool = False,
    persisted_text: str = "确认",
    persisted_message_id: str = "msg-current",
    received_at: datetime | None = INGRESS,
) -> _Seeded:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    _context, _skill, run = await seed_submission(factory)
    draft_id = uuid.uuid4()
    draft_hash = "sha256:" + "a" * 64
    submission_id = uuid.uuid4()

    async def user(session: EventWriter, message_id: str, text: str) -> int:
        return await session.append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            event_type="USER_MESSAGE",
            payload={
                "message_id": message_id, "text": text,
                **({"received_at": received_at.isoformat()} if received_at is not None else {}),
            },
        )

    preview_run_id = uuid.uuid4()
    preview_source_event_id = uuid.uuid4()

    async def preview_event(
        session: EventWriter,
        *,
        run_id: uuid.UUID,
        source_event_id: uuid.UUID | None = None,
    ) -> int:
        return await session.append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run_id,
            event_type="ASSISTANT_MESSAGE",
            source_event_id=source_event_id,
            payload={"draft_id": str(draft_id), "draft_hash": draft_hash},
        )

    async with factory.begin() as session:
        writer = EventWriter(session)
        await user(writer, "msg-previous", "上一句")
        if preview_before_previous:
            await preview_event(
                writer, run_id=preview_run_id, source_event_id=preview_source_event_id
            )
            await user(writer, "msg-middle", "中间一句")
        elif preview:
            await preview_event(
                writer, run_id=preview_run_id, source_event_id=preview_source_event_id
            )
        if second_preview:
            await preview_event(writer, run_id=uuid.uuid4())
        seq = await user(writer, persisted_message_id, persisted_text)
        session.add(
            RunSubmission(
                id=submission_id,
                tenant_id=run.tenant_id,
                actor_user_id=run.user_id,
                run_id=run.id,
                conversation_id=run.conversation_id,
                idempotency_key=uuid.uuid4().hex,
                endpoint="CREATE",
                request_fingerprint="fixture",
                first_seq=seq,
            )
        )
        if include_start:
            await writer.append(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                submission_id=submission_id,
                event_type="RUN_CREATED",
                payload={"conversation_id": str(run.conversation_id), "resumed": resumed},
            )
    return _Seeded(
        factory, run, submission_id, draft_id, draft_hash,
        preview_run_id, preview_source_event_id,
    )


async def _resolve_resolution(
    seeded: _Seeded,
    *,
    text: str = "确认",
    message_id: str = "msg-current",
    submission_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    channel: str | None = None,
    route: DeliveryRouteInput | None = None,
) -> DraftActionResolution:
    return await resolve_draft_action(
        lambda: seeded.factory,
        tenant_id=seeded.run.tenant_id,
        conversation_id=seeded.run.conversation_id,
        run_id=seeded.run.id if run_id is None else run_id,
        submission_id=seeded.submission_id if submission_id is None else submission_id,
        input_text=text,
        input_message_id=message_id,
        channel=route.channel if route is not None else channel,
        route=route,
    )


async def _resolve(
    seeded: _Seeded,
    *,
    text: str = "确认",
    message_id: str = "msg-current",
    submission_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    route: DeliveryRouteInput | None = None,
):
    return (
        await _resolve_resolution(
            seeded,
            text=text,
            message_id=message_id,
            submission_id=submission_id,
            run_id=run_id,
            route=route,
        )
    ).authorization


@pytest.mark.parametrize("answer", ["确认", "Confirm!"])
async def test_fresh_submission_binds_the_immediate_preview(async_tool_database, answer) -> None:
    seeded = await _seed(async_tool_database, persisted_text=answer)

    authorization = await _resolve(seeded, text=answer)

    assert authorization is not None
    assert authorization.action == "CONFIRM"
    assert authorization.draft_id == seeded.draft_id
    assert authorization.draft_hash == seeded.draft_hash
    assert authorization.confirmation_ref == "msg-current"
    assert authorization.preview_seq > 0


@pytest.mark.parametrize("answer", ["拒绝", "reject"])
async def test_reject_text_binds_the_same_preview(async_tool_database, answer) -> None:
    seeded = await _seed(async_tool_database, persisted_text=answer)

    authorization = await _resolve(seeded, text=answer)

    assert authorization is not None and authorization.action == "REJECT"
    assert authorization.draft_id == seeded.draft_id


async def test_resumed_submission_never_authorizes(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, resumed=True)

    assert await _resolve(seeded) is None


async def test_missing_run_created_fails_closed(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, include_start=False)

    assert await _resolve(seeded) is None


async def test_missing_preview_is_not_authorized(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, preview=False)

    assert await _resolve(seeded) is None


async def test_preview_before_an_intervening_user_message_still_binds(async_tool_database) -> None:
    """S-12：两次“确认”之间隔着记忆确认 Run，第二次仍绑定原预览。"""
    seeded = await _seed(async_tool_database, preview_before_previous=True)

    authorization = await _resolve(seeded)

    assert authorization is not None
    assert authorization.draft_id == seeded.draft_id


async def test_latest_preview_in_the_window_is_bound(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, second_preview=True)

    authorization = await _resolve(seeded)

    assert authorization is not None
    # 第二条预览仍是同一份 draft 数据；解析器选窗口内 seq 最大的一条。
    assert authorization.draft_id == seeded.draft_id


async def test_preview_from_the_current_run_is_not_bound(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)
    # 把窗口内预览改写成“当前 Run 自己写的”，授权必须拒绝。
    async with seeded.factory.begin() as session:
        await session.execute(
            sa.text(
                "UPDATE runtime.canonical_event SET run_id=:run WHERE tenant_id=:tenant"
                " AND conversation_id=:conversation AND event_type='ASSISTANT_MESSAGE'"
                " AND payload_json ? 'draft_id'"
            ),
            {
                "run": seeded.run.id,
                "tenant": seeded.run.tenant_id,
                "conversation": seeded.run.conversation_id,
            },
        )

    assert await _resolve(seeded) is None


async def test_persisted_text_must_match_the_admitted_message(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, persisted_text="可以")

    assert await _resolve(seeded, text="确认") is None


async def test_message_id_must_match_the_admitted_message(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)

    assert await _resolve(seeded, message_id="msg-other") is None


async def test_missing_submission_fails_closed(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)

    assert await _resolve(seeded, submission_id=uuid.uuid4()) is None


async def test_non_confirm_text_does_not_open_a_database_session() -> None:
    def no_session():
        pytest.fail("ordinary messages must not query Drafts")

    resolution = await resolve_draft_action(
        no_session, tenant_id="tenant", conversation_id=uuid.uuid4(), run_id=uuid.uuid4(),
        submission_id=uuid.uuid4(), input_text="你好", input_message_id="msg-current",
        channel="WECOM", route=None,
    )

    assert resolution.authorization is None


WECOM_ROUTE = DeliveryRouteInput(
    channel="WECOM", bot_id="bot-1", external_user_id="wx-user-1"
)


async def _seed_delivery(
    seeded: _Seeded,
    *,
    status: str,
    route: DeliveryRouteInput = WECOM_ROUTE,
    started_at: datetime = INGRESS - timedelta(seconds=5),
    finished_at: datetime = INGRESS - timedelta(seconds=3),
    preview_key: tuple[uuid.UUID, uuid.UUID] | None = None,
    delivered: bool = True,
) -> None:
    run_id, source = preview_key or (seeded.preview_run_id, seeded.preview_source_event_id)
    success = status in {"DELIVERED", "DEGRADED"}
    async with seeded.factory.begin() as session:
        row = MessageDelivery(
            tenant_id=seeded.run.tenant_id,
            owner_type="RUN",
            owner_id=run_id,
            message_key=run_message_key(run_id, source),
            kind="ASSISTANT",
            target_key=delivery_target_key(route),
            route_json=route.model_dump(mode="json"),
            payload_json={"text": "草稿预览"},
            status=status,
            attempt_count=int(status != "PENDING"),
            delivered_at=finished_at if success else None,
        )
        session.add(row)
        if status != "PENDING":
            await session.flush()
            session.add(MessageDeliveryAttempt(
                tenant_id=row.tenant_id,
                delivery_id=row.id,
                attempt_no=1,
                lease_epoch=1,
                status=status,
                started_at=started_at,
                finished_at=None if status == "DELIVERING" else finished_at,
                result_json={"delivered": delivered},
            ))


async def test_webchat_confirmation_needs_no_delivery_receipt(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)

    assert await _resolve(seeded) is not None


async def test_outbound_preview_without_a_receipt_is_not_authorized(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)

    resolution = await _resolve_resolution(seeded, route=WECOM_ROUTE)

    assert resolution.authorization is None
    assert resolution.preview_blocked is True


@pytest.mark.parametrize("status", ["PENDING", "DELIVERING", "UNKNOWN", "FAILED"])
async def test_outbound_preview_requires_a_successful_receipt(
    async_tool_database, status: str
) -> None:
    seeded = await _seed(async_tool_database)
    await _seed_delivery(seeded, status=status)

    resolution = await _resolve_resolution(seeded, route=WECOM_ROUTE)

    assert resolution.authorization is None
    assert resolution.preview_blocked is True


@pytest.mark.parametrize("status", ["DELIVERED", "DEGRADED"])
async def test_outbound_preview_with_a_successful_receipt_is_authorized(
    async_tool_database, status: str
) -> None:
    seeded = await _seed(async_tool_database)
    await _seed_delivery(seeded, status=status)

    resolution = await _resolve_resolution(seeded, route=WECOM_ROUTE)

    assert resolution.authorization is not None
    assert resolution.authorization.draft_id == seeded.draft_id
    assert resolution.preview_blocked is False


async def test_wecom_reject_binds_the_delivered_preview(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, persisted_text="拒绝")
    await _seed_delivery(seeded, status="DELIVERED")
    resolution = await _resolve_resolution(seeded, text="拒绝", route=WECOM_ROUTE)
    assert resolution.authorization is not None
    assert resolution.authorization.draft_id == seeded.draft_id
    assert resolution.authorization.action == "REJECT"


async def test_receipt_on_another_target_does_not_count(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)
    other = DeliveryRouteInput(
        channel="WECOM", bot_id="bot-1", external_user_id="wx-user-2"
    )
    await _seed_delivery(seeded, status="DELIVERED", route=other)

    resolution = await _resolve_resolution(seeded, route=WECOM_ROUTE)

    assert resolution.authorization is None
    assert resolution.preview_blocked is True


async def test_receipt_after_ingress_cannot_authorize_an_existing_reply(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)
    await _seed_delivery(seeded, status="DELIVERED", finished_at=INGRESS + timedelta(seconds=1))

    assert (await _resolve_resolution(seeded, route=WECOM_ROUTE)).preview_blocked


async def test_outbound_confirmation_needs_trusted_ingress_time(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, received_at=None)
    await _seed_delivery(seeded, status="DELIVERED")

    assert (await _resolve_resolution(seeded, route=WECOM_ROUTE)).preview_blocked


async def test_outbound_confirmation_needs_a_route(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)

    assert (await _resolve_resolution(seeded, channel="WECOM")).preview_blocked


async def test_degraded_without_delivery_does_not_authorize(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)
    await _seed_delivery(seeded, status="DEGRADED", delivered=False)

    assert (await _resolve_resolution(seeded, route=WECOM_ROUTE)).preview_blocked


@pytest.mark.parametrize(
    ("older_status", "start_offset", "finish_offset", "authorized"),
    [
        ("DELIVERED", -3, -2, True),
        ("DELIVERED", -3, 1, False),
        ("DELIVERED", -3, 0, False),
        ("DELIVERING", -3, 0, False),
        ("UNKNOWN", -3, 0, False),
        ("UNKNOWN", -3, -2, False),  # A timeout cannot prove it was sent before the new preview.
        ("DELIVERED", 6, 7, True),  # Started after the user replied.
    ],
)
async def test_outbound_preview_only_authorized_when_certain_it_appeared_last(
    async_tool_database, older_status: str, start_offset: int, finish_offset: int,
    authorized: bool,
) -> None:
    seeded = await _seed(async_tool_database, second_preview=True)
    new_run_id, new_source = uuid.uuid4(), uuid.uuid4()
    async with seeded.factory.begin() as session:
        latest = await session.scalar(
            sa.select(CanonicalEvent).where(
                CanonicalEvent.conversation_id == seeded.run.conversation_id,
                CanonicalEvent.event_type == "ASSISTANT_MESSAGE",
            ).order_by(CanonicalEvent.seq.desc()).limit(1)
        )
        latest.source_event_id = new_source
        latest.run_id = new_run_id
        latest.payload_json = {**latest.payload_json, "draft_id": str(uuid.uuid4())}
        latest_draft_id = uuid.UUID(latest.payload_json["draft_id"])
    started_at = INGRESS - timedelta(seconds=5)
    await _seed_delivery(
        seeded, status=older_status, started_at=started_at + timedelta(seconds=start_offset),
        finished_at=started_at + timedelta(seconds=finish_offset),
    )
    await _seed_delivery(seeded, status="DELIVERED", preview_key=(new_run_id, new_source))

    resolution = await _resolve_resolution(seeded, route=WECOM_ROUTE)

    if authorized:
        assert resolution.authorization is not None
        assert resolution.authorization.draft_id == latest_draft_id
    else:
        assert resolution.preview_blocked and resolution.authorization is None


async def _append_run(
    seeded: _Seeded,
    *,
    text: str,
    message_id: str,
    resumed: bool,
) -> tuple[uuid.UUID, uuid.UUID]:
    """同一个会话里再起一条 Run（第二条“确认”走新建 Run，而不是续跑）。"""
    run_id, submission_id = uuid.uuid4(), uuid.uuid4()
    async with seeded.factory.begin() as session:
        run = seeded.run
        # S-12：记忆确认的 Run 在第二次“确认”之前已经结束（同会话只允许一条活跃 Run）。
        await session.execute(
            sa.update(RunRecord)
            .where(RunRecord.id == run.id)
            .values(status="COMPLETED")
        )
        session.add(
            RunRecord(
                id=run_id,
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                user_id=run.user_id,
                agent_id=run.agent_id,
                status="CREATED",
                input_text=text,
                start_time=datetime.now(UTC),
                deadline_at=datetime.now(UTC) + timedelta(minutes=2),
                trace_id=uuid.uuid4().hex,
            )
        )
        writer = EventWriter(session)
        seq = await writer.append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run_id,
            event_type="USER_MESSAGE",
            payload={"message_id": message_id, "text": text},
        )
        session.add(
            RunSubmission(
                id=submission_id,
                tenant_id=run.tenant_id,
                actor_user_id=run.user_id,
                run_id=run_id,
                conversation_id=run.conversation_id,
                idempotency_key=uuid.uuid4().hex,
                endpoint="CREATE",
                request_fingerprint="fixture-second",
                first_seq=seq,
            )
        )
        await writer.append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run_id,
            submission_id=submission_id,
            event_type="RUN_CREATED",
            payload={"conversation_id": str(run.conversation_id), "resumed": resumed},
        )
    return run_id, submission_id


async def test_two_confirmations_bind_the_draft_only_on_the_second(async_tool_database) -> None:
    """S-12：第一次“确认”是记忆 Run 的续跑（不授权），第二次才确认 Draft。"""
    seeded = await _seed(async_tool_database, resumed=True)
    assert await _resolve(seeded) is None

    run_id, submission_id = await _append_run(
        seeded, text="确认", message_id="msg-second", resumed=False
    )
    resolution = await _resolve_resolution(
        seeded,
        run_id=run_id,
        submission_id=submission_id,
        message_id="msg-second",
    )

    assert resolution.authorization is not None
    assert resolution.authorization.draft_id == seeded.draft_id
    assert resolution.authorization.confirmation_ref == "msg-second"
