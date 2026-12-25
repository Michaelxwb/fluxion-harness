"""Shared per-agent data layout and draft directory hiding (FEAT-04)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from muad_agent_core.sandbox import (
    WORKSPACE_DRAFT_ENTRIES,
    SandboxPolicy,
    SandboxProfile,
    SandboxResult,
    SandboxSpec,
    WorkspaceLayout,
    WorkspaceLeaseRecord,
    WorkspaceShellRequest,
    WorkspaceShellRunner,
    WorkspaceStore,
    build_bwrap_argv,
)
from muad_agent_core.skill import SandboxedSkillExecutor, SkillExecutionRequest

pytestmark = pytest.mark.unit


class _CaptureSandboxRunner:
    name = "bwrap"

    def __init__(self) -> None:
        self.specs: list[SandboxSpec] = []

    async def run(self, spec: SandboxSpec) -> SandboxResult:
        self.specs.append(spec)
        return SandboxResult(0, "{}", "", 1, process_completed=True)


class _MemoryMetadata:
    async def acquire(
        self, *, tenant_id: str, user_id: str, agent_id: str, execution_id: str,
        run_id: str, task_id: str, lease_sec: float,
    ) -> WorkspaceLeaseRecord:
        return WorkspaceLeaseRecord(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            execution_id=execution_id,
            lease_until=datetime.now(UTC) + timedelta(seconds=lease_sec),
        )

    async def release(self, lease_id: uuid.UUID) -> None:
        del lease_id


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout(
        root=root,
        quota_bytes=500 * 1024 * 1024,
        user_quota_bytes=500 * 1024 * 1024,
        file_limit=5000,
        data_ttl_seconds=30 * 24 * 60 * 60,
    )


def test_shared_data_path_is_per_agent_without_private_root_or_skill_split(tmp_path: Path) -> None:
    layout = _layout(tmp_path / "workspaces")
    alice = layout.workspace_dir(tenant_id="t", user_id="u", agent_id="a")
    bob = layout.workspace_dir(tenant_id="t", user_id="u", agent_id="b")
    data_a = layout.data_dir(tenant_id="t", user_id="u", agent_id="a")

    assert data_a == alice / "data"
    assert layout.data_dir(tenant_id="t", user_id="u", agent_id="a") == data_a
    assert layout.data_dir(tenant_id="t", user_id="u", agent_id="b") == bob / "data"
    assert data_a != bob / "data"
    assert "skills" not in data_a.parts
    assert ".muad" not in alice.parts
    assert not (alice / ".muad").exists()
    assert layout.output_dir(
        tenant_id="t", user_id="u", agent_id="a", execution_id="exec-1"
    ) == alice / "outputs" / "exec-1"


def _assert_hidden_draft_mounts(spec: SandboxSpec, agent_root: Path) -> None:
    assert spec.hidden_workspace_entries == WORKSPACE_DRAFT_ENTRIES
    argv = build_bwrap_argv(spec, "/usr/bin/bwrap")
    pairs = list(zip(argv, argv[1:], strict=False))
    assert ("--bind", str(agent_root)) in pairs
    for entry in ("skill-drafts", "draft-tests"):
        assert ("--tmpfs", f"/workspace/{entry}") in pairs
        assert ("--bind", f"/workspace/{entry}") not in pairs
    assert ("--tmpfs", "/workspace/data") not in pairs
    assert not any("skill-drafts" in part and part.startswith(str(agent_root)) for part in argv)


@pytest.mark.asyncio
async def test_workspace_shell_hides_draft_dirs_but_keeps_shared_data(tmp_path: Path) -> None:
    agent_root = tmp_path / "workspaces" / "t" / "u" / "a"
    (agent_root / "data").mkdir(parents=True)
    (agent_root / "skill-drafts" / "draft").mkdir(parents=True)
    (agent_root / "draft-tests" / str(uuid.uuid4()) / "data").mkdir(parents=True)
    capture = _CaptureSandboxRunner()
    runner = WorkspaceShellRunner(
        store=WorkspaceStore(layout=_layout(tmp_path / "workspaces"), metadata=_MemoryMetadata()),
        runner_factory=lambda: capture,
        policy=SandboxPolicy(profile=SandboxProfile.UNTRUSTED, network=True),
    )
    result = await runner.run(
        WorkspaceShellRequest(
            tenant_id="t",
            user_id="u",
            agent_id="a",
            execution_id="exec-shell",
            command="true",
        )
    )
    assert result.exit_code == 0
    _assert_hidden_draft_mounts(capture.specs[0], agent_root)
    assert capture.specs[0].env["SKILL_DATA_DIR"] == "/workspace/data"


@pytest.mark.asyncio
async def test_formal_python_skill_hides_draft_dirs_but_keeps_shared_data(
    tmp_path: Path,
) -> None:
    package = tmp_path / "skill"
    (package / "scripts").mkdir(parents=True)
    (package / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    (package / "scripts" / "main.py").write_text("print('{}')\n", encoding="utf-8")
    agent_root = tmp_path / "workspaces" / "t" / "u" / "a"
    (agent_root / "data").mkdir(parents=True)
    (agent_root / "skill-drafts" / "draft").mkdir(parents=True)
    capture = _CaptureSandboxRunner()
    executor = SandboxedSkillExecutor(runner=capture, dev_unsafe=False)
    await executor.execute(
        SkillExecutionRequest(
            ready_dir=package,
            input={},
            timeout_sec=10.0,
            source="USER",
            workspace_dir=agent_root,
            execution_id=f"skill-{uuid.uuid4().hex}",
        )
    )
    _assert_hidden_draft_mounts(capture.specs[0], agent_root)
    assert "SKILL_DATA_DIR" in capture.specs[0].env
    assert capture.specs[0].env["SKILL_DATA_DIR"] == "/workspace/data"


@pytest.mark.asyncio
async def test_offline_javascript_uses_isolated_temp_workspace_without_shared_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    (package / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    (package / "main.js").write_text("console.log('ok')\n", encoding="utf-8")
    agent_root = tmp_path / "workspaces" / "t" / "u" / "a"
    (agent_root / "data").mkdir(parents=True)
    (agent_root / "skill-drafts" / "draft").mkdir(parents=True)
    capture = _CaptureSandboxRunner()
    monkeypatch.setattr("muad_agent_core.skill.selection.shutil.which", lambda *_a, **_k: "/usr/bin/node")
    executor = SandboxedSkillExecutor(runner=capture, dev_unsafe=False)
    await executor.execute(
        SkillExecutionRequest(
            ready_dir=package,
            script=package / "main.js",
            input={},
            timeout_sec=10.0,
            source="USER",
            workspace_dir=agent_root,
            execution_id=f"skill-{uuid.uuid4().hex}",
        )
    )
    spec = capture.specs[0]
    assert spec.workspace_dir != agent_root
    assert str(agent_root) not in str(spec.workspace_dir)
    assert spec.mounts == ()
    assert spec.hidden_workspace_entries == ()
    argv = build_bwrap_argv(spec, "/usr/bin/bwrap")
    assert str(agent_root) not in " ".join(argv)
