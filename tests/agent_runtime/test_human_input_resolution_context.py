"""Canonical answer/close facts for normal human questions."""

from __future__ import annotations

import uuid

import pytest
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.tools import ToolCall, ToolError
from muad_agent_runtime.application.human_input_outcome import human_input_context_note
from muad_agent_runtime.application.human_input_resolution import (
    CANCELLED,
    append_human_input_resolved,
)
from muad_agent_runtime.application.human_question import HumanQuestion
from muad_agent_runtime.application.reply_locale import (
    freeze_reply_locale,
    read_reply_locale,
    submission_language_request,
)
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.run_resume import resolve_generic_interrupts
from muad_agent_runtime.application.suspension_slot import SuspensionSlot
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    RunInterrupt,
    RunRecord,
    RunSubmission,
)
from muad_api import AppError
from muad_api.activity_messages import activity_messages
from sqlalchemy import select

from agent_runtime.memory_confirmation_support import source


def _interrupt(run) -> RunInterrupt:
    return RunInterrupt(
        id=uuid.uuid4(),
        tenant_id=run.tenant_id,
        run_id=run.id,
        conversation_id=run.conversation_id,
        interrupt_type="HUMAN_INPUT",
        prompt_text="选择客户",
        options_json=[
            {"id": "c1", "name": "客户一"},
            {"id": "c2", "name": "客户二"},
        ],
        proposal_json={"allow_custom": False},
        status="WAITING",
    )


def test_resolved_payload_bounds_the_fact_input_text() -> None:
    from muad_agent_runtime.application.human_input_resolution import (
        ANSWERED,
        MAX_PAYLOAD_INPUT_CHARS,
        resolved_payload,
    )

    interrupt = RunInterrupt(
        id=uuid.uuid4(),
        tenant_id="tenant",
        run_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        interrupt_type="HUMAN_INPUT",
        prompt_text="问题",
        options_json=[],
        proposal_json={"question": "问题"},
        status="WAITING",
    )
    payload = resolved_payload(interrupt, outcome=ANSWERED, input_text="x" * 1000)
    assert payload["input_text"] == "x" * MAX_PAYLOAD_INPUT_CHARS


def test_free_text_answer_note_keeps_the_question_and_defers_gracefully() -> None:
    """宽松回答要能看到原题与原文；暂缓作答按已回答处理，不再重复追问。"""
    note = human_input_context_note(
        {
            "outcome": "ANSWERED",
            "raw_question": "选择设备",
            "selections": [],
            "custom": ["我先去开个会，等会儿再选"],
            "input_text": "我先去开个会，等会儿再选",
            "free_text": True,
        }
    )
    assert note is not None
    assert 'question="选择设备"' in note
    assert 'input="我先去开个会，等会儿再选"' in note
    assert "free_text=true" in note
    assert "interpret the answer against the question and options" in note
    assert "defers or declines" in note
    assert "do not repeat it" in note
    assert "exactly this custom text" not in note


def test_human_input_context_note_is_conditional() -> None:
    answered = human_input_context_note(
        {
            "outcome": "ANSWERED",
            "question": "选择客户",
            "selections": [{"number": 2, "id": "c2", "label": "客户二"}],
            "custom": [],
        }
    )
    assert answered is not None
    assert 'selected=2: "客户二"' in answered
    assert "continue the original task" in answered
    assert "execute it immediately and do not ask for" in answered
    assert "not a new user request" in answered

    custom = human_input_context_note(
        {
            "outcome": "ANSWERED",
            "question": "午饭吃什么？\n\n1. 吃面\n2. 吃饭\n3. 别的",
            "raw_question": "午饭吃什么？",
            "selections": [],
            "custom": ["3"],
            "input_text": "答 3",
        }
    )
    assert custom is not None
    assert "question=" not in custom
    assert "1. 吃面" not in custom
    assert 'custom_literal="3"' in custom
    assert 'input="答 3"' in custom
    assert "do not map it to an option or label" in custom

    closed = human_input_context_note(
        {"outcome": "CANCELLED", "question": "选择客户"}
    )
    assert closed is not None
    assert "closed: CANCELLED" in closed
    assert "next message is a new request" in closed
    assert "answer" not in closed.lower()


async def test_resolve_generic_interrupts_writes_answer_fact(async_tool_database) -> None:
    factory, run, _identity, submission_id = await source(async_tool_database)
    row = _interrupt(run)

    async with factory() as session:
        await resolve_generic_interrupts(
            session, run, [row], "选 2", submission_id=submission_id
        )
        await session.commit()

    async with factory() as session:
        event = await session.scalar(
            select(CanonicalEvent).where(
                CanonicalEvent.run_id == run.id,
                CanonicalEvent.event_type == "HUMAN_INPUT_RESOLVED",
            )
        )
    assert event is not None
    assert event.payload_json["outcome"] == "ANSWERED"
    assert event.payload_json["selections"] == [
        {"number": 2, "id": "c2", "label": "客户二"}
    ]
    note = human_input_context_note(event.payload_json)
    assert note is not None and "客户二" in note


@pytest.mark.parametrize(
    ("answer", "candidate", "explicit", "effective"),
    [
        ("3", "en-US", None, "en-US"),
        ("3", "zh-CN", None, "zh-CN"),
        ("用中文回答", "en-US", None, "en-US"),
        ("3. Reply in English.", "zh-CN", "en-US", "en-US"),
        ("3。请用中文回答。", "en-US", "zh-CN", "zh-CN"),
    ],
)
async def test_followup_uses_own_message_and_frozen_options(
    async_tool_database, answer: str, candidate: str, explicit: str | None, effective: str,
) -> None:
    factory, original, _, first = await source(async_tool_database)
    second = uuid.uuid4()
    async with factory.begin() as session:
        run = await session.get(RunRecord, original.id)
        assert await freeze_reply_locale(session, run, first, "zh-CN") == "zh-CN"
        prior = await session.get(RunSubmission, first)
        prior.status = "CLOSED"
        await session.flush()
        session.add(RunSubmission(
            id=second, tenant_id=run.tenant_id, actor_user_id=run.user_id, run_id=run.id,
            conversation_id=run.conversation_id, idempotency_key=uuid.uuid4().hex,
            endpoint="resume-run", request_fingerprint="fixture",
        ))
        question = _interrupt(run)
        question.options_json = [*question.options_json, {"id": "c3", "name": "用中文回答"}]
        session.add(question)
        await session.flush()
        await EventWriter(session).append(
            tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
            submission_id=second, event_type="USER_MESSAGE", payload={"text": answer},
        )
        await resolve_generic_interrupts(session, run, [question], answer, submission_id=second)
    async with factory.begin() as session:
        assert await submission_language_request(session, run, second) == explicit
        assert await freeze_reply_locale(session, run, second, candidate) == effective
    async with factory.begin() as session:
        changed = "zh-CN" if effective == "en-US" else "en-US"
        assert await freeze_reply_locale(session, run, second, changed) == effective
        assert await read_reply_locale(session, run, first) == "zh-CN"


async def test_suspension_slot_rejects_second_owner() -> None:
    slot = SuspensionSlot()
    await slot.claim("human_question")
    with pytest.raises(AppError):
        await slot.claim("memory_confirmation")
    await slot.release("human_question")
    await slot.claim("memory_confirmation")
    with pytest.raises(AppError):
        await slot.claim("human_question")


async def test_ask_user_without_options_stays_free_text_with_prior_needs_input(
    async_tool_database,
) -> None:
    """题型只由本次 ask_user 参数决定，不从旧工具结果推断候选。"""
    factory, run, identity, submission_id = await source(async_tool_database)
    async with factory.begin() as session:
        await EventWriter(session).append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            submission_id=submission_id,
            event_type="TOOL_CALL",
            payload={
                "outcome": {
                    "business_status": "NEEDS_INPUT",
                    "customer_options": [{"id": "c1", "label": "客户一"}],
                }
            },
        )
    question = HumanQuestion(factory, identity, submission_id, None)
    await question.ask(
        {"question": "请描述你遇到的问题"}, call=ToolCall("call-1", "ask_user", {})
    )
    await question.suspend(RunnerCheckpoint())

    async with factory() as session:
        row = await session.scalar(select(RunInterrupt).where(RunInterrupt.run_id == run.id))
    assert row is not None
    assert row.options_json == [], "没有 options 的自由问答不能被历史工具结果改成选择题"
    assert "allow_custom" not in row.proposal_json
    assert row.proposal_json["multi_select"] is False


async def test_ask_user_flushes_pending_result_before_checkpoint(async_tool_database) -> None:
    factory, run, identity, submission_id = await source(async_tool_database)
    async with factory.begin() as session:
        await EventWriter(session).append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            event_type="ASSISTANT_TURN",
            payload={"tool_calls": [{"id": "call-1", "name": "ask_user"}]},
        )

    async def flush_pending() -> None:
        async with factory.begin() as session:
            await EventWriter(session).append(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                event_type="TOOL_CALL",
                payload={"tool_call_id": "call-1", "preview": '{"waiting_for_user":true}'},
            )

    question = HumanQuestion(factory, identity, submission_id, None, flush_pending=flush_pending)
    await question.ask({"question": "请输入名称"}, call=ToolCall("call-1", "ask_user", {}))
    await question.suspend(RunnerCheckpoint())
    async with factory() as session:
        row = await session.scalar(select(RunInterrupt).where(RunInterrupt.run_id == run.id))
    assert row is not None and row.prompt_text.startswith("请输入名称")


@pytest.mark.parametrize("locale", [None, "en-US"])
async def test_ask_user_writes_one_completed_assistant_message(
    async_tool_database, locale: str | None,
) -> None:
    """题干只落一条 `ASSISTANT_MESSAGE + message.completed`，不再产生确认卡事件。"""
    factory, run, identity, submission_id = await source(async_tool_database)
    if locale is not None:
        async with factory.begin() as session:
            row = await session.get(RunRecord, run.id)
            assert await freeze_reply_locale(session, row, submission_id, locale) == locale
    question = HumanQuestion(factory, identity, submission_id, None)
    await question.ask(
        {
            "question": "选择设备",
            "options": [
                {"id": "d1", "label": "设备一"},
                {"id": "d2", "label": "设备二"},
            ],
        },
        call=ToolCall("call-1", "ask_user", {}),
    )
    await question.suspend(RunnerCheckpoint())

    async with factory() as session:
        rows = (
            await session.scalars(select(CanonicalEvent).where(CanonicalEvent.run_id == run.id))
        ).all()
    prompts = [row for row in rows if row.event_type == "ASSISTANT_MESSAGE"]
    assert len(prompts) == 1
    assert prompts[0].stream_type == "message.completed"
    text = prompts[0].payload_json["text"]
    assert "1. 设备一" in text and "2. 设备二" in text
    assert text.startswith("选择设备")
    assert activity_messages(locale or "zh-CN").fixed("human_input_clarify_select") in text
    assert ("回复编号或选项内容" in text) == (locale is None)
    assert all(row.event_type != "INTERRUPT_REQUIRED" for row in rows)


async def test_human_question_refuses_when_memory_already_owns_slot() -> None:
    slot = SuspensionSlot()
    await slot.claim("memory_confirmation")
    question = HumanQuestion(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        uuid.uuid4(),
        None,
        suspension_slot=slot,
    )
    with pytest.raises(ToolError) as excinfo:
        await question.ask(
            {"question": "选择客户"}, call=ToolCall("call-1", "ask_user", {})
        )
    assert excinfo.value.code == "COMMON_CONFLICT"


async def test_closed_fact_note_does_not_promise_an_answer(async_tool_database) -> None:
    factory, run, _identity, _submission_id = await source(async_tool_database)
    row = _interrupt(run)
    async with factory() as session:
        session.add(row)
        await session.flush()
        await append_human_input_resolved(session, run, row, outcome=CANCELLED)
        await session.commit()

    async with factory() as session:
        event = await session.scalar(
            select(CanonicalEvent).where(
                CanonicalEvent.run_id == run.id,
                CanonicalEvent.event_type == "HUMAN_INPUT_RESOLVED",
            )
        )
    assert event is not None
    assert event.payload_json["outcome"] == CANCELLED
    note = human_input_context_note(event.payload_json)
    assert note is not None
    assert "next message is a new request" in note
    assert "ANSWERED" not in note




@pytest.mark.parametrize("rollback", [False, True])
async def test_review_yields_ownership_only_after_commit(
    async_tool_database, monkeypatch: pytest.MonkeyPatch, rollback: bool,
) -> None:
    from muad_agent_runtime.application import human_question
    from muad_agent_runtime.application.async_tools.continuation_service import (
        ExecutionLifecycle,
        bind_execution_lifecycle,
        reset_execution_lifecycle,
    )

    from agent_runtime.test_clock_and_checkpoint_folding import _capture_sql

    factory, run, identity, submission_id = await source(async_tool_database)
    question = HumanQuestion(factory, identity, submission_id, None)
    progress = RunnerCheckpoint(pending_reviews=({"tool_call_id": "review", "reason": "check"},))
    lifecycle = ExecutionLifecycle()
    token = bind_execution_lifecycle(lifecycle)

    async def fail_notification(*args, **kwargs):
        assert lifecycle.yield_in_progress
        raise RuntimeError("notification failed")

    try:
        if rollback:
            monkeypatch.setattr(human_question, "_notify_waiting_confirmation", fail_notification)
            with pytest.raises(RuntimeError, match="notification failed"):
                await question.suspend(progress)
        else:
            with _capture_sql(async_tool_database) as statements:
                await question.suspend(progress)
            assert not any("FROM runtime.run_interrupt" in sql for sql in statements)
    finally:
        reset_execution_lifecycle(token)
    assert lifecycle.active_yield is not rollback
    assert not lifecycle.yield_in_progress
    async with factory() as session:
        interrupt = await session.scalar(select(RunInterrupt.id).where(
            RunInterrupt.tenant_id == run.tenant_id, RunInterrupt.run_id == run.id,
        ))
        assert (interrupt is None) == rollback


async def test_suspend_command_review_writes_text_prompt_not_card(
    async_tool_database,
) -> None:
    """审核待确认落一条 `ASSISTANT_MESSAGE` 文本提示，不产 `INTERRUPT_REQUIRED`/卡片。

    `ask_user` 改普通文本问答后，review 待确认与普通问答同构：RUN 挂起后用户看到
    一条命令原文 + 原因 + 回复指引的文本，且 RunInterrupt 不再携带 approve/reject 卡片选项。
    """
    factory, run, identity, submission_id = await source(async_tool_database)
    question = HumanQuestion(factory, identity, submission_id, None)
    checkpoint = RunnerCheckpoint(
        pending_reviews=(
            {
                "reason": "命中破坏性操作",
                "frozen_args": {"command": "rm -rf /data"},
            },
        )
    )
    await question.suspend(checkpoint)

    async with factory() as session:
        interrupt = await session.scalar(
            select(RunInterrupt).where(RunInterrupt.run_id == run.id)
        )
        rows = (
            await session.scalars(
                select(CanonicalEvent).where(CanonicalEvent.run_id == run.id)
            )
        ).all()

    assert interrupt is not None
    assert interrupt.interrupt_type == "COMMAND_REVIEW"
    assert interrupt.options_json == [], "review 待确认不再携带卡片选项"
    assert interrupt.proposal_json == {
        "command": "rm -rf /data",
        "reason": "命中破坏性操作",
        "tool_call_id": "",
    }

    prompts = [row for row in rows if row.event_type == "ASSISTANT_MESSAGE"]
    assert len(prompts) == 1
    assert prompts[0].stream_type == "message.completed"
    text = prompts[0].payload_json["text"]
    assert "rm -rf /data" in text
    assert "命中破坏性操作" in text
    assert "批准" in text and "拒绝" in text
    assert all(row.event_type != "INTERRUPT_REQUIRED" for row in rows)


@pytest.mark.asyncio
async def test_suspend_review_writes_synthetic_result_and_completes_round(
    async_tool_database,
) -> None:
    """方案甲端到端：带声明命令的挂起不崩，补一条 COMMAND_REVIEW_PENDING 合成结果，
    且不写审计行。修复前 _ensure_complete_round 会因"声明无结果"抛 ValueError。"""
    factory, run, identity, submission_id = await source(async_tool_database)

    # 种一条 ASSISTANT_TURN，声明一个工具调用 call_x（完整回合校验要求它有结果）。
    async with factory.begin() as session:
        await EventWriter(session).append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            submission_id=submission_id,
            event_type="ASSISTANT_TURN",
            payload={"tool_calls": [{"id": "call_x", "name": "execute"}]},
        )

    question = HumanQuestion(factory, identity, submission_id, None)
    checkpoint = RunnerCheckpoint(
        pending_reviews=(
            {
                "tool_call_id": "call_x",
                "tool_name": "execute",
                "reason": "命中破坏性操作",
                "frozen_args": {"command": "rm -rf /data"},
            },
        )
    )
    # 修复前此处会因完整回合校验抛 ValueError。
    await question.suspend(checkpoint)

    async with factory() as session:
        rows = (
            await session.scalars(
                select(CanonicalEvent).where(CanonicalEvent.run_id == run.id)
            )
        ).all()

    synthetic = [
        r
        for r in rows
        if r.event_type == "TOOL_CALL"
        and (r.payload_json or {}).get("tool_call_id") == "call_x"
    ]
    assert len(synthetic) == 1, "应为被拦命令补一条合成结果"
    payload = synthetic[0].payload_json
    assert payload["status"] == "BLOCKED"
    assert payload["handler_entered"] is False
    assert payload["outcome"]["error_code"] == "COMMAND_REVIEW_PENDING"
    assert synthetic[0].stream_type is None, "合成事件不作为 tool.completed 推前端"
