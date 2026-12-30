---
{"version":1,"requirement":"database-sql-performance"}
---
# Tasks: 数据库 SQL 性能优化

[PRD](database-sql-performance.prd.md) · [后端设计](database-sql-performance.backend.design.md) · [人工场景](database-sql-performance.scenarios.md) · [E 版专项采集](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.baseline.md) · [原始证据](../../../../../.data/acceptance/database-sql-performance/archived-test-data/database-sql-performance.baseline.zip) · [修复版初测](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.004-control.md) · [四组冻结对照](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.004-clones.md)

以[三轮场景返修](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.049-review.md)后的业务代码为起点。001～021 已通过声明测试。两处首次提交错误已在真实 HTTP 竞争下修复并复验。004 已冻结本机对照。[005 容量](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.005-capacity.md)和[006 回执](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.006-submission.md)已有单项结果，006 的首段和完成尾延迟未达线。[007 回执](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.007-worker.md)已按小样本核账，首次平均时延略升。[008 执行查重](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.008-worker.md)的命中与未命中逻辑块均下降，命中平均时延略升。[009 联验](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.009-combined.md)的 178 项回归通过，大租户 Run 重放平均耗时上升。[010 操作审计](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.010-audit.md)的首页逻辑块下降 45.78%，受限内存时应用 CPU 上升。[011 出网候选](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.011-egress.md)在小租户首页回退，保留 010。[012 三个任务列表](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.012-lists.md)三项必降入口的逻辑块均下降，部分应用 CPU 上升。[013 共享快照](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.013-snapshot.md)仅纳入冲突回读谓词，内容多样时逻辑块下降。[014 控制提交失败](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.014-control.md)缺少实际频率，保留原查询。[015 到期扫描](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.015-deadline.md)四种负载逻辑块均降低，保留通用计划无收益的限制。[016 学习周期](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.016-learning.md) 两种分布枚举均未降块，保留原查询。[017 发布核验](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.017-publication.md) 长会话拒绝显著降块，正常下载未见稳定整链路收益，保留原查询。[018 Worker](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.018-worker.md) 672 条全部核账，固定放行 B 两序都慢，保留风险。[019 合版判定](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.019-combined.md) 已复算 114 对新样本与 54 对历史同版，15 项防退未过，停止放量。[020 回退](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.020-rollback.md) 七阶段核验通过。[021 返修复验](database-sql-performance.scenarios.md#task-021-返修复验)已核对管理端并列分页和 WebChat 跨窗口建会话重试。文中三位编号均对应同号 TASK。进度与测试以各项 Verification 为准。

### 顺序与追溯

| 阶段 | 需求与不变量 | 任务与依赖 | 风险与验证 | 人工场景 |
|---|---|---|---|---|
| 首次决定 | US-02 · FEAT-02 · API-02 · I2 | 001 会话、002 任务可独立修复和提交 | RISK-03 · TC-02、TC-03 | S-07、E-05 |
| 对照 | NFR-01～04 · 设计 §3.7、§5.3 | 003 可与修复并行，004 依赖 001～003 | RISK-02、03 · TC-02、TC-03、TC-10 | 仅自动化与实测 |
| 容量 | US-01 · FEAT-01 · API-01 · I1 | 005 依赖 004 | RISK-02 · TC-01、TC-10 | 仅自动化与实测 |
| 提交 | US-02 · FEAT-02 · API-02 · I2 | 006 Run、007 Task 回执、008 执行分别依赖 004，009 联验三项 | RISK-02、03 · TC-02、TC-03、TC-10 | S-01、S-07、E-01、E-05、E-06 |
| 审计 | US-03 · FEAT-03 · API-03 · I3 | 010 依赖 004，011 在 010 后独立裁决出网分支 | RISK-01、02 · TC-04、TC-05、TC-10 | S-02、S-03、B-01、E-02 |
| 任务列表 | US-04 · FEAT-04 · API-04 · I4 | 012 依赖 004，三入口共用一次改动 | RISK-02、03 · TC-06、TC-07、TC-10 | S-04、S-05、B-02、E-03 |
| 后台候选 | US-01、US-02 · FEAT-05 · API-05 · I5 | 013～016 各依赖 004，逐项保留或撤回 | RISK-02、03 · TC-08、TC-10 | 仅自动化与实测 |
| 发布核验 | US-04 · FEAT-06 · API-06 · I6 | 017 依赖 004，单独决定是否纳入 | RISK-02、03 · TC-09、TC-10 | 仅纳入时 S-06、E-04 |
| 合版 | NFR-01～04 · I1～I6 · 设计 §4 | 018 调度回归、019 性能对照使用同一组合，020 核回退与交接 | RISK-01～03 · TC-01～TC-10 | 13 项必验，另 2 项按 017 结论 |
| 浏览器返修 | FEAT-02、04 · API-02、04 | 021 复验 020 暴露的两个反例 | RISK-03 · TC-02、TC-06 | B-02、E-05 |

### 实施与取舍

- 先做 P0。任务依赖表示开始所需的结果，单项实验均从 004 的同一纯修复提交构建。共改 `task_service.py` 的 008、012 及共用测试文件的任务在独立工作区验证或错开编辑。同一环境的采集窗口互斥。018 与 019 开始前共同锁定合版代码、镜像和依赖清单。011 另做与 010 的增量对照。
- 每项先在原入口补能识别错误实现的回归，复用原谓词、投影和事务。每个函数单一职责且不超过 50 行，类型明确，异常显式处理。请求值绑定，存在性和关联按原租户范围判断，保留授权、空值、精确总数、顺序、错误、时钟与清理。禁止逐行网络请求、硬编码凭据、跨服务查库及新兼容路径。
- 001～020 中仅 001、002 修复写入竞争。其余生产变更限定在设计指定的读取处。无迁移、回填、索引变更、双写、缓存、强制计划、排序键变更或全仓软删替换。保留历史消息原查询、Batch、清理和调度策略。排除 PRD §6 暂缓项，不缩减返回内容、并发或采样频率。
- 021 按浏览器失败样本单独修正 Worker 列表同刻次序、Runtime 创建回执和 WebChat 历史回读，保留前 20 项原始记录和合版结论。
- 按 004 的基准逐项检查 PRD §2.3 必降与防退负载。单项通过小样本说明哪些语句改变及完整入口的变化。正式必降与防退均在合版逐项判定。多处共同承担的目标还要在组合入口达标。任一 P0 必降项缺证或未达标须定位、修正并复测，不能靠其他场景抵扣。011 的额外改动和 013～017 分别以真实频率、等价性、完整操作净收益决定。证据不足时保留原查询，记录已测范围、缺口和理由。未调查不能记作评估完成。
- 本需求目录保留脱敏原始窗口、版本清单、复算方法、失败与取舍。各项可用 `database-sql-performance.NNN-*` 命名或在 Verification 引用已有证据。不得覆盖 E 版、保存业务正文、存储键、真实身份、令牌或带凭据的网络记录。

### 单项采集与合版验收

2026-12-28 调整。保留 004 冻结结果及 005、006 已执行的对照，不追加同类采集。此后单项默认只做声明测试、实际 SQL 计划和相关入口的一对小样本。正确性、租户边界、并发与副作用仍须逐条核对。单项完成表示具备合版复核的证据。正式性能结论统一由 018、019 给出。

- 普通请求按同一输入、种子和预热条件分别运行基准 A、候选 B，各类每侧 32 条。只选实际受影响的入口及其必要前置条件，不默认启动其他服务的无关用例。真实周期、锁与故障仍按业务条件执行。低频按实际时长计量。
- 已准备双版本工作区时运行 `uv run python scripts/capacity/sql_sample.py <工作区> <采集组>`。工作区提供 `plan.json`、`jobs/one.py` 和各版本 `build/{A,B}/env.sh`、`isolated.sh`，见 [006 采集包](../../../../../.data/acceptance/database-sql-performance/archived-test-data/database-sql-performance.006-submission.zip)。清单须绑定版本、环境、种子与采集器。入口核对实际加载内容、采样数与各窗，check 将版本、组别、环境、实例标识和逐窗正确数与排除项作为 JSON 输出。缺失或有排除项时不得复用。输出放在独立的 `samples/`，不得放入正式 `results/`。复用前离线复查两侧及内容摘要。保留中断目录，补采只重做受影响的整对。校验失败时先排查，保留旧目录另名存档，禁止混用单侧。
- 记录正确数、调用与总成本、首段和完成、异常和副作用。单项只报观察值和风险，不计算尾部达标、置信下界或发布结论。发现错误、漏发、身份或核账不符立即阻断。疑似回退保留样本并列入合版核查，不重复抽样择优。
- 007、008 只核 Worker 的首次、重放、拒绝及已有执行无回执。009 验组合与真实链路。010～012 分入口验证改动。013～017 先按原要求核频率、锁、完整成本和等价性，未采用时记录依据。018、019 对同一最终版本正式采集，020 仍做回退。禁止用小样本替代正式配对或人工验收。

### 统一验证尺度

1. **环境与快测**　先停 dev 并核残留 Worker，使用独立 PostgreSQL 15.x、迁移 0073、Redis 6.2.20 与项目隔离夹具。运行声明命令前确认 `DATABASE_URL` 和 `REDIS_URL` 指向隔离服务，迁移预检使用隔离基库，禁用共享验收库，禁止向 dev 写入。竞争采用真实 HTTP、独立连接、READ COMMITTED 和有界屏障。提示、提交及恢复按事实等待。真实 Redis 故障窗与正常窗分离。每项 Tests 为 `code-flow task finish` 的回归入口，禁止跳过。按 Checklist 完成实测，在 Verification 留证后再执行对应 finish。快测仅验证程序行为，004、018、019 还须对本次实际清单离线复算，保留命令和结果。缺窗、错版或缺少必要分项均不能通过。
2. **SQL 与实测**　按设计 §3.7 捕获真实 ORM 和参数类型，同快照先逐行逐列核结果，再用 `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)` 核行数、循环、过滤、排序、临时块和规划执行成本。自动规划同参 10 次并交错大小租户，测试事务内定制、通用计划各预热一次再取三次中位数。锁与写用隔离真事务。单句计划、索引名和历史单边读数均不能单独判通过。
3. **配对与正确性**　003 固化正式算法，004 冻结四组 P0 的同版噪声。合版时为 013～017 实际纳入的路径按 004 单独冻结样本与 A/A 噪声，禁止借用其他入口的阈值。单项及合版各按入口、负载、操作类别独立配对，每轮同种子独立克隆，预热在窗外，写入按批次同位置比较。保留漏发、失败、超时、重试、排除和最后一条完成时间。成功率和正确性不放宽。环境、种子或度量变化须同时重测两侧。
4. **人工验收**　WebChat 为本地主验，Console 核审计和管理。真实构建、服务与双窗口按场景文档人工记录，缺样本标未执行。自动化、快测勾选和人工结果独立。MSSWWEB 仅核[仓内 BFF 契约](../../../../../docs/operations/bff-agent-integration.md)及共享路径，平台签发、外部认证、真实 IM 客户端交付不列作本地实测。最后一次 finish 后等待用户完整功能验收和代码审查，确认前不归档。

## TASK-001: 修复 Runtime 同键创建会话在写回执时返回 500

- **Status**: done
- **Depends**:
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#spec-compliance-matrix
- **Scenarios**: S-07, E-05
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-001, api/harness-api#RULE-api-002, im/harness-im#RULE-im-006, auth/harness-auth#RULE-auth-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, packages/common/src/muad_common/db_errors.py, tests/agent_runtime/http_server.py, tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_run_idempotency.py, tests/agent_runtime/test_capacity_webchat_conversation_scope.py, tests/agent_runtime/test_msswweb_cross_entry_conversation.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.001-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-001",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_runs_api.py",
      "tests/agent_runtime/test_run_idempotency.py",
      "tests/agent_runtime/test_capacity_webchat_conversation_scope.py",
      "tests/agent_runtime/test_msswweb_cross_entry_conversation.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · API-02。让 `POST /v1/conversations` 的 `_create_conversation` 在同一冲突处理范围内执行 `record_in` 的 flush 和 commit。只对 `uq_run_submission_tenant_key_endpoint` 唯一冲突回滚后调用 `_find_conversation_replay`，校正普通创建路径的锁说明。

- **Invariants / Failure cases**: I2 · RISK-03。回滚落败方的临时会话、指针和关联，再核租户、端点、键、指纹、用户、助手、入口和线程。异指纹按原 409，赢家消失按原冲突，其他约束如实传播。提交结果未知按原身份核实。
- **Verification**: TC-02。复用真实 HTTP 夹具，两连接控制 WEBCHAT 双预读均未命中，分别覆盖 flush 与 commit 冲突、先行者回滚、缺赢家、无键、错主体和跨入口。两份成功响应指向首个会话，核对一个有效会话、一份有效回执及正确入口指针。
- **Non-goals / Compatibility**: 保留无键行为、原锁序与隔离级别。正常路径不补锁、不加 SELECT，不调整查重谓词或 BFF。

### Checklist

- [x] 用 E 版 submit/races 重现并让新增用例捕获原 500，验证回滚后连接可用。
- [x] 核对同键串行和并发结果、指针及落库数量，记录修复前后 SQL 次数，独立保留修复版本。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-27T23:35:22.975Z] started tests=4b64c2ef9a22

### Verification

- 双连接 HTTP 与错误注入已验证。常规新建及串行重放的 SQL 总次数分别保持 7 和 19，含夹具开销。见[会话竞争记录](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.001-runtime.md)。
- 2026-12-27T23:43:23.170Z PASS commands=1/1 executed=1 deduped=0 elapsed=20427ms tests=4b64c2ef9a22 head=bdbfcee1459a dirty=1
  - sql-001 PASS exit=0
## TASK-002: 修复 Worker 并发创建误返执行现态和重复唤醒

- **Status**: done
- **Depends**:
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#spec-compliance-matrix
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-001, api/harness-api#RULE-api-002, snapshot/harness-snapshot#RULE-snapshot-001, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-003, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-worker/src/muad_agent_worker/api/tasks.py, apps/agent-worker/src/muad_agent_worker/application/submissions.py, apps/agent-worker/src/muad_agent_worker/application/task_service.py, tests/agent_worker/test_api.py, tests/agent_worker/test_submission_idempotency.py, tests/agent_worker/test_task_service.py, tests/agent_worker/test_runtime_operation_races.py, tests/agent_runtime/test_task_handoff.py, tests/agent_worker/test_worker_wakeup_loops.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.002-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-002",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_worker/test_api.py",
      "tests/agent_worker/test_submission_idempotency.py",
      "tests/agent_worker/test_task_service.py",
      "tests/agent_worker/test_runtime_operation_races.py",
      "tests/agent_runtime/test_task_handoff.py",
      "tests/agent_worker/test_worker_wakeup_loops.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · API-02。让 `POST /internal/tasks` 创建路径共用提交服务的回执构造和 flush，将回执冲突交给 `create_task` 的外层保存点。仅在回执约束 `uq_task_submission_tenant_key_endpoint` 唯一冲突且回滚成功后复用 `replay()` 核实并返回首次 `response_json`，重放不调用 `commit_and_wake`。

- **Invariants / Failure cases**: I2 · RISK-03。执行、QUEUED、投递、操作关联和回执一起保护。无赢家或其他约束保留异常，异指纹拒绝。已有执行无回执时，复用已读执行核对归属、输入和原操作身份，匹配后才能首次登记。仅首次登记提交后按配置提示，提交后丢响应或提示失败依原回执及轮询恢复。
- **Verification**: TC-03。真实 HTTP 双连接让 B 预读未中，A 提交并分别停在 QUEUED、已领取 RUNNING，再放行 B。B 与串行重放逐字段等于 A 的 QUEUED。启用提示时 Redis 仅一次 PUBLISH。注入保存点各写入失败、赢家回滚、不可见、提示失败及重试。
- **Non-goals / Compatibility**: 保留计划、草稿、人工交互、执行及运行操作等命令的 admit 锁序与原冲突处理。不得按对象身份、当前状态或额外查询判断赢家。保留查重谓词和索引策略。普通带路由请求仅在原读取中按租户、执行用户与路由 ID 核验指纹，写入冲突后复用已解析的路由 ID。

### Checklist

- [x] 在原实现捕获错回执与重复提示，在修复版逐项核账执行、排队事件、回执各一及条件投递、关联。
- [x] 单列已有执行无回执时的首次登记与提示。对同租户同键但用户或输入不同的请求验证原冲突语义，不得冒领或新增回执、提示、操作关联。覆盖无 runtime_operation 的 HTTP 请求，不增加预防性查询。
- [x] 已有执行无回执时，不同路由或不同有效快照禁止冒领。核实首次冻结值可重放，错配不产生副作用，普通无路由请求无额外路由读取。
- [x] 验证失败回滚无残留、Redis 异常后可领取，独立保留修复版本。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-27T23:35:57.455Z] started tests=c97f66c694fd
- [2026-12-28T00:00:46.457Z] reopen: 补充已有执行但没有回执时不同路由及不同冻结快照错误冒领的复现和保护。

### Verification

- 对已有执行无回执的存量路径追加 5 项回归，保护原路由和首次生效快照。独立库 93 项通过，0 跳过。
- 原始 trace 在独立库复跑两轮，同体均返回首次 QUEUED，Redis 发布从 2 次降为 1 次，异体仍为 409。见[任务竞争记录](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.002-worker.md)。
- 2026-12-27T23:44:12.403Z PASS commands=1/1 executed=1 deduped=0 elapsed=33976ms tests=c97f66c694fd head=bdbfcee1459a dirty=1
  - sql-002 PASS exit=0
- 2026-12-28T00:02:25.175Z PASS commands=1/1 executed=1 deduped=0 elapsed=36011ms tests=c97f66c694fd head=bdbfcee1459a dirty=1
  - sql-002 PASS exit=0
## TASK-003: 校准完整操作核账、数据库窗口和配对计算

- **Status**: done
- **Depends**:
- **Source**: database-sql-performance.backend.design.md#性能设计, database-sql-performance.backend.design.md#可靠性安全性与可观测性, database-sql-performance.backend.design.md#43-监控告警, database-sql-performance.backend.design.md#254-验证环境假设
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: scripts/probe_runtime_pg.py, tests/capacity/metrics.py, tests/capacity/loop_comparison.py, tests/capacity/report.py, tests/capacity/test_capacity_tooling.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_capacity_report.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.003-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-003",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/capacity/test_capacity_tooling.py",
      "tests/capacity/test_capacity_webchat_baseline.py",
      "tests/capacity/test_capacity_webchat_capacity_report.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

NFR-01、02、04 · TC-10。复用 PG 监测、`verify_operations`、`completed_once` 和最近秩计算，补专项复算与反例。逐输入对齐计划、发起、正确、失败、超时、重试和副作用。区分首次、原样重放、预期拒绝、合法空页与后台成功周期。

- **Invariants / Failure cases**: RISK-02。Run 核唯一持久终态，Task 区分受理和执行完成，重放与拒绝均无新增副作用。业务连接逐个刷新统计或全部归还后关池，独立管理库采样。核实例、库、重置、连接、空窗、顶层 `pg_stat_statements` 和库级增量。跨窗、负值、重置、语句淘汰或差额不可解释时保留原窗并重测。
- **Verification**: TC-10。每个独立计量窗只跑一类操作，用同窗 `pg_stat_database` 命中加读入增量除以本类正确数，后台另按实测秒数计。混合负载只报组合成本，禁止将同一增量重复分摊给多个类别。失败成本保留，零正确不除。语句级规划、执行和块数不与库级或子节点相加。分列物理读写、临时块、WAL、应用和 PG CPU、内存峰值、持连接时长、锁等待、Redis 成本。
- **Non-goals / Compatibility**: 沿用现有采集链与脱敏约束，不加线上探针。禁止直接套用旧三版本判断或不分顺序的绝对差统计，内存盘不能证明物理 IO 下降。

### Checklist

- [x] 用双向库负载及空窗复现归属和错窗，断言漏发、重复、假成功、假空页、丢尾、零分母及缺资源不能通过。
- [x] 用已知样本核对按顺序分层、以完整轮对为单位有放回重采样 10,000 次。固定种子，每次重算单位成本、吞吐及合并分位数，覆盖顺序偏差、样本不足和零基数。
- [x] 保存可离线重算的正反例，核对成本和耗时取基准减候选，吞吐取候选减基准，均除以基准。零基数用原单位。不能平均各轮 P95。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-27T23:35:57.632Z] started tests=30ef93ca1d18

### Verification

- PG 双向负载、空窗及逐连接刷新核账通过，22 个基线模块用例通过。见[可独立重放的核账、顺序偏差、计量缺口与尾部样本](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.003-pairs.md)。
- 2026-12-27T23:47:40.670Z PASS commands=1/1 executed=1 deduped=0 elapsed=57026ms tests=30ef93ca1d18 head=bdbfcee1459a dirty=1
  - sql-003 PASS exit=0
## TASK-004: 复核两项修复并冻结 SQL 对照版与同版噪声

- **Status**: done
- **Depends**: TASK-001, TASK-002, TASK-003
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#性能设计, database-sql-performance.backend.design.md#53-未决问题, database-sql-performance.backend.design.md#spec-compliance-matrix
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-002, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-001, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_run_idempotency.py, tests/agent_worker/test_api.py, tests/agent_worker/test_submission_idempotency.py, tests/capacity/test_capacity_webchat_baseline.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.004-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-004",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_runs_api.py",
      "tests/agent_runtime/test_run_idempotency.py",
      "tests/agent_worker/test_api.py",
      "tests/agent_worker/test_submission_idempotency.py",
      "tests/capacity/test_capacity_webchat_baseline.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · I2 · NFR-01、02。分别保留 E 版 `bdbfcee14`、TASK-049 后和叠加 001、002 后的版本。对受影响提交、列表与历史窗口按相同条件重采，核修复成本与锁规则。冻结纯修复提交及四组正式对照。唯一 Spec Delta 在此汇总，归档前不改已接受规则。

- **Invariants / Failure cases**: RISK-02、03。首会话、指针、首份 Task 回执和副作用任一不符均阻断冻结。✅ 创建冲突回滚核首份结果，停止锁身份后复查旧决定。❌ 用现态重算回执、给普通创建补锁或让命令重选目标。
- **Verification**: TC-02、TC-03、TC-10。分测会话首次、重放和双连接竞争，Run 与 Task 各自首次、重放、异指纹，Task 区分无执行、已有执行无回执、已命中回执。受理、提示和完成边界分列。按 003 方法校验四组入口的原始窗口及排除理由。
- **Non-goals / Compatibility**: E 版反例及原 verify.py 只用于核旧证据，错误结果不作可比较性能样本。不把历史 Worker 调度数值、旧版只读实验或开发库统计作为正式 SQL 对照。

### Checklist

- [x] 在新输出位置复测 E 与修复版，逐项解释成本差异。固定提交、安装包、镜像、容器及子进程实际加载的 SDK、资源与池、迁移、索引、统计、种子、时区、预热、负载及排除口径。
- [x] 采样前冻结每入口、负载、版本的正确样本下限，P50/P95/P99 各为 100/400/2,000，首段与完成分别计。低频按周期与秒。每场景至少 6 对独立克隆 A/A，按指标记录成对相对差绝对值的 P95 噪声，零基数用原单位。
- [x] 冻结正式对照标准（12 月 28 日起在 019 合版执行）至少 6 对 AB/BA、每序至少 3 对。改善分布第 5 百分位为单侧 95% 下界。必降项两序均降且下界高于噪声，防退项两序均无可重复退化且下界不低于负噪声。样本不足只报观测值，顺序敏感或噪声不稳先排查。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "api/harness-api",
    "ref": "RULE-api-002",
    "before": "创建/上传类 POST（导入、可重试提交）支持 `Idempotency-Key` Header：DB 幂等表 partial unique `(tenant_id, idempotency_key, endpoint)` 记录首次提交；请求指纹 = 规范化 JSON（`sort_keys` + 紧凑分隔符）的 SHA256，**必须含 `endpoint` 与 `tenant_id` 两个判别键**，另含 actor/资源与关键参数（Runtime 另含 run_id/message_id）；同 key 同指纹重放首次持久化结果（SSE 按 submission 重放已落库事件、不重新执行），同 key 不同指纹返回 `IDEMPOTENCY_MISMATCH`；并发插入由 partial unique 兜底，落败者读取首次提交结果。真实并发控制是**先取 `pg_advisory_xact_lock`**（键由 `(tenant_id, idempotency_key, endpoint)` 派生）把同键请求串行化，partial unique 只作兜底（各服务的 `_lock_idempotency`）。console 侧 `agent_service`/`mcp_service`/`skill_service` 三处 `_fingerprint` 已收敛到同一口径：规范化 JSON 且含 `endpoint`/`tenant_id`/actor 与关键参数（合规参考 `channel_service.bind_fingerprint`、`auth_service.account_fingerprint`、`audit_export_service` 的指纹函数、`apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py`）。",
    "rule": "创建/上传类 POST（导入、可重试提交）支持 `Idempotency-Key` Header。幂等表以 `(tenant_id, idempotency_key, endpoint)` 的部分唯一约束记录首次提交。指纹取规范化 JSON（`sort_keys`、紧凑分隔符）的 SHA256，必须含 `endpoint`、`tenant_id`、actor、资源与关键参数，Runtime 另含 run_id/message_id。Console 的 agent_service、mcp_service、skill_service 的 _fingerprint 遵循同一口径。同键同指纹重放首次持久化结果，SSE 按 submission 重放已落库事件，禁止重新执行。同键异指纹返回 `IDEMPOTENCY_MISMATCH`。普通 Runtime 会话、Run 和 Worker Task 创建依靠部分唯一约束，业务变更与回执在同一事务提交。目标唯一冲突覆盖回执写入刷新及提交，落败方回滚本次变更，再核实原身份、归属与指纹，只有证据一致才返回原结果。不得用当前状态替代原回执或重复唤醒。需要裁决目标或更改存量状态的命令（含停止、人工续跑及现有 Worker 变更命令）和 Console 幂等路径保留由提交身份派生的 `pg_advisory_xact_lock`、锁后复核与原锁序，部分唯一约束兜底。",
    "evidence": "后端设计 API-02 与 Spec Compliance Matrix，E 版 submit/races、submit/trace，TASK-001、002、004 的 TC-02、TC-03。✅ 并发创建回滚后核首份回执，停止先锁身份再查旧决定。❌ 漏接 flush 冲突、按执行现态重放、给所有查询加锁或在停止重试时选新目标。"
  }
]
```

### Log

- [2026-12-27] created
- [2026-12-27T23:48:18.411Z] started tests=b1fb2f1b3b27

### Verification

- 2026-12-28 进行中。隔离预跑 117 项通过，0 跳过。两处竞争复测、三版成本与四组入口诊断、同版容量及离线复算见[复核与剩余门禁](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.004-control.md)。写入差额、噪声稳定性和四组正式配对仍待完成，未执行 finish。
- 2026-12-28 [本机同版采集及复算](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.004-aa.md) 已完成。容量、审计、列表分别有 4、11、6 类达到 6 对。提交与重放 10 类中仅 5 类达到 6 对，两类 Task 补采再次出现新增连接和计数异常。9 份报告独立复算一致。首次写入与竞争的块差、计划波动、正式构建和剩余负载仍阻塞冻结。TASK-004 保持进行中，未执行 finish。
- 2026-12-28 [提交与重放同版复测](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.004-submit.md)及[证据包](../../../../../.data/acceptance/database-sql-performance/archived-test-data/database-sql-performance.004-submit.zip)。按新计划独立运行 12 个实例，40,320 个输入、120 个业务窗和 240 个相邻空窗全部核对。10 类各 6 对，每侧每类 2,016 个正确输入。34 项离线测试通过，5 份报告解压复算一致。连接归还、批量语句计数和主文件增长均已核实，无旧样本替换。Run 首次和同键会话竞争的块数噪声仍为 32.30% 和 20.25%，另两次诊断确认相同查询在原连接上可沿用不同的执行计划，未将诊断并入配对。正式构建、噪声稳定性及剩余负载尚未满足冻结条件。未执行 finish，未开始 005。
- 2026-12-28 [完整历史预热复测](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.004-steady.md)及[证据包](../../../../../.data/acceptance/database-sql-performance/archived-test-data/database-sql-performance.004-steady.zip)。独立生成 2,500 个已完成的 Run 后再克隆、预热。12 个实例、6 类各 6 对、24,192 个计时输入均核对通过。Run 首次与同键会话竞争的逻辑块噪声分别为 0.722% 和 0.367%，两张目标表在上述窗口均无顺扫。回执查找仍顺扫，竞争窗口 P95 时延噪声为 29.514%。90 个构建输入及宿主机 SDK 加载文件已复核，50 项离线测试通过，9 份报告解压复算一致。保留旧批增长风险。正式构建、计时稳定性及剩余负载仍待核验，未执行 finish。
- 2026-12-28 [纯修复版和四组同版对照冻结](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.004-clones.md)。纯修复提交 `97383f868`、测量提交 `bd5b8ae11`、验证镜像和 SDK 已核对。审计列表两档 80,640 次，详情与导出 8,064 次，全部业务窗、空窗和预热间隔严格核账。列表两批各 72,576 次，块数和并列位置一致。每类 6 对，下限、成对顺序和排除理由见报告。2,165 个文件、18 份报告、128 项离线测试和 222 次计划解压复算通过。小租户的分页计划与列表计时噪声单列，不用作候选收益。
- 2026-12-28T10:15:42.008Z PASS commands=1/1 executed=1 deduped=0 elapsed=29132ms tests=b1fb2f1b3b27 head=bdbfcee1459a dirty=1
  - sql-004 PASS exit=0
## TASK-005: 缩小 Runtime 容量统计的活跃行范围

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#32-方案选型, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#性能设计
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, time/harness-time#RULE-time-001, memory/harness-memory#RULE-memory-005, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/capacity_metrics.py, tests/agent_runtime/test_runtime_capacity_metrics.py, tests/agent_runtime/test_read_path_query_rewrites.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.005-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-005",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_runtime_capacity_metrics.py",
      "tests/agent_runtime/test_read_path_query_rewrites.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-01 · API-01。在 `_read_gauges_row` 保留一会话、一条 SELECT、一行。Run 先按配置租户、未删和 ACTIVE_RUN_STATUSES 四态过滤，再聚合两段队列、执行中及全部活跃数。记忆独立分组，绑定 PENDING/RETRY 与 RUNNING 两组条件，复用公开状态集合。

- **Invariants / Failure cases**: I1 · RISK-02。等待取数据库时钟，queued_at 缺失回退 create_time。仅 RUNNING 且无队列阶段计执行中。真实空集补零，记忆包含未来重试与有效租约。读失败告警不发布假零，发布中断释放会话并按下一拍恢复。
- **Verification**: TC-01、TC-10。复用 capacity_db 和 _seed_capacity_rows，覆盖空、双租户、软删、等待工具或输入、终态大历史、两队列、活跃记忆倾斜及故障。按同一数据库时点核年龄，核进程闸门和输出列。真实循环区分空闲、排队与积压。
- **Non-goals / Compatibility**: 不改采样周期和启用副本、状态语义、记忆领取条件及租约。不用高频循环外推秒成本。

### Checklist

- [x] 对照实际 SQL、全部指标及故障后下一拍，确认无跨租户计数和聚合相乘。
- [x] 记录副本、实测时长和成功次数，终态大历史空闲每成功周期与每秒块数均必降，空租户、排队、积压及倾斜场景防退。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T10:16:03.529Z] started tests=13bfc54f0573

### Verification

- 2026-12-28 [容量对照与复算](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.005-capacity.md)。隔离库验证实际 SQL、空集与跨租户、两段等待、读与发布失败后恢复，新增用例通过。连续三批 72,576 次、真实周期 96 拍全部核对正确。大历史空闲每周期 280 → 100 块，每秒 9.33309 → 3.33323 块。前两批小租户 P95 超线，独立复核和全部 18 对合算达到原防退线。保留顺序差异与小集合规划开销，合版须重核。解压复算 242 个文件、6 项自测、256 次计划和 6 份报告通过。
- 2026-12-28T11:27:56.639Z PASS commands=1/1 executed=1 deduped=0 elapsed=6294ms tests=13bfc54f0573 head=bdbfcee1459a dirty=1
  - sql-005 PASS exit=0
## TASK-006: 优化 Runtime 普通提交回执查重并保护停止决定

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#性能设计
- **Scenarios**: S-01, S-07, E-01, E-05
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-002, im/harness-im#RULE-008, im/harness-im#RULE-017, im/harness-im#RULE-018, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py, tests/agent_runtime/test_run_idempotency.py, tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_capacity_webchat_run_controls.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/gateway/test_stop_integration.py, scripts/capacity/sql_sample.py, tests/capacity/test_sql_sample.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.006-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-006",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_run_idempotency.py",
      "tests/agent_runtime/test_runs_api.py",
      "tests/agent_runtime/test_capacity_webchat_run_controls.py",
      "tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py",
      "tests/gateway/test_stop_integration.py",
      "tests/capacity/test_sql_sample.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · API-02。仅将 `RunSubmissionService.find_replay_in` 普通分支未删条件改为与部分唯一谓词一致的 `== false()` 表达式。保留整行、租户、键、端点、指纹、原返回和异常。

- **Invariants / Failure cases**: I2 · RISK-03。保留预查、活跃检查、释放连接、事务外取材料、claim_in 复核及当前执行验证。材料失败后按原身份重查，暂态错误不落终局。人工续跑先锁身份再复查原问题。停止按原 stop_submission_id 和端点查含软删的裁决，保留无目标决定。
- **Verification**: TC-02、TC-10。验首次、重放、持久拒绝、仅重放、SSE、最小响应、异指纹、软删重建、不同租户与端点、并发换执行及原问题变化。受控 IM 命令覆盖停止响应丢失、原决定软删、无效、已停及原无目标后出现新 Run。
- **Non-goals / Compatibility**: 不改 `cancel-active`、锁序、会话归属和附件提交协议。不把 WebChat 按 Run 停止当作 IM 停止证据。

### Checklist

- [x] 核普通命中、未命中及停止 SQL，保留首次事件与拒绝证据，重试绝不误停新 Run。
- [x] 核对大租户 Run 首次与同键重放的完整成本，计至流终态并分列首段。保留小租户、竞争、拒绝、恢复与停止的防退结果和风险，由 019 复核合版。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T10:33:27.199Z] started tests=3239ce52735f

### Verification

- 2026-12-28 [普通回执、对照和复算](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.006-submission.md)。同快照 10 组、560 次计划和 36 个独立实例共 80,640 个计时输入核账通过。解压复算 810 个文件、8 项自测和三组报告一致。首次与重放完整逻辑块降低 21.51% 和 86.31%。首次的首段与完成 P95、P99 两序均变慢。首次建会话、小租户 Task 首次、无目标和软删停止也有指标未达线。保留全部样本交 019 复查，未通过正式性能验收。
- 2026-12-28T12:08:30.435Z PASS commands=1/1 executed=1 deduped=0 elapsed=50221ms tests=474bccab95ad head=dc5617dcf063 dirty=1 tests-changed
  - sql-006 PASS exit=0
## TASK-007: 优化 Worker 按端点读取首次回执

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#性能设计
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-002, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-003, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/submissions.py, tests/agent_worker/test_submission_idempotency.py, tests/agent_worker/test_api.py, tests/agent_worker/test_scheduled_v2_drafts.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_scheduled_v2_human_races.py, tests/agent_worker/test_runtime_operation_races.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.007-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-007",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_worker/test_submission_idempotency.py",
      "tests/agent_worker/test_api.py",
      "tests/agent_worker/test_scheduled_v2_drafts.py",
      "tests/agent_worker/test_scheduled_v2_confirm.py",
      "tests/agent_worker/test_scheduled_v2_human_races.py",
      "tests/agent_worker/test_runtime_operation_races.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · API-02。仅调整 `TaskSubmissionService._find_row` 的未删谓词为 `== false()`。维持租户、键和端点匹配，保留整行、单行断言、指纹判定与首次响应。

- **Invariants / Failure cases**: I2 · RISK-02、03。命中回执直接重放，不查执行、不唤醒。目标冲突沿 002 处理。不同端点、跨租户、异指纹、软删重建各自核账。其他命令沿 admit 的同键锁后复查。
- **Verification**: TC-03、TC-10。捕获命中与未命中 SQL，重放首次已领取任务，复测保存点、竞争及提交后丢响应，回归计划、草稿、确认、人工交互和运行操作。
- **Non-goals / Compatibility**: 不改执行查重、执行状态和提示时点，不把回执与执行身份合为通用查询。

### Checklist

- [x] 断言重放时执行查重次数为零，首次回执逐字段一致且无新增投递、关联和提示。
- [x] 记录本项对首次未命中和重放的独立贡献。小样本覆盖大租户重放、小租户与预期拒绝，首次整链与 008 在 009 合验。019 正式判定必降与防退。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T12:09:57.973Z] started tests=6d29da8451b7

### Verification

- 2026-12-28 [Worker 回执对照与复算](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.007-worker.md)。六组结果逐列相同。两侧各 168 次计划，A 全部顺扫，B 全部使用部分唯一索引。单对 512 个计时输入核对通过，重放与拒绝均零执行查重、零提示。大租户重放 94 → 3 块，首次 455.69 → 365.09 块，首次平均时延略升。解压复验 62 份文件与 17 项自测通过。019 复核。
- 2026-12-28T12:20:06.851Z PASS commands=1/1 executed=1 deduped=0 elapsed=47538ms tests=6d29da8451b7 head=e80d8c9907b7 dirty=1
  - sql-007 PASS exit=0
## TASK-008: 优化 Worker 执行查重并区分已有执行无回执

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#性能设计
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-002, snapshot/harness-snapshot#RULE-snapshot-001, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-003, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/task_service.py, tests/agent_worker/test_task_service.py, tests/agent_worker/test_submission_idempotency.py, tests/agent_worker/test_api.py, tests/agent_worker/test_runtime_operation_races.py, tests/agent_worker/test_task_operation_identity.py, tests/agent_runtime/test_task_handoff.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.008-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-008",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_worker/test_task_service.py",
      "tests/agent_worker/test_submission_idempotency.py",
      "tests/agent_worker/test_api.py",
      "tests/agent_worker/test_runtime_operation_races.py",
      "tests/agent_worker/test_task_operation_identity.py",
      "tests/agent_runtime/test_task_handoff.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · API-02。仅调整 `TaskService._find_by_idempotency_key` 的未删条件为 `== false()`。保留租户加键的执行身份、完整对象和唯一性校验。仍先核冻结材料及运行操作，再查执行。

- **Invariants / Failure cases**: I2 · RISK-02、03。插入冲突后回查，缺赢家沿原冲突处理。只有新执行写 QUEUED、按条件投递并关联 operation。已有执行无回执走首次登记，缺归属、异输入、写入中断或提交未知时不得擅自补建。
- **Verification**: TC-03、TC-10。双连接覆盖首次未命中、现存可复用执行、软删重建、冲突后回读、先行回滚和操作关联失败。核对回执、执行、事件、投递、关联和提示各自数量。
- **Non-goals / Compatibility**: 不增端点过滤、锁、回执预查或额外唤醒，保留 002 的保存点边界。任务列表另由 012 负责。

### Checklist

- [x] 对比实际执行查重命中与未命中的计划、调用次数和完整请求成本，剔除根本未到达本查询的回执重放。
- [x] 在同一修复版上独立记录两类成本与副作用，核条件投递和回滚。小样本分列两类实际查重，009 复核组合，019 分别验降耗。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T12:21:43.163Z] started tests=a6f8bf9f28ae

### Verification

- 2026-12-28 首次声明测试中，模拟执行器的高风险技能因本机 dev-unsafe 配置被拒。仅为测试进程指定项目默认 SANDBOX_MODE=bwrap 后 92 项通过。该用例只记录执行身份，未启动沙箱子进程。
- 2026-12-28 [Worker 执行查重对照与复算](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.008-worker.md)。336 次计划，512 个计时输入全部核对。大租户首次未命中和已有执行命中分别由 455.69、403.94 降至 169.13、113.84 块，重放未查执行。命中均时升至 9.18 毫秒，交 009 和 019 复核。
- 2026-12-28T12:26:27.534Z FAIL commands=0/1 executed=1 deduped=0 elapsed=35955ms tests=a6f8bf9f28ae head=dcce91728fa1 dirty=1
  - sql-008 FAIL exit=2
- 2026-12-28T12:27:47.378Z PASS commands=1/1 executed=1 deduped=0 elapsed=36482ms tests=a6f8bf9f28ae head=dcce91728fa1 dirty=1
  - sql-008 PASS exit=0
## TASK-009: 联验 WebChat 断流、附件、停止和跨服务提交

- **Status**: done
- **Depends**: TASK-006, TASK-007, TASK-008
- **Source**: database-sql-performance.backend.design.md#24-范围与边界, database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#252-功能验收场景, database-sql-performance.backend.design.md#性能设计
- **Scenarios**: S-01, S-07, E-01, E-05, E-06
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-002, im/harness-im#RULE-im-006, im/harness-im#RULE-006, im/harness-im#RULE-008, im/harness-im#RULE-017, im/harness-im#RULE-018, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-003, arch/harness-arch#RULE-002, auth/harness-auth#RULE-auth-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: tests/gateway/test_capacity_webchat_gateway_admission.py, tests/gateway/test_capacity_webchat_gateway_sse.py, tests/gateway/test_capacity_webchat_gateway_chat_auth.py, tests/gateway/test_capacity_webchat_upload_gateway.py, tests/gateway/test_capacity_webchat_webchat_resource_api.py, tests/gateway/test_stop_integration.py, tests/gateway/test_msswweb_surface.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/agent_runtime/test_task_handoff.py, tests/agent_worker/test_submission_idempotency.py, tests/acceptance/im_gateway/test_webchat_core.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.009-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-009",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/gateway/test_capacity_webchat_gateway_admission.py",
      "tests/gateway/test_capacity_webchat_gateway_sse.py",
      "tests/gateway/test_capacity_webchat_gateway_chat_auth.py",
      "tests/gateway/test_capacity_webchat_upload_gateway.py",
      "tests/gateway/test_capacity_webchat_webchat_resource_api.py",
      "tests/gateway/test_stop_integration.py",
      "tests/gateway/test_msswweb_surface.py",
      "tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py",
      "tests/agent_runtime/test_task_handoff.py",
      "tests/agent_worker/test_submission_idempotency.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "sql-009-http",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/acceptance/im_gateway/test_webchat_core.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · API-02 · NFR-04。经真实 Gateway、Runtime、Worker、Redis 核对身份、请求头、message_id、幂等键、SSE 事件及错误。将三项查重改动与 004 对照，分列提交、提示、流首段和完成时间。核对 WebChat 及仓内 MSSWWEB 契约。分别验空白草稿与已建会话带附件、确定拒绝与结果未知、停止后追问及跨窗口删除。

- **Invariants / Failure cases**: I2 · RISK-03。附件已知失败回滚并丢弃本批，未知提交用独立短事务按原提交、Run、用户、会话、首序号和全部文件核实。缺证告警保留文件，禁止假成功、终局拒绝或重做。断流关闭旧订阅，按原水位追尾。撤权或换人重查主体。
- **Verification**: TC-02、TC-03、TC-10。双窗建会话、创建与发送响应丢失、断流同键重入、已拒绝、续跑、历史分页、指定 Run 停止及重新对话。核一份首事件、唯一终态、附件整批唯一和重放无新增。Worker 分测首次、已有执行、领取后重放、暂失提示与轮询恢复。合版后人工按所列五场景独立核验。
- **Non-goals / Compatibility**: 不改 Gateway、前端、BFF 头或事件。受控 IM 的按入口停止由 006 另验，不外推 WebChat 通知或外部平台认证。

### Checklist

- [x] 在真实 HTTP 受理后丢响应并复查持久事实。分开记录撤权与无效登录，重试不重复执行、投递或唤醒。
- [x] 小样本核对大租户 Run、Task 首次与重放四组入口，分开 Task 执行查重实际命中与未命中。核对小租户、竞争、拒绝、停止、附件和恢复的结果与成本，019 正式判定。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T12:28:07.270Z] started tests=d832933c9a3a

### Verification

- 2026-12-28 [提交组合对照与复算](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.009-combined.md)。仅将 006、007、008 合到 004 对照树，四组八实例 1,792 个计时输入均已核对，20 项离线自检通过。大租户 Run 首次和重放均耗时上升，交 019 复核。172 项回归与 6 项真实 HTTP 验收通过。WebChat 经回环代理丢弃受理后响应，两种附件流程都只保留一个 Run 及一批文件。断流追尾、指定停止、重试旧停止、撤权 403、无效登录 401 和双登录删除都已核对。Worker 收到响应头后模拟读取失败，在正常和单次提示失败下均可经 PG 领取，领取后重放仍返回首次 QUEUED，仅尝试发布一次。未运行后台常驻轮询循环。合版后另做五项浏览器人工验收。
- 2026-12-28T12:36:55.950Z PASS commands=2/2 executed=2 deduped=0 elapsed=131616ms tests=d832933c9a3a head=c2f7c4266bde dirty=1
  - sql-009 PASS exit=0
  - sql-009-http PASS exit=0

## TASK-010: 延后操作审计的 Task 追踪回查并精简筛选选项

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#32-方案选型, database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#性能设计
- **Scenarios**: S-02, S-03, B-01, E-02
- **Spec-Refs**: persistence/harness-data#RULE-data-001, api/harness-api#RULE-api-001, ui/harness-ui#RULE-002, time/harness-time#RULE-time-001, snapshot/harness-snapshot#RULE-010, logging/harness-log#RULE-log-001, logging/harness-log#RULE-002, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/audit_query_repository.py, tests/console_platform/test_audit_query_api.py, tests/console_platform/test_audits_api.py, tests/console_platform/test_audit_detail_api.py, tests/console_platform/test_audit_export_api.py, tests/acceptance/audit_observability/test_audit_acceptance.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.010-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-010",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/console_platform/test_audit_query_api.py",
      "tests/console_platform/test_audits_api.py",
      "tests/console_platform/test_audit_detail_api.py",
      "tests/console_platform/test_audit_export_api.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "sql-010-http",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/acceptance/audit_observability/test_audit_acceptance.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-03 · API-03。沿用仓储的 _where、_list_source、_operation_source 与同一 Task 投影片段。仅在 operation 视图、类型为未指定或 RUN、绑定参数既无 keyword 也无 trace_id 三个条件同时成立时，计数和选项省去 Task 事件回查，分页在原两键排序、偏移和限量后于同语句 LATERAL 回填。按实际绑定参数判断，空 keyword 与空 trace_id 分开。

- **Invariants / Failure cases**: I3 · RISK-01。仅对页内 RUN 类型、存在 task_id 且 trace_id 为 NULL 的执行查同租户同任务未删 EXECUTION 首个有效 seq，追踪号缺证保留 NULL，执行追踪号为空串时不回退，外层保持 occurred_at、audit_id 倒序。prompt、text、冻结数组匹配 Skill ID 的摘要仍前置，保留截断、缺字段、空数组及页外非数组报错 22023。
- **Verification**: TC-04、TC-05、TC-10。逐列逐序核同 UUID、同时间、双归属、独立请求、失败优先级、时间端点、跨租户、历史追踪、关键词与精确追踪、深页及空越界。选项独立清除资源和结果后交叉限定、去空去重排序及白名单。视图冲突拒绝，任一读取失败整次失败，恢复重试。并发插入或软删按各语句快照核对。
- **Non-goals / Compatibility**: 不改显式 EGRESS、CONFIG、明细、详情、导出及 all_rows。禁止拼请求值、替换成品 SQL、物化整页、窗口计数或逐行补查。额外出网回查由 011 裁决。

### Checklist

- [x] 回归默认首页 15 条与搜索、选项开关、空值显隐、出网下钻及错误。核业务查询开启三句、关闭两句，独立选项不取自当前页。
- [x] 小样本对照含选项首页及独立选项，检查常规和 1 MiB work_mem 的临时块与分支循环。十倍放大及正式必降、防退在 019 核对。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T12:37:45.481Z] started tests=a585190489bd

### Verification

- 2026-12-28 [操作审计对照与复算](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.010-audit.md)。两档各 75 对语句等价，512 个 HTTP 输入全数核对。大租户首页每次请求 49,201 → 26,677 块，1 MiB 下应用 CPU 增加，交 019。出网剩余成本见 011。
- 2026-12-28T12:48:50.708Z PASS commands=2/2 executed=2 deduped=0 elapsed=25612ms tests=a585190489bd head=f7769f598824 dirty=1
  - sql-010 PASS exit=0
  - sql-010-http PASS exit=0
- 隔离 PostgreSQL 15 与 Redis 6.2.20 下 task finish 通过 45 项审计回归及 4 项 HTTP 验收，未跳过。证据包 54 个文件校验及离线复算通过。未执行人工浏览器验收。


## TASK-011: 单独核算审计出网追踪成本并裁决是否调整

- **Status**: done
- **Depends**: TASK-010
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#32-方案选型, database-sql-performance.backend.design.md#性能设计, database-sql-performance.backend.design.md#53-未决问题
- **Scenarios**: S-02, S-03, B-01, E-02
- **Spec-Refs**: persistence/harness-data#RULE-data-001, api/harness-api#RULE-api-001, ui/harness-ui#RULE-002, time/harness-time#RULE-time-001, logging/harness-log#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/audit_query_repository.py, tests/console_platform/test_audit_query_api.py, tests/console_platform/test_audit_detail_api.py, tests/console_platform/test_audit_export_api.py, tests/console_platform/test_audit_export_download.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.011-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-011",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/console_platform/test_audit_query_api.py",
      "tests/console_platform/test_audit_detail_api.py",
      "tests/console_platform/test_audit_export_api.py",
      "tests/console_platform/test_audit_export_download.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-03 · API-03。先在 010 的实现复现 128 个无直接追踪号的 Task 各含一事件一出网、页长 15 的样本。分计数、分页、选项及执行、归组出网、独立出网记录回查次数和块数。无追踪依赖时独立验证省去出网回查的收益。

- **Invariants / Failure cases**: I3 · RISK-01。保持默认 Run 仅统计命中过滤且无 task_id 的请求、仅 RUN 时按归属统计全部。Task 按本执行全部未删请求聚合，执行结果不受请求失败覆盖。未并入时 Task 优先、无归属逐条、最新请求代表，BLOCKED 和 DENIED 计受阻，汇总优先级 BLOCKED、DENIED、FAILED。
- **Verification**: TC-04、TC-05、TC-10。检查原反例计数 128 次出网回查、分页 128 次出网加 15 次执行回查，另测仅成功出网。若延后分页回查，仅在同语句按代表行租户和 task_id 补齐。覆盖无任务取 Run、有任务缺执行、空串、多个历史事件及同 UUID、并列排序和下钻。
- **Non-goals / Compatibility**: 关键词、指定追踪、明细及导出沿原逻辑。不能把全部回查声称为至多一页。额外分支缺独立收益或等价证据时保留原出网逻辑。

### Checklist

- [x] 保存 count、page、filter_options 的来源分项，核对归属、字段显隐、代表请求、排序、总数和选项。
- [x] 同时对照 010 与纯修复版，记录采用或保留理由及剩余成本。用小样本核完整请求成本，019 统一复核 FEAT-03。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T12:49:26.326Z] started tests=f333b81bdf1e

### Verification

- 2026-12-28 [出网回查裁决](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.011-egress.md)。候选在两档各 75 对语句、512 个 HTTP 输入及 37 项查询回归通过。小租户含选项首页 532 → 1,286 块，两档均回退且缺真实频率。保留 010 的出网逻辑，仅合入回归与证据。
- 2026-12-28T12:54:41.557Z PASS commands=1/1 executed=1 deduped=0 elapsed=16656ms tests=f333b81bdf1e head=f54a1d96b3b9 dirty=1
  - sql-011 PASS exit=0
- 保留版在隔离 PostgreSQL 15 与 Redis 6.2.20 下 task finish 通过 49 项，未跳过。证据包 55 个文件校验和离线复算通过。未运行人工浏览器验收。


## TASK-012: 让管理、本人和 WebChat 列表仅解析页内任务快照

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#32-方案选型, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#性能设计
- **Scenarios**: S-04, S-05, B-02, E-03
- **Spec-Refs**: persistence/harness-data#RULE-data-001, api/harness-api#RULE-api-001, im/harness-im#RULE-im-006, time/harness-time#RULE-time-001, im/harness-im#RULE-006, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-010, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-003, arch/harness-arch#RULE-001, arch/harness-arch#RULE-002, auth/harness-auth#RULE-auth-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/task_service.py, tests/agent_worker/test_task_service.py, tests/agent_worker/test_async_task_center_read.py, tests/agent_worker/test_admin_tasks.py, tests/agent_runtime/test_task_handoff.py, tests/console_tasks/test_tasks_api.py, tests/gateway/test_async_task_center.py, tests/gateway/test_scheduled_v2_artifact_download.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.012-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-012",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_worker/test_task_service.py",
      "tests/agent_worker/test_async_task_center_read.py",
      "tests/agent_worker/test_admin_tasks.py",
      "tests/agent_runtime/test_task_handoff.py",
      "tests/console_tasks/test_tasks_api.py",
      "tests/gateway/test_async_task_center.py",
      "tests/gateway/test_scheduled_v2_artifact_download.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-04 · API-04。在 `TaskService.list` 复用同一 conditions 与 _LIST_COLUMNS。内层只带所需列和快照引用，先过滤再按 `create_time` 倒序分页，外层 aliased 按属性映射 load_only、raiseload、populate_existing，仅在页内 with_expression 提取首个 Skill 原类型 name/key，维持外层原排序及展示回退。

- **Invariants / Failure cases**: I4 · RISK-02、03。保留租户、未删、caller_actor 优先、可信助手交集、状态、触发、Skill、计划、时间含端点及短 ID 去空白后绑定 ILIKE。仅后台限即时、无计划、无父且有来源 Run。空授权返回空页，越权指定助手拒绝。列表、计数、进度或上游补齐失败保留各自错误与降级。
- **Verification**: TC-06、TC-07、TC-10。真实 Console、Runtime 本人工具、Gateway 至 Worker 各验首末、深页、上限、越界、同时间跨页、宽快照和缺 Skill。核 `_TASK_COUNT`、`_PAGE_FACTS`、部分失败和等待。种入非零进度与真实产物，父子同页仅汇总直接子项进度，文件标记仅认本行与直接子项的当前输出，孙项不得计给祖父。并发完成按原语句时点比较。验证伪造主体、错上下文、撤权和文件读取失败。
- **Non-goals / Compatibility**: 保留精确总数、详情与下载授权，不新增排序键、按 ID 二次查表或逐项查询。基线排序自身不稳时保留样本并暂停采纳，不以集合比较替代。

### Checklist

- [x] 核分页语句仅引用一次执行表，列表游标无完整快照，空页两句、非空三句。验证新会话未选列访问受阻及详情先读、列表先读两种顺序的 DTO 和返回字节。
- [x] 复用 E 版证据包 lists/webchat 的真实服务和 Redis 授权验证，计入认证、名称补齐、进度、传输和序列化。内置 WebChat 覆盖真实助手选项投影、全部与指定助手和空范围，Console 覆盖后页用户筛选及名称回退，核对默认与外部契约不变。小样本核管理首页、本人偏移 2,200、WebChat 第 148 页偏移 2,205 及各防退入口。019 分别判定。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T12:55:25.423Z] started tests=fb14c19f94a8

### Verification

- 2026-12-28 [三个任务列表与复核](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.012-lists.md)。首个候选有语句构造开销，已改为固定投影与每次绑定筛选。两版各 1,152 个输入全数核对，最终版管理首页 15,582 → 486 块、本人深页 13,719 → 519、WebChat 深页 13,734 → 504。保留应用 CPU 及空授权、拒绝耗时风险至 019。
- 2026-12-28T13:09:35.085Z PASS commands=1/1 executed=1 deduped=0 elapsed=23719ms tests=fb14c19f94a8 head=71f97773a437 dirty=1
  - sql-012 PASS exit=0
- 隔离 PostgreSQL 15 与 Redis 6.2.20 下 task finish 通过 84 项，未跳过。两包离线核账通过。未运行人工浏览器验收。


## TASK-013: 评估共享快照冲突查找的实际锁成本

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#性能设计
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, snapshot/harness-snapshot#RULE-snapshot-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/infrastructure/runtime_snapshot_store.py, tests/agent_runtime/test_snapshot_sharing.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.013-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-013",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_snapshot_sharing.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-05 · API-05。在 insert_shared 统计真实插入、同内容竞争、冲突后回读的频率与事务成本。仅评估冲突查找的未删谓词。

- **Invariants / Failure cases**: I5 · RISK-02、03。保留插入兜底、FOR KEY SHARE、同租户逐列及摘要校验。清理先行导致记录消失时有界重试，异内容明确失败，回滚释放锁且不能建立错误引用。
- **Verification**: TC-08、TC-10。真库多连接交错同内容提交、异内容冲突、删除、清理、回滚及重试耗尽，核共享记录、引用和锁释放。比较实际持锁时间与完整写事务成本。
- **Non-goals / Compatibility**: 不更改快照内容、去重身份、写入方或清理方式，无锁计划不能证明收益。

### Checklist

- [x] 记录冲突比例与每次成本，复核并发下只有同内容可复用且无悬空引用。
- [x] 按真实频率核净收益和等待，给出独立采用或保持现状的证据。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T13:11:42.117Z] started tests=b2e6ad0b8c7c

### Verification

- 2026-12-28 [共享快照冲突](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.013-snapshot.md)。两组各 64 个计时请求逐项核完。原种子回读 5.5 → 5.5 块，增加不同内容后 631.53 → 8.53 块，完整请求 1,628.25 → 1,004.75 块。仅纳入冲突回读谓词，正常表无额外收益，持锁与 CPU 在 019 复核。
- 2026-12-28T13:19:27.387Z PASS commands=1/1 executed=1 deduped=0 elapsed=7511ms tests=b2e6ad0b8c7c head=a16d1abe0176 dirty=1
  - sql-013 PASS exit=0
- 隔离 PostgreSQL 15 与 Redis 6.2.20 下 task finish 通过 16 项，未跳过。两种分布、四个克隆的窗口与引用均核对通过，生产并发竞争率未知。


## TASK-014: 评估控制提交失败时定位原续跑行的成本

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#性能设计
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-003, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/async_tools/control_dispatcher.py, tests/agent_runtime/test_capacity_webchat_reply_generations.py, tests/agent_runtime/test_task_handoff.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.014-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-014",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_capacity_webchat_reply_generations.py",
      "tests/agent_runtime/test_task_handoff.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-05 · API-05。分别计量真实拒绝与提交结果未知，只评估 _fail_submission 定位原租户、原 Run 已有续跑行的未删谓词。

- **Invariants / Failure cases**: I5 · RISK-02、03。_locked 必须复核当前 owner 与租约。原操作失败、条件取消、失败事件、既有续跑置为就绪同事务。缺行不补建，未知保留取消命令，故障沿原发件记录恢复。
- **Verification**: TC-08、TC-10。注入对端已受理后断线、明确拒绝、租约易主、缺行、异租户、落库中断和重启重试，核失败事件、取消意图及原 Run 唤醒次数。过期持有者不能提交。
- **Non-goals / Compatibility**: 不改控制命令、租约、取消语义、恢复协议或重试策略，禁止重新发起业务执行补偿读取。

### Checklist

- [x] 保留两类失败的真实频率、操作身份、回滚和重试结果，核无重复结算或错误唤醒。
- [x] 对照完整失败处理事务与等待，单独记录采纳或保留原实现的理由。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T13:20:20.122Z] started tests=edeef3988d8e

### Verification

- 2026-12-28 [提交失败与续跑](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.014-control.md)。两类各 64 个计时输入全部核对。另验证真实 Worker 提交后丢响应、拒绝、租约失效、续跑范围及回滚恢复。历史缺少两类失败的业务频率，未知分支均时上升，保留原实现。
- 2026-12-28T13:24:37.227Z PASS commands=1/1 executed=1 deduped=0 elapsed=13899ms tests=edeef3988d8e head=069a46f8e7ae dirty=1
  - sql-014 PASS exit=0
- 隔离 PostgreSQL 15 与 Redis 6.2.20 下 task finish 通过 28 项，未跳过。另单跑新增 6 项通过。核账包离线复算通过。


## TASK-015: 评估到期扫描和逐行结算的整轮收益

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#性能设计
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, time/harness-time#RULE-time-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-003, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_deadline.py, tests/agent_runtime/test_run_deadline_deleted_conversation.py, tests/agent_runtime/test_capacity_webchat_clock_lease.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.015-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-015",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_run_deadline_deleted_conversation.py",
      "tests/agent_runtime/test_capacity_webchat_clock_lease.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-05 · API-05。仅评估 expire_runs 维护扫描的未删谓词，对照空扫、有到期记录、积压、混合租户和坏行的完整周期与实际调用频率。

- **Invariants / Failure cases**: I5 · RISK-02、03。保留原全租户扫描、ACTIVE_STATUSES 四态、PG 时钟、deadline_at 与 id 顺序、批量及逐行加锁复核。单行取消、准入释放、终态、事件、等待收尾同事务。失败记录后继续，下一轮重新判定。
- **Verification**: TC-08、TC-10。构造应用时钟偏移、已删会话、锁前完成、并发扫描、单行回滚、提交后通知失败及追尾恢复。核仅一次终态和释放，无重复通知副作用。
- **Non-goals / Compatibility**: 不改批量、调度间隔、锁范围或超时口径。通用计划空扫持平需如实报告。

### Checklist

- [x] 比较空扫和非空的计划及真实周期，核失效候选跳过、坏行隔离和后续重试。
- [x] 记录每轮和每秒成本、锁等待、处理行数及唯一结算，按整轮结论独立取舍。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T13:25:43.965Z] started tests=2fe7072bc120

### Verification

- 2026-12-28 [到期扫描与失败隔离](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.015-deadline.md)。实测四个克隆各两拍，原批量下 132 条含一条事务失败，首轮完成 127 条，下一轮完成余下 5 条。空扫库级块 197 → 60，积压首轮 23,854 → 23,742，均核实唯一终态和释放。仅纳入候选扫描未删谓词，保留通用计划无收益和空扫耗时风险。
- 2026-12-28T13:31:10.078Z PASS commands=1/1 executed=1 deduped=0 elapsed=11600ms tests=2fe7072bc120 head=2967a984957f dirty=1
  - sql-015 PASS exit=0
- 隔离 PostgreSQL 15 与 Redis 6.2.20 下 task finish 通过 19 项，未跳过。另单跑故障与并发套件 5 项通过，四个克隆离线核账通过。


## TASK-016: 评估学习调度租户枚举的整轮成本

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#性能设计
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, time/harness-time#RULE-time-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/learning_scheduler.py, tests/agent_runtime/test_learning_scheduler.py, tests/agent_runtime/test_learning_scheduler_degradation.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.016-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-016",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_learning_scheduler.py",
      "tests/agent_runtime/test_learning_scheduler_degradation.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-05 · API-05。仅评估 LearningSupervisor._tenants 读取未删 Run 的谓词。按实际枚举频率和租户分布，比较枚举、开关读取及处理的完整循环。

- **Invariants / Failure cases**: I5 · RISK-02。所有未删 Run 对应租户去重排序，包含只有终态的租户。保持 leader、先枚举再查开关和逐租户事务。枚举或设置读取失败由外层告警后下轮重试，租户处理失败保留计数和隔离，已提交事实不重复。
- **Verification**: TC-08、TC-10。覆盖空库、仅软删、仅终态、重复租户、启停混合、失去 leader、枚举或设置失败、单租户异常与恢复。逐轮对齐有序租户、实际处理者及告警。
- **Non-goals / Compatibility**: 不按活跃态缩小范围，不改开关、学习行为、选主或统计口径。

### Checklist

- [x] 比较每轮租户顺序、启停判定和故障后继续范围，核已完成租户事实。
- [x] 记录枚举占比、完整周期与每秒成本，独立说明采纳或保留原因。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T13:32:16.738Z] started tests=8ccc92d1fe09

### Verification

- 2026-12-28 [学习周期](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.016-learning.md) 两组独立克隆各跑两拍。3 与 123 租户均按序核对，开关、提取、两次选主检查一致。次拍扫描均 227 块，完整周期无稳定收益，保留原查询。
- 2026-12-28T13:39:08.217Z PASS commands=1/1 executed=1 deduped=0 elapsed=6246ms tests=8ccc92d1fe09 head=636949d67012 dirty=1
  - sql-016 PASS exit=0
- 隔离 PostgreSQL 15 与 Redis 6.2.20 下 task finish 通过 7 项，未跳过。核实失去领导权、枚举与设置失败、逐租户故障隔离和恢复去重。


## TASK-017: 评估 WebChat 跨会话指定文件版本的发布核验

- **Status**: done
- **Depends**: TASK-004
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#失败与副作用, database-sql-performance.backend.design.md#并发与一致性, database-sql-performance.backend.design.md#性能设计
- **Scenarios**: S-06, E-04
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, im/harness-im#RULE-im-006, im/harness-im#RULE-006, im/harness-im#RULE-im-005, im/harness-im#RULE-011, arch/harness-arch#RULE-002, auth/harness-auth#RULE-auth-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/webchat_artifacts.py, tests/agent_runtime/test_capacity_webchat_artifact_resolve.py, tests/gateway/test_capacity_webchat_artifact_download.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.017-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-017",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_capacity_webchat_artifact_resolve.py",
      "tests/gateway/test_capacity_webchat_artifact_download.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-06 · API-06。只评估 _assert_published。先测未删条件，通用计划确有负担才试将内部 PUBLISH_EVENT_TYPE 用带显式字符串类型的 literal_execute 渲染。请求值仍绑定，保留原事件类型、租户、目标会话、产物、校验值和 LIMIT 1。

- **Invariants / Failure cases**: I6 · RISK-02、03。依次核目标会话与入口、产物归属、发布事实、来源用户与助手、_reference_at 指定版本。未授权不读字节，存储或校验失败释放资源，重试重新核权，禁止回退当前版本和泄露存储键。
- **Verification**: TC-09、TC-10。源会话同一 artifact_id 有真实 v1、v2，目标仅发布 v1。源 v2 与目标 v1 成功且字节相符，目标 v2 返回原 404。覆盖长短会话、缺发布、错租户或主体、撤权、删除、内部留档及损坏。采用时在合版后人工加验 S-06、E-04。
- **Non-goals / Compatibility**: 保持同会话直取与任务中心下载原授权路径，不拼接请求参数、固定索引或增加授权缓存。

### Checklist

- [x] 用有效身份对照合法与拒绝请求，核拒绝时无越权文件读取，分别记录命中、未命中及下载校验成本。
- [x] 按实际频率和完整操作收益记录是否纳入，列明两项条件场景的适用性。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T13:39:53.103Z] started tests=23ea1fb98441

### Verification

- 2026-12-28 [跨会话文件核验](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.017-publication.md) 两组各 7 类，合计 896 次计时。固定内部事件类型可减少长会话拒绝开销，正常命中耗时和 CPU 未稳定改善，跨会话频率未知。保留原实现，S-06、E-04 按用户要求额外验证。
- 2026-12-28T13:43:16.487Z FAIL commands=0/1 executed=1 deduped=0 elapsed=9353ms tests=23ea1fb98441 head=e8686c5c3afd dirty=1
  - sql-017 FAIL exit=2
- 2026-12-28T13:44:12.651Z PASS commands=1/1 executed=1 deduped=0 elapsed=9172ms tests=23ea1fb98441 head=e8686c5c3afd dirty=1
  - sql-017 PASS exit=0
- 首次 13 通过、1 失败。旧断言漏列 AttachmentRef.version，补字段及行值校验后，隔离 PostgreSQL 15 和 Redis 6.2.20 下 task finish 通过 14 项，未跳过。


## TASK-018: 独立回归 Worker 到期调度、工作区与排空

- **Status**: done
- **Depends**: TASK-005, TASK-009, TASK-011, TASK-012, TASK-013, TASK-014, TASK-015, TASK-016, TASK-017
- **Source**: database-sql-performance.backend.design.md#性能设计, database-sql-performance.backend.design.md#43-监控告警, database-sql-performance.backend.design.md#254-验证环境假设
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, time/harness-time#RULE-time-001, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-003, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: tests/agent_worker/test_worker_leases.py, tests/agent_worker/test_worker_wakeup_loops.py, tests/agent_worker/test_workspace_assembly.py, tests/agent_worker/test_capacity_webchat_worker_slots.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.018-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-018",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_worker/test_worker_leases.py",
      "tests/agent_worker/test_worker_wakeup_loops.py",
      "tests/agent_worker/test_workspace_assembly.py",
      "tests/agent_worker/test_capacity_webchat_worker_slots.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

NFR-01、02 · TC-10。使用与 019 相同的合版清单，复用 [Worker 回归方法与原始窗口](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.worker-baseline.zip)，核 PRD §2.2 的 E3、E6。隔离克隆，4 个 Worker 各 1 核、2 GiB、8 槽，自然竞争到期任务。

- **Invariants / Failure cases**: I2、I4 · RISK-02。预置到期放行，无 HTTP 创建和 Redis 提交唤醒。按任务核计划、一次领取、一次完成、输出、工作区及零剩余有效租约。缺任务、重领、残留、异常和重启均留样，不截短排空。
- **Verification**: TC-10。依次预热 8 条、空闲 10 秒、16 条每秒 0.65 条、32 条同时、48 条每秒 8 条、64 条同时。统计领取分布、末 8 条与整轮排空、CPU、PG 块、吞吐及到期至完成耗时。空闲独立按秒，合并原始延迟样本。
- **Non-goals / Compatibility**: 不调整 Worker 分配策略或人为均分。历史两轮只作调度回归，不能给提交和列表查询归因，也不充当正式尾延迟达标样本。

### Checklist

- [x] 按原方法复算并记录固定放行参照 738.46 块/成功、1.385 条/秒、P95 29.22 秒，空闲 1,357.11 块/秒，逐项列出其他窗口及环境差异。
- [x] 用同条件修复版与候选版核实异常，分开历史 C 至 E 的差异和本轮变化。用原窗口复算方法逐轮核对当前清单、每副本的结果与未覆盖项。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T13:45:36.706Z] started tests=b40112881db6

### Verification

- 2026-12-28 [Worker 四轮回归](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.018-worker.md) 按 004 修复树和 63d7f0c3 合版做 AB、BA 两对，672 条任务和各轮租约、工作区核账相符。固定放行两序排空均变慢，保留风险，调度结果不充当提交入口验收。
- 2026-12-28T14:01:30.448Z PASS commands=1/1 executed=1 deduped=0 elapsed=33090ms tests=b40112881db6 head=63d7f0c30723 dirty=1
  - sql-018 PASS exit=0
- task finish 隔离回归 58 项通过、无跳过。四轮调度及历史 E3/E6 已由解压脚本复算，未将其作为正式尾延迟达标证据。


## TASK-019: 用冻结对照复测合版并逐入口判定性能

- **Status**: done
- **Depends**: TASK-005, TASK-009, TASK-011, TASK-012, TASK-013, TASK-014, TASK-015, TASK-016, TASK-017
- **Source**: database-sql-performance.backend.design.md#253-非功能指标, database-sql-performance.backend.design.md#性能设计, database-sql-performance.backend.design.md#43-监控告警, database-sql-performance.backend.design.md#53-未决问题
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data#RULE-data-001, time/harness-time#RULE-time-001, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: tests/capacity/test_capacity_tooling.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_capacity_report.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.019-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-019",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/capacity/test_capacity_tooling.py",
      "tests/capacity/test_capacity_webchat_baseline.py",
      "tests/capacity/test_capacity_webchat_capacity_report.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

NFR-01、02、03 · TC-10。汇总各项采纳与保留记录，按 004 清单从同一纯修复版构建合版，重跑真实四服务的四组 P0 与全部纳入的 P1。独立于 018 的预置任务调度。输出可复算的分项和合版对照报告。

- **Invariants / Failure cases**: I1～I6 · RISK-01～03。逐类对齐正确分母、库级与顶层语句、临时块、物理 IO、锁、连接、CPU、内存、WAL 和 Redis。检测成本跨入口转移。异常、数据污染、额外副作用、分项不足或版本不一致均阻断通过。
- **Verification**: TC-01～TC-10。覆盖空闲、低速、小批、固定放行及突发积压的适用入口，计至末条。逐入口与负载列总数、成功率、单位块、吞吐、P50/P95/P99、首段和排空，保留两序及噪声、下界、样本量和排除轮。查询按权限、字段、空值、总数和顺序判对。
- **Non-goals / Compatibility**: 不以平均值抵消局部回退，不删除失败窗或事后调整样本。撤回单项后重建，先核受影响入口的小样本，再正式复测整个合版。合版清单变更后，018 的旧结果仅留作历史记录，用最终组合重新回归。

### Checklist

- [x] 审计分别放大历史、摘要宽度、同执行出网和同时间密度至十倍，核常规与受限内存。逐行对照 PRD §2.3 必降和防退清单，涵盖独立选项、三个列表入口、首次及重放、执行查重实际命中与未命中、每秒及每周期，不将无样本记为通过。
- [x] 在需求目录保存脱敏原始输入、分项、复算方法、版本指纹及结论，按 003 的方法读取本轮清单独立复算，验证能识别丢窗、漏发、错误终态、缺分项和顺序偏差。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T14:02:34.638Z] started tests=88dfddcad1a2

### Verification

- 2026-12-29 同一冻结组合新增 114 对，复用 54 对同版，4 包解压复算通过。四组 P0 必降达标，15 个防退指标未达标，保留两次排除首侧，暂停放量。详见 [019 合版判定](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.019-combined.md)。
- 2026-12-28T19:50:16.340Z PASS commands=1/1 executed=1 deduped=0 elapsed=56307ms tests=88dfddcad1a2 head=c59a055c9f23 dirty=1
  - sql-019 PASS exit=0
- task finish 通过 62 项声明测试。三组分项见 [提交](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.019-submission.md)、[查询](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.019-queries.md)、[Runtime](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.019-runtime.md)。性能判定不通过，保留 B 用于 020 回退与浏览器验收。


## TASK-020: 演练保留并发修复的分服务回退并交接人工验收

- **Status**: done
- **Depends**: TASK-018, TASK-019
- **Source**: database-sql-performance.backend.design.md#42-发布与回滚, database-sql-performance.backend.design.md#契约与演进, database-sql-performance.backend.design.md#24-范围与边界, database-sql-performance.backend.design.md#252-功能验收场景, database-sql-performance.backend.design.md#33-架构设计
- **Scenarios**: S-01, S-07, E-01, E-05, E-06, S-02, S-03, B-01, E-02, S-04, S-05, B-02, E-03, S-06, E-04
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-001, api/harness-api#RULE-api-002, im/harness-im#RULE-im-006, im/harness-im#RULE-006, im/harness-im#RULE-im-005, im/harness-im#RULE-011, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-003, arch/harness-arch#RULE-001, arch/harness-arch#RULE-002, auth/harness-auth#RULE-auth-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/gateway/test_msswweb_surface.py, tests/gateway/test_msswweb_chat_auth.py, tests/agent_runtime/test_msswweb_cross_entry_conversation.py, tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_run_idempotency.py, tests/agent_worker/test_api.py, tests/agent_worker/test_submission_idempotency.py, tests/gateway/test_async_task_center.py, tests/gateway/test_capacity_webchat_artifact_download.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.020-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-020",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/architecture/test_import_direction.py",
      "tests/architecture/test_im_gateway_boundaries.py",
      "tests/gateway/test_msswweb_surface.py",
      "tests/gateway/test_msswweb_chat_auth.py",
      "tests/agent_runtime/test_msswweb_cross_entry_conversation.py",
      "tests/agent_runtime/test_runs_api.py",
      "tests/agent_runtime/test_run_idempotency.py",
      "tests/agent_worker/test_api.py",
      "tests/agent_worker/test_submission_idempotency.py",
      "tests/gateway/test_async_task_center.py",
      "tests/gateway/test_capacity_webchat_artifact_download.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

NFR-03、04 · 设计 §4.2。用最终组合在隔离栈按服务演练纯修复版 → SQL 候选版 → 纯修复版。保留同一批会话、提交、执行、事件和文件，核查跨版本读取与原身份重放。汇总 001～019 的证据、待验与阻断项。

- **Invariants / Failure cases**: I1～I6 · RISK-01～03。出现越权、误停、错误回执、总数或状态差异、额外文件及重复性能退化时停止放量，撤回对应 SQL 或镜像，保留 001、002。已提交事实不变，禁止通过重做写入修补读差异。
- **Verification**: TC-01～TC-10。各段复跑 001、002 的双连接反例，核首次结果、无重复执行与提示、权限、追踪、进度和指定文件版本。核 BFF 入口、头、身份、事件、错误、任务和文件契约，Gateway 无查库依赖。按场景准备有效身份、隔离数据及故障点，WebChat 双窗和 Console 分别交接。
- **Non-goals / Compatibility**: 不实际发布、不回滚数据库或两项并发修复，不把浏览器纳入 CI。外部 MSSWWEB 客户端、签发及真实交付未实测。人工结果须由实际执行人员独立记录。

### Checklist

- [x] 留存三段读取对照和分服务撤回步骤，复核最终组合与 018、019 版本一致，确认无数据转换或补写。
- [x] 交付 13 项必验清单，017 纳入才追加 S-06、E-04。明确各项前置、脱敏证据位置和当前执行状态，未执行保留待验，等待用户验收和代码审查。

### Spec Delta

```json
[]
```

### Log

- [2026-12-27] created
- [2026-12-28T19:50:46.282Z] started tests=059df540e7d3

### Verification

- 2026-12-29 同一清单完成七段真实服务切换与业务快照核验，另库七组双连接 49 例、补充契约 27 项均通过。证据包离线校验通过。[逐段撤回与交接](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.020-rollback.md) 已交付，13 项必验和另 2 项均交接浏览器执行。019 性能未通过。
- 2026-12-28T19:55:57.655Z PASS commands=1/1 executed=1 deduped=0 elapsed=39240ms tests=059df540e7d3 head=3099e6d95d91 dirty=1
  - sql-020 PASS exit=0
- task finish 通过 173 项声明测试。仅代表声明回归与本项演练完成。保留 018、019 性能阻断，未归档、未发布。

## TASK-021: 修复 B-02 同时间跨页漏项和 E-05 原会话已有消息时的创建重试

- **Status**: done
- **Depends**: TASK-020
- **Source**: database-sql-performance.backend.design.md#36-接口设计, database-sql-performance.backend.design.md#并发与一致性
- **Scenarios**: B-02, E-05
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-001, api/harness-api#RULE-api-002, im/harness-im#RULE-im-006, auth/harness-auth#RULE-auth-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002, time/harness-time#RULE-time-001, im/harness-im#RULE-006, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-010, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-003, arch/harness-arch#RULE-001, arch/harness-arch#RULE-002, im/harness-im#RULE-im-005
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/task_service.py, apps/agent-runtime/src/muad_agent_runtime/application/dto.py, apps/agent-runtime/src/muad_agent_runtime/api/runs.py, apps/console-platform/frontend/src/modules/webchat/conversationState.ts, apps/console-platform/frontend/src/modules/webchat/components/ConversationSidebar.tsx, tests/agent_worker/test_admin_tasks.py, tests/agent_worker/test_async_task_center_read.py, tests/agent_runtime/test_runs_api.py, tests/frontend/test_capacity_webchat_history_sidebar.py, tests/frontend/test_capacity_webchat_conversation_state.py, .code-flow/tasks/2026-12-27/database-sql-performance/database-sql-performance.021-*
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sql-021",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_worker/test_admin_tasks.py",
      "tests/agent_worker/test_task_service.py",
      "tests/agent_worker/test_async_task_center_read.py",
      "tests/console_tasks/test_tasks_api.py",
      "tests/agent_runtime/test_runs_api.py",
      "tests/agent_runtime/test_run_idempotency.py",
      "tests/agent_runtime/test_capacity_webchat_conversation_scope.py",
      "tests/agent_runtime/test_msswweb_cross_entry_conversation.py",
      "tests/gateway/test_runtime_client.py",
      "tests/gateway/test_msswweb_surface.py",
      "tests/frontend/test_capacity_webchat_conversation_state.py",
      "tests/frontend/test_capacity_webchat_history_sidebar.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

2026-12-29 按用户要求修复合版验收的两个反例。FEAT-04 仅对同时间任务补唯一顺序，保留时间主序和精确计数。FEAT-02 复用原身份检查，创建重试返回初次回执，实时详情仍读取当前事实。保留 018、019 旧版结论和原始失败记录。

### Checklist

- [x] B-02 以原 40 条同刻样本和跨页回归核对每页顺序、总数和唯一成员，检查共享列表入口小样本。
- [x] E-05 在另一窗口先发消息后用原键重试，验证原会话、回执与既有历史，覆盖归属及软删除。
- [x] 记录两项复验结果和证据范围，核对两项复验所用隔离服务清理。

### Spec Delta

```json
[]
```

### Log

- [2026-12-29] created
- [2026-12-29T00:19:29.130Z] started tests=c7e8896f7af3
- [2026-12-29T00:32:39.932Z] reopen: 复核 E-05 发现同会话回读可能中止新请求，补索引失败和视图信号回归。

### Verification

- [原场景复验](database-sql-performance.scenarios.md#task-021-返修复验)使用独立 PostgreSQL、Redis、四个真实服务、生产前端构建与受控模型端。B-02 两轮各 60 个位置均为 60 项，40 条同刻任务完整。E-05 另一窗口先发言后甲用原键重放得到相同 201，自动读回原问答。连续丢弃空会话两次响应也仅建一项。隔离浏览器栈与采集实例已清理。
- 同一会话补读保留当前视图信号。再次构建复验，索引延迟时输入的草稿保留，索引单次 500 时仍能看到两条原消息，侧栏手动重试仅重读一次索引。两个浏览器栈均已清理。
- 共享列表 18 组共 1,152 次计量。SQL 次数和 Worker 响应字节无变化，15 组逻辑块不变，3 组各增 1～4 块。未重跑 018、019，保留合版暂停放量结论。
- 2026-12-29T00:30:09.514Z PASS commands=1/1 executed=1 deduped=0 elapsed=46594ms tests=c7e8896f7af3 head=2750b533db57 dirty=1
  - sql-021 PASS exit=0
- 2026-12-29T00:36:35.328Z PASS commands=1/1 executed=1 deduped=0 elapsed=46997ms tests=c7e8896f7af3 head=2750b533db57 dirty=1
  - sql-021 PASS exit=0
- 最终前端构建与类型检查通过。重开后在独立数据库和缓存上执行 `task finish`，196 项通过，未跳过。两次验证均在提交前执行，声明测试命令未变。隔离服务已回收，dev 已连同 Connector 恢复，五个服务和前端健康检查均返回 200。
