"""[B-102] EventWriter→PostgreSQL：并发不重号/回滚无残留/顺序稳定/submission 归属。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunSubmission,
)


@pytest.fixture()
async def conversation():
    tenant = f"ev-{uuid.uuid4()}"
    conv_id = uuid.uuid4()
    async with get_session_factory()() as session:
        session.add(
            Conversation(
                id=conv_id,
                tenant_id=tenant,
                user_id=uuid.uuid4(),
                agent_id=uuid.uuid4(),
                status="ACTIVE",
                last_seq=0,
            )
        )
        await session.commit()
    yield {"tenant_id": tenant, "conversation_id": conv_id}
    async with get_session_factory()() as session:
        await session.execute(
            CanonicalEvent.__table__.delete().where(
                CanonicalEvent.conversation_id == conv_id
            )
        )
        await session.execute(
            Conversation.__table__.delete().where(Conversation.id == conv_id)
        )
        await session.commit()
    # conversation 清理在 submission 之前（FK：canonical_event.submission_id）



async def _write(
    conv: dict, run_id: uuid.UUID, event_type: str, *, submission_id=None
) -> int:
    from muad_agent_runtime.application.run_events import EventWriter

    async with get_session_factory()() as session:
        writer = EventWriter(session)
        seq = await writer.append(
            tenant_id=conv["tenant_id"],
            conversation_id=conv["conversation_id"],
            run_id=run_id,
            event_type=event_type,
            payload={"n": 1},
            submission_id=submission_id,
        )
        await session.commit()
    return seq


@pytest.mark.parametrize("stage", ["RUNNING", "WAITING_TOOL"])
async def test_compact_stage_replays_full_internal_and_public_status(
    conversation: dict[str, str | uuid.UUID], stage: str,
) -> None:
    from muad_agent_runtime.application.event_tail_hub import event_view
    from muad_agent_runtime.application.public_events import project_public_stream_event
    from muad_agent_runtime.application.run_events import EventWriter
    from muad_agent_runtime.application.run_service import _executor_event
    from muad_contracts.webchat import WebchatExecutionStatus
    from muad_contracts.webchat_events import WebchatStageEvent

    status = WebchatExecutionStatus.model_validate({"stage": stage, "started_at": datetime.now(UTC)})
    tenant, conv_id = conversation["tenant_id"], conversation["conversation_id"]
    assert isinstance(tenant, str) and isinstance(conv_id, uuid.UUID)
    async with get_session_factory().begin() as session:
        await EventWriter(session).append_run_stage(
            tenant_id=tenant, conversation_id=conv_id, run_id=uuid.uuid4(), status=status,
        )
    async with get_session_factory()() as session:
        rows = await EventWriter(session).list_events(conv_id, tenant_id=tenant)
    (row,) = rows
    assert set(row.payload_json) == {"stage", "started_at"}
    view = event_view(row)
    assert _executor_event(view).data == status.model_dump(mode="json")
    public = project_public_stream_event(view, {})
    assert isinstance(public, WebchatStageEvent) and public.data == status
    assert view.payload_json == row.payload_json


def test_only_bounded_identical_inline_tool_results_share_text() -> None:
    from muad_agent_runtime.application.run_events import stored_event_payload
    from muad_contracts.tool_events import restore_tool_content

    text = "查询已完成"
    long_text = text * 300
    payload = {
        "state": "COMPLETED", "tool_call_id": "c", "tool_name": "test", "content": text, "preview": text,
    }
    compact = stored_event_payload("TOOL_CALL", payload, None)
    assert "content" not in compact and restore_tool_content(compact) == payload
    for invalid in (
        {**compact, "tool_call_id": None},
        {**compact, "tool_name": None},
        {**compact, "artifacts": [{"role": "RESULT"}]},
        {**compact, "artifact_id": str(uuid.uuid4())},
        {**compact, "content_is_preview": 1},
    ):
        assert restore_tool_content(invalid) is invalid
    assert stored_event_payload("OTHER", payload, None) is payload
    assert stored_event_payload("TOOL_CALL", payload, uuid.uuid4()) is payload
    for other in (
        {**payload, "artifact_id": str(uuid.uuid4())},
        {**payload, "artifacts": [{"role": "RESULT", "artifact_id": "invalid"}]},
        {**payload, "content": long_text, "preview": long_text},
        {**payload, "preview": "[redacted]"},
        {**payload, "preview": None},
        {"state": "COMPLETED", "content": "private"},
        {"state": "COMPLETED", "preview": "truncated"},
    ):
        assert stored_event_payload("TOOL_CALL", other, None) is other
        assert restore_tool_content(other) is other


async def test_b102_concurrent_appends_no_duplicate_seq(conversation) -> None:
    """[B-102] 并发 append 不重号：conversation.last_seq 行锁单调分配。"""
    run_id = uuid.uuid4()
    seqs = await asyncio.gather(
        *[_write(conversation, run_id, f"EVENT_{i}") for i in range(8)]
    )
    assert sorted(seqs) == list(range(1, 9))

    async with get_session_factory()() as session:
        rows = (
            await session.execute(
                CanonicalEvent.__table__.select()
                .where(CanonicalEvent.conversation_id == conversation["conversation_id"])
                .order_by(CanonicalEvent.seq)
            )
        ).all()
        assert [row.seq for row in rows] == list(range(1, 9))  # 历史顺序稳定
        last_seq = await session.scalar(
            sa.select(Conversation.last_seq).where(
                Conversation.id == conversation["conversation_id"]
            )
        )
        assert last_seq == 8


async def test_b102_rollback_leaves_no_event(conversation) -> None:
    """[B-102] 回滚不留下事件且 last_seq 不推进。"""
    from muad_agent_runtime.application.run_events import EventWriter

    run_id = uuid.uuid4()
    async with get_session_factory()() as session:
        writer = EventWriter(session)
        await writer.append(
            tenant_id=conversation["tenant_id"],
            conversation_id=conversation["conversation_id"],
            run_id=run_id,
            event_type="USER_MESSAGE",
            payload={},
        )
        await session.rollback()

    async with get_session_factory()() as session:
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(CanonicalEvent).where(
                CanonicalEvent.conversation_id == conversation["conversation_id"]
            )
        )
        last_seq = await session.scalar(
            sa.select(Conversation.last_seq).where(
                Conversation.id == conversation["conversation_id"]
            )
        )
    assert count == 0
    assert last_seq == 0


async def test_b102_seq_continues_across_submissions(conversation) -> None:
    """[B-102] 跨 Run/resume（不同 submission）序号保持单调。"""
    run_one = uuid.uuid4()
    run_two = uuid.uuid4()

    # submission FK：先落 run_submission 行并取真实 id
    async with get_session_factory()() as session:
        row_one = RunSubmission(
            tenant_id=conversation["tenant_id"],
            idempotency_key=f"k-{uuid.uuid4()}",
            endpoint="create-run",
            request_fingerprint="sha256:" + "2" * 64,
            actor_user_id=uuid.uuid4(),
            status="CLOSED",
        )
        row_two = RunSubmission(
            tenant_id=conversation["tenant_id"],
            idempotency_key=f"k-{uuid.uuid4()}",
            endpoint="resume-run",
            request_fingerprint="sha256:" + "3" * 64,
            actor_user_id=uuid.uuid4(),
            status="CLOSED",
        )
        session.add_all([row_one, row_two])
        await session.commit()
        submission_one, submission_two = row_one.id, row_two.id

    seq1 = await _write(conversation, run_one, "USER_MESSAGE", submission_id=submission_one)
    seq2 = await _write(conversation, run_one, "ASSISTANT_MESSAGE", submission_id=submission_one)
    seq3 = await _write(conversation, run_two, "USER_MESSAGE", submission_id=submission_two)

    assert (seq1, seq2, seq3) == (1, 2, 3)

    async with get_session_factory()() as session:
        events = (
            await session.execute(
                CanonicalEvent.__table__.select()
                .where(CanonicalEvent.submission_id == submission_one)
                .order_by(CanonicalEvent.seq)
            )
        ).all()
        assert {row.submission_id for row in events} == {submission_one}


async def test_b102_append_many_allocates_contiguous_seqs_in_one_update(conversation) -> None:
    """批量追加：一次 last_seq 分配给出连续 seq；同 source_event_id 重放不新增行。"""
    from muad_agent_runtime.application.run_events import EventAppend, EventWriter

    tenant, conv_id = conversation["tenant_id"], conversation["conversation_id"]
    run_id = uuid.uuid4()
    source_id = uuid.uuid5(uuid.NAMESPACE_URL, f"muad:run-start:{uuid.uuid4()}")
    entries = (
        EventAppend(
            tenant_id=tenant,
            conversation_id=conv_id,
            run_id=run_id,
            event_type="RUN_CREATED",
            stream_type="run.created",
            source_event_id=source_id,
            payload={"resumed": False},
        ),
        EventAppend(
            tenant_id=tenant,
            conversation_id=conv_id,
            run_id=run_id,
            event_type="RUN_STAGE",
            stream_type="run.stage",
            payload={"status": "RUN_CREATED"},
        ),
    )
    async with get_session_factory()() as session:
        seqs = await EventWriter(session).append_many(entries)
        await session.commit()
    assert seqs == (1, 2)
    async with get_session_factory()() as session:
        assert await session.scalar(
            sa.select(Conversation.last_seq).where(Conversation.id == conv_id)
        ) == 2
        rows = (
            await session.execute(
                sa.select(CanonicalEvent.seq, CanonicalEvent.event_type).where(
                    CanonicalEvent.conversation_id == conv_id
                ).order_by(CanonicalEvent.seq)
            )
        ).all()
    assert [(int(seq), event_type) for seq, event_type in rows] == [
        (1, "RUN_CREATED"),
        (2, "RUN_STAGE"),
    ]
    # 同 source_event_id 重放：返回既有 seq，不新增行
    async with get_session_factory()() as session:
        replay = await EventWriter(session).append_many(entries[:1])
        await session.commit()
    assert replay == (1,)
    async with get_session_factory()() as session:
        assert await session.scalar(
            sa.select(sa.func.count()).select_from(CanonicalEvent).where(
                CanonicalEvent.conversation_id == conv_id
            )
        ) == 2
