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
from muad_agent_runtime.application.async_tools.continuation_service import ExecutionIdentity
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.event_tail_hub import EventTailHub, NullWakeupHint, TailBatch
from muad_agent_runtime.application.ports import NullPlatformSettingsClient
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Conversation, RunRecord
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
