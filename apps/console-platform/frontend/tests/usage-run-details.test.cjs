const {test} = require('node:test');
const assert = require('node:assert/strict');
const ts = require('typescript');
const source = require('node:fs').readFileSync(require.resolve('../src/modules/usage-analytics/state.ts'), 'utf8');
const context = {exports: {}};
require('node:vm').runInNewContext(ts.transpileModule(source, {
  compilerOptions: {module: ts.ModuleKind.CommonJS}
}).outputText, context);

test('missing output preserves known input with partial mark', () => {
  const { total, rate } = context.exports;
  assert.equal(total({inputs: 31, missing_output: 1, known_total: 31}), '31*');
  assert.equal(rate({inputs: 0, covered: 0, cached: 0}), '—');
  assert.equal(total({inputs: 0, outputs: 0, known_total: 0}), '0');
});
