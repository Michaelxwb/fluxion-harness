"""Current Run input and loaded Skill instructions survive history fitting."""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from muad_agent_core.agent import recovery
from muad_agent_core.agent.recovery import COMMAND_REVIEW_PENDING_CODE
from muad_agent_core.context.compactor import fit_history
from muad_agent_core.context.plan import RunInput, plan_context, render_context
from muad_agent_core.model import ModelMessage, ModelRole, ModelToolCall
from muad_agent_runtime.application import context_builder
from muad_agent_runtime.application.async_tools import materialization
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.attachments.tool_results import TOOL_RESULT_ARTIFACT_TYPE
from muad_agent_runtime.application.context_builder import (
    ActiveSkillContext,
    DbBackedContextBuilder,
    SkillRecovery,
    _append_confirmation,
)
from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint
from muad_agent_runtime.application.executor import ExecutorRequest
from muad_agent_runtime.application.ports import NullPlatformSettingsClient
from muad_agent_runtime.application.run_events import EventAppend, EventWriter
from muad_agent_runtime.application.run_service import RunService, build_snapshot
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.async_tools import RunContinuation
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    Conversation,
    RunRecord,
    RuntimeSnapshot,
)
from muad_agent_runtime.infrastructure.runtime_snapshot_store import RuntimeSnapshotStore
from muad_contracts import ResolveDefinitionResponse
from pydantic import JsonValue

from agent_runtime.conftest import FakeResolveClient, TenantContext
from agent_runtime.test_clock_and_checkpoint_folding import _capture_sql


@pytest.mark.integration
@pytest.mark.parametrize(("page_size", "tail_start", "material_end"), [(1, 8, 5), (2, 7, 6)])
async def test_history_budget_counts_new_pages_and_advances_past_filtered_input(
    tenant: TenantContext, page_size: int, tail_start: int, material_end: int,
) -> None:
    conversation_id, run_id = uuid.uuid4(), uuid.uuid4()
    entries = [
        EventAppend(tenant.tenant_id, conversation_id, run_id, "USER_MESSAGE", {
            "text": "问题", "message_id": f"{seq:02d}",
        })
        for seq in range(1, 14)
    ]
    async with get_session_factory().begin() as session:
        session.add(Conversation(
            id=conversation_id, tenant_id=tenant.tenant_id, user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id, last_seq=0,
        ))
        await session.flush()
        await EventWriter(session).append_many(entries)

    estimate = context_builder._event_tokens
    cost = estimate(CanonicalEvent(payload_json=entries[0].payload))
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    with (
        patch.object(context_builder, "READ_PAGE_SIZE", page_size),
        patch.object(context_builder, "_event_tokens", wraps=estimate) as counted,
    ):
        loaded = await builder.load_history(
            tenant_id=tenant.tenant_id, conversation_id=conversation_id, user_id=tenant.platform_user_id,
            budget_tokens=4 * cost, current_message_id="01", through_seq=12,
        )
    tail = list(range(12, tail_start - 1, -1))
    material = list(range(2, material_end + 1))
    assert [call.args[0].seq for call in counted.call_args_list] == tail + material
    assert loaded.material_scan_end_seq == material_end
    assert loaded.earlier_records == tail_start - material_end - 1
    assert [message.source_event_seq for message in loaded.messages] == [*material, *reversed(tail)]


def test_no_active_skill_context_preserves_history_order() -> None:
    history = (
        ModelMessage(ModelRole.USER, "earlier input", source_event_seq=1),
        ModelMessage(ModelRole.USER, "confirmation note"),
        ModelMessage(ModelRole.USER, "current input", source_event_seq=3),
    )
    assert ActiveSkillContext().merge(history) == history


def test_active_skill_instructions_render_before_the_current_answer() -> None:
    """技能清单必须在当前用户消息之前；排到回答之后会让模型把回答当成旧消息重问。

    WebChat 自由文本“取消”反复 ask_user 的根因就是这个 pinned 顺序。
    """
    skill = (
        ModelMessage(
            ModelRole.ASSISTANT,
            "",
            tool_calls=(
                ModelToolCall(id="load-1", name="load_skill", arguments={"skill_key": "weather"}),
            ),
            source_event_id="skill-turn",
            source_event_seq=8,
        ),
        ModelMessage(ModelRole.TOOL, "required instructions", tool_call_id="load-1", source_event_seq=9),
    )
    history = (
        ModelMessage(ModelRole.SYSTEM, "system"),
        ModelMessage(ModelRole.USER, "generate report", message_id="task", source_event_seq=1),
        *skill,
        ModelMessage(
            ModelRole.ASSISTANT,
            "",
            tool_calls=(ModelToolCall(id="ask-1", name="ask_user", arguments={}),),
            source_event_seq=13,
        ),
        ModelMessage(ModelRole.TOOL, '{"waiting_for_user":true}', tool_call_id="ask-1", source_event_seq=15),
        ModelMessage(ModelRole.ASSISTANT, "confirm?", source_event_seq=16),
        ModelMessage(
            ModelRole.USER,
            "cancel\n[Human input result]",
            message_id="answer",
            source_event_seq=18,
        ),
    )

    plan = plan_context(history, run_input=RunInput("answer", "cancel"), active_skills=("weather",))
    rendered = render_context(plan)
    instructions = next(
        i for i, message in enumerate(rendered) if "required instructions" in str(message.content)
    )
    answer = next(i for i, message in enumerate(rendered) if message.message_id == "answer")

    assert answer == len(rendered) - 1, "当前回答必须保持为最后一条消息"
    assert instructions < answer


def test_confirmation_merge_preserves_current_input_identity() -> None:
    original = ModelMessage(
        ModelRole.USER,
        "current goal",
        message_id="input-1",
        origin="USER_INPUT",
        source_event_id="event-10",
        source_event_seq=10,
    )
    entries = [(0, original)]
    _append_confirmation(entries, "[confirmed]")
    merged = entries[0][1]
    assert merged.message_id == original.message_id
    assert merged.source_event_id == original.source_event_id
    assert merged.source_event_seq == original.source_event_seq
    assert merged.origin == original.origin
    plan = plan_context((merged,), run_input=RunInput("input-1", "current goal"))
    assert not plan.older
    assert merged in render_context(plan)


async def _seed_skill_history(tenant: TenantContext) -> tuple[uuid.UUID, uuid.UUID]:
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

        async def append(kind: str, payload: dict[str, object]) -> None:
            await writer.append(
                tenant_id=tenant.tenant_id,
                conversation_id=conversation.id,
                run_id=run_id,
                event_type=kind,
                payload=payload,
            )

        await append("USER_MESSAGE", {"text": "goal", "message_id": "goal"})
        for index in range(8):
            tool = "load_skill" if index < 2 else "lookup"
            await append(
                "ASSISTANT_TURN",
                {
                    "tool_calls": [
                        {
                            "id": f"call-{index}",
                            "name": tool,
                            "registry_name": tool,
                            "arguments": {"skill_key": "weather" if index == 0 else "denied"},
                        }
                    ]
                },
            )
            await append(
                "TOOL_CALL",
                {
                    "state": "COMPLETED",
                    "tool_call_id": f"call-{index}",
                    "tool_name": tool,
                    "status": "ERROR" if index == 1 else "OK",
                    "content": "required instructions" if index == 0 else "result",
                    "preview": "bounded preview",
                },
            )
        await session.commit()
    return conversation.id, run_id


@pytest.mark.asyncio
async def test_restored_skill_instructions_survive_request_fit(
    tenant: TenantContext,
) -> None:
    conversation_id, run_id = await _seed_skill_history(tenant)
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    history = await builder.load_history(
        tenant_id=tenant.tenant_id,
        conversation_id=conversation_id,
        user_id=tenant.platform_user_id,
        budget_tokens=100_000,
    )
    context = await builder.load_skill_context(
        tenant_id=tenant.tenant_id,
        conversation_id=conversation_id,
        run_id=run_id,
    )
    assert context.keys == ("weather",), "failed loads do not activate Skill instructions"
    merged = context.merge(history.messages)
    assert context.merge(merged) == merged, "restored groups must not duplicate existing rounds"
    plan = plan_context(merged, run_input=RunInput("goal", "goal"), active_skills=context.keys)
    compacted, _ = fit_history(plan, budget_tokens=1)
    assert any(
        "required instructions" in str(message.content)
        for message in render_context(compacted)
    )
    assert len(plan.pinned) == 2
    for tenant_id, target_run in (("unrelated-tenant", run_id), (tenant.tenant_id, uuid.uuid4())):
        other = await builder.load_skill_context(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            run_id=target_run,
        )
        assert other.keys == () and other.groups == ()


async def _seed_checkpoint(
    tenant: TenantContext, resolved: ResolveDefinitionResponse,
) -> tuple[RunRecord, RuntimeSnapshot]:
    conversation_id, run_id = await _seed_skill_history(tenant)
    async with get_session_factory()() as session:
        snapshot = await RuntimeSnapshotStore(session).insert_shared(
            build_snapshot(tenant_id=tenant.tenant_id, resolved=resolved)
        )
        run = RunRecord(
            id=run_id, tenant_id=tenant.tenant_id, conversation_id=conversation_id,
            user_id=tenant.platform_user_id, agent_id=tenant.agent_id, status="RUNNING",
            input_text="goal", trace_id=uuid.uuid4().hex, execution_epoch=2,
            lease_owner="recovery", snapshot_id=snapshot.id,
        )
        session.add(run)
        await session.flush()
        session.add(RunContinuation(
            tenant_id=run.tenant_id, run_id=run.id, snapshot_id=snapshot.id,
            consumed_event_seq=1, context_upto_seq=1, runner_state_json={},
        ))
        await session.commit()
    return run, snapshot


@pytest.mark.integration
async def test_checkpoint_and_skill_restore_share_one_ordered_read(
    tenant: TenantContext, resolved: ResolveDefinitionResponse,
) -> None:
    run, snapshot = await _seed_checkpoint(tenant, resolved)
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    skills = SkillRecovery()
    with (
        _capture_sql(get_engine()) as statements,
        patch.object(recovery, "fold_events", wraps=recovery.fold_events) as fold,
    ):
        checkpoint, _, _ = await execution_checkpoint(
            get_session_factory(), run, policy_json=snapshot.policy_json, skills=skills,
        )
        context = await builder.load_skill_context(
            tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id, skills=skills,
        )
        empty = await builder.load_skill_context(
            tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
            skills=SkillRecovery(),
        )
    fold.assert_called_once()
    assert [event.event_type for event in skills.events] == ["ASSISTANT_TURN", "TOOL_CALL"]
    assert all(not isinstance(event, CanonicalEvent) for event in skills.events)
    assert checkpoint.consumed_event_seq == 1
    assert empty == ActiveSkillContext()
    assert context.keys == ("weather",)
    assert context.groups[0][1].content == "required instructions"
    assert not any("FROM runtime.runtime_snapshot" in sql for sql in statements)
    assert len(statements) == 2, statements
    bounds, replay = statements
    assert "runtime.run_continuation" in bounds and "ORDER BY runtime.canonical_event.seq DESC" in bounds
    assert "runtime.canonical_event.payload_json" not in bounds
    assert "runtime.canonical_event.payload_json" in replay
    assert replay.rstrip().endswith("ORDER BY runtime.canonical_event.seq")
    with pytest.raises(ValueError, match="requested Run"):
        await builder.load_skill_context(
            tenant_id="another-tenant", conversation_id=run.conversation_id, run_id=run.id, skills=skills,
        )


async def _append_reviewed_round(run: RunRecord) -> uuid.UUID:
    async with get_session_factory()() as session:
        writer = EventWriter(session)
        result_id = uuid.uuid4()

        async def append(kind: str, payload: dict[str, object], event_id: uuid.UUID | None = None) -> None:
            await writer.append(
                tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
                event_type=kind, payload=payload, event_id=event_id,
            )

        await append("ASSISTANT_TURN", {"tool_calls": [
            {"id": "execute", "name": "execute", "arguments": {}},
            {"id": "load", "name": "load_skill", "arguments": {"skill_key": "report"}},
        ]})
        await append("TOOL_CALL", {
            "tool_call_id": "load", "tool_name": "load_skill", "state": "COMPLETED",
            "status": "OK", "content": "new instructions",
        })
        await append("TOOL_CALL", {
            "tool_call_id": "execute", "tool_name": "execute", "state": "COMPLETED",
            "content": "pending", "outcome": {"error_code": COMMAND_REVIEW_PENDING_CODE},
        })
        await append("TOOL_CALL", {
            "tool_call_id": "execute", "tool_name": "execute", "state": "COMPLETED",
            "local_skill": True, "status": "OK", "content": "full result", "preview": "inline",
        }, result_id)
        await append("BACKGROUND_RESULT", {"source_tool_call_id": "execute", "content": "background"})
        await session.commit()
    return result_id


@pytest.mark.integration
@pytest.mark.parametrize("delayed", [False, True])
async def test_restore_shares_read_connection_only_until_materialization(
    tenant: TenantContext, resolved: ResolveDefinitionResponse, delayed: bool,
) -> None:
    run, snapshot = await _seed_checkpoint(tenant, resolved)
    if delayed:
        await _append_reviewed_round(run)
    request = ExecutorRequest(
        agent=resolved.agent, model=resolved.model, input_text="goal",
        is_cancel_requested=lambda: asyncio.sleep(0, result=False),
    )
    engine = get_engine().sync_engine
    returned: list[int] = []
    async with get_session_factory()() as session:
        service = RunService(
            session, FakeResolveClient(response=resolved), "local", NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        with (
            patch.object(
                materialization, "materialize_local_round", wraps=materialization.materialize_local_round,
            ) as materialize,
            patch.object(
                service._context_builder, "load_history", wraps=service._context_builder.load_history,
            ) as history,
        ):
            def checkin(*_args: object) -> None:
                returned.append(materialize.await_count)

            sa.event.listen(engine, "checkin", checkin)
            try:
                restored = await service._restore_request(run, request, None, snapshot.policy_json)
            finally:
                sa.event.remove(engine, "checkin", checkin)
            assert materialize.await_count == int(delayed)
            history.assert_awaited_once()
    assert returned == ([0, 1] if delayed else [0])
    assert restored.checkpoint is not None and restored.checkpoint.consumed_event_seq == 1
    assert restored.active_skills == (("weather", "report") if delayed else ("weather",))
    assert [m.content for m in restored.history].count("full result") == int(delayed)


@pytest.mark.integration
async def test_next_checkpoint_refreshes_events_and_resolves_new_artifacts(
    tenant: TenantContext, resolved: ResolveDefinitionResponse,
) -> None:
    run, snapshot = await _seed_checkpoint(tenant, resolved)
    skills = SkillRecovery()
    delayed: dict[uuid.UUID, dict[str, JsonValue]] = {}
    await execution_checkpoint(get_session_factory(), run, delayed=delayed, skills=skills)
    assert not delayed
    run.execution_epoch += 1
    result_id = await _append_reviewed_round(run)
    await execution_checkpoint(
        get_session_factory(), run, policy_json=snapshot.policy_json, delayed=delayed, skills=skills,
    )
    assert [item["content"] for item in delayed.values()] == ["full result", "new instructions"]
    events = skills.events
    assert len({event.id for event in events}) == len(events)
    assert all(event.event_type != "BACKGROUND_RESULT" for event in events)
    artifact_id = uuid.uuid4()
    async with get_session_factory()() as session:
        session.add(Artifact(
            id=artifact_id, tenant_id=run.tenant_id, run_id=run.id, conversation_id=run.conversation_id,
            artifact_type=TOOL_RESULT_ARTIFACT_TYPE, metadata_json={"source_event_id": str(result_id)},
            storage_key=str(artifact_id), media_type="text/plain", size=11, checksum="sha256:" + "a" * 64,
        ))
        await session.commit()
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    context = await builder.load_skill_context(
        tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id, skills=skills,
    )
    assert context.keys == ("weather", "report")
    assert str(artifact_id) in str(context.groups[-1][1].content)
    assert context.groups[-1][2].content == "new instructions"
    restoring = await builder.load_skill_context(
        tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
        skills=skills, restoring=delayed.keys(),
    )
    assert restoring.groups[-1][1].content == "inline"
    watermark = next(event.seq for event in events if event.id == result_id)
    async with get_session_factory()() as session:
        await session.execute(
            sa.update(RunContinuation)
            .where(RunContinuation.tenant_id == run.tenant_id, RunContinuation.run_id == run.id)
            .values(context_upto_seq=watermark)
        )
        await session.commit()
    run.execution_epoch += 1
    await execution_checkpoint(
        get_session_factory(), run, policy_json=snapshot.policy_json, delayed=delayed, skills=skills,
    )
    assert not delayed, "an already materialized round cannot be replayed on a later segment"


@pytest.mark.integration
async def test_skill_recovery_keeps_only_latest_successful_exchange_per_segment(
    tenant: TenantContext, resolved: ResolveDefinitionResponse,
) -> None:
    run, snapshot = await _seed_checkpoint(tenant, resolved)
    builder = DbBackedContextBuilder(session_factory=get_session_factory)
    skills = SkillRecovery()
    async with get_session_factory().begin() as session:
        writer = EventWriter(session)
        for call_id, status in (("latest", "OK"), ("failed", "ERROR")):
            await writer.append(
                tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
                event_type="ASSISTANT_TURN",
                payload={"tool_calls": [{
                    "id": call_id, "name": "load_skill", "arguments": {"skill_key": "weather"},
                }]},
            )
            await writer.append(
                tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
                event_type="TOOL_CALL", payload={
                    "state": "COMPLETED", "tool_call_id": call_id, "tool_name": "load_skill",
                    "status": status, "content": call_id,
                },
            )
    await execution_checkpoint(get_session_factory(), run, policy_json=snapshot.policy_json, skills=skills)
    context = await builder.load_skill_context(
        tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id, skills=skills,
    )
    assert context == await builder.load_skill_context(
        tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
    )
    assert len(skills.events) == 2 and context.groups[0][1].content == "latest"
    async with get_session_factory().begin() as session:
        await session.execute(
            sa.update(CanonicalEvent).where(
                CanonicalEvent.tenant_id == run.tenant_id, CanonicalEvent.run_id == run.id,
            ).values(is_deleted=True)
        )
    run.execution_epoch += 1
    await execution_checkpoint(get_session_factory(), run, policy_json=snapshot.policy_json, skills=skills)
    assert not skills.loads and not skills.events


@pytest.mark.integration
@pytest.mark.parametrize("payload", [[], {"covers_up_to_seq": 17, "summary": {"invalid": True}}])
async def test_unreadable_summary_reports_failure_and_keeps_original_history(
    tenant: TenantContext, payload: object, caplog: pytest.LogCaptureFixture,
) -> None:
    conversation_id, run_id = await _seed_skill_history(tenant)
    builder = DbBackedContextBuilder(session_factory=get_session_factory)

    async def messages() -> tuple[ModelMessage, ...]:
        loaded = await builder.load_history(
            tenant_id=tenant.tenant_id, conversation_id=conversation_id,
            user_id=tenant.platform_user_id, budget_tokens=10_000,
        )
        assert loaded.covered_seq == 0
        return loaded.messages

    original = await messages()
    assert original
    async with get_session_factory().begin() as session:
        await session.execute(sa.insert(CanonicalEvent).values(
            tenant_id=tenant.tenant_id, conversation_id=conversation_id, run_id=run_id,
            seq=18, event_type="CONTEXT_SUMMARY", payload_json=payload,
        ))
    with patch.object(context_builder, "record_outcome", wraps=context_builder.record_outcome) as metric:
        assert await messages() == original
    metric.assert_called_once_with(context_builder.CONTEXT_COMPACTION_METRIC, "FAILED", {"layer": "summary"})
    assert any(row.msg == "context_summary_restore_failed" for row in caplog.records)
