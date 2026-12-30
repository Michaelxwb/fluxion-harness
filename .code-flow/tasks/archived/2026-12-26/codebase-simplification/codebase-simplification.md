---
{"version":1,"requirement":"codebase-simplification"}
---
# Tasks: 全仓代码精简与公共包复用

[PRD v0.3](codebase-simplification.prd.md) · [后端与全仓设计 v0.4](codebase-simplification.backend.design.md) · [前端设计 v0.4](codebase-simplification.frontend.design.md) · [15 个人工场景](codebase-simplification.scenarios.md)

**交付条件**　先保住数据、权限、恢复和测试覆盖。Worker 已有工作区、正常配额、固定 Skill 的每次成功 PG 逻辑块必须可重复下降，其余受影响路径逐场景零回退。全期可归属净减须为正，50% 是挑战目标。三项分别判定。

| 批次 | TASK | 需求与优先级 | 本批交付 |
|---|---|---|---|
| 一 | 001–002 | FEAT-01、FEAT-08 · P0 | 复核 19 项发现、原 28 个编号、现存 26 组及其归属。校准采集后冻结代码、行为和真实负载 |
| 二 | 003–009 | FEAT-02、04、06、07 · P0 | 独立修复租约、附件、导出、整轮降级、合并受理、授权和分页。先保留反例再验修复 |
| 三 | 010–012 | FEAT-02 · P0 | 共用预览、模型数值、平台失败识别，验证实时与恢复结果 |
| 四 | 013–015 | FEAT-07 · P0 | 在各自正确性修复之上减少工作区、附件和导出访问，独立验收主路径实降 |
| 五 | 016–019 | FEAT-03、04 · P0 | 复用指标、Redis 种子、HTTP 取码和设置 GET，核调用身份、计量与连接归属 |
| 六 | 020–024 | FEAT-05 · P0 | 服务、结构、解析、前端工具和九入口逐例对照，保留隔离与失败诊断 |
| 七 | 025–032 | FEAT-06、07 · P0 隔离修复、P1 复用 | 先核验 026 名单租户隔离，再分别裁决授权交互、名单查询、分页、下载、幂等、设置投影、Fire 和 IM。仅采纳等价且有收益的改动 |
| 八 | 033–035 | FEAT-02、08 · P0 核验 | 复核审核查找、Python 删除候选与前端样式覆盖。逐项证明可删性 |
| 九 | 036 | FEAT-01、08 · P0 | 对初始基线复测整个候选，核对收益、回退、人工记录和风险 |

**依赖与责任**　按表中批次整合，Depends 只列前置交付。独立任务可分别取证，共用文件按调用段顺序合并。后端 §5.3 的采集和归属由 001–002 核实，租约、提交、截断、外置由 003–006 核实，客户端、清理竞争、触发反转和仓外使用分别落到 019、014、031、034。前端 §4.2 的九入口、产物刷新、版本并存和动态引用分别落到 024、025、028、035。证据不足仅阻止相应变更或结论，P1 保留原实现也要交付反例、测量和决定。

**改动归属**　以[第一阶段报告](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.comparison.md)中的 C 为独立复测起点。先校验在测业务树，再从干净种子重新采集 C，完成后用 D 与 C 双向对照。旧报告只用于发现问题，禁止把 A、B2 至 C 的收益计入本需求。 保留 001–005 采集、015 Fire、026 受理、038 上传、040–044 任务中心与归属、045–047 连接池和入口、048 外部协议与探针。已交付的读取和分桶逻辑不重复开发。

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

- **Status**: done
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

FEAT-01、FEAT-08 · NFR-06。先固化实施前 commit、索引和工作树差异、未跟踪文件摘要及工具版本。按原口径回查 19 项发现、原 28 个编号和实测 26 组，标注并行归属。复用现有采集器，修正经实测仍缺失的统计与请求对账。

按 C 版实际采样器核对，不重写现有监控库归属与时间边界。PG 语句统计发生重置或淘汰的轮次必须标记无效。

- **Invariants / Failure cases**　INV-03、INV-07，R3。监控库按目标业务库名称或 OID 采集，业务 COUNT、执行计划和边界探测移出业务窗。保留每次计划到达、实际发送、身份、超时、未发、积压和排空。计量变化需同用于前后构建。
- **Verification**　业务库有负载、监控库空闲以及反向负载均能正确归属。第三轮超时仍保留前两轮 Run。模拟缺进程、重启、重置和负增量，确保无效轮不能判通过。 F01 用非默认地区，F02 用空文本配纯暂存和直传件做双语回放，独立登记。
- **Non-goals / Compatibility**　不复用其他需求的收益数据，不建第二套采集器，不修改业务执行。F01 日历、F02 标题只登记反例和已有行为。

### Checklist

- [x] 按后端 §3.1 复算 AST 分组和非同写法的重复。保留签名、作用域、装饰器、调用方与逐文件归属，重叠项只计一次。
- [x] 记录采集器版本及自检原始样本。无法分离并行改动或统计污染时不冻结正式基线。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T02:57:09.969Z] started tests=a19d56dbea2c

### Verification

- C 业务包摘要与在库生产源逐文件一致。首先冻结 c51b7bd40b79 的索引、未暂存差异及工作区未跟踪文件摘要。2,765 个文件共 779,282 行，生产 270,156、测试验收 461,357、其他 47,769。26 组同形函数体涉及 67 个定义，额外跨度 307 行。见 C-files.csv、C-inputs.json、C-dups.csv、后端设计 §3.1。以变更前文件内容为基准，既有改动不计功。F01、F02 保留独立反例。
- 现有采样器已区分业务库与监控库，独立采集壁钟、执行与重置。048 实际遇到语句淘汰时已正确拒绝，保留原检查。声明测试另采双向校准窗口。这里仅记录本机配置，不作为生产同构声明。
- 2026-12-27T03:00:33.762Z PASS commands=1/1 executed=1 deduped=0 elapsed=106434ms tests=a19d56dbea2c head=c51b7bd40b79 dirty=1
  - simplify-001 PASS exit=0

- 62/62 通过。原始输出 001-business.json、001-postgres.json 的双向校准分别测得目标库 472 和 0 个逻辑块、2 与 0 次语句调用。001-cases.json 核对非默认 US 日历回读 CN，空文本直传件使用中英文附件占位，纯暂存 ID 使用无标题。按既定边界单独记录，不并入本轮抽取。代码行增删只按 C-files.csv 工作区分母计算。

## TASK-002: 冻结真实 Worker 工作区负载及全链路基线

- **Status**: done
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

FEAT-01、FEAT-07 · NFR-07、NFR-08。按 T6 固定 policy_check 包字节和输入，沿用 persist_task 数据结构，输入为 `{"customers":["A"]}`，每条使用独立执行 ID 和幂等键。每轮独立租户一一映射，固定用户、Agent、Skill 和执行清单，按本轮租户逐项生成冻结身份与哈希。窗口外预建目录、入队和预热，用 not_before 控制放行。冻结各受影响场景的原始样本。

新建独立 C 轮，另采 4 个 Worker、异步回显、普通配额、固定文件与到达分布。区分本机验收集群和有备库的正式环境。

- **Invariants / Failure cases**　INV-05、INV-07，R3。已有独立工作区、标准配额和固定文件规模是主组。首次创建、豁免、共享目录、拒绝和用量变化单列。不可漏算尝试、子进程、锁、维护和清理成本。
- **Verification**　T6 快测检查固定输入能通过生产装配，缺工作区、重复终态、无回显或未释放均不能算成功。正式窗从首批可领至最后收尾或统一截止，逐项核对领取、COMPLETED、唯一终态事件、应有回传与用量。
- **Non-goals / Compatibility**　不以裸执行器、内存存储、同步 Skill 混测或单副本结果代替主路径。不调整配额或副本以达标。

### Checklist

- [x] 冻结输入清单、并发与到达、时钟边界、数据种子、预热和固定负载、饱和、空闲各组。
- [x] 留存各副本和进程覆盖、有效业务分母、PG 与容器原始计数及可复跑基线，缺项标明未通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T03:00:45.160Z] started tests=70e71aea5f0b

### Verification

- [精简前基线](../../../../../.data/acceptance/codebase-simplification/archived-test-reports/codebase-simplification.baseline.md)与[复核命令](../../../../../.data/acceptance/codebase-simplification/archived-test-reports/codebase-simplification.replay.md)已按窗口复算。提交 b69a5b2a 与冻结清单 2,765 个代码文件全部一致。6 个工作区窗口共 448/448，一次领取、唯一成功终态、回显与租约结算已核。早期 90 秒试跑保留 32/64 及排空后的 64/64，实际对照统一 600 秒。
- 独立 CD-1 共 31 窗 2,528 个业务成功，6 次配额跳过、4 次主动断流。另有读取窗口及真实 Chromium 55 次操作。快测使用真实数据库、任务循环、带配额存储和本机开发沙箱子进程，正式工作区基线用四副本 bwrap。
- 本机与生产等价条件仍有差异。未核实主备、独占磁盘、渠道和仓外客户端、全程锁与连接持有、内存峰值及人工场景。上述生产门槛未通过，无发布结论。
- 2026-12-27T03:33:39.828Z PASS commands=1/1 executed=1 deduped=0 elapsed=67466ms tests=70e71aea5f0b head=b69a5b2a5b89 dirty=1
  - simplify-002 PASS exit=0
## TASK-003: 让工作区结算与释放只接受本次有效租约

- **Status**: done
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#p0-修复与降-io-边界, codebase-simplification.backend.design.md#35-数据设计, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#42-发布与回滚
- **Scenarios**:
- **Spec-Refs**: artifact/harness-skill#RULE-018, artifact/harness-skill#RULE-021, time/harness-time#RULE-002, persistence/harness-data#RULE-001, persistence/harness-data#RULE-data-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/workspace_metadata.py, packages/agent-core/src/muad_agent_core/sandbox/**, apps/agent-runtime/src/muad_agent_runtime/infrastructure/workspace_store.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/draft_test_workspace.py, apps/agent-runtime/src/muad_agent_runtime/application/workspace_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/infrastructure/workspace_store.py, apps/agent-worker/src/muad_agent_worker/worker/assembly.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/workspace_maintenance.py, tests/acceptance/user_skill_sandbox/**, tests/agent_runtime/test_workspace_lifecycle_transactions.py, tests/agent_runtime/test_workspace_maintenance.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_runtime/test_draft_shell_occupancy.py, tests/agent_core/test_shared_workspace_data.py, tests/agent_worker/test_worker_maintenance.py, tests/agent_worker/test_task_executor.py, tests/agent_worker/test_worker_lifecycle.py, tests/agent_worker/test_workspace_assembly.py, tests/agent_worker/test_egress_budget_lifecycle.py, tests/acceptance/user_skill_sandbox/test_workspace_store.py, tests/acceptance/user_skill_sandbox/test_e_06.py, tests/acceptance/user_skill_sandbox/test_workspace_cleanup.py, tests/acceptance/user_skill_sandbox/test_workspace_cleanup_dialogue.py, tests/acceptance/user_skill_sandbox/test_b_01.py, tests/acceptance/user_skill_sandbox/test_s_11.py, tests/acceptance/user_skill_sandbox/test_session_manager.py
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
      "tests/acceptance/user_skill_sandbox/test_e_05.py",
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

- [x] 补能复现旧持有者误写的红测，核最终行和目录，验证同值无更新、写失败整笔回滚。
- [x] 迁移 refresh_usage 后释放的五个调用与两条 _release_quietly，核对公开导出和假存储。
- **待整版核实**　两宿主排空与回退按完整镜像独立执行。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T03:34:55.526Z] started tests=5a3c1b8bf702

### Verification

- [跨版本实测](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.003-lease.json)在隔离 PostgreSQL 复现相同执行续租后旧持有者仍可写入并释放。两宿主原版写入 7 且误释，修正后保留 0 和新租约。只共享参数化持权条件，事务和映射归各宿主，Core 不导入 ORM，清理仍归 Worker。
- 同时核对终态、逆序同值、重复冲突、失权、失败回滚、准备时重复取消、配额豁免、Shell 和真实目录。移除分离的写用量接口、按 ID 释放和动态回退。保留原获取次数供 013 验证。新增 E-05 壳进程隔离探针。
- 2026-12-27T03:43:34.440Z PASS commands=2/2 executed=2 deduped=0 elapsed=59120ms tests=195d9b98cc0e head=418788137ca7 dirty=1 tests-changed
  - simplify-003-1 PASS exit=0
  - simplify-003-2 PASS exit=0
## TASK-004: 保护新建和续跑中已提交或结果未知的附件

- **Status**: done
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

- [x] 用同一 Run 多次提交区分新旧附件，核行、文件、响应与后续可读性。
- [x] 证明正常提交零新增查询，确认回滚只清本批，记录重复取消与无客户端重试证据。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T03:34:35.204Z] started tests=ea171fe73d00
- [2026-12-27T03:47:38.391Z] reopen: 增加丢确认后的直接唤醒断言和重放前后 USER、TENANT 计数与修订对账

### Verification

- 补充真实 PG 事务与 ASGI 受理反例，覆盖新建、同 Run 续跑、链接冲突、flush 和事件写后失败、提交确认丢失、证据空缺或冲突、三次取消、原键重放与澄清事件范围。成功提交追踪受保护任务内的后续 SQL，丢确认断言一次提交查重及一次集合核对。
- 恢复验证通过生产候选查询、租约领取和冻结快照执行器推进，模型边界替身核对本次附件。未覆盖真实 Pod 重启、浏览器和集群压测。Ruff 和改动生产文件 mypy 通过，声明测试以 finish 记录为准。
- 2026-12-27T03:46:57.339Z PASS commands=1/1 executed=1 deduped=0 elapsed=27402ms tests=ea171fe73d00 head=418788137ca7 dirty=1
  - simplify-004 PASS exit=0
- 2026-12-27T03:48:37.855Z PASS commands=1/1 executed=1 deduped=0 elapsed=27638ms tests=ea171fe73d00 head=418788137ca7 dirty=1
  - simplify-004 PASS exit=0
- 最终 finish 的 5 个声明测试文件共 71 项，通过 71，跳过 0。核实后只发一次状态唤醒，重放前后用户计数和修订一致，租户内只有这一个 Run。租户上限按在飞 Run 数计算，未假设存在共享租户计数行。

## TASK-005: 让 TASK 导出准确报告来源事件截断

- **Status**: done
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

- [x] 用实际仓储触发静默截断反例，验证只取上限加一。
- [x] 核对主线再次裁剪、未知总数和可选段失败后的所有输出。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T03:34:49.119Z] started tests=f93436fa6f9e

### Verification

- 在隔离迁移库复现旧仓储静默截断。关联来源 3 条、上限 2，读取 2 条却报告整包完整，无告警。修复后仅对关联来源多探测一行，复用既有遗漏下界，不增加计数查询。保留主线、子任务和来源的独立口径。
- T9 声明测试 42/42 通过，跳过 0。隔离 PostgreSQL 只读快照核实来源查询只执行一次，0、2、3、8 条均按预算 2 探测 3 条，跨租户、软删、无关 Run 与增量事件不入结果。真实 HTTP 验证 JSON、ZIP 内报告、摘要、CSV 和响应头。主 2、来源 3 时主线计数、总数、遗漏为 2、2、0，来源下界 1，整包截断且不完整。主线再裁至 1 后主遗漏 1，计数失败保留未知，来源读取失败只报局部错误。另核两种格式成品字节裁剪。
- Ruff、仓储 mypy、变更函数行数及差异空白检查通过。空集合省查询与保存点留给 TASK-015，本项没有测整版性能或给出发布结论。
- 2026-12-27T03:44:16.310Z PASS commands=1/1 executed=1 deduped=0 elapsed=15022ms tests=f93436fa6f9e head=418788137ca7 dirty=1
  - simplify-005 PASS exit=0
## TASK-006: 工具结果部分外置失败时整轮内联且只计一次

- **Status**: done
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

- [x] 补齐第二件失败、取消、未知与敏感标记探针，核主结果和原引用。
- [x] 按归属对账已落远端的文件和行，不能核实的保留证据并告警，不新增正常请求。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T03:34:58.955Z] started tests=c505fe56a10e

### Verification

- 修复前先跑反例，156 项中 8 项失败。短序列会打断执行，倒序会串写正文，租约取消被吞，上游值进入告警。
- 2026-12-27T03:41:16.591Z FAIL commands=0/1 executed=1 deduped=0 elapsed=28004ms tests=c505fe56a10e head=418788137ca7 dirty=1
  - simplify-006 FAIL exit=2
- 2026-12-27T03:44:01.069Z PASS commands=1/1 executed=1 deduped=0 elapsed=26399ms tests=c505fe56a10e head=418788137ca7 dirty=1
  - simplify-006 PASS exit=0
- 补入全成功对照，修复后 157/157 通过，零跳过。Ruff、三份生产源码的 mypy 和改动函数行数检查均通过。生产代码净增 7 行，测试净增 283 行。
- 脚本模型驱动真实 AgentRunner、Worker 写入器和 Runtime 路由，在 HTTP 传输边界注入故障。成功时三件三次写入。第二件拒绝、丢回执或迟到均仅发两次请求，模型和完成事件保留三条原文、顺序和旧引用，Run 完成，告警与失败计数各一次。异步和租约取消均传播，零误计。独立最终结果写失败仍落完成态，未知码与正文未进入失败告警。
- 真实 PostgreSQL 与临时产物目录核对租户、执行、产物 ID、版本、校验值及文件字节。拒绝后保留一件，丢回执后保留两件，迟到时回退后从一件增至两件。没有补删或重发。Runtime 准备失败与取消仅撤本批，提交断连用独立会话核实原引用，未确认保留文件并告警。
- S-01 真实浏览器人工验收尚未执行，由 WebChat 与 Runtime 维护者复核。此次自动化未验证生产共享存储或真实网络故障。

## TASK-007: 统一设置快照读侧校验，拒绝合并受理中的非法物料

- **Status**: done
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#设置客户端与响应, codebase-simplification.backend.design.md#失败与副作用矩阵
- **Scenarios**: E-04
- **Spec-Refs**: arch/harness-arch#RULE-001, api/harness-api#RULE-api-001, auth/harness-auth#RULE-005, secret/harness-secret#RULE-002, logging/harness-log#RULE-log-001, snapshot/harness-snapshot#RULE-snapshot-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_worker/test_schedule_hardening_concurrency.py, tests/agent_runtime/test_context_compaction_config.py, apps/agent-runtime/src/muad_agent_runtime/application/context_settings.py, tests/agent_runtime/test_capacity_webchat_runtime_wiring.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/http_clients.py, packages/contracts/src/muad_contracts/platform_settings.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/console_client.py, tests/agent_runtime/test_platform_settings_source.py, tests/agent_runtime/test_console_client.py, tests/platform_sdk/test_skill_bridge.py, tests/console_tasks/test_worker_client.py, tests/gateway/test_runtime_client.py, tests/agent_worker/test_task_defaults_from_settings.py, tests/gateway/test_progress_settings.py, tests/im_connector/test_platform_settings_client.py, tests/console_internal/test_platform_settings_internal.py, tests/gateway/test_capacity_webchat_client_config_api.py, tests/agent_runtime/test_capacity_webchat_admission_create.py, tests/agent_runtime/test_capacity_webchat_admission_policy.py, tests/agent_runtime/test_capacity_webchat_admission_release.py, tests/gateway/test_capacity_webchat_upload_gateway.py, apps/agent-runtime/src/muad_agent_runtime/application/ports.py, apps/agent-worker/src/muad_agent_worker/application/ports.py, apps/im-gateway/src/muad_im_gateway/application/ports.py, apps/agent-runtime/src/muad_agent_runtime/application/run_admission.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/platform_settings_client.py, apps/agent-worker/src/muad_agent_worker/application/platform_settings.py, apps/agent-worker/src/muad_agent_worker/infrastructure/platform_settings_client.py, apps/im-gateway/src/muad_im_gateway/application/platform_settings.py, apps/im-gateway/src/muad_im_gateway/application/reply_locale.py, apps/im-gateway/src/muad_im_gateway/application/webchat_config.py, apps/im-gateway/src/muad_im_gateway/application/webchat_uploads.py, apps/im-gateway/src/muad_im_gateway/infrastructure/platform_settings_client.py, tests/agent_runtime/conftest.py, tests/agent_runtime/learning_wiring_support.py, tests/agent_worker/conftest.py, tests/agent_worker/helpers.py, tests/agent_runtime/test_*.py, tests/agent_worker/test_*.py, tests/gateway/test_*.py, tests/im_connector/test_*.py, tests/console_platform/test_learning*.py, tests/acceptance/user_skill_sandbox/test_e_04.py, tests/contracts/test_platform_settings.py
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
      "tests/agent_worker/test_schedule_hardening_concurrency.py",
      "tests/agent_runtime/test_context_compaction_config.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_wiring.py",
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

C 版内部控制池与服务端同时回收连接的本地实验证明存在读取竞态。在原有内部预算处提前回收，补短间隔复用、边界、超期与错误只提交一次的反例。保持外部池、代理和超时语义。

- **Invariants / Failure cases**　INV-02、INV-03，M02。仅收非布尔整数和字典。保留合法零、空文档与定义 → 设置 → 凭据的校验顺序。非法值抛 PlatformSettingsError，宿主映射安全内部错误，取消原样传播。
- **Verification**　T3 分别注入缺字段、错别名、布尔、浮点、数字字符串、null、数组和多项同时出错。核返回、拒绝顺序、日志敏感标记、请求和失败计数。新建仍为一次 POST，零追加 GET。
- **Non-goals / Compatibility**　不改完整文档解析、默认值、凭据或 GET 连接装配。不作字段别名兼容、重试或失败填空。POST 不增加 GET 失败数。

### Checklist

- [x] 先锁定旧 GET 正反例与 POST 的错误转换，再切换读侧类型，清理旧定义和转出。
- [x] 用独立验收进程跑沙箱身份门控，核真实受理及四种服务身份，读取协议与连接迁移另验。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T03:52:53.368Z] started tests=50c3cc9cccdd

### Verification

- [受理与连接对照](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.007-admission.json)。每例一次 POST。原版误放行的 7 类非法外形已全部拒绝，零修订空文档仍有效。三宿主快照统一，压缩分组在原消费点显式检查映射。读取装配另见 TASK-019。
- Runtime 控制池本机 TCP 第 1、4 轮用实际默认值。原版 5 秒临界 64 次有 22 次读取失败，修正后 64 次均新建成功，短空闲 16 次复用，超期 16 次新建。第 2、3 轮为显式设置对照。未加重试，外部池与超时不动。真实链路另验。
- 2026-12-27T03:59:52.158Z PASS commands=2/2 executed=2 deduped=0 elapsed=92386ms tests=551b5ee9ebe4 head=735152c6d10a dirty=1 tests-changed
  - simplify-007-1 PASS exit=0
  - simplify-007-2 PASS exit=0
## TASK-008: 修复 Skill 和 MCP 授权的读写权限与单次反馈

- **Status**: done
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

- [x] 先补行为反例后只替换 list_object_actions 中两表过时的 always 断言，分开记录权限和反馈验证。
- [x] 核中英文及稳定成功的读取次数，Skill 名单、详情、产物页、主表各一次，MCP 名单、详情、主表各一次。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T03:52:33.334Z] started tests=ea42a1ccae4a
- [2026-12-27T04:03:16.601Z] reopen: 核对名单在候选之前发起、真实末页删除与超时、过期写入回调，修复新增 API 测试的 Ruff 行宽

### Verification

- 权限反例先行。初次运行补全视觉替身后，基线复现普通账号可见 Skill 移除入口、MCP 撤权后还保留计时器。受控验证覆盖 ALL、只读、确认中撤权、账号切换、关闭和 A→B→A、旧 finally 与搜索防抖。真实 Console HTTP 与 PG 校验读权限、拒绝写及审计增量。
- 反馈使用真实 ReactDOM 页面、详情与子表、模块服务、axios 拦截器和 Tips，替换视觉控件、登录身份、翻译查词与传输。覆盖两种语言、拒绝与丢确认、401 跳转、写入中切页或换资源、原名单保留、末页、名单与父级重读失败。稳定成功时分别核对名单、详情、Skill 产物和主表各一次，无额外候选读取。
- npm run typecheck 通过。未执行真实浏览器、键盘与视觉验收、真实网络断连或集群压测。
- 2026-12-27T03:57:16.812Z FAIL commands=0/1 executed=1 deduped=0 elapsed=20591ms tests=ea42a1ccae4a head=735152c6d10a dirty=1
  - simplify-008 FAIL exit=2
- 2026-12-27T03:57:52.051Z FAIL commands=0/1 executed=1 deduped=0 elapsed=14581ms tests=ea42a1ccae4a head=735152c6d10a dirty=1
  - simplify-008 FAIL exit=2
- 2026-12-27T04:02:10.190Z PASS commands=1/1 executed=1 deduped=0 elapsed=16606ms tests=ea42a1ccae4a head=735152c6d10a dirty=1
  - simplify-008 PASS exit=0
- 2026-12-27T04:04:36.608Z PASS commands=1/1 executed=1 deduped=0 elapsed=18164ms tests=ea42a1ccae4a head=735152c6d10a dirty=1
  - simplify-008 PASS exit=0
- 最终 finish 的 11 个声明文件共 96 项，96 通过、0 跳过。新增反例同时核验首次先读名单再查候选，写入中跳页和末页删除分别验证，最后一行删除后仅重读原页。变更的 Python 文件通过 Ruff，Console 通过 TypeScript 类型检查。按 git numstat 统计，应用含词条净增 8 行，测试净增 500 行。跨域读取和搜索抽取留待 TASK-025 独立验证。

## TASK-009: 让后台任务和定时任务的页码、行与重试状态一致

- **Status**: done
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

- [x] 复现查询切换的多余快照与错误空态重叠，核对筛选、换页、失败同页和同页大小重试。
- [x] 核卸载退订、重入、定时刷新、错误文案和独立失败时的请求数。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T04:12:25.085Z] started tests=b0938ba84d2f

### Verification

- 原实现先通知新目标再加载，订阅者可见旧行，失败时旧行使同页读取被跳过。修复前 106 项中 4 项失败。两个列表均先发出一次多余的 IDLE 通知，两个面板均在读取错误时显示成功空态。
- 2026-12-27T04:27:16.641Z FAIL commands=0/1 executed=1 deduped=0 elapsed=23669ms tests=b0938ba84d2f head=0134eb3a897a dirty=1
  - simplify-009 FAIL exit=2
- TS 类型检查、变更用例 Ruff 通过。真实浏览器 S-01、S-03、S-06、B-02 与生产负载性能另验。
- 2026-12-27T04:33:13.772Z FAIL commands=0/1 executed=1 deduped=0 elapsed=176579ms tests=b0938ba84d2f head=0134eb3a897a dirty=1
  - simplify-009 FAIL exit=2
- 新增挂载测试首次运行中，打包后的 React act 使用 MessageChannel，Node 未退出，手动终止该夹具，20 个依赖用例报错。改用 flushSync 提交交互并等待当前事件循环完成，给驱动增加超时。
- 2026-12-27T04:52:38.429Z PASS commands=1/1 executed=1 deduped=0 elapsed=18788ms tests=b0938ba84d2f head=0134eb3a897a dirty=1
  - simplify-009 PASS exit=0
- V4 最终 109 项执行通过，零跳过。两个 Agent 的旧成功、旧失败和切换身份均未覆盖新视图，后台父任务的过期刷新未补读原子项。控制器断言覆盖查询快照、徽标独立失败、无权清行、服务端纠正分页和卸载退订。
- 真实 React 与内存路由在模拟宿主挂载，通过共享客户端的测试适配器核请求。每次进入、重试或刷新，后台列表一次，定时列表和徽标各一次。成功同页及同页大小零请求。首轮按 Agent 筛选时后台快照从 3 次减至 2 次，定时从 4 次减至 3 次。此处只统计客户端，未测数据库 IO 或真实流式会话。

## TASK-010: 统一实时、恢复与外置结果的 UTF-8 预览

- **Status**: done
- **Depends**: TASK-006
- **Source**: codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#失败与副作用矩阵
- **Scenarios**: S-01
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-007, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-004, artifact/harness-skill#RULE-008, artifact/harness-skill#RULE-010, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/tools/result_budget.py, packages/agent-core/src/muad_agent_core/tools/__init__.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tool_results.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/__init__.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/local_skill_wait.py, apps/agent-worker/src/muad_agent_worker/application/agentic/artifacts.py, apps/agent-worker/src/muad_agent_worker/application/result_repair.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, tests/agent_runtime/test_artifact_round_budget.py, tests/agent_runtime/test_context_compaction_artifacts.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_runtime/test_tool_result_history.py, tests/agent_runtime/test_local_skill_wait_foundation.py, tests/agent_core/test_tool_result_budget.py, tests/agent_worker/test_agentic_artifact_parity.py, tests/agent_worker/test_async_background_outbox.py, tests/agent_worker/test_async_background_error_delivery.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_core/test_scheduled_v2_kernel_ports.py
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
      "tests/agent_runtime/test_tool_result_history.py",
      "tests/agent_runtime/test_local_skill_wait_foundation.py::test_commit_local_skill_result_writes_canonical_tool_call_once",
      "tests/agent_runtime/test_local_skill_wait_foundation.py::test_commit_local_skill_result_validates_payload_binding_and_artifact_ref",
      "tests/agent_runtime/test_local_skill_wait_foundation.py::test_local_skill_result_preview_is_bounded_unless_provided",
      "tests/agent_core/test_tool_result_budget.py",
      "tests/agent_worker/test_agentic_artifact_parity.py",
      "tests/agent_worker/test_async_background_outbox.py",
      "tests/agent_worker/test_async_background_error_delivery.py",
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

- [x] 保留独立预期和原宿主反例，删除旧定义、转出与旧导入。
- [x] 比对两端实时与恢复的模型可见内容、错误和产物引用。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T04:12:34.263Z] started tests=7c6d119cd630

### Verification

- 在隔离快照 `0134eb3a` 上先冻结 Runtime 和 Worker 两份旧函数。原始清单未随设计留存，按已列边界重建空串、ASCII、中文、表情、混排五类文本与首尾各 −1～16 字节的 1,620 组输入，另加 12 组编码异常、零尾、恢复与 1 KiB～4 MiB 输入。独立按完整字符累加字节，核对两端旧函数与 Core，1,455 组输出、175 组负预算异常及 2 组编码异常逐项一致。见 `010-baseline.json`、`010-candidate.json`。
- 7 处生产调用统一使用 Core，两个旧模块不再导出预览。补入原清单遗漏的 Worker 终态修复及其回归，追加实时外置、跨 Run 重建和本地 Skill 预览用例。Runtime 原有中文、ASCII 与零预算场景保留输入，改为完整字符串断言，Worker 的实时回退与恢复共用一份独立预期。
- 离线对照以真实临时文件和 Worker 回执替身核对四组外置与内联结果，含正文带 `error` 的成功结果和结构化失败。两端引用与恢复消息逐字相同，原文和成败保留。Worker 预览回退与有引用两种投影均可重建，错误长度和校验值被拒绝。8 份生产文件的其他函数在归一化导入名后语法树一致。见 `010-hosts.json`。
- S-01 真实浏览器流程仍由 WebChat 与 Runtime 维护者人工验收。整链路负载及部署回退尚未验证。
- 2026-12-27T04:27:51.677Z PASS commands=1/1 executed=1 deduped=0 elapsed=25703ms tests=1b2868a3f3bd head=0134eb3a897a dirty=1 tests-changed
  - simplify-010 PASS exit=0
- 声明测试通过 145/145，零跳过。真实 PostgreSQL 验证 Runtime 内联与外置结果跨 Run 重建、提交异常、Worker 发件箱修复。首次启动后增加覆盖，原 7 份测试全部保留，故 `tests_changed=true`。测试时工作树含本批改动，`dirty=true`。Ruff、8 份生产文件的 mypy、改动函数行数及差异检查通过。
- 纯函数 6 档输入各交替 12 轮，旧两端与 Core 字节码、常量和引用一致。各档 Python 分配峰值一致，未观测到文件、网络或系统 IO 审计事件。4 MiB 输入每次 CPU 中位数依次为 1.086、1.091、1.076 ms。8 KiB 时 Core 较旧 Runtime 高约 0.4%，64 KiB 时较旧 Worker 高约 0.2%，仅凭这些样本无法判定性能零回退。原始数据见 `010-bench.json`。
- 源码副本反向及正向应用补丁后，12 个文件与各自版本逐字一致。生产净减 15 行，测试净增 4 行，物理净减 11 行。保守剔除三处导入换行的 7 行，计净减 4 行。见 `010-diff.json`。

## TASK-011: 统一主模型与 Worker 摘要的数值参数读取

- **Status**: done
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#失败与副作用矩阵
- **Scenarios**: S-01
- **Spec-Refs**: arch/harness-arch#RULE-001, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-004, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/model/provider.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/model.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_core/test_scheduled_v2_kernel_ports.py, tests/agent_core/test_openai_provider.py, tests/agent_worker/test_scheduled_v2_agentic_summary.py, tests/agent_runtime/test_summary_model_resolution.py, tests/agent_runtime/test_context_compaction_config.py, tests/kernel_adapter_contract.py, tests/agent_runtime/test_runner_executor.py, tests/agent_runtime/test_capacity_webchat_background_pool.py, tests/agent_worker/test_agentic_runner_cancel.py, tests/agent_worker/test_task_model_renew.py, tests/agent_worker/test_scheduled_v2_agentic_credential_revision.py, tests/agent_worker/test_agentic_denied_result.py, tests/agent_worker/test_scheduled_agent_turn.py, tests/agent_worker/test_agentic_mcp_budget.py, tests/agent_worker/test_agentic_mcp_parity.py, tests/agent_worker/test_task_event_group_boundaries.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_agentic_artifact_parity.py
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
      "tests/agent_runtime/test_context_compaction_config.py",
      "tests/agent_runtime/test_runner_executor.py",
      "tests/agent_runtime/test_capacity_webchat_background_pool.py",
      "tests/agent_worker/test_agentic_runner_cancel.py",
      "tests/agent_worker/test_task_model_renew.py",
      "tests/agent_worker/test_scheduled_v2_agentic_credential_revision.py",
      "tests/agent_worker/test_agentic_denied_result.py",
      "tests/agent_worker/test_scheduled_agent_turn.py",
      "tests/agent_worker/test_agentic_mcp_budget.py",
      "tests/agent_worker/test_agentic_mcp_parity.py",
      "tests/agent_worker/test_task_event_group_boundaries.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_agentic_artifact_parity.py"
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

- [x] 逐一迁移三个消费位置和测试，清理私有副本。
- [x] 验证异常输入不产生额外预占、网络请求或数据库访问。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T04:57:29.956Z] started tests=c3b4a1dbf2f2

### Verification

- G02 在两个主请求与 Worker 摘要共用 Core 函数。Runtime 池化摘要仍单独要求正整数预算。原始 params 是独立的参数映射，主请求字段读成 None 时供应商仍可能透传原值。保持这一既有请求行为，本项不增加供应商过滤。
- Worker 拆分执行、平台与工具装配、请求和结果收尾。同一次执行复用冻结模型和压缩配置，挂起端口由工具与内核共用。Runtime 单次装配只读一次执行默认值。未改重试、预占、派发、结算和持久化逻辑。
- 以 31792f39 为局部基线。011-before.json、011-after.json 的 11 组参数与取消、预算超限、挂起恢复、未知工具共 15 组对照一致。隔离 PG 的 Worker 单轮均 6 次读取、4 次写入、2 次提交、2 次回滚，预占和结算各一次。取消时 2 次读取且无预占。挂起后恢复仅提交一次工具。模型、容量、凭据和操作端使用记录型替身，统计排除造数和断言。
- 011-http.json 的 27 对回环 HTTP 请求体摘要、请求数及结果一致。Runtime、Worker 主模型与 Worker 摘要各覆盖 8 组参数和一次 503。503 各只请求一次，Worker 结算 UNKNOWN，摘要未写入且覆盖范围不推进，原始历史保持，仍按冻结预算裁剪。
- 011-assembly.json 在同一进程对改前与候选交替采样 12 对。每次装配 CPU 中位数以微秒计，Runtime 冻结默认值 2.711 → 2.673，缺省 11.824 → 7.533，Worker 启动 84.117 → 83.034，带产物端口恢复 167.046 → 163.763。此项仅测本地装配，不含数据库、模型执行和网络。011-lengths.json 记录变更函数长度。
- 两次非交替功能探针相隔约 19 分钟，各 11 个正常样本的墙钟均值 13.95 → 15.07 毫秒，CPU 均值 6.28 → 6.90 毫秒。另在同一隔离 PG 交替复核 24 对窗口，见 011-paired-db.json。各版 264 次全部成功，SQL 和事务计数逐次相同。墙钟均值 18.31 → 18.25 毫秒，P95 为 24.08 → 24.00 毫秒，P99 为 31.09 → 27.48 毫秒。CPU 均值 9.87 → 9.68 毫秒，CPU P95 为 12.85 → 13.00 毫秒。原均值升幅未复现，但墙钟和 CPU 配对均值变化的 95% 重采样区间分别为 −6.52%～+6.35% 和 −9.31%～+5.64%，不能据此排除回退或认定整版性能达标。
- 声明测试保留原 6 个文件，新增 Runtime 恢复与后台模型池、Worker 租约、取消、事件、异步恢复、定时任务、工具与摘要降级等 12 个文件。task finish 收集与执行均为 295，失败、错误、跳过均为零。Ruff 和 4 个生产文件的严格类型检查通过。生产代码物理净减 56 行，测试净增 46 行，合计物理净减 10 行。格式与注释按整版口径另核。
- S-01 真实浏览器及全链路并发、逻辑块、物理 IO、WAL、锁等待由整体阶段另验。
- 2026-12-27T05:26:55.582Z PASS commands=1/1 executed=1 deduped=0 elapsed=106747ms tests=90ac1d92ef94 head=31792f3901d1 dirty=1 tests-changed
  - simplify-011 PASS exit=0

## TASK-012: 统一平台会话报告中明确失败的平台识别

- **Status**: done
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#33-架构与依赖
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-001, platform/harness-project-platform#RULE-001, platform/harness-project-platform#RULE-002, platform/harness-project-platform#RULE-003, secret/harness-secret#RULE-001, secret/harness-secret#RULE-002, secret/harness-secret#RULE-003, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001
- **Paths**: tests/acceptance/user_skill_sandbox/session_support.py, tests/acceptance/user_skill_sandbox/test_s_03.py, tests/acceptance/user_skill_sandbox/test_legacy_skills.py, tests/acceptance/user_skill_sandbox/test_session_manager.py, tests/platform_sdk/test_platform_sdk_imports.py, tests/platform_sdk/test_skill_bridge.py, tests/agent_core/test_failure_hints.py, tests/agent_core/test_tool_contract.py, tests/agent_runtime/test_skill_failure_envelope_contract.py, packages/platform-sdk/src/muad_platform_sdk/skill_access.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/platform_sdk/test_platform_session_report.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_core/test_scheduled_v2_kernel_ports.py, tests/sdk/test_runtime_platform_session.py, tests/agent_worker/test_workspace_assembly.py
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
      "tests/acceptance/user_skill_sandbox/test_s_03.py",
      "tests/acceptance/user_skill_sandbox/test_legacy_skills.py",
      "tests/acceptance/user_skill_sandbox/test_session_manager.py",
      "tests/platform_sdk/test_platform_sdk_imports.py",
      "tests/platform_sdk/test_skill_bridge.py",
      "tests/agent_core/test_failure_hints.py",
      "tests/agent_core/test_tool_contract.py",
      "tests/agent_runtime/test_skill_failure_envelope_contract.py",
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

- [x] 删除两处同义解析并核实独立导入。
- [x] 保留 SDK 纯规则和宿主行为两层测试，确认不会扩大访问授权。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T05:11:28.069Z] started tests=716899a8d7a2

### Verification

- 接受 start 指明的本需求前序变更。同一份 SDK 纯函数读取既有报告，逐项比对两端原函数的 80 组输入。仅接受明确布尔假和非空字符串，按首次出现去重。宿主仍各自构造工具错误和已有报告，未知项不变更授权。独立无开发依赖的 SDK 安装、依赖检查和隔离导入均通过。
- 将旧夹具启动后只改 Console 租户的操作移除。原有 Redis 会话管理器、平台与工具改为从创建时使用同一个隔离测试租户，按平台与租户索引核退出清理，回收失败时也关闭客户端和监听器。Worker 三处真实会话装配共用。Runtime 校验当前目录仍沿用两条入口原来的校验顺序。
- Ruff、受影响生产代码及独立报告、Worker 装配和会话夹具的严格类型检查通过。声明测试覆盖 SDK 投影、两宿主实际授权与拒绝、技术细节、主文案、事件、历史 Skill 和集成入口。

- [两宿主与 SDK 交替计时](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.012-sessions.json) 从 32 至 1,024 条按倍增重放，每轮 65,536 条。每条 CPU 中位数区间 Runtime 97.3–110.0 ns、Worker 96.8–109.2 ns、SDK 94.5–108.8 ns。个别短列表有微小波动，报告解析无新增凭据或数据库读取。
- 2026-12-27T05:28:52.898Z PASS commands=1/1 executed=1 deduped=0 elapsed=39839ms tests=2813073d2a42 head=b69a5b2a5b89 dirty=1 tests-changed
  - simplify-012 PASS exit=0
## TASK-013: 用两次有序写入减少工作区获取和配额查询

- **Status**: done
- **Depends**: TASK-003
- **Source**: codebase-simplification.backend.design.md#p0-修复与降-io-边界, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.backend.design.md#35-数据设计, codebase-simplification.backend.design.md#42-发布与回滚
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-014, persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, artifact/harness-skill#RULE-018, artifact/harness-skill#RULE-021, time/harness-time#RULE-002, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/workspace_sql.py, tests/contracts/test_workspace_simplification_contract.py, packages/agent-core/src/muad_agent_core/sandbox/workspace.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/workspace_store.py, apps/agent-worker/src/muad_agent_worker/infrastructure/workspace_store.py, apps/agent-worker/src/muad_agent_worker/worker/assembly.py, apps/agent-worker/src/muad_agent_worker/worker/workspace_maintenance.py, tests/agent_runtime/test_workspace_lifecycle_transactions.py, tests/agent_runtime/test_workspace_maintenance.py, tests/agent_core/test_shared_workspace_data.py, tests/agent_worker/test_worker_maintenance.py, tests/agent_worker/test_task_executor.py, tests/agent_worker/test_worker_lifecycle.py, tests/agent_worker/test_workspace_assembly.py, tests/acceptance/user_skill_sandbox/test_workspace_store.py, tests/acceptance/user_skill_sandbox/test_e_06.py, tests/acceptance/user_skill_sandbox/test_workspace_cleanup.py, tests/acceptance/user_skill_sandbox/test_workspace_cleanup_dialogue.py, tests/capacity/driver.py, tests/capacity/profile.py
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
      "tests/contracts/test_workspace_simplification_contract.py",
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

- [x] 分别对照持权修复版与初始基线，核锁、重扫、WAL 和维护成本。
- **未通过**　积压组的逻辑块两对均降，但吞吐下降，固定到达组每秒压力上升。保留持权约束，暂缓发布。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T04:02:14.806Z] started tests=b3d8d0cfb510

### Verification

- 两宿主共享 Core 中的绑定、版本及 SQL 投影，事务与 ORM 各自管理。改用双会话阻塞、清理抢先、同执行续租、配额拒绝回滚和跨租户、用户、软删行隔离断言。精确计数覆盖正常、豁免和无配额。Ruff 与三个生产模块的 mypy 检查通过。
- T6 存储级以 C、仅修持权、再改获取、再改获取、仅修持权、C 顺序各开独立 PG 库。每宿主、版本、场景 60 次，含新建、变化和拒绝。见 [逐次计数](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.013-pg.json) 和 [汇总](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.013-pg.csv)。Worker 普通获取 7→7→3 条，豁免 5→5→2 条。正常获取连同结算的共享块 43→44→37，P95 为 9.51→10.29→6.22 ms，WAL 1,241→1,295→1,295 字节。Runtime 普通 5→5→3 条，豁免 4→4→2 条，用量变化组共享块 64→76.32→64.22。锁与写入成本照实计入。
- 此处计数为真实短事务中的业务语句，存储级块数按目标库语句统计。[四副本 Guard 与 Acquire 对照](../../../../../.data/acceptance/codebase-simplification/archived-test-reports/codebase-simplification.013-comparison.md)含冲突重扫和维护成本。四轮 1,792/1,792 通过业务对账，积压块/成功 1,222.52 → 1,195.24。吞吐 0.5407 → 0.5302，固定到达每秒块 686.34 → 703.08，性能未通过。持权与获取改动分别保留可回退快照，不能在旧持有者活跃时切换。
- 2026-12-27T04:28:53.419Z PASS commands=2/2 executed=2 deduped=0 elapsed=30724ms tests=ce2399bee91d head=9efb68ed82fd dirty=1 tests-changed
  - simplify-013-1 PASS exit=0
  - simplify-013-2 PASS exit=0

- 两组 task finish 分别执行 77 和 18 项，含真实 PG、两端宿主和沙箱验收，无失败或跳过。增加原契约检查并替换已失效的私有方法名断言，保留 Shell 检查。生产净减 219 行，测试净增 73 行。

## TASK-014: 对新建与续跑的暂存附件批量核属并保留首错

- **Status**: done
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

FEAT-07 · F10。在原核属点以参数化有序查询一次取 PG 语句时间和同租户未删除登记。逐项按输入顺序判缺失、用户及入口、过期，保持发布顺序、锁后查重和逐件 flush。

- **Invariants / Failure cases**　INV-02、INV-04、INV-06，M13、M14，R2、R3。用户和入口不参与当前登记筛选。递归仅以上一件是否通过决定继续读取，保留违规件供应用判错。保留空消息、重复和数量门禁次序。重放命中或无暂存件零校验读取，续跑锁内遇胜者停止发布。
- **Verification**　T7 覆盖 0、1、多件和上限，混合越权、缺失与过期并交换首末位置。分别插入两处清理，验证软删先可见、源丢失、校验或目标冲突、硬链接故障对应 COMMON_NOT_FOUND、UPLOAD_EXPIRED、COMMON_CONFLICT、COMMON_INTERNAL_ERROR。核有效引用与宽限。
- **Non-goals / Compatibility**　不改提交核实、指纹、清理、标题和入口授权，不预过滤越权项，不调整逐件写事务。

### Checklist

- [x] 单独比较取时与批读两条 SQL 后，将同一 PG 语句起点的时间随有序查询传递，成功 N 件从 1+N 降至 1 条。核首错访问块、文件读写、连接释放时点及提交异常。
- [x] 同键重放、重复取消、两种清理交错、活跃引用和宽限均核对最终业务行及文件。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T04:12:46.888Z] started tests=3a7d927e659b

### Verification

- 隔离 PG 两万条登记。对照原逐项读取、直接集合读取、首件单读后批读尾部以及有序递归。20 件首件缺失访问块分别为 2、59、2、2，第 2 件缺失为 5、59、59、5。保留按序停止的查询并在应用层逐项核权。单独取时版首件越权有尾延迟上浮，改用同一条语句的时间，未合并写入或改变锁。
- 真实本地 HTTP、PG 与文件盘，定义及模型采用测试夹具。新建及续跑的 28 组正常和错误输入、续跑同键并发、17 组清理与发布和提交故障分别运行原版、候选、原版。无暂存和已命中重放均零校验，锁内发现胜者只发布一批。文件、业务行、事件、逐件 flush、设置解析次数一致。
- 前后两轮交换执行顺序，每侧每例 640 次，单进程核属含连接借还。20 件 P50/P95/P99 从 5591/7263/9281 降到 1110/1500/2297 微秒，PG 逻辑块同为 60，未观察到块数下降。单件 P99 初测 2072 → 2096 微秒，追加每侧 5120 次为 2454 → 1934 微秒，合并全部样本为 2404 → 1952 微秒。
- 以核属语句的单一快照为界，不再有逐次查询间的新快照。已软删返回 COMMON_NOT_FOUND，读后清理丢源返回 UPLOAD_EXPIRED。未将单进程采样当作生产多副本、物理盘、实例 WAL 或锁等待达标证明。S-01 仍待人工验收。
- 声明测试执行 98 项，全部通过，无跳过。Ruff、生产源码严格 mypy 与 git diff --check 通过。复用 Runtime 上传测试的设置、暂存写入、登记读取、不可变字段和过期夹具。原逐件核属用例转到共用受理入口验证，保留跨租户、用户、入口与软删判断并检查首错后不加载其余登记。
- 2026-12-27T04:51:45.023Z PASS commands=1/1 executed=1 deduped=0 elapsed=42237ms tests=3a7d927e659b head=0134eb3a897a dirty=1
  - simplify-014 PASS exit=0

## TASK-015: 仅在可证明为空时省去导出子查询和保存点

- **Status**: done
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

- [x] 逐项对照省一次 _read 及对应保存点，核实际 SQL、行数、访问块和字节数。
- [x] 非空和失败组无额外查询，撤回短路后保留来源截断修复。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T03:52:42.754Z] started tests=68d60d28c2bb

### Verification

- T9 声明测试 53/53 通过，跳过 0。Ruff、仓储 mypy、差异空白与变更函数行数检查通过。生产净减 88 行，测试净增 73 行。
- 在独立迁移的 PostgreSQL 15.18 上对照 735152c6。RUN 和 TASK 共用任务树、事件计数、操作发件箱和局部告警处理。沿用只读可重复读快照，各导出段和计数的静态查询在模块加载时构造一次，参数仍逐次绑定。两个父段主键均为非空 UUID，注入缺失标识时仍查子段，非法 UUID 继续显式失败。
- 14 组原版、候选和回退逐句核对。保留的查询顺序、绑定值、返回行及记录文本字节一致。84 次真实 HTTP 获取 JSON 与 ZIP，仅归一化生成时间和快照时间，报告、摘要、CSV 与五个响应头一致。主线 1,001 条再裁到 80，遗漏 921，来源另计至少 1，回退仍保留 TASK-005 修复。
- 空 RUN 与 TASK 分别从 18、16 次读取降至 16、14 次，保存点和释放各少 2 次。仅一个确空时各少 1 次。非空、树截断、父段失败和缺失标识无多余读取。12 组每版各 120 次仓储采样，空 RUN 逻辑块 30→29，空 TASK 78→77。单独省子事件时 30→30，单独省发件箱时 81→80。原始探针与成品数据见 015-export、015-repeat、015-final，异常提交窗口保留并重采整组。
- 候选各组本进程单位 CPU 下降，但非空 TASK 中位时延 8.510→8.633 ms，部分组 P95、P99 上升。仅核本机独立仓储与执行计划，未测生产副本和物理卷，不能判定零回退。
- 2026-12-27T04:06:30.163Z PASS commands=1/1 executed=1 deduped=0 elapsed=17815ms tests=68d60d28c2bb head=735152c6d10a dirty=1
  - simplify-015 PASS exit=0
## TASK-016: 共用延迟累计桶及预计算后缀，逐桶核对两宿主

- **Status**: done
- **Depends**: TASK-006
- **Source**: codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_scheduled_v2_task_capacity.py, tests/agent_runtime/test_capacity_webchat_provider_pool.py, tests/agent_runtime/test_capacity_webchat_pool_allocator.py, tests/agent_runtime/test_model_capacity_reserve_settle.py, tests/agent_runtime/test_model_control_service.py, tests/agent_runtime/test_model_control_cluster.py, tests/gateway/test_capacity_webchat_gateway_wiring.py, tests/architecture/test_capacity_webchat_worker_console_metrics.py, tests/architecture/test_multi_worker_state.py, apps/im-gateway/src/muad_im_gateway/infrastructure/http_clients.py, packages/api-kit/src/muad_api/metrics.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/db_timing.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/event_batcher.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/model_allocator.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/event_port.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, tests/agent_worker/test_scheduled_v2_observability_metrics.py, tests/agent_runtime/test_runtime_metrics.py, tests/agent_runtime/test_runtime_capacity_metrics.py, tests/agent_runtime/test_runtime_diagnostics.py, tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py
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
      "tests/agent_runtime/test_scheduled_v2_task_capacity.py",
      "tests/agent_runtime/test_capacity_webchat_provider_pool.py",
      "tests/agent_runtime/test_capacity_webchat_pool_allocator.py",
      "tests/agent_runtime/test_model_capacity_reserve_settle.py",
      "tests/agent_runtime/test_model_control_service.py",
      "tests/agent_runtime/test_model_control_cluster.py",
      "tests/gateway/test_capacity_webchat_gateway_wiring.py",
      "tests/architecture/test_capacity_webchat_worker_console_metrics.py",
      "tests/architecture/test_multi_worker_state.py",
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

FEAT-03 · G18、G19。api-kit 在模块初始化时预计算固定边界的不可变后缀表，沿用 inc_counter。复用 C 版 api-kit 的 record_duration，只消除 Worker 的重复分桶。Runtime 保留负值和非有限值拒计及诊断，Worker 保留 max 与浮点转换顺序。每个样本对全部命中桶各加一，再记总和与次数。

- **Invariants / Failure cases**　INV-03，M04。保留负值处理、含边界、微秒至秒命名、标签副本、各自目录和进程 Registry。记录中断不回补整个样本，计量故障不得阻塞业务。
- **Verification**　T2 用独立字面预期重放边界前、等、后、超界及零流量。对照多进程渲染，分别在 db_timing 和 main 实际使用处注入异常。复测真实 Registry 单次 CPU 与业务性能。
- **Non-goals / Compatibility**　不合并指标目录和标签，不把离线加速比例折算成端到端或数据库收益。

### Checklist

- [x] 核对共享分桶只剩一份，验证不同宿主的输入处理、启动和隔离输出。
- [x] 保留逐桶差异、故障分类和交替测量原始样本。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T05:06:12.606Z] started tests=5dae03a8e54a

### Verification

- 接受 start 提示中同一需求已集成的 003 至 017 相关改动。Worker 调用现有 api-kit 的 record_duration，去掉第二份边界和格式化规则。固定后缀只在模块加载时计算。Runtime、Worker 保持原拒计或下限策略，Gateway 原有调用一并回归。
- 原样本及合并后各宿主的 15 个桶上下邻值、边界、零、负值、超界及非有限值共 51 例，逐个比对真实 Registry 输出、零流量目录。预期表用独立字面值。DB 连接计时与主循环记录失败继续在实际引用处注入。业务延迟单列到整版对照。
- 同批复核 C 版触及的 ModelControlService.reserve。显式目标的查询与核验放入同一函数，保留任务授权在前、原会话、行锁与 Redis 时序。分配器已传入冻结的 MemberRef，成员列表在查询前取元组快照。补错凭据、版本变化均不留授权证据的检查。集群初始化、密钥轮换后的资源及审计各自验证。

- 两个独立进程聚合后的渲染逐行一致。[逐桶输出及 CPU 原始样本](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.016-metrics.json) 每轮计 6,300 条，交换先后各测 12 轮。单次 CPU 中位数 Runtime 5,578 → 4,754 ns，Worker 5,555 → 4,755 ns。改动没有数据库访问，整版吞吐与延迟另测。
- 2026-12-27T05:28:12.840Z FAIL commands=0/1 executed=1 deduped=0 elapsed=77067ms tests=5e6a389aa018 head=b69a5b2a5b89 dirty=1 tests-changed
  - simplify-016 FAIL exit=2

- 初轮 152/153，B-298 仍在终态流程入口查找打点。对照 b69a5b2a 与候选，二者都从该入口调用一次 _publish_settlement，由后者分别上报失败码与成功状态。断言改为同时核对调用次数、两种状态来源和 UNKNOWN 的独立打点。没有改动结算路径。
- 2026-12-27T05:30:41.300Z PASS commands=1/1 executed=1 deduped=0 elapsed=83105ms tests=5e6a389aa018 head=b69a5b2a5b89 dirty=1 tests-changed
  - simplify-016 PASS exit=0
## TASK-017: 统一 Redis 种子文本拆分并保留各端连接归属

- **Status**: done
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#36-函数与调用契约, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#33-架构与依赖
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-014, secret/harness-secret#RULE-005, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_model_control_cleanup_capacity.py, tests/agent_runtime/test_model_control_lua.py, tests/agent_runtime/test_model_control_cluster.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_store.py, tests/agent_runtime/test_model_control_reserve_drain_concurrency.py, tests/console_channel/test_artifact_fetch.py, apps/console-platform/backend/src/muad_console_platform/application/artifact_fetch_tokens.py, tests/agent_runtime/test_memory_redesign_supervisor.py, tests/agent_worker/test_capacity_webchat_worker_slots.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py, tests/gateway/test_readyz.py, tests/architecture/test_learning_wiring_inventory.py, tests/architecture/test_scheduled_v2_lifecycle_wiring.py, tests/console_platform/model_control_drain_support.py, tests/im_connector/test_runtime_inbound.py, tests/console_platform/test_capacity_webchat_quota_groups.py, tests/console_platform/test_capacity_webchat_credential_service.py, tests/console_platform/test_capacity_webchat_credential_api.py, tests/console_platform/test_model_control_drain_concurrency.py, tests/console_platform/test_platform_session_invalidation.py, tests/console_platform/test_auth_cache_invalidation.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_import_direction.py, tests/gateway/test_capacity_webchat_gateway_wiring.py, tests/agent_runtime/test_capacity_webchat_runtime_wiring.py, tests/agent_worker/test_capacity_webchat_worker_wiring.py, tests/agent_worker/test_worker_lifecycle.py, packages/common/src/muad_common/__init__.py, packages/common/src/muad_common/redis_client.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/im-gateway/src/muad_im_gateway/main.py, apps/im-connector/src/muad_im_connector/main.py, apps/console-platform/backend/src/muad_console_platform/main.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/notification_publisher.py, apps/agent-runtime/src/muad_agent_runtime/application/event_tail_hub.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/console-platform/backend/src/muad_console_platform/api/deps.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/model_control_drain_reader.py, packages/platform-sdk/src/muad_platform_sdk/configured_egress.py, packages/platform-sdk/src/muad_platform_sdk/skill_access.py, tests/console_platform/conftest.py, tests/common/test_redis_client.py, tests/architecture/test_redis_client_construction.py, tests/agent_runtime/test_notification_publisher.py, tests/sdk/test_configured_egress.py, tests/platform_sdk/test_skill_bridge.py, tests/console_platform/test_capacity_webchat_console_wiring.py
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
      "tests/agent_runtime/test_model_control_cleanup_capacity.py",
      "tests/agent_runtime/test_model_control_lua.py",
      "tests/agent_runtime/test_model_control_cluster.py",
      "tests/agent_runtime/test_model_control_reserve_drain_concurrency.py",
      "tests/console_channel/test_artifact_fetch.py",
      "tests/agent_runtime/test_memory_redesign_supervisor.py",
      "tests/agent_worker/test_capacity_webchat_worker_slots.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_slots.py",
      "tests/gateway/test_readyz.py",
      "tests/architecture/test_learning_wiring_inventory.py",
      "tests/architecture/test_scheduled_v2_lifecycle_wiring.py",
      "tests/im_connector/test_runtime_inbound.py",
      "tests/console_platform/test_capacity_webchat_quota_groups.py",
      "tests/console_platform/test_capacity_webchat_credential_service.py",
      "tests/console_platform/test_capacity_webchat_credential_api.py",
      "tests/console_platform/test_model_control_drain_concurrency.py",
      "tests/console_platform/test_platform_session_invalidation.py",
      "tests/console_platform/test_auth_cache_invalidation.py",
      "tests/architecture/test_im_gateway_boundaries.py",
      "tests/architecture/test_import_direction.py",
      "tests/gateway/test_capacity_webchat_gateway_wiring.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_wiring.py",
      "tests/agent_worker/test_capacity_webchat_worker_wiring.py",
      "tests/agent_worker/test_worker_lifecycle.py",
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

- [x] 逐项核对生产和测试装配，清理重复拆分。
- [x] 验证五服务和 SDK 退出无残留，连接与网络开销不升。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T04:30:30.817Z] started tests=bbf3b2109d26

### Verification

- 五个装配入口、发布、尾窗、模型控制、SDK 与 Console 连接夹具使用同一文本拆分。主节点、去重与非法地址仍归原解析器。模型控制按原始文本与当前事件循环隔离，限流池同预算，退出只回收本循环自建客户端。集群测试中有一处仅滤空且保留空白的独立输入未套用。
- 对照第一需求 C 和本项，单机与集群各按 C、候选、候选、C，4 份样本/进程。五服务与 SDK 的真实 Redis 适配器，每份 8 条在用连接。单机 8 次建立、32 次写入、1184 字节，集群含发现 14、49、1936，两版逐次相同。两端各 64 次缓存复用未出网。受测适配器退出后存活连接从 2 降至 0，C 由探针补清。详见 017-redis.json，仅计客户端发出的 Redis 数据，不替代完整进程或外部渠道验收。
- 新增监听器、选主、注册表、通道适配器、拓扑、诊断参数等故障测试，验证已建资源回收及借入池存活。Ruff 与受影响生产文件严格类型检查通过。仓库排除的测试目录另作严格检查，旧用例存量告警与本项分列。
- 2026-12-27T04:54:49.662Z FAIL commands=0/1 executed=1 deduped=0 elapsed=103353ms tests=4e5e58ec82f4 head=e90d6d6cef04 dirty=1 tests-changed
  - simplify-017 FAIL exit=2

- 首次组合声明测试 326/327。探针预算失败用例退出时把同一进程原有的会话存储清空，使后续 CHAT 换票返回 500。补上原对象身份断言，并在正常退出与启动失败时恢复原有配置和会话。重跑保留原组合顺序。
- 2026-12-27T04:58:06.712Z PASS commands=1/1 executed=1 deduped=0 elapsed=106460ms tests=4e5e58ec82f4 head=e90d6d6cef04 dirty=1 tests-changed
  - simplify-017 PASS exit=0
## TASK-018: 按两种取码规则复用 HTTP 响应处理

- **Status**: done
- **Depends**: TASK-007
- **Source**: codebase-simplification.backend.design.md#设置客户端与响应, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#33-架构与依赖
- **Scenarios**: E-04, B-05
- **Spec-Refs**: arch/harness-arch#RULE-001, api/harness-api#RULE-api-001, secret/harness-secret#RULE-002, secret/harness-secret#RULE-003, logging/harness-log#RULE-log-001, im/harness-im#RULE-012, test/harness-test#RULE-test-001
- **Paths**: tests/platform_sdk/test_platform_sdk_imports.py, tests/gateway/test_scheduled_v2_artifact_download.py, tests/gateway/test_scheduled_v2_task_center.py, tests/gateway/test_gateway_console_client.py, tests/agent_runtime/test_console_export_client.py, tests/gateway/test_msswweb_cached_resolution.py, tests/gateway/test_msswweb_chat_auth.py, tests/gateway/test_msswweb_surface.py, packages/api-kit/src/muad_api/**, packages/api-kit/pyproject.toml, apps/agent-runtime/pyproject.toml, uv.lock, apps/agent-runtime/src/muad_agent_runtime/infrastructure/console_client.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/platform_settings_client.py, apps/agent-worker/src/muad_agent_worker/infrastructure/platform_settings_client.py, apps/im-gateway/src/muad_im_gateway/infrastructure/platform_settings_client.py, apps/im-gateway/src/muad_im_gateway/application/envelope.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/application/console_client.py, apps/im-gateway/src/muad_im_gateway/application/worker_client.py, apps/console-platform/backend/src/muad_console_platform/application/model_control_admin_service.py, apps/console-platform/backend/src/muad_console_platform/application/model_probe_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/runtime_learning_client.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/runtime_memory_client.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/worker_client.py, packages/platform-sdk/src/muad_platform_sdk/egress_client.py, tests/agent_runtime/test_platform_settings_source.py, tests/agent_runtime/test_console_client.py, tests/platform_sdk/test_skill_bridge.py, tests/console_tasks/test_worker_client.py, tests/gateway/test_runtime_client.py, tests/agent_worker/test_task_defaults_from_settings.py, tests/gateway/test_progress_settings.py, tests/gateway/test_english_reply_policy.py, tests/sdk/test_runtime_platform_session.py, tests/console_platform/test_memory_client.py, tests/console_platform/test_learning_degradation.py, tests/console_platform/test_model_control_admin_audit.py, tests/console_platform/test_capacity_webchat_console_probe.py, tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_channel_neutrality.py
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
      "tests/platform_sdk/test_platform_sdk_imports.py",
      "tests/gateway/test_scheduled_v2_artifact_download.py",
      "tests/gateway/test_scheduled_v2_task_center.py",
      "tests/gateway/test_gateway_console_client.py",
      "tests/agent_runtime/test_console_export_client.py",
      "tests/gateway/test_msswweb_cached_resolution.py",
      "tests/gateway/test_msswweb_chat_auth.py",
      "tests/gateway/test_msswweb_surface.py",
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

覆盖 MSSWWEB 身份、公开错误码、入口权限与历史读取。不得引入另一套错误解析。

- **Invariants / Failure cases**　INV-02、INV-03，M02、M04，R1。Gateway 流错误先 aread，保留 data、msg 与 require_data 校验。SDK 先解码，503 坏 JSON 仍抛 JSONDecodeError。状态映射、异常链及本地化归原调用方。
- **Verification**　T3 分别喂仅内层、仅顶层、冲突、无效内层、全无效及非字典，对照 INNER、OUTER 与 COMMON_INTERNAL_ERROR。另测坏 JSON、断流和脱敏。T11 验证 SDK 与 api-kit 导入方向。
- **Non-goals / Compatibility**　不替换其他同名解码函数，不吞流异常，不重写全局错误协议或重复读响应。

### Checklist

- [x] 逐处记录原解析顺序和新取码结果，删旧定义及转出。
- [x] 核未新增读取、请求或重试，独立安装通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T04:57:42.344Z] started tests=5236a3953e96

### Verification

- 从合入 TASK-007 后的实际定义逐项抽取并复核。Runtime 的 Console 客户端、Worker 设置、Gateway 三份规则都先读内层。Console 五处与 SDK 出站解析仅读顶层。每个原定义对照 29 组载荷，包含内外冲突、空白、布尔和非字典。八处已读响应与一个流读取后的解析片段各对照 8 种响应，原值与异常策略保留。映射见 018-map.json。
- 公共逻辑放在 muad_api.response，旧函数和转出已移除。逐文件核对 HTTP 请求、流读取及解码调用点。SDK 仍先解码，Gateway 仍先读流。新增坏 JSON、断流、日志、嵌套冲突和请求次数用例，并补齐导出、Gateway 和包导入验证。
- api-kit、Runtime 直接声明仓内已用的 httpx，锁文件只变动两组依赖声明。api-kit、Runtime、Worker、平台 SDK、Console 和 Gateway 分别在六个无开发依赖的独立环境中安装，依赖检查、隔离导入与取码断言均通过。Ruff 和 15 个生产文件的严格类型检查通过。仓外真实渠道另待 B-05。
- 2026-12-27T05:22:25.326Z PASS commands=1/1 executed=1 deduped=0 elapsed=81448ms tests=d8d71298bc9a head=31792f3901d1 dirty=1 tests-changed
  - simplify-018 PASS exit=0
## TASK-019: 合并四身份设置 GET 客户端并切换全部消费点

- **Status**: done
- **Depends**: TASK-018
- **Source**: codebase-simplification.backend.design.md#设置客户端与响应, codebase-simplification.backend.design.md#33-架构与依赖, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#41-部署架构, codebase-simplification.backend.design.md#53-未决问题
- **Scenarios**: E-04, B-05
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-002, auth/harness-auth#RULE-005, api/harness-api#RULE-api-001, secret/harness-secret#RULE-002, secret/harness-secret#RULE-003, worker/harness-worker#RULE-012, logging/harness-log#RULE-log-001, im/harness-im#RULE-012, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/pyproject.toml, apps/im-gateway/pyproject.toml, tests/console_internal/test_admission_materials_api.py, tests/console_platform/test_external_assertion.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/console-platform/backend/src/muad_console_platform/api/internal_runtime.py, apps/console-platform/backend/src/muad_console_platform/metrics.py, apps/im-gateway/src/muad_im_gateway/metrics.py, tests/agent_runtime/settings_source.py, tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py, tests/architecture/test_capacity_webchat_worker_console_metrics.py, tests/capacity/test_capacity_webchat_load_driver.py, tests/capacity/worker_load.py, tests/console_platform/test_execution_export_api.py, tests/console_platform/test_memory_client.py, tests/console_platform/test_user_memory_write_commands.py, tests/console_platform/test_user_side_relations.py, tests/message_delivery/test_baseline.py, tests/gateway/test_msswweb_cached_resolution.py, tests/gateway/test_msswweb_chat_auth.py, tests/gateway/test_msswweb_surface.py, tests/acceptance/msswweb/test_auth_surface.py, tests/acceptance/msswweb/test_conversation_boundaries.py, tests/acceptance/msswweb/test_cross_user_isolation.py, tests/acceptance/msswweb/test_full_conversation.py, tests/acceptance/msswweb/test_identity_api.py, tests/acceptance/msswweb/test_platform_config_isolation.py, packages/contracts/src/muad_contracts/platform_settings.py, packages/api-kit/pyproject.toml, apps/agent-runtime/pyproject.toml, uv.lock, scripts/benchmark_delivery.py, apps/console-platform/backend/src/muad_console_platform/api/internal_platform_settings.py, tests/agent_runtime/test_platform_settings_source.py, tests/agent_runtime/test_console_client.py, tests/platform_sdk/test_skill_bridge.py, tests/console_tasks/test_worker_client.py, tests/gateway/test_runtime_client.py, tests/agent_worker/test_task_defaults_from_settings.py, tests/gateway/test_progress_settings.py, tests/im_connector/test_platform_settings_client.py, tests/console_internal/test_platform_settings_internal.py, tests/gateway/test_capacity_webchat_client_config_api.py, tests/agent_runtime/test_capacity_webchat_admission_create.py, tests/agent_runtime/test_capacity_webchat_admission_policy.py, tests/agent_runtime/test_capacity_webchat_admission_release.py, tests/gateway/test_capacity_webchat_upload_gateway.py, tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_channel_neutrality.py, tests/contracts/test_platform_settings.py, apps/agent-runtime/src/muad_agent_runtime/application/ports.py, apps/agent-worker/src/muad_agent_worker/application/ports.py, apps/im-gateway/src/muad_im_gateway/application/ports.py, apps/agent-runtime/src/muad_agent_runtime/api/deps.py, apps/agent-runtime/src/muad_agent_runtime/api/webchat_history.py, apps/agent-runtime/src/muad_agent_runtime/application/continuation_execution.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/learning_admin_service.py, apps/agent-runtime/src/muad_agent_runtime/application/learning_scheduler.py, apps/agent-runtime/src/muad_agent_runtime/application/run_admission.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-worker/src/muad_agent_worker/api/deps.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/batch_fanout.py, apps/agent-worker/src/muad_agent_worker/application/schedule_retention.py, apps/agent-worker/src/muad_agent_worker/application/task_service.py, apps/agent-worker/src/muad_agent_worker/delivery/message_outbox.py, apps/agent-worker/src/muad_agent_worker/delivery/service.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, apps/agent-worker/src/muad_agent_worker/worker/assembly.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/im-connector/src/muad_im_connector/main.py, apps/im-connector/src/muad_im_connector/platform_settings.py, apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/reply_locale.py, apps/im-gateway/src/muad_im_gateway/application/webchat_config.py, apps/im-gateway/src/muad_im_gateway/application/webchat_uploads.py, apps/im-gateway/src/muad_im_gateway/main.py, tests/agent_runtime/memory_confirmation_resume_support.py, tests/agent_runtime/memory_resume_support.py, tests/console_platform/conftest.py, tests/agent_runtime/test_*.py, tests/agent_worker/test_*.py, tests/gateway/test_*.py, tests/im_connector/test_*.py, tests/console_platform/test_learning*.py, tests/acceptance/user_skill_sandbox/test_e_04.py, packages/api-kit/src/muad_api/**, apps/agent-runtime/src/muad_agent_runtime/infrastructure/platform_settings_client.py, apps/agent-worker/src/muad_agent_worker/infrastructure/platform_settings_client.py, apps/im-gateway/src/muad_im_gateway/infrastructure/platform_settings_client.py, apps/agent-worker/src/muad_agent_worker/application/platform_settings.py, apps/agent-worker/src/muad_agent_worker/api/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/api/admin_schedules.py, apps/im-gateway/src/muad_im_gateway/application/platform_settings.py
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
      "tests/gateway/test_msswweb_cached_resolution.py",
      "tests/gateway/test_msswweb_chat_auth.py",
      "tests/gateway/test_msswweb_surface.py",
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
  },
  {
    "id": "simplify-019-msswweb",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--",
      "--tb=short",
      "-rs",
      "tests/acceptance/msswweb/test_auth_surface.py",
      "tests/acceptance/msswweb/test_conversation_boundaries.py",
      "tests/acceptance/msswweb/test_cross_user_isolation.py",
      "tests/acceptance/msswweb/test_full_conversation.py",
      "tests/acceptance/msswweb/test_identity_api.py",
      "tests/acceptance/msswweb/test_platform_config_isolation.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "simplify-019-runtime",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_cancel_hint.py",
      "tests/agent_runtime/test_capacity_webchat_activity_write.py",
      "tests/agent_runtime/test_capacity_webchat_clock_lease.py",
      "tests/agent_runtime/test_capacity_webchat_durable_deltas.py",
      "tests/agent_runtime/test_capacity_webchat_queue_projection.py",
      "tests/agent_runtime/test_capacity_webchat_run_controls.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_slots.py",
      "tests/agent_runtime/test_capacity_webchat_shared_tail.py",
      "tests/agent_runtime/test_context_protection.py",
      "tests/agent_runtime/test_continuation_loading.py",
      "tests/agent_runtime/test_event_group_boundaries.py",
      "tests/agent_runtime/test_event_tail_batching.py",
      "tests/agent_runtime/test_finalization_funnel.py",
      "tests/agent_runtime/test_finalize_failed_append_many.py",
      "tests/agent_runtime/test_finalize_run_sql.py",
      "tests/agent_runtime/test_local_skill_wait.py",
      "tests/agent_runtime/test_memory_injection_attribution.py",
      "tests/agent_runtime/test_memory_redesign_confirmation.py",
      "tests/agent_runtime/test_memory_redesign_input_boundary.py",
      "tests/agent_runtime/test_memory_redesign_job_claims.py",
      "tests/agent_runtime/test_memory_redesign_job_effects.py",
      "tests/agent_runtime/test_memory_redesign_provider.py",
      "tests/agent_runtime/test_memory_redesign_resume.py",
      "tests/agent_runtime/test_memory_redesign_secrets.py",
      "tests/agent_runtime/test_memory_redesign_supervisor.py",
      "tests/agent_runtime/test_memory_redesign_writes.py",
      "tests/agent_runtime/test_read_path_query_rewrites.py",
      "tests/agent_runtime/test_run_empty_reply.py",
      "tests/agent_runtime/test_run_leases.py",
      "tests/agent_runtime/test_run_service.py",
      "tests/agent_runtime/test_runner_executor.py",
      "tests/agent_runtime/test_scheduled_v2_task_artifacts.py",
      "tests/agent_runtime/test_tool_result_materialization.py",
      "tests/agent_runtime/test_tool_wait_state_machine.py",
      "tests/agent_runtime/test_worker_error_contract.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "simplify-019-services",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_capacity_webchat_runtime_wiring.py",
      "tests/agent_worker/test_capacity_webchat_worker_wiring.py",
      "tests/agent_worker/test_schedule_lease_fencing.py",
      "tests/agent_worker/test_task_message_outbox.py",
      "tests/agent_worker/test_worker_lifecycle.py",
      "tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py",
      "tests/architecture/test_capacity_webchat_worker_console_metrics.py",
      "tests/capacity/test_capacity_webchat_load_driver.py",
      "tests/console_internal/test_admission_materials_api.py",
      "tests/console_platform/test_execution_export_api.py",
      "tests/console_platform/test_external_assertion.py",
      "tests/console_platform/test_learning_experience_api.py",
      "tests/console_platform/test_memory_client.py",
      "tests/console_platform/test_user_memory_write_commands.py",
      "tests/console_platform/test_user_side_relations.py",
      "tests/gateway/test_capacity_webchat_gateway_wiring.py",
      "tests/gateway/test_delivery_stream.py",
      "tests/gateway/test_inbound.py",
      "tests/im_connector/test_runtime_inbound.py",
      "tests/message_delivery/test_baseline.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-04 · F05、G10、G22。读取协议和显式 Null 归 contracts，api-kit 的单一 ConsolePlatformSettingsClient 直接声明 httpx、muad-contracts。显式传 caller（runtime、worker、gateway、connector）。移除三份客户端及 Connector 对 Gateway 的借用，一并迁移类型、路径、超时、调度余量、构造、模拟、导出和依赖。

控制连接的生命周期沿用 007。按真实 MSSWWEB 入口验证幂等、断线续读及撤权，保护设置面与断言面的不同缓存范围。

- **Invariants / Failure cases**　INV-02、INV-03，M01、M02、M03、M04，R1。保留GET /internal/v1/platform-settings 的绝对 URL 前缀、尾斜线处理、逐请求身份与可选 token、trace。借入池不改超时与关闭权。自建池沿用 transport 与超时并关闭。HTTPError 保留异常链，状态至少 400 时内层优先。读取失败由调用侧仅记一次。
- **Verification**　T3 四身份×两种池用独立字面路径与请求头对照真实 HTTP。测无 token、并发跨租户、取消、断连、非法文档、过期缓存、冷启动和调度预算。Connector 在服务端现归 runtime，客户端失败标 connector。两侧计量分别核无流量、成功、认证拒绝、服务端异常及网络失败。T11 分角色安装与退出。
- **Non-goals / Compatibility**　不统一 Console 管理快照，不改 Connector 归类、缓存或 Gateway 语言兜底。HTTP 失败不切 Null，Worker 未发送不扣尝试，不改变合并 POST。

### Checklist

- [x] 复核当前 9 个测试与负载文件的 33 处直接构造、一个探针子类及全部间接消费者，修正真实替换点并跑受影响文件。
- [x] 核协议、空对象独立空设置、调度超时、连接归属和服务端计量，未证实前禁止合入。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T05:41:27.532Z] started tests=1795a1ba1c26

### Verification

- 以 ab93d1f 的 AST 复核，生产装配 5 处，测试及负载驱动 9 文件 33 处直接构造，另有 Runtime 探针子类。测试中新增的非法快照反例和 Worker 负载预置均已迁移。变动文件原 573 个顶层测试函数均保留。见 019-map.json。协议与 Null 归 contracts，四个读取身份在 api-kit 共用同一个 GET 和错误计量。只有不可变的目标地址按实例首次解析，认证与租户请求头逐次新建。
- 019-boundary.json 对照 48 组地址与池。配置允许非法端口和控制字符。Runtime 自建池需在构造时抛 InvalidURL，其他自建与借入池在发请求时抛，故保留 Runtime 的 base_url 初始化。019-form-old/new.json 各 68 例响应、异常链和累计失败计数逐项相同。
- 019-console-old/new.json 采用真实独立 Console 进程和隔离库，四身份各测自建及共享池，每版 32 次，客户端与服务端分开取样。成功与服务端坏文档各一次 SELECT、一次借还，拒绝与断连零查询，失败在客户端只记一次，Connector 仍为服务端 runtime、客户端 connector。仅统计 SQLAlchemy 事件。未触碰受理合并 POST、授权、撤权或宿主缓存。
- 7 个独立环境按锁文件以非编辑模式安装，无开发依赖。启动真实入口发现 Runtime 上传路由缺 python-multipart、Gateway 缺 muad-im-core、Console 外部断言缺 cryptography，按仓内版本补齐直接依赖。依赖检查及隔离导入通过。五个独立进程同时启动，健康、就绪与指标检查均为 200，按反序经 SIGTERM 退出。见 019-install.json、019-lifecycle.json。Ruff 与 40 个生产文件的严格类型检查通过。
- 019-summary.json 与 019-direct-1 至 8 使用明确绕过本机系统代理的回环 HTTP 和同进程固定响应，预热后交替配对，各 16,384 次。吞吐 1056.0 → 1059.3 次/秒，每次 CPU 833.0 → 829.5 μs，P50/P95 为 903.3/1096.4 → 892.0/1091.9 μs，P99 从 1389.0 增至 1396.7 μs，后者仍待复核。019-initial-* 另保留首次诊断，系统代理下每次新连接，直连无新增连接。局部样本不能证明整版零退化或数据库物理 IO 下降。E-04 与真实外部 BFF 的 B-05 留待渠道验收。
- 2026-12-27T06:11:47.496Z FAIL commands=2/4 executed=3 deduped=0 elapsed=429340ms tests=da4dd1252c38 head=ab93d1fba8c5 dirty=1 tests-changed
  - simplify-019 PASS exit=0
  - simplify-019-msswweb PASS exit=0
  - simplify-019-runtime FAIL exit=2
  - simplify-019-services NOT-RUN

- 首轮前两组分别 302、43 例通过，第三组 689 例通过、3 例失败。基线已存在两处终态重试替身缺失 call_attempt_id，另一个断点测试只识别外联查询合并前的表位置。更新为强类型重试替身，检查两次调用标识、两条有序事件、通知单次写入和单次扣减。断点恢复检查一次按 Run 与租户限定的断点读取及恢复审核状态，普通状态路径保留窄列检查。未改终态和断点生产逻辑。
- 019-bootstrap.json 对八个进程整轮配对重采样 2,000 次，P99 相对变化的 2.5% 与 97.5% 分位为 −6.09% 和 +6.29%，吞吐为 −0.47% 和 +1.21%。小样本仅用于定位波动，不作为性能验收结论。
- 2026-12-27T06:21:52.032Z FAIL commands=3/4 executed=4 deduped=0 elapsed=566619ms tests=da4dd1252c38 head=ab93d1fba8c5 dirty=1 tests-changed
  - simplify-019 PASS exit=0
  - simplify-019-msswweb PASS exit=0
  - simplify-019-runtime PASS exit=0
  - simplify-019-services FAIL exit=2

- 第二轮前三组 302、43、692 例通过，第四组 378 例通过、1 例失败。原受理测试把凭据选择时用于限制租户和软删除的模型关联误算为再次读取模型。单成员与多成员分别核返回的成员和凭据，按实际投影列和查询来源断言模型、成员及凭据、平台设置各一条，成员选择关联模型校验可见性且不返回模型列。未调整合并 POST 生产逻辑。
- 2026-12-27T06:33:26.423Z PASS commands=4/4 executed=4 deduped=0 elapsed=564699ms tests=da4dd1252c38 head=ab93d1fba8c5 dirty=1 tests-changed
  - simplify-019 PASS exit=0
  - simplify-019-msswweb PASS exit=0
  - simplify-019-runtime PASS exit=0
  - simplify-019-services PASS exit=0

- 第三轮 code-flow task finish 四条声明命令全部通过，82 个文件分别执行 302、43、692、380 例，共 1,417 例，0 失败、0 跳过。服务组有 4 条 HTTPX 逐请求 Cookie 弃用警告。019-regression.json 保留三轮结果。变动 Python 文件原有 573 个顶层测试函数均在，新增 5 个及单成员、多成员参数覆盖。生产净减 227 行，测试净减 23 行，脚本净减 5 行。此处不计文档、依赖声明和锁文件。

## TASK-020: 复用同域的真实 HTTP 监听和服务退出夹具

- **Status**: done
- **Depends**: TASK-019
- **Source**: codebase-simplification.backend.design.md#测试复用, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#可执行的相关回归建议
- **Scenarios**:
- **Spec-Refs**: test/harness-test#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/gateway/test_bot_snapshot.py, tests/agent_runtime/test_http_server.py, tests/agent_runtime/conftest.py, tests/gateway/conftest.py, tests/gateway/fakes.py, tests/agent_runtime/test_capacity_webchat_admission_create.py, tests/agent_runtime/test_capacity_webchat_admission_policy.py, tests/agent_runtime/test_capacity_webchat_admission_release.py, tests/agent_runtime/test_capacity_webchat_reply_generations.py, tests/agent_runtime/test_capacity_webchat_provider_pool.py, tests/agent_runtime/test_capacity_webchat_background_pool.py, tests/gateway/test_bind_command.py, tests/gateway/test_commands_integration.py, tests/gateway/test_message_routing_integration.py, tests/gateway/test_capacity_webchat_upload_gateway.py, tests/gateway/test_stop_integration.py, tests/agent_runtime/http_server.py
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
      "tests/gateway/test_bot_snapshot.py",
      "tests/agent_runtime/test_http_server.py",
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

同域复用真实 HTTP 监听、退出和失败清理。改动外部通道夹具时保留入口资源实际可读的有界等待。

- **Invariants / Failure cases**　INV-07，M21。保持 lifespan 关闭、原有单调期限或次数、临时目录、租户与引擎隔离。部分就绪、造数异常、用例异常、退出超时时保留首错和诊断并有界回收。
- **Verification**　T4 对照收集与断言、首次端口冲突、套接字关闭、孤儿任务和连续重跑，分列 setup 与 call。独立 stop 场景验证自己的环境未被改写。
- **Non-goals / Compatibility**　不合并两种监听时序、不替换 StubConsole，不共享跨用例进程或减少真实请求与失败验证。

### Checklist

- [x] 给出六个 Runtime 文件和三个 Gateway 文件的原测试映射。
- [x] 核退出超时、监听失败和中途取消均无本批残留。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T06:45:28.100Z] started tests=021e4504dc10

### Verification

- 六份 Runtime 和三份 Gateway 迁移文件，加上 stop、bot_snapshot、上传三份相关文件，共 103 个测试函数的名称、参数及装饰器一致。监听之外的 696 条断言逐项匹配，将抽出的 tenant_id 形参归一。两种监听均保留原启动断言、时序和独立端口。stop 自有环境夹具与 StubConsole 未替换。
- 端口被占用时，旧探针导致事件循环退出，新实现向调用者报告 RuntimeError 并保留 SystemExit 原因。Gateway 强制进程早退和就绪超时均回收进程、关闭并删除自建日志。新增真实请求取消、监听占用和关闭超时保留首错的断言。异步重试用例在失败时也释放探针闸门并回收任务。
- 6 个入口各 3 轮，监听、GET、退出中位 16.219/8.134/173.155 → 16.819/9.117/172.300 ms。保留首轮上升，追加各 8 轮交错测量为 16.300/8.225/173.400 → 16.107/8.131/170.100 ms。只计本地夹具，无生产 IO 收益声明。
- 2026-12-27T06:58:21.032Z PASS commands=1/1 executed=1 deduped=0 elapsed=110042ms tests=9fc8ed18a10d head=9acbd4bc96d5 dirty=1 tests-changed
  - simplify-020 PASS exit=0

- 声明测试 119 项通过，零跳过。setup、call、teardown 分别合计 36.771、35.855、31.581 秒，中位 82.619、207.229、154.843 ms。独立 stop 与自动注入的三组 Console 服务均通过。见同目录 .020-map.json、.020-old.json、.020-new.json 及 .020-paired.json。

## TASK-021: 共用四域表结构测试的三类差异比较

- **Status**: done
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#测试复用, codebase-simplification.backend.design.md#可执行的相关回归建议
- **Scenarios**:
- **Spec-Refs**: test/harness-test#RULE-001, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_runtime_schema_parity.py, tests/agent_worker/test_task_schema_parity.py, tests/console_channel/test_channel_schema_parity.py, tests/console_platform/test_schema_parity.py, tests/schema_parity.py, tests/test_schema_parity_diffs.py, tests/console_platform/test_platform_settings_table.py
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
      "tests/console_platform/test_schema_parity.py",
      "tests/test_schema_parity_diffs.py",
      "tests/console_platform/test_platform_settings_table.py"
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

- [x] 建立四域三组前后映射并保留反例。
- [x] 核真实表及领域特有差异不漏报，删除原同义实现。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T04:30:32.429Z] started tests=7a8f2fe549cd

### Verification

- 冻结 `e90d6d6c` 四域的 12 份旧函数，按列、主键和外键分别映射到 `tests/schema_parity.py` 的 `column_diffs`、`primary_key_diffs`、`foreign_key_diffs`。Runtime、Worker、channel、platform 各自保留 16、13、3、9 项测试与 8、11、3、9 张主对照表。反射、领域索引、检查约束、默认值、同域外键及测试主体的语法树均未改变。
- 抽取前后各以 SQLAlchemy 表和合成反射数据重放四域各 14 组输入。缺列、多列、可空性、主键顺序、外键目标及混合错误的诊断顺序、内容与畸形输入异常一致。channel 仅在离线注入时替换反射。见 `021-baseline.json` 和 `021-candidate.json`。新增一条独立反例，追加调用 platform 比较函数的隔离迁移回归。
- 共享比较只消费已反射的对象，无数据库访问。四域均保留各自取数及失败上下文。原外键比较按每条反射约束的首列读取，31 张对照表的 ORM 无复合外键，未改此语义。
- 2026-12-27T04:52:03.760Z PASS commands=1/1 executed=1 deduped=0 elapsed=18539ms tests=e2452514431f head=e90d6d6cef04 dirty=1 tests-changed
  - simplify-021 PASS exit=0
- 声明测试 45/45 通过，零跳过。原四域 41 项保留，新增 1 项诊断反例和 3 项既有平台设置回归。真实 PostgreSQL 完成表结构、唯一约束及独立临时库降级、重升验证。初次 start 后追加测试范围，`tests_changed=true`。验证时含本次改动，`dirty=true`。CLI 仅保留部分 durations 尾部，未取得完整 setup 与 call 分项，不据此判断提速。
- Ruff 和改动函数长度检查通过。两个新增文件独立严格 mypy 通过。对项目默认不检查的五个旧测试文件额外做严格复核，抽取前后均有 34 条既有 SQLAlchemy 模型和索引类型诊断，未新增。见 `021-types.json`。
- 六份测试代码的候选副本反向及正向应用补丁后，各与对应版本逐字一致。合计 1,130 → 1,062 行，新增 108、删除 176，净减 68 行，生产代码未动。见 `021-diff.json`。

## TASK-022: 核对 SkillPackage 八对解析用例并保留宿主集成覆盖

- **Status**: done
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
- **Verification**　T4 对照八对节点、输入、断言及跳过原因。用坏包、错误资源或契约验证相同失败，保留 test_agent_core_reexports_skill_sdk_names 对错误导出的识别。
- **Non-goals / Compatibility**　不改业务解析器、包校验或部署规则，不删仅被一侧覆盖的分支。

### Checklist

- [x] 逐对登记等价或保留理由，验证原有断言均有落点。
- [x] 复跑两端并单列真实净减，不按用例数推算收益。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T04:53:19.944Z] started tests=4bacc5a05683

### Verification

- 当前树发现 8 对夹具输入、调用和断言均相同的解析用例，比设计记录多 1 对。缺 SKILL.md、无头部、头部未闭合、YAML 损坏、缺名称或描述、非法执行模式、脚本排序与过滤、资源集合均保留 SDK 同名节点。逐对核对函数及夹具语法树、文件字节、9 组实际加载结果与三类导出身份。仓内未找到其他位置按这些节点名调用。
- Core 保留原有重导出、正文、双次加载、同步默认值、调用契约、版本与目录字段边界测试。SDK 独有的正文及类型断言、同实例查空目录、入口与结果契约矩阵保留。两端原有标记不变，Core 继承 no_datastore。SDK 新增 unit 导出检查，独立于 Core 所在 CI 分片。
- 独立探针替换两端各三类公开导出为子类，身份断言均拒绝。原 Core 与保留的 SDK 断言对异常类型、文件名、顺序、缺项和额外成员的 14 项错误结果判定一致。两文件静态类型、Ruff、函数长度及反向回退再重放字节核对通过。逐项证据见本地 022-before.json、022-mapping.json。
- 2026-12-27T04:58:17.759Z PASS commands=1/1 executed=1 deduped=0 elapsed=10846ms tests=4bacc5a05683 head=e90d6d6cef04 dirty=1
  - simplify-022 PASS exit=0
- 声明回归收集并通过 45 例，失败、错误及跳过均为 0。原文件静态展开 52 例，去除 8 个 Core 重复节点并增加 1 个 SDK 导出检查。未对旧版另跑耗时基线，durations 无完整的 setup 和 call 分项，不推断性能变化。
- 两份测试文件共 508 → 441 行，新增 8、删除 75，物理与可计净减均为 67 行（13.19%）。无生产或其他类别代码变更，不涉及业务数据库和事件链路。未跑整仓回归、部署或浏览器场景。

## TASK-023: 收敛前端五组检查、打包和编译辅助

- **Status**: done
- **Depends**: TASK-008, TASK-009
- **Source**: codebase-simplification.frontend.design.md#f04-测试工具链, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#43-验证与回退
- **Scenarios**: S-01
- **Spec-Refs**: frontend/harness-frontend#RULE-front-002, test/harness-test#RULE-001, e2e/harness-e2e#RULE-e2e-001, test/harness-test#RULE-test-001
- **Paths**: tests/frontend/toolchain.py, tests/frontend/test_toolchain.py, tests/frontend/test_async_skill_background_task_center_ui.py, tests/frontend/test_capacity_webchat_activity_ui.py, tests/frontend/test_capacity_webchat_browser_sse_parser.py, tests/frontend/test_capacity_webchat_chat_auth_state.py, tests/frontend/test_capacity_webchat_chat_route.py, tests/frontend/test_capacity_webchat_chat_transport.py, tests/frontend/test_capacity_webchat_client_config_state.py, tests/frontend/test_capacity_webchat_composer_uploads.py, tests/frontend/test_capacity_webchat_conversation_state.py, tests/frontend/test_capacity_webchat_credential_ui.py, tests/frontend/test_capacity_webchat_deployment_ui.py, tests/frontend/test_capacity_webchat_frontend_wiring.py, tests/frontend/test_capacity_webchat_history_sidebar.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_capacity_webchat_model_admin_wiring.py, tests/frontend/test_capacity_webchat_quota_ui.py, tests/frontend/test_capacity_webchat_reply_stream_state.py, tests/frontend/test_capacity_webchat_run_actions_ui.py, tests/frontend/test_capacity_webchat_settings_ui.py, tests/frontend/test_capacity_webchat_stop_command.py, tests/frontend/test_capacity_webchat_thinking_indicator.py, tests/frontend/test_capacity_webchat_token_access_ui.py, tests/frontend/test_capacity_webchat_user_token_ui.py, tests/frontend/test_capacity_webchat_webchat_layout.py, tests/frontend/test_capacity_webchat_webchat_services.py, tests/frontend/test_common_tips_contract.py, tests/frontend/test_model_create_wizard.py, tests/frontend/test_model_test_result_modal.py, tests/frontend/test_scheduled_v2_console_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_scheduled_v2_webchat_client.py, tests/frontend/test_scheduled_v2_workspace.py, tests/frontend/test_skill_management_ui.py, tests/frontend/test_task_status_icons.py, tests/frontend/test_webchat_completed_message.py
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
      "tests/frontend/test_webchat_completed_message.py",
      "tests/frontend/test_toolchain.py"
    ],
    "timeout": 900,
    "parallel": false
  }
]
```

### Description

FEAT-05 · F04。迁移五组同义辅助至 tests/frontend/toolchain.py，按基线复核 36 个文件、50 份定义与 90 个直接调用点。保留两类工具缺失提示，aliases 与 with_stub 同一打包入口，独立 TSX 编译保留完整 external。复用同形的浏览器打包与默认环境 JSON 对象驱动，特殊环境、超时和告警断言留在原调用点。

- **Invariants / Failure cases**　UI-06，U12、U13，INV-07。每例 tmp_path 建链接一次。维持 ESM、Node、createRequire、CSS、loader、UTF-8、路径和返回值。保留原跳过位置，编译、驱动、坏 JSON 和断言错误必须失败，共享入口保留退出码和脱敏的 stderr 诊断，清理不误删链接目标。
- **Verification**　V1 按节点比对参数、替身、业务断言、跳过原因及次数。齐备环境执行全部迁移文件，另隔离模拟缺 Node 和 esbuild。注入打包失败与非零退出，分开核 setup、call、编译次数和资源回收。
- **Non-goals / Compatibility**　不把独立 wiring、settings 打包签名塞入同一入口，不替换浏览器的 esbuild 包检查或真实组件。

### Checklist

- [x] 先锁定原各调用点行为，逐项移除旧辅助。
- [x] 核对上传配置、等待时钟、真实渲染及替身的业务断言和原有跳过条件，门禁禁止跳过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T04:57:40.326Z] started tests=cf719e627721

### Verification

- 在 31792f39 上分组核对 36 个文件、50 份旧定义、90 个直接调用点。61 个跳过检查保留原所在函数和文案。另合并 16 处相同的浏览器打包和 29 处默认环境下输出 JSON 对象的 Node 调用。14 处有环境、超时、返回值或驱动差异的 Node 调用保留。独立 wiring 与 settings 打包签名不变。
- 前测 464 项，门禁 470 项全部通过且零跳过。原节点、顺序、3,797 条业务断言（不含进程退出码）、106 份长文本常量均一致。原节点逐项核对参数与工作目录，esbuild 70 次、Node 43 次和真实依赖链接 25 次均一致。6 项新增用例单列。
- 按原 464 项汇总 pytest 各阶段，setup 39.624 → 36.358 秒，call 1.489 → 1.295 秒，teardown 21.620 → 19.886 秒。前后各采样一次，仅用于归因。记录见 023-comparison.json 和 023-{before,after}.json。
- 另隔离验证缺工具优先级、真实编译与打包失败、Node 退出码 23、断言失败、坏 JSON 及链接复用与清理。共享入口只显示退出码、字节数和 stderr 指纹，JSONDecodeError 附带诊断后原样抛出，格式化异常未回显注入标记。见 023-negative-{before,after}.json。
- Ruff 通过，新增两文件严格 mypy 通过。变动函数最长 47 行。原测试 33,754 行，迁移后含工具链和新增用例 32,602 行，净减 1,152 行。仅改测试，未测生产 IO 或吞吐，S-01 真实浏览器场景待人工核验。
- 2026-12-27T05:25:08.637Z PASS commands=1/1 executed=1 deduped=0 elapsed=60301ms tests=d9843cec7944 head=31792f3901d1 dirty=1 tests-changed
  - simplify-023 PASS exit=0

## TASK-024: 保留九个 Playwright 入口并按域复用启动配置

- **Status**: done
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

- [x] 固化九入口真实收集和求值对照，现存交叉或漏项先查清。
- [x] 核命令、cwd、就绪地址、时区、临时根、进程退出与异常清理，凭据只比相等性。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T03:52:52.601Z] started tests=96582d7c21ed

### Verification

- 在隔离工作树抽取前后，分别用本地 Playwright 对九入口执行 `test --config <入口> --list`。按项目、文件、位置、完整标题、场景号、顺序与重数比较，逐项一致。WebChat 共 48 项，关键 16、回归 32，其中恢复项目 3 项。Run 可观测性共 14 项，关键 3、回归 11。任务调度共 31 项，关键 5、回归 26。去除项目标签后三域各自重叠和遗漏均为 0。
- 九入口在独立 Node 父子进程求值，配置中 7、3、2 个服务及各域项目依赖、筛选、目录、时区、等待和环境快照保持一致。证据 024-playwright-{before,after}.json 与 024-config-{before,after}.json 仅保留凭据的同值关系。Run 种子两角色的口令及两域服务间令牌采用进程冻结的随机默认值，消费者按相同键取值。任务域浏览器登录夹具不变。
- 九入口 TypeScript 严格检查通过。WebChat 夹具复用本文件已有 PlaywrightRequester 类型，去除原先不存在的类型导入。真实浏览器 S-01、S-03、S-06 由对应维护者人工执行，尚未验收。
- 2026-12-27T04:04:04.632Z PASS commands=1/1 executed=1 deduped=0 elapsed=15383ms tests=96582d7c21ed head=735152c6d10a dirty=1
  - simplify-024 PASS exit=0
- 31/31 通过，零跳过。独立求值覆盖清洁环境、继承、仅收集和提前退出。错误时区、漏 strictPort、错连 Console、启动开发服务、复用已有服务和重复建库六类反例均被拒绝。建库 CLI 使用记录型替身，正常 teardown 和退出兜底各对同一轮执行一次幂等 stop，提前退出仅执行兜底，子进程与仅收集不申请或释放。
- 三域另用本地 HTTP 探针模拟第二个服务以 29 退出，Playwright 均保留诊断、终止第一个进程并关闭端口，仅创建者触发本轮清理，见 024-startup-failure.json。未启动业务服务、真实浏览器或临时数据库。
- 九入口与共享启动配置从 1,197 行缩至 260 行，夹具类型修正不增行。两个机检文件净增 241 行，合计净减 696 行，均为测试代码。

## TASK-025: 核对并收敛授权名单的读取与搜索

- **Status**: done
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

- [x] 逐操作对照稳定态及并发请求轨迹，分别裁决 Hook 与产物刷新。
- [x] 若不采用，保留反例、性能样本和原组件，确认权限与反馈修复仍生效。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T05:41:39.771Z] started tests=029a61fc0620

### Verification

- 以 ab93d1fb（含 008 和 026）为对照。先在原组件验证新增反例，再逐个去掉保护。两个域的旧页成功覆盖、旧搜索失败清空当前候选或误提示、Skill 授权后复用旧产物页共 5 个错误实现均被检出，见 025-negative.json。
- V3 使用真实 ReactDOM 页面、子表、领域服务、axios 拦截器与 Tips，隔离视觉控件、身份、翻译查词、定时器和 HTTP 传输。ABBA BAAB 与反向顺序各重复三轮，每窗预热 4 次、记录 6 次。每域每版共 24 窗 144 次。每轮 Skill 16 组 203 步、MCP 15 组 192 步，全部请求顺序与参数、逐步视图、提示与跳转数、观察控件的渲染和提交次数一致。含撤权、末行删除、切资源、迟到异常和读取失败。两域父级连续重绘两次均零请求，三次连续输入只查一次。首屏和单次成功增删均为 Skill 5 个请求、MCP 4 个，名单表首屏渲染 3 次、连续输入 4 次、添加 2 次、移除 1 次。见 025-{before,after,summary}.json 与 025-repeat-{before,after,summary}.json。
- 局部 Hook 试验净减生产 84 行，含对应测试净减 4 行。MCP 翻页 P99 两次分别为 92 → 147、169 → 210 微秒。合并 159 → 205 微秒，按窗配对复采 2,000 次，差值 95% 区间为 +16 到 +119 微秒，进程 CPU 均值 48.24 → 67.00 微秒。见 025-lines.json 和 025-paired.json。无法排除回退，撤回可选抽取。两表恢复原路径后按相同输入各侧再跑 72 次，源码哈希相等，所有逐步轨迹仍一致。相同代码的 MCP 翻页 P99 也有 283 与 86 微秒的差异，不能把时延差完全归因于 Hook。见 025-rollback-{before,after,summary}.json 和 025-final.json。
- 保留 Skill 产物重读。授权在途时同版本待审产物可能被驳回，跳过该读取会让已失效的审批入口留在页面，也会漏掉单独的产物读取失败。组件反例核对审批入口消失与失败后只重读。保留分域权限、文案、确认、写入、父级刷新与后端租户隔离。最终生产文件零变化，测试净增 84 行。
- 候选与撤回后均执行 uv run python scripts/check_frontend_i18n.py（2,559 词条）及 npm --prefix apps/console-platform/frontend run build，通过。Ruff 与变更函数长度检查通过。受控用时不含实际网络、数据库和防抖等待。S-02、E-01、B-02、B-03 真实浏览器、键盘、断网和多副本性能未验，不计数据库 IO 收益。
- 2026-12-27T06:01:33.459Z PASS commands=1/1 executed=1 deduped=0 elapsed=20695ms tests=029a61fc0620 head=ab93d1fba8c5 dirty=1
  - simplify-025 PASS exit=0
- finish 实跑声明的 11 个文件，100 项全部通过，零跳过。新增 Console ASGI 与隔离 PostgreSQL 用例并发授权和驳回，确认授权计数为 1，同一产物的审批状态从待审变为驳回，当前版本号不变。两域原有只读权限、审计、错配租户及软删过滤回归通过。

## TASK-026: 按名单字段核验 Skill 和 MCP 用户查询成本

- **Status**: done
- **Depends**: TASK-008
- **Source**: codebase-simplification.backend.design.md#p1-的局部复用边界, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵
- **Scenarios**: S-02, B-03
- **Spec-Refs**: auth/harness-auth#RULE-auth-001, rel/harness-rel#RULE-rel-001, persistence/harness-data#RULE-001, api/harness-api#RULE-api-001, secret/harness-secret#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/console_mcp/test_mcp_api.py, tests/console_skill/test_skill_rbac.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/skill_user_grant_repository.py, apps/console-platform/backend/src/muad_console_platform/application/mcp_service.py, apps/console-platform/backend/src/muad_console_platform/application/skill_service.py, tests/frontend/test_mcp_user_scope_contract.py, tests/frontend/test_skill_user_scope_contract.py, tests/console_mcp/test_user_scope_api.py, tests/console_skill/test_user_scope_api.py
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
      "tests/console_mcp/test_mcp_api.py",
      "tests/console_skill/test_skill_rbac.py",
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

FEAT-07 · F13。先独立修复两域授权名单可展示错配租户用户的存量缺陷，计数和分页共用用户所属租户条件。保留资源校验、错误顺序、写入权限、历史数据和资源汇总口径。再用隔离修复版作基准，分别复核 Skill 的 list_with_users 与 MCP 的 list_grants 对名单 DTO 所需字段。字段投影按 P1 独立裁决，仅在等价且有实测收益时将读取缩到所需列。

- **Invariants / Failure cases**　INV-02、UI-01，U02、U05。保留租户、鉴权、软删、可见范围、排序、关联、分页与总数。逐项序列化不得触发延迟加载。写后重读仍反映服务端当前状态。
- **Verification**　V3 用跨租户同类用户、ALL、只读、空页、末页、宽元数据和并发授权回放。逐字段核响应，捕获完整序列化 SQL，核执行计划、返回字节、访问块和端到端延迟。
- **Non-goals / Compatibility**　不在前端过滤未授权数据，不合并两份领域仓储，不新增索引或缓存。

### Checklist

- [x] 记录旧错配反例，独立修复授权名单 items 与 total 的用户租户隔离，核对所有调用、权限、软删、分页与写后重读。
- [x] 分列隔离修复成本与后续投影收益，核对资源主表和详情的既有授权计数边界。
- [x] 分别记录两条路径的字段清单、无 N+1 证据和采用结论。
- [x] 逐场景性能未通过时保留隔离修复后的查询，避免和前端请求变化重复计量。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T05:01:26.574Z] started tests=5839093cdf7c

### Verification

- 已用真实本机 HTTP 和隔离数据库复现旧值。正常管理员跨租户授权返回 404，普通账号写入返回 403，外租户资源返回 404。直接造入错配授权行后，同租户读者在两类名单均收到外租户用户，total 为 1。仅缩减列也返回同一错配项。旧值证据为 026-baseline.json、026-candidate.json。
- 回归保留两域原有前端契约及名单 API 文件，另补 Skill 角色权限与 MCP API 的管理员和普通账号验证。
- 全仓检索两域调用，Skill 的名单入口经 SkillService.list_grants 唯一调用 list_with_users，MCP 的名单入口直接调用 McpService.list_grants。均先按已认证租户校验资源，再对用户增加同租户约束，分页和 total 共用条件。写入、授权记录、排序、索引和响应结构未变。
- 026-fixed.json 在本机 Uvicorn、独立 PG 15.18 与 Redis 测试库对照 31792f39、修复版和回退版。两域各 12 个读取场景，错配用户仅此一处按预期变化，items 长度与 total 均为 1 → 0 → 1。其余响应数据逐字段含顺序相等。普通读者能看本租户名单，写入先拒绝，外租户及已删除资源读取均为 404。两笔并发正常授权与依次撤销后重读 0 → 2 → 1 → 0，逐项核对写入响应的全部五个字段。
- Skill 主表按本租户资源关联统计，MCP 主表按本租户资源聚合，两域详情均先校验资源，再按唯一资源 ID 统计未撤销授权。列表及详情未返回错配用户字段。错配场景两个资源统计均为 1，修复后可见名单为 0。另有三条授权中一条已撤销、一条用户已软删，资源统计均为 2，名单只见 1 位。未更改历史数据。
- 两域成功 GET 含鉴权 3、资源校验 1、计数 1 和分页 1 条语句。全程捕获至序列化完成，空页、单人和满页均无补查，拒绝资源只执行前 4 条。两端名单 DTO 都只需要 user_id、user_code、display_name、granted_by、create_time。只对照服务端，未计前端请求减少。
- 隔离修复成本单列。每域七场景各版各 120 次本机 HTTP 读取，预热后以 ABBA BAAB 交替三轮，每窗 10 次。单连接池，业务库统计由独立监控库按库名采集，计入连接探活及每窗一次刷新。两域宽页、普通页、宽末页、空页单位成功逻辑块均保持 93、13、17、11。单人、ALL 及越界页均为 13。Skill 越界页一窗遇额外事务，保留原始 36.192 → 13.8，另完整配对重测为 13 → 13，见 026-fixed-recheck.json。普通页 Skill P95 从 20.76 升至 21.47 ms，MCP 从 18.88 升至 21.08 ms，各场景方向不一致，隔离修复保留，不能据此认定性能通过。
- 窄投影单独比较。026-projection.json 核对基准三个源文件哈希与隔离修复版完全一致，同样本及轮次在内存切换 17 列、5 列和回退版，含写后重读与错配行的结果均一致。两域计数与分页计划节点未变，页行估算宽度 171 → 61。按 PG 二进制 DataRow 格式计算每页行字节，20 条宽元数据为 332,631 → 1,751，20 条普通数据为 4,711 → 1,731，宽末页为 16,631 → 87。仅计行数据，未计协议控制消息和 HTTP 流量。两域宽页逻辑块 93 → 13，宽末页 17 → 13，其他五组持平。
- 两域均不采用窄投影。Skill 单人页 P99 从 24.29 升至 34.08 ms，吞吐 53.30 → 52.31 次/秒。MCP 空页 P95 从 18.95 升至 21.05 ms，吞吐 54.86 → 53.97 次/秒。候选实现净增 5 行，未证明各场景性能达标。保留原实体查询和独立隔离修复，不增加公共层。026-summary.json 汇总各组数据，026-lines.json 记录源码哈希与净差。
- 本机同进程切换只作局部排查。CPU 仅含 HTTP 客户端及应用所在 Python 进程，吞吐墙钟包含请求前 3 ms 等待。未执行人工浏览器 S-02、B-03 或正式多副本压测，实例物理读写、全量 WAL、容器 CPU、锁与峰值资源尚未验收。三个生产文件 strict mypy、五个变更文件 Ruff 与修改函数长度检查通过。
- 2026-12-27T05:35:18.799Z PASS commands=1/1 executed=1 deduped=0 elapsed=15561ms tests=f1b2cd9c4d22 head=31792f3901d1 dirty=1 tests-changed
  - simplify-026 PASS exit=0
- 任务声明测试执行 32/32，通过 32，零跳过、失败与错误。相对首次启动仅增加两个权限回归文件，原四个文件和门禁参数不变，故记录 tests-changed。三条新增真实数据库用例覆盖租户错配、软删、越界分页、可见名单与资源统计的区别。
- 以 31792f39 计，生产代码净增 3 行，测试净增 89 行，合计净增 92 行，均计入隔离修复成本。未把舍弃的投影或前端变更计入收益。

## TASK-027: 复核两张任务列表与触发历史的分页计算

- **Status**: done
- **Depends**: TASK-023
- **Source**: codebase-simplification.frontend.design.md#cmp-02-任务分页, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵, codebase-simplification.frontend.design.md#35-组件接口契约
- **Scenarios**: S-01, S-03, S-06, B-02
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-front-003, frontend/harness-frontend#RULE-004, frontend/harness-frontend#RULE-005, api/harness-api#RULE-api-001, im/harness-im#RULE-019, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/frontend/test_scheduled_v2_webchat_client.py, apps/console-platform/frontend/src/modules/webchat/task-center/backgroundState.ts, apps/console-platform/frontend/src/modules/webchat/task-center/taskCenterState.ts, apps/console-platform/frontend/src/modules/webchat/task-center/BackgroundTaskListPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/ScheduleListPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/TaskCenterPage.tsx, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_async_skill_background_task_center_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_scheduled_v2_workspace.py, apps/console-platform/frontend/src/modules/webchat/task-center/pageQuery.ts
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
      "tests/frontend/test_scheduled_v2_webchat_client.py",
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

- [x] 确认三处计算的输入输出及异常一致。
- [x] 对照净减、渲染、清理和请求数，不能证明则保留本地计算。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T05:41:37.617Z] started tests=a9c975d8958e

### Verification

- 在 TASK-009 修复后的两份控制器中核对三处调用。仅导出 taskCenterState.ts 已有的 pageQuery，后台控制器复用已有依赖。入口各自截断小数并限定从首页开始。首屏列表和触发历史沿用各自的页大小，后续省略非正值。筛选、徽标、在途请求归属、详情、子任务与聊天互不接管。
- [改前](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.027-before.json)与[改后](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.027-after.json)经 esbuild 打包真实控制器，以内存端口及 Toast 替身执行。每份计算核 77 组输入和返回对象隔离。后台、定时含徽标、触发含详情依次为 13、26、6 次调用，23、34、11 帧订阅，参数和快照逐一相同。含末页、越界、空页大小、失败重试、旧 Agent 迟到与退订。独立探针包 279,244 → 279,209 字节，不能外推生产包或耗时。
- 两列表补负小数页码，触发记录补零页码与服务端页大小。声明回归包含真实 React 挂载、卸载、两列表、渲染与服务请求。生产净减 8 行，测试净增 4 行。真实用户返回对话和页面交互仍需按 S-03、B-02 人工验收。
- 2026-12-27T05:57:11.311Z PASS commands=1/1 executed=1 deduped=0 elapsed=23837ms tests=e8e555744ef1 head=ab93d1fba8c5 dirty=1 tests-changed
  - simplify-027 PASS exit=0

- 本次 117/117 通过，无跳过。国际化、TypeScript、生产构建及改动 Python 文件的 Ruff 检查通过。Vite 保留大分包提示。

## TASK-028: 验证不可变文件下载并复用单项保存反馈

- **Status**: done
- **Depends**: TASK-023
- **Source**: codebase-simplification.frontend.design.md#cmp-03-下载反馈, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#42-未决问题, codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵, codebase-simplification.frontend.design.md#35-组件接口契约
- **Scenarios**: S-04, E-02, B-04
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-004, i18n/harness-i18n#RULE-i18n-001, im/harness-im#RULE-006, im/harness-im#RULE-015, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/webchat/task-center/taskCenterState.ts, apps/console-platform/frontend/src/modules/webchat/task-center/backgroundState.ts, tests/frontend/test_capacity_webchat_chat_auth_state.py, apps/console-platform/frontend/src/modules/webchat/authenticationState.ts, apps/console-platform/frontend/src/api/authScope.ts, apps/console-platform/frontend/src/modules/webchat/task-center/TaskArtifactList.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/ScheduleDetailPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/BackgroundTaskDetailPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/TaskCenterPage.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/artifactDownload.ts, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_async_skill_background_task_center_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_scheduled_v2_workspace.py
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
      "tests/frontend/test_capacity_webchat_chat_auth_state.py",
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
- **Non-goals / Compatibility**　不改变下载控制器公开接口、单飞键、版本规则和定时任务按钮，不重试已成功项。出现版本串用先隔离该路径并停止相关抽取。已复现的旧文件保存风险独立修正，只在失去目标、访问权或身份时丢弃失效响应。

### Checklist

- [x] 给出同 ID 多版本是否可共存的证据或标明未知。
- [x] 验证有独立收益的呈现片段才合并，保留交付汇总与手工失败重试。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T06:13:48.275Z] started tests=99ed57293c35

### Verification

- 本地调用写侧 `_task_artifact_identity`，100 个连续版本分配了 100 个独立产物 ID 和存储键，逻辑文件 ID 只有 1 个。此检查不落库。详情按逻辑文件选取最新行，下载按租户、所有者、版本和校验值精确解析。强制构造同一 ID 的两个版本，同一代只请求一次，两行会共享成功反馈。切代后仅当前版本可保存。按 §4.2 暂停反馈与按钮抽取，交付汇总和手工重试均保留。
- 单列安全修复。原后台详情的显式回退会重置下载，历史导航、直接换任务和子项被移除会绕过该处理。后台详情改用和定时任务相同的执行变更回调，在状态发布前失效旧目标。定时执行或后台子项重读被拒时也撤销旧下载。同任务刷新、临时失败继续原请求。下载控制器在发起、成功及失败时复核内存中的 CHAT 身份和当前代，阻止身份撤销与页面销毁之间的迟到保存。
- 淘汰了页面布局清理方案。子项移除、清除、保留三组 React 提交额外增加 2、3、1 次，仅跳过空状态通知仍多 1 次。改为详情控制器处理后，三组提交依次为 12→11、10→10、13→13。与 TASK-027 分页变更临时合成，后台、定时、历史请求和订阅快照逐项一致，分别为 13/23、26/34、6/11。
- 本地 ReactDOM、MemoryRouter 与真实服务客户端配受控传输和宿主替身。两批交错对照每版各 48 轮，每轮 22 个场景。请求总数 82→82，产物请求 24→24，错误保存 9→0，有效保存 7→7，React 提交 225→217，URL 创建及释放均为 17→8，残留为零。保存抛错仍释放 URL。同名单项与全部交错，两个文件仅重试失败项，逐项反馈和提交给浏览器的字节均匹配。
- 最终一批按每轮场景耗时求和，中位 51.700→48.257 ms，P95 57.611→50.707 ms。首批个别场景中位最多增加 0.014 ms，P95 最多增加 0.044 ms，固定回放中反馈计数的取样时点后未复现。仅作本地诊断。脱敏对照见本地验收目录 codebase-simplification/028-summary.json、028-comparison.json 与 028-paired-*.json。
- 三视图双语共 30 种 SSR 输出一致，核对原生按钮名称、成功、告警和未知错误码。构建、i18n 检查及 Ruff 通过，构建保留大文件告警。未执行真实浏览器键盘与落盘、真实租户切换或数据库计量，S-04、E-02、B-04 人工验收待执行。
- `task finish` 已按新增认证状态机回归后的 6 份声明文件执行，124 项通过，零跳过，用时 21.41 秒。
- 2026-12-27T06:49:10.314Z PASS commands=1/1 executed=1 deduped=0 elapsed=22161ms tests=cdb50a34a5a8 head=f8906070f87a dirty=1 tests-changed
  - simplify-028 PASS exit=0

## TASK-029: 核对 Console 凭据与配额的幂等回执边界

- **Status**: done
- **Depends**: TASK-002
- **Source**: codebase-simplification.backend.design.md#p1-的局部复用边界, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08
- **Scenarios**:
- **Spec-Refs**: api/harness-api#RULE-api-002, auth/harness-auth#RULE-auth-001, persistence/harness-data#RULE-001, secret/harness-secret#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/console_platform/conftest.py, tests/console_platform/model_create_support.py, tests/console_platform/test_model_control_drain_concurrency.py, tests/console_platform/test_capacity_webchat_credential_api.py, apps/console-platform/backend/src/muad_console_platform/application/model_credential_service.py, apps/console-platform/backend/src/muad_console_platform/application/model_quota_service.py, tests/console_platform/test_capacity_webchat_credential_service.py, tests/console_platform/test_capacity_webchat_quota_groups.py, tests/console_auth/test_rbac.py, tests/acceptance/console_auth_flow/test_auth_acceptance.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/model_idempotency_repository.py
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
      "tests/console_platform/test_model_control_drain_concurrency.py",
      "tests/console_platform/test_capacity_webchat_credential_api.py",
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

- [x] 对照两端点锁序、事务和实际访问块，保持按租户存在性计数。
- [x] 不能同时证明等价与净收益则保留端点实现和反例。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T05:26:08.584Z] started tests=624f72879f0d

### Verification

- 复核 Console 两个创建入口、服务、读回执与写入顺序。ModelCreateReceipt 用当前 session 和端点指纹，先事务锁再读取，业务写、审计、回执在同一事务内。重放返回当前行，已软删报缺失。两端各自构造指纹、执行业务校验。生产物理净减 32 行。声明增加两端真实锁等待和凭据 API，并用其他租户已建账号的场景验证默认租户启动告警。
- [PG 对照](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.029-pg.json) 每类每版 200 次。额度组创建、重放与冲突的应用语句 6、3、2，逻辑块 13.52、4、2。凭据 7、3、2 与 18.36、6、4。两版顺序、访问块和 WAL 一致。创建 P95（毫秒）额度组 6.413 → 3.079、凭据 6.286 → 3.689。首个基线窗较慢，样本保留，不能将全部波动归因于复用。本项只计净减，不计降 IO。
- 两版分别在业务、审计、回执写后注入异常并回读，三表均零新增。模拟提交成功后丢确认、同键跨租户与端点、资源改值和软删、冲突、软删回执重新写入，逐组核回执仅存 ID。Ruff、严格类型检查通过。声明测试通过数据库阻塞关系校验同键等待，启动自检走两次真实服务。
- 2026-12-27T05:35:03.013Z PASS commands=2/2 executed=2 deduped=0 elapsed=31414ms tests=39808b16a50c head=b69a5b2a5b89 dirty=1 tests-changed
  - simplify-029-1 PASS exit=0
  - simplify-029-2 PASS exit=0
## TASK-030: 在一次受理的同一修订内复用完整设置解析

- **Status**: done
- **Depends**: TASK-014, TASK-019
- **Source**: codebase-simplification.backend.design.md#p1-的局部复用边界, codebase-simplification.backend.design.md#设置客户端与响应, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08
- **Scenarios**: S-01
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-004, api/harness-api#RULE-api-002, auth/harness-auth#RULE-005, im/harness-im#RULE-008, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_memory_redesign_proposals.py, tests/agent_runtime/test_memory_redesign_resume.py, tests/agent_runtime/test_memory_redesign_confirmation.py, tests/agent_runtime/test_memory_redesign_supervisor.py, tests/agent_runtime/test_memory_redesign_writes.py, tests/agent_runtime/test_context_memory.py, tests/agent_runtime/test_context_memory_budget.py, tests/agent_runtime/test_memory_observability.py, tests/agent_runtime/test_memory_tools.py, tests/agent_runtime/test_scheduled_v2_runtime_adapter.py, tests/agent_core/test_runner.py, tests/agent_core/test_openai_provider.py, tests/agent_runtime/memory_confirmation_support.py, tests/agent_runtime/test_runner_executor.py, tests/agent_runtime/test_learning_family_wiring.py, tests/agent_runtime/test_memory_redesign_snapshot.py, tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_capacity_webchat_history_queries.py, tests/agent_runtime/test_capacity_webchat_conversation_scope.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py, tests/agent_runtime/test_capacity_webchat_pool_snapshot.py, tests/agent_runtime/test_capacity_webchat_admission_release.py, tests/agent_runtime/test_capacity_webchat_admission_create.py, tests/architecture/test_learning_wiring_inventory.py, apps/agent-runtime/src/muad_agent_runtime/api/webchat_history.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/context_settings.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_uploads.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_conversations.py, apps/agent-runtime/src/muad_agent_runtime/application/run_admission.py, tests/agent_runtime/test_run_idempotency.py, tests/agent_runtime/test_capacity_webchat_upload_staging.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/agent_runtime/test_execution_defaults_settings.py, tests/agent_runtime/test_inbound_attachments.py, tests/agent_runtime/test_capacity_webchat_retention.py, tests/agent_runtime/test_platform_settings_source.py, tests/agent_runtime/test_console_client.py, tests/agent_runtime/test_memory_redesign_context.py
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
      "tests/agent_runtime/test_runner_executor.py",
      "tests/agent_runtime/test_learning_family_wiring.py",
      "tests/agent_runtime/test_memory_redesign_snapshot.py",
      "tests/agent_runtime/test_runs_api.py",
      "tests/agent_runtime/test_run_service.py",
      "tests/agent_runtime/test_capacity_webchat_history_queries.py",
      "tests/agent_runtime/test_capacity_webchat_conversation_scope.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_slots.py",
      "tests/agent_runtime/test_capacity_webchat_pool_snapshot.py",
      "tests/agent_runtime/test_capacity_webchat_admission_release.py",
      "tests/agent_runtime/test_capacity_webchat_admission_create.py",
      "tests/architecture/test_learning_wiring_inventory.py",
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
  },
  {
    "id": "simplify-030-model",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs", "-m", "not capacity_load",
      "tests/agent_runtime/test_memory_redesign_proposals.py",
      "tests/agent_runtime/test_memory_redesign_resume.py",
      "tests/agent_runtime/test_memory_redesign_confirmation.py",
      "tests/agent_runtime/test_memory_redesign_supervisor.py",
      "tests/agent_runtime/test_memory_redesign_writes.py",
      "tests/agent_runtime/test_context_memory.py",
      "tests/agent_runtime/test_context_memory_budget.py",
      "tests/agent_runtime/test_memory_observability.py",
      "tests/agent_runtime/test_memory_tools.py",
      "tests/agent_runtime/test_scheduled_v2_runtime_adapter.py",
      "tests/agent_core/test_runner.py",
      "tests/agent_core/test_openai_provider.py"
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

- [x] 记录前后请求、解析、读取和重取次数，核实际模型输入。
- [x] 无法保留冻结结果或错误优先级时维持原投影。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T06:45:14.616Z] started tests=915aacdeaaf9

### Verification

- 基线为 9acbd4bc96d5。新建在会话和容量校验后完整解析一次，执行、学习、上传、模型池与标题使用同一次尝试的结果。保留会话、容量、恢复记忆的局部校验，恢复仅在带上传时读取当前门控。完整学习设置的 14 叶独立冻结。未动日历、锁、合并受理请求或恢复策略。
- 030-http-diff.json 对照隔离 PostgreSQL、Runtime 回环 HTTP/SSE 和真实文件。两侧各 28 组新建与恢复，含 0、1、2、5、20 件，缺失、越权、过期落在首件、第二件与末件。定义、设置源及执行器为测试替身。新建成功无件完整解析 4→1，有件 5→1，上传拒绝 2→1。恢复无件 0、有件 1 不变。设置读取 27→27，完整解析合计 55→27。10 个成功请求原键重放读取设置和完整解析均为 0。快照哈希、事件、附件顺序、文件链接与校验次数一致。首请求 SQL 共 1,140→1,140，重放 30→30，无数据库收益。
- 独立 6 组重取和异常对照由 RunService、真实 AgentRunner、记录请求的模型替身和隔离数据库执行。修订倒退时两次取定义与设置均在事务外，完整解析 6→2，快照复用同一行，学习开关、检索数、原文和模型语言一致。原键重放未再读取。压缩、显式会话、容量和学习同时有错时逐层确认异常类型及错误优先级，6 组 SQL 共 130→130。
- 030-cpu.json 为同进程基线源码与候选纯投影配对，预热后交替 20 轮，每侧每轮 60 次。空、部分、完整文档各含无件与有件，六组线程 CPU 配对中位数降幅 69.5%～77.5%。完整文档无件中位数 204.87→56.65 微秒，有件 251.21→56.52 微秒。各组字段、哈希一致。回环每场景单样本含探针，不能据此推断线上吞吐或端到端分位。S-01 真实浏览器仍待人工验收。
- 上传登记复用原有登记与拒绝断言，保留越界、文件、元信息、错误参数及租户行数检查。通知清理保留五种状态、提交前后通知、分页水位、游标和回执检查。两个长用例 61→33 行、119→48 行。新增和修改函数均不超过 50 行。改动文件 Ruff、5 个生产文件严格 mypy、git diff --check 通过。
- 2026-12-27T07:02:56.891Z FAIL commands=0/1 executed=1 deduped=0 elapsed=169312ms tests=3a13ede1540c head=9acbd4bc96d5 dirty=1 tests-changed
  - simplify-030 FAIL exit=2

- 首轮 421 例通过、1 例失败。B-08 旧测试让真实 HTTP 返回 503 后期待重发。首需求 TASK-024 已把此类无法确认远端结果的调用归为 MODEL_CALL_OUTCOME_UNKNOWN。核对失败堆栈和基线的 OpenAICompatibleProvider、ModelAttempt.track、AgentRunner 均未改动，使用独立测试库，无本工作树残留进程。保留真实 503 单独断言原始异常、首包记忆和仅一次发送，改用可信 429 验证重试前重读，保留首包有旧记忆、第二包已删除和恰好两次发送。补充共享 HTTP 夹具消费方与内核传输回归。
- 030-groups.json 对照同一基线与候选。空值、非对象、未知键、多组错误和有效文档共 339 种，组合显式与指针会话、有无上传，1,356 组纯投影的值或异常类别、错误码、错误文本和异常链全部一致。
- 2026-12-27T07:11:54.633Z PASS commands=2/2 executed=2 deduped=0 elapsed=249636ms tests=4f60767a6592 head=9acbd4bc96d5 dirty=1 tests-changed
  - simplify-030 PASS exit=0
  - simplify-030-model PASS exit=0

- 第二次 code-flow task finish 的两条声明命令均通过。33 个文件分别通过 423、310 例，合计 733 例，0 失败、0 跳过。030-regression.json 留存首轮失败和复跑计数。改动测试文件原有 119 个顶层测试函数全部保留，另增 3 个函数、6 个实例。5 个生产文件净减 17 行，9 个测试与夹具文件净增 23 行，合计净增 6 行，文档单列。

## TASK-031: 核对 Fire 权威复查的两条分支与租约反转

- **Status**: done
- **Depends**: TASK-019
- **Source**: codebase-simplification.backend.design.md#p1-的局部复用边界, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.backend.design.md#53-未决问题
- **Scenarios**: S-06
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-006, worker/harness-worker#RULE-011, api/harness-api#RULE-001, api/harness-api#RULE-003, api/harness-api#RULE-004, time/harness-time#RULE-002, arch/harness-arch#RULE-014, logging/harness-log#RULE-002, test/harness-test#RULE-002, test/harness-test#RULE-003, test/harness-test#RULE-test-001
- **Paths**: tests/agent_worker/test_scheduled_v2_revisions.py, apps/agent-worker/src/muad_agent_worker/application/remote_cancellation.py, apps/agent-worker/src/muad_agent_worker/api/executions.py, tests/agent_core/adjudication/test_task_preflight_risk.py, tests/agent_core/adjudication/test_task_preflight.py, tests/agent_worker/test_worker_wakeup_loops.py, tests/agent_worker/test_scheduler.py, tests/agent_worker/test_schedule_hardening_faults.py, tests/agent_worker/test_schedule_hardening_concurrency.py, tests/agent_worker/test_scheduled_v2_quota.py, tests/agent_worker/test_schedule_queries_actions.py, tests/agent_worker/test_schedule_channel_admission.py, tests/agent_worker/test_scheduled_v2_lifecycle.py, tests/agent_worker/test_scheduled_v2_confirm_quota.py, tests/agent_worker/test_task_service.py, tests/agent_worker/test_submission_idempotency.py, tests/agent_worker/test_tenant_guard.py, tests/agent_worker/test_api.py, apps/agent-worker/src/muad_agent_worker/application/submissions.py, apps/agent-worker/src/muad_agent_worker/application/schedule_quota.py, apps/agent-worker/src/muad_agent_worker/application/task_command_preflight.py, apps/agent-worker/src/muad_agent_worker/application/schedule_lifecycle.py, apps/agent-worker/src/muad_agent_worker/application/schedule_confirm.py, apps/agent-worker/src/muad_agent_worker/api/tasks.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/api/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_worker/test_schedule_lease_fencing.py, tests/agent_worker/test_scheduler_misfire.py, tests/agent_worker/test_scheduled_v2_drafts.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_schedule_precheck_batch.py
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
      "tests/agent_worker/test_scheduled_v2_revisions.py",
      "tests/agent_core/adjudication/test_task_preflight_risk.py",
      "tests/agent_core/adjudication/test_task_preflight.py",
      "tests/agent_worker/test_worker_wakeup_loops.py",
      "tests/agent_worker/test_scheduler.py",
      "tests/agent_worker/test_schedule_hardening_faults.py",
      "tests/agent_worker/test_schedule_hardening_concurrency.py",
      "tests/agent_worker/test_scheduled_v2_quota.py",
      "tests/agent_worker/test_schedule_queries_actions.py",
      "tests/agent_worker/test_schedule_channel_admission.py",
      "tests/agent_worker/test_scheduled_v2_lifecycle.py",
      "tests/agent_worker/test_scheduled_v2_confirm_quota.py",
      "tests/agent_worker/test_task_service.py",
      "tests/agent_worker/test_submission_idempotency.py",
      "tests/agent_worker/test_tenant_guard.py",
      "tests/agent_worker/test_api.py",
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

先独立修复同一草稿不同幂等键并行确认可重复生效的缺陷。锁后强制从数据库刷新已加载草稿，保留幂等重放顺序、原始错误码、确认来源、事务、权限和提交后唤醒。只以该修复版作为后续等价精简的基准。

FEAT-07 · P1 · F11。仅评估 write_fire 中确实需要权威查询的两条路径能否共用 _authoritative_skip 及租约判定。锁外预检后锁内复核版本、下次时间、token、取消和数据库时钟。

C 版已在锁后授租并提交后唤醒。测量配额聚合的实际查询及扫描成本，保留预检失败、复核反转与重领。按所有者收口 Worker 的 confirm_schedule_draft、run_action、create_task、ScheduleConfirmService.confirm、ScheduleService.resume、SchedulerLoop._process_prepared。计划和单次执行共用远端取消派发，只在确有取消回执要写时读一次数据库时间。

- **Invariants / Failure cases**　INV-05，M15、M16。保留 operation → Schedule → Fire → 任务树 → 事件和发件的锁序。预拒转允许仍返回 PRECHECK_RACED_ALLOW 并按原条件重领。无 FIRE 或准入失败仍锁后取时。唯一触发、事件与进度同事务。
- **Verification**　T8 真实双调度者覆盖旧令牌、持锁过期、反向漂移、撤权、取消、夏令时、误触发、提交回滚及提示丢失。核预检无副作用、用户确认重检、实际 Fire 与执行、进度及回传次数。
- **Non-goals / Compatibility**　保留调度算法、授租策略及确认协议，只修正锁后读取旧草稿的缺陷。不能为少查省掉锁内复核。

### Checklist

- [x] 独立复现并修复并发确认，核对双会话不同键、同键重放、并发撤权、已消费及失败回滚。
- [x] 核对六个函数的命令预扫、租户、指纹、锁外准入、锁内复查和提交后副作用。
- [x] 核对每日配额的冷暖统计、同用户、不同用户及跨租户的实际计划与扫描成本。
- [x] 逐分支核锁等待、SQL、事件和用户可见历史。
- [x] 反转或回滚无法证明等价时保留两条原分支。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T06:45:32.484Z] started tests=174e500961cf

### Verification

- 031-old-race.json 记录原始反例。两个不同幂等键与不同用户消息引用请求同一份 PENDING 草稿，在锁外材料读取设置屏障后继续，两个请求均成功，Schedule、Revision、幂等记录各写两份，发出两次唤醒。

- 独立修复已复现的草稿并发缺陷。锁外预检令 ORM 持有旧实例，锁内查询刷新当前行后，双确认 200+409，计划、版本和首次响应各一，唤醒一次。预检中拒绝保留 REJECTED，返回 409。易主返回 404。后二者均零写计划、零唤醒。回执写前异常整笔回滚。14 个接口路径与原版 SQL 指纹、顺序、状态和唤醒一致。见 031-old-race、031-old 与 031-fixed 三份 JSON。
- 收口五处同键动作指纹和准入，任务创建保留原先的先读、保存点与并发重放。预扫在两个入口使用同一份冻结内容。草稿确认的预检与锁内目标复核分开，恢复保留准入前状态并在锁后比对。移除两个历史端点别名。远端取消在确认有端口及目标后再取时，暂停、恢复、取消的无目标样本 SQL 分别 13→12、14→13、13→12。其余 SQL 指纹顺序及业务结果相同，重放各 2 条。见 031-candidate、031-final。生产净减 48 行，10 文件严格类型检查通过。
- Fire 两条权威判定只在内存做合并实验。命中、预拒、迟拒、反转、租约过期、旧令牌、取消、准入失败、无 FIRE 九组对照修复版、合并试验、回退，之后用精简版调度器复验。语句数依次 9、8、10、12、8、8、6、10、6。SQL 指纹顺序、事件、进度、回传相同，反转仍二次核查、仅一次准入和唤醒。去重不能少查，函数仍 340 行，继续拆会触及本任务外的 Fire 写入和事件树，依 P1 收益约束保留两条原分支。见 031-fire、031-final-fire。
- 136 个计划、6,528 次触发、两个租户含同 ID 用户。八个同用户、八个不同用户和跨租户样本均一条聚合查询，新表未分析分别 223、1,794、301 逻辑块，分析后和预热分别 133、1,793、300 块。锁内配额另有用户锁。未清共享缓存，不将新表统计当作物理冷盘。详见 031-quota。锁等待与失败路径由声明并发回归保护，计时单列。
- 2026-12-27T07:07:21.689Z FAIL commands=0/1 executed=1 deduped=0 elapsed=160872ms tests=13e98a46a959 head=9acbd4bc96d5 dirty=1 tests-changed
  - simplify-031 FAIL exit=2

- 首次声明回归 349 通过、1 失败。新用例调用拒绝夹具时缺少必需的用户消息引用，返回 409。改为传独立消息并验证拒绝响应和最终状态。独立 PG 监视连接用 pg_blocking_pids 核到两次行锁等待，受控持锁约 125 ms。放行后未消费草稿成功并唤醒 1 次，拒绝草稿 409 且零唤醒。见 031-lock.json。
- 2026-12-27T07:14:55.007Z PASS commands=1/1 executed=1 deduped=0 elapsed=158814ms tests=13e98a46a959 head=9acbd4bc96d5 dirty=1 tests-changed
  - simplify-031 PASS exit=0

- 修正夹具后第二轮声明测试 350 例全部通过，无跳过。并发锁、SQL 和回执对照使用本地隔离服务。S-06 的用户人工验收待核。

## TASK-032: 按真实授权、聚合与回执验证 IM 局部复用

- **Status**: done
- **Depends**: TASK-020
- **Source**: codebase-simplification.backend.design.md#p1-的局部复用边界, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#失败与副作用矩阵, codebase-simplification.backend.design.md#33-架构与依赖
- **Scenarios**: S-05, E-03, E-04, B-01, B-04, B-05
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-002, im/harness-im#RULE-008, im/harness-im#RULE-010, im/harness-im#RULE-012, im/harness-im#RULE-015, im/harness-im#RULE-016, im/harness-im#RULE-017, auth/harness-auth#RULE-auth-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-007, worker/harness-worker#RULE-011, worker/harness-worker#RULE-012, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/acceptance/im_gateway/test_connector_primitives.py, tests/acceptance/im_gateway/test_authorization.py, tests/acceptance/im_gateway/test_connector_attachment_integrity.py, tests/acceptance/im_gateway/test_connector_failover.py, tests/acceptance/im_gateway/test_connector_lease.py, tests/acceptance/im_gateway/test_gateway_idempotency.py, tests/acceptance/im_gateway/test_execution_progress.py, tests/acceptance/im_gateway/test_runtime_stream.py, tests/acceptance/im_gateway/test_redis_degradation.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/agent_runtime/test_run_empty_reply.py, tests/im_core/test_inbound_publisher.py, tests/gateway/test_capacity_webchat_webchat_resource_api.py, packages/im-core/src/muad_im_core/streams.py, tests/gateway/test_msswweb_cached_resolution.py, tests/gateway/test_msswweb_chat_auth.py, tests/gateway/test_msswweb_surface.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, apps/im-gateway/src/muad_im_gateway/application/progress.py, apps/im-connector/src/muad_im_connector/outbound.py, packages/im-core/src/muad_im_core/ingress.py, packages/api-kit/src/muad_api/activity_messages.py, apps/im-gateway/pyproject.toml, uv.lock, tests/im_connector/test_runtime_inbound.py, tests/gateway/test_inbound.py, tests/gateway/test_scheduled_v2_wecom_flow.py, tests/im_connector/test_delivery_replay.py, tests/agent_worker/test_scheduled_v2_delivery.py, tests/agent_runtime/test_message_delivery_recovery.py, tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_channel_neutrality.py, tests/gateway/test_bind_command.py, tests/gateway/test_commands_integration.py, tests/gateway/test_message_routing_integration.py, tests/gateway/test_inbound_attachment_flow.py, tests/gateway/test_inbound_batch_failure.py, tests/gateway/test_inbound_concurrency.py, tests/gateway/test_execution_progress.py, tests/gateway/test_run_busy_activity_copy.py, apps/im-connector/src/muad_im_connector/runtime.py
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
      "tests/agent_runtime/test_human_question_single_delivery.py",
      "tests/agent_runtime/test_run_empty_reply.py",
      "tests/im_core/test_inbound_publisher.py",
      "tests/gateway/test_capacity_webchat_webchat_resource_api.py",
      "tests/gateway/test_msswweb_cached_resolution.py",
      "tests/gateway/test_msswweb_chat_auth.py",
      "tests/gateway/test_msswweb_surface.py",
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
  },
  {
    "id": "simplify-032-acceptance",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/acceptance/im_gateway/test_connector_primitives.py",
      "tests/acceptance/im_gateway/test_authorization.py",
      "tests/acceptance/im_gateway/test_connector_attachment_integrity.py",
      "tests/acceptance/im_gateway/test_connector_failover.py",
      "tests/acceptance/im_gateway/test_connector_lease.py",
      "tests/acceptance/im_gateway/test_gateway_idempotency.py",
      "tests/acceptance/im_gateway/test_execution_progress.py",
      "tests/acceptance/im_gateway/test_runtime_stream.py",
      "tests/acceptance/im_gateway/test_redis_degradation.py"
    ],
    "timeout": 1200,
    "parallel": false
  }
]
```

### Description

FEAT-07 · P1 · F15、G25、G26、G27、G28。无载荷和回复设置在先，/bind 单独处理，再评估 _resolve 共用判定。保留不同命令表和空迭代器。仅当等价时复用三处同步文本转换与已加载模板格式化，跨包采用时 Gateway 补直接依赖。

保留 C 版的普通与停止流隔离、部分成功、不可重发的未知结果、跨入口归属。MSSWWEB 与内建 WebChat 的通知路由分别核对。

- **Invariants / Failure cases**　INV-02、INV-06，M18、M19、M20，R1。Connector 按 route 聚合并物化，缺件整批不执行。Gateway 获权后才业务取件，撤权零引用和 Run。保留回复会话、上下文恢复和去重占位。发送未知不重发，迟到回执按目标、尝试与更新事实核实。
- **Verification**　T10、T11 测 None 为空字符串、其他非字节值取字符串、严格 UTF-8、坏字节、缺词和语言，旧确认语句、重入、租约转移、聚合失败、拒绝回执、暂存回收、部分送达及失联。核真实收件、每目标次数、状态与独立安装。
- **Non-goals / Compatibility**　不合并命令或进度模板、异步同名方法和 reply_store。Gateway 不接库。互斥分支不申报请求节省。

### Checklist

- [x] 分别裁决路由、文本与模板，不通过的保持原状。
- [x] 核失败重试仅限可恢复且已确认未发的目标，不重跑业务。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T07:07:29.559Z] started tests=a21c6a511c7e

### Verification

- 原入口和候选用同一组真实 handle 加受控的 Console、Runtime 和渠道各跑 210 组。含空载荷、设置失败、两类缺失身份、授权、撤权、解析失败、旧命令、首次和重领。状态、上下文复原、回复摘要、解析与业务调用计数相同。停止命令核实期间失权仍回执，普通消息仅保留占位。合并四处分支没有减少网络或数据库请求。
- G26 在 im-core 的 streams 中统一严格解码，3 处各 9 组。保留异步发送和回执仓储的空值差异。G28 在 api-kit 复用已加载文案的回退与格式化，45 组一致。进度模板与路径缓存独立，保留 G25 空迭代器及 G27 分批和执行差异。两份 032-before-probe、032-after-probe 逐项相同。生产净减 35 行，8 个生产文件严格类型检查通过。原超长回执和路由夹具按职责拆分，测试加 55 行。
- 2026-12-27T07:25:36.152Z FAIL commands=0/2 executed=1 deduped=0 elapsed=71049ms tests=81339ee5b6eb head=2ae5a56d885e dirty=1 tests-changed
  - simplify-032 FAIL exit=2
  - simplify-032-acceptance NOT-RUN

- 独立非编辑安装的 7 个分发包均通过依赖与导入检查，五个 Uvicorn 服务健康、就绪与指标均为 200，逆序停止。独立构建在临时工作树留下 build/lib 的源码副本，使单一入口架构断言同时查到源码与制品。首轮 274 通过、1 失败，验收命令未开始。逐文件核对副本与源文件一致，移至工作树外后再验，不改变断言或用例收集范围。
- 2026-12-27T07:29:45.701Z PASS commands=2/2 executed=2 deduped=0 elapsed=212037ms tests=81339ee5b6eb head=2ae5a56d885e dirty=1 tests-changed
  - simplify-032 PASS exit=0
  - simplify-032-acceptance PASS exit=0

- 第二轮 275 例相关回归与 132 例 IM 验收全部通过，无跳过。真实 PG、Redis、应用进程和企微本地 WS 探针覆盖文本及附件的完整与部分送达、失联、接管和幂等。对已确认失败且可恢复的目标单独重试，未知不重发。无仓外 IM 人工结论。

## TASK-033: 把审核策略的工具原名查找交给现有注册表

- **Status**: done
- **Depends**: TASK-010, TASK-011, TASK-012
- **Source**: codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#33-架构与依赖, codebase-simplification.backend.design.md#可执行的相关回归建议
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-007, snapshot/harness-snapshot#RULE-003, auth/harness-auth#RULE-auth-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_execution_audit.py, tests/agent_runtime/test_adjudication_high_risk_fail_closed.py, tests/agent_core/adjudication/test_e2e_pipeline_chain.py, tests/agent_core/adjudication/test_audit_wiring.py, tests/agent_core/adjudication/test_task_channel_policy.py, tests/agent_core/test_review_progress_state.py, tests/agent_core/test_failure_state.py, tests/agent_core/test_recovery_states.py, tests/agent_core/test_termination_snapshot.py, tests/agent_worker/test_scheduled_v2_async_resume.py, packages/agent-core/src/muad_agent_core/agent/termination.py, packages/agent-core/src/muad_agent_core/agent/failure.py, packages/agent-core/src/muad_agent_core/tools/registry.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_core/test_scheduled_v2_kernel_ports.py, tests/agent_core/adjudication/test_agentic_mcp_adjudicator_filter.py, tests/agent_core/adjudication/test_policy_trigger.py, tests/agent_runtime/test_command_review_resume_replay.py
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
      "tests/agent_runtime/test_execution_audit.py",
      "tests/agent_runtime/test_adjudication_high_risk_fail_closed.py",
      "tests/agent_core/adjudication/test_e2e_pipeline_chain.py",
      "tests/agent_core/adjudication/test_audit_wiring.py",
      "tests/agent_core/adjudication/test_task_channel_policy.py",
      "tests/agent_core/test_review_progress_state.py",
      "tests/agent_core/test_failure_state.py",
      "tests/agent_core/test_recovery_states.py",
      "tests/agent_core/test_termination_snapshot.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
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

复核 Agent Core 失败状态的序列化及恢复和 Worker 的 agentic 调用边界，保留中断、未决工具和恢复语义。

- **Invariants / Failure cases**　INV-01、INV-02，R1。只有原逻辑中名称未登记才得到 None。保留严格 get 的 ToolNotFoundError、供应商映射、审查拒绝和允许范围，不屏蔽其他异常。
- **Verification**　T1 对照已登记、未登记、同工具供应商别名、冻结后无权限和审批恢复。核两宿主决策、审计和实际派发次数，复查零新增 IO 和净减。
- **Non-goals / Compatibility**　不改变注册、审批、模型名映射或恢复协议，不重复计入并行公共包抽取。

### Checklist

- [x] 核对两个调用的实际查找语义和坏输入。
- [x] 原名与供应商名不能混用，差异未解时保留原边界并记录。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T06:13:46.180Z] started tests=a6ac8b54d3e2

### Verification

- G03 两端原闭包均仅处理注册表原名缺失。直接传 `ToolRegistry.find`，严格 `get`、供应商别名、冻结白名单和审批回放各走原路径。查字典和恢复状态均纯内存，未增网络、SQL 或任务。SO 和内置后端只装配一种，MCP 仍由各宿主解析。四处把空对象或 None 充当注册表的测试换为真实实例。
- [首次测量](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.033-initial.json)中空、带内容快照的中位 CPU 约上升 3.7%、2.5%。空快照直接使用默认状态，按现有集合与操作映射过滤来源，取消二次构造操作键集合。[复测](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.033-probe.json)用原闭包与同进程新实现交替 20 对，每组 20,000 次。命中 33.58 → 23.15 ns，未命中 272.98 → 23.70 ns，供应商别名 272.32 → 22.10 ns，不可哈希输入仍抛类型错误。空与带内容快照恢复 2.01 → 0.84、6.16 → 6.12 μs，后者差值小，不外推整链收益。
- 2,050 组快照重编码与 1,152 次状态推进逐项相同。保留首个失败来源、交付顺序、过期来源过滤、审核摘要和未决状态。Worker 同一事件入口复用准备、拒绝、重放事实，保留 Hook 改写前后的参数差异。改动的四个测试文件原有 74 个测试函数和 311 个 assert 全部保留，新增原名与供应商名隔离断言。
- 2026-12-27T06:23:28.328Z PASS commands=1/1 executed=1 deduped=0 elapsed=26553ms tests=042056294e85 head=f8906070f87a dirty=1 tests-changed
  - simplify-033 PASS exit=0

- 声明测试通过 251/251。白名单外请求调用审核官 0 次，白名单内拒绝 1 次审核且处理器 0 次，批准与拒绝的已裁决请求均不重复送审，两端的审核字段、拒绝标记和挂起后续接验证通过。生产净减 66 行，测试净减 120 行。

## TASK-034: 复核上期已移除的四项与现存四处 Python 删除候选

- **Status**: done
- **Depends**: TASK-013, TASK-015, TASK-016, TASK-017, TASK-021, TASK-022, TASK-029, TASK-030, TASK-031, TASK-032, TASK-033
- **Source**: codebase-simplification.backend.design.md#19-项发现与处置, codebase-simplification.backend.design.md#28-组函数体复核, codebase-simplification.backend.design.md#代码计量和删除证明, codebase-simplification.backend.design.md#41-部署架构, codebase-simplification.backend.design.md#42-发布与回滚, codebase-simplification.backend.design.md#53-未决问题
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-002, im/harness-im#RULE-im-002, snapshot/harness-snapshot#RULE-003, persistence/harness-data#RULE-001, worker/harness-worker#RULE-worker-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/sql_capture.py, tests/console_platform/test_execution_export_repository.py, tests/agent_worker/test_task_heartbeat_folding.py, tests/agent_worker/test_task_executor.py, tests/agent_worker/test_task_event_group_boundaries.py, tests/agent_worker/test_scheduled_v2_claim.py, tests/agent_runtime/test_workspace_lifecycle_transactions.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py, tests/agent_runtime/test_message_delivery.py, tests/agent_runtime/test_memory_injection_attribution.py, tests/agent_runtime/test_local_skill_wait_foundation.py, tests/agent_runtime/test_local_skill_wait.py, tests/agent_runtime/test_human_input_resolution_context.py, tests/agent_runtime/test_finalize_run_sql.py, tests/agent_runtime/test_finalize_failed_append_many.py, tests/agent_runtime/test_event_tail_batching.py, tests/agent_runtime/test_event_group_boundaries.py, tests/agent_runtime/test_context_protection.py, tests/agent_runtime/test_context_builder_retention.py, tests/agent_runtime/test_clock_and_checkpoint_folding.py, tests/agent_runtime/test_capacity_webchat_upload_staging.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py, tests/agent_runtime/test_capacity_webchat_history_queries.py, tests/agent_runtime/test_capacity_webchat_activity_read.py, tests/agent_runtime/test_background_read_batching.py, tests/agent_runtime/test_attachment_tools.py, tests/agent_runtime/test_attachment_task_owner.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_queries.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, tests/agent_core/test_skill_executor.py, tests/agent_core/test_outcome_parser.py, tests/agent_runtime/test_skill_output_boundary.py, tests/agent_worker/test_agentic_artifact_parity.py, tests/agent_runtime/test_command_review_resume_replay.py, tests/agent_core/test_failure_state.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/delivery/service.py, apps/im-connector/src/muad_im_connector/channels/wecom/adapter.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_store.py, packages/agent-core/src/muad_agent_core/agent/recovery.py, packages/agent-core/src/muad_agent_core/agent/termination.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_context.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_tools.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_channel_neutrality.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/gateway/test_wecom_outbound_upload.py, tests/agent_runtime/test_model_control_cleanup_capacity.py, tests/agent_core/test_recovery_states.py, tests/agent_core/test_termination_snapshot.py, tests/agent_runtime/test_memory_context.py, tests/agent_runtime/test_memory_tools.py, tests/platform_sdk/test_platform_session_report.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py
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
      "tests/console_platform/test_execution_export_repository.py",
      "tests/agent_worker/test_task_heartbeat_folding.py",
      "tests/agent_worker/test_task_executor.py",
      "tests/agent_worker/test_task_event_group_boundaries.py",
      "tests/agent_worker/test_scheduled_v2_claim.py",
      "tests/agent_runtime/test_workspace_lifecycle_transactions.py",
      "tests/agent_runtime/test_scheduled_v2_task_artifacts.py",
      "tests/agent_runtime/test_message_delivery.py",
      "tests/agent_runtime/test_memory_injection_attribution.py",
      "tests/agent_runtime/test_local_skill_wait_foundation.py",
      "tests/agent_runtime/test_local_skill_wait.py",
      "tests/agent_runtime/test_human_input_resolution_context.py",
      "tests/agent_runtime/test_finalize_run_sql.py",
      "tests/agent_runtime/test_finalize_failed_append_many.py",
      "tests/agent_runtime/test_event_tail_batching.py",
      "tests/agent_runtime/test_event_group_boundaries.py",
      "tests/agent_runtime/test_context_protection.py",
      "tests/agent_runtime/test_context_builder_retention.py",
      "tests/agent_runtime/test_clock_and_checkpoint_folding.py",
      "tests/agent_runtime/test_capacity_webchat_upload_staging.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_slots.py",
      "tests/agent_runtime/test_capacity_webchat_history_queries.py",
      "tests/agent_runtime/test_capacity_webchat_activity_read.py",
      "tests/agent_runtime/test_background_read_batching.py",
      "tests/agent_runtime/test_attachment_tools.py",
      "tests/agent_runtime/test_attachment_task_owner.py",
      "tests/agent_core/test_skill_executor.py",
      "tests/agent_core/test_outcome_parser.py",
      "tests/agent_runtime/test_skill_output_boundary.py",
      "tests/agent_worker/test_agentic_artifact_parity.py",
      "tests/agent_runtime/test_command_review_resume_replay.py",
      "tests/agent_core/test_failure_state.py",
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
    "timeout": 1200,
    "parallel": false
  }
]
```

### Description

FEAT-08 · F17、NFR-02、NFR-03。按 C-F17.json 核实第一需求已移除的 _fire_payload、page_fires、_visible_ids、_completed_content，只回归现有调用，不计本期减量。逐个反查 _route_input、_degrade_to_fetch_link、_tool_error_code、list_settled_tombstones。静态和动态入口、路由、导出、部署、配置、脚本、夹具和仓外调用证据齐全才删除。

同一恢复事实共用产物引用、数量与失败记录的过滤，独立校验内容和错误。Worker 内共享摘要，分别保留与 Core 的空值和类型处理。记忆候选只复用记录投影。SQL 监听改由直接依赖测试辅助文件，退出及异常均卸载。按 C 的变更函数清单核对函数长度。超长的模型容量、Worker API、测试按职责拆分，禁止挤行。锁与权限边界在同一事务中保留。

- **Invariants / Failure cases**　INV-07，M22，R1、R3。保留 page_schedules、fire_history、_degrade_to_fetch_link_to_target 和 list_due_tombstones。G04、G09、G20、G21、G23、G25 的服务任务、时钟、会话、池、不同构造及空迭代器各有职责。
- **Verification**　T11 结合读 API、企微降级与清理测试，按实际依赖逐服务导入、启动和关闭。F16 其余项以 T1 和恢复、记忆测试对照 registration_failures 过滤、记忆投影和平台摘要的字段、限长、错误与恢复含义。
- **Non-goals / Compatibility**　无仓外证据则保留对应入口。无同义证明不合并 F16 其余项。禁止删有效导出、反射入口或靠迁移目录抵减行数。

### Checklist

- [x] 列出每一项的引用证据、决定和保护测试，核本批前后导出及实际入口。
- [x] 逐项复核保留职责，交付可撤回的删除差异或无法删除的证据。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T07:33:51.686Z] started tests=65ded05c51b4

### Verification


- 2026-12-27T07:47:09.088Z FAIL commands=0/1 executed=1 deduped=0 elapsed=239137ms tests=da8bc1ca74af head=b69a5b2a5b89 dirty=1 tests-changed
  - simplify-034 FAIL exit=2

- 首轮 908 例中 904 通过、4 失败。三处心跳夹具继承了生产明确跳过的 NullCancelHintStore，改用独立实现的记录器，挂起场景加有界等待以证明探针已开始。另一个跨会话游标用例仍用早期的单个 agent_id。C 的 Runtime 历史读取已要求 agent_ids，旧用例在授权前 422。按现有内网接口传授权范围，保留 400、CURSOR_AHEAD、本会话成功以及跨用户空列表与未读数断言，不更改外部协议。
- 2026-12-27T07:52:57.709Z PASS commands=1/1 executed=1 deduped=0 elapsed=230935ms tests=da8bc1ca74af head=b69a5b2a5b89 dirty=1 tests-changed
  - simplify-034 PASS exit=0

- 第二轮声明测试 44 文件、908 例全部通过，无跳过。变更的 9 个生产文件严格类型检查通过。测试额外按严格模式单独检查，旧诊断 513 → 462，无新增，仍有遗留，不作全仓类型通过结论。
- [逐项引用](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.034-refs.json)覆盖 3,149 个文本文件。F17 前四项在 C 已不存在，未计本次收益。其余四个候选各仅命中定义，未发现直接调用、静态导出、固定反射名、配置注册或公开发布入口。不能排除动态拼接与仓外消费，全部保留。page_schedules、fire_history、_degrade_to_fetch_link_to_target、list_due_tombstones 分别命中 3、5、3、6 处，保留读接口、企微降级与清理路径。各宿主关闭、数据库时钟、会话、引擎、构造和空迭代也保留，理由见 G04、G09、G20、G21、G23、G25。
- F16 在现有 Core termination 统一注册失败、产物引用及必需件数，恢复与检查点复用，工具诊断保留脱敏和限长。Runtime 记忆行投影和 Worker 平台摘要各由两个调用方复用。[原版](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.034-before.json)与[候选](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.034-after.json)对照 577 组，含注册 32、引用 53、记忆 162、摘要 105、恢复 225。返回及异常签名一致。Worker 与 Core 摘要 13 组不同，保留空报告前缀和 dict 限制。
- 21 份测试复用 tests/sql_capture.py 监听及异常卸载。[覆盖映射](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.034-scope.json)中顶层测试 483 → 486，断言 2,575 → 2,583，两个消费者的非空断言共用后仍逐例执行。38 文件的生产与测试分别净减 111 和 294 行。先前的临时构建缺 Python 版本文件，离线缓存无法满足默认解释器。固定项目 3.12 后[七包隔离安装](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.034-install.json)、依赖和导入通过，[五进程](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.034-lifecycle.json)健康、就绪及指标均返回 200，逆序停止。均未调用真实仓外 IM。

## TASK-035: 先迁移样式契约再裁决占位页和双语词条

- **Status**: done
- **Depends**: TASK-024, TASK-025, TASK-026, TASK-027, TASK-028
- **Source**: codebase-simplification.frontend.design.md#43-验证与回退, codebase-simplification.frontend.design.md#42-未决问题, codebase-simplification.frontend.design.md#36-状态与数据流, codebase-simplification.backend.design.md#代码计量和删除证明, codebase-simplification.frontend.design.md#不变量与违规处理, codebase-simplification.frontend.design.md#失败与副作用矩阵
- **Scenarios**:
- **Spec-Refs**: ui/harness-ui#RULE-ui-001, ui/harness-ui#RULE-003, frontend/harness-frontend#RULE-front-001, i18n/harness-i18n#RULE-i18n-001, e2e/harness-e2e#RULE-e2e-001, test/harness-test#RULE-test-001
- **Paths**: tests/frontend/test_skill_user_scope_contract.py, tests/frontend/test_webchat_code_splitting.py, tests/frontend/test_skill_module_contract.py, apps/console-platform/frontend/src/pages/PlaceholderPage.tsx, apps/console-platform/frontend/src/modules/skill-management/SkillPage.tsx, apps/console-platform/frontend/src/main.tsx, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/frontend/test_ui_style_contract.py, tests/frontend/test_audit_page_contract.py, tests/frontend/test_capacity_webchat_chat_route.py, tests/frontend/test_skill_management_ui.py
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
      "tests/frontend/test_skill_user_scope_contract.py",
      "tests/frontend/test_webchat_code_splitting.py",
      "tests/frontend/test_skill_module_contract.py",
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

- [x] 先记录 V5 断言等价证据，再核删除条件。
- [x] 保留动态和仓外引用结论、构建差异及回退验证。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T06:59:50.126Z] started tests=60271c352de9

### Verification

- V5 先迁再删。基于 `6c0f725ba` 提取样式测试原断言，逐页移除 PageHeader、PageSection，加入禁用 PageCard，分别去掉暗色入口、三个主题标记或品牌，原版与迁移版都能拒绝原有违规。原版仅留导入也会通过，现对 Skill、Agent、User 三个业务页检查 JSX 开标签，六个仅留导入的变体均被拒。审计真实路由及防退回占位页断言保留，原四份测试的 53 个测试函数及参数化装饰器保持，沿用相同筛选、环境和禁跳过要求，另加技能契约、真实 React 和 Vite 拆包回归。
- 独立排查。对 261 个 TS/TSX 文件核对 AST 及全仓引用。`main.tsx` 经 `App` 指向 14 个固定懒加载模块，无变量导入或通配导入。占位页无路由、重导出或调用方。除自身及双语声明，`page.placeholder`、`page.planned`、`page.plannedHint` 各无使用，两个无固定前缀的模板参数由 schedule 和 task 域传入，设置元数据来自后端 platform_settings_catalog，菜单及错误映射均无 page 前缀。
- 对外边界。前端包 private，无模块发布入口或导出表。两套 Console 镜像均以 Vite dist 提供站点，静态服务只暴露构建产物，无该页面或独立语言包接口。基线入口仅内嵌上述三键的双语定义，未发现约定的仓外消费入口。未发布的私人源码副本无法盘点。
- 使用 Node 24.17.0、TypeScript 5.9.3 顺序执行原版、候选、回退、再应用的类型检查、Vite 正式构建及国际化检查。每种语言 2559 → 2556 → 2559 → 2556 键，四次均为 64 个文件。原版 4,878,209 字节，候选 4,877,860 字节。按同名同类资产逐一映射内容哈希后，全部字节差异仅为三键的六个定义（349 字节），14 个懒加载目标保持。回退和再应用分别完整复现原版和候选，逐文件 SHA-256 一致。未改业务接口、数据库读写或事件，未单独进行浏览器人工验收或数据库压测。
- 删除未接入产品的 TSX 21 行，测试净增 1 行，合计净减 20 行。双语 JSON 删 6 行，排除在计量外。
- 声明测试实际收集并执行 73 例，原 54 例与追加 19 例全部通过，零跳过。
- 2026-12-27T07:12:15.993Z PASS commands=1/1 executed=1 deduped=0 elapsed=21158ms tests=79762ef3a99c head=6c0f725ba688 dirty=1 tests-changed
  - simplify-035 PASS exit=0

## TASK-036: 用最初基线验收完整候选、净减量与回退

- **Status**: done
- **Depends**: TASK-034, TASK-035
- **Source**: codebase-simplification.backend.design.md#验证环境, codebase-simplification.backend.design.md#数据库-io-与性能验收nfr-07nfr-08, codebase-simplification.backend.design.md#代码计量和删除证明, codebase-simplification.backend.design.md#41-部署架构, codebase-simplification.backend.design.md#42-发布与回滚, codebase-simplification.backend.design.md#53-未决问题, codebase-simplification.frontend.design.md#性能与资源, codebase-simplification.frontend.design.md#43-验证与回退
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, S-06, E-01, E-02, E-03, E-04, B-01, B-02, B-03, B-04, B-05
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-002, test/harness-test#RULE-001, test/harness-test#RULE-002, e2e/harness-e2e#RULE-e2e-001, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: tests/capacity/webchat_seed.py, tests/frontend/test_scheduled_v2_workspace.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_async_skill_background_task_center_ui.py, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_capacity_webchat_chat_auth_state.py, tests/gateway/test_msswweb_cached_resolution.py, tests/gateway/test_msswweb_chat_auth.py, tests/gateway/test_msswweb_surface.py, tests/acceptance/msswweb/test_auth_surface.py, tests/acceptance/msswweb/test_conversation_boundaries.py, tests/acceptance/msswweb/test_cross_user_isolation.py, tests/acceptance/msswweb/test_full_conversation.py, tests/acceptance/msswweb/test_identity_api.py, tests/acceptance/msswweb/test_platform_config_isolation.py, tests/capacity/report.py, tests/capacity/slo.py, scripts/capacity/PLAYBOOK.md, tests/capacity/test_capacity_tooling.py, tests/capacity/test_capacity_webchat_capacity_report.py, tests/capacity/test_capacity_webchat_load_driver.py, tests/architecture/test_import_direction.py, tests/architecture/test_im_gateway_boundaries.py, tests/architecture/test_channel_neutrality.py, tests/frontend/test_capacity_webchat_browser_harness.py, tests/frontend/test_e2e_suite_contract.py, tests/frontend/test_ui_style_contract.py, tests/frontend/test_audit_page_contract.py, tests/frontend/test_capacity_webchat_chat_route.py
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
      "tests/frontend/test_scheduled_v2_workspace.py",
      "tests/frontend/test_capacity_webchat_message_history_ui.py",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py",
      "tests/frontend/test_async_skill_background_task_center_ui.py",
      "tests/frontend/test_scheduled_v2_task_center_ui.py",
      "tests/frontend/test_capacity_webchat_chat_auth_state.py",
      "tests/gateway/test_msswweb_cached_resolution.py",
      "tests/gateway/test_msswweb_chat_auth.py",
      "tests/gateway/test_msswweb_surface.py",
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
  },
  {
    "id": "simplify-036-msswweb",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--",
      "--tb=short",
      "-rs",
      "tests/acceptance/msswweb/test_auth_surface.py",
      "tests/acceptance/msswweb/test_conversation_boundaries.py",
      "tests/acceptance/msswweb/test_cross_user_isolation.py",
      "tests/acceptance/msswweb/test_full_conversation.py",
      "tests/acceptance/msswweb/test_identity_api.py",
      "tests/acceptance/msswweb/test_platform_config_isolation.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-01、FEAT-08 · NFR-01～NFR-08。复用初始输入，独立恢复基线和只含已采纳变更的完整候选。汇总逐项决定、覆盖映射和成本，复跑全链路对照与回退，给出通过、未通过及证据缺口。

C、D 分别从同一数据和工作区种子准备，按两种顺序复算。除 T6 外单列空闲、固定速率、聊天、标读、入口与外部 BFF。缺用户实机与外部联调证据须如实标识。

- **Invariants / Failure cases**　INV-01～INV-07，UI-01～UI-06，M22，R1、R2、R3。完整候选须可读基线状态，回退版本能读候选落盘事实。排空旧持有者再切换。同键重放不得重复启动、发送或删除。泄漏、漏项、回退和缺样均阻止交付。
- **Verification**　快测只保护采集、报告和边界。另复核 T1～T11、V1～V5 逐批证据，执行真实多副本交替对照、故障和回退演练。按 15 个场景逐一核人工记录，核对实际交付次数、数据、资源与用户可见结果。
- **Non-goals / Compatibility**　不合并其他需求的收益，不放宽阈值，不清队列、删数据或重发未知结果。此项不替代用户验收、代码审查和归档。

### Checklist

- [x] 对照主路径实降、其余零回退与全期正净减，列出 50% 目标差值和剩余风险。
- [x] 提交原始样本、失败轮、撤回后复测、隔离安装、切换与回退演练的[脱敏位置](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.evidence.csv)。
- **未通过**　工作区固定放行每成功逻辑块上升，部分场景性能回退。15 项[人工记录](codebase-simplification.scenarios.md)及仓外渠道联调待验，不满足合入、发布和归档条件。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T07:53:35.266Z] started tests=291e867e0405

### Verification

- 实施前依赖已全部通过。启动提示此前批次的四个前端测试在主工作区已有变更，按用户要求保留第二需求未提交状态。追加 028 的六份界面回归，MSSWWEB 仍单独校验。按 T1～T11 和 V1～V5 核对 [102 条声明映射](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.036-coverage.csv)，涉及 100 个不同测试文件。
- 两份容量用例共用真实建数、会话交换与现有探针助手。保留不同限额、记忆策略、入口、模型配置与输入，凭据回填异常也拆栈。报告拆分工作量、执行和 PG 事实。相对 C，两测试减 323 行，共用助手新增 175 行。[纯报告输入和断言](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.036-fixtures.json)中 24 个调用点展开 26 组，逐字段摘要相同。两个文件各 13 个测试函数、装饰器和测试函数内断言表达式相同。此检查不代替真实服务。
- [C](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.routes-C.json) 与 [D](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.routes-D.json) 分别启动路由探针。两种开关状态下的 OpenAPI 摘要相同，14 条聊天路由、11 条任务和草稿路由、12 个模型一致。BFF 指南、14 个处理器、四处挂载和 active_run 字段未变。所核 10 模块仅 webchat_config 中两种设置类型的导入归属发生变化，移除此导入后语法树一致，见[逐模块摘要](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.CD-contract.json)。仓外消费端尚未联调。
- 2026-12-27T09:27:56.781Z PASS commands=2/2 executed=2 deduped=0 elapsed=168336ms tests=5b0713ef42d7 head=b69a5b2a5b89 dirty=1 tests-changed
  - simplify-036 PASS exit=0
  - simplify-036-msswweb PASS exit=0

- 两条声明分别通过 306、43 例，失败、报错和跳过均为零。36 项共 46 条命令、8,341 次测试执行，含重复用例。11 批另有集成验证。见[逐项状态](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.verified.csv)、[命令计数](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.test-counts.csv)和[整版对比](../../../../../.data/acceptance/codebase-simplification/archived-test-reports/codebase-simplification.comparison.md)。D 的 2,778 个计量文件与最终工作区逐个比对，摘要一致。
- [代码量](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.D-size-C.csv)从 779,282 行到 777,614 行，物理净减 1,668 行，可计净减 878 行，距 50% 目标还差 388,763 行。跨服务同形实现由 26 组降至 9 组。生产可计减 1,478 行，测试可计增加 605 行，其他可计减 5 行。
- [工作区](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.WS-pairs.csv)两版共 1,792 个任务完成业务对账。固定放行每成功逻辑块增加 8.40%，吞吐下降 8.94%，P95 上升 12.39%。[聊天与调度](../../../../../.data/acceptance/codebase-simplification/archived-test-reports/codebase-simplification.CD-audit.md)四轮保留所有样本。64 并发聊天每版成功 2,048/2,048，流结束 P95 从 2,672.19 降至 2,461.43 毫秒，逻辑块增加 0.92%。16 并发、空闲与浏览器直达、刷新等仍有回退或波动。独立 TASK-013 和整版均未达放行要求。
- 前两次切换分别出现[会话读取 500](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.036-rollback-failure1.json)和[交换超时](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.036-rollback-failure2.json)。核对 Pod 与实际服务可达性后，[C → D → C](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.CD-rollback.json)三次重放无额外模型调用，回退后读到六条消息和三份原附件。两方向均曾短暂不可达，保留风险。已将[本地验收环境](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.036-restored.json)恢复为第一需求 C 版和原数据库配置。
- [复算](../../../../../.data/acceptance/codebase-simplification/archived-test-reports/codebase-simplification.replay.md)与[证据索引](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.evidence.csv)归入本需求。未执行 15 项人工场景和仓外 BFF 联调，未确认真实终端的送达次数。声明测试通过仅代表所列命令，整版验收未通过，等待功能验收与代码审查。
