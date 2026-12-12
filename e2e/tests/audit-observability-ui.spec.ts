/**
 * 审计的 component 回归（0.8 统一规则）。
 *
 * 边界：真实构建产物 + mock API（`page.route`），不启动 Console/PG。列表/详情/导出的真实
 * 投影与导出执行器仍由 `audit-observability.spec.ts`（S-06/S-07/S-08）和 acceptance 覆盖。
 */

import { expect, test, type Page, type Route } from '@playwright/test';

interface Account {
  id: string;
  username: string;
  display_name: string;
  role: 'ADMIN' | 'BUILDER';
}

const ADMIN: Account = {
  id: '11111111-1111-4111-8111-111111111111',
  username: 'audit-admin',
  display_name: 'Audit Admin',
  role: 'ADMIN'
};

const ROW = {
  audit_id: 'audit-tool-1',
  audit_type: 'TOOL',
  resource_type: 'TOOL_CALL',
  resource_id: 'resource-1',
  actor_user_id: 'user-1',
  actor_name: 'Tester',
  agent_id: 'agent-1',
  agent_name: 'Agent One',
  action: 'TOOL_CALL',
  result_status: 'SUCCESS',
  trace_id: 'trace-1',
  target: 'acceptance_policy_check',
  occurred_at: '2026-10-11 10:00:00',
  latency_ms: 12,
  run_id: 'run-1',
  task_id: null
};

const DETAIL = {
  ...ROW,
  related: {},
  related_missing: true,
  args_preview: '{"query":"redacted"}'
};

function envelope(data: unknown) {
  return {
    code: '0',
    msg: '',
    data,
    trace_id: 'audit-component',
    request_id: 'audit-component',
    timestamp: new Date().toISOString()
  };
}

function failure(code: string, msg: string) {
  return {
    code,
    msg,
    data: null,
    trace_id: 'audit-component',
    request_id: 'audit-component',
    timestamp: new Date().toISOString()
  };
}

const RUN_ROW = {
  audit_id: 'run-1',
  audit_type: 'RUN',
  resource_type: 'RUN',
  resource_id: 'run-1',
  actor_user_id: 'user-1',
  actor_name: 'Tester',
  agent_id: 'agent-1',
  agent_name: 'Agent One',
  action: 'WEBCHAT',
  result_status: 'FAILED',
  trace_id: 'trace-run-1',
  target: 'RUN/run-1',
  occurred_at: '2026-10-11 10:00:00',
  latency_ms: 12400,
  run_id: 'run-1',
  task_id: null,
  summary: '帮我起一个每周一的周报定时任务'
};

function pageData(state: MockState) {
  const items = state.runRow ? [RUN_ROW, ROW] : [ROW];
  return { items, total: items.length, page: 1, page_size: 20 };
}

interface MockState {
  listFailure: boolean;
  exportCalls: number;
  exportMode: 'success' | 'mismatch' | 'failed';
  exportDownloads: string[];
  /** 在列表里追加一条 RUN 操作行（S-01 组件回归）。 */
  runRow: boolean;
}

function mockState(mode: MockState['exportMode'] = 'success'): MockState {
  return {
    listFailure: false,
    exportCalls: 0,
    exportMode: mode,
    exportDownloads: [],
    runRow: false
  };
}

async function mockApi(page: Page, state: MockState): Promise<void> {
  await page.route('**/api/v1/**', async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;

    if (path.endsWith('/auth/me')) {
      await route.fulfill({ json: envelope(ADMIN) });
      return;
    }
    if (path === '/api/v1/audits') {
      if (state.listFailure) {
        await route.fulfill({
          status: 500,
          json: failure('COMMON_INTERNAL_ERROR', '审计查询失败')
        });
      } else {
        await route.fulfill({ json: envelope(pageData(state)) });
      }
      return;
    }
    if (path.startsWith('/api/v1/audits/exports/') && path.endsWith('/download')) {
      state.exportDownloads.push(path);
      await route.fulfill({ status: 200, contentType: 'text/csv', body: 'id\r\n1\r\n' });
      return;
    }
    if (path.startsWith('/api/v1/audits/exports/')) {
      if (state.exportMode === 'failed') {
        await route.fulfill({
          json: envelope({
            export_id: 'export-failed',
            status: 'FAILED',
            row_count: null,
            error_code: 'COMMON_INTERNAL_ERROR',
            create_time: '2026-10-11 10:00:00',
            update_time: '2026-10-11 10:00:01'
          })
        });
      } else {
        await route.fulfill({
          json: envelope({
            export_id: 'export-1',
            status: 'SUCCEEDED',
            row_count: 1,
            error_code: null,
            create_time: '2026-10-11 10:00:00',
            update_time: '2026-10-11 10:00:01'
          })
        });
      }
      return;
    }
    if (path === '/api/v1/audits/exports' && request.method() === 'POST') {
      state.exportCalls += 1;
      if (state.exportMode === 'mismatch' && state.exportCalls > 1) {
        await route.fulfill({
          status: 409,
          json: failure('IDEMPOTENCY_MISMATCH', '导出请求与已有任务冲突')
        });
        return;
      }
      if (state.exportMode === 'failed') {
        await route.fulfill({
          json: envelope({
            export_id: 'export-failed',
            status: 'PENDING',
            create_time: '2026-10-11 10:00:00'
          })
        });
        return;
      }
      await route.fulfill({
        json: envelope({
          export_id: 'export-1',
          status: 'SUCCEEDED',
          create_time: '2026-10-11 10:00:00'
        })
      });
      return;
    }
    if (path.startsWith('/api/v1/audits/')) {
      await route.fulfill({ json: envelope(DETAIL) });
      return;
    }
    await route.fulfill({ json: envelope({ items: [], total: 0, page: 1, page_size: 20 }) });
  });
}

async function fulfillAuditPage(route: Route, items: (typeof ROW | typeof RUN_ROW)[]): Promise<void> {
  const params = new URL(route.request().url()).searchParams;
  await route.fulfill({ json: envelope({
    items, total: items.length, page: Number(params.get('page')), page_size: Number(params.get('page_size'))
  }) });
}

test('Trace 侧栏仅在打开时查询，关闭后的迟到响应不会覆盖新 Trace', async ({ page }) => {
  await mockApi(page, mockState());
  const secondRun = { ...RUN_ROW, audit_id: 'run-2', run_id: 'run-2', trace_id: 'trace-run-2' };
  const requests: Record<string, string>[] = [];
  const pending: Route[] = [];
  await page.route('**/api/v1/audits?*', async (route) => {
    const params = Object.fromEntries(new URL(route.request().url()).searchParams);
    requests.push(params);
    if (params.trace_id === RUN_ROW.trace_id) {
      pending.push(route);
      return;
    }
    if (params.trace_id === secondRun.trace_id) {
      await fulfillAuditPage(route, [{ ...ROW, trace_id: secondRun.trace_id, action: 'Trace B tool' }]);
    } else {
      await fulfillAuditPage(route, [RUN_ROW, secondRun]);
    }
  });

  await page.goto('/audits');
  await page.getByTestId('audit-trace-run-1').click();
  await expect.poll(() => pending.length).toBe(1);
  const sheet = page.locator('.semi-sidesheet');
  await sheet.locator('.semi-sidesheet-close').click();
  await page.getByTestId('audit-trace-run-2').click();
  const record = sheet.getByTestId('audit-trace-row-audit-tool-1');
  await expect(record).toContainText('Trace B tool');
  const [firstTrace] = pending;
  await Promise.all([
    page.waitForEvent('requestfinished', (request) => request === firstTrace.request()),
    fulfillAuditPage(firstTrace, [{ ...ROW, trace_id: RUN_ROW.trace_id, action: 'Trace A tool' }])
  ]);
  await expect(sheet.getByTestId('detail-subtitle')).toHaveText(secondRun.trace_id);
  await expect(record).toContainText('Trace B tool');
  await sheet.locator('.semi-sidesheet-close').click();
  await Promise.all([
    page.waitForEvent('requestfinished', (request) => new URL(request.url()).pathname === '/api/v1/audits'),
    page.getByTestId('audit-refresh').click()
  ]);

  const main = { view: 'operation', page: '1', page_size: '15', include_filter_options: 'true' };
  const trace = { view: 'detail', page: '1', page_size: '100' };
  expect(requests).toEqual([main, { ...trace, trace_id: RUN_ROW.trace_id }, { ...trace, trace_id: secondRun.trace_id }, main]);
});

test('出网摘要一行显示，点击后查看同一任务的逐条请求', async ({ page }) => {
  await mockApi(page, mockState());
  const traceId = 'ec838b50-00a7-4d67-b070-d6c4a5e12a1b';
  const ping = { ...ROW, audit_type: 'EGRESS', action: 'GET /ping', result_status: 'BLOCKED', task_id: 'task-1' };
  const rtt = { ...ping, audit_id: 'audit-rtt', action: 'GET /rtt', result_status: 'SUCCESS',
    business_trace_id: traceId };
  await page.route('**/api/v1/audits?*', async (route) => {
    const params = new URL(route.request().url()).searchParams;
    const items = params.get('view') === 'detail'
      && params.get('audit_type') === 'EGRESS' && params.get('task_id') === ping.task_id && !params.has('run_id')
      ? [ping, rtt] : [{ ...ping, egress_count: 2 }];
    await route.fulfill({ json: envelope({ items, total: items.length, page: 1, page_size: 20 }) });
  });
  await page.goto('/audits');
  const summary = page.getByText('出网调用 · 2 次', { exact: true });
  await expect(summary).toHaveCount(1);
  await expect(page.getByText('已拦截', { exact: true })).toBeVisible();
  await expect(page.getByText(/GET \/ping/)).toHaveCount(0);
  await summary.click();
  await expect(page.getByText('出网调用明细', { exact: true })).toBeVisible();
  const blocked = page.getByTestId('audit-trace-row-audit-tool-1');
  const successful = page.getByTestId('audit-trace-row-audit-rtt');
  await expect(blocked).toContainText('GET /ping');
  await expect(blocked.getByText('业务 TraceId')).toHaveCount(0);
  await expect(successful).toContainText('GET /rtt');
  await expect(successful.getByText(traceId)).toBeVisible();
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await successful.getByRole('button', { name: '复制', exact: true }).click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(traceId);
});

test('默认列表在运行行展示出网摘要，运行失败与拦截次数分别显示', async ({ page }) => {
  await mockApi(page, mockState());
  const blocked = { ...ROW, audit_type: 'EGRESS', action: 'GET /ping', result_status: 'BLOCKED' };
  await page.route('**/api/v1/audits?*', async (route) => {
    const query = new URL(route.request().url()).searchParams;
    const items = query.get('view') === 'detail' && query.get('audit_type') === 'EGRESS'
      && query.get('run_id') === RUN_ROW.run_id && !query.has('task_id')
      ? [blocked]
      : [{ ...RUN_ROW, egress_count: 18, egress_blocked_count: 1 }];
    await route.fulfill({ json: envelope({ items, total: items.length, page: 1, page_size: 20 }) });
  });
  await page.goto('/audits');
  const row = page.locator('tr').filter({ has: page.getByTestId('audit-link-run-1') });
  await expect(row).toContainText(RUN_ROW.summary);
  await expect(row.getByText('失败', { exact: true })).toBeVisible();
  const egress = row.getByRole('button', { name: /出网 18 次.*已拦截 1 次/ });
  await expect(egress).toBeVisible();
  await egress.focus();
  await egress.press('Enter');
  await expect(page.getByText('出网调用明细', { exact: true })).toBeVisible();
  await expect(page.getByTestId('audit-trace-row-audit-tool-1')).toContainText('GET /ping');
});

test('E-06 查询失败保留筛选与 ErrorState，重试后按原筛选恢复列表', async ({ page }) => {
  const state = mockState();
  state.listFailure = true;
  await mockApi(page, state);

  await page.goto('/audits');
  await expect(page.getByTestId('error-state')).toBeVisible();
  await page.getByTestId('audit-filter-keyword').fill('trace-1');
  await page.getByTestId('audit-filter-keyword').press('Enter');
  await expect(page.getByTestId('audit-filter-keyword')).toHaveValue('trace-1');
  await expect(page.getByTestId('error-state')).toBeVisible();

  state.listFailure = false;
  await page.getByTestId('error-retry').click();
  await expect(page.getByTestId('audit-link-audit-tool-1')).toBeVisible();
  await expect(page.getByTestId('error-state')).toHaveCount(0);
});

test('E-07 关联不可读时详情关联区 ErrorState，不伪造关联数据', async ({ page }) => {
  await mockApi(page, mockState());

  await page.goto('/audits');
  await page.getByTestId('audit-trace-audit-tool-1').click();
  const sheet = page.locator('.semi-sidesheet');
  await expect(sheet).toBeVisible();
  await expect(sheet).toContainText('工具调用');
  await expect(sheet).toContainText('acceptance_policy_check');
  await expect(sheet.getByTestId('error-state')).toContainText('关联 Run/Task 不可读');
  await expect(sheet.getByTestId('audit-related-run')).toHaveCount(0);
  await expect(sheet.getByTestId('audit-related-task')).toHaveCount(0);
  await expect(sheet.locator('.app-empty-title')).toHaveCount(0);
});

test('E-08 同幂等键换筛选 → IDEMPOTENCY_MISMATCH 文案、保留筛选且不重复建任务', async ({ page }) => {
  const state = mockState('mismatch');
  await mockApi(page, state);

  await page.goto('/audits');
  await page.getByTestId('audit-export').click();
  await expect(page.getByTestId('audit-export')).toBeEnabled();

  await page.getByTestId('audit-filter-auditType').click();
  await page.locator('.semi-select-option:visible', { hasText: '模型调用' }).first().click();
  await expect(page.getByTestId('audit-filter-auditType')).toContainText('模型调用');

  await page.getByTestId('audit-export').click();
  await expect(page.getByTestId('audit-export-error')).toContainText(
    '导出请求与已有任务冲突：筛选条件已变化，请重新导出'
  );
  await expect(page.getByTestId('audit-filter-auditType')).toContainText('模型调用');
  expect(state.exportCalls).toBe(2);
});

test('E-09 导出 FAILED 展示 error_code 文案与重试入口，不提供未完成产物', async ({ page }) => {
  const state = mockState('failed');
  await mockApi(page, state);

  await page.goto('/audits');
  await page.getByTestId('audit-export').click();
  await expect(page.getByTestId('audit-export-error')).toContainText('导出执行失败，请重试');
  await expect(page.getByTestId('audit-export-retry')).toBeVisible();
  await expect(page.getByTestId('audit-export')).toBeEnabled();

  const before = state.exportCalls;
  await page.getByTestId('audit-export-retry').click();
  await expect.poll(() => state.exportCalls).toBeGreaterThan(before);
  await expect(page.getByTestId('audit-export-error')).toContainText('导出执行失败，请重试');
  expect(state.exportDownloads).toEqual([]);
});

test('S-01 Run 操作行展示摘要，失败行有标记，明细视图给出提示与返回入口', async ({ page }) => {
  const state = mockState();
  state.runRow = true;
  await mockApi(page, state);

  const fromLink = page.waitForRequest((request) => new URL(request.url()).pathname === '/api/v1/audits');
  await page.goto('/audits?auditType=TOOL');
  const linkParams = new URL((await fromLink).url()).searchParams;
  expect(Object.fromEntries(linkParams)).toMatchObject({ view: 'detail', audit_type: 'TOOL', include_filter_options: 'true' });
  await expect(page.getByTestId('audit-view-notice')).toBeVisible();
  await page.getByTestId('audit-view-back').click();

  await expect(page.getByText('帮我起一个每周一的周报定时任务')).toBeVisible();
  // 步骤统计归运行详情：列表没有「内部步骤」列
  await expect(page.getByRole('columnheader', { name: '内部步骤' })).toHaveCount(0);
  // 时间列与其它列表同一格式（共享 DateTimeText，不展示耗时）
  await expect(page.getByText('2026-10-11 10:00:00').first()).toBeVisible();
  // 失败的 Run 行有行首标记
  await expect(page.locator('.audit-row-failed')).toHaveCount(1);
  await expect(page.getByTestId('audit-view-notice')).toHaveCount(0);

  await page.getByTestId('audit-filter-auditType').click();
  await page.locator('.semi-select-option:visible', { hasText: '模型调用' }).first().click();
  await expect(page.getByTestId('audit-view-notice')).toBeVisible();
  await page.getByTestId('audit-view-back').click();
  await expect(page.getByTestId('audit-view-notice')).toHaveCount(0);

  // Trace ID 与关联对象是两个落点：Trace 打开只读的记录侧栏，列表保持原样
  state.listFailure = true;
  await page.getByTestId('audit-trace-run-1').click();
  const traceSheet = page.locator('.semi-sidesheet');
  await expect(traceSheet).toBeVisible();
  await expect(page.getByTestId('detail-subtitle')).toContainText('trace-run-1');
  await expect(traceSheet.getByTestId('error-state')).toBeVisible();
  state.listFailure = false;
  const retry = page.waitForRequest((request) => new URL(request.url()).pathname === '/api/v1/audits');
  await traceSheet.getByTestId('error-retry').click();
  expect(Object.fromEntries(new URL((await retry).url()).searchParams)).toEqual({
    trace_id: RUN_ROW.trace_id, view: 'detail', page: '1', page_size: '100'
  });
  await expect(page.getByTestId('audit-trace-row-audit-tool-1')).toBeVisible();
  await expect(page.getByTestId('audit-view-notice')).toHaveCount(0);
  await traceSheet.locator('.semi-sidesheet-close').click();
  await expect(page.locator('.semi-sidesheet')).toHaveCount(0);
  await expect(page.getByText('帮我起一个每周一的周报定时任务')).toBeVisible();
});
