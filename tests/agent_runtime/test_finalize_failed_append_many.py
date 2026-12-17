"""TASK-014: failed finalize writes one append_many batch and one last_seq update."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from muad_agent_runtime.application import run_service as run_service_module
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.ports import NullPlatformSettingsClient
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.application.run_submission import RunSubmissionService
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    ChannelNotification,
    ChannelNotificationFeed,
    Conversation,
    RunRecord,
    RunSubmission,
)
from muad_contracts import RunStatus
from sqlalchemy import event, func, select, text
from sqlalchemy.engine import Connection, ExecutionContext

from agent_runtime.conftest import FakeResolveClient, TenantContext

pytestmark = pytest.mark.integration
ENTRY_ID = uuid.uuid4()
INSTANCE = "instance-a"


@contextlib.contextmanager
def _capture_sql() -> Iterator[list[str]]:
    statements: list[str] = []
    engine = runtime_db.get_engine().sync_engine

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

    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", listener)


@dataclass(frozen=True)
class SeededRun:
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    submission_id: uuid.UUID
    user_id: uuid.UUID


async def _seed_run(tenant: TenantContext, *, counter: int = 2) -> SeededRun:
    now = datetime.now(UTC)
    factory = get_session_factory()
    async with factory() as session, session.begin():
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=ENTRY_ID,
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=RunStatus.RUNNING,
            input_text="fail",
            trace_id=uuid.uuid4().hex,
            lease_owner=INSTANCE,
            execution_epoch=1,
            lease_until=now + timedelta(minutes=5),
            deadline_at=now + timedelta(minutes=10),
            start_time=now,
        )
        session.add(run)
        await session.flush()
        submission = await RunSubmissionService(factory).record_in(
            session,
            tenant_id=tenant.tenant_id,
            idempotency_key=f"failed-{uuid.uuid4()}",
            endpoint="create-run",
            actor_user_id=tenant.platform_user_id,
            run_id=run.id,
            conversation_id=conversation.id,
            request_fingerprint="sha256:" + "b" * 64,
        )
        await session.execute(
            text(
                "INSERT INTO runtime.run_admission_counter"
                " (tenant_id, scope_type, scope_key, open_run_count)"
                " VALUES (:tenant_id, 'USER', :scope_key, :count)"
                " ON CONFLICT (tenant_id, scope_type, scope_key)"
                " DO UPDATE SET open_run_count = EXCLUDED.open_run_count"
            ).bindparams(
                tenant_id=tenant.tenant_id,
                scope_key=str(tenant.platform_user_id),
                count=counter,
            )
        )
        return SeededRun(run.id, conversation.id, submission.id, tenant.platform_user_id)


def _service(session: Any, fake_resolve: FakeResolveClient) -> RunService:
    return RunService(
        session,
        fake_resolve,
        INSTANCE,
        NullPlatformSettingsClient(),
        supervisor=ExecutionSupervisor(),
    )


async def _counter(tenant_id: str) -> int:
    async with get_session_factory()() as session:
        value = await session.scalar(
            text(
                "SELECT open_run_count FROM runtime.run_admission_counter"
                " WHERE tenant_id = :tenant_id AND scope_type = 'USER'"
            ),
            {"tenant_id": tenant_id},
        )
    return int(value or 0)


async def test_finalize_failed_writes_one_append_many_and_releases_once(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    seed = await _seed_run(tenant, counter=2)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        service = _service(session, fake_resolve)
        with _capture_sql() as statements:
            event = await service._finalize_failed(
                run,
                seed.submission_id,
                RuntimeError("boom"),
                agent_key="agent",
            )
    assert event.type == "run.failed" and event.seq == 3
    sequence_updates = [
        s
        for s in statements
        if "UPDATE runtime.conversation SET" in s and "last_seq" in s
    ]
    assert len(sequence_updates) == 1, "append_many 只能更新一次 conversation.last_seq"
    event_inserts = [s for s in statements if "INSERT INTO runtime.canonical_event" in s]
    assert len(event_inserts) <= 3
    run_updates = [s for s in statements if "UPDATE runtime.run_record" in s]
    assert len(run_updates) == 1 and "admission_released_at" in run_updates[0]
    assert not any(
        "run_continuation" in s.lower() and "FOR UPDATE" in s.upper()
        for s in statements
    ), "终态收尾不写 continuation，不应额外锁 continuation 行"
    assert len([s for s in statements if "runtime.run_admission_counter" in s]) == 1

    factory = get_session_factory()
    async with factory() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None and run.status == "FAILED"
        assert run.admission_released_at is not None and run.lease_owner is None
        events = list(
            await session.scalars(
                select(CanonicalEvent)
                .where(CanonicalEvent.run_id == seed.run_id)
                .order_by(CanonicalEvent.seq)
            )
        )
        assert [(e.seq, e.event_type, e.stream_type) for e in events] == [
            (1, "ASSISTANT_MESSAGE", None),
            (2, "ASSISTANT_DELTA", "message.delta"),
            (3, "RUN_FAILED", "run.failed"),
        ]
        conversation = await session.get(Conversation, seed.conversation_id)
        assert conversation is not None and conversation.last_seq == 3
        submission = await session.get(RunSubmission, seed.submission_id)
        assert submission is not None and submission.status == "CLOSED"
        assert submission.last_seq == 3
        notifications = list(
            await session.scalars(
                select(ChannelNotification).where(ChannelNotification.run_id == seed.run_id)
            )
        )
        assert len(notifications) == 1
        feed = await session.scalar(
            select(ChannelNotificationFeed).where(
                ChannelNotificationFeed.tenant_id == tenant.tenant_id,
                ChannelNotificationFeed.user_id == seed.user_id,
            )
        )
        assert feed is not None and feed.last_seq == 1
    assert await _counter(tenant.tenant_id) == 1

    replay = await service._finalize_failed(
        run,
        seed.submission_id,
        RuntimeError("again"),
        agent_key="agent",
    )
    assert replay.seq == event.seq
    assert await _counter(tenant.tenant_id) == 1
    async with factory() as session:
        assert await session.scalar(
            select(func.count())
            .select_from(CanonicalEvent)
            .where(CanonicalEvent.run_id == seed.run_id)
        ) == 3
        assert await session.scalar(
            select(func.count())
            .select_from(ChannelNotification)
            .where(ChannelNotification.run_id == seed.run_id)
        ) == 1


async def test_finalize_failed_rolls_back_terminal_admission_and_events_together(
    tenant: TenantContext, fake_resolve: FakeResolveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed_run(tenant, counter=2)

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("notification failed")

    monkeypatch.setattr(run_service_module, "write_run_notification", _boom)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        service = _service(session, fake_resolve)
        with pytest.raises(RuntimeError, match="notification failed"):
            await service._finalize_failed(
                run,
                seed.submission_id,
                RuntimeError("boom"),
                agent_key="agent",
            )
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None and run.status == "RUNNING"
        assert run.admission_released_at is None
        assert await session.scalar(
            select(func.count())
            .select_from(CanonicalEvent)
            .where(CanonicalEvent.run_id == seed.run_id)
        ) == 0
        assert await session.scalar(
            select(func.count())
            .select_from(ChannelNotification)
            .where(ChannelNotification.tenant_id == tenant.tenant_id)
        ) == 0
        submission = await session.get(RunSubmission, seed.submission_id)
        assert submission is not None and submission.status == "OPEN"
        conversation = await session.get(Conversation, seed.conversation_id)
        assert conversation is not None and conversation.last_seq == 0
    assert await _counter(tenant.tenant_id) == 2
