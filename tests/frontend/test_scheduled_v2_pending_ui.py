"""TASK-028：待处理视图的契约（design frontend §3.6、§3.3 CMP-06）。

真实 esbuild + Node 执行控制器，并核对组件源码契约与词条：
组件按 `kind` 分流、表单真的由 `input_schema` 生成、
提交真的复用幂等键、失败真的保留内容。运行时渲染行为（多 OPEN 并存、键盘焦点、窄屏）
不在本文件的断言范围内，见任务文档 Log 的说明。
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "apps/console-platform/frontend/src/modules/webchat/task-center"
LOCALES = ROOT / "apps/console-platform/frontend/src/locales"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _locale(name: str) -> dict[str, str]:
    return json.loads(_read(LOCALES / f"{name}.json"))


def test_pending_panel_separates_human_from_attention() -> None:
    source = _read(MODULE / "PendingPanel.tsx")
    assert "item.kind === 'HUMAN'" in source
    # NEEDS_ATTENTION 不生成表单：只有 Human 卡片里出现 input_schema。
    human_start = source.index("function HumanCard")
    attention_start = source.index("function AttentionCard")
    human_body = source[human_start:attention_start]
    attention_body = source[attention_start:]
    assert "schemaFields(props.item.input_schema)" in human_body
    assert "input_schema" not in attention_body
    assert "onResume" in attention_body


def test_pending_form_is_schema_driven_and_marks_required_fields() -> None:
    source = _read(MODULE / "PendingPanel.tsx")
    assert "export function schemaFields" in source
    assert "required.has(name)" in source
    assert "aria-invalid" in source and "role=\"alert\"" in source
    # 时间一律经共享格式化器。
    assert "<DateTimeText value={props.item.deadline_at} />" in source


def test_pending_form_falls_back_to_free_text_without_a_schema() -> None:
    """`ask_user` 可以只带问题：没有 input_schema 时必须能输入自由文本回答。"""
    source = _read(MODULE / "PendingPanel.tsx")
    assert "const freeText = fields.length === 0;" in source
    assert "chat.taskCenter.pending.freeText" in source
    assert "if (freeText) fields.push({ name: 'answer', required: true" in source
    zh, en = _locale("zh-CN"), _locale("en-US")
    for key in (
        "chat.taskCenter.pending.freeText",
        "chat.taskCenter.pending.freeTextPlaceholder",
    ):
        assert key in zh and key in en, key
        assert zh[key] != en[key], f"{key} 两侧必须真的本地化"


def _run_controller(tmp_path: Path, script: str) -> None:
    frontend = MODULE.parents[3]
    bundle = tmp_path / "pending.cjs"
    subprocess.run([
        str(frontend / "node_modules/.bin/esbuild"), str(MODULE / "pendingState.ts"),
        "--bundle", "--platform=node", f"--outfile={bundle}",
    ], check=True, cwd=frontend)
    subprocess.run(["node", "-e", _PENDING_SETUP + script + "\n})();"], cwd=tmp_path, check=True)


_PENDING_SETUP = """
const assert = require('node:assert/strict');
const { createPendingController } = require('./pending.cjs');
const page = {items: [{kind:'HUMAN', interaction_id:'one', execution_id:'run'}],
              page:1, page_size:20, total:1};
const receipt = {interaction_id:'one', execution_id:'run', status:'RESOLVED', execution_status:'QUEUED'};
let lists=0, badges=0, keys=[], resolve, reject;
const port = {
  async listPending() {lists++; return page;},
  async getBadges() {badges++; return {pending_human:1, needs_attention:0};},
  respondHuman(_, body, options) {
    keys.push(options.idempotencyKey);
    return new Promise((yes,no) => {resolve=yes; reject=no;});
  }
};
const controller=createPendingController({port});
const snapshot=controller.snapshot;
const answer=(key, text='A') => controller.respond('one',{answer:text},key);
(async () => {
  await controller.load();
"""


def test_pending_controller_reuses_key_without_automatic_retries(tmp_path: Path) -> None:
    _run_controller(tmp_path, """
  let attempt=answer('first');
  reject({code:'TASK_ACCESS_DENIED'});
  await attempt;
  assert.deepEqual(snapshot().submissions.get('one'),{phase:'ERROR',errorCode:'TASK_ACCESS_DENIED'});
  assert.equal(snapshot().items[0].interaction_id,'one');
  assert.deepEqual([lists,badges,keys],[1,1,['first']]);
  attempt=answer('retry');
  reject({code:'TIMEOUT'});
  await attempt;
  attempt=answer('changed','B');
  resolve(receipt);
  await attempt;
  assert.deepEqual([lists,badges,keys],[2,2,['first','first','changed']]);
  assert.deepEqual(snapshot().submissions.get('one'),{phase:'ANSWERED'});
""")


@pytest.mark.parametrize("change", [
    "await controller.setAgentId('two')", "await controller.setKind('HUMAN')",
    "await controller.setPage(2)", "await controller.load()", "controller.dispose()",
    "controller.invalidate()",
])
def test_pending_late_answer_cannot_publish_or_refresh(tmp_path: Path, change: str) -> None:
    _run_controller(tmp_path, """
  const attempt=answer('first');
  """ + change + """;
  const before=[lists,badges];
  resolve(receipt);
  await attempt;
  assert.equal(snapshot().submissions.size,0);
  assert.deepEqual([lists,badges],before);
  await controller.load();
  const next=answer('new-key');
  resolve(receipt);
  await next;
  assert.equal(snapshot().submissions.get('one').phase,'ANSWERED');
  assert.deepEqual([lists,badges],[before[0]+2,before[1]+2]);
""")


def test_pending_rejects_wrong_receipts_and_late_failures(tmp_path: Path) -> None:
    _run_controller(tmp_path, """
  for (const bad of [{interaction_id:'other'}, {execution_id:'other'}, {status:'OPEN'},
                      {execution_status:'WAITING_HUMAN'}]) {
    const attempt=answer('first');
    resolve({...receipt,...bad});
    await attempt;
    assert.deepEqual(snapshot().submissions.get('one'),{phase:'ERROR',errorCode:'UNKNOWN'});
    assert.deepEqual([lists,badges],[1,1]);
  }
  const stale=answer('old');
  const failOld=reject;
  const current=answer('new','B');
  resolve(receipt);
  await current;
  failOld({code:'TASK_ACCESS_DENIED'});
  await stale;
  assert.deepEqual(snapshot().submissions.get('one'),{phase:'ANSWERED'});
  assert.deepEqual([lists,badges],[2,2]);
""")


def test_pending_controller_list_and_badges_fail_independently(tmp_path: Path) -> None:
    _run_controller(tmp_path, """
  port.getBadges=async ()=>{badges++; throw {code:'BADGE_ERROR'};};
  await controller.refresh();
  assert.equal(snapshot().phase,'READY');
  assert.equal(snapshot().badgesErrorCode,'BADGE_ERROR');
  port.listPending=async ()=>{lists++; throw {code:'LIST_ERROR'};};
  port.getBadges=async ()=>{badges++; return {pending_human:2,needs_attention:1};};
  await controller.refresh();
  assert.equal(snapshot().phase,'ERROR');
  assert.equal(snapshot().errorCode,'LIST_ERROR');
  assert.equal(snapshot().items[0].interaction_id,'one');
  assert.equal(snapshot().badgesErrorCode,null);
  assert.equal(snapshot().badges.pending_human,2);
  assert.deepEqual([lists,badges],[3,3]);
""")


_TWO_QUESTIONS = """
  const other={kind:'HUMAN',interaction_id:'two',execution_id:'second'};
  page.items.push(other);
  page.total=2;
  port.getBadges=async () => {badges++; return {pending_human:page.total,needs_attention:0};};
  await controller.load();
  const one=answer('first');
  const firstSuccess=resolve;
  const two=controller.respond('two',{answer:'B'},'second');
  const otherReceipt={...receipt,interaction_id:'two',execution_id:'second'};
"""


def test_independent_answers_keep_other_error_key_and_refresh_counts(tmp_path: Path) -> None:
    _run_controller(tmp_path, _TWO_QUESTIONS + """
  page.items=[other];
  page.total=1;
  firstSuccess(receipt);
  await one;
  reject({code:'TIMEOUT'});
  await two;
  assert.deepEqual([snapshot().total,snapshot().badges.pending_human],[1,1]);
  assert.deepEqual(snapshot().items,[other]);
  assert.deepEqual(snapshot().submissions.get('two'),{phase:'ERROR',errorCode:'TIMEOUT'});
  assert.equal(snapshot().submissions.has('one'),false);
  const retry=controller.respond('two',{answer:'B'},'retry');
  const duplicate=controller.respond('two',{answer:'B'},'double-click');
  assert.equal(keys.length,3);
  await duplicate;
  page.items=[];
  page.total=0;
  resolve(otherReceipt);
  await retry;
  assert.deepEqual(keys,['first','second','second']);
  assert.deepEqual([snapshot().total,snapshot().badges.pending_human],[0,0]);
""")


def test_distinct_successes_share_refresh_and_survive_other_reads(tmp_path: Path) -> None:
    _run_controller(tmp_path, _TWO_QUESTIONS + """
  await controller.refresh();
  page.items=[];
  page.total=0;
  resolve(otherReceipt);
  firstSuccess(receipt);
  await Promise.all([one,two]);
  assert.deepEqual([snapshot().total,snapshot().badges.pending_human],[0,0]);
  assert.deepEqual([lists,badges],[4,4]);
  assert.equal(snapshot().submissions.size,0);
""")


def test_late_refresh_cannot_resurrect_answer_or_hide_other_error(tmp_path: Path) -> None:
    _run_controller(tmp_path, _TWO_QUESTIONS + """
  let staleList,staleBadges;
  port.listPending=() => new Promise(done=>{staleList=done});
  port.getBadges=() => new Promise(done=>{staleBadges=done});
  resolve(otherReceipt);
  await new Promise(done=>setImmediate(done));
  assert.equal(snapshot().submissions.get('one').phase,'SUBMITTING');
  assert.equal(snapshot().submissions.get('two').phase,'ANSWERED');
  port.listPending=async()=>({...page,total:0,items:[]});
  port.getBadges=async()=>({pending_human:0,needs_attention:0});
  firstSuccess(receipt);
  await one;
  staleList(page);
  staleBadges({pending_human:2,needs_attention:0});
  await two;
  assert.deepEqual([snapshot().total,snapshot().badges.pending_human],[0,0]);
  assert.equal(snapshot().submissions.size,0);
""")


def test_pending_locale_keys_exist_in_both_catalogs() -> None:
    zh, en = _locale("zh-CN"), _locale("en-US")
    for key in (
        "chat.taskCenter.pending.entry",
        "chat.taskCenter.pending.empty",
        "chat.taskCenter.pending.submit",
        "chat.taskCenter.pending.required",
        "chat.taskCenter.pending.error.unknown",
    ):
        assert key in zh and key in en, key
        assert zh[key] != en[key], f"{key} 两侧必须真的本地化"


def test_page_routes_the_pending_view_from_the_query_string() -> None:
    source = _read(MODULE / "TaskCenterPage.tsx")
    compact = re.sub(r"\s+", "", source)
    assert "parseTaskCenterQuery(location.search,scheduleId)" in compact, (
        "页面须经统一路由解析器读取 view/taskId，不在组件内重复解析查询串"
    )
    assert "route.pending" in compact
    assert "return()=>pending.invalidate()" in compact
    assert "<PendingPanel" in source
    assert "onOpenPending" in source


def test_no_new_todo_or_notification_surface_was_added() -> None:
    """待处理是任务中心的过滤视图，不是新的待办/通知中心（design 明确排除）。"""
    for path in MODULE.glob("*.tsx"):
        source = _read(path)
        assert not re.search(r"\bTodoList\b|\bNotificationCenter\b", source), path.name


def test_late_list_badges_and_rejection_leave_new_identity_untouched(tmp_path: Path) -> None:
    _run_controller(tmp_path, """
  const attempt=answer('old');
  let resolveList, resolveBadges;
  port.listPending=() => new Promise(yes => {resolveList=yes;});
  port.getBadges=() => new Promise(yes => {resolveBadges=yes;});
  const stale=controller.refresh();
  port.listPending=async () => ({...page,items:[],total:0});
  port.getBadges=async () => ({pending_human:0,needs_attention:3});
  await controller.setAgentId('second');
  resolveList(page);
  resolveBadges({pending_human:10,needs_attention:10});
  reject({code:'TASK_ACCESS_DENIED'});
  await Promise.all([stale,attempt]);
  assert.equal(snapshot().agentId,'second');
  assert.equal(snapshot().total,0);
  assert.deepEqual(snapshot().badges,{pending_human:0,needs_attention:3});
  assert.equal(snapshot().submissions.size,0);
""")
