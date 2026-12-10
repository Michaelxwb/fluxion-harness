---
design_template: frontend
requirement: audit-list-performance
status: draft
---

# 审计列表性能优化 · 前端设计

## 1. 目标与现状

打开 `/audits` 时先加载主列表，用户打开 Trace 后再加载该 Trace 的明细。主列表的筛选、页码和选项由现有页面状态负责，Trace 和出网明细各自使用侧栏状态。

`AuditPage` 当前始终挂载 Trace 侧栏。`AuditTraceSideSheet` 在判断关闭之前就调用 `useAuditList`，而该 Hook 会在查询变化时重新加载。初始的 `traceId=null` 和用户关闭侧栏后的 `traceId=null` 都会发出一条 `view=detail&page_size=100` 的请求，且缺少 Trace 条件。[页面挂载点](../../../../apps/console-platform/frontend/src/modules/audit-observability/pages/AuditPage.tsx) · [侧栏查询](../../../../apps/console-platform/frontend/src/modules/audit-observability/components/AuditTraceSideSheet.tsx)

## 2. 组件与请求生命周期

由 `AuditPage` 根据 `traceId` 是否有值挂载 Trace 侧栏，关闭回调清空选择并卸载侧栏。出网明细继续由独立的 `egressQuery` 条件挂载。两个入口复用现有 `AuditTraceSideSheet`、`useAuditList` 和 `auditService.listAudits`。

具体改动位于页面渲染区的第一个侧栏实例。第二个实例打开出网明细时传入的 `traceId` 本来就是 `null`，其有效输入是 `egressQuery`。在页面选择挂载实例，可以让组件内的 Hooks 保持每次渲染都按相同顺序调用。

```tsx
{traceId !== null && (
  <AuditTraceSideSheet traceId={traceId} onClose={() => setTraceId(null)} />
)}
```

| 操作 | 审计列表端点上的请求 | 界面 |
| --- | --- | --- |
| 进入审计页 | 主列表请求一次，侧栏请求零次 | 按当前 URL 筛选显示列表；默认进入操作视图。 |
| 筛选、翻页、刷新或列表重试 | 按现有主列表查询发起请求，附 `include_filter_options=true` | 重置或保留页码遵循现有规则，两个下拉按返回的选项显示。 |
| 点 RUN 行的 Trace ID | 一次 `view=detail` 请求，带该行的 `trace_id`，使用现有 Trace 页大小 | 侧栏显示此 Trace 的记录和总数，主列表保持原页及筛选。 |
| 关闭 Trace，再打开另一条 | 关闭发起零次请求；再打开按新 Trace 查询 | 以新挂载实例显示加载和结果，旧实例的迟到响应无法写入新侧栏。 |
| 点出网次数，或翻出网明细 | 带 `view=detail`、`audit_type=EGRESS` 及相应 Run 或 Task 条件，出网翻页只改侧栏页码 | 逐条显示出网记录、业务追踪号和现有分页。关闭后回到原列表。 |
| Trace 查询失败并重试 | 使用当前 Trace 条件重试 | 沿用 SideSheet 的加载、空态、错误重试与成功展示。 |

关闭时的卸载针对渲染和发起请求，已经发出的 HTTP 请求可能正常完成。侧栏同一挂载周期内仍由 `useAuditList` 的请求序号处理竞态。保留公共 `DetailSideSheet` 的 X、Esc、标题与记录列表，以及 RUN/审计详情的独立入口。

筛选选项继续随主列表请求返回。资源类型下拉只有在存在多个选项或已有选择时出现，执行结果下拉需要选项或已有选择，这两处都需要选项先到达才能呈现现有界面。[筛选栏](../../../../apps/console-platform/frontend/src/modules/audit-observability/components/AuditFilterBar.tsx)

## 3. 验证

复用现有审计组件套件的真实前端构建与 mock API。在导航前开始记录 `GET /api/v1/audits` 的查询参数，按下表区分请求来源。这样可以同时识别合法的步骤视图和意外的全量明细查询。[组件测试入口](../../../../e2e/tests/audit-observability-ui.spec.ts)

| 入口 | 必须观察到的参数 |
| --- | --- |
| 默认主列表 | `view=operation`、`page=1`、`include_filter_options=true`，无审计类型。工具类型深链的主列表使用 `view=detail&audit_type=TOOL`，同样携带选项。 |
| 点击 RUN 的 Trace | `view=detail`、`trace_id=<当前选择>`、第一页与 `TRACE_PAGE_SIZE`。服务层省略选项参数。该入口独立于主列表的关键词和页码。 |
| 点击 Run / Task 的出网摘要 | `view=detail&audit_type=EGRESS`，继承主列表生效的筛选，侧栏从第一页开始。任务组只传 `task_id`；Run 级组只传 `run_id`。 |

一次回归覆盖点击和迟到响应。先等待主列表可见。点击 Trace A，收到其请求后扣住响应；关闭并点击 Trace B，让 B 先完成，再放行 A。待 A 请求结束，确认打开的侧栏仍显示 B 的标题和 B 独有的动作。关闭 B 并手动刷新主列表，以刷新完成作为最后的观察点。整个窗口的请求序列应为「主列表、Trace A、Trace B、主列表刷新」，其中无范围限制的明细请求为零。使用实际请求事件和已渲染记录作同步点，避免用固定等待时间判断零请求。出网入口在现有下钻用例中断言相应的 Run 或 Task 参数。

```sh
make acceptance-e2e DOMAIN=audit-observability-ui
```

该域是使用 mock API 的前端组件回归。真实构建产物连接实际 Console 服务与隔离数据后的浏览器验收见 [S-01、S-02、S-03、E-01](audit-list-performance.scenarios.md)。

## Spec Compliance Matrix

| Spec | 设计落点 | 验证 |
| --- | --- | --- |
| `frontend/harness-frontend#RULE-front-001` | §2 组件通过现有 Hook 和服务层请求 | S-02、组件回归 |
| `ui/harness-ui#RULE-002` | §2 主列表保留两种粒度与返回入口 | S-01、S-03 |
| `ui-detail/harness-ui-detail#RULE-ui-detail-001` | §2 复用公共侧栏及关闭行为 | S-02、E-01 |
| `test/harness-test#RULE-test-001` | §3 请求行为用组件回归，真实浏览器流程人工验收 | S-01、S-02、S-03、E-01 |
