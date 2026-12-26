"""TASK-002: read-only, token-bounded history assembly (real PostgreSQL)."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from muad_agent_core.context.plan import MessageOrigin
from muad_agent_runtime.application import context_builder
from muad_agent_runtime.application.context_builder import DbBackedContextBuilder
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Conversation

from agent_runtime.conftest import TenantContext
from agent_runtime.test_clock_and_checkpoint_folding import _capture_sql


async def _seed(
    tenant: TenantContext,
    *,
    rounds: int,
    current_message_id: str | None = None,
    unconsumed_run_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, int | None]:
    conversation = Conversation(
        id=uuid.uuid4(),
        tenant_id=tenant.tenant_id,
        user_id=tenant.platform_user_id,
        agent_id=tenant.agent_id,
        last_seq=0,
    )
    run_id = uuid.uuid4()
    current_seq: int | None = None
    async with get_session_factory()() as session:
        session.add(conversation)
        await session.flush()
        writer = EventWriter(session)
        for index in range(rounds):
            await writer.append(
                tenant_id=tenant.tenant_id,
                conversation_id=conversation.id,
                run_id=run_id,
                event_type="USER_MESSAGE",
                payload={"text": f"第 {index} 条用户目标", "message_id": f"m-{index}"},
            )
            await writer.append(
                tenant_id=tenant.tenant_id,
                conversation_id=conversation.id,
                run_id=run_id,
                event_type="ASSISTANT_MESSAGE",
                payload={"text": f"第 {index} 条回答"},
            )
        if current_message_id is not None:
            current_seq = await writer.append(
                tenant_id=tenant.tenant_id,
                conversation_id=conversation.id,
                run_id=run_id,
                event_type="USER_MESSAGE",
                payload={"text": "当前问题", "message_id": current_message_id},
            )
        if unconsumed_run_id is not None:
            await writer.append(
                tenant_id=tenant.tenant_id,
                conversation_id=conversation.id,
                run_id=unconsumed_run_id,
                event_type="TOOL_TASK_ACCEPTED",
                payload={"text": "未消费的外部结果"},
            )
        await session.commit()
    return conversation.id, current_seq


@pytest.mark.asyncio
async def test_retention_keeps_head_tail_and_excludes_current_input_from_material(
    tenant: TenantContext, database_guard: None
) -> None:
    current_message_id = "current-message"
    conversation_id, current_seq = await _seed(
        tenant, rounds=60, current_message_id=current_message_id
    )
    loaded = await DbBackedContextBuilder(session_factory=get_session_factory).load_history(
        tenant_id=tenant.tenant_id,
        conversation_id=conversation_id,
        user_id=None,
        budget_tokens=300,
        current_message_id=current_message_id,
    )

    contents = [str(message.content) for message in loaded.messages]
    assert contents[0] == "第 0 条用户目标", "头部锚点必须保留首个用户目标"
    assert contents[-1] == "当前问题", "当前输入仍在尾部"
    assert current_seq is not None
    assert loaded.material_scan_end_seq < current_seq, "当前输入不得进入材料区间"
    assert loaded.head_end_seq is not None
    assert loaded.earlier_records is not None and loaded.earlier_records > 0

    from muad_agent_core.context.compactor import fit_history
    from muad_agent_core.context.plan import RunInput, plan_context, render_context

    plan = plan_context(
        loaded.messages, run_input=RunInput(current_message_id, "当前问题"),
        head_end_seq=loaded.head_end_seq, earlier_records=loaded.earlier_records,
    )
    compacted, _ = fit_history(plan, budget_tokens=1)
    visible = [message.content for message in render_context(compacted)]
    assert visible.count("第 59 条用户目标") == 1
    assert visible.count("第 59 条回答") == 1
    assert visible[-1] == "当前问题"


@pytest.mark.asyncio
async def test_previous_exchange_projects_tool_results_within_budget(
    tenant: TenantContext, database_guard: None
) -> None:
    conversation = Conversation(
        id=uuid.uuid4(),
        tenant_id=tenant.tenant_id,
        user_id=tenant.platform_user_id,
        agent_id=tenant.agent_id,
        last_seq=0,
    )
    run_id = uuid.uuid4()
    async with get_session_factory()() as session:
        session.add(conversation)
        await session.flush()
        writer = EventWriter(session)
        await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            run_id=run_id,
            event_type="USER_MESSAGE",
            payload={"text": "查客户资产", "message_id": "previous"},
        )
        await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            run_id=run_id,
            event_type="ASSISTANT_TURN",
            payload={
                "text": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "name": "execute",
                        "registry_name": "execute",
                        "arguments": {"target": "skill", "skill_key": "asset"},
                    }
                ],
            },
        )
        await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            run_id=run_id,
            event_type="TOOL_CALL",
            payload={
                "state": "COMPLETED",
                "tool_call_id": "call-1",
                "tool_name": "execute",
                "status": "OK",
                "preview": "asset-ip-result",
            },
        )
        await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            run_id=run_id,
            event_type="ASSISTANT_MESSAGE",
            payload={"text": "上一轮结果"},
        )
        await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            run_id=run_id,
            event_type="USER_MESSAGE",
            payload={"text": "继续", "message_id": "current"},
        )
        await session.commit()

    loaded = await DbBackedContextBuilder(session_factory=get_session_factory).load_history(
        tenant_id=tenant.tenant_id,
        conversation_id=conversation.id,
        user_id=None,
        budget_tokens=10_000,
        current_message_id="current",
    )

    contents = [str(message.content) for message in loaded.messages]
    assert "asset-ip-result" in contents
    assert "上一轮结果" in contents
    assert loaded.messages[0].origin == MessageOrigin.PREVIOUS_EXCHANGE


@pytest.mark.asyncio
async def test_full_history_is_loaded_without_trimming(
    tenant: TenantContext, database_guard: None
) -> None:
    conversation_id, _ = await _seed(tenant, rounds=6)
    loaded = await DbBackedContextBuilder(session_factory=get_session_factory).load_history(
        tenant_id=tenant.tenant_id,
        conversation_id=conversation_id,
        user_id=None,
        budget_tokens=100_000,
    )

    assert len(loaded.messages) == 12
    assert loaded.earlier_records == 0
    assert loaded.material_scan_end_seq == 12
    assert loaded.head_end_seq == 2


@pytest.mark.asyncio
async def test_unconsumed_run_events_do_not_enter_material_or_gap(
    tenant: TenantContext, database_guard: None
) -> None:
    unconsumed_run_id = uuid.uuid4()
    conversation_id, _ = await _seed(
        tenant, rounds=30, unconsumed_run_id=unconsumed_run_id
    )
    loaded = await DbBackedContextBuilder(session_factory=get_session_factory).load_history(
        tenant_id=tenant.tenant_id,
        conversation_id=conversation_id,
        user_id=None,
        budget_tokens=20_000,
        unconsumed_run_id=unconsumed_run_id,
        consumed_event_seq=0,
    )

    joined = "\n".join(str(message.content) for message in loaded.messages)
    assert "未消费的外部结果" not in joined
    assert all("External tool data" not in str(message.content) for message in loaded.messages)


@pytest.mark.integration
async def test_first_input_reads_owner_and_summary_then_only_one_history_page(tenant: TenantContext) -> None:
    pending = uuid.uuid4()
    conversation_id, current = await _seed(
        tenant, rounds=0, current_message_id="current", unconsumed_run_id=pending,
    )
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    with _capture_sql(get_engine()) as sql:
        loaded = await builder.load_history(
            tenant_id=tenant.tenant_id, conversation_id=conversation_id, user_id=tenant.platform_user_id,
            budget_tokens=1000, current_message_id="current", unconsumed_run_id=pending,
        )
    assert [message.source_event_seq for message in loaded.messages] == [current]
    assert loaded.head_end_seq is None and loaded.material_scan_end_seq == 0 and loaded.earlier_records == 0
    assert len(sql) == 2
    assert "runtime.conversation" in sql[0] and "runtime.canonical_event" in sql[0]
    assert "runtime.canonical_event" in sql[1]


@pytest.mark.integration
async def test_owned_history_stops_at_missing_or_deleted_conversation(tenant: TenantContext) -> None:
    conversation_id, _ = await _seed(tenant, rounds=1)
    builder = DbBackedContextBuilder(session_factory=get_session_factory)

    async def check_denied(tenant_id: str, user_id: uuid.UUID) -> None:
        with _capture_sql(get_engine()) as sql:
            loaded = await builder.load_history(
                tenant_id=tenant_id, conversation_id=conversation_id, user_id=user_id, budget_tokens=1000,
            )
        assert not loaded.messages and len(sql) == 1

    await check_denied(tenant.tenant_id, uuid.uuid4())
    await check_denied(str(uuid.uuid4()), tenant.platform_user_id)
    async with get_session_factory().begin() as session:
        await session.execute(sa.update(Conversation).where(
            Conversation.tenant_id == tenant.tenant_id, Conversation.id == conversation_id,
        ).values(is_deleted=True))
    await check_denied(tenant.tenant_id, tenant.platform_user_id)


@pytest.mark.integration
async def test_head_anchor_uses_first_raw_page_before_excluding_input(tenant: TenantContext) -> None:
    conversation_id, _ = await _seed(tenant, rounds=2)
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    with patch.object(context_builder, "READ_PAGE_SIZE", 2):
        loaded = await builder.load_history(
            tenant_id=tenant.tenant_id, conversation_id=conversation_id, user_id=None,
            budget_tokens=10_000, current_message_id="m-0", through_seq=3,
        )
    assert loaded.head_end_seq is None
    assert loaded.material_scan_end_seq == 3
    assert [message.source_event_seq for message in loaded.messages] == [1, 2, 3]
