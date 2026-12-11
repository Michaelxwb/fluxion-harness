---
{"version":1,"requirement":"audit-background-task-source"}
---

# Tasks: 运行审计关联对象展示后台任务来源

## TASK-001: 展示后台任务来源标签并验证关联入口

- **Status**: done
- **Depends**:
- **Source**: audit-background-task-source.design.md#3-技术设计
- **Scenarios**: S-01, S-02, S-03, E-01, B-01, B-02
- **Spec-Refs**: ui/harness-ui, frontend/harness-frontend, i18n/harness-i18n, test/harness-test
- **Paths**: apps/console-platform/frontend/src/modules/audit-observability/components/AuditTable.tsx, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/frontend/test_audit_background_task_source_ui.py, tests/frontend/test_audit_table_contract.py, tests/frontend/test_audit_i18n_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "audit-source-regression",
    "argv": ["uv", "run", "--extra", "dev", "pytest", "-q", "tests/frontend/test_audit_background_task_source_ui.py", "tests/frontend/test_audit_table_contract.py", "tests/frontend/test_audit_i18n_contract.py"],
    "timeout": 300,
    "parallel": true
  },
  {
    "id": "frontend-build",
    "argv": ["npm", "run", "build"],
    "cwd": "apps/console-platform/frontend",
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

在实际落到 Task 关联分支的审计行中，将关联对象显示为任务链接加“后台任务”来源标签。Run 分支沿用当前渠道显示规则；双关联时保持 Run 优先；无关联及配置变更不编造来源。改动仅涉及前端展示及测试，不调整服务层契约、后端审计、导出或任务执行。

来源标签从当前实现中提取为内部小组件，Run 与 Task 复用；Task 分支采用已有可收缩链接和不可收缩标签布局。增加 `audit.source.BACKGROUND_TASK` 中英文词条，使用当前渲染的翻译函数。

自动渲染回归通过真实 esbuild 编译 AuditTable、Node 执行列工厂，并用真实 React 和 locale 文件渲染关联对象单元格。覆盖 TOOL/EGRESS/MODEL 的 Task 关联、成功/失败状态、企微 Run、双关联、无关联及配置变更，断言可见标签与关联链接回调目标。直接调用回调只验证组件接线，不声称真实 DOM 点击已验收。复用现有静态渲染测试模式，不新增测试框架。

### Checklist

- [x] 提取并复用来源标签组件，任务关联显示“后台任务”，保持 Run 优先级及现有链接行为。
- [x] 增加双语词条，保持现有主题样式、链接省略和来源标签完整展示。
- [x] 增加实际编译/渲染回归，覆盖后台记录、失败记录、企微渠道、双关联、无关联和链接回调。
- [x] 通过声明的审计回归和前端生产构建，并执行 `code-flow task finish` 记录实际结果。

### Spec Delta

```json
[]
```

### Log

- [2026-12-10] 根据已确认的 PRD、设计与人工场景创建；用户回复“下一步吧”确认计划。
- [2026-12-10T07:10:57.283Z] started tests=a120fd2db2ab

### Verification

- 已实施；审计回归 37 项通过，前端类型检查及生产构建通过。
- 初次验证缺少 pytest，随后补齐 dev 依赖；应用内置 Node 加载 Rollup 原生依赖失败，使用 Homebrew Node 后通过。声明命令补充 `--extra dev`，故 `tests_changed=true`；验证基于未提交工作区，`dirty=true`。
- 人工浏览器验收按 scenarios 文档执行，自动渲染与构建结果不替代真实服务验收。
- 2026-12-10T07:12:58.422Z FAIL commands=0/2 executed=2 deduped=0 elapsed=291ms tests=a120fd2db2ab head=a652752ca293 dirty=1
  - audit-source-regression FAIL exit=2
  - frontend-build CANCELLED exit=null
- 2026-12-10T07:13:24.451Z FAIL commands=0/2 executed=2 deduped=0 elapsed=8471ms tests=a120fd2db2ab head=a652752ca293 dirty=1
  - audit-source-regression CANCELLED exit=143
  - frontend-build FAIL exit=1
- 2026-12-10T07:13:58.283Z PASS commands=2/2 executed=2 deduped=0 elapsed=17439ms tests=62c322e7023d head=a652752ca293 dirty=1 tests-changed
  - audit-source-regression PASS exit=0
  - frontend-build PASS exit=0


## TASK-002: 统一后台执行运行汇总并部署验收

- **Status**: done
- **Depends**: TASK-001
- **Source**: audit-background-task-source.backend.design.md, audit-background-task-source.frontend.design.md
- **Scenarios**: S-04, S-05, E-02, B-03
- **Spec-Refs**: ui/harness-ui, frontend/harness-frontend, i18n/harness-i18n, test/harness-test, api/harness-api, persistence/harness-data, time/harness-time
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/audit_query_repository.py, apps/console-platform/backend/src/muad_console_platform/application/audit_query_service.py, apps/console-platform/frontend/src/modules/audit-observability/**, apps/console-platform/frontend/src/locales/*.json, tests/console_platform/test_audit_query_api.py, tests/frontend/test_audit_background_task_source_ui.py, tests/frontend/test_audit_table_contract.py, docs/configuration-inventory.csv
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "audit-backend",
    "argv": [
      "uv",
      "run",
      "--extra",
      "dev",
      "pytest",
      "-q",
      "tests/console_platform/test_audit_query_api.py",
      "tests/console_platform/test_audit_agent_filter.py",
      "tests/console_platform/test_audit_detail_api.py",
      "tests/console_platform/test_audit_export_api.py"
    ],
    "timeout": 300,
    "parallel": true
  },
  {
    "id": "audit-frontend",
    "argv": [
      "uv",
      "run",
      "--extra",
      "dev",
      "pytest",
      "-q",
      "tests/frontend/test_audit_background_task_source_ui.py",
      "tests/frontend/test_audit_table_contract.py",
      "tests/frontend/test_audit_i18n_contract.py",
      "tests/frontend/test_audit_page_contract.py",
      "tests/frontend/test_audit_services_contract.py",
      "tests/test_configuration_inventory.py"
    ],
    "timeout": 300,
    "parallel": true
  },
  {
    "id": "frontend-build",
    "argv": [
      "npm",
      "run",
      "build"
    ],
    "cwd": "apps/console-platform/frontend",
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

按已授权的前后端设计新增 Task 运行投影、同 owner 出网归并、任务真实状态和首列入口；保持请求详情和导出事件语义。补真实 DB/HTTP 与编译渲染回归，重生成配置常量清单。验证成功后更新本地 Docker Console 并在独立 Chrome 验证与截图；人工结果单独记录，不冒充自动门禁。

### Checklist

- [x] 更新后端 Task 运行汇总、状态和出网归并，覆盖真实 DB 回归。
- [x] 更新前端摘要、入口、状态与资源词条，补实际渲染回归。
- [x] 完成声明自动测试与构建。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "ui/harness-ui",
    "ref": "RULE-002",
    "before": "[RULE-002] 运行审计默认操作视图中，每个命中的 Run 和每条命中的配置变更各占一行。出网先筛选再按归属汇总。有关联 Task 的出网按 Task 独立成行，仅关联 Run 的出网在默认视图并入同样命中筛选的 Run，否则按 Run 独立成行。两类归属分别分组，即使标识相同也各自计数。显式按出网类型查看操作视图时展示出网组，出网下钻逐条展示该组匹配的请求。模型与工具调用的计数在运行详情概览中查看，失败原因与步骤明细在运行详情中定位。按模型或工具调用筛选时进入逐次调用的步骤明细视图，列表必须提示当前粒度并提供返回操作视图的入口。审计导出始终按全量明细粒度输出。",
    "rule": "[RULE-002] 运行审计默认操作视图中，每个命中的对话 Run、后台 Task Execution 及配置变更各占一行。Run 与 Task 的出网按各自归属计数，即使标识相同也各自统计。默认列表中的 Run 出网计数与下钻匹配当前筛选。命中的 Task 汇总展示本次执行的全部出网，执行结果筛选取任务本身。仅筛选运行类型时，出网统计和下钻按执行归属查看请求。未并入执行汇总的出网与显式出网筛选均保留请求审计语义。模型与工具调用的计数在运行详情概览中查看，失败原因与步骤明细在运行详情中定位。按模型或工具调用筛选时进入逐次调用的步骤明细视图，列表必须提示当前粒度并提供返回操作视图的入口。审计导出始终按全量明细粒度输出。",
    "evidence": "用户确认后台任务应与对话运行统一汇总，Task 状态与出网事件结果分别呈现。"
  }
]
```

### Log

- [2026-12-10] 用户明确授权修订设计后直接实施、部署并使用 Chrome 验证。
- [2026-12-10T07:33:20.782Z] started tests=af74ac78400d

### Verification

- 自动验证：真实 PostgreSQL / Console HTTP 回归 40 项通过，前端渲染/契约/配置清单 67 项通过，类型检查及生产构建通过，修改文件 Ruff 通过。
- 本地 Docker Console 已更新；独立系统 Chrome 验证记录见 scenarios 文档。未新增业务执行；失败与等待边界分别标明自动覆盖和浏览器未覆盖。
- 验证基于未提交工作区：dirty=true，tests_changed=false。Spec Delta 等待用户最终审查后再归档应用。
- 2026-12-10T07:36:09.285Z FAIL commands=0/3 executed=2 deduped=0 elapsed=26148ms tests=af74ac78400d head=a652752ca293 dirty=1
  - audit-backend FAIL exit=1
  - audit-frontend CANCELLED exit=143
  - frontend-build NOT-RUN
- 2026-12-10T07:37:18.791Z FAIL commands=2/3 executed=3 deduped=0 elapsed=32165ms tests=af74ac78400d head=a652752ca293 dirty=1
  - audit-backend PASS exit=0
  - audit-frontend PASS exit=0
  - frontend-build FAIL exit=2
- 2026-12-10T07:37:42.128Z FAIL commands=0/3 executed=2 deduped=0 elapsed=11606ms tests=af74ac78400d head=a652752ca293 dirty=1
  - audit-backend CANCELLED exit=143
  - audit-frontend CANCELLED exit=143
  - frontend-build NOT-RUN
- 2026-12-10T07:38:28.302Z PASS commands=3/3 executed=3 deduped=0 elapsed=35772ms tests=af74ac78400d head=a652752ca293 dirty=1
  - audit-backend PASS exit=0
  - audit-frontend PASS exit=0
  - frontend-build PASS exit=0
- 2026-12-10T07:40:38.441Z PASS commands=3/3 executed=3 deduped=0 elapsed=35490ms tests=af74ac78400d head=a652752ca293 dirty=1
  - audit-backend PASS exit=0
  - audit-frontend PASS exit=0
  - frontend-build PASS exit=0

## TASK-003: 补齐后台任务执行 Trace ID

- **Status**: done
- **Depends**: TASK-002
- **Source**: audit-background-task-source.backend.design.md
- **Scenarios**: S-06
- **Spec-Refs**: logging/harness-log, worker/harness-worker, persistence/harness-data, ui/harness-ui, test/harness-test
- **Paths**: apps/agent-worker/**, apps/console-platform/backend/**, migrations/versions/0067_task_execution_trace_id.py, tests/agent_worker/test_task_events.py, tests/agent_worker/test_worker_outcomes.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/console_platform/test_audit_query_api.py, docs/configuration-inventory.csv
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-trace",
    "argv": ["uv", "run", "--extra", "dev", "pytest", "-q", "tests/agent_worker/test_task_events.py", "tests/agent_worker/test_worker_outcomes.py", "tests/agent_worker/test_scheduled_v2_fire.py", "tests/console_platform/test_audit_query_api.py", "tests/test_configuration_inventory.py"],
    "timeout": 600
  }
]
```

### Description

每次后台执行生成独立 Trace ID，贯通事件、执行日志、审计汇总和工具、模型、出网明细。

### Checklist

- [x] 新执行的 Trace ID 持久化，重试稳定，旧执行无追溯值时保留空。
- [x] 事件和 Worker 日志上下文绑定任务级 Trace ID。
- [x] 审计按执行归属返回 Trace ID，覆盖历史数据与请求级 ID 分离。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "logging/harness-log",
    "rule": "新后台执行在入库时生成独立 Trace ID，同一执行的重试与续跑沿用该值。任务事件、Worker 执行日志和调用审计按任务归属使用该 ID，外部请求的业务追踪号单独展示。历史记录只有在已有追踪证据时才展示 Trace ID。",
    "evidence": "TaskExecution 的持久化 Trace ID，由任务事件和 Worker 上下文复用，Console 按所属执行查询。"
  }
]
```

### Log

- [2026-12-10] 用户确认后台执行 Trace ID 方案。
- [2026-12-10T08:51:01.772Z] started tests=e726c7747b55

### Verification

- 2026-12-10T08:54:41.201Z FAIL commands=0/1 executed=1 deduped=0 elapsed=35963ms tests=e726c7747b55 head=a652752ca293 dirty=1
  - task-trace FAIL exit=1
- 2026-12-10T08:55:51.452Z PASS commands=1/1 executed=1 deduped=0 elapsed=36655ms tests=e726c7747b55 head=a652752ca293 dirty=1
  - task-trace PASS exit=0

- [2026-12-10] 本地代码校验和 93 项声明测试通过。Docker 迁移到 0067，更新 Console 与 Worker，重启 Web 代理以刷新 Console 地址。就绪接口与历史任务审计请求验证通过。首次部署镜像缺少迁移文件引发版本检查失败，已更新镜像与本地 Compose override。其余运行容器已补入迁移文件，供原容器重启时识别数据库版本。

## TASK-004: 修复定时任务 NONE 绕过投递授权

- **Status**: done
- **Depends**: TASK-003
- **Source**: audit-background-task-source.backend.design.md#定时任务终态投递授权
- **Scenarios**: S-07
- **Spec-Refs**: worker/harness-worker, test/harness-test, logging/harness-log
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/agent-worker/src/muad_agent_worker/application/task_message_outbox.py, apps/agent-worker/src/muad_agent_worker/delivery/service.py, tests/agent_worker/test_scheduled_v2_delivery.py, tests/agent_worker/test_task_message_outbox.py, docs/configuration-inventory.csv
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-delivery",
    "argv": ["uv", "run", "--extra", "dev", "pytest", "-q", "tests/agent_worker/test_scheduled_v2_delivery.py", "tests/agent_worker/test_task_message_outbox.py", "tests/agent_worker/test_delivery.py", "tests/agent_worker/test_schedule_delivery_target.py", "tests/test_configuration_inventory.py"],
    "timeout": 600
  }
]
```

### Description

修复终态先查绑定身份导致 NONE 误发。定时 PUSH 服从冻结目标，旧文本队列在发送前复核授权。真实数据库覆盖绑定身份、显式目标和错误队列记录，网关使用隔离替身。

### Checklist

- [x] 文本、附件和人工问题按定时投递意图检查。
- [x] 旧文本队列阻断并回归。

### Spec Delta

```json
[]
```

### Log

- [2026-12-10] 用户确认修复定时任务误推送。
- [2026-12-10T09:32:29.475Z] started tests=6a993066be56

### Verification

- 2026-12-10T09:35:16.788Z PASS commands=1/1 executed=1 deduped=0 elapsed=32565ms tests=6a993066be56 head=a652752ca293 dirty=1
  - schedule-delivery PASS exit=0
