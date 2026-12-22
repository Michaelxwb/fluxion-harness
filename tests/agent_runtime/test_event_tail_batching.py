"""TASK-016: EventTailHub batch Run terminal checks, idle zero-query and batch cancel probe.

真实边界：隔离 PostgreSQL 中的 conversation/run_record/canonical_event 行；SQL 计数由
SQLAlchemy `before_cursor_execute` 观察真实语句，不 mock 查询。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application import run_service as run_service_module
from muad_agent_runtime.application.async_tools.continuation_service import (
    ExecutionIdentity,
    ExecutionLeaseLost,
)
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.context_builder import HISTORY_EVENT_TYPES
from muad_agent_runtime.application.event_tail_hub import EventTailHub, NullWakeupHint, TailBatch
from muad_agent_runtime.application.ports import NullPlatformSettingsClient
from muad_agent_runtime.application.public_events import project_public_fact
from muad_agent_runtime.application.reply_locale import freeze_reply_locale, read_reply_locale
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunRecord,
    RunSubmission,
)
from muad_contracts import ResolvedAgent, ResolveDefinitionResponse, ResolvedModel
from sqlalchemy import event
from sqlalchemy.engine import Connection, ExecutionContext

from agent_runtime.conftest import FakeResolveClient, TenantContext

pytestmark = pytest.mark.integration


def _capture_sql(fragment: str) -> tuple[list[str], Callable[[], None]]:
    hits: list[str] = []
    bind = runtime_db.get_engine().sync_engine

    def listener(
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        del conn, cursor, parameters, context, executemany
        if fragment in statement:
            hits.append(statement)

    event.listen(bind, "before_cursor_execute", listener)

    def stop() -> None:
        event.remove(bind, "before_cursor_execute", listener)

    return hits, stop


async def _seed_run(
    tenant: TenantContext,
    conversation_id: uuid.UUID | None = None,
    *,
    status: str = "RUNNING",
    lease_owner: str | None = None,
    execution_epoch: int = 0,
    lease_until: datetime | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    async with get_session_factory()() as session:
        if conversation_id is None:
            conversation = Conversation(
                tenant_id=tenant.tenant_id,
                user_id=tenant.platform_user_id,
                agent_id=tenant.agent_id,
                status="ACTIVE",
                last_seq=0,
            )
            session.add(conversation)
            await session.flush()
            conversation_id = conversation.id
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=status,
            input_text="tail batch",
            trace_id=uuid.uuid4().hex,
            lease_owner=lease_owner,
            execution_epoch=execution_epoch,
            lease_until=lease_until,
            deadline_at=datetime.now(UTC) + timedelta(minutes=5),
            cancel_requested=False,
        )
        session.add(run)
        await session.commit()
        return conversation_id, run.id


class _Consumer:
    def __init__(
        self,
        hub: EventTailHub,
        tenant_id: str,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
    ) -> None:
        self.batches: list[TailBatch] = []
        self._hub = hub
        self._tenant_id = tenant_id
        self._conversation_id = conversation_id
        self._run_id = run_id
        self._task = asyncio.create_task(self._pump(), name=f"tail:{run_id}")

    async def _pump(self) -> None:
        async for batch in self._hub.tail(
            tenant_id=self._tenant_id,
            conversation_id=self._conversation_id,
            after_seq=0,
            run_id=self._run_id,
        ):
            self.batches.append(batch)

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


async def _wait_until(predicate: Callable[[], bool], *, what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    pytest.fail(f"timeout waiting for {what}")


def _service(hub: EventTailHub) -> tuple[RunService, Any]:
    response = ResolveDefinitionResponse(
        agent=ResolvedAgent(
            id=uuid.uuid4(), key="tail-agent", revision=1, instructions="x", runtime_config={}
        ),
        model=ResolvedModel(
            id=uuid.uuid4(), revision=1, model_id="m", base_url="http://127.0.0.1:9/v1"
        ),
        skills=[],
        mcp_servers=[],
    )
    session = get_session_factory()()
    service = RunService(
        session,
        FakeResolveClient(response=response),
        "tail-batch",
        NullPlatformSettingsClient(),
        supervisor=ExecutionSupervisor(),
        tail_hub=hub,
    )
    return service, session


async def test_run_terminal_refresh_is_one_batched_query_for_all_watched_runs(
    tenant: TenantContext,
) -> None:
    conversation_a, first = await _seed_run(tenant)
    conversation_b, second = await _seed_run(tenant)
    conversation_c, third = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30.0, hint=NullWakeupHint())
    consumers = [
        _Consumer(hub, tenant.tenant_id, conversation_id, run_id)
        for conversation_id, run_id in (
            (conversation_a, first),
            (conversation_b, second),
            (conversation_c, third),
        )
    ]
    try:
        await _wait_until(
            lambda: sum(
                len(channel.subscribers) for channel in hub._channels.values()
            ) == 3,
            what="three tail subscribers registered",
        )
        hits, stop = _capture_sql("FROM runtime.run_record")
        try:
            before = hub.stats().run_state_queries
            await hub.refresh_run_states()
            after = hub.stats().run_state_queries
        finally:
            stop()
        assert after - before == 1, "one tenant batch refresh regardless of subscriber count"
        assert len(hits) == 1, f"three watched runs must batch into one query: {hits}"
        assert hub.cached_run_status(tenant.tenant_id, first) == "RUNNING"
        assert hub.cached_run_status(tenant.tenant_id, second) == "RUNNING"
        assert hub.cached_run_status(tenant.tenant_id, third) == "RUNNING"

        # 空闲非终态：RunService._tail_stop 只读共享缓存，零 DB 查询。
        service, session = _service(hub)
        try:
            idle_hits, idle_stop = _capture_sql("FROM runtime.run_record")
            try:
                for run_id in (first, second, third):
                    stop_result = await service._tail_stop(
                        TailBatch(rows=(), through_seq=0, caught_up=True),
                        run_id,
                        tenant.tenant_id,
                    )
                    assert stop_result.stop is False
            finally:
                idle_stop()
            assert idle_hits == [], "idle active runs must not query PG per subscriber"
        finally:
            await session.close()
    finally:
        for consumer in consumers:
            await consumer.close()
        await hub.aclose()


async def test_terminal_status_refresh_wakes_subscribers_and_synthesizes_stop(
    tenant: TenantContext,
) -> None:
    conversation_id, run_id = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=0.05, hint=NullWakeupHint())
    consumer = _Consumer(hub, tenant.tenant_id, conversation_id, run_id)
    try:
        await _wait_until(
            lambda: hub.cached_run_status(tenant.tenant_id, run_id) == "RUNNING",
            what="initial batch run state",
        )
        initial_batches = len(consumer.batches)
        async with get_session_factory()() as session:
            await session.execute(
                sa.update(RunRecord)
                .where(RunRecord.id == run_id)
                .values(status="FAILED", error_code="RUN_ABANDONED", update_time=sa.func.now())
            )
            await session.commit()
        await _wait_until(
            lambda: hub.cached_run_status(tenant.tenant_id, run_id) == "FAILED",
            what="terminal status observed by batch poll",
        )
        await _wait_until(
            lambda: len(consumer.batches) > initial_batches,
            what="terminal status wakes tail subscriber",
        )
        service, session = _service(hub)
        try:
            stop_result = await service._tail_stop(
                TailBatch(rows=(), through_seq=0, caught_up=True),
                run_id,
                tenant.tenant_id,
            )
            assert stop_result.stop is True
            assert stop_result.event is not None
            assert stop_result.event.type == "run.failed"
        finally:
            await session.close()
    finally:
        await consumer.close()
        await hub.aclose()


async def test_empty_subscriptions_issue_zero_queries(tenant: TenantContext) -> None:
    conversation_id, run_id = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=0.05, hint=NullWakeupHint())
    consumer = _Consumer(hub, tenant.tenant_id, conversation_id, run_id)
    try:
        await _wait_until(
            lambda: hub.cached_run_status(tenant.tenant_id, run_id) == "RUNNING",
            what="initial cache",
        )
    finally:
        await consumer.close()
    try:
        await _wait_until(lambda: hub.stats().active_channels == 0, what="all subscribers gone")
        before = hub.stats().run_state_queries
        hits, stop = _capture_sql("FROM runtime.run_record")
        try:
            await hub.refresh_run_states()
            await hub._poll_channels()
            assert await hub.refresh_run_states() is None
        finally:
            stop()
        assert hits == [], "no subscribers means zero Run state queries"
        assert hub.stats().run_state_queries == before
    finally:
        await hub.aclose()


async def test_cancel_probe_batches_active_runs_into_one_query(tenant: TenantContext) -> None:
    now = datetime.now(UTC)
    seeds: list[uuid.UUID] = []
    for _ in range(3):
        _, run_id = await _seed_run(
            tenant,
            lease_owner="owner-batch",
            execution_epoch=2,
            lease_until=now + timedelta(minutes=2),
        )
        seeds.append(run_id)
    identities = [
        ExecutionIdentity(tenant.tenant_id, run_id, "owner-batch", 2) for run_id in seeds
    ]
    run_service_module._CANCEL_COORDINATOR = None
    coordinator = run_service_module.cancel_probe_coordinator()
    try:
        hits, stop = _capture_sql("FROM runtime.run_record")
        try:
            verdicts = await asyncio.gather(*(coordinator.check(identity) for identity in identities))
        finally:
            stop()
        assert verdicts == [False, False, False]
        assert len(hits) == 1, f"three active probes must share one batch query: {hits}"

        async with get_session_factory()() as session:
            await session.execute(
                sa.update(RunRecord)
                .where(RunRecord.id == seeds[1])
                .values(cancel_requested=True, update_time=sa.func.now())
            )
            await session.commit()
        wrong_owner = ExecutionIdentity(tenant.tenant_id, seeds[2], "stale-owner", 2)
        missing = ExecutionIdentity(tenant.tenant_id, uuid.uuid4(), "owner-batch", 1)
        hits, stop = _capture_sql("FROM runtime.run_record")
        try:
            verdicts = await asyncio.gather(
                *(coordinator.check(identity) for identity in identities),
                coordinator.check(wrong_owner),
                coordinator.check(missing),
            )
        finally:
            stop()
        assert verdicts == [False, True, False, True, True]
        assert len(hits) == 1, f"mixed probes must still share one batch query: {hits}"
    finally:
        run_service_module._CANCEL_COORDINATOR = None


async def test_cold_run_state_cache_100_subscribers_share_one_query(
    tenant: TenantContext,
) -> None:
    conversation_id, run_id = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30.0, hint=NullWakeupHint())
    consumers = [
        _Consumer(hub, tenant.tenant_id, conversation_id, run_id) for _ in range(100)
    ]
    try:
        await _wait_until(
            lambda: sum(
                len(channel.subscribers) for channel in hub._channels.values()
            ) == 100,
            what="100 tail subscribers registered",
        )
        service, session = _service(hub)
        hits, stop = _capture_sql("FROM runtime.run_record")
        try:
            before = hub.stats().run_state_queries
            results = await asyncio.gather(
                *(
                    service._tail_stop(
                        TailBatch(rows=(), through_seq=0, caught_up=True),
                        run_id,
                        tenant.tenant_id,
                    )
                    for _ in range(100)
                )
            )
            after = hub.stats().run_state_queries
        finally:
            stop()
            await session.close()
        assert all(item.stop is False for item in results)
        assert after - before == 1, "cold cache must issue one batch query for 100 subscribers"
        assert len(hits) == 1, f"unexpected repeated run state queries: {len(hits)}"
        assert hub.cached_run_status(tenant.tenant_id, run_id) == "RUNNING"
    finally:
        for consumer in consumers:
            await consumer.close()
        await hub.aclose()


async def test_cold_run_state_cache_multiple_runs_batch_once(tenant: TenantContext) -> None:
    seeds = [await _seed_run(tenant) for _ in range(3)]
    hub = EventTailHub(fallback_poll_sec=30.0, hint=NullWakeupHint())
    consumers = [
        _Consumer(hub, tenant.tenant_id, conversation_id, run_id)
        for conversation_id, run_id in seeds
    ]
    try:
        await _wait_until(
            lambda: sum(
                len(channel.subscribers) for channel in hub._channels.values()
            ) == 3,
            what="three tail subscribers registered",
        )
        hits, stop = _capture_sql("FROM runtime.run_record")
        try:
            before = hub.stats().run_state_queries
            await asyncio.gather(*(hub.refresh_run_states(force=False) for _ in range(10)))
            after = hub.stats().run_state_queries
        finally:
            stop()
        assert after - before == 1
        assert len(hits) == 1
        for _, run_id in seeds:
            assert hub.cached_run_status(tenant.tenant_id, run_id) == "RUNNING"
    finally:
        for consumer in consumers:
            await consumer.close()
        await hub.aclose()


async def test_run_state_refresh_failure_retries_and_recovers(tenant: TenantContext) -> None:
    conversation_id, run_id = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30.0, hint=NullWakeupHint())
    consumer = _Consumer(hub, tenant.tenant_id, conversation_id, run_id)
    real_factory = hub._session_factory
    try:
        await _wait_until(
            lambda: sum(
                len(channel.subscribers) for channel in hub._channels.values()
            ) == 1,
            what="tail subscriber registered",
        )
        attempts = {"n": 0}

        def flaky_factory():
            attempts["n"] += 1
            if attempts["n"] == 1:
                class _FailingContext:
                    async def __aenter__(self):
                        raise RuntimeError("run state db down")

                    async def __aexit__(self, *args):
                        return None

                return lambda: _FailingContext()
            return real_factory()

        hub._session_factory = flaky_factory  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="run state db down"):
            await hub.refresh_run_states(force=False)
        assert hub.cached_run_status(tenant.tenant_id, run_id) is None
        await hub.refresh_run_states(force=False)
        assert hub.cached_run_status(tenant.tenant_id, run_id) == "RUNNING"
        assert attempts["n"] == 2
    finally:
        hub._session_factory = real_factory  # type: ignore[assignment]
        await consumer.close()
        await hub.aclose()


async def test_forced_run_state_refresh_updates_cached_status_and_refcounts_prune(
    tenant: TenantContext,
) -> None:
    conversation_id, run_id = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30.0, hint=NullWakeupHint())
    first = _Consumer(hub, tenant.tenant_id, conversation_id, run_id)
    second = _Consumer(hub, tenant.tenant_id, conversation_id, run_id)
    try:
        await _wait_until(
            lambda: sum(
                len(channel.subscribers) for channel in hub._channels.values()
            ) == 2,
            what="two subscribers registered",
        )
        await hub.refresh_run_states(force=False)
        assert hub.cached_run_status(tenant.tenant_id, run_id) == "RUNNING"
        async with get_session_factory()() as session:
            await session.execute(
                sa.update(RunRecord)
                .where(RunRecord.id == run_id)
                .values(status="FAILED", update_time=sa.func.now())
            )
            await session.commit()
        await hub.refresh_run_states()
        assert hub.cached_run_status(tenant.tenant_id, run_id) == "FAILED"
        await first.close()
        assert hub.cached_run_status(tenant.tenant_id, run_id) == "FAILED"
        assert hub._run_watch_counts == {(tenant.tenant_id, run_id): 1}
        await second.close()
        assert hub.cached_run_status(tenant.tenant_id, run_id) is None
        assert hub._run_watch_counts == {}
    finally:
        await first.close()
        await second.close()
        await hub.aclose()


async def test_cold_targeted_run_state_refresh_visits_watch_map_once(
    tenant: TenantContext,
) -> None:
    seeds = [await _seed_run(tenant) for _ in range(100)]
    hub = EventTailHub(fallback_poll_sec=30.0, hint=NullWakeupHint())
    consumers = [
        _Consumer(hub, tenant.tenant_id, conversation_id, run_id)
        for conversation_id, run_id in seeds
    ]
    try:
        await _wait_until(
            lambda: sum(
                len(channel.subscribers) for channel in hub._channels.values()
            ) == 100,
            what="100 subscribers registered across 100 runs",
        )
        original = hub._watched_runs
        visits = {"n": 0}

        def counted() -> dict[str, set[uuid.UUID]]:
            visits["n"] += 1
            return original()

        hub._watched_runs = counted  # type: ignore[method-assign]
        target = seeds[0][1]
        before = hub.stats().run_state_queries
        await asyncio.gather(
            *(
                hub.refresh_run_states(
                    force=False, tenant_id=tenant.tenant_id, run_id=target
                )
                for _ in range(100)
            )
        )
        after = hub.stats().run_state_queries
        assert after - before == 1
        assert visits["n"] == 1, f"watch map must be traversed once, got {visits['n']}"
        for _, run_id in seeds:
            assert hub.cached_run_status(tenant.tenant_id, run_id) == "RUNNING"
        await hub.refresh_run_states(
            force=False, tenant_id=tenant.tenant_id, run_id=target
        )
        assert visits["n"] == 1, "cached target must return without traversing watch map"
    finally:
        for consumer in consumers:
            await consumer.close()
        await hub.aclose()


def _language_submission(run: RunRecord) -> RunSubmission:
    return RunSubmission(
        id=uuid.uuid4(),
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        idempotency_key=uuid.uuid4().hex,
        endpoint="create-run",
        request_fingerprint="sha256:" + "1" * 64,
        actor_user_id=run.user_id,
        status="OPEN",
    )


@pytest.fixture
async def locale_source(tenant: TenantContext) -> tuple[RunRecord, uuid.UUID]:
    _, run_id = await _seed_run(
        tenant, lease_owner="locale-owner", lease_until=datetime.now(UTC) + timedelta(minutes=2)
    )
    async with get_session_factory().begin() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        submission = _language_submission(run)
        session.add(submission)
    return run, submission.id


async def test_concurrent_reply_locale_is_decided_once(locale_source: tuple[RunRecord, uuid.UUID]) -> None:
    run, submission_id = locale_source

    async def decide(candidate: str) -> str | None:
        async with get_session_factory().begin() as session:
            return await freeze_reply_locale(session, run, submission_id, candidate)

    writes, stop = _capture_sql("INSERT INTO runtime.canonical_event")
    try:
        first, second = await asyncio.gather(decide("en-US"), decide("zh-CN"))
        assert first == second and first in ("en-US", "zh-CN")
        assert await decide("zh-CN" if first == "en-US" else "en-US") == first
    finally:
        stop()
    assert len(writes) == 1
    reads, stop = _capture_sql("FROM runtime.canonical_event")
    try:
        async with get_session_factory()() as session:
            assert await read_reply_locale(session, run, submission_id) == first
    finally:
        stop()
    assert len(reads) == 1


async def test_reply_locale_fences_rollback_and_owner_change(
    locale_source: tuple[RunRecord, uuid.UUID],
) -> None:
    run, submission_id = locale_source
    async with get_session_factory()() as session:
        assert await freeze_reply_locale(session, run, submission_id, "en-US") == "en-US"
        await session.flush()
        await session.rollback()
    async with get_session_factory().begin() as session:
        assert await read_reply_locale(session, run, submission_id) is None
        assert await freeze_reply_locale(session, run, submission_id, None) is None
        assert await freeze_reply_locale(session, run, submission_id, "fr-FR") is None
        await session.execute(
            sa.update(RunRecord).where(RunRecord.id == run.id).values(execution_epoch=run.execution_epoch + 1)
        )
    async with get_session_factory()() as session:
        with pytest.raises(ExecutionLeaseLost):
            await freeze_reply_locale(session, run, submission_id, "zh-CN")
        assert await session.scalar(
            sa.select(Conversation.last_seq).where(Conversation.id == run.conversation_id)
        ) == 0


async def test_reply_locale_is_scoped_to_the_submission(
    locale_source: tuple[RunRecord, uuid.UUID],
) -> None:
    run, first = locale_source
    following = _language_submission(run)
    async with get_session_factory().begin() as session:
        assert await freeze_reply_locale(session, run, first, "zh-CN") == "zh-CN"
        await session.execute(
            sa.update(RunSubmission).where(RunSubmission.id == first).values(status="CLOSED")
        )
        session.add(following)
    async with get_session_factory().begin() as session:
        with pytest.raises(ExecutionLeaseLost):
            await freeze_reply_locale(session, run, first, "en-US")
        assert await read_reply_locale(session, run, None) is None
        assert await read_reply_locale(session, run, following.id) is None
        assert await freeze_reply_locale(session, run, following.id, "en-US") == "en-US"
    async with get_session_factory()() as session:
        assert await read_reply_locale(session, run, first) == "zh-CN"
        assert await read_reply_locale(session, run, following.id) == "en-US"
        assert await read_reply_locale(session, run, uuid.uuid4()) is None
        for field in ("tenant_id", "conversation_id", "id"):
            scope = dict(tenant_id=run.tenant_id, conversation_id=run.conversation_id, id=run.id)
            scope[field] = "other-tenant" if field == "tenant_id" else uuid.uuid4()
            assert await read_reply_locale(session, RunRecord(**scope), first) is None


async def test_reply_locale_replays_internally_without_entering_public_or_model_history(
    locale_source: tuple[RunRecord, uuid.UUID],
) -> None:
    run, submission_id = locale_source
    async with get_session_factory().begin() as session:
        await freeze_reply_locale(session, run, submission_id, "en-US")
        await EventWriter(session).append(
            tenant_id=run.tenant_id, conversation_id=run.conversation_id,
            run_id=run.id, submission_id=submission_id, event_type="RUN_COMPLETED",
            stream_type="run.completed", payload={"status": "COMPLETED", "final_text": "done"},
        )
    scope = dict(tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id)
    hub = EventTailHub(fallback_poll_sec=30.0, hint=NullWakeupHint())
    service, session = _service(hub)
    try:
        async with asyncio.timeout(5):
            tail = [e async for e in service._tail_events(**scope, after_seq=0)]
            events = service._persisted_submission_events(**scope, submission_id=submission_id)
            replay = [e async for e in events]
            resumed = [e async for e in service._tail_events(**scope, after_seq=1)]
        assert [(e.seq, e.type) for e in tail] == [(1, "run.reply_locale"), (2, "run.completed")]
        assert tail[0].data == {"reply_locale": "en-US"}
        assert tail == replay and resumed == tail[1:]
        internal = await session.scalar(sa.select(CanonicalEvent).where(
            CanonicalEvent.submission_id == submission_id, CanonicalEvent.seq == 1,
        ))
        assert internal is not None and internal.event_type == "REPLY_LOCALE_RESOLVED"
        assert internal.event_type not in HISTORY_EVENT_TYPES
        assert project_public_fact(internal, {}) is None
    finally:
        await session.close()
        await hub.aclose()
