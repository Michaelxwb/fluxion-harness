"""Task/Schedule 深链：**发出方 ↔ 接收方**的键名配对契约。

跨页定位统一落到列表页并携带 camelCase 查询参数（口径见 `AuditDetailSideSheet.handleOpenRelated`
的注释）。这类链路的失效方式是**静默**的：发出方改了键名、接收方没跟上，页面照常渲染，
只是打开了一个无关的空列表——`docs/issues/2026-10-03-audit-run-link.md` 就是这么发生的，
而当时的 e2e 只断言 URL 变了、不断言记录打开了。

本契约把两侧的键钉在一起，键名一改就红。

**已知未闭环**：`AuditDetailSideSheet` 还发出 `runId`，但 Console 没有 Run 承载页
（issue 里明确「具体承载页面待设计确认」），故不在下方配对内。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "apps/console-platform/frontend/src"

TASK_PAGE = SRC / "modules/task-schedule/TaskPage.tsx"
SCHEDULE_PAGE = SRC / "modules/task-schedule/SchedulePage.tsx"
TASK_DETAIL = SRC / "modules/task-schedule/TaskBasicDetails.tsx"
SCHEDULE_DETAIL = SRC / "modules/task-schedule/ScheduleDetailSideSheet.tsx"
ENTITY_NAME = SRC / "modules/task-schedule/EntityNameText.tsx"
COPYABLE_TEXT = SRC / "components/common/CopyableText.tsx"
AUDIT_DETAIL = SRC / "modules/audit-observability/components/AuditDetailSideSheet.tsx"

#: (发出方文件, 发出的字面量, 目标页, 接收方必须读取的键)
#: 概览页曾是深链发出方（列表条目 → /tasks?taskId=）；v2 指标化改造移除列表后不再发出，
#: 深链入口收敛到运行审计详情与定时任务详情。
DEEP_LINKS = (
    (SCHEDULE_DETAIL, "/tasks?scheduleId=", TASK_PAGE, "scheduleId"),
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_every_emitted_deep_link_is_consumed_by_its_target_page() -> None:
    for producer, literal, consumer, key in DEEP_LINKS:
        emitted = _read(producer)
        assert literal in emitted, f"{producer.name} 不再发出 {literal}（配对本表需同步更新）"
        read_back = _read(consumer)
        assert f"searchParams.get('{key}')" in read_back, (
            f"{consumer.name} 没读取 {key}：{producer.name} 发出的 {literal} 会静默退化成空列表"
        )


def test_audit_relation_task_link_is_consumed() -> None:
    """审计「关联 Task」的键由 `relation` 拼出，静态字面量匹配不到，单独钉。"""
    audit = _read(AUDIT_DETAIL)
    assert "navigate(`/tasks?taskId=${id}`)" in audit
    assert "'run' | 'task'" in audit
    assert "searchParams.get('taskId')" in _read(TASK_PAGE)


def test_deep_linked_schedule_filter_is_clearly_removable() -> None:
    """深链进来的 schedule 过滤必须看得见也去得掉，否则用户被困在一个隐式筛选里。"""
    task_page = _read(TASK_PAGE)
    assert 'data-testid="task-filter-schedule"' in task_page
    assert "setFilter({ schedule_id: undefined })" in task_page


def test_task_detail_links_back_to_schedule_only_for_scheduled_triggers() -> None:
    """反向链接只在定时触发的任务上出现；展示组件不自行导航，由页面接线。"""
    detail = _read(TASK_DETAIL)
    assert "detail.trigger_type === 'SCHEDULED' && detail.schedule_id" in detail
    assert 'testId="task-detail-schedule"' in detail
    assert "onOpenSchedule" in detail
    assert "useNavigate" not in detail, "详情组件只回调，不自行导航"


def test_task_detail_source_run_link_uses_short_id() -> None:
    """来源 Run 链接与列表「关联对象」/审计详情同口径只展示短 id；完整值在运行详情标题复制面。"""
    detail = _read(TASK_DETAIL)
    assert "shortId(id)" in detail, "来源 Run 须取短 id"
    assert "slice(0, 8)" in detail, "短 id 口径 = 前 8 位"


def test_task_page_mounts_the_schedule_sheet_for_the_reverse_link() -> None:
    task_page = _read(TASK_PAGE)
    assert "<ScheduleDetailSideSheet" in task_page
    assert "onOpenSchedule={(scheduleId) => setDetailScheduleId(scheduleId)}" in task_page


def test_task_filters_are_forwarded_to_the_list_request() -> None:
    """§11.3 要求的 Agent/执行用户/Skill/时间筛选必须真的进查询参数，而不只是画个控件。"""
    task_page = _read(TASK_PAGE)
    for field in ("agent_id", "actor_user_id", "skill_id", "start_time", "end_time"):
        assert f"{field}:" in task_page, field
    for testid in (
        "task-filter-agent",
        "task-filter-actor",
        "task-filter-skill",
        "task-filter-create",
        "task-filter-deadline",
        "task-reset",
    ):
        assert (
            f'data-testid="{testid}"' in task_page or f'testId="{testid}"' in task_page
        ), testid


def test_picker_options_are_loaded_lazily_not_on_page_load() -> None:
    """下拉可选项首次展开才取：进页面就抓会多发三个请求，端点不可用时还会连弹错误。"""
    for path in (TASK_PAGE, SCHEDULE_PAGE):
        source = _read(path)
        assert "{...agentPicker}" in source and "{...actorPicker}" in source
        assert "listAgentsForPicker({ errorTip: 'always' }, query)" in source
        assert "listUsers(query," in source
    assert "{...skillPicker}" in _read(TASK_PAGE) and "listSkills(query," in _read(TASK_PAGE)


_PICKER_SCENARIO = """
const assert = require('node:assert/strict');
const {createPicker} = require('./picker.cjs');
const requests = [];
let state, timer;
global.setTimeout = callback => (timer = callback);
global.clearTimeout = () => { timer = undefined; };
const load = q => new Promise((resolve, reject) => requests.push({...q, resolve, reject}));
const picker = createPicker(load, s => { state = s; });
const scroll = () => picker.onListScroll({currentTarget:{scrollTop:10,clientHeight:40,scrollHeight:50}});
const row = i => ({id:String(i),display_name:'User '+i,user_code:'u'+i});
const open = picker.onDropdownVisibleChange;
const tick = () => new Promise(setImmediate);
(async () => {
  assert.equal(requests.length,0);
  open(true); open(true); scroll();
  assert.equal(requests.length,1);
  picker.onSearch('u'); picker.onSearch(' u101 '); timer();
  const latest = requests[1];
  assert.equal(latest.keyword,'u101');
  latest.resolve({...latest,items:[row(101)],total:1});
  requests[0].resolve({...requests[0],items:[row(1)],total:1});
  await tick();
  assert.deepEqual(state.optionList,[{value:'101',label:'User 101 (u101)'}]);
  scroll();
  assert.equal(requests.length,2);
  open(false);
  assert.deepEqual(state.optionList,[]);
  open(true);
  requests[2].reject(new Error('offline'));
  await tick();
  assert.equal(state.loading,false);
  assert.equal(state.failed,true);
  open(false); open(true);
  for (let i=3; i<requests.length; i++) {
    const q = requests[i];
    assert.equal(q.page,i-2);
    const offset = (q.page-1)*q.page_size;
    assert.ok(offset < 101);
    const items = Array.from({length:Math.min(q.page_size,101-offset)}, (_,i) => row(offset+i+1));
    q.resolve({...q,items,total:101});
    await tick();
    scroll(); scroll();
  }
  assert.equal(state.optionList.length,101);
  assert.equal(state.failed,false);
  assert.equal(state.optionList.at(-1).value,'101');
  picker.onSearch('unused'); open(false);
  assert.equal(timer,undefined);
})();
"""


def test_remote_picker_search_pages_and_ignores_old_responses(tmp_path: Path) -> None:
    subprocess.run([
        str(SRC.parent / "node_modules/.bin/esbuild"), str(TASK_PAGE.parent / "usePickerOptions.ts"),
        "--bundle", "--platform=node", f"--outfile={tmp_path / 'picker.cjs'}",
    ], check=True)
    subprocess.run(["node", "-e", _PICKER_SCENARIO], cwd=tmp_path, check=True)


def test_entity_columns_prefer_names_with_short_id_fallback() -> None:
    """任务页 Agent/执行用户/Skill 三列名称优先、短 id 兜底；定时任务页只剩 Agent 一列。"""
    task_page = _read(TASK_PAGE)
    assert "EntityNameText" in task_page, "任务列表须走名称化单元格"
    for field in ("agent_name", "actor_name", "skill_name", "skill_key"):
        assert field in task_page, f"TaskPage 缺少名称字段 {field}"

    schedule_page = _read(SCHEDULE_PAGE)
    assert "EntityNameText" in schedule_page, "定时任务列表须走名称化单元格"
    assert "agent_name" in schedule_page
    # v2 列表投影有 actor_user_id，Console 统一补齐 actor_name；Schedule 项没有 Skill 字段。
    assert "actor_name" in schedule_page
    for retired in ("skill_name", "skill_key"):
        assert retired not in schedule_page, f"SchedulePage 残留无数据的列 {retired}"

    cell = _read(ENTITY_NAME)
    assert "id.slice(0, 8)" in cell, "短 id 口径 = 前 8 位"
    assert "name ?" in cell and "keySuffix" in cell, "名称优先；Skill 名称带 key 后缀"
    copyable = _read(COPYABLE_TEXT)
    assert "CopyButton value={full}" in copyable and "title={full}" in copyable, "title 与复制都取完整值"


def test_intent_column_is_retired_everywhere() -> None:
    """v2 退役 `intent_key`：列表与详情都不再渲染「业务意图」，副标题改用状态 + 类型。"""
    for page in (TASK_PAGE, TASK_DETAIL):
        assert "task.columns.intent" not in _read(page), f"{page.name} 仍引用业务意图列"
        assert "intent_key" not in _read(page), f"{page.name} 仍读 intent_key"
    assert "schedule.columns.intent" not in _read(SCHEDULE_PAGE)
    detail = _read(TASK_DETAIL)
    assert "taskTypeLabel" in detail


def test_child_progress_only_for_batch_rows_with_children() -> None:
    """非 BATCH（或 child_total 为 0）的「子任务进度」显示 `-`，不显示 `0/0`。"""
    task_page = _read(TASK_PAGE)
    assert "task_type === 'BATCH'" in task_page
    assert "child_total ?? 0) > 0" in task_page
    assert "'-'" in task_page
