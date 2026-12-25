"""Cancellation/interruption history facts (real PostgreSQL)."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.context_builder import DbBackedContextBuilder
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent, Conversation

from agent_runtime.conftest import TenantContext


async def _conversation(tenant: TenantContext, run_id: uuid.UUID) -> uuid.UUID:
    conversation = Conversation(
        id=uuid.uuid4(),
        tenant_id=tenant.tenant_id,
        user_id=tenant.platform_user_id,
        agent_id=tenant.agent_id,
        last_seq=0,
    )
    async with get_session_factory()() as session:
        session.add(conversation)
        await session.commit()
    return conversation.id


async def _append(
    tenant: TenantContext,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    event_type: str,
    payload: dict[str, object],
) -> int:
    async with get_session_factory()() as session:
        writer = EventWriter(session)
        seq = await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation_id,
            run_id=run_id,
            event_type=event_type,
            payload=payload,
        )
        await session.commit()
    return seq


async def _load(tenant: TenantContext, conversation_id: uuid.UUID):
    return await DbBackedContextBuilder(session_factory=get_session_factory).load_history(
        tenant_id=tenant.tenant_id,
        conversation_id=conversation_id,
        user_id=None,
        budget_tokens=50_000,
    )


def _tool_pairs(messages) -> tuple[dict[str, object], dict[str, str]]:
    assistants = [message for message in messages if message.tool_calls]
    assistant_calls = {
        call.id for message in assistants for call in message.tool_calls
    }
    tools = {
        message.tool_call_id: str(message.content)
        for message in messages
        if message.role.value == "tool"
    }
    return assistant_calls, tools


@pytest.mark.asyncio
async def test_cancelled_incomplete_tool_call_gets_unknown_synthetic_fact(
    tenant: TenantContext, database_guard: None
) -> None:
    run_id = uuid.uuid4()
    conversation_id = await _conversation(tenant, run_id)
    await _append(
        tenant, conversation_id, run_id, "USER_MESSAGE",
        {"text": "执行全量查询", "message_id": "m1"},
    )
    await _append(
        tenant, conversation_id, run_id, "ASSISTANT_TURN",
        {
            "text": "",
            "tool_calls": [
                {"id": "call-done", "name": "execute", "registry_name": "execute"},
                {"id": "call-review", "name": "execute", "registry_name": "execute"},
                {"id": "call-pending", "name": "execute", "registry_name": "execute"},
            ],
        },
    )
    for call_id in ("call-done", "call-review"):
        await _append(
            tenant, conversation_id, run_id, "TOOL_CALL",
            {"state": "COMPLETED", "tool_call_id": call_id, "preview": "awaiting-review",
             "outcome": {"error_code": "COMMAND_REVIEW_PENDING"}},
        )
    await _append(
        tenant, conversation_id, run_id, "TOOL_CALL",
        {"state": "COMPLETED", "tool_call_id": "call-done", "preview": "done-result"},
    )
    await _append(tenant, conversation_id, run_id, "CANCEL", {"reason": "cancelled"})
    await _append(
        tenant, conversation_id, run_id, "RUN_COMPLETED",
        {"status": "CANCELLED", "final_text": "", "reason": "cancelled"},
    )

    loaded = await _load(tenant, conversation_id)
    assistant_calls, tools = _tool_pairs(loaded.messages)
    assert assistant_calls == {"call-done", "call-review", "call-pending"}
    assert tools["call-review"] == "awaiting-review"
    assert set(tools) == assistant_calls, "assistant tool_calls and TOOL messages stay paired"
    assert tools["call-done"] == "done-result"
    synthetic = tools["call-pending"]
    assert "工具调用未完成" in synthetic
    assert "结果未知" in synthetic
    assert "用户已取消" in synthetic
    assert "用户已停止" in synthetic
    assert "不得自动恢复" in synthetic


@pytest.mark.asyncio
async def test_run_failed_without_cancel_marks_interrupted_unknown_not_cancelled(
    tenant: TenantContext, database_guard: None
) -> None:
    run_id = uuid.uuid4()
    conversation_id = await _conversation(tenant, run_id)
    await _append(
        tenant, conversation_id, run_id, "USER_MESSAGE",
        {"text": "跑脚本", "message_id": "m1"},
    )
    await _append(
        tenant, conversation_id, run_id, "ASSISTANT_TURN",
        {
            "text": "",
            "tool_calls": [
                {"id": "call-1", "name": "execute", "registry_name": "execute"}
            ],
        },
    )
    await _append(
        tenant, conversation_id, run_id, "RUN_FAILED",
        {"status": "FAILED", "error_code": "RUN_ABANDONED"},
    )

    loaded = await _load(tenant, conversation_id)
    assistant_calls, tools = _tool_pairs(loaded.messages)
    assert assistant_calls == {"call-1"}
    assert set(tools) == {"call-1"}
    assert "执行中断" in tools["call-1"]
    assert "结果未知" in tools["call-1"]
    assert "用户已取消" not in tools["call-1"]

    async with get_session_factory()() as session:
        cancel_count = await session.scalar(
            sa.select(sa.func.count())
            .select_from(CanonicalEvent)
            .where(
                CanonicalEvent.conversation_id == conversation_id,
                CanonicalEvent.event_type == "CANCEL",
            )
        )
    assert cancel_count == 0, "interruption fact must not fabricate a CANCEL event"


@pytest.mark.asyncio
async def test_async_in_flight_and_late_result_are_not_treated_as_cancelled(
    tenant: TenantContext, database_guard: None
) -> None:
    run_id = uuid.uuid4()
    conversation_id = await _conversation(tenant, run_id)
    await _append(
        tenant, conversation_id, run_id, "USER_MESSAGE",
        {"text": "后台跑", "message_id": "m1"},
    )
    await _append(
        tenant, conversation_id, run_id, "ASSISTANT_TURN",
        {
            "text": "",
            "tool_calls": [
                {"id": "call-async", "name": "execute", "registry_name": "execute"}
            ],
        },
    )
    await _append(
        tenant, conversation_id, run_id, "TOOL_TASK_ACCEPTED",
        {"source_tool_call_id": "call-async", "task_id": "task-1", "text": "accepted"},
    )
    loaded = await _load(tenant, conversation_id)
    joined = "\n".join(str(message.content) for message in loaded.messages)
    assert "工具调用未完成" not in joined
    assert "用户已取消" not in joined
    assert "External tool data" in joined

    late_run = uuid.uuid4()
    await _append(
        tenant, conversation_id, late_run, "USER_MESSAGE",
        {"text": "后续", "message_id": "m2"},
    )
    await _append(
        tenant, conversation_id, late_run, "ASSISTANT_TURN",
        {
            "text": "",
            "tool_calls": [
                {"id": "call-late", "name": "execute", "registry_name": "execute"}
            ],
        },
    )
    await _append(
        tenant, conversation_id, late_run, "CANCEL", {"reason": "cancelled"}
    )
    await _append(
        tenant, conversation_id, late_run, "TOOL_CALL",
        {"state": "COMPLETED", "tool_call_id": "call-late", "preview": "late-result"},
    )

    loaded = await _load(tenant, conversation_id)
    _, tools = _tool_pairs(loaded.messages)
    assert tools["call-late"] == "late-result", "delayed real result wins over synthetic"
    assert "工具调用未完成" not in tools["call-late"]


@pytest.mark.asyncio
async def test_continue_request_keeps_cancel_fact_and_history_load_is_read_only(
    tenant: TenantContext, database_guard: None
) -> None:
    run_id = uuid.uuid4()
    conversation_id = await _conversation(tenant, run_id)
    await _append(
        tenant, conversation_id, run_id, "USER_MESSAGE",
        {"text": "跑", "message_id": "m1"},
    )
    await _append(
        tenant, conversation_id, run_id, "ASSISTANT_TURN",
        {
            "text": "",
            "tool_calls": [
                {"id": "call-1", "name": "execute", "registry_name": "execute"}
            ],
        },
    )
    await _append(tenant, conversation_id, run_id, "CANCEL", {"reason": "cancelled"})
    follow_run = uuid.uuid4()
    await _append(
        tenant, conversation_id, follow_run, "USER_MESSAGE",
        {"text": "现在继续明确执行同一任务", "message_id": "m2"},
    )

    async with get_session_factory()() as session:
        before = await session.scalar(
            sa.select(sa.func.count())
            .select_from(CanonicalEvent)
            .where(CanonicalEvent.conversation_id == conversation_id)
        )
    loaded = await _load(tenant, conversation_id)
    async with get_session_factory()() as session:
        after = await session.scalar(
            sa.select(sa.func.count())
            .select_from(CanonicalEvent)
            .where(CanonicalEvent.conversation_id == conversation_id)
        )

    assert after == before, "history rebuild is read-only"
    _, tools = _tool_pairs(loaded.messages)
    assert "未再次明确要求不得自动恢复" in tools["call-1"]
    assert any(
        "现在继续明确执行同一任务" in str(message.content)
        for message in loaded.messages
    )
