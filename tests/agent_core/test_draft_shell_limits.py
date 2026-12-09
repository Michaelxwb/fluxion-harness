"""草稿 Shell 使用调用方传入的完整 SandboxLimits（含进程上限）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from muad_agent_core.sandbox import SandboxLimits
from muad_agent_core.skill.draft_shell import DraftShellRequest, _sandbox_spec

pytestmark = pytest.mark.unit


def test_draft_shell_spec_keeps_shared_process_limit(tmp_path: Path) -> None:
    request = DraftShellRequest(
        tenant_id="tenant-a",
        owner_user_id="user-a",
        agent_id="agent-a",
        draft_id="draft-a",
        command="true",
    )

    spec = _sandbox_spec(
        request,
        workspace=tmp_path,
        draft_root=tmp_path,
        cwd_rel=".",
        data_dir=tmp_path,
        output_dir=tmp_path,
        dev_unsafe=True,
        session_env={},
        session_mounts=(),
        output_limit_bytes=1024,
        sandbox_limits=SandboxLimits(tmpfs_bytes=8 * 1024 * 1024, max_processes=1234),
    )

    assert spec.policy.limits.max_processes == 1234
    assert spec.policy.limits.tmpfs_bytes == 8 * 1024 * 1024
