"""Compile the real audit column factory and render its related-object cells.

React, Semi and locale files are real; callback invocation checks wiring only.
DOM interaction, themes and layout remain manual browser acceptance scenarios.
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

ENTRY = r"""
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createInstance } from 'i18next';
import { buildAuditTableProps } from '__TABLE__';
import zh from '__ZH__';
import en from '__EN__';

function findLink(node, prefix = 'audit-link-') {
  if (!React.isValidElement(node)) return undefined;
  if (node.props.testId?.startsWith(prefix)) return node;
  for (const child of React.Children.toArray(node.props.children)) {
    const link = findLink(child, prefix);
    if (link) return link;
  }
}

export async function renderCases() {
  const i18n = createInstance();
  await i18n.init({
    lng: 'zh-CN', fallbackLng: 'zh-CN',
    resources: { 'zh-CN': { translation: zh }, 'en-US': { translation: en } },
    interpolation: { escapeValue: false }
  });
  const results = {};
  const noop = () => {};
  // Reuse the same instance across switches to catch cached translations.
  for (const locale of ['zh-CN', 'en-US', 'zh-CN']) {
    await i18n.changeLanguage(locale);
    const opened = [];
    const props = buildAuditTableProps({
      items: [], loading: false, page: 1, pageSize: 15, total: 0, failed: false,
      t: i18n.t.bind(i18n), onPageChange: noop, onOpenEgress: noop,
      onOpenTrace: id => opened.push(['trace', id]), onRetry: noop, onReset: noop,
      onOpenRun: id => opened.push(['run', id]),
      onOpenTask: id => opened.push(['task', id]),
      onOpenDetail: record => opened.push(['detail', record.auditId])
    });
    const related = props.columns.find(column => column.title === i18n.t('audit.columns.related'));
    const base = {
      auditId: 'audit-1', auditType: 'EGRESS', action: 'GET /example',
      resultStatus: 'SUCCESS', taskId: 'task-123456789', target: 'AGENT/agent-123456789'
    };
    const cases = {
      task: {}, tool: { auditType: 'TOOL' }, model: { auditType: 'MODEL' },
      failed: { resultStatus: 'FAILED' },
      taskRun: { auditType: 'RUN', summary: 'Scheduled report', egressCount: 3 },
      taskTraced: { auditType: 'RUN', traceId: 'trace-456' },
      taskRunFailed: { auditType: 'RUN', resultStatus: 'FAILED', summary: null },
      wecom: { auditType: 'RUN', runId: 'run-123456789', taskId: undefined, action: 'WECOM' },
      webchat: { auditType: 'RUN', runId: 'run-123456789', action: 'WEBCHAT' },
      both: { auditType: 'RUN', runId: 'run-123456789', action: 'WECOM' },
      bothEvent: { runId: 'run-123456789' },
      unknown: { auditType: 'RUN', runId: 'run-123456789', action: 'OTHER_CHANNEL' },
      noChannel: { auditType: 'RUN', runId: 'run-123456789', action: '' },
      missing: { taskId: undefined },
      config: { auditType: 'CONFIG', taskId: undefined }
    };
    for (const [id, changes] of Object.entries(cases)) {
      const node = related.render(undefined, { ...base, ...changes });
      const link = findLink(node);
      const before = opened.length;
      link?.props.onClick();
      const relatedOpened = opened.slice(before);
      const traceNode = props.columns[0].render(changes.traceId, { ...base, ...changes });
      const traceBefore = opened.length;
      findLink(traceNode, 'audit-trace-')?.props.onClick();
      results[`${locale}/${id}`] = {
        markup: renderToStaticMarkup(node), opened: relatedOpened, traceOpened: opened.slice(traceBefore),
        traceMarkup: renderToStaticMarkup(props.columns[0].render(changes.traceId, { ...base, ...changes })),
        actionMarkup: renderToStaticMarkup(
          props.columns.find(column => column.dataIndex === 'action')
            .render(undefined, { ...base, ...changes })
        )
      };
    }
  }
  return results;
}
"""

HARNESS = """
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
Object.defineProperty(globalThis, 'navigator', { value: { language: 'zh-CN' }, configurable: true });
globalThis.document = { cookie: '' };
globalThis.window = { location: { pathname: '/audits', search: '', assign: () => {} } };
const mod = await import('./render.mjs');
console.log(JSON.stringify(await mod.renderCases()));
"""


def _run(argv: list[str], cwd: Path) -> str:
    result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.fixture(scope="module")
def rendered(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    node = shutil.which("node")
    esbuild = FRONTEND / "node_modules/.bin/esbuild"
    if node is None or not esbuild.exists():
        pytest.skip("Install frontend dependencies and Node to run the rendering regression")
    work = tmp_path_factory.mktemp("audit-source-render")
    (work / "node_modules").symlink_to(FRONTEND / "node_modules", target_is_directory=True)
    entry = ENTRY.replace(
        "__TABLE__", str(SRC / "modules/audit-observability/components/AuditTable.tsx")
    ).replace("__ZH__", str(SRC / "locales/zh-CN.json")).replace(
        "__EN__", str(SRC / "locales/en-US.json")
    )
    (work / "entry.tsx").write_text(entry, encoding="utf-8")
    _run([
        str(esbuild), str(work / "entry.tsx"), "--bundle", "--platform=node",
        "--format=esm", "--jsx=automatic", f"--outfile={work / 'render.mjs'}",
        "--log-level=warning",
        "--banner:js=import { createRequire } from 'node:module'; "
        "const require = createRequire(import.meta.url);",
    ], work)
    (work / "harness.mjs").write_text(HARNESS, encoding="utf-8")
    return json.loads(_run([node, str(work / "harness.mjs")], work))


@pytest.mark.parametrize("locale,label", [("zh-CN", "后台任务"), ("en-US", "Background task")])
@pytest.mark.parametrize("case", ["task", "tool", "model", "failed"])
def test_task_sources_and_callback(rendered: dict[str, Any], locale: str, label: str, case: str) -> None:
    result = rendered[f"{locale}/{case}"]
    assert label in result["markup"]
    assert 'class="audit-target-link"' in result["markup"]
    assert 'title="' in result["markup"] and "task-123" in result["markup"]
    assert "flex:none" in result["markup"]
    assert result["opened"] == [["task", "task-123456789"]]


@pytest.mark.parametrize("case", ["wecom", "webchat", "both", "bothEvent", "unknown", "noChannel"])
def test_run_priority_and_channels(rendered: dict[str, Any], case: str) -> None:
    result = rendered[f"zh-CN/{case}"]
    assert "后台任务" not in result["markup"]
    assert result["opened"] == [["run", "run-123456789"]]
    if case in {"wecom", "both"}:
        assert "企业微信" in result["markup"]
    elif case == "webchat":
        assert "WebChat" in result["markup"]
    elif case == "unknown":
        assert "OTHER_CHANNEL" in result["markup"]
    else:
        assert "flex:none" not in result["markup"]


def test_missing_and_config_keep_existing_behavior(rendered: dict[str, Any]) -> None:
    assert rendered["zh-CN/missing"]["markup"] == "-"
    assert rendered["zh-CN/missing"]["opened"] == []
    config = rendered["zh-CN/config"]
    assert "后台任务" not in config["markup"]
    assert config["opened"] == [["detail", "audit-1"]]


@pytest.mark.parametrize("locale", ["zh-CN", "en-US"])
def test_task_run_summary_and_trace_identity(rendered: dict[str, Any], locale: str) -> None:
    task = rendered[f"{locale}/taskRun"]
    assert "Scheduled report" in task["actionMarkup"]
    assert "3" in task["actionMarkup"]
    assert "audit-run-egress" in task["actionMarkup"]
    assert task["traceMarkup"] == "—"
    assert task["traceOpened"] == []
    assert "copy-button" in task["markup"]
    assert task["opened"] == [["task", "task-123456789"]]
    traced = rendered[f"{locale}/taskTraced"]
    assert "trace-456" in traced["traceMarkup"]
    assert traced["traceOpened"] == [["trace", "trace-456"]]
    fallback = rendered[f"{locale}/taskRunFailed"]["actionMarkup"]
    assert ("后台任务执行" if locale == "zh-CN" else "Background task execution") in fallback
