"""TASK-015: Worker lease renewal and checkpoint writes fold PG clock and drop wide-row updates."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_worker.application.agentic.checkpoints import ExecutionIdentity, TaskCheckpointStore
from muad_agent_worker.infrastructure import db as worker_db
from muad_agent_worker.infrastructure.models.task import TaskExecution, TaskExecutionCheckpoint
from muad_agent_worker.worker.service import WorkerLoop

from agent_worker.conftest import TenantContext
from agent_worker.helpers import fetch_task, persist_task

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


async def test_worker_renew_lease_is_single_update_returning_with_pg_clock(
    tenant: TenantContext,
) -> None:
    now = datetime.now(UTC)
    task = await persist_task(
        tenant,
        status="RUNNING",
        lease_owner="worker-heartbeat",
        lease_until=now + timedelta(minutes=1),
        deadline_at=now + timedelta(minutes=10),
    )
    row = await fetch_task(tenant, task.id)
    worker = WorkerLoop(tenant.session_factory, tenant.settings, instance_id="worker-heartbeat")
    with _capture_sql(worker_db.get_engine()) as statements:
        renewal = await worker._renew_lease(task.id, lease_epoch=row.lease_epoch)
    assert renewal.owned is True and renewal.cancel_requested is False and renewal.expired is False
    assert len(statements) == 1
    sql = statements[0]
    assert sql.lstrip().upper().startswith("WITH LOCKED AS MATERIALIZED")
    assert "UPDATE TASK.TASK_EXECUTION" in sql.upper()
    assert "RETURNING" in sql.upper()
    assert "clock_timestamp()" in sql.lower()
    updated = await fetch_task(tenant, task.id)
    assert updated.lease_until is not None and updated.lease_until > now

    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskExecution)
            .where(TaskExecution.id == task.id)
            .values(lease_until=now - timedelta(seconds=1))
        )
    lost = await worker._renew_lease(task.id, lease_epoch=row.lease_epoch)
    assert lost.owned is False


async def test_task_checkpoint_store_inserts_without_wide_row_update_or_checkpoint_lock(
    tenant: TenantContext,
) -> None:
    now = datetime.now(UTC)
    task = await persist_task(
        tenant,
        status="RUNNING",
        lease_owner="worker-checkpoint",
        lease_until=now + timedelta(minutes=2),
    )
    row = await fetch_task(tenant, task.id)
    assert not hasattr(TaskExecution, "last_checkpoint_id")
    store = TaskCheckpointStore(
        tenant.session_factory,
        ExecutionIdentity(tenant.tenant_id, task.id, "worker-checkpoint", row.lease_epoch),
    )
    with _capture_sql(worker_db.get_engine()) as statements:
        await store.persist(RunnerCheckpoint(turns=1, tool_calls=0))
    assert any(
        sql.lstrip().upper().startswith("INSERT INTO TASK.TASK_EXECUTION_CHECKPOINT")
        and "MAX(" in sql.upper()
        and "CHECKPOINT_NO" in sql.upper()
        for sql in statements
    ), statements
    assert not any(
        sql.lstrip().upper().startswith("UPDATE TASK.TASK_EXECUTION")
        for sql in statements
    ), "checkpoint must not write the wide execution row"
    assert not any(
        "FOR UPDATE" in sql.upper() and "TASK_EXECUTION_CHECKPOINT" in sql.upper()
        for sql in statements
    ), "latest checkpoint lookup must not take a second lock"
    with _capture_sql(worker_db.get_engine()) as statements:
        await store.persist(RunnerCheckpoint(turns=2, tool_calls=0))
    async with tenant.session_factory() as session:
        checkpoints = list(
            await session.scalars(
                sa.select(TaskExecutionCheckpoint)
                .where(TaskExecutionCheckpoint.execution_id == task.id)
                .order_by(TaskExecutionCheckpoint.checkpoint_no)
            )
        )
    assert [item.checkpoint_no for item in checkpoints] == [1, 2]
    assert checkpoints[1].state_json["turns"] == 2
