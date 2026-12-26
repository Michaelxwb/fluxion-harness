"""admission 读合并：conversation + active run 一次读与两次独立读语义一致。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.channel_conversations import (
    CONVERSATION_ARCHIVED,
    ConversationScope,
    create_entry_conversation,
    load_explicit_conversation_with_active_run,
    lock_conversation_scope,
    lock_pointer,
    precheck_pointer_active_run,
    register_pointer,
    resolve_pointer_conversation,
    resolve_source_conversation,
)
from muad_agent_runtime.infrastructure.models.runtime import (
    ChannelConversation,
    Conversation,
    RunRecord,
)
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import RunStatus
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.integration

INSTANCE = "merge-test"
ACTIVE = (RunStatus.CREATED, RunStatus.RUNNING, RunStatus.WAITING_INPUT, RunStatus.WAITING_TOOL)


@pytest.fixture
async def session_factory(
    async_tool_datastore: dict[str, str],
) -> AsyncIterator[async_sessionmaker[Any]]:
    engine = create_async_engine(async_tool_datastore["database_url"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _seed(
    factory: async_sessionmaker[Any],
    *,
    status: RunStatus,
    entry_id: uuid.UUID | None = None,
    conversation_entry_id: uuid.UUID | None = None,
) -> tuple[ConversationScope, uuid.UUID, uuid.UUID]:
    tenant_id = f"merge-{uuid.uuid4().hex[:8]}"
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    entry_id = entry_id or uuid.uuid4()
    async with factory() as session:
        conversation = Conversation(
            tenant_id=tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            channel_account_id=conversation_entry_id or entry_id,
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant_id,
            conversation_id=conversation.id,
            user_id=user_id,
            agent_id=agent_id,
            status=status,
            input_text="merge",
            trace_id=uuid.uuid4().hex,
            lease_owner=INSTANCE,
            execution_epoch=0,
            lease_until=datetime.now(UTC) + timedelta(seconds=300),
        )
        session.add(run)
        await session.commit()
        return (
            ConversationScope(
                tenant_id=tenant_id,
                user_id=user_id,
                agent_id=agent_id,
                entry_id=entry_id,
                external_thread_id="",
            ),
            conversation.id,
            run.id,
        )


async def test_returns_conversation_and_active_run(
    session_factory: async_sessionmaker[Any],
) -> None:
    scope, conversation_id, run_id = await _seed(session_factory, status=RunStatus.RUNNING)
    async with session_factory() as session:
        conversation, active = await load_explicit_conversation_with_active_run(
            session, scope, conversation_id, active_statuses=ACTIVE
        )
    assert conversation.id == conversation_id
    assert active is not None
    assert active.id == run_id


async def test_terminal_run_is_not_active(
    session_factory: async_sessionmaker[Any],
) -> None:
    scope, conversation_id, _ = await _seed(session_factory, status=RunStatus.COMPLETED)
    async with session_factory() as session:
        conversation, active = await load_explicit_conversation_with_active_run(
            session, scope, conversation_id, active_statuses=ACTIVE
        )
    assert conversation.id == conversation_id
    assert active is None


async def test_wrong_tenant_is_not_found(
    session_factory: async_sessionmaker[Any],
) -> None:
    scope, conversation_id, _ = await _seed(session_factory, status=RunStatus.RUNNING)
    wrong = ConversationScope(
        tenant_id=f"{scope.tenant_id}-other",
        user_id=scope.user_id,
        agent_id=scope.agent_id,
        entry_id=scope.entry_id,
        external_thread_id="",
    )
    async with session_factory() as session:
        with pytest.raises(AppError) as error:
            await load_explicit_conversation_with_active_run(
                session, wrong, conversation_id, active_statuses=ACTIVE
            )
    assert error.value.code == ErrorCode.COMMON_NOT_FOUND


async def test_entry_attribution_is_preserved(
    session_factory: async_sessionmaker[Any],
) -> None:
    scope, conversation_id, _ = await _seed(
        session_factory,
        status=RunStatus.RUNNING,
        entry_id=uuid.uuid4(),
        conversation_entry_id=uuid.uuid4(),
    )
    async with session_factory() as session:
        with pytest.raises(AppError) as error:
            await load_explicit_conversation_with_active_run(
                session, scope, conversation_id, active_statuses=ACTIVE
            )
    assert error.value.code == ErrorCode.COMMON_NOT_FOUND


async def test_pointer_precheck_is_read_only_and_locked_read_rechecks_active_run(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    scope, conversation_id, run_id = await _seed(factory, status=RunStatus.RUNNING)
    queries: list[str] = []

    @sa.event.listens_for(async_tool_database.sync_engine, "before_cursor_execute")
    def capture(_conn: object, _cursor: object, sql: str, *_: object) -> None:
        queries.append(sql)

    async with factory.begin() as session:
        other_thread = replace(scope, external_thread_id="new")
        assert await precheck_pointer_active_run(session, other_thread) is None
        active = await precheck_pointer_active_run(session, scope)
        assert active is not None and active.id == run_id
        assert all(q.startswith("SELECT") and "FOR UPDATE" not in q for q in queries)
        await register_pointer(session, scope, conversation_id)
    async with factory() as session:
        queries.clear()
        active = await precheck_pointer_active_run(session, scope)
        assert len(queries) == 1 and "FOR UPDATE" not in queries[0]
        assert active is not None and active.id == run_id
        await session.rollback()
        async with factory.begin() as other:
            await other.execute(
                sa.update(RunRecord).where(RunRecord.id == run_id).values(status=RunStatus.COMPLETED)
            )
        queries.clear()
        conversation, active = await resolve_pointer_conversation(session, scope)
        assert conversation.id == conversation_id and active is None
        assert len(queries) == 3 and "pg_advisory_xact_lock" in queries[0]
        assert "FOR UPDATE" in queries[1] and "runtime.run_record" in queries[2]


@pytest.mark.parametrize("mismatch", ["entry", "thread"])
async def test_wrong_pointer_cannot_supply_a_resume_or_stop_target(
    session_factory: async_sessionmaker[Any], mismatch: str,
) -> None:
    scope, foreign_id, _ = await _seed(
        session_factory,
        status=RunStatus.WAITING_INPUT,
        conversation_entry_id=uuid.uuid4() if mismatch == "entry" else None,
    )
    if mismatch == "thread":
        scope = replace(scope, external_thread_id="other-thread")
    async with session_factory.begin() as session:
        await register_pointer(session, scope, foreign_id)
    async with session_factory.begin() as session:
        assert await precheck_pointer_active_run(session, scope) is None
        assert await resolve_source_conversation(session, scope, conversation_id=None) is None
        pointer = await session.scalar(
            sa.select(ChannelConversation.conversation_id)
            .where(ChannelConversation.tenant_id == scope.tenant_id)
        )
        assert pointer == foreign_id
        resolved, active = await resolve_pointer_conversation(session, scope)
        assert active is None
        assert resolved.id != foreign_id and resolved.channel_account_id == scope.entry_id
        assert (resolved.external_thread_id or "") == scope.external_thread_id
        assert await resolve_source_conversation(session, scope, conversation_id=None) is resolved


async def test_message_waits_for_new_before_locking_archived_pointer(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    scope, old_id, _ = await _seed(factory, status=RunStatus.COMPLETED)
    async with factory.begin() as setup:
        await setup.execute(
            sa.update(Conversation).where(Conversation.id == old_id).values(status=CONVERSATION_ARCHIVED)
        )
        await register_pointer(setup, scope, old_id)
    waiting = asyncio.Event()

    async def receive() -> uuid.UUID:
        async with factory.begin() as session:
            conversation, active = await resolve_pointer_conversation(session, scope)
            assert active is None
            return conversation.id

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with factory.begin() as new:
            await lock_conversation_scope(new, scope)

            @sa.event.listens_for(async_tool_database.sync_engine, "before_cursor_execute")
            def signal(_conn: object, _cursor: object, sql: str, *_: object) -> None:
                if "pg_advisory_xact_lock" in sql:
                    waiting.set()

            message = tasks.create_task(receive())
            await waiting.wait()
            pointer = await lock_pointer(new, scope)
            assert pointer is not None and pointer.conversation_id == old_id
            fresh = await create_entry_conversation(new, scope, last_message_at=datetime.now(UTC))
            await register_pointer(new, scope, fresh.id)
            assert not message.done()
    assert message.result() == fresh.id


async def test_first_messages_share_the_winning_pointer(
    session_factory: async_sessionmaker[Any],
) -> None:
    scope = ConversationScope(uuid.uuid4().hex, uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), "chat")
    ready = asyncio.Barrier(2)

    async def create() -> uuid.UUID:
        async with session_factory.begin() as session:
            assert await precheck_pointer_active_run(session, scope) is None
            await ready.wait()
            conversation, active = await resolve_pointer_conversation(session, scope)
            assert active is None
            return conversation.id

    first, second = await asyncio.wait_for(asyncio.gather(create(), create()), timeout=10)
    assert first == second
    async with session_factory() as session:
        ids = await session.scalars(
            sa.select(Conversation.id).where(Conversation.tenant_id == scope.tenant_id)
        )
        targets = await session.scalars(
            sa.select(ChannelConversation.conversation_id)
            .where(ChannelConversation.tenant_id == scope.tenant_id)
        )
        assert ids.all() == targets.all() == [first]
