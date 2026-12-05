"""WebChat 的 `/stop` 文本命令复用既有停止按钮，而不是另加第二个停止入口。

真实边界：真实 `modules/webchat/stopCommand.ts` 经仓库内真实 esbuild 打成 ESM 编译产物、
由真实 node 执行；`ChatPage.tsx` 只做源码接线契约（真实点击/确认留浏览器 E2E）。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "apps/console-platform/frontend"
MODULE = FRONTEND / "src" / "modules" / "webchat"
STOP_COMMAND_TS = MODULE / "stopCommand.ts"
CHAT_PAGE_TSX = MODULE / "ChatPage.tsx"

ESBUILD = FRONTEND / "node_modules/.bin/esbuild"
NODE = shutil.which("node")

ENTRY = "export { composerPrimaryAction, isStopCommand, STOP_COMMAND } from '__STOP__';\n"

HARNESS = r"""
const mod = await import('./stop.mjs');
const action = (text, runActive) => mod.composerPrimaryAction({ text, runActive });
console.log(JSON.stringify({
  command: mod.STOP_COMMAND,
  exact: mod.isStopCommand('/stop'),
  padded: mod.isStopCommand('  /stop  '),
  caseSensitive: mod.isStopCommand('/STOP'),
  withText: mod.isStopCommand('/stop now'),
  active: action('/stop', true),
  inactive: action('/stop', false),
  otherText: action('/stop now', true),
  empty: action('', true)
}));
"""


def _toolchain_problem() -> str | None:
    if NODE is None:
        return "缺少 node"
    if not ESBUILD.exists():
        return f"缺少 {ESBUILD}；先跑 npm --prefix apps/console-platform/frontend ci"
    return None


@pytest.fixture(scope="module")
def stop_command(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    problem = _toolchain_problem()
    if problem is not None:
        pytest.skip(problem)
    tmp_path = tmp_path_factory.mktemp("stop-command")
    entry = tmp_path / "entry.ts"
    entry.write_text(ENTRY.replace("__STOP__", str(STOP_COMMAND_TS)), encoding="utf-8")
    bundled = subprocess.run(
        [
            str(ESBUILD),
            str(entry),
            "--bundle",
            "--format=esm",
            "--platform=node",
            f"--outfile={tmp_path / 'stop.mjs'}",
            "--log-level=warning",
        ],
        capture_output=True,
        text=True,
    )
    assert bundled.returncode == 0, f"esbuild 转译失败：{bundled.stderr}"
    (tmp_path / "harness.mjs").write_text(HARNESS, encoding="utf-8")
    completed = subprocess.run(
        [str(NODE), str(tmp_path / "harness.mjs")],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert completed.returncode == 0, f"node 执行失败：{completed.stderr}"
    return json.loads(completed.stdout)


def test_stop_command_is_exact_and_only_wins_while_a_run_is_active(
    stop_command: dict[str, Any],
) -> None:
    assert stop_command["command"] == "/stop"
    assert stop_command["exact"] is True
    assert stop_command["padded"] is True
    assert stop_command["caseSensitive"] is False
    assert stop_command["withText"] is False
    assert stop_command["active"] == "STOP"
    assert stop_command["inactive"] == "SEND", "没有活跃 Run 时按普通消息发送"
    assert stop_command["otherText"] == "SEND"
    assert stop_command["empty"] == "SEND"


def test_chat_page_wires_the_command_to_the_existing_stop_action() -> None:
    source = CHAT_PAGE_TSX.read_text(encoding="utf-8")

    assert "composerPrimaryAction" in source
    assert "handleStop()" in source
    assert "onSend={props.onSend}" not in source, "/stop 必须先经过停止分流"
    assert "chat-composer-stop" in source or "RunStopRegion" in source, "停止仍走既有组件"
