"""Bubblewrap 探针与 argv 构造。"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, replace

from muad_logging import get_logger

from .runner import _execute, _require_directory
from .spec import (
    SANDBOX_DEFAULT_PATH,
    WORKSPACE_INPUT_MOUNT,
    SandboxError,
    SandboxMount,
    SandboxResult,
    SandboxSpec,
    SandboxUnavailable,
    sanitize_env,
)

logger = get_logger("muad_agent_core.sandbox")

MIN_BWRAP_VERSION: tuple[int, int, int] = (0, 13, 1)
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
#: bwrap 在创建/派生命令前的自身失败；只有这些窄模式按“未启动”处理。
_START_FAILURE_PREFIXES = (
    "bwrap: Can't fork for pid ",
    "bwrap: Can't clone",
    "bwrap: Creating new namespace failed",
    "bwrap: No permissions to create new namespace",
)
_PROBE_TIMEOUT_SEC = 5.0


@dataclass(frozen=True, slots=True)
class BwrapProbe:
    path: str
    version: tuple[int, int, int]
    raw_version: str


def probe_bwrap(
    bwrap_path: str | None = None,
    *,
    min_version: tuple[int, int, int] = MIN_BWRAP_VERSION,
) -> BwrapProbe:
    """真实执行 ``bwrap --version``；缺失/超时/版本不兼容一律 SANDBOX_UNAVAILABLE。"""
    path = bwrap_path or shutil.which("bwrap")
    if not path:
        raise SandboxUnavailable("bwrap executable not found; refusing to fall back to host execution")
    try:
        completed = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxUnavailable(f"bwrap probe failed: {exc}") from exc
    output = (completed.stdout or completed.stderr or "").strip()
    if completed.returncode != 0:
        raise SandboxUnavailable(f"bwrap probe failed with exit {completed.returncode}: {output[:200]}")
    match = _VERSION_RE.search(output)
    if match is None:
        raise SandboxUnavailable(f"bwrap version is not recognized: {output[:200]!r}")
    version = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    if version < min_version:
        minimum = ".".join(str(part) for part in min_version)
        raise SandboxUnavailable(f"bwrap {output!r} is older than required {minimum}; refusing to fall back")
    return BwrapProbe(path=str(path), version=version, raw_version=output)


def build_bwrap_argv(spec: SandboxSpec, bwrap_path: str) -> list[str]:
    """把受校验的 SandboxSpec 编译成 bwrap argv（服务端生成，模型不可传）。"""
    policy = spec.policy
    limits = spec.effective_limits
    env = sanitize_env(
        spec.env,
        default_path=SANDBOX_DEFAULT_PATH,
        home="/tmp",
        extra_keys=policy.env_inject,
    )

    argv = [bwrap_path, "--unshare-all", "--die-with-parent", "--new-session", "--as-pid-1"]
    if policy.network:
        argv.append("--share-net")
    argv.append("--clearenv")
    for key, value in env.items():
        argv.extend(("--setenv", key, value))

    for mount in policy.system_mounts:
        argv.extend(_mount_args(mount))
    argv.extend(("--dev", "/dev"))
    argv.extend(("--size", str(limits.tmpfs_bytes), "--tmpfs", "/tmp"))

    if spec.package_dir is not None:
        argv.extend(("--ro-bind", str(spec.package_dir), "/skill"))
    argv.extend(("--bind", str(spec.workspace_dir), "/workspace"))
    for entry in spec.hidden_workspace_entries:
        argv.extend(("--tmpfs", f"/workspace/{entry}"))
    for mount in spec.mounts:
        argv.extend(_mount_args(mount))

    argv.extend(("--chdir", spec.cwd))
    argv.append("--")
    argv.extend(spec.command)
    return argv


def _mount_args(mount: SandboxMount) -> list[str]:
    if mount.readonly:
        flag = "--ro-bind-try" if mount.optional else "--ro-bind"
    else:
        flag = "--bind-try" if mount.optional else "--bind"
    return [flag, str(mount.source), mount.target]


class BwrapRunner:
    name = "bwrap"

    def __init__(self, probe: BwrapProbe, *, observer: object | None = None) -> None:
        if probe.version < MIN_BWRAP_VERSION:
            raise SandboxUnavailable(f"bwrap {probe.raw_version!r} is not supported")
        self._probe = probe
        self._observer = observer

    @property
    def version(self) -> tuple[int, int, int]:
        return self._probe.version

    @property
    def bwrap_path(self) -> str:
        return self._probe.path

    async def run(self, spec: SandboxSpec) -> SandboxResult:
        _require_directory(spec.workspace_dir, "workspace")
        if spec.package_dir is not None:
            _require_directory(spec.package_dir, "package")
        argv = build_bwrap_argv(spec, self._probe.path)
        # bwrap itself only needs a minimal env; --clearenv handles the sandboxed child.
        env = {"PATH": SANDBOX_DEFAULT_PATH, "HOME": "/tmp"}
        try:
            result = await _execute(spec, argv, cwd=None, env=env, inner_pid1=True)
        except SandboxError as exc:
            if exc.result is not None:
                exc.result = _redact_mount_sources(spec, exc.result)
            raise
        result = _redact_mount_sources(spec, result)
        if _start_failed(result):
            head = result.stderr.lstrip().splitlines()[0][:300]
            logger.warning(
                "sandbox_start_failed name=%s exit_code=%s stderr_head=%s",
                spec.name,
                result.exit_code,
                head,
            )
            return replace(result, start_failed=True)
        if result.exit_code not in (None, 0) and result.stderr.lstrip().startswith("bwrap:"):
            head = result.stderr.lstrip().splitlines()[0][:300]
            logger.warning(
                "sandbox_start_unconfirmed name=%s exit_code=%s stderr_head=%s",
                spec.name,
                result.exit_code,
                head,
            )
        return result


def _redact_mount_sources(spec: SandboxSpec, result: SandboxResult) -> SandboxResult:
    """bwrap 的挂载诊断含宿主路径，须在截取日志首行及返回工具结果之前替换。"""
    if not any(mount.target == WORKSPACE_INPUT_MOUNT for mount in spec.mounts):
        return result
    sources = {str(mount.source): mount.target for mount in spec.mounts}
    sources[str(spec.workspace_dir)] = "/workspace"
    stdout, stderr = result.stdout, result.stderr
    for source in sorted(sources, key=len, reverse=True):
        stdout = stdout.replace(source, sources[source])
        stderr = stderr.replace(source, sources[source])
    return replace(result, stdout=stdout, stderr=stderr)


def _start_failed(result: SandboxResult) -> bool:
    """bwrap 自身在创建/派生命令前失败；其他非零退出仍按执行结果处理。

    识别依赖 bwrap 与子进程共用的 stderr 首行前缀；子进程理论上可伪造。
    产品接受该启发式（启动类失败应重试），因此不为此引入 status FD。
    """
    if result.exit_code in (None, 0):
        return False
    first = result.stderr.lstrip().splitlines()
    return bool(first) and first[0].startswith(_START_FAILURE_PREFIXES)


__all__ = [
    "BwrapProbe",
    "BwrapRunner",
    "MIN_BWRAP_VERSION",
    "build_bwrap_argv",
    "probe_bwrap",
]
