"""Maintenance Run can clean an over-quota workspace and refresh admission usage.

Real boundaries: PostgreSQL metadata/usage, real workspace directory and a real
host process (DevUnsafeRunner) executing the same shell runner used by execute.
No management page/HTTP endpoint/plan table participates.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import muad_agent_core.sandbox.workspace as workspace_module
import pytest
from muad_agent_core.sandbox import (
    DevUnsafeRunner,
    SandboxPolicy,
    SandboxProfile,
    WorkspaceLayout,
    WorkspaceQuotaExceeded,
    WorkspaceQuotaPolicy,
    WorkspaceShellRequest,
    WorkspaceShellRunner,
    WorkspaceStore,
)
from muad_agent_runtime.infrastructure.workspace_store import SqlWorkspaceMetadataStore

from .test_workspace_store import _cleanup

pytestmark = pytest.mark.integration


def _layout(tmp_path: Path) -> WorkspaceLayout:
    return WorkspaceLayout(
        root=tmp_path / "workspaces",
        quota_bytes=8,
        user_quota_bytes=64,
        file_limit=100,
        data_ttl_seconds=60,
    )


def _store(layout: WorkspaceLayout, metadata) -> WorkspaceStore:
    return WorkspaceStore(
        layout=layout,
        metadata=metadata,
        sandbox_mount=None,
        quota=WorkspaceQuotaPolicy.from_layout(layout),
        usage=metadata,
    )


def _runner(store: WorkspaceStore) -> WorkspaceShellRunner:
    return WorkspaceShellRunner(
        store=store,
        runner_factory=lambda: DevUnsafeRunner(),
        policy=SandboxPolicy(profile=SandboxProfile.UNTRUSTED, dev_unsafe=True),
        sandbox_mount=None,
    )


async def _seed_files(store: WorkspaceStore, **key: str) -> Path:
    lease = await store.acquire(**key, execution_id="seed")
    root = lease.workspace_dir
    (root / "keep.txt").write_bytes(b"keep")
    (root / "old1.zip").write_bytes(b"old1")
    (root / "old2.zip").write_bytes(b"old2")
    await store.refresh_usage(lease)
    await store.release(lease)
    return root


async def test_maintenance_shell_deletes_only_selected_files_and_refreshes(
    tmp_path, session, session_factory
):
    layout = _layout(tmp_path)
    metadata = SqlWorkspaceMetadataStore(lambda: session_factory)
    store = _store(layout, metadata)
    key: dict[str, Any] = dict(
        tenant_id=f"test-{uuid.uuid4()}",
        user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
    )
    try:
        root = await _seed_files(store, **key)
        with pytest.raises(WorkspaceQuotaExceeded):
            await store.acquire(**key, execution_id="blocked")

        result = await _runner(store).run(
            WorkspaceShellRequest(
                **key,
                execution_id="maintenance",
                command="rm -f old1.zip old2.zip",
                quota_exempt=True,
            )
        )

        assert result.exit_code == 0
        assert (root / "keep.txt").is_file()
        assert not (root / "old1.zip").exists()
        assert not (root / "old2.zip").exists()

        recovered = await store.acquire(**key, execution_id="recovered")
        await store.release(recovered)
    finally:
        await _cleanup(session, key["tenant_id"])


async def test_maintenance_refresh_corrects_external_delete(tmp_path, session, session_factory):
    layout = _layout(tmp_path)
    metadata = SqlWorkspaceMetadataStore(lambda: session_factory)
    store = _store(layout, metadata)
    key: dict[str, Any] = dict(
        tenant_id=f"test-{uuid.uuid4()}",
        user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
    )
    try:
        root = await _seed_files(store, **key)
        for name in ("old1.zip", "old2.zip"):
            (root / name).unlink()

        with pytest.raises(WorkspaceQuotaExceeded):
            await store.acquire(**key, execution_id="stale-blocked")

        result = await _runner(store).run(
            WorkspaceShellRequest(
                **key,
                execution_id="refresh",
                command="true",
                quota_exempt=True,
            )
        )
        assert result.exit_code == 0

        recovered = await store.acquire(**key, execution_id="recovered")
        await store.release(recovered)
    finally:
        await _cleanup(session, key["tenant_id"])


async def test_scan_failure_keeps_old_usage_and_does_not_fake_recovery(
    tmp_path, session, session_factory, monkeypatch
):
    layout = _layout(tmp_path)
    metadata = SqlWorkspaceMetadataStore(lambda: session_factory)
    store = _store(layout, metadata)
    key: dict[str, Any] = dict(
        tenant_id=f"test-{uuid.uuid4()}",
        user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
    )
    try:
        root = await _seed_files(store, **key)

        def fail_refresh(_directory, *, file_limit=None):
            raise OSError("storage temporarily unavailable")

        monkeypatch.setattr(workspace_module, "scan_workspace_usage", fail_refresh)
        result = await _runner(store).run(
            WorkspaceShellRequest(
                **key,
                execution_id="failed-refresh",
                command="rm -f old1.zip old2.zip",
                quota_exempt=True,
            )
        )
        assert result.exit_code == 0
        assert not (root / "old1.zip").exists()

        with pytest.raises(WorkspaceQuotaExceeded):
            await store.acquire(**key, execution_id="still-stale")
    finally:
        await _cleanup(session, key["tenant_id"])
