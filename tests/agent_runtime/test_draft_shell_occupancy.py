"""TASK-013: Runtime draft shell occupancy/deadline without cross-shell PG transaction."""

from __future__ import annotations

import asyncio
import io
import time
import uuid
import zipfile
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from muad_agent_core.sandbox import (
    SandboxLimits,
    SandboxResult,
    SandboxSpec,
    WorkspaceLease,
    WorkspaceLeaseRecord,
)
from muad_agent_core.skill.draft_shell import (
    DraftShellApplyResult,
    DraftShellArchive,
    DraftShellChange,
    DraftShellError,
    DraftShellRequest,
    DraftShellRunner,
)
from muad_agent_runtime.infrastructure.draft_test_workspace import SqlDraftTestWorkspaceStore

pytestmark = pytest.mark.unit
SKILL_MD = b"---\nname: occupancy\ndescription: test\n---\n\nbody\n"


def _archive_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", SKILL_MD)
    return buffer.getvalue()


class _FakeOccupancy:
    def __init__(self, archive: DraftShellArchive) -> None:
        self.archive = archive
        self.acquired: list[tuple[DraftShellRequest, datetime, str]] = []
        self.released: list[str] = []

    async def acquire_test_occupancy(
        self, request: DraftShellRequest, *, deadline_at: datetime, owner_token: str
    ) -> DraftShellArchive:
        self.acquired.append((request, deadline_at, owner_token))
        return self.archive

    async def release_test_occupancy(
        self, request: DraftShellRequest, *, owner_token: str
    ) -> None:
        self.released.append(owner_token)


class _FakeDraftStore:
    def __init__(self) -> None:
        self.fetch_calls = 0
        self.applied = 0
        self.owner_tokens: list[str | None] = []

    async def fetch_archive(self, request: DraftShellRequest) -> DraftShellArchive:
        self.fetch_calls += 1
        raise AssertionError("Runtime must use archive returned by occupancy acquire")

    async def apply_changes(
        self,
        request: DraftShellRequest,
        *,
        expected_revision: int,
        changes: Sequence[DraftShellChange],
        deletions: Sequence[str],
        owner_token: str | None = None,
    ) -> DraftShellApplyResult:
        self.applied += 1
        self.owner_tokens.append(owner_token)
        return DraftShellApplyResult(
            revision=expected_revision + 1,
            changed_files=tuple(change.path for change in changes) + tuple(deletions),
        )


class _FakeRunner:
    name = "fake"

    def __init__(self, *, delay: float = 0.0) -> None:
        self.delay = delay
        self.timeouts: list[float] = []

    async def run(self, spec: SandboxSpec) -> SandboxResult:
        self.timeouts.append(spec.timeout_sec)
        if self.delay:
            await asyncio.sleep(self.delay)
        return SandboxResult(exit_code=0, stdout="ok", stderr="", duration_ms=1)


class _FakeWorkspaces:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.acquired: list[WorkspaceLease] = []
        self.finished: list[WorkspaceLease] = []

    async def acquire(
        self,
        *,
        tenant_id: str,
        user_id: str,
        agent_id: str,
        execution_id: str,
        run_id: str,
        task_id: str = "",
        lease_sec: float = 300.0,
        prepare: Any = None,
        quota_exempt: bool = False,
    ) -> WorkspaceLease:
        workspace = self.root / tenant_id / user_id / agent_id
        workspace.mkdir(parents=True, exist_ok=True)
        if prepare is not None:
            prepare(workspace)
        now = datetime.now(UTC)
        lease = WorkspaceLease(
            record=WorkspaceLeaseRecord(
                id=uuid.uuid4(), workspace_id=uuid.uuid4(), execution_id=execution_id,
                lease_until=now + timedelta(seconds=lease_sec), lease_version=now, workspace_version=now,
            ),
            workspace_dir=workspace,
            data_dir=workspace / "data",
            output_dir=workspace / "outputs" / execution_id,
            data_mount="/workspace/data",
            output_mount=f"/workspace/outputs/{execution_id}",
            workspace_mount="/workspace",
        )
        self.acquired.append(lease)
        return lease

    async def finish(self, lease: WorkspaceLease) -> None:
        self.finished.append(lease)


def _runner(
    tmp_path: Path,
    *,
    delay: float = 0.0,
) -> tuple[DraftShellRunner, _FakeOccupancy, _FakeDraftStore, _FakeRunner, _FakeWorkspaces]:
    archive = DraftShellArchive(
        draft_id="00000000-0000-0000-0000-000000000001",
        revision=1,
        zip_bytes=_archive_zip(),
        agent_id="00000000-0000-0000-0000-000000000002",
    )
    occupancy = _FakeOccupancy(archive)
    store = _FakeDraftStore()
    sandbox_runner = _FakeRunner(delay=delay)
    workspaces = _FakeWorkspaces(tmp_path / "workspaces")
    draft_workspaces = SqlDraftTestWorkspaceStore(
        workspaces,  # type: ignore[arg-type]
        occupancy_client=occupancy,
    )
    runner = DraftShellRunner(
        store=store,  # type: ignore[arg-type]
        workspaces=draft_workspaces,
        runner_factory=lambda: sandbox_runner,  # type: ignore[arg-type,return-value]
        max_file_bytes=1024 * 1024,
        max_total_bytes=10 * 1024 * 1024,
        max_files=100,
        output_limit_bytes=1024,
        sandbox_limits=SandboxLimits(),
        temp_root=str(tmp_path),
    )
    return runner, occupancy, store, sandbox_runner, workspaces


async def test_runner_acquires_console_archive_and_releases_occupancy(tmp_path: Path) -> None:
    runner, occupancy, store, sandbox_runner, workspaces = _runner(tmp_path)
    request = DraftShellRequest(
        tenant_id="tenant",
        owner_user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        draft_id="00000000-0000-0000-0000-000000000001",
        command="echo ok",
        timeout_sec=5.0,
        execution_id="skill-exec-1",
        run_id=str(uuid.uuid4()),
    )
    result = await runner.run(request)
    assert result.exit_code == 0 and result.stdout == "ok"
    assert store.fetch_calls == 0
    assert len(occupancy.acquired) == 1
    _, deadline_at, token = occupancy.acquired[0]
    assert deadline_at > datetime.now(UTC) + timedelta(seconds=20)
    assert occupancy.released == [token]
    assert len(workspaces.acquired) == 1
    assert workspaces.finished == workspaces.acquired
    assert sandbox_runner.timeouts[0] <= 5.0


async def test_runner_stops_before_writeback_when_operation_deadline_expires(tmp_path: Path) -> None:
    runner, occupancy, store, sandbox_runner, workspaces = _runner(tmp_path, delay=0.08)
    request = DraftShellRequest(
        tenant_id="tenant",
        owner_user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        draft_id="00000000-0000-0000-0000-000000000001",
        command="sleep",
        timeout_sec=10.0,
        execution_id="skill-exec-2",
        run_id=str(uuid.uuid4()),
        operation_deadline_monotonic=time.monotonic() + 0.05,
    )
    with pytest.raises(DraftShellError) as exc:
        await runner.run(request)
    assert exc.value.code == "SANDBOX_TIMEOUT"
    assert store.applied == 0
    assert sandbox_runner.timeouts[0] <= 0.05
    assert occupancy.released and workspaces.finished


async def test_runner_rejects_expired_deadline_before_occupancy(tmp_path: Path) -> None:
    runner, occupancy, _, _, _ = _runner(tmp_path)
    request = DraftShellRequest(
        tenant_id="tenant",
        owner_user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        draft_id="00000000-0000-0000-0000-000000000001",
        command="echo no",
        timeout_sec=5.0,
        execution_id="skill-exec-3",
        operation_deadline_monotonic=time.monotonic() - 1.0,
    )
    with pytest.raises(DraftShellError) as exc:
        await runner.run(request)
    assert exc.value.code == "SANDBOX_TIMEOUT"
    assert occupancy.acquired == []


async def test_runner_releases_occupancy_and_workspace_when_sandbox_fails(tmp_path: Path) -> None:
    runner, occupancy, store, _, workspaces = _runner(tmp_path)

    class _BrokenRunner:
        name = "broken"

        async def run(self, spec: SandboxSpec) -> SandboxResult:
            raise RuntimeError("sandbox failed")

    runner._runner_factory = lambda: _BrokenRunner()  # type: ignore[assignment]
    request = DraftShellRequest(
        tenant_id="tenant",
        owner_user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        draft_id="00000000-0000-0000-0000-000000000001",
        command="echo fail",
        timeout_sec=5.0,
        execution_id="skill-exec-4",
    )
    with pytest.raises(RuntimeError, match="sandbox failed"):
        await runner.run(request)
    assert store.applied == 0
    assert occupancy.released and workspaces.finished


async def test_default_deadline_includes_prepare_budget(tmp_path: Path) -> None:
    runner, occupancy, _, _, _ = _runner(tmp_path)
    request = DraftShellRequest(
        tenant_id="tenant",
        owner_user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        draft_id="00000000-0000-0000-0000-000000000001",
        command="echo ok",
        timeout_sec=2.0,
        execution_id="skill-exec-5",
    )
    await runner.run(request)
    _, deadline_at, _ = occupancy.acquired[0]
    assert deadline_at > datetime.now(UTC) + timedelta(seconds=20)

async def test_runner_passes_occupancy_owner_token_to_apply(tmp_path: Path) -> None:
    runner, occupancy, store, _, _ = _runner(tmp_path)

    class _WritingRunner(_FakeRunner):
        async def run(self, spec: SandboxSpec) -> SandboxResult:
            result = await super().run(spec)
            (Path(spec.workspace_dir) / "draft" / "added.txt").write_text("changed")
            return result

    runner._runner_factory = lambda: _WritingRunner()  # type: ignore[assignment]
    request = DraftShellRequest(
        tenant_id="tenant",
        owner_user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        draft_id="00000000-0000-0000-0000-000000000001",
        command="echo ok",
        timeout_sec=5.0,
        execution_id="skill-exec-apply-token",
        run_id=str(uuid.uuid4()),
    )
    result = await runner.run(request)
    assert result.changed_files == ("added.txt",)
    token = occupancy.acquired[0][2]
    assert store.owner_tokens == [token]
    assert occupancy.released == [token]
