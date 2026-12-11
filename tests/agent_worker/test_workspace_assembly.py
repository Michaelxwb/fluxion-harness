"""Worker workspace 装配：dev-unsafe 使用宿主路径，生产行为仍只暴露 /workspace。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from muad_agent_core.sandbox import WorkspaceShellRequest
from muad_agent_worker.worker.assembly import build_workspace_shell_runner, build_workspace_store
from muad_common import SharedSettings

from agent_worker.conftest import TenantContext


def test_worker_workspace_store_uses_host_paths_in_dev_unsafe(tmp_path: Path) -> None:
    settings = SharedSettings(
        env="dev", sandbox_mode="dev-unsafe", workspace_root=str(tmp_path)
    )
    store = build_workspace_store(settings, None)  # type: ignore[arg-type]
    assert store._mount is None  # noqa: SLF001 - 装配结果的唯一可观测事实


def test_worker_workspace_store_keeps_sandbox_mount_in_production(tmp_path: Path) -> None:
    settings = SharedSettings(
        env="prod", sandbox_mode="bwrap", workspace_root=str(tmp_path)
    )
    store = build_workspace_store(settings, None)  # type: ignore[arg-type]
    assert store._mount == "/workspace"  # noqa: SLF001


async def test_workspace_outputs_survive_resume_but_are_isolated_on_retry(
    tmp_path: Path, tenant: TenantContext
) -> None:
    settings = SharedSettings(env="dev", sandbox_mode="dev-unsafe", workspace_root=str(tmp_path))
    store = build_workspace_store(settings, tenant.session_factory)
    runner = build_workspace_shell_runner(settings, store)
    request = WorkspaceShellRequest(
        tenant_id=tenant.tenant_id, user_id=str(uuid4()), agent_id=str(uuid4()),
        execution_id=str(uuid4()), task_attempt=1,
        command='printf report > "$SKILL_OUTPUT_DIR/report.txt"',
    )

    first = await runner.run(request)
    resumed = await runner.run(replace(request, command="true"))
    retried = await runner.run(replace(request, command="true", task_attempt=2))

    assert first.changed_files == resumed.changed_files == ("report.txt",)
    assert retried.changed_files == ()
    assert Path(first.output_dir).name == "attempt-1"
    assert Path(retried.output_dir).name == "attempt-2"
