const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const ts = require('typescript');
const source = fs.readFileSync(require.resolve('../src/modules/usage-analytics/state.ts'), 'utf8');
const context = { exports: {} };
require('node:vm').runInNewContext(ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS }
}).outputText, context);
const { change, initial, rate, total } = context.exports;

test('hour selection survives pagination and drilldown until global filters are applied', () => {
  const group = change(initial, { dimension: 'agent', page: 2, slot: '2026-10-11 18' });
  const run = change(group, { dimension: 'run', group: 'agent', group_id: 'id', groupName: 'Example Agent', groupPage: group.page });
  assert.equal(run.page, 1);
  assert.equal(change(run, {page: 2}).slot, group.slot);
  assert.equal(change(run, {page: 2}).groupName, 'Example Agent');
  assert.equal(change(run, {dimension: run.group, page: run.groupPage}).group_id, undefined);
  assert.equal(change(run, {dimension: run.group, page: run.groupPage}).groupName, undefined);
  assert.equal(change(run, {dimension: 'user'}).slot, group.slot);
  const reset = change(run, {dimension: run.dimension, slot: undefined});
  assert.equal(reset.group_id, undefined);
  assert.equal(reset.slot, undefined);
  const cleared = change({ ...run, page: 3, pageSize: 100 }, { slot: undefined });
  assert.equal(cleared.page, 1);
  assert.equal(cleared.pageSize, 100);
  assert.equal(cleared.group_id, run.group_id);
  const resized = change(run, { pageSize: 200 });
  assert.equal(resized.slot, group.slot);
  assert.equal(resized.group_id, run.group_id);
});

test('missing and zero remain distinct', () => {
  assert.equal(rate({cached: 0, covered: 31}), '0.0%');
  assert.equal(rate({cached: 30, covered: 100, inputs: 200}), '30.0%');
  assert.equal(rate({inputs: 31}), '—');
  assert.equal(total({known_total: 0}), '—');
});

test('historical inputs stay visible without double counting reported input', () => {
  const { trendInput } = context.exports;
  assert.equal(trendInput({inputs: 31}), 31);
  assert.equal(trendInput({inputs: 200, covered: 100, cached: 30}), 200);
  assert.equal(trendInput({inputs: 31, cached: 31}), 31);
  assert.equal(trendInput({}), null);
});

test('custom periods accept long ranges and validate the dates', () => {
  const { customWindow } = context.exports;
  const dates = [new Date(2026, 11, 2), new Date(2027, 0, 29)];
  assert.equal(customWindow(dates).start, '2026-12-02');
  assert.equal(customWindow(dates).end, '2027-01-29');
  assert.equal(customWindow([dates[1], dates[0]]), undefined);
  assert.equal(customWindow([new Date(NaN), dates[1]]), undefined);
  assert.equal(customWindow(dates.slice(0, 1)), undefined);
});

test('hour labels show both times and include the year when needed', () => {
  const { formatHourRange } = context.exports;
  assert.equal(formatHourRange('2026-12-26 02'), '12-26 02:00:00 ~ 02:59:59');
  assert.equal(formatHourRange('2026-12-31 23', true), '2026-12-31 23:00:00 ~ 23:59:59');
  assert.equal(formatHourRange('2027-01-01 00', true), '2027-01-01 00:00:00 ~ 00:59:59');
});

test('summary counts requests and weights cache rate across daily buckets', () => {
  const { metrics } = context.exports;
  const summary = metrics([
    { requests: 1, inputs: 31, cached: 0, covered: 31, outputs: 5, known_total: 36 },
    { requests: 2, inputs: 169, cached: 30, covered: 69, outputs: 20, known_total: 189 }
  ]);
  assert.equal(summary.requests, 3);
  assert.equal(summary.known_total, 225);
  assert.equal(summary.average, 75);
  assert.equal(rate(summary), '30.0%');
  assert.equal(rate(summary, summary.inputs), '15.0%');
  assert.equal(metrics([{ requests: 1, inputs: 31 }]).cached, null);
  assert.equal(metrics([{ requests: 1 }]).average, null);
});

test('summary and consecutive result pages use the same global filters', async () => {
  const service = fs.readFileSync(require.resolve('../src/modules/usage-analytics/services/usage.ts'), 'utf8');
  const calls = [];
  const serviceContext = {
    exports: {},
    require: () => ({ api: { get: async (url, { params }) => {
      calls.push({ url, ...params });
      if (url.endsWith('/summary')) return { data: { data: {} } };
      const count = Math.min(100, Math.max(0, 405 - (params.page - 1) * params.page_size));
      const items = Array.from({length: count}, (_, index) => (params.page - 1) * params.page_size + index);
      return { data: { data: { items, total: 405, page: params.page, page_size: params.page_size } } };
    } } })
  };
  require('node:vm').runInNewContext(ts.transpileModule(service, {
    compilerOptions: { module: ts.ModuleKind.CommonJS }
  }).outputText, serviceContext);
  const { readResults, readSummary } = serviceContext.exports;
  const scope = { band: 2, user_keyword: 'Li', agent_keyword: 'Ops', start: '2026-12-08', end: '2026-12-10' };
  const query = { ...initial, pageSize: 200, slot: '2026-12-08 20' };
  const signal = new AbortController().signal;
  await readSummary(scope, signal);
  const second = await readResults({...query, page: 2}, scope, signal);
  const last = await readResults({...query, page: 3}, scope, signal);
  assert.equal(second.page_size, 200);
  assert.equal(second.items.length, 200);
  assert.equal(second.items[0], 200);
  assert.equal(second.items.at(-1), 399);
  assert.equal(last.items.length, 5);
  assert.deepEqual(calls[0], {url: '/usage/summary', ...scope});
  assert.deepEqual(calls.slice(1).map(call => call.page), [3, 4, 5]);
  assert.ok(calls.slice(1).every(call => call.page_size === 100 && call.slot === query.slot &&
    Object.entries(scope).every(([key, value]) => call[key] === value)));
});
