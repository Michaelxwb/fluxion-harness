---
{"version":1,"requirement":"codebase-simplification"}
---
# Tasks: 全仓代码精简与公共包复用

[PRD v0.2](codebase-simplification.prd.md) · [后端与全仓设计 v0.3](codebase-simplification.backend.design.md) · [前端设计 v0.3](codebase-simplification.frontend.design.md) · [14 个人工场景](codebase-simplification.scenarios.md)

**交付条件**　先保住数据、权限、恢复和测试覆盖。Worker 已有工作区、正常配额、固定 Skill 的每次成功 PG 逻辑块必须可重复下降，其余受影响路径逐场景零回退。全期可归属净减须为正，50% 是挑战目标。三项分别判定。

| 批次 | TASK | 需求与优先级 | 本批交付 |
|---|---|---|---|
| 一 | 001–002 | FEAT-01、FEAT-08 · P0 | 复核 19 项发现、28 组候选和并行归属。校准采集后冻结代码、行为和真实负载 |
| 二 | 003–009 | FEAT-02、04、06、07 · P0 | 独立修复租约、附件、导出、整轮降级、合并受理、授权和分页。先保留反例再验修复 |
| 三 | 010–012 | FEAT-02 · P0 | 共用预览、模型数值、平台失败识别，验证实时与恢复结果 |
| 四 | 013–015 | FEAT-07 · P0 | 在各自正确性修复之上减少工作区、附件和导出访问，独立验收主路径实降 |
| 五 | 016–019 | FEAT-03、04 · P0 | 复用指标、Redis 种子、HTTP 取码和设置 GET，核调用身份、计量与连接归属 |
| 六 | 020–024 | FEAT-05 · P0 | 服务、结构、解析、前端工具和九入口逐例对照，保留隔离与失败诊断 |
| 七 | 025–032 | FEAT-06、07 · P1 | 分别裁决授权交互、名单查询、分页、下载、幂等、设置投影、Fire 和 IM。仅采纳等价且有收益的改动 |
| 八 | 033–035 | FEAT-02、08 · P0 核验 | 复核审核查找、Python 删除候选与前端样式覆盖。逐项证明可删性 |
| 九 | 036 | FEAT-01、08 · P0 | 对初始基线复测整个候选，核对收益、回退、人工记录和风险 |

**依赖与责任**　按表中批次整合，Depends 只列前置交付。独立任务可分别取证，共用文件按调用段顺序合并。后端 §5.3 的采集和归属由 001–002 核实，租约、提交、截断、外置由 003–006 核实，客户端、清理竞争、触发反转和仓外使用分别落到 019、014、031、034。前端 §4.2 的九入口、产物刷新、版本并存和动态引用分别落到 024、025、028、035。证据不足仅阻止相应变更或结论，P1 保留原实现也要交付反例、测量和决定。

**并行工作**　以实施时的仓库和未提交差异重新核算，03454706 仅为设计审计参照。核对同期 [Agent Loop Performance](../agent-loop-performance/agent-loop-performance.md) 的采集 001–005、Fire 015、受理 026、上传与回收 038、任务中心 042，以及工具包抽取。复用已交付的同义实现与探针，不绑定仓外任务状态。不能分离归属时暂停相应计量。改前改后使用同一版采集器。

**共同边界**　按 NFR-01 对照行为、NFR-02 核复用边界、NFR-03 核可维护性、NFR-04 核安全、NFR-05 核验证与回滚。先补能检出错误实现的测试。独立修复单独提交和验收，以修复版作为随后等价对照。每批同步切换共享包、直接调用、导出、夹具、依赖、锁文件和装配，删除原副本。Paths 中的模式仅限定相应消费点。新增辅助文件是建议落点，能用原模块就不新增，未采用的候选不建空文件。保留业务锁序、租户过滤、审计、脱敏、原错误与取消语义，存在性按租户计数。强类型，单函数单一职责且不超过 50 行，SQL 参数化，无硬编码凭据、静默吞错或密集循环内网络请求。

**正式对照**　按后端 §2.5、§3.7 复现 Runtime 8、Worker 4，各单进程 8 槽，每 Pod 硬限 1 核 2 GiB，含子进程。Console 两副本各两进程，Gateway、启用的 Connector、Nginx 各两副本。隔离 PG 15.5 同步提交与备库、Redis 6.2.20 Cluster 四主两从、真实 HTTP 和共享产物盘。逐进程核覆盖，同种子独立恢复，固定输入、预热、到达、并发和后台开关，前后交替复测，保留全部失败轮。

- NFR-06 按后端 §3.7 同一文件口径分别复算生产、测试和其他，计入新增公共实现和测试，扣除纯格式、注释和移位等虚减。列原始行数、增删、可计净减、净减率及距目标行数 `max(0, ceil(基线行数 / 2) − 可计净减)`。全期只重放本需求改动，不加总各批比例。
- NFR-07 按业务身份去重，主路径用 `ΣΔ(blks_hit + blks_read) / Σ唯一成功`。第四批和整版均对照主路径实降，其他批次核各触达路径不升。计入两端及后台，记录物理读写、WAL、SQL、提交回滚、锁和连接，执行计划在窗外核验。故障按每次注入的预期处置、耗时和成本单列，正常和异常分开对账。
- NFR-08 吞吐用累计唯一成功除以累计业务墙钟，同场景合并原样本取最近秩 P50/P95/P99。成功率、吞吐不降，错误率、关键延迟、单位成功 CPU、数据库和网络成本不升。固定到达和空闲另核每秒压力，饱和报告余量。缺样、预期有成功但分母为零、环境漂移或配对复采样无法排除回退均未通过。无默认容差，不跨批或跨场景抵消。

**执行与证据**　Tests 是各项声明的相关回归。T1～T11 与 V1～V5 分别对应后端 §3.7 和前端 §4.3，反例在相应文件补齐。实施时按实际迁移清单补跑所有受影响用例。先排除残留开发服务，准备已迁移且可克隆的隔离基础库、独占 Redis 和真实依赖。普通回归的预检不会替用例创建基础库。验收域用自身隔离夹具单独进程运行。沙箱验收按原夹具准备 Docker 和 bwrap 探针镜像，003 的会话测试还要确认容器能连接隔离 Redis 和 Console。禁止共用开发库或向生产施压。不得用缺依赖、零用例和跳过冒充通过。

- 前端变更补跑 `uv run python scripts/check_frontend_i18n.py` 和 `npm --prefix apps/console-platform/frontend run build`，按前端 §2.4.1 固定工具版本和视口，覆盖桌面、窄屏、中英文、亮暗主题、键盘确认或取消及焦点返回。下载按钮的可访问名称须含文件名。浏览器按 Scenarios 用真实登录、构建和服务人工执行，不拦截业务请求伪造成功。无对应人工场景的任务由自动化或受控故障验证。全量验收沿用 `make acceptance`，CI 独立跑 pytest、验收和组件。
- 每项在 Verification 记录实际命令、基线与候选、旧新结果、测试映射、脱敏原始样本位置、差异、撤回演练及遗留风险。`task finish` 的快测和自动勾选不能证明性能、人工或发布验收通过。对无法自动化的真实断连、实际收件、部署及回退，单列未验证项。
- 每批按后端 §4.1～4.3 检查角色独立安装与启停。发生越权、泄漏、数据丢失、重复副作用或无法解释的差异时停止放量，按依赖逆序回退同批构建。持权切换和回退先停领并排空两宿主，禁止混跑旧释放逻辑。留存原始数据、队列、未核实文件和消息。只改测试的批次单独撤回测试差异。

**范围与规范**　不做功能下线、兼容转发、双写、数据库迁移、回填、新服务、跨请求缓存或执行内核重写。F01 日历、F02 标题、Connector 计量归类及跨服务执行代次协议另案。当前规则支持本设计，Spec Delta 均为空。若实证存在冲突，在对应任务声明精确规则增量并复核。

## TASK-001: 核对改动归属并校准容量采集

- **Status**: draft
- **Depends**:
- **Source**: codebase-simplification.backend.design.md#31-现状与边界, codebase-simplification.backend.design.md#19-项发现与处置, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#代码计量和删除证明, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.backend.design.md#53-未决问题
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-014, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-003, persistence/harness-data#RULE-data-001, test/harness-test#RULE-001, test/harness-test#RULE-test-001
- **Paths**: tests/capacity/metrics.py, tests/capacity/driver.py, tests/capacity/report.py, tests/capacity/slo.py, scripts/probe_runtime_pg.py, scripts/capacity/diag.py, scripts/capacity/PLAYBOOK.md, tests/capacity/test_capacity_tooling.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_load_driver.py, tests/capacity/test_capacity_webchat_capacity_report.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-001",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/capacity/test_capacity_tooling.py",
      "tests/capacity/test_capacity_webchat_baseline.py",
      "tests/capacity/test_capacity_webchat_load_driver.py",
      "tests/capacity/test_capacity_webchat_capacity_report.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-01、FEAT-08 · NFR-06。先固化实施前 commit、索引和工作树差异、未跟踪文件摘要及工具版本。按原口径复算 19 项发现和 28 组候选，标注并行归属。复用现有采集器，修正经实测仍缺失的统计与请求对账。

- **Invariants / Failure cases**　INV-03、INV-07，R3。监控库按目标业务库名称或 OID 采集，业务 COUNT、执行计划和边界探测移出业务窗。保留每次计划到达、实际发送、身份、超时、未发、积压和排空。计量变化需同用于前后构建。
- **Verification**　业务库有负载、监控库空闲以及反向负载均能正确归属。第三轮超时仍保留前两轮 Run。模拟缺进程、重启、重置和负增量，确保无效轮不能判通过。 F01 用非默认地区，F02 用空文本配纯暂存和直传件做双语回放，独立登记。
- **Non-goals / Compatibility**　不复用其他需求的收益数据，不建第二套采集器，不修改业务执行。F01 日历、F02 标题只登记反例和已有行为。

### Checklist

- [ ] 按后端 §3.1 复算 AST 分组和非同写法的重复。保留签名、作用域、装饰器、调用方与逐文件归属，重叠项只计一次。
- [ ] 记录采集器版本及自检原始样本。无法分离并行改动或统计污染时不冻结正式基线。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-002: 冻结真实 Worker 工作区负载及全链路基线

- **Status**: draft
- **Depends**: TASK-001
- **Source**: codebase-simplification.backend.design.md#验证环境, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.backend.design.md#代码计量和删除证明, codebase-simplification.backend.design.md#53-未决问题
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, artifact/harness-skill#RULE-021, time/harness-time#RULE-002, persistence/harness-data#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/agent_worker/helpers.py, tests/agent_worker/test_worker_maintenance.py, tests/capacity/test_capacity_tooling.py, tests/capacity/test_capacity_webchat_load_profile.py, tests/capacity/test_capacity_webchat_capacity_report.py, tests/agent_worker/test_task_executor.py, tests/agent_worker/test_worker_lifecycle.py, tests/capacity/profile.py, tests/capacity/driver.py, tests/capacity/metrics.py, tests/capacity/report.py, scripts/capacity/PLAYBOOK.md
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-002",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/capacity/test_capacity_tooling.py",
      "tests/capacity/test_capacity_webchat_load_profile.py",
      "tests/capacity/test_capacity_webchat_capacity_report.py",
      "tests/agent_worker/test_worker_maintenance.py",
      "tests/agent_worker/test_task_executor.py",
      "tests/agent_worker/test_worker_lifecycle.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-01、FEAT-07 · NFR-07、NFR-08。按 T6 固定 policy_check 包字节和输入，沿用 persist_task 数据结构，输入为 `{"customers":["A"]}`，每条使用独立执行 ID 和幂等键。固定租户、用户、Agent、Skill，逐项生成对应冻结身份与哈希。窗口外预建目录、入队和预热，用 not_before 控制放行。冻结各受影响场景的原始样本。

- **Invariants / Failure cases**　INV-05、INV-07，R3。已有独立工作区、标准配额和固定文件规模是主组。首次创建、豁免、共享目录、拒绝和用量变化单列。不可漏算尝试、子进程、锁、维护和清理成本。
- **Verification**　T6 快测检查固定输入能通过生产装配，缺工作区、重复终态、无回显或未释放均不能算成功。正式窗从首批可领至最后收尾或统一截止，逐项核对领取、COMPLETED、唯一终态事件、应有回传与用量。
- **Non-goals / Compatibility**　不以裸执行器、内存存储、同步 Skill 混测或单副本结果代替主路径。不调整配额或副本以达标。

### Checklist

- [ ] 冻结输入清单、并发与到达、时钟边界、数据种子、预热和固定负载、饱和、空闲各组。
- [ ] 留存各副本和进程覆盖、有效业务分母、PG 与容器原始计数及可复跑基线，缺项标明未通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-003: 让工作区结算与释放只接受本次有效租约

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#p0-修复与降-io-边界, codebase-simplification.backend.design.md#35-数据设计, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#42-发布与回滚
- **Scenarios**:
- **Spec-Refs**: artifact/harness-skill#RULE-018, artifact/harness-skill#RULE-021, time/harness-time#RULE-002, persistence/harness-data#RULE-001, persistence/harness-data#RULE-data-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/**, apps/agent-runtime/src/muad_agent_runtime/infrastructure/workspace_store.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/draft_test_workspace.py, apps/agent-runtime/src/muad_agent_runtime/application/workspace_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/infrastructure/workspace_store.py, apps/agent-worker/src/muad_agent_worker/worker/assembly.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/workspace_maintenance.py, tests/acceptance/user_skill_sandbox/**, tests/agent_runtime/test_workspace_lifecycle_transactions.py, tests/agent_runtime/test_workspace_maintenance.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_runtime/test_draft_shell_occupancy.py, tests/agent_core/test_shared_workspace_data.py, tests/agent_worker/test_worker_maintenance.py, tests/agent_worker/test_task_executor.py, tests/agent_worker/test_worker_lifecycle.py, tests/agent_worker/test_workspace_assembly.py, tests/agent_worker/test_egress_budget_lifecycle.py, tests/acceptance/user_skill_sandbox/test_workspace_store.py, tests/acceptance/user_skill_sandbox/test_e_06.py, tests/acceptance/user_skill_sandbox/test_workspace_cleanup.py, tests/acceptance/user_skill_sandbox/test_workspace_cleanup_dialogue.py, tests/acceptance/user_skill_sandbox/test_b_01.py, tests/acceptance/user_skill_sandbox/test_s_11.py, tests/acceptance/user_skill_sandbox/test_session_manager.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-003-1",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_workspace_lifecycle_transactions.py",
      "tests/agent_runtime/test_workspace_maintenance.py",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/agent_runtime/test_draft_shell_occupancy.py",
      "tests/agent_core/test_shared_workspace_data.py",
      "tests/agent_worker/test_worker_maintenance.py",
      "tests/agent_worker/test_task_executor.py",
      "tests/agent_worker/test_worker_lifecycle.py",
      "tests/agent_worker/test_workspace_assembly.py",
      "tests/agent_worker/test_egress_budget_lifecycle.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "simplify-003-2",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/acceptance/user_skill_sandbox/test_workspace_store.py",
      "tests/acceptance/user_skill_sandbox/test_e_06.py",
      "tests/acceptance/user_skill_sandbox/test_workspace_cleanup.py",
      "tests/acceptance/user_skill_sandbox/test_workspace_cleanup_dialogue.py",
      "tests/acceptance/user_skill_sandbox/test_b_01.py",
      "tests/acceptance/user_skill_sandbox/test_s_11.py",
      "tests/acceptance/user_skill_sandbox/test_session_manager.py"
    ],
    "timeout": 900,
    "parallel": false
  }
]
```

### Description

FEAT-07 · F07、G06、G11、G12、G15、G16、G17。Core 记录和句柄传递工作区与租约的 update_time，两个存储同批实现 acquire_with_quota、finish_lease 和 release。切换 Skill、Shell、草稿、准备失败和全部假存储，去掉按 ID 写用量或释放的旁路。

- **Invariants / Failure cases**　INV-05，M11、M12，R2。锁序为工作区到租约，锁后按 PG 时间授租。更新取 PG 时间与旧值加一微秒的较大值。结算按原执行、租约、代次及有效期条件释放，命中才同事务写变化的用量。扫描不持锁，单独释放不受其他执行改变工作区版本影响。
- **Verification**　T6 两端跑同一矩阵。同 ID 续租、旧释放、过期、取消、同值逆序完成、配额拒绝和清理竞争。首次版本冲突取独有新值后锁外重扫一次，再冲突不回写、条件释放并告警。扫描失败不得覆盖主结果。保留草稿准备锁，准备中取消等待线程退出，配额开关决定扫描，单次豁免不改变开关。
- **Non-goals / Compatibility**　此项独立修复持权与旧扫描问题，保留获取阶段的读写方式供 TASK-013 对照。无新增列或兼容转发，不变更共享目录、草稿隔离或 TTL。

### Checklist

- [ ] 补能复现旧持有者误写的红测，核最终行和目录，验证同值无更新、写失败整笔回滚。
- [ ] 迁移 refresh_usage 后释放的五个调用与两条 _release_quietly，核对公开导出和假存储，完成两宿主排空与回退验证。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-004: 保护新建和续跑中已提交或结果未知的附件

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#p0-修复与降-io-边界, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#35-数据设计
- **Scenarios**: S-01
- **Spec-Refs**: api/harness-api#RULE-api-002, artifact/harness-skill#RULE-010, im/harness-im#RULE-008, im/harness-im#RULE-018, persistence/harness-data#RULE-001, snapshot/harness-snapshot#RULE-003, secret/harness-secret#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/inbound.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/commit_verification.py, apps/agent-runtime/src/muad_agent_runtime/api/runs.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, tests/agent_runtime/test_run_idempotency.py, tests/agent_runtime/test_capacity_webchat_upload_staging.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/agent_runtime/test_inbound_attachments.py, tests/agent_runtime/test_capacity_webchat_retention.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-004",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_run_idempotency.py",
      "tests/agent_runtime/test_capacity_webchat_upload_staging.py",
      "tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py",
      "tests/agent_runtime/test_inbound_attachments.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-07 · F10。按既有键和指纹查重，链接成功立即登记。发布函数负责批内失败，成功后只转交本次暂存发布的产物。提交前复制身份和产物集合，一次移交清理权，新建与续跑共用。

- **Invariants / Failure cases**　INV-02、INV-04、INV-06，M13、M14，R2。重复取消只等待同一受保护任务，结束后传播原取消。仅去向不明时新会话核提交 ID、主体、租户、端点、原键与指纹、Run、会话、首序号及本批全部未删非 Task 产物的 ID 和键。空、部分、冲突或核实失败均保留文件并告警。
- **Verification**　T7 在链接、flush、提交成功后丢确认、二次取消和重放处注入异常。已提交沿用原回执与唤醒，保留 resumed、first_seq 和澄清事件范围。未知走非终局内部错误，验证已提交但未启动的 CREATED 可自行恢复，消息和执行各一次。
- **Non-goals / Compatibility**　不删直传、历史、冲突目标或暂存源，不无条件重放，不记永久拒绝，不修改 Gateway 上传登记、标题或受理锁序。

### Checklist

- [ ] 用同一 Run 多次提交区分新旧附件，核行、文件、响应与后续可读性。
- [ ] 证明正常提交零新增查询，确认回滚只清本批，记录重复取消与无客户端重试证据。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-005: 让 TASK 导出准确报告来源事件截断

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#p0-修复与降-io-边界, codebase-simplification.backend.design.md#失败与副作用矩阵
- **Scenarios**:
- **Spec-Refs**: api/harness-api#RULE-007, secret/harness-secret#RULE-001, persistence/harness-data#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/execution_export_repository.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export*.py, apps/console-platform/backend/src/muad_console_platform/api/execution_export.py, tests/console_platform/test_execution_export_repository.py, tests/console_platform/test_execution_export_render.py, tests/console_platform/test_execution_export_api.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-005",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/console_platform/test_execution_export_repository.py",
      "tests/console_platform/test_execution_export_render.py",
      "tests/console_platform/test_execution_export_api.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-07 · F12。沿用来源事件筛选和顺序，多取一条后用 _record_truncation 记录 events 的 omitted_events_lower_bound并裁回上限。主时间线仍由根任务事件计算，各格式使用最终裁剪后的同一报告。

- **Invariants / Failure cases**　INV-02、INV-06，M17。保持租户、只读快照、软删、局部告警和脱敏。来源截断使整包不完整，主线总数未知时不得编造。
- **Verification**　T9 验证来源无、恰限、越界、双重裁剪、计数失败和跨租户。主 2、来源 3、上限 2 时，主计数、总数、遗漏为 2、2、0，来源至少缺 1。核 JSON、ZIP、CSV、摘要及响应头。
- **Non-goals / Compatibility**　不新增 COUNT 或响应字段，不把整个来源 Run 算作主线，本项不改空集合查询。

### Checklist

- [ ] 用实际仓储触发静默截断反例，验证只取上限加一。
- [ ] 核对主线再次裁剪、未知总数和可选段失败后的所有输出。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-006: 工具结果部分外置失败时整轮内联且只计一次

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#失败与副作用矩阵
- **Scenarios**: S-01
- **Spec-Refs**: arch/harness-arch#RULE-007, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-004, artifact/harness-skill#RULE-018, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-001, worker/harness-worker#RULE-007, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/agent/runner.py, apps/agent-worker/src/muad_agent_worker/application/agentic/artifacts.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-worker/src/muad_agent_worker/infrastructure/task_artifact_client.py, tests/agent_runtime/test_artifact_round_budget.py, tests/agent_runtime/test_context_compaction_artifacts.py, tests/agent_worker/test_agentic_artifact_parity.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_core/test_scheduled_v2_kernel_ports.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py, tests/agent_worker/test_worker_outcomes.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-006",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_artifact_round_budget.py",
      "tests/agent_runtime/test_context_compaction_artifacts.py",
      "tests/agent_worker/test_agentic_artifact_parity.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_core/test_scheduled_v2_kernel_ports.py",
      "tests/agent_runtime/test_scheduled_v2_task_artifacts.py",
      "tests/agent_worker/test_worker_outcomes.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · F16。用真实 TaskArtifactRoundWriter 复现部分外置失败。Worker 在 finish_round 出口用 record_outcome 记录一次失败，Core 丢弃本轮局部替换并安全告警。最终结果外置独立处理，日志只取可信分类。

- **Invariants / Failure cases**　INV-01、INV-06，M05、M06、M07、M08，R2。摘要失败保留历史，批失败保留原正文、顺序与引用，取消原样传播。日志和指标不能带入原始响应或未知码。已确认远端写入核实租户、执行、版本与校验值。
- **Verification**　T1 真实三件中第二件失败，应仅两次写请求、全轮内联、一次告警和一次失败指标。注入丢回执与迟到写入，对照 Runtime 已有提交核实、文件和记录。失败不终止主执行。 Runtime 准备失败仅撤本轮，提交异常用独立会话查证，已提交沿用原引用。
- **Non-goals / Compatibility**　不改预览算法、共享异常协议或引入跨服务补删。文件名、清洗后的调用 ID 或校验值均不足以证明可删除。

### Checklist

- [ ] 补齐第二件失败、取消、未知与敏感标记探针，核主结果和原引用。
- [ ] 按归属对账已落远端的文件和行，不能核实的保留证据并告警，不新增正常请求。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-007: 统一设置快照读侧校验，拒绝合并受理中的非法物料

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#设置客户端与响应, codebase-simplification.backend.design.md#失败与副作用矩阵
- **Scenarios**: E-04
- **Spec-Refs**: arch/harness-arch#RULE-001, api/harness-api#RULE-api-001, auth/harness-auth#RULE-005, secret/harness-secret#RULE-002, logging/harness-log#RULE-log-001, snapshot/harness-snapshot#RULE-snapshot-001, test/harness-test#RULE-test-001
- **Paths**: packages/contracts/src/muad_contracts/platform_settings.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/console_client.py, tests/agent_runtime/test_platform_settings_source.py, tests/agent_runtime/test_console_client.py, tests/platform_sdk/test_skill_bridge.py, tests/console_tasks/test_worker_client.py, tests/gateway/test_runtime_client.py, tests/agent_worker/test_task_defaults_from_settings.py, tests/gateway/test_progress_settings.py, tests/im_connector/test_platform_settings_client.py, tests/console_internal/test_platform_settings_internal.py, tests/gateway/test_capacity_webchat_client_config_api.py, tests/agent_runtime/test_capacity_webchat_admission_create.py, tests/agent_runtime/test_capacity_webchat_admission_policy.py, tests/agent_runtime/test_capacity_webchat_admission_release.py, tests/gateway/test_capacity_webchat_upload_gateway.py, apps/agent-runtime/src/muad_agent_runtime/application/ports.py, apps/agent-worker/src/muad_agent_worker/application/ports.py, apps/im-gateway/src/muad_im_gateway/application/ports.py, apps/agent-runtime/src/muad_agent_runtime/application/run_admission.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/platform_settings_client.py, apps/agent-worker/src/muad_agent_worker/application/platform_settings.py, apps/agent-worker/src/muad_agent_worker/infrastructure/platform_settings_client.py, apps/im-gateway/src/muad_im_gateway/application/platform_settings.py, apps/im-gateway/src/muad_im_gateway/application/reply_locale.py, apps/im-gateway/src/muad_im_gateway/application/webchat_config.py, apps/im-gateway/src/muad_im_gateway/application/webchat_uploads.py, apps/im-gateway/src/muad_im_gateway/infrastructure/platform_settings_client.py, tests/agent_runtime/conftest.py, tests/agent_runtime/learning_wiring_support.py, tests/agent_worker/conftest.py, tests/agent_worker/helpers.py, tests/agent_runtime/test_*.py, tests/agent_worker/test_*.py, tests/gateway/test_*.py, tests/im_connector/test_*.py, tests/console_platform/test_learning*.py, tests/acceptance/user_skill_sandbox/test_e_04.py, tests/contracts/test_platform_settings.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-007-1",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_platform_settings_source.py",
      "tests/agent_runtime/test_console_client.py",
      "tests/platform_sdk/test_skill_bridge.py",
      "tests/console_tasks/test_worker_client.py",
      "tests/gateway/test_runtime_client.py",
      "tests/agent_worker/test_task_defaults_from_settings.py",
      "tests/gateway/test_progress_settings.py",
      "tests/im_connector/test_platform_settings_client.py",
      "tests/console_internal/test_platform_settings_internal.py",
      "tests/gateway/test_capacity_webchat_client_config_api.py",
      "tests/agent_runtime/test_capacity_webchat_admission_create.py",
      "tests/agent_runtime/test_capacity_webchat_admission_policy.py",
      "tests/agent_runtime/test_capacity_webchat_admission_release.py",
      "tests/gateway/test_capacity_webchat_upload_gateway.py",
      "tests/contracts/test_platform_settings.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "simplify-007-2",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/acceptance/user_skill_sandbox/test_e_04.py"
    ],
    "timeout": 900,
    "parallel": false
  }
]
```

### Description

FEAT-04 · F05。用反例复现合并 POST 对非法字段的静默转换。三份读侧快照迁到 contracts，保留冻结、slots 和独立空映射。直接迁移读侧类型、构造与导入。GET 的 revision 和 POST 的 settings_revision 分别连同 settings 交给 from_fields 校验。

- **Invariants / Failure cases**　INV-02、INV-03，M02。仅收非布尔整数和字典。保留合法零、空文档与定义 → 设置 → 凭据的校验顺序。非法值抛 PlatformSettingsError，宿主映射安全内部错误，取消原样传播。
- **Verification**　T3 分别注入缺字段、错别名、布尔、浮点、数字字符串、null、数组和多项同时出错。核返回、拒绝顺序、日志敏感标记、请求和失败计数。新建仍为一次 POST，零追加 GET。
- **Non-goals / Compatibility**　不改完整文档解析、默认值、凭据或 GET 连接装配。不作字段别名兼容、重试或失败填空。POST 不增加 GET 失败数。

### Checklist

- [ ] 先锁定旧 GET 正反例与 POST 的错误转换，再切换读侧类型，清理旧定义和转出。
- [ ] 用独立验收进程跑沙箱身份门控，核真实受理及四种服务身份，读取协议与连接迁移另验。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-008: 修复 Skill 和 MCP 授权的读写权限与单次反馈

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.frontend.design.md#cmp-01-授权页签, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵, codebase-simplification.frontend.design.md#35-组件接口契约
- **Scenarios**: S-02, E-01, B-02, B-03
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, ui/harness-ui#RULE-ui-001, ui/harness-ui#RULE-003, ui-detail/harness-ui-detail#RULE-ui-detail-001, i18n/harness-i18n#RULE-i18n-001, rel/harness-rel#RULE-rel-001, auth/harness-auth#RULE-auth-001, api/harness-api#RULE-api-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/skill-management/SkillDetailSideSheet.tsx, apps/console-platform/frontend/src/modules/skill-management/SkillPage.tsx, apps/console-platform/frontend/src/modules/skill-management/SelectedUserTable.tsx, apps/console-platform/frontend/src/modules/skill-management/services/skills.ts, apps/console-platform/frontend/src/modules/mcp-management/McpDetailSideSheet.tsx, apps/console-platform/frontend/src/modules/mcp-management/McpPage.tsx, apps/console-platform/frontend/src/modules/mcp-management/SelectedUserTable.tsx, apps/console-platform/frontend/src/modules/mcp-management/services/mcpServers.ts, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, e2e/tests/skill-management-ui.spec.ts, e2e/tests/mcp-management-ui.spec.ts, tests/frontend/test_api_client_contract.py, tests/frontend/test_common_tips_contract.py, tests/frontend/test_mcp_user_scope_contract.py, tests/frontend/test_skill_user_scope_contract.py, tests/frontend/test_agent_detail_relation_pagination_contract.py, tests/console_mcp/test_user_scope_api.py, tests/console_skill/test_user_scope_api.py, tests/frontend/test_list_object_actions_contract.py, tests/frontend/test_skill_detail_contract.py, tests/frontend/test_mcp_detail_contract.py, tests/frontend/test_skill_management_ui.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-008",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/frontend/test_api_client_contract.py",
      "tests/frontend/test_common_tips_contract.py",
      "tests/frontend/test_mcp_user_scope_contract.py",
      "tests/frontend/test_skill_user_scope_contract.py",
      "tests/frontend/test_agent_detail_relation_pagination_contract.py",
      "tests/console_mcp/test_user_scope_api.py",
      "tests/console_skill/test_user_scope_api.py",
      "tests/frontend/test_list_object_actions_contract.py",
      "tests/frontend/test_skill_detail_contract.py",
      "tests/frontend/test_mcp_detail_contract.py",
      "tests/frontend/test_skill_management_ui.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-06 · F13、CMP-01、NFR-04。先修详情身份与子表权限，再独立修提交反馈。Skill 子表要求父级传入 `canManage: boolean`，MCP 用 isAdmin。详情、名单、搜索分别使旧请求失效，写入绑定当次资源和用户。仅这两表候选与单关系写服务用 errorTip: 'never'，名单用页内错误，401 沿用统一跳转。

- **Invariants / Failure cases**　UI-01、UI-02、UI-03，U01、U02、U03、U04、U05，INV-02。ALL 零名单和候选，普通账号零候选与写入。撤权、切换或关闭时废弃旧选择、计时器和回调，提交前复查。明确拒绝保留原行，未确认只提示核实，均不重发。确认后重读当前页，再核资源并通知父级一次。
- **Verification**　V3 用真实拦截器和组件验证 A→B→A、关闭、旧 finally、新词防抖、确认中撤权、末页移除与写中换页。覆盖业务拒绝、HTTP 拒绝、离线带 code、缺确认、401、丢响应。Skill 删除含 deleted、MCP 删除空对象均成功。名单与父级读取失败只重试读，分别核提示、写入、审计和回调次数，拒绝或未确认不触发成功回调。
- **Non-goals / Compatibility**　不动共享拦截器、其他表或服务端鉴权，不先行增删行，不提公共 Hook，不省产物刷新。

### Checklist

- [ ] 先补行为反例后只替换 list_object_actions 中两表过时的 always 断言，分开记录权限和反馈验证。
- [ ] 核中英文及稳定成功的读取次数，Skill 名单、详情、产物页、主表各一次，MCP 名单、详情、主表各一次。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-009: 让后台任务和定时任务的页码、行与重试状态一致

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.frontend.design.md#cmp-02-任务分页, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵, codebase-simplification.frontend.design.md#35-组件接口契约
- **Scenarios**: S-01, S-03, S-06, B-02
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-front-003, frontend/harness-frontend#RULE-004, frontend/harness-frontend#RULE-005, api/harness-api#RULE-api-001, i18n/harness-i18n#RULE-i18n-001, im/harness-im#RULE-019, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/webchat/task-center/backgroundState.ts, apps/console-platform/frontend/src/modules/webchat/task-center/taskCenterState.ts, apps/console-platform/frontend/src/modules/webchat/task-center/BackgroundTaskListPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/ScheduleListPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/TaskCenterPage.tsx, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_async_skill_background_task_center_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_scheduled_v2_workspace.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-009",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/frontend/test_scheduled_v2_task_center_ui.py",
      "tests/frontend/test_async_skill_background_task_center_ui.py",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py",
      "tests/frontend/test_capacity_webchat_message_history_ui.py",
      "tests/frontend/test_scheduled_v2_workspace.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-06 · F14、CMP-02。复用 epoch，一次发布目标查询、加载态和对应数据。换页清旧结果，改筛选或页大小回首页。两面板用 refresh 重读，成功按服务返回分页，只有 READY、无错且无行才显示成功空态。

- **Invariants / Failure cases**　UI-02、UI-04，U06、U07、U08、U09。同查询暂时失败保留可见行，明确不可见清行和总数。失败同页或同页大小可重试且不回首页，成功同页跳过。列表与徽标独立，换授权范围清徽标与错误。关闭、切换和销毁后丢弃旧响应。
- **Verification**　V4 对照每次订阅快照和面板。两个 Agent 交错返回旧成功、旧失败，分别核列表、徽标、详情、子项、卸载与会话持续生成。有效后台读一次，定时列表与徽标各一次并行，重试只一轮，成功同页零请求。
- **Non-goals / Compatibility**　不接管聊天请求、历史去重和首字计时，不新增缓存或全局控制器，不改下载行为。

### Checklist

- [ ] 复现错页中间态和错误空态重叠，验证筛选、换页、同页重试。
- [ ] 核卸载退订、重入、定时刷新、错误文案和独立失败时的请求数。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-010: 统一实时、恢复与外置结果的 UTF-8 预览

- **Status**: draft
- **Depends**: TASK-006
- **Source**: codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#失败与副作用矩阵
- **Scenarios**: S-01
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-007, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-004, artifact/harness-skill#RULE-008, artifact/harness-skill#RULE-010, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/tools/result_budget.py, packages/agent-core/src/muad_agent_core/tools/__init__.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tool_results.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/__init__.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/local_skill_wait.py, apps/agent-worker/src/muad_agent_worker/application/agentic/artifacts.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, tests/agent_runtime/test_artifact_round_budget.py, tests/agent_runtime/test_context_compaction_artifacts.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_core/test_tool_result_budget.py, tests/agent_worker/test_agentic_artifact_parity.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_core/test_scheduled_v2_kernel_ports.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-010",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_artifact_round_budget.py",
      "tests/agent_runtime/test_context_compaction_artifacts.py",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/agent_core/test_tool_result_budget.py",
      "tests/agent_worker/test_agentic_artifact_parity.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_core/test_scheduled_v2_kernel_ports.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · F16、G01、NFR-01。在 Core 现有 result_budget 保留唯一 preview_head_tail，按实际保留的两段重编码计算省略字节。两宿主所有直接调用、测试与包导出一起迁移。

- **Invariants / Failure cases**　INV-01、INV-06，M05、M06、M07、M08。逐字保留省略标记和换行。恰好容纳、重叠、零尾长及负数 ValueError 等价。预览与工具成败、引用和重复派发判断分离。
- **Verification**　T1 固定旧输出，重放设计的 1,620 组边界及大输入。核中文、表情切分、空串、恢复消息和内联回退，按字节量测 CPU 与内存，零新增 IO。
- **Non-goals / Compatibility**　不合并 outcome.bounded_preview 的脱敏逻辑，不改摘要、预算或文件写入。

### Checklist

- [ ] 保留独立预期和原宿主反例，删除旧定义、转出与旧导入。
- [ ] 比对两端实时与恢复的模型可见内容、错误和产物引用。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-011: 统一主模型与 Worker 摘要的数值参数读取

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#失败与副作用矩阵
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-001, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-004, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/model/provider.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_core/test_scheduled_v2_kernel_ports.py, tests/agent_core/test_openai_provider.py, tests/agent_worker/test_scheduled_v2_agentic_summary.py, tests/agent_runtime/test_summary_model_resolution.py, tests/agent_runtime/test_context_compaction_config.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-011",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_core/test_scheduled_v2_kernel_ports.py",
      "tests/agent_core/test_openai_provider.py",
      "tests/agent_worker/test_scheduled_v2_agentic_summary.py",
      "tests/agent_runtime/test_summary_model_resolution.py",
      "tests/agent_runtime/test_context_compaction_config.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · F16、G02。Core model/provider.py 提供 float_param 与 int_param。两端主请求的 temperature、max_tokens 和 Worker 摘要的 max_tokens 同步迁移。

- **Invariants / Failure cases**　INV-01，M05。浮点读取允许整数与浮点，整数读取只接受整数。布尔、缺键、字符串及其他类型返回 None。冻结值、默认值选择、摘要失败回退和记录保持。
- **Verification**　T1 在实际模型请求边界捕获参数，覆盖零、负数、浮点、布尔、数字字符串、缺键及恢复。同输入对比请求体、错误与摘要失败后历史。
- **Non-goals / Compatibility**　不改变 ModelBudget 语义、供应商调用和平台默认值，不做取整、钳制或跨请求缓存。

### Checklist

- [ ] 逐一迁移三个消费位置和测试，清理私有副本。
- [ ] 验证异常输入不产生额外预占、网络请求或数据库访问。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-012: 统一平台会话报告中明确失败的平台识别

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#33-架构与依赖
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-001, platform/harness-project-platform#RULE-001, platform/harness-project-platform#RULE-002, platform/harness-project-platform#RULE-003, secret/harness-secret#RULE-001, secret/harness-secret#RULE-002, secret/harness-secret#RULE-003, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001
- **Paths**: packages/platform-sdk/src/muad_platform_sdk/skill_access.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/platform_sdk/test_platform_session_report.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_core/test_scheduled_v2_kernel_ports.py, tests/sdk/test_runtime_platform_session.py, tests/agent_worker/test_workspace_assembly.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-012",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/platform_sdk/test_platform_session_report.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_core/test_scheduled_v2_kernel_ports.py",
      "tests/sdk/test_runtime_platform_session.py",
      "tests/agent_worker/test_workspace_assembly.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02 · F16、G05。platform-sdk 的 skill_access 接收可空映射，按 platforms 原序提取 available is False 的非空字符串 key 并去重。两宿主继续按自己的声明范围解释失败。

- **Invariants / Failure cases**　INV-01、INV-02。无报告、坏列表、非映射、数字零、缺字段和未知状态不得变成明确失败。保留主文案、细节分类和脱敏。
- **Verification**　T1 两端对照空、混合、重复、部分失败与未声明平台，核有序元组、用户文案、审计、日志和无敏感标记。输入倍增时记录线性成本与零额外凭据读取。
- **Non-goals / Compatibility**　不合并宿主处置、平台摘要、缓存、凭据或会话生命周期。

### Checklist

- [ ] 删除两处同义解析并核实独立导入。
- [ ] 保留 SDK 纯规则和宿主行为两层测试，确认不会扩大访问授权。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-013: 用两次有序写入减少工作区获取和配额查询

- **Status**: draft
- **Depends**: TASK-003
- **Source**: codebase-simplification.backend.design.md#p0-修复与降-io-边界, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.backend.design.md#35-数据设计, codebase-simplification.backend.design.md#42-发布与回滚
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-014, persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, artifact/harness-skill#RULE-018, artifact/harness-skill#RULE-021, time/harness-time#RULE-002, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/workspace.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/workspace_store.py, apps/agent-worker/src/muad_agent_worker/infrastructure/workspace_store.py, apps/agent-worker/src/muad_agent_worker/worker/assembly.py, apps/agent-worker/src/muad_agent_worker/worker/workspace_maintenance.py, tests/agent_runtime/test_workspace_lifecycle_transactions.py, tests/agent_runtime/test_workspace_maintenance.py, tests/agent_core/test_shared_workspace_data.py, tests/agent_worker/test_worker_maintenance.py, tests/agent_worker/test_task_executor.py, tests/agent_worker/test_worker_lifecycle.py, tests/agent_worker/test_workspace_assembly.py, tests/acceptance/user_skill_sandbox/test_workspace_store.py, tests/acceptance/user_skill_sandbox/test_e_06.py, tests/acceptance/user_skill_sandbox/test_workspace_cleanup.py, tests/acceptance/user_skill_sandbox/test_workspace_cleanup_dialogue.py, tests/capacity/driver.py, tests/capacity/profile.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-013-1",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_workspace_lifecycle_transactions.py",
      "tests/agent_runtime/test_workspace_maintenance.py",
      "tests/agent_core/test_shared_workspace_data.py",
      "tests/agent_worker/test_worker_maintenance.py",
      "tests/agent_worker/test_task_executor.py",
      "tests/agent_worker/test_worker_lifecycle.py",
      "tests/agent_worker/test_workspace_assembly.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "simplify-013-2",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/acceptance/user_skill_sandbox/test_workspace_store.py",
      "tests/acceptance/user_skill_sandbox/test_e_06.py",
      "tests/acceptance/user_skill_sandbox/test_workspace_cleanup.py",
      "tests/acceptance/user_skill_sandbox/test_workspace_cleanup_dialogue.py"
    ],
    "timeout": 900,
    "parallel": false
  }
]
```

### Description

FEAT-07 · F07、G09、G13、G14。复用未删除行唯一索引。工作区 UPSERT 仅触碰 ACTIVE 行，窄 RETURNING 返回用量和版本。锁到手另发租约 UPSERT，以该语句的 statement_timestamp() 授租。正常配额只补一次租户内用户汇总，豁免跳过汇总。

- **Invariants / Failure cases**　INV-05，M11、M12，R2、R3。未返回工作区时才窄查区分清理中和缺行。保留绑定、比较值、防旧扫描与条件释放，拒绝整笔回滚。独立工作区用量查询只在证实无调用时移除，用户聚合继续按租户和用户过滤。
- **Verification**　T6 用双会话验证并发首次创建、同执行续租、等锁超过租期、清理先赢与配额回滚。用精确语句计数和真实阻塞替代 FOR UPDATE 字符串断言。获取预期 Worker 普通 7→3、豁免 5→2，Runtime 普通 5→3、无配额 4→2，提交回滚另计。
- **Non-goals / Compatibility**　不合成单条语句，不跨扫描持锁，不放宽配额或合并两端 ORM。不以 SQL 代替 PG 实测。

### Checklist

- [ ] 分别对照持权修复版与初始基线，核锁、重扫、WAL 和维护成本。
- [ ] 生产副本下正常配额主路径每成功逻辑块可重复下降，其余组零回退。未达标保留持权约束继续优化。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-014: 对新建与续跑的暂存附件批量核属并保留首错

- **Status**: draft
- **Depends**: TASK-004
- **Source**: codebase-simplification.backend.design.md#p0-修复与降-io-边界, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.backend.design.md#失败与副作用矩阵
- **Scenarios**: S-01
- **Spec-Refs**: api/harness-api#RULE-api-002, im/harness-im#RULE-008, im/harness-im#RULE-018, artifact/harness-skill#RULE-010, auth/harness-auth#RULE-auth-001, persistence/harness-data#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/inbound.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_uploads.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, tests/agent_runtime/test_run_idempotency.py, tests/agent_runtime/test_capacity_webchat_upload_staging.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/agent_runtime/test_inbound_attachments.py, tests/agent_runtime/test_capacity_webchat_retention.py, tests/gateway/test_capacity_webchat_upload_gateway.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-014",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_run_idempotency.py",
      "tests/agent_runtime/test_capacity_webchat_upload_staging.py",
      "tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py",
      "tests/agent_runtime/test_inbound_attachments.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py",
      "tests/gateway/test_capacity_webchat_upload_gateway.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-07 · F10。在原核属点取一次 PG 时间，参数化批读同租户、未删除、ID 集合内记录。按输入原序逐个判缺失、用户及入口、过期，保持发布顺序、锁后查重和逐件 flush。

- **Invariants / Failure cases**　INV-02、INV-04、INV-06，M13、M14，R2、R3。用户和入口不得下推过滤。保留空消息、重复和数量门禁次序。重放命中或无暂存件零校验读取，续跑锁内遇胜者停止发布。
- **Verification**　T7 覆盖 0、1、多件和上限，混合越权、缺失与过期并交换首末位置。分别插入两处清理，验证软删先可见、源丢失、校验或目标冲突、硬链接故障对应 COMMON_NOT_FOUND、UPLOAD_EXPIRED、COMMON_CONFLICT、COMMON_INTERNAL_ERROR。核有效引用与宽限。
- **Non-goals / Compatibility**　不改提交核实、指纹、清理、标题和入口授权，不预过滤越权项，不调整逐件写事务。

### Checklist

- [ ] 成功 N 件校验从 1+N 变为 2 条，比较早失败访问块、文件 IO、持锁与提交异常。
- [ ] 同键重放、取消和清理竞争核最终文件及业务行，无法等价则保留原查询。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-015: 仅在可证明为空时省去导出子查询和保存点

- **Status**: draft
- **Depends**: TASK-005
- **Source**: codebase-simplification.backend.design.md#p0-修复与降-io-边界, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.backend.design.md#失败与副作用矩阵
- **Scenarios**:
- **Spec-Refs**: api/harness-api#RULE-007, logging/harness-log#RULE-002, secret/harness-secret#RULE-001, persistence/harness-data#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/execution_export_repository.py, tests/console_platform/test_execution_export_repository.py, tests/console_platform/test_execution_export_render.py, tests/console_platform/test_execution_export_api.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-015",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/console_platform/test_execution_export_repository.py",
      "tests/console_platform/test_execution_export_render.py",
      "tests/console_platform/test_execution_export_api.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-07 · F12。原只读 REPEATABLE READ 快照内，任务树排除根后无子项才省 _TASK_EVENT_SQL，操作为空才省 _CONTROL_OUTBOX_SQL。保留对应成功空段。

- **Invariants / Failure cases**　INV-02、INV-06，M17，R3。父段读取失败、截断或 ID 无法解析都不短路。RUN 的产物可直接按 Run 命中，TASK 根事件、独立审计、消息和产物仍保留。
- **Verification**　T9 分别构造确空、非空、读取失败、截断、坏 ID、大量事件和缺来源 Run，核独立快照、所有段的状态、告警、裁剪、最终报告和导出头。
- **Non-goals / Compatibility**　不更改事务隔离、导出类型、计数语义和失败的局部降级，不按空来源跳过无关段。

### Checklist

- [ ] 逐项对照省一次 _read 及对应保存点，核实际 SQL、行数、访问块和字节数。
- [ ] 非空和失败组无额外查询，撤回短路后保留来源截断修复。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-016: 共用延迟累计桶及预计算后缀，逐桶核对两宿主

- **Status**: draft
- **Depends**: TASK-006
- **Source**: codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/api-kit/src/muad_api/metrics.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/db_timing.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/event_batcher.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/model_allocator.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/event_port.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, tests/agent_worker/test_scheduled_v2_observability_metrics.py, tests/agent_runtime/test_runtime_metrics.py, tests/agent_runtime/test_runtime_capacity_metrics.py, tests/agent_runtime/test_runtime_diagnostics.py, tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-016",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_worker/test_scheduled_v2_observability_metrics.py",
      "tests/agent_runtime/test_runtime_metrics.py",
      "tests/agent_runtime/test_runtime_capacity_metrics.py",
      "tests/agent_runtime/test_runtime_diagnostics.py",
      "tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-03 · G18、G19。api-kit 在模块初始化时预计算固定边界的不可变后缀表，沿用 inc_counter。迁移两端定义、直接调用、测试和故障注入点。每个样本对全部命中桶各加一，再记总和与次数。

- **Invariants / Failure cases**　INV-03，M04。保留负值处理、含边界、微秒至秒命名、标签副本、各自目录和进程 Registry。记录中断不回补整个样本，计量故障不得阻塞业务。
- **Verification**　T2 用独立字面预期重放边界前、等、后、超界及零流量。对照多进程渲染，分别在 db_timing 和 main 实际使用处注入异常。复测真实 Registry 单次 CPU 与业务性能。
- **Non-goals / Compatibility**　不合并指标目录和标签，不把离线加速比例折算成端到端或数据库收益。

### Checklist

- [ ] 全仓核原入口无残留或转发，验证两宿主启动和隔离输出。
- [ ] 保留逐桶差异、故障分类和交替测量原始样本。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-017: 统一 Redis 种子文本拆分并保留各端连接归属

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#33-架构与依赖
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-014, secret/harness-secret#RULE-005, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001
- **Paths**: packages/common/src/muad_common/redis_client.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/im-gateway/src/muad_im_gateway/main.py, apps/im-connector/src/muad_im_connector/main.py, apps/console-platform/backend/src/muad_console_platform/main.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/notification_publisher.py, apps/agent-runtime/src/muad_agent_runtime/application/event_tail_hub.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/console-platform/backend/src/muad_console_platform/api/deps.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/model_control_drain_reader.py, packages/platform-sdk/src/muad_platform_sdk/configured_egress.py, packages/platform-sdk/src/muad_platform_sdk/skill_access.py, tests/console_platform/conftest.py, tests/common/test_redis_client.py, tests/architecture/test_redis_client_construction.py, tests/agent_runtime/test_notification_publisher.py, tests/sdk/test_configured_egress.py, tests/platform_sdk/test_skill_bridge.py, tests/console_platform/test_capacity_webchat_console_wiring.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-017",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/common/test_redis_client.py",
      "tests/architecture/test_redis_client_construction.py",
      "tests/agent_runtime/test_notification_publisher.py",
      "tests/sdk/test_configured_egress.py",
      "tests/platform_sdk/test_skill_bridge.py",
      "tests/console_platform/test_capacity_webchat_console_wiring.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-03。muad_common.redis_client 的 split_cluster_seeds 只切逗号、去空白和滤空，保序留重复。覆盖五个 main（Runtime 三处）、通知、尾窗、控制面、Console 与 SDK 和连接夹具。

- **Invariants / Failure cases**　INV-03，M01。地址校验、主节点优先、去重仍由 parse_cluster_seeds 负责。模型控制两端继续按原始文本命中缓存，构造时才拆。部分初始化失败按逆序关自有资源，不关闭借入连接。
- **Verification**　T2 独立输入覆盖 None、空白、重复、坏地址、主节点、单机、集群和启动失败。观察真实创建参数、命中、关闭、等待以及同一输入只建立预期连接。
- **Non-goals / Compatibility**　不动渠道名单、路由、Redis 键、连接模式、池策略和初始化失败语义。

### Checklist

- [ ] 逐项核对生产和测试装配，清理重复拆分。
- [ ] 验证五服务和 SDK 退出无残留，连接与网络开销不升。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-018: 按两种取码规则复用 HTTP 响应处理

- **Status**: draft
- **Depends**: TASK-007
- **Source**: codebase-simplification.backend.design.md#设置客户端与响应, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#33-架构与依赖
- **Scenarios**: E-04
- **Spec-Refs**: arch/harness-arch#RULE-001, api/harness-api#RULE-api-001, secret/harness-secret#RULE-002, secret/harness-secret#RULE-003, logging/harness-log#RULE-log-001, im/harness-im#RULE-012, test/harness-test#RULE-test-001
- **Paths**: packages/api-kit/src/muad_api/**, packages/api-kit/pyproject.toml, apps/agent-runtime/pyproject.toml, uv.lock, apps/agent-runtime/src/muad_agent_runtime/infrastructure/console_client.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/platform_settings_client.py, apps/agent-worker/src/muad_agent_worker/infrastructure/platform_settings_client.py, apps/im-gateway/src/muad_im_gateway/infrastructure/platform_settings_client.py, apps/im-gateway/src/muad_im_gateway/application/envelope.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/application/console_client.py, apps/im-gateway/src/muad_im_gateway/application/worker_client.py, apps/console-platform/backend/src/muad_console_platform/application/model_control_admin_service.py, apps/console-platform/backend/src/muad_console_platform/application/model_probe_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/runtime_learning_client.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/runtime_memory_client.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/worker_client.py, packages/platform-sdk/src/muad_platform_sdk/egress_client.py, tests/agent_runtime/test_platform_settings_source.py, tests/agent_runtime/test_console_client.py, tests/platform_sdk/test_skill_bridge.py, tests/console_tasks/test_worker_client.py, tests/gateway/test_runtime_client.py, tests/agent_worker/test_task_defaults_from_settings.py, tests/gateway/test_progress_settings.py, tests/gateway/test_english_reply_policy.py, tests/sdk/test_runtime_platform_session.py, tests/console_platform/test_memory_client.py, tests/console_platform/test_learning_degradation.py, tests/console_platform/test_model_control_admin_audit.py, tests/console_platform/test_capacity_webchat_console_probe.py, tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_channel_neutrality.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-018",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_platform_settings_source.py",
      "tests/agent_runtime/test_console_client.py",
      "tests/platform_sdk/test_skill_bridge.py",
      "tests/console_tasks/test_worker_client.py",
      "tests/gateway/test_runtime_client.py",
      "tests/agent_worker/test_task_defaults_from_settings.py",
      "tests/gateway/test_progress_settings.py",
      "tests/gateway/test_english_reply_policy.py",
      "tests/sdk/test_runtime_platform_session.py",
      "tests/console_platform/test_memory_client.py",
      "tests/console_platform/test_learning_degradation.py",
      "tests/console_platform/test_model_control_admin_audit.py",
      "tests/console_platform/test_capacity_webchat_console_probe.py",
      "tests/architecture/test_import_direction.py",
      "tests/architecture/test_im_gateway_boundaries.py",
      "tests/architecture/test_channel_neutrality.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-04 · F05、G07、G08、G24。在 muad_api 留顶层取码和内层优先两个入口，后者无有效内码才转顶层。只合并八处已读响应遇 ValueError 返回 None 的解码。迁移 Runtime 凭据与导出、Gateway 封套消费、Console 五处及 SDK。核直接 httpx 依赖与锁文件。

- **Invariants / Failure cases**　INV-02、INV-03，M02、M04，R1。Gateway 流错误先 aread，保留 data、msg 与 require_data 校验。SDK 先解码，503 坏 JSON 仍抛 JSONDecodeError。状态映射、异常链及本地化归原调用方。
- **Verification**　T3 分别喂仅内层、仅顶层、冲突、无效内层、全无效及非字典，对照 INNER、OUTER 与 COMMON_INTERNAL_ERROR。另测坏 JSON、断流和脱敏。T11 验证 SDK 与 api-kit 导入方向。
- **Non-goals / Compatibility**　不替换其他同名解码函数，不吞流异常，不重写全局错误协议或重复读响应。

### Checklist

- [ ] 逐处记录原解析顺序和新取码结果，删旧定义及转出。
- [ ] 核未新增读取、请求或重试，独立安装通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-019: 合并四身份设置 GET 客户端并切换全部消费点

- **Status**: draft
- **Depends**: TASK-018
- **Source**: codebase-simplification.backend.design.md#设置客户端与响应, codebase-simplification.backend.design.md#33-架构与依赖, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#41-部署架构, codebase-simplification.backend.design.md#53-未决问题
- **Scenarios**: E-04
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-002, auth/harness-auth#RULE-005, api/harness-api#RULE-api-001, secret/harness-secret#RULE-002, secret/harness-secret#RULE-003, worker/harness-worker#RULE-012, logging/harness-log#RULE-log-001, im/harness-im#RULE-012, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: packages/contracts/src/muad_contracts/platform_settings.py, packages/api-kit/pyproject.toml, apps/agent-runtime/pyproject.toml, uv.lock, scripts/benchmark_delivery.py, apps/console-platform/backend/src/muad_console_platform/api/internal_platform_settings.py, tests/agent_runtime/test_platform_settings_source.py, tests/agent_runtime/test_console_client.py, tests/platform_sdk/test_skill_bridge.py, tests/console_tasks/test_worker_client.py, tests/gateway/test_runtime_client.py, tests/agent_worker/test_task_defaults_from_settings.py, tests/gateway/test_progress_settings.py, tests/im_connector/test_platform_settings_client.py, tests/console_internal/test_platform_settings_internal.py, tests/gateway/test_capacity_webchat_client_config_api.py, tests/agent_runtime/test_capacity_webchat_admission_create.py, tests/agent_runtime/test_capacity_webchat_admission_policy.py, tests/agent_runtime/test_capacity_webchat_admission_release.py, tests/gateway/test_capacity_webchat_upload_gateway.py, tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_channel_neutrality.py, tests/contracts/test_platform_settings.py, apps/agent-runtime/src/muad_agent_runtime/application/ports.py, apps/agent-worker/src/muad_agent_worker/application/ports.py, apps/im-gateway/src/muad_im_gateway/application/ports.py, apps/agent-runtime/src/muad_agent_runtime/api/deps.py, apps/agent-runtime/src/muad_agent_runtime/api/webchat_history.py, apps/agent-runtime/src/muad_agent_runtime/application/continuation_execution.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/learning_admin_service.py, apps/agent-runtime/src/muad_agent_runtime/application/learning_scheduler.py, apps/agent-runtime/src/muad_agent_runtime/application/run_admission.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-worker/src/muad_agent_worker/api/deps.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/batch_fanout.py, apps/agent-worker/src/muad_agent_worker/application/schedule_retention.py, apps/agent-worker/src/muad_agent_worker/application/task_service.py, apps/agent-worker/src/muad_agent_worker/delivery/message_outbox.py, apps/agent-worker/src/muad_agent_worker/delivery/service.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, apps/agent-worker/src/muad_agent_worker/worker/assembly.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/im-connector/src/muad_im_connector/main.py, apps/im-connector/src/muad_im_connector/platform_settings.py, apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/reply_locale.py, apps/im-gateway/src/muad_im_gateway/application/webchat_config.py, apps/im-gateway/src/muad_im_gateway/application/webchat_uploads.py, apps/im-gateway/src/muad_im_gateway/main.py, tests/agent_runtime/memory_confirmation_resume_support.py, tests/agent_runtime/memory_resume_support.py, tests/console_platform/conftest.py, tests/agent_runtime/test_*.py, tests/agent_worker/test_*.py, tests/gateway/test_*.py, tests/im_connector/test_*.py, tests/console_platform/test_learning*.py, tests/acceptance/user_skill_sandbox/test_e_04.py, packages/api-kit/src/muad_api/**, apps/agent-runtime/src/muad_agent_runtime/infrastructure/platform_settings_client.py, apps/agent-worker/src/muad_agent_worker/infrastructure/platform_settings_client.py, apps/im-gateway/src/muad_im_gateway/infrastructure/platform_settings_client.py, apps/agent-worker/src/muad_agent_worker/application/platform_settings.py, apps/agent-worker/src/muad_agent_worker/api/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/api/admin_schedules.py, apps/im-gateway/src/muad_im_gateway/application/platform_settings.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-019",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_platform_settings_source.py",
      "tests/agent_runtime/test_console_client.py",
      "tests/platform_sdk/test_skill_bridge.py",
      "tests/console_tasks/test_worker_client.py",
      "tests/gateway/test_runtime_client.py",
      "tests/agent_worker/test_task_defaults_from_settings.py",
      "tests/gateway/test_progress_settings.py",
      "tests/im_connector/test_platform_settings_client.py",
      "tests/console_internal/test_platform_settings_internal.py",
      "tests/gateway/test_capacity_webchat_client_config_api.py",
      "tests/agent_runtime/test_capacity_webchat_admission_create.py",
      "tests/agent_runtime/test_capacity_webchat_admission_policy.py",
      "tests/agent_runtime/test_capacity_webchat_admission_release.py",
      "tests/gateway/test_capacity_webchat_upload_gateway.py",
      "tests/architecture/test_import_direction.py",
      "tests/architecture/test_im_gateway_boundaries.py",
      "tests/architecture/test_channel_neutrality.py",
      "tests/contracts/test_platform_settings.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-04 · F05、G10、G22。读取协议和显式 Null 归 contracts，api-kit 的单一 ConsolePlatformSettingsClient 直接声明 httpx、muad-contracts。显式传 caller（runtime、worker、gateway、connector）。移除三份客户端及 Connector 对 Gateway 的借用，一并迁移类型、路径、超时、调度余量、构造、模拟、导出和依赖。

- **Invariants / Failure cases**　INV-02、INV-03，M01、M02、M03、M04，R1。保留GET /internal/v1/platform-settings 的绝对 URL 前缀、尾斜线处理、逐请求身份与可选 token、trace。借入池不改超时与关闭权。自建池沿用 transport 与超时并关闭。HTTPError 保留异常链，状态至少 400 时内层优先。读取失败由调用侧仅记一次。
- **Verification**　T3 四身份×两种池用独立字面路径与请求头对照真实 HTTP。测无 token、并发跨租户、取消、断连、非法文档、过期缓存、冷启动和调度预算。Connector 在服务端现归 runtime，客户端失败标 connector。两侧计量分别核无流量、成功、认证拒绝、服务端异常及网络失败。T11 分角色安装与退出。
- **Non-goals / Compatibility**　不统一 Console 管理快照，不改 Connector 归类、缓存或 Gateway 语言兜底。HTTP 失败不切 Null，Worker 未发送不扣尝试，不改变合并 POST。

### Checklist

- [ ] 复核设计记录的 8 个测试文件 31 处直接构造和全部间接消费者，修正真实替换点并跑受影响文件。
- [ ] 核协议、空对象独立空设置、调度超时、连接归属和服务端计量，未证实前禁止合入。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-020: 复用同域的真实 HTTP 监听和服务退出夹具

- **Status**: draft
- **Depends**: TASK-019
- **Source**: codebase-simplification.backend.design.md#测试复用, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#可执行的相关回归建议
- **Scenarios**:
- **Spec-Refs**: test/harness-test#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/conftest.py, tests/gateway/conftest.py, tests/gateway/fakes.py, tests/agent_runtime/test_capacity_webchat_admission_create.py, tests/agent_runtime/test_capacity_webchat_admission_policy.py, tests/agent_runtime/test_capacity_webchat_admission_release.py, tests/agent_runtime/test_capacity_webchat_reply_generations.py, tests/agent_runtime/test_capacity_webchat_provider_pool.py, tests/agent_runtime/test_capacity_webchat_background_pool.py, tests/gateway/test_bind_command.py, tests/gateway/test_commands_integration.py, tests/gateway/test_message_routing_integration.py, tests/gateway/test_capacity_webchat_upload_gateway.py, tests/gateway/test_stop_integration.py, tests/agent_runtime/http_server.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-020",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load", "--durations=0",
      "tests/agent_runtime/test_capacity_webchat_admission_create.py",
      "tests/agent_runtime/test_capacity_webchat_admission_policy.py",
      "tests/agent_runtime/test_capacity_webchat_admission_release.py",
      "tests/agent_runtime/test_capacity_webchat_reply_generations.py",
      "tests/agent_runtime/test_capacity_webchat_provider_pool.py",
      "tests/agent_runtime/test_capacity_webchat_background_pool.py",
      "tests/gateway/test_bind_command.py",
      "tests/gateway/test_commands_integration.py",
      "tests/gateway/test_message_routing_integration.py",
      "tests/gateway/test_capacity_webchat_upload_gateway.py",
      "tests/gateway/test_stop_integration.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-05 · F08。Runtime 分别复用 admission 的空闲端口启动与另外三例预监听 socket 的异步上下文。Gateway 三个文件按用例创建独立 ConsoleProcess，finally 关闭。保留真实 HTTP、原启动判定和寿命。

- **Invariants / Failure cases**　INV-07，M21。保持 lifespan 关闭、原有单调期限或次数、临时目录、租户与引擎隔离。部分就绪、造数异常、用例异常、退出超时时保留首错和诊断并有界回收。
- **Verification**　T4 对照收集与断言、首次端口冲突、套接字关闭、孤儿任务和连续重跑，分列 setup 与 call。独立 stop 场景验证自己的环境未被改写。
- **Non-goals / Compatibility**　不合并两种监听时序、不替换 StubConsole，不共享跨用例进程或减少真实请求与失败验证。

### Checklist

- [ ] 给出六个 Runtime 文件和三个 Gateway 文件的原测试映射。
- [ ] 核退出超时、监听失败和中途取消均无本批残留。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-021: 共用四域表结构测试的三类差异比较

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#测试复用, codebase-simplification.backend.design.md#可执行的相关回归建议
- **Scenarios**:
- **Spec-Refs**: test/harness-test#RULE-001, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_runtime_schema_parity.py, tests/agent_worker/test_task_schema_parity.py, tests/console_channel/test_channel_schema_parity.py, tests/console_platform/test_schema_parity.py, tests/schema_parity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-021",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load", "--durations=0",
      "tests/agent_runtime/test_runtime_schema_parity.py",
      "tests/agent_worker/test_task_schema_parity.py",
      "tests/console_channel/test_channel_schema_parity.py",
      "tests/console_platform/test_schema_parity.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-05 · F08。只共享列、主键、外键三个纯比较。Runtime、Worker、Console channel 和 platform 各自保留真实反射、表范围、索引、默认值与额外同 schema 外键检查。

- **Invariants / Failure cases**　INV-07。输出顺序、差异内容和失败诊断逐项等价，错误必须定位到原域、表和约束。
- **Verification**　T4 在四域核真实迁移结果，再引入缺列、空值约束、主键顺序、外键指向错误。相同输入在抽取前后均报预期差异，核无额外反射。
- **Non-goals / Compatibility**　不统一 ORM 或元数据，不改迁移、默认值与各域的预期。

### Checklist

- [ ] 建立四域三组前后映射并保留反例。
- [ ] 核真实表及领域特有差异不漏报，删除原同义实现。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-022: 核对 SkillPackage 七对解析用例并保留宿主集成覆盖

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#测试复用, codebase-simplification.backend.design.md#可执行的相关回归建议, codebase-simplification.backend.design.md#代码计量和删除证明
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-001, test/harness-test#RULE-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_core/test_skill_package.py, tests/sdk/test_skill_package.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-022",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load", "--durations=0",
      "tests/agent_core/test_skill_package.py",
      "tests/sdk/test_skill_package.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-05 · F19。逐对比较夹具字节、资源集合、契约、异常和导出类身份。完全相同的解析预期只在 SDK 保留一份，Agent Core 继续验重导出与独有集成。

- **Invariants / Failure cases**　INV-07，R3。同名或同函数体不足以删除用例。不同部署常量、租户、角色、状态、异常和资源边界必须保留。
- **Verification**　T4 对照七对节点、输入、断言及跳过原因。用坏包、错误资源或契约验证相同失败，保留 test_agent_core_reexports_skill_sdk_names 对错误导出的识别。
- **Non-goals / Compatibility**　不改业务解析器、包校验或部署规则，不删仅被一侧覆盖的分支。

### Checklist

- [ ] 逐对登记等价或保留理由，验证原有断言均有落点。
- [ ] 复跑两端并单列真实净减，不按用例数推算收益。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-023: 收敛前端五组检查、打包和编译辅助

- **Status**: draft
- **Depends**: TASK-008, TASK-009
- **Source**: codebase-simplification.frontend.design.md#f04-测试工具链, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#43-验证与回退
- **Scenarios**: S-01
- **Spec-Refs**: frontend/harness-frontend#RULE-front-002, test/harness-test#RULE-001, e2e/harness-e2e#RULE-e2e-001, test/harness-test#RULE-test-001
- **Paths**: tests/frontend/toolchain.py, tests/frontend/test_async_skill_background_task_center_ui.py, tests/frontend/test_capacity_webchat_activity_ui.py, tests/frontend/test_capacity_webchat_browser_sse_parser.py, tests/frontend/test_capacity_webchat_chat_auth_state.py, tests/frontend/test_capacity_webchat_chat_route.py, tests/frontend/test_capacity_webchat_chat_transport.py, tests/frontend/test_capacity_webchat_client_config_state.py, tests/frontend/test_capacity_webchat_composer_uploads.py, tests/frontend/test_capacity_webchat_conversation_state.py, tests/frontend/test_capacity_webchat_credential_ui.py, tests/frontend/test_capacity_webchat_deployment_ui.py, tests/frontend/test_capacity_webchat_frontend_wiring.py, tests/frontend/test_capacity_webchat_history_sidebar.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_capacity_webchat_model_admin_wiring.py, tests/frontend/test_capacity_webchat_quota_ui.py, tests/frontend/test_capacity_webchat_reply_stream_state.py, tests/frontend/test_capacity_webchat_run_actions_ui.py, tests/frontend/test_capacity_webchat_settings_ui.py, tests/frontend/test_capacity_webchat_stop_command.py, tests/frontend/test_capacity_webchat_thinking_indicator.py, tests/frontend/test_capacity_webchat_token_access_ui.py, tests/frontend/test_capacity_webchat_user_token_ui.py, tests/frontend/test_capacity_webchat_webchat_layout.py, tests/frontend/test_capacity_webchat_webchat_services.py, tests/frontend/test_common_tips_contract.py, tests/frontend/test_model_create_wizard.py, tests/frontend/test_model_test_result_modal.py, tests/frontend/test_scheduled_v2_console_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_scheduled_v2_webchat_client.py, tests/frontend/test_scheduled_v2_workspace.py, tests/frontend/test_skill_management_ui.py, tests/frontend/test_task_status_icons.py, tests/frontend/test_webchat_completed_message.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-023",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load", "--durations=0",
      "tests/frontend/test_async_skill_background_task_center_ui.py",
      "tests/frontend/test_capacity_webchat_activity_ui.py",
      "tests/frontend/test_capacity_webchat_browser_sse_parser.py",
      "tests/frontend/test_capacity_webchat_chat_auth_state.py",
      "tests/frontend/test_capacity_webchat_chat_route.py",
      "tests/frontend/test_capacity_webchat_chat_transport.py",
      "tests/frontend/test_capacity_webchat_client_config_state.py",
      "tests/frontend/test_capacity_webchat_composer_uploads.py",
      "tests/frontend/test_capacity_webchat_conversation_state.py",
      "tests/frontend/test_capacity_webchat_credential_ui.py",
      "tests/frontend/test_capacity_webchat_deployment_ui.py",
      "tests/frontend/test_capacity_webchat_frontend_wiring.py",
      "tests/frontend/test_capacity_webchat_history_sidebar.py",
      "tests/frontend/test_capacity_webchat_message_history_ui.py",
      "tests/frontend/test_capacity_webchat_model_admin_wiring.py",
      "tests/frontend/test_capacity_webchat_quota_ui.py",
      "tests/frontend/test_capacity_webchat_reply_stream_state.py",
      "tests/frontend/test_capacity_webchat_run_actions_ui.py",
      "tests/frontend/test_capacity_webchat_settings_ui.py",
      "tests/frontend/test_capacity_webchat_stop_command.py",
      "tests/frontend/test_capacity_webchat_thinking_indicator.py",
      "tests/frontend/test_capacity_webchat_token_access_ui.py",
      "tests/frontend/test_capacity_webchat_user_token_ui.py",
      "tests/frontend/test_capacity_webchat_webchat_layout.py",
      "tests/frontend/test_capacity_webchat_webchat_services.py",
      "tests/frontend/test_common_tips_contract.py",
      "tests/frontend/test_model_create_wizard.py",
      "tests/frontend/test_model_test_result_modal.py",
      "tests/frontend/test_scheduled_v2_console_ui.py",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py",
      "tests/frontend/test_scheduled_v2_task_center_ui.py",
      "tests/frontend/test_scheduled_v2_webchat_client.py",
      "tests/frontend/test_scheduled_v2_workspace.py",
      "tests/frontend/test_skill_management_ui.py",
      "tests/frontend/test_task_status_icons.py",
      "tests/frontend/test_webchat_completed_message.py"
    ],
    "timeout": 900,
    "parallel": false
  }
]
```

### Description

FEAT-05 · F04。迁移五组同义辅助至 tests/frontend/toolchain.py，按基线复核 36 个文件、50 份定义与 90 个直接调用点。保留两类工具缺失提示，aliases 与 with_stub 同一打包入口，独立 TSX 编译保留完整 external。

- **Invariants / Failure cases**　UI-06，U12、U13，INV-07。每例 tmp_path 建链接一次。维持 ESM、Node、createRequire、CSS、loader、UTF-8、路径和返回值。保留原跳过位置，编译、驱动、坏 JSON 和断言错误必须失败并留 stderr，清理不误删链接目标。
- **Verification**　V1 按节点比对参数、替身、业务断言、跳过原因及次数。齐备环境执行全部迁移文件，另隔离模拟缺 Node 和 esbuild。注入打包失败与非零退出，分开核 setup、call、编译次数和资源回收。
- **Non-goals / Compatibility**　不把独立 wiring、settings 打包签名塞入同一入口，不替换浏览器的 esbuild 包检查或真实组件。

### Checklist

- [ ] 先锁定原各调用点行为，逐项移除旧辅助。
- [ ] 核用户上传配置、等待时钟、真实渲染及替身测试仍有效，无新增跳过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-024: 保留九个 Playwright 入口并按域复用启动配置

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.frontend.design.md#f03-浏览器配置, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#42-未决问题
- **Scenarios**: S-01, S-03, S-06
- **Spec-Refs**: e2e/harness-e2e#RULE-e2e-001, test/harness-test#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: e2e/playwright.webchat*.config.ts, e2e/playwright.run-observability*.config.ts, e2e/playwright.task-schedule*.config.ts, e2e/support/**, tests/frontend/test_capacity_webchat_browser_harness.py, tests/frontend/test_e2e_suite_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-024",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load", "--durations=0",
      "tests/frontend/test_capacity_webchat_browser_harness.py",
      "tests/frontend/test_e2e_suite_contract.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-05 · F03。先让独立 Node 进程真实求值配置再按域提取。WebChat、运行可观测性、任务调度各保留全量、关键与回归入口，分别保持七、三、二项启动服务和原目录。先申请隔离存储，再建端口、夹具和环境快照，共享文件导入无副作用。

- **Invariants / Failure cases**　UI-06，U14、U15、U16，INV-07。保留等待倍率、Chromium 能力、恢复项目依赖、串行清理、角色和各入口正则。父进程建库一次，子进程继承，--list 零申请。部分启动失败、退出和 teardown 仅回收本轮资源。
- **Verification**　V2 扩展求值与插值断言，注入错误时区、漏 strictPort、错连 Console、复用开发服务和重复建库。分别在 e2e 用本地 Playwright 执行 test --config <入口> --list，对照文件、标题、场景、顺序、重数、项目依赖和关键/回归互斥并覆盖全量。
- **Non-goals / Compatibility**　不改其他域和过滤规则，不把收集视为浏览器通过，不将人工 E2E 接入 CI。

### Checklist

- [ ] 固化九入口真实收集和求值对照，现存交叉或漏项先查清。
- [ ] 核命令、cwd、就绪地址、时区、临时根、进程退出与异常清理，凭据只比相等性。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-025: 核对并收敛授权名单的读取与搜索

- **Status**: draft
- **Depends**: TASK-023
- **Source**: codebase-simplification.frontend.design.md#cmp-01-授权页签, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#42-未决问题, codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵, codebase-simplification.frontend.design.md#35-组件接口契约
- **Scenarios**: S-02, E-01, B-02, B-03
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, ui/harness-ui#RULE-ui-001, ui/harness-ui#RULE-003, ui-detail/harness-ui-detail#RULE-ui-detail-001, i18n/harness-i18n#RULE-i18n-001, rel/harness-rel#RULE-rel-001, auth/harness-auth#RULE-auth-001, api/harness-api#RULE-api-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/skill-management/SkillDetailSideSheet.tsx, apps/console-platform/frontend/src/modules/skill-management/SkillPage.tsx, apps/console-platform/frontend/src/modules/skill-management/SelectedUserTable.tsx, apps/console-platform/frontend/src/modules/skill-management/services/skills.ts, apps/console-platform/frontend/src/modules/mcp-management/McpDetailSideSheet.tsx, apps/console-platform/frontend/src/modules/mcp-management/McpPage.tsx, apps/console-platform/frontend/src/modules/mcp-management/SelectedUserTable.tsx, apps/console-platform/frontend/src/modules/mcp-management/services/mcpServers.ts, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, e2e/tests/skill-management-ui.spec.ts, e2e/tests/mcp-management-ui.spec.ts, tests/frontend/test_api_client_contract.py, tests/frontend/test_common_tips_contract.py, tests/frontend/test_mcp_user_scope_contract.py, tests/frontend/test_skill_user_scope_contract.py, tests/frontend/test_agent_detail_relation_pagination_contract.py, tests/console_mcp/test_user_scope_api.py, tests/console_skill/test_user_scope_api.py, tests/frontend/test_list_object_actions_contract.py, tests/frontend/test_skill_detail_contract.py, tests/frontend/test_mcp_detail_contract.py, tests/frontend/test_skill_management_ui.py, apps/console-platform/frontend/src/modules/useSelectedUsers.ts
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-025",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/frontend/test_api_client_contract.py",
      "tests/frontend/test_common_tips_contract.py",
      "tests/frontend/test_mcp_user_scope_contract.py",
      "tests/frontend/test_skill_user_scope_contract.py",
      "tests/frontend/test_agent_detail_relation_pagination_contract.py",
      "tests/console_mcp/test_user_scope_api.py",
      "tests/console_skill/test_user_scope_api.py",
      "tests/frontend/test_list_object_actions_contract.py",
      "tests/frontend/test_skill_detail_contract.py",
      "tests/frontend/test_mcp_detail_contract.py",
      "tests/frontend/test_skill_management_ui.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-06 · P1 · F13、CMP-01。以权限和提示修复版为对照。仅当请求、失败时序完全等价且有净收益时，将两表的读取及搜索提取到局部 Hook。另用实际产物并发变化判断能否省去无关刷新。

- **Invariants / Failure cases**　UI-01、UI-02、UI-03，U01～U05。保留防抖和分页大小。身份、范围、资源与请求序号共同决定回填。切换不触碰新选择，不重复写或触发失效回调。各域权限、列、确认和父回调仍在原处。
- **Verification**　V3 测重复重绘、末行删除、切资源、迟到异常、父级或名单读取失败。统计首屏、搜索、写后请求与渲染，核授权审计和对应错误。产物页新鲜度或错误反馈缺证据时保留原读。
- **Non-goals / Compatibility**　不增加策略开关或通用表组件，不合并服务写入协议，不把减少一次读取作为必要条件。

### Checklist

- [ ] 逐操作对照稳定态及并发请求轨迹，分别裁决 Hook 与产物刷新。
- [ ] 若不采用，保留反例、性能样本和原组件，确认权限与反馈修复仍生效。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-026: 按名单字段核验 Skill 和 MCP 用户查询成本

- **Status**: draft
- **Depends**: TASK-008
- **Source**: codebase-simplification.backend.design.md#p1-的局部复用边界, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵
- **Scenarios**: S-02, B-03
- **Spec-Refs**: auth/harness-auth#RULE-auth-001, rel/harness-rel#RULE-rel-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-001, secret/harness-secret#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/skill_user_grant_repository.py, apps/console-platform/backend/src/muad_console_platform/application/mcp_service.py, apps/console-platform/backend/src/muad_console_platform/application/skill_service.py, tests/frontend/test_mcp_user_scope_contract.py, tests/frontend/test_skill_user_scope_contract.py, tests/console_mcp/test_user_scope_api.py, tests/console_skill/test_user_scope_api.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-026",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/frontend/test_mcp_user_scope_contract.py",
      "tests/frontend/test_skill_user_scope_contract.py",
      "tests/console_mcp/test_user_scope_api.py",
      "tests/console_skill/test_user_scope_api.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-07 · P1 · F13。分别复核 Skill 的 list_with_users 与 MCP 的 list_grants 对名单 DTO 所需字段。仅在等价且有实测收益时将读取缩到所需列。

- **Invariants / Failure cases**　INV-02、UI-01，U02、U05。保留租户、鉴权、软删、可见范围、排序、关联、分页与总数。逐项序列化不得触发延迟加载。写后重读仍反映服务端当前状态。
- **Verification**　V3 用跨租户同类用户、ALL、只读、空页、末页、宽元数据和并发授权回放。逐字段核响应，捕获完整序列化 SQL，核执行计划、返回字节、访问块和端到端延迟。
- **Non-goals / Compatibility**　不在前端过滤未授权数据，不合并两份领域仓储，不新增索引或缓存。

### Checklist

- [ ] 分别记录两条路径的字段清单、无 N+1 证据和采用结论。
- [ ] 无收益时保留原查询，避免和前端请求变化重复计量。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-027: 复核两张任务列表与触发历史的分页计算

- **Status**: draft
- **Depends**: TASK-023
- **Source**: codebase-simplification.frontend.design.md#cmp-02-任务分页, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵, codebase-simplification.frontend.design.md#35-组件接口契约
- **Scenarios**: S-01, S-03, S-06, B-02
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-front-003, frontend/harness-frontend#RULE-004, frontend/harness-frontend#RULE-005, api/harness-api#RULE-api-001, im/harness-im#RULE-019, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/webchat/task-center/backgroundState.ts, apps/console-platform/frontend/src/modules/webchat/task-center/taskCenterState.ts, apps/console-platform/frontend/src/modules/webchat/task-center/BackgroundTaskListPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/ScheduleListPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/TaskCenterPage.tsx, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_async_skill_background_task_center_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_scheduled_v2_workspace.py, apps/console-platform/frontend/src/modules/webchat/task-center/pageQuery.ts
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-027",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/frontend/test_scheduled_v2_task_center_ui.py",
      "tests/frontend/test_async_skill_background_task_center_ui.py",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py",
      "tests/frontend/test_capacity_webchat_message_history_ui.py",
      "tests/frontend/test_scheduled_v2_workspace.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-06 · P1 · F14、CMP-02。对照修复后的两控制器，等价且有收益才共享一份 pageQuery，覆盖后台、定时和 listFires。参数与服务响应以原契约为准。页码至少为首页，正页大小才传入，保持 TASK_CENTER_PAGE_SIZE。

- **Invariants / Failure cases**　UI-02、UI-04，U06～U09。筛选、徽标、查询所有权、详情和子请求序号仍由各控制器掌握。失败目标可重读，列表与徽标同时发起。
- **Verification**　V4 对照首末页、越界、页大小变化、刷新失败、旧 Agent 迟到与返回对话。逐次核服务参数和订阅快照，列表与触发历史互不影响，徽标失败无额外列表请求。
- **Non-goals / Compatibility**　不抽公共状态机，不改变路由、请求数量和聊天流，不为单行表达式增设转发。

### Checklist

- [ ] 确认三处计算的输入输出及异常一致。
- [ ] 对照净减、渲染、清理和请求数，不能证明则保留本地计算。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-028: 验证不可变文件下载并复用单项保存反馈

- **Status**: draft
- **Depends**: TASK-023
- **Source**: codebase-simplification.frontend.design.md#cmp-03-下载反馈, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#42-未决问题, codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵, codebase-simplification.frontend.design.md#35-组件接口契约
- **Scenarios**: S-04, E-02, B-04
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-004, i18n/harness-i18n#RULE-i18n-001, im/harness-im#RULE-006, im/harness-im#RULE-015, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/webchat/task-center/TaskArtifactList.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/ScheduleDetailPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/BackgroundTaskDetailPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/TaskCenterPage.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/artifactDownload.ts, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_async_skill_background_task_center_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_scheduled_v2_workspace.py, apps/console-platform/frontend/src/modules/webchat/task-center/ArtifactDownloadFeedback.tsx
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-028",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/frontend/test_scheduled_v2_task_center_ui.py",
      "tests/frontend/test_async_skill_background_task_center_ui.py",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py",
      "tests/frontend/test_capacity_webchat_message_history_ui.py",
      "tests/frontend/test_scheduled_v2_workspace.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-06 · P1 · F14、CMP-03。对照 TaskArtifactList、CompactTaskArtifactGrid、RunFileList。仅共享单项成功文案和 role=alert 失败反馈，保留错误翻译、是否附码及未知原码。前两处按钮另证等价才合并。

- **Invariants / Failure cases**　UI-02、UI-05，U10、U11，INV-06。逐文件核身份、版本与校验值，旧响应不得保存。单项反馈和交付状态分离，成功仅表示触发保存。异常、重置及卸载都要释放临时 URL。
- **Verification**　V4 回放同 ID 不同版本、单项与全部并发、重复点击、换执行、导航和浏览器返回、换身份后迟到、部分失败、保存抛错。核文件、字节、调用次数、双语、键盘操作、提示、URL 创建和释放次数。
- **Non-goals / Compatibility**　不改变控制器、单飞键、版本规则和定时任务按钮，不重试已成功项。出现版本串用先隔离该路径并停止相关抽取。

### Checklist

- [ ] 给出同 ID 多版本是否可共存的证据或标明未知。
- [ ] 验证有独立收益的呈现片段才合并，保留交付汇总与手工失败重试。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-029: 核对 Console 凭据与配额的幂等回执边界

- **Status**: draft
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#p1-的局部复用边界, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08
- **Scenarios**:
- **Spec-Refs**: api/harness-api#RULE-api-002, auth/harness-auth#RULE-auth-001, persistence/harness-data#RULE-001, secret/harness-secret#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/application/model_credential_service.py, apps/console-platform/backend/src/muad_console_platform/application/model_quota_service.py, tests/console_platform/test_capacity_webchat_credential_service.py, tests/console_platform/test_capacity_webchat_quota_groups.py, tests/console_auth/test_rbac.py, tests/acceptance/console_auth_flow/test_auth_acceptance.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/model_idempotency_repository.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-029-1",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/console_platform/test_capacity_webchat_credential_service.py",
      "tests/console_platform/test_capacity_webchat_quota_groups.py",
      "tests/console_auth/test_rbac.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "simplify-029-2",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/acceptance/console_auth_flow/test_auth_acceptance.py::test_s07_cli_create_admin_and_startup_warning"
    ],
    "timeout": 900,
    "parallel": false
  }
]
```

### Description

FEAT-07 · P1 · F06。在现有 Console 仓储范围仅复用 SkillImportIdempotency 的锁、读写回执与冲突判断。显式传当前 session、租户、端点、键与既有指纹，投影和资源读取留给服务。

- **Invariants / Failure cases**　INV-02、INV-04，M09、M10。保持 pg_advisory_xact_lock 原派生、锁后过滤软删与部分唯一索引。业务写、ID 回执与审计同事务。丢响应先按键核实。同指纹回读当前资源，异指纹拒绝。凭据不得出现在回执或日志中。
- **Verification**　T5 两连接同键竞争，覆盖跨端点、跨租户、冲突、资源修改或软删后重放、三处写失败及提交丢确认。核业务、回执、审计条数和锁等待。补默认租户无账号、其他租户有账号仍警示。
- **Non-goals / Compatibility**　仓储不提交，不通用化指纹或承诺还原首次资源快照，不引入新表或跨服务幂等框架。

### Checklist

- [ ] 对照两端点锁序、事务和实际访问块，保持按租户存在性计数。
- [ ] 不能同时证明等价与净收益则保留端点实现和反例。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-030: 在一次受理的同一修订内复用完整设置解析

- **Status**: draft
- **Depends**: TASK-014, TASK-019
- **Source**: codebase-simplification.backend.design.md#p1-的局部复用边界, codebase-simplification.backend.design.md#设置客户端与响应, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08
- **Scenarios**: S-01
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-004, api/harness-api#RULE-api-002, auth/harness-auth#RULE-005, im/harness-im#RULE-008, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/context_settings.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_uploads.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_conversations.py, apps/agent-runtime/src/muad_agent_runtime/application/run_admission.py, tests/agent_runtime/test_run_idempotency.py, tests/agent_runtime/test_capacity_webchat_upload_staging.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/agent_runtime/test_execution_defaults_settings.py, tests/agent_runtime/test_inbound_attachments.py, tests/agent_runtime/test_capacity_webchat_retention.py, tests/agent_runtime/test_platform_settings_source.py, tests/agent_runtime/test_console_client.py, tests/agent_runtime/test_memory_redesign_context.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-030",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_run_idempotency.py",
      "tests/agent_runtime/test_capacity_webchat_upload_staging.py",
      "tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py",
      "tests/agent_runtime/test_execution_defaults_settings.py",
      "tests/agent_runtime/test_inbound_attachments.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py",
      "tests/agent_runtime/test_platform_settings_source.py",
      "tests/agent_runtime/test_console_client.py",
      "tests/agent_runtime/test_memory_redesign_context.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-07 · P1 · F09。同次受理内复用 parse_platform_settings 完整校验结果，分别投影执行默认、学习、语言和上传设置。先计实际重复次数，只有可归属 CPU 改善且行为等价才采用。

- **Invariants / Failure cases**　INV-01、INV-02，M02、M14。修订倒退退出事务重取，跨事务不沿用旧值。恢复只用冻结事实。完整学习设置不可从字段不全的 ExecutionDefaults.learning 反推。
- **Verification**　T7、T3 覆盖非默认学习开关和检索数、修订反转、非法分组同时出错、原键重放、附件读写和恢复。核投影字段全集、错误顺序、快照哈希、调用次数与 CPU。
- **Non-goals / Compatibility**　不跨请求缓存，不改日历、标题、锁序或受理物料来源。解析复用不计数据库收益。

### Checklist

- [ ] 记录前后请求、解析、读取和重取次数，核实际模型输入。
- [ ] 无法保留冻结结果或错误优先级时维持原投影。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-031: 核对 Fire 权威复查的两条分支与租约反转

- **Status**: draft
- **Depends**: TASK-019
- **Source**: codebase-simplification.backend.design.md#p1-的局部复用边界, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.backend.design.md#53-未决问题
- **Scenarios**: S-06
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-006, worker/harness-worker#RULE-011, api/harness-api#RULE-001, api/harness-api#RULE-003, api/harness-api#RULE-004, time/harness-time#RULE-002, arch/harness-arch#RULE-014, logging/harness-log#RULE-002, test/harness-test#RULE-002, test/harness-test#RULE-003, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_worker/test_schedule_lease_fencing.py, tests/agent_worker/test_scheduler_misfire.py, tests/agent_worker/test_scheduled_v2_drafts.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_schedule_precheck_batch.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-031",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_worker/test_scheduled_v2_fire.py",
      "tests/agent_worker/test_schedule_lease_fencing.py",
      "tests/agent_worker/test_scheduler_misfire.py",
      "tests/agent_worker/test_scheduled_v2_drafts.py",
      "tests/agent_worker/test_scheduled_v2_confirm.py",
      "tests/agent_worker/test_schedule_precheck_batch.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-07 · P1 · F11。仅评估 write_fire 中确实需要权威查询的两条路径能否共用 _authoritative_skip 及租约判定。锁外预检后锁内复核版本、下次时间、token、取消和数据库时钟。

- **Invariants / Failure cases**　INV-05，M15、M16。保留 operation → Schedule → Fire → 任务树 → 事件和发件的锁序。预拒转允许仍返回 PRECHECK_RACED_ALLOW 并按原条件重领。无 FIRE 或准入失败仍锁后取时。唯一触发、事件与进度同事务。
- **Verification**　T8 真实双调度者覆盖旧令牌、持锁过期、反向漂移、撤权、取消、夏令时、误触发、提交回滚及提示丢失。核预检无副作用、用户确认重检、实际 Fire 与执行、进度及回传次数。
- **Non-goals / Compatibility**　不改调度算法、授租策略或草稿确认，不以少查为由省掉锁内复查。

### Checklist

- [ ] 逐分支核锁等待、SQL、事件和用户可见历史。
- [ ] 反转或回滚无法证明等价时保留两条原分支。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-032: 按真实授权、聚合与回执验证 IM 局部复用

- **Status**: draft
- **Depends**: TASK-020
- **Source**: codebase-simplification.backend.design.md#p1-的局部复用边界, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#33-架构与依赖
- **Scenarios**: S-05, E-03, E-04, B-01, B-04
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-002, im/harness-im#RULE-008, im/harness-im#RULE-010, im/harness-im#RULE-012, im/harness-im#RULE-015, im/harness-im#RULE-016, im/harness-im#RULE-017, auth/harness-auth#RULE-auth-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-007, worker/harness-worker#RULE-011, worker/harness-worker#RULE-012, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, apps/im-gateway/src/muad_im_gateway/application/progress.py, apps/im-connector/src/muad_im_connector/outbound.py, packages/im-core/src/muad_im_core/ingress.py, packages/api-kit/src/muad_api/activity_messages.py, apps/im-gateway/pyproject.toml, uv.lock, tests/im_connector/test_runtime_inbound.py, tests/gateway/test_inbound.py, tests/gateway/test_scheduled_v2_wecom_flow.py, tests/im_connector/test_delivery_replay.py, tests/agent_worker/test_scheduled_v2_delivery.py, tests/agent_runtime/test_message_delivery_recovery.py, tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_channel_neutrality.py, tests/gateway/test_bind_command.py, tests/gateway/test_commands_integration.py, tests/gateway/test_message_routing_integration.py, tests/gateway/test_inbound_attachment_flow.py, tests/gateway/test_inbound_batch_failure.py, tests/gateway/test_inbound_concurrency.py, tests/gateway/test_execution_progress.py, tests/gateway/test_run_busy_activity_copy.py, apps/im-connector/src/muad_im_connector/runtime.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-032",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/im_connector/test_runtime_inbound.py",
      "tests/gateway/test_inbound.py",
      "tests/gateway/test_scheduled_v2_wecom_flow.py",
      "tests/im_connector/test_delivery_replay.py",
      "tests/agent_worker/test_scheduled_v2_delivery.py",
      "tests/agent_runtime/test_message_delivery_recovery.py",
      "tests/architecture/test_import_direction.py",
      "tests/architecture/test_im_gateway_boundaries.py",
      "tests/architecture/test_channel_neutrality.py",
      "tests/gateway/test_bind_command.py",
      "tests/gateway/test_commands_integration.py",
      "tests/gateway/test_message_routing_integration.py",
      "tests/gateway/test_inbound_attachment_flow.py",
      "tests/gateway/test_inbound_batch_failure.py",
      "tests/gateway/test_inbound_concurrency.py",
      "tests/gateway/test_execution_progress.py",
      "tests/gateway/test_run_busy_activity_copy.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-07 · P1 · F15、G25、G26、G27、G28。无载荷和回复设置在先，/bind 单独处理，再评估 _resolve 共用判定。保留不同命令表和空迭代器。仅当等价时复用三处同步文本转换与已加载模板格式化，跨包采用时 Gateway 补直接依赖。

- **Invariants / Failure cases**　INV-02、INV-06，M18、M19、M20，R1。Connector 按 route 聚合并物化，缺件整批不执行。Gateway 获权后才业务取件，撤权零引用和 Run。保留回复会话、上下文恢复和去重占位。发送未知不重发，迟到回执按目标、尝试与更新事实核实。
- **Verification**　T10、T11 测 None 为空字符串、其他非字节值取字符串、严格 UTF-8、坏字节、缺词和语言，旧确认语句、重入、租约转移、聚合失败、拒绝回执、暂存回收、部分送达及失联。核真实收件、每目标次数、状态与独立安装。
- **Non-goals / Compatibility**　不合并命令或进度模板、异步同名方法和 reply_store。Gateway 不接库。互斥分支不申报请求节省。

### Checklist

- [ ] 分别裁决路由、文本与模板，不通过的保持原状。
- [ ] 核失败重试仅限可恢复且已确认未发的目标，不重跑业务。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-033: 把审核策略的工具原名查找交给现有注册表

- **Status**: draft
- **Depends**: TASK-010, TASK-011, TASK-012
- **Source**: codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#33-架构与依赖, codebase-simplification.backend.design.md#可执行的相关回归建议
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-007, snapshot/harness-snapshot#RULE-003, auth/harness-auth#RULE-auth-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/tools/registry.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_core/test_scheduled_v2_kernel_ports.py, tests/agent_core/adjudication/test_agentic_mcp_adjudicator_filter.py, tests/agent_core/adjudication/test_policy_trigger.py, tests/agent_runtime/test_command_review_resume_replay.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-033",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_core/test_scheduled_v2_kernel_ports.py",
      "tests/agent_core/adjudication/test_agentic_mcp_adjudicator_filter.py",
      "tests/agent_core/adjudication/test_policy_trigger.py",
      "tests/agent_runtime/test_command_review_resume_replay.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-02、FEAT-08 · G03。复核当前工具包抽取归属。两处 resolve_definition 闭包等价时，直接把 ToolRegistry 按原名查询已有映射的可选方法传给审核策略。清理闭包和无用导入。

- **Invariants / Failure cases**　INV-01、INV-02，R1。只有原逻辑中名称未登记才得到 None。保留严格 get 的 ToolNotFoundError、供应商映射、审查拒绝和允许范围，不屏蔽其他异常。
- **Verification**　T1 对照已登记、未登记、同工具供应商别名、冻结后无权限和审批恢复。核两宿主决策、审计和实际派发次数，复查零新增 IO 和净减。
- **Non-goals / Compatibility**　不改变注册、审批、模型名映射或恢复协议，不重复计入并行公共包抽取。

### Checklist

- [ ] 核对两个调用的实际查找语义和坏输入。
- [ ] 原名与供应商名不能混用，差异未解时保留原边界并记录。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-034: 逐项核实八处 Python 删除候选与应保留的差异

- **Status**: draft
- **Depends**: TASK-013, TASK-015, TASK-016, TASK-017, TASK-021, TASK-022, TASK-029, TASK-030, TASK-031, TASK-032, TASK-033
- **Source**: codebase-simplification.backend.design.md#19-项发现与处置, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#代码计量和删除证明, codebase-simplification.backend.design.md#41-部署架构, codebase-simplification.backend.design.md#42-发布与回滚, codebase-simplification.backend.design.md#53-未决问题
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-002, im/harness-im#RULE-im-002, snapshot/harness-snapshot#RULE-003, persistence/harness-data#RULE-001, worker/harness-worker#RULE-worker-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/delivery/service.py, apps/im-connector/src/muad_im_connector/channels/wecom/adapter.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_store.py, packages/agent-core/src/muad_agent_core/agent/recovery.py, packages/agent-core/src/muad_agent_core/agent/termination.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_context.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_tools.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_channel_neutrality.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/gateway/test_wecom_outbound_upload.py, tests/agent_runtime/test_model_control_cleanup_capacity.py, tests/agent_core/test_recovery_states.py, tests/agent_core/test_termination_snapshot.py, tests/agent_runtime/test_memory_context.py, tests/agent_runtime/test_memory_tools.py, tests/platform_sdk/test_platform_session_report.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-034",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/architecture/test_import_direction.py",
      "tests/architecture/test_im_gateway_boundaries.py",
      "tests/architecture/test_channel_neutrality.py",
      "tests/agent_worker/test_scheduled_v2_read_api.py",
      "tests/gateway/test_wecom_outbound_upload.py",
      "tests/agent_runtime/test_model_control_cleanup_capacity.py",
      "tests/agent_core/test_recovery_states.py",
      "tests/agent_core/test_termination_snapshot.py",
      "tests/agent_runtime/test_memory_context.py",
      "tests/agent_runtime/test_memory_tools.py",
      "tests/platform_sdk/test_platform_session_report.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-08 · F17、NFR-02、NFR-03。逐个反查 _fire_payload、page_fires、_visible_ids、_completed_content、_route_input、_degrade_to_fetch_link、_tool_error_code、list_settled_tombstones。静态和动态入口、路由、导出、部署、配置、脚本、夹具和仓外调用证据齐全才删除。

- **Invariants / Failure cases**　INV-07，M22，R1、R3。保留 page_schedules、fire_history、_degrade_to_fetch_link_to_target 和 list_due_tombstones。G04、G09、G20、G21、G23、G25 的服务任务、时钟、会话、池、不同构造及空迭代器各有职责。
- **Verification**　T11 结合读 API、企微降级与清理测试，按实际依赖逐服务导入、启动和关闭。F16 其余项以 T1 和恢复、记忆测试对照 registration_failures 过滤、记忆投影和平台摘要的字段、限长、错误与恢复含义。
- **Non-goals / Compatibility**　无仓外证据则保留对应入口。无同义证明不合并 F16 其余项。禁止删有效导出、反射入口或靠迁移目录抵减行数。

### Checklist

- [ ] 列出每一项的引用证据、决定和保护测试，核本批前后导出及实际入口。
- [ ] 逐项复核保留职责，交付可撤回的删除差异或无法删除的证据。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-035: 先迁移样式契约再裁决占位页和双语词条

- **Status**: draft
- **Depends**: TASK-024, TASK-025, TASK-026, TASK-027, TASK-028
- **Source**: codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#42-未决问题, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.backend.design.md#代码计量和删除证明, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵
- **Scenarios**:
- **Spec-Refs**: ui/harness-ui#RULE-ui-001, ui/harness-ui#RULE-003, frontend/harness-frontend#RULE-front-001, i18n/harness-i18n#RULE-i18n-001, e2e/harness-e2e#RULE-e2e-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/pages/PlaceholderPage.tsx, apps/console-platform/frontend/src/modules/skill-management/SkillPage.tsx, apps/console-platform/frontend/src/main.tsx, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/frontend/test_ui_style_contract.py, tests/frontend/test_audit_page_contract.py, tests/frontend/test_capacity_webchat_chat_route.py, tests/frontend/test_skill_management_ui.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-035",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/frontend/test_ui_style_contract.py",
      "tests/frontend/test_audit_page_contract.py",
      "tests/frontend/test_capacity_webchat_chat_route.py",
      "tests/frontend/test_skill_management_ui.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-08 · F18、NFR-05。先在真实 SkillPage 验证页面外壳，保留审计页面、主题和品牌断言。分别追踪占位页和 page.placeholder、page.planned、page.plannedHint 的静态、路由、动态导入、词条拼接、部署、构建与仓外使用。

- **Invariants / Failure cases**　UI-06，INV-07，R3。原样式违规仍须使测试失败。删除条件逐项判断，不确定时保留。保留业务页布局、双语、导航和可访问性。
- **Verification**　V5 在迁移前后注入外壳或主题缺失，核真实页面和路由、前端构建、国际化检查与产物引用。删页后复测构建及使用方，核未误动真实入口。
- **Non-goals / Compatibility**　不下线页面能力，不改主题与产品菜单，JSON 词条删除不计行数收益。

### Checklist

- [ ] 先记录 V5 断言等价证据，再核删除条件。
- [ ] 保留动态和仓外引用结论、构建差异及回退验证。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-036: 用最初基线验收完整候选、净减量与回退

- **Status**: draft
- **Depends**: TASK-034, TASK-035
- **Source**: codebase-simplification.backend.design.md#验证环境, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.backend.design.md#代码计量和删除证明, codebase-simplification.backend.design.md#41-部署架构, codebase-simplification.backend.design.md#42-发布与回滚, codebase-simplification.backend.design.md#53-未决问题, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#43-验证与回退
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, S-06, E-01, E-02, E-03, E-04, B-01, B-02, B-03, B-04
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-002, test/harness-test#RULE-001, test/harness-test#RULE-002, e2e/harness-e2e#RULE-e2e-001, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: tests/capacity/report.py, tests/capacity/slo.py, scripts/capacity/PLAYBOOK.md, tests/capacity/test_capacity_tooling.py, tests/capacity/test_capacity_webchat_capacity_report.py, tests/capacity/test_capacity_webchat_load_driver.py, tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_channel_neutrality.py, tests/frontend/test_capacity_webchat_browser_harness.py, tests/frontend/test_e2e_suite_contract.py, tests/frontend/test_ui_style_contract.py, tests/frontend/test_audit_page_contract.py, tests/frontend/test_capacity_webchat_chat_route.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "simplify-036",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/capacity/test_capacity_tooling.py",
      "tests/capacity/test_capacity_webchat_capacity_report.py",
      "tests/capacity/test_capacity_webchat_load_driver.py",
      "tests/architecture/test_import_direction.py",
      "tests/architecture/test_im_gateway_boundaries.py",
      "tests/architecture/test_channel_neutrality.py",
      "tests/frontend/test_capacity_webchat_browser_harness.py",
      "tests/frontend/test_e2e_suite_contract.py",
      "tests/frontend/test_ui_style_contract.py",
      "tests/frontend/test_audit_page_contract.py",
      "tests/frontend/test_capacity_webchat_chat_route.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01、FEAT-08 · NFR-01～NFR-08。复用初始输入，独立恢复基线和只含已采纳变更的完整候选。汇总逐项决定、覆盖映射和成本，复跑全链路对照与回退，给出通过、未通过及证据缺口。

- **Invariants / Failure cases**　INV-01～INV-07，UI-01～UI-06，M22，R1、R2、R3。完整候选须可读基线状态，回退版本能读候选落盘事实。排空旧持有者再切换。同键重放不得重复启动、发送或删除。泄漏、漏项、回退和缺样均阻止交付。
- **Verification**　快测只保护采集、报告和边界。另复核 T1～T11、V1～V5 逐批证据，执行真实多副本交替对照、故障和回退演练。按 14 个场景逐一核人工记录，核对实际交付次数、数据、资源与用户可见结果。
- **Non-goals / Compatibility**　不合并其他需求的收益，不放宽阈值，不清队列、删数据或重发未知结果。此项不替代用户验收、代码审查和归档。

### Checklist

- [ ] 对照主路径实降、其余零回退与全期正净减，列出 50% 目标差值和剩余风险。
- [ ] 提交各项原始样本、失败轮、撤回后复测、隔离安装、回退及人工记录的脱敏位置。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行
