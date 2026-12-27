"""统一轻提示（Tips）：位置/时长/去重只在这里定义一次。"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any

import pytest

from tests.frontend.toolchain import FRONTEND, NODE, bundle, toolchain_problem

TIPS_TS = FRONTEND / "src/components/common/Tips.ts"
APP_CSS = FRONTEND / "src/styles/app.css"


@pytest.fixture(scope="module")
def tips(tmp_path_factory: pytest.TempPathFactory) -> list[dict[str, Any]]:
    if (problem := toolchain_problem()) is not None:
        pytest.skip(problem)
    tmp_path = tmp_path_factory.mktemp("common-tips")
    (tmp_path / "semi-stub.mjs").write_text(
        """const record = (kind, options) => {
  globalThis.__tips.push({ kind, ...options });
};
export const Toast = {
  success: (options) => record('success', options),
  error: (options) => record('error', options),
  warning: (options) => record('warning', options),
  info: (options) => record('info', options)
};
""",
        encoding="utf-8",
    )
    entry = tmp_path / "tips.entry.ts"
    entry.write_text(f"export * from '{TIPS_TS}';", encoding="utf-8")
    bundle(
        tmp_path,
        entry,
        "tips.mjs",
        aliases=(f"--alias:@douyinfe/semi-ui={tmp_path / 'semi-stub.mjs'}",),
    )
    (tmp_path / "harness.mjs").write_text(
        r"""
globalThis.__tips = [];
const { Tips, resetTipsDedupe } = await import('./tips.mjs');
Tips.success('ok');
Tips.error('bad', { dedupeKey: 'same-key' });
Tips.error('duplicate', { dedupeKey: 'same-key' });
resetTipsDedupe();
Tips.warning('after-reset', { dedupeKey: 'same-key' });
console.log(JSON.stringify(globalThis.__tips));
""",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [str(NODE), str(tmp_path / "harness.mjs")],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=None,
    )
    assert completed.returncode == 0, f"node 执行失败：{completed.stderr}"
    return json.loads(completed.stdout)


def test_tips_unifies_position_duration_and_dedupes(tips: list[dict[str, Any]]) -> None:
    assert [item["kind"] for item in tips] == ["success", "error", "warning"], (
        "同 dedupeKey 的重复提示必须被抑制；reset 后可再次展示"
    )
    for item in tips:
        assert item["duration"] == 3
        assert item["top"] == 24
        assert "bottom" not in item
        assert "right" not in item
    assert [item["content"] for item in tips] == ["ok", "bad", "after-reset"]


def test_tips_keep_semi_default_top_centered_layout() -> None:
    """Semi Toast 容器默认「顶部居中、height:0」，位置只由 Tips 传入的 top 决定。

    不要再写 `body .semi-toast-wrapper` 覆盖把容器改成右下角；所有页面共用同一套
    顶部居中规则。
    """
    css = APP_CSS.read_text(encoding="utf-8")
    assert re.search(r"body \.semi-toast-wrapper\s*\{", css) is None
