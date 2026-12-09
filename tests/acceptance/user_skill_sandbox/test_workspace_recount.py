import uuid

import pytest
from muad_agent_core.sandbox.workspace import (
    WorkspaceQuotaExceeded,
    WorkspaceQuotaPolicy,
    WorkspaceStore,
    WorkspaceUnavailable,
    WorkspaceUsage,
)
from muad_agent_runtime.infrastructure.workspace_recovery import WorkspaceOwner, recount_workspace
from muad_agent_runtime.infrastructure.workspace_store import SqlWorkspaceMetadataStore

from .test_workspace_store import _cleanup, _layout

pytestmark = pytest.mark.integration


async def test_recount_repairs_admission_after_external_delete(tmp_path, session, session_factory):
    layout = _layout(tmp_path)
    owner = WorkspaceOwner(f"test-{uuid.uuid4()}", uuid.uuid4(), uuid.uuid4())
    metadata = SqlWorkspaceMetadataStore(lambda: session_factory)
    store = WorkspaceStore(layout=layout, metadata=metadata, usage=metadata,
                           quota=WorkspaceQuotaPolicy.from_layout(layout))
    key = dict(tenant_id=owner.tenant_id, user_id=str(owner.user_id), agent_id=str(owner.agent_id))
    try:
        lease = await store.acquire(**key, execution_id="first")
        old = lease.workspace_dir / "old.zip"
        old.write_bytes(b"zip")
        await metadata.record_usage(lease.workspace_id, WorkspaceUsage(layout.quota_bytes + 1, 1))
        async with session_factory() as active:
            with pytest.raises(WorkspaceUnavailable, match="in use"):
                await recount_workspace(active, owner, layout)
        await store.release(lease)
        old.unlink()
        with pytest.raises(WorkspaceQuotaExceeded):
            await store.acquire(**key, execution_id="blocked")
        async with session_factory() as active:
            report = await recount_workspace(active, owner, layout)
        assert report.before.size_bytes == layout.quota_bytes + 1
        assert report.current == report.user == WorkspaceUsage()
        assert report.reason is None
        await store.release(await store.acquire(**key, execution_id="recovered"))
    finally:
        await _cleanup(session, owner.tenant_id)


async def test_recount_preserves_other_workspace_usage_and_fails_closed(tmp_path, session, session_factory):
    layout = _layout(tmp_path)
    owner = WorkspaceOwner(f"test-{uuid.uuid4()}", uuid.uuid4(), uuid.uuid4())
    metadata = SqlWorkspaceMetadataStore(lambda: session_factory)
    store = WorkspaceStore(layout=layout, metadata=metadata)
    key = dict(tenant_id=owner.tenant_id, user_id=str(owner.user_id))
    try:
        first = await store.acquire(**key, agent_id=str(owner.agent_id), execution_id="one")
        second = await store.acquire(**key, agent_id=str(uuid.uuid4()), execution_id="two")
        await store.release(first)
        await store.release(second)
        await metadata.record_usage(second.workspace_id, WorkspaceUsage(layout.user_quota_bytes, 0))
        (first.workspace_dir / "keep").write_bytes(b"x")
        async with session_factory() as active:
            result = await recount_workspace(active, owner, layout)
        assert result.reason == "user_size"
        assert result.current == WorkspaceUsage(1, 1)
        assert result.user.size_bytes == layout.user_quota_bytes + 1
        first.workspace_dir.rename(first.workspace_dir.with_name("unmounted"))
        async with session_factory() as active:
            with pytest.raises(WorkspaceUnavailable):
                await recount_workspace(active, owner, layout)
        assert await metadata.workspace_usage(first.workspace_id) == result.current
    finally:
        await _cleanup(session, owner.tenant_id)
