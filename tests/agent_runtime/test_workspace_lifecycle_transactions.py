"""TASK-013: Workspace acquire+quota and finish(usage+release) short transactions (real PG)."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from muad_agent_core.sandbox import (
    WorkspaceDeleting,
    WorkspaceLeaseRecord,
    WorkspaceQuotaExceeded,
    WorkspaceQuotaPolicy,
    WorkspaceUnavailable,
    WorkspaceUsage,
)
from muad_agent_core.sandbox.workspace import WorkspaceLayout, WorkspaceStore
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.workspace import Workspace, WorkspaceLease
from muad_agent_runtime.infrastructure.workspace_store import SqlWorkspaceMetadataStore
from muad_agent_worker.infrastructure.workspace_store import WorkerWorkspaceMetadataStore

from agent_runtime.test_capacity_webchat_clock_lease import _wait_for_lock_waiter
from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration


def _layout(root: Path, *, quota_bytes: int = 1024 * 1024) -> WorkspaceLayout:
    return WorkspaceLayout(
        root=root,
        quota_bytes=quota_bytes,
        user_quota_bytes=quota_bytes,
        file_limit=100,
        data_ttl_seconds=3600,
    )


StoreType = type[SqlWorkspaceMetadataStore] | type[WorkerWorkspaceMetadataStore]
both = pytest.mark.parametrize("adapter", [SqlWorkspaceMetadataStore, WorkerWorkspaceMetadataStore])


def _store(
    tmp_path: Path, *, quota_bytes: int = 1024 * 1024, adapter: StoreType = SqlWorkspaceMetadataStore,
):
    factory = get_session_factory()
    calls = {"sessions": 0}

    def provider():
        calls["sessions"] += 1
        return factory

    layout = _layout(tmp_path / "workspaces", quota_bytes=quota_bytes)
    metadata = adapter(provider)
    store = WorkspaceStore(
        layout=layout,
        metadata=metadata,
        sandbox_mount=None,
        quota=WorkspaceQuotaPolicy.from_layout(layout),
    )
    return store, metadata, factory, calls


def _ids() -> tuple[str, str, str]:
    return f"ws-{uuid.uuid4().hex}", str(uuid.uuid4()), str(uuid.uuid4())


async def _workspace(factory, tenant: str, workspace_id: uuid.UUID) -> Workspace:
    async with factory() as session:
        row = await session.get(Workspace, workspace_id)
        assert row is not None
        return row


async def _lease(factory, lease_id: uuid.UUID) -> WorkspaceLease:
    async with factory() as session:
        row = await session.get(WorkspaceLease, lease_id)
        assert row is not None
        return row


@both
async def test_acquire_quota_and_finish_usage_release_are_single_short_transactions(
    tmp_path: Path, adapter: StoreType,
) -> None:
    store, metadata, factory, calls = _store(tmp_path, adapter=adapter)
    tenant, user, agent = _ids()
    lease = await store.acquire(
        tenant_id=tenant,
        user_id=user,
        agent_id=agent,
        execution_id="exec-1",
        lease_sec=60.0,
    )
    assert calls["sessions"] == 1
    assert lease.quota_warning is None
    workspace = await _workspace(factory, tenant, lease.record.workspace_id)
    before_finish = workspace.update_time

    await store.finish(lease)
    assert calls["sessions"] == 2
    assert (await _lease(factory, lease.record.id)).is_deleted is True
    workspace = await _workspace(factory, tenant, lease.record.workspace_id)
    assert workspace.update_time == before_finish, "usage unchanged must not UPDATE workspace"

    lease2 = await store.acquire(
        tenant_id=tenant,
        user_id=user,
        agent_id=agent,
        execution_id="exec-2",
        lease_sec=60.0,
    )
    assert calls["sessions"] == 3
    (lease2.workspace_dir / "data" / "file.txt").write_text("abc", encoding="utf-8")
    usage = await store.finish(lease2)
    assert calls["sessions"] == 4
    assert usage is not None and usage.size_bytes == 3 and usage.file_count == 1
    workspace = await _workspace(factory, tenant, lease2.record.workspace_id)
    assert workspace.size_bytes == 3 and workspace.file_count == 1
    assert (await _lease(factory, lease2.record.id)).is_deleted is True


@both
async def test_renewal_returns_persisted_lease(tmp_path: Path, adapter: StoreType) -> None:
    store, metadata, factory, _ = _store(tmp_path, quota_bytes=10, adapter=adapter)
    tenant, user, agent = _ids()
    with capture_sql(get_engine()) as statements:
        first, _ = await metadata.acquire_with_quota(
            tenant_id=tenant, user_id=user, agent_id=agent, execution_id="renew",
            run_id="initial", task_id="", lease_sec=30, quota=None, quota_exempt=False,
        )
    assert len(statements) == 2
    usage = WorkspaceUsage(size_bytes=8, file_count=2)
    async with factory.begin() as session:
        for owner, uid, deleted in (
            (tenant + "-peer", uuid.UUID(user), False),
            (tenant, uuid.uuid4(), False),
            (tenant, uuid.UUID(user), True),
        ):
            session.add(Workspace(
                tenant_id=owner, user_id=uid, agent_id=uuid.uuid4(), is_deleted=deleted,
                size_bytes=100, file_count=100,
            ))
        await session.execute(sa.update(Workspace).where(Workspace.id == first.workspace_id)
                              .values(size_bytes=usage.size_bytes, file_count=usage.file_count))
    with capture_sql(get_engine()) as statements:
        renewed = await store.acquire(
            tenant_id=tenant, user_id=user, agent_id=agent, execution_id="renew",
            run_id="next", task_id="task", lease_sec=90,
        )
    assert len(statements) == 3
    assert renewed.quota_warning is not None
    assert renewed.quota_warning.workspace == renewed.quota_warning.user == usage
    assert renewed.record.id == first.id
    lease = await _lease(factory, first.id)
    assert (lease.run_id, lease.task_id) == ("next", "task")
    assert renewed.record.lease_until == lease.lease_until > first.lease_until
    assert renewed.record.lease_version == lease.update_time > first.lease_version
    assert renewed.record.workspace_version > first.workspace_version
    assert await metadata.finish_lease(first, WorkspaceUsage(1, 1), allow_rescan=True) is None
    await metadata.release(first)
    assert not (await _lease(factory, first.id)).is_deleted
    assert (await _workspace(factory, tenant, first.workspace_id)).size_bytes == 8
    await store.release(renewed)


@both
async def test_quota_rejection_rolls_back_lease_upsert(tmp_path: Path, adapter: StoreType) -> None:
    store, metadata, factory, calls = _store(tmp_path, quota_bytes=10, adapter=adapter)
    tenant, user, agent = _ids()
    lease = await store.acquire(
        tenant_id=tenant,
        user_id=user,
        agent_id=agent,
        execution_id="exec-1",
        lease_sec=60.0,
    )
    (lease.data_dir / "large").write_bytes(bytes(20))
    assert await store.finish(lease) == WorkspaceUsage(20, 1)
    calls["sessions"] = 0
    with pytest.raises(WorkspaceQuotaExceeded):
        await store.acquire(
            tenant_id=tenant,
            user_id=user,
            agent_id=agent,
            execution_id="exec-rejected",
            lease_sec=60.0,
        )
    assert calls["sessions"] == 1
    async with factory() as session:
        row = await session.scalar(
            sa.select(WorkspaceLease).where(
                WorkspaceLease.workspace_id == lease.record.workspace_id,
                WorkspaceLease.execution_id == "exec-rejected",
            )
        )
        assert row is None, "quota rejection must roll back the lease upsert in the same transaction"


async def test_filesystem_prepare_failure_releases_lease(tmp_path: Path) -> None:
    store, metadata, factory, calls = _store(tmp_path)
    tenant, user, agent = _ids()

    def broken_prepare(_root: Path) -> None:
        raise OSError("disk full")

    with pytest.raises(WorkspaceUnavailable):
        await store.acquire(
            tenant_id=tenant,
            user_id=user,
            agent_id=agent,
            execution_id="exec-fail",
            lease_sec=60.0,
            prepare=broken_prepare,
        )
    assert calls["sessions"] == 2
    async with factory() as session:
        rows = list(
            await session.scalars(
                sa.select(WorkspaceLease).where(WorkspaceLease.execution_id == "exec-fail")
            )
        )
    assert rows and all(row.is_deleted for row in rows)


@both
async def test_invalid_lease_cannot_release_or_write(tmp_path: Path, adapter: StoreType) -> None:
    store, metadata, factory, _ = _store(tmp_path, adapter=adapter)
    tenant, user, agent = _ids()
    lease = await store.acquire(tenant_id=tenant, user_id=user, agent_id=agent, execution_id="stale")
    record = lease.record
    for forged in (
        replace(record, execution_id="other"),
        replace(record, workspace_id=uuid.uuid4()),
        replace(record, lease_version=record.lease_version + timedelta(microseconds=1)),
    ):
        assert await metadata.finish_lease(forged, WorkspaceUsage(7, 1), allow_rescan=True) is None
        await metadata.release(forged)
    async with factory.begin() as session:
        await session.execute(sa.update(WorkspaceLease).where(WorkspaceLease.id == record.id)
                              .values(lease_until=sa.func.now() - timedelta(seconds=1)))
    (lease.data_dir / "late").write_bytes(bytes(2))
    assert await store.finish(lease) is None
    await store.release(lease)
    assert not (await _lease(factory, record.id)).is_deleted
    assert (await _workspace(factory, tenant, record.workspace_id)).size_bytes == 0


@both
async def test_scan_version_survives_reverse_equal_finish(tmp_path: Path, adapter: StoreType) -> None:
    store, metadata, factory, _ = _store(tmp_path, adapter=adapter)
    tenant, user, agent = _ids()
    ids = dict(tenant_id=tenant, user_id=user, agent_id=agent)
    a = await store.acquire(**ids, execution_id="a")
    b = await store.acquire(**ids, execution_id="b")
    wrong = WorkspaceUsage(42, 1)
    rescan = await metadata.finish_lease(a.record, wrong, allow_rescan=True)
    assert isinstance(rescan, WorkspaceLeaseRecord)
    assert rescan.workspace_version > b.record.workspace_version
    assert rescan.lease_version == a.record.lease_version
    assert await store.finish(b) == WorkspaceUsage(0, 0)
    assert await metadata.finish_lease(rescan, wrong, allow_rescan=False) is None
    current = await _workspace(factory, tenant, a.record.workspace_id)
    assert (current.size_bytes, current.file_count) == (0, 0)
    for record in (a.record, b.record):
        assert (await _lease(factory, record.id)).is_deleted


@both
async def test_rescan_only_once_and_never_after_renewal(tmp_path: Path, adapter: StoreType) -> None:
    store, metadata, factory, _ = _store(tmp_path, adapter=adapter)
    tenant, user, agent = _ids()
    ids = dict(tenant_id=tenant, user_id=user, agent_id=agent)
    a = await store.acquire(**ids, execution_id="a")
    b = await store.acquire(**ids, execution_id="b")
    (a.data_dir / "new").write_bytes(bytes(3))
    assert await store.finish(a) == WorkspaceUsage(3, 1)
    retry = await metadata.finish_lease(b.record, WorkspaceUsage(0, 0), allow_rescan=True)
    assert isinstance(retry, WorkspaceLeaseRecord)
    renewed = await store.acquire(**ids, execution_id="b")
    assert await metadata.finish_lease(retry, WorkspaceUsage(0, 0), allow_rescan=False) is None
    assert not (await _lease(factory, renewed.record.id)).is_deleted
    assert (await _workspace(factory, tenant, renewed.record.workspace_id)).size_bytes == 3
    await store.release(renewed)


@both
async def test_failed_usage_write_rolls_back_release(tmp_path: Path, adapter: StoreType) -> None:
    store, metadata, factory, _ = _store(tmp_path, adapter=adapter)
    tenant, user, agent = _ids()
    lease = await store.acquire(tenant_id=tenant, user_id=user, agent_id=agent, execution_id="rollback")
    with pytest.raises(sa.exc.DBAPIError):
        await metadata.finish_lease(lease.record, WorkspaceUsage(2**64, 1), allow_rescan=True)
    assert not (await _lease(factory, lease.record.id)).is_deleted
    assert (await _workspace(factory, tenant, lease.record.workspace_id)).size_bytes == 0
    await store.release(lease)


@both
@pytest.mark.parametrize("deleting", [False, True])
async def test_acquire_waits_for_first_writer_then_uses_locked_state(
    tmp_path: Path, adapter: StoreType, deleting: bool,
) -> None:
    store, _, factory, _ = _store(tmp_path, adapter=adapter)
    tenant, user, agent = _ids()
    duration = 0.2
    async with factory.begin() as holder:
        row = Workspace(tenant_id=tenant, user_id=uuid.UUID(user), agent_id=uuid.UUID(agent))
        holder.add(row)
        await holder.flush()
        workspace_id = row.id
        holder_pid = await holder.scalar(sa.select(sa.func.pg_backend_pid()))
        attempt = asyncio.create_task(store.acquire(
            tenant_id=tenant, user_id=user, agent_id=agent, execution_id="wait", lease_sec=duration,
        ))
        await _wait_for_lock_waiter(get_engine(), holder_pid=holder_pid)
        if deleting:
            row.state = "DELETING"
        await holder.execute(sa.select(sa.func.pg_sleep(duration + 0.05)))
        released_after = await holder.scalar(sa.select(sa.func.clock_timestamp()))
    if deleting:
        with pytest.raises(WorkspaceDeleting, match="DELETING"):
            await asyncio.wait_for(attempt, 3)
        async with factory() as session:
            leases = sa.select(WorkspaceLease.id).where(WorkspaceLease.workspace_id == workspace_id)
            assert await session.scalar(leases) is None
        return
    lease = await asyncio.wait_for(attempt, 3)
    assert lease.record.workspace_id == workspace_id
    assert lease.record.lease_until >= released_after + timedelta(seconds=duration)
    await store.release(lease)


@both
async def test_failed_renewal_keeps_old_lease_and_exemption_skips_only_sum(
    tmp_path: Path, adapter: StoreType,
) -> None:
    store, _, factory, _ = _store(tmp_path, quota_bytes=10, adapter=adapter)
    tenant, user, agent = _ids()
    ids = dict(tenant_id=tenant, user_id=user, agent_id=agent, execution_id="shared")
    old = (await store.acquire(**ids, task_id="initial")).record
    async with factory.begin() as session:
        await session.execute(sa.update(Workspace).where(Workspace.id == old.workspace_id)
                              .values(size_bytes=20))
    with pytest.raises(WorkspaceQuotaExceeded):
        await store.acquire(**ids, task_id="refused")
    persisted = await _lease(factory, old.id)
    assert (persisted.task_id, persisted.update_time) == ("initial", old.lease_version)
    assert (await _workspace(factory, tenant, old.workspace_id)).update_time == old.workspace_version
    with capture_sql(get_engine()) as statements:
        exempt = await store.acquire(**ids, quota_exempt=True)
    assert len(statements) == 2 and exempt.record.id == old.id
    (exempt.data_dir / "kept").write_bytes(b"ok")
    assert await store.finish(exempt) == WorkspaceUsage(2, 1)
