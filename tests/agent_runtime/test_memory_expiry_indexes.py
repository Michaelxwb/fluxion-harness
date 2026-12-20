"""TASK-017: global partial indexes and narrow reads for memory expiry/confirmation/claim."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.memory_expiry import expire_memories
from muad_agent_runtime.application.memory_jobs import _eligible
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    MemoryConsolidationJob,
    RunInterrupt,
    UserMemory,
)
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection, ExecutionContext

from agent_runtime.conftest import TenantContext

pytestmark = pytest.mark.integration


def _capture_sql() -> tuple[list[str], Callable[[], None]]:
    statements: list[str] = []
    bind = get_engine().sync_engine

    def listener(
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        del conn, cursor, parameters, context, executemany
        statements.append(statement)

    event.listen(bind, "before_cursor_execute", listener)

    def stop() -> None:
        event.remove(bind, "before_cursor_execute", listener)

    return statements, stop


async def _explain(statement: sa.Select[object] | sa.ClauseElement) -> str:
    sql = str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    async with get_engine().connect() as connection:
        await connection.execute(sa.text("SET enable_seqscan = off"))
        try:
            plan = await connection.scalar(sa.text("EXPLAIN (FORMAT JSON) " + sql))
        finally:
            await connection.execute(sa.text("SET enable_seqscan = on"))
    return json.dumps(plan)


async def test_memory_expiry_uses_global_index_and_narrow_candidate_select(
    tenant: TenantContext,
) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            sa.text(
                "INSERT INTO runtime.user_memory (tenant_id,user_id,memory_key,category,"
                "content_json,author,expires_at,explicit_request,confirmation_event_id,write_policy)"
                " VALUES (:tenant,:user,'legacy.note','PREFERENCE',CAST(:content AS jsonb),"
                "'AGENT',now()-interval '1 day',false,NULL,'SERVER_CONTROLLED')"
            ),
            {
                "tenant": tenant.tenant_id,
                "user": tenant.platform_user_id,
                "content": '{"note": "expired"}',
            },
        )
        await session.commit()
    statements, stop = _capture_sql()
    try:
        assert await expire_memories(get_session_factory()) == 1
    finally:
        stop()
    candidate_sql = next(
        sql
        for sql in statements
        if "FROM runtime.user_memory" in sql
        and "runtime.user_memory.id" in sql
        and sql.lstrip().upper().startswith("SELECT")
    )
    assert "runtime.user_memory.id" in candidate_sql
    assert "runtime.user_memory.memory_key" in candidate_sql
    assert "runtime.user_memory.version" in candidate_sql
    for wide in ("content_json", "evidence_json", "source_quote", "scope_json"):
        assert wide not in candidate_sql, candidate_sql

    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(UserMemory).where(
                UserMemory.tenant_id == tenant.tenant_id,
                UserMemory.memory_key == "legacy.note",
            )
        )
    assert row is not None and row.is_deleted and row.retirement_reason == "EXPIRE"

    expiry_query = (
        sa.select(UserMemory.tenant_id, UserMemory.user_id)
        .where(
            UserMemory.is_deleted == sa.false(),
            UserMemory.expires_at <= sa.func.statement_timestamp(),
        )
        .distinct()
        .order_by(UserMemory.tenant_id, UserMemory.user_id)
        .limit(16)
    )
    assert "ix_user_memory_expiry_global" in await _explain(expiry_query)


async def test_confirmation_expiry_and_memory_claim_use_global_partial_indexes() -> None:
    confirmation_query = (
        sa.select(RunInterrupt.id)
        .where(
            RunInterrupt.interrupt_type == "MEMORY_CONFIRMATION",
            RunInterrupt.status == "WAITING",
            RunInterrupt.is_deleted == sa.false(),
            RunInterrupt.expires_at <= sa.func.statement_timestamp(),
        )
        .order_by(RunInterrupt.expires_at, RunInterrupt.id)
        .limit(100)
    )
    assert "ix_run_interrupt_confirm_expiry_global" in await _explain(confirmation_query)

    claim_query = (
        sa.select(MemoryConsolidationJob.id)
        .where(_eligible(sa.func.statement_timestamp()))
        .order_by(MemoryConsolidationJob.create_time, MemoryConsolidationJob.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    plan = await _explain(claim_query)
    assert (
        "ix_memory_job_claim_global" in plan or "ix_memory_job_lease_global" in plan
    ), plan
