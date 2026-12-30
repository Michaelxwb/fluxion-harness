"""[E-07][S-26] SandboxRunner 工厂、bwrap 探测与 policy 边界。

真实边界（不 mock）：

- bwrap 探测执行**真实可执行文件**（临时目录里的 shell 脚本 / PATH 查找），
  缺失或版本不兼容时工厂必须 fail closed，不能回退宿主执行；
- dev-unsafe 必须显式开启，执行真实子进程并留下审计事件；
- bwrap argv 必须带 ``--unshare-all`` / ``--die-with-parent`` / ``--new-session`` /
  ``--clearenv``，只读挂载已批准包、可写挂载 workspace，且 env 只保留 allowlist；
- rlimit 由真实子进程 ``resource.getrlimit`` 读回，证明限制确实生效。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from muad_agent_core.sandbox import (
    BwrapProbe,
    BwrapRunner,
    DevUnsafeRunner,
    SandboxCancelled,
    SandboxError,
    SandboxLimits,
    SandboxMount,
    SandboxPolicy,
    SandboxProfile,
    SandboxRunner,
    SandboxSpec,
    SandboxStartFailed,
    SandboxTimeout,
    SandboxUnavailable,
    WorkspaceLayout,
    WorkspaceShellRequest,
    WorkspaceShellRunner,
    WorkspaceStore,
    WorkspaceUnavailable,
    build_bwrap_argv,
    build_sandbox_runner,
    probe_bwrap,
    sandbox_limits_from_settings,
    sanitize_env,
    workspace_layout_from_settings,
)
from muad_common import SharedSettings
from muad_platform_sdk.egress_ipc import InvocationEgressBroker
from muad_platform_sdk.skill_access import SkillPlatformContext
from pydantic import ValidationError

from tests.workspace_metadata import MemoryWorkspaceMetadata

pytestmark = pytest.mark.unit


def _policy(*, source: str = "USER", dev_unsafe: bool = False) -> SandboxPolicy:
    return SandboxPolicy.for_source(source, dev_unsafe=dev_unsafe)


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _package(tmp_path: Path) -> Path:
    package = tmp_path / "skill"
    package.mkdir(parents=True, exist_ok=True)
    (package / "SKILL.md").write_text("# test skill\n", encoding="utf-8")
    return package


def _spec(
    tmp_path: Path,
    *,
    policy: SandboxPolicy | None = None,
    command: tuple[str, ...] | None = None,
    timeout_sec: float = 10.0,
    cancel_event: asyncio.Event | None = None,
    env: dict[str, str] | None = None,
    limits: SandboxLimits | None = None,
    with_package: bool = True,
) -> SandboxSpec:
    return SandboxSpec(
        policy=policy or _policy(),
        command=command or (sys.executable, "-c", "print('ok')"),
        workspace_dir=_workspace(tmp_path),
        package_dir=_package(tmp_path) if with_package else None,
        env=env or {},
        timeout_sec=timeout_sec,
        cancel_event=cancel_event,
        limits=limits,
        name="unit-sandbox",
    )


def _fake_bwrap(path: Path, version: str) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        f'  echo "bubblewrap {version}"\n'
        "  exit 0\n"
        "fi\n"
        "exit 2\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _bwrap_command(tmp_path: Path, script: str) -> BwrapRunner:
    executable = tmp_path / "test-bwrap"
    executable.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n{script}\n")
    executable.chmod(0o755)
    return BwrapRunner(BwrapProbe(path=str(executable), version=(0, 13, 1), raw_version="0.13.1"))


def _input_shell(
    tmp_path: Path, runner: SandboxRunner, *, policy: SandboxPolicy | None = None,
) -> tuple[WorkspaceShellRunner, WorkspaceShellRequest, MemoryWorkspaceMetadata]:
    metadata = MemoryWorkspaceMetadata()
    layout = WorkspaceLayout(
        root=tmp_path / "workspaces", quota_bytes=4096, user_quota_bytes=4096,
        file_limit=10, data_ttl_seconds=60,
    )
    shell = WorkspaceShellRunner(
        store=WorkspaceStore(layout=layout, metadata=metadata),
        runner_factory=lambda: runner, policy=policy or _policy(),
    )

    @contextlib.asynccontextmanager
    async def inputs() -> AsyncIterator[Path]:
        assert metadata.records and not metadata.released
        directory = tmp_path / "private-source"
        directory.mkdir(mode=0o700)
        try:
            yield directory
        finally:
            directory.rmdir()
            assert not metadata.released

    request = WorkspaceShellRequest(
        tenant_id="tenant", user_id="user", agent_id="agent", execution_id="exec",
        command="true", input_directory=inputs,
    )
    return shell, request, metadata


def _flag_value(argv: list[str], flag: str) -> list[str]:
    """取一对 ``--flag value`` 里的 value（同 flag 只出现一次时使用）。"""
    index = argv.index(flag)
    return argv[index + 1]


def _pair_index(argv: list[str], *sequence: str) -> int:
    for index in range(len(argv) - len(sequence) + 1):
        if tuple(argv[index : index + len(sequence)]) == sequence:
            return index
    raise AssertionError(f"argv 缺少序列 {sequence!r}: {argv!r}")


def test_settings_tmpfs_limit_reaches_bwrap_size(tmp_path: Path) -> None:
    limits = sandbox_limits_from_settings(
        SimpleNamespace(
            sandbox_tmpfs_bytes=16 * 1024 * 1024,
            sandbox_max_processes=4096,
        )
    )
    spec = _spec(tmp_path, limits=limits)

    argv = build_bwrap_argv(spec, "/usr/bin/bwrap")

    assert _flag_value(argv, "--size") == "16777216"
    assert limits.max_processes == 4096


async def test_missing_bwrap_executable_is_a_typed_spawn_failure(tmp_path: Path) -> None:
    runner = BwrapRunner(
        BwrapProbe(path=str(tmp_path / "missing-bwrap"), version=(0, 13, 1), raw_version="0.13.1")
    )

    with pytest.raises(SandboxStartFailed) as excinfo:
        await runner.run(_spec(tmp_path))

    assert excinfo.value.code == "SANDBOX_START_FAILED"
    assert excinfo.value.reason == "spawn"
    assert excinfo.value.started is False


async def test_bwrap_own_failure_is_logged_without_start_claim(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bwrap = tmp_path / "fake-bwrap"
    bwrap.write_text("#!/bin/sh\necho 'bwrap: fake startup failure' >&2\nexit 1\n", encoding="utf-8")
    bwrap.chmod(0o755)
    runner = BwrapRunner(BwrapProbe(path=str(bwrap), version=(0, 13, 1), raw_version="0.13.1"))

    with caplog.at_level(logging.WARNING):
        result = await runner.run(_spec(tmp_path))

    assert result.exit_code == 1
    assert result.start_failed is False
    assert "sandbox_start_unconfirmed" in caplog.text
    assert "bwrap: fake startup failure" in caplog.text


async def test_bwrap_pre_exec_fork_failure_is_marked_not_started(tmp_path: Path) -> None:
    """事故形态：bwrap 在为 pid 1 fork 时 EAGAIN，命令没有进入执行阶段。"""
    bwrap = tmp_path / "fake-bwrap"
    bwrap.write_text(
        "#!/bin/sh\n"
        "echo \"bwrap: Can't fork for pid 1: Resource temporarily unavailable\" >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    bwrap.chmod(0o755)
    runner = BwrapRunner(BwrapProbe(path=str(bwrap), version=(0, 13, 1), raw_version="0.13.1"))

    result = await runner.run(_spec(tmp_path))

    assert result.exit_code == 1
    assert result.start_failed is True
    assert "Can't fork for pid 1" in result.stderr


async def test_workspace_inputs_coexist_with_live_session_and_egress(tmp_path: Path) -> None:
    runner = _bwrap_command(tmp_path, """
args = sys.argv[1:]
def source(flag, target):
    index = args.index(target)
    assert args[index - 2] == flag
    return Path(args[index - 1])
assert source("--ro-bind", "/inputs").is_dir()
assert (source("--bind", "/tmp/fx-session") / "session.sock").is_socket()
assert source("--ro-bind", "/tmp/fx-session/state").is_dir()
assert (source("--ro-bind", "/tmp/fx-egress") / "broker.sock").is_socket()
assert "MUAD_SESSION_SOCKET" in args and "MUAD_EGRESS_SOCKET" in args
assert "--share-net" in args
print("ready")
""")
    shell, request, metadata = _input_shell(tmp_path, runner)
    context = SkillPlatformContext(
        tenant_id=request.tenant_id, actor_user_id=request.user_id,
        execution_id=request.execution_id, execution_type="RUN", platform_keys=(),
        console_url="", redis_url=None, service_token=None,
    )
    broker = InvocationEgressBroker(
        meter=None, invocation=None, resolve=lambda _: None, deadline_seconds=30, cleanup_seconds=1,
    )
    result = await shell.run(replace(request, platform_context=context, egress_broker=broker))

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "ready"
    assert broker.clients_closed.is_set() and not broker.socket_path.exists()
    assert not (tmp_path / "private-source").exists()
    assert metadata.released == [metadata.records[0].id]


@pytest.mark.parametrize("unsafe_policy", [True, False])
async def test_workspace_inputs_refuse_host_before_staging(tmp_path: Path, unsafe_policy: bool) -> None:
    shell, request, _ = _input_shell(tmp_path, DevUnsafeRunner(), policy=_policy(dev_unsafe=unsafe_policy))

    def forbidden() -> contextlib.AbstractAsyncContextManager[Path]:
        raise AssertionError("host execution must never stage input bytes")

    with pytest.raises(SandboxUnavailable, match="isolated sandbox"):
        await shell.run(replace(request, input_directory=forbidden))


@pytest.mark.parametrize("target", ["/inputs", "/inputs/subdir"])
async def test_workspace_inputs_reject_overlapping_mounts(tmp_path: Path, target: str) -> None:
    policy = SandboxPolicy(system_mounts=(SandboxMount(tmp_path / "other", target),))
    shell, request, metadata = _input_shell(tmp_path, _bwrap_command(tmp_path, "pass"), policy=policy)
    with pytest.raises(SandboxUnavailable, match="overlaps another mount"):
        await shell.run(request)
    assert metadata.released == [metadata.records[0].id]


@pytest.mark.parametrize("symlink", [False, True])
async def test_workspace_inputs_reject_shared_or_linked_sources(tmp_path: Path, symlink: bool) -> None:
    shell, request, metadata = _input_shell(tmp_path, _bwrap_command(tmp_path, "pass"))
    path = tmp_path / "workspaces" / "tenant" / "user" / "agent" / "data"
    if symlink:
        path = tmp_path / "linked-inputs"
        path.symlink_to(_workspace(tmp_path), target_is_directory=True)
    with pytest.raises(SandboxUnavailable) as excinfo:
        await shell.run(replace(request, input_directory=lambda: contextlib.nullcontext(path)))
    assert str(tmp_path) not in str(excinfo.value)
    assert metadata.released == [metadata.records[0].id]


async def test_workspace_inputs_check_remaining_lease_after_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_core.sandbox import workspace_shell

    shell, request, metadata = _input_shell(tmp_path, _bwrap_command(tmp_path, "pass"))
    clock = SimpleNamespace(now=lambda _: datetime.max.replace(tzinfo=UTC))
    monkeypatch.setattr(workspace_shell, "datetime", clock)
    with pytest.raises(WorkspaceUnavailable, match="lease"):
        await shell.run(request)
    assert metadata.released == [metadata.records[0].id]
    assert not (tmp_path / "private-source").exists()


async def test_workspace_inputs_redact_diagnostics_without_inferring_start_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    runner = _bwrap_command(tmp_path, """
source = sys.argv[sys.argv.index("/inputs") - 1]
print("bwrap: failed to mount", source, file=sys.stderr)
sys.exit(1)
""")
    shell, request, metadata = _input_shell(tmp_path, runner)
    with caplog.at_level(logging.WARNING), pytest.raises(SandboxError) as excinfo:
        await shell.run(request)

    result = excinfo.value.result
    assert excinfo.value.started is True
    assert result is not None and result.exit_code == 1 and not result.start_failed
    assert "sandbox_start_unconfirmed" in caplog.text
    assert "private-source" not in caplog.text + result.stderr
    assert "/inputs" in result.stderr
    assert metadata.released == [metadata.records[0].id]
    assert not (tmp_path / "private-source").exists()


async def test_workspace_inputs_released_on_pre_exec_failure(tmp_path: Path) -> None:
    runner = _bwrap_command(tmp_path, """
print("bwrap: Can't fork for pid 1: unavailable", file=sys.stderr)
sys.exit(1)
""")
    shell, request, metadata = _input_shell(tmp_path, runner)
    with pytest.raises(SandboxStartFailed) as excinfo:
        await shell.run(request)
    assert excinfo.value.started is False
    assert metadata.released == [metadata.records[0].id]
    assert not (tmp_path / "private-source").exists()


async def test_workspace_input_lifetime_ends_after_cancelled_process(tmp_path: Path) -> None:
    marker = tmp_path / "running"
    runner = _bwrap_command(tmp_path, f"""
import time, os
assert Path(sys.argv[sys.argv.index("/inputs") - 1]).is_dir()
Path({str(marker)!r}).write_text(str(os.getpid()))
time.sleep(30)
""")
    shell, request, metadata = _input_shell(tmp_path, runner)
    task = asyncio.create_task(shell.run(request))
    try:
        await _wait_for_file(marker)
        assert (tmp_path / "private-source").is_dir()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not _process_alive(int(marker.read_text()))
    assert metadata.released == [metadata.records[0].id]
    assert not (tmp_path / "private-source").exists()


def test_missing_bwrap_fails_closed_with_visible_event(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    events = []
    with caplog.at_level(logging.WARNING):
        with pytest.raises(SandboxUnavailable) as excinfo:
            build_sandbox_runner(
                mode="bwrap",
                env="dev",
                platform="linux",
                bwrap_path=str(tmp_path / "missing-bwrap"),
                observer=events.append,
            )

    assert excinfo.value.code == "SANDBOX_UNAVAILABLE"
    assert excinfo.value.result is None
    assert events and events[-1].kind == "sandbox_unavailable"
    assert events[-1].detail["mode"] == "bwrap"
    assert "sandbox_unavailable" in caplog.text


def test_incompatible_bwrap_version_fails_closed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bwrap = _fake_bwrap(tmp_path / "bwrap", "0.11.0")
    events = []
    with caplog.at_level(logging.WARNING):
        with pytest.raises(SandboxUnavailable) as excinfo:
            build_sandbox_runner(
                mode="bwrap",
                env="dev",
                platform="linux",
                bwrap_path=str(bwrap),
                observer=events.append,
            )

    assert excinfo.value.code == "SANDBOX_UNAVAILABLE"
    assert "0.11.0" in str(excinfo.value)
    assert events and events[-1].kind == "sandbox_unavailable"
    assert "sandbox_unavailable" in caplog.text


def test_supported_bwrap_probe_returns_bwrap_runner(tmp_path: Path) -> None:
    bwrap = _fake_bwrap(tmp_path / "bwrap", "0.13.1")

    probe = probe_bwrap(str(bwrap))
    assert probe.path == str(bwrap)
    assert probe.version == (0, 13, 1)
    assert probe.raw_version == "bubblewrap 0.13.1"

    runner = build_sandbox_runner(
        mode="bwrap", env="dev", platform="linux", bwrap_path=str(bwrap)
    )
    assert isinstance(runner, BwrapRunner)
    assert runner.version == (0, 13, 1)


def test_unknown_sandbox_mode_is_rejected() -> None:
    with pytest.raises(SandboxUnavailable) as excinfo:
        build_sandbox_runner(mode="seatbelt", env="dev", platform="darwin")
    assert excinfo.value.code == "SANDBOX_UNAVAILABLE"


def test_macos_without_explicit_dev_unsafe_is_refused() -> None:
    with pytest.raises(SandboxUnavailable) as excinfo:
        build_sandbox_runner(mode="bwrap", env="dev", platform="darwin")
    assert excinfo.value.code == "SANDBOX_UNAVAILABLE"
    assert "darwin" in str(excinfo.value)


def test_dev_unsafe_mode_is_only_allowed_in_dev() -> None:
    with pytest.raises(SandboxUnavailable) as excinfo:
        build_sandbox_runner(mode="dev-unsafe", env="prod", platform="darwin")
    assert excinfo.value.code == "SANDBOX_UNAVAILABLE"

    with pytest.raises(ValidationError):
        SharedSettings(_env_file=None, env="prod", sandbox_mode="dev-unsafe")


def test_k8s_deploy_manifests_pin_bwrap_and_never_enable_dev_unsafe() -> None:
    """[S-26] 生产/本地 K8s 配置必须显式 bwrap；dev-unsafe 只能由 macOS Dev 显式开启。"""
    root = Path(__file__).resolve().parents[2]
    deploy = root / "deploy/k8s"
    configmap = next(
        doc
        for doc in yaml.safe_load_all((deploy / "base/configmap.yaml").read_text(encoding="utf-8"))
        if isinstance(doc, dict) and doc.get("kind") == "ConfigMap"
    )
    assert configmap["data"].get("SANDBOX_MODE") == "bwrap", (
        "K8s ConfigMap 必须显式 pin SANDBOX_MODE=bwrap（不靠 SharedSettings 默认值）"
    )
    for path in sorted(deploy.rglob("*.yaml")):
        documents = [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]
        values = yaml.safe_dump_all(documents, allow_unicode=True)
        assert "dev-unsafe" not in values, (
            f"{path.relative_to(root)} 不得启用 dev-unsafe（生产配置不能绕过 bwrap）"
        )


async def test_dev_unsafe_requires_policy_flag_and_emits_audit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runner = build_sandbox_runner(mode="dev-unsafe", env="dev", platform="darwin")
    assert isinstance(runner, DevUnsafeRunner)

    with pytest.raises(SandboxUnavailable) as excinfo:
        await runner.run(_spec(tmp_path, policy=_policy(dev_unsafe=False)))
    assert "dev-unsafe" in str(excinfo.value)

    events = []
    explicit_runner = build_sandbox_runner(
        mode="dev-unsafe", env="dev", platform="darwin", observer=events.append
    )
    with caplog.at_level(logging.INFO):
        result = await explicit_runner.run(
            _spec(tmp_path, policy=_policy(dev_unsafe=True))
        )

    assert result.exit_code == 0
    assert result.stdout.strip() == "ok"
    assert any(event.kind == "sandbox_dev_unsafe_execution" for event in events)
    audit = next(event for event in events if event.kind == "sandbox_dev_unsafe_execution")
    assert audit.detail["name"] == "unit-sandbox"
    assert "sandbox_dev_unsafe_execution" in caplog.text


def test_bwrap_argv_is_isolated_and_env_is_allowlisted(tmp_path: Path) -> None:
    spec = _spec(
        tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/root",
            "SKILL_OUTPUT_DIR": "/workspace/outputs/run-1",
            "SKILL_DATA_DIR": "/workspace/data",
            "INTERNAL_SERVICE_TOKEN": "service-token",
            "DATABASE_URL": "postgresql://user:secret@db/muad",
            "REDIS_URL": "redis://cache/0",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "MODEL_API_KEY": "model-secret",
            "CUSTOM_FLAG": "drop-me",
        },
    )

    argv = build_bwrap_argv(spec, "/usr/bin/bwrap")

    assert argv[0] == "/usr/bin/bwrap"
    for flag in (
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--as-pid-1",
        "--share-net",
        "--clearenv",
    ):
        assert flag in argv, f"缺少隔离参数 {flag}: {argv!r}"

    assert _pair_index(argv, "--ro-bind", "/usr", "/usr") >= 0
    assert _pair_index(argv, "--ro-bind-try", "/lib64", "/lib64") >= 0
    assert _pair_index(argv, "--dev", "/dev") >= 0
    assert _pair_index(argv, "--ro-bind", str(spec.package_dir), "/skill") >= 0
    assert _pair_index(argv, "--bind", str(spec.workspace_dir), "/workspace") >= 0
    assert _pair_index(argv, "--chdir", "/workspace") >= 0
    assert _flag_value(argv, "--size") == str(spec.effective_limits.tmpfs_bytes)
    assert _pair_index(argv, "--tmpfs", "/tmp") >= 0

    separator = argv.index("--")
    assert argv[separator + 1 :] == list(spec.command)

    assert "INTERNAL_SERVICE_TOKEN" not in argv
    assert "DATABASE_URL" not in argv
    assert "REDIS_URL" not in argv
    assert "AWS_SECRET_ACCESS_KEY" not in argv
    assert "MODEL_API_KEY" not in argv
    assert "CUSTOM_FLAG" not in argv
    assert _pair_index(argv, "--setenv", "SKILL_OUTPUT_DIR", "/workspace/outputs/run-1") >= 0
    assert _pair_index(argv, "--setenv", "SKILL_DATA_DIR", "/workspace/data") >= 0
    assert _pair_index(argv, "--setenv", "HOME", "/tmp") >= 0

    joined = " ".join(argv)
    for forbidden_target in ("/mnt", "/proc", "/var/run", "/var/lib/docker"):
        assert f"{forbidden_target} {forbidden_target}" not in joined


def test_forbidden_mount_target_and_dangerous_allowlist_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(SandboxUnavailable):
        SandboxMount(source=tmp_path, target="/proc", readonly=True)

    with pytest.raises(SandboxUnavailable):
        SandboxPolicy(env_allowlist=("PATH", "INTERNAL_SERVICE_TOKEN"))


def test_policy_maps_skill_source_to_profile() -> None:
    assert _policy(source="SYSTEM").profile is SandboxProfile.TRUSTED
    assert _policy(source="ADMIN").profile is SandboxProfile.TRUSTED
    assert _policy(source="USER").profile is SandboxProfile.UNTRUSTED
    with pytest.raises(SandboxUnavailable):
        _policy(source="UNKNOWN")


def test_sanitize_env_drops_credentials_but_keeps_skill_context() -> None:
    env = sanitize_env(
        {
            "PATH": "/usr/bin",
            "HOME": "/root",
            "SKILL_OUTPUT_DIR": "/workspace/outputs/run-1",
            "SKILL_INTERNAL_SERVICE_TOKEN": "must-drop",
            "INTERNAL_SERVICE_TOKEN": "must-drop",
            "DATABASE_URL": "must-drop",
            "CUSTOM": "must-drop",
        },
        default_path="/bin",
        home="/tmp",
    )

    assert env["PATH"] == "/usr/bin"
    assert env["HOME"] == "/tmp"
    assert env["SKILL_OUTPUT_DIR"] == "/workspace/outputs/run-1"
    assert "SKILL_INTERNAL_SERVICE_TOKEN" not in env
    assert "INTERNAL_SERVICE_TOKEN" not in env
    assert "DATABASE_URL" not in env
    assert "CUSTOM" not in env


def test_workspace_layout_projects_typed_settings(tmp_path: Path) -> None:
    from muad_agent_core.sandbox.workspace import DAY_SECONDS, MIB

    settings = SharedSettings(
        _env_file=None,
        workspace_root=str(tmp_path / "workspaces"),
        workspace_quota_mib=600,
        workspace_user_quota_mib=700,
        workspace_file_limit=123,
        workspace_data_ttl_days=3,
    )

    layout = workspace_layout_from_settings(settings)

    assert layout.root == tmp_path / "workspaces"
    assert layout.quota_bytes == 600 * MIB
    assert layout.user_quota_bytes == 700 * MIB
    assert layout.file_limit == 123
    assert layout.data_ttl_seconds == 3 * DAY_SECONDS
    assert layout.workspace_dir(tenant_id="t", user_id="u", agent_id="a") == (
        tmp_path / "workspaces" / "t" / "u" / "a"
    )
    assert layout.output_dir(
        tenant_id="t", user_id="u", agent_id="a", execution_id="run-1"
    ) == tmp_path / "workspaces" / "t" / "u" / "a" / "outputs" / "run-1"


def test_workspace_outputs_are_isolated_by_tenant_user_and_agent(tmp_path: Path) -> None:
    """`SKILL_OUTPUT_DIR` 落在 user + Agent workspace 内：换用户/Agent 必换目录。"""
    from muad_agent_core.sandbox.workspace import WorkspaceLayout

    layout = WorkspaceLayout(
        root=tmp_path / "workspaces",
        quota_bytes=1,
        user_quota_bytes=1,
        file_limit=1,
        data_ttl_seconds=1,
    )

    alice_agent_a = layout.output_dir(
        tenant_id="tenant-1", user_id="alice", agent_id="agent-a", execution_id="run-1"
    )
    alice_agent_b = layout.output_dir(
        tenant_id="tenant-1", user_id="alice", agent_id="agent-b", execution_id="run-1"
    )
    bob_agent_a = layout.output_dir(
        tenant_id="tenant-1", user_id="bob", agent_id="agent-a", execution_id="run-1"
    )
    other_tenant = layout.output_dir(
        tenant_id="tenant-2", user_id="alice", agent_id="agent-a", execution_id="run-1"
    )

    assert len({alice_agent_a, alice_agent_b, bob_agent_a, other_tenant}) == 4
    assert alice_agent_a.is_relative_to(
        layout.workspace_dir(tenant_id="tenant-1", user_id="alice", agent_id="agent-a")
    )
    assert bob_agent_a.is_relative_to(
        layout.workspace_dir(tenant_id="tenant-1", user_id="bob", agent_id="agent-a")
    )


async def test_rlimits_are_applied_to_the_child(tmp_path: Path) -> None:
    limits = SandboxLimits(
        tmpfs_bytes=8 * 1024 * 1024,
        address_space_bytes=512 * 1024 * 1024,
        cpu_seconds=30,
        max_processes=4096,
        max_file_bytes=1024 * 1024,
        open_files=64,
    )
    spec = _spec(
        tmp_path,
        policy=_policy(dev_unsafe=True),
        command=(
            sys.executable,
            "-c",
            "import resource\n"
            "print('fsize', resource.getrlimit(resource.RLIMIT_FSIZE))\n"
            "print('nofile', resource.getrlimit(resource.RLIMIT_NOFILE))\n"
            "print('nproc', resource.getrlimit(resource.RLIMIT_NPROC))\n"
            "print('as', resource.getrlimit(resource.RLIMIT_AS))\n",
        ),
        limits=limits,
    )

    result = await DevUnsafeRunner().run(spec)

    assert result.exit_code == 0
    assert "fsize (1048576, 1048576)" in result.stdout
    assert "nofile (64, 64)" in result.stdout
    assert "nproc (4096, 4096)" in result.stdout
    if sys.platform.startswith("linux"):
        # macOS 的内核不接受 RLIMIT_AS（EINVAL）；Linux 上必须真实生效。
        assert "as (536870912, 536870912)" in result.stdout


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_for_file(path: Path, *, timeout_sec: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_sec
    while asyncio.get_running_loop().time() < deadline:
        if path.exists():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"marker 未出现: {path}")


async def test_timeout_reaps_process_group_and_next_run_works(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    marker = workspace / "grandchild.pid"
    script = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    os.fork()\n"
        "    time.sleep(60)\n"
        "    os._exit(0)\n"
        f"open({str(marker)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    spec = _spec(
        tmp_path,
        policy=_policy(dev_unsafe=True),
        command=(sys.executable, "-c", script),
        timeout_sec=1.0,
    )

    with pytest.raises(SandboxTimeout) as excinfo:
        await DevUnsafeRunner().run(spec)

    assert excinfo.value.code == "SANDBOX_TIMEOUT"
    child_pid = int(marker.read_text(encoding="utf-8"))
    # SIGKILL 后内核回收有延迟：有界等待，不是放宽断言（最终仍必须死亡）。
    deadline = time.monotonic() + 5.0
    while _process_alive(child_pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not _process_alive(child_pid), "后台子进程在超时后仍是孤儿"

    again = _spec(
        tmp_path,
        policy=_policy(dev_unsafe=True),
        command=(sys.executable, "-c", "print('after-timeout')"),
    )
    result = await DevUnsafeRunner().run(again)
    assert result.exit_code == 0
    assert result.stdout.strip() == "after-timeout"


@pytest.mark.parametrize("already_done", [True, False])
async def test_wait_exit_propagates_wait_failure(already_done: bool) -> None:
    from muad_agent_core.sandbox import runner

    async def fail_wait() -> int:
        raise RuntimeError("wait failed")

    task = asyncio.create_task(fail_wait())
    if already_done:
        await asyncio.wait((task,))
    with pytest.raises(RuntimeError, match="wait failed"):
        await runner._wait_exit(task, 1)


async def test_proc_fallback_reads_binary_stat_off_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    from muad_agent_core.sandbox import runner

    loop_thread = threading.get_ident()

    def read_stat(path: str, mode: str) -> io.BytesIO:
        assert mode == "rb"
        if path.endswith("/children"):
            raise PermissionError
        assert threading.get_ident() != loop_thread
        if path == "/proc/11/stat":
            return io.BytesIO(b"11 (name) with \xff) S 42 1 2")
        if path == "/proc/12/stat":
            return io.BytesIO(b"12 (other) S 420 1 2")
        raise FileNotFoundError

    monkeypatch.setattr(runner, "open", read_stat, raising=False)
    monkeypatch.setattr(runner.os, "listdir", lambda path: ["self", "11", "12", "13"])
    assert await runner._inner_pid1_children(42) == (11,)


async def test_timeout_does_not_cancel_exit_confirmation() -> None:
    from muad_agent_core.sandbox import runner

    ready = asyncio.Event()

    async def wait() -> int:
        await ready.wait()
        return 0

    task = asyncio.create_task(wait())
    assert not await runner._wait_exit(task, 0)
    ready.set()
    assert await runner._wait_exit(task, 1)


async def test_normal_execution_does_not_read_proc_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muad_agent_core.sandbox import runner as runner_module

    def unexpected_read(_pid: int) -> tuple[int, ...]:
        raise AssertionError("正常退出路径不得读取 /proc children")

    monkeypatch.setattr(runner_module, "_read_proc_children", unexpected_read)
    spec = _spec(tmp_path, command=(sys.executable, "-c", "print('ok')"))

    result = await runner_module._execute(
        spec,
        (sys.executable, "-c", "print('ok')"),
        cwd=None,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        inner_pid1=True,
    )

    assert result.exit_code == 0
    assert result.stdout.strip() == "ok"


async def test_bwrap_termination_falls_back_when_inner_children_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_core.sandbox import runner as runner_module

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        start_new_session=True,
    )
    wait_task = asyncio.create_task(process.wait())

    def fail_read(_pid: int) -> tuple[int, ...]:
        raise OSError("proc unavailable")

    monkeypatch.setattr(runner_module, "_read_proc_children", fail_read)

    await runner_module._terminate(process, wait_task, inner_pid1=True)

    assert process.returncode is not None
    assert not _process_alive(process.pid)


async def test_cancel_reaps_process_group(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    marker = workspace / "cancel-child.pid"
    cancel_event = asyncio.Event()
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(marker)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    spec = _spec(
        tmp_path,
        policy=_policy(dev_unsafe=True),
        command=(sys.executable, "-c", script),
        timeout_sec=30.0,
        cancel_event=cancel_event,
    )
    task = asyncio.create_task(DevUnsafeRunner().run(spec))
    try:
        await _wait_for_file(marker)
        cancel_event.set()
        with pytest.raises(SandboxCancelled) as excinfo:
            await task
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    assert excinfo.value.code == "SANDBOX_CANCELLED"
    assert not _process_alive(int(marker.read_text(encoding="utf-8")))


async def test_dev_unsafe_terminate_kills_term_ignoring_group_child(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    marker = workspace / "child.pid"
    child_code = (
        "import signal,time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    )
    script = (
        "import subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', {child_code!r}], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"open({str(marker)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    spec = _spec(
        tmp_path,
        policy=_policy(dev_unsafe=True),
        command=(sys.executable, "-c", script),
        timeout_sec=0.5,
    )
    try:
        with pytest.raises(SandboxTimeout):
            await DevUnsafeRunner().run(spec)
        child_pid = int(marker.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 5.0
        while _process_alive(child_pid) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not _process_alive(child_pid), "DevUnsafe 终止时遗漏忽略 SIGTERM 的进程组子进程"
    finally:
        if marker.exists():
            child_pid = int(marker.read_text(encoding="utf-8"))
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(child_pid, signal.SIGKILL)
