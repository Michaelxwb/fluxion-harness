"""Local service startup contracts."""

import subprocess
from pathlib import Path

import pytest
from uvicorn import Config, main
from uvicorn.supervisors.watchfilesreload import FileFilter

pytestmark = [pytest.mark.contract, pytest.mark.no_datastore]
DEV_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/dev.sh"


def test_dev_start_installs_egress_hook_before_services() -> None:
    script = DEV_SCRIPT.read_text(encoding="utf-8")
    install = "uv run python -m muad_egress_site --install"
    assert install in script
    assert script.index("ensure_local_egress_hook || exit 1") < script.index('echo "== 启动服务 =="')


@pytest.mark.parametrize("service", ["console", "worker", "runtime", "gateway", "connector"])
def test_dev_backend_ignores_generated_python_on_reload(
    service: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve() / "repo with spaces"
    logs = root / ".data/dev"
    logs.mkdir(parents=True)
    monkeypatch.chdir(root)
    # Only run the launch function. Capture its argv without starting or stopping any service.
    script = DEV_SCRIPT.read_text(encoding="utf-8")
    start = script.index("start_backend() {")
    launch = script[start:script.index("\n}", start) + 2]
    probe = r'''
ROOT="$PWD"
LOG_DIR="$ROOT/.data/dev"
nohup() { printf '%s\n' "$@"; }
start_backend "$1" example:app apps/src 8000
wait
'''
    subprocess.run(
        ["/bin/bash", "-eu", "-c", launch + probe, "probe", service],
        check=True, env={"PATH": ""}, timeout=5,
    )
    args = (logs / f"{service}.log").read_text(encoding="utf-8").splitlines()
    with main.make_context("uvicorn", args[3:]) as cli:
        assert cli.params["reload"]
        exclusions = list(cli.params["reload_excludes"])
    reloads = FileFilter(Config("example:app", reload=True, reload_excludes=exclusions, log_config=None))
    assert not reloads(root / ".data/skill-cache/.tmp-test/unpacked/scripts/run.py")
    assert not reloads(root / ".data/workspaces/draft/main.py")
    assert reloads(root / "apps/src/main.py")
