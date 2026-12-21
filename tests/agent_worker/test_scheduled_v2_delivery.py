"""调度 v2 的外发登记：终态与问题只写 outbox，站内流走 Runtime 收件箱。

不得 mock 的真实边界：真实 PostgreSQL（唯一键、Schedule/Execution/Revision 行）与真实
终态事务；外部发送由 Runtime 泵负责，本文件只断言 Worker 冻结的事实。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from muad_agent_worker.application.delivery_routes import upsert_delivery_route
from muad_agent_worker.application.task_message_outbox import (
    enqueue_human_question_outbox,
)
from muad_agent_worker.application.terminal_tasks import TerminalChange, write_terminal
from muad_agent_worker.infrastructure.models.task import (
    TaskDelivery,
    TaskExecution,
    TaskHumanInteraction,
    TaskMessageOutbox,
    TaskSchedule,
    TaskScheduleRevision,
)
from muad_console_platform.infrastructure.models.channel import BotAccount, ChannelIdentity
from muad_console_platform.infrastructure.models.control import AgentDefinition, ModelDefinition, PlatformUser
from muad_contracts import (
    DeliveryRouteInput,
    HumanInteractionStatus,
    TerminalStatus,
    delivery_target_key,
)
from muad_message_delivery import human_question_key
from sqlalchemy import select

from agent_worker.conftest import TenantContext
from agent_worker.helpers import persist_task, sample_route

TZ = "Asia/Shanghai"


async def _route(
    tenant: TenantContext, route: DeliveryRouteInput | None = None
) -> uuid.UUID:
    async with tenant.session_factory() as session, session.begin():
        return await upsert_delivery_route(
            session,
            tenant_id=tenant.tenant_id,
            platform_user_id=uuid.uuid4(),
            route=route or sample_route(),
        )


async def seed_schedule(
    tenant: TenantContext,
    *,
    intent: str = "PUSH",
    route_id: uuid.UUID | None = None,
    name: str = "A 客户周报",
) -> tuple[TaskSchedule, TaskScheduleRevision]:
    owner, agent = uuid.uuid4(), uuid.uuid4()
    async with tenant.session_factory() as session, session.begin():
        schedule = TaskSchedule(
            id=uuid.uuid4(),
            tenant_id=tenant.tenant_id,
            owner_user_id=owner,
            agent_id=agent,
            name=name,
            status="ACTIVE",
            config_version=1,
            next_fire_at=datetime.now(UTC) + timedelta(days=1),
            created_by=owner,
        )
        session.add(schedule)
        await session.flush()
        revision = TaskScheduleRevision(
            id=uuid.uuid4(),
            tenant_id=tenant.tenant_id,
            schedule_id=schedule.id,
            revision_no=1,
            mode="REMINDER",
            instruction_raw="每天 9 点提醒我",
            normalized_goal="提醒",
            recurrence_kind="CRON",
            cron_expr="0 9 * * *",
            timezone=TZ,
            payload_kind="REMINDER",
            payload_json={"kind": "REMINDER", "text": "开会"},
            delivery_intent=intent,
            delivery_route_id=route_id,
            created_by=owner,
        )
        session.add(revision)
        await session.flush()
        schedule.current_revision_id = revision.id
    return schedule, revision


async def scheduled_execution(
    tenant: TenantContext,
    schedule: TaskSchedule,
    revision: TaskScheduleRevision,
    **overrides: Any,
) -> TaskExecution:
    return await persist_task(
        tenant,
        schedule_id=schedule.id,
        schedule_revision_id=revision.id,
        trigger_type="SCHEDULED",
        input_json={"kind": "REMINDER", "mode": "REMINDER", "text": "开会"},
        **overrides,
    )


async def finish(
    tenant: TenantContext,
    execution: TaskExecution,
    *,
    status: TerminalStatus = TerminalStatus.COMPLETED,
    result: dict[str, Any] | None = None,
) -> bool:
    async with tenant.session_factory() as session, session.begin():
        row = await session.get(TaskExecution, execution.id)
        assert row is not None
        return await write_terminal(
            session,
            row,
            TerminalChange(status=status, result=result),
            datetime.now(UTC),
        )


async def _outbox(tenant: TenantContext, execution_id: uuid.UUID) -> list[TaskMessageOutbox]:
    async with tenant.session_factory() as session:
        return list(
            await session.scalars(
                select(TaskMessageOutbox).where(
                    TaskMessageOutbox.tenant_id == tenant.tenant_id,
                    TaskMessageOutbox.task_id == execution_id,
                )
            )
        )


async def _deliveries(tenant: TenantContext, execution_id: uuid.UUID) -> list[TaskDelivery]:
    async with tenant.session_factory() as session:
        return list(
            await session.scalars(
                select(TaskDelivery).where(TaskDelivery.execution_id == execution_id)
            )
        )


async def test_scheduled_text_terminal_freezes_one_target_outbox(
    tenant: TenantContext,
) -> None:
    route_id = await _route(tenant)
    schedule, revision = await seed_schedule(tenant, route_id=route_id)
    execution = await scheduled_execution(
        tenant, schedule, revision, status="RUNNING"
    )

    assert await finish(
        tenant, execution, result={"summary": "本周新增 3 位客户"}
    ) is True

    rows = await _outbox(tenant, execution.id)
    assert len(rows) == 1
    assert rows[0].status == "PENDING"
    assert rows[0].message_key == f"execution:{execution.id}:final"
    assert rows[0].payload_json["text"] == "本周新增 3 位客户"
    assert rows[0].target_key == delivery_target_key(sample_route())
    assert await _deliveries(tenant, execution.id) == []


async def test_scheduled_none_never_writes_outbox(tenant: TenantContext) -> None:
    schedule, revision = await seed_schedule(tenant, intent="NONE", route_id=None)
    execution = await scheduled_execution(tenant, schedule, revision, status="RUNNING")

    assert await finish(tenant, execution) is True

    assert await _outbox(tenant, execution.id) == []
    assert await _deliveries(tenant, execution.id) == []


async def test_scheduled_failure_freezes_prepare_fact(tenant: TenantContext) -> None:
    route_id = await _route(tenant)
    schedule, revision = await seed_schedule(tenant, route_id=route_id)
    execution = await scheduled_execution(tenant, schedule, revision, status="RUNNING")

    assert await finish(tenant, execution, status=TerminalStatus.FAILED) is True

    rows = await _outbox(tenant, execution.id)
    assert [(row.kind, row.status) for row in rows] == [("TASK_RESULT", "PREPARING")]


async def test_question_registration_uses_human_key_and_original_target(
    tenant: TenantContext,
) -> None:
    route_id = await _route(tenant)
    schedule, revision = await seed_schedule(tenant, route_id=route_id)
    execution = await scheduled_execution(
        tenant, schedule, revision, status="WAITING_HUMAN"
    )
    async with tenant.session_factory() as session, session.begin():
        interaction = TaskHumanInteraction(
            id=uuid.uuid4(),
            tenant_id=tenant.tenant_id,
            execution_id=execution.id,
            owner_user_id=execution.actor_user_id,
            agent_id=execution.agent_id,
            interaction_type="AGENTIC",
            status=str(HumanInteractionStatus.OPEN),
            question="请选择客户 A 还是 B",
            deadline_at=datetime.now(UTC) + timedelta(hours=1),
        )
        session.add(interaction)

    async with tenant.session_factory() as session, session.begin():
        assert await enqueue_human_question_outbox(
            session, execution, interaction, datetime.now(UTC)
        )
    async with tenant.session_factory() as session, session.begin():
        assert await enqueue_human_question_outbox(
            session, execution, interaction, datetime.now(UTC)
        )

    rows = await _outbox(tenant, execution.id)
    assert len(rows) == 1
    assert rows[0].kind == "HUMAN_QUESTION"
    assert rows[0].message_key == human_question_key(interaction.id)
    assert rows[0].status == "PREPARING"
    assert rows[0].target_key == delivery_target_key(sample_route())


async def test_webchat_question_never_creates_external_outbox(
    tenant: TenantContext,
) -> None:
    webchat = DeliveryRouteInput(
        channel="WEBCHAT", bot_id="web", external_user_id="web-user"
    )
    route_id = await _route(tenant, webchat)
    schedule, revision = await seed_schedule(tenant, route_id=route_id)
    execution = await scheduled_execution(
        tenant, schedule, revision, status="WAITING_HUMAN"
    )
    async with tenant.session_factory() as session, session.begin():
        interaction = TaskHumanInteraction(
            id=uuid.uuid4(),
            tenant_id=tenant.tenant_id,
            execution_id=execution.id,
            owner_user_id=execution.actor_user_id,
            agent_id=execution.agent_id,
            interaction_type="AGENTIC",
            status=str(HumanInteractionStatus.OPEN),
            question="请选择客户 A 还是 B",
            deadline_at=datetime.now(UTC) + timedelta(hours=1),
        )
        session.add(interaction)
        await session.flush()

    async with tenant.session_factory() as session, session.begin():
        assert await enqueue_human_question_outbox(
            session, execution, interaction, datetime.now(UTC)
        ) is False

    assert await _outbox(tenant, execution.id) == []


async def _bind_wecom(tenant: TenantContext, schedule: TaskSchedule) -> uuid.UUID:
    """真实的租户、用户、Agent、机器人绑定和投递路由。"""
    label = uuid.uuid4().hex
    bot_id = f"test-bot-{label}"
    async with tenant.session_factory() as session, session.begin():
        model = ModelDefinition(
            tenant_id=tenant.tenant_id, key=label, name=label, model_id="model"
        )
        session.add(model)
        session.add(
            PlatformUser(
                id=schedule.owner_user_id,
                tenant_id=tenant.tenant_id,
                user_code=label,
                display_name=label,
            )
        )
        await session.flush()
        session.add(
            AgentDefinition(
                id=schedule.agent_id,
                tenant_id=tenant.tenant_id,
                key=label,
                name=label,
                instructions="",
                model_id=model.id,
            )
        )
        await session.flush()
        bot = BotAccount(
            tenant_id=tenant.tenant_id,
            channel="WECOM",
            name=label,
            bot_id=bot_id,
            agent_id=schedule.agent_id,
        )
        session.add(bot)
        await session.flush()
        session.add(
            ChannelIdentity(
                tenant_id=tenant.tenant_id,
                channel="WECOM",
                identity_key=label,
                external_user_id=label,
                bot_account_id=bot.id,
                platform_user_id=schedule.owner_user_id,
            )
        )
        return await upsert_delivery_route(
            session,
            tenant_id=tenant.tenant_id,
            platform_user_id=schedule.owner_user_id,
            route=DeliveryRouteInput(
                channel="WECOM", bot_id=bot_id, external_user_id=label
            ),
        )
