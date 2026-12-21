"""TASK-015: background pump/control fold PG clock lookups and avoid empty cursor double scans."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime

import httpx
import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.async_tools.control_dispatcher import ControlDispatcher
from muad_agent_runtime.application.message_delivery_pump import (
    DeliveryPumpPolicy,
    MessageDeliveryPump,
)
from sqlalchemy.ext.asyncio import async_sessionmaker

pytestmark = pytest.mark.integration


@contextmanager
def _capture_sql(engine):
    statements: list[str] = []

    def before_execute(connection, cursor, statement, parameters, execution_context, executemany):
        statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", before_execute)
    try:
        yield statements
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", before_execute)


def _policy() -> DeliveryPumpPolicy:
    return DeliveryPumpPolicy(
        concurrency=1,
        timeout_sec=1.0,
        lease_sec=5,
        poll_sec=0.01,
        batch_size=8,
        retry_base_sec=0.01,
        retry_cap_sec=0.02,
        max_attempts=3,
    )


async def test_message_delivery_pump_folds_clock_into_sql(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    pump = MessageDeliveryPump(lambda: factory, None, None, _policy())  # type: ignore[arg-type]
    with _capture_sql(async_tool_database) as statements:
        assert await pump.claim_due(limit=1) == []
    assert statements, "claim_due must execute SQL"
    assert not any(
        sql.lstrip().upper().startswith("SELECT STATEMENT_TIMESTAMP()")
        for sql in statements
    ), statements
    assert any("statement_timestamp()" in sql.lower() for sql in statements)


async def test_control_dispatcher_uses_pg_clock_and_does_not_rescan_empty_cursor(
    async_tool_database, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    dispatcher = ControlDispatcher(factory, client, "http://worker.invalid")
    try:
        with _capture_sql(async_tool_database) as statements:
            assert await dispatcher.run_once() == 0
        assert statements
        assert not any(
            sql.lstrip().upper().startswith("SELECT STATEMENT_TIMESTAMP()")
            for sql in statements
        )
        assert any("statement_timestamp()" in sql.lower() for sql in statements)

        calls: list[int] = []

        async def empty_candidates(session, now, operation_id):
            calls.append(1)
            return []

        monkeypatch.setattr(dispatcher, "_candidates", empty_candidates)
        now = datetime.now(UTC)
        dispatcher._cursor = (now, now, uuid.uuid4())
        assert await dispatcher.claim() == []
        assert len(calls) == 1, "empty cursor batch must not rescan in the same tick"
        assert dispatcher._cursor is None
    finally:
        await client.aclose()


async def test_control_dispatcher_claim_sql_uses_pg_clock_not_wall_time(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    client = httpx.AsyncClient()
    dispatcher = ControlDispatcher(factory, client, "http://worker.invalid")
    try:
        with _capture_sql(async_tool_database) as statements:
            assert await dispatcher.claim() == []
        select_sql = next(sql for sql in statements if "tool_control_outbox" in sql.lower())
        assert "statement_timestamp()" in select_sql.lower()
    finally:
        await client.aclose()
