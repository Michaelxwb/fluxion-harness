"""WebChat 题干是普通完成消息：作为历史事实重放，不随中断状态消失。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    Conversation,
    RunInterrupt,
    RunRecord,
)

from agent_runtime.conftest import TenantContext, parse_sse


def _headers(tenant: TenantContext) -> dict[str, str]:
    return {"X-Tenant-Id": tenant.tenant_id}


async def _seed_question_run(tenant: TenantContext) -> tuple[uuid.UUID, uuid.UUID]:
    async with get_session_factory()() as session, session.begin():
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="COMPLETED",
            input_text="question",
            start_time=datetime.now(UTC),
            deadline_at=datetime.now(UTC) + timedelta(minutes=2),
            trace_id=uuid.uuid4().hex,
        )
        session.add(run)
        await session.flush()
        interrupt_id = uuid.uuid4()
        session.add(
            RunInterrupt(
                id=interrupt_id,
                tenant_id=tenant.tenant_id,
                run_id=run.id,
                conversation_id=conversation.id,
                interrupt_type="HUMAN_INPUT",
                prompt_text="选择设备",
                options_json=[{"id": "d1", "name": "设备一"}],
                proposal_json={"allow_custom": False, "multi_select": False},
                status="WAITING",
                expires_at=datetime.now(UTC) + timedelta(minutes=2),
            )
        )
        writer = EventWriter(session)
        await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            run_id=run.id,
            event_type="ASSISTANT_MESSAGE",
            stream_type="message.completed",
            payload={"text": "选择设备\n\n1. 设备一\n\n回复编号或选项内容。"},
        )
        await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            run_id=run.id,
            event_type="RUN_COMPLETED",
            stream_type="run.completed",
            payload={"status": "COMPLETED", "final_text": "done"},
        )
    return run.id, interrupt_id


async def _event_types(client: AsyncClient, tenant: TenantContext, run_id: uuid.UUID) -> list[str]:
    response = await client.get(f"/v1/runs/{run_id}/events", headers=_headers(tenant))
    assert response.status_code == 200, response.text
    return [str(event["type"]) for event in parse_sse(response.text)]


async def test_completed_question_message_is_replayed_independently_of_interrupt_state(
    client: AsyncClient, tenant: TenantContext
) -> None:
    """题干已经是一条历史消息：中断被回答后仍然重放，不再靠中断存活态过滤。"""
    run_id, interrupt_id = await _seed_question_run(tenant)
    async with get_session_factory()() as session, session.begin():
        row = await session.get(RunInterrupt, interrupt_id)
        assert row is not None
        row.status = "RESOLVED"
        row.resolution_json = {"input": "选 1", "selections": []}

    events = await _event_types(client, tenant, run_id)
    assert "message.completed" in events
    assert "run.completed" in events
