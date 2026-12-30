"""[S-13] Runtime 队列/等待年龄/内存 backlog 与有界准入（TASK-005）。

真实边界：真实 PostgreSQL（隔离库 + alembic head）里的 `runtime.run_record` /
`memory_consolidation_job` 行；不 mock 计数与时间（排队年龄由 PG `now()` 计算）。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime import metrics as runtime_metrics
from muad_agent_runtime.application import capacity_metrics
from muad_agent_runtime.application.capacity_metrics import (
    CapacityGauges,
    publish_capacity_gauges,
    read_capacity_gauges,
)
from muad_agent_runtime.application.run_service import (
    AdmissionQueueFull,
    BoundedAdmissionGate,
    process_admission_gate,
)
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure import db_timing
from muad_agent_runtime.infrastructure.models.runtime import (
    Conversation,
    MemoryConsolidationJob,
    RunRecord,
    RunStatus,
)
from muad_api import metrics, render_metrics
from sqlalchemy import text

from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration

TENANT = "e2e-runtime-capacity"
USER = uuid.UUID("11111111-1111-1111-1111-111111111111")
AGENT = uuid.UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture
async def capacity_db(
    async_tool_datastore: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, str]]:
    monkeypatch.setenv("DATABASE_URL", async_tool_datastore["database_url"])
    monkeypatch.setenv("REDIS_URL", async_tool_datastore["redis_url"])
    await runtime_db.dispose_engine()
    try:
        yield async_tool_datastore
    finally:
        await runtime_db.dispose_engine()


@pytest.mark.unit
def test_invalid_timings_never_become_zero_samples_or_expose_untrusted_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    for invalid in (-0.12, float("nan"), float("inf")):
        runtime_metrics.record_latency(runtime_metrics.DB_CONNECTION_HOLD_SECONDS, invalid)
    runtime_metrics.record_latency("unlisted", -1, {"status": "private"})
    samples = render_metrics().splitlines()
    assert 'runtime_invalid_latency_total{stage="db_connection_hold_seconds"} 3' in samples
    assert 'runtime_invalid_latency_total{stage="unknown"} 1' in samples
    assert all("unlisted" not in sample and "private" not in sample for sample in samples)
    assert not any(sample.startswith("db_connection_hold_seconds_") for sample in samples)
    runtime_metrics.record_latency(runtime_metrics.DB_CONNECTION_HOLD_SECONDS, 0.0)
    assert "db_connection_hold_seconds_count 1" in render_metrics().splitlines()


async def test_runtime_pool_timing_failure_does_not_change_checkout_or_return(
    capacity_db: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list[str] = []

    def fail_recording(name: str, elapsed: float) -> None:
        attempts.append(name)
        raise ValueError("metrics unavailable")

    monkeypatch.setattr(db_timing, "record_latency", fail_recording)
    engine = runtime_db.get_engine()
    async with engine.connect() as connection:
        assert await connection.scalar(text("SELECT 1")) == 1
    assert attempts == ["db_pool_checkout_seconds", "db_connection_hold_seconds"]
    assert isinstance(engine.pool, db_timing.TimedAsyncAdaptedQueuePool)
    assert engine.pool.checkedout() == 0


def _run(
    *,
    status: RunStatus,
    queue_stage: str | None,
    queued_at: datetime | None,
) -> RunRecord:
    return RunRecord(
        tenant_id=TENANT,
        conversation_id=uuid.uuid4(),
        user_id=USER,
        agent_id=AGENT,
        status=status,
        input_text="capacity",
        trace_id=uuid.uuid4().hex,
        queue_stage=queue_stage,
        queued_at=queued_at,
        queue_deadline_at=(queued_at + timedelta(seconds=300)) if queued_at else None,
    )


async def _seed_capacity_rows() -> None:
    async with runtime_db.get_session_factory()() as session:
        now = datetime.now(UTC)
        conversations: list[Conversation] = []
        runs: list[RunRecord] = []
        for stage, status in (("WAITING_RUNTIME", RunStatus.CREATED), ("WAITING_RUNTIME", RunStatus.CREATED)):
            conversation = Conversation(tenant_id=TENANT, user_id=USER, agent_id=AGENT)
            conversations.append(conversation)
            runs.append(_run(status=status, queue_stage=stage, queued_at=now - timedelta(seconds=10)))
        conversation = Conversation(tenant_id=TENANT, user_id=USER, agent_id=AGENT)
        conversations.append(conversation)
        runs.append(_run(status=RunStatus.RUNNING, queue_stage=None, queued_at=None))
        session.add_all(conversations)
        await session.flush()
        for run, conversation in zip(runs, conversations, strict=True):
            run.conversation_id = conversation.id
        session.add_all(runs)
        await session.flush()
        # memory backlog：PENDING 2 / RUNNING 1 / RETRY 1
        for index, status in enumerate(("PENDING", "PENDING", "RUNNING", "RETRY")):
            session.add(
                MemoryConsolidationJob(
                    tenant_id=TENANT,
                    run_id=uuid.uuid4(),
                    snapshot_id=uuid.uuid4(),
                    conversation_id=conversations[0].id,
                    user_id=USER,
                    through_seq=index + 1,
                    status=status,
                    enqueued_scope_revision=0,
                )
            )
        await session.commit()


async def _cleanup_capacity_rows() -> None:
    from sqlalchemy import delete

    async with runtime_db.get_session_factory()() as session:
        await session.execute(
            delete(MemoryConsolidationJob).where(MemoryConsolidationJob.tenant_id == TENANT)
        )
        await session.execute(delete(RunRecord).where(RunRecord.tenant_id == TENANT))
        await session.execute(delete(Conversation).where(Conversation.tenant_id == TENANT))
        await session.commit()


async def test_s13_capacity_gauges_read_real_queue_and_memory_rows(
    capacity_db: dict[str, str],
) -> None:
    await _cleanup_capacity_rows()
    await _seed_capacity_rows()
    try:
        gauges = await read_capacity_gauges(
            runtime_db.get_session_factory(), tenant_id=TENANT
        )
        assert gauges.queue_depth["WAITING_RUNTIME"] == 2
        assert gauges.queue_depth["WAITING_MODEL"] == 0
        assert gauges.oldest_queue_age_sec["WAITING_RUNTIME"] >= 9.0
        assert gauges.execution_inflight == 1
        assert gauges.open_runs == 3
        assert gauges.memory_jobs == {"PENDING": 2, "RUNNING": 1, "RETRY": 1}

        publish_capacity_gauges(gauges)
        rendered = render_metrics()
        for name in (
            "runtime_queue_depth",
            "runtime_oldest_queue_age_seconds",
            "runtime_execution_inflight",
            "runtime_open_runs",
            "runtime_memory_job_queue",
            "runtime_admission_inflight",
            "runtime_admission_waiting",
        ):
            assert name in rendered, f"{name} 未发布到 /metrics"
    finally:
        await _cleanup_capacity_rows()


async def test_s13_admission_gate_rejects_when_queue_is_full() -> None:
    gate = BoundedAdmissionGate(limit=1, queue_limit=0)
    async with gate:
        with pytest.raises(AdmissionQueueFull):
            async with gate:
                pass
        assert gate.stats.inflight == 1
        assert gate.stats.waiting == 0


async def test_s13_admission_gate_bounds_waiters() -> None:
    gate = BoundedAdmissionGate(limit=1, queue_limit=1)
    release = asyncio.Event()
    entered = asyncio.Event()

    async def holder() -> None:
        async with gate:
            entered.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await entered.wait()
    waiter_started = asyncio.Event()

    async def waiter() -> None:
        async with gate:
            waiter_started.set()

    queued = asyncio.create_task(waiter())
    await asyncio.sleep(0.05)
    assert gate.stats.waiting == 1, gate.stats
    with pytest.raises(AdmissionQueueFull):
        async with gate:
            pass
    release.set()
    await task
    await queued
    assert waiter_started.is_set()


async def test_s13_memory_enqueue_is_bounded_by_queue_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory backlog 到上限后不再入队：不阻塞已完成 Run，也不让 job 无限增长。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from muad_agent_runtime.application.memory_job_enqueue import _insert

    monkeypatch.setenv("MEMORY_CONSOLIDATION_QUEUE_MAX", "2")
    session = AsyncMock()
    session.scalar.return_value = 2
    run = SimpleNamespace(tenant_id="t-cap")
    assert await _insert(session, run, 1) is False
    # 只做了队列计数查询；没有继续读 snapshot/插入 job。
    assert session.scalar.await_count == 1


async def _seed_capacity_history(now: datetime) -> None:
    async with runtime_db.get_session_factory()() as session:
        conversation_id = await session.scalar(
            sa.select(Conversation.id).where(Conversation.tenant_id == TENANT).limit(1)
        )
        assert conversation_id is not None
        await session.execute(
            sa.insert(RunRecord),
            [
                dict(
                    tenant_id=TENANT, conversation_id=conversation_id, user_id=USER, agent_id=AGENT,
                    status=status, input_text="history", trace_id=uuid.uuid4().hex,
                    queue_stage="WAITING_MODEL", queued_at=now - timedelta(days=1),
                )
                for status in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED)
                for _ in range(512)
            ],
        )
        await session.execute(
            sa.update(MemoryConsolidationJob)
            .where(MemoryConsolidationJob.tenant_id == TENANT)
            .values(next_attempt_at=now + timedelta(days=1), lease_until=now + timedelta(hours=1))
        )
        await session.execute(
            sa.insert(MemoryConsolidationJob),
            [
                dict(
                    tenant_id=TENANT, conversation_id=conversation_id, user_id=USER, run_id=uuid.uuid4(),
                    snapshot_id=uuid.uuid4(), through_seq=seq, status=status, enqueued_scope_revision=0,
                )
                for status in ("PENDING", "DONE", "SKIPPED", "FAILED")
                for seq in range(1, 129)
            ],
        )
        await session.commit()


async def _seed_capacity_queues(now: datetime) -> None:
    runtime = _run(status=RunStatus.CREATED, queue_stage="WAITING_RUNTIME", queued_at=now - timedelta(days=1))
    model = _run(status=RunStatus.RUNNING, queue_stage="WAITING_MODEL", queued_at=None)
    model.create_time = now - timedelta(hours=1)
    deleted = _run(status=RunStatus.RUNNING, queue_stage="WAITING_MODEL", queued_at=now - timedelta(days=2))
    deleted.is_deleted = True
    runs = [
        runtime, model, deleted,
        _run(status=RunStatus.WAITING_TOOL, queue_stage=None, queued_at=None),
        _run(status=RunStatus.WAITING_INPUT, queue_stage=None, queued_at=None),
    ]
    async with runtime_db.get_session_factory()() as session:
        session.add_all(
            Conversation(id=run.conversation_id, tenant_id=TENANT, user_id=USER, agent_id=AGENT)
            for run in runs
        )
        await session.flush()
        session.add_all(runs)
        await session.commit()


async def test_capacity_filters_before_aggregation_in_one_query(capacity_db: dict[str, str]) -> None:
    factory = runtime_db.get_session_factory()
    async with factory() as session:
        now = await session.scalar(sa.select(sa.func.statement_timestamp()))
    assert isinstance(now, datetime)
    await _seed_capacity_rows()
    await _seed_capacity_history(now)
    await _seed_capacity_queues(now)
    empty = await read_capacity_gauges(factory, tenant_id=f"{TENANT}-empty")
    assert empty.queue_depth == empty.oldest_queue_age_sec == {"WAITING_RUNTIME": 0, "WAITING_MODEL": 0}
    assert empty.execution_inflight == empty.open_runs == 0
    assert empty.memory_jobs == {"PENDING": 0, "RUNNING": 0, "RETRY": 0}
    with capture_sql(runtime_db.get_engine()) as statements:
        async with process_admission_gate():
            gauges = await read_capacity_gauges(factory, tenant_id=TENANT)
    [statement] = statements
    sql = " ".join(statement.lower().split())
    assert sql.startswith("select ") and "statement_timestamp()" in sql
    run_where = sql.partition("from runtime.run_record where ")[2]
    assert sql.count("run_record.status in (") == run_where.count("run_record.status in (") == 1
    memory_where = sql.partition("from runtime.memory_consolidation_job where ")[2].partition("group by")[0]
    assert "run_record.is_deleted = false" in run_where
    assert "memory_consolidation_job.is_deleted = false" in memory_where
    assert "memory_consolidation_job.status in (" in memory_where
    assert " or " in memory_where and "memory_consolidation_job.status =" in memory_where
    assert gauges.queue_depth == {"WAITING_RUNTIME": 3, "WAITING_MODEL": 1}
    assert gauges.open_runs == 7 and gauges.execution_inflight == 1
    assert gauges.memory_jobs == {"PENDING": 130, "RUNNING": 1, "RETRY": 1}
    assert gauges.admission_inflight == 1 and gauges.admission_waiting == 0
    # 两队列分别用 queued_at、create_time 反推同一条 SELECT 的数据库时间。
    async with factory() as session:
        end = await session.scalar(sa.select(sa.func.statement_timestamp()))
    ages = gauges.oldest_queue_age_sec
    sampled = now - timedelta(days=1) + timedelta(seconds=ages["WAITING_RUNTIME"])
    assert now <= sampled <= end
    assert sampled == now - timedelta(hours=1) + timedelta(seconds=ages["WAITING_MODEL"])


async def test_capacity_loop_recovers_after_read_then_publish_failure(
    capacity_db: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    await _seed_capacity_rows()
    engine = runtime_db.get_engine().sync_engine
    reads = 0
    attempts: list[tuple[int, int, int]] = []
    recovered = asyncio.Event()

    def fail_first_read(*args: object) -> None:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise TimeoutError("capacity read")

    def publish(gauges: CapacityGauges) -> None:
        attempts.append((reads, engine.pool.checkedout(), gauges.open_runs))
        if len(attempts) == 1:
            raise RuntimeError("capacity publish")
        recovered.set()

    monkeypatch.setattr(capacity_metrics, "publish_capacity_gauges", publish)
    sa.event.listen(engine, "before_cursor_execute", fail_first_read)
    task = asyncio.create_task(
        capacity_metrics.capacity_metrics_loop(
            runtime_db.get_session_factory(), tenant_id=TENANT, interval_sec=0.01
        )
    )
    try:
        await asyncio.wait_for(recovered.wait(), timeout=5)
    finally:
        task.cancel()
        sa.event.remove(engine, "before_cursor_execute", fail_first_read)
        with pytest.raises(asyncio.CancelledError):
            await task
    assert attempts == [(2, 0, 3), (3, 0, 3)]
    assert engine.pool.checkedout() == 0
    warnings = [r for r in caplog.records if r.getMessage() == "capacity_metrics_sample_failed"]
    assert [r.levelname for r in warnings] == ["WARNING", "WARNING"]
