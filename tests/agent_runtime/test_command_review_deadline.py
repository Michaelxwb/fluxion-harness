"""RULE-09：人工审核到期默认拒绝，落明确 outcome（真实 PG）。"""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application import run_deadline
from muad_agent_runtime.application.adjudication.card import COMMAND_REVIEW_INTERRUPT
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    RunInterrupt,
    RunRecord,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.async_tool_submissions import seed_submission

pytestmark = pytest.mark.integration


@pytest.fixture
def runtime_factory(async_tool_database) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(async_tool_database, expire_on_commit=False)


async def test_command_review_deadline_rejects_with_explicit_outcome(runtime_factory):
    _context, _skill, run = await seed_submission(runtime_factory)
    call_id = "call-deadline"
    async with runtime_factory() as session, session.begin():
        row = await session.get(RunRecord, run.id)
        assert row is not None
        row.deadline_at = sa.func.now() - timedelta(seconds=1)
        row.status = "RUNNING"
        session.add(
            RunInterrupt(
                tenant_id=run.tenant_id,
                run_id=run.id,
                conversation_id=run.conversation_id,
                interrupt_type=COMMAND_REVIEW_INTERRUPT,
                prompt_text="review required",
                status="WAITING",
                options_json=[],
                proposal_json={
                    "command": "rm -rf /",
                    "reason": "danger",
                    "tool_call_id": call_id,
                },
            )
        )

    assert await run_deadline.expire_runs(runtime_factory) == 1

    async with runtime_factory() as session:
        interrupt = await session.scalar(
            sa.select(RunInterrupt).where(RunInterrupt.run_id == run.id)
        )
        assert interrupt is not None
        assert interrupt.status == "RESOLVED"
        assert interrupt.resolution_json is not None
        assert interrupt.resolution_json["input"] == "reject"
        assert interrupt.resolution_json["tool_call_id"] == call_id
        assert interrupt.resolution_json["reason"] == "RUN_DEADLINE_EXCEEDED"
        failed = await session.get(RunRecord, run.id)
        assert failed is not None
        assert failed.status == "FAILED" and failed.error_code == "RUN_DEADLINE_EXCEEDED"

        # O-1：到期拒绝必须落一条 canonical 事件，历史/SSE 才能感知，而不是只有 RUN_FAILED。
        resolved_event = await session.scalar(
            sa.select(CanonicalEvent).where(
                CanonicalEvent.run_id == run.id,
                CanonicalEvent.event_type == "COMMAND_REVIEW_RESOLVED",
            )
        )
        assert resolved_event is not None
        assert resolved_event.payload_json["outcome"] == "reject"
        assert resolved_event.payload_json["tool_call_id"] == call_id

        # 8+10：再用普通助手消息呈现，公共 SSE/历史与模型上下文都能看到“超时拒绝”。
        # 通用到期文案（`write_maintenance_failure`）也是一条 ASSISTANT_MESSAGE（stream_type 为空），
        # 这里按本需求专有的 `stream_type="message.completed"` 精确锚定“命令审核超时”那条。
        notice = await session.scalar(
            sa.select(CanonicalEvent).where(
                CanonicalEvent.run_id == run.id,
                CanonicalEvent.event_type == "ASSISTANT_MESSAGE",
                CanonicalEvent.stream_type == "message.completed",
            )
        )
        assert notice is not None
        assert "命令审核超时" in notice.payload_json["text"]
        assert "拒绝" in notice.payload_json["text"]
