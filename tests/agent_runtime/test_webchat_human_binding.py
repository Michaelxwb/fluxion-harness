"""WebChat question cards bind one interrupt and never replay a closed one."""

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
            event_type="INTERRUPT_REQUIRED",
            stream_type="interrupt.required",
            payload={
                "interrupt_id": str(interrupt_id),
                "prompt": "选择设备",
                "text_prompt": "选择设备\n\n1. 设备一\n\n/stop",
                "options": ["设备一"],
                "confirmation": {
                    "submission_id": str(interrupt_id),
                    "source_event_id": str(interrupt_id),
                },
            },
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


async def test_open_generic_question_is_replayed(
    client: AsyncClient, tenant: TenantContext
) -> None:
    run_id, _interrupt_id = await _seed_question_run(tenant)
    assert "interrupt.required" in await _event_types(client, tenant, run_id)


async def test_closed_generic_question_is_not_replayed(
    client: AsyncClient, tenant: TenantContext
) -> None:
    run_id, interrupt_id = await _seed_question_run(tenant)
    async with get_session_factory()() as session, session.begin():
        row = await session.get(RunInterrupt, interrupt_id)
        assert row is not None
        row.status = "RESOLVED"
        row.resolution_json = {"input": "选 1", "selections": []}

    events = await _event_types(client, tenant, run_id)
    assert "interrupt.required" not in events
    assert "run.completed" in events
