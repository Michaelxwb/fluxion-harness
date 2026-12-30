"""One durable question delivery, wake hints and pre-send validity checks."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from muad_agent_runtime.application.human_question import _question_with_options
from muad_agent_runtime.application.message_delivery import (
    MESSAGE_KIND_HUMAN_QUESTION,
    MessageDeliveryPayload,
    enqueue_message_delivery,
)
from muad_agent_runtime.application.message_delivery_pump import (
    DeliveryPumpPolicy,
    MessageDeliveryIntent,
    MessageDeliveryPump,
)
from muad_agent_runtime.application.message_delivery_wake import message_delivery_wake_hub
from muad_agent_runtime.infrastructure.models.runtime import (
    MessageDelivery,
    RunInterrupt,
    RunRecord,
)
from muad_agent_tools.runtime.questions import parse_options
from muad_api.activity_messages import activity_messages
from muad_contracts import DeliveryRouteInput, delivery_target_key
from muad_message_delivery import run_message_key, run_waiting_message_key
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.async_tool_submissions import seed_submission

ROUTE = DeliveryRouteInput(
    channel="WECOM",
    bot_id="bot-1",
    external_conversation_id="ext-1",
    external_user_id="user-1",
)
CHANNEL = {
    "type": "WECOM",
    "entry_id": str(uuid.uuid4()),
    "bot_id": "bot-1",
    "external_conversation_id": "ext-1",
    "external_user_id": "user-1",
}


def _policy() -> DeliveryPumpPolicy:
    return DeliveryPumpPolicy(
        concurrency=1,
        timeout_sec=1.0,
        lease_sec=30,
        poll_sec=30.0,
        batch_size=1,
        retry_base_sec=1.0,
        retry_cap_sec=2.0,
        max_attempts=1,
    )


def test_question_text_is_numbered_and_has_no_raw_option_ids() -> None:
    text = _question_with_options(
        "选择任务方式",
        [{"id": "internal-id-1", "name": "一次性任务"}, {"id": "internal-id-2", "name": "长任务"}],
        multi_select=False,
        locale="zh-CN",
    )

    assert "1. 一次性任务" in text
    assert "2. 长任务" in text
    assert "internal-id-1" not in text
    assert "回复编号或选项内容" in text
    assert "/stop" in text


def test_rendering_adds_positions_without_rewriting_answer_labels() -> None:
    parsed = parse_options(
        [
            {"id": "1", "label": "1."},
            {"id": "2", "label": "2、创建后台任务"},
            {"id": "3", "label": "1.1 版本"},
        ]
    )
    assert [item["label"] for item in parsed] == [
        "1.",
        "2、创建后台任务",
        "1.1 版本",
    ]
    text = _question_with_options(
        "这个后台任务你想用哪种方式？请回复编号（1 / 2 / 3）",
        [{"id": item["id"], "name": item["label"]} for item in parsed],
        multi_select=False,
        locale="zh-CN",
    )
    assert "1. 1." in text
    assert "2. 2、创建后台任务" in text
    assert "3. 1.1 版本" in text


def test_activity_copy_comes_from_the_catalog() -> None:
    assert "上一条还在处理" in activity_messages("zh-CN").fixed("run_busy_new_message")
    assert "Previous message still processing" in activity_messages("en-US").fixed(
        "run_busy_new_message"
    )
    assert "Pending memory" in activity_messages("en-US").fixed(
        "memory_confirm_header", proposal_id="proposal-1"
    )


async def test_same_waiting_interrupt_enqueues_one_delivery(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    context, run, _ = await _seed(factory)
    interrupt_id = uuid.uuid4()
    message_key = run_waiting_message_key(run.id, interrupt_id)
    payload = MessageDeliveryPayload(text="问题\n\n1. A\n\n/stop")
    async with factory.begin() as session:
        first = await enqueue_message_delivery(
            session,
            tenant_id=run.tenant_id,
            owner_type="RUN",
            owner_id=run.id,
            message_key=message_key,
            kind=MESSAGE_KIND_HUMAN_QUESTION,
            target_key=delivery_target_key(ROUTE),
            route=ROUTE,
            payload=payload,
        )
        second = await enqueue_message_delivery(
            session,
            tenant_id=run.tenant_id,
            owner_type="RUN",
            owner_id=run.id,
            message_key=message_key,
            kind=MESSAGE_KIND_HUMAN_QUESTION,
            target_key=delivery_target_key(ROUTE),
            route=ROUTE,
            payload=payload,
        )
    assert first.id == second.id
    async with factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(MessageDelivery).where(
                MessageDelivery.tenant_id == run.tenant_id,
                MessageDelivery.message_key == message_key,
            )
        )
    assert count == 1


async def test_commit_wakes_the_delivery_pump(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    context, run, _ = await _seed(factory)
    wake = message_delivery_wake_hub().register()
    wake.clear()
    async with factory.begin() as session:
        await enqueue_message_delivery(
            session,
            tenant_id=run.tenant_id,
            owner_type="RUN",
            owner_id=run.id,
            message_key=run_waiting_message_key(run.id, uuid.uuid4()),
            kind=MESSAGE_KIND_HUMAN_QUESTION,
            target_key=delivery_target_key(ROUTE),
            route=ROUTE,
            payload=MessageDeliveryPayload(text="问题"),
        )
    assert wake.is_set()


async def test_closed_or_expired_question_is_not_sent(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    context, run, _ = await _seed(factory)
    interrupt_id = uuid.uuid4()
    async with factory.begin() as session:
        interrupt = RunInterrupt(
            id=interrupt_id,
            tenant_id=run.tenant_id,
            run_id=run.id,
            conversation_id=run.conversation_id,
            interrupt_type="HUMAN_INPUT",
            prompt_text="问题",
            options_json=[],
            status="WAITING",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        session.add(interrupt)
        row = await session.get(RunRecord, run.id)
        assert row is not None
        row.status = "WAITING_INPUT"
        row.deadline_at = datetime.now(UTC) + timedelta(minutes=5)

    pump = MessageDeliveryPump(lambda: factory, None, None, _policy())  # type: ignore[arg-type]
    intent = MessageDeliveryIntent(
        delivery_id=uuid.uuid4(),
        tenant_id=run.tenant_id,
        message_key=run_waiting_message_key(run.id, interrupt_id),
        target_key=delivery_target_key(ROUTE),
        kind=MESSAGE_KIND_HUMAN_QUESTION,
        owner_type="RUN",
        owner_id=run.id,
        route=ROUTE,
        payload=MessageDeliveryPayload(text="问题"),
        attempt=0,
        message_id=None,
        agent_id=run.agent_id,
        platform_user_id=run.user_id,
    )
    assert await pump._human_question_open(intent) is True

    async with factory.begin() as session:
        row = await session.get(RunRecord, run.id)
        assert row is not None
        row.cancel_requested = True
    assert await pump._human_question_open(intent) is False

    async with factory.begin() as session:
        row = await session.get(RunRecord, run.id)
        assert row is not None
        row.cancel_requested = False
        interrupt = await session.get(RunInterrupt, interrupt_id)
        assert interrupt is not None
        interrupt.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert await pump._human_question_open(intent) is False


async def test_clarify_prompt_payload_finds_the_same_waiting_interrupt(
    async_tool_database,
) -> None:
    """指引消息一行一提示，同时按冻结的中断身份复核它仍在等待。"""
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    _context, run, _ = await _seed(factory)
    interrupt_id = uuid.uuid4()
    async with factory.begin() as session:
        session.add(
            RunInterrupt(
                id=interrupt_id,
                tenant_id=run.tenant_id,
                run_id=run.id,
                conversation_id=run.conversation_id,
                interrupt_type="MEMORY_CONFIRMATION",
                prompt_text="确认记忆",
                options_json=[],
                status="WAITING",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        row = await session.get(RunRecord, run.id)
        assert row is not None
        row.status = "WAITING_INPUT"
        row.deadline_at = datetime.now(UTC) + timedelta(minutes=5)

    pump = MessageDeliveryPump(lambda: factory, None, None, _policy())  # type: ignore[arg-type]
    prompt_id = uuid.uuid4()
    intent = MessageDeliveryIntent(
        delivery_id=uuid.uuid4(),
        tenant_id=run.tenant_id,
        message_key=run_message_key(run.id, prompt_id),
        target_key=delivery_target_key(ROUTE),
        kind=MESSAGE_KIND_HUMAN_QUESTION,
        owner_type="RUN",
        owner_id=run.id,
        route=ROUTE,
        payload=MessageDeliveryPayload(
            text="请回复确认或拒绝", interrupt_id=str(interrupt_id)
        ),
        attempt=0,
        message_id="inbound-1",
        agent_id=run.agent_id,
        platform_user_id=run.user_id,
    )
    assert await pump._human_question_open(intent) is True
    assert run_message_key(run.id, prompt_id) != run_waiting_message_key(
        run.id, interrupt_id
    )

    async with factory.begin() as session:
        interrupt = await session.get(RunInterrupt, interrupt_id)
        assert interrupt is not None
        interrupt.status = "RESOLVED"
    assert await pump._human_question_open(intent) is False


async def _seed(factory):
    context, _skill, run = await seed_submission(factory)
    async with factory.begin() as session:
        row = await session.get(RunRecord, run.id)
        assert row is not None
        row.status = "WAITING_INPUT"
        row.channel_json = CHANNEL
    return context, run, None
