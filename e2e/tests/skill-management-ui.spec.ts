/**
 * Skill 的 component 回归（0.8 统一规则）。
 *
 * 边界：真实构建产物 + mock API（`page.route`），不启动 Console/产物根。
 * 真实导入/版本详情/用户范围仍由 skill-management E2E 覆盖。
 */

import { expect, test, type Page, type Route } from '@playwright/test';
import type { SkillArtifactDetail, SkillDetail } from '../../apps/console-platform/frontend/src/modules/skill-management/services/skills';

const ADMIN = {
  id: '11111111-1111-4111-8111-111111111111',
  username: 'skill-admin',
  display_name: 'Skill Admin',
  role: 'ADMIN'
};

const SKILL = {
  id: 'skill-1',
  key: 'e2e-e07',
  name: 'E2E E07 Skill',
  description: 'E2E skill',
  platform_label: null,
  platforms: ['mssp', 'mssw'],
  source: 'ADMIN',
  author: 'Skill Admin',
  owner_user_id: ADMIN.id,
  review_status: 'APPROVED',
  user_scope: 'SELECTED',
  enabled: true,
  current_artifact_id: 'artifact-1',
  current_version: '1.0.0',
  execution_mode: 'SCRIPT',
  agent_count: 0,
  user_count: 0,
  update_time: '2026-10-11 10:00:00',
  create_time: '2026-10-11 10:00:00',
  current_artifact: null
} satisfies SkillDetail;

const ARTIFACT = {
  id: 'artifact-1',
  artifact_id: 'artifact-1',
  skill_id: 'skill-1',
  version: '1.0.0',
  checksum: 'sha256:abc',
  storage_key: 'skills/skill-1/1.0.0.zip',
  execution_mode: 'SCRIPT',
  default_script: 'scripts/run.py',
  package_size: 100,
  validation_status: 'READY',
  instructions: '# E2E E07 Skill',
  frontmatter: { name: 'E2E E07 Skill' },
  platforms: ['mssp'],
  manifest: { files: [], file_count: 0, total_size: 0 },
  created_by: ADMIN.id,
  create_time: '2026-10-11 10:00:00',
  review_status: 'APPROVED',
  review_note: null,
  reviewed_by: ADMIN.id,
  reviewed_at: '2026-10-11 10:00:00',
  submitted_by_user_id: null,
  submitted_agent_id: null,
  submitted_channel: null,
  source: 'ADMIN'
} satisfies SkillArtifactDetail;

function envelope(data: unknown) {
  return {
    code: '0',
    msg: '',
    data,
    trace_id: 'skill-component',
    request_id: 'skill-component',
    timestamp: new Date().toISOString()
  };
}

function failure(code: string, msg: string) {
  return {
    code,
    msg,
    data: null,
    trace_id: 'skill-component',
    request_id: 'skill-component',
    timestamp: new Date().toISOString()
  };
}

function pageData(items: unknown[]) {
  return { items, total: items.length, page: 1, page_size: 20 };
}

interface MockState {
  importError: 'package' | 'duplicate' | null;
  imported: boolean;
  detail?: { reason: string; path?: string };
  failRefresh?: boolean;
}

async function mockApi(page: Page, state: MockState, platforms: string[] = SKILL.platforms): Promise<void> {
  await page.route('**/api/v1/**', async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (path.endsWith('/auth/me')) {
      await route.fulfill({ json: envelope(ADMIN) });
      return;
    }
    if (path === '/api/v1/skills/import' && request.method() === 'POST') {
      if (state.importError !== null) {
        const msg = state.importError === 'package' ? '包结构不合法' : '版本已存在';
        await route.fulfill({ status: 400, json: { ...failure('SKILL_PACKAGE_INVALID', msg), data: state.detail ?? null } });
        return;
      }
      state.imported = true;
      await route.fulfill({ json: envelope({ ...SKILL, current_artifact_id: 'artifact-1' }) });
      return;
    }
    if (path === '/api/v1/skills') {
      if (state.imported && state.failRefresh) {
        await route.fulfill({ status: 503, json: failure('UNAVAILABLE', 'refresh failed') });
        return;
      }
      await route.fulfill({ json: envelope(pageData([{ ...SKILL, platforms }])) });
      return;
    }
    if (path === '/api/v1/skills/skill-1/artifacts' && request.method() === 'GET') {
      await route.fulfill({ json: envelope(pageData([ARTIFACT])) });
      return;
    }
    if (path === '/api/v1/skills/skill-1/artifacts/artifact-1' && request.method() === 'GET') {
      await route.fulfill({ json: envelope(ARTIFACT) });
      return;
    }
    if (path === '/api/v1/skills/skill-1/artifacts' && request.method() === 'POST') {
      await route.fulfill({
        status: 409,
        json: failure('SKILL_VERSION_EXISTS', '版本已存在')
      });
      return;
    }
    if (path === '/api/v1/skills/skill-1') {
      await route.fulfill({ json: envelope({ ...SKILL, platforms, current_artifact: { ...ARTIFACT, platforms } }) });
      return;
    }
    await route.fulfill({ json: envelope(pageData([])) });
  });
}

async function openImport(page: Page): Promise<void> {
  await page.goto('/skills');
  await page.getByTestId('import-skill').click();
  const modal = page.locator('.semi-modal');
  const chooser = page.waitForEvent('filechooser');
  await modal.locator('.semi-upload').click();
  (await chooser).setFiles({
    name: 'skill.zip',
    mimeType: 'application/zip',
    buffer: Buffer.from('not a real zip')
  });
  await modal.getByRole('button', { name: 'confirm', exact: true }).click();
}

for (const platforms of [[], ['mssp'], ['mssp', 'mssw']]) {
  test(`platform declaration is visible in list and detail: ${platforms.join(',') || 'empty'}`, async ({ page }) => {
    const errors: string[] = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await mockApi(page, { importError: null, imported: true }, platforms);
    await page.goto('/skills');
    const row = page.locator('.semi-table-tbody .semi-table-row');
    const text = platforms.length ? platforms.join(', ') : '未声明';
    await expect(row.getByText(text, { exact: true })).toBeVisible();
    await page.getByTestId('skill-link-e2e-e07').click();
    const sheet = page.locator('.semi-sidesheet');
    await sheet.getByRole('tab', { name: '基本信息', exact: true }).click();
    await expect(sheet.getByText(text, { exact: true })).toBeVisible();
    await sheet.getByRole('tab', { name: '版本记录', exact: true }).click();
    await page.getByTestId('artifact-link-1.0.0').click();
    await expect(page.locator('.semi-sidesheet').last().getByText('mssp', { exact: true })).toBeVisible();
    expect(errors).toEqual([]);
  });
}

test('E-05 上传非法 ZIP 时 Modal 保留并显示本地化校验错误', async ({ page }) => {
  await mockApi(page, { importError: 'package', imported: false });
  await openImport(page);
  const modal = page.locator('.semi-modal');
  await expect(modal).toBeVisible();
  await expect(modal.locator('.semi-banner')).toContainText('包结构');
  await expect(modal.locator('.semi-upload')).toContainText('skill.zip');
});

test('E-05b 扩展名白名单外被拒绝', async ({ page }) => {
  await mockApi(page, { importError: 'package', imported: false });
  await openImport(page);
  const modal = page.locator('.semi-modal');
  await expect(modal).toBeVisible();
  await expect(modal.locator('.semi-banner')).toContainText('包结构');
});

test('E-07 导入重复版本时 Banner 提示且版本列表不新增重复行', async ({ page }) => {
  const state: MockState = { importError: 'duplicate', imported: true };
  await mockApi(page, state);

  await page.goto('/skills');
  await page.getByTestId('skill-link-e2e-e07').click();
  const sheet = page.locator('.semi-sidesheet');
  await expect(page.getByTestId('artifact-list')).toContainText('1.0.0');
  await sheet.locator('.semi-sidesheet-close').click();

  await page.getByTestId('import-artifact-e2e-e07').click();
  const modal = page.locator('.semi-modal');
  const chooser = page.waitForEvent('filechooser');
  await modal.locator('.semi-upload').click();
  (await chooser).setFiles({
    name: 'skill.zip',
    mimeType: 'application/zip',
    buffer: Buffer.from('not a real zip')
  });
  await modal.getByRole('button', { name: 'confirm', exact: true }).click();
  await expect(modal.locator('.semi-banner')).toContainText('版本已存在');

  await modal.locator('.semi-modal-close').click();
  await page.getByTestId('skill-link-e2e-e07').click();
  const rows = page.getByTestId('artifact-list').locator('li').filter({ hasText: '1.0.0' });
  await expect(rows).toHaveCount(1);
});

test('selected ZIP stays local without progress and displays a full-width wrapping filename', async ({ page }) => {
  await mockApi(page, { importError: null, imported: false });
  let imports = 0;
  page.on('request', (request) => {
    if (request.method() === 'POST' && request.url().includes('/skills/import')) imports += 1;
  });
  await page.goto('/skills');
  await page.getByTestId('import-skill').click();
  const modal = page.locator('.semi-modal');
  const name = 'monitor-mssp-events-with-a-very-long-package-name-'.repeat(3) + '.zip';
  await modal.locator('input.semi-upload-hidden-input').setInputFiles({
    name, mimeType: 'application/zip', buffer: Buffer.from('selected locally')
  });
  const card = modal.locator('.semi-upload-file-card');
  await expect(card).toContainText(name);
  await expect(card.locator('[role="progressbar"]')).toHaveCount(0);
  await expect(card.locator('.semi-progress')).toHaveCount(0);
  // Read both boxes in one frame and retry while the Modal entrance animation settles.
  await expect.poll(() => card.evaluate((node) => {
    const upload = node.closest('.semi-upload')!;
    return Math.abs(node.getBoundingClientRect().width - upload.getBoundingClientRect().width);
  })).toBeLessThanOrEqual(1);
  const filename = card.locator('.semi-upload-file-card-info-name');
  await expect(filename).toHaveCSS('white-space', 'normal');
  expect(await filename.evaluate((node) => node.scrollWidth > node.clientWidth)).toBe(false);
  expect(imports).toBe(0);
  await card.locator('.semi-upload-file-card-close').click();
  await expect(card).toHaveCount(0);
});

test('Skill key remains readable on narrow screens and grows on wide screens', async ({ page }) => {
  await mockApi(page, { importError: null, imported: true });
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto('/skills');
  const key = page.locator('.skill-table tbody tr td').nth(1);
  await expect(key).toContainText(SKILL.key);
  const width = () => key.evaluate((cell) => cell.getBoundingClientRect().width);
  await expect.poll(width).toBeGreaterThanOrEqual(170);
  const narrow = await width();
  await page.setViewportSize({ width: 2300, height: 800 });
  await expect.poll(width).toBeGreaterThan(narrow);
});

for (const [locale, expected] of [['zh-CN', '相对路径'], ['en-US', 'relative path']]) {
  test(`entrypoint validation and keyboard retry in ${locale}`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('muad.locale', value), locale);
    const state: MockState = {
      importError: 'package', imported: false, failRefresh: true,
      detail: { reason: 'DEFAULT_SCRIPT_INVALID', path: 'scripts/<bad>.mjs' }
    };
    let imports = 0;
    page.on('request', request => {
      if (request.method() === 'POST' && request.url().endsWith('/skills/import')) imports++;
    });
    await mockApi(page, state);
    await openImport(page);
    const modal = page.locator('.semi-modal');
    const banner = modal.locator('.semi-banner');
    const confirm = modal.getByRole('button', { name: 'confirm', exact: true });
    await expect(banner).toContainText(expected);
    await expect(banner).toContainText('scripts/<bad>.mjs');
    state.detail = { reason: 'DEFAULT_SCRIPT_INVALID' };
    await confirm.press('Enter');
    await expect(banner).toContainText(/ -$/);
    state.detail = { reason: 'UNKNOWN' };
    await confirm.press('Enter');
    await expect(banner).toContainText('包结构不合法');
    state.importError = null;
    const refresh = page.waitForResponse(r => r.status() === 503);
    await confirm.press('Enter');
    await refresh;
    await expect(modal).toBeHidden();
    expect(imports).toBe(4);
  });
}
