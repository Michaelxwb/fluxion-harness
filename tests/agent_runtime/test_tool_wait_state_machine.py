"""B-04/B-05: real PostgreSQL generations, checkpoints and execution guards."""

import asyncio
import json
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from muad_agent_core.agent.continuation import RunnerCheckpoint, WaitDecision
from muad_agent_core.agent.runner import AgentPolicy, AgentRunner, AgentRunRequest, AgentRunStatus
from muad_agent_core.model import ModelMessage, ModelRequest, ModelResponse, ModelRole, ModelToolCall
from muad_agent_core.tools import ToolCall, ToolDefinition, ToolEffect, ToolRegistry, ToolResult
from muad_agent_runtime.application import run_service
from muad_agent_runtime.application.async_tools import continuation_pump
from muad_agent_runtime.application.async_tools.continuation_pump import ContinuationPump
from muad_agent_runtime.application.async_tools.continuation_service import (
    CANDIDATE_PAGE_SIZE,
    ClaimCursor,
    ContinuationCandidate,
    ExecutionLeaseLost,
    LaunchCandidate,
    _lock_page,
    checkpoint_execution,
    claim_candidate,
    claim_continuation,
    continuation_candidates,
    renew_execution,
    try_wait,
)
from muad_agent_runtime.application.async_tools.materialization import materialize_results
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.context_builder import DbBackedContextBuilder
from muad_agent_runtime.application.execution_checkpoint import checkpoint_of
from muad_agent_runtime.application.executor import (
    AgentRunnerExecutor,
    ExecutorEvent,
    ExecutorFactory,
    ExecutorRequest,
)
from muad_agent_runtime.application.run_submission import ENDPOINT_CREATE_RUN, RunSubmissionService
from muad_agent_runtime.application.runtime_wakeup import RuntimeWakeupHint
from muad_agent_runtime.application.task_client import TaskSubmissionContext
from muad_agent_runtime.infrastructure.models.async_tools import RunContinuation, ToolOperation
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunRecord,
    RunSubmission,
    RuntimeSnapshot,
)
from muad_contracts import OperationWatermark, ResolvedSkill, RunStatus
from muad_contracts.platform_settings import NullPlatformSettingsClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from agent_runtime.conftest import FakeResolveClient
from tests.async_tool_continuations import operation, receipt, running_source
from tests.async_tool_slots import occupy_slot


async def _ready_waiter(engine: AsyncEngine) -> RunRecord:
    factory, context, skill, run, identity = await running_source(engine)
    op = await operation(factory, context, skill)
    assert await try_wait(factory, identity, RunnerCheckpoint()) == WaitDecision.WAIT
    await receipt(factory, run, op, {"ready": True})
    return run


async def _queued_runs(engine: AsyncEngine, count: int) -> list[UUID]:
    factory, _, _, source, _ = await running_source(engine)
    ids = sorted(uuid4() for _ in range(count))
    conversations = {key: uuid4() for key in ids}
    timestamp = datetime.now(UTC)
    async with factory.begin() as session:
        await session.execute(sa.insert(Conversation), [
            dict(id=value, tenant_id=source.tenant_id, user_id=source.user_id, agent_id=source.agent_id)
            for value in conversations.values()
        ])
        await session.execute(sa.insert(RunRecord), [
            dict(id=key, conversation_id=conversations[key], tenant_id=source.tenant_id,
                 user_id=source.user_id, agent_id=source.agent_id, snapshot_id=source.snapshot_id,
                 trace_id=source.trace_id, status=RunStatus.CREATED, input_text="queued",
                 update_time=timestamp, start_time=timestamp)
            for key in ids
        ])
        await session.execute(sa.insert(RunSubmission), [
            dict(tenant_id=source.tenant_id, run_id=key, conversation_id=conversations[key],
                 idempotency_key=str(key), endpoint="create-run",
                 request_fingerprint="sha256:" + "e" * 64, actor_user_id=source.user_id)
            for key in ids
        ])
    return ids


@contextmanager
def _watch_claim_sql(engine: AsyncEngine, waiting: asyncio.Event) -> Iterator[list[str]]:
    statements: list[str] = []

    def capture(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
        statements.append(sql)
        if "FROM runtime.run_record" in sql and "input_text" in sql and "FOR UPDATE" in sql:
            waiting.set()

    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture)


async def _hold_run(_run: RunRecord) -> None:
    await asyncio.Event().wait()


async def test_scan_and_claim_share_checkout_and_lock_only_checkpoint_fields(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    ready = await _ready_waiter(async_tool_database)
    supervisor = ExecutionSupervisor(max_concurrency=1)
    pump = ContinuationPump(factory, supervisor, _hold_run, instance_id="local", lease_sec=30)
    checkouts = 0

    def count(*_args: object) -> None:
        nonlocal checkouts
        checkouts += 1

    sa.event.listen(async_tool_database.sync_engine, "checkout", count)
    try:
        with _watch_claim_sql(async_tool_database, asyncio.Event()) as statements:
            assert await pump.run_once() == 1
        assert supervisor.active_runs() == {ready.id}
        assert checkouts == 1
        locks = [q for q in statements if "FOR UPDATE" in q]
        assert len(locks) == 2
        assert "FOR UPDATE OF conversation SKIP LOCKED" in locks[0]
        assert "FOR UPDATE OF run_record" in locks[0]
        assert locks[0].count("FROM runtime.run_record") == 1
        assert "JOIN runtime.run_record" not in locks[0]
        assert "wait_generation" in locks[1] and "runner_state_json" not in locks[1]
        assert "consumed_event_seq" in locks[1] and "context_upto_seq" in locks[1]
        checks = statements[statements.index(locks[1]) + 1:]
        recheck = next(q for q in checks if "statement_timestamp()" in q)
        assert "runtime.runtime_snapshot" in recheck and "runtime.tool_operation" in recheck
        assert "runtime.run_record" not in recheck
        assert "runtime.run_continuation.is_deleted = false" in locks[1]
        assert "runtime.run_continuation" not in recheck and "runtime.run_submission" not in recheck
        scan = next(q for q in statements if "ORDER BY runtime.run_record.update_time" in q)
        for table in ("tool_operation", "tool_result_inbox", "canonical_event"):
            for column, outer in (("run_id", "id"), ("tenant_id", "tenant_id")):
                predicate = f"runtime.{table}.{column} = "
                correlated = predicate + f"runtime.run_record.{outer}"
                assert correlated in scan and correlated not in recheck
                assert predicate + "$" in recheck
    finally:
        sa.event.remove(async_tool_database.sync_engine, "checkout", count)
        await supervisor.close()


@pytest.mark.parametrize("locked", [0, CANDIDATE_PAGE_SIZE - 1, CANDIDATE_PAGE_SIZE])
async def test_one_conversation_lock_per_page_and_expired_rows_excluded(
    async_tool_database: AsyncEngine, locked: int,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    ids = await _queued_runs(async_tool_database, CANDIDATE_PAGE_SIZE + 1)
    supervisor = ExecutionSupervisor(max_concurrency=1)
    pump = ContinuationPump(factory, supervisor, _hold_run, instance_id="batch", lease_sec=30)
    if not locked:
        now = datetime.now(UTC)
        async with factory.begin() as setup:
            await setup.execute(sa.update(RunRecord).where(RunRecord.id.in_(ids[:-1])).values(
                queue_stage="WAITING_RUNTIME", queued_at=now - timedelta(minutes=2),
                queue_deadline_at=now - timedelta(minutes=1), update_time=now - timedelta(minutes=2),
            ))
    try:
        async with factory.begin() as peer:
            await peer.execute(select(Conversation.id).where(Conversation.id.in_(
                select(RunRecord.conversation_id).where(RunRecord.id.in_(ids[:locked])),
            )).with_for_update())
            with _watch_claim_sql(async_tool_database, asyncio.Event()) as statements:
                assert await asyncio.wait_for(pump.run_once(), 3) == 1
        assert supervisor.active_runs() == {ids[locked if locked else -1]}
        scans = [q for q in statements if "ORDER BY runtime.run_record.update_time" in q]
        locks = [q for q in statements if "FOR UPDATE" in q]
        assert len(locks) == len(scans) == (2 if locked == CANDIDATE_PAGE_SIZE else 1)
        if len(scans) > 1:
            assert "(runtime.run_record.update_time, runtime.run_record.id) >" in scans[1]
            assert "runtime.run_record.update_time <=" in scans[1]
        assert all("FOR UPDATE OF conversation SKIP LOCKED" in q for q in locks)
        assert all("FOR UPDATE OF run_record SKIP LOCKED" in q for q in locks)
        assert len(statements) <= 4 + 2 * len(scans)
        assert sum("statement_timestamp()" in q and "runtime.run_submission" in q
                   for q in statements) == 1
    finally:
        await supervisor.close()


@pytest.mark.parametrize("block", ["run", "continuation", "resumed"])
async def test_lower_lock_conflict_releases_conversation_and_advances(
    async_tool_database: AsyncEngine, block: str,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    first = await _ready_waiter(async_tool_database)
    [next_id] = await _queued_runs(async_tool_database, 1)
    async with factory.begin() as setup:
        prior = await setup.get(RunRecord, first.id)
        assert prior is not None
        prior.update_time = datetime.now(UTC) - timedelta(minutes=1)
        if block == "resumed":
            prior.status = RunStatus.CREATED
            setup.add(RunSubmission(
                tenant_id=prior.tenant_id, run_id=prior.id, conversation_id=prior.conversation_id,
                idempotency_key=str(prior.id), endpoint="resume", request_fingerprint="hash",
                actor_user_id=prior.user_id,
            ))
    supervisor = ExecutionSupervisor(max_concurrency=2)
    pump = ContinuationPump(factory, supervisor, _hold_run, instance_id="lower", lease_sec=30)
    try:
        async with factory.begin() as peer:
            lock = (select(RunRecord.id).where(RunRecord.id == first.id) if block == "run"
                    else select(RunContinuation.id).where(RunContinuation.run_id == first.id))
            assert await peer.scalar(lock.with_for_update())
            assert await asyncio.wait_for(pump.run_once(), 3) == 1
            assert supervisor.active_runs() == {next_id}
            assert await peer.scalar(select(Conversation.id).where(
                Conversation.id == first.conversation_id,
            ).with_for_update(nowait=True))
        assert await pump.run_once() == 1
        assert supervisor.active_runs() == {first.id, next_id}
    finally:
        await supervisor.close()


async def test_scan_wraps_at_initial_pg_time_under_continuous_arrivals(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    ids = await _queued_runs(async_tool_database, 2 * CANDIDATE_PAGE_SIZE + 1)
    supervisor = ExecutionSupervisor(max_concurrency=2)
    pump = ContinuationPump(factory, supervisor, _hold_run, instance_id="rotation", lease_sec=30)
    try:
        async with factory.begin() as peer:
            await peer.execute(select(Conversation.id).where(Conversation.id.in_(
                select(RunRecord.conversation_id).where(RunRecord.id.in_(ids[:-1])),
            )).with_for_update())
            assert await pump.run_once() == 0
            await _queued_runs(async_tool_database, CANDIDATE_PAGE_SIZE)
            assert await pump.run_once() == 1
            assert supervisor.active_runs() == {ids[-1]}
        await _queued_runs(async_tool_database, 1)
        assert await pump.run_once() == 1
        assert supervisor.active_runs() == {ids[0], ids[-1]}
    finally:
        await supervisor.close()


async def test_page_locks_only_the_first_available_conversation(async_tool_database: AsyncEngine) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    ids = await _queued_runs(async_tool_database, CANDIDATE_PAGE_SIZE)
    async with factory.begin() as holder:
        page = await continuation_candidates(holder, frozenset())
        first, run = await _lock_page(holder, page.popleft(), page)
        assert run is not None and run.id == first.id == ids[0]
        async with factory.begin() as peer:
            available = await peer.scalars(select(Conversation.id).where(
                Conversation.id.in_(select(RunRecord.conversation_id).where(RunRecord.id.in_(ids))),
            ).with_for_update(skip_locked=True))
            assert set(available) == {candidate.conversation_id for candidate in page}
            assert len(page) == CANDIDATE_PAGE_SIZE - 1


async def test_stolen_page_is_refreshed_once_before_the_next_tied_run(
    async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    ids = await _queued_runs(async_tool_database, CANDIDATE_PAGE_SIZE + 1)
    supervisor = ExecutionSupervisor(max_concurrency=1)
    pump = ContinuationPump(factory, supervisor, _hold_run, instance_id="batch", lease_sec=30)

    async def steal(
        session: AsyncSession, page: deque[ContinuationCandidate], owner: str, lease: int,
    ) -> tuple[RunRecord | None, ClaimCursor]:
        monkeypatch.setattr(continuation_pump, "claim_from_page", claim)
        async with factory.begin() as peer:
            await peer.execute(sa.update(RunRecord).where(RunRecord.id.in_(ids[:-1])).values(
                status=RunStatus.RUNNING, lease_owner="peer", execution_epoch=1,
                lease_until=datetime.now(UTC) + timedelta(minutes=1),
            ))
        return await claim(session, page, owner, lease)

    claim = continuation_pump.claim_from_page
    monkeypatch.setattr(continuation_pump, "claim_from_page", steal)
    try:
        with _watch_claim_sql(async_tool_database, asyncio.Event()) as statements:
            assert await pump.run_once() == 1
        assert supervisor.active_runs() == {ids[-1]}
        assert sum("ORDER BY runtime.run_record.update_time" in q for q in statements) == 2
        assert sum("SKIP LOCKED" in q for q in statements) == 2
    finally:
        await supervisor.close()


async def test_locked_pages_advance_without_wake_then_sleep_and_revisit_head(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    ids = await _queued_runs(async_tool_database, 2 * CANDIDATE_PAGE_SIZE + 1)
    supervisor = ExecutionSupervisor(max_concurrency=2)
    sleeping = asyncio.Event()

    class ObservedHint(RuntimeWakeupHint):
        async def wait(self, timeout: float, *, topic: str) -> None:
            sleeping.set()
            await super().wait(timeout, topic=topic)

    hint = ObservedHint()
    pump = ContinuationPump(
        factory, supervisor, _hold_run, instance_id="batch", lease_sec=30, poll_sec=60, wakeup=hint,
    )
    async with factory.begin() as peer:
        await peer.execute(select(Conversation.id).where(Conversation.id.in_(
            select(RunRecord.conversation_id).where(RunRecord.id.in_(ids[:-1])),
        )).with_for_update())
        with _watch_claim_sql(async_tool_database, asyncio.Event()) as statements:
            task = asyncio.create_task(pump.run_forever())
            try:
                await asyncio.wait_for(sleeping.wait(), timeout=5)
                assert supervisor.active_runs() == {ids[-1]}
                assert sum("SKIP LOCKED" in q for q in statements) <= 5
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    try:
        assert await pump.run_once() == 1
        assert supervisor.active_runs() == {ids[0], ids[-1]}
    finally:
        await supervisor.close()
        await hint.aclose()


@pytest.mark.parametrize("invalidate", ["snapshot", "submission"])
async def test_claim_rechecks_snapshot_and_open_submission_after_prefetch(
    async_tool_database: AsyncEngine, invalidate: str,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    [run_id] = await _queued_runs(async_tool_database, 1)
    async with factory() as session:
        [candidate] = await continuation_candidates(session, frozenset())
    async with factory.begin() as peer:
        row = await peer.get(RunRecord, run_id, with_for_update=True)
        assert row is not None
        if invalidate == "snapshot":
            await peer.execute(sa.update(RuntimeSnapshot).where(
                RuntimeSnapshot.id == row.snapshot_id,
            ).values(is_deleted=True))
        else:
            await peer.execute(sa.update(RunSubmission).where(
                RunSubmission.run_id == run_id,
            ).values(status="CLOSED"))
    assert await claim_candidate(factory, candidate, "local", 30) is None
    async with factory() as session:
        saved = await session.get(RunRecord, run_id)
        assert saved is not None and saved.execution_epoch == 0 and saved.status == RunStatus.CREATED
        assert await session.scalar(select(CanonicalEvent.id).where(CanonicalEvent.run_id == run_id)) is None


@pytest.mark.parametrize(("epoch", "generation"), [(0, None), (0, 0), (1, None)])
async def test_local_launch_skips_checkpoint_only_on_first_claim_without_generation(
    async_tool_database: AsyncEngine, epoch: int, generation: int | None,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    [run_id] = await _queued_runs(async_tool_database, 1)
    async with factory.begin() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None and run.snapshot_id is not None
        submission = await session.scalar(select(RunSubmission.id).where(RunSubmission.run_id == run_id))
        assert submission is not None
        run.execution_epoch = epoch
        if epoch:
            session.add(RunContinuation(
                tenant_id=run.tenant_id, run_id=run_id, snapshot_id=run.snapshot_id,
                context_upto_seq=0, runner_state_json={}, ready=True,
            ))
        candidate = LaunchCandidate.of(run, submission)
    with _watch_claim_sql(async_tool_database, asyncio.Event()) as statements:
        claimed = await claim_candidate(factory, candidate, "local", 30, generation=generation)
    reads = [q for q in statements if "FROM runtime.run_continuation" in q]
    if epoch or generation is not None:
        assert len(reads) == 1 and "FOR UPDATE" in reads[0]
    else:
        assert not reads
    if generation is not None:
        assert claimed is None  # 首次领取没有可匹配的等待代次，零也必须复核。
        return
    assert claimed is not None and claimed.execution_epoch == epoch + 1
    recheck = next(q for q in statements if "statement_timestamp()" in q)
    assert "runtime.runtime_snapshot" in recheck and "runtime.run_submission" in recheck
    assert "runtime.run_record" not in recheck
    if epoch:
        async with factory() as session:
            assert await session.scalar(select(RunContinuation.ready).where(
                RunContinuation.run_id == run_id,
            )) is False


@pytest.mark.parametrize("changed", ["epoch", "submission"])
async def test_local_launch_rechecks_its_own_submission_and_epoch_under_lock(
    async_tool_database: AsyncEngine, changed: str,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    [run_id] = await _queued_runs(async_tool_database, 1)
    waiting = asyncio.Event()
    async with factory.begin() as setup:
        run = await setup.get(RunRecord, run_id)
        assert run is not None
        # 预先写入替代行，避免持有 Run 锁时反向请求会话外键锁。
        replacement = RunSubmission(
            id=uuid4(), tenant_id=run.tenant_id, run_id=run_id, conversation_id=run.conversation_id,
            idempotency_key=str(uuid4()), endpoint="resume", request_fingerprint="new",
            actor_user_id=run.user_id, status="CLOSED",
        )
        setup.add(replacement)
    async with factory.begin() as peer:
        run = await peer.get(RunRecord, run_id, with_for_update=True)
        assert run is not None
        submission = await peer.scalar(select(RunSubmission).where(
            RunSubmission.tenant_id == run.tenant_id, RunSubmission.run_id == run_id,
            RunSubmission.status == "OPEN",
        ))
        assert submission is not None
        peer.add(replacement)
        original = LaunchCandidate.of(run, submission.id)
        with _watch_claim_sql(async_tool_database, waiting) as statements:
            task = asyncio.create_task(claim_candidate(factory, original, "local", 30))
            await asyncio.wait_for(waiting.wait(), timeout=5)
            if changed == "epoch":
                run.execution_epoch += 1
            else:
                submission.status, replacement.status = "CLOSED", "OPEN"
                submission = replacement
            current = LaunchCandidate.of(run, submission.id)
    assert await asyncio.wait_for(task, timeout=5) is None
    assert await claim_candidate(factory, original, "local", 30) is None
    assert not any("ORDER BY runtime.run_record.update_time" in query for query in statements)
    claimed = await claim_candidate(factory, current, "current", 30)
    assert claimed is not None and claimed.execution_epoch == current.execution_epoch + 1
    assert claimed.lease_owner == "current"


async def test_local_launch_never_consumes_ready_tool_wait(async_tool_database: AsyncEngine) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    ready = await _ready_waiter(async_tool_database)
    async with factory.begin() as session:
        run = await session.get(RunRecord, ready.id)
        assert run is not None and run.status == RunStatus.WAITING_TOOL
        launch = LaunchCandidate.of(run, uuid4())
        session.add(RunSubmission(
            id=launch.submission_id, tenant_id=run.tenant_id, run_id=run.id,
            conversation_id=run.conversation_id, idempotency_key=str(uuid4()), endpoint="create-run",
            request_fingerprint="original", actor_user_id=run.user_id,
        ))
    assert await claim_candidate(factory, launch, "local", 30) is None
    restored = await claim_continuation(factory, instance_id="pump", lease_sec=30, run_id=ready.id)
    assert restored is not None and restored.execution_epoch == launch.execution_epoch + 1


async def test_pump_keeps_wake_during_scan_and_rechecks_after_full_slot(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    for _ in range(2):
        await _ready_waiter(async_tool_database)
    supervisor = ExecutionSupervisor(max_concurrency=1)
    hint = RuntimeWakeupHint()
    executed: set[object] = set()
    scans = 0
    rescanned = asyncio.Event()

    def capture(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
        nonlocal scans
        if "ORDER BY runtime.run_record.update_time" in sql:
            scans += 1
            if scans == 2:
                hint.wake_local("continuation")
            if scans == 3:
                rescanned.set()

    async def execute(run: RunRecord) -> None:
        executed.add(run.id)

    pump = ContinuationPump(
        factory, supervisor, execute, instance_id="wake", lease_sec=30, poll_sec=60, wakeup=hint,
    )
    sa.event.listen(async_tool_database.sync_engine, "before_cursor_execute", capture)
    task = asyncio.create_task(pump.run_forever())
    try:
        await asyncio.wait_for(rescanned.wait(), timeout=5)
        assert len(executed) == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        sa.event.remove(async_tool_database.sync_engine, "before_cursor_execute", capture)
        await supervisor.close()
        await hint.aclose()


async def test_pump_waits_for_same_run_cleanup_with_free_slots(async_tool_database: AsyncEngine) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    ready = await _ready_waiter(async_tool_database)
    supervisor = ExecutionSupervisor(max_concurrency=3)
    release, unrelated = asyncio.Event(), asyncio.Event()
    sleeping, started = asyncio.Event(), asyncio.Event()

    class ObservedHint(RuntimeWakeupHint):
        async def wait(self, timeout: float, *, topic: str) -> None:
            sleeping.set()
            await super().wait(timeout, topic=topic)

    async def execute(run: RunRecord) -> None:
        assert run.id == ready.id and run.execution_epoch == 2
        started.set()

    hint = ObservedHint()
    pump = ContinuationPump(
        factory, supervisor, execute, instance_id="cleanup", lease_sec=30, poll_sec=60, wakeup=hint,
    )
    assert await occupy_slot(supervisor, ready.id, release.wait)
    assert await occupy_slot(supervisor, uuid4(), unrelated.wait)
    task = asyncio.create_task(pump.run_forever())
    try:
        await asyncio.wait_for(sleeping.wait(), timeout=5)
        assert not started.is_set() and hint.generation("continuation") == 0
        sleeping.clear()
        unrelated.set()
        hint.wake_local("continuation")
        await asyncio.wait_for(sleeping.wait(), timeout=5)
        assert not started.is_set() and hint.generation("continuation") == 1
        release.set()
        await asyncio.wait_for(started.wait(), timeout=5)
        assert hint.generation("continuation") == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await supervisor.close()
        await hint.aclose()


async def test_pump_skips_full_page_of_locally_active_runs(async_tool_database: AsyncEngine) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    ids = await _queued_runs(async_tool_database, CANDIDATE_PAGE_SIZE + 1)
    supervisor = ExecutionSupervisor(max_concurrency=len(ids))
    pump = ContinuationPump(factory, supervisor, _hold_run, instance_id="local", lease_sec=30)
    hold = asyncio.Event()
    try:
        for run_id in ids[:-1]:
            assert await occupy_slot(supervisor, run_id, hold.wait)
        assert await pump.run_once() == 1
        assert ids[-1] in supervisor.active_runs()
    finally:
        await supervisor.close()


async def test_pump_scans_one_narrow_page_only_when_a_slot_is_free(async_tool_database: AsyncEngine) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    expected = {(await _ready_waiter(async_tool_database)).id for _ in range(3)}
    supervisor = ExecutionSupervisor(max_concurrency=3)
    scans: list[str] = []

    def capture(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
        if "ORDER BY runtime.run_record.update_time" in sql:
            scans.append(sql)

    pump = ContinuationPump(factory, supervisor, _hold_run, instance_id="batch", lease_sec=30)
    sa.event.listen(async_tool_database.sync_engine, "before_cursor_execute", capture)
    try:
        assert await pump.run_once() == 3
        assert supervisor.active_runs() == expected
        assert await pump.run_once() == 0
        assert len(scans) == 1
        assert "input_text" not in scans[0] and "conversation_id" in scans[0]
        assert "run_record.is_deleted = false" in scans[0]  # ix_run_record_claimable
    finally:
        sa.event.remove(async_tool_database.sync_engine, "before_cursor_execute", capture)
        await supervisor.close()


async def test_prefetched_candidates_recheck_owner_and_cancellation_under_lock(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    for _ in range(3):
        await _ready_waiter(async_tool_database)
    async with factory() as session:
        stolen, cancelled, ready = await continuation_candidates(session, frozenset())
    winner = await claim_continuation(factory, instance_id="peer", lease_sec=30, run_id=stolen.id)
    assert winner is not None and winner.id == stolen.id
    async with factory.begin() as session:
        row = await session.get(RunRecord, cancelled.id)
        assert row is not None
        row.cancel_requested = True
    assert await claim_candidate(factory, stolen, "local", 30) is None
    assert await claim_candidate(factory, cancelled, "local", 30) is None
    claimed = await claim_candidate(factory, ready, "local", 30)
    assert claimed is not None and claimed.id == ready.id and claimed.execution_epoch == 2


async def test_generation_filter_precedes_bounded_claim_attempts(async_tool_database: AsyncEngine) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    for _ in range(3):
        await _ready_waiter(async_tool_database)
    async with factory() as session:
        first, second, tail = await continuation_candidates(session, frozenset())
    async with factory.begin() as session:
        await session.execute(sa.update(RunContinuation).where(
            RunContinuation.run_id.in_((first.id, second.id)),
        ).values(wait_generation=2))
    assert await claim_candidate(factory, first, "local", 30, generation=1) is None
    assert await claim_continuation(
        factory, instance_id="local", lease_sec=30, run_id=first.id, wait_generation=1,
    ) is None
    claimed = await claim_continuation(factory, instance_id="local", lease_sec=30, wait_generation=1)
    assert claimed is not None and claimed.id == tail.id


@pytest.mark.parametrize("epoch", [0, 1])
async def test_candidate_scan_only_enforces_queue_deadline_before_first_claim(
    async_tool_database: AsyncEngine, epoch: int,
) -> None:
    factory, _, _, run, _ = await running_source(async_tool_database)
    async with factory.begin() as session:
        saved = await session.get(RunRecord, run.id)
        assert saved is not None
        saved.status, saved.execution_epoch = RunStatus.CREATED, epoch
        saved.lease_owner = saved.lease_until = None
        saved.queue_stage = "WAITING_RUNTIME"
        saved.queued_at = datetime.now(UTC) - timedelta(minutes=2)
        saved.queue_deadline_at = datetime.now(UTC) - timedelta(minutes=1)
        session.add(RunSubmission(
            tenant_id=run.tenant_id, run_id=run.id, conversation_id=run.conversation_id,
            idempotency_key=str(uuid4()), endpoint="create-run",
            request_fingerprint="sha256:" + "e" * 64, actor_user_id=run.user_id,
        ))
    async with factory() as session:
        candidates = await continuation_candidates(session, frozenset())
    assert [row.id for row in candidates] == ([run.id] if epoch else [])


async def test_b04_durable_created_start_can_be_claimed_without_request_generator(async_tool_database):
    factory, context, skill, run, identity = await running_source(async_tool_database)
    async with factory() as session, session.begin():
        saved = await session.get(RunRecord, run.id)
        saved.status, saved.execution_epoch = RunStatus.CREATED, 0
        saved.lease_owner = saved.lease_until = None
        session.add(RunSubmission(tenant_id=run.tenant_id, run_id=run.id,
            conversation_id=run.conversation_id, idempotency_key=str(uuid4()), endpoint="create-run",
            request_fingerprint="sha256:" + "e" * 64, actor_user_id=run.user_id))
    claims = await asyncio.gather(*[claim_continuation(factory, instance_id=owner, lease_sec=30)
        for owner in ("start-a", "start-b")])
    assert sum(row is not None for row in claims) == 1
    winner = next(row for row in claims if row is not None)
    assert winner.id == run.id and winner.status == RunStatus.RUNNING and winner.execution_epoch == 1
    async with factory() as session:
        assert await session.scalar(select(RunContinuation.id)) is None


@pytest.mark.parametrize("status", [RunStatus.WAITING_TOOL, RunStatus.WAITING_INPUT])
async def test_b05_absolute_deadline_closes_wait_and_late_success_cannot_resume(async_tool_database, status):
    from muad_agent_runtime.application.run_deadline import expire_runs
    from muad_agent_runtime.infrastructure.models.async_tools import ToolControlOutbox, ToolResultInbox
    from muad_agent_runtime.infrastructure.models.runtime import RunInterrupt
    factory, context, skill, run, identity = await running_source(async_tool_database)
    op = await operation(factory, context, skill)
    await try_wait(factory, identity, RunnerCheckpoint(turns=1))
    async with factory() as session, session.begin():
        saved = await session.get(RunRecord, run.id)
        saved.status, saved.deadline_at = status, datetime.now(UTC) - timedelta(seconds=1)
        session.add(RunInterrupt(tenant_id=run.tenant_id, run_id=run.id,
            conversation_id=run.conversation_id, interrupt_type="CONFIRMATION", prompt_text="approve?"))
        session.add(RunSubmission(tenant_id=run.tenant_id, run_id=run.id,
            conversation_id=run.conversation_id, idempotency_key=str(uuid4()), endpoint="create-run",
            request_fingerprint="sha256:" + "d" * 64, actor_user_id=run.user_id))
    assert await expire_runs(factory) == 1
    await receipt(factory, run, op, {"late_success": True})
    async with factory() as session:
        saved = await session.get(RunRecord, run.id)
        assert saved.status == RunStatus.FAILED and saved.error_code == "RUN_DEADLINE_EXCEEDED"
        assert saved.lease_owner is None and saved.lease_until is None
        assert (await session.scalar(select(RunInterrupt))).status == "CANCELLED"
        submission = await session.scalar(select(RunSubmission))
        assert submission.status == "CLOSED" and submission.last_seq is not None
        inbox = await session.scalar(select(ToolResultInbox))
        assert inbox.late and not inbox.materialized
        assert await session.scalar(
            select(ToolControlOutbox.id).where(ToolControlOutbox.command == "CANCEL_OPERATION")
        )
        assert (
            await session.scalar(
                select(CanonicalEvent.id).where(CanonicalEvent.event_type == "BACKGROUND_RESULT")
            )
            is None
        )
    assert await claim_continuation(factory, instance_id="late", lease_sec=30) is None


async def test_b04_ready_run_is_not_starved_by_older_unready_waiters(async_tool_database):
    factory, context, skill, run, identity = await running_source(async_tool_database)
    op = await operation(factory, context, skill)
    await try_wait(factory, identity, RunnerCheckpoint())
    async with factory() as session, session.begin():
        for _ in range(128):
            waiting_id = uuid4()
            conversation_id = uuid4()
            session.add(Conversation(id=conversation_id, tenant_id=run.tenant_id,
                user_id=run.user_id, agent_id=run.agent_id, status="ACTIVE", last_seq=0))
            await session.flush()
            session.add(RunRecord(id=waiting_id, tenant_id=run.tenant_id,
                conversation_id=conversation_id, user_id=run.user_id, agent_id=run.agent_id,
                snapshot_id=run.snapshot_id, status=RunStatus.WAITING_TOOL, input_text="waiting",
                trace_id=run.trace_id, cancel_requested=False,
                update_time=datetime.now(UTC) - timedelta(minutes=1)))
            await session.flush()
            session.add(RunContinuation(tenant_id=run.tenant_id, run_id=waiting_id,
                snapshot_id=run.snapshot_id, runner_state_json={}, context_upto_seq=0,
                consumed_event_seq=0, turns=0, tool_calls=0, wait_generation=1))
    await receipt(factory, run, op, {"ready": True})
    async with factory() as session, session.begin():
        saved = await session.scalar(select(RunContinuation).where(RunContinuation.run_id == run.id))
        saved.ready = False  # The wake-up hint is not the authoritative queue.
    claimed = await claim_continuation(factory, instance_id="fair-owner", lease_sec=30)
    assert claimed is not None and claimed.id == run.id


async def test_checkpoint_stores_only_extra_state_and_restores_counters_and_reviews(
    async_tool_database: AsyncEngine,
) -> None:
    factory, context, skill, run, identity = await running_source(async_tool_database)
    op = await operation(factory, context, skill)
    watermark = OperationWatermark(
        operation_id=op.id, call_id=op.source_tool_call_id, status=op.status,
    )
    progress = RunnerCheckpoint(
        turns=2, tool_calls=3, input_tokens=12, output_tokens=None,
        pending_tool_calls=(watermark,), failure_state={"blocked_attempts": ["old"]},
        pending_reviews=({"tool_call_id": "review", "frozen_args": {"command": "pwd"}},),
        approved_command_hashes=("approved",),
    )
    await checkpoint_execution(factory, identity, progress)
    query = select(RunContinuation).where(RunContinuation.run_id == run.id)
    async with factory() as session:
        saved = (await session.scalars(query)).one()
        assert saved.runner_state_json == {
            "pending_tool_calls": [watermark.model_dump(mode="json")],
            "failure_state": progress.failure_state,
            "pending_reviews": list(progress.pending_reviews),
            "approved_command_hashes": ["approved"],
        }
        restored = checkpoint_of(saved)
        assert restored.pending_reviews == progress.pending_reviews
        assert restored.approved_command_hashes == progress.approved_command_hashes

    await receipt(factory, run, op, {"done": True})
    [event] = await materialize_results(factory, identity)
    cleared = RunnerCheckpoint(
        turns=3, tool_calls=3, input_tokens=19, output_tokens=None, consumed_event_seq=event.seq,
    )
    await checkpoint_execution(factory, identity, cleared)
    async with factory() as session:
        updated = (await session.scalars(query)).one()
        assert updated.runner_state_json == {}
        assert checkpoint_of(updated) == cleared


async def test_b04_single_claim_generation_epoch_and_expired_owner(async_tool_database):
    factory, context, skill, run, identity = await running_source(async_tool_database)
    op = await operation(factory, context, skill)
    progress = RunnerCheckpoint(turns=2, tool_calls=1, input_tokens=12, output_tokens=None)
    assert await try_wait(factory, identity, progress, assistant_text="working") == WaitDecision.WAIT
    async with factory() as session:
        saved = await session.get(RunRecord, run.id)
        cp = (await session.scalars(select(RunContinuation))).one()
        assert saved.status == RunStatus.WAITING_TOOL and saved.lease_owner is None
        assert saved.lease_until is None and cp.wait_generation == 1
        assert cp.turns == 2 and cp.output_tokens is None
        history = list(await session.scalars(select(CanonicalEvent).order_by(CanonicalEvent.seq)))
        assert [item.event_type for item in history] == [
            "ASSISTANT_MESSAGE",
            "RUN_WAITING_TOOL",
            "RUN_STAGE",
        ]
    assert await claim_continuation(factory, instance_id="idle", lease_sec=30) is None
    await receipt(factory, run, op, {"actual": "done"})
    assert await claim_continuation(factory, instance_id="stale", lease_sec=30, wait_generation=0) is None
    winners = await asyncio.gather(
        *[
            claim_continuation(factory, instance_id=owner, lease_sec=30, wait_generation=1)
            for owner in ("new-a", "new-b")
        ]
    )
    winner = next(value for value in winners if value is not None)
    assert sum(value is not None for value in winners) == 1
    assert winner.execution_epoch == 2 and winner.status == RunStatus.RUNNING
    assert not await renew_execution(factory, identity, lease_sec=30)
    with pytest.raises(ExecutionLeaseLost):
        await checkpoint_execution(factory, identity, progress)
    with pytest.raises(ExecutionLeaseLost):
        await try_wait(factory, replace(identity, owner=winner.lease_owner), progress)
    resumed = replace(identity, owner=winner.lease_owner, epoch=2)
    async with factory() as session, session.begin():
        saved = await session.get(RunRecord, run.id)
        saved.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    assert not await renew_execution(factory, resumed, lease_sec=30)
    with pytest.raises(ExecutionLeaseLost):
        await checkpoint_execution(factory, resumed, progress)


async def test_b04_unconsumed_batch_cannot_sleep_or_repeat(async_tool_database):
    factory, context, skill, run, identity = await running_source(async_tool_database)
    ops = [await operation(factory, context, skill, call=f"call-{index}") for index in range(3)]
    await checkpoint_execution(factory, identity, RunnerCheckpoint())
    for index, op in enumerate(ops):
        await receipt(factory, run, op, {"index": index})
    first = await materialize_results(factory, identity, batch_limit=1)
    assert len(first) == 1
    assert await try_wait(factory, identity, RunnerCheckpoint()) == WaitDecision.CONTINUE
    rest = await materialize_results(factory, identity, batch_limit=1)
    assert len(rest) == 1 and rest[0].seq > first[0].seq
    assert (
        await try_wait(factory, identity, RunnerCheckpoint(consumed_event_seq=first[0].seq))
        == WaitDecision.CONTINUE
    )
    last = await materialize_results(factory, identity, batch_limit=1)
    assert len(last) == 1 and last[0].seq > rest[0].seq
    assert await materialize_results(factory, identity, batch_limit=1) == ()
    progress = RunnerCheckpoint(turns=1, consumed_event_seq=last[0].seq)
    await checkpoint_execution(factory, identity, progress)
    assert await try_wait(factory, identity, progress) == WaitDecision.FINISH
    async with factory() as session:
        events = list(
            await session.scalars(
                select(CanonicalEvent).where(CanonicalEvent.event_type == "BACKGROUND_RESULT")
            )
        )
        assert len(events) == 3 and len({row.source_event_id for row in events}) == 3


async def test_b04_waiting_input_never_claimed_and_running_never_double_claimed(async_tool_database):
    factory, context, skill, run, identity = await running_source(async_tool_database)
    op = await operation(factory, context, skill)
    await checkpoint_execution(factory, identity, RunnerCheckpoint())
    await receipt(factory, run, op, {"result": True})
    assert await claim_continuation(factory, instance_id="other", lease_sec=30) is None
    async with factory() as session, session.begin():
        saved = await session.get(RunRecord, run.id)
        saved.status = RunStatus.WAITING_INPUT
        saved.lease_owner = saved.lease_until = None
    assert await claim_continuation(factory, instance_id="other", lease_sec=30) is None
    async with factory() as session:
        cp = (await session.scalars(select(RunContinuation))).one()
        assert cp.ready and (await session.get(RunRecord, run.id)).status == RunStatus.WAITING_INPUT


async def test_b05_multiple_waits_preserve_budget_unknown_usage_and_deadline(async_tool_database):
    factory, context, skill, run, identity = await running_source(async_tool_database)
    original_deadline = run.deadline_at
    progress = RunnerCheckpoint(turns=3, tool_calls=2, input_tokens=None, output_tokens=19)
    for generation in (1, 2):
        op = await operation(factory, context, skill, call=f"wait-{generation}")
        assert await try_wait(factory, identity, progress) == WaitDecision.WAIT
        await receipt(factory, run, op, {"round": generation})
        claimed = await claim_continuation(factory, instance_id=f"owner-{generation}", lease_sec=60)
        identity = replace(identity, owner=claimed.lease_owner, epoch=claimed.execution_epoch)
        events = await materialize_results(factory, identity)
        progress = replace(progress, consumed_event_seq=events[-1].seq)
        await checkpoint_execution(factory, identity, progress)
        async with factory() as session:
            saved = await session.get(RunRecord, run.id)
            cp = (await session.scalars(select(RunContinuation))).one()
            assert saved.deadline_at == original_deadline and cp.wait_generation == generation
            assert (cp.turns, cp.tool_calls, cp.input_tokens, cp.output_tokens) == (3, 2, None, 19)

    class MustNotCall:
        async def complete(self, request):
            raise AssertionError("exhausted frozen budget must prevent provider IO")

    runner = AgentRunner(provider=MustNotCall(), registry=ToolRegistry())
    result = await runner.run(
        AgentRunRequest(model_id="probe", instructions="", policy=AgentPolicy(max_turns=3)),
        checkpoint=progress,
    )
    assert result.status == AgentRunStatus.BUDGET_EXCEEDED and result.turns == 3
    assert result.usage.input_tokens is None and result.usage.output_tokens == 19
    with pytest.raises(ExecutionLeaseLost):
        await checkpoint_execution(factory, identity, progress, now=original_deadline + timedelta(seconds=1))


async def test_b05_restored_runner_reports_unknown_provider_usage():
    class NoUsage:
        async def complete(self, request):
            return ModelResponse(content="done", finish_reason="stop")

    runner = AgentRunner(provider=NoUsage(), registry=ToolRegistry())
    result = await runner.run(
        AgentRunRequest(model_id="probe", instructions="", messages=(ModelMessage(ModelRole.USER, "go"),)),
        checkpoint=RunnerCheckpoint(turns=1, input_tokens=5, output_tokens=2),
    )
    assert result.turns == 2 and result.usage.input_tokens is None and result.usage.output_tokens is None


async def test_b05_checkpoint_rejects_incomplete_tool_round(async_tool_database):
    from muad_agent_runtime.application.run_events import EventWriter
    factory, context, skill, run, identity = await running_source(async_tool_database)
    async with factory() as session, session.begin():
        await EventWriter(session).append(tenant_id=run.tenant_id, conversation_id=run.conversation_id,
            run_id=run.id, event_type="ASSISTANT_TURN", payload={"tool_calls": [
                {"id": "unfinished", "name": "execute_skill", "arguments": {}}]})
    with pytest.raises(ValueError, match="complete tool round"):
        await checkpoint_execution(factory, identity, RunnerCheckpoint(turns=1))
    async with factory() as session:
        assert await session.scalar(select(RunContinuation.id)) is None


async def test_b05_exhausted_restored_budget_persists_failed_and_cancels_join(
    async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch, fake_resolve: FakeResolveClient
) -> None:
    from muad_agent_runtime.infrastructure.models.async_tools import ToolControlOutbox
    from muad_contracts import ControlCommand

    factory, context, skill, run, identity = await running_source(async_tool_database)
    await operation(factory, context, skill)
    await checkpoint_execution(factory, identity, RunnerCheckpoint(turns=3, tool_calls=1, input_tokens=None))
    monkeypatch.setattr(run_service, "get_session_factory", lambda: factory)

    class MustNotCall:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            raise AssertionError("restored exhausted budget must prevent model invocation")

    async def executor_factory(request: ExecutorRequest) -> AgentRunnerExecutor:
        runner = AgentRunner(
            provider=MustNotCall(), registry=ToolRegistry(), runtime_events=request.runtime_events
        )
        return AgentRunnerExecutor(runner=runner, request=request)

    agent = context.agent.model_copy(update={"runtime_config": {"max_turns": 3}})
    supervisor = ExecutionSupervisor()
    async with factory() as session:
        run = await session.get(RunRecord, run.id)
        submission = await RunSubmissionService(lambda: factory).record_in(session, tenant_id=run.tenant_id,
            idempotency_key=str(uuid4()), endpoint=ENDPOINT_CREATE_RUN, actor_user_id=run.user_id,
            run_id=run.id, conversation_id=run.conversation_id, request_fingerprint="sha256:" + "c" * 64)
        await session.commit()
        service = run_service.RunService(session, fake_resolve, identity.owner, NullPlatformSettingsClient(),
            supervisor=supervisor, executor_factory=executor_factory,
            context_builder=DbBackedContextBuilder(session_factory=lambda: factory))
        events = [event async for event in service._stream_run(run=run, agent=agent, model=context.model,
            skills=(), mcp_servers=(), mcp_secrets={}, history=(), submission_id=submission.id, resumed=True)]
    assert events[-1].type == "run.failed" and events[-1].data["error_code"] == "RUN_BUDGET_EXCEEDED"
    async with factory() as session:
        saved = await session.get(RunRecord, run.id)
        assert saved.status == RunStatus.FAILED and saved.lease_owner is None
        cp = (await session.scalars(select(RunContinuation))).one()
        assert cp.turns == 3 and cp.tool_calls == 1 and cp.input_tokens is None
        assert await session.scalar(
            select(ToolControlOutbox.id).where(
                ToolControlOutbox.command == ControlCommand.CANCEL_OPERATION
            )
        )
    await supervisor.close()


def _background_executor(
    factory: async_sessionmaker[AsyncSession],
    context: TaskSubmissionContext,
    skill: ResolvedSkill,
    submitted: list[ToolOperation],
    requests: list[ModelRequest],
) -> ExecutorFactory:
    async def submit(arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        op = await operation(factory, context, skill, call=call.call_id)
        submitted.append(op)
        return ToolResult(
            json.dumps({"operation_id": str(op.id), "submission_status": "PENDING", "task_id": None})
        )

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            "execute_skill", "submit", {"type": "object", "properties": {}}, ToolEffect.EXTERNAL, submit
        )
    )

    class Provider:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            requests.append(request)
            if len(requests) == 1:
                call = ModelToolCall("original-call", "execute_skill", {})
                return ModelResponse(content="", finish_reason="tool_calls", tool_calls=(call,))
            external = [
                message
                for message in request.messages
                if message.role == ModelRole.USER and "BACKGROUND_RESULT" in str(message.content)
            ]
            final = str(external[-1].content) if external else "working"
            return ModelResponse(content=final, finish_reason="stop")

    provider = Provider()

    async def executor_factory(request: ExecutorRequest) -> AgentRunnerExecutor:
        runner = AgentRunner(provider=provider, registry=registry, runtime_events=request.runtime_events)
        return AgentRunnerExecutor(runner=runner, request=request)

    return executor_factory


async def _collect_background_run(
    service: run_service.RunService, run: RunRecord, context: TaskSubmissionContext, submission: UUID,
    *, resumed: bool,
) -> list[ExecutorEvent]:
    return [
        event
        async for event in service._stream_run(
            run=run,
            agent=context.agent,
            model=context.model,
            skills=(),
            mcp_servers=(),
            mcp_secrets={},
            history=() if resumed else (ModelMessage(ModelRole.USER, "do the work"),),
            submission_id=submission,
            resumed=resumed,
        )
    ]


async def test_b04_real_runner_waits_then_reconstructs_without_duplicate_tool_response(
    async_tool_database: AsyncEngine, monkeypatch: pytest.MonkeyPatch, fake_resolve: FakeResolveClient
) -> None:
    factory, context, skill, source, identity = await running_source(async_tool_database)
    monkeypatch.setattr(run_service, "get_session_factory", lambda: factory)
    submitted: list[ToolOperation] = []
    requests: list[ModelRequest] = []
    executor_factory = _background_executor(factory, context, skill, submitted, requests)
    supervisor = ExecutionSupervisor()
    try:
        async with factory() as session:
            run = await session.get(RunRecord, source.id)
            assert run is not None
            submission = await RunSubmissionService(lambda: factory).record_in(
                session, tenant_id=run.tenant_id, idempotency_key=str(uuid4()), endpoint=ENDPOINT_CREATE_RUN,
                actor_user_id=run.user_id, run_id=run.id, conversation_id=run.conversation_id,
                request_fingerprint="sha256:" + "d" * 64,
            )
            await session.commit()
            service = run_service.RunService(
                session, fake_resolve, identity.owner, NullPlatformSettingsClient(),
                supervisor=supervisor, executor_factory=executor_factory,
                context_builder=DbBackedContextBuilder(session_factory=lambda: factory),
            )
            first = await _collect_background_run(service, run, context, submission.id, resumed=False)
            assert not any(event.type == "run.completed" for event in first)
            async with factory() as inspect_session:
                saved = await inspect_session.get(RunRecord, run.id)
                cp = (await inspect_session.scalars(select(RunContinuation))).one()
                assert saved is not None
                assert saved.status == RunStatus.WAITING_TOOL and saved.lease_owner is None
                assert (cp.turns, cp.tool_calls) == (2, 1)
            await receipt(factory, source, submitted[0], {"actual_result": "from PostgreSQL"})
            restored = await claim_continuation(factory, instance_id="restorer", lease_sec=60)
            assert restored is not None
            second = await _collect_background_run(service, restored, context, submission.id, resumed=True)
            assert second[-1].type == "run.completed" and "from PostgreSQL" in second[-1].data["final_text"]
        assert sum(message.role == ModelRole.TOOL for message in requests[-1].messages) == 1
        assert sum("BACKGROUND_RESULT" in str(message.content) for message in requests[-1].messages) == 1
        assert len(submitted) == 1
    finally:
        await supervisor.close()


async def test_idle_completion_never_scans_and_lost_hint_recovers_once(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    supervisor = ExecutionSupervisor(max_concurrency=1)
    sleeping, tick, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    started: list[UUID] = []

    class ControlledPoll(RuntimeWakeupHint):
        async def wait(self, timeout: float, *, topic: str) -> None:
            sleeping.set()
            await tick.wait()
            tick.clear()

    async def execute(run: RunRecord) -> None:
        started.append(run.id)
        await release.wait()

    first, = await _queued_runs(async_tool_database, 1)
    pump = ContinuationPump(
        factory, supervisor, execute, instance_id="idle", lease_sec=30, wakeup=ControlledPoll(),
    )
    with _watch_claim_sql(async_tool_database, asyncio.Event()) as statements:
        task = asyncio.create_task(pump.run_forever())
        try:
            await asyncio.wait_for(sleeping.wait(), timeout=3)
            assert started == [first]
            statement_count = len(statements)
            release.set()
            async with asyncio.timeout(3):
                while not supervisor.free_slots:
                    await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert len(statements) == statement_count
            release.clear()
            second, = await _queued_runs(async_tool_database, 1)
            sleeping.clear()
            tick.set()
            await asyncio.wait_for(sleeping.wait(), timeout=3)
            assert started == [first, second]
            assert sum("ORDER BY runtime.run_record.update_time" in sql for sql in statements) == 2
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await supervisor.close()


@pytest.mark.parametrize("failure", [False, True])
async def test_no_progress_coalesces_racing_hints_then_sleeps_and_can_close(
    async_tool_database: AsyncEngine, failure: bool,
) -> None:
    supervisor = ExecutionSupervisor(max_concurrency=1)
    sleeping = asyncio.Event()
    scans = 0

    class ObservedHint(RuntimeWakeupHint):
        async def wait(self, timeout: float, *, topic: str) -> None:
            sleeping.set()
            await super().wait(timeout, topic=topic)

    def again(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
        nonlocal scans
        if "ORDER BY runtime.run_record.update_time" in sql:
            scans += 1
            hint.wake_local("continuation")
            if failure:
                raise RuntimeError("injected scan error")

    hint = ObservedHint()
    pump = ContinuationPump(
        async_sessionmaker(async_tool_database, expire_on_commit=False),
        supervisor, _hold_run, instance_id="empty", lease_sec=30, poll_sec=60, wakeup=hint,
    )
    sa.event.listen(async_tool_database.sync_engine, "before_cursor_execute", again)
    task = asyncio.create_task(pump.run_forever())
    try:
        await asyncio.wait_for(sleeping.wait(), timeout=3)
        assert scans == (1 if failure else 2)
        assert supervisor.free_slots == 1 and not supervisor.scan_pending
        await supervisor.close()
        await asyncio.wait_for(task, timeout=2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        sa.event.remove(async_tool_database.sync_engine, "before_cursor_execute", again)
        await supervisor.close()
