"""固定工具缺失和子进程失败的边界，正常编译与渲染由各消费模块验证。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from traceback import format_exception
from unittest.mock import patch

import pytest

from tests.frontend import toolchain


@pytest.mark.contract
@pytest.mark.parametrize("short", [False, True])
def test_missing_node_takes_priority_over_missing_esbuild(
    short: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "esbuild"
    monkeypatch.setattr(toolchain, "ESBUILD", binary)
    monkeypatch.setattr(toolchain, "NODE", None)
    expected = "缺少 node" if short else "node 不在 PATH（本用例需要真实执行前端编译产物）"
    assert toolchain.toolchain_problem(short=short) == expected
    monkeypatch.setattr(toolchain, "NODE", "node")
    suffix = "" if short else " 再执行本用例"
    assert toolchain.toolchain_problem(short=short) == (
        f"缺少 {binary}；先跑 npm --prefix apps/console-platform/frontend ci{suffix}"
    )
    binary.touch()
    assert toolchain.toolchain_problem(short=short) is None


@pytest.mark.contract
def test_failed_bundle_reuses_only_the_local_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    frontend = tmp_path / "frontend"
    dependencies = frontend / "node_modules"
    dependencies.mkdir(parents=True)
    monkeypatch.setattr(toolchain, "FRONTEND", frontend)
    failed = subprocess.CompletedProcess(["esbuild"], 8, "", "hidden source")
    entry = tmp_path / "entry.ts"
    link = tmp_path / "node_modules"
    with patch.object(subprocess, "run", return_value=failed):
        for name in ("first.mjs", "second.mjs"):
            with pytest.raises(AssertionError, match=r"entry\.ts, exit=8") as error:
                toolchain.bundle(tmp_path, entry, name)
            assert "hidden source" not in str(error.value)
            assert link.is_symlink() and link.samefile(dependencies)
    link.unlink()
    assert dependencies.is_dir()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("code", "stdout", "expected"),
    [
        (23, "敏感输出", AssertionError),
        (0, "敏感输出", json.JSONDecodeError),
        (0, '["敏感输出"]', AssertionError),
    ],
)
def test_node_failure_contains_only_redacted_diagnostics(
    code: int, stdout: str, expected: type[Exception]
) -> None:
    result = subprocess.CompletedProcess(["node"], code, stdout, "敏感日志")
    with patch.object(subprocess, "run", return_value=result), pytest.raises(expected) as error:
        toolchain.run_harness(Path("example"))
    report = "".join(format_exception(error.value))
    assert f"exit={code}, stdout={len(stdout.encode())}B, stderr=12B, stderr_sha256=" in report
    assert "敏感输出" not in report and result.stderr not in report
