"""TASK-004: shared RuntimeSnapshot write/read/locking/cleanup against real PG."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from muad_agent_runtime.application.run_service import build_snapshot
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.async_tools import RunContinuation
from muad_agent_runtime.infrastructure.models.runtime import (
    Conversation,
    MemoryConsolidationJob,
    RunRecord,
    RuntimeSnapshot,
)
from muad_agent_runtime.infrastructure.runtime_snapshot_store import (
    SNAPSHOT_CONTENT_COLUMNS,
    RuntimeSnapshotConflict,
    RuntimeSnapshotStore,
    RuntimeSnapshotUnavailable,
    cleanup_unreferenced_snapshots,
    snapshot_content_hash,
    snapshot_content_values,
)
from muad_contracts import ResolvedAgent, ResolveDefinitionResponse, ResolvedModel

pytestmark = pytest.mark.integration


def _resolved(*, instructions: str = "frozen", api_key: str = "sk-a") -> ResolveDefinitionResponse:
    return ResolveDefinitionResponse(
        agent=ResolvedAgent(
            id=uuid.uuid4(),
            key="agent",
            revision=1,
            instructions=instructions,
            runtime_config={},
        ),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-4o-mini",
            base_url="https://model.example/v1",
            api_key=api_key,
        ),
        skills=[],
    )


def _changed_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {**value, "_probe": True}
    if isinstance(value, list):
        return [*value, {"_probe": True}]
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1
    return f"{value}-changed"


def test_full_column_content_hash_covers_every_frozen_column_and_excludes_api_key() -> None:
    base = _resolved(api_key="sk-one")
    rotated = base.model_copy(
        update={"model": base.model.model_copy(update={"api_key": "sk-two"})}
    )
    first = build_snapshot(tenant_id="tenant-h", resolved=base)
    second = build_snapshot(tenant_id="tenant-h", resolved=rotated)
    values = snapshot_content_values(first)
    assert first.content_hash == snapshot_content_hash(values)
    assert first.content_hash == second.content_hash
    assert "api_key" not in first.model_json
    for column in SNAPSHOT_CONTENT_COLUMNS:
        changed = dict(values)
        changed[column] = _changed_value(values[column])
        assert snapshot_content_hash(changed) != first.content_hash, column


async def test_insert_shared_reuses_tenant_content_and_isolates_tenants(
    isolated_datastore,
) -> None:
    factory = get_session_factory()
    resolved = _resolved()
    first = build_snapshot(tenant_id="tenant-shared", resolved=resolved)
    second = build_snapshot(tenant_id="tenant-shared", resolved=resolved)
    other_tenant = build_snapshot(tenant_id="tenant-other", resolved=resolved)
    async with factory() as session, session.begin():
        stored = await RuntimeSnapshotStore(session).insert_shared(first)
    async with factory() as session, session.begin():
        reused = await RuntimeSnapshotStore(session).insert_shared(second)
    async with factory() as session, session.begin():
        isolated = await RuntimeSnapshotStore(session).insert_shared(other_tenant)
    assert reused.id == stored.id
    assert isolated.id != stored.id
    async with factory() as session:
        assert await session.scalar(
            sa.select(sa.func.count()).select_from(RuntimeSnapshot).where(
                RuntimeSnapshot.tenant_id == "tenant-shared"
            )
        ) == 1
        row = await session.get(RuntimeSnapshot, stored.id)
        assert row is not None and row.tenant_id == "tenant-shared"


@pytest.mark.parametrize("commit_first", [True, False])
async def test_concurrent_insert_shared_resolves_only_the_committed_snapshot(
    isolated_datastore: object, commit_first: bool
) -> None:
    factory = get_session_factory()
    resolved = _resolved()
    tenant_id = f"tenant-race-{uuid.uuid4().hex}"
    async with factory() as first, factory() as second, second.begin():
        original = await RuntimeSnapshotStore(first).insert_shared(
            build_snapshot(tenant_id=tenant_id, resolved=resolved)
        )
        candidate = build_snapshot(tenant_id=tenant_id, resolved=resolved)
        owner = await first.scalar(sa.select(sa.func.pg_backend_pid()))
        waiter = await second.scalar(sa.select(sa.func.pg_backend_pid()))
        async with asyncio.TaskGroup() as tasks:
            contender = tasks.create_task(RuntimeSnapshotStore(second).insert_shared(candidate))
            # 先在数据库确认唯一键争用，避免把顺序执行当作并发。
            async with asyncio.timeout(5):
                while owner not in await first.scalar(sa.select(sa.func.pg_blocking_pids(waiter))):
                    await asyncio.sleep(0.05)
            if commit_first:
                await first.commit()
            else:
                await first.rollback()
        shared_id = contender.result().id
        assert shared_id == (original.id if commit_first else candidate.id)
    async with factory() as session:
        rows = await session.scalars(
            sa.select(RuntimeSnapshot.id).where(RuntimeSnapshot.tenant_id == tenant_id)
        )
        assert rows.all() == [shared_id]


async def test_insert_shared_conflict_verifies_columns_and_stored_hash(
    isolated_datastore,
) -> None:
    factory = get_session_factory()
    resolved = _resolved()
    snapshot = build_snapshot(tenant_id="tenant-conflict", resolved=resolved)
    async with factory() as session, session.begin():
        stored = await RuntimeSnapshotStore(session).insert_shared(snapshot)
    async with factory() as session, session.begin():
        await session.execute(
            sa.update(RuntimeSnapshot)
            .where(RuntimeSnapshot.id == stored.id)
            .values(policy_json={**stored.policy_json, "corrupted": True})
        )
    with pytest.raises(RuntimeSnapshotConflict) as caught:
        async with factory() as session, session.begin():
            await RuntimeSnapshotStore(session).insert_shared(
                build_snapshot(tenant_id="tenant-conflict", resolved=resolved)
            )
    assert "policy_json" in str(caught.value)


async def test_load_columns_is_tenant_scoped_narrow_and_explicit(isolated_datastore) -> None:
    factory = get_session_factory()
    snapshot = build_snapshot(tenant_id="tenant-read", resolved=_resolved())
    async with factory() as session, session.begin():
        stored = await RuntimeSnapshotStore(session).insert_shared(snapshot)
    async with factory() as session:
        row = await RuntimeSnapshotStore(session).load_columns(
            stored.id, "tenant-read", ("id", "policy_json")
        )
        assert set(row) == {"id", "policy_json"}
        with pytest.raises(RuntimeSnapshotUnavailable):
            await RuntimeSnapshotStore(session).load_columns(
                stored.id, "tenant-foreign", ("policy_json",)
            )
    async with factory() as session, session.begin():
        await session.execute(
            sa.update(RuntimeSnapshot)
            .where(RuntimeSnapshot.id == stored.id)
            .values(is_deleted=True)
        )
    async with factory() as session:
        with pytest.raises(RuntimeSnapshotUnavailable):
            await RuntimeSnapshotStore(session).load_columns(
                stored.id, "tenant-read", ("policy_json",)
            )


async def _seed_references(
    factory, *, tenant_id: str, now: datetime
) -> tuple[uuid.UUID, uuid.UUID]:
    conversation_id, user_id, agent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    snapshots: dict[str, uuid.UUID] = {}
    async with factory() as session, session.begin():
        for name in ("run_soft_deleted", "continuation", "memory_job", "unreferenced"):
            snap = build_snapshot(
                tenant_id=tenant_id,
                resolved=_resolved(instructions=name),
            )
            stored = await RuntimeSnapshotStore(session).insert_shared(snap)
            snapshots[name] = stored.id
        await session.execute(
            sa.update(RuntimeSnapshot)
            .where(RuntimeSnapshot.tenant_id == tenant_id)
            .values(create_time=now - timedelta(days=2))
        )
        session.add(
            Conversation(id=conversation_id, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
        )
        await session.flush()
        run_soft = RunRecord(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            user_id=user_id,
            agent_id=agent_id,
            snapshot_id=snapshots["run_soft_deleted"],
            status="COMPLETED",
            input_text="soft",
            trace_id=uuid.uuid4().hex,
            is_deleted=True,
        )
        run_continuation = RunRecord(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            user_id=user_id,
            agent_id=agent_id,
            snapshot_id=snapshots["continuation"],
            status="COMPLETED",
            input_text="continuation",
            trace_id=uuid.uuid4().hex,
        )
        run_job = RunRecord(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            user_id=user_id,
            agent_id=agent_id,
            snapshot_id=snapshots["memory_job"],
            status="COMPLETED",
            input_text="job",
            trace_id=uuid.uuid4().hex,
        )
        session.add_all([run_soft, run_continuation, run_job])
        await session.flush()
        session.add(
            RunContinuation(
                tenant_id=tenant_id,
                run_id=run_continuation.id,
                snapshot_id=snapshots["continuation"],
                context_upto_seq=0,
                runner_state_json={},
            )
        )
        session.add(
            MemoryConsolidationJob(
                tenant_id=tenant_id,
                run_id=run_job.id,
                snapshot_id=snapshots["memory_job"],
                conversation_id=conversation_id,
                user_id=user_id,
                through_seq=0,
                enqueued_scope_revision=0,
            )
        )
    return snapshots["unreferenced"], snapshots["run_soft_deleted"]


async def test_cleanup_protects_all_reference_types_including_soft_deleted(
    isolated_datastore,
) -> None:
    factory = get_session_factory()
    now = datetime.now(UTC)
    tenant_id = f"tenant-clean-{uuid.uuid4().hex}"
    unreferenced, soft_deleted_ref = await _seed_references(factory, tenant_id=tenant_id, now=now)
    async with factory() as session, session.begin():
        removed = await cleanup_unreferenced_snapshots(
            session, tenant_id=tenant_id, older_than=now - timedelta(days=1)
        )
    assert removed == 1
    async with factory() as session:
        remaining = set(
            await session.scalars(
                sa.select(RuntimeSnapshot.id).where(RuntimeSnapshot.tenant_id == tenant_id)
            )
        )
    assert unreferenced not in remaining
    assert soft_deleted_ref in remaining
    assert len(remaining) == 3


async def test_reference_key_share_lock_blocks_cleanup_until_commit(
    isolated_datastore,
) -> None:
    factory = get_session_factory()
    now = datetime.now(UTC)
    tenant_id = f"tenant-lock-{uuid.uuid4().hex}"
    snapshot = build_snapshot(tenant_id=tenant_id, resolved=_resolved())
    async with factory() as session, session.begin():
        stored = await RuntimeSnapshotStore(session).insert_shared(snapshot)
        await session.execute(
            sa.update(RuntimeSnapshot)
            .where(RuntimeSnapshot.id == stored.id)
            .values(create_time=now - timedelta(days=2))
        )
    async with factory() as holder:
        async with holder.begin():
            await RuntimeSnapshotStore(holder).lock_reference(stored.id, tenant_id)
            async with factory() as cleaner:
                async with cleaner.begin():
                    removed = await cleanup_unreferenced_snapshots(
                        cleaner, tenant_id=tenant_id, older_than=now - timedelta(days=1)
                    )
            assert removed == 0
    async with factory() as cleaner:
        async with cleaner.begin():
            removed = await cleanup_unreferenced_snapshots(
                cleaner, tenant_id=tenant_id, older_than=now - timedelta(days=1)
            )
    assert removed == 1


async def test_cleanup_uses_skip_locked_without_waiting_for_inflight_reference(
    isolated_datastore,
) -> None:
    factory = get_session_factory()
    now = datetime.now(UTC)
    tenant_id = f"tenant-skip-{uuid.uuid4().hex}"
    snapshot = build_snapshot(tenant_id=tenant_id, resolved=_resolved())
    async with factory() as session, session.begin():
        stored = await RuntimeSnapshotStore(session).insert_shared(snapshot)
        await session.execute(
            sa.update(RuntimeSnapshot)
            .where(RuntimeSnapshot.id == stored.id)
            .values(create_time=now - timedelta(days=2))
        )

    async def cleanup_task() -> int:
        async with factory() as cleaner:
            async with cleaner.begin():
                return await RuntimeSnapshotStore(cleaner).cleanup_unreferenced(
                    tenant_id=tenant_id,
                    older_than=now - timedelta(days=1),
                )

    async with factory() as holder:
        async with holder.begin():
            await RuntimeSnapshotStore(holder).lock_reference(stored.id, tenant_id)
            result = await asyncio.wait_for(cleanup_task(), timeout=5)
            assert result == 0


class _DelayedCleanupSession:
    """Widen the READ COMMITTED window after the candidate SELECT establishes its snapshot."""

    def __init__(self, session: Any) -> None:
        self._session = session

    async def scalars(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        text = str(statement)
        if "runtime_snapshot" in text and "FOR UPDATE" in text:
            statement = statement.where(
                sa.text("(SELECT 1 FROM pg_sleep(0.8)) IS NOT NULL")
            )
        return await self._session.scalars(statement, *args, **kwargs)

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        return await self._session.execute(statement, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


async def test_cleanup_delete_rechecks_references_committed_after_select_snapshot(
    isolated_datastore,
) -> None:
    factory = get_session_factory()
    now = datetime.now(UTC)
    tenant_id = f"tenant-race-{uuid.uuid4().hex}"
    conversation_id, user_id, agent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with factory() as session, session.begin():
        stored = await RuntimeSnapshotStore(session).insert_shared(
            build_snapshot(tenant_id=tenant_id, resolved=_resolved(instructions="race"))
        )
        await session.execute(
            sa.update(RuntimeSnapshot)
            .where(RuntimeSnapshot.id == stored.id)
            .values(create_time=now - timedelta(days=2))
        )
        session.add(
            Conversation(
                id=conversation_id,
                tenant_id=tenant_id,
                user_id=user_id,
                agent_id=agent_id,
            )
        )

    async def run_cleanup() -> int:
        async with factory() as cleaner:
            async with cleaner.begin():
                return await cleanup_unreferenced_snapshots(
                    _DelayedCleanupSession(cleaner),
                    tenant_id=tenant_id,
                    older_than=now - timedelta(days=1),
                )

    cleanup_task = asyncio.create_task(run_cleanup())
    deadline = asyncio.get_running_loop().time() + 5.0
    while True:
        async with factory() as probe:
            active = await probe.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE state = 'active' AND query LIKE '%pg_sleep(0.8)%'"
                )
            )
        if int(active or 0) > 0:
            break
        assert asyncio.get_running_loop().time() < deadline, "cleanup SELECT did not enter delay"
        await asyncio.sleep(0.01)

    async with factory() as creator, creator.begin():
        await creator.execute(sa.text("SET LOCAL lock_timeout = '1500ms'"))
        await RuntimeSnapshotStore(creator).lock_reference(stored.id, tenant_id)
        creator.add(
            RunRecord(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                user_id=user_id,
                agent_id=agent_id,
                snapshot_id=stored.id,
                status="COMPLETED",
                input_text="race reference",
                trace_id=uuid.uuid4().hex,
            )
        )

    removed = await asyncio.wait_for(cleanup_task, timeout=5)
    assert removed == 0
    async with factory() as session:
        assert await session.get(RuntimeSnapshot, stored.id) is not None
        references = await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunRecord)
            .where(RunRecord.snapshot_id == stored.id)
        )
    assert references == 1


async def test_two_runs_with_identical_content_share_one_snapshot_row(
    client: AsyncClient,
    tenant,
    resolved: ResolveDefinitionResponse,
) -> None:
    from agent_runtime.conftest import parse_sse

    payload = {
        "agent_id": str(tenant.agent_id),
        "platform_user_id": str(tenant.platform_user_id),
        "channel": {
            "type": "WECOM",
            "entry_id": str(uuid.uuid4()),
            "bot_id": "bot-1",
            "external_conversation_id": "ext-shared",
        },
        "message": {"id": f"msg-{uuid.uuid4()}", "type": "text", "text": "shared snapshot"},
    }
    headers = {"X-Tenant-Id": tenant.tenant_id}
    first = await client.post("/v1/runs", json=payload, headers=headers)
    assert first.status_code == 200, first.text
    second = await client.post(
        "/v1/runs",
        json={**payload, "message": {**payload["message"], "id": f"msg-{uuid.uuid4()}"}},
        headers=headers,
    )
    assert second.status_code == 200, second.text
    run_ids = [uuid.UUID(str(parse_sse(resp.text)[0]["run_id"])) for resp in (first, second)]
    async with get_session_factory()() as session:
        snapshots = [
            (await session.get(RunRecord, run_id)).snapshot_id for run_id in run_ids
        ]
    assert snapshots[0] is not None and snapshots[0] == snapshots[1]
    async with get_session_factory()() as session:
        count = await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunRecord)
            .where(
                RunRecord.id.in_(run_ids),
                RunRecord.snapshot_id == snapshots[0],
            )
        )
        rows = await session.scalar(
            sa.select(sa.func.count())
            .select_from(RuntimeSnapshot)
            .where(RuntimeSnapshot.tenant_id == tenant.tenant_id)
        )
    assert count == 2 and rows == 1

async def test_cleanup_filters_references_before_limit_no_starvation(
    isolated_datastore,
) -> None:
    factory = get_session_factory()
    now = datetime.now(UTC)
    tenant_id = f"tenant-starve-{uuid.uuid4().hex}"
    conversation_id, user_id, agent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with factory() as session, session.begin():
        referenced = await RuntimeSnapshotStore(session).insert_shared(
            build_snapshot(tenant_id=tenant_id, resolved=_resolved(instructions="ref"))
        )
        unreferenced = await RuntimeSnapshotStore(session).insert_shared(
            build_snapshot(tenant_id=tenant_id, resolved=_resolved(instructions="free"))
        )
        await session.execute(
            sa.update(RuntimeSnapshot)
            .where(RuntimeSnapshot.id == referenced.id)
            .values(create_time=now - timedelta(days=3))
        )
        await session.execute(
            sa.update(RuntimeSnapshot)
            .where(RuntimeSnapshot.id == unreferenced.id)
            .values(create_time=now - timedelta(days=2))
        )
        session.add(
            Conversation(
                id=conversation_id,
                tenant_id=tenant_id,
                user_id=user_id,
                agent_id=agent_id,
            )
        )
        await session.flush()
        session.add(
            RunRecord(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                user_id=user_id,
                agent_id=agent_id,
                snapshot_id=referenced.id,
                status="COMPLETED",
                input_text="ref",
                trace_id=uuid.uuid4().hex,
            )
        )
    async with factory() as session, session.begin():
        removed = await cleanup_unreferenced_snapshots(
            session,
            tenant_id=tenant_id,
            older_than=now - timedelta(days=1),
            limit=1,
        )
    assert removed == 1
    async with factory() as session:
        assert await session.get(RuntimeSnapshot, unreferenced.id) is None
        assert await session.get(RuntimeSnapshot, referenced.id) is not None
