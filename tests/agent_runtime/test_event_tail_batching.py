"""TASK-016: EventTailHub batch Run terminal checks, idle zero-query and batch cancel probe.

真实边界：隔离 PostgreSQL 中的 conversation/run_record/canonical_event 行；SQL 计数由
SQLAlchemy `before_cursor_execute` 观察真实语句，不 mock 查询。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from contextlib import aclosing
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
from muad_agent_runtime.application.event_tail_hub import (
    MISSING_RUN_STATUS,
    CanonicalEventView,
    EventTailHub,
    NullWakeupHint,
    TailBatch,
    _Channel,
)
from muad_agent_runtime.application.public_events import project_public_fact
from muad_agent_runtime.application.reply_locale import freeze_reply_locale, read_reply_locale
from muad_agent_runtime.application.run_events import EventAppend, EventWriter
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.application.sse import iter_sse_frames
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunRecord,
    RunSubmission,
)
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import ResolvedAgent, ResolveDefinitionResponse, ResolvedModel
from muad_contracts.platform_settings import NullPlatformSettingsClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_runtime.conftest import FakeResolveClient, TenantContext
from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration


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
        with capture_sql(runtime_db.get_engine(), "FROM runtime.run_record") as hits:
            before = hub.stats().run_state_queries
            await hub.refresh_run_states()
            after = hub.stats().run_state_queries
        assert after - before == 1, "one tenant batch refresh regardless of subscriber count"
        assert len(hits) == 1, f"three watched runs must batch into one query: {hits}"
        assert hub.cached_run_status(tenant.tenant_id, first) == "RUNNING"
        assert hub.cached_run_status(tenant.tenant_id, second) == "RUNNING"
        assert hub.cached_run_status(tenant.tenant_id, third) == "RUNNING"

        # 空闲非终态：RunService._tail_stop 只读共享缓存，零 DB 查询。
        service, session = _service(hub)
        try:
            with capture_sql(runtime_db.get_engine(), "FROM runtime.run_record") as idle_hits:
                for run_id in (first, second, third):
                    stop_result = await service._tail_stop(
                        0,
                        run_id,
                        tenant.tenant_id,
                    )
                    assert stop_result.stop is False
            assert idle_hits == [], "idle active runs must not query PG per subscriber"
        finally:
            await session.close()
    finally:
        for consumer in consumers:
            await consumer.close()
        await hub.aclose()


@pytest.mark.parametrize(
    ("page_size", "after", "expected"),
    [(4, 0, [1, 3, 5]), (2, 0, [1, 3]), (4, 3, [5]), (4, 5, [])],
)
async def test_tail_watermark_accounts_for_rows_ahead_of_counter(
    tenant: TenantContext, page_size: int, after: int, expected: list[int],
) -> None:
    conversation_id, run_id = await _seed_run(tenant)
    async with get_session_factory().begin() as session:
        session.add_all([
            CanonicalEvent(
                tenant_id=tenant.tenant_id, conversation_id=conversation_id, run_id=run_id,
                seq=seq, event_type="USER_MESSAGE", payload_json={"text": str(seq)},
                is_deleted=seq == 7,
            )
            for seq in (1, 3, 5, 7)
        ])
    hub = EventTailHub(fallback_poll_sec=30, page_size=page_size)
    try:
        with capture_sql(runtime_db.get_engine(), "FROM runtime.canonical_event") as reads:
            async with asyncio.timeout(5), aclosing(hub.tail(
                tenant_id=tenant.tenant_id, conversation_id=conversation_id, after_seq=after,
            )) as tail:
                first = await anext(tail)
                assert [row.seq for row in first.rows] == expected
                assert first.through_seq == 5
                assert first.caught_up is (page_size > 2)
                assert len(reads) == 1
    finally:
        await hub.aclose()


async def test_new_tail_shares_one_page_from_earliest_concurrent_cursor(tenant: TenantContext) -> None:
    conversation_id, run_id = await _seed_run(tenant)
    async with get_session_factory().begin() as session:
        await EventWriter(session).append_many([
            EventAppend(tenant.tenant_id, conversation_id, run_id, "USER_MESSAGE", {"text": str(i)})
            for i in range(42)
        ])
    hub = EventTailHub(fallback_poll_sec=30, page_size=2, window_rows=2)
    try:
        with capture_sql(runtime_db.get_engine(), "FROM runtime.canonical_event") as reads:
            async with (
                asyncio.timeout(5),
                aclosing(hub.tail(
                    tenant_id=tenant.tenant_id, conversation_id=conversation_id, after_seq=42,
                )) as current,
                aclosing(hub.tail(
                    tenant_id=tenant.tenant_id, conversation_id=conversation_id, after_seq=40,
                )) as behind,
            ):
                latest, earlier = await asyncio.gather(anext(current), anext(behind))
                assert latest.caught_up and not latest.rows
                assert earlier.caught_up and [row.seq for row in earlier.rows] == [41, 42]
                assert latest.through_seq == earlier.through_seq == 42
                assert len(reads) == 1 and hub.stats().lagged_rebuilds == 0
    finally:
        await hub.aclose()


async def _append_message(session: AsyncSession, tid: str, cid: uuid.UUID, rid: uuid.UUID) -> None:
    await EventWriter(session).append_many([EventAppend(tid, cid, rid, "USER_MESSAGE", {"text": "x"})])


async def test_poll_shares_one_snapshot_and_skips_nonterminal_wakes(tenant: TenantContext) -> None:
    tid = tenant.tenant_id
    cid, rid = await _seed_run(tenant)
    other_cid, other_rid = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid, run_id=rid)) as first,
        aclosing(hub.tail(tenant_id=tid, conversation_id=other_cid, run_id=other_rid)) as second,
    ):
        await asyncio.gather(anext(first), anext(second))
        with capture_sql(runtime_db.get_engine(), "SELECT") as hits:
            await hub._poll_channels()
            await hub.refresh_run_states(force=False, tenant_id=tid, run_id=rid)
        assert len(hits) == 1 and "runtime.conversation" in hits[0] and "runtime.run_record" in hits[0]
        assert hub.stats().fallback_polls == hub.stats().run_state_queries == 1
        assert hub.cached_run_status(tid, rid) == hub.cached_run_status(tid, other_rid) == "RUNNING"
        assert hub.stats().wakeups == 0
        async with get_session_factory().begin() as session:
            await session.execute(
                sa.update(RunRecord).where(RunRecord.id == rid).values(status="WAITING_TOOL")
            )
        await hub._poll_channels()
        assert hub.cached_run_status(tid, rid) == "WAITING_TOOL"
        assert hub.stats().wakeups == 0
        # 没有 publish。即使终态和水位同时变化，同一个会话也只唤醒一次。
        async with get_session_factory().begin() as session:
            await _append_message(session, tid, cid, rid)
            await session.execute(sa.update(RunRecord).where(RunRecord.id == rid).values(status="COMPLETED"))
        await hub._poll_channels()
        assert hub.cached_run_status(tid, rid) == "COMPLETED"
        assert hub.stats().wakeups == 1
        assert [row.seq for row in (await anext(first)).rows] == [1]


async def test_poll_wakes_on_first_terminal_and_missing_per_tenant(tenant: TenantContext) -> None:
    tid, foreign = tenant.tenant_id, f"test-{uuid.uuid4()}"
    cid, rid = await _seed_run(tenant, status="CANCELLED")
    other_cid = uuid.uuid4()
    async with get_session_factory().begin() as session:
        session.add(Conversation(
            id=other_cid, tenant_id=foreign, user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id, status="ACTIVE",
        ))
    hub = EventTailHub(fallback_poll_sec=30)
    try:
        async with (
            asyncio.timeout(5), aclosing(hub),
            aclosing(hub.tail(tenant_id=tid, conversation_id=cid, run_id=rid)) as local,
            aclosing(hub.tail(tenant_id=foreign, conversation_id=other_cid, run_id=rid)) as other,
        ):
            await asyncio.gather(anext(local), anext(other))
            with capture_sql(runtime_db.get_engine(), "SELECT") as hits:
                await hub._poll_channels()
            assert len(hits) == 2
            assert hub.cached_run_status(tid, rid) == "CANCELLED"
            assert hub.cached_run_status(foreign, rid) == MISSING_RUN_STATUS
            assert hub.stats().wakeups == 2
            await asyncio.gather(anext(local), anext(other))
            await hub._poll_channels()
            assert hub.stats().wakeups == 2
    finally:
        async with get_session_factory().begin() as session:
            await session.execute(sa.delete(Conversation).where(Conversation.tenant_id == foreign))


async def test_poll_conversation_only_recovers_lost_hint_without_querying_runs(tenant: TenantContext) -> None:
    tid = tenant.tenant_id
    cid, rid = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as stream,
    ):
        await anext(stream)
        async with get_session_factory().begin() as session:
            await _append_message(session, tid, cid, rid)
        with capture_sql(runtime_db.get_engine(), "SELECT") as hits:
            await hub._poll_channels()
        assert len(hits) == 1 and "runtime.run_record" not in hits[0]
        assert hub.stats().run_state_queries == 0 and hub.stats().wakeups == 1
        assert [row.seq for row in (await anext(stream)).rows] == [1]


async def test_poll_does_not_restore_released_watches_or_hide_new_subscribers(tenant: TenantContext) -> None:
    tid = tenant.tenant_id
    cid, rid = await _seed_run(tenant, status="COMPLETED")
    new_cid, new_rid = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30)
    read, resume = asyncio.Event(), asyncio.Event()

    class PausedSession(AsyncSession):
        async def close(self) -> None:
            await super().close()
            read.set()
            await resume.wait()

    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid, run_id=rid)) as old,
        aclosing(hub.tail(tenant_id=tid, conversation_id=new_cid, run_id=new_rid)) as new,
        asyncio.TaskGroup() as tasks,
    ):
        await anext(old)
        hub.bind_session_factory(lambda: async_sessionmaker(runtime_db.get_engine(), class_=PausedSession))
        tasks.create_task(hub._poll_channels())
        await read.wait()
        hub.bind_session_factory(get_session_factory)
        await old.aclose()
        await anext(new)
        cold = tasks.create_task(hub.refresh_run_states(force=False))
        await asyncio.sleep(0)
        assert not cold.done()
        resume.set()
        await cold
        assert hub.cached_run_status(tid, rid) is None
        assert hub.cached_run_status(tid, new_rid) == "RUNNING"
        assert hub.stats().wakeups == 1  # 独立冷填充未联查水位，仍应唤醒。


async def test_timeout_cannot_skip_a_concurrent_shared_read(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = tenant.tenant_id
    cid, rid = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as stream,
    ):
        await anext(stream)
        channel = hub._channels[tid, cid]

        async def timeout(_subscriber: object) -> bool:
            if channel.read_seq == 0:
                await hub._shared_read(channel)
            return False

        monkeypatch.setattr(hub, "_wait", timeout)
        assert not (await anext(stream)).rows  # 超时空批使下一轮跳过主动读取。
        async with get_session_factory().begin() as session:
            await _append_message(session, tid, cid, rid)
        batch = await anext(stream)
        assert batch.caught_up and [row.seq for row in batch.rows] == [1]

        # 另一个读者在超时空批已交给调用方、生成器尚未恢复时推进，不会设置 waiter。
        assert not (await anext(stream)).rows
        async with get_session_factory().begin() as session:
            await _append_message(session, tid, cid, rid)
        await hub._shared_read(channel)

        class GuardedWaiter(asyncio.Event):
            clears = 0

            def clear(self) -> None:
                # 同步空转会阻塞事件循环，单靠 asyncio.timeout 无法让失败用例退出。
                self.clears += 1
                assert self.clears <= 2, "追尾循环没有交付已读入的行"
                super().clear()

        channel.subscribers[0].waiter = GuardedWaiter()
        batch = await anext(stream)
        assert batch.caught_up and [row.seq for row in batch.rows] == [2]


async def test_read_page_advances_past_old_watermark_without_reopening_closed_channels(
    tenant: TenantContext,
) -> None:
    tid = tenant.tenant_id
    cid, rid = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as stream,
    ):
        async with get_session_factory().begin() as session:
            await _append_message(session, tid, cid, rid)
        assert (await anext(stream)).through_seq == 1
        async with get_session_factory().begin() as session:
            await EventWriter(session).append_many([
                EventAppend(tid, cid, rid, "USER_MESSAGE", {"text": str(i)}) for i in (2, 3)
            ])
        hub.advance_watermark(tid, cid, 2)
        hub.advance_watermark(tid, cid, 1)
        batch = await anext(stream)
        assert [row.seq for row in batch.rows] == [2, 3]
        assert batch.through_seq == 3 and batch.caught_up
    hub.advance_watermark(tid, cid, 4)
    assert hub.stats().wakeups == 1 and hub.stats().active_channels == 0


async def test_terminal_status_refresh_wakes_subscribers_and_synthesizes_stop(
    tenant: TenantContext,
) -> None:
    conversation_id, run_id = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30, hint=NullWakeupHint())
    consumer = _Consumer(hub, tenant.tenant_id, conversation_id, run_id)
    try:
        await _wait_until(lambda: bool(consumer.batches), what="initial batch")
        await hub._poll_channels()
        assert hub.cached_run_status(tenant.tenant_id, run_id) == "RUNNING"
        initial_batches = len(consumer.batches)
        async with get_session_factory()() as session:
            await session.execute(
                sa.update(RunRecord)
                .where(RunRecord.id == run_id)
                .values(status="FAILED", error_code="RUN_ABANDONED", update_time=sa.func.now())
            )
            await session.commit()
        await hub._poll_channels()
        assert hub.cached_run_status(tenant.tenant_id, run_id) == "FAILED"
        assert hub.stats().wakeups == 1
        await _wait_until(
            lambda: len(consumer.batches) > initial_batches,
            what="terminal status wakes tail subscriber",
        )
        service, session = _service(hub)
        try:
            stop_result = await service._tail_stop(
                0,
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
        with capture_sql(runtime_db.get_engine(), "FROM runtime.run_record") as hits:
            await hub.refresh_run_states()
            await hub._poll_channels()
            assert await hub.refresh_run_states() is None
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
        with capture_sql(runtime_db.get_engine(), "FROM runtime.run_record") as hits:
            verdicts = await asyncio.gather(*(coordinator.check(identity) for identity in identities))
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
        with capture_sql(runtime_db.get_engine(), "FROM runtime.run_record") as hits:
            verdicts = await asyncio.gather(
                *(coordinator.check(identity) for identity in identities),
                coordinator.check(wrong_owner),
                coordinator.check(missing),
            )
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
        try:
            with capture_sql(runtime_db.get_engine(), "FROM runtime.run_record") as hits:
                before = hub.stats().run_state_queries
                results = await asyncio.gather(
                    *(
                        service._tail_stop(
                            0,
                            run_id,
                            tenant.tenant_id,
                        )
                        for _ in range(100)
                    )
                )
                after = hub.stats().run_state_queries
        finally:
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
        with capture_sql(runtime_db.get_engine(), "FROM runtime.run_record") as hits:
            before = hub.stats().run_state_queries
            await asyncio.gather(*(hub.refresh_run_states(force=False) for _ in range(10)))
            after = hub.stats().run_state_queries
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

    with capture_sql(runtime_db.get_engine(), "INSERT INTO runtime.canonical_event") as writes:
        first, second = await asyncio.gather(decide("en-US"), decide("zh-CN"))
        assert first == second and first in ("en-US", "zh-CN")
        assert await decide("zh-CN" if first == "en-US" else "en-US") == first
    assert len(writes) == 1
    with capture_sql(runtime_db.get_engine(), "FROM runtime.canonical_event") as reads:
        async with get_session_factory()() as session:
            assert await read_reply_locale(session, run, submission_id) == first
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


async def test_committed_local_deltas_reuse_window_and_match_replay(
    locale_source: tuple[RunRecord, uuid.UUID],
) -> None:
    run, submission_id = locale_source
    tid, cid = run.tenant_id, run.conversation_id
    hub = EventTailHub(fallback_poll_sec=30)
    service, session = _service(hub)
    async with (
        asyncio.timeout(5), aclosing(hub), aclosing(session),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as first,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as second,
    ):
        await asyncio.gather(anext(first), anext(second))
        with capture_sql(runtime_db.get_engine(), "FROM runtime.canonical_event") as hits:
            delivered = []
            for text in ("首\x00段", "后续"):
                payload = {"delta": text, "reply_generation": 1}
                await service._persist_event(run, submission_id, "message.delta", payload, flush_now=True)
                payload["delta"] = "changed by caller"
                batch = await anext(first)
                assert batch.caught_up and len(batch.rows) == 1
                delivered.extend(batch.rows)
            assert list((await anext(second)).rows) == delivered
            assert not hits, "已提交的连续本地增量不应再次查询事件表"
        async with aclosing(EventTailHub()) as remote, aclosing(
            remote.tail(tenant_id=tid, conversation_id=cid)
        ) as replay:
            assert list((await anext(replay)).rows) == delivered
        assert [r.payload_json["delta"] for r in delivered] == ["首␀段", "后续"]


async def test_lagging_subscriber_reuses_read_page(tenant: TenantContext) -> None:
    tid = tenant.tenant_id
    cid, rid = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as reader,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as slow,
    ):
        await asyncio.gather(anext(reader), anext(slow))
        async with get_session_factory().begin() as session:
            await _append_message(session, tid, cid, rid)
        await hub.publish(tenant_id=tid, conversation_id=cid)
        page = await anext(reader)
        before = hub.stats().upstream_rounds
        assert [r.seq for r in page.rows] == [1]
        assert await anext(slow) == page
        assert hub.stats().upstream_rounds == before


async def test_reconnect_while_shared_reader_is_behind_without_hint(tenant: TenantContext) -> None:
    tid = tenant.tenant_id
    cid, rid = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30, page_size=1)
    async with get_session_factory().begin() as session:
        for _ in range(4):
            await _append_message(session, tid, cid, rid)
    async with asyncio.timeout(5), aclosing(hub), aclosing(
        hub.tail(tenant_id=tid, conversation_id=cid)
    ) as reader:
        assert [r.seq for r in (await anext(reader)).rows] == [1]
        async with get_session_factory().begin() as session:
            await _append_message(session, tid, cid, rid)
        await hub.check_run_cursor(tenant_id=tid, run_id=rid, after_seq=5)
        async with aclosing(hub.tail(tenant_id=tid, conversation_id=cid, after_seq=5)) as latest:
            batch = await anext(latest)
            assert batch.caught_up and not batch.rows and batch.through_seq == 5
        assert [(await anext(reader)).rows[0].seq for _ in range(4)] == [2, 3, 4, 5]


def _pause_tail_page(
    hub: EventTailHub, monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, asyncio.Event]:
    reading, resume = asyncio.Event(), asyncio.Event()
    original = hub._page_with_watermark_in

    async def pause(
        session: AsyncSession, channel: _Channel, *, after_seq: int,
    ) -> tuple[int, list[CanonicalEventView]]:
        result = await original(session, channel, after_seq=after_seq)
        reading.set()
        await resume.wait()
        return result

    monkeypatch.setattr(hub, "_page_with_watermark_in", pause)
    return reading, resume


async def test_lagging_subscriber_joins_inflight_page_instead_of_losing_wakeup(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = tenant.tenant_id
    cid, rid = await _seed_run(tenant)
    hub = EventTailHub(fallback_poll_sec=30)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as reader,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as slow,
        asyncio.TaskGroup() as tasks,
    ):
        await asyncio.gather(anext(reader), anext(slow))
        async with get_session_factory().begin() as session:
            await _append_message(session, tid, cid, rid)
        await hub.publish(tenant_id=tid, conversation_id=cid)
        assert [r.seq for r in (await anext(reader)).rows] == [1]
        async with get_session_factory().begin() as session:
            await _append_message(session, tid, cid, rid)
        await hub.publish(tenant_id=tid, conversation_id=cid)
        reading, resume = _pause_tail_page(hub, monkeypatch)
        before = hub.stats().upstream_rounds
        current = tasks.create_task(anext(reader))
        await reading.wait()
        lagged = tasks.create_task(anext(slow))
        await asyncio.sleep(0)
        resume.set()
        assert [r.seq for r in (await current).rows] == [2]
        assert [r.seq for r in (await lagged).rows] == [1, 2]
        assert hub.stats().upstream_rounds == before + 1


async def test_local_delta_with_missing_predecessor_or_extra_fields_reads_pg(
    locale_source: tuple[RunRecord, uuid.UUID],
) -> None:
    run, submission_id = locale_source
    tid, cid = run.tenant_id, run.conversation_id
    hub = EventTailHub(fallback_poll_sec=30)
    service, session = _service(hub)
    async with (
        asyncio.timeout(5), aclosing(hub), aclosing(session),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as stream,
    ):
        await anext(stream)
        before = hub.stats().upstream_rounds
        async with get_session_factory().begin() as other:
            await _append_message(other, tid, cid, run.id)
        data = {"delta": "两行", "reply_generation": 0}
        await service._persist_event(run, submission_id, "message.delta", data)
        assert [r.seq for r in (await anext(stream)).rows] == [1, 2]
        await service._persist_event(run, submission_id, "message.delta", {**data, "extra": ("a", "b")})
        (row,) = (await anext(stream)).rows
        assert row.seq == 3 and row.payload_json["extra"] == ["a", "b"]
        assert hub.stats().upstream_rounds == before + 2


async def test_rolled_back_delta_never_wakes_or_advances_local_tail(
    locale_source: tuple[RunRecord, uuid.UUID], monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, submission_id = locale_source
    tid, cid = run.tenant_id, run.conversation_id
    hub = EventTailHub(fallback_poll_sec=30)
    service, session = _service(hub)

    async def fail_commit(writing: AsyncSession) -> None:
        assert await writing.scalar(sa.select(CanonicalEvent.seq).where(CanonicalEvent.run_id == run.id)) == 1
        assert not hub.stats().wakeups
        raise sa.exc.SQLAlchemyError("commit failed")

    async with (
        asyncio.timeout(5), aclosing(hub), aclosing(session),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as stream,
    ):
        await anext(stream)
        data = {"delta": "未提交", "reply_generation": 0}
        with monkeypatch.context() as patch, pytest.raises(AppError) as error:
            patch.setattr(AsyncSession, "commit", fail_commit)
            await service._persist_event(run, submission_id, "message.delta", data)
        assert error.value.code == ErrorCode.RUN_EVENT_PERSISTENCE_FAILED
        assert hub.stats().wakeups == 0 and hub._channels[tid, cid].read_seq == 0
        assert await hub.watermark(tenant_id=tid, conversation_id=cid) == 0
        await service._persist_event(run, submission_id, "message.delta", {**data, "delta": "已提交"})
        (row,) = (await anext(stream)).rows
        assert row.seq == 1 and row.payload_json["delta"] == "已提交"


async def test_local_commit_during_initial_read_preserves_snapshot_then_reads_delta(
    locale_source: tuple[RunRecord, uuid.UUID], monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, submission_id = locale_source
    tid, cid = run.tenant_id, run.conversation_id
    hub = EventTailHub(fallback_poll_sec=30)
    service, session = _service(hub)
    reading, resume = _pause_tail_page(hub, monkeypatch)
    async with (
        asyncio.timeout(5), aclosing(hub), aclosing(session),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as stream,
        asyncio.TaskGroup() as tasks,
    ):
        first = tasks.create_task(anext(stream))
        await reading.wait()
        data = {"delta": "提交", "reply_generation": 1}
        await service._persist_event(run, submission_id, "message.delta", data)
        resume.set()
        assert await first == TailBatch(rows=(), through_seq=0, caught_up=True)
        (row,) = (await anext(stream)).rows
        assert row.seq == 1 and row.payload_json == data
        assert hub.stats().upstream_rounds == 2 and not hub.stats().fallback_polls


async def _seed_tail_history(tenant: TenantContext, count: int) -> tuple[uuid.UUID, uuid.UUID]:
    cid, rid = await _seed_run(tenant)
    entry = EventAppend(
        tenant.tenant_id, cid, rid, "ASSISTANT_DELTA", {"delta": "x"}, stream_type="message.delta",
    )
    async with get_session_factory().begin() as session:
        seqs = await EventWriter(session).append_many([entry] * count)
        assert seqs == tuple(range(1, count + 1))
        await session.flush()
        async with aclosing(EventTailHub()) as reader:
            assert await reader.watermark(tenant_id=tenant.tenant_id, conversation_id=cid) == 0
    return cid, rid


@pytest.mark.parametrize("after_first_frame", [False, True])
async def test_soft_deleted_conversation_closes_only_an_already_open_run_stream(
    tenant: TenantContext, after_first_frame: bool,
) -> None:
    tid = tenant.tenant_id
    cid, rid = await _seed_tail_history(tenant, 1)
    hub = EventTailHub(fallback_poll_sec=30)
    service, session = _service(hub)
    async with asyncio.timeout(5), aclosing(hub), aclosing(session):
        start = await service.tail_run_events(rid, tid)
        frames = iter_sse_frames(start.events, run_id=rid, heartbeat_sec=30)
        async with aclosing(frames), aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as slow:
            if after_first_frame:
                assert "event: message.delta" in await anext(frames)
                assert (await anext(slow)).through_seq == 1
            async with get_session_factory().begin() as writer:
                await EventWriter(writer).append(
                    tenant_id=tid, conversation_id=cid, run_id=rid, event_type="ASSISTANT_DELTA",
                    payload={"delta": "hidden"}, stream_type="message.delta",
                )
                await writer.execute(sa.update(Conversation).where(
                    Conversation.tenant_id == tid, Conversation.id == cid,
                ).values(is_deleted=True))
            with capture_sql(runtime_db.get_engine(), "SELECT") as reads:
                await hub.publish(tenant_id=tid, conversation_id=cid)
                assert await anext(frames, None) is None
                if after_first_frame:
                    assert await anext(slow, None) is None
            assert len(reads) == 1
            assert hub.stats().active_channels == 0 and not hub._run_watch_counts
        with pytest.raises(AppError) as reopened:
            await service.tail_run_events(rid, tid)
        assert reopened.value.code == ErrorCode.COMMON_NOT_FOUND
        with pytest.raises(AppError) as foreign:
            await anext(hub.tail(tenant_id=f"other-{tid}", conversation_id=cid))
        assert foreign.value.code == ErrorCode.COMMON_NOT_FOUND


@pytest.mark.parametrize("size", [200, 2_000, 10_000])
async def test_one_missing_row_keeps_scope_bounds_and_page_cost_constant(
    tenant: TenantContext, size: int,
) -> None:
    cid, rid = await _seed_tail_history(tenant, size)
    hub = EventTailHub(fallback_poll_sec=30)
    service, session = _service(hub)
    async with asyncio.timeout(5), aclosing(hub), aclosing(session):
        with capture_sql(runtime_db.get_engine(), "SELECT") as hits:
            start = await service.tail_run_events(rid, tenant.tenant_id, after_seq=size - 1)
            assert start.conversation_id == cid
            assert len(hits) == 1 and "run_record" in hits[0] and "payload_json" not in hits[0]
            async with aclosing(start.events) as stream:
                assert (await anext(stream)).seq == size
                assert len(hits) == 2 and "payload_json" in hits[1]
                assert hub.stats().pages_read == 1
            assert hub.stats().active_channels == 0


async def test_distant_cursors_do_not_block_or_skip_history(tenant: TenantContext) -> None:
    tid = tenant.tenant_id
    cid, _ = await _seed_tail_history(tenant, 10_000)
    for order in ("together", "low_first", "high_first"):
        hub = EventTailHub(fallback_poll_sec=30)
        async with (
            asyncio.timeout(15), aclosing(hub),
            aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as low,
            aclosing(hub.tail(tenant_id=tid, conversation_id=cid, after_seq=9_999)) as high,
        ):
            with capture_sql(runtime_db.get_engine(), "FROM runtime.canonical_event") as reads:
                if order == "together":
                    left, right = await asyncio.gather(anext(low), anext(high))
                elif order == "low_first":
                    left, right = await anext(low), await anext(high)
                    assert hub._channels[tid, cid].read_seq == 200
                else:
                    right, left = await anext(high), await anext(low)
                assert len(reads) == (1 if order == "together" else 2)
            assert [row.seq for row in right.rows] == [10_000] and right.caught_up
            assert hub.stats().pages_read == 2
            seen = [row.seq for row in left.rows]
            while not left.caught_up:
                left = await anext(low)
                seen.extend(row.seq for row in left.rows)
            assert seen == list(range(1, 10_001))
            assert hub.stats().pages_read == 51 and not hub.stats().fallback_polls


async def test_ahead_cursor_cannot_advance_other_subscribers(tenant: TenantContext) -> None:
    tid = tenant.tenant_id
    cid, _ = await _seed_tail_history(tenant, 6)
    hub = EventTailHub(fallback_poll_sec=30, page_size=2, window_rows=2)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid, after_seq=1 << 63)) as invalid,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid, after_seq=5)) as high,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as low,
    ):
        async def assert_rejected() -> None:
            with pytest.raises(AppError) as error:
                await anext(invalid)
            assert error.value.code == ErrorCode.CURSOR_AHEAD
            assert error.value.data == {"after_seq": 1 << 63, "through_seq": 6}

        _, latest, earliest = await asyncio.gather(assert_rejected(), anext(high), anext(low))
        assert [r.seq for r in latest.rows] == [6]
        assert [r.seq for r in earliest.rows] == [1, 2]
        channel = hub._channels[tid, cid]
        assert (channel.floor_seq, channel.read_seq, channel.through_seq) == (5, 6, 6)


@pytest.mark.parametrize("fast_first", [True, False])
async def test_backfill_is_shared_and_survives_one_disconnect(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch, fast_first: bool,
) -> None:
    tid = tenant.tenant_id
    cid, _ = await _seed_tail_history(tenant, 8)
    hub = EventTailHub(fallback_poll_sec=30, page_size=2)
    head, missing = (6, 0) if fast_first else (0, 6)
    original = hub._page_in
    started, release = asyncio.Event(), asyncio.Event()
    positions: list[int] = []

    async def pause_read(
        session: AsyncSession, channel: _Channel, *, after_seq: int, through_seq: int | None = None,
    ) -> list[CanonicalEventView]:
        positions.append(after_seq)
        rows = await original(session, channel, after_seq=after_seq, through_seq=through_seq)
        started.set()
        await release.wait()
        return rows

    monkeypatch.setattr(hub, "_page_in", pause_read)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid, after_seq=head)) as shared,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid, after_seq=missing)) as cancelled,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid, after_seq=missing)) as remaining,
        asyncio.TaskGroup() as tasks,
    ):
        await anext(shared)
        peer = tasks.create_task(anext(cancelled))
        await started.wait()
        reader = tasks.create_task(anext(remaining))
        await asyncio.sleep(0)
        peer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await peer
        release.set()
        assert [r.seq for r in (await reader).rows] == [missing + 1, missing + 2]
        assert positions == [missing] and not hub._channels[tid, cid].backfills
        assert hub._channels[tid, cid].read_seq == head + 2


async def test_two_empty_ranges_in_one_snapshot_do_not_requery_on_open(tenant: TenantContext) -> None:
    tid = tenant.tenant_id
    cid, _ = await _seed_run(tenant)
    async with get_session_factory().begin() as session:
        await session.execute(sa.update(Conversation).where(Conversation.id == cid).values(last_seq=8))
    hub = EventTailHub(fallback_poll_sec=30, page_size=2)
    async with (
        asyncio.timeout(5), aclosing(hub),
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid)) as low,
        aclosing(hub.tail(tenant_id=tid, conversation_id=cid, after_seq=6)) as high,
    ):
        with capture_sql(runtime_db.get_engine(), "FROM runtime.canonical_event") as hits:
            initial = await asyncio.gather(anext(low), anext(high))
            assert initial == [TailBatch((), 8, False)] * 2
            assert len(hits) == 1
            await hub._poll_channels()
            assert await asyncio.gather(anext(low), anext(high)) == initial
            assert len(hits) == 3
            assert sorted(s.cursor for s in hub._channels[tid, cid].subscribers) == [0, 6]
