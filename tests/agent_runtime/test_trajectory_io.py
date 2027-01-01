"""Verify the trajectory projection against PostgreSQL, including the queries it actually sends."""

from uuid import uuid4

import pytest
from muad_agent_runtime.application.webchat_history import HistoryScope, WebchatHistoryService
from muad_agent_runtime.infrastructure.models.runtime import Conversation, RunRecord
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from tests.sql_capture import capture_sql

from .test_trajectory import CONVERSATION, RUN, TENANT, _artifact, _audit, _event, _interrupt

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("internal", [False, True])
async def test_trajectory_loads_only_visible_data(async_tool_database: AsyncEngine, internal: bool) -> None:
    scope = HistoryScope(TENANT, uuid4(), uuid4(), uuid4())
    factory = async_sessionmaker(async_tool_database)
    async with factory.begin() as session:
        session.add(Conversation(
            id=CONVERSATION, tenant_id=TENANT, user_id=scope.user_id, agent_id=scope.agent_id,
            channel_account_id=scope.entry_id, last_seq=3,
        ))
        await session.flush()
        session.add(RunRecord(
            id=RUN, tenant_id=TENANT, conversation_id=CONVERSATION, user_id=scope.user_id,
            agent_id=scope.agent_id, status="COMPLETED", input_text="test", trace_id="test",
        ))
        await session.flush()
        session.add_all([
            _event(3), _event(2, event_type="RUN_STAGE"), _event(1), _audit(1), _interrupt(1),
            _artifact(1), _artifact(2, artifact_type="TRANSCRIPT"),
        ])

    async with factory() as session:
        with capture_sql(async_tool_database, "SELECT") as reads:
            view = await WebchatHistoryService(session).get_trajectory(
                scope, CONVERSATION, include_internal=internal,
            )

    assert len(reads) == 5  # One ownership check and one query per section.
    sql = "\n".join(reads)
    assert "canonical_event.event_type IN" in sql
    assert "run_interrupt.options_json" not in sql and "run_interrupt.resolution_json" not in sql
    for column in ("canonical_event.payload_json", "tool_call_audit.error_message",
                   "artifact.storage_key", "artifact.metadata_json"):
        assert (column in sql) is internal
    assert [event["seq"] for event in view["events"]] == [1, 3]
    assert ("payload" in view["events"][0]) is internal
    assert ("error_message" in view["tool_audits"][0]) is internal
    assert view["interrupts"][0]["proposal"]["command"] == "iptables -L"
    assert len(view["artifacts"]) == 1
    assert ("metadata" in view["artifacts"][0]) is internal
