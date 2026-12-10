"""Workspace quota warning, maintenance exemption, and dialogue-only trigger."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from muad_agent_core.sandbox import (
    WorkspaceLayout,
    WorkspaceLeaseRecord,
    WorkspaceQuotaExceeded,
    WorkspaceQuotaPolicy,
    WorkspaceStore,
    WorkspaceUsage,
)
from muad_agent_runtime.application.executor import is_workspace_cleanup_trigger

pytestmark = pytest.mark.unit


class _Metadata:
    def __init__(self) -> None:
        self.released: list[uuid.UUID] = []

    async def acquire(self, **kwargs: str) -> WorkspaceLeaseRecord:
        return WorkspaceLeaseRecord(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            execution_id=str(kwargs["execution_id"]),
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
        )

    async def release(self, lease_id: uuid.UUID) -> None:
        self.released.append(lease_id)


class _Usage:
    def __init__(self, workspace: WorkspaceUsage, user: WorkspaceUsage) -> None:
        self._workspace = workspace
        self._user = user

    async def workspace_usage(self, workspace_id: uuid.UUID) -> WorkspaceUsage:
        return self._workspace

    async def user_usage(self, tenant_id: str, user_id: str) -> WorkspaceUsage:
        return self._user


def _store(tmp_path, usage: WorkspaceUsage) -> tuple[WorkspaceStore, _Metadata]:
    metadata = _Metadata()
    layout = WorkspaceLayout(
        root=tmp_path / "workspaces",
        quota_bytes=100,
        user_quota_bytes=200,
        file_limit=10,
        data_ttl_seconds=60,
    )
    store = WorkspaceStore(
        layout=layout,
        metadata=metadata,  # type: ignore[arg-type]
        sandbox_mount=None,
        quota=WorkspaceQuotaPolicy.from_layout(layout),
        usage=_Usage(usage, usage),  # type: ignore[arg-type]
    )
    return store, metadata


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("清理", True),
        ("清理工作区", True),
        ("请清理工作区", False),
        ("clean", True),
        ("clean up workspace", True),
        ("CLEAN UP WORKSPACE。", True),
        ("清一下", False),
        ("说明中提到清理工作区", False),
    ],
)
def test_only_explicit_dialogue_trigger_is_accepted(text: str, expected: bool) -> None:
    assert is_workspace_cleanup_trigger(text) is expected


async def test_warning_is_attached_to_normal_lease(tmp_path) -> None:
    store, _ = _store(tmp_path, WorkspaceUsage(80, 1))

    lease = await store.acquire(
        tenant_id="tenant", user_id=str(uuid.uuid4()), agent_id=str(uuid.uuid4()),
        execution_id="warned",
    )

    assert lease.quota_warning is not None
    assert lease.quota_warning.reason == "workspace_size"
    await store.release(lease)


async def test_over_quota_blocks_normal_but_not_maintenance(tmp_path) -> None:
    tenant, user, agent = "tenant", str(uuid.uuid4()), str(uuid.uuid4())
    store, metadata = _store(tmp_path, WorkspaceUsage(101, 1))

    with pytest.raises(WorkspaceQuotaExceeded):
        await store.acquire(
            tenant_id=tenant, user_id=user, agent_id=agent, execution_id="blocked"
        )
    assert metadata.released

    lease = await store.acquire(
        tenant_id=tenant, user_id=user, agent_id=agent, execution_id="maintenance",
        quota_exempt=True,
    )
    assert lease.quota_warning is None
    await store.release(lease)
