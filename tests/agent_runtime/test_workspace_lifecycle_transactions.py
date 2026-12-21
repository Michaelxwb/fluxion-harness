"""TASK-013: Workspace acquire+quota and finish(usage+release) short transactions (real PG)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from muad_agent_core.sandbox import (
    WorkspaceQuotaExceeded,
    WorkspaceQuotaPolicy,
    WorkspaceUnavailable,
    WorkspaceUsage,
)
from muad_agent_core.sandbox.workspace import WorkspaceLayout, WorkspaceStore
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.workspace import Workspace, WorkspaceLease
from muad_agent_runtime.infrastructure.workspace_store import SqlWorkspaceMetadataStore

pytestmark = pytest.mark.integration


def _layout(root: Path, *, quota_bytes: int = 1024 * 1024) -> WorkspaceLayout:
    return WorkspaceLayout(
        root=root,
        quota_bytes=quota_bytes,
        user_quota_bytes=quota_bytes,
        file_limit=100,
        data_ttl_seconds=3600,
    )


def _store(tmp_path: Path, *, quota_bytes: int = 1024 * 1024):
    factory = get_session_factory()
    calls = {"sessions": 0}

    def provider():
        calls["sessions"] += 1
        return factory

    layout = _layout(tmp_path / "workspaces", quota_bytes=quota_bytes)
    metadata = SqlWorkspaceMetadataStore(provider)
    store = WorkspaceStore(
        layout=layout,
        metadata=metadata,
        sandbox_mount=None,
        quota=WorkspaceQuotaPolicy.from_layout(layout),
        usage=metadata,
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


async def test_acquire_quota_and_finish_usage_release_are_single_short_transactions(
    tmp_path: Path,
) -> None:
    store, metadata, factory, calls = _store(tmp_path)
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
    workspace = await _workspace(factory, tenant, lease.workspace_id)
    before_finish = workspace.update_time

    await store.finish(lease)
    assert calls["sessions"] == 2
    assert (await _lease(factory, lease.id)).is_deleted is True
    workspace = await _workspace(factory, tenant, lease.workspace_id)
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
    workspace = await _workspace(factory, tenant, lease2.workspace_id)
    assert workspace.size_bytes == 3 and workspace.file_count == 1
    assert (await _lease(factory, lease2.id)).is_deleted is True


async def test_quota_rejection_rolls_back_lease_upsert(tmp_path: Path) -> None:
    store, metadata, factory, calls = _store(tmp_path, quota_bytes=10)
    tenant, user, agent = _ids()
    lease = await store.acquire(
        tenant_id=tenant,
        user_id=user,
        agent_id=agent,
        execution_id="exec-1",
        lease_sec=60.0,
    )
    await store.finish(lease)
    await metadata.record_usage(lease.workspace_id, WorkspaceUsage(size_bytes=20, file_count=1))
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
                WorkspaceLease.workspace_id == lease.workspace_id,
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
