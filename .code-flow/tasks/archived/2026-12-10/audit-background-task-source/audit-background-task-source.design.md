---
design_template: lite
---

# 运行审计后台任务来源标签设计

> 日期：2026-12-10
> 状态：已批准（2026-12-10，用户回复“继续”）
> 需求基线：`audit-background-task-source.prd.md`，US-01 / FEAT-01

## 1. 文档控制

本需求为前端局部展示改动，使用单份设计。用户已确认设计与人工验收场景，进入任务拆解。

## 2. 需求分析

### 2.1 目标与功能

运行审计的关联对象列显示 `任务 <短 ID> [后台任务]`，使定时调度及其他后台执行产生的记录具有明确来源标识。标签外观与现有“企业微信”一致。

### 2.2 范围与边界

覆盖操作视图中的任务关联审计，以及筛选工具、模型调用后展示的任务关联明细。来源标签不取决于执行结果。继续使用现有任务深链与列表组件。

不增加筛选、调度类型区分、后台任务汇总行或导出字段，不修改后端、数据库或执行链路。

### 2.3 验收条件与环境

人工场景见 `audit-background-task-source.scenarios.md` 的 S-01～S-03、E-01、B-01～B-02。

真实浏览器验收需要：包含本次变更的 Console 构建、真实 API 服务，以及可查看审计和任务的账号；至少有定时任务执行产生的出网记录、工具或模型调用记录，以及企业微信 Run 记录。缺少某类数据时记录未覆盖项，不以构造页面数据替代真实链路验收。本阶段不执行人工验收。

## 3. 技术设计

### 3.1 当前证据

- `AuditTable.tsx` 的关联对象列按 Run → Task → CONFIG → 空值顺序展示。
- Run 分支仅在 `auditType === 'RUN'` 时将 `action` 作为渠道传入 `auditSourceLabel`。
- 工具、出网、模型审计的后端投影已有 `run_id` / `task_id`，服务层映射为 `runId` / `taskId`。Task 是执行对象，不需要从提问内容、Trace 或渠道推测。
- 现有 `.audit-target` / `.audit-target-link` 布局支持链接收缩和标签完整展示。

### 3.2 来源与关联对象决策

| 当前行数据 | 关联对象 | 来源标签 |
|---|---|---|
| 有 runId，且为 RUN 行 | 运行链接 | 现有渠道翻译；未知渠道仍按现有规则展示 |
| 有 runId，非 RUN 行 | 运行链接 | 沿用现有行为，不新增标签 |
| 无 runId，有 taskId | 任务链接 | 后台任务 / Background task |
| Run 与 Task 同时存在 | 运行链接 | 严格按以上 Run 规则，不叠加后台任务标签 |
| 无 Run/Task，CONFIG 行 | 资源链接 | 无来源标签 |
| 无 Run/Task，其他行 | `-` | 无来源标签 |

标签表示所展示执行对象的来源。原始企微 Run 创建了任务，或与任务共享 Trace，均不改变该 Run 的渠道标签。手动提交和定时触发的后台执行统一显示“后台任务”。

### 3.3 组件与词条

- 在 `AuditTable.tsx` 提取现有来源标签为小型内部组件，Run 与 Task 分支复用，避免复制一套视觉样式。
- Task 分支采用与 Run 分支一致的 `.audit-target` / `.audit-target-link` 包装；保留原 `EntityLink` 点击处理、测试标识与完整标题。
- 来源标签使用既有主题色变量、边框及字号，不可收缩；链接允许单行省略。拆出的函数保持职责单一，满足项目函数长度约束。
- 在两份扁平 locale JSON 中新增静态引用词条 `audit.source.BACKGROUND_TASK`：中文“后台任务”，英文“Background task”。该标识属于展示来源，不加入仅表示 Run 渠道的 `AUDIT_SOURCE_DOMAIN`，也不改写后端 action。
- 文案由当前渲染注入的 `t` 获取，语言切换即时生效。

### 3.4 接口与性能

继续使用现有 `AuditListItem`。不新增字段或网络请求；每个单元格仅增加固定量的展示判断与 DOM。

### 3.5 自动验证建议

- 在现有审计表格测试体系补充后台标签及关联对象优先级回归，覆盖 Task 行、Run 行、同时含两种关联、无关联、不同执行状态。
- 新增 `tests/frontend/test_audit_background_task_source_ui.py`，复用仓库现有 pytest 驱动真实 esbuild、Node、React 静态渲染的方式，验证共享标签实际渲染并直接调用链接回调；真实 DOM 点击与布局另由人工场景验证。
- 运行 `tests/frontend/test_audit_table_contract.py`、`tests/frontend/test_audit_i18n_contract.py`，检查既有入口及词条完整性。
- 在前端目录执行 `npm run build`，验证类型与生产构建。
- 不以源码契约或构建通过代替真实浏览器验收。

## 4. 风险与依赖

英文标签更长，B-02 验证窄列及中英文主题展示。双关联记录按既有 Run 优先规则处理，B-01 由自动回归覆盖该数据边界；不因共享 Trace 反向推断来源。

## Spec Compliance Matrix

| Spec/Rule | 设计落点 | 验收场景 | 状态 |
|---|---|---|---|
| `ui/harness-ui#RULE-ui-001` | 复用 Semi、EntityLink 与来源标签样式 | S-01、S-03、B-02 | applied |
| `ui/harness-ui#RULE-002` | 保留操作/调用明细粒度，不调整导出 | S-01、S-02 | applied |
| `ui/harness-ui#RULE-003` | 在现有 RemoteTable 列渲染内扩展 | S-01 | applied |
| `i18n/harness-i18n#RULE-i18n-001` | 双语扁平词条、本次渲染取译文 | B-02 | applied |
| `frontend/harness-frontend#RULE-front-001` | 继续消费现有 service 数据，不新增组件请求 | S-01、S-02 | applied |


## 2026-12-10 设计修订

TASK-001 的标签设计已实施。FEAT-02 扩展为全栈运行汇总，原“无后端修改/不调整聚合”的边界由同目录 frontend.design.md、backend.design.md 替代。用户本轮已明确授权直接修订设计并实施、部署和 Chrome 验证。
