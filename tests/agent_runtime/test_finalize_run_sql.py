"""TASK-014: Run finalize SQL merges on real PostgreSQL."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.channel_notifications import (
    KIND_RUN_COMPLETED,
    write_run_notification,
)
from muad_agent_runtime.application.context_builder import SkillRecovery
from muad_agent_runtime.application.executor import ExecutionDefaults, ExecutorRunContext
from muad_agent_runtime.application.memory_job_enqueue import enqueue_completed
from muad_agent_runtime.application.ports import NullPlatformSettingsClient
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.run_service import RunService, build_snapshot
from muad_agent_runtime.application.run_submission import RunSubmissionService
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    ChannelNotification,
    ChannelNotificationFeed,
    Conversation,
    MemoryConsolidationJob,
    MemoryScope,
    MessageDelivery,
    RunRecord,
    RunSubmission,
)
from muad_contracts import RunStatus
from muad_contracts.platform_settings import MemoryPolicySettings
from muad_message_delivery import run_terminal_key
from sqlalchemy import event, select, text
from sqlalchemy.engine import Connection, ExecutionContext
from sqlalchemy.ext.asyncio import AsyncSession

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


async def _seed_run(
    tenant: TenantContext,
    resolved: FakeResolveClient,
    *,
    cancel_requested: bool = False,
    snapshot: bool = True,
    memory_enabled: bool = False,
    counter: int = 1,
) -> SeededRun:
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
        snapshot_row = build_snapshot(
            tenant_id=tenant.tenant_id,
            resolved=resolved.response,
            execution=ExecutionDefaults(
                memory_policy=MemoryPolicySettings(
                    consolidation_enabled=memory_enabled,
                )
            ),
        )
        session.add(snapshot_row)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=RunStatus.RUNNING,
            input_text="finalize",
            trace_id=uuid.uuid4().hex,
            cancel_requested=cancel_requested,
            lease_owner=INSTANCE,
            execution_epoch=1,
            lease_until=now + timedelta(minutes=5),
            deadline_at=now + timedelta(minutes=10),
            start_time=now,
            snapshot_id=snapshot_row.id if snapshot else None,
        )
        session.add(run)
        await session.flush()
        submission = await RunSubmissionService(factory).record_in(
            session,
            tenant_id=tenant.tenant_id,
            idempotency_key=f"finalize-{uuid.uuid4()}",
            endpoint="create-run",
            actor_user_id=tenant.platform_user_id,
            run_id=run.id,
            conversation_id=conversation.id,
            request_fingerprint="sha256:" + "a" * 64,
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


def _service(session: AsyncSession, fake_resolve: FakeResolveClient) -> RunService:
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


def _assert_terminal_writes(statements: list[str]) -> None:
    run_selects = [
        statement
        for statement in statements
        if "FROM runtime.run_record" in statement
        and statement.lstrip().upper().startswith("SELECT")
    ]
    assert len(run_selects) == 1, "只允许一次 FOR UPDATE 源锁读取"
    assert "FOR UPDATE" in run_selects[0]
    run_updates = [s for s in statements if "UPDATE runtime.run_record" in s]
    assert len(run_updates) == 1, "终态更新与 admission_released_at 应合并为一条条件 UPDATE"
    assert "admission_released_at" in run_updates[0]
    counter_statements = [s for s in statements if "runtime.run_admission_counter" in s]
    assert len(counter_statements) == 1, "计数释放应为单条 CTE"
    feed_statements = [s for s in statements if "channel_notification_feed" in s]
    assert len(feed_statements) == 1 and "last_seq" in feed_statements[0]
    assert "FOR UPDATE" not in feed_statements[0]
    updates = [s for s in statements if "UPDATE runtime.conversation SET" in s]
    assert len(updates) == 1
    assert "last_seq" in updates[0] and "last_message_at" in updates[0]


async def _assert_single_completion(tenant: TenantContext, seed: SeededRun) -> None:
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None
        assert run.status == "COMPLETED" and run.admission_released_at is not None
        assert run.lease_owner is None and run.lease_until is None
        submission = await session.get(RunSubmission, seed.submission_id)
        assert submission is not None and submission.status == "CLOSED" and submission.last_seq == 2
        events = await session.execute(
            select(CanonicalEvent.seq, CanonicalEvent.event_type)
            .where(CanonicalEvent.run_id == seed.run_id)
            .order_by(CanonicalEvent.seq)
        )
        assert events.all() == [
            (1, "ASSISTANT_MESSAGE"),
            (2, "RUN_COMPLETED"),
        ]
        conversation = await session.get(Conversation, seed.conversation_id)
        assert conversation is not None and conversation.last_seq == 2
        assert conversation.last_message_at is not None
        notifications = await session.scalars(
            select(ChannelNotification.seq).where(ChannelNotification.run_id == seed.run_id)
        )
        assert notifications.all() == [1]
        feed = await session.scalar(
            select(ChannelNotificationFeed).where(
                ChannelNotificationFeed.tenant_id == tenant.tenant_id,
                ChannelNotificationFeed.user_id == seed.user_id,
            )
        )
        assert feed is not None and feed.last_seq == 1
    assert await _counter(tenant.tenant_id) == 1


async def test_finalize_run_merges_lock_admission_notification_sql(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    seed = await _seed_run(tenant, fake_resolve, counter=2)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None
        service = _service(session, fake_resolve)
        with _capture_sql() as statements:
            first = await service._finalize_run(
                run,
                seed.submission_id,
                "done",
                agent_key="agent",
            )
    assert first.type == "run.completed" and first.seq == 2

    _assert_terminal_writes(statements)
    await _assert_single_completion(tenant, seed)

    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None
        service = _service(session, fake_resolve)
        with _capture_sql() as replay_sql:
            replay = await service._finalize_run(
                run,
                seed.submission_id,
                "rewritten",
                agent_key="agent",
            )
    assert not any("UPDATE runtime.conversation SET" in sql for sql in replay_sql)
    assert replay.seq == first.seq and replay.data["final_text"] == "done"
    await _assert_single_completion(tenant, seed)


@pytest.mark.parametrize(
    "after_write", ["UPDATE runtime.run_record ", "INSERT INTO runtime.channel_notification "]
)
async def test_finalize_write_failure_rolls_back_then_retries_once(
    tenant: TenantContext, fake_resolve: FakeResolveClient, after_write: str
) -> None:
    seed = await _seed_run(tenant, fake_resolve, counter=2)
    factory = get_session_factory()
    engine = runtime_db.get_engine().sync_engine

    def fail_write(conn: Connection, _cursor: object, sql: str, *_args: object) -> None:
        if after_write in sql:
            conn.exec_driver_sql("SELECT 1 / 0")  # 让 PG 真正中止此事务。

    async with factory() as session:
        service = _service(session, fake_resolve)
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None
        event.listen(engine, "after_cursor_execute", fail_write)
        try:
            with pytest.raises(sa.exc.DBAPIError) as caught:
                await service._finalize_run_once(run, seed.submission_id, "done", agent_key="agent")
            assert caught.value.orig.sqlstate == "22012"
        finally:
            event.remove(engine, "after_cursor_execute", fail_write)

    assert await _counter(tenant.tenant_id) == 2
    async with factory() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None and run.status == "RUNNING" and run.admission_released_at is None
        submission = await session.get(RunSubmission, seed.submission_id)
        assert submission is not None and submission.status == "OPEN" and submission.last_seq is None
        conversation = await session.get(Conversation, seed.conversation_id)
        assert conversation is not None and conversation.last_seq == 0
        assert conversation.last_message_at is None
        for model in (CanonicalEvent, ChannelNotification, ChannelNotificationFeed):
            assert await session.scalar(
                select(model.id).where(model.tenant_id == tenant.tenant_id).limit(1)
            ) is None, model.__name__
        service = _service(session, fake_resolve)
        completed = await service._finalize_run(run, seed.submission_id, "done", agent_key="agent")
        assert completed.type == "run.completed" and completed.seq == 2
    await _assert_single_completion(tenant, seed)


async def test_already_published_answer_finishes_without_duplicating_the_message(
    tenant: TenantContext, fake_resolve: FakeResolveClient,
) -> None:
    seed = await _seed_run(tenant, fake_resolve, counter=2)
    factory = get_session_factory()
    async with factory() as session:
        await EventWriter(session).append(
            tenant_id=tenant.tenant_id, conversation_id=seed.conversation_id,
            run_id=seed.run_id, submission_id=seed.submission_id,
            event_type="ASSISTANT_MESSAGE", payload={"text": "published"},
        )
        await session.commit()
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None
        with _capture_sql() as statements:
            done = await _service(session, fake_resolve)._finalize_run(
                run, seed.submission_id, None, agent_key="agent"
            )
        assert done.seq == 2 and done.data["final_text"] == ""
    _assert_terminal_writes(statements)
    await _assert_single_completion(tenant, seed)


async def test_finalize_run_ignores_replayed_family_from_previous_epoch(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    seed = await _seed_run(tenant, fake_resolve)
    factory = get_session_factory()
    async with factory() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None
        service = _service(session, fake_resolve)
        context = ExecutorRunContext(
            tenant_id=tenant.tenant_id,
            run_id=seed.run_id,
            conversation_id=seed.conversation_id,
            user_id=seed.user_id,
            submission_id=seed.submission_id,
        )
        restored = service._restored_run_context(
            run, context, SkillRecovery(first_family="skill:report")
        )
        assert restored is not None and restored.task_family == "skill:report"
        # Keep the same owner and Run so only the epoch invalidates the replay.
        run.execution_epoch += 1
        await session.commit()
        await service._finalize_run(run, seed.submission_id, "done", agent_key="agent")

    async with factory() as session:
        settled = await session.get(RunRecord, seed.run_id)
        assert settled is not None and settled.status == RunStatus.COMPLETED
        assert settled.task_family == f"agent:{tenant.agent_id}"


async def test_finalize_run_cancelled_path_keeps_events_and_release_consistent(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    seed = await _seed_run(
        tenant, fake_resolve, cancel_requested=True, snapshot=False, counter=2
    )
    async with get_session_factory()() as session:
        service = _service(session, fake_resolve)
        event = await service._finalize_run(
            await session.get(RunRecord, seed.run_id),
            seed.submission_id,
            "ignored",
            agent_key="agent",
        )
    assert event.data["status"] == "CANCELLED"
    async with get_session_factory()() as session:
        conversation = await session.get(Conversation, seed.conversation_id)
        assert conversation is not None and conversation.last_message_at is None
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None and run.status == "CANCELLED"
        assert run.admission_released_at is not None
        events = list(
            await session.scalars(
                select(CanonicalEvent)
                .where(CanonicalEvent.run_id == seed.run_id)
                .order_by(CanonicalEvent.seq)
            )
        )
        assert [(e.seq, e.event_type) for e in events] == [
            (1, "CANCEL"),
            (2, "RUN_COMPLETED"),
        ]
    assert await _counter(tenant.tenant_id) == 1


async def test_run_output_attachments_uses_single_query(
    tenant: TenantContext,
) -> None:
    now = datetime.now(UTC)
    factory = get_session_factory()
    async with factory() as session, session.begin():
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=RunStatus.COMPLETED,
            input_text="attachments",
            trace_id=uuid.uuid4().hex,
            start_time=now,
        )
        session.add(run)
        await session.flush()
        logical = uuid.uuid4()
        old = Artifact(
            tenant_id=tenant.tenant_id,
            run_id=run.id,
            conversation_id=conversation.id,
            artifact_type="OUTPUT",
            logical_file_id=logical,
            version=1,
            storage_key="runs/old.txt",
            media_type="text/plain",
            size=1,
            checksum="sha256:" + "a" * 64,
            metadata_json={},
        )
        new = Artifact(
            tenant_id=tenant.tenant_id,
            run_id=run.id,
            conversation_id=conversation.id,
            artifact_type="OUTPUT",
            logical_file_id=logical,
            version=2,
            storage_key="runs/new.txt",
            media_type="text/plain",
            size=2,
            checksum="sha256:" + "b" * 64,
            metadata_json={"kind": "DOCUMENT", "filename": "new.txt"},
        )
        explicit = Artifact(
            tenant_id=tenant.tenant_id,
            run_id=run.id,
            conversation_id=conversation.id,
            artifact_type="OUTPUT",
            logical_file_id=uuid.uuid4(),
            version=1,
            storage_key="runs/explicit.txt",
            media_type="text/plain",
            size=3,
            checksum="sha256:" + "c" * 64,
            metadata_json={},
        )
        session.add_all([old, new, explicit])
        await session.flush()
        await EventWriter(session).append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            run_id=run.id,
            event_type="ARTIFACT_CREATED",
            payload={"artifact_id": str(explicit.id)},
            artifact_id=explicit.id,
        )
        unknown = Artifact(
            tenant_id=tenant.tenant_id,
            run_id=run.id,
            conversation_id=conversation.id,
            artifact_type="OUTPUT",
            logical_file_id=uuid.uuid4(),
            version=1,
            storage_key="runs/unknown.txt",
            media_type="text/plain",
            size=4,
            checksum="sha256:" + "d" * 64,
            metadata_json={},
        )
        session.add(unknown)
        await session.flush()
        session.add(
            MessageDelivery(
                tenant_id=tenant.tenant_id,
                owner_type="RUN",
                owner_id=run.id,
                message_key=f"run:{run.id}:artifact:{unknown.id}",
                kind="ARTIFACT",
                target_key="WECOM:test",
                payload_json={"attachments": [{"artifact_id": str(unknown.id)}]},
                status="UNKNOWN",
                attempt_count=1,
            )
        )
        run_id = run.id
    async with factory() as session:
        with _capture_sql() as statements:
            attachments = await RunService._run_output_attachments(
                object.__new__(RunService),
                session,
                tenant_id=tenant.tenant_id,
                run_id=run_id,
            )
    assert [item["artifact_id"] for item in attachments] == [str(new.id)]
    assert attachments[0]["filename"] == "new.txt"
    assert attachments[0]["version"] == new.version
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT") or "WITH latest" in s]
    assert len(selects) == 1
    assert "WITH latest AS" in selects[0]


async def test_notification_feed_uses_upsert_without_for_update_and_replay_keeps_seq(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    seed = await _seed_run(tenant, fake_resolve, snapshot=False)
    factory = get_session_factory()
    key = run_terminal_key(seed.run_id)
    async with factory() as session:
        run = await session.get(RunRecord, seed.run_id)
        with _capture_sql() as statements:
            first = await write_run_notification(
                session, run=run, kind=KIND_RUN_COMPLETED, delivery_key=key
            )
            await session.commit()
    assert first is not None and first.created is True and first.seq == 1
    feed_statements = [s for s in statements if "channel_notification_feed" in s]
    assert len(feed_statements) == 1
    assert "FOR UPDATE" not in feed_statements[0]
    assert not any("FOR UPDATE" in s and "channel_notification" in s for s in statements)

    async with factory() as session:
        run = await session.get(RunRecord, seed.run_id)
        with _capture_sql() as replay_statements:
            replay = await write_run_notification(
                session, run=run, kind=KIND_RUN_COMPLETED, delivery_key=key
            )
            await session.commit()
    assert replay is not None and replay.created is False and replay.seq == first.seq
    assert not [s for s in replay_statements if "channel_notification_feed" in s]
    async with factory() as session:
        feed = await session.scalar(
            select(ChannelNotificationFeed).where(
                ChannelNotificationFeed.tenant_id == tenant.tenant_id,
                ChannelNotificationFeed.user_id == seed.user_id,
            )
        )
        assert feed is not None and feed.last_seq == 1
        count = await session.scalar(
            select(sa.func.count())
            .select_from(ChannelNotification)
            .where(ChannelNotification.tenant_id == tenant.tenant_id)
        )
        assert int(count or 0) == 1


async def test_enqueue_completed_merges_count_scope_resume_and_reads_needed_columns(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    now = datetime.now(UTC)
    factory = get_session_factory()
    async with factory() as session, session.begin():
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=1,
        )
        session.add(conversation)
        await session.flush()
        snapshot = build_snapshot(
            tenant_id=tenant.tenant_id,
            resolved=fake_resolve.response,
            execution=ExecutionDefaults(
                memory_policy=MemoryPolicySettings(consolidation_enabled=True)
            ),
        )
        session.add(snapshot)
        await session.flush()
        session.add(
            MemoryScope(
                tenant_id=tenant.tenant_id,
                user_id=tenant.platform_user_id,
                revision=7,
            )
        )
        session.add(
            CanonicalEvent(
                tenant_id=tenant.tenant_id,
                conversation_id=conversation.id,
                run_id=None,
                seq=1,
                event_type="USER_MESSAGE",
                payload_json={"text": "remember this"},
            )
        )
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=RunStatus.COMPLETED,
            input_text="done",
            trace_id=uuid.uuid4().hex,
            start_time=now,
            snapshot_id=snapshot.id,
        )
        session.add(run)
        await session.flush()
        run_id = run.id

    async with factory() as session:
        with _capture_sql() as statements:
            async with session.begin():
                run = await session.get(RunRecord, run_id)
                added = await enqueue_completed(session, run, through_seq=1)
    assert added is True
    merged = [s for s in statements if "runtime.memory_scope" in s]
    assert len(merged) == 1
    assert "USER_MESSAGE" in merged[0] and "MEMORY_RESUME_OPTIONS" in merged[0]
    assert "jsonb_build_object" in merged[0]
    canonical_statements = [s for s in statements if "runtime.canonical_event" in s]
    assert len(canonical_statements) == 1
    assert "SELECT *" not in canonical_statements[0]
    async with factory() as session:
        job = await session.scalar(
            select(MemoryConsolidationJob).where(MemoryConsolidationJob.run_id == run_id)
        )
        assert job is not None and job.enqueued_scope_revision == 7
        assert job.resume_ref_json is None
