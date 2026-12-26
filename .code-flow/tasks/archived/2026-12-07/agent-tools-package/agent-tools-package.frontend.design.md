---
design_template: frontend
---

# Agent Tools 统一包 · 现有前端调用与回归

## 1. 文档控制

v0.8 · 2026-12-26 · 待复核。前端维护者核对现有页面，Gateway 和 Console 维护者核对各自的授权投影，测试负责人记录浏览器观察。本期没有前端开发任务。TASK-023 汇总 S-06、B-05 的对照范围和已测结果。

[需求](agent-tools-package.prd.md) · [后端设计](agent-tools-package.backend.design.md) · [人工场景](agent-tools-package.scenarios.md) · [任务拆解](agent-tools-package.md) · [现状与限制](agent-tools-package.review.md)

## 2. 需求分析

### 2.1 需求概述

US-02 / FEAT-02 的后端读取优化会经不同接口到达 WebChat 和 Console。使用同一版本的前端分别连接基线与候选服务，按用户在每个入口原本可见的内容和已有操作验证等价性。企微仍使用原对话入口。

### 2.2 功能方案

| 任务 | 保持不变的用户体验 | 对照场景 |
|---|---|---|
| TASK-008 本人和管理任务查询 | 后台任务分页、批量进度、文件提示、管理详情子任务及原有授权操作 | S-06、B-05，聊天侧另见 S-03、E-06 |
| TASK-017 定时计划查询 | 计划名称、状态、时间、最近触发、待办提示、原筛选及分页 | S-06、B-05，聊天侧另见 S-02 |

### 2.3 范围与边界

不改组件、路由、样式、文案、语言包、客户端类型、权限、请求参数或刷新策略。不新增详情补查、缓存、轮询、兼容分支或企微交互。Worker 内部给智能计划使用的摘要查询和工具装配无直接浏览器调用，分别用 B-02 及后端契约测试核对。业务结论、回执显示和现有字段差异列入[独立评审范围](agent-tools-package.prd.md#6-范围与边界)，本轮不修正，也不将缺陷写成长期要求。

### 2.4 验收条件

NFR-01～04 同时适用。在每个入口分别核对相同角色和样本下的列表、详情、操作、权限、空态与错误表现。浏览器请求不增加，交互性能不退化。整体性能提升及数据库逻辑读取下降由[后端对照](agent-tools-package.backend.design.md#测试与性能)证明。

#### 2.4.1 验证环境假设

使用真实构建、浏览器、Gateway、Console、Worker、鉴权及隔离数据。准备普通账号与同租户管理账号、多页数据、零记录助手、部分失败的批量任务、仅直接子任务有文件的样本及缺少当前修订的计划。固定窗口、语言、时区和网络条件，分开记录正常与限速、离线试验。缺少环境时由测试负责人标记未测。

## 3. 前端技术设计

### 3.1 现状与边界

前端路径相对 `apps/console-platform/frontend/src/modules`。以下为已有链路，按各自的入口核对。

| 消费方与代码依据 | 服务端实际读取 | 不能改变的边界 |
|---|---|---|
| WebChat 的 `webchat/services/taskCenterApi.ts`、`task-center/backgroundState.ts` | Gateway 的 `application/task_center.py` 和 `worker_client.py` 将本人、授权 Agent、后台任务范围及分页传给 Worker `api/tasks.py` | 仅投影 `TaskCenterTaskItem` 及原页数据。详情另走 `/internal/executions/{execution_id}`，包含原有子任务分页，不能假定它调用 `TaskService.detail` |
| Console 的 `task-schedule/services/tasks.ts`、`TaskPage.tsx` 和 `TaskDetailSideSheet.tsx` | Console 的 `infrastructure/worker_client.py` 使用 Worker `api/admin_tasks.py`，列表共用 `list_payloads`，详情经 `TaskService.detail` 和 `execution_facts`，再经 Console `application/task_view.py` 投影 | 管理范围沿用现有权限。子任务编号、状态、条目标识、创建时间仍供投影使用，保留管理端独有的事实与快照脱敏 |
| WebChat 的 `task-center/taskCenterState.ts`、`ScheduleListPanel.tsx` | Gateway 的 `_collect_schedules` 按 Worker 页收集用户计划，再按授权范围及模式过滤、去重和分页。列表与徽标另有并行请求 | WebChat 页总数按本入口过滤后的结果核对。不得将单次 Worker 请求成本当作整个用户操作的成本 |
| Console 的 `task-schedule/services/schedules.ts`、`SchedulePage.tsx` | Console 的 `worker_client.list_schedules` 调用 `/internal/schedules`，与上述计划查询共用 `ScheduleReadService.list_page`，经 `application/schedule_view.py` 投影 | 沿用原修订缺失处理、总数、时间与历史展示，不为填满一页追加请求。管理操作另走既有授权流程 |

### 3.2 技术选型

沿用现有 React、TypeScript、Semi Design、共享 HTTP 客户端和模块服务层。按各入口独立比较，避免强行统一管理端与普通用户的可见字段或计数。

### 3.3 页面与路由结构

WebChat 从 `TaskCenterPage` 进入后台任务或定时任务的列表及详情。Console 从后台任务、定时任务列表打开相应详情侧栏。路由与返回路径不变。

### 3.4 组件设计

`BackgroundTaskListPanel` 按原摘要显示文件标记、子任务进度及部分失败，详情由 `BackgroundTaskDetailPanel` 处理。计划列表与 `ScheduleDetailPanel` 保留原交互。Console 的 `TaskDetailSideSheet` 仍可从子任务列表选择记录。禁止在浏览器重新统计子任务或从附件反推执行结果。

### 3.5 组件接口契约

保留列表的 `items/page/page_size/total` 和既有可空字段。打开记录、翻页、改变筛选及刷新仍通过原回调交给控制器。管理摘要、聊天工具输出、WebChat 列表分别核对字段、顺序、值、空值及缺省行为。

### 3.6 状态与数据流

| 操作 | 失败、并发和清理 | 验证 |
|---|---|---|
| 打开、刷新、切换筛选与翻页 | 沿用原请求代次检查。过期响应不能覆盖新选择。保留当前错误提示与重试，徽标失败不影响已有计划列表 | B-05、控制器乱序测试 |
| 切换执行及查看文件 | 原身份和执行归属继续生效。沿用下载授权、失效处理和资源释放，读取失败不触发补发或重跑 | S-06、B-05、下载测试 |
| 切换聊天与任务中心 | 正常切换保留流式会话，沿用隐藏时的刷新约束和原有订阅清理。只读重试不重放写操作 | B-05、工作区测试 |

### 3.7 UI 状态

列表初次加载、无数据、失败和成功沿用已有状态。刷新失败与首次加载失败分别检查，已有内容及错误提示按原范围展示。详情按当前选择核对加载、无子任务或无历史、读取失败、读取成功。部分失败与无文件分别取现有样本，不通过删减样本规避差异。

### 3.8 样式方案

无样式或布局变更。原列表、详情侧栏、状态标签、时间格式和双语词条原样复用。

### 3.9 可访问性与浏览器验证

S-06 核对宽窄窗口、键盘进入与返回、焦点、中文及英文标签。B-05 观察迟到响应、空结果和重试。固定数据、角色、筛选、页数与并发，对首屏加载、翻页、打开详情和刷新分别记录请求数、传输量、从操作到可用的耗时及成功率，对比中位数和 P95。同一动作经过的 Gateway 分页、Worker 读取和 Console 的 `EntityNameService.enrich` 都计入该入口的操作成本。不得将数据库成本转移到客户端或减少展示内容。浏览器手测和后端基准分开报告。

## 4. 风险与依赖

### 4.1 风险

优先排查权限或分页范围改变、文件数量放大子任务统计、快速切换时串用旧记录。发现任何新增泄露、遗漏、额外请求或可重复退化，停止对应服务变更并回退该组实现。前端无新增发布、持久化格式、数据迁移或单独回滚步骤。

复用 `tests/gateway/test_async_task_center.py` 与 `test_scheduled_v2_task_center.py` 核对投影，在 `tests/frontend/` 下参考 `test_async_skill_background_task_center_ui.py`、`test_scheduled_v2_task_center_ui.py`、`test_scheduled_v2_history_artifacts_ui.py`、`test_scheduled_v2_console_ui.py` 和 `test_scheduled_v2_workspace.py` 的控制器、组件及工作区回归。人工场景单独执行，组件结果不能替代真实浏览器观察。

### 4.2 未决问题

没有阻塞实施的前端决策。真实服务下的调用成本与操作延迟待验证，由测试负责人记录，缺失时不能据此判定性能达标。

## Spec Compliance Matrix

| Spec/Rule | 设计约束 | 验证 |
|---|---|---|
| `frontend/harness-frontend#RULE-front-001` | §3.2 共享客户端和服务层 | S-06 |
| `frontend/harness-frontend#RULE-004` | §3.6 任务中心、身份与聊天并发隔离 | B-05 |
| `im/harness-im#RULE-006` | §3.1 授权投影与任务归属 | S-06、B-05 |
| `api/harness-api#RULE-api-001` | §3.5 分页封套和错误映射 | S-06、B-05 |
| `ui/harness-ui#RULE-ui-001` | §3.3 原列表与分页布局 | S-06 |
| `ui-detail/harness-ui-detail#RULE-ui-detail-001` | §3.4 复用详情侧栏 | S-06 |
| `time/harness-time#RULE-time-001` | §3.8 沿用原时间渲染 | S-06 |
| `i18n/harness-i18n#RULE-i18n-001` | §3.9 双语展示及错误提示 | S-06、B-05 |
| `test/harness-test#RULE-test-001` | §2.4 真实服务、浏览器与组件分层 | S-06、B-05 |
| `test/harness-test#RULE-002` | §3.6 等待现有异步操作完成再比较 | B-05 |
