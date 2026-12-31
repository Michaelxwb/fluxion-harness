"""[S-07][E-06] Skill 用户范围/指定用户前端契约测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "apps/console-platform/frontend/src/modules/skill-management"


def _source(name: str) -> str:
    return (MODULE / name).read_text(encoding="utf-8")


def test_regular_skill_all_scope_shows_hint_only() -> None:
    """[S-07] 普通 Skill 的 ALL 只提示，特殊导出 Skill 的存量授权由交互测试覆盖。"""
    source = _source("SelectedUserTable.tsx")
    assert "props.userScope === 'ALL'" in source
    assert "skill.users.noSelectionNeeded" in source
    assert "Banner" not in source
    # 普通 Skill 的 ALL 分支在维护控件渲染之前 return
    assert source.index("props.userScope === 'ALL'") < source.index('data-testid="add-selected-user"')


def test_selected_scope_single_relation_ops() -> None:
    """[RULE-rel-001 引用] 添加/移除为单关系 POST/DELETE，失败保持当前 Tab + Toast。"""
    source = _source("SelectedUserTable.tsx")
    assert "addSelectedUser" in source
    assert "removeSelectedUser" in source
    assert "ConfirmAction" in source
    assert "props.onChanged?.()" in source
    assert "remote" in source, "用户选择器必须远端搜索"
    assert "PaginationFooter" in source
    assert "ErrorState" in source
    assert "requestSeq" in source
    service = _source("services/skills.ts")
    assert service.count("`/skills/${id}/users/${userId}`") == 2
    assert "api.post" in service.split("function addSelectedUser")[1]
    assert "api.delete" in service.split("function removeSelectedUser")[1]


def test_scope_change_modal_uses_user_scope_endpoint() -> None:
    source = _source("SkillScopeModal.tsx")
    assert "setUserScope" in source
    assert "FormModal" in source
    page = _source("SkillPage.tsx")
    assert 'data-testid={`change-user-scope-${record.key}`}' in page


@pytest.mark.parametrize("domain", ["skill", "mcp"])
def test_selected_user_tab_with_real_react_and_interceptors(tmp_path: Path, domain: str) -> None:
    """挂真实页面、详情、子表、service、共享拦截器和 Tips。仅隔离视图库、登录身份与 HTTP 传输。"""
    frontend = MODULE.parents[2]
    (tmp_path / "node_modules").symlink_to(frontend / "node_modules", target_is_directory=True)
    (tmp_path / "src").symlink_to(frontend / "src", target_is_directory=True)
    (tmp_path / "view.cjs").write_text(_VIEW, encoding="utf-8")
    (tmp_path / "entry.tsx").write_text(_DRIVER, encoding="utf-8")
    result = subprocess.run(
        ["node", "-e", _BUILD, domain], cwd=tmp_path, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stderr
    assert "Warning:" not in result.stderr, result.stderr
    assert result.stdout.strip() == "ok"


_BUILD = r"""
require('esbuild').build({
  entryPoints: ['entry.tsx'], outfile: 'grants.cjs', platform: 'node', format: 'cjs',
  jsx: 'automatic', bundle: true, packages: 'external',
  plugins: [{ name: 'view', setup(build) {
    build.onResolve({filter: /.*/}, ({path}) => {
      if (/^(@douyinfe\/semi-ui|react-i18next)$|\/auth\/AuthContext$/.test(path)
          || (path.includes('/components/common/') && !/\/(Tips|tableLayout)$/.test(path))
          || (/^\.\/[A-Z]/.test(path) && !/DetailSideSheet$|SelectedUserTable$/.test(path))) {
        return {path: require('node:path').resolve('view.cjs')};
      }
    });
  }}]
}).then(() => require('./grants.cjs')).catch(error => { console.error(error); process.exitCode = 1; });
"""


_VIEW = r"""
const React = require('react');
function observe(name, props) {
  React.useLayoutEffect(() => {
    view[name] = props;
    return () => { delete view[name]; };
  });
}
const controls = {
  useAuth: () => ({account}),
  useTranslation: () => ({t: key => messages[key] ?? key}),
  Toast: {error: ({content}) => tips.push(content)},
  PageSection: ({children}) => children,
  Tabs: {TabPane: ({children}) => children},
  DetailSideSheet(props) {
    observe('sheet', props);
    return React.Children.toArray(props.children).find(tab => tab.props.itemKey === props.activeTab);
  },
  SkillReviewPanel(props) { observe('review', props); return null; },
  FormModal(props) { observe('form', props); return props.children; },
  Form: {Select(props) { observe(props.field, props); return null; }},
  Upload: () => null,
  RemoteTable(props) { observe('main', props); return null; },
  ErrorState(props) { observe('error', props); return null; },
  PaginationFooter(props) { observe('pager', props); return null; },
  DataTable(props) { observe('grants', props); return null; },
  Banner(props) { observe('banner', props); return null; },
  EmptyState(props) { observe('empty', props); return null; },
  Select(props) { observe('select', props); return null; },
  Button(props) { observe('add', props); return null; },
};
const leaves = `
  Input Tag Switch PageHeader ListActionButton DateTimeText EntityLink CopyableText TableText ErrorState
  ModuleToolbar RemoteTable RiskBadge SkillDeleteConfirm SkillPlatforms
  SkillReviewStatusFilter SkillReviewStatusTag
  SkillScopeModal SkillSourceFilter SkillSourceTag SkillImportModal McpFormModal McpScopeModal McpTestModal
  ConfirmAction Spin Table DetailGrid RiskEditAction SkillArtifactDetailModal SkillArtifactDownloadButton
  SkillContent SkillDetailHeading McpToolTable McpAgentTable
`;
for (const name of leaves.trim().split(/\s+/)) controls[name] ??= () => null;
module.exports = controls;
"""


_DRIVER = r"""
import assert from 'node:assert/strict';
import {act} from 'react';
import {createRoot} from 'react-dom/client';
import {api} from './src/api/client';
import {resetTipsDedupe} from './src/components/common/Tips';
import {SkillPage} from './src/modules/skill-management/SkillPage';
import {SkillScopeModal} from './src/modules/skill-management/SkillScopeModal';
import {SkillImportModal} from './src/modules/skill-management/SkillImportModal';
import {McpPage} from './src/modules/mcp-management/McpPage';
import zh from './src/locales/zh-CN.json';
import en from './src/locales/en-US.json';

// Only the host layer is synthetic. React commits effects, keyed unmounts and state updates.
class Element {
  ownerDocument = document;
  nodeType = 1; tagName = 'DIV'; nodeName = 'DIV'; style = {};
  appendChild(child) { child.parentNode = this; }
  removeChild(child) { child.parentNode = null; }
  insertBefore(child) { this.appendChild(child); }
  setAttribute() {} removeAttribute() {}
  addEventListener() {} removeEventListener() {}
}
const redirects = [];
globalThis.document = {
  cookie: '', addEventListener() {}, createElement: () => new Element(),
  createTextNode: text => ({nodeType: 3, nodeValue: text}),
};
globalThis.window = {
  HTMLIFrameElement: Element,
  location: {pathname: '/console', search: '', assign: path => redirects.push(path)},
};
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
globalThis.view = {};
globalThis.account = {id: 'one', role: 'ADMIN'};
globalThis.tips = [];
globalThis.messages = zh;
const timers = new Set();
const later = globalThis.setTimeout, cancel = globalThis.clearTimeout;
globalThis.setTimeout = (fn, delay, ...args) =>
  delay === 300 ? (timers.add(fn), fn) : later(fn, delay, ...args);
globalThis.clearTimeout = handle => { if (!timers.delete(handle)) cancel(handle); };

const skill = process.argv[1] === 'skill';
const base = skill ? '/skills' : '/mcp-servers';
const target = base + '/A', list = target + '/users', users = '/users';
const page = (items, total = items.length) => ({items, total, page_size: 15, page: 1});
const resources = ['A', 'B', 'all'].map(id => ({
  id, mcp_id: id, name: id, key: id, user_scope: id === 'all' ? 'ALL' : 'SELECTED',
  platforms: [], auth_config: {}, review_status: 'APPROVED', risk_level: 'normal',
}));
const exportsByKey = ['execution-export', 'usage-data-export'];
if (skill) resources.push(...exportsByKey.map(key => ({...resources[2], id: key, key})));
const member = id => ({user_id: id, user_code: id, display_name: id});
const candidates = id => page([{id, display_name: id, user_code: id}]);
const success = data => ({code: '0', data});
const failure = {code: 'FORBIDDEN', msg: 'Denied'};
const calls = [], plans = new Map();
function once(path, response) {
  const queue = plans.get(path) ?? [];
  plans.set(path, [...queue, response]);
}
function defer(path) {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  once(path, () => pending);
  return value => step(() => release(value));
}
function normal(config) {
  if (config.method === 'post') return success(member(config.url.split('/').at(-1)));
  if (config.method === 'delete') return success(skill ? {deleted: true} : {});
  if (config.url === base) return success(page(resources));
  if (config.url === users) return success(candidates(config.params.keyword ?? 'new'));
  if (config.url.endsWith('/artifacts')) return success(page([]));
  if (config.url.endsWith('/users')) return success(page([member('old' + config.params.page)], 16));
  const resource = resources.find(item => base + '/' + item.id === config.url);
  assert.ok(resource, config.url);
  return success(resource);
}
api.defaults.adapter = async config => {
  const {method, url, errorTip, params} = config;
  calls.push({method, url, errorTip, ...params});
  const plan = plans.get(url)?.shift();
  const data = await (plan ? plan(config) : normal(config));
  if (data.status) throw {config, response: data};
  if (data.transport) throw Object.assign(new Error('Offline'), {config, code: data.transport});
  return {status: 200, config, data};
};
const root = createRoot(new Element());
async function step(action) {
  await act(async () => { action(); await new Promise(resolve => setImmediate(resolve)); });
}
const render = () => step(() => root.render(skill ? <SkillPage/> : <McpPage/>));
const open = id => step(() => {
  const row = view.main.dataSource.find(item => item.id === id);
  view.main.columns[0].render(id, row).props.onClick();
});
const select = id => step(() => view.select.onChange(id));
const click = () => step(() => view.add.onClick());
const switchPage = n => step(() => view.pager.onPageChange(n));
const clear = () => { calls.length = tips.length = redirects.length = 0; resetTipsDedupe(); };
const paths = () => calls.map(call => call.url);
const change = tab => step(() => view.sheet.onTabChange(tab));
const close = () => step(() => view.sheet.onCancel());
const row = () => view.grants.dataSource[0];
const remove = () => view.grants.columns.find(col => col.key === 'actions')
  ?.render(null, row())?.props.onConfirm;
const runTimers = () => step(() => { for (const timer of timers) timer(); timers.clear(); });
const search = term => step(() => view.select.onSearch(term));
const role = async (role, id = 'one') => { globalThis.account = {id, role}; await render(); };
const show = async id => { await open(id); await change('users'); };
const grant = list + '/new', revoke = list + '/old1';
const refreshed = [list, target, ...(skill ? [target + '/artifacts'] : []), base];

async function scopeForms() {
  const values = {};
  const api = {setValue: (field, value) => { values[field] = value; }};
  const props = {visible: true, onSaved: () => {}, onCancel: () => {}};
  await step(() => root.render(<SkillImportModal {...props} canManageSource />));
  view.form.getFormApi(api);
  await step(() => view.user_scope.onSelect('ALL'));
  assert.equal(values.user_scope, 'ALL');
  await step(() => view.source.onSelect('SYSTEM'));
  assert.equal(values.source, 'SYSTEM');
  assert.equal(view.user_scope, undefined);
  for (const key of [...exportsByKey, 'ordinary']) {
    clear();
    await step(() => root.render(<SkillScopeModal {...props} key={key}
      skillKey={key} skillId={key} currentScope="ALL"/>));
    const expected = key === 'ordinary' ? ['SELECTED', 'ALL'] : ['SELECTED'];
    assert.deepEqual(view.user_scope.optionList.map(o => o.value), expected);
    assert.equal(view.user_scope.initValue, expected.at(-1));
    if (key !== 'ordinary') {
      await step(() => view.form.onSubmit({user_scope: 'ALL'}));
      assert.deepEqual(paths(), []);
    }
    const url = '/skills/' + key + '/user-scope';
    once(url, config => {
      assert.deepEqual(JSON.parse(config.data), {user_scope: 'SELECTED'});
      return success({});
    });
    view.form.getFormApi(api);
    await step(() => { view.user_scope.onSelect('SELECTED'); view.form.onSubmit(values); });
    assert.deepEqual(paths(), [url]);
  }
}

async function legacyExportPermissions(key) {
  const grants = base + '/' + key + '/users';
  clear();
  await show(key);
  assert.equal(row().user_id, 'old1');
  assert.equal(view.select, undefined);
  assert.equal(view.add, undefined);
  assert.ok(!paths().includes(users));
  assert.ok(calls.every(call => call.method === 'get'));
  const staleRevoke = remove();
  assert.equal(typeof staleRevoke, 'function');
  await role('BUILDER');
  await change('users');
  assert.equal(remove(), undefined);
  clear();
  await step(staleRevoke);
  assert.deepEqual(paths(), []);
  await role('ADMIN');
  await change('users');
  clear();
  once(grants + '/old1', () => failure);
  await step(remove());
  assert.deepEqual(tips, [failure.msg]);
  assert.equal(row().user_id, 'old1');
  assert.deepEqual(paths(), [grants + '/old1']);
  clear();
  await step(remove());
  assert.equal(calls[0].method, 'delete');
  assert.equal(calls[0].url, grants + '/old1');
  assert.ok(paths().includes(grants));
  assert.ok(!paths().includes(users));
  await close();
}

async function permissions() {
  await render();
  if (skill) for (const key of exportsByKey) await legacyExportPermissions(key);
  clear();
  await show('all');
  assert.equal(view.select, undefined);
  assert.equal(view.grants, undefined);
  assert.ok(skill ? view.empty.title === zh['skill.users.noSelectionNeeded']
                  : view.banner.description === zh['mcp.users.allScopeHint']);
  assert.ok(!paths().some(path => path.endsWith('/users')));
  await role('BUILDER');
  clear();
  await show('A');
  assert.equal(row().user_id, 'old1');
  assert.equal(remove(), undefined);
  assert.equal(view.select, undefined);
  assert.equal(view.add, undefined);
  assert.ok(!paths().includes(users));
  await role('ADMIN');
  await change('users');
  await select('new');
  const confirm = remove(), add = view.add.onClick;
  const staleSearch = view.select.onSearch, stalePage = view.pager.onPageChange;
  await search('never');
  clear();
  await role('BUILDER');
  await change('users');
  await step(() => { confirm(); add(); staleSearch("hidden"); stalePage(2); });
  assert.equal(timers.size, 0);
  assert.ok(calls.every(call => call.method === 'get' && call.url !== users));
  await role('ADMIN');
  await change('users');
  await select('new');
  const old = remove();
  await role('ADMIN', 'two');
  await change('users');
  clear();
  await step(old);
  assert.deepEqual(paths(), []);
  assert.equal(view.select.value, undefined);
}

async function ownership() {
  await close();
  const first = defer(target), other = defer(base + '/B'), last = defer(target);
  await open('A'); await open('B'); await show('A');
  clear();
  await first(success(resources[0]));
  await other(failure);
  assert.equal(view.error, undefined);
  assert.equal(view.grants, undefined);
  assert.deepEqual(paths(), []);
  await last(success(resources[0]));
  assert.deepEqual(paths(), [list, users]);
  const stalePage = defer(list);
  await switchPage(2); await switchPage(1);
  await stalePage(failure);
  assert.equal(row().user_id, 'old1');
  assert.equal(view.error, undefined);
  const slow = defer(list), newer = defer(list);
  await switchPage(2); await switchPage(1);
  await slow(failure);
  assert.equal(view.grants.loading, true);
  await newer(success(page([member('old1')], 16)));
  const stale = defer(users);
  await search('x'); await runTimers();
  await search('xy');
  await stale(success(candidates('x')));
  assert.ok(!view.select.optionList.some(item => item.value === 'x'));
  await runTimers();
  assert.equal(view.select.optionList[0].value, 'xy');
  const late = defer(users);
  await search('z'); await runTimers();
  await show('all');
  clear();
  await late(failure);
  assert.deepEqual(tips, []);
  assert.equal(view.select, undefined);
  const closed = defer(target);
  await open('A'); await close(); clear();
  await closed(success(resources[0]));
  assert.deepEqual(paths(), []);
  await show('A');
}

async function stableReads() {
  clear();
  await render(); await render();
  assert.deepEqual(paths(), []);
  const pageTwo = defer(list), old = defer(users);
  await switchPage(2); await search('x'); await runTimers();
  await switchPage(1); await search('xy'); await search('xyz');
  assert.equal(timers.size, 1);
  once(users, () => success(page([{id: 'current', display_name: 'User', user_code: 'xyz'}])));
  await runTimers();
  await pageTwo(success(page([member('stale')]))); await old(failure);
  assert.deepEqual(paths(), [list, users, list, users]);
  assert.deepEqual(calls.map(call => [call.page, call.page_size, call.keyword]), [
    [2, 15, undefined], [1, 15, 'x'], [1, 15, undefined], [1, 15, 'xyz'],
  ]);
  assert.equal(row().user_id, 'old1');
  assert.equal(view.pager.total, 16);
  assert.deepEqual(view.select.optionList, [{value: 'current', label: 'User（xyz）'}]);
  assert.deepEqual(tips, []);
}

async function feedback() {
  for (const locale of [zh, en]) {
    globalThis.messages = locale;
    await render();
    const unknown = messages['common.grantUnconfirmed'];
    assert.ok(unknown);
    const offline = {transport: 'ERR_NETWORK'};
    for (const [response, expected] of [
      [failure, failure.msg], [{status: 403, data: failure}, failure.msg], [offline, unknown],
      [success(null), unknown], [{data: {}}, unknown], [{status: 401, data: failure}, null],
      [success({deleted: false}), unknown], [{transport: 'ECONNABORTED'}, unknown],
    ]) {
      for (const path of [grant, revoke]) {
        await select('new');
        clear();
        once(path, () => response);
        if (path === grant) await click(); else await step(remove());
        assert.equal(view.select.value, 'new');
        assert.equal(row().user_id, 'old1');
        assert.equal(view.sheet.activeTab, 'users');
        assert.deepEqual(paths(), [path]);
        assert.equal(calls[0].errorTip, 'never');
        assert.deepEqual(tips, expected ? [expected] : []);
        assert.equal(redirects.length, expected ? 0 : 1);
      }
    }
    clear();
    once(users, () => offline);
    await search('fail'); await runTimers();
    assert.deepEqual(view.select.optionList, []);
    assert.deepEqual(tips, [messages['common.grantCandidatesFailed']]);
    assert.equal(calls[0].errorTip, 'never');
    await search('new'); await runTimers();
  }
}

async function changes() {
  await select('new');
  clear();
  await step(() => { view.add.onClick(); view.add.onClick(); });
  assert.deepEqual(paths(), [grant, ...refreshed]);
  assert.equal(calls[0].method, 'post');
  assert.equal(view.select.value, undefined);
  assert.equal(view.sheet.activeTab, 'users');
  assert.deepEqual(tips, []);
  const writing = defer(revoke);
  clear();
  await step(remove());
  await switchPage(2);
  await writing(success(skill ? {deleted: true} : {}));
  assert.deepEqual(paths(), [revoke, list, ...refreshed]);
  assert.equal(calls[0].method, 'delete');
  assert.deepEqual(calls.filter(call => call.url === list).map(call => call.page), [2, 2]);
  assert.equal(view.pager.page, 2);
  assert.equal(row().user_id, 'old2');
  clear();
  once(list, () => success(page([], 15)));
  await step(remove());
  assert.deepEqual(paths(), [list + '/old2', ...refreshed]);
  assert.equal(calls[1].page, 2);
  assert.equal(view.pager.page, 2);
  assert.equal(view.pager.total, 15);
  assert.equal(view.grants.dataSource.length, 0);
  await switchPage(1);
  const late = defer(grant);
  await select('new'); await click(); await select('other');
  await late(success(member('new')));
  assert.equal(view.select.value, 'other');
  await select('new');
  const switched = defer(grant);
  await click(); await show('B'); await select('other'); clear();
  await switched(success(member('new')));
  assert.deepEqual(paths(), []);
  assert.equal(view.select.value, 'other');
  await show('A');
  const refresh = defer(list);
  await step(remove());
  await show('B'); clear();
  await refresh(failure);
  assert.deepEqual(paths(), []);
  assert.equal(view.error, undefined);
}

async function interrupted() {
  await show('A');
  const failed = defer(revoke);
  await step(remove());
  await role('BUILDER');
  clear();
  await failed(failure);
  assert.deepEqual(tips, []);
  assert.deepEqual(paths(), []);
  await role('ADMIN');
  await change('users');
  const lost = defer(revoke);
  clear();
  await step(remove());
  await lost({transport: 'ECONNRESET'});
  assert.deepEqual(tips, [messages['common.grantUnconfirmed']]);
  assert.deepEqual(paths(), [revoke]);
  assert.equal(row().user_id, 'old1');
  await close(); clear();
  once(list, () => success(page([])));
  await show('A');
  assert.ok(calls.every(call => call.method === 'get'));
  assert.equal(view.grants.dataSource.length, 0);
  await close();
}

async function readFailures() {
  await show('A'); clear();
  once(list, () => failure);
  await step(remove());
  assert.deepEqual(paths(), [revoke, ...refreshed]);
  assert.deepEqual(tips, []);
  clear(); await step(view.error.onRetry);
  assert.deepEqual(paths(), [list]);
  clear();
  once(target, () => failure);
  once(base, () => failure);
  await step(remove());
  assert.deepEqual(paths(), [revoke, ...refreshed]);
  assert.deepEqual(tips, []);
  clear();
  await step(view.error.onRetry);
  await step(view.main.empty.props.onRetry);
  assert.ok(calls.every(call => call.method === 'get'));
  assert.equal(paths().filter(path => path === base).length, 1);
  assert.equal(paths().filter(path => path === target).length, 1);
  assert.equal(row().user_id, 'old1');
}

async function artifactRefresh() {
  const artifacts = target + '/artifacts';
  function version(review_status) {
    const detail = {...resources[0], current_version: '1.0.0', current_artifact_id: null, review_status};
    once(target, () => success(detail));
    once(artifacts, () => success(page([{artifact_id: 'v1', version: '1.0.0', review_status}])));
  }
  await close(); version('PENDING');
  await open('A'); await change('review');
  assert.equal(view.review.artifact.artifact_id, 'v1');
  await change('users'); await select('new');
  const writing = defer(grant);
  await click(); version('REJECTED'); await writing(success(member('new')));
  clear(); await change('review');
  assert.equal(view.review, undefined);
  assert.equal(view.empty.title, messages['skill.review.empty']);
  assert.deepEqual(paths(), []);
  await change('users'); clear();
  once(artifacts, () => failure);
  await step(remove());
  assert.deepEqual(paths(), [revoke, ...refreshed]);
  assert.deepEqual(tips, []);
  clear(); await step(view.error.onRetry);
  assert.deepEqual(paths(), [target, artifacts, list, users]);
}

async function run() {
  if (skill) await scopeForms();
  await permissions(); await ownership(); await stableReads(); await feedback(); await changes();
  await interrupted(); await readFailures();
  if (skill) await artifactRefresh();
  await step(() => root.unmount());
  assert.equal(timers.size, 0);
  assert.ok([...plans.values()].every(queue => !queue.length));
  console.log('ok');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
"""
