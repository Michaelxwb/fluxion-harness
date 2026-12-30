// 本地独立运行 node --test tests/detail-strict-mode.cjs，使用仓库 e2e 的 Chromium。
// 真 React 开发版、Semi Table 和两个详情抽屉，仅隔离 HTTP。普通 SSR 不会运行 layout effect。
const { test } = require('node:test');
const { strict: assert } = require('node:assert');
const path = require('node:path');
const { createRequire } = require('node:module');
const { chromium } = createRequire(path.resolve(__dirname, '../../../../e2e/package.json'))('playwright');
const { build } = require('esbuild');

const app = `
import { StrictMode, useState } from 'react';
import { createRoot } from 'react-dom/client';
import i18n from './i18n';
import { AppProviders } from './components/common/AppProviders';
import { AuthProvider, useAuth } from './auth/AuthContext';
import { api } from './api/client';
import { SkillDetailSideSheet } from './modules/skill-management/SkillDetailSideSheet';
import { McpDetailSideSheet } from './modules/mcp-management/McpDetailSideSheet';

const { model, role, scope } = window.fixture;
window.expected = scope === 'SELECTED' ? 'Alice'
  : i18n.t(model === 'skill' ? 'skill.users.noSelectionNeeded' : 'mcp.users.allScopeHint');
const resource = {
  name: 'Demo', key: 'demo', id: 'test', mcp_id: 'test', user_scope: scope, enabled: true,
  platforms: [], source: 'ADMIN', review_status: 'APPROVED', connection_status: 'AVAILABLE'
};
api.defaults.adapter = async config => {
  await new Promise(resolve => setTimeout(resolve, 20));
  const url = config.url;
  const items = url.endsWith('/test/users')
    ? [{ user_id: 'u1', user_code: 'u1', display_name: 'Alice', create_time: '2026-12-12' }] : [];
  const data = url === '/auth/me' ? { id: 'me', role, default_locale: 'zh-CN' }
    : url.endsWith('/test') ? resource : { items, page: 1, page_size: 15, total: items.length };
  return { config, status: 200, headers: {}, data: { code: '0', data } };
};

function OpenDetail() {
  const { account } = useAuth();
  const [opened, setOpened] = useState(false);
  const item = opened ? resource : null;
  return <>
    <button id="open" disabled={!account} onClick={() => setOpened(true)}>open</button>
    {model === 'skill'
      ? <SkillDetailSideSheet skill={item} canManage={role === 'ADMIN'} onCancel={() => setOpened(false)} />
      : <McpDetailSideSheet server={item} onCancel={() => setOpened(false)} />}
  </>;
}
createRoot(document.querySelector('#root')).render(
  <StrictMode><AppProviders><AuthProvider><OpenDetail /></AuthProvider></AppProviders></StrictMode>
);
`;

async function verify(browser, code, fixture) {
  const page = await browser.newPage({ offline: true });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  try {
    await page.route('http://console.test/', route => route.fulfill({
      contentType: 'text/html', body: '<!doctype html><div id="root"></div>'
    }));
    await page.goto('http://console.test/');
    await page.evaluate(value => { window.fixture = value; }, fixture);
    await page.addScriptTag({ content: code });
    await page.click('#open', { timeout: 3000 });
    await page.waitForFunction(() => document.body.textContent.includes(window.expected), {}, { timeout: 3000 });
    assert.equal(await page.locator('[data-testid$="add-selected-user"]').count(),
      Number(fixture.role === 'ADMIN' && fixture.scope === 'SELECTED'));
  } finally {
    await page.close();
    assert.deepEqual(errors, []);
  }
}

test('StrictMode opens Skill and MCP details without recursive Semi Table updates', async t => {
  const { outputFiles } = await build({
    stdin: { contents: app, loader: 'tsx', resolveDir: path.resolve(__dirname, '../src') },
    platform: 'browser', bundle: true, write: false, jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"development"' },
    loader: { '.css': 'empty', '.scss': 'empty' }
  });
  const code = outputFiles[0].text;
  const browser = await chromium.launch();
  try {
    for (const model of ['skill', 'mcp']) {
      for (const role of ['ADMIN', 'BUILDER']) {
        for (const scope of ['SELECTED', 'ALL']) {
          await t.test([model, role, scope].join(' '), () => verify(browser, code, { model, role, scope }));
        }
      }
    }
  } finally {
    await browser.close();
  }
});
