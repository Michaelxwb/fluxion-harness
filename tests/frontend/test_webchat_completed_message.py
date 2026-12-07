"""完成消息（`message.completed`）的前端契约：普通消息追加、去重、重置流式正文。

真实边界：真实共享流解析/收集器（`src/api/stream.ts`）与真实 Run 状态纯函数
（`modules/webchat/runState.ts`），经仓库内真实 esbuild 打包、由真实 node 执行。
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
SRC = FRONTEND / "src"
MODULE = SRC / "modules/webchat"
STREAM_TS = SRC / "api/stream.ts"
RUN_STATE_TS = MODULE / "runState.ts"

ESBUILD = FRONTEND / "node_modules/.bin/esbuild"
NODE = shutil.which("node")

RUN_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"

ENTRY = """export {{ createReplyStreamCollector }} from '{stream}';
export {{ mergeCompletedMessages, mergeMessages }} from '{run_state}';
"""

HARNESS_JS = r"""
import { createReplyStreamCollector, mergeCompletedMessages, mergeMessages } from './bundle.mjs';

const RUN_ID = '__RUN_ID__';
const frame = (seq, type, data) => ({
  cursor: seq,
  event: type,
  data: JSON.stringify({ type, seq, event_id: `event-${seq}`, data })
});
const message = (seq, overrides = {}) => ({
  event_id: `message-${seq}`,
  seq,
  run_id: RUN_ID,
  role: 'ASSISTANT',
  text: `正文 ${seq}`,
  attachments: [],
  created_at: '2026-12-05T00:00:00Z',
  ...overrides
});
const history = (seq, role) => ({ ...message(seq), role });

const collector = createReplyStreamCollector({ runId: RUN_ID });
const firstDelta = collector.apply(frame(1, 'message.delta', { text: '旧正文', reply_generation: 0 }));
const completed = collector.apply(frame(2, 'message.completed', message(2)));
const afterCompleted = collector.state();
const duplicate = collector.apply(frame(2, 'message.completed', message(2)));
const nextDelta = collector.apply(frame(3, 'message.delta', { text: '新正文', reply_generation: 0 }));
const afterNext = collector.state();

let malformed = null;
try {
  createReplyStreamCollector({ runId: RUN_ID }).apply(
    frame(1, 'message.completed', message(1, { role: 'USER' }))
  );
} catch (error) {
  malformed = error.code;
}

const deduped = mergeCompletedMessages([message(2)], message(2));
const appended = mergeCompletedMessages([message(2)], message(3));
const merged = mergeMessages(
  [history(1, 'USER'), history(3, 'ASSISTANT')],
  [message(2), message(3)]
);

console.log(JSON.stringify({
  firstDelta: firstDelta.kind,
  completed: { kind: completed.kind, resetReply: completed.resetReply, data: completed.data },
  afterCompleted,
  duplicate: duplicate.kind,
  nextDelta: nextDelta.kind,
  afterNext,
  malformed,
  deduped: deduped.length,
  appended: appended.length,
  merged: merged.map((item) => [item.seq, item.role])
}));
"""


def _toolchain_problem() -> str | None:
    if NODE is None:
        return "node 不在 PATH（本用例需要真实执行前端编译产物）"
    if not ESBUILD.exists():
        return f"缺少 {ESBUILD}；先跑 npm --prefix apps/console-platform/frontend ci 再执行本用例"
    return None


@pytest.fixture(scope="module")
def completed_message(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    problem = _toolchain_problem()
    if problem is not None:
        pytest.skip(problem)
    tmp_path = tmp_path_factory.mktemp("completed-message")
    entry = tmp_path / "entry.ts"
    entry.write_text(
        ENTRY.format(stream=STREAM_TS, run_state=RUN_STATE_TS), encoding="utf-8"
    )
    completed = subprocess.run(
        [
            str(ESBUILD),
            str(entry),
            "--bundle",
            "--format=esm",
            "--platform=node",
            f"--outfile={tmp_path / 'bundle.mjs'}",
            "--log-level=warning",
            "--banner:js=import { createRequire as __cr } from 'module'; "
            "const require = __cr(import.meta.url); "
            "globalThis.localStorage = { getItem: () => null, setItem: () => {}, "
            "removeItem: () => {} };",
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, f"esbuild 转译失败：{completed.stderr}"
    (tmp_path / "harness.mjs").write_text(
        HARNESS_JS.replace("__RUN_ID__", RUN_ID), encoding="utf-8"
    )
    completed = subprocess.run(
        [str(NODE), str(tmp_path / "harness.mjs")],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert completed.returncode == 0, f"node 执行失败：{completed.stderr}"
    return json.loads(completed.stdout)


def test_completed_message_is_a_new_bubble_and_resets_the_stream(
    completed_message: dict[str, Any],
) -> None:
    assert completed_message["firstDelta"] == "delta"
    assert completed_message["completed"]["kind"] == "completed-message"
    assert completed_message["completed"]["resetReply"] is True
    assert completed_message["completed"]["data"]["text"] == "正文 2"
    assert completed_message["completed"]["data"]["role"] == "ASSISTANT"
    assert completed_message["afterCompleted"]["text"] == ""
    assert completed_message["afterCompleted"]["replyGeneration"] is None
    assert completed_message["afterNext"]["text"] == "新正文", "后续增量从新气泡开始"


def test_duplicate_completed_seq_is_ignored(completed_message: dict[str, Any]) -> None:
    assert completed_message["duplicate"] == "ignored"


def test_completed_message_must_be_an_assistant_message(
    completed_message: dict[str, Any],
) -> None:
    assert completed_message["malformed"] == "MALFORMED_FRAME"


def test_completed_messages_dedupe_by_run_and_seq(completed_message: dict[str, Any]) -> None:
    assert completed_message["deduped"] == 1
    assert completed_message["appended"] == 2


def test_history_and_completed_messages_merge_once_in_seq_order(
    completed_message: dict[str, Any],
) -> None:
    assert completed_message["merged"] == [[1, "USER"], [2, "ASSISTANT"], [3, "ASSISTANT"]]
