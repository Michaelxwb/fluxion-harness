"""Cancellation/interruption history facts (real PostgreSQL)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_core.context.compactor import fit_history
from muad_agent_core.context.plan import MessageOrigin, RunInput, plan_context, render_context
from muad_agent_core.context.summary import SummaryFields
from muad_agent_runtime.application.channel_retention import (
    cleanup_stream_replay,
    retention_policy_from_settings,
)
from muad_agent_runtime.application.context_builder import DbBackedContextBuilder
from muad_agent_runtime.application.context_events import record_summary
from muad_agent_runtime.application.public_events import project_public_stream_event
from muad_agent_runtime.application.run_deadline import expire_run
from muad_agent_runtime.application.run_events import EventAppend, EventWriter
from muad_agent_runtime.application.webchat_history import HistoryReader, WebchatHistoryService
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent, Conversation, RunRecord

from agent_runtime.conftest import FakeResolveClient, TenantContext
from agent_runtime.test_finalize_failed_append_many import SeededRun, _seed_run, _service
from tests.sql_capture import capture_sql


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


@pytest.mark.integration
async def test_stop_before_first_turn_removes_the_old_instruction_only_from_model_input(
    tenant: TenantContext,
) -> None:
    run = uuid.uuid4()
    conversation = await _conversation(tenant, run)
    owner = (tenant.tenant_id, conversation, run)
    old = {"text": "repeat obsolete text", "message_id": "old"}
    async with get_session_factory().begin() as session:
        await EventWriter(session).append_many([
            EventAppend(*owner, "USER_MESSAGE", old),
            EventAppend(*owner, "CANCEL", {"reason": "cancelled"}),
            EventAppend(*owner, "RUN_COMPLETED", {"status": "CANCELLED", "final_text": ""}),
            EventAppend(tenant.tenant_id, conversation, uuid.uuid4(), "USER_MESSAGE",
                        {"message_id": "current", "text": "new question"}),
        ])
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    with capture_sql(get_engine()) as sql:
        history = await builder.load_history(
            tenant_id=tenant.tenant_id, conversation_id=conversation, user_id=tenant.platform_user_id,
            budget_tokens=2_000, current_message_id="current",
        )
    assert len(sql) == 2
    previous, current = history.messages
    assert previous.origin == MessageOrigin.PREVIOUS_EXCHANGE
    assert "cancelled" in str(previous.content) and old["text"] not in str(previous.content)
    assert "CANCELLED" in str(previous.content)
    assert "without rerunning" in str(previous.content)
    assert current.content == "new question"
    before = await builder.load_history(
        tenant_id=tenant.tenant_id, conversation_id=conversation, user_id=tenant.platform_user_id,
        budget_tokens=2_000, through_seq=1,
    )
    assert [message.content for message in before.messages] == [old["text"]]


@pytest.mark.integration
async def test_failed_reply_is_not_an_answer_example_for_the_next_request(
    tenant: TenantContext,
) -> None:
    run = uuid.uuid4()
    conversation = await _conversation(tenant, run)
    owner = (tenant.tenant_id, conversation, run)
    text = "partial output\n\nservice failure receipt"
    async with get_session_factory().begin() as session:
        await EventWriter(session).append_many([
            EventAppend(tenant.tenant_id, conversation, uuid.uuid4(), "ASSISTANT_MESSAGE", {"text": text}),
            EventAppend(*owner, "USER_MESSAGE", {"text": "first", "message_id": "old"}),
            EventAppend(*owner, "ASSISTANT_MESSAGE", {"text": "question already shown"}),
            EventAppend(*owner, "ASSISTANT_MESSAGE", {"text": text}),
            EventAppend(*owner, "ASSISTANT_DELTA", {"delta": "service failure receipt"}),
            EventAppend(*owner, "RUN_FAILED", {"status": "FAILED", "final_text": text,
                                             "error_code": "MODEL_CALL_OUTCOME_UNKNOWN"}),
            EventAppend(tenant.tenant_id, conversation, uuid.uuid4(), "USER_MESSAGE",
                        {"message_id": "current", "text": "new question"}),
        ])
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    with capture_sql(get_engine()) as sql:
        history = await builder.load_history(
            tenant_id=tenant.tenant_id, conversation_id=conversation, user_id=tenant.platform_user_id,
            budget_tokens=2_000, current_message_id="current",
        )
    assert len(sql) == 2
    prior, goal, question, current = history.messages
    assert prior.content == text
    assert goal.origin == MessageOrigin.PREVIOUS_EXCHANGE and "failed" in str(goal.content)
    assert question.content == "question already shown" and current.content == "new question"
    before = await builder.load_history(
        tenant_id=tenant.tenant_id, conversation_id=conversation, user_id=tenant.platform_user_id,
        budget_tokens=2_000, through_seq=5,
    )
    assert before.messages[-1].content == text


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


@pytest.mark.integration
@pytest.mark.parametrize("failed", [False, True])
async def test_terminal_fact_in_a_page_gap_stays_with_the_rendered_anchor(
    tenant: TenantContext, failed: bool,
) -> None:
    run = uuid.uuid4()
    conversation = await _conversation(tenant, run)
    scope = tenant.tenant_id, conversation
    entries = [EventAppend(*scope, run, "USER_MESSAGE", {"text": "obsolete request", "message_id": "old"})]
    for index in range(6 if failed else 8):
        call_id = f"call-{index}"
        entries.extend([
            EventAppend(*scope, run, "ASSISTANT_TURN", {"tool_calls": [{"id": call_id, "name": "execute"}]}),
            EventAppend(*scope, run, "TOOL_CALL_STARTED", {"state": "STARTED", "tool_call_id": call_id}),
            EventAppend(*scope, run, "TOOL_CALL", {"tool_call_id": call_id, "preview": "x" * 1_000}),
        ])
    if failed:
        entries.append(EventAppend(*scope, run, "ASSISTANT_MESSAGE", {"text": "failure receipt"}))
        entries.append(EventAppend(*scope, run, "RUN_FAILED", {"final_text": "failure receipt"}))
    else:
        entries.append(EventAppend(*scope, run, "CANCEL", {}))
    for index in range(25):
        other = uuid.uuid4()
        entries.append(EventAppend(*scope, other, "USER_MESSAGE", {"text": "ask", "message_id": str(index)}))
        entries.append(EventAppend(*scope, other, "ASSISTANT_MESSAGE", {"text": "y" * 100}))
    entries.append(EventAppend(*scope, uuid.uuid4(), "USER_MESSAGE", {"text": "new", "message_id": "now"}))
    async with get_session_factory().begin() as session:
        await EventWriter(session).append_many(entries)
    with capture_sql(get_engine()) as statements:
        loaded = await DbBackedContextBuilder(session_factory=get_session_factory).load_history(
            tenant_id=tenant.tenant_id, conversation_id=conversation, user_id=tenant.platform_user_id,
            budget_tokens=1_000, current_message_id="now",
        )
    assert loaded.earlier_records and loaded.material_scan_end_seq == 20
    assert "failure receipt" not in [m.content for m in loaded.messages]
    plan = plan_context(
        loaded.messages, run_input=RunInput("now", "new"), head_end_seq=loaded.head_end_seq,
        earlier_records=loaded.earlier_records,
    )
    fitted, _ = fit_history(plan, budget_tokens=1_000)
    visible = render_context(fitted)
    assert ("failed" if failed else "cancelled") in str(visible[0].content)
    assert failed or "obsolete request" not in str(visible[0].content)
    if not failed:
        assert "CANCELLED" in str(visible[0].content) and "without rerunning" in str(visible[0].content)
    assert visible[-1].content == "new"
    assert len(statements) == 5  # owner, tail, head, gap count, shared terminal lookup


@pytest.mark.integration
async def test_summary_protected_input_uses_only_the_terminal_facts_in_its_read_window(
    tenant: TenantContext,
) -> None:
    run, event_id = uuid.uuid4(), uuid.uuid4()
    conversation = await _conversation(tenant, run)
    scope = tenant.tenant_id, conversation, run
    async with get_session_factory().begin() as session:
        writer = EventWriter(session)
        await writer.append_many([
            EventAppend(*scope, "USER_MESSAGE", {"text": "obsolete request"}, event_id=event_id),
            EventAppend(*scope, "CANCEL", {}),
        ])
        await record_summary(
            writer, tenant_id=tenant.tenant_id, conversation_id=conversation, run_id=uuid.uuid4(),
            covers_up_to_seq=2, summary=SummaryFields("summary", (), (), (), ()).as_payload(),
            transcript_artifact_id=None, bytes_before=500, bytes_after=100,
            protected_event_ids=[str(event_id)],
        )
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    for through in (1, 2, 3):
        history = await builder.load_history(
            tenant_id=tenant.tenant_id, conversation_id=conversation, user_id=tenant.platform_user_id,
            budget_tokens=2_000, through_seq=through,
        )
        assert history.covered_seq == (2 if through == 3 else 0)
        assert len(history.messages) == (2 if through == 3 else 1)
        content = str(history.messages[-1].content)
        assert ("cancelled" in content) == (through > 1)
        assert ("obsolete request" in content) == (through == 1)


async def _fail_with_input(
    tenant: TenantContext, fake_resolve: FakeResolveClient, deadline: bool,
) -> SeededRun:
    seed = await _seed_run(tenant)
    factory = get_session_factory()
    async with factory.begin() as session:
        await EventWriter(session).append(
            tenant_id=tenant.tenant_id, conversation_id=seed.conversation_id, run_id=seed.run_id,
            event_type="USER_MESSAGE", payload={"text": "goal", "message_id": "old"},
        )
        if deadline:
            await session.execute(sa.update(RunRecord).where(
                RunRecord.id == seed.run_id, RunRecord.tenant_id == tenant.tenant_id,
            ).values(deadline_at=datetime.now(UTC) - timedelta(hours=1)))
    if deadline:
        assert await expire_run(factory, tenant_id=tenant.tenant_id, run_id=seed.run_id)
    else:
        async with factory() as session:
            run = await session.get(RunRecord, seed.run_id)
            assert run is not None
            await _service(session, fake_resolve)._finalize_failed(
                run, seed.submission_id, RuntimeError("boom"), agent_key="agent",
            )
    return seed


@pytest.mark.integration
@pytest.mark.parametrize("deadline", [True, False])
async def test_failed_receipt_remains_public_only_after_stream_cleanup(
    tenant: TenantContext, fake_resolve: FakeResolveClient, deadline: bool,
) -> None:
    seed = await _fail_with_input(tenant, fake_resolve, deadline)
    scope = HistoryReader(tenant.tenant_id, tenant.platform_user_id, (tenant.agent_id,))
    before = await _load(tenant, seed.conversation_id)
    assert len(before.messages) == 1 and "failed" in str(before.messages[0].content)
    async with get_session_factory().begin() as session:
        owned = CanonicalEvent.tenant_id == tenant.tenant_id, CanonicalEvent.run_id == seed.run_id
        rows = (await session.scalars(
            sa.select(CanonicalEvent).where(*owned).order_by(CanonicalEvent.seq)
        )).all()
        reply, delta, failed = rows[-3:]
        text = reply.payload_json["text"]
        assert text and text == failed.payload_json["final_text"]
        assert project_public_stream_event(reply, {}) is None
        for row in (delta, failed):
            event = project_public_stream_event(row, {})
            assert event is not None and "failure_receipt" not in event.model_dump_json()
        await session.execute(sa.update(CanonicalEvent).where(*owned).values(
            create_time=datetime.now(UTC) - timedelta(days=3),
        ))
        policy = retention_policy_from_settings({"webchat": {"stream_replay_retention_hours": 1}})
        assert await cleanup_stream_replay(session, tenant_id=tenant.tenant_id, policy=policy) == 2
    async with get_session_factory()() as session:
        page = await WebchatHistoryService(session).list_messages(
            scope, seed.conversation_id, page=1, page_size=20, through_seq=None,
        )
        assert [item.text for item in page.items] == ["goal", text]
        assert "failure_receipt" not in page.model_dump_json()
    with capture_sql(get_engine()) as sql:
        after = await _load(tenant, seed.conversation_id)
    assert len(sql) == 2
    assert before.messages == after.messages
    assert "failure_receipt" not in str(after.messages)


async def _cancelled_tool_followup(tenant: TenantContext) -> tuple[uuid.UUID, str]:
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
    question = "刚才的运行是什么状态？只查状态，不要重新执行。"
    await _append(
        tenant, conversation_id, uuid.uuid4(), "USER_MESSAGE", {"text": question, "message_id": "m2"},
    )
    return conversation_id, question


@pytest.mark.asyncio
async def test_cancelled_incomplete_tool_call_gets_unknown_synthetic_fact(
    tenant: TenantContext, database_guard: None
) -> None:
    conversation_id, question = await _cancelled_tool_followup(tenant)
    loaded = await _load(tenant, conversation_id)
    assert loaded.messages[-1].content == question
    assert not any("执行全量查询" in str(message.content) for message in loaded.messages)
    assistant_calls, tools = _tool_pairs(loaded.messages)
    assert assistant_calls == {"call-done", "call-review", "call-pending"}
    assert tools["call-review"] == "awaiting-review"
    assert set(tools) == assistant_calls, "assistant tool_calls and TOOL messages stay paired"
    assert tools["call-done"] == "done-result"
    synthetic = tools["call-pending"]
    assert "工具调用未完成" in synthetic
    assert "运行状态已确认" in synthetic and "CANCELLED" in synthetic
    assert "仅此工具调用的结果未知" in synthetic
    assert "查询状态时" in synthetic and "不得重跑" in synthetic
    assert "用户已取消" in synthetic
    assert "用户已停止" in synthetic
    assert "不得自动恢复" in synthetic


@pytest.mark.integration
async def test_trimming_interrupted_tools_preserves_cancelled_run_status(tenant: TenantContext) -> None:
    conversation_id, question = await _cancelled_tool_followup(tenant)
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    history = await builder.load_history(
        tenant_id=tenant.tenant_id, conversation_id=conversation_id, user_id=tenant.platform_user_id,
        budget_tokens=500, current_message_id="m2",
    )
    plan = plan_context(
        history.messages, run_input=RunInput("m2", question), head_end_seq=history.head_end_seq,
        earlier_records=history.earlier_records,
    )
    fitted, _ = fit_history(plan, budget_tokens=500)
    visible = render_context(fitted)
    assert not _tool_pairs(visible)[1], "the budget must actually trim the interrupted tool exchange"
    assert any("CANCELLED" in str(message.content) and "without rerunning" in str(message.content)
               for message in visible)
    assert not any("执行全量查询" in str(message.content) for message in visible)
    assert visible[-1].content == question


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
