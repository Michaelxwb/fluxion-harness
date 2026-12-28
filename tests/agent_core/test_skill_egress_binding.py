"""Unit checks of trusted sandbox compilation and stop scheduling, not E-02."""
import asyncio
import hashlib
import signal
import sys
from pathlib import Path

import pytest
from muad_agent_core.sandbox import SandboxResult
from muad_agent_core.skill import SandboxedSkillExecutor, SkillExecutionError, SkillExecutionRequest
from muad_agent_core.skill.sandboxed import EGRESS_LAUNCHER_TARGET, _run_with_budget_stop
from muad_contracts.shared_egress import TrustedInvocation
from muad_platform_sdk.egress_ipc import EgressTarget, InvocationEgressBroker


class CaptureRunner:
    name = "bwrap"
    def __init__(self):
        self.spec = None
        self.started = False
    async def run(self, spec):
        self.started = True
        self.spec = spec
        return SandboxResult(0, "{}", "", 0)


def package(tmp_path, *, suffix="py"):
    root = tmp_path / "skill"
    root.mkdir()
    (root / "SKILL.md").write_text("---\nname: probe\ndescription: probe\n---\n")
    (root / "scripts").mkdir()
    script = root / "scripts" / ("main." + suffix)
    script.write_text('print("{}")' if suffix == "py" else 'console.log("{}")')
    return root, script


def broker():
    # The capture runner never makes requests; the SDK backend must remain unused.
    class UnusedBackend:
        async def execute_command(self, *args):
            raise AssertionError("compilation must not contact Redis")
    from muad_platform_sdk.shared_redis import SharedRedisMeter
    meter = SharedRedisMeter(UnusedBackend(), domain="unit", epoch="epoch")
    return InvocationEgressBroker(meter=meter, 
                                 invocation=TrustedInvocation("execution", "invocation", "segment"),
                                 resolve=lambda metadata: EgressTarget("platform", "route"),
                                 deadline_seconds=5, cleanup_seconds=1)


async def test_shared_binding_injects_private_mount_and_trusted_file_launcher(tmp_path):
    root, _ = package(tmp_path)
    runner = CaptureRunner()
    context = broker()
    result = await SandboxedSkillExecutor(runner=runner).execute(SkillExecutionRequest(
        ready_dir=root, input={}, source="USER", timeout_sec=5, egress_broker=context,
        risk_level="normal",
        argv=("--literal", "$HOME"), env={"MUAD_EGRESS_SOCKET": "/untrusted/socket"},
    ))
    assert result.exit_code == 0
    spec = runner.spec
    assert spec.command[:4] == (sys.executable, "-E", "-s", "-B")
    # 启动器必须从沙箱内固定挂载点执行：源码态部署（PYTHONPATH=/app）下宿主路径对沙箱不可见。
    assert spec.command[4] == EGRESS_LAUNCHER_TARGET
    assert spec.command[5:] == ("/skill/scripts/main.py", "--literal", "$HOME")
    assert spec.env["MUAD_EGRESS_SOCKET"] == "/tmp/fx-egress/broker.sock"
    assert "MUAD_EGRESS_SOCKET" in spec.policy.env_inject
    mounts = [mount for mount in spec.mounts if mount.target == "/tmp/fx-egress"]
    assert len(mounts) == 1 and mounts[0].readonly
    launchers = [mount for mount in spec.mounts if mount.target == EGRESS_LAUNCHER_TARGET]
    assert len(launchers) == 1 and launchers[0].readonly
    assert Path(launchers[0].source).name == "muad_egress_launch.py"
    assert not context.socket_path.parent.exists()


async def test_dev_unsafe_runs_host_launcher_without_sandbox_mount(tmp_path):
    root, _ = package(tmp_path)
    runner = CaptureRunner()
    runner.name = "dev-unsafe"
    context = broker()
    result = await SandboxedSkillExecutor(runner=runner, dev_unsafe=True).execute(
        SkillExecutionRequest(
            ready_dir=root, input={}, source="USER", timeout_sec=5, egress_broker=context,
            risk_level="normal",
        ),
    )
    assert result.exit_code == 0
    spec = runner.spec
    # dev-unsafe 直接在本机执行，启动器用宿主路径，无需也不应生成沙箱挂载点。
    assert Path(spec.command[4]).name == "muad_egress_launch.py"
    assert spec.command[4] != EGRESS_LAUNCHER_TARGET
    assert not [mount for mount in spec.mounts if mount.target == EGRESS_LAUNCHER_TARGET]


async def test_javascript_requires_isolation(tmp_path):
    root, script = package(tmp_path, suffix="js")
    runner = CaptureRunner()
    runner.name = "dev-unsafe"
    with pytest.raises(SkillExecutionError, match="isolated sandbox"):
        await SandboxedSkillExecutor(runner=runner).execute(SkillExecutionRequest(
            ready_dir=root, script=script, input={}, source="USER", timeout_sec=5,
            egress_broker=broker(), risk_level="normal",
        ))
    assert not runner.started


@pytest.mark.parametrize("metered", [False, True])
async def test_offline_javascript(tmp_path, monkeypatch, metered):
    from muad_agent_core.sandbox.bwrap import build_bwrap_argv

    root, script = package(tmp_path, suffix="MJS")
    runner = CaptureRunner()
    monkeypatch.setattr("muad_agent_core.skill.selection.shutil.which", lambda *a, **kw: "/usr/bin/node")
    context = broker() if metered else None
    await SandboxedSkillExecutor(runner=runner).execute(SkillExecutionRequest(
        ready_dir=root, script=script, input={}, source="USER", timeout_sec=5, egress_broker=context,
        workspace_dir=tmp_path, env={"MUAD_EGRESS_SOCKET": "forbidden"},
    ))
    spec = runner.spec
    argv = build_bwrap_argv(spec, "bwrap")
    assert "--unshare-all" in argv and "--share-net" not in argv
    assert not spec.mounts and "forbidden" not in argv and "/etc" not in argv
    assert spec.workspace_dir != tmp_path and not spec.workspace_dir.exists()
    if context:
        context.exhausted.set()
        runner.started = False
        with pytest.raises(SkillExecutionError, match="LOCAL_BUDGET_EXHAUSTED"):
            await SandboxedSkillExecutor(runner=runner).execute(SkillExecutionRequest(
                ready_dir=root, script=script, input={}, source="USER", timeout_sec=5, egress_broker=context,
            ))
        assert not runner.started


async def test_trace_only_binding_preserves_javascript_execution(tmp_path, monkeypatch):
    root, script = package(tmp_path, suffix="js")
    runner = CaptureRunner()
    monkeypatch.setattr("muad_agent_core.skill.selection.shutil.which",
                        lambda *_args, **_kwargs: "/usr/bin/node")

    async def observe(event):
        pytest.fail("JavaScript execution must not open a Python request trace")

    result = await SandboxedSkillExecutor(runner=runner).execute(SkillExecutionRequest(
        ready_dir=root, script=script, input={}, source="USER", timeout_sec=5,
        risk_level="normal",
        egress_broker=InvocationEgressBroker.for_tracing(
            observe=observe, deadline_seconds=5, cleanup_seconds=1,
        ),
    ))
    assert result.exit_code == 0
    assert runner.started
    assert "MUAD_EGRESS_SOCKET" not in runner.spec.env


async def test_set_stop_flag_wins_even_if_waiter_is_scheduled_later():
    class DelayedWaiter(asyncio.Event):
        async def wait(self):
            await asyncio.sleep(.05)
            return await super().wait()
    signal = DelayedWaiter()
    class FastRunner:
        async def run(self, spec):
            signal.set()
            return SandboxResult(0, "{}", "", 0)
    with pytest.raises(SkillExecutionError, match="LOCAL_BUDGET_EXHAUSTED"):
        await _run_with_budget_stop(FastRunner(), None, signal)


async def test_pre_exhausted_scope_never_starts_business():
    signal = asyncio.Event()
    signal.set()
    runner = CaptureRunner()
    with pytest.raises(SkillExecutionError, match="LOCAL_BUDGET_EXHAUSTED"):
        await _run_with_budget_stop(runner, None, signal)
    assert not runner.started


async def test_unconfirmed_runner_cleanup_is_not_reported_as_normal_budget_stop():
    started, exhausted = asyncio.Event(), asyncio.Event()
    class UnconfirmedRunner:
        async def run(self, spec):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise RuntimeError("termination failed") from None
    async def exhaust():
        await started.wait()
        exhausted.set()
    trigger = asyncio.create_task(exhaust())
    try:
        with pytest.raises(SkillExecutionError, match="EGRESS_STOP_UNCONFIRMED"):
            await _run_with_budget_stop(UnconfirmedRunner(), None, exhausted)
    finally:
        await trigger


async def test_native_runner_raises_if_termination_cannot_be_confirmed(monkeypatch):
    from types import SimpleNamespace

    from muad_agent_core.sandbox import SandboxUnavailable
    from muad_agent_core.sandbox import runner as native

    monkeypatch.setattr(native, "TERMINATE_GRACE_SEC", .01)
    signals = []
    monkeypatch.setattr(native.os, "killpg", lambda pid, sig: signals.append(("group", pid, sig)))
    monkeypatch.setattr(native.os, "kill", lambda pid, sig: signals.append(("process", pid, sig)))
    pending = asyncio.create_task(asyncio.Event().wait())
    try:
        with pytest.raises(SandboxUnavailable, match="termination not confirmed"):
            await native._terminate(SimpleNamespace(pid=12345, returncode=None), pending)
        assert signals == [
            ("group", 12345, signal.SIGTERM),
            ("group", 12345, signal.SIGKILL),
            ("process", 12345, signal.SIGKILL),
        ]
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


def test_shared_and_legacy_accounting_cannot_be_combined(tmp_path):
    root, _ = package(tmp_path)
    with pytest.raises(SkillExecutionError, match="EGRESS_SCOPE_CONFLICT"):
        SkillExecutionRequest(ready_dir=root, input={}, source="USER", timeout_sec=5,
                              egress_broker=broker(), budget_exhausted_event=asyncio.Event())


def test_process_group_signal_failure_is_explicit(monkeypatch):
    from muad_agent_core.sandbox import SandboxUnavailable
    from muad_agent_core.sandbox import runner as native

    def denied(group, sig):
        raise PermissionError("signal denied")
    monkeypatch.setattr(native.os, "killpg", denied)
    with pytest.raises(SandboxUnavailable, match="process group signal failed"):
        native._signal_group(12345, signal.SIGTERM)


async def test_offline_output_rejects_symlinked_destination(tmp_path, monkeypatch):
    root, script = package(tmp_path, suffix="js")
    workspace = tmp_path / "shared"
    workspace.mkdir()
    (workspace / "outputs").symlink_to(root, target_is_directory=True)
    monkeypatch.setattr("muad_agent_core.skill.selection.shutil.which", lambda *a, **kw: "/usr/bin/node")

    class Writer(CaptureRunner):
        async def run(self, spec):
            (spec.workspace_dir / "outputs/job/result").write_text("card")
            return await super().run(spec)

    runner = Writer()
    with pytest.raises(SkillExecutionError, match="publication failed"):
        await SandboxedSkillExecutor(runner=runner).execute(SkillExecutionRequest(
            ready_dir=root, script=script, input={}, source="USER", timeout_sec=5,
            workspace_dir=workspace, execution_id="job",
        ))
    assert not (root / "job").exists()
    assert not runner.spec.workspace_dir.exists()


async def test_publish_offline_streams_into_trusted_destination_and_rejects_source_symlink(
    tmp_path: Path,
) -> None:
    from muad_agent_core.skill.contracts import OutputFile, SkillExecutionResult
    from muad_agent_core.skill.sandboxed import _publish_offline

    root = tmp_path / "package"
    (root / "outputs").mkdir(parents=True)
    source = root / "outputs" / "report.txt"
    source.write_bytes(b"offline-report")
    output = OutputFile(
        relative_path="report.txt",
        size=13,
        checksum="sha256:" + hashlib.sha256(b"offline-report").hexdigest(),
        path=source,
        workspace_root=root,
    )
    result = SkillExecutionResult(
        status="SUCCEEDED",
        exit_code=0,
        stdout="",
        stderr="",
        duration_ms=1.0,
        outputs=(output,),
    )
    destination = tmp_path / "isolated"
    published = _publish_offline(result, root, destination)
    assert published.outputs[0].workspace_root == destination.resolve()
    assert published.outputs[0].path.read_bytes() == b"offline-report"

    linked = root / "outputs" / "linked.txt"
    linked.symlink_to(source)
    bad = SkillExecutionResult(
        status="SUCCEEDED",
        exit_code=0,
        stdout="",
        stderr="",
        duration_ms=1.0,
        outputs=(
            OutputFile(
                relative_path="linked.txt",
                size=14,
                checksum="sha256:" + hashlib.sha256(b"offline-report").hexdigest(),
                path=linked,
                workspace_root=root,
            ),
        ),
    )
    with pytest.raises(SkillExecutionError, match="publication failed"):
        _publish_offline(bad, root, tmp_path / "isolated-2")
    assert not (tmp_path / "isolated-2" / "linked.txt").exists()
