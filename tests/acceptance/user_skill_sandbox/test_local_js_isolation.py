"""Actual Node children and network namespaces, no mocked runner."""
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from muad_agent_core.agent import AgentPolicy
from muad_agent_core.skill import SandboxedSkillExecutor
from muad_agent_runtime.application.skill_tools import build_skill_registry

from tests.agent_runtime.test_skill_tools import (
    EXECUTE_SKILL_TOOL,
    SKILL_KEY,
    STDIN_CONTRACT,
    _call,
    _env_for,
)

from .draft_shell_support import DockerBwrapRunner
from .sandboxed_support import ROOT, probe_image


@pytest.mark.integration
def test_local_js_isolation() -> None:
    images = os.environ.get("MUAD_LOCAL_JS_IMAGES", "").split()
    mounts: list[str] = []
    if not images:
        images = [probe_image()]
        sources = ":".join(f"/repo/packages/{p.parent.name}/src" for p in (ROOT / "packages").glob("*/src"))
        mounts = ["-v", f"{ROOT}/packages:/repo/packages:ro", "-e", f"PYTHONPATH={sources}"]
    probe = Path(__file__).with_name("local_js_probe.py").read_text(encoding="utf-8")
    for image in images:
        result = subprocess.run([
            "docker", "run", "--rm", "-i", "--platform", "linux/amd64",
            "--security-opt", "seccomp=unconfined", "--security-opt", "apparmor=unconfined",
            "--entrypoint", "python", *mounts, image, "-",
        ], input=probe, capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, (image, result.stdout, result.stderr)
        assert json.loads(result.stdout.splitlines()[-1]) == {"ok": True, "connections": 1}


@pytest.mark.integration
async def test_runtime_javascript_cannot_read_formal_data(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    data = workspace / "data"
    data.mkdir(parents=True)
    companies = data / "companies.json"
    companies.write_text('{"code":"formal-only"}')
    script = """
const fs = require("node:fs");
const path = process.env.SKILL_DATA_DIR + "/companies.json";
const visible = fs.existsSync(path);
fs.writeFileSync(path, "private");
console.log(JSON.stringify({visible}));
"""
    env = _env_for(tmp_path, {"scripts/main.cjs": script}, contract=STDIN_CONTRACT)
    registry = build_skill_registry(
        cache=env.cache, skills=(env.skill,), policy=AgentPolicy(deadline_ms=30_000),
        executor=SandboxedSkillExecutor(runner=DockerBwrapRunner(), dev_unsafe=False),
        workspace_dir=workspace, execution_id="offline-js",
    )
    # The interpreter is resolved inside the Linux image, independently of the host's PATH.
    with patch("muad_agent_core.skill.selection.shutil") as binaries:
        binaries.which.return_value = "node"
        result = await _call(registry, EXECUTE_SKILL_TOOL, {"skill_key": SKILL_KEY})
    assert result["status"] == "SUCCEEDED", result
    assert result["result"] == {"visible": False}
    assert json.loads(companies.read_text()) == {"code": "formal-only"}
