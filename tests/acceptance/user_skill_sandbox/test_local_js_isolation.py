"""Actual Node children and network namespaces, no mocked runner."""
import json
import os
import subprocess
from pathlib import Path

import pytest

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
