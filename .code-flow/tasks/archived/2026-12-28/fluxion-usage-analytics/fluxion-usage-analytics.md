---
{"version":1,"requirement":"fluxion-usage-analytics"}
---
# Tasks: fluxion-usage-analytics

需求范围、前后端设计和人工验收场景以本目录中的当前文档为准。依赖顺序为 TASK-001 → TASK-002 → TASK-003。TASK-004 在 TASK-002 后可展开。TASK-005 依赖 TASK-003。TASK-006 在 TASK-004、TASK-005 合入同一工作区后完成。

Tests 使用仓内既有测试入口。涉及持久化的测试走隔离数据库。真实浏览器、目标供应商和历史覆盖按 [人工场景](fluxion-usage-analytics.scenarios.md) 执行并记录。

## 2026-12-29 终验与代码审查记录

- **交付范围**　用量分析使用新版概览页签。Run 链接打开现有详情，管理员沿用现有导出。声明测试已移除随「聊天与用量」页签撤回而删除的测试入口。
- **自动化复核**　用量结果、统计、导出以及前端契约共 63 项通过，前端状态 8 项通过，TypeScript 类型检查通过。TASK-004 和 TASK-006 按更新后的声明测试执行 `task finish`，均通过。6 项任务均为 `done`，Spec Delta 预检查无变更。
- **本地 Chrome 与 Docker**　复用 2 个用户、2 个 Agent 的 3 条真实 WebChat 请求。7 组过滤的请求数、总 Token、缓存命中率和列表一致。热力图小时筛选与顶部条件取交集，命中、空小时、清除后的列表条数依次为 1、0、1，顶部指标保持原值。用户及 Agent 汇总可下钻。Trace 打开对应的既有 Run 详情，原导出 ZIP 内的 `report.json` 包含同一 Run ID、Trace ID 与缓存字段。
- **主线移植复核**　基线为 `57255896`。在隔离 PostgreSQL 和 Redis 中运行用量、模型采集、现有导出和前端契约回归，118 项通过。另有 8 项前端状态测试通过，Console 生产构建、Ruff、mypy 和双语词条检查通过。Alembic 单 head 为 `0074`。
- **PR #81 回归**　英文页签、图表颜色、仪表盘组件、日志和配置盘点已按现有契约复核。S-45 只更新用量变动涉及的三个文件指纹。Runtime 共享 ORM 文件仅在模型调用审计表新增缓存量和派发状态，Memory 表及服务行为保持原样。Provider 变更限于读取和透传用量，模型仍由原调用方显式选择。Worker 图片回归在进入容量预占后注入截止，继续验证迟到授权只归还一次且无派发。静态及 Provider 回归 60 项通过，隔离 PostgreSQL/Redis 的 S-45、Worker、用量、导出和 schema 回归 52 项通过。
- **待确认**　完整人工验收和代码审查结论。真实供应商流式与非流式逐字段对账、超过一页的真实样本翻页仍在对应人工场景中。

## TASK-001: 采集并持久化逐次模型输入、输出和缓存用量

- **Status**: done
- **Depends**:
- **Source**: fluxion-usage-analytics.prd.md#feat-04-token-与缓存口径, fluxion-usage-analytics.backend.design.md#2-采集和用量语义, fluxion-usage-analytics.backend.design.md#4-发布质量与验收边界
- **Scenarios**: S-04, B-02, E-01
- **Spec-Refs**: model/harness-model#RULE-model-001, persistence/harness-data#RULE-data-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/model/**, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/model_call_trace.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/audit_writer.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, migrations/versions/**, tests/agent_core/test_openai_provider.py, tests/agent_runtime/test_model_usage_audit.py, tests/agent_runtime/test_capacity_webchat_provider_pool.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "provider-usage",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_core/test_openai_provider.py"],
    "timeout": 120
  },
  {
    "id": "runtime-audit",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_model_usage_audit.py", "tests/agent_runtime/test_capacity_webchat_provider_pool.py"],
    "timeout": 300
  }
]
```

### Description

交付 FEAT-04 的事实采集。复用 OpenAI 兼容响应的整包与 SSE 解码路径，沿现有审计 attempt 归属持久化。迁移向现有模型审计表追加可空用量与上游派发事实，历史记录保留未知。

### Checklist

- [x] 覆盖完整响应、SSE 尾包及 JSON 回落。通过既有模型参数支持端点按需配置 usage 协商。
- [x] 验证缓存字段别名、双字段冲突、显式零、缺失、非法数值和重复快照。错误用量字段保留可观测性。
- [x] 在真实 PostgreSQL 验证迁移后旧行仍可读，输入、输出、缓存与派发事实对应同一租户、Run 及 attempt；验证重试、未发送、中断和续跑的记录语义。
- [x] 将真实供应商核验留在独立人工场景 S-04。

### Spec Delta

```json
[]
```

### Log

- [2026-12-28] created
- [2026-12-28T06:37:26.399Z] started tests=1d9a3860fbe5

### Verification

- 尚未执行
- 2026-12-28T06:38:56.785Z FAIL commands=0/1 executed=1 deduped=0 elapsed=18463ms tests=1d9a3860fbe5 head=a652752ca293 dirty=1
  - provider-usage-and-runtime-audit FAIL exit=1
- 2026-12-28T06:40:01.645Z FAIL commands=0/1 executed=1 deduped=0 elapsed=5074ms tests=1d9a3860fbe5 head=a652752ca293 dirty=1
  - provider-usage-and-runtime-audit FAIL exit=1
- 2026-12-28T06:40:47.507Z PASS commands=2/2 executed=2 deduped=0 elapsed=26221ms tests=f65d650567d6 head=a652752ca293 dirty=1 tests-changed
  - provider-usage PASS exit=0
  - runtime-audit PASS exit=0
## TASK-002: 实现 Run 用量口径、输入档位和四维分页查询

- **Status**: done
- **Depends**: TASK-001
- **Source**: fluxion-usage-analytics.prd.md#feat-01-查询与列表, fluxion-usage-analytics.prd.md#feat-02-趋势热力图与用量分档, fluxion-usage-analytics.backend.design.md#1-方案与数据归属, fluxion-usage-analytics.backend.design.md#2-采集和用量语义, fluxion-usage-analytics.backend.design.md#3-查询和接口
- **Scenarios**: S-01, B-01, B-02, B-04, E-01, E-02
- **Spec-Refs**: api/harness-api#RULE-api-001, persistence/harness-data#RULE-data-001, time/harness-time#RULE-time-001, i18n/harness-i18n#RULE-i18n-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api/usage.py, apps/console-platform/backend/src/muad_console_platform/api/router.py, apps/console-platform/backend/src/muad_console_platform/application/usage_*.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/usage_*.py, config/api-messages.yaml, tests/console_platform/test_usage_results_api.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "usage-results-postgresql",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/console_platform/test_usage_results_api.py"],
    "timeout": 300
  }
]
```

### Description

交付 API-02 和共享请求级用量投影。按租户与 Run 聚合尝试，使用请求创建时间。聚合、分档、数值覆盖与 Skill 的 Run 关联均在此任务形成可复用查询层。为后续图表和详情提供同一口径。

### Checklist

- [x] 统一计算输入、输出、缓存拆分、缓存命中率与覆盖，区分完整、部分、未知和已知零。输入完整即可按七档统计。
- [x] 支持用户名称、用户 ID、Run ID、Trace ID 搜索及 Agent、状态筛选。相同 Trace 的各 Run 可分别定位。
- [x] 返回请求、用户、Skill、Agent 四维结果和组内请求分页。验证 Skill 关联来自实际执行，同 Run 多 Skill 可分组查到，全局总量按 Run 去重。
- [x] 使用真实 PostgreSQL 覆盖等值排序跨页、所有分界、输出差异与缺失、历史资源以及异租户 ID 查询。

### Spec Delta

```json
[]
```

### Log

- [2026-12-28] created
- [2026-12-28T06:40:50.014Z] started tests=e29d4b309338
- [2026-12-28T12:27:37.379Z] reopen: 支持用量明细按用户和 Agent 关键词组合查询

### Verification

- 尚未执行
- 2026-12-28T06:41:48.276Z PASS commands=1/1 executed=1 deduped=0 elapsed=5044ms tests=e29d4b309338 head=a652752ca293 dirty=1
  - usage-results-postgresql PASS exit=0
- 2026-12-28T12:28:12.884Z PASS commands=1/1 executed=1 deduped=0 elapsed=5904ms tests=e29d4b309338 head=a652752ca293 dirty=1
  - usage-results-postgresql PASS exit=0
## TASK-003: 实现趋势、热力图与时间下钻接口

- **Status**: done
- **Depends**: TASK-002
- **Source**: fluxion-usage-analytics.prd.md#feat-02-趋势热力图与用量分档, fluxion-usage-analytics.backend.design.md#3-查询和接口, fluxion-usage-analytics.backend.design.md#4-发布质量与验收边界
- **Scenarios**: S-02, B-01, B-02, B-03
- **Spec-Refs**: api/harness-api#RULE-api-001, time/harness-time#RULE-time-001, persistence/harness-data#RULE-data-001, i18n/harness-i18n#RULE-i18n-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api/usage.py, apps/console-platform/backend/src/muad_console_platform/application/usage_*.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/usage_*.py, config/api-messages.yaml, migrations/versions/**, tests/console_platform/test_usage_summary_api.py, tests/console_platform/test_usage_results_api.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "usage-summary-and-drilldown",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/console_platform/test_usage_summary_api.py", "tests/console_platform/test_usage_results_api.py"],
    "timeout": 300
  }
]
```

### Description

交付 API-01 与 API-02 的组合下钻。按平台时区组织时间桶。沿用 TASK-002 的候选请求和用量口径，图表、分档与请求列表返回可对账的集合。

### Checklist

- [x] 趋势展示总输入、缓存读取和输出。热力图按日期与小时展示总 Token，明确上报覆盖，七档按输入聚合。
- [x] 档位与小时按设计联合过滤，返回可复用的实际时间区间。验证跨日、平台时区与浏览器时区不同、重复和跳过墙钟小时。
- [x] 验证空范围、真实零值、缺失数据和部分上报的响应形状及对账结果。
- [x] 以代表性数据量核对查询计划与扫描范围。验证超过一个月的查询，以及长区间省略空白日期后的统计对账。测试采用真实 PostgreSQL。

### Spec Delta

```json
[]
```

### Log

- [2026-12-28] created
- [2026-12-28T06:41:52.276Z] started tests=a22d72fb1719
- [2026-12-28T06:50:01.101Z] reopen: 隔离库查询计划实测后优化聚合并补充加权覆盖测试
- [2026-12-28T12:49:28.735Z] reopen: 移除用量查询 31 天限制并压缩超长范围的空白日期
- [2026-12-29T00:54:05.545Z] reopen: 用量分档与指标、热力图、明细共用全局筛选口径
- [2026-12-29T01:29:43.354Z] reopen: 回归验证全局条件与热力图小时筛选的交集

### Verification

- 尚未执行
- 2026-12-28T06:42:41.658Z PASS commands=1/1 executed=1 deduped=0 elapsed=6206ms tests=a22d72fb1719 head=a652752ca293 dirty=1
  - usage-summary-and-drilldown PASS exit=0
- 2026-12-28T06:50:14.339Z PASS commands=1/1 executed=1 deduped=0 elapsed=7458ms tests=a22d72fb1719 head=a652752ca293 dirty=1
  - usage-summary-and-drilldown PASS exit=0
- 2026-12-28T12:50:07.101Z PASS commands=1/1 executed=1 deduped=0 elapsed=7526ms tests=a22d72fb1719 head=a652752ca293 dirty=1
  - usage-summary-and-drilldown PASS exit=0
- 2026-12-29T00:54:36.740Z PASS commands=1/1 executed=1 deduped=0 elapsed=7777ms tests=a22d72fb1719 head=a652752ca293 dirty=1
  - usage-summary-and-drilldown PASS exit=0
- 2026-12-29T01:30:21.755Z PASS commands=1/1 executed=1 deduped=0 elapsed=8509ms tests=a22d72fb1719 head=a652752ca293 dirty=1
  - usage-summary-and-drilldown PASS exit=0
## TASK-004: 在现有 Run 导出报告中保留逐次缓存用量

- **Status**: done
- **Depends**: TASK-002
- **Source**: fluxion-usage-analytics.prd.md#feat-03-run-定位与现有导出, fluxion-usage-analytics.backend.design.md#1-方案与数据归属, fluxion-usage-analytics.backend.design.md#3-查询和接口, fluxion-usage-analytics.backend.design.md#4-发布质量与验收边界
- **Scenarios**: S-03, S-04, B-02, E-01, E-02
- **Spec-Refs**: api/harness-api#RULE-api-001, api/harness-api#RULE-007, secret/harness-secret#RULE-secret-001, secret/harness-secret#RULE-001, time/harness-time#RULE-time-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/application/execution_export*.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/execution_export_repository.py, tests/console_platform/test_execution_export_api.py, tests/console_platform/test_execution_export_render.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "run-execution-export",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/console_platform/test_execution_export_api.py", "tests/console_platform/test_execution_export_render.py"],
    "timeout": 300
  }
]
```

### Description

现有单 Run 导出报告包含逐次输入、输出及缓存用量，继续使用原下载入口。

### Checklist

- [x] 在原报告的逐次调用项保留可用缓存值，验证数值字段、既有管理员门槛、格式与截断提示。
- [x] 从真实 Console 的用量列表进入现有 Run 详情并导出，核对 ZIP 中的 Run ID 与 Trace ID。

### Spec Delta

```json
[]
```

### Log

- [2026-12-28] created
- [2026-12-28T06:42:55.671Z] started tests=45e1fd1cbb7d
- [2026-12-28T06:50:12.963Z] reopen: 复核共享查询优化后的 Run 详情与 HTTP 导出链路
- [2026-12-29T07:33:19.573Z] reopen: 按当前交付范围更新声明测试，复用现有 Run 详情与导出

### Verification

- 尚未执行
- 2026-12-28T06:44:01.328Z PASS commands=2/2 executed=2 deduped=0 elapsed=17231ms tests=45e1fd1cbb7d head=a652752ca293 dirty=1
  - run-usage-chat-and-export PASS exit=0
  - usage-real-http PASS exit=0
- 2026-12-28T06:50:30.964Z PASS commands=2/2 executed=2 deduped=0 elapsed=17658ms tests=45e1fd1cbb7d head=a652752ca293 dirty=1
  - run-usage-chat-and-export PASS exit=0
  - usage-real-http PASS exit=0
- 2026-12-29T07:33:29.274Z PASS commands=1/1 executed=1 deduped=0 elapsed=9435ms tests=80ec75b8238f head=a652752ca293 dirty=1 tests-changed
  - run-execution-export PASS exit=0
## TASK-005: 接入 Console 用量看板与结果筛选

- **Status**: done
- **Depends**: TASK-003
- **Source**: fluxion-usage-analytics.frontend.design.md#1-入口与页面, fluxion-usage-analytics.frontend.design.md#2-图表与列表, fluxion-usage-analytics.frontend.design.md#4-查询状态与可访问性
- **Scenarios**: S-01, S-02, B-01, B-02, B-03, B-04
- **Spec-Refs**: ui/harness-ui#RULE-ui-001, ui/harness-ui#RULE-001, ui/harness-ui#RULE-003, frontend/harness-frontend#RULE-front-001, time/harness-time#RULE-time-001, i18n/harness-i18n#RULE-i18n-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/App.tsx, apps/console-platform/frontend/src/config/menu.ts, apps/console-platform/frontend/src/layout/AppLayout.tsx, apps/console-platform/backend/src/muad_console_platform/api/usage.py, apps/console-platform/frontend/src/modules/overview-dashboard/**, apps/console-platform/frontend/src/modules/usage-analytics/**, apps/console-platform/frontend/src/locales/**, apps/console-platform/frontend/tests/usage-dashboard-state.test.cjs, tests/frontend/test_usage_dashboard_contract.py, tests/frontend/test_date_range_filter_contract.py, tests/frontend/test_console_shell_contract.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "usage-dashboard-state",
    "argv": ["node", "--test", "apps/console-platform/frontend/tests/usage-dashboard-state.test.cjs"],
    "timeout": 120,
    "parallel": true
  },
  {
    "id": "usage-dashboard-contract",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/frontend/test_usage_dashboard_contract.py", "tests/frontend/test_date_range_filter_contract.py", "tests/frontend/test_console_shell_contract.py"],
    "timeout": 120,
    "parallel": true
  },
  {
    "id": "console-typecheck",
    "argv": ["npm", "--prefix", "apps/console-platform/frontend", "run", "typecheck"],
    "timeout": 180,
    "parallel": true
  }
]
```

### Description

从概览页的「用量分析」Tab 进入用量视图。展示总 Token、请求次数、缓存命中率、七档、趋势、热力图与可组合筛选的请求、用户和 Agent 列表。Trace 下钻及 Run 面板由 TASK-006 整合。

### Checklist

- [x] 完成概览页 Tab 入口、旧地址重定向、共享日期控件、今天 / 近 7 天 / 近 30 天预设和固定页头，提供中英文文案和加载、错误、空值反馈。
- [x] 复用现有图表封装，展示三项 Token 趋势、档位次数和可按小时下钻的热力图。热力图滚动时固定小时刻度。
- [x] 使用服务端分页实现三种列表维度与组内请求，支持档位、用户、Agent 和日期组合筛选。测试筛选重置页码、分页保持条件、组内返回和迟到响应处理。
- [x] 确认档位由 API 提供，前端范围和总用量提示使用响应的统一口径。

### Spec Delta

```json
[]
```

### Log

- [2026-12-28] created
- [2026-12-28T06:43:58.258Z] started tests=11b34fd2de37
- [2026-12-28T06:55:44.598Z] reopen: Docker 页面实测修复历史输入缺失与深色图例遮挡
- [2026-12-28T07:11:58.305Z] reopen: 用户复核本地 Docker 后调整导航、看板布局和双时间筛选
- [2026-12-28T07:37:38.395Z] reopen: 按用户复核继续优化用量页面布局和筛选交互
- [2026-12-28T07:49:14.417Z] reopen: 用户复核：分档数字、分组筛选提示、运行对象链接及固定页头
- [2026-12-28T08:27:15.024Z] reopen: 用户要求将用量分析并入概览页 Tab，减少左侧导航项
- [2026-12-28T08:32:40.227Z] reopen: 用户要求各档用量只展示请求次数
- [2026-12-28T09:03:34.961Z] reopen: 用户要求优化各档条形布局并进行 WebChat Skill 与定时任务实测
- [2026-12-28T09:57:54.908Z] reopen: 修复用量 Tab 宽度收缩并清理本地 Docker 基础镜像带来的 Skill 风险列
- [2026-12-28T10:03:44.233Z] reopen: 修正命中率分子分母展示、用量页宽度和本地 Skill 页面多余风险列
- [2026-12-28T11:43:47.958Z] reopen: 移除用量结果状态列并简化缓存命中率说明
- [2026-12-28T12:08:22.138Z] reopen: 精简缓存说明并将时间筛选移至概览页签栏
- [2026-12-28T12:10:45.310Z] reopen: 适配窄屏页签栏和日期控件高度
- [2026-12-28T12:28:26.323Z] reopen: 图表简化、列表组合筛选和分页、固定热力图小时刻度
- [2026-12-28T12:50:14.380Z] reopen: 放开页面日期范围校验并支持跨年读图
- [2026-12-29T00:34:07.240Z] reopen: 统一用量指标卡外观并收紧图表和区块留白
- [2026-12-29T00:37:41.786Z] reopen: 确保图表画布随容器实时重新计算尺寸
- [2026-12-29T00:55:03.786Z] reopen: 迁移筛选至页签栏并同步看板和请求列表
- [2026-12-29T01:00:13.476Z] reopen: 确保选档后立刻搜索也会采用选中档位
- [2026-12-29T01:31:45.938Z] reopen: 覆盖小时下钻清除、翻页和全局筛选变更
- [2026-12-29T01:47:57.206Z] reopen: 小时筛选标签和热力图提示显示完整起止时间
- [2026-12-29T05:01:44.487Z] reopen: 恢复用量档位下拉的标准选项交互与排版
- [2026-12-29T06:11:41.564Z] reopen: 收紧档位下拉和各档用量的横向间距
- [2026-12-29T06:33:52.567Z] reopen: 整体重画用量分析页面视觉层级与横向布局
- [2026-12-29T06:48:57.426Z] reopen: 修复不同数量级趋势线与大规模档位次数显示
- [2026-12-29T06:55:33.069Z] reopen: 优化单日趋势横轴、筛选区自适应和档位条形横向间距
- [2026-12-29T07:12:17.522Z] reopen: 按用户要求将各档用量进度条左移并消除固定列空白
- [2026-12-29T07:24:19.990Z] reopen: 调整用量看板整页层次，统一分档条形基线并验证大数字

### Verification

- 尚未执行
- 2026-12-28T06:46:02.103Z PASS commands=3/3 executed=3 deduped=0 elapsed=5789ms tests=11b34fd2de37 head=a652752ca293 dirty=1
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28T06:56:10.537Z PASS commands=3/3 executed=3 deduped=0 elapsed=6572ms tests=11b34fd2de37 head=a652752ca293 dirty=1
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28T07:15:12.312Z FAIL commands=1/3 executed=3 deduped=0 elapsed=5606ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract CANCELLED exit=143
  - console-typecheck FAIL exit=2
- 2026-12-28T07:15:45.540Z PASS commands=3/3 executed=3 deduped=0 elapsed=8585ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28 本地 Docker / Chrome 核对：侧栏入口、顶部和热力图近 7 天 / 近 30 天及日历选取、热力图按独立日期下钻（顶部 12 月 6 日至 12 日，热力图 12 月 9 日至 12 日）、七档筛选和 Run 详情。
- 2026-12-28T07:37:45.792Z PASS commands=3/3 executed=3 deduped=0 elapsed=7128ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28T07:55:50.004Z PASS commands=3/3 executed=3 deduped=0 elapsed=6118ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28T08:27:22.842Z PASS commands=3/3 executed=3 deduped=0 elapsed=7527ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28T08:32:47.567Z PASS commands=3/3 executed=3 deduped=0 elapsed=7092ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28 本地会话实测：通过 WebChat 触发 self-skill-creator、self-skill-review、local-audit-trace-smoke、smoke-platform-sample，并提交 Skill 定时任务确认。今日用量接口观察到 7 条 Run，含 4 条完成、3 条失败，缓存字段均有上报。失败 Skill 场景返回“技能缺少调用契约”，已记录为配置/技能包问题。
- 2026-12-28T09:03:43.456Z PASS commands=3/3 executed=3 deduped=0 elapsed=8223ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28T09:58:02.670Z PASS commands=3/3 executed=3 deduped=0 elapsed=7394ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28T10:03:50.789Z PASS commands=3/3 executed=3 deduped=0 elapsed=6286ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28T11:43:54.252Z PASS commands=3/3 executed=3 deduped=0 elapsed=6058ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28T12:10:09.277Z PASS commands=3/3 executed=3 deduped=0 elapsed=9004ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28T12:10:55.224Z PASS commands=3/3 executed=3 deduped=0 elapsed=9565ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28 本地 Docker 与 Chrome 定向验证。900、1280、1800 像素宽度下缓存说明均完整显示在一行。时间控件与页签同排，滚动时保持可见。近 7 天、近 30 天和自定义日期均返回成功，切换页签后保留已选自定义日期。
- 2026-12-28T12:36:01.824Z PASS commands=3/3 executed=3 deduped=0 elapsed=6795ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28 本地 Docker 与 Chrome 定向验证。近 30 天的缓存命中为 220,544 / 1,127,529，卡片显示 19.6%。历史无缓存记录的日期只显示已知输入与输出。四项组合筛选命中 1 条请求，验证 50、100、200 条选择及重置。热力图内部滚动后小时刻度仍与列对齐，档位卡片无点选入口，结果区无 Skill 页签。超过 100 条时的相邻页拼接由前端单元测试覆盖。
- 2026-12-28T12:51:08.588Z PASS commands=3/3 executed=3 deduped=0 elapsed=7891ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-28 本地 Docker + Chrome 已从看板和请求列表分别选择 2026-12-02 至 2027-01-29。两个接口均成功，趋势 59 天、热力图 1,416 格、列表 29 条。真实 PostgreSQL 测试覆盖跨年长区间、空白日期省略与总数对账。
- 2026-12-29T00:35:05.705Z PASS commands=3/3 executed=3 deduped=0 elapsed=11448ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29T00:38:07.203Z PASS commands=3/3 executed=3 deduped=0 elapsed=9715ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29 本地 Docker + Chrome 验证四张指标卡统一渐变。1800 像素宽度下趋势图横轴至卡片底部由 112 像素缩至 39 像素，绘图区高度由 178 像素增至 230 像素。验证 1280、900 像素下画布随容器缩放、深色主题、运行概览图表。
- 2026-12-29T00:57:36.502Z PASS commands=3/3 executed=3 deduped=0 elapsed=8841ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29T01:00:32.662Z PASS commands=3/3 executed=3 deduped=0 elapsed=9380ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29 本地 Docker + Chrome 验证页签栏组合筛选。分别搜索 Agent、用户，再叠加超大档和自定义日期。叠加档位后，指标、趋势、分档、热力图与列表均命中 1 条请求，总 Token 119,199，缓存命中率 78.6%。验证无匹配、重置、选档后立刻搜索和窄窗口工具栏布局。
- 2026-12-29T01:31:54.987Z PASS commands=3/3 executed=3 deduped=0 elapsed=8621ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29 S-02 定向回归。本地 Docker + Chrome 组合用户、Agent 和超大档，按平台时区选择 2026-12-28 16 时、2026-12-26 02 时及清除小时，列表依次为 1、0、1 条，指标保持不变且没有额外汇总请求。每页条数变化保留小时，顶部重新搜索、改日期和重置均清除旧小时。真实 PostgreSQL 回归用不同时间的样本核对了条件交集与越界空结果。
- 2026-12-29T01:48:42.426Z PASS commands=3/3 executed=3 deduped=0 elapsed=9975ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29 S-02 本地 Docker + Chrome 验证热力图提示和小时标签均显示 `12-26 02:00:00 ~ 02:59:59`。空小时查询、清除、分页和重置通过。单元测试覆盖跨年日期与午夜边界。
- 2026-12-29T05:03:02.776Z FAIL commands=1/3 executed=3 deduped=0 elapsed=5895ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract CANCELLED exit=143
  - console-typecheck FAIL exit=2
- 2026-12-29T05:05:52.246Z PASS commands=3/3 executed=3 deduped=0 elapsed=7037ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29 本地 Docker Chrome 验证用量档位下拉。中文 1440 px 和英文 900 px 下均有七个标准选项，名称和数字分列对齐。悬停高亮、选中标记、鼠标和键盘选择、清除后立即筛选均通过。
- 2026-12-29T06:13:11.337Z PASS commands=3/3 executed=3 deduped=0 elapsed=8253ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29T06:34:06.352Z PASS commands=3/3 executed=3 deduped=0 elapsed=7107ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29T06:49:05.093Z PASS commands=3/3 executed=3 deduped=0 elapsed=7409ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29T06:55:40.707Z PASS commands=3/3 executed=3 deduped=0 elapsed=7349ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29T07:12:25.123Z PASS commands=3/3 executed=3 deduped=0 elapsed=7307ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29T07:25:25.343Z PASS commands=3/3 executed=3 deduped=0 elapsed=8204ms tests=2514215cd9d7 head=a652752ca293 dirty=1 tests-changed
  - usage-dashboard-state PASS exit=0
  - usage-dashboard-contract PASS exit=0
  - console-typecheck PASS exit=0
## TASK-006: 贯通 Trace 下钻与现有 Run 导出

- **Status**: done
- **Depends**: TASK-004, TASK-005
- **Source**: fluxion-usage-analytics.frontend.design.md#3-run-详情与现有导出, fluxion-usage-analytics.frontend.design.md#4-查询状态与可访问性, fluxion-usage-analytics.backend.design.md#3-查询和接口
- **Scenarios**: S-01, S-03, S-04, E-01, E-02
- **Spec-Refs**: ui-detail/harness-ui-detail#RULE-ui-detail-001, ui/harness-ui#RULE-002, frontend/harness-frontend#RULE-front-001, i18n/harness-i18n#RULE-i18n-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/usage-analytics/**, apps/console-platform/frontend/src/modules/run-observability/**, apps/console-platform/frontend/tests/usage-run-details.test.cjs, tests/frontend/test_usage_dashboard_contract.py, tests/frontend/test_run_observability_contract.py, tests/frontend/test_execution_export_ui_contract.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "usage-run-details-state",
    "argv": ["node", "--test", "apps/console-platform/frontend/tests/usage-run-details.test.cjs"],
    "timeout": 120,
    "parallel": true
  },
  {
    "id": "usage-drilldown-and-existing-run-contracts",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/frontend/test_usage_dashboard_contract.py", "tests/frontend/test_run_observability_contract.py", "tests/frontend/test_execution_export_ui_contract.py"],
    "timeout": 180,
    "parallel": true
  },
  {
    "id": "console-typecheck",
    "argv": ["npm", "--prefix", "apps/console-platform/frontend", "run", "typecheck"],
    "timeout": 180,
    "parallel": true
  }
]
```

### Description

从 Trace 链接用列表行的 Run ID 打开现有 Run 详情，沿用该详情原有的「导出运行链路」操作。

### Checklist

- [x] 同 Trace 多 Run 时打开正确行。关掉详情保留列表筛选、页码和原行位置，切换 Run 时处理迟到的详情响应。
- [x] 验证部分上报的用量仍可查看，复用现有详情和导出按钮的授权表现。
- [x] 回归现有运行审计与导出入口。关联独立人工验收场景，供完整验收与审查使用。

### Spec Delta

```json
[]
```

### Log

- [2026-12-28] created
- [2026-12-28T06:46:05.620Z] started tests=fa016ea69c12
- [2026-12-29T07:33:29.353Z] reopen: 按当前交付范围更新声明测试，复用现有 Run 详情与导出

### Verification

- 尚未执行
- 2026-12-28T06:47:02.595Z PASS commands=3/3 executed=3 deduped=0 elapsed=10155ms tests=fa016ea69c12 head=a652752ca293 dirty=1
  - usage-run-details-state PASS exit=0
  - usage-drilldown-and-existing-run-contracts PASS exit=0
  - console-typecheck PASS exit=0
- 2026-12-29T07:33:39.685Z PASS commands=3/3 executed=3 deduped=0 elapsed=10117ms tests=9d68bb39377f head=a652752ca293 dirty=1 tests-changed
  - usage-run-details-state PASS exit=0
  - usage-drilldown-and-existing-run-contracts PASS exit=0
  - console-typecheck PASS exit=0
