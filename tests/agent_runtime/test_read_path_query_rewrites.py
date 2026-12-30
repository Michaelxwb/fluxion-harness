"""TASK-017: read-path query rewrites, index plans and narrow column projections."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.async_tools import continuation_service
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.channel_conversations import (
    ConversationScope,
    conversation_recency_key,
    resolve_source_conversation,
)
from muad_agent_runtime.application.channel_retention import (
    RetentionPolicy,
    cleanup_notifications,
)
from muad_agent_runtime.application.context_builder import DbBackedContextBuilder
from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint
from muad_agent_runtime.application.memory_queries import MemoryQueries, MemoryReadScope
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.run_service import RunService, build_snapshot
from muad_agent_runtime.application.webchat_history import HistoryScope, WebchatHistoryService
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.async_tools import RunContinuation
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    ChannelNotification,
    ChannelNotificationFeed,
    Conversation,
    RunRecord,
)
from muad_agent_runtime.infrastructure.runtime_snapshot_store import RuntimeSnapshotStore
from muad_contracts import ResolvedAgent, ResolveDefinitionResponse, ResolvedModel
from muad_contracts.platform_settings import NullPlatformSettingsClient
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection, ExecutionContext

from agent_runtime.conftest import FakeResolveClient, TenantContext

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


def _compiled(statement: sa.Select[Any] | sa.ClauseElement) -> str:
    return str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


async def _explain(statement: sa.Select[Any] | sa.ClauseElement) -> str:
    sql = _compiled(statement)
    async with get_engine().connect() as connection:
        await connection.execute(sa.text("SET enable_seqscan = off"))
        try:
            plan = await connection.scalar(sa.text("EXPLAIN (FORMAT JSON) " + sql))
        finally:
            await connection.execute(sa.text("SET enable_seqscan = on"))
    return json.dumps(plan)


async def _seed_conversation(
    tenant: TenantContext,
    *,
    entry_id: uuid.UUID,
    create_time: datetime | None = None,
    user_id: uuid.UUID | None = None,
) -> Conversation:
    async with get_session_factory()() as session:
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=user_id or tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=entry_id,
        )
        if create_time is not None:
            conversation.create_time = create_time
        session.add(conversation)
        await session.commit()
        return conversation


async def _seed_run(
    tenant: TenantContext, conversation_id: uuid.UUID, *, status: str = "WAITING_TOOL"
) -> uuid.UUID:
    async with get_session_factory()() as session:
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=status,
            input_text="read path",
            trace_id=uuid.uuid4().hex,
            deadline_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        session.add(run)
        await session.commit()
        return run.id


async def test_source_event_lookup_can_use_tenant_source_index(tenant: TenantContext) -> None:
    conversation = await _seed_conversation(tenant, entry_id=uuid.uuid4())
    queries: list[sa.ClauseElement] = []
    async with get_session_factory()() as session:
        @event.listens_for(session.sync_session, "do_orm_execute")
        def capture(state: sa.orm.ORMExecuteState) -> None:
            if state.is_select:
                queries.append(state.statement)

        await EventWriter(session).append(
            tenant_id=tenant.tenant_id, conversation_id=conversation.id, run_id=uuid.uuid4(),
            event_type="RUN_CREATED", payload={}, source_event_id=uuid.uuid4(),
        )

    lookup, = (q for q in queries if "FROM runtime.canonical_event" in _compiled(q))
    plan = await _explain(lookup)
    assert "uq_canonical_event_source" in plan, plan


async def test_claim_continuation_uses_exists_without_outerjoin_and_index(
    tenant: TenantContext,
) -> None:
    conversation = await _seed_conversation(tenant, entry_id=uuid.uuid4())
    run_id = await _seed_run(tenant, conversation.id)
    async with get_session_factory()() as session:
        resolved = ResolveDefinitionResponse(
            agent=ResolvedAgent(
                id=tenant.agent_id,
                key="read-agent",
                revision=1,
                instructions="x",
                runtime_config={},
            ),
            model=ResolvedModel(
                id=uuid.uuid4(), revision=1, model_id="m", base_url="http://127.0.0.1:9/v1"
            ),
        )
        snapshot = await RuntimeSnapshotStore(session).insert_shared(
            build_snapshot(tenant_id=tenant.tenant_id, resolved=resolved)
        )
        session.add(
            RunContinuation(
                tenant_id=tenant.tenant_id,
                run_id=run_id,
                snapshot_id=snapshot.id,
                context_upto_seq=0,
                ready=True,
                runner_state_json={},
            )
        )
        await session.commit()
    statement = (
        sa.select(RunRecord)
        .where(
            continuation_service._claimable_predicate(),
            RunRecord.cancel_requested.is_(False),
            RunRecord.is_deleted.is_(False),
            RunRecord.deadline_at.is_(None) | (RunRecord.deadline_at > sa.func.now()),
        )
        .order_by(RunRecord.update_time, RunRecord.id)
        .limit(128)
    )
    sql = _compiled(statement)
    assert "LEFT OUTER JOIN" not in sql.upper(), "claim must not outer join run_continuation"
    assert "EXISTS" in sql.upper()
    plan = await _explain(statement)
    assert (
        "ix_run_continuation_ready" in plan or "uq_run_continuation_run" in plan
    ), f"claim predicate must use continuation index: {plan}"


async def test_conversation_recency_uses_user_message_index_and_semantics(
    tenant: TenantContext,
) -> None:
    entry_id = uuid.uuid4()
    now = datetime.now(UTC)
    older_create = now - timedelta(hours=2)
    newer_create = now - timedelta(hours=1)
    first = await _seed_conversation(tenant, entry_id=entry_id, create_time=older_create)
    second = await _seed_conversation(tenant, entry_id=entry_id, create_time=newer_create)
    async with get_session_factory()() as session:
        writer = EventWriter(session)
        await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=first.id,
            run_id=uuid.uuid4(),
            event_type="USER_MESSAGE",
            payload={"text": "first"},
        )
        await session.execute(
            sa.update(CanonicalEvent)
            .where(CanonicalEvent.conversation_id == first.id)
            .values(create_time=now - timedelta(minutes=5))
        )
        # A later assistant-only event on the second conversation must not beat USER_MESSAGE recency
        # through last_message_at/update_time.
        await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=second.id,
            run_id=uuid.uuid4(),
            event_type="ASSISTANT_MESSAGE",
            payload={"text": "second"},
        )
        await session.commit()
    order = (
        sa.select(Conversation.id)
        .where(
            Conversation.tenant_id == tenant.tenant_id,
            Conversation.user_id == tenant.platform_user_id,
            Conversation.agent_id == tenant.agent_id,
            Conversation.is_deleted.is_(False),
        )
        .order_by(conversation_recency_key().desc(), Conversation.create_time.desc())
        .limit(1)
    )
    plan = await _explain(order)
    assert "ix_canonical_event_user_message_recency" in plan, plan
    async with get_session_factory()() as session:
        latest = await resolve_source_conversation(
            session,
            ConversationScope(
                tenant_id=tenant.tenant_id,
                user_id=tenant.platform_user_id,
                agent_id=tenant.agent_id,
                entry_id=entry_id,
                external_thread_id="",
            ),
            conversation_id=None,
        )
    assert latest is not None and latest.id == first.id


async def test_channel_notification_snapshot_unread_and_retention_use_partial_indexes(
    tenant: TenantContext,
) -> None:
    conversation = await _seed_conversation(tenant, entry_id=uuid.uuid4())
    run_id = await _seed_run(tenant, conversation.id, status="COMPLETED")
    old = datetime.now(UTC) - timedelta(days=40)
    async with get_session_factory()() as session:
        feed = ChannelNotificationFeed(
            tenant_id=tenant.tenant_id, user_id=tenant.platform_user_id, last_seq=2
        )
        session.add(feed)
        await session.flush()
        for seq, state, read_at in ((1, "NOT_REQUIRED", None), (2, "DELIVERED", None)):
            row = ChannelNotification(
                tenant_id=tenant.tenant_id,
                feed_id=feed.id,
                conversation_id=conversation.id,
                run_id=run_id,
                user_id=tenant.platform_user_id,
                entry_id=conversation.channel_account_id or uuid.uuid4(),
                kind="RUN_COMPLETED",
                seq=seq,
                delivery_key=f"run:{run_id}:{seq}",
                read_at=read_at,
                delivery_state=state,
            )
            row.create_time = old
            session.add(row)
        await session.commit()

    scope = HistoryScope(
        tenant_id=tenant.tenant_id,
        user_id=tenant.platform_user_id,
        agent_id=tenant.agent_id,
        entry_id=conversation.channel_account_id or uuid.uuid4(),
    )
    async with get_session_factory()() as session:
        service = WebchatHistoryService(session)
        snapshot = await service._notification_snapshot(scope, conversation.id)
        unread = await service._unread_conversation_ids(scope, [conversation.id])
    assert snapshot == (True, 2)
    assert unread == {conversation.id}

    snapshot_stmt = sa.select(
        sa.func.max(ChannelNotification.seq),
        sa.func.count().filter(ChannelNotification.read_at.is_(None)),
    ).where(
        ChannelNotification.tenant_id == scope.tenant_id,
        ChannelNotification.user_id == scope.user_id,
        ChannelNotification.conversation_id == conversation.id,
        ChannelNotification.is_deleted == sa.false(),
    )
    unread_stmt = (
        sa.select(ChannelNotification.conversation_id)
        .where(
            ChannelNotification.tenant_id == scope.tenant_id,
            ChannelNotification.user_id == scope.user_id,
            ChannelNotification.conversation_id.in_([conversation.id]),
            ChannelNotification.read_at.is_(None),
            ChannelNotification.is_deleted == sa.false(),
        )
        .distinct()
    )
    retention_stmt = (
        sa.select(ChannelNotification.id)
        .where(
            ChannelNotification.is_deleted == sa.false(),
            ChannelNotification.create_time < old,
            ChannelNotification.delivery_state.in_(("DELIVERED", "NOT_REQUIRED")),
            ChannelNotification.tenant_id == tenant.tenant_id,
        )
        .order_by(ChannelNotification.create_time, ChannelNotification.id)
        .with_for_update(skip_locked=True)
    )
    for statement in (snapshot_stmt, unread_stmt, retention_stmt):
        plan = await _explain(statement)
        assert (
            "ix_channel_notification_conversation" in plan
            or "ix_channel_notification_retention" in plan
        ), plan

    async with get_session_factory()() as session:
        async with session.begin():
            removed = await cleanup_notifications(
                session,
                policy=RetentionPolicy(
                    stream_replay_retention_hours=1,
                    history_retention_days=0,
                    notification_retention_days=30,
                    task_execution_history_days=30,
                ),
                tenant_id=tenant.tenant_id,
            )
    assert removed == 2


async def test_read_paths_project_only_needed_columns(
    tenant: TenantContext,
) -> None:
    conversation = await _seed_conversation(tenant, entry_id=uuid.uuid4())
    run_id = await _seed_run(tenant, conversation.id)
    async with get_session_factory()() as session:
        writer = EventWriter(session)
        await writer.append(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            run_id=run_id,
            event_type="USER_MESSAGE",
            payload={"text": "hello", "message_id": "m-1"},
        )
        await session.commit()

    statements, stop = _capture_sql()
    try:
        async with get_session_factory()() as session:
            await DbBackedContextBuilder(
                session_factory=get_session_factory
            ).load_history(
                tenant_id=tenant.tenant_id,
                conversation_id=conversation.id,
                user_id=tenant.platform_user_id,
                budget_tokens=1000,
                current_message_id="m-1",
            )
    finally:
        stop()
    event_selects = [
        sql
        for sql in statements
        if "FROM runtime.canonical_event" in sql and sql.lstrip().upper().startswith("SELECT")
    ]
    assert event_selects, statements
    for sql in event_selects:
        assert "canonical_event.source_event_id" not in sql
        assert "canonical_event.submission_id" not in sql
        assert "canonical_event.stream_type" not in sql

    # Memory snapshot: avoid wide TOAST fields not needed to build candidates.
    memory_statements, stop_memory = _capture_sql()
    try:
        await MemoryQueries(get_session_factory()).read_snapshot(
            MemoryReadScope(tenant_id=tenant.tenant_id, user_id=tenant.platform_user_id)
        )
    finally:
        stop_memory()
    memory_sql = next(
        sql
        for sql in memory_statements
        if "runtime.user_memory" in sql and sql.lstrip().upper().startswith("SELECT")
    )
    for forbidden in ("evidence_json", "content_text", "scope_raw", "taxonomy_version"):
        assert forbidden not in memory_sql, memory_sql


async def _seed_checkpoint(tenant: TenantContext) -> tuple[RunRecord, ResolveDefinitionResponse]:
    entry = uuid.uuid4()
    conversation = await _seed_conversation(tenant, entry_id=entry)
    run_id = await _seed_run(tenant, conversation.id, status="RUNNING")
    resolved = ResolveDefinitionResponse(
        agent=ResolvedAgent(
            id=tenant.agent_id, key="read-agent", revision=1, instructions="x", runtime_config={}
        ),
        model=ResolvedModel(
            id=uuid.uuid4(), revision=1, model_id="m", base_url="http://127.0.0.1:9/v1"
        ),
    )
    async with get_session_factory()() as session:
        snapshot = await RuntimeSnapshotStore(session).insert_shared(
            build_snapshot(tenant_id=tenant.tenant_id, resolved=resolved)
        )
        run = await session.get(RunRecord, run_id)
        assert run is not None
        run.snapshot_id = snapshot.id
        run.lease_owner = "read-owner"
        run.execution_epoch = 1
        session.add(
            RunContinuation(
                tenant_id=tenant.tenant_id,
                run_id=run_id,
                snapshot_id=snapshot.id,
                context_upto_seq=0,
                runner_state_json={"approved_command_hashes": ["reviewed"]},
            )
        )
        await session.commit()
    return run, resolved


async def test_get_run_and_checkpoint_project_narrow_columns(tenant: TenantContext) -> None:
    run, resolved = await _seed_checkpoint(tenant)
    async with get_session_factory()() as service_session:
        service = RunService(
            service_session,
            FakeResolveClient(response=resolved),
            "read-service",
            NullPlatformSettingsClient(),
            supervisor=ExecutionSupervisor(),
        )
        statements, stop = _capture_sql()
        try:
            run_row, snap, _wait = await service.get_run(run.id, tenant.tenant_id)
        finally:
            stop()
        assert run_row.id == run.id and snap is not None
        run_sqls = [sql for sql in statements if "FROM runtime.run_record" in sql]
        assert run_sqls
        for sql in run_sqls:
            assert "runtime.run_record.id" in sql
            assert "runtime.run_record.input_text" not in sql
            assert "runtime.run_record.channel_json" not in sql
        continuation_sqls = [sql for sql in statements if "runtime.run_continuation" in sql]
        assert continuation_sqls
        for sql in continuation_sqls:
            assert "runner_state_json" not in sql

    statements, stop = _capture_sql()
    try:
        checkpoint, _, _ = await execution_checkpoint(get_session_factory(), run)
    finally:
        stop()
    # 恢复会与历史边界合读，必须一次读回本租户该 Run 的审核状态。
    checkpoint_sqls = [sql for sql in statements if "runtime.run_continuation" in sql]
    assert len(checkpoint_sqls) == 1
    assert "runtime.run_continuation.run_id" in checkpoint_sqls[0]
    assert "runtime.run_continuation.tenant_id" in checkpoint_sqls[0]
    assert "runtime.run_continuation.runner_state_json" in checkpoint_sqls[0]
    assert checkpoint.approved_command_hashes == ("reviewed",)
