---
design_template: frontend
---

# Agent Tools 统一包 · 现有任务详情展示

## 1. 文档控制

v0.6 · 2026-12-25 · 待评审。前端负责人维护 WebChat 任务中心，任务中心接口负责人核对投影，测试负责人验证浏览器及两种语言。

[PRD](agent-tools-package.prd.md) · [本轮复核](agent-tools-package.review.md#本轮复核) · [后端设计](agent-tools-package.backend.design.md) · [人工验收](agent-tools-package.scenarios.md) · [任务拆解](agent-tools-package.md)

## 2. 需求分析

### 2.1 需求概述

执行已结束时，用户仍需判断报告是否受阻、是否要处理、消息是否送达。只修正已授权用户看到的现有 WebChat 展示。普通用户仍能在企微完成查询与管理。

### 2.2 功能方案

| 功能 | 原体验编号 | 用户可见变化 |
|---|---|---|
| FEAT-05 结论 | 02、03 | 最近执行、历史和详情使用中性执行状态。另列业务结论，避免把「执行结束，业务受阻」显示成「成功」 |
| FEAT-06 回执 | 01、04、05 | 依据本次目标和分项回执显示送达、部分、未知、失败、未推送或静默。文件可下载不代表已送达 |

### 2.3 范围与边界

遵循[项目设计约束](agent-tools-package.prd.md#设计与变更约束)。沿用现有任务中心、鉴权、服务层、管理动作、详情布局、复制、下载及刷新。Console 已有结论组件，仅作回归。无新增页面、接口、入口、定时轮询、后台问答或权限。只展示服务端授权投影，不从正文推断状态或额外拉取历史填空。

### 2.4 验收条件

S-06 验证同一条记录在 WebChat 与 Console 的语义一致。S-02、E-03 关注受阻和恢复。E-01、E-02、E-05、E-06 分辨发送失败、未准入、部分回执和执行失败。B-01、B-05、B-06 验证静默、无结论、切换和纯文件。步骤见[人工场景](agent-tools-package.scenarios.md)。

#### 2.4.1 验证环境假设

真实前端构建、浏览器、Worker、Gateway、鉴权与隔离数据。使用有任务中心权限的账号和有管理查看权限的账号，准备多页、无执行、缺结论、部分送达及跨 Agent 的数据。按项目支持的浏览器、宽窄视口、中英文及键盘路径验证并记录设备。未具备账号、构建或故障条件时由测试负责人记录缺项。组件测试覆盖展示组合与迟到响应，浏览器由人工执行。

## 3. 前端技术设计

### 3.1 现状与边界

路径相对 `apps/console-platform/frontend/src/modules`。

| 已有事实 | 影响 |
|---|---|
| `task-schedule/services/schedules.ts` 已有 `ExecutionResult`。`TaskBasicDetails.tsx` 和 `ScheduleHistoryTable.tsx` 已用 `ExecutionResults.tsx`、`task.business.*`、`task.receipt.*` | 复用可空类型、文案及合适的展示逻辑，避免另造枚举或加载管理服务 |
| 契约 `FireItem/ExecutionDetail` 已有 `result_status/delivery_summary`，Gateway `application/task_center.py` 投影保留它们。`webchat/types.ts` 两个本地类型未声明 | 沿现有读面补全类型、夹具及 `executionAsFire` 选取字段。`LastFireSummary` 只有执行状态、ID 等，不能假定它有结论 |
| `webchat/task-center/labels.tsx` 的 `runDisplayStatus` 把 `COMPLETED` 一律映射为成功 | `ScheduleDetailPanel.tsx` 的 `FireRow`、`RunDetail`、`ScheduleMetrics` 均受影响。`ScheduleListPanel.LastFire` 只显示触发与执行，保留该能力边界 |
| `ScheduleMetrics` 根据当页是否全为成功给出统计，按所选执行的附件推断送达。`RunDeliveryList` 同样只读附件 | 文本、无文件、部分成功和较早选中项会误导。计划配置、最近提示、本次回执、单文件状态分开呈现 |

### 3.2 技术选型

沿用仓库的 React 18、TypeScript、Semi Design、react-i18next 和现有控制器。优先使用 `import type` 复用 `ExecutionResult`。折叠的分项明细仅在详情区域复用已有展示，避免把管理页样式及交互塞进行按钮。缺少的静态标签补到现有中英文词条，不另建映射服务。

### 3.3 页面与路由结构

`TaskCenterPage → ScheduleListPanel / ScheduleDetailPanel → ScheduleMetrics、FireHistory/FireRow、RunDetail`。沿用现有工作区切换和深链。导航、计划操作、后台任务分组和正在进行的聊天保持不变。

### 3.4 组件设计

| 组件 | 展示规则 |
|---|---|
| `RunStatusTag` | 呈现执行或触发状态。`COMPLETED` 使用「执行已结束」等中性文案。等待、取消、失败、跳过、未准入及无执行沿用各自含义 |
| `FireRow` | 已有执行时并列简短业务标签与回执摘要。无执行只说明触发事实。行内保持一个可聚焦的操作，不嵌套按钮或折叠控件 |
| `ScheduleMetrics` | 计划推送设置单列。最近执行仅使用 `last_fire.execution_id` 非空且相同的已载入历史或详情补充结论。没有匹配就只展示执行事实。统计写明当页范围，不把等待、跳过或缺失归为失败，不笼统写「全部成功」 |
| `RunDetail` | 按选中执行展示结论、正文、原因、下一步和回执。总回执以 `delivery_summary` 为准，有冲突提示和目标、正文、附件分项则保留。`RunFileList` 的个别文件状态和下载仍可用，避免把附件聚合当成总回执或重复列同一明细 |
| `executionAsFire` | 从当前详情构造显示项时带上两字段。详情到达后不能让旧行的空值或旧投递状态覆盖同执行的较新事实 |

### 3.5 组件接口契约

`FireItem`、`ExecutionDetail` 复用 `ExecutionResult` 的两个可空字段。`result_status` 取 `done/progress/blocked/needs_attention/no_change` 或空。`delivery_summary` 沿用 `status/items/intent_mismatch` 及分项 `kind/ordinal/status`。缺失或未知均安全展示，禁止宽松转换、解析模型正文或伪造默认结论。

原 `RunStatusTag` 继续接收执行和触发状态，`FireRow` 仍传入对应 Fire，`RunDetail` 从执行状态读取详情。业务和回执展示只消费所需字段，无新增写操作或回调。同步更新两端类型使用者、组件样本、无任务的空值及本地化键。按同一前端构建回滚，服务端和数据库无迁移。

### 3.6 状态与数据流

`services/taskCenterApi.ts` 的 `getSchedule/listFires/getExecution` 经共享客户端和 `taskCenterState.ts` 的 `createScheduleDetailController` 更新详情、历史和选中执行。沿用当前打开、刷新、翻页、选择触发的请求，单页展示按已加载条目和回执分项线性处理。不做逐行请求、跨页扫描或轮询。复用已有结果，禁止为凑齐摘要字段另发请求或维护一份兼容状态。

| 不变量及操作 | 中断或失败后 | 重试、并发与清理 | 验证 |
|---|---|---|---|
| 详情、历史按身份、Agent、计划和页归属 | 刷新失败保留同范围旧内容并标明过期。身份切换清空旧事实 | 每次异步返回核对对应 epoch。历史请求返回后重新核对当前选择再派生详情请求，丢弃过期响应。卸载解绑订阅 | B-05、控制器测试 |
| 选择、切换执行 | 旧正文与回执不得挂到新标题下。错误显示重试 | `executionEpoch` 和执行 ID 同时匹配，重试只读当前项。最近摘要不跟随选中项漂移 | B-05、乱序测试 |
| 业务结论与送达可独立缺失 | 无结论显示未知或未记录，无回执不肯定送达。等待时不制造失败或最终回执 | 按现有刷新重新读取，不触发补发、恢复或重新执行 | S-06、E-05、B-01 |
| 复制及下载 | 失败保留说明，不宣称已保存 | 同版本重试、单飞、释放 Blob URL，身份变化时丢弃迟到结果。保留权限校验 | S-06、下载回归 |

TASK-016 仅消费任务中心已有契约。任务列表的 HTTP 分页、总数、前端页大小与跳页方式保持原样。智能计划执行时的任务查询变化不得引发管理页改参、补查、摘要轮询或额外打开详情。与变更前用相同账号、页数和操作核对首屏、切换及刷新请求数和耗时。

### 3.7 UI 状态

| 视图 | 加载 | 空 | 错误 | 成功 |
|---|---|---|---|---|
| 计划与最近摘要 | 沿用加载提示 | 无运行记录 | 明示加载失败并可重试 | 显示配置和可证实的最近事实 |
| 历史 | 初次占位，刷新保留同范围内容 | 无本页记录 | 显示重试，保留已有内容的范围 | 区分触发、执行、结论、回执 |
| 执行详情 | 切换时清除旧内容并显示加载 | 跳过或准入失败给出原因，无附件时不伪造文件 | 读取失败可重试，业务失败单独展示 | 已有结论按服务端展示，独立显示正文、文件及分项回执 |

### 3.8 样式方案

沿用任务中心标签、文字层级、现有样式类和主题 token。长目标名及长原因可换行，窄屏维持可读顺序，不以颜色作为唯一区分。时间继续走 `DateTimeText`。

### 3.9 可访问性与浏览器验证

原生按钮和展开控件支持键盘，保留焦点和错误提示。辅助名称同时说明当前执行与已知结论。无权限、未知状态和中英文长文案均不得暴露原始配置或引发白屏。组件断言针对可见文字、交互和语义。对相同页数、分项数和用户动作，比较请求数、渲染和交互延迟。与后端按同一操作核对数据库 I/O，禁止把查询成本转移到浏览器。

## 4. 风险与依赖

### 4.1 风险

优先验证三处误报。跨记录串用结论看 B-05，空结论被当成功看 S-06，单个附件已送达掩盖整体失败看 E-05。复用 `tests/frontend/test_scheduled_v2_task_center_ui.py` 和 `tests/frontend/test_scheduled_v2_history_artifacts_ui.py` 的实际控制器、React 渲染和下载夹具，补业务结论与回执组合、乱序选择和双语用例。`tests/gateway/test_scheduled_v2_task_center.py` 验证投影。保留 `tests/frontend/test_scheduled_v2_console_ui.py` 及 `tests/frontend/test_async_skill_background_task_center_ui.py` 的相邻回归。

### 4.2 未决问题

最近摘要无对应已加载执行时，建议仅显示中性执行状态。产品与前端负责人用 B-05 核对。此项不阻塞既有读面修正。若要求列表行始终有独立业务结论，须单独评审摘要契约，不能逐行请求。

## Spec Compliance Matrix

| Spec/Rule | 设计落点与约束 | 验证 |
|---|---|---|
| `frontend/harness-frontend#RULE-front-001` | §3.6 现有服务层与共享客户端 | 控制器测试 |
| `frontend/harness-frontend#RULE-004` | §3.6 身份隔离、切换和流式聊天保留 | B-05 |
| `ui/harness-ui#RULE-ui-001` | §3.8 复用现有组件与主题 | S-06 |
| `im/harness-im#RULE-006` | §3.6 保留可信主体与授权范围 | B-05 |
| `im/harness-im#RULE-015` | §3.4 执行、文件与交付独立 | E-05 |
| `worker/harness-worker#RULE-003` | §3.4 区分静默、未推送与未知 | B-01 |
| `worker/harness-worker#RULE-007` | §3.5 依据真实业务字段展示 | S-02 |
| `api/harness-api#RULE-api-001` | §3.6 复用已有封套和错误映射 | 读取失败测试 |
| `time/harness-time#RULE-time-001` | §3.8 使用已有时间展示 | S-06 |
| `i18n/harness-i18n#RULE-i18n-001` | §3.9 双语及未知回退 | S-06 |
| `test/harness-test#RULE-test-001` | §2.4 组件与真实浏览器分层 | S-06、B-05 |
| `test/harness-test#RULE-002` | §3.6 等待最终响应再断言 | 乱序测试 |
