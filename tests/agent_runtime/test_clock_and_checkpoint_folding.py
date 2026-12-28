"""TASK-015: Runtime checkpoint max(seq) folding and single-statement PG-clock renewal."""

from __future__ import annotations

from contextlib import contextmanager

import pytest
import sqlalchemy as sa
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_runtime.application.async_tools.continuation_service import (
    ExecutionLeaseLost,
    checkpoint_execution,
    claim_continuation,
    renew_execution,
    try_wait,
)
from muad_agent_runtime.infrastructure.models.async_tools import RunContinuation
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent

from tests.async_tool_continuations import operation, receipt, running_source

pytestmark = pytest.mark.integration


@contextmanager
def _capture_sql(engine: sa.ext.asyncio.AsyncEngine):
    statements: list[str] = []

    def before_execute(connection, cursor, statement, parameters, execution_context, executemany):
        statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", before_execute)
    try:
        yield statements
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", before_execute)


async def test_renew_execution_is_single_pg_clock_update_returning(async_tool_database) -> None:
    factory, _context, _skill, run, identity = await running_source(async_tool_database)
    with _capture_sql(async_tool_database) as statements:
        assert await renew_execution(factory, identity, lease_sec=60) is True
    assert len(statements) == 1
    sql = statements[0]
    assert "WITH LOCKED AS" in sql.upper()
    assert "FOR UPDATE" in sql.upper()
    assert "clock_timestamp()" in sql
    assert "UPDATE runtime.run_record" in sql
    assert "RETURNING" in sql.upper()
    async with factory() as session:
        row = await session.get(type(run), run.id)
        assert row is not None and row.lease_until is not None
        assert row.lease_until > row.start_time


async def test_checkpoint_folds_max_event_seq_into_insert_and_update(async_tool_database) -> None:
    factory, _context, _skill, run, identity = await running_source(async_tool_database)
    async with factory() as session, session.begin():
        for seq in (1, 2):
            session.add(
                CanonicalEvent(
                    tenant_id=run.tenant_id,
                    conversation_id=run.conversation_id,
                    run_id=run.id,
                    seq=seq,
                    event_type="USER_MESSAGE",
                    payload_json={"seq": seq},
                )
            )
    with _capture_sql(async_tool_database) as statements:
        await checkpoint_execution(
            factory, identity, RunnerCheckpoint(turns=1, consumed_event_seq=2)
        )
    writes = [sql for sql in statements if "run_continuation" in sql.lower()]
    assert any(
        sql.lstrip().upper().startswith("INSERT INTO RUNTIME.RUN_CONTINUATION")
        and "MAX(" in sql.upper()
        and "CANONICAL_EVENT.SEQ" in sql.upper()
        for sql in writes
    ), statements
    assert not any(
        sql.lstrip().upper().startswith("SELECT MAX(") for sql in statements
    ), "max(seq) must be folded into the INSERT, not a separate SELECT"
    async with factory() as session:
        saved = await session.scalar(
            sa.select(RunContinuation).where(RunContinuation.run_id == run.id)
        )
        assert saved is not None
        assert saved.context_upto_seq == 2 and saved.turns == 1

    async with factory() as session, session.begin():
        session.add(
            CanonicalEvent(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                seq=3,
                event_type="USER_MESSAGE",
                payload_json={"seq": 3},
            )
        )
    with _capture_sql(async_tool_database) as statements:
        await checkpoint_execution(
            factory, identity, RunnerCheckpoint(turns=2, consumed_event_seq=2)
        )
    updates = [sql for sql in statements if "UPDATE RUNTIME.RUN_CONTINUATION" in sql.upper()]
    assert updates and "MAX(" in updates[0].upper() and "CANONICAL_EVENT.SEQ" in updates[0].upper()
    async with factory() as session:
        saved = await session.scalar(
            sa.select(RunContinuation).where(RunContinuation.run_id == run.id)
        )
        assert saved is not None
        assert saved.context_upto_seq == 3 and saved.turns == 2


async def test_wait_and_resume_allocate_one_range_and_write_checkpoint_once(async_tool_database) -> None:
    factory, context, skill, run, identity = await running_source(async_tool_database)
    op = await operation(factory, context, skill)
    with _capture_sql(async_tool_database) as waiting:
        await try_wait(factory, identity, RunnerCheckpoint(turns=1), assistant_text="working")
    assert sum(sql.startswith("INSERT INTO runtime.run_continuation") for sql in waiting) == 1
    assert not any(sql.startswith("UPDATE runtime.run_continuation") for sql in waiting)
    assert not any("tool_result_inbox" in sql and "FOR UPDATE" in sql for sql in waiting)
    async with factory() as session:
        saved = (await session.scalars(sa.select(RunContinuation))).one()
        wait_seq = await session.scalar(sa.select(CanonicalEvent.seq).where(
            CanonicalEvent.run_id == run.id, CanonicalEvent.event_type == "RUN_WAITING_TOOL",
        ))
        assert saved.context_upto_seq == wait_seq
    await receipt(factory, run, op, {"ready": True})
    with _capture_sql(async_tool_database) as resumed:
        assert await claim_continuation(factory, instance_id="next", lease_sec=30)
    for statements in (waiting, resumed):
        assert sum(sql.startswith("UPDATE runtime.conversation SET last_seq") for sql in statements) == 1


async def test_empty_inbox_checks_execution_in_one_statement(async_tool_database) -> None:
    from dataclasses import replace

    from muad_agent_runtime.application.async_tools.materialization import materialize_results

    factory, _, _, _, identity = await running_source(async_tool_database)
    with _capture_sql(async_tool_database) as statements:
        assert await materialize_results(factory, identity) == ()
    assert len(statements) == 1
    assert "policy_json" not in statements[0]
    with pytest.raises(ExecutionLeaseLost):
        await materialize_results(factory, replace(identity, epoch=identity.epoch + 1))
