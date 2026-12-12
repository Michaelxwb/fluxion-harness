---
{"version":1,"requirement":"audit-list-performance"}
---
# 审计列表性能优化任务

同一批次包含两个可独立验收的改动。后端负责默认操作视图的查询成本和结果等价性，前端负责首屏及侧栏开关产生的请求。两者使用现有审计列表接口。全部 TASK 完成后，按 [人工验收场景](audit-list-performance.scenarios.md) 在真实服务上核对完整功能。

## TASK-001: 缩小默认操作视图的出网分组范围

- **Status**: done
- **Depends**:
- **Source**: audit-list-performance.backend.design.md#3.3 SQL 组装与字段边界
- **Scenarios**: S-01, S-03, B-01, B-02
- **Spec-Refs**: api/harness-api#RULE-api-001, persistence/harness-data, ui/harness-ui#RULE-002, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/audit_query_repository.py, tests/console_platform/test_audit_query_api.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "audit-query",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/console_platform/test_audit_query_api.py", "tests/console_platform/test_audit_detail_api.py", "tests/console_platform/test_audit_export_api.py", "tests/test_audit_redaction.py"],
    "timeout": 300
  }
]
```

### Description

在 `_list_source` 中为「解析为操作视图且未指定类型」替换查询源。精确总数和分页共用新行集。出网先按当前筛选取数，再统计可附加给 RUN 的次数，只对需要独立显示的出网执行分组窗口。归档时同步审计视图规范中关于出网行粒度的表述。

### Checklist

- [x] 按后端设计 §4.1 为现有 API 测试补确定性种子。断言同 UUID 的任务组与 Run 组、带双键的出网、已软删 RUN 关联的可见出网、其他租户记录和已软删出网的可见范围。
- [x] 在 CONFIG、RUN、EGRESS 三个投影分支复用现有列、租户及软删条件和绑定参数。RUN 仅接收匹配的纯 Run 级出网计数；先排除已被匹配 RUN 吸收的行，再将其余出网交给现有分组逻辑。全局排序和分页在合并后执行。
- [x] 用固定数据验证三页为 `[O,T2]`、`[R,C]`、`[]`，每页 `total=4`。同时间用审计 ID 决定代表行；RUN 保留自身状态，任务组按最差状态展示。分别覆盖关键词仅命中拒绝记录、动作仅命中一次成功出网和执行结果改变代表行。
- [x] 对照 Run/Task 两种下钻的条目与统计次数，保留具体审计类型、明细、选项、详情、导出与脱敏的既有断言。
- [x] 在隔离迁移库上用**最终实现**复测后端设计 §4.2 的两种租户。记录默认规划参数下 count、完整首页及第 101 页的中位数、窗口输入行数和连接循环次数。大租户的 count 与首页应在同一 3 秒实验预算内完成，计划中应消除全列表分组结果的反复扫描。将观测与基线记入本 TASK 的 Verification。
- [x] 按 §4.3 对同一租户、同一页大小采样 HTTP 请求，记录默认操作视图附带和省略选项、显式 RUN、TOOL 明细四组结果。数据库与 HTTP 分别计时，记录样本数及中位数。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "ui/harness-ui",
    "ref": "RULE-002",
    "before": "运行审计列表默认按业务操作成行：一次 Run、一次配置变更、一次出网各占一行；模型调用与工具调用的计数在运行详情概览中查看，失败原因与步骤明细在运行详情中定位，列表不重复展示步骤明细。按模型或工具调用筛选时进入步骤明细视图（一行 = 一次调用），列表必须给出当前粒度的可见提示与返回操作视图的入口。审计导出始终输出全量明细，不随列表视图改变粒度。",
    "rule": "运行审计默认操作视图中，每个命中的 Run 和每条命中的配置变更各占一行。出网先筛选再按归属汇总。有关联 Task 的出网按 Task 独立成行，仅关联 Run 的出网在默认视图并入同样命中筛选的 Run，否则按 Run 独立成行。两类归属分别分组，即使标识相同也各自计数。显式按出网类型查看操作视图时展示出网组，出网下钻逐条展示该组匹配的请求。模型与工具调用的计数在运行详情概览中查看，失败原因与步骤明细在运行详情中定位。按模型或工具调用筛选时进入逐次调用的步骤明细视图，列表必须提示当前粒度并提供返回操作视图的入口。审计导出始终按全量明细粒度输出。",
    "evidence": "现有 RULE-002 的「一次出网各占一行」与现有列表及下钻行为有出入。后端设计 §3、§4.1 和已有 test_egress_groups_before_pagination_and_preserves_url_details 给出适用条件。Conventions 对照示例：✅ 同 UUID 的 Task 和 Run 分别计数，筛掉 RUN 后其命中的出网组可见。❌ 用单个 UUID 合并两个归属，或用未筛选的 RUN 隐藏已经命中的出网。"
  }
]
```

### Log

- [2026-12-10] 已拆解，待复核。
- [2026-12-10T12:20:09.813Z] started tests=9736181870b0

### Verification

- 使用最终工作树实现、独立 PostgreSQL 16.15、迁移 0066 以及 §4.2 的两租户分布验证。登录前大租户总数 26,666，小租户 1,333。保持默认规划参数，每项预热一次、采样三次，以下时间均为中位数。
- 数据库 count / 完整首页 / 第 101 页分别为大租户 19.08 / 21.11 / 21.89 ms，小租户 1.92 / 2.05 / 2.12 ms（末项为空页）。旧版大租户 count 与首页均触发 3 秒超时，旧版小租户 count / 首页为 3.96 / 4.20 ms。
- 实际窗口输入行数为 1,668 / 84，RUN 计数关联与反连接的 Hash Join 均执行一轮，计划已消除全列表自连接；TOOL、MODEL 底表执行扫描次数和临时块写入均为零。
- 另建同样的隔离库，用双向 `EXCEPT ALL` 核对全部列表字段及三列统计。两租户默认页的完整行集，以及出网关键词、拦截状态、单 Trace、空集六种范围共得 26,666 / 1,333 / 4,166 / 1,041 / 2 / 0 行，双向差异均为零。仅此等价性检查关闭 Nested Loop 并使用 30 秒超时，以便旧查询输出完整结果。
- 在同一大租户上通过真实 uvicorn 登录并请求 HTTP，登录新增一条配置审计后总数为 26,667。每页 15 条，预热一次、采样三次。默认操作视图带选项 60.67 ms、省略选项 44.37 ms、RUN 带选项 23.36 ms、TOOL 明细带选项 19.84 ms。
- 2026-12-10T12:23:46.341Z PASS commands=1/1 executed=1 deduped=0 elapsed=18828ms tests=9736181870b0 head=9f857fedccd7 dirty=1
  - audit-query PASS exit=0
## TASK-002: 按 Trace 选择挂载侧栏并验证请求序列

- **Status**: done
- **Depends**:
- **Source**: audit-list-performance.frontend.design.md#2. 组件与请求生命周期
- **Scenarios**: S-01, S-02, S-03, E-01
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, ui/harness-ui#RULE-002, ui-detail/harness-ui-detail#RULE-ui-detail-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/audit-observability/pages/AuditPage.tsx, e2e/tests/audit-observability-ui.spec.ts
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "audit-component",
    "argv": ["make", "acceptance-e2e", "DOMAIN=audit-observability-ui"],
    "timeout": 300
  }
]
```

### Description

在 `AuditPage` 仅为已选中的 Trace 挂载侧栏，关闭时卸载。出网明细的挂载条件仍由 `egressQuery` 决定。使用仓库已有的审计组件套件，通过真实构建产物和 mock API 验证请求参数、次序和界面结果。

### Checklist

- [x] 在页面的 Trace 侧栏实例应用 `traceId !== null` 条件。主列表沿用页码、筛选与 `include_filter_options=true`；出网侧栏能以 `traceId=null` 和有效的 `egressQuery` 打开。
- [x] 在导航前记录列表端点请求。依次执行首屏加载、打开 A、扣住 A 的响应、关闭 A、打开 B、让 B 先返回，再放行 A。确认 B 的标题和记录仍对应 B。关闭 B 后刷新主列表，以刷新完成作为断言时点。
- [x] 核对以上请求恰为主列表、带 A 的明细、带 B 的明细、主列表刷新。两个 Trace 请求都使用第一页与现有侧栏页大小。首屏与两次关闭新增的无范围明细请求均为零。
- [x] 在现有出网下钻用例核对 `audit_type=EGRESS` 以及与点击行一致的 `run_id` 或 `task_id`，覆盖双键任务行。按工具类型进入的主列表仍可合法请求 `view=detail`。Trace 请求失败后重试应携带相同 Trace，关闭后保留原主列表页码与筛选。

### Spec Delta

```json
[]
```

### Log

- [2026-12-10] 已拆解，待复核。
- [2026-12-10T12:20:21.905Z] started tests=def4db033cde

### Verification

- 审计域组件回归 8/8 通过，包含真实前端构建、Trace 请求序列、迟到响应、重试、TOOL 深链和 Run/Task 出网下钻。真实服务上的浏览器验收待人工执行。
- 2026-12-10T12:23:26.130Z PASS commands=1/1 executed=1 deduped=0 elapsed=18215ms tests=def4db033cde head=9f857fedccd7 dirty=1
  - audit-component PASS exit=0