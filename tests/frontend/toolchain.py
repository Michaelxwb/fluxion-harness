"""Console 前端契约测试共用本仓工具链，调用方决定何时跳过和注入哪些替身。"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "apps/console-platform/frontend"
SRC = FRONTEND / "src"
ESBUILD = FRONTEND / "node_modules/.bin/esbuild"
NODE = shutil.which("node")
NODE_BANNER = (
    "--banner:js=import { createRequire as __cr } from 'module'; const require = __cr(import.meta.url);"
)
PANEL_EXTERNALS = ("react", "react-i18next", "@douyinfe/semi-ui", "@douyinfe/semi-icons")
_TSX_EXTERNALS = (
    "react",
    "react-dom",
    "react-i18next",
    "react-router-dom",
    "@douyinfe/semi-ui",
    "@douyinfe/semi-ui/lib/es/form",
    "@douyinfe/semi-icons",
)


def toolchain_problem(*, short: bool = False) -> str | None:
    if NODE is None:
        return "缺少 node" if short else "node 不在 PATH（本用例需要真实执行前端编译产物）"
    if not ESBUILD.exists():
        reason = f"缺少 {ESBUILD}；先跑 npm --prefix apps/console-platform/frontend ci"
        return reason if short else f"{reason} 再执行本用例"
    return None


def _diagnostics(completed: subprocess.CompletedProcess[str]) -> str:
    """子进程输出可能含源码和测试凭据，失败仅记录字节数和指纹。"""
    stderr = completed.stderr.encode()
    return (
        f"exit={completed.returncode}, stdout={len(completed.stdout.encode())}B, "
        f"stderr={len(stderr)}B, stderr_sha256={hashlib.sha256(stderr).hexdigest()[:16]}"
    )


def build_esm(entry: Path, *options: str, failure: str = "esbuild 转译失败") -> None:
    completed = subprocess.run(
        [str(ESBUILD), str(entry), "--bundle", "--format=esm", *options],
        capture_output=True,
        text=True,
    )
    if completed.returncode:
        raise AssertionError(f"{failure} ({entry.name}, {_diagnostics(completed)})")


def bundle(tmp_path: Path, entry: Path, outfile: str, *, aliases: tuple[str, ...] = ()) -> Path:
    """Node 下加载真实依赖，多个入口共用同一个临时目录的链接。"""
    node_modules = tmp_path / "node_modules"
    if not node_modules.exists():
        node_modules.symlink_to(FRONTEND / "node_modules", target_is_directory=True)
    target = tmp_path / outfile
    build_esm(entry, "--platform=node", f"--outfile={target}", "--log-level=warning", NODE_BANNER, *aliases)
    return target


def bundle_with_semi_stub(tmp_path: Path, outfile: str, *, aliases: tuple[str, ...] = ()) -> None:
    """浏览器目标由各用例提供 entry.ts 与 Semi 替身，保留原别名顺序。"""
    build_esm(
        tmp_path / "entry.ts",
        f"--outfile={tmp_path / outfile}",
        *aliases,
        f"--alias:@douyinfe/semi-ui={tmp_path / 'semi-stub.mjs'}",
    )


def compile_tsx(
    source: Path,
    outfile: Path,
    *,
    externals: tuple[str, ...] = _TSX_EXTERNALS,
    failure: str = "编译失败",
) -> str:
    """只外部化指定的界面依赖，保留模块和服务的真实编译产物。"""
    build_esm(
        source,
        "--loader:.tsx=tsx",
        f"--outfile={outfile}",
        *(f"--external:{name}" for name in externals),
        failure=failure,
    )
    return outfile.read_text(encoding="utf-8")


def run_harness(tmp_path: Path) -> dict[str, object]:
    """仅用于默认环境下输出单个 JSON 对象的 harness.mjs。"""
    completed = subprocess.run(
        [str(NODE), str(tmp_path / "harness.mjs")],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    if completed.returncode:
        raise AssertionError(f"node 执行失败 ({_diagnostics(completed)})")
    try:
        observed: object = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        error.add_note(_diagnostics(completed))
        raise
    if not isinstance(observed, dict):
        raise AssertionError(f"驱动必须输出一个 JSON 对象 ({_diagnostics(completed)})")
    return observed
