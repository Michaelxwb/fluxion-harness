---
{"version":1,"requirement":"agent-loop-performance"}
---
# Tasks: AgentLoop 与 IM Gateway 的端到端效率与可靠性

[PRD v1.2](agent-loop-performance.prd.md) · [整体与后端设计 v0.4](agent-loop-performance.backend.design.md) · [WebChat 前端设计 v0.4](agent-loop-performance.frontend.design.md) · [21 个人工验收场景](agent-loop-performance.scenarios.md) · [当前代码复核](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.review.md)

**执行顺序与交付判定**

按 PRD §5.1 的生产副本配置，Runtime 和 Worker 各 Pod 硬限 1 核和 2 GiB。Runtime 短对话和 Worker 持续积压都须提高成功吞吐并降低每次成功的全链路 PG 逻辑块访问。空闲后 8 条任务的到期至完成 P95 须下降。长流满载时停止命令开始处理的 P95、8 助手千条计划首页与徽标每次成功的下游 PG 逻辑块访问量也须下降。正确性和逐场景零回退是硬门槛，整体 10 倍单列为挑战目标。

| 批次 | TASK | 需求 | 本批要回答的问题 |
|---|---|---|---|
| 一 | 001–005 | US-03 · FEAT-05、FEAT-16 计量 · NFR-01 至 NFR-04、NFR-06 | 能否区分已有优化与新增收益，复算 CPU、PG、真实等池和吞吐并重跑基线 |
| 二 | 006–010 | US-01、US-02 · FEAT-01 · NFR-05 | 批准后中断、重复调用 ID、变参与换入口是否仍能防止重复写 |
| 三 | 011–015 | US-02 · FEAT-02、FEAT-03 · NFR-02、NFR-05 | Worker 能否持续领取、按时触发并为每项应回传终态提供唯一回执 |
| 四 | 016–018 | US-01、US-03 · FEAT-04、FEAT-06 · NFR-03、NFR-05 | 多次窗口淘汰是否漏消息，旧回收、队头锁和直领是否损害续跑 |
| 五 | 019–022 | US-01、US-02 · FEAT-07 · NFR-04、NFR-05 | 结果能否按真实归属一次消费，分页与空扫能否降低读写 |
| 六 | 023–029 | US-01 至 US-03 · FEAT-08 · NFR-02 至 NFR-05 | 模型接管是否安全，哪些实测热点可减少每轮固定开销 |
| 七 | 030 | FEAT-01 至 FEAT-08 · NFR-01 至 NFR-05 | 固定原入口，对照 A 与仅改执行链路的 B，冻结可复跑的 B |
| 八 | 031–038 | US-01、US-02、US-04、US-05 · FEAT-09 至 FEAT-12、FEAT-16 | 双副本能否保序，重领能否核实原指令、受理与交付，订阅交接及上传中断能否恢复 |
| 九 | 039–047 | US-01 至 US-05 · FEAT-13 至 FEAT-16 | 能否降成本并保证撤权后读写安全、单次响应一致、深链无重复读取和小请求零回退 |
| 十 | 048 | FEAT-01 至 FEAT-16 · NFR-01 至 NFR-06 | 分别核验 A/B、B/C、A/C、真实收件与全部人工场景，能否满足合并后的全部交付条件 |

**依赖与证据**　Depends 表示前置交付。按设计 §3.3 分批验证，批内无依赖的任务可独立验证，共用文件由同一工作区顺序整合。020 的历史核验只阻塞列表切换，030 须复核最终采用的单一查询方案。单项验证回归、故障反例及局部成本，每批与上一版仅对照受影响场景。005 冻结统一计量和含已有业务补丁的 A，030 完整对照 A/B 并冻结执行候选 B。048 核验 A/B 证据，完整实测 B/C 与 A/C，C 包含入口、投递和读取改动。构建、环境、采集器、输入或判定口径漂移时整对重测。每项在 Verification 记录复现、命令、样本、差异、失败轮和脱敏证据位置。前批回退单独定位，不能由后批抵消。集群、卷及 PG 权限、模型额度或样本不足时保留可复跑输入，局部诊断可继续，相应正式结论保持未通过。

**验收与隔离**　Tests 各调用一次现有 pytest 封装，先补能使错误实现失败的用例，按层级标注。联测用已迁移的隔离基础库、可克隆测试库的账号、独占 Redis 和真实 HTTP。Worker 会话夹具先检查基础库。集群用例另核实隔离的 Redis Cluster 种子。先排除残留服务，禁用共享开发库。跳测、无用例或缺依赖均不得计成功。`task finish` 只验证声明的回归，自动勾选不代表实测通过。长时对照和故障实验分窗执行，浏览器由人工照场景文档独立记录，最终分别给出结论。

**共用约束**　按设计 §3.4–3.7 核对每个副作用前的失败和提交后崩溃。租户及原归属贯穿查询、重放和清理，参数化 SQL，锁外执行外部调用，模型控制保留既有共享锁原子预占例外。保持强类型、显式错误处理和单一职责，每函数至多 50 行。沿用现有共享包、HTTP、事件、索引及 Redis 提示，无迁移、双写、新服务、跨请求缓存或兼容层。不重做长耗时 Skill 与工具包抽取，不改部署、配额、授权或渠道策略。禁止导出正文、凭据、原始 SQL、环境变量与异常输入。

**分工与切换**　010 核实工具是否允许再次发送，033–035 核实实际入队、分项与审计。014–015 负责调度，040–043 负责任务中心读取和已有回答的授权。016 处理 Run 正文，036–037 处理用户通知。031 统一受理分类，032 处理顺序及停止，045 调整分池调用并沿用 005 测点。复用同一停止命令判定、分片选择和共享快照实现。切换前按设计 §4.3 核实未决项，旧计数按原 TTL 到期，不双读或复制。G 不持库，按 API-09 同步切换通知订阅与浏览器，保留业务载荷、渠道窗口、撤权与已读边界，不扩展 Worker 的 `ask_user`。

**规范变更**　仅 001、014 声明规则增量。归档时同步核对对应 Conventions 的正反例。Console 单副本出现在示例中，规则增量无法直接替换示例正文。保留原示例的校验，注明其适用的 profile。

## TASK-001: 按目标配置核验生产副本、进程与采样覆盖

- **Status**: done
- **Depends**:
- **Source**: agent-loop-performance.backend.design.md#41-生产副本和预检, agent-loop-performance.backend.design.md#336-先修正计量并剖析-cpu--feat-05, agent-loop-performance.backend.design.md#43-发布监控与回退
- **Scenarios**: B-03
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-014, artifact/harness-skill#RULE-skill-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001
- **Paths**: tests/capacity/profile.py, tests/capacity/profiles/*.yml, tests/capacity/metrics.py, tests/capacity/report.py, scripts/check_agent_capacity_deployment.py, scripts/capacity/loadgen.py, scripts/capacity/PLAYBOOK.md, tests/architecture/test_capacity_webchat_deployment_preflight.py, tests/architecture/test_capacity_webchat_live_topology.py, tests/capacity/test_capacity_webchat_load_profile.py, tests/capacity/test_capacity_tooling.py, tests/architecture/test_capacity_webchat_hpa_budget.py, tests/architecture/test_capacity_webchat_console_gateway_deploy.py, tests/architecture/test_capacity_webchat_runtime_worker_deploy.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-001",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_capacity_webchat_deployment_preflight.py",
      "tests/architecture/test_capacity_webchat_live_topology.py",
      "tests/capacity/test_capacity_webchat_load_profile.py",
      "tests/capacity/test_capacity_tooling.py",
      "tests/architecture/test_capacity_webchat_hpa_budget.py",
      "tests/architecture/test_capacity_webchat_console_gateway_deploy.py",
      "tests/architecture/test_capacity_webchat_runtime_worker_deploy.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-05 · API-06。让 `ResourceProfile` 声明期望值，`DeploymentView` 复用 `build_units` 核对 Kustomize 与内网 Helm 渲染、共享配置和实际覆盖。同步示例、哈希、命令调用点和夹具。

- **Invariants / Failure cases**　INV-10，RISK-03。§3.7 「采样与导出」。Runtime 8×1×8、Worker 4×1×8，各 Pod 硬限 1 核和 2 GiB，HPA 上下界固定。Console 2×2，无 HPA。Gateway、启用的 Connector 及独立入口 Nginx 各两副本。保留探针、出站、共享卷、连接预算及迁移校验。
- **Verification**　TC-10，对应 B-03。两套渲染和实况逐项比对控制器代次、就绪与非终止 Pod、cgroup、槽和进程。复现同地址换 Pod、四进程少一个、重启、HPA 异常和配置漂移，均不能通过。容器计数只取一次。
- **Non-goals / Compatibility**　不改部署清单，不从实况反推目标，不将入口计为新增业务单元。

### Checklist

- [x] 用 kubectl 核对真实 Kustomize 渲染，验证发布 Job 与内网手工迁移的唯一 head 证据。前后快照和窗内成员可对齐，配置只留摘要。
- [x] 归档约定示例采用 ✅ 按目标核验固定副本并保留原单副本样例，❌ 由同一地址响应推定全部进程已覆盖。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "arch/harness-arch",
    "rule": "容量对照的部署目标由选定的资源 profile 声明。Console 按该目标固定副本，禁止自动伸缩。施压前后均须核对渲染配置与集群中的工作负载、副本、进程和执行槽，采样期间发生漂移或覆盖不完整时不得判定达标。",
    "evidence": "TC-10 与 B-03 覆盖原示例和内网两种部署目标。现有 Console 单副本说明位于 Conventions，不能代替不同 profile 的实际要求。"
  }
]
```

### Log

- [2026-12-26] created
- [2026-12-26T14:21:26.825Z] started tests=dd1c7c315d78

### Verification

- 2026-12-26 · 在本地 `orbstack/muad-acceptance` 对 `c51b7bd4` 做了[修正前采集](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.baseline.md)。实查 Runtime 8、Worker 4、Console 2、Gateway 2、Nginx 2，已核对数据连接、进程、硬限与前后容器身份。40 个窗口中有 3 条业务失败，详见[逐轮数据](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.baseline.csv)。脱敏包已离线复算。该组数据保留作对照，未冻结 A。

- 2026-12-26 · 原 Kustomize 实渲染与迁移 Job 通过。内网 Helm 默认 Console/Gateway 断言缓存 3600 秒与 typed 60 秒不符，两端显式设 `externalAssertion.cacheTtlSec=60` 后按 PLAYBOOK 渲染，合并共享配置及 Redis 补丁，核对业务库唯一版本 `0073` 后通过。主池预算 680。未改部署清单。
- 实况核对 Nginx 上游和两个就绪 Console 端点。前后 18 个容器、18 个业务进程，两组 Console 的 PID 都为 7、8，按 Pod UID 与启动代次合计 4 个。两次摘要一致。运行 `--live-namespace muad-acceptance` 比较内网目标按预期阻断，四单元资源请求、排空宽限、配置和镜像有差异。仅作本地诊断。详见 `.data/acceptance/loop-calibration/live-violations.txt`。
- 2026-12-26T15:18:27.702Z PASS commands=1/1 executed=1 deduped=0 elapsed=101616ms tests=dd1c7c315d78 head=c51b7bd40b79 dirty=1
  - loop-001 PASS exit=0
## TASK-002: 校准现有连接池取还与事件组等待计时

- **Status**: done
- **Depends**:
- **Source**: agent-loop-performance.backend.design.md#336-先修正计量并剖析-cpu--feat-05, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#31-现状与证据
- **Scenarios**: B-03
- **Spec-Refs**: logging/harness-log#RULE-log-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/infrastructure/db_timing.py, apps/agent-runtime/src/muad_agent_runtime/application/capacity_metrics.py, apps/agent-runtime/src/muad_agent_runtime/application/event_batcher.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, tests/agent_runtime/test_db_counters.py, tests/agent_runtime/test_runtime_capacity_metrics.py, tests/agent_runtime/test_event_group_boundaries.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-002",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_db_counters.py",
      "tests/agent_runtime/test_runtime_capacity_metrics.py",
      "tests/agent_runtime/test_event_group_boundaries.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-05 · API-06。核对当前 db_timing.py 在 connect 外层计时、按连接记录持有起点的实现，以及 event_batcher.py 已有的入队阻塞、排队、取锁、写入、提交和唤醒测点。仅修复实测缺样、重记或时段错位，验证通过时保留实现。

- **Invariants / Failure cases**　INV-10，RISK-03。§3.7 「采样与导出」。取连接的成功、超时、取消和其他错误各记一次。持有时间按同一连接的 checkout/checkin 对账。失败也有样本，不能用负时长归零掩盖错误。
- **Verification**　TC-05，对应 B-03。单连接串行及并发各 8 次，各有 8 个成功耗时和 8 次归还。复现并发递归、任务切换、取消与异常后下一次采样，阻塞批写及提交失败用独立时钟核对。
- **Non-goals / Compatibility**　不增加数据库查询、日志高基数字段或批写等待，不改变连接池容量。

### Checklist

- [x] 对账采样个数、时段顺序和持有时间，池间互不抑制。
- [x] 测量采样自身 CPU 与排队开销，A、B、C 全部使用同一版采集器，已有测点不计作业务收益。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T15:06:33.911Z] started tests=1d9ae17a039e

### Verification

- 2026-12-26 在独占 PostgreSQL 15、Redis 6.2.20 上校准，基础提交 `c51b7bd40`。以下为本机诊断，统一采集器进入 A、B、C，未测正式业务收益。自动回归使用上方 `loop-002` 声明，执行入口为 `code-flow task finish <任务文档> --task TASK-002 --json`。
- 修正前注入故障，会话锁、Run 锁、续接锁、PG 取时和序号分配分别失败时均漏记对应耗时。改为阶段退出时记录后，各失败点及外层锁均按进入次数计量。独立注入一次约 15 ms 的事件组写入失败，原记录 persist 0、wait 15.876 ms，复测 persist 16.079、wait 0.082 ms。输入 −120 ms 原产生 1 条零耗时持有样本，复测只记 1 次 `runtime_invalid_latency_total`。该计数出现正增量需复查并重测。
- 预热单连接，持有时让出事件循环 2 ms，串行及并发各 8 次均取得 8、归还 8。首次探针将 AsyncEngine 包装开销误计在下界，已弃用。现用独立 `perf_counter` 以底层池调用和外层引擎调用包围取连接时段，以使用区间和 checkout/checkin 包围持有时段。16 对样本逐项满足上下界，保留池实现。原始耗时以 µs 四舍五入如下。

  | 方式 | 取连接 | 持有 |
  |---|---|---|
  | 串行 | 24, 16, 14, 16, 28, 20, 13, 14 | 2353, 2345, 2355, 2240, 2358, 2347, 2329, 2354 |
  | 并发 | 19, 2372, 4772, 7197, 9567, 11933, 14321, 16631 | 2348, 2350, 2374, 2336, 2326, 2352, 2321, 2309 |

- 采集开销另做 8 对局部对照。单池、单 Run、每轮同时入队 8 组、每组 1 条、队列 8、每批 1 组，开关各预热 1 轮，随后按关→开、开→关交替。关闭仅以空调用替换 DB、批写和消费端计数、分桶及 gauge 写入，两侧均计时。用 `thread_time_ns` 取写入 CPU，独立保留每轮队列时长。每组平均 CPU 的配对差中位为 +218.33 µs，排队的配对差中位为 +976.87 µs。排队差方向反转，不能据此推算稳定影响。以下保留各轮均值，单位为 µs。

  | 对次 | 关闭 CPU | 关闭排队 | 开启 CPU | 开启排队 |
  |---|---:|---:|---:|---:|
  | 1 | 4.47 | 14562.83 | 222.86 | 14658.23 |
  | 2 | 4.45 | 15982.98 | 214.80 | 14619.02 |
  | 3 | 4.39 | 13174.61 | 222.71 | 13886.67 |
  | 4 | 4.56 | 17242.79 | 210.87 | 17407.45 |
  | 5 | 4.51 | 15007.70 | 238.55 | 19072.05 |
  | 6 | 4.52 | 15285.57 | 232.82 | 16527.25 |
  | 7 | 4.58 | 12964.32 | 222.92 | 31705.54 |
  | 8 | 4.45 | 15029.72 | 219.23 | 16298.55 |

- 2026-12-26T15:19:53.542Z FAIL commands=0/1 executed=1 deduped=0 elapsed=11261ms tests=1d9ae17a039e head=c51b7bd40b79 dirty=1
  - loop-002 FAIL exit=2
- 首轮有 36 项通过，3 个提交超时用例的清理阶段仍受全局故障注入影响。已将注入缩小到批写专用会话，保留真实回滚和清理。
- 2026-12-26T15:20:44.381Z PASS commands=1/1 executed=1 deduped=0 elapsed=10317ms tests=1d9ae17a039e head=c51b7bd40b79 dirty=1
  - loop-002 PASS exit=0
- 新建隔离库复测，36 项通过，0 失败、0 错误、0 跳过。已释放本轮临时容器。

## TASK-003: 从独立监控库采集业务库同窗增量

- **Status**: done
- **Depends**:
- **Source**: agent-loop-performance.backend.design.md#336-先修正计量并剖析-cpu--feat-05, agent-loop-performance.backend.design.md#42-性能对照与判定
- **Scenarios**: B-03
- **Spec-Refs**: persistence/harness-data#RULE-data-001, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001
- **Paths**: tests/capacity/metrics.py, tests/capacity/report.py, scripts/probe_runtime_pg.py, scripts/capacity/diag.py, tests/capacity/driver.py, tests/capacity/test_capacity_tooling.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_capacity_report.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-003",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/capacity/test_capacity_tooling.py",
      "tests/capacity/test_capacity_webchat_baseline.py",
      "tests/capacity/test_capacity_webchat_capacity_report.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-05 · API-06。区分监控连接与目标业务库，在同一 PG 实例核定目标 OID。统一修正统计视图、活动、锁、语句和探针的数据库过滤。把 `_fetch_runs`、事件大小、终态轮询及业务核对移出统计窗。同步修正 `_sample_loop`，两侧记录刷新前后边界。

- **Invariants / Failure cases**　INV-10，RISK-02、RISK-03。§3.7 「采样与导出」。窗内仅经监控连接读统计视图。命中与读块分别取增量，WAL 标成实例级。刷新边界相同，跨代、统计重置、负差和目标错绑作废。没有语句扩展时注明进程计数与客户端耗时来源。
- **Verification**　TC-11，对应 B-03。隔离 PG 上分别对业务库和监控库施加已知读写，再做双空闲对照。验证只计目标库，采样 SQL 不查询业务表。核对异常关连接及失败轮保留。
- **Non-goals / Compatibility**　不使用 `current_database()` 代替目标，不重置公共计数器，不用 SQL 数量替代物理读写或逻辑块。

### Checklist

- [x] 用绑定参数对齐 datname、datid、dbid，证明正反两组统计归属正确。
- [x] 记录统计窗包围业务窗的边界、数据库重启标记、锁等待及无扩展时的缺项。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T15:06:35.513Z] started tests=0b5082b4aefa

### Verification

- 在隔离 PostgreSQL 15 上使用独立的监控库 `postgres`。通过业务后端 PID、启动时间、库名和 OID 核对实例，库统计、活动、锁和语句均按目标过滤。WAL 按实例单列，不重置计数。
- 独立校准的业务库 OID 为 16384。仅业务库临时表插入 11 行并读回，计入 2 条语句、4 次提交、491 次块命中与 1 次块读取。仅监控库执行同一操作，目标库上述增量全部为 0，实例 WAL 仍增长 1296 字节。两轮全空闲对照的目标增量均为 0。结果含连接关闭与临时表清理，不用提交数代替 SQL 数。
- 统计窗两端执行相同的刷新等待，分别记录等待起点、等待终点和采样时刻。业务墙钟覆盖用户会话及通知。控制与边界探针、终态轮询及业务核对在闭窗后执行，按 PG 采样时间回放本轮持久阶段。失败时保留脱敏边界，监控连接由上下文关闭。
- 两个脚本的严格类型检查及全部变更 Python 文件的 Ruff 检查已通过。声明回归结果以本 TASK 的 finish 日志为准。
- 2026-12-26T15:20:48.338Z FAIL commands=0/1 executed=1 deduped=0 elapsed=67955ms tests=0b5082b4aefa head=c51b7bd40b79 dirty=1
  - loop-003 FAIL exit=2
- 首次 finish 的 34 项通过，1 项真实栈建连失败。核查隔离 PG 日志与活动会话，默认连接上限 100 触顶，进程退出后临时库和残留连接均为 0。闭窗改为先释放监控连接再取业务状态，保留已经采到的结束边界。仅重建本次隔离 PG 并将上限调至 300 后复核。
- 2026-12-26T15:23:04.263Z PASS commands=1/1 executed=1 deduped=0 elapsed=72757ms tests=0b5082b4aefa head=c51b7bd40b79 dirty=1
  - loop-003 PASS exit=0
- 复核为 36 项通过，0 项失败或跳过，含真实 HTTP/SSE 负载、独立锁等待、异常关连接和失败轮留存。另建未安装语句扩展的独立监控库，确认语句调用与服务端执行耗时均缺省，并明确另采全进程 SQL 计数和客户端耗时。实际运行两个只读诊断命令，空闲业务库提交、块访问与语句增量均为 0。

## TASK-004: 按逻辑输入记录超时、实际到达与排空

- **Status**: done
- **Depends**:
- **Source**: agent-loop-performance.backend.design.md#336-先修正计量并剖析-cpu--feat-05, agent-loop-performance.backend.design.md#42-性能对照与判定
- **Scenarios**: B-03
- **Spec-Refs**: api/harness-api#RULE-api-002, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/capacity/driver.py, tests/capacity/worker_load.py, tests/capacity/metrics.py, tests/capacity/profile.py, tests/capacity/report.py, scripts/capacity/loadgen.py, tests/acceptance/capacity/execution_support.py, tests/acceptance/capacity/probes.py, tests/capacity/test_capacity_webchat_load_driver.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_http_probes.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-004",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/capacity/test_capacity_webchat_load_driver.py",
      "tests/capacity/test_capacity_webchat_baseline.py",
      "tests/capacity/test_capacity_webchat_http_probes.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-05 · API-06。扩展 `LoadDriver`，复用容量夹具和 HTTP 探针补齐 Worker 积压与突发负载。预列用户与轮次，受理即留身份，每个逻辑输入只写一份结果。独立会话按单调时间表提供固定到达，闭环单列测饱和。

- **Invariants / Failure cases**　INV-10，RISK-03。§3.7 「采样与导出」。用户整体超时保留先前各轮、当前身份和未发轮。迟到结论另记。控制会话、边界探针、预热和导出放窗外，真实用户会话、通知、尾写和排空保留。积压任务从首批可领开始计时。
- **Verification**　TC-11，对应 B-03。前两轮成功第三轮超时，核对两项成功身份、一个超时及总分母 3。另测受理后断流、慢服务、未发轮及驱动背压。核对计划、实发、漂移和拒绝数，驱动跟不上则该轮无效。
- **Non-goals / Compatibility**　不让上一请求完成时间决定固定到达，不把取消、重试、补投或排空后的迟到成功冲抵超时。

### Checklist

- [x] 对照同一输入下的闭环和固定到达，模拟延迟探针证明不污染业务墙钟。
- [x] 独立验证 Worker 积压、空闲后突发及同用户分布，保留计划槽与跳过原因。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T15:18:27.824Z] started tests=34d9c46ee09d

### Verification

- 使用隔离 PG15 与 Redis 6.2.20。闭环和固定到达使用相同的会话、字节数与轮数，控制探针额外延迟 150 ms。Worker 经真实 SchedulerLoop 和 Console 准入，预置统一可领时间，另按同用户创建到期突发，按计划槽保留配额跳过。
- 2026-12-26T15:28:40.391Z PASS commands=1/1 executed=1 deduped=0 elapsed=64691ms tests=34d9c46ee09d head=c51b7bd40b79 dirty=1
  - loop-004 PASS exit=0
## TASK-005: 校准判定、分阶段剖析 CPU 并冻结原业务基线

- **Status**: done
- **Depends**: TASK-001, TASK-002, TASK-003, TASK-004
- **Source**: agent-loop-performance.backend.design.md#336-先修正计量并剖析-cpu--feat-05, agent-loop-performance.backend.design.md#42-性能对照与判定, agent-loop-performance.backend.design.md#5-风险与依赖, agent-loop-performance.backend.design.md#31-现状与证据, agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16, agent-loop-performance.backend.design.md#339-通知补读计数与已读--feat-11
- **Scenarios**: B-03, B-07, B-05
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, worker/harness-worker#RULE-014, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001, logging/harness-log#RULE-log-001, arch/harness-arch#RULE-002
- **Paths**: tests/capacity/loop_comparison.py, packages/api-kit/src/muad_api/metrics.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, scripts/capacity/profile_hook.py, scripts/capacity/diag.py, scripts/capacity/REPORTING.md, scripts/capacity/PLAYBOOK.md, scripts/verify_runtime_pg_io_perf_gate.py, scripts/verify_scheduled_task_hardening_baseline.py, apps/im-gateway/src/muad_im_gateway/infrastructure/http_clients.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/metrics.py, tests/capacity/report.py, tests/capacity/slo.py, tests/capacity/metrics.py, tests/capacity/driver.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_capacity_report.py, tests/capacity/test_capacity_webchat_load_driver.py, tests/capacity/test_capacity_tooling.py, tests/agent_worker/test_scheduled_task_hardening_gate.py, tests/agent_worker/test_scheduled_task_hardening_baseline.py, tests/gateway/test_runtime_client.py, tests/gateway/test_capacity_webchat_gateway_wiring.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-005",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/capacity/test_capacity_webchat_baseline.py",
      "tests/capacity/test_capacity_webchat_capacity_report.py",
      "tests/capacity/test_capacity_webchat_load_driver.py",
      "tests/capacity/test_capacity_tooling.py",
      "tests/agent_worker/test_scheduled_task_hardening_gate.py",
      "tests/agent_worker/test_scheduled_task_hardening_baseline.py",
      "tests/gateway/test_runtime_client.py",
      "tests/gateway/test_capacity_webchat_gateway_wiring.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-05、FEAT-16 计量 · API-06、API-09、API-14 · NFR-06。把逻辑输入、可见结果与持久终态按租户和执行 ID 对齐。用合成反例校准判定，再对原业务单独剖析两服务。A 默认包含冻结时工作树已有业务改动。`03454706` 仅作代码定位。保存可重建的源码、补丁归属清单、各服务与前端产物摘要、共享包、浏览器、采集器、数据种子、故障条件、配额和运行步骤。把采集改动与业务差异分开记录。

- **Invariants / Failure cases**　INV-10，RISK-03。§3.7 「采样与导出」。按累计唯一成功除以累计集群墙钟计吞吐，累计 Δ(blks_hit + blks_read) 除以累计成功计 IO。成功率以计划输入为分母，失败、超时、重试与残余积压分别列出。原始延迟合并后取最近秩，分段在同一时钟域内计算。整轮配对复采样。缺墙钟、零分母、缺样、顺序反转或方向不稳均不得通过。
- **Verification**　TC-05、TC-10、TC-11、TC-14、TC-19，计量对应 B-03、B-07，通知驱动对应 B-05。用平均值与累计值方向相反、重复终态、跳过、失败取消、计数重置和漏进程样本反查报告。分开采两端与子进程在 CPU 上的栈顶独占成本，与容器增量及未归因量对账，不把默认采样器的墙钟归因为 CPU。独立列出数据库、模型、工具和排队等待。
- **Non-goals / Compatibility**　不改千用户 WebChat 专项规则，不沿用旧脚本跳过或容差。正式窗口关闭剖析，禁止用墙钟采样推断 CPU 或从局部优化预测整体倍数。

### 正式证据缺口（独立于声明测试，随 030 和 048 复核）

原验收项全部保留。仅在核验完整样本后允许通过。

- [x] 列明快照编解码、历史与 Token、模型预占与凭据、事件审计与提交、ORM 与 JSON、SSE 及后台的每成功毫秒和占比，按 `1/(1−f×r)` 排序可省成本。
- [x] 根据预试验锁定轮数、尾样本、时限与重测规则。保存原业务可复跑构建，分别跑 64 会话短回复和超过 32 槽的持续积压基线，环境不齐时明确诊断范围和待补数据。
- **未通过** 按 §4.2 冻结入口分段、单项与多项、满载停止和多助手查询的原始样本与失败反例。先核收件与可见集合，漏处理的时间不得用作有效基线。
- [x] 逐项核实连接池计时、连续淘汰补读、Schema 复用、快照与活动时间写入、历史估算和空 drain 在 A 的真实行为、成本及回归断言。已在 A 的部分不得再计入 B/C 增益。若单独归因，另存改前构建和差异，不替换 A。
- [x] 在 G 实际 stream、egress 池取得连接的边界记录等待起止、成功、超时、取消及占用峰值，分开驱动等池、网络、Runtime 受理和首帧。以单连接先占后放、等池超时、下游慢样本核对。不能用超时计数推算等待分位数，缺测不得通过。三组同测点，045 才调整业务超时。
- **未通过** 按同一用户操作冻结通知初读、断线和读后刷新样本。驱动识别 API-09 就绪控制帧，不累计为通知、首条可见内容或成功。记录实际浏览器请求、帧、重校及下游成本。

### Checklist

- [x] 保存完整的本地输入、计量校准、脱敏原始结果及失败轮，锁定摘要。未通过的正式项独立保留。
- [x] 逐项核对 8 助手 1000 计划的原始首页、标读与重连。单列首次仅授权一个助手的反例，不计收益。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T15:28:50.764Z] started tests=408ae64fe61d

### Verification

- [A 组本地校准记录](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.A.md)保存两组主场景、空闲突发、固定到达、同用户配额、通知及千计划首页原始样本、CPU 对账、构建摘要和失败轮。单节点资源、PG 与 Redis 拓扑均不足，**正式 A 未通过**。保留待测操作，不允许按声明回归推定正式验收通过。
- 先测真实 socket 延迟释放、等池取消与超时、慢响应、控制帧与重复帧，再核对 CPU 睡眠排除、整轮复采样与均值陷阱。旧实现专项保留，执行主负载按独立口径分析。额外既有行为 133 项回归通过，无跳过。
- 2026-12-26T15:55:31.557Z FAIL commands=0/1 executed=1 deduped=0 elapsed=128070ms tests=408ae64fe61d head=c51b7bd40b79 dirty=1
  - loop-005 FAIL exit=2
- 2026-12-26T15:58:37.572Z PASS commands=1/1 executed=1 deduped=0 elapsed=136907ms tests=408ae64fe61d head=c51b7bd40b79 dirty=1
  - loop-005 PASS exit=0

- 首次回归 85 通过、1 失败、2 错误，临时 PG 语句统计发生 34 次淘汰，空闲窗有 4 次后台提交和 926 次命中。未发现残余业务连接。仅隔离测试实例增加语句统计容量、调整自动维护间隔，保留断言重跑，88 通过，0 跳过，4 条依赖警告。验收集群维持原配置。

## TASK-006: 为工具声明分配执行内唯一身份并保持协议配对

- **Status**: done
- **Depends**: TASK-005
- **Source**: agent-loop-performance.backend.design.md#331-工具准备派发与恢复--feat-01, agent-loop-performance.backend.design.md#36-接口与演进
- **Scenarios**: E-02
- **Spec-Refs**: arch/harness-arch#RULE-001, snapshot/harness-snapshot#RULE-009, persistence/harness-data#RULE-002, persistence/harness-data#RULE-009, worker/harness-worker#RULE-008, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/tools/identity.py, packages/agent-core/src/muad_agent_core/agent/continuation.py, packages/contracts/src/muad_contracts/tool_events.py, packages/contracts/src/muad_contracts/__init__.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/agent/recovery.py, packages/agent-core/src/muad_agent_core/model/openai_provider.py, packages/agent-core/src/muad_agent_core/model/provider.py, packages/agent-core/src/muad_agent_core/messages.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/agent-runtime/src/muad_agent_runtime/application/public_events.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/async_dispatch.py, apps/console-platform/backend/src/muad_console_platform/application/run_event_query_service.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/run_query_repository.py, tests/agent_core/test_openai_provider.py, tests/agent_core/test_runner.py, tests/agent_core/test_tool_events.py, tests/agent_runtime/test_execution_audit.py, tests/agent_runtime/test_context_memory.py, tests/agent_worker/test_task_operation_identity.py, tests/console_platform/test_run_event_details.py, tests/architecture/test_import_direction.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-006",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_core/test_openai_provider.py",
      "tests/agent_core/test_runner.py",
      "tests/agent_core/test_tool_events.py",
      "tests/agent_runtime/test_execution_audit.py",
      "tests/agent_runtime/test_context_memory.py",
      "tests/agent_worker/test_task_operation_identity.py",
      "tests/console_platform/test_run_event_details.py",
      "tests/architecture/test_import_direction.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-01 · API-01。在 Core 写 `ASSISTANT_TURN` 或构造按 ID 索引的集合前统一身份。流式和非流式去掉按轮重置的 `call-0` 兜底。首个合法 ID 保留，缺失、重复或已使用则分配不冲突的内部 ID。

- **Invariants / Failure cases**　INV-02，RISK-01。§3.7 「声明、审批占位与批准」。仅在重映射声明保留原模型 ID 用于审计。按声明位置成对投影 assistant 与 tool，保持工具名、内部名和推理内容。两端审批、重试、结果替换、异步操作、预算及 Console 共用已存关联。
- **Verification**　TC-01，对应 E-02。同轮冲突、跨轮缺失或重用、截断历史后接管分别验证。先写未知再以重复 ID 只读成功，声明各自可追踪，审批和 operation 不串号。观察声明字节及 SQL 增量。
- **Non-goals / Compatibility**　保持 v2 和公开白名单，不按参数哈希区分身份，不把内部元数据送给模型，不回写历史。

### Checklist

- [x] 用两端已有恢复读取补全已用集合，避免额外逐调用查询。新 ID 不抢占本轮尚未分配的合法 ID。
- [x] 验证供应商请求配对、工具审计、Console 导出与恢复往返，模块导入方向不变。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T15:58:52.749Z] started tests=b1e08f8596d9

### Verification

- 新增同轮/跨轮重复、缺失、截断后接管、双端事件及协议往返反例。执行身份在首次 assistant 回调之前分配，声明生成与内部解析按位置绑定。恢复直接取 Runtime 现有回放、Worker 已折叠声明，无附加 SQL，已用集合不写回 checkpoint。Console 继续投影内部 ID 和公开白名单。
- 本地合成四条声明，实际持久 ID 全部不同。单字符 ID 的普通声明 JSON 63 字节，重复声明含原 ID 为 117 字节，仅重映射的有效供应商 ID 增加审计字段。
- 2026-12-26T16:01:24.381Z FAIL commands=0/1 executed=1 deduped=0 elapsed=29786ms tests=b1e08f8596d9 head=c51b7bd40b79 dirty=1
  - loop-006 FAIL exit=2
- 2026-12-26T16:02:35.932Z PASS commands=1/1 executed=1 deduped=0 elapsed=27652ms tests=b1e08f8596d9 head=c51b7bd40b79 dirty=1
  - loop-006 PASS exit=0

- 首次 218 通过、1 失败，复现复核文档的高风险默认隔离拒绝。仅给本次测试进程设置 SANDBOX_MODE=bwrap，219 通过、0 跳过。身份夹具使用 CaptureExecutor，未执行沙箱子进程。

## TASK-007: 在两宿主确认整组提交后才允许派发

- **Status**: done
- **Depends**: TASK-006
- **Source**: agent-loop-performance.backend.design.md#331-工具准备派发与恢复--feat-01, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-01
- **Spec-Refs**: arch/harness-arch#RULE-003, arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, arch/harness-arch#RULE-010, snapshot/harness-snapshot#RULE-005, snapshot/harness-snapshot#RULE-006, worker/harness-worker#RULE-worker-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_core/test_failure_state.py, packages/agent-core/src/muad_agent_core/agent/failure.py, tests/agent_runtime/test_capacity_webchat_durable_deltas.py, tests/agent_runtime/test_capacity_webchat_reply_generations.py, packages/agent-core/src/muad_agent_core/agent/__init__.py, packages/contracts/src/muad_contracts/tool_events.py, tests/agent_core/test_tool_events.py, packages/agent-core/src/muad_agent_core/agent/runner.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/event_batcher.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/errors.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, tests/agent_runtime/test_finalization_funnel.py, tests/agent_runtime/test_runner_executor.py, tests/agent_runtime/test_event_group_boundaries.py, tests/agent_core/test_runner.py, tests/agent_worker/test_task_event_group_boundaries.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-007",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_core/test_failure_state.py",
      "tests/agent_runtime/test_finalization_funnel.py",
      "tests/agent_runtime/test_runner_executor.py",
      "tests/agent_runtime/test_event_group_boundaries.py",
      "tests/agent_runtime/test_capacity_webchat_durable_deltas.py",
      "tests/agent_runtime/test_capacity_webchat_reply_generations.py",
      "tests/agent_core/test_runner.py",
      "tests/agent_core/test_tool_events.py",
      "tests/agent_worker/test_task_event_group_boundaries.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01 · API-01。Runtime 队列项保留完整事件组和一个 Future，单条同路。消费端顺序写完并核序号，组尾正常恢复才确认。Worker 锁内等待 `submit_group` 成功再移除缓冲。Core 将关键回调异常传回宿主。

- **Invariants / Failure cases**　INV-01、INV-02，RISK-01。§3.7 「写工具准备组」、「实际调用与完成事件」。取消、提前关闭、半组或提交不明时先封闭片段，拒绝当前与队内未决确认，关闭两层迭代器并回收生产者。释放并发槽前标记停止，等槽、批准及退避后的调用都在真正派发前重检。Worker 明确不可重试，失租只停本地。
- **Verification**　TC-01、TC-05，对应 E-01。注入提交前失败、DB 已提交但确认丢失、仅通知丢失、并行取消和清理重入。对测试端计数，未发调用为零，已知结果保留，错误原因为硬停止或原取消。普通业务失败仍可继续。
- **Non-goals / Compatibility**　不预取下一组、不在 finally 确认，不以队列清空证明提交。禁止清理时重交未确认组。

### Checklist

- [x] 验证直接遍历、结束信号、代际屏障及终态前尾块，所有 Future 和在途任务均已结束。
- [x] 检查原提交次数、排队和首字延迟。验证正常并行度与已提交事实的恢复。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T16:02:56.610Z] started tests=10af80fb7842

### Verification

- 两端共用连续正序号确认。核对生产与直接遍历入口，队列只等待本组确认，完成与首块到达主动唤醒。首字沿原立即提交路径，提交次数以边界组及 SQL 计数断言核验。性能数值随 B 复测。
- 声明回归包含真实 PG 提交前中断与提交后丢失确认、唤醒失败、混组、缺尾、清理取消、串并行等待派发、代际与尾块。失败重入零重交，已知未提交结果单独落库。沿用隔离测试实例，声明已补充上述关联测试。
- 2026-12-26T16:12:03.123Z FAIL commands=0/1 executed=1 deduped=0 elapsed=66487ms tests=b47cf8deeb96 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-007 FAIL exit=2
- 2026-12-26T16:14:17.282Z FAIL commands=0/1 executed=1 deduped=0 elapsed=66751ms tests=b47cf8deeb96 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-007 FAIL exit=2
- 2026-12-26T16:16:30.130Z FAIL commands=0/1 executed=1 deduped=0 elapsed=64553ms tests=f12282b176fd head=c51b7bd40b79 dirty=1 tests-changed
  - loop-007 FAIL exit=2
- 2026-12-26T16:18:09.597Z PASS commands=1/1 executed=1 deduped=0 elapsed=62604ms tests=f12282b176fd head=c51b7bd40b79 dirty=1 tests-changed
  - loop-007 PASS exit=0

- 隔离库执行 `SANDBOX_MODE=bwrap code-flow task finish`。初轮 228/231，旧半组断言要求错误提交，已改为写入和计时均为零。其余两项及次轮 229/231 复现新 ID 导致第二次异步提交。前置修复同一不可重试写的拦截，第三轮 262/265 发现拦截掩盖原错误。保留真实来源和阈值，复跑 265/265，零跳过。明确拒绝、回执未知均只生成一个操作，原键与最终消息核对通过。变参和跨入口归 009。

## TASK-008: 按真实派发折叠审批与写入事实，保护跨 Run 证据

- **Status**: done
- **Depends**: TASK-007
- **Source**: agent-loop-performance.backend.design.md#331-工具准备派发与恢复--feat-01, agent-loop-performance.backend.design.md#35-数据设计, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-01, E-02
- **Spec-Refs**: arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, arch/harness-arch#RULE-007, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-005, snapshot/harness-snapshot#RULE-008, snapshot/harness-snapshot#RULE-009, persistence/harness-data#RULE-002, persistence/harness-data#RULE-009, rel/harness-rel#RULE-002, worker/harness-worker#RULE-008, test/harness-test#RULE-test-001
- **Paths**: tests/agent_core/test_runner.py, tests/agent_runtime/test_capacity_webchat_reply_generations.py, tests/agent_runtime/test_event_group_boundaries.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/dispatch_history.py, tests/agent_core/adjudication/test_review_pending_synthesis.py, tests/agent_runtime/test_runner_executor.py, packages/agent-core/src/muad_agent_core/agent/recovery.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/agent/failure.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, tests/agent_core/test_recovery_states.py, tests/agent_core/test_failure_state.py, tests/agent_runtime/test_clock_and_checkpoint_folding.py, tests/agent_runtime/test_command_review_resume_replay.py, tests/agent_runtime/test_context_memory.py, tests/agent_runtime/test_capacity_webchat_retention.py, tests/agent_worker/test_scheduled_v2_async_resume.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-008",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_core/test_runner.py",
      "tests/agent_runtime/test_capacity_webchat_reply_generations.py",
      "tests/agent_runtime/test_event_group_boundaries.py",
      "tests/agent_core/adjudication/test_review_pending_synthesis.py",
      "tests/agent_runtime/test_runner_executor.py",
      "tests/agent_core/test_recovery_states.py",
      "tests/agent_core/test_failure_state.py",
      "tests/agent_runtime/test_clock_and_checkpoint_folding.py",
      "tests/agent_runtime/test_command_review_resume_replay.py",
      "tests/agent_runtime/test_context_memory.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-01 · API-01。将 Runtime `TOOL_CALL_STARTED` 投影至共享折叠。按归属、声明序号、位置和每次真实开始推进，再装配回合、预算与替换结果。两端实时、恢复及跨 Run 继承复用同一裁决。

- **Invariants / Failure cases**　INV-01、INV-02，RISK-01、RISK-02。§3.7 「声明、审批占位与批准」、「实际调用与完成事件」、「过期清理」。后续开始使旧审批占位和旧完成失效，仅其后可关联的可信未发、真实结果或已持久接管可闭合。`TOOL_TASK_ACCEPTED` 要核对操作与任务。歧义、错序和未确认的旧写保留 `SYNC_UNKNOWN`，不覆盖预算或重提。
- **Verification**　TC-01、TC-08，对应 E-01、E-02。复现 `COMMAND_REVIEW_PENDING` → 批准 → 写入 → 崩溃，另测拒绝、可信完成、同 ID 异轮、异步接管及清理并发。首次与恢复均跑万条全完成、单个早期未知、跨 Run 审批异步和大 JSON。
- **Non-goals / Compatibility**　不为每个开始做相关 JSON 查询，不靠裁剪忽略早期写，不更改已删除会话可见性。

### Checklist

- [x] 按租户和会话排除当前 Run，在现有序号索引上有序分批窄读并释放已闭合事实。对比计划、SQL、行数、字节、读块、CPU、P95。
- [x] 清理按候选 Run 批量保护必要关联，已完成事实不被删成假未知，受保护项不阻塞后批。盘点已缺证据。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T16:18:24.773Z] started tests=b3cfb24816f0
- [2026-12-26T16:56:27.102Z] reopen: 严格类型检查发现两处错误，优化长历史读取并修正回收游标与歧义识别

### Verification

- 在隔离 PostgreSQL 对同会话 1 万次写入、首条无回执、16 KiB 可压缩正文及中立事件格式运行六次，首轮预热。按旧查询与单次有序聚合逐对记录客户端 CPU、耗时、执行计划节点、块数和 PG 返回行体积估计，见 [局部对照](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.008.jsonl)。原查询在生产开始事件格式漏检，初版全量传输 3 万行，P95 337.836 ms，已淘汰。聚合版完整历史传 0 行，单个未决只传 1 行。提前过滤没有改变未知项检出。逻辑块减少，耗时仍高于漏检的旧路径，性能门槛未通过。保留该轮作诊断，后续重新测量。
- 只读清点本地 muad-acceptance 的 muad 库。按租户、Run、调用合计 2249 组，其中软删除开始 1950 行、结果 2004 行，可见记录中未见开始多于回答、同 ID 多个开始或一端已删另一端存活。计数不能证明已删操作安全。清理按候选 Run 核对，保留未决写入和被锁的关联组。
- 2026-12-26T16:31:50.717Z FAIL commands=0/1 executed=1 deduped=0 elapsed=44547ms tests=4e9e98a28e7b head=c51b7bd40b79 dirty=1 tests-changed
  - loop-008 FAIL exit=2
- 2026-12-26T16:33:56.536Z PASS commands=1/1 executed=1 deduped=0 elapsed=50912ms tests=eb63df48694f head=c51b7bd40b79 dirty=1 tests-changed
  - loop-008 PASS exit=0

- 隔离库首次声明回归 163/170。修正测试源租约和预览、同租约分段重建时被重置的模型脚本，以及非原操作拦截覆盖真实归因的缺陷。加入 007 关联回归，`SANDBOX_MODE=bwrap code-flow task finish` 272/272，零跳过。回归通过不能代替长历史零回退。后续执行候选须复查真实混合负载。

- 补测在独立 PG15 克隆库按同一检查点入口交替前后查询，每组 1 次预热、8 次记录，按事务回滚造数。详见 `agent-loop-performance.008.recheck.jsonl`。每组一万次声明及派发。已核实历史由 2 条 SQL 降至 1 条，普通与大结果分别从 2406、2956 块降至 9 块，P95 由 38.246、31.510 降至 2.142、1.861 ms。普通组旧版含一次客户端抖动，原始分布随附。
- 未核实历史单次完整核对 1163、1438 块，普通和大结果 P95 69.901、77.542 ms。早期漏回执改前漏检，当前保留 1 项，68.982 ms。中立格式旧写两版均捕获，P95 11.649 → 73.940 ms，1152 块。禁止将无证明路径计成性能通过。曾出现集合展开估算放大，限制为数组实际长度并一次拆解 JSON 后，去掉了首次超过 200 ms 的长尾。此轮包含进度读取，不能与首轮只有事件查询的结果混算。
- 2026-12-26T17:17:36.372Z FAIL commands=0/1 executed=1 deduped=0 elapsed=183029ms tests=eb63df48694f head=c51b7bd40b79 dirty=1 tests-changed
  - loop-008 FAIL exit=2

- 复查首轮在 150 项后因终态附件投影缺版本而停滞，已中止并记录。第 010 项补齐投影并复跑 265 项零跳过，随后重跑本项全部声明用例。
- 2026-12-26T17:21:30.080Z FAIL commands=0/1 executed=1 deduped=0 elapsed=52915ms tests=eb63df48694f head=c51b7bd40b79 dirty=1 tests-changed
  - loop-008 FAIL exit=2
- 2026-12-26T17:22:47.224Z PASS commands=1/1 executed=1 deduped=0 elapsed=52513ms tests=eb63df48694f head=c51b7bd40b79 dirty=1 tests-changed
  - loop-008 PASS exit=0

- 补测首次缺少夹具返回对象的 lease_owner，276 通过、6 项在创建事件端口时失败。改用已入库的执行身份后，`code-flow task finish --task TASK-008` 报告 282 通过，零跳过。严格 mypy 818 个源码文件通过。

## TASK-009: 统一 Skill、Workspace 和 MCP 的实际资源门禁

- **Status**: done
- **Depends**: TASK-008
- **Source**: agent-loop-performance.backend.design.md#331-工具准备派发与恢复--feat-01, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-02
- **Spec-Refs**: arch/harness-arch#RULE-004, arch/harness-arch#RULE-006, arch/harness-arch#RULE-010, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-007, auth/harness-auth#RULE-auth-001, artifact/harness-skill#RULE-005, rel/harness-rel#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/agent_core/tools/test_pipeline_async_policy.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_core/test_recovery_states.py, tests/agent_runtime/test_capacity_webchat_reply_generations.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_worker/test_scheduled_skill_plan.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, packages/agent-core/src/muad_agent_core/agent/recovery.py, packages/agent-core/src/muad_agent_core/agent/termination.py, packages/agent-core/src/muad_agent_core/agent/failure.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/tools/pipeline.py, packages/agent-tools/src/muad_agent_tools/shared/execute.py, packages/agent-tools/src/muad_agent_tools/shared/skills.py, packages/agent-tools/src/muad_agent_tools/runtime/skills.py, packages/agent-tools/src/muad_agent_tools/worker/execution.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/mcp_runtime_adapter.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, apps/agent-worker/src/muad_agent_worker/application/agentic/mcp.py, tests/agent_core/test_failure_state.py, tests/agent_core/test_runner.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_worker_execute_router.py, tests/agent_worker/test_workspace_assembly.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-009",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_core/tools/test_pipeline_async_policy.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_core/test_recovery_states.py",
      "tests/agent_runtime/test_capacity_webchat_reply_generations.py",
      "tests/agent_worker/test_schedule_tool_policy.py",
      "tests/agent_worker/test_scheduled_skill_plan.py",
      "tests/agent_core/test_failure_state.py",
      "tests/agent_core/test_runner.py",
      "tests/agent_core/test_tool_execution_pipeline.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_worker/test_worker_execute_router.py",
      "tests/agent_worker/test_workspace_assembly.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01 · API-01。在 `agent-tools.shared.execute` 共用参数规范化和目标提取。宿主提供冻结授权、工作区和可信 MCP 范围。Core 在首次、恢复、批准及自动重试时，对 Hook 之后真正执行的目标判断重叠。

- **Invariants / Failure cases**　INV-02、INV-08，RISK-01。§3.7 「实际调用与完成事件」。Skill 包含自身和授权平台，Workspace 包含实际可达平台。省略、去空白、去重和越权处理与执行一致。操作键不同仍核对资源。只有 `None` 表示无冲突，来源空集合也要拦截。只读核实及独立操作仍可继续。
- **Verification**　TC-01，对应 E-02。真实注册表下双向切换同平台、篡改参数、变更 Hook、换 MCP 入口和限流退避后重入。核对请求数、独立平台放行、权限拒绝与连续失败计数。
- **Non-goals / Compatibility**　不相信模型声明能缩小授权范围，不重复读取 Console 材料，不把未知写放大为所有独立工具停用。

### Checklist

- [x] 核对两端省略平台、隐式授权、重复值和多平台交集，确保被拒操作零派发。
- [x] 比较多工具每调用 CPU 和授权查询数，确认没有新增远端探测。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T16:34:11.554Z] started tests=1e2d7d2282cc
- [2026-12-26T16:45:30.921Z] reopen: 补充 MCP 跨入口来源为空的恢复回归并简化门禁
- [2026-12-26T17:33:15.640Z] reopen: 复查 009 时发现 Runner 重复拆装同一份 FailureState，合并真实执行与恢复的字段传递，补充门禁回归。

### Verification

- 两宿主复用 execute 的平台参数和 Skill 清单解析，Workspace 省略选择时沿用宿主实际作用域。显式越权仍由原执行端校验。两端 MCP 本已以冻结 server.key 登记作用域。新增跨入口双向改参、同键异目标、异键同目标、空来源和变参拦截验证，保留正常独立调用。
- [本地 CPU 微测](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.009.json) 在相同注册表声明 21 个写工具，旧版采用 HEAD 的 pipeline，新版复用 Hook 后已构造的 PreparedCall。每轮 1050 次，2 轮预热后交替 8 轮。每次准备中位 180.157 → 178.015 微秒，目标解析由 2 次变为 1 次，授权额外 DB/HTTP 均为 0。只覆盖准备路径，不代表完整吞吐。
- 2026-12-26T16:41:10.363Z PASS commands=1/1 executed=1 deduped=0 elapsed=37876ms tests=93c6bffc8d9c head=c51b7bd40b79 dirty=1 tests-changed
  - loop-009 PASS exit=0
- 2026-12-26T16:46:08.407Z PASS commands=1/1 executed=1 deduped=0 elapsed=37113ms tests=93c6bffc8d9c head=c51b7bd40b79 dirty=1 tests-changed
  - loop-009 PASS exit=0

- `code-flow task finish --task TASK-009` 首轮 310 通过。补入 MCP 同服务跨工具且来源为空的恢复反例，简化受限交互判断，重新打开后再次执行，311 通过，0 跳过。MCP 两端按 server.key 复核，未连接外部 MCP 服务。

- 二次复查发现回合状态把已有的 FailureState 拆成 16 个字段再逐项拷回，回调也重复拆装。改为直接持有两份已有的冻结值对象，派发门禁、终态和检查点均从同一状态读取。合并硬失败与一般失败的待处理项更新，保留原始来源。相对本次复查前 Runner 和失败处理净减 165 行，未增加数据库或远端调用。修复仅将局部回调置空后模型仍能读到原始流回调的问题，加入管理员负责的失败禁止流出模型推测及跨目标操作不解锁反例。两处源码严格类型检查、相关 Ruff 检查通过。
- 2026-12-26T17:37:58.523Z PASS commands=1/1 executed=1 deduped=0 elapsed=54995ms tests=93c6bffc8d9c head=c51b7bd40b79 dirty=1 tests-changed
  - loop-009 PASS exit=0

- 复查后 `code-flow task finish` 313 项通过，失败、错误、跳过均为 0。[本地线程 CPU 微测](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.009.state.json) 以本次复查前源码为参照，交替顺序跑 10 对，每轮 21 个工具 × 500 次成功状态更新，核对检查点状态一致，单次中位 3.026 → 1.785 μs。此处不推算端到端收益。

## TASK-010: 按原发送键、交付目标与产物核实附件重入

- **Status**: done
- **Depends**: TASK-009
- **Source**: agent-loop-performance.backend.design.md#331-工具准备派发与恢复--feat-01, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-02
- **Spec-Refs**: snapshot/harness-snapshot#RULE-007, im/harness-im#RULE-015, arch/harness-arch#RULE-006, secret/harness-secret#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_runner_executor.py, tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_finalize_run_sql.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/delivery.py, tests/agent_runtime/test_message_delivery_recovery.py, tests/agent_runtime/test_message_delivery_dispatch.py, tests/agent_runtime/test_message_delivery.py, tests/agent_runtime/test_export_skill_package.py, tests/agent_runtime/test_export_delivery.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/reference.py, packages/agent-tools/src/muad_agent_tools/ports.py, packages/agent-core/src/muad_agent_core/tools/result.py, packages/contracts/src/muad_contracts/channel.py, packages/agent-core/src/muad_agent_core/agent/failure.py, packages/agent-tools/src/muad_agent_tools/runtime/attachments.py, packages/agent-tools/src/muad_agent_tools/runtime/exports.py, packages/agent-tools/src/muad_agent_tools/shared/attachments.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/publication.py, apps/agent-runtime/src/muad_agent_runtime/application/export_ports.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_registration.py, tests/agent_runtime/test_attachment_tools.py, tests/agent_runtime/test_attachment_task_owner.py, tests/agent_runtime/test_export_tools.py, tests/agent_runtime/test_webchat_task_artifact_delivery.py, tests/agent_core/test_failure_state.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-010",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_runner_executor.py",
      "tests/agent_runtime/test_run_service.py",
      "tests/agent_runtime/test_finalize_run_sql.py",
      "tests/agent_runtime/test_message_delivery_recovery.py",
      "tests/agent_runtime/test_message_delivery_dispatch.py",
      "tests/agent_runtime/test_message_delivery.py",
      "tests/agent_runtime/test_export_skill_package.py",
      "tests/agent_runtime/test_export_delivery.py",
      "tests/agent_runtime/test_attachment_tools.py",
      "tests/agent_runtime/test_attachment_task_owner.py",
      "tests/agent_runtime/test_export_tools.py",
      "tests/agent_runtime/test_webchat_task_artifact_delivery.py",
      "tests/agent_core/test_failure_state.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01 · API-01。显式发送、导出附带交付和站内发布在发送前共用核对。复用 `run_artifact_key` 或真实发布身份，核实目标、不可变版本、校验值和跨 Run 可比的交付资源。

- **Invariants / Failure cases**　INV-02，RISK-01。§3.7 「附件发送、站内发布」。仅同一下游操作及冻结契约可证明安全时允许重入。进行中等待，未知只核实，实际降级按原事实展示，已送达才可重放。身份不全按受信目标保守阻止。
- **Verification**　TC-01，对应 E-02。同一附件在 Run A 已发但未确认，Run B 通过原路径、重新登记、导出、强制发送重试。核对原目标一次、备用目标零次，以及真实确认后原结果重放。
- **Non-goals / Compatibility**　不把路径、`delivery:{artifact_id}` 或防重命中当作送达，不改变投递意图。

### Checklist

- [x] 用测试收件端和审计分别对账，覆盖版本或校验值错配及独立目标。
- [x] 复用原交付读取，比较查询和发送次数，汇总第二批派发安全与历史读取成本。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T16:46:30.404Z] started tests=c1c066da0d7d
- [2026-12-26T16:53:41.459Z] reopen: 补充跨运行重登记、原目标与查询上限验证
- [2026-12-26T17:17:57.047Z] reopen: 附件引用增加版本后，终态输出的部分列仍缺版本，补充跨会话复制和发布提交未知测试

### Verification

- 针对原代码将 PENDING、DELIVERING、UNKNOWN、DEGRADED 直接当作已交付和 force 跳过检查的路径，用收件桩及独立 PG 回执补充回归。首次登记和重放均限定原目标和归属，复用授权读取，等待期间仅观察原键的持久状态。
- 2026-12-26T16:52:43.337Z PASS commands=1/1 executed=1 deduped=0 elapsed=29251ms tests=f0029ca79378 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-010 PASS exit=0
- 2026-12-26T16:54:41.613Z FAIL commands=0/1 executed=1 deduped=0 elapsed=29289ms tests=f0029ca79378 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-010 FAIL exit=2

- 首轮 179 通过。追加跨 Run 同件、换目标、同内容重新登记的强制交付及单条 SQL 计数后，夹具创建两个同会话活跃 Run 触发唯一约束，179 通过 1 失败。按真实顺序先结束原 Run。保留已核实任务产物的显式重发语义。观察回执由每轮两条 SELECT 收敛为一条。历史查询成本见 008。
- 2026-12-26T16:55:32.587Z PASS commands=1/1 executed=1 deduped=0 elapsed=27620ms tests=f0029ca79378 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-010 PASS exit=0

- 最终 `code-flow task finish --task TASK-010` 180 通过，0 跳过。未知时测试收件桩原始请求 1，备用 0。后继 Run 对相同产物或相同字节的新产物各读取 1 条 SQL，零新增发送。回执验证用隔离 PG，外部渠道真实收件和浏览器场景另验。

- 扩大终态回归发现，附件新增版本字段后，旧终态 SQL 仍按部分列构造缺少版本的对象，带输出的流等待未能结束。在现有同一条 SQL 投影版本，直接读取有类型的产物。跨 Run 副本换目标同样核查未决原件，站内发布异常按回执未核实处理。新增真实对话、终态 SQL 和站内失败回归。
- 2026-12-26T17:19:49.561Z PASS commands=1/1 executed=1 deduped=0 elapsed=60374ms tests=07a8ba40aa08 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-010 PASS exit=0

- 完整重跑 `code-flow task finish --task TASK-010` 265 通过，零跳过。终态 SQL 仍为 1 条，版本与内容同源。原件和副本改投备用目标均未发出。

## TASK-011: 让 Worker 按真实进展监督领取、心跳与停机

- **Status**: done
- **Depends**: TASK-010
- **Source**: agent-loop-performance.backend.design.md#332-worker-监督执行权与到期唤醒--feat-02feat-03, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-02, E-03
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-012, worker/harness-worker#RULE-013, worker/harness-worker#RULE-014, arch/harness-arch#RULE-014, time/harness-time#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/supervision.py, apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-worker/src/muad_agent_worker/results/dispatcher.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_worker_lifecycle.py, tests/agent_worker/test_scheduled_v2_observability.py, tests/agent_worker/test_capacity_webchat_worker_slots.py, tests/agent_worker/test_task_heartbeat_folding.py, tests/agent_worker/test_worker_wakeup_loops.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-011",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_worker_lifecycle.py",
      "tests/agent_worker/test_scheduled_v2_observability.py",
      "tests/agent_worker/test_capacity_webchat_worker_slots.py",
      "tests/agent_worker/test_worker_wakeup_loops.py",
      "tests/agent_worker/test_scheduled_v2_fire.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_task_heartbeat_folding.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-02 · API-02。令 `run_pending` 在轮初空槽数内领取并返回启动数。满轮有余量立即继续，满槽等释放，空队列等提示或慢扫。将领取结果、正常空轮、回传单项、调度小批和补扫有效页接入监督。

- **Invariants / Failure cases**　INV-03，RISK-02。§3.7 「领取、心跳、续租、重启」。正常等待覆盖单次 DB、HTTP 总时限和休眠，错误单列。真阻塞时取消并等旧协程退出再退避重启，清理超时标为不可用。按执行 ID 与 epoch 注销槽与心跳。
- **Verification**　TC-02，对应 S-02、E-03。持续积压、慢回传和长分页跨监督窗口均无误重启。注入真阻塞、取消清理超时、同执行换代与迟到回调，验证无重叠循环，下一项能继续完成。
- **Non-goals / Compatibility**　不扩大槽数，不以定时空打点掩盖阻塞，不在单循环取消时关闭共享资源。

### Checklist

- [x] 只有 `main.lifespan` 退出才按监督、槽及心跳、HTTP 与数据库池顺序关闭，验证旧回调不伤新任务。
- [x] 记录积压吞吐、空闲查询、满槽 CPU 和恢复后可用槽数，保持队深独立采样。补扫分页按 022 接入相同进展通知。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T16:56:25.465Z] started tests=f14fc260fbde
- [2026-12-26T17:09:06.635Z] reopen: 收尾修正退出通知与独立退避计时，验证恢复不额外等待监督轮询

### Verification

- 首轮 `code-flow task finish` 覆盖 7 个文件、111 例，通过真实 PostgreSQL、Redis、HTTP 与进程回收测试。检查慢回传跨监督窗口、阻塞及取消收尾超时、旧 epoch 注销、领取重启后后继任务完成。轮询间隔长于测试总时限时也须能接收退出通知并按独立退避重启。
- 本地配对探针使用独立迁移库，交替加载 `0ee8ad20` 与变更后的 Worker 领取及槽池代码，固定 8 槽、立即成功执行器，计时覆盖首次领取至全部终态提交。每组均核查数据库全部成功。探针不计入正式多副本验收。
- 积压吞吐按组中位数记录。每组 48 条的首轮 6 对由 187.13 降至 174.11 条/秒，复测 12 对由 190.61 至 188.32，复测各对相对变化中位数 +0.30%。每组 128 条的 10 对由 183.58 到 186.27，提交完成后再等 100 ms 的 SQL 总数从 2056 到 2054。短样本仍有波动，不能据此承诺端到端加速。
- 领取循环无外部提示，轮询间隔 1 秒。空队列首轮均为 2 条 SQL，随后 2.15 秒均为 4 条。只有 1 条任务、暂挂执行时，首次领取至空闲 SQL 从 12 降至 10。满槽稳态 2.15 秒均无领取 SQL，三组进程 CPU 中位数从 1.561 到 1.266 ms，释放后各恢复 8 个空槽。队深单独采样始终为 1 条 SQL。使用 SQLAlchemy 游标执行次数，未换算物理读写量。
- 当前补扫在每条结果处理后更新进展，翻页路径及跨页验证由 TASK-022 接入同一 `mark_loop_progress`。
- 2026-12-26T17:05:23.378Z PASS commands=1/1 executed=1 deduped=0 elapsed=35149ms tests=85a800fd7197 head=0ee8ad20a0f7 dirty=1 tests-changed
  - loop-011 PASS exit=0
- 2026-12-26T17:09:38.601Z PASS commands=1/1 executed=1 deduped=0 elapsed=31780ms tests=85a800fd7197 head=0ee8ad20a0f7 dirty=1 tests-changed
  - loop-011 PASS exit=0

- 最终 `code-flow task finish --task TASK-011` 111 通过，0 跳过。Ruff 对变更文件、mypy 对 Worker 包 124 个源文件及 `git diff --check` 均通过。

## TASK-012: 补齐 JOIN 取消回传并按原终态事件修复缺件

- **Status**: done
- **Depends**: TASK-010
- **Source**: agent-loop-performance.backend.design.md#332-worker-监督执行权与到期唤醒--feat-02feat-03, agent-loop-performance.backend.design.md#35-数据设计, agent-loop-performance.backend.design.md#43-发布监控与回退
- **Scenarios**: S-02, E-03
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-007, worker/harness-worker#RULE-008, persistence/harness-data#RULE-002, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/result_repair.py, tests/agent_worker/test_async_background_error_delivery.py, tests/agent_worker/test_scheduled_v2_transactions.py, tests/agent_worker/test_task_events.py, apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/agent-worker/src/muad_agent_worker/application/task_cancel.py, apps/agent-worker/src/muad_agent_worker/application/task_events.py, apps/agent-worker/src/muad_agent_worker/application/schedule_retention.py, apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py, apps/agent-worker/src/muad_agent_worker/api/admin_results.py, packages/contracts/src/muad_contracts/tool_runtime.py, tests/agent_worker/test_runtime_operation_races.py, tests/agent_worker/test_task_cancel.py, tests/agent_worker/test_scheduled_v2_retention.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_async_background_outbox.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-012",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_async_background_error_delivery.py",
      "tests/agent_worker/test_scheduled_v2_transactions.py",
      "tests/agent_worker/test_task_events.py",
      "tests/agent_worker/test_runtime_operation_races.py",
      "tests/agent_worker/test_task_cancel.py",
      "tests/agent_worker/test_scheduled_v2_retention.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_async_background_outbox.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-02 · API-02。单项终态与级联取消复用结果投影。Run 来源根任务及 Task 来源 JOIN 按原事件构造 `ToolResultRequest`。取消缺码补 `TASK_CANCELLED`，失败与取消无 result。批量路径用 RETURNING 配对。

- **Invariants / Failure cases**　INV-07，RISK-01、RISK-02。§3.7 「业务终态、级联取消与登记回传」、「过期清理」。发件保存点失败保留业务终态与告警，必要时保留无法重建的有界产物引用。把等待中已终态子项缺件检查并入补扫候选，缺行才锁后复核。按原时刻、序号、冻结哈希和 UUID5 规则补发件，按原终态事件唯一约束去重。
- **Verification**　TC-02、TC-07，对应 S-02、E-03。普通与级联取消各一条合法回传，BATCH 子项与无来源定时根零条。故障后并发补写仍一条，既有状态、尝试次数和指纹不变。与清理并发时保护待修来源，已清理或缺证据不得推定未发。
- **Non-goals / Compatibility**　保持保存点及独立渠道结算，不复制正文，不依赖重试已有 FAILED 行修复缺件，不重新执行业务。

### Checklist

- [x] 根任务和历史缺口先按租户及原事件只读盘点，再对可证实缺口演练定向补写、中断与重入。
- [x] 确认正常补扫无逐项探测，记录额外投影字节、逻辑块与 WAL，未核实来源保留可追踪状态。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T16:56:39.529Z] started tests=e892978e5c94
- [2026-12-26T17:14:06.028Z] reopen: 补充历史定向修复的父执行核属和无结果证据回归

### Verification

- 2026-12-27 由协调工作区先在 muad-acceptance / muad 按租户、实体、终态、发生时刻、原事件序号和冻结绑定执行只读盘点并回滚。一个租户的 Run 来源取消 3、完成 29、失败 2，无 Task 来源行。可核实缺件、墓碑、FAILED 发件及绑定冲突均 0。另有 1 条完成记录证据不足，未判作缺件，未写入集群。
- 按租户和原终态事件主键调用 result_repair.repair_result，每个事件独立事务。仅 REPAIRED 新增发件，EXISTS 保持原状态，UNVERIFIED 留待核实。隔离 PG 构造 1 条确证缺件，补写后回滚，重入补写，再入返回 EXISTS。清理过滤待核实来源。
- 独立 PG 以 0ee8ad20 为对照，事务回滚，预热 2 次后取 10 次中位数。32 个等待父项各有 1 个已发 JOIN 子项，父快照为 24 KB 重复文本。候选查询 1→1，pg_column_size 行总字节 28,416→9,472，单个缺件时为 9,509。EXPLAIN ANALYZE BUFFERS WAL 逻辑块 10→307，WAL 均 0，耗时 1.95→0.82 ms。缺件核对新增索引读，采用整页 CTE 后避免按父项重复扫描事件。总补扫 IO 需随 TASK-022 的无变化免锁免写一起复核。
- 同口径级联 32 个普通子项 SQL 38→7、耗时 13.56→5.88 ms、逻辑块 1,707→1,687、WAL 字节 86,642→78,102。32 个 JOIN 为 38→10、12.62→12.49 ms、1,820→2,439、87,824→121,858。1 个 JOIN 为 7→10、2.32→3.64 ms、95→101、2,631→3,856。旧路径漏发，新增保存点与真实发件有成本，不能据此认定全链路性能达标。SQL 数含保存点，块与 WAL 为逐条计划汇总，未含事务提交。
- 2026-12-26T17:12:24.517Z PASS commands=1/1 executed=1 deduped=0 elapsed=30747ms tests=6c8652c5ce26 head=0ee8ad20a0f7 dirty=1 tests-changed
  - loop-012 PASS exit=0
- 2026-12-26T17:15:18.064Z PASS commands=1/1 executed=1 deduped=0 elapsed=35219ms tests=6c8652c5ce26 head=0ee8ad20a0f7 dirty=1 tests-changed
  - loop-012 PASS exit=0
## TASK-013: 按到期队首并发回传并隔离迟到确认

- **Status**: done
- **Depends**: TASK-011, TASK-012
- **Source**: agent-loop-performance.backend.design.md#332-worker-监督执行权与到期唤醒--feat-02feat-03, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-02, E-03
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-007, worker/harness-worker#RULE-012, time/harness-time#RULE-002, api/harness-api#RULE-api-002, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/results/dispatcher.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-worker/src/muad_agent_worker/infrastructure/http_clients.py, apps/agent-worker/src/muad_agent_worker/worker/supervision.py, tests/agent_worker/test_runtime_operation_races.py, tests/agent_worker/test_worker_wakeup_loops.py, tests/agent_worker/test_capacity_webchat_worker_wiring.py, tests/agent_worker/test_async_background_error_delivery.py, tests/agent_worker/test_scheduled_v2_observability.py, tests/agent_worker/test_capacity_webchat_worker_notifications.py, tests/test_async_tool_dispatch_settings.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-013",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_runtime_operation_races.py",
      "tests/agent_worker/test_worker_wakeup_loops.py",
      "tests/agent_worker/test_capacity_webchat_worker_wiring.py",
      "tests/agent_worker/test_scheduled_v2_observability.py",
      "tests/agent_worker/test_capacity_webchat_worker_notifications.py",
      "tests/test_async_tool_dispatch_settings.py",
      "tests/agent_worker/test_async_background_error_delivery.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-02 · API-02。去掉 `ResultDispatcher` 跨波游标。每波从已到期且无有效租约的未删 PENDING 队首按 `(not_before,create_time,id)` 跳锁领取，按批上限、并发和 HTTP 预算的最小值限制宽度。

- **Invariants / Failure cases**　INV-03、INV-07，RISK-01、RISK-02。§3.7 「回传领取及锁外发送」、「收件、确认与推进水位」。锁后授租并持久化尝试，剩余租期内锁外发送，单项独立收尾。仅同事件且 `persisted=true` 可确认。ACK 与拒绝均在锁后核对原 owner、租期、有效性与状态。
- **Verification**　TC-02，对应 S-02、E-03。真实 HTTP 接收成功后首项 ACK 写失败，持续入队仍能到期重领。用真实退避替换手工解租的旧游标断言。覆盖慢项与快项、错事件、过期确认、跨租户竞争、耗尽和停机。
- **Non-goals / Compatibility**　重放沿用 `task-result:{event_id}`，不放宽退避、耗尽或业务终态，不混用渠道送达。

### Checklist

- [x] 对账重发同事件与实际消费次数，验证过期处理者无法修改新租约。
- [x] 比较积压回传延迟、SQL、锁等待和峰值并发，确认无饥饿与遗留 HTTP 请求。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T17:20:14.286Z] started tests=b53af93669c0
- [2026-12-26T17:28:44.241Z] reopen: 补充总 HTTP 等待受剩余租期限制及缺省构造继承进程并发预算

### Verification

- 将领取缩成一条按到期索引跳锁的 PG 更新，耗尽行原地结算。ACK 与拒绝共用锁后时钟和原行、租户、事件、owner、截止时间、状态校验。每波受启动批量、Worker 并发和 HTTP 连接数共同限制，总 HTTP 耗时扣除领取与提交。单项故障不取消同波其他项。
- 本地对照在同一份独立迁移库交替加载 `b9f3b17c` 与本次 dispatcher，真实 TCP 收件端延迟 35 ms，8 个连接，固定每波 8 条，预热后每组 24 条、4 对。每组均核对 24 个不同事件，24 行 SENT 且各只尝试 1 次。整批含 PG 确认耗时中位数 1082.70 → 204.48 ms，收件端第 95 百分位中位数 1027.78 → 189.91 ms，峰值 HTTP 并发 1 → 8。
- SQLAlchemy 业务游标调用 30 → 27，按 executemany 参数组展开的 SQL 执行数 51 → 27，排空后的空轮查询 2 → 1。独立连接每 20 ms 采样 `pg_stat_activity`，两版均未观察到锁等待，不能排除采样间隙中的短暂等待。对照仅覆盖本地派发与带延迟回执，不等同多副本验收或物理磁盘 IO。
- 2026-12-26T17:27:46.925Z PASS commands=1/1 executed=1 deduped=0 elapsed=33644ms tests=72f0f4862c26 head=b9f3b17c00c6 dirty=1 tests-changed
  - loop-013 PASS exit=0
- 2026-12-26T17:29:18.904Z PASS commands=1/1 executed=1 deduped=0 elapsed=33794ms tests=72f0f4862c26 head=b9f3b17c00c6 dirty=1 tests-changed
  - loop-013 PASS exit=0
- 两轮声明测试分别通过 49 项、50 项，均无跳过。第二轮增加 HTTP 总时限覆盖，并复核缺省策略受进程并发预算约束。真实 Runtime 收件端用例注入首次 ACK 提交失败，同一事件重放两次仅产生一条 Inbox、一条 TOOL_RESULT_RECEIVED。行锁等待超过租期及同 owner 重新领取后，旧请求均不能覆盖新结果。
- 用 `pg_stat_statements` 另测同条件 4 对，每 24 条中位数共享块访问（hit + read）866.5 → 949（+9.5%），其中 read 0 → 0，WAL 字节 68,057 → 69,570（+2.2%）。每波从到期队首重新检索，收尾先按主键锁定，再核对租期并更新。小表执行计划出现顺序扫描和哈希连接，无法将增量精确归因到其中某一步。
- 同模板克隆的两库预置积压，连续 6 组各 24 条，整组耗时中位数 1126.77 → 223.70 ms，收件端 P95 中位数 1049.24 → 172.36 ms。每组中位共享块访问 910.5 → 1225.5（+34.6%），read 0 → 0，WAL 字节 443,022 → 192,998.5。合计每版 144 条，SQL 306 → 162，返回行 432 → 288，共享块访问 5,460 → 7,226，WAL 字节 2,138,007 → 999,878。SQL 执行与返回行下降，共享块访问上升，WAL 波动大，现有样本无法证明整体数据库 IO 下降。
- 连续积压探针首次误在每组后断言队列已空，该轮失败并剔除，改为所有组结束后检查排空。临时探针组装时两次语法错误未产生样本。试验使用 `ctid` 定位未稳定降低块访问，保留主键锁后复核。上述仅为本地实验，未改动最后一次声明测试通过的代码和测试文件。

## TASK-014: 领取时跳过被锁计划，推进前复核原执行权

- **Status**: done
- **Depends**: TASK-011
- **Source**: agent-loop-performance.backend.design.md#332-worker-监督执行权与到期唤醒--feat-02feat-03, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#43-发布监控与回退
- **Scenarios**: S-03, E-03
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-004, worker/harness-worker#RULE-013, worker/harness-worker#RULE-014, time/harness-time#RULE-002, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_worker/test_agentic_skill_argv.py, tests/agent_worker/test_task_events.py, tests/agent_worker/test_worker_outcomes.py, apps/agent-worker/src/muad_agent_worker/application/execution_lease.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/batch_fanout.py, tests/agent_worker/test_batch_fanout.py, tests/agent_worker/test_batch_fanin.py, tests/agent_worker/test_task_defaults_from_settings.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_worker/test_model_images.py, tests/agent_worker/test_worker_lifecycle.py, tests/agent_worker/test_task_cancel.py, tests/agent_worker/test_task_lease_epoch.py, apps/agent-worker/src/muad_agent_worker/worker/claimer.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/agent-worker/src/muad_agent_worker/application/task_events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/checkpoints.py, apps/agent-worker/src/muad_agent_worker/application/agentic/cancellation.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/infrastructure/db_clock.py, tests/agent_worker/test_scheduled_v2_claim.py, tests/agent_worker/test_worker_leases.py, tests/agent_worker/test_task_deadline.py, tests/agent_worker/test_task_event_group_boundaries.py, tests/agent_worker/test_task_heartbeat_folding.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-014",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_agentic_skill_argv.py",
      "tests/agent_worker/test_task_events.py",
      "tests/agent_worker/test_worker_outcomes.py",
      "tests/agent_worker/test_batch_fanout.py",
      "tests/agent_worker/test_batch_fanin.py",
      "tests/agent_worker/test_task_defaults_from_settings.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_worker/test_model_images.py",
      "tests/agent_worker/test_worker_lifecycle.py",
      "tests/agent_worker/test_task_cancel.py",
      "tests/agent_worker/test_task_lease_epoch.py",
      "tests/agent_worker/test_scheduled_v2_claim.py",
      "tests/agent_worker/test_worker_leases.py",
      "tests/agent_worker/test_task_deadline.py",
      "tests/agent_worker/test_task_event_group_boundaries.py",
      "tests/agent_worker/test_task_heartbeat_folding.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-03 · API-02。候选预筛合并取时，复用领取与队深资格谓词。按 Schedule → Execution 跳锁。遇锁退出该次事务，轮内排除该计划或单个立即任务，保持同计划 FIFO。锁后新语句取 PG 时间再复核并授租。

- **Invariants / Failure cases**　INV-03、INV-04，RISK-02。§3.7 「领取、心跳、续租、重启」。段首复用原取时往返核对执行 ID、owner、epoch、租期、取消与截止。`_reload_task` 禁借新代次。准备、批事件、检查点、建子及成功收尾均在原锁内重检，CAS 未命中走 `_resolve_cas_miss`。
- **Verification**　TC-02、TC-03，对应 S-03、E-03。改写 `test_claim_takes_the_schedule_lock_first` 的阻塞断言。真实双会话中 A 持锁时 B 可领，A 解锁后仍按序。跨截止、换代或取消均零新派发、零成功写入。双 Worker 屏障仅等待首轮。
- **Non-goals / Compatibility**　预筛不授予执行权，不改变普通写路径的锁行为。模型额度窗口仍用 Redis 服务端时间。

### Checklist

- [x] 比较锁等待、候选往返、空扫与竞争下的每成功读块。核对批量行全部锁定后再读时刻及序号。
- [x] 归档约定示例采用 ✅ 锁后新语句取时或原子更新依赖锁后实时时刻，❌ 用事务起点或锁前时间续租。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "time/harness-time",
    "ref": "RULE-002",
    "before": "Run/Task 的租约、迟到、排队期限判断统一使用 PostgreSQL now()/statement_timestamp；取消检查在同一行锁事务内完成；宿主时钟只用于计时、退避和展示。 例外：模型调用实时容量/租约窗口、续租、清扫与重建的原子判定使用 Redis 6.2.20 服务端 Lua TIME（不依赖客户端墙钟），Run/Task 执行权、准入、业务期限与取消仍使用 PostgreSQL 时间。",
    "rule": "Run、Task 和调度的执行权、准入、租约、迟到及业务与排队期限由 PostgreSQL 时间裁决。需要加锁时，在同一事务内锁齐相关行后用新语句取 statement_timestamp()，或在同一原子语句中依赖已锁行用 clock_timestamp() 计算更新时刻。同一行锁事务内复核取消，禁止以锁前时间授租、续租或确认执行权。模型调用的实时容量与租约窗口、续租、清扫和重建仍由 Redis 服务端 Lua TIME 原子判定。宿主时钟只用于计时、退避和展示。",
    "evidence": "TC-03 在持锁跨租期和截止时间时复核真实执行权，TC-06 和 TC-09 分别核对续跑期限与模型窗口。✅ 锁齐全部行后以新语句取时，或原子语句依赖已锁行求实时时刻。❌ 用事务起点或锁前时间续租。"
  }
]
```

### Log

- [2026-12-26] created
- [2026-12-26T17:20:24.851Z] started tests=434ded981735

### Verification

- 2026-12-27 隔离 PG 对照 b9f3b17c，空表或两个可领候选，快照为 24 KB 重复文本，每轮回滚。预热 2 次后取 10 次中位数，旧版持计划锁场景取 3 次。SQL 数不含保存点和提交。EXPLAIN ANALYZE BUFFERS WAL 逐条汇总，SELECT 逻辑块含缓存命中。
- 空扫 SQL 2→1、SELECT 逻辑块 3→3，耗时 2.869→1.416 ms。每次立即领取 SQL 7→7、SELECT 逻辑块 13→13、全部逻辑块 36→36、WAL 字节 2,354→2,354，耗时 5.409→4.094 ms。计划领取依次为 9→8、37→37、61→61、2,544→2,544、6.184→4.296 ms。
- 持计划 A 的锁 125 ms 时，旧版等锁后领取 A，新版跳过并领取 B。每成功 SQL 9→10、SELECT 逻辑块 37→50、全部逻辑块 61→76、WAL 字节 2,544→2,679，耗时 132.624→6.655 ms。持 A 队首执行锁或立即队首执行锁时旧版均无成功，无法按每成功比较。新版分别用 11、9 条 SQL 和 52、23 个 SELECT 逻辑块成功领取下一计划或立即任务。遇锁时重试会增读，轮内按计划或立即任务去重并限制尝试次数，整体效果需结合全链路负载复核。
- 批写按租户、执行 ID 排序锁齐后，在同一新语句读取 PG 时刻及序号下界，行锁等待期间失效的组不得写入。
- 2026-12-26T17:38:22.487Z PASS commands=1/1 executed=1 deduped=0 elapsed=89885ms tests=d05b6d2a4b14 head=b9f3b17c00c6 dirty=1 tests-changed
  - loop-014 PASS exit=0
## TASK-015: 按最近到期时间唤醒调度并在 Fire 锁后授租

- **Status**: done
- **Depends**: TASK-014
- **Source**: agent-loop-performance.backend.design.md#332-worker-监督执行权与到期唤醒--feat-02feat-03, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-03, S-04, E-03
- **Spec-Refs**: arch/harness-arch#RULE-014, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-006, worker/harness-worker#RULE-016, time/harness-time#RULE-time-001, time/harness-time#RULE-002, api/harness-api#RULE-001, api/harness-api#RULE-004, test/harness-test#RULE-002, test/harness-test#RULE-003, test/harness-test#RULE-test-001
- **Paths**: tests/agent_worker/test_scheduled_v2_observability.py, tests/agent_worker/test_scheduled_v2_claim.py, apps/agent-worker/src/muad_agent_worker/worker/claimer.py, tests/agent_worker/conftest.py, tests/capacity/test_capacity_webchat_load_driver.py, tests/capacity/worker_load.py, tests/agent_worker/test_schedule_queries_actions.py, tests/agent_worker/test_scheduled_v2_confirm_quota.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_worker/test_scheduled_v2_lifecycle.py, tests/agent_worker/test_scheduled_v2_revisions.py, tests/agent_worker/test_scheduled_v2_human_races.py, tests/agent_worker/test_scheduled_v2_human.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_task_service.py, tests/agent_worker/test_worker_lifecycle.py, tests/agent_worker/test_capacity_webchat_worker_slots.py, apps/agent-worker/src/muad_agent_worker/api/tasks.py, apps/agent-worker/src/muad_agent_worker/api/deps.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/infrastructure/wakeup_hint.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-worker/src/muad_agent_worker/api/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/api/admin_schedules.py, apps/agent-worker/src/muad_agent_worker/api/human_interactions.py, apps/agent-worker/src/muad_agent_worker/application/schedule_confirm.py, apps/agent-worker/src/muad_agent_worker/application/schedule_lifecycle.py, apps/agent-worker/src/muad_agent_worker/application/human_interactions.py, apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, tests/agent_worker/test_scheduler.py, tests/agent_worker/test_scheduler_misfire.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_scheduled_v2_delivery.py, tests/agent_worker/test_schedule_precheck_batch.py, tests/agent_worker/test_schedule_bad_revision_isolation.py, tests/agent_worker/test_schedule_hardening_concurrency.py, tests/agent_worker/test_schedule_lease_fencing.py, tests/agent_worker/test_worker_wakeup_loops.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-015",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_scheduled_v2_observability.py",
      "tests/agent_worker/test_scheduled_v2_claim.py",
      "tests/capacity/test_capacity_webchat_load_driver.py",
      "tests/agent_worker/test_schedule_queries_actions.py",
      "tests/agent_worker/test_scheduled_v2_confirm_quota.py",
      "tests/agent_worker/test_scheduled_v2_fire.py",
      "tests/agent_worker/test_scheduled_v2_lifecycle.py",
      "tests/agent_worker/test_scheduled_v2_revisions.py",
      "tests/agent_worker/test_scheduled_v2_human_races.py",
      "tests/agent_worker/test_scheduled_v2_human.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_task_service.py",
      "tests/agent_worker/test_worker_lifecycle.py",
      "tests/agent_worker/test_capacity_webchat_worker_slots.py",
      "tests/agent_worker/test_scheduler.py",
      "tests/agent_worker/test_scheduler_misfire.py",
      "tests/agent_worker/test_scheduled_v2_confirm.py",
      "tests/agent_worker/test_scheduled_v2_delivery.py",
      "tests/agent_worker/test_schedule_precheck_batch.py",
      "tests/agent_worker/test_schedule_bad_revision_isolation.py",
      "tests/agent_worker/test_schedule_hardening_concurrency.py",
      "tests/agent_worker/test_schedule_lease_fencing.py",
      "tests/agent_worker/test_worker_wakeup_loops.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-03 · API-02。空闲轮用一次索引窄查询取 PG 时刻、最近可扫计划与坏修订，等待扣除查询耗时并受兜底周期限制。先登记等待后查库。复用 Redis 分用途合并调度和领取提示，未提交或无变化不广播。

- **Invariants / Failure cases**　INV-03、INV-04，RISK-02、RISK-03。§3.7 「确认、改期或恢复计划」、「到期准入并写 Fire、执行与调度进度」、「发布唤醒提示」、「业务终态与独立渠道交付」。稳定顺序的 MATERIALIZED 候选跳锁，复核状态、修订、指针和租约，UPDATE 依赖已锁行用 `clock_timestamp()` 起租。仅 Schedule 持租。锁外准入后锁内重验，唯一计划时刻一次裁决。占租、抢空与无进展均有界退避。
- **Verification**　TC-03、TC-11，对应 S-03、S-04、E-03。草稿预检零执行零投递，确认重跑预检，触发时版本漂移显式失败。核对契约往返、提醒计划、提前改期、用户及管理员恢复、回答与补扫就绪、准入小批提交。查库期间提示、丢失、重复、回滚、发布超时及多副本竞争下逐槽对账。A 持锁时 B 可触发。延迟跨原租期后重领仍有完整租期。
- **Non-goals / Compatibility**　不增常驻轮询频率或 leader，不变更 DST、错过、配额、预检和投递意图。计划生效与实际送达分别核实。

### Checklist

- [x] 比较空表、未来、坏行和占租队首的执行计划及逻辑块。保留锁后一次批量授租，Fire 生成执行后及时提示领取。
- [x] 对照空闲后 8 条、48 条及持续积压，分同用户与多用户记录到期至建执行、领取、完成、送达各段及 P95。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T17:41:37.433Z] started tests=f84646129e2f

### Verification

- 调度和领取在查询前登记各自的信号，提交后按用途合并提示。调度按 PG 最近可扫时间等待，跳锁并按原修订和指针 CAS，锁后起租。领取先按原序排候选，再逐行核实槽位，无候选时在同一语句中取未来可领时间。按租户只统计目标状态。
- 本机九窗前后对照见 [015 报告](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.015.md)、分组 CSV、两份 PG 计划 JSONL 与各轮压缩明细。through14 → after15c，8 条 24 个成功样本到期至完成 P95 为 9,474.05 → 398.60 ms，48 条 96 个成功样本 9,748.39 → 911.68 ms。192 积压 384 次成功，吞吐 32.45 → 66.63 次/秒，逻辑块 2,778.77 → 964.62 块/成功。同用户 2 成功、6 配额拒绝。计划均为 NONE，送达列留空。
- 首次提示改动和后续有序预筛两版均出现积压吞吐下降，已保留。万条未来、异常或占租队首扫描局部增加逻辑块。预筛的 192 行槽位关联检查从 192 次降到 1 次。真实模型、渠道、交替对照和正式性能结论仍待核验。Worker 与压测入口严格类型检查 127 文件通过。
- 2026-12-26T18:07:52.341Z PASS commands=1/1 executed=1 deduped=0 elapsed=222449ms tests=1ad60f0d8222 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-015 PASS exit=0
## TASK-016: 补齐混合游标与空洞处理，回归连续窗口淘汰

- **Status**: done
- **Depends**: TASK-013, TASK-015
- **Source**: agent-loop-performance.backend.design.md#333-重连与排队--feat-04feat-06, agent-loop-performance.backend.design.md#35-数据设计, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#31-现状与证据
- **Scenarios**: B-01
- **Spec-Refs**: im/harness-im#RULE-im-005, im/harness-im#RULE-019, arch/harness-arch#RULE-014, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/event_tail_hub.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_events.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, apps/agent-runtime/src/muad_agent_runtime/application/sse.py, tests/agent_runtime/test_capacity_webchat_shared_tail.py, tests/agent_runtime/test_event_tail_batching.py, tests/agent_runtime/test_capacity_webchat_retention.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-016",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_capacity_webchat_shared_tail.py",
      "tests/agent_runtime/test_event_tail_batching.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-04 · API-03。先复核 A 已有的注册、首读与补读逻辑。保留 `_rebuild` 循环重查实时下界，覆盖其回归。冷频道由同轮最低游标首读调整为先核实最高合法游标及真实水位再建立尾窗。低游标独立补页，晚加入的高游标可独读缺页。相同位置共用在途读取，返回批次前释放数据库会话。

- **Invariants / Failure cases**　INV-05，RISK-02、RISK-03。§3.7 「流式交付和断线」、「过期清理」。`_drain` 和 `_rebuild` 每次 await 或 yield 返回都重看实时 `floor_seq`。修正空页直接推进到目标或读水位的分支。按实际末行前进，追上后无等待截取不可变行。空洞按有效提示或节拍重读，不能抬高消费点。终态序号按订阅者核对，确无终态行也须先排除遗漏正文。
- **Verification**　TC-04，对应 B-01。两行窗口下先收 1–2，补 3–4 时再淘汰 5–6，反复暂停后最终 1–8 各一次且有序。验证同水位迟到、短页、末段软删、已读终态、超前、过期、删除会话、Run 过滤和跨节点重连。
- **Non-goals / Compatibility**　不改公开事件、TailBatch 或游标契约，不让非法游标推进频道或断连取消共享读取与 Run。

### Checklist

- [x] 200、2,000、10,000 条仅缺末条时核对授权、游标和读页，普通路径零额外 SQL，单个缺口每节拍至多一次补读。
- [x] 0 和 9999 同时或先后接入时尾端不等低位翻完历史。比较首条、页数、读块、峰值内存，验证分序与追加原子。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T18:08:37.806Z] started tests=a78a6eb823d8

### Verification

- 复核基线 `3293d4fb`。保留同轮相邻游标的一页查询与窗口淘汰后复查实时下界。远距首尾共用一次有界读取的 PG 快照，尾端先建立已核验窗口，低位从自身位置补页。已启动频道的高位独自补页，相同位置共用在途读取，取消单个等待者不取消共享任务。
- 短页及空页不确认缺口。同水位补查和有效提示可唤醒重试，Run 按真实消费位置复核可见正文与终态。保留开流租户、会话、软删、超前、过期核验，回复只过滤本 Run 及可投递行。分配序号与写入沿用同事务，未提交时从另一连接检查不可见。
- 2026-12-26T18:25:27.861Z PASS commands=1/1 executed=1 deduped=0 elapsed=41998ms tests=a78a6eb823d8 head=3293d4fb9ad7 dirty=1
  - loop-016 PASS exit=0

- PostgreSQL 15.18 独立克隆库用 `EventWriter.append_many` 构建固定连续正文。对照同一进程加载 `3293d4fb` 与本次 `RunService`、`EventTailHub`，交替次序，每组预热一对另计时 8 对，以中位数报告。每轮冷频道、每页 200 行、窗口 512 行。首条时间从开流含授权校验至首个事件，同时接入的两端同起点，先后接入则分别起算。低位收到首条先暂停，待高位到达后继续逐条核实 1 到 N 有序且唯一。另 4 对只取 `tracemalloc` 峰值中位数，代表 Python 分配量，非进程 RSS。
- 下表箭头左为基线，右为本次，无箭头表示两版相同。单为 N−1，邻为 N−2 与 N−1，首尾为 0 与 N−1。按克隆库 OID 取 `pg_stat_statements` 差值，读页 SQL 不含每流一次合并的 Run 授权与会话游标边界查询。首轮截至所有订阅者各得首条，全程含低位取完整段。共享块计命中加读取，含开流查询，所有组实际 read 均为 0。下表内存为首轮峰值。

| N 与接入顺序 | 高位首条 ms | 低位首条 ms | 首轮读页 SQL | 首轮共享块 | 首轮 KiB | 全程读页 SQL | 全程共享块 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 200 单 | 4.604→4.572 | — | 1 | 15 | 334→334.5 | — | — |
| 200 邻 | 6.694→6.189 | 6.684→6.178 | 1 | 25 | 341→342 | — | — |
| 200 首尾同时 | 9.668→8.630 | 9.651→8.616 | 1 | 36 | 645→646 | 1 | 36 |
| 2,000 单 | 5.047→4.732 | — | 1 | 15 | 334 | — | — |
| 2,000 邻 | 6.242→6.025 | 6.231→6.013 | 1 | 25 | 341→342 | — | — |
| 2,000 首尾同时 | 46.383→9.025 | 9.230→9.011 | 10→1 | 133→35 | 1396→652 | 17→10 | 205→133 |
| 10,000 单 | 4.825→4.644 | — | 1 | 15 | 334 | — | — |
| 10,000 邻 | 6.265→6.260 | 6.252→6.247 | 1 | 25 | 341→342 | — | — |
| 10,000 首尾同时 | 179.415→9.455 | 9.290→9.440 | 50→1 | 574→35 | 1396.5→652 | 97→50 | 1087→574 |
| 10,000 低先 | 135.641→2.621 | 4.704→4.839 | 50→2 | 574→38 | 1394→639.5 | 97→51 | 1087→577 |
| 10,000 高先 | 3.452→3.599 | 4.970→3.902 | 3→2 | 39→35 | 634→634.5 | 52→51 | 578→574 |

- [脱敏原始样本](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.016.csv)按实际顺序保留预热、计时和内存轮。页数列以 PG 语句为准。初版预热用 Hub 逻辑页数核对 SQL 时失败，旧版高位先到的空查询未计入逻辑页，剔除该轮后按 PG 重新采集。首轮尝试将两页串行读取，万条低位首条中位数 7.88 → 11.46 ms，故改用同一查询。最终万条同时接入时首读语句含两个有界页。窗外 `EXPLAIN (ANALYZE, BUFFERS)` 确认会话序号唯一索引分别返回 200、1 行，计数器足够时未执行额外最大值扫描。
- 万条同时接入、低位先到、高位先到三组的全程 Python 峰值依次为 1408.5 → 909、1394 → 1229、865 → 861 KiB。万条首尾同时、低位先到的低位首条及高位先到的高位首条分别上浮 0.150、0.135、0.147 ms。单页及相邻订阅的峰值变化不超过 1 KiB。不能从局部样本断言所有路径的延迟均下降，结果不代替多副本负载或人工 B-01 验收。
- 声明回归 84 项通过、0 跳过，覆盖相同消费点取消一方、短页与空页同水位恢复、两行窗口连续淘汰后 1–8 有序各一次、软删末段、已消费终态、混合非法游标、删除会话、跨连接 Redis 提示和隔离 Hub 重放。改动文件 Ruff、Runtime 两个模块严格 mypy、`git diff --check` 通过。

## TASK-017: 按原对象和 epoch 回收 Runtime 槽并协调直领

- **Status**: done
- **Depends**: TASK-013, TASK-015
- **Source**: agent-loop-performance.backend.design.md#333-重连与排队--feat-04feat-06, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-01, B-02
- **Spec-Refs**: arch/harness-arch#RULE-014, time/harness-time#RULE-002, worker/harness-worker#RULE-002, im/harness-im#RULE-020, test/harness-test#RULE-test-001
- **Paths**: tests/async_tool_slots.py, tests/agent_worker/test_runtime_operation_races.py, tests/agent_runtime/test_local_skill_wait.py, tests/agent_runtime/test_capacity_webchat_queue_projection.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/supervisor.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_pump.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/continuation_execution.py, apps/agent-runtime/src/muad_agent_runtime/application/runtime_wakeup.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py, tests/agent_runtime/test_capacity_webchat_clock_lease.py, tests/agent_runtime/test_tool_wait_state_machine.py, tests/agent_runtime/test_runtime_wakeup_topics.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-017",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_capacity_webchat_runtime_slots.py",
      "tests/agent_runtime/test_capacity_webchat_clock_lease.py",
      "tests/agent_runtime/test_tool_wait_state_machine.py",
      "tests/agent_runtime/test_runtime_wakeup_topics.py",
      "tests/agent_runtime/test_capacity_webchat_queue_projection.py",
      "tests/agent_runtime/test_local_skill_wait.py",
      "tests/agent_worker/test_runtime_operation_races.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-06 · API-03。直领和续跑返回已领 epoch，监督查询前保存 Run、epoch 与原 asyncio.Task。原归属查询同时投影 epoch、状态、owner 及租期。取消前无等待比较对象和代次，回调只释放自身一次。

- **Invariants / Failure cases**　INV-03、INV-06，RISK-01、RISK-02。§3.7 「发布唤醒提示」、「领取、心跳、续租、重启」。复用 `_pending`、`free_slots`、`wait_for_slot` 与提示代次。锁内占槽、锁外领取。满槽合并信号，释放后积压先获一次全局领取机会。直领保留本次 submission 与材料，失败归还占位。
- **Verification**　TC-06，对应 S-01、B-02。受控延迟 A 的旧回收查询，A 等待退出，同 Run 新 epoch B 开始后再放行。旧查询和旧回调均不取消或释放 B。并发直领、续跑、取消与关闭下，在领加在跑不超上限。
- **Non-goals / Compatibility**　不加第二套唤醒机制，不因每次完成无条件查库，不把旧快照当成当前执行权。

### Checklist

- [x] 验证单槽持续直领下旧请求仍推进，提示丢失、满槽及关闭无忙等。
- [x] 核对监督查询往返不增加，独立统计空闲 SQL 与领取等待，保留回答后的续跑预算。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T18:08:55.809Z] started tests=d6e2162e02c7

### Verification

- 2026-12-27 隔离 PG 15，以 3293d4fb 为对照。SQL 统计仅含业务语句，逻辑块为 EXPLAIN ANALYZE BUFFERS WAL 的共享命中与读取之和。监督与空扫使用同一条已领取 Run，预热后取 10 次中位数。空闲回收、满槽领取均为 0 条 SQL。无可领项时每轮 SQL 1→1、逻辑块 1→1，耗时 1.310→1.367 ms，空扫中位数增加 0.057 ms，需结合全链路复核。单个活跃槽监督 SQL 2→1、逻辑块 2→2，耗时 1.024→0.788 ms。无积压片段完成后单次观察 80 ms，附加 SQL 1→0、逻辑块 3→0。
- 单槽竞争按新旧版本交替各 12 轮，丢弃首 2 轮。已满时较早的 Run 请求领取，暂停唤醒交付到下一次直领到达，后到者一旦抢先则持槽 25 ms。自可用槽出现至旧请求片段启动的中位数为 44.024→7.611 ms，期间 SQL 11→6。两条请求全部完成并观察 40 ms 时总 SQL 均为 12。此为受控争用下的领取等待，未计入模型和端到端时延。
- S-01、B-02 对应自动回归覆盖同 Run 的旧查询、旧完成回调、原 owner 新代次、人工回答后的绝对期限、直领提交和材料、满槽提示合并、丢提示后慢扫、在领取消及关闭。监督只读取活动槽对应的 PG 执行代次，状态、owner 和租期仍在同一 SQL 内裁决。
- 2026-12-26T18:21:07.690Z FAIL commands=0/1 executed=1 deduped=0 elapsed=103509ms tests=84547fb82a60 head=3293d4fb9ad7 dirty=1 tests-changed
  - loop-017 FAIL exit=2
- 首轮发现连续两页加锁时，扫描到达页预算会在第 257 项前过早慢等。保留无提示续扫一次，连续无进展有界等待。独立 PG 对空扫逐次注入提示，2 次查询后进入等待，关闭可退出。
- 2026-12-26T18:26:37.226Z PASS commands=1/1 executed=1 deduped=0 elapsed=107773ms tests=84547fb82a60 head=3293d4fb9ad7 dirty=1 tests-changed
  - loop-017 PASS exit=0
## TASK-018: 按页选择可锁会话并轮转被锁队头

- **Status**: done
- **Depends**: TASK-017
- **Source**: agent-loop-performance.backend.design.md#333-重连与排队--feat-04feat-06, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-01, B-02
- **Spec-Refs**: arch/harness-arch#RULE-014, time/harness-time#RULE-002, worker/harness-worker#RULE-002, im/harness-im#RULE-020, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_webchat_human_binding.py, tests/agent_runtime/test_run_idempotency.py, tests/agent_runtime/test_capacity_webchat_admission_release.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_pump.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/local_skill_wait.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/continuation_execution.py, apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py, tests/agent_runtime/test_capacity_webchat_clock_lease.py, tests/agent_runtime/test_capacity_webchat_queue_projection.py, tests/agent_runtime/test_tool_wait_state_machine.py, tests/agent_runtime/test_local_skill_wait.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-018",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_run_service.py",
      "tests/agent_runtime/test_webchat_human_binding.py",
      "tests/agent_runtime/test_run_idempotency.py",
      "tests/agent_runtime/test_capacity_webchat_admission_release.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_slots.py",
      "tests/agent_runtime/test_capacity_webchat_clock_lease.py",
      "tests/agent_runtime/test_capacity_webchat_queue_projection.py",
      "tests/agent_runtime/test_tool_wait_state_machine.py",
      "tests/agent_runtime/test_local_skill_wait.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-06 · API-03。保留已有首次过期过滤、EXISTS、活跃排除与共享候选页。页内一次 `LIMIT 1 FOR UPDATE OF conversation SKIP LOCKED` 选首个可锁会话。仅领取路径对 Run、Continuation 也跳锁，失败释放事务接续。

- **Invariants / Failure cases**　INV-03、INV-06，RISK-02。§3.7 「领取、心跳、续租、重启」、「写检查点、问题与等待，回答后排队」。按 `(update_time,id)` 及轮初上界有界翻页，预算可跨首满页，耗尽在泵内保存游标并退避，到上界回绕。依次锁 Conversation、Run、Continuation 后按 PG 时刻核对 OPEN 提交、快照、epoch、等待代次、水位、取消、期限及直领来源。
- **Verification**　TC-06，对应 S-01、B-02。分别准备 128 个过期项和 128 个合法锁定项，让第 129 项胜出。保持新增并释放旧队首，验证回访。逐层锁冲突、预取失效、扫描期间通知和迟到直领不得重复启动。
- **Non-goals / Compatibility**　首次排队期限仅适用于满足阶段及期限条件的 CREATED 且 epoch 为零的项。不改普通收件写锁，不新增持久游标。

### Checklist

- [x] 区分候选页、锁查询与总 SQL，拒绝逐项试锁整页，比较读块、满槽 CPU 及队列年龄。
- [x] 核对人工回答、异步及本地 Skill 恢复跨首次期限，原提交幂等、冲突与取消均保持。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T18:30:01.029Z] started tests=1d33fca75a1f

### Verification

- 在 017 集成树上保留领取原实现作对照。PG 隔离克隆按同一时间戳的不同会话生成 1、128、129 项，每形状新旧交替 8 对，前 2 对预热，记录 4 次迭代的全部样本 [v1](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.018.v1.jsonl)、[v2](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.018.v2.jsonl)、[v3](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.018.v3.jsonl)、[v4](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.018.v4.jsonl)。sql 为 SQLAlchemy 调用数，calls 为该库 pg_stat_statements 计数（含事务控制），blocks 是同窗共享块命中加读取。满槽另测每轮 250 次 run_once。age 从布置记录 update_time 到领取后计时，含灌入与 ANALYZE，仅作对照。
- 首版每次构造页锁语句，正常队首 9.879 → 11.769 ms。第二版固定有序数组查询，第三版复用不含数据的资格语句并移除空排除集，第四版以上次实际尝试的位置续页。最终单候选、正常队首、锁 127、锁 128、过期 128 领取中位数分别 9.330 → 8.021、9.704 → 8.350、16.318 → 8.233、21.083 → 11.768、9.302 → 7.908 ms。逻辑块分别 50 → 50、64 → 65、716 → 190、729 → 204、64 → 64。正常队首多一块，服务端 0.269 → 0.342 ms。锁 128 时两版均两页，锁语句 3 → 2，总 SQL 9 → 8，队龄 113.250 → 102.401 ms。满槽始终无 SQL，该组 250 次进程 CPU 0.368 → 0.381 ms。以上为局部诊断，整链路另测。
- 声明回归覆盖会话、Run 和续跑行冲突、预取后整页被抢、同时间戳、连续新增、锁后失效、人工回答与幂等、首次期限、绝对期限、异步和本地 Skill，直领需复核自己的 epoch 和提交。收件方原有阻塞锁不变。
- 2026-12-26T18:38:12.924Z FAIL commands=0/1 executed=1 deduped=0 elapsed=120038ms tests=8ec8c405ccca head=c51b7bd40b79 dirty=1 tests-changed
  - loop-018 FAIL exit=2

- 首次 finish 执行 220 项，219 通过，一项队列投影旧断言要求领取在 Run 锁上阻塞。实际已跳锁返回。改用独立连接验证锁未放开前返回空、排队投影和事件不变且不授租，解锁后原子推进一次。仍保留受理计数写入的锁等待断言。
- 2026-12-26T18:41:05.853Z FAIL commands=0/1 executed=1 deduped=0 elapsed=133469ms tests=8ec8c405ccca head=c51b7bd40b79 dirty=1 tests-changed
  - loop-018 FAIL exit=2

- 第二次 finish 的投影断言已通过。另 1/220 租户准入故障模拟超时。排查仅见两个既有模拟服务，隔离 PG 无遗留连接和克隆，未放宽超时；本轮期间另有同机不同库的批量灌数，后续单独复跑。
- 在 [额外一万会话](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.018.large.jsonl) 下发现 v4 队首可领取时 67 → 150 块，故放弃整页先联查后排序。v5 固定窄页顺序后按会话主键相关锁定，新增另一连接核实余下 127 会话都可锁。[v5 小库](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.018.v5.jsonl)正常队首 64 → 64 块，9.645 → 7.550 ms，锁 128 时 729 → 457 块，18.015 → 10.248 ms。[v5 一万会话](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.018.largev5.jsonl)队首 67 → 67 块，8.532 → 8.390 ms，锁 128 时 864 → 594 块，19.040 → 10.666 ms，队龄 160.643 → 150.755 ms。两版单候选、过期组都无块增，满槽 SQL 都为零。大库队首服务端中位 0.328 → 0.341 ms、队龄 149.801 → 151.306 ms，需持续观察。
- 2026-12-26T18:43:32.633Z PASS commands=1/1 executed=1 deduped=0 elapsed=102413ms tests=8ec8c405ccca head=c51b7bd40b79 dirty=1 tests-changed
  - loop-018 PASS exit=0

- v5 新增独立连接断言，最终 code-flow task finish 221/221 通过，零跳过，102.41 s，tests_changed=true，dirty=true。应用两模块 Ruff 和 strict mypy 通过。未执行人工 S-01、B-02。

## TASK-019: 用一次事实联查校验首次子任务回执

- **Status**: done
- **Depends**: TASK-016, TASK-018
- **Source**: agent-loop-performance.backend.design.md#334-异步结果--feat-07, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-02, E-03
- **Spec-Refs**: arch/harness-arch#RULE-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-007, persistence/harness-data#RULE-001, api/harness-api#RULE-api-002, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_async_background_semantics.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_facts.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_operations.py, apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py, apps/agent-runtime/src/muad_agent_runtime/api/tool_results.py, packages/contracts/src/muad_contracts/tool_runtime.py, tests/agent_runtime/test_scheduled_v2_task_inbox.py, tests/agent_runtime/test_scheduled_v2_task_operations.py, tests/agent_runtime/test_late_background_result.py, tests/architecture/test_import_direction.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-019",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_async_background_semantics.py",
      "tests/agent_runtime/test_scheduled_v2_task_inbox.py",
      "tests/agent_runtime/test_scheduled_v2_task_operations.py",
      "tests/agent_runtime/test_late_background_result.py",
      "tests/architecture/test_import_direction.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-07 · API-04。在 `task_facts.py` 用窄 JOIN 一次读取未删子执行与终态事件。替换 `_verify_task_receipt` 两次取数，复用已锁操作核实归属。即使首次 operation.task_id 为空也须证明绑定。

- **Invariants / Failure cases**　INV-07，RISK-01、RISK-02。§3.7 「收件、确认与推进水位」。核对租户、actor、子任务、父执行、操作、调用、无来源 Run、JOIN、冻结哈希、执行状态及事件实体类型、ID、序号和终态。允许 DEADLINE_EXCEEDED 对应 FAILED。以 TaskEvent 主键保存 receipt_event_id。
- **Verification**　TC-07，对应 S-02、E-03。先改 `seed_task_operation` 构造真实 JOIN 关系。拒绝同租户错子、错来源、错操作者、跨租户、非终态、错哈希及软删，操作状态和收件均不推进。
- **Non-goals / Compatibility**　不将 receipt_event_id 当作 Inbox.event_id，不因来源清理丢失已核实的合法重复 ACK。

### Checklist

- [x] 合法回执首次事实读取 2 → 1，重复按已存指纹与归属核对，冲突不得覆盖。
- [x] 并发重送后只推进一次，迟到不复活终态。记录整个接收事务 SQL 与块访问。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T18:43:45.836Z] started tests=bb754f7e73d1

### Verification

- 亲测旧版允许同租户同快照的错误调用。改用真实 JOIN 子执行夹具，首次按锁定的操作一次核对执行与终态，保留 DEADLINE_EXCEEDED → FAILED，未持久化前不应答。重复仅用已存指纹、收件归属和操作绑定，避免依赖已清理来源。RUN 仍先锁会话、Run、续跑，再锁操作。TASK 不再先读一遍同一操作。两生产文件净减 35 行，Ruff、strict mypy 通过。
- [接收事务](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.019.jsonl)在同一 PG 隔离克隆交替新旧 12 对。每次新创建父、子、操作、终态，再首送、原样重送。另建一套仅更改来源调用 ID。首两对预热，余下 10 对中位数。首送事实查询 2 → 1，事务应用 SQL 8 → 6，逻辑块 34 → 32，5.909 → 5.574 ms。重送事实查询均 0，应用 SQL 3 → 2，逻辑块 9.5 → 7，4.405 → 3.846 ms。错绑 12 次旧版全接受，新版全拒绝，块 33 → 8。calls 包含事务控制，blocks 为同库语句统计增量。仅限本地测试数据，未替代 S-02、E-03 人工检查。
- 2026-12-26T18:46:53.825Z PASS commands=1/1 executed=1 deduped=0 elapsed=24359ms tests=e425f869f198 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-019 PASS exit=0

- code-flow task finish 77/77 通过，零跳过，24.36 s，tests_changed=true，dirty=true。三种失败/取消终态双并发都只写一次，清理后重复确认成功。

## TASK-020: 先核对存量绑定，再消除结果列表逐项查询

- **Status**: done
- **Depends**: TASK-019
- **Source**: agent-loop-performance.backend.design.md#334-异步结果--feat-07, agent-loop-performance.backend.design.md#35-数据设计, agent-loop-performance.backend.design.md#43-发布监控与回退
- **Scenarios**: S-02
- **Spec-Refs**: persistence/harness-data#RULE-001, persistence/harness-data#RULE-data-001, api/harness-api#RULE-api-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-007, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_operations.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_facts.py, apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py, apps/agent-runtime/src/muad_agent_runtime/api/tool_operations.py, tests/agent_runtime/test_scheduled_v2_task_operations.py, tests/agent_runtime/test_scheduled_v2_task_inbox.py, tests/agent_runtime/test_late_background_result.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-020",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_scheduled_v2_task_operations.py",
      "tests/agent_runtime/test_scheduled_v2_task_inbox.py",
      "tests/agent_runtime/test_late_background_result.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-07 · API-04。按租户只读核查 TASK 操作写入及隔离历史副本，对照原 `(create_time DESC,id DESC)` 最新收件。验证 `terminal_event_id` 到 `Inbox.event_id` 的完备性和等价性后，方可使用现有唯一索引分页 LEFT JOIN。

- **Invariants / Failure cases**　INV-07，RISK-02。§3.7 「收件、确认与推进水位」。有结果时同时匹配租户、事件键、operation、父 Execution、子 task、TASK_EVENT 及未删。保留无结果的空指针和未就绪操作。无过滤只数操作，ready 三态的计数与页条件一致，单查共用装配。
- **Verification**　TC-07，对应 S-02。覆盖 0、1、30、100、101 项、末空页、同时间戳、空错指针、孤儿、多收件、软删和迟到。逐项对齐排序、最新结果、总数及 DTO。大量无关 Inbox 下在窗外跑真实 `EXPLAIN (ANALYZE, BUFFERS)`。
- **Non-goals / Compatibility**　无证据、错绑或计划无益时停止切换，回到设计评估单一按页批取方案。不在线双读、补造关联或建索引，不阻塞独立取消修复。

### Checklist

- [x] 保留历史样本覆盖、差异数和执行计划。列表目标为核属、计数、关联页共 3 条 SQL，单项不增加。
- [x] 对比原百项 103 次与候选的实际块、排序、扫描行及耗时，确认查询结果保留原业务状态。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T18:47:37.808Z] started tests=2a36fe0b79eb

### Verification

- [历史可用性和绑定反例](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.020-bindings.json)。验收库 0073 按租户只读检查，TASK 操作 0 行，历史差异无法估计。当前 `receive_result` 首次写入会同事务绑定事件，但唯一索引只约束同租户未删事件，无法证明存量指针完备。采用设计允许的按页批取最新有效收件，不依赖指针，不双读、补写或建索引。只复用三种参数化语句结构，租户、父执行和页边界每次绑定。
- 隔离 PG 刻意构造 11 个操作，软删 1 个，10 个可见项中 5 个 DTO 差异。旧读法让操作 1 取到误挂的收件 7，按子任务核对后取回收件 1。父执行错误、子任务错误、RUN_EVENT、空子任务各一条误判为就绪，现均无结果，就绪数 6 → 2。两份有效结果分别带空、错误指针，按事件指针查询都会漏。相同创建时间取较大收件 ID，迟到结果保留取消事实。单查与列表逐项一致，单查 SQL 有子任务 3 → 3，无子任务 3 → 2。新建小表未分析时有子任务的单查共享块 5 → 6，等量夹具执行 `ANALYZE` 后为 3 → 3，无子任务为 3 → 2。
- [方案比较](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.020-strategies.json)。同租户 21,061 条收件下，逐项 LATERAL 在百项页仍扫收件 100 遍。先关联整个父项再分页在 2 万项父任务下出现临时块写入。无筛选先取操作页再 LEFT JOIN 并按操作 DISTINCT ON 取最新，空页不扫收件。有筛选按同一有效关联计数、过滤、去重后分页。两条路径都只投影工具名，未返回冻结参数。
- [本地成本](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.020-cost.json)。同一隔离 PG 中以 `464b0789` 为原版，目标父执行 101 项，同租户另有 20,960 份无关收件。预热后交替 5 对，32 父项批读为 3 对。每次按库 OID 取整事务 `pg_stat_statements` 增量，SQL 列不含事务控制，块为共享命中加读取。常规夹具的总数、排序及 DTO 差异为 0，WAL 增量均为 0。表内为中位数，局部测量不代替 S-02 人工验收。

| 查询 | 应用 SQL | 共享块 | 耗时 ms | Python CPU ms |
|---|---:|---:|---:|---:|
| 1 项 | 4 → 3 | 3,398 → 1,164 | 8.659 → 5.171 | 2.450 → 1.572 |
| 30 项 | 33 → 3 | 35,559 → 1,164 | 59.812 → 6.169 | 16.985 → 2.656 |
| 100 项 | 103 → 3 | 113,189 → 1,164 | 170.987 → 8.453 | 46.059 → 4.799 |
| 第 101 项 | 4 → 3 | 3,398 → 1,164 | 8.657 → 5.118 | 2.575 → 1.554 |
| 末空页 | 3 → 3 | 2,289 → 55 | 6.196 → 2.461 | 1.926 → 1.482 |
| 空父项 | 3 → 3 | 2,289 → 9 | 6.434 → 2.527 | 1.930 → 1.465 |
| 就绪 100 项 | 103 → 3 | 115,407 → 2,273 | 176.005 → 9.476 | 49.202 → 4.960 |
| 未就绪 100 项 | 103 → 3 | 115,407 → 2,277 | 177.145 → 7.879 | 42.062 → 3.234 |
| 32 个父项各 30 项 | 1,056 → 96 | 1,137,888 → 36,266 | 1,839.810 → 146.465 | 459.025 → 55.681 |

- [窗外执行计划](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.020-plans.json)。百项页 `EXPLAIN (ANALYZE, BUFFERS)` 逐 SQL 汇总，收件扫描 100 → 1 遍，2,106,100 → 21,061 行，排序 101 → 2 次，输出均 200 行，未写临时块。执行时间 102.762 → 2.851 ms。收件仍需一次顺序扫描，带就绪筛选时计数与取页各一次，尚不能推论任意表规模下的绝对耗时。
- 2026-12-26T19:00:38.308Z PASS commands=1/1 executed=1 deduped=0 elapsed=21700ms tests=2a36fe0b79eb head=464b07891939 dirty=1
  - loop-020 PASS exit=0
- 声明回归 59 项通过、0 跳过，含真实子执行及终态事件首次回执后的单查与列表比对。改动 Python 文件 Ruff、Runtime 模块严格 mypy 和 `git diff --check` 通过。

## TASK-021: 合并取消水位并串行化子任务创建与取消

- **Status**: done
- **Depends**: TASK-019
- **Source**: agent-loop-performance.backend.design.md#334-异步结果--feat-07, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-02, E-03
- **Spec-Refs**: worker/harness-worker#RULE-001, worker/harness-worker#RULE-002, worker/harness-worker#RULE-004, worker/harness-worker#RULE-005, worker/harness-worker#RULE-008, api/harness-api#RULE-006, time/harness-time#RULE-002, snapshot/harness-snapshot#RULE-011, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/claimer.py, apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/agent-worker/src/muad_agent_worker/application/execution_lease.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, tests/agent_worker/test_agentic_skill_argv.py, tests/agent_worker/test_task_operation_children.py, tests/agent_worker/test_task_cancel.py, tests/agent_worker/test_scheduled_v2_transactions.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, apps/agent-worker/src/muad_agent_worker/application/agentic/async_results.py, apps/agent-worker/src/muad_agent_worker/application/agentic/async_dispatch.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/suspension.py, apps/agent-worker/src/muad_agent_worker/application/runtime_operations.py, apps/agent-worker/src/muad_agent_worker/application/task_cancel.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py, apps/agent-worker/src/muad_agent_worker/api/runtime_operations.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_operations.py, tests/agent_worker/test_async_dispatch.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_runtime_operation_races.py, tests/agent_worker/test_batch_fanout.py, tests/agent_worker/test_scheduled_v2_human_races.py, tests/agent_runtime/test_scheduled_v2_task_operations.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-021",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_agentic_skill_argv.py",
      "tests/agent_worker/test_task_operation_children.py",
      "tests/agent_worker/test_task_cancel.py",
      "tests/agent_worker/test_scheduled_v2_transactions.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_worker/test_async_dispatch.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_runtime_operation_races.py",
      "tests/agent_worker/test_batch_fanout.py",
      "tests/agent_worker/test_scheduled_v2_human_races.py",
      "tests/agent_runtime/test_scheduled_v2_task_operations.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-07 · API-04。在 `async_results.py` 统一初读、推进、恢复和补扫。用调用与 operation 双重身份合并。可信 CANCELLED 即使 task_id、result 皆空也移出 pending，原声明仅替换一次。禁止对已取消项创建或补建。

- **Invariants / Failure cases**　INV-03、INV-07，RISK-01、RISK-02。§3.7 「异步接管及建子任务」、「收件、确认与推进水位」。已请求取消阻止派发，不能证明已停。回执序号不倒退，同序冲突拒绝。迟到及带取消事实的 LATE 仅留证，不能解除未知写。初建与补建和本地取消共用 `lock_operation`，按 operation → 所涉 Schedule、Fire → 根、父、子锁序执行。
- **Verification**　TC-07，对应 S-02、E-03。覆盖取消先到、等待后取消、创建先提交、控制在途与迟到重送。验证本地取消先提交时零建子，反序时取消能定位唯一子项。父失租、到期、指纹冲突或已有终态拒绝补建。
- **Non-goals / Compatibility**　不从 Runtime 空 task_id 推断 Worker 无子项，不伪造回执，不改变 BATCH 聚合或投递规则。

### Checklist

- [x] 复用 `task-operation:{operation_id}:submit`，同事务绑定本地操作、子执行和排队事件，幂等命中仍核属、actor、来源、输入及子身份。
- [x] 仅通过受信恢复视图复核准备与冻结输入。核对跨服务取消传播及无重复 HTTP、业务派发和结果消费。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T18:47:52.547Z] started tests=2c3ced2bf0d3

### Verification

- 采用同一套按调用和操作身份合并的水位规则。确认取消按原声明替换为 TASK_CANCELLED，不生成回执。单独的请求阻止派发，不代表已停止。迟到结果仅留证，既有消费序号和事件 ID 不回退。
- 建子和取消先按租户、操作取事务锁，再核对本地操作行。新行延至 Schedule、Fire、执行树和父执行权锁后写入，避免外键提前锁父行。接管只用受信恢复视图及准备指纹，初建使用本次已准备的输入。子项、操作和唯一排队事件共享事务。
- 声明测试扩充本地父失租、隔离 PG 并发键、建子和取消两种提交顺序、事件失败回滚及真实 HTTP 控制和结果回传。
- 2026-12-26T19:01:48.421Z FAIL commands=0/1 executed=1 deduped=0 elapsed=82919ms tests=05077f67e9f5 head=464b07891939 dirty=1 tests-changed
  - loop-021 FAIL exit=2
- 首轮新增测试误用同事务缓存的 pg_stat_activity 快照，并在续跑前重置了模型计数。改用 pg_locks 的实时阻塞关系并贯穿同一段脚本，保留次数断言。
- PG 15 隔离库，对照 464b0789。交替执行，前 6 轮预热并更新表统计，后 12 轮取中位数。新建子任务增加本地操作持久化和核属，SQL 5→6、共享命中和读取块 39→48、耗时 7.671→8.585 ms。幂等重放 SQL 3→4、块 29.5→11、耗时 5.567→6.434 ms。两个并发相同调用 SQL 8→10、块 67.5→61.5、耗时 11.638→14.216 ms。先取消 SQL 3→3、块 27→13.5。等效已绑定取消 SQL 24→23、块 121.5→119。
- 旧版建子后未记录操作，真实取消 0/12 定位成功，3 条 SQL 仅登记意图。新版 12/12 定位，23 条 SQL 含子项终态、唯一事件及发件，不能用旧版漏执行成本充当等效成功。首建与竞争成本需计入全链路。
- 2026-12-26T19:07:14.442Z PASS commands=1/1 executed=1 deduped=0 elapsed=55393ms tests=05077f67e9f5 head=464b07891939 dirty=1 tests-changed
  - loop-021 PASS exit=0
- 等效接管按同库新旧调用顺序直接运行 Runtime 业务函数与 Worker 建子，不计 HTTP 传输和事先制备提交。每轮独立父项，先读取列表、复核冻结输入、建子，再以同一操作重复接管，确认子 ID 唯一。旧版每次建子后还会单查操作。预热 6 轮并 ANALYZE，交替测量后 12 轮，中位数首次补建 SQL 14→12、块 102→102、耗时 13.352→12.665 ms、WAL 3608→4065 字节。重复接管 SQL 12→10、块 77.5→65、耗时 12.330→10.916 ms、WAL 54→162 字节。接管减少查询但写放大仍在，不能推断所有路径均无回退。
- 声明测试 167 项通过、无跳过。Worker 126 份文件 mypy 及变更文件 Ruff 通过。

## TASK-022: 跨页恢复第 101 项并消除无进展补扫写入

- **Status**: done
- **Depends**: TASK-021
- **Source**: agent-loop-performance.backend.design.md#334-异步结果--feat-07, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-02, E-03, S-04
- **Spec-Refs**: api/harness-api#RULE-api-001, api/harness-api#RULE-006, worker/harness-worker#RULE-001, worker/harness-worker#RULE-002, worker/harness-worker#RULE-008, persistence/harness-data#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001, im/harness-im#RULE-015, worker/harness-worker#RULE-003
- **Paths**: tests/agent_worker/helpers.py, tests/agent_worker/test_async_background_outbox.py, apps/agent-worker/src/muad_agent_worker/application/result_repair.py, apps/agent-worker/src/muad_agent_worker/application/agentic/async_results.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/suspension.py, apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/infrastructure/task_operation_client.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_operations.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_scheduled_v2_human_races.py, tests/agent_worker/test_async_dispatch.py, tests/agent_worker/test_worker_lifecycle.py, tests/agent_runtime/test_scheduled_v2_task_operations.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-022",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_async_background_outbox.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_scheduled_v2_human_races.py",
      "tests/agent_worker/test_async_dispatch.py",
      "tests/agent_worker/test_worker_lifecycle.py",
      "tests/agent_runtime/test_scheduled_v2_task_operations.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-07 · API-04。等待前检查、恢复和补扫共用 `read_operations`。按首屏总数限制分页，完整恢复读全，已知等待集合齐全可停。每页及每项提交真实进展。补扫仅投影必要身份、水位、排序和缺件标记。

- **Invariants / Failure cases**　INV-07，RISK-02。§3.7 「写检查点、问题与等待，回答后排队」、「收件、确认与推进水位」、「业务终态与独立渠道交付」。保留未就绪项，按现有契约核对页号、总数、归属和重复，顺序在 Runtime 校验。断页或漂移不据此补建。锁外 HTTP 单页时限纳入监督。按轮初 PG 上界和 `(update_time,id)` 轮转，失败也推进，重启从头。
- **Verification**　TC-02、TC-07，对应 S-02、E-03、S-04。改 `MemoryOperations` 真实分页，100 条已消费历史加第 101 项待处理，不扩大等待集合。验证早到、乱序、取消、迟到、漂移、并发补扫与重启。同一实例验证轮转读取的 ID，不能依赖 update_time 被改写。
- **Non-goals / Compatibility**　不加分页协议字段或数据库游标，不用 ready 页替代全部状态。独立复用原列表契约，三查询联验由 030 汇总。

### Checklist

- [x] 无进展时不加行锁、业务行零更新。真实变化锁后重读，全部就绪才提示，提前齐备同租约续行，终态父任务不恢复。
- [x] 实测 32 个父项各 30 条的 HTTP 分页、总 IO 和监督进展，缺失发件修复与普通空扫分别计数。在 S-04 中独立核对业务终态与实际送达。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T19:10:32.303Z] started tests=67b5e5642546

### Verification

- 第 101 项按历史、早到与补扫三种路径验收，故障页覆盖错页、页长、总量、断页、重复调用、重复操作、错属与丢响应。等待只保留原集合，完整恢复读全。Runtime 负责稳定排序，Worker 核对页形、归属和跨页唯一性。每页总时限与读超时共用预算。轮初取 PG 语句时间，候选多读一个排序位置判断回绕，缺件仍只联查本批。仅发现推进才锁后合并，迟到审计只锁终态，按原回执去重。
- [五版 70 个窗口](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.022.csv) 使用独立 PG 克隆和真实 TCP。每版空扫 3、无变化 7、连续四次每轮新增 1 个缺件，首轮保留但不计中位数。A / 019 / 020 / 021 / 022 分别为 A、before、list、prior、after。32×30 每轮 HTTP 32 页 960 项，022 监督进展 64 次。无变化时 A → 021 → 022，Worker SQL 66 → 66 → 1，Runtime 1056 → 96 → 96，总逻辑块 3508 → 1003 → 659，行锁和更新各 32 → 32 → 0，WAL 6150 → 6244 → 0 字节，耗时 423.934 → 212.065 → 121.021 ms。空扫块 2 持平，耗时 1.947 → 5.251 → 5.343 ms，样本少，不据此认定零回退。缺件场景 022 每轮 717 块、两次加锁、父项零更新。四个子执行终态已有四条发件，未请求渠道交付，不能算实际送达。
- 2026-12-26T19:18:26.551Z PASS commands=1/1 executed=1 deduped=0 elapsed=31335ms tests=b9e95995dc35 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-022 PASS exit=0
## TASK-023: 提供只读模型尝试核实接口和可信容量拒因

- **Status**: done
- **Depends**: TASK-022
- **Source**: agent-loop-performance.backend.design.md#335-每轮-cpu-与-io--feat-08, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#43-发布监控与回退
- **Scenarios**: E-04
- **Spec-Refs**: arch/harness-arch#RULE-001, model/harness-model#RULE-002, model/harness-model#RULE-003, persistence/harness-data#RULE-001, persistence/harness-data#RULE-008, secret/harness-secret#RULE-001, secret/harness-secret#RULE-005, time/harness-time#RULE-002, test/harness-test#RULE-test-001
- **Paths**: packages/contracts/src/muad_contracts/model_control.py, packages/contracts/src/muad_contracts/scheduling.py, packages/contracts/src/muad_contracts/__init__.py, apps/agent-runtime/src/muad_agent_runtime/api/model_capacity.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_call_evidence.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_lua.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_store.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/agent-worker/src/muad_agent_worker/infrastructure/task_capacity_client.py, tests/contracts/test_model_control_contract.py, tests/contracts/test_model_control_slot_contract.py, tests/agent_runtime/test_model_capacity_api.py, tests/agent_runtime/test_scheduled_v2_task_capacity.py, tests/agent_runtime/test_model_call_evidence.py, tests/agent_runtime/test_model_capacity_reserve_settle.py, tests/agent_runtime/test_model_control_lua.py, tests/agent_runtime/test_model_control_cluster.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-023",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/contracts/test_model_control_contract.py",
      "tests/contracts/test_model_control_slot_contract.py",
      "tests/agent_runtime/test_model_capacity_api.py",
      "tests/agent_runtime/test_scheduled_v2_task_capacity.py",
      "tests/agent_runtime/test_model_call_evidence.py",
      "tests/agent_runtime/test_model_capacity_reserve_settle.py",
      "tests/agent_runtime/test_model_control_lua.py",
      "tests/agent_runtime/test_model_control_cluster.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-08 · API-05。先交付 Task 容量 HTTP 契约。复用 `ModelCallEvidenceStore.get_batch` 按原尝试批取最小状态与结算结论。Runtime 的 `TaskCapacityPort.reserve` 截住 reused。Lua、`_map_control_error`、Worker 客户端共享 `data.reason` 的闭集。

- **Invariants / Failure cases**　INV-09，RISK-01、RISK-03。§3.7 「模型开始、预占与发送」、「模型结算与业务落盘」。核验服务身份、租户、actor、owner 类型与 Execution、模型、原尝试和期限。缺失或错属不暴露资源。区分单次超限、窗口不足、组满、物理 Key 忙、份额、UNKNOWN 积压、恢复与控制面故障。原因不明不授权派发。
- **Verification**　TC-09，对应 E-04。真实 PG、Redis Cluster 和 HTTP 验证批量混入越权项、迟提交、失效证据与 reused 不生成新授权。核对 Lua 同槽显式 KEYS、组与 Key 同时受限、TIME 窗口和控制态恢复。
- **Non-goals / Compatibility**　只用于异常核查，禁止 Worker 直读 Runtime 私表、重新预占试探、返回原始证据或明文。保留原索引及授权语义。

### Checklist

- [x] 断言只读请求不产生新占额、结算或释放，批内无逐尝试 PG 查询，首尝与续租不查此接口。
- [x] 同步契约导出、调用方与负例，先部署服务端能力再切执行者。执行者启用以 024 的接管验证为前提。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T19:18:32.228Z] started tests=65294fe1cfb1

### Verification

- 异常恢复通过现有内部服务身份鉴权，按 Execution、actor 与租户校验，整批按尝试主键查证，模型、原期限（Redis 毫秒精度）、归属、留存期或结算状态不合一律不可核实。管理端可把 UNKNOWN 人工结算为 NOT_SENT，故同条读取按审计资源索引排除有管理授权的终态。API 不回传资源或正文。未切执行者，先在隔离服务验证。
- [117 个真实 HTTP 窗口](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.023.csv)，前后各 9 轮，PG 克隆、Redis Cluster，首轮保留不计中位。原重复预占 9/9 仍给授权，现 9/9 为 409，均只产生一个名额。首次、重入、忙、续租、结算的 SQL/逻辑块分别保持 5/17、5/14、4/12、0/0、1/7。预占 21.532 → 21.175 ms，重入 19.642 → 20.632、忙 19.526 → 20.061、续租 14.896 → 14.999、结算 20.084 → 20.637 ms，保留慢项。只读核实 1 与 32 项各 2 SQL，7 与 37 块，17.233 与 18.310 ms，零 WAL。错误 actor 403、1 SQL。Lua 真实单机和集群拒因、时间窗口、恢复与份额另列入声明回归。
- 2026-12-26T19:24:22.637Z PASS commands=1/1 executed=1 deduped=0 elapsed=25616ms tests=65294fe1cfb1 head=c51b7bd40b79 dirty=1
  - loop-023 PASS exit=0
## TASK-024: 关联模型逻辑调用和实际尝试，阻止接管后重发

- **Status**: done
- **Depends**: TASK-023
- **Source**: agent-loop-performance.backend.design.md#335-每轮-cpu-与-io--feat-08, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-04, S-01
- **Spec-Refs**: arch/harness-arch#RULE-005, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-006, model/harness-model#RULE-002, model/harness-model#RULE-003, persistence/harness-data#RULE-002, persistence/harness-data#RULE-008, worker/harness-worker#RULE-009, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_continuation_loading.py, tests/agent_worker/test_scheduled_v2_agentic_summary.py, packages/agent-core/src/muad_agent_core/model/budget.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, tests/agent_runtime/test_capacity_webchat_queue_projection.py, tests/agent_runtime/test_capacity_webchat_pool_allocator.py, tests/agent_runtime/test_capacity_webchat_provider_pool.py, packages/agent-core/src/muad_agent_core/model/__init__.py, tests/agent_runtime/test_runner_executor.py, tests/agent_runtime/test_model_images.py, tests/agent_runtime/test_capacity_webchat_reply_generations.py, tests/agent_runtime/test_execution_audit.py, tests/agent_runtime/test_event_group_boundaries.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_model_images.py, tests/agent_worker/test_task_event_group_boundaries.py, tests/agent_worker/test_agentic_runner_cancel.py, tests/agent_core/test_model_images.py, tests/agent_core/test_model_attempts.py, packages/agent-core/src/muad_agent_core/tools/identity.py, packages/agent-core/src/muad_agent_core/agent/continuation.py, packages/agent-core/src/muad_agent_core/model/attempt_recovery.py, packages/agent-core/src/muad_agent_core/model/attempts.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/model/provider.py, packages/agent-core/src/muad_agent_core/model/openai_provider.py, packages/agent-core/src/muad_agent_core/model/errors.py, packages/contracts/src/muad_contracts/tool_events.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/model_call_trace.py, apps/agent-runtime/src/muad_agent_runtime/application/model_gateway.py, apps/agent-runtime/src/muad_agent_runtime/application/model_completion_evidence.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/context_compaction.py, apps/agent-runtime/src/muad_agent_runtime/application/public_events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/model.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/checkpoints.py, apps/agent-worker/src/muad_agent_worker/application/agentic/compaction.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, apps/console-platform/backend/src/muad_console_platform/application/run_event_query_service.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/run_event_query_repository.py, tests/acceptance/capacity/test_model_execution.py, tests/acceptance/capacity/test_worker_delivery.py, tests/acceptance/capacity/probes.py, tests/agent_core/test_runner.py, tests/agent_core/test_openai_provider.py, tests/agent_runtime/test_model_control_missing_evidence.py, tests/agent_runtime/test_model_control_recovery.py, tests/agent_runtime/test_execution_activity.py, tests/agent_runtime/test_model_recovery.py, tests/agent_runtime/test_context_compaction_artifacts.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_worker/test_worker_leases.py, tests/agent_worker/test_task_model_renew.py, tests/console_platform/test_run_event_details.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-024",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_run_service.py",
      "tests/agent_runtime/test_continuation_loading.py",
      "tests/agent_worker/test_scheduled_v2_agentic_summary.py",
      "tests/agent_runtime/test_capacity_webchat_queue_projection.py",
      "tests/agent_runtime/test_capacity_webchat_pool_allocator.py",
      "tests/agent_runtime/test_capacity_webchat_provider_pool.py",
      "tests/agent_runtime/test_runner_executor.py",
      "tests/agent_runtime/test_model_images.py",
      "tests/agent_runtime/test_capacity_webchat_reply_generations.py",
      "tests/agent_runtime/test_execution_audit.py",
      "tests/agent_runtime/test_event_group_boundaries.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_model_images.py",
      "tests/agent_worker/test_task_event_group_boundaries.py",
      "tests/agent_worker/test_agentic_runner_cancel.py",
      "tests/agent_core/test_model_images.py",
      "tests/agent_core/test_model_attempts.py",
      "tests/agent_core/test_runner.py",
      "tests/agent_core/test_openai_provider.py",
      "tests/agent_runtime/test_model_control_missing_evidence.py",
      "tests/agent_runtime/test_model_control_recovery.py",
      "tests/agent_runtime/test_execution_activity.py",
      "tests/agent_runtime/test_model_recovery.py",
      "tests/agent_runtime/test_context_compaction_artifacts.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_worker/test_worker_leases.py",
      "tests/agent_worker/test_task_model_renew.py",
      "tests/console_platform/test_run_event_details.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-08 · API-01、API-05。Core 在重试外确定 `logical_call_id`，每次尝试分配 `call_attempt_id`，覆盖绕过常规重试的窗口收尾与摘要。两端开始事件先持久化用途、身份和序次，审计、预占、结算与产生业务事实的尝试按尝试关联。同步 Console 读取和导出。

- **Invariants / Failure cases**　INV-08、INV-09，RISK-01、RISK-03。§3.7 「模型开始、预占与发送」、「模型结算与业务落盘」。仅新获配且身份、版本、执行权及期限有效时发送。可信未获配或已结算 NOT_SENT 才能按原预算继续。明确供应商 429 要有拒绝证据和结算确认。finally、部分正文、单独结算或管理释放均不能证明业务完成。
- **Verification**　TC-09、TC-08，对应 E-04、S-01。受理后杀进程，覆盖三种任务重试安全性、无检查点、丢预占响应、复用、迟提交、断流、解析失败、仅 finally、成功无回复、证据丢失或冲突。测试端最多一次实际受理。可信 429 按 Retry-After 和剩余预算再试。
- **Non-goals / Compatibility**　禁止把关联字段放入供应商请求或公开结果，不凭任务重排重置尝试，不在任务锁内发 HTTP。发送与接管同批切换。

### Checklist

- [x] 两端在原事件读取中核对未闭合尝试，补建、工具或模型前先批查。只有匹配的已结算业务事实可续行。未知不释放、不重发，主调用待核实，Worker 不可重试。
- [x] 验证 PG 先结算、Redis 只重放已提交结论，首尝无新增 PG 查询或提交，续租零 PG。摘要未知不重发，保留历史、告警计量并继续主流程。进程中断使用现有容量服务栈单独实测。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T19:24:34.718Z] started tests=209046e212bb

### Verification

- 在隔离 PostgreSQL 克隆、Redis 与现有四服务 CapacityStack 上以真实 TCP 探针接收为闸门，对 Runtime、三类 Worker 分别 SIGKILL 后在原地址重启，见 `agent-loop-performance.024-kill.jsonl`。4 窗共受理 4 次，各留 1 条 UNKNOWN 占用，无第二次发送。运行中 Runtime 由原回收器以 RUN_ABANDONED 收尾，无再次领取。READ_ONLY、IDEMPOTENT 均从 epoch 1 到 2，在无检查点时核实后以 MODEL_CALL_OUTCOME_UNKNOWN 不可重试收尾。NON_RETRYABLE 在 epoch 1 以 TASK_RESULT_UNVERIFIED 终止。崩溃探针不是实际渠道验收。
- `agent-loop-performance.024.csv` 合并 019 前、023 与本轮的 189 个独立容量 HTTP 窗，按组去首窗取中位。预占、续租、结算 SQL 为 5、0、1，共享块 17、0、7，与 023 相同。1/32 项核实各 2 条 SQL、7/37 块、零 WAL。没有据此推断整链吞吐。沿用原 PG 先写与 Redis 已提交重放、Console 按审计 ID 精确查询及导出，开始、完成、审计使用同一物理 ID。删除只由测试调用的第二个重试循环，回归改走实际 Runner 和审计写入。
- 2026-12-26T19:50:40.209Z FAIL commands=0/1 executed=1 deduped=0 elapsed=140834ms tests=a52b6ab682b5 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-024 FAIL exit=2

- 首轮声明回归 586 项中失败 10，跳过 0。查到直连模型没有池化预占但有完整响应，单独标明直连且仍要求业务事实。按公开词表投影排队，组限制只留在内部。修正直调审计与倍率测试共用尝试 ID、失约审计及图片重试模拟。收尾相同的失败写入合并到一个入口。
- 2026-12-26T19:55:13.230Z FAIL commands=0/1 executed=1 deduped=0 elapsed=140852ms tests=a52b6ab682b5 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-024 FAIL exit=2

- 第二轮 586 项中 1 失败。窗口限流旧测试在已完成的 Run 上直接模拟新持有者再发收尾，违背 INV-09。保留完整执行与附件登记断言，新增已发出的窗口禁止再发断言，并用自动回滚的独立读事务恢复至发出前，验证可从工具结果继续、原工具不重复执行。
- 2026-12-26T19:57:53.843Z PASS commands=1/1 executed=1 deduped=0 elapsed=141177ms tests=a52b6ab682b5 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-024 PASS exit=0

- 第三轮 `code-flow task finish` 586 项通过，失败、错误、跳过均为 0。扩大了声明覆盖，tests_changed=true、dirty=true。Ruff 覆盖 192 份改动的 Python 文件，Core、Runtime、Worker、Contracts 的 mypy 448 份通过。

## TASK-025: 按完整输入预占并绕过已证实受限的资源

- **Status**: done
- **Depends**: TASK-024
- **Source**: agent-loop-performance.backend.design.md#335-每轮-cpu-与-io--feat-08, agent-loop-performance.backend.design.md#42-性能对照与判定
- **Scenarios**: E-04, B-03
- **Spec-Refs**: model/harness-model#RULE-002, model/harness-model#RULE-003, snapshot/harness-snapshot#RULE-snapshot-001, worker/harness-worker#RULE-009, time/harness-time#RULE-002, secret/harness-secret#RULE-005, test/harness-test#RULE-test-001
- **Paths**: tests/agent_worker/test_scheduled_v2_observability.py, tests/architecture/test_scheduled_v2_lifecycle_wiring.py, tests/contracts/test_scheduled_v2_contracts.py, tests/agent_runtime/test_model_capacity_api.py, tests/agent_runtime/test_scheduled_v2_task_capacity.py, apps/agent-runtime/src/muad_agent_runtime/api/model_capacity.py, packages/contracts/src/muad_contracts/__init__.py, packages/contracts/src/muad_contracts/scheduling.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_runtime/test_capacity_webchat_queue_projection.py, tests/agent_runtime/test_capacity_webchat_provider_pool.py, tests/agent_core/test_model_attempts.py, packages/agent-core/src/muad_agent_core/model/attempt_recovery.py, packages/agent-core/src/muad_agent_core/model/errors.py, packages/agent-core/src/muad_agent_core/model/attempts.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/model/model_images.py, packages/agent-core/src/muad_agent_core/model/reservation.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/model_allocator.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/agent-worker/src/muad_agent_worker/application/agentic/model.py, apps/agent-worker/src/muad_agent_worker/infrastructure/console_credentials.py, apps/agent-worker/src/muad_agent_worker/infrastructure/task_capacity_client.py, tests/agent_core/test_model_images.py, tests/agent_runtime/test_model_images.py, tests/agent_runtime/test_capacity_webchat_pool_allocator.py, tests/agent_runtime/test_model_control_lua.py, tests/agent_runtime/test_model_capacity_reserve_settle.py, tests/agent_worker/test_model_images.py, tests/agent_worker/test_scheduled_v2_agentic_credential_revision.py, tests/agent_worker/test_task_model_renew.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-025",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_scheduled_v2_observability.py",
      "tests/architecture/test_scheduled_v2_lifecycle_wiring.py",
      "tests/contracts/test_scheduled_v2_contracts.py",
      "tests/agent_runtime/test_model_capacity_api.py",
      "tests/agent_runtime/test_scheduled_v2_task_capacity.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_runtime/test_capacity_webchat_queue_projection.py",
      "tests/agent_runtime/test_capacity_webchat_provider_pool.py",
      "tests/agent_core/test_model_attempts.py",
      "tests/agent_core/test_model_images.py",
      "tests/agent_runtime/test_model_images.py",
      "tests/agent_runtime/test_capacity_webchat_pool_allocator.py",
      "tests/agent_runtime/test_model_control_lua.py",
      "tests/agent_runtime/test_model_capacity_reserve_settle.py",
      "tests/agent_worker/test_model_images.py",
      "tests/agent_worker/test_scheduled_v2_agentic_credential_revision.py",
      "tests/agent_worker/test_task_model_renew.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-08 · API-05。两端共用 `input_tokens_for_reservation` 计文本、图片、工具定义和历史参数，保留冻结输出预算。R 按冻结成员批取当前配置，基于真实 key_resource_id 和 quota_group_id 原子筛选，W 只向 Console 解析获配成员。

- **Invariants / Failure cases**　INV-08、INV-09，RISK-01、RISK-03。§3.7 「模型开始、预占与发送」。单次超限排除该组且不等窗口，等于上限仍可选。只有全部合资格组证实容不下才判整体超限。组满先排同组，Key 忙只排同资源。本轮退避后可再竞争。未知组不推定独立，份额与积压不换成员，控制异常不新派发。
- **Verification**　TC-09、TC-11，对应 E-04、B-03。对照短文、21 个工具、历史参数及图片。固定输出 512、TPM 3,000 复核合成超限样本（21 个工具约 3,192，含历史参数约 4,814），另测等于、低于、同组、异组、漂移和取消。按实际生产配额独立记录预占与成功吞吐。
- **Non-goals / Compatibility**　不扩充冻结快照、不并行探测或轮询同组，不用低估 Token、增配额或延长等待掩盖回退。

### Checklist

- [x] 等待可取消且回到派发前重检期限，同原因不重复写排队投影。未获配同目标不重复写开始，获配后轮换先核实 NOT_SENT 再开启新尝试。
- [x] 核对 Console 凭据读取、无效预占、实际发送、排队及尾延迟。安全计量带来的成本全部计入。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T19:58:07.049Z] started tests=2a09638331d9

### Verification

- 共用完整计量，取消可唤醒，等待与重选不刷新预算。同目标未获配在当前尝试内重试，确认 NOT_SENT 才能换尝试。API-05 内部预占一次提交现有冻结成员，R 在原授权和配置事务内核对部署、当前凭据版本、计量身份与额度组，复用原子选路。W 只解析获配下标，版本错、超时及取消归还未发预占。新旧内部协议禁止混跑。
- [四版样本](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.025.csv) 含原实现、撤回的逐成员解析、批量版及最终复核各 90 窗。隔离 PG、Redis Cluster、双服务真实 HTTP 与模型探针。每形状 9 轮，去首后中位，P95 为其余 8 轮最大。固定输出 512，短文、21 工具、带历史参数分别从 543、543、602 改为 556、3192、4814。单组 TPM 3000 下后两种零发送，3191 拒绝，3192 成功。最终共 54 成功、36 超限无预占、无 Console 读取，不按拒绝计收益。
- 三成员同组超限，逐项方案 3 次 Console、51 块，最终 0 次、19 块。末成员属独立组时最终 9/9 核实结算选中下标 2。原版、逐项、最终 Console 1/3/1 次、全链路 PG 调用 21/42/21、共享块 39/78/44、WAL 1444/1686/1686 B、中位 20.81/37.13/21.18 ms、P95 25.22/46.07/30.72 ms，串行成功 45.79/25.54/44.63 次每秒。原版按低估量发给首成员。拒绝逐项方案，保留批量校验的必要成本。无组 21 工具 32→32 块，47.92→42.03 次每秒。短样本尾部和吞吐有回退，不能据此判零回退。未用生产配额。
- [控制复核](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.025-control.csv) 72 窗，授权外 403、重复 409，预占/续租/结算 SQL 5/0/1、块 17/0/7。核实 1/32 项均两条只读 SQL。[中断重启](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.025-kill.jsonl) 四窗各受理一次，UNKNOWN 保留，无重发。
- 2026-12-26T20:18:53.754Z FAIL commands=0/1 executed=1 deduped=0 elapsed=81626ms tests=fdd54b15b431 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-025 FAIL exit=2

- 首轮 373 项仅旧监督器结构检查失败，仍断言删除的全局睡眠函数。按 011 的单循环到期时间重启、独立等待与关机上界修正，追加真实协程崩溃、停顿和清理超时回归。
- 2026-12-26T20:20:26.873Z PASS commands=1/1 executed=1 deduped=0 elapsed=85851ms tests=5693ba403397 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-025 PASS exit=0
## TASK-026: 验证 Runtime 受理与收尾的写入上限

- **Status**: done
- **Depends**: TASK-025
- **Source**: agent-loop-performance.backend.design.md#335-每轮-cpu-与-io--feat-08, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#31-现状与证据
- **Scenarios**: S-01, B-03
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-001, api/harness-api#RULE-api-002, persistence/harness-data#RULE-data-001, im/harness-im#RULE-019, arch/harness-arch#RULE-014, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_events.py, apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py, apps/agent-runtime/src/muad_agent_runtime/application/event_batcher.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/runtime_snapshot_store.py, tests/agent_runtime/test_snapshot_sharing.py, tests/agent_runtime/test_snapshot_freeze.py, tests/agent_runtime/test_run_events.py, tests/agent_runtime/test_execution_activity.py, tests/agent_runtime/test_finalization_funnel.py, tests/agent_runtime/test_event_group_boundaries.py, tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_finalize_run_sql.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-026",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_snapshot_sharing.py",
      "tests/agent_runtime/test_snapshot_freeze.py",
      "tests/agent_runtime/test_run_events.py",
      "tests/agent_runtime/test_execution_activity.py",
      "tests/agent_runtime/test_finalization_funnel.py",
      "tests/agent_runtime/test_event_group_boundaries.py",
      "tests/agent_runtime/test_runs_api.py",
      "tests/agent_runtime/test_finalize_run_sql.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-08 · API-01。按 005 清单回归已有写入路径。受理事务先 `insert_shared`，Run 插入直接带快照 ID。正常完成时同一次会话分序更新写活动时间。只调整实测仍存在的冗余写入，通过时保留现状。

- **Invariants / Failure cases**　INV-01、INV-08，RISK-02、RISK-03。§3.7 「受理、共享快照及首次事件」。保持引用锁、同哈希逐列比对、初始事件、提交键及指纹、通知入队与事务回滚。未取新序号的重放、取消及已发布正文仍按原语义。首字仅评估已排队且能合并的组。
- **Verification**　TC-08、TC-11，对应 S-01、B-03。并发同快照、冲突、受理回执丢失、首次事件或终态更新失败时验证无孤立引用、临时附件、重复计数或通知。正常受理零次快照 ID 回填 UPDATE，正常完成一次会话分序及活动时间 UPDATE。核对逻辑块、WAL 和各段延迟，不重复计入已合并的写入。
- **Non-goals / Compatibility**　不跨外部调用合并事务，不增加首字等待，不跨强制刷写边界。无净收益保留原刷写策略。

### Checklist

- [x] 分别保留改动前后 SQL 与事务差异，核对幂等重放及回滚清理。
- [x] 在相同 64 会话、零工具短回复与长流负载下对照每成功 CPU、提交及首字尾延迟。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T20:21:16.700Z] started tests=36c5afb1fd27

### Verification

- 基于 `60339b14`。补充真实 PG 同快照阻塞后提交与回滚、同键丢回执重投、首次事件写入后失败撤销发布文件并复用暂存上传，以及终态更新后和通知入库后中止事务再重试。重放不取序号时不刷新活动，已发布正文不重复写，复核取消和同哈希冲突。
- [本机原始样本](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.026-pressure.jsonl)与[统计摘要](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.026-summary.json)。隔离 PG 与 Redis，单进程 Runtime 64 槽、直连 HTTP 受理及 SSE，零工具、模型首块 10 ms。短答 1 段，长流 48 段间隔 25 ms。对照现行策略和临时副本中仅合并队首已排好、跨会话连续首字单事件的方案，遇其他组即止，不增加等待。交换方案和负载顺序各测两轮。两次预热失败，第二次确认模型容量不可用，按验收种子初始化隔离租户后通过。一次反序统计窗因 PG 语句统计缺侧、重置或淘汰失效，该窗未取得完整时延，保留错误并重测反序对。
- 8 个有效窗口各 64/64 成功，分别 64 个会话共享一份快照。每成功 1 次 Run 插入、0 次快照回填、1 次会话分序和活动时间联合更新、1 份提交记录和通知，计数全部释放。两版写入上限相同，既有合并新增节省为零。
- 现行→临时并批，每成功 Runtime CPU、PG 提交、SQL 调用、逻辑块、实例 WAL 字节分别为短答 66.09→62.11 ms、13.45→12.34、234.41→227.20、5597→5140、30495→30479，长流 70.78→67.11 ms、14.78→13.01、256.43→237.77、5229→5523、36161→36552。短答与长流采样等待锁峰值分别 1→2、3→1，均无死锁。实例 WAL 含同实例其他活动。
- 合并每形状每版 128 个原始时延取最近秩。首字 P95/P99 短答 3925/4125→3457/3541 ms、长流 3527/3550→3203/3211 ms。长流受理 P95 1816→1872 ms、终态 P95 5152→5210 ms，且两轮长流逻辑块均上升。保留现行刷写策略，未改生产代码。本机定向对照不判集群通过。
- 2026-12-26T20:37:24.734Z PASS commands=1/1 executed=1 deduped=0 elapsed=29318ms tests=36c5afb1fd27 head=60339b149a30 dirty=1
  - loop-026 PASS exit=0
## TASK-027: 验证历史按页估算与空事件读取上限

- **Status**: done
- **Depends**: TASK-025
- **Source**: agent-loop-performance.backend.design.md#335-每轮-cpu-与-io--feat-08, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#31-现状与证据
- **Scenarios**: S-01, B-03
- **Spec-Refs**: arch/harness-arch#RULE-008, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-004, snapshot/harness-snapshot#RULE-011, persistence/harness-data#RULE-007, worker/harness-worker#RULE-002, im/harness-im#RULE-020, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/continuation_execution.py, apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/agent-runtime/src/muad_agent_runtime/application/context_compaction.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tool_results.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/event_port.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/materialization.py, tests/agent_runtime/test_continuation_loading.py, tests/agent_runtime/test_context_rebuild.py, tests/agent_runtime/test_context_memory_budget.py, tests/agent_runtime/test_context_protection.py, tests/agent_runtime/test_context_compaction_artifacts.py, tests/agent_runtime/test_tool_result_materialization.py, tests/agent_runtime/test_late_materialization_concurrency.py, tests/agent_runtime/test_clock_and_checkpoint_folding.py, tests/agent_runtime/test_context_builder_retention.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-027",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_continuation_loading.py",
      "tests/agent_runtime/test_context_rebuild.py",
      "tests/agent_runtime/test_context_memory_budget.py",
      "tests/agent_runtime/test_context_protection.py",
      "tests/agent_runtime/test_context_compaction_artifacts.py",
      "tests/agent_runtime/test_tool_result_materialization.py",
      "tests/agent_runtime/test_late_materialization_concurrency.py",
      "tests/agent_runtime/test_clock_and_checkpoint_folding.py",
      "tests/agent_runtime/test_context_builder_retention.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-08 · API-01。复用现有恢复先读进度与延迟结果、首次可复用空历史的入口。按 005 清单回归 `_read_tail` 和 `_read_material` 的逐页预算累加、原始页推进和游标后可消费事件存在性并入租约与快照检查的实现。仅消除实测仍重复的读取和装配。

- **Invariants / Failure cases**　INV-02、INV-08，RISK-01、RISK-02。§3.7 「历史压缩与结果外置」、「写检查点、问题与等待，回答后排队」。有新收件或可消费事实走原物化及分页。等待或完成前锁内复检，不跨模型等待复用空结论。保持输入、冻结预算、附件、配对、pinned 和摘要覆盖水位。摘要失败保留原历史，外置失败整轮内联、回滚临时产物并告警计量。
- **Verification**　TC-08、TC-11，对应 S-01、B-03。首段已空、恢复有迟到、空读后收件、凭据并行与取消、过滤空页及预算临界值逐项比对模型输入和事件。注入摘要与外置失败，Run 仍可完成。
- **Non-goals / Compatibility**　不重建已有凭据并读或空历史复用，不裁掉早期未知写，不改变压缩和审计策略。

### Checklist

- [x] 统计首次与恢复装配次数，空 drain 保留一次含执行权核验的查询，非空不增加额外预读，不把既有合并重复计入收益。
- [x] 万条历史含审批和大 JSON，核对每行只估算一次、恢复读取次数、传输量、峰值内存、CPU 与 P95。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T20:21:15.629Z] started tests=fa1701cb432a
- [2026-12-26T20:40:30.587Z] reopen: 核验有前序 Run 时未知写聚合和本段重放各自的租户、会话、Run 与水位边界

### Verification

- 同一次历史装配按会话序号复用 UTF-8 成本，头锚、上一轮与分页共享估算。尾页能证明完整时复用上一轮，边界不全、有过滤歧义或需数据库转换标量时保留原查询。按真实附件配对一次，仅缺失的调用补读终态。原有凭据并读、空历史复用、drain 合并不计新增收益。
- [改前探针](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.027-base.jsonl)、[15 轮初测](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.027-trial.jsonl)、[60 轮复核](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.027-comparison.jsonl)。初测首段万条 P95 44.10→56.40 ms，15 轮最近秩为最大值，保留原样本。增加完整空历史短路后，隔离 PG 克隆中逐轮交替 `60339b149a30` 与当前实现。每版本每形状首段和恢复各跳过 1 轮预热、计时 60 轮、另跟踪 1 轮。表中为中位，P95 取第 57 项。块为 PG 共享命中加读取，行数来自 pg_stat_statements，JSON 仅计客户端解码前字节，峰值为 tracemalloc 单次跟踪的 Python 分配，CPU 为进程时间。未覆盖生产并发、全链路或人工场景。

| 样本 | SQL | 块 | 返回行 | JSON B | 峰值 B | CPU ms | P50 ms | P95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 万条 首段 | 14→13 | 972→960 | 172→163 | 41609→34435 | 810606→785068 | 19.07→17.22 | 41.29→38.74 | 43.29→41.49 |
| 万条 恢复 | 15→14 | 982→968 | 175→166 | 41988→34814 | 999974→972893 | 20.05→18.48 | 42.64→40.68 | 46.58→42.53 |
| 万条含未知写 首段 | 15→14 | 1049→1037 | 192→183 | 49709→42535 | 879146→855090 | 20.08→18.02 | 42.84→40.26 | 45.27→43.57 |
| 万条含未知写 恢复 | 16→15 | 1053→1041 | 195→186 | 50088→42914 | 1057265→1033949 | 21.49→19.85 | 44.77→42.69 | 47.20→44.93 |
| 短历史 首段 | 5→4 | 12→8 | 7→5 | 160→102 | 513137→525931 | 8.63→7.69 | 10.15→9.06 | 11.45→10.64 |
| 短历史 恢复 | 6→5 | 14→10 | 13→11 | 1006→948 | 558359→530447 | 9.94→8.77 | 11.42→10.07 | 13.15→11.25 |
| 初始空 首段 | 3→3 | 6→6 | 2→2 | 0→0 | 360747→360467 | 3.88→3.92 | 4.95→4.94 | 5.64→5.50 |
| 初始空 恢复 | 4→4 | 10→10 | 8→8 | 846→846 | 415096→415928 | 5.19→5.20 | 6.24→6.20 | 7.09→7.15 |

- 初始万条含 1666 组待审批后启动，每 10 组 1 条带 6 KiB 内容，恢复在检查点后追加声明、启动、真实结果。各段均只装配 1 次，工具配对 2→1 次，成本估算 174→160 次，含最早未决写时 193→180 次，重复估算均归零。模型历史、覆盖与材料边界、遗漏数、检查点、技能逐次一致，最早未知写仍保留。完整空首段跳过配对。初始空恢复 P95 小幅上浮，短历史首段跟踪峰值上浮，局部数据无法证明所有场景零回退。
- 空 drain、随后新收件物化、重读已发布结果、推进游标再空读依次为 1、16、2、1 条 SQL，保留租约与快照校验。既有读取上限保持不变。
- 2026-12-26T20:38:38.347Z FAIL commands=0/1 executed=1 deduped=0 elapsed=20895ms tests=fa1701cb432a head=60339b149a30 dirty=1
  - loop-027 FAIL exit=2

- 首轮 83/84。旧断言把 TASK-008 并入检查点的跨 Run 末序号子查询也计为正文重放。改为精确核验共两条 SQL，进度与末序号查询不取事件正文，本段正文只按事件序号重放一次，技能装配不额外查询。
- 2026-12-26T20:40:17.666Z PASS commands=1/1 executed=1 deduped=0 elapsed=19280ms tests=fa1701cb432a head=60339b149a30 dirty=1
  - loop-027 PASS exit=0
- 2026-12-26T20:40:50.837Z PASS commands=1/1 executed=1 deduped=0 elapsed=19925ms tests=fa1701cb432a head=60339b149a30 dirty=1
  - loop-027 PASS exit=0

- 补强有前序 Run 的边界，首段严格 2 条、恢复严格 3 条，既往证据排除本 Run 且按已核实水位聚合，本段只重放当前 Run，均核验租户与会话。最终 `code-flow task finish` 84/84，零跳过，声明未变。覆盖过滤空页、半预算边界、重叠页、跨 Run 取消、审批后启动与真实结果、迟到物化、凭据并读和取消。注入第二份产物写失败与摘要失败后整批内联，保留原始消息及覆盖水位，记录告警，失败计数各增 1，真实收尾事务提交 COMPLETED。生产文件 mypy、改动 Python 文件 Ruff 通过。

## TASK-028: 复用 Worker 受锁行并原子写回合末事件与检查点

- **Status**: done
- **Depends**: TASK-025
- **Source**: agent-loop-performance.backend.design.md#335-每轮-cpu-与-io--feat-08, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-01, E-04
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-002, worker/harness-worker#RULE-009, logging/harness-log#RULE-002, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-006, time/harness-time#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/agent-worker/src/muad_agent_worker/application/task_events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/checkpoints.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/suspension.py, apps/agent-worker/src/muad_agent_worker/worker/claimer.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, tests/agent_worker/test_task_events.py, tests/agent_worker/test_task_event_group_boundaries.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_scheduled_v2_transactions.py, tests/agent_worker/test_worker_leases.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-028",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_task_events.py",
      "tests/agent_worker/test_task_event_group_boundaries.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_scheduled_v2_transactions.py",
      "tests/agent_worker/test_worker_leases.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-08 · API-01。根行探查只取锁序需要的身份。领取和终态写事件时复用本事务实际锁定的执行行与 trace。对同一完整回合末的未提交完成组，共用现有事件校验、分序、来源锁，与检查点一次提交。

- **Invariants / Failure cases**　INV-01、INV-02、INV-03、INV-08、INV-09，RISK-01、RISK-02。§3.7 「写工具准备组」、「写检查点、问题与等待，回答后排队」。已存在实体仍在锁后新语句取序号下界。没有待写组只写检查点。模型开始与工具准备先提交，挂起仍由 WorkerLoop 原子写等待、问题并释放租约。提交确认后才能移除缓冲。
- **Verification**　TC-08、TC-09，对应 S-01、E-04。并发分序、错行、过期、取消、事件中断、检查点失败和提交响应丢失逐项注入。整组成功或回滚，恢复核实原尝试与已准备写，不能只读到半个回合或重发。
- **Non-goals / Compatibility**　不允许任意调用方绕过取锁，不跨回合或安全边界合并，不重复加载冻结快照和调度上下文。

### Checklist

- [x] 对比领取与终态重锁次数、大字段解码、trace、事件顺序和检查点内容，回合合并目标省一笔事务。
- [x] 使用持续积压和多 Skill 测每成功逻辑块、WAL、提交、CPU 与尾延迟，独立撤回无收益部分。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T20:21:13.173Z] started tests=11993e600696

### Verification

- 领取和终态的事件只使用同事务 UPDATE RETURNING 返回的租户、执行和 trace。现有实体保持锁后新语句读序号下界，根行只读来源和调度身份。完成组经原批写锁与租约校验，按有效组连续分配事件与检查点号。单独检查点保留执行权校验。挂起仍由 WorkerLoop 在原事务写等待、问题和检查点。
- 以 60339b14 为基线，在各自独立 PostgreSQL 15 克隆中按 160 条待领至剩 32 条连续执行。单 Skill 无工具与 21 Skill 三次工具交替，两组各预热 8 次、统计 56 次。窗口含领取、真实快照校验、脚本模型与工具的开始和完成事件、检查点、带租约栅栏的终态。窗口外逐项核对 trace、连续事件和完整检查点。未发起外部模型或工具请求。
- 最终候选和反序复测基线原始窗口见 `agent-loop-performance.028-candidate-final.jsonl`、`agent-loop-performance.028-base-repeat.jsonl`。每成功任务保持 5 / 11 条事件及 1 份检查点。SQL 22→19 / 34→31，带 FOR UPDATE 的语句 8→5 / 11→8，完整快照投影 2→1，提交 5→4 / 8→7。单 Skill 中位逻辑块 347.5→336、WAL 8304→8141 B、进程 CPU 15.418→14.296 ms、端到端 P95 37.544→26.512 ms。21 Skill 中位逻辑块 564.5→552.5、WAL 18034→17899 B、CPU 24.198→23.187 ms、P95 53.548→40.499 ms。
- 首轮 `agent-loop-performance.028-base.jsonl`、`agent-loop-performance.028-candidate.jsonl` 同方向，单 Skill 领取局部中位耗时 7.007→7.119 ms，反序复测为 6.964→6.928 ms。未观察到可重复的领取回退，单机定向测量不代表集群吞吐。
- 2026-12-26T20:38:17.247Z PASS commands=1/1 executed=1 deduped=0 elapsed=52302ms tests=11993e600696 head=60339b149a30 dirty=1
  - loop-028 PASS exit=0
- 接管用单条 UNION ALL 读取有序的事件类型、载荷、序号及唯一的最新检查点，不再跨两次读取观察不同提交。未闭合模型尝试仍按 TASK-024 在工具派发前核实。事件或检查点写入失败、确认丢失、错行、取消、失租及锁等待跨截止均有回归，已准备未确认的外部写按原调用保留门禁。
- `agent-loop-performance.028-restore-{base,candidate}.jsonl` 按 0、5、1000、10000 条事件交替，各预热 4 次后测 12 次。各档恢复 SQL 2→1、WAL 为 0。空和 5 条各有一次高尾延迟，样本最大值分别 3.418→12.053 ms、4.185→8.863 ms。两次对应的新版数据库执行时间均小于 0.03 ms。保留原样本，追加反序按档复测。
- `agent-loop-performance.028-restore-{base,candidate}-repeat.jsonl` 各档预热 8 次，短历史各 64 次、长历史各 20 次，逐次核对消息、调用次数、尝试和水位。P95 依次 3.655→2.316、3.803→3.063、47.174→16.453、197.183→129.277 ms。逻辑块 3→3、5→4、74→74、778→778。万条历史返回均为 10001 行，临时块读取 656→470、写入 657→471，进程 CPU 中位 170.780→95.297 ms。短历史高尾延迟未复现。
- 声明测试 168 项通过，无失败、错误或跳过。Worker 126 个文件 mypy 和改动文件 Ruff 通过。

## TASK-029: 验证多工具 Schema 成本，仅保留实测有效的复用

- **Status**: done
- **Depends**: TASK-025
- **Source**: agent-loop-performance.backend.design.md#335-每轮-cpu-与-io--feat-08, agent-loop-performance.backend.design.md#42-性能对照与判定
- **Scenarios**: B-03, S-01
- **Spec-Refs**: auth/harness-auth#RULE-auth-001, artifact/harness-skill#RULE-005, arch/harness-arch#RULE-001, snapshot/harness-snapshot#RULE-009, test/harness-test#RULE-test-001
- **Paths**: tests/agent_core/adjudication/test_review_pending_synthesis.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/tools/pipeline.py, packages/agent-core/src/muad_agent_core/tools/registry.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_core/test_hook_lifecycle.py, tests/agent_core/test_tool_contract.py, tests/capacity/test_capacity_tooling.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-029",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_core/adjudication/test_review_pending_synthesis.py",
      "tests/agent_core/test_tool_execution_pipeline.py",
      "tests/agent_core/test_hook_lifecycle.py",
      "tests/agent_core/test_tool_contract.py",
      "tests/capacity/test_capacity_tooling.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-08 · API-01。以现有 `_argument_validator`、`_validate_arguments` 和 `_schema_snapshot` 为起点。先验证稳定 Schema 在 Hook 前后共用验证器，每次仍校验两次实例。定量判断跨调用复用是否值得。

- **Invariants / Failure cases**　INV-08，RISK-03。§3.7 「实际调用与完成事件」。以稳定定义调用 k 次、构造 k 次为基线。仅重复调用剖析占比显著且计入快照比较仍有净收益时，按本次执行内不可变定义与方言复用。定义改变或不可比较须重建，保留 `best_match`。
- **Verification**　TC-08、TC-11，对应 B-03、S-01。分别测 k=1 与重复调用，覆盖 21 个 Skill 的 argv、stdin、嵌套 Schema、并行、Hook 改参与改定义、非法实例。核对错误选择、处理器次数、授权和审计，拒绝路径无外部调用。
- **Non-goals / Compatibility**　无收益时仅交回归与实测结论。不得缓存授权、参数结果或跨请求材料，不为验证假设引入新框架。

### Checklist

- [x] 对照两端多工具与零工具的每成功 CPU、吞吐、峰值内存和尾延迟，不把零工具成本计作工具优化收益。
- [x] 记录保留或撤回依据，若实施复用，证明稳定定义仅构造一次且不会跨执行串用。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T20:21:09.358Z] started tests=f00c42ee8723

### Verification

- [逐场景对照](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.029.md) 在实际两端注册 21 个 Skill，脚本模型驱动 Runner。稳定工具调用 21 次构造 21→1，实例校验 42，授权、审计、处理各 21。计入定义比较与私有快照，六组重复调用线程 CPU 中位节省 35.9% 至 58.2%，吞吐和 P95 均改善，保留执行内按需复用。零调用不新建状态，单次峰值多 4.4–6.3 KiB，扩样后单次 CPU 差 −0.003 至 +0.008 ms，不能声称所有小样本零回退。
- 回归覆盖交错调用、跨执行重建、嵌套修改、不可比较、方言变更、拒绝与放行、Hook 和非法实例。私有快照仅用于定义，参数、权限、审计、处理器仍逐调用生效。局部实验替代模型与有副作用的执行，不涉及外网、数据库和真实凭据。
- 2026-12-26T20:33:27.035Z PASS commands=1/1 executed=1 deduped=0 elapsed=21269ms tests=032d26c29382 head=60339b149a30 dirty=1 tests-changed
  - loop-029 PASS exit=0
## TASK-030: 固定原入口核验执行收益与故障恢复，冻结候选 B

- **Status**: done
- **Depends**: TASK-020, TASK-026, TASK-027, TASK-028, TASK-029
- **Source**: agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#38-自动验证, agent-loop-performance.backend.design.md#42-性能对照与判定, agent-loop-performance.backend.design.md#43-发布监控与回退, agent-loop-performance.backend.design.md#5-风险与依赖
- **Scenarios**: S-01, S-02, S-03, S-04, E-01, E-02, E-03, E-04, B-01, B-02, B-03
- **Spec-Refs**: model/harness-model#RULE-002, model/harness-model#RULE-003, persistence/harness-data#RULE-002, arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-014, worker/harness-worker#RULE-003, worker/harness-worker#RULE-007, im/harness-im#RULE-015, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/agent_runtime/test_capacity_cancel.py, tests/agent_runtime/test_model_recovery.py, tests/agent_runtime/test_model_call_evidence.py, tests/agent_runtime/test_model_control_recovery.py, tests/agent_runtime/test_capacity_webchat_provider_pool.py, tests/agent_runtime/test_capacity_webchat_queue_projection.py, tests/agent_runtime/test_model_images.py, tests/agent_runtime/test_model_capacity_reserve_settle.py, tests/agent_runtime/test_model_control_renew_loop.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, tests/capacity/report.py, tests/capacity/metrics.py, scripts/capacity/PLAYBOOK.md, scripts/capacity/REPORTING.md, scripts/verify_runtime_pg_io_perf_gate.py, scripts/verify_scheduled_task_hardening_baseline.py, tests/acceptance/capacity/test_capacity_chaos.py, tests/acceptance/capacity/test_model_execution.py, tests/acceptance/capacity/test_worker_delivery.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_capacity_report.py, tests/capacity/test_capacity_tooling.py, tests/architecture/test_capacity_webchat_live_topology.py, tests/agent_worker/test_scheduled_task_hardening_gate.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-030",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_capacity_cancel.py",
      "tests/agent_runtime/test_model_recovery.py",
      "tests/agent_runtime/test_model_call_evidence.py",
      "tests/agent_runtime/test_model_control_recovery.py",
      "tests/agent_runtime/test_capacity_webchat_provider_pool.py",
      "tests/agent_runtime/test_capacity_webchat_queue_projection.py",
      "tests/agent_runtime/test_model_images.py",
      "tests/agent_runtime/test_model_capacity_reserve_settle.py",
      "tests/agent_runtime/test_model_control_renew_loop.py",
      "tests/capacity/test_capacity_webchat_baseline.py",
      "tests/capacity/test_capacity_webchat_capacity_report.py",
      "tests/capacity/test_capacity_tooling.py",
      "tests/architecture/test_capacity_webchat_live_topology.py",
      "tests/agent_worker/test_scheduled_task_hardening_gate.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01 至 FEAT-08 · API-01 至 API-06。汇总 001–029 每批定向结果，固定 005 的计量、原入口与配套读取，按设计 §4.1–4.3 在隔离等价集群交替 A/B、B/A。保存相对 A 仅含本阶段执行改动的构建 B，记录两构建、环境、采集器、输入与判定口径的摘要和逐轮原始证据，供 048 核验。用逐轮原始证据复算，按数据完整性、正确性、逐场景零回退、主场景增益的顺序判定。

- **Invariants / Failure cases**　INV-01 至 INV-10，RISK-01 至 RISK-03。固定副本、池、配额、业务开关和输入分布，PG 15.x 与 Redis 6.2.20 Cluster 核验实际复制、分片及故障条件。两版本分时跑。每场景成功率和吞吐不降，错误率和关键分段及端到端 P50/P95/P99 不升。缺项与不确定均未通过。
- **Verification**　TC-01 至 TC-11，对应 S-01、S-02、S-03、S-04、E-01、E-02、E-03、E-04、B-01、B-02、B-03。声明测试反查报告能否拒绝漏进程、缺墙钟、截去尾部、局部改善掩盖总体回退等错误。实测按 §4.2 的执行矩阵另跑。逐项回放 §3.7 对应 FEAT-01 至 FEAT-08 的中断边界，对账调用、事件、领取、消费和实际发送。人工按上述场景的执行部分独立留证。S-04、E-02、B-03 的入口扩展和全链路复验归 048。
- **Non-goals / Compatibility**　本项仅冻结 B，不代表完整候选通过。不在生产施压或发布。人工、故障和正式性能证据不由快速测试替代。整体 10 倍仅作挑战，分别报告两服务及局部倍数。

### Checklist

- **未通过**（聊天缺样、P95 及固定到达块数回退） 逐项核对 Runtime 64 个独立会话、10 ms 单段 HTTP 探针与 Worker 超 32 槽持续积压的实测值。两组均须成功吞吐实增、每次成功的全链路 PG 逻辑块下降。空闲和固定到达每秒压力不升。空闲后 8 条到期至完成 P95 下降。
- **未通过**（缺真实渠道、模型及 PG 主备切换） 补齐 1/4/8/16 会话、超槽、长流、重连、慢模型、48 条突发、同用户、多工具、异步恢复、配额、投递开关与混合对照。另测跨副本、丢提示、Redis 中断和 PG 提交异常。分开报告空闲、固定到达、饱和、真实模型与探针、正常与故障，留原始失败轮及排空。
- **未通过**（缺独占物理卷、峰值与完整实际投递） 核对 32×30 列表目标 96 条 SQL 与补扫总 IO。按 §4.2 同报物理读写、等待、WAL、CPU、限流、峰值、OOM、槽占用和实际投递。列两服务吞吐倍数、万条历史首条延迟比、百项 SQL 比和小批到期 P95 比。
- **未通过**（已隔离切换，未在生产等价拓扑演练在途隔离与回滚） 演练暂停领取、核对存量与隔离在途、先上容量核实和拒因再切两端及审计。禁止混合接管。重复副作用、越权、过期成功或不可恢复积压立即停止放量。撤回性能改动保留安全修复，必要时停相关执行向前修复，不清库或重放。
- **未通过**（本机两组可复算，正式执行矩阵仍有缺项） 核对 005 的已有补丁清单与实际构建差异。排除重复计功，A/B 证据须足以独立复算执行矩阵。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T20:43:42.164Z] started tests=45bd2e823909

### Verification

- [原入口复测与判定](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.B.md) 汇总 001–029、构建归属、排空与四轮交替，含[首轮](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.AB-manifest.json)、[修正后原始索引](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.AB2-manifest.json)、[故障清单](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.AB2-faults.json)和[复算](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.replay.md)。本机 `pair.sh A B AB calibration-A`、`pair.sh A B2 AB2 AB-4` 各 124 窗，独立库、无交叉接管。三次非预期 502 的原始失败及排空留存，未用成功窗口覆盖。修正证据完整性检查，拒绝漏发、重复、短墙钟、缺内存与背压。
- 附加真实故障最初 13 项 6 失败，隔离断流后 4 项 1 失败。已确认 PG 成功后 Redis 未释放时保留完整回复，未确认仍阻止重发。超时保留最后容量拒因。复跑 13 项全过，无跳过。扩展声明回归覆盖提交前后、恢复、旧计量边界。类型检查 448 个源文件通过。
- 后续执行候选为 B2。64 会话 1.011 倍、每成功块下降 3.6%，两版各 1 次 502，P95 上升。192 条积压 2.054 倍、每成功块下降 38.3%。8 条到期 P95 为原值的 8.0%。固定到达每成功块增加 12.4%。本机诊断完成，正式性能与发布未通过，048 独立复查。
- 2026-12-26T22:09:29.406Z FAIL commands=0/1 executed=1 deduped=0 elapsed=91192ms tests=9ecf6f2c1c4f head=c51b7bd40b79 dirty=1 tests-changed
  - loop-030 FAIL exit=2
- 2026-12-26T22:13:05.777Z FAIL commands=0/1 executed=1 deduped=0 elapsed=97658ms tests=c649298f660a head=c51b7bd40b79 dirty=1 tests-changed
  - loop-030 FAIL exit=2
- 2026-12-26T22:15:35.144Z PASS commands=1/1 executed=1 deduped=0 elapsed=104018ms tests=c649298f660a head=c51b7bd40b79 dirty=1 tests-changed
  - loop-030 PASS exit=0

- 030 首次声明回归 175/179，发现容量报告栈漏设隔离租户控制状态和旧测试绕过 provider 构造。复用验收初始化及探针绑定，复用实际预占同时验证过期自有和复用租约的相反处理，补入取消回归。第二次 180/181，精确计数检出交互窗口额外模型调用。限制该独立交互夹具的记忆写入后六次全成功、六次调用，另有混合记忆专项。最终 `code-flow task finish` 181 过、零跳过，扩展了声明集合，工作树有本地改动。自建探针下的声明回归不替代上面未通过的五项。

## TASK-031: 按受理事实判定重试，按流和条目隔离死信与确认

- **Status**: done
- **Depends**: TASK-030
- **Source**: agent-loop-performance.backend.design.md#337-入站重试与停止--feat-09, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16
- **Scenarios**: E-05, B-07
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-017, test/harness-test#RULE-002, test/harness-test#RULE-test-001, api/harness-api#RULE-api-002
- **Paths**: tests/agent_runtime/test_runs_api.py, tests/gateway/test_message_routing_integration.py, apps/im-gateway/src/muad_im_gateway/infrastructure/dedupe.py, tests/gateway/test_dedupe.py, tests/agent_runtime/test_run_idempotency.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, tests/gateway/test_waiting_resume.py, tests/gateway/test_execution_progress.py, tests/gateway/test_message_metrics.py, tests/gateway/test_inbound_concurrency.py, apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/agent-runtime/src/muad_agent_runtime/api/runs.py, tests/gateway/test_inbound_stream_retention.py, tests/gateway/test_inbound_stream_binding.py, tests/gateway/test_inbound_dedupe_integration.py, tests/gateway/fakes.py, tests/gateway/test_runtime_client.py, tests/gateway/test_inbound.py, tests/gateway/test_capacity_webchat_gateway_admission.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-031",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_runs_api.py",
      "tests/gateway/test_message_routing_integration.py",
      "tests/gateway/test_dedupe.py",
      "tests/agent_runtime/test_run_idempotency.py",
      "tests/gateway/test_waiting_resume.py",
      "tests/gateway/test_execution_progress.py",
      "tests/gateway/test_message_metrics.py",
      "tests/gateway/test_inbound_concurrency.py",
      "tests/gateway/test_inbound_stream_retention.py",
      "tests/gateway/test_inbound_stream_binding.py",
      "tests/gateway/test_inbound_dedupe_integration.py",
      "tests/gateway/test_runtime_client.py",
      "tests/gateway/test_inbound.py",
      "tests/gateway/test_capacity_webchat_gateway_admission.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-09、FEAT-16 · API-07、API-14。RuntimeClient.create_run 复用 `_admission_from_headers`。合法受理头即确认原 Run 并归还受理槽，首帧前断流按原 Run 和已收游标续订。InboundPipeline 与 InboundStreamConsumer 的首次处理和重领共用同一受理分类。重试键包含完整流名和条目 ID，在同一键上原子递增并设置过期。

- **Invariants / Failure cases**　INV-11，RISK-04。§3.7「受理头与首帧」「记录失败、写死信、确认」。等池超时只证明本次未发送，先前未决时继续核实，否则沿用明确失败的重试预算。可终结拒绝按原提交事实重放，回执受理才确认。POST 已发但缺失或损坏受理依据时按原消息键核实。未决或回执缺证保留 pending，不报容量拒绝、不扣次、不释放为新请求。死信落地后才确认，只清本条。确认失败保留可重领依据。
- **Verification**　TC-12、TC-19，对应 E-05、B-07。用真实 Redis 在两分片注入同编号条目，交错失败得到 1、1、2。验证确认一条不清另一条，坏载荷、计数失败、死信写失败、确认丢失都能按原身份对账。
- **Non-goals / Compatibility**　保留后端消息幂等与原重试上限。超时预算调整归 045。禁止同时读取新旧键或将旧计数复制到多个流。

### Checklist

- [x] 断开再恢复消费组，复核 XAUTOCLAIM 后的预算、待处理量和重复业务次数。
- [x] 记录旧键自然过期、切换前核对存量 pending 与死信的操作步骤。
- [x] 从真实客户端到消费端分别注入等池超时、明确拒绝、POST 丢响应头、受理后首帧超时和首帧前空流。核对原身份、槽与锁归还、回复、扣次及入死信次数。已受理始终只有一个 Run，无失败提示、误扣或死信。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T22:51:46.842Z] started tests=25505d0b38e4
- [2026-12-26T23:00:58.419Z] reopen: 声明测试 205 项全过但探针退出残留未回收的 handle_stream_event，需在关闭 HTTP 前等待并核对

### Verification

- 独立 Redis 6.2.20 两个流同编号、两位消费者与 XAUTOCLAIM 实测见同目录 031-before/after。交错失败 1、2、3 变为 1、1、2，确认第一条后第二条保留计数 1，PEL 分别 0、1。每次扣次单键原子递增并续期。清理和 XACK 同槽，死信先写，确认响应不确定时按原流名和编号归并。
- 切换时先停止旧读者、排空在途，逐片核对 XPENDING、消费组游标和死信原身份。旧死信缺流名的逐条人工对账，旧计数按原 TTL 自然过期，不读、不搬、不推断归属。未决的核实标记随原消息确认改为有限期终值，缺证时保留 pending，检查最老未决与缺证告警，禁止批量清除。
- 真实 HTTP socket 与 Redis 定向探针见 031-wire。已受理后超时或 EOF 仅一次提交、一次原 Run 续订，丢头和坏头各只增加一次只读核验，原身份一致，明确拒绝一个回执，均无死信。Runtime 复用原指纹、归属与重放，Prefer replay-only 缺证只返回空响应，不新建或续跑。真实 Redis + HTTP 客户端注入等池超时，先前未决不扣次。独立真实连接池饱和计量归 045。
- 上批集成复跑前核查到独立 Redis 的残留测试占用。两条测试替换全局 Redis 构造器直到夹具清理，令归还流程操作假客户端。现将替换限于创建存储的语句，保留全部断言，测试收尾后再核对真实占用。
- 2026-12-26T22:59:59.393Z PASS commands=1/1 executed=1 deduped=0 elapsed=53750ms tests=360f5e3acef8 head=a01f122d561c dirty=1 tests-changed
  - loop-031 PASS exit=0

- 首轮 205/205、0 跳过。pytest 进程退出有未收尾的 WebChat 探针协程被回收，重置 ContextVar 跨上下文报错。重新打开本项，改为探针持有每个提交任务并在关闭 HTTP 池前有界等待且断言受理结果。
- 2026-12-26T23:02:45.983Z PASS commands=1/1 executed=1 deduped=0 elapsed=61871ms tests=360f5e3acef8 head=a01f122d561c dirty=1 tests-changed
  - loop-031 PASS exit=0

- 复跑 205/205，零跳过，标准错误为空。核查隔离 Redis 未留占用。声明测试不含入口反代的连接复用和长时断电演练。

## TASK-032: 让停止命令只作用于原目标并保障双副本受理顺序

- **Status**: done
- **Depends**: TASK-031
- **Source**: agent-loop-performance.backend.design.md#337-入站重试与停止--feat-09, agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: B-04, E-05, B-07
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-002, im/harness-im#RULE-008, im/harness-im#RULE-017, test/harness-test#RULE-002, test/harness-test#RULE-test-001, api/harness-api#RULE-api-002, auth/harness-auth#RULE-auth-003, persistence/harness-data#RULE-001
- **Paths**: apps/im-connector/src/muad_im_connector/channels/wecom/adapter.py, tests/acceptance/runtime/conftest.py, tests/agent_runtime/test_run_service.py, tests/stop_command.py, apps/im-gateway/src/muad_im_gateway/application/inbound_ownership.py, tests/gateway/test_inbound_order.py, tests/acceptance/im_gateway/test_connector_primitives.py, tests/im_connector/test_runtime_inbound.py, tests/acceptance/user_skill_sandbox/test_e_04.py, tests/acceptance/runtime/test_run_lifecycle.py, tests/acceptance/dfx/test_dfx_model_recovery.py, tests/acceptance/dfx/test_dfx_journeys.py, tests/agent_runtime/test_cancel_hint.py, tests/agent_runtime/test_capacity_webchat_run_controls.py, tests/gateway/test_message_metrics.py, tests/gateway/test_capacity_webchat_gateway_admission.py, tests/gateway/test_inbound.py, packages/contracts/src/muad_contracts/im.py, packages/im-core/src/muad_im_core/ingress.py, apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/main.py, apps/agent-runtime/src/muad_agent_runtime/api/runs.py, apps/agent-runtime/src/muad_agent_runtime/application/dto.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py, tests/contracts/test_im_contracts.py, tests/im_core/test_inbound_publisher.py, tests/gateway/test_inbound_concurrency.py, tests/gateway/test_stop_integration.py, tests/gateway/test_inbound_stream_binding.py, tests/gateway/fakes.py, tests/gateway/test_runtime_client.py, tests/gateway/test_inbound_stream_retention.py, tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_cancellation.py, tests/agent_runtime/test_run_idempotency.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-032",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_run_service.py::test_cancel_that_loses_the_cas_writes_no_fake_terminal_state",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_inbound_publish_is_deduplicated_and_redelivery_republishes_after_crash",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_inbound_sweep_marks_stale_received_as_lost_and_never_creates_run",
      "tests/im_connector/test_runtime_inbound.py",
      "tests/acceptance/user_skill_sandbox/test_e_04.py::test_e04_gateway_client_sends_identity_on_every_v1_call",
      "tests/acceptance/runtime/test_run_lifecycle.py::test_e02_cancel_requested_waiting_input_writes_events",
      "tests/acceptance/runtime/test_run_lifecycle.py::test_e08_cancel_running_run_cooperatively",
      "tests/acceptance/dfx/test_dfx_model_recovery.py::test_e09_cancel_stops_retries_immediately",
      "tests/acceptance/dfx/test_dfx_journeys.py::test_s09_cancel_running_is_cooperative_and_terminal",
      "tests/acceptance/dfx/test_dfx_journeys.py::test_s09_cancel_waiting_input_is_cas_cancelled",
      "tests/acceptance/dfx/test_dfx_journeys.py::test_s09_cancel_active_without_active_run_returns_no_active_run",
      "tests/agent_runtime/test_cancel_hint.py",
      "tests/agent_runtime/test_capacity_webchat_run_controls.py",
      "tests/gateway/test_message_metrics.py",
      "tests/gateway/test_capacity_webchat_gateway_admission.py",
      "tests/gateway/test_inbound.py",
      "tests/contracts/test_im_contracts.py",
      "tests/im_core/test_inbound_publisher.py",
      "tests/gateway/test_inbound_order.py",
      "tests/gateway/test_inbound_concurrency.py",
      "tests/gateway/test_stop_integration.py",
      "tests/gateway/test_inbound_stream_binding.py",
      "tests/gateway/test_runtime_client.py",
      "tests/gateway/test_inbound_stream_retention.py",
      "tests/agent_runtime/test_runs_api.py",
      "tests/agent_runtime/test_cancellation.py",
      "tests/agent_runtime/test_run_idempotency.py"
    ],
    "timeout": 900,
    "parallel": false
  }
]
```

### Description

FEAT-09、FEAT-16 · API-07、API-14。在原 inbound_stream_key 和 InboundPublisher 复用停止判定，为规范化后精确匹配的 `/stop` 选同槽独立分片。普通分片保留原哈希，每片同一时刻仅一个有效持有者。接管先有界核对 PEL 中的待处理条目，按原来源和流内顺序推进。让读循环、重领和执行共享现有 _Backlog 的来源与命令预算，覆盖 Connector 与 Webhook。

- **Invariants / Failure cases**　INV-11、INV-18，RISK-04、RISK-06。§3.7「入站发布、消费及重领」「停止与回复」。普通积压不能耗尽命令读取预算。保持受理槽上限、原优先级与附件处理。G 每次复核绑定、用户、助手、入口与线程。R 在专属停止端点复用 RunSubmission。G 停止占位和 R 提交键均由租户、原渠道、bot 与原消息 ID 派生，不随重绑改变。先锁身份，再用新语句核验含用户、助手和来源的指纹及首次裁决。首次取消和回执同事务，原目标存 `terminal_result_json`，`run_id` 和 `conversation_id` 均留空。无活动也先持久化拒绝再响应。传递领取来源。仅原身份可信的消费组新读、处于完整留存期且 R 锁后查无原记录时才可首次定位。重领、丢响应或身份不明时只核实，缺证不重选 Run。
- **Verification**　TC-12、TC-19，对应 B-04、E-05、B-07。长流占满后先压普通消息，再发停止，核对处理开始、实际取消和原提示。两个 G 同源先发 A 再发 B，延迟 A 的解析和受理，模拟崩溃、失权、重领及接管。B 不得抢先，独立来源可推进，非法命令不得进入专用分片。
- **Non-goals / Compatibility**　单条只写一个流。禁止无限预取、忙轮询、新建调度服务或绕过受理权限。

### Checklist

- [x] 验证 Redis Cluster 同槽、每流领取量、裁剪与停机排空，记录满载时命令 P95、普通消息吞吐、积压和内存。
- [x] 复用弱引用锁表做法。获取前、等待与持有期间保持强引用。测试取消与一万来源结束后回收，同一进程内同来源不得同时持有两把锁。
- [x] 失权者停止领取和派发，不能扣次、确认或清除新持有者记录。XAUTOCLAIM 按返回游标续扫，暂不能重领的同源前项也须阻止后项越过。验证 InboundPublisher._xadd 的 MAXLEN 与消费端裁剪、交接均不会删除未决项，不为每条消息增加 PG 排序查询。
- [x] 取消提交后在 G 记录终值或确认前崩溃，等待占位失效，再启动新 Run 并重领。覆盖无活动后新建、回复失败、同键并发、同键异指纹、同一原消息换流条目 ID、不同机器人同一消息号、超期、提交未知及撤权。只返回原裁决或待核实，冲突拒绝，新 Run 零取消。验证 `read_segment_start` 仍选原业务提交。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T23:20:49.706Z] started tests=6245da169134

### Verification

- 共享停止身份、发布、租约、重领、受理、Runtime 提交和真实调用方已一起更新。普通来源沿原散列，读、重领与确认有界。同一原消息的停止裁决在持锁后按租户与确定主键查重，软删后仍有证据，不走全表扫描。原业务提交不与停止行关联。单条普通入站无新增 PG 排序请求。
- 已补真实 Redis 单/双 G、慢解析、接管、停机、普通满载、过期和错租户，PG 同键并发、冲突、撤权、原目标与重投，以及一万来源弱引用回收回归。Cluster 实测见 [三节点](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.032-cluster.json)。Redis 6.2.20 三片同槽测试中 36 条 PEL 分 3 页，含 12 条年轻前项，满流拒绝两次，确认后继续写。失权扣次和确认均为 0。
- 双 G 使用真实发布、Redis、受控 Runtime 和渠道。原始轮见 [A](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.032-before.jsonl)、[B2](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.032-mid.jsonl)、[第一轮候选](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.032-first.jsonl) 和 [改进后](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.032-after.jsonl)。最初试验一副本先占全部分片导致满载超时，现先注册再取片。单片保序、饱和与空闲分别采集，停止开始和受控取消调用不能代替真实渠道取消时延。第一轮普通吞吐 1113.3/s，低于 A 的 1291.0/s，增加合并读校验后复测，保留原轮。
- 2026-12-26T23:46:52.800Z FAIL commands=0/1 executed=1 deduped=0 elapsed=154642ms tests=6245da169134 head=0fda5fb19b67 dirty=1
  - loop-032 FAIL exit=2

- 补充复测。普通吞吐 1224.6/s，Redis 命令 14.3/条、空闲 8.2/s，A 为 9.1/条、2.2/s。4 分片 8 长流和 32 分片 256 长流中，放行前处理分别为 96/96、32/32，P95 为 6.50、3.52 ms，A 为 336.05、352.62 ms 且提前处理均为零。延迟首项时同源抢跑 12/12 → 0/12，独立来源均可推进，末尾 PEL 与死信为零。满载内存均值 2,771,162 → 2,984,726 字节，放行后排空均值 82.94 → 99.90 ms。普通吞吐、空闲及排空未满足零回退，保留为发布阻断。
- 首次 finish 222 通过、4 失败。两组临时 Runtime 启动时在控制面首次恢复前提交，日志为 CONTROL_RECOVERING。确认无残留验收占位后，用真实租户恢复完成作为测试前置。企微 SDK 通往直接适配器的时间字段已补传，保留未知时间只核实规则。修正 Redis MGET 计数替身的重复协程包装。新增两处实际调用路径，无删减测试。
- 2026-12-26T23:49:08.550Z FAIL commands=0/1 executed=1 deduped=0 elapsed=69979ms tests=6245da169134 head=0fda5fb19b67 dirty=1
  - loop-032 FAIL exit=2

- 第二次 finish 的运行期用例通过，后续 184 项同因失败。夹具直接调用 asyncio.run 清除了 pytest 的主循环，改为复用同文件 run_async 的独立线程，继续等待真实 READY。复查隔离租约无残留。
- 2026-12-26T23:51:00.140Z PASS commands=1/1 executed=1 deduped=0 elapsed=100087ms tests=6245da169134 head=0fda5fb19b67 dirty=1
  - loop-032 PASS exit=0

- 第三次 finish 226 通过、无跳过，310 个生产文件 mypy 与变更 Python 文件 Ruff 通过。正式零回退仍未通过，真实渠道及跨主机故障边界留在发布记录。

## TASK-033: 统一 Gateway 与 Connector 的有序交付身份和重放校验

- **Status**: done
- **Depends**: TASK-030
- **Source**: agent-loop-performance.backend.design.md#338-持久投递与审计--feat-10, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-05, E-06
- **Spec-Refs**: im/harness-im#RULE-007, im/harness-im#RULE-015, im/harness-im#RULE-021, auth/harness-auth#RULE-005, test/harness-test#RULE-002, test/harness-test#RULE-test-001, api/harness-api#RULE-api-002
- **Paths**: tests/acceptance/im_gateway/test_redis_degradation.py, tests/gateway/test_delivery_protocol.py, tests/acceptance/im_gateway/test_connector_primitives.py, tests/acceptance/dfx/test_dfx_fault_matrix.py, apps/im-gateway/src/muad_im_gateway/infrastructure/dedupe.py, apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/im-gateway/src/muad_im_gateway/api/health.py, apps/im-gateway/src/muad_im_gateway/main.py, packages/message-delivery/src/muad_message_delivery/identity.py, packages/message-delivery/src/muad_message_delivery/__init__.py, packages/contracts/src/muad_contracts/im.py, apps/im-gateway/src/muad_im_gateway/application/connector_outbound.py, apps/im-connector/src/muad_im_connector/outbound.py, apps/im-connector/src/muad_im_connector/reply_store.py, tests/gateway/test_dedupe.py, tests/gateway/test_delivery_api.py, tests/gateway/test_delivery_stream.py, tests/gateway/test_readyz.py, tests/gateway/test_inbound_dedupe_integration.py, tests/message_delivery/test_identity.py, tests/contracts/test_im_contracts.py, tests/im_connector/test_delivery_replay.py, tests/im_connector/test_outbound_retry_safety.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-033",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/acceptance/im_gateway/test_redis_degradation.py",
      "tests/gateway/test_delivery_protocol.py",
      "tests/gateway/test_dedupe.py",
      "tests/gateway/test_delivery_api.py",
      "tests/gateway/test_delivery_stream.py",
      "tests/gateway/test_readyz.py",
      "tests/gateway/test_inbound_dedupe_integration.py",
      "tests/message_delivery/test_identity.py",
      "tests/contracts/test_im_contracts.py",
      "tests/im_connector/test_delivery_replay.py",
      "tests/im_connector/test_outbound_retry_safety.py",
      "tests/acceptance/im_gateway/test_connector_primitives.py",
      "tests/acceptance/dfx/test_dfx_fault_matrix.py::test_e02_redis_unavailable_fences_delivery_and_recovers"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-10 · API-08。保留可重连的 Redis 客户端，冷启动探测失败可见且就绪检查如实反映依赖。持久外发取得本次原子占位并通过重放核验后才进入发送。G 与 Connector 复用 message-delivery 的同一有序指纹，核对租户、交付键、目标与路由、载荷形态、原序附件身份和实际直传约束。端点及请求独有约束仅由 G 另行核对。保留默认值与重渲染正文的等价规则。区分缺失、进行中、有效与损坏记录。

- **Invariants / Failure cases**　INV-12，RISK-04。§3.7「持久外发占位与续租」「出站命令重放」。按 owner 续租、标记和释放。损坏、等待超时或失去证据按 UNKNOWN 核实，不默认成功。Connector 在原 intent、重试 CAS、final 与 aborted 中原子保留并核对指纹。重放及 `replay_expired` 先核身份，冲突经原命令结果传回 G，在审计和写去重终值前拒绝，不覆盖已取得的真实回执。
- **Verification**　TC-13，对应 E-05、E-06。启动时断 Redis，恢复后不重启并发重放，核对一次实际入队。覆盖非法 JSON、类型错误、空记录、降级链接、错误分项、换收件人、换序与独立合法目标。原结果可核实时原样重放。原多件顺序无证据时隔离核实，不能把旧排序值当成可信新指纹。
- **Non-goals / Compatibility**　无生产空去重实现。去重键失效不赋予未知发送再次执行权，不改变入站消息幂等和 Web 入箱授权。

### Checklist

- [x] 验证每次请求先核服务身份及租户，再按交付与目标隔离。持有者变化后旧请求不可续租、清除或标记。
- [x] 核对同一身份下变更附件顺序、直传约束及原默认等价值，分别验证冲突 409 和等价重放。
- [x] 模拟 G 写终值失败、占位过期而 Connector 仍有回执。新命令 ID 重放原 A/B、换序 B/A、替换 A/C 或换收件人，覆盖 intent、全成功和部分成功。仅身份相同可重放已证实结果，冲突零外发、零错审计，旧无序记录待核实。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T22:16:15.221Z] started tests=b5e06183cef8

### Verification

- 同一 Gateway、同一去重客户端通过可断开的本地 TCP 转发连接独立 Redis。冷启动断开时就绪为否、NOT_SENT、实际 XADD 0。恢复后 32 路同键并发，实际 XADD 1，31 次重放。探针模拟 Connector 写入回执，真实 Connector 的意图、成功、部分失败和换序用独立 Redis 验收覆盖。证据见 agent-loop-performance.033-recovery.jsonl。首轮采样结束后代理关闭顺序有误，手动中断清理，第二轮修正后干净退出。
- 有序身份使用独立字段，旧值不能证明顺序时返回 UNKNOWN。跨租户、授权、owner、租约与直传边界纳入声明回归。旧测试固定的哈希已随有序身份更新，保留省略默认值与显式默认值一致的断言。
- 2026-12-26T22:29:49.694Z FAIL commands=0/1 executed=1 deduped=0 elapsed=187599ms tests=0d50abdaee20 head=1b681f5f1097 dirty=1 tests-changed
  - loop-033 FAIL exit=2

- 初轮 245/249，0 跳过。等待超时断言改为明确 UNKNOWN，扇出重放沿用同一 Run，旧 epoch 测试使用独立回调键避免污染。DFX 的受控本地 Skill 因 macOS 不提供 bwrap 被拒绝，日志有 FAIL_CLOSED。复跑按 tests/acceptance/conftest.py 配置本地受控样例，生产配置不变。扩大冷启动真实进程验收，核对在去重阶段即返回 DELIVERY_DEDUPE_UNAVAILABLE。
- 2026-12-26T22:31:48.409Z PASS commands=1/1 executed=1 deduped=0 elapsed=81654ms tests=eb5bf19e3eef head=1b681f5f1097 dirty=1 tests-changed
  - loop-033 PASS exit=0

- 扩围后 251/251 通过，0 跳过。Ruff、三处包的 mypy 共 72 个源文件通过。本地 WS 探针代替真实外部渠道。

## TASK-034: 按真实发送边界区分附件未发送与送达未知

- **Status**: done
- **Depends**: TASK-033
- **Source**: agent-loop-performance.backend.design.md#338-持久投递与审计--feat-10, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-06, S-04
- **Spec-Refs**: im/harness-im#RULE-007, im/harness-im#RULE-015, im/harness-im#RULE-021, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/infrastructure/artifact_resolver.py, apps/im-gateway/src/muad_im_gateway/api/delivery.py, tests/gateway/test_delivery_stream.py, tests/gateway/test_artifact_delivery.py, tests/agent_runtime/test_message_delivery_dispatch.py, tests/agent_runtime/test_message_delivery_recovery.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-034",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/gateway/test_delivery_stream.py",
      "tests/gateway/test_artifact_delivery.py",
      "tests/agent_runtime/test_message_delivery_dispatch.py",
      "tests/agent_runtime/test_message_delivery_recovery.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-10 · API-08。在本地适配器和出站流的发送前解析阶段，由 Runtime 核实产物身份及不可变引用。解析后保持 033 冻结的顺序与身份。把可证明尚未发送的临时解析错误映射为 NOT_SENT，由一个出口条件释放本次占位，沿用原投递泵退避。

- **Invariants / Failure cases**　INV-12，RISK-04。§3.7 附件解析与出站入队。404、无权限、存储键冲突继续拒绝。命令可能已提交、响应丢失或无法核实发送阶段时保持 UNKNOWN，不释放后盲目重发。
- **Verification**　TC-13，对应 E-06、S-04。注入首件及中间件解析 503，核对零入队、零收件、至多释放一次。依赖恢复后原身份只送达一次。对照入队后丢响应、占位易主、取消与释放失败。
- **Non-goals / Compatibility**　不新建重试队列，不改变 TASK-010 的工具重入门禁。存储键仅用于比对。

### Checklist

- [x] 从 Runtime 投递泵到测试收件端核对退避、已知失败、未知和实际份数，保留原降级与仅直传条件。
- [x] 重放未知时检查未触发业务重跑、整单补发或清除他人占位。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T22:52:05.034Z] started tests=a9329ab2057b

### Verification

- 本机在 a01f122d 和候选代码上做正反序对照。Runtime 真实投递泵与产物 API、Gateway 使用 HTTP，PG 及 Redis 均使用本次创建的隔离库。测试收件端读实际 XADD 命令并回写或丢弃确认，Console 授权与审计使用测试替身。首个探针在访问 Redis 之前因环境号位断言退出，随后改为复用隔离数据集分配的号位。
- 证据见 agent-loop-performance.034-boundary.jsonl。首件和中间件 503 在基线均为零入队、零收件、残留占位、UNKNOWN。候选同样零入队、零收件，仅一次 owner CAS 释放，PG 保存 NOT_SENT 并退避至 PENDING。核对未到时不能领取后推进测试行到期，原身份及原附件顺序只入队和收取一次。收件后丢确认两版均为 UNKNOWN，零释放、零再次领取。
- 回退点是 033 已合入的 Gateway 发送和解析代码。无迁移、无新队列，保留原投递泵、去重身份与仅直传条件。退回旧实现会重新暴露临时解析失败未恢复。
- 2026-12-26T23:04:16.084Z FAIL commands=0/1 executed=1 deduped=0 elapsed=15357ms tests=a9329ab2057b head=a01f122d561c dirty=1
  - loop-034 FAIL exit=2
- 2026-12-26T23:05:23.780Z PASS commands=1/1 executed=1 deduped=0 elapsed=14830ms tests=a9329ab2057b head=a01f122d561c dirty=1
  - loop-034 PASS exit=0
- 初次 finish 的两处失败来自测试在处理器内部直接抛取消异常，Starlette 此时上报无响应。改为等到指定阶段后由 HTTP 请求持有方发起取消，分别验证解析前后占位和回执。复跑 81 项全部通过，零跳过，包含 033 的重放、单件降级和仅直传回归。Ruff 和 Gateway 50 个源文件的 mypy 通过。
- 第一组探针每条重建连接，混入故障恢复后的额外尝试，单件和三件 p95 分别从 150.88、171.32 到 169.69、204.12 ms。实际入队后读取回执有时命中首次轮询，有时跨过一个轮询周期。保留该组原始数据，另以独立同量数据、复用连接和固定测试渠道处理时间复核健康路径。
- agent-loop-performance.034-healthy.jsonl 按原版、候选、候选、原版顺序执行，每版每档预热后 32 次全部送达。单件与三件 SQL 分别保持 11 和 13 条。平均逻辑块 88.94 → 89.19 和 96.50 → 96.91，两轮差异方向相反。WAL 平均差均小于 1 字节。p50 分别为 131.22 → 130.88、150.43 → 150.06 ms，p95 为 174.13 → 135.68、188.76 → 186.45 ms。此项未改 PG 查询，独立降幅未证实。额外退避和再次领取成本保留在故障组。集群和外部渠道未纳入本机对照。

## TASK-035: 用原始附件顺序校验分项回执并保护已送达审计

- **Status**: done
- **Depends**: TASK-034
- **Source**: agent-loop-performance.backend.design.md#338-持久投递与审计--feat-10, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-04, E-02, E-06
- **Spec-Refs**: im/harness-im#RULE-007, im/harness-im#RULE-015, im/harness-im#RULE-021, auth/harness-auth#RULE-005, test/harness-test#RULE-002, test/harness-test#RULE-test-001, api/harness-api#RULE-api-002
- **Paths**: packages/contracts/src/muad_contracts/channel.py, apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/im-gateway/src/muad_im_gateway/channels/base.py, apps/console-platform/backend/src/muad_console_platform/application/artifact_delivery_audit_service.py, packages/message-delivery/src/muad_message_delivery/receipts.py, apps/console-platform/backend/src/muad_console_platform/api/internal_channel.py, apps/im-gateway/src/muad_im_gateway/application/console_client.py, packages/message-delivery/src/muad_message_delivery/identity.py, apps/im-connector/src/muad_im_connector/outbound.py, apps/im-connector/src/muad_im_connector/reply_store.py, apps/im-gateway/src/muad_im_gateway/application/connector_outbound.py, tests/gateway/test_delivery_stream.py, tests/gateway/test_delivery_protocol.py, tests/gateway/test_artifact_delivery.py, tests/console_channel/test_artifact_delivery_audit.py, tests/message_delivery/test_receipts.py, tests/im_connector/test_delivery_replay.py, tests/contracts/test_delivery_message_contract.py, tests/im_connector/test_outbound_retry_safety.py, tests/message_delivery/test_identity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-035",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/gateway/test_delivery_stream.py",
      "tests/gateway/test_delivery_protocol.py",
      "tests/gateway/test_artifact_delivery.py",
      "tests/console_channel/test_artifact_delivery_audit.py",
      "tests/message_delivery/test_receipts.py",
      "tests/im_connector/test_delivery_replay.py",
      "tests/contracts/test_im_contracts.py",
      "tests/contracts/test_delivery_message_contract.py",
      "tests/im_connector/test_outbound_retry_safety.py",
      "tests/message_delivery/test_identity.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-10 · API-08。G 本地发送、出站流与 Connector 重放先验证 033 的身份，再复用 message-delivery 分项校验及 judge_response。先按冻结的 TEXT 0、附件 1…N 对齐，再选取有产物 ID 的项。内部 DeliveryAuditOutcome 补齐 UNKNOWN 和 CANCELLED，沿用 Console 唯一键和现有状态列。

- **Invariants / Failure cases**　INV-12，RISK-04。§3.7 写回执与逐项审计。保留独立 `message.artifact` 单件语义。缺项、冲突、重复、越界不得抹掉可信分项或猜测成功。路由只取真实发送证据。审计失败单独告警，不改变交付结果。
- **Verification**　TC-13，对应 S-04、E-02、E-06。模拟 G 占位消失后的跨命令重放，覆盖双件一成一败、全成、乱序回执、含无 ID 项、取消、降级、换序和同数量换件，逐件核对真实收件、HTTP 回执、重放和 Console 记录。已送达不能被迟到失败覆盖。
- **Non-goals / Compatibility**　不改公开回执，不增加 DDL。暂不批量合并解析或审计，保留逐件授权、顺序与失败隔离。

### Checklist

- [x] Console 使用条件写入并 RETURNING id，仅冲突未更新时回读。验证同键并发、跨租户隔离及写入往返。
- [x] 记录单件和五件的解析、审计、PG 逻辑块和端到端时间。验证缺路由与审计失败不触发重发。
- [x] 按实际产物 ID 与路由反查审计。换序或换件不能套用原序号，缺指纹的回执不能映射到新对象。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27] 分项及审计契约用例归交付消息测试文件，保留 IM 契约回归。停止分片的契约文件由 032 编辑。
- [2026-12-26T23:20:57.478Z] started tests=9826d91d1fd5
- [2026-12-27] 补充原 033 Gateway 协议用例，核实多件降级时的完整分项证据。

### Verification

- 覆盖 TC-13 的本地、HTTP 出站流、Redis 原子仲裁和 PG 审计。测试记录适配器实际收件，并按原路由和产物 ID 核对同序重放、换序、换件、缺指纹和迟到失败。协议夹具沿用原有降级断言，补齐正文及两件附件的证据。`code-flow task finish` 一次执行全部声明文件，213/213 通过，无失败、错误或跳过。首次 start 后增加了 Gateway 协议文件并再次 start，故记录 tests_changed=true，dirty=true 对应提交前状态。变更文件 Ruff 与生产代码 74 文件 mypy 通过。
- 本机定向对照见 `agent-loop-performance.035-delivery.jsonl`。0fda5fb1 与本项实现按前后后前顺序在独立临时库各跑两轮，单件、五件每轮分别预热 2 次、采样 12 次。真实 socket HTTP 贯穿 Gateway、Runtime 核属和 Console 写审计，经过 Redis Stream、租约、Connector 和原子回执，授权与外部渠道使用测试替身。计量窗口为 Gateway 请求至回执，含等待与审计，排除准备数据和事后核查。
- 各组 24/24 成功。单件和五件的解析、审计与实际收件均维持 1 和 5 次。审计 SQL 从 2/10 降至 1/5，含核属的 SQL 从 3/15 降至 2/10。平均 PG 逻辑块从 22.92/122.29 降至 11.00/55.33，WAL 平均字节维持 809/4045。端到端中位耗时从 138.09/222.66 毫秒降至 135.75/214.52 毫秒，最近秩 P95 从 170.94/281.26 毫秒降至 137.14/231.66 毫秒。样本量有限，单机结果不能代替集群容量验收。
- 2026-12-26T23:37:02.701Z PASS commands=1/1 executed=1 deduped=0 elapsed=30025ms tests=e5ea0a8e2a34 head=0fda5fb19b67 dirty=1 tests-changed
  - loop-035 PASS exit=0
## TASK-036: 修正通知跨页补读、未读基准和失效恢复

- **Status**: done
- **Depends**: TASK-030
- **Source**: agent-loop-performance.backend.design.md#339-通知补读计数与已读--feat-11, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#31-通知与已读
- **Scenarios**: S-05, B-05
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-005, test/harness-test#RULE-002, test/harness-test#RULE-test-001, auth/harness-auth#RULE-auth-003
- **Paths**: apps/im-gateway/src/muad_im_gateway/api/webchat.py, apps/im-gateway/src/muad_im_gateway/application/notification_streams.py, apps/agent-runtime/src/muad_agent_runtime/api/webchat_history.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_notification_queries.py, apps/agent-runtime/src/muad_agent_runtime/application/conversation_deletion.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/notification_publisher.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/main.py, tests/gateway/test_notification_sse.py, tests/gateway/test_notification_streams.py, tests/agent_runtime/test_notification_publisher.py, tests/agent_runtime/test_detached_terminal_notification.py, tests/agent_runtime/test_capacity_webchat_history_queries.py, tests/agent_runtime/test_capacity_webchat_conversation_delete.py, tests/agent_runtime/test_capacity_webchat_activity_read.py, tests/agent_runtime/test_capacity_webchat_activity_write.py, tests/agent_runtime/test_capacity_webchat_retention.py, tests/gateway/test_capacity_webchat_gateway_notification_api.py, tests/capacity/driver.py, tests/capacity/test_capacity_webchat_load_driver.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-036",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/gateway/test_notification_sse.py",
      "tests/gateway/test_notification_streams.py",
      "tests/agent_runtime/test_notification_publisher.py",
      "tests/agent_runtime/test_detached_terminal_notification.py",
      "tests/agent_runtime/test_capacity_webchat_history_queries.py",
      "tests/agent_runtime/test_capacity_webchat_conversation_delete.py",
      "tests/agent_runtime/test_capacity_webchat_activity_read.py",
      "tests/agent_runtime/test_capacity_webchat_activity_write.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py",
      "tests/gateway/test_capacity_webchat_gateway_notification_api.py",
      "tests/capacity/test_capacity_webchat_load_driver.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

FEAT-11 · API-09。G 在 `live=1` 注册订阅并核实水位后，发送一次无 ID 的 `ready` 控制帧，数据为 `{}`。该模式由浏览器通过 REST 校准保留窗口和历史，G 只处理实时变化与增量缺口。显式游标续读由 G 先订阅再补页。`live=1` 不与 `snapshot=1` 同用，同时声明时拒绝。按请求前游标判断 next_seq 进展，追至 through_seq 才切实时。R 在同一语句快照返回用户水位和可见未读数。分别维护已交付位置和计数水位，计数未知时按主设计核实，禁止 ready 推进游标或充当通知。

- **Invariants / Failure cases**　INV-13，RISK-05。§3.7 订阅、翻页、切实时及已读、软删和通知失效。服务端可证明的空洞可越过。跳号或坏载荷从缺口前补。无进展、页数用尽、慢订阅或连接中断按实际交付位置恢复。
- **Verification**　TC-14，对应 S-05、B-05。显式游标从 50 续读时，G 分两页补 100 条和 1 条。浏览器从首批 50 条继续时，按其配置的页大小通过 REST 追平。两组都验证实时第 152 条不能越过 151。另测初始已追平后新增一条总数为 152。覆盖重复、倒序、整页、发布失败后无后续消息、已读和软删未推进序号。
- **Non-goals / Compatibility**　不改 TASK-016 的 Run 正文，不逐帧回查总数或按心跳轮询 PG，不把 Redis 序号当作未读数。

### Checklist

- [x] 复用提交后通知与进程启停，验证普通失效仅作用于对应用户。末条发布失败、发布超时及重启后均在预登记窗口内补齐。错峰恢复不重复建流，已提交事实不可回滚或重写。
- [x] 用真实 PG、Redis 和 HTTP 核对断线重订、帧顺序及未读基准，记录连续推送、空闲、单条已读和故障恢复的成本。回归并发已读只写一次、重放沿用原时间、隐藏项 404。
- [x] 控制注册前、注册后至权威页返回、补页结束三个时点，另一个窗口已读或删除旧项且此后无新通知。首次和断线恢复均须对齐原行、计数和会话提示。HTTP 响应头不能代替订阅就绪，校准期间的失效不得丢失。
- [x] 使用 005 同一驱动验证显式游标与 live 模式。分别统计业务帧、校准、重建和读块，不允许双方重复补同一历史或每次建流无条件新增查询。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T22:16:22.601Z] started tests=9bb56027a30e

### Verification

- 本机隔离 PG 15.18 克隆、Redis 6.2.20 独立频道和键、G/R 两个真实 HTTP 服务。使用 TASK-005 的通知流解析器，注入已核准的会话身份，真实流守卫和 R 认证。仅验证服务端及驱动，浏览器交互与端到端耗时由 TASK-037 复验。数据见同目录 `agent-loop-performance.036-*.jsonl`，保留早期失败样本。
- `base-v1` 复现漏 151、追平后新增 152 只报未读 1。修正后 `opt-v3`、`fault-v3` 中显式从 50 补 100+1，扣住最后一页时到达的 152 仍排在 151 后。live 等 ready 后只由 REST 补 50+50+1，流仅发 152。两者未读均为 152。首次未知计数以一批权威查询核实，已追平后新增一条的窗口含造数由 2 SQL / 30 块增至 4 SQL / 48 块，修复先前错数。空闲 4 次心跳和连续 50 帧各 0 SQL、0 块，最终未读 202。
- `budget` 预登记从链路恢复或重新启动至末条及计数核准上限 6000 ms。`fault-v3` 中末条发布失败、提交后超时、三进程重启、订阅掉线分别为 179、81、955、1074 ms。各重建一次，无后续通知，Redis 水位仍为 151，live 重校准与携 Last-Event-ID 的显式续流分别只收一次 152。首次和断线 × 已读和删除 × 注册前、校准中、补齐后共 12 个交错均核对行、未读和分会话提示。并发十次读仅一个时间，隐藏项 404。
- `conditions` 和 `{base,opt}-overlapbench-{a,b}` 使用正反顺序各 1 轮冷机、15 轮热测。仅一笔在途写且已收提交后失效时立即重建，待 ready 及写回执再刷新一次。计入初读、建流、写入、重建和刷新，1/2/10 条 SQL 10→5、13→6、37→14。单条 A/B 热测总耗时 P50 为 51.93→51.03、51.70→51.22 ms，P95 为 59.17→56.18、61.52→59.78 ms。小表未经 ANALYZE 的读块中位数 260→32、269→32，绝对降幅受规划统计影响。
- 保留 `bench-v3` 先等写回执才重连的单条回退记录。交叠后单条从写开始至刷新完成仍多约 1–2 ms，2 条总 P50 为 67.73→67.04、65.80→67.16 ms，方向未稳，10 条为 189.47→175.20、182.84→178.99 ms。浏览器成本与是否满足最终门槛待 TASK-037 核查。压测结束曾出现流生成器重复清理异常，现改为显式先关守卫预取再释放订阅，末轮 `opt-v3`、`fault-v3` 未再现。
- 2026-12-26T22:46:20.136Z PASS commands=1/1 executed=1 deduped=0 elapsed=78449ms tests=9bb56027a30e head=1b681f5f1097 dirty=1
  - loop-036 PASS exit=0
- 声明的 119 项全部执行并通过，0 跳过、0 错误，pytest 用时 75.65 秒。

## TASK-037: 让 WebChat 在订阅后校准通知并只标读可见会话

- **Status**: done
- **Depends**: TASK-036
- **Source**: agent-loop-performance.backend.design.md#339-通知补读计数与已读--feat-11, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#31-通知与已读
- **Scenarios**: S-05, B-05, B-06
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-004, im/harness-im#RULE-im-005, test/harness-test#RULE-002, test/harness-test#RULE-test-001, auth/harness-auth#RULE-auth-003
- **Paths**: apps/console-platform/frontend/src/modules/webchat/hooks/useNotifications.ts, apps/console-platform/frontend/src/modules/webchat/services/notificationStream.ts, apps/console-platform/frontend/src/api/notificationStream.ts, apps/console-platform/frontend/src/api/stream.ts, apps/console-platform/frontend/src/api/authScope.ts, apps/console-platform/frontend/src/modules/webchat/ChatPage.tsx, apps/console-platform/frontend/src/modules/webchat/services/webchatApi.ts, apps/console-platform/frontend/src/modules/webchat/components/WebchatWorkspaceTabs.tsx, apps/console-platform/frontend/src/modules/webchat/conversationState.ts, tests/frontend/test_capacity_webchat_activity_ui.py, tests/frontend/test_capacity_webchat_notification_stream.py, tests/frontend/test_capacity_webchat_history_sidebar.py, tests/frontend/test_capacity_webchat_frontend_wiring.py, tests/frontend/test_capacity_webchat_conversation_state.py, tests/frontend/test_scheduled_v2_workspace.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-037",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/frontend/test_capacity_webchat_activity_ui.py",
      "tests/frontend/test_capacity_webchat_notification_stream.py",
      "tests/frontend/test_capacity_webchat_history_sidebar.py",
      "tests/frontend/test_capacity_webchat_frontend_wiring.py",
      "tests/frontend/test_capacity_webchat_conversation_state.py",
      "tests/frontend/test_scheduled_v2_workspace.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-11 · API-09。复用 useNotifications 的同步、计时器与流句柄。首进、回前台和重连只建立一条 `live=1` 流。收到本代 `ready` 后才启动用于交接的唯一一轮 REST 首读或校准。其间有界暂存增量，按 ID 去重和序号合并，失效重核，溢出保留已确认位置。未就绪或失败保持有界降级，追平后只保留单流。合并当前窗口的失效校准与写后刷新，核实保留行的 read_at 并移除已隐藏项。

- **Invariants / Failure cases**　INV-13，RISK-05。§3.7 订阅、翻页、切实时及已读、软删和通知失效。回调关联身份和连接代次。隐藏、卸载或换身份关闭旧流，认证失效走 CHAT 清场。迟到页不得覆盖新已读事实。
- **Verification**　TC-14，对应 S-05、B-05、B-06。模拟就绪超时、初读失败、同步建流报错、连续断开、旧页迟到、隐藏恢复和换身份。首读及重连交接中另一窗口已读或删除且无后续消息，保留窗口和总数仍须更新。确认 151 加 1 的接收序列与有界显示，恢复后仅一条流且无并行轮询。
- **Non-goals / Compatibility**　不以会话水位替代本次可见 ID，不引入新页面、权限缓存或客户端总数推算。

### Checklist

- [x] 单条点击和自动已读共用在途集合，全部在途时零写零刷新，部分成功按原 ID 回执分别落地。
- [x] 对比 1、2、10 条的写入与刷新次数，未展示旧项及其他会话不变。恢复时按原窗口下界重核，半页失败不误删，计入重新建流和校准的单条总成本。
- [x] 仅浏览器和聊天面板均可见、当前选择代次授权通过且内容已展示时自动标读。任务 Tab 中收到终态、慢详情快速切走、详情拒绝或历史未就绪均零写，聊天流继续。切回可读会话后只标一次。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T22:52:19.021Z] started tests=a496083ae5b1

### Verification

- 复用 CHAT 流认证、错误处理与帧解析。新增受控流、时钟、权威页和逐项回执测试，覆盖订阅后首读，151+1 交接，未就绪、初读失败、断流、缓冲溢出、页不前进、换身份、迟到页与旧写回执。保留 ID 从最旧序号前一位重核，只有完整覆盖后才发布。
- 本机 Chromium 153 的 ChatPage 构建探针使用受控 HTTP 响应与真实浏览器字节流。面板结果见同目录 `agent-loop-performance.037-panel-*.jsonl`。v3–v6 暴露带会话 URL 从侧栏切换时旧解析把选择拉回原会话，v7 改为 Router 确认 URL 后才登记本地选择。慢详情、历史未完成、任务 Tab 和详情拒绝均零写。切回先后精确标读序号 1、3，直至切换侧栏才标读 2，稳定阶段仅一条流。v8 依赖按钮位置的定位未切到目标，v9 按会话标题重测，详情在途时切走只写目标 2。未代替人工浏览器场景验收。
- `agent-loop-performance.037-conditions.jsonl` 记录本机对照。Chromium 加载生产通知控制器与传输构建，调用真实 G/R HTTP、隔离 PG 15.18 和 Redis 6.2.20，注入已核准身份与投影。旧 G/R 取 TASK-036 前，旧前端取本 TASK 前。各组 1 冷、15 热，原始样本含异常值。1/2/10 条分别精确写 1/2/10 次，均首读及写后刷新各一次，旧版建流一次，新版收到失效后另重建一次。计入重建后 SQL 10→5、13→6、37→14。ready1/2 的单条热测逻辑块中位数 265→32、269→32，小数据未经 ANALYZE，绝对降幅受规划统计影响。
- `{base,opt}-p{1,2}` 初读完成即操作，旧版单条全部早于流响应头，单条总耗时 P50 为 36.4→39.3、35.8→36.8 ms。另行登记的 `{base,opt}-ready{1,2}` 要求双方均已建流，单条 P50/P95 为 39.7/46.4→36.2/44.5、36.9/42.9→38.8/43.9 ms。2 条 P50 为 48.5→46.5、48.8→48.3 ms，10 条 125.7→133.3、126.6→125.7 ms。SQL 降低已复现，浏览器单条早操作变慢，已建流耗时方向不稳定，性能不降尚未证明。
- 2026-12-26T23:16:48.609Z PASS commands=1/1 executed=1 deduped=0 elapsed=14985ms tests=a496083ae5b1 head=a01f122d561c dirty=1
  - loop-037 PASS exit=0
- 声明的 59 项全部执行并通过，0 跳过、0 错误，pytest 14.10 秒。前端 TypeScript 类型检查及本次改动的 Python 测试 Ruff 检查均通过。

## TASK-038: 在上传发布前确认写入与关闭，安全处理登记未知

- **Status**: done
- **Depends**: TASK-030
- **Source**: agent-loop-performance.backend.design.md#3310-上传发布--feat-12, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#33-上传与历史
- **Scenarios**: E-07
- **Spec-Refs**: im/harness-im#RULE-im-003, im/harness-im#RULE-018, frontend/harness-frontend#RULE-front-002, frontend/harness-frontend#RULE-front-003, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: packages/artifact-store/src/muad_artifact_store/webchat_staging.py, apps/im-gateway/src/muad_im_gateway/application/webchat_uploads.py, apps/agent-runtime/src/muad_agent_runtime/api/webchat_history.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_uploads.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, tests/gateway/test_capacity_webchat_upload_gateway.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/agent_runtime/test_capacity_webchat_upload_staging.py, tests/frontend/test_capacity_webchat_composer_uploads.py, tests/frontend/test_capacity_webchat_thinking_indicator.py, tests/agent_runtime/test_capacity_webchat_retention.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-038",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/gateway/test_capacity_webchat_upload_gateway.py",
      "tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py",
      "tests/agent_runtime/test_capacity_webchat_upload_staging.py",
      "tests/frontend/test_capacity_webchat_composer_uploads.py",
      "tests/frontend/test_capacity_webchat_thinking_indicator.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-12 · API-10。将 _StagingSink 正常关闭与失败清理分开，校验完整写入、关闭成功和原子发布后再调用一次登记。保留入口、格式、大小、摘要与归属校验。复用 Runtime 暂存登记与清理流程核查结果未知的文件。

- **Invariants / Failure cases**　INV-14，RISK-05。§3.7 写临时文件、关闭与发布及登记上传。等待在途写完成后清理，不能覆盖原错误或删除已有目标。登记超时不得报成功、重复登记或删除已提交文件。
- **Verification**　TC-15，对应 E-07。短写、写满、关闭失败、目标已存在及发布前取消均零登记。分别模拟明确拒绝、提交前断开、已提交丢响应和迟到登记，核对临时文件、登记行、发送引用与到期清理。
- **Non-goals / Compatibility**　不整包缓冲，不逐小片段切线程，不按文件名猜测归属或递归清空暂存目录。

### Checklist

- [x] 保留临时硬链接定位登记未知样本，登记预检和孤儿清理复用同键互斥方式。验证隔离卷宽限、在途保护、迟到登记及重复清理，核属或存储异常保留文件并告警。正常上传不得新增 PG 往返。
- [x] 先测慢卷对首字、心跳、事件循环与内存的影响。若需卸载，按有界块顺序写入，验证吞吐与取消后无残留写入。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T22:52:10.316Z] started tests=2ffdd765f6a2

### Verification

- 本机隔离卷、PG 15 克隆和 Runtime ASGI 定向测量。脱敏原始记录见同目录 `agent-loop-performance.038-{volume,volume-paired,warm,registration}.jsonl`。对照为 `a01f122d`，保留试测与中间方案。浏览器 E-07、真实共享卷和集群端到端门槛未在该窗口验收。
- `warm` 在预热同租户目录内计入初始化、解析、落盘、发布和成功后解除链接，预热两轮后正反顺序交替各 6 轮，64 KiB 入站片段。socketpair 在第 5 ms 发送首段，5 ms 独立心跳。4 MiB 每 MiB 注入 40 ms 慢写，原路径到 `combined` 中位首段 191.96→6.46 ms、最大额外心跳延迟 186.96→1.32 ms、上传内心跳 0→32 次、写调用 65→4 次。慢卷中位上传 191.84→191.60 ms，吞吐 20.85→20.88 MiB/s。
- 无延迟本地卷 4/16 MiB 的上传中位数分别 5.09→5.69、16.30→17.14 ms。`volume-paired` 的两轮独立新目录样本也有快卷开销，先合并写入块，再把末块写入和关闭合用一次调度。独立 `volume` 开启 tracemalloc 后分 5 轮测量，采用同一缓冲的 `blocks` 在 4/16 MiB 堆峰值均约 1.33 MB，原约 0.20 MB。内存有界，快卷吞吐仍有损耗，零回退未通过。
- `registration` 每版预热 1 次后 30 次单文件登记，含锁后、写行前的文件核验。原版到 `preinsert` 中位 SQL 4→3、PG 调用 6→5、逻辑块 9→9、语句 WAL 815→815 字节、耗时 7.95→7.92 ms。4 个已提交加 4 个未提交的异常发布一次清理 5 SQL、6 块、0 WAL，再扫 2 SQL、1 块、0 WAL。重复清理后 31 份已登记目标全部保留。
- 2026-12-26T23:09:25.970Z FAIL commands=0/1 executed=1 deduped=0 elapsed=29343ms tests=2ffdd765f6a2 head=a01f122d561c dirty=1
  - loop-038 FAIL exit=2
- 首轮后端和其余用例 66 项通过，独立工作树缺少 esbuild，前端 21 项跳过，禁止跳过检查拦截。复制项目已验证的前端依赖后重跑。
- 2026-12-26T23:16:17.995Z PASS commands=1/1 executed=1 deduped=0 elapsed=31647ms tests=2ffdd765f6a2 head=a01f122d561c dirty=1
  - loop-038 PASS exit=0
- 声明用例 88/88 通过，零跳过、零错误，pytest 用时 29.20 秒。覆盖短写、磁盘满并伴随关闭失败、关闭失败、已有目标和阻塞写取消均零登记。真实 HTTP 拒绝、读超时、坏回执和冲突均只登记一次，真实 PG 两事务核对在途保护和迟到登记。丢回执保留已登记上传可受理，过期后 Run 制品仍可读。租户、用户、入口、摘要、替换与不可读异常未误删，故障核查只扫描显式受信租户目录。

## TASK-039: 取消可丢进度的无用回执等待并保留窗口确认

- **Status**: done
- **Depends**: TASK-032, TASK-035, TASK-037, TASK-038
- **Source**: agent-loop-performance.backend.design.md#3311-企微进度--feat-13, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: B-04
- **Spec-Refs**: im/harness-im#RULE-im-002, im/harness-im#RULE-016, im/harness-im#RULE-022, im/harness-im#RULE-023, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/acceptance/im_gateway/test_connector_primitives.py, apps/im-gateway/src/muad_im_gateway/channels/routed.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, tests/gateway/test_progress_settings.py, tests/gateway/test_execution_progress.py, tests/gateway/test_stream_renderer.py, tests/im_connector/test_outbound_frame_pacing.py, tests/im_connector/test_outbound_retry_safety.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-039",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_delivered_receipt_blocks_higher_epoch_resend",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_expired_reply_ref_degrades_to_active_send",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_unknown_handoff_waits_for_hard_expiry_before_sending_result",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_due_window_notice_uses_original_stream_and_live_run_state",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_window_notice_does_not_reopen_after_terminal_or_lease_takeover",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_expired_run_after_question_delivers_terminal_once",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_handoff_close_preserves_first_terminal_delivery",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_windowed_reply_cannot_borrow_another_target_after_takeover",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_windowed_reply_rejects_hard_cutoff_and_uses_original_chat",
      "tests/acceptance/im_gateway/test_connector_primitives.py::test_windowed_reply_keeps_original_target_past_initial_ttl",
      "tests/gateway/test_progress_settings.py",
      "tests/gateway/test_execution_progress.py",
      "tests/gateway/test_stream_renderer.py",
      "tests/im_connector/test_outbound_frame_pacing.py",
      "tests/im_connector/test_outbound_retry_safety.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-13 · API-11。仅让 Routed 适配器的普通 update_status 在有序入队完成后返回。保持原进度合并、顺序、节流和失败记录。正文仍等待前置入队完成。

- **Invariants / Failure cases**　INV-15，RISK-04。§3.7 进度、展示窗口与终态。继续执行提示、关闭展示流、正文、错误及持久终态保留原确认语义。真实回复目标失效按原规则处理，终态后无旧进度。
- **Verification**　TC-16，对应 B-04。分别注入快速、迟到及丢失的进度结果，确认不再为可丢进度轮询结果，入队错误可见。慢 Connector 下核对命令序列、展示关闭和实际收件。
- **Non-goals / Compatibility**　不删正文与终态回执，不让 Gateway 代替 Runtime 发送持久终态。

### Checklist

- [x] 核对窗口续期、继续执行提示、过期回退和重复投递，分开记录业务完成与实际收到的时间。
- [x] 同负载比较首段等待、Redis 请求、节流与积压，确认未把等待转移到无界队列。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T23:54:33.859Z] started tests=2f548c6e0de6

### Verification

- [原始轮](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.039-paired.jsonl) 对照→候选→候选→对照，Redis 6.2.20，实际出站流、Connector 执行器与结果写入，受控回复目标和渠道接收端。每组每场景 12 轮另附预热。两进度、一正文、一终态按序，节流实际发送一进度、终帧正文一次，关闭后无迟到进度。
- 快、慢、丢进度回执三组，进度 GET 中位数 4/4/8→0/0/0，终帧 GET 2/2/2→2/3/2，含观测 Redis 命令 25/25/25→21/22/17。正文入队中位 ms 206.50/206.26/615.27→1.24/1.24/1.26，接收端终帧 207.36/227.83/616.55→3.52/155.02/2.89，终帧确认 309.12/309.20/718.25→104.18/205.37/104.45。慢组每个进度延迟 61 ms，受控回执期限 250 ms。
- 进度处理后尚未读取命令峰值从 0 增到 2/3/2，终帧后均排空。沿用单在途状态任务、原节流与同步等待入队，无新增后台队列。有限轮次不能证明持续超载的积压上界，未实测外部企微。
- 2026-12-26T23:59:19.419Z PASS commands=1/1 executed=1 deduped=0 elapsed=22750ms tests=8ab3b7139be3 head=d81167219988 dirty=1 tests-changed
  - loop-039 PASS exit=0

- task finish 116/116 通过，无跳过，两条 websockets 弃用提示。含真实 Redis 窗口续期、交接、过期、继续提示和重复终帧回归。扩充窗口测试导致 tests_changed，Gateway mypy 51 文件、Ruff 与差异检查通过。

## TASK-040: 按可信助手集合分页读取可见计划与精确总数

- **Status**: done
- **Depends**: TASK-032, TASK-035, TASK-037, TASK-038
- **Source**: agent-loop-performance.backend.design.md#3312-任务中心--feat-14, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#32-任务中心
- **Scenarios**: S-06, B-06
- **Spec-Refs**: im/harness-im#RULE-006, auth/harness-auth#RULE-auth-003, persistence/harness-data#RULE-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/task_center.py, apps/im-gateway/src/muad_im_gateway/application/worker_client.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/agent-worker/src/muad_agent_worker/api/tasks.py, apps/agent-worker/src/muad_agent_worker/api/deps.py, apps/agent-worker/src/muad_agent_worker/application/agentic/scheduled_turn.py, apps/im-gateway/src/muad_im_gateway/api/task_center.py, tests/gateway/test_scheduled_v2_task_center.py, tests/gateway/test_scheduled_v2_surface_contract.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/agent_worker/test_scheduled_v2_last_fires.py, tests/agent_worker/test_async_task_center_read.py, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-040",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/gateway/test_scheduled_v2_task_center.py",
      "tests/gateway/test_scheduled_v2_surface_contract.py",
      "tests/gateway/test_async_task_center.py",
      "tests/agent_worker/test_scheduled_v2_read_api.py",
      "tests/agent_worker/test_scheduled_v2_last_fires.py",
      "tests/agent_worker/test_scheduled_agent_turn.py::test_execution_reads_one_snapshot_and_one_narrow_scheduled_turn",
      "tests/agent_worker/test_scheduled_agent_turn.py::test_turn_rejects_a_revision_from_another_schedule",
      "tests/agent_worker/test_async_task_center_read.py",
      "tests/frontend/test_scheduled_v2_task_center_ui.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-14 · API-12。复用 WorkerClient.list_tasks 的授权集合传参和 W 的 UUID 校验。G 仅传受信用户与原授权交集，W 参照 scheduled_turn 提取共享修订关联条件，核对当前修订 ID、所属计划、租户及未软删状态。列表、总数与详情共用有效修订条件。按租户、用户、助手、状态和模式过滤后，同次响应的计数和页使用同一数据库快照。

- **Invariants / Failure cases**　INV-16，RISK-05。§3.7 任务中心请求与下载。空权限集合短路，显式越权 404，缺失或非法范围不得扩大授权。缺修订、跨租户、同租户错绑和软删均不进列表与总数，详情返回 404，不读出其他计划的指令、上下文或载荷。按原更新时间降序、ID 升序排列。仅补本页最近触发与待处理。
- **Verification**　TC-17，对应 S-06、B-06。用 0/1/8 个助手及 0/5/15/50/100/101/1,000 条计划验证首、中、末、越界页和并列顺序。对比混合权限、状态和模式下完整可见清单、精确总数及公开字段。
- **Non-goals / Compatibility**　不拉全量再切页，不按助手并发扇出，不放宽管理端或工具原有的查询范围。

### Checklist

- [x] 替换依赖拉全量的请求形状断言。保留执行时按冻结修订核对，禁用当前修订替代。验证正常列表一次 Worker 调用，空集合零调用，禁止暴露 actor_user_id。
- [x] 隔离 PG 双连接控制创建、删除和状态变化交错，核对同一响应内行与精确总数一致，越界仍返回真实总数。用 EXPLAIN (ANALYZE, BUFFERS) 对照空页、小页与千条样本，核对传输行数、排序和逻辑块，禁止全量物化换一致性。单独回归后台任务原集合查询。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-26T23:54:36.586Z] started tests=2abc1b1d0c8f
- [2026-12-27T00:12:11.255Z] reopen: 复查小页延迟后增加无状态查询结构复用和跨请求隔离测试，重新运行声明校验

### Verification

- 补充同形查询跨用户、租户、授权集合复验后，声明测试 146 通过、0 跳过。7 个生产文件 mypy 与全部变更文件 Ruff、函数长度检查通过。
- 本机 PG 15 隔离库，Gateway 服务经真实本地 HTTP 请求 Worker，已核验身份作为输入。每组 2 次预热、9 次测量。另由声明测试覆盖浏览器参数伪造、授权交集、冻结执行、修订错绑、后台任务、完整遍历与 PG 两连接在首条读后提交新增、软删、暂停。未进行人工浏览器验收。
- 每页 15 条，8 个助手共 1,000 条计划时，首页 Worker 调用 10→1，返回条目 1,000→15，SQL 40→2，逻辑块 4,110→220，HTTP 中位耗时 92.56→10.09 ms。第 67 页返回 10 条、210 块，第 68 页保留总数且无条目、190 块。无授权零请求。单助手 0、5、15、50 条首页逻辑块依次为 4→4、16→14、36→34、113→40。EXPLAIN (ANALYZE, BUFFERS) 千条首页为窄列 top-N 排序，按本页 ID 查最近触发。精确计数仍需读取全部匹配行。
- 初版小页延迟上升，保留两轮原始记录。改为只复用筛选开关对应的 SQL 结构，租户、用户、授权集合、筛选与分页值逐请求绑定。小页按旧、新、新、旧顺序各预热 5 次、测量 17 次，5 条首页 HTTP 中位耗时依次为 9.60、5.20、7.85、9.17 ms。空页数据库执行时间有微秒级增加，逻辑块持平。
- 脱敏明细见同目录 `agent-loop-performance.040-{before,candidate,after,original1,bound1,bound2,original2,final}.jsonl`。before 和 final 为前后对照，candidate 和 after 为 SQL 结构复用前两轮，original 与 bound 为小页交叉复验。
- 2026-12-27T00:07:12.342Z PASS commands=1/1 executed=1 deduped=0 elapsed=39355ms tests=d0173356f955 head=d81167219988 dirty=1 tests-changed
  - loop-040 PASS exit=0
- 2026-12-27T00:12:50.220Z PASS commands=1/1 executed=1 deduped=0 elapsed=38496ms tests=d0173356f955 head=d81167219988 dirty=1 tests-changed
  - loop-040 PASS exit=0

## TASK-041: 按可信范围分页待处理、统计徽标并核实回答权限

- **Status**: done
- **Depends**: TASK-040
- **Source**: agent-loop-performance.backend.design.md#3312-任务中心--feat-14, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#32-任务中心
- **Scenarios**: S-06, B-06
- **Spec-Refs**: im/harness-im#RULE-006, auth/harness-auth#RULE-auth-003, persistence/harness-data#RULE-001, test/harness-test#RULE-test-001, api/harness-api#RULE-api-002, frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-004, test/harness-test#RULE-002
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/task_center.py, apps/im-gateway/src/muad_im_gateway/application/worker_client.py, apps/agent-worker/src/muad_agent_worker/api/task_center.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/im-gateway/src/muad_im_gateway/api/task_center.py, apps/agent-worker/src/muad_agent_worker/api/deps.py, apps/agent-worker/src/muad_agent_worker/api/human_interactions.py, apps/agent-worker/src/muad_agent_worker/application/human_interactions.py, apps/agent-worker/src/muad_agent_worker/application/submissions.py, apps/agent-runtime/src/muad_agent_runtime/application/task_client.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/console-platform/frontend/src/modules/webchat/task-center/pendingState.ts, apps/console-platform/frontend/src/modules/webchat/services/taskCenterApi.ts, tests/gateway/test_scheduled_v2_task_center.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/agent_worker/test_async_task_center_read.py, tests/frontend/test_scheduled_v2_pending_ui.py, tests/agent_worker/test_scheduled_v2_human.py, tests/agent_worker/test_scheduled_v2_human_races.py, tests/agent_runtime/test_task_pending_human_answer.py, tests/frontend/test_scheduled_v2_webchat_client.py, tests/gateway/test_scheduled_v2_surface_contract.py, tests/agent_worker/test_scheduled_v2_retention.py, apps/console-platform/frontend/src/modules/webchat/task-center/TaskCenterPage.tsx
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-041",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/gateway/test_scheduled_v2_task_center.py",
      "tests/gateway/test_scheduled_v2_surface_contract.py",
      "tests/agent_worker/test_scheduled_v2_retention.py::test_concurrent_answer_keeps_recovery_material",
      "tests/agent_worker/test_scheduled_v2_wecom_route.py::test_pending_route_filter_returns_only_questions_pushed_to_that_chat",
      "tests/agent_worker/test_scheduled_v2_read_api.py",
      "tests/agent_worker/test_async_task_center_read.py",
      "tests/frontend/test_scheduled_v2_pending_ui.py",
      "tests/agent_worker/test_scheduled_v2_human.py",
      "tests/agent_worker/test_scheduled_v2_human_races.py",
      "tests/agent_runtime/test_task_pending_human_answer.py",
      "tests/frontend/test_scheduled_v2_webchat_client.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-14 · API-12。复用 TASK-040 的授权集合校验。W 按 HUMAN 和 NEEDS_ATTENTION 裁剪查询，混排仅合并必要列。单次待处理响应内分页和总数共用查询快照，徽标独立读取且只计数。回答沿用现有入口和幂等键，G 传本人和本次授权交集，W 在首次提交与返回旧回执前均核对交互的租户、用户、助手与来源。

- **Invariants / Failure cases**　INV-16，RISK-05。§3.7「任务中心请求与下载」「旧提问提交与重放」。保留 HUMAN 的 OPEN、来源、执行关联及聊天回答入口的 route 限制。授权为空、缺失或撤销不得退化成任意助手，不能仅凭幂等命中返回。前端拒绝或旧代次不得报成功、重试或刷新新身份。沿用需关注条件。按种类、计划及原组内顺序排序，同计划提问按截止时间和交互 ID 稳定排序。
- **Verification**　TC-17，对应 S-06、B-06。核对两类单选、混排、空页、跨页及同计划多条待回答。覆盖混合授权、跨租户同名数据、来源差异、缺修订及列表或徽标单独失败，逐项比对公开结果和精确计数。
- **Non-goals / Compatibility**　不加载全量明细计数，不扩大聊天回答范围，不为任务中心另写会话通知，不扩展 Worker ask_user。

### Checklist

- [x] 验证单类别不读取另一类，单个列表与徽标各至多一次下游请求，空授权为零，失败互不覆盖。
- [x] 按同一成功操作对照 8 助手空待处理、千条计划及单助手小页的查询、行数、块访问与等待。
- [x] 用户打开甲的两个问题，其中一个已提交但回执丢失。撤销甲，保留乙丙。首次答另一问题和重放旧键均拒绝，零新增排队且无旧回执泄露。保留单助手聊天的预期任务校验。复用已读交互，正常首次回答不增加 SQL。
- [x] 双连接交错回答、取消和状态切换，单次响应总数、顺序及本页来自同一时点，徽标与列表独立失败。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T00:15:17.026Z] started tests=eda134fcc53f

### Verification

- 声明测试复跑 163 通过、0 跳过。首次 3 个新增断言漏算事件分配序号时的 ID 锁。核对真实首答 SQL 后区分交互首读、加锁核属和事件锁。另覆盖执行归属不一致的拒绝、双连接提交、旧键撤权、来源范围、跨页与 Node 中的控制器切换、隐藏及迟到回执。7 个生产文件 mypy、变更文件 Ruff、函数长度检查、前端 tsc 通过。
- 本机 PG 15 独立克隆，Gateway 读取已认证的 ChatIdentity，经真实 HTTP 请求 Worker，按同一操作依次读取首页 15 条及独立徽标。每组预热 2 次、测量 9 次，记录每次返回和 PG 统计。未覆盖浏览器手工验收、真实 Console 鉴权耗时与生产压测。
- 8 助手千计划，原始读面、TASK-040 后、当前三组定时首页加徽标对照。Worker 请求 18→9→2，SQL 56→18→3，逻辑块 4,142→262→234，HTTP 中位耗时 138.16→49.10→15.71 ms。原始读面取 c51b7bd4 中相应 Gateway 与 Worker 读模块，复用实测环境的其他依赖。TASK-041 前后空待处理加徽标为 16→2 次、32→2 条 SQL、64→8 块。
- 8 助手千条需关注，页加徽标请求 24→2、SQL 48→2、PG 返回行 3,000→16、块 894→184。500 条 OPEN 和 500 条需关注混排同样缩至两次请求和两条 SQL，PG 返回行 3,000→16、块 1,962→396、端到端中位耗时 142.41→15.70 ms。混排第 34、67、68 页分别返回 15、10、0 条，均保留总数。单助手混排 1/5/15/50 条分别维持 8/8/12/22 块，空待处理时数据层仍返回总数和徽标各一行。单助手小页耗时有微小双向波动，例如 5 条计划空待处理中位 13.75→13.92 ms。
- EXPLAIN (ANALYZE, BUFFERS) 显示初版按交互、执行、计划顺序连续比较三项归属，千条混排估算偏低，重复按索引探测计划，4,122 块。改为执行和交互分别对计划核属，计数与分页共享窄列 CTE，混排首页使用 top-N。徽标仅聚合。精确计数仍需处理全部匹配键。
- 缺当前修订时，调度器会将计划标为 REVISION_MISSING。保留原需关注提醒与已冻结执行的 OPEN 提问，均不依赖当前修订正文。计划列表仍排除该项，聊天查询仍须匹配冻结修订和投递来源。回答与回执读取均按本次授权复核交互，首次复用已有读取，旧键重放增一次读取。
- 8 助手、跨 HTTP 首答按旧、新、新、旧交叉测量，均为 19 SQL、12 个 SELECT 返回行和 62 逻辑块。中位耗时依次为 21.24、22.05、21.48、22.98 ms。同键重放由 2 SQL、1 块变为 3 SQL、2 块，中位耗时依次为 7.91、9.54、9.29、8.22 ms。增加的读取用于防止撤权后泄露回执，未新增调度。
- 本目录脱敏记录 `agent-loop-performance.041-{joint,before,final,originalMixed,finalMixed,originalAnswer,finalAnswer,finalAnswer2,originalAnswer2}.jsonl`，候选与失败记录 `agent-loop-performance.041-{candidate,source,composite,mixed,joint-setup}.jsonl`，执行计划对照 `agent-loop-performance.041-plan-sweep.csv`。joint-setup 为旧模块初次装载失败，无测量结果。
- 2026-12-27T00:36:31.897Z FAIL commands=0/1 executed=1 deduped=0 elapsed=43677ms tests=4aaa1e27c053 head=21944380e88f dirty=1 tests-changed
  - loop-041 FAIL exit=2
- 2026-12-27T00:37:58.889Z PASS commands=1/1 executed=1 deduped=0 elapsed=42717ms tests=4aaa1e27c053 head=21944380e88f dirty=1 tests-changed
  - loop-041 PASS exit=0

## TASK-042: 合并触发历史核属并消除选中执行重复刷新

- **Status**: done
- **Depends**: TASK-041
- **Source**: agent-loop-performance.backend.design.md#3312-任务中心--feat-14, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#32-任务中心
- **Scenarios**: S-06, B-06
- **Spec-Refs**: im/harness-im#RULE-006, auth/harness-auth#RULE-auth-003, frontend/harness-frontend#RULE-004, test/harness-test#RULE-002, test/harness-test#RULE-test-001, persistence/harness-data#RULE-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/task_center.py, apps/im-gateway/src/muad_im_gateway/application/worker_client.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/console-platform/frontend/src/modules/webchat/task-center/taskCenterState.ts, tests/gateway/test_scheduled_v2_task_center.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, apps/console-platform/frontend/src/modules/webchat/task-center/TaskCenterPage.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/ScheduleDetailPanel.tsx, tests/gateway/test_scheduled_v2_surface_contract.py, tests/agent_worker/test_scheduled_v2_retention.py, tests/frontend/test_scheduled_v2_workspace.py, tests/frontend/test_capacity_webchat_reply_stream_state.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-042",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/gateway/test_scheduled_v2_task_center.py",
      "tests/agent_worker/test_scheduled_v2_read_api.py",
      "tests/frontend/test_scheduled_v2_task_center_ui.py",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py",
      "tests/gateway/test_scheduled_v2_surface_contract.py",
      "tests/agent_worker/test_scheduled_v2_retention.py",
      "tests/frontend/test_scheduled_v2_workspace.py",
      "tests/frontend/test_capacity_webchat_reply_stream_state.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-14 · API-12。在 W 的 list_fires 读取计划时一并核对原授权与 040 的四项有效修订条件，再取保留设置与历史。移除 G 为此预读完整详情的调用。前端在 detail.refresh 同一轮决定选中目标，只读一次有效执行。

- **Invariants / Failure cases**　INV-16，RISK-05。§3.7 任务中心请求与下载。缺修订、跨租户、同租户错绑、软删修订与未授权同为 404，不能继续读设置或历史。保留空历史下已手动打开的执行与独立重试。切换目标后旧响应不得启动下一次读取。
- **Verification**　TC-17，对应 S-06、B-06。补非空 execution_id 的 fire() 样本。正常刷新浏览器 4 → 3 次、G 到 W 5 → 3 次，另测首次无目标、原选择不在本页、空历史、历史失败、撤权、换页、关闭及隐藏。
- **Non-goals / Compatibility**　不合并独立故障结果，不删手动打开入口，不改变触发、租约或保留规则。

### Checklist

- [x] 按单次操作增量计数，失败不得触发隐式第二次执行读取。切换任务页后原对话仍可完成。
- [x] 验证四类坏修订与撤权时零保留设置和历史读取。用双连接让新 Fire 在读历史期间提交，核对同一响应快照内总数和页一致，含空页、越界页、原排序与保留窗口。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T00:41:46.266Z] started tests=2f4c250e48e9

### Verification

- 本地定向对照以 4664226f 为旧版。PG 15 临时克隆、真实 Gateway 与 Worker HTTP，注入已认证身份及测试设置。每组预热 3 次、有效 15 次。历史 0、1、15、1,000 条覆盖首页、末页、越界和撤权。15 条及千条首屏刷新 SQL 均为 32 → 16，逻辑块中位数 181 → 139、230 → 166，端到端 p50 为 57.23 → 37.26 ms、57.97 → 37.14 ms。千条首页历史读取 166 → 124 块。计划与待处理共用计数查询另做 12 组交错对照，返回结果与逻辑块中位数均一致。
- esbuild + Node 执行旧、新详情控制器及共享客户端。含执行的刷新 4 → 3 次，真实 HTTP 链路 G → W 5 → 3 次。16 组旧请求迟到后发起后续读取的组数 16 → 0。自动选择统一由控制器完成，保留手动选择、分页联动和独立重试。自动回归覆盖工作区隐藏与对话流终态，S-06、B-06 真浏览器场景仍待人工执行。
- 证据为 agent-loop-performance.042-{before,after,shared,ui}.jsonl，含脱敏逐轮数据和执行计划。Ruff、后端改动文件 mypy 与前端 tsc --noEmit 通过。
- 2026-12-27T00:57:31.306Z FAIL commands=0/1 executed=1 deduped=0 elapsed=44610ms tests=efd94eedc20f head=4664226f6542 dirty=1 tests-changed
  - loop-042 FAIL exit=2
- 首轮声明回归中，9 例拒绝路径的测试尝试替换未进入 lifespan 时不存在的设置客户端。已改为显式注入调用即失败的端口，继续核验零设置读取和零历史读取。
- 2026-12-27T00:59:28.091Z PASS commands=1/1 executed=1 deduped=0 elapsed=42026ms tests=efd94eedc20f head=4664226f6542 dirty=1 tests-changed
  - loop-042 PASS exit=0
- 复跑声明回归收集并执行 173 项，全部通过，0 跳过。有序分页记录的执行计划中未见临时写块。

## TASK-043: 将任务产物授权与版本校验收口到一次解析

- **Status**: done
- **Depends**: TASK-042
- **Source**: agent-loop-performance.backend.design.md#3312-任务中心--feat-14, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#32-任务中心
- **Scenarios**: S-06, B-06
- **Spec-Refs**: im/harness-im#RULE-006, auth/harness-auth#RULE-auth-003, persistence/harness-data#RULE-001, test/harness-test#RULE-test-001
- **Paths**: tests/agent_worker/test_scheduled_v2_read_api.py, tests/gateway/test_scheduled_v2_surface_contract.py, tests/agent_runtime/test_attachment_task_owner.py, tests/agent_runtime/test_scheduled_v2_artifact_retention.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/im-gateway/src/muad_im_gateway/application/worker_client.py, apps/agent-worker/src/muad_agent_worker/api/deps.py, packages/api-kit/src/muad_api/security.py, apps/im-gateway/src/muad_im_gateway/application/task_center.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/agent-runtime/src/muad_agent_runtime/api/artifacts.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/task_artifacts.py, tests/gateway/test_scheduled_v2_artifact_download.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-043",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_scheduled_v2_read_api.py::test_gateway_schedule_reads_require_valid_actor_and_grants",
      "tests/gateway/test_scheduled_v2_surface_contract.py",
      "tests/agent_runtime/test_attachment_task_owner.py",
      "tests/agent_runtime/test_scheduled_v2_artifact_retention.py",
      "tests/gateway/test_scheduled_v2_artifact_download.py",
      "tests/agent_runtime/test_scheduled_v2_task_artifacts.py",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-14 · API-12。由 G 传受信用户及助手集合给 R，在 resolve_task_artifact_version 原产物与执行归属校验中验证授权。按原类型、删除状态、版本和摘要定位确切对象。

- **Invariants / Failure cases**　INV-16，RISK-05。§3.7 任务中心请求与下载。先核主体和可见性，缺失、他人或越权 404。可见但版本或摘要冲突 409。全部拒绝分支不得打开文件或泄露存在性。
- **Verification**　TC-17，对应 S-06、B-06。覆盖 0/1/8 个助手、混合授权、最后一个助手命中、任意版本均未授权、已删除、跨租户、版本或摘要错误与指定旧版。核对返回字节、错误码及文件打开次数。
- **Non-goals / Compatibility**　禁止逐助手探测或改取最新版，不改变公开下载参数，不放宽对执行归属的校验。

### Checklist

- [x] 空授权零次、其余至多一次 Runtime 请求，单次成功只打开指定对象。
- [x] 核对前端错误反馈和切换身份后的下载结果隔离，比较单助手与多助手的调用及 PG 成本。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T01:01:29.887Z] started tests=62b178275937

### Verification

- 2026-12-27 以 042/047 集成树冻结旧实现，真实本地 Gateway → Runtime 双 HTTP、克隆 PostgreSQL 15 和同一临时卷，注入受信身份，两个不可变版本。旧、新、新、旧各一次，6 组每轮预热 1 次另测 15 次。每侧 180 个操作的状态、旧版 8192 字节及拒绝时零次路径解析均符合预期。数据见本目录 043-{base1,live1,live2,base2}.jsonl，rep=0 为预热。
- 最后一个助手命中，内部请求 8 → 1，业务 SQL 16 → 1，PG 逻辑块中位 32 → 4，耗时 P50/P95 从 42.94/49.12 降至 7.87/12.86 ms。单助手 1 → 1 次，SQL 2 → 1，块 4 → 4，P50/P95 从 11.45/14.30 降至 9.82/12.21 ms。空授权零请求。撤权与摘要错误同时出现 404，当前授权摘要错误 409，跨用户 404。成功时 Runtime 核实文件、Gateway 读取同一版本，拒绝无路径解析。
- 复用 API 公共包的授权范围编解码，工具单助手、Worker 主体门控和文件下载分别保留自身边界。追加跨用户、执行与产物助手错绑、内部类型、软删、空或重复范围回归。原 UI 回归覆盖下载错误与换身份。S-06、B-06 人工验收单列。8 个后端源文件 mypy 通过。
- 2026-12-27T01:04:36.648Z PASS commands=1/1 executed=1 deduped=0 elapsed=24057ms tests=bf7a91f6bd5d head=c51b7bd40b79 dirty=1 tests-changed
  - loop-043 PASS exit=0
## TASK-044: 统一会话选择并在详情与历史读取中完成授权裁决

- **Status**: done
- **Depends**: TASK-043
- **Source**: agent-loop-performance.backend.design.md#3313-会话详情与历史--feat-15, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#33-上传与历史
- **Scenarios**: S-07
- **Spec-Refs**: im/harness-im#RULE-im-005, im/harness-im#RULE-im-006, im/harness-im#RULE-019, auth/harness-auth#RULE-auth-003, frontend/harness-frontend#RULE-005, test/harness-test#RULE-test-001, frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-004
- **Paths**: tests/gateway/fakes.py, tests/gateway/test_capacity_webchat_artifact_download.py, tests/gateway/test_capacity_webchat_upload_gateway.py, tests/agent_runtime/test_capacity_webchat_run_controls.py, tests/agent_runtime/test_capacity_webchat_activity_read.py, tests/agent_runtime/test_scheduled_v2_draft_events.py, tests/agent_runtime/test_conversation_capacity.py, tests/agent_runtime/test_capacity_webchat_public_projection.py, tests/frontend/test_capacity_webchat_chat_route.py, packages/api-kit/src/muad_api/security.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_conversations.py, apps/im-gateway/src/muad_im_gateway/application/webchat_service.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/agent-runtime/src/muad_agent_runtime/api/webchat_history.py, apps/agent-runtime/src/muad_agent_runtime/application/webchat_history.py, apps/console-platform/frontend/src/modules/webchat/ChatPage.tsx, apps/console-platform/frontend/src/modules/webchat/conversationState.ts, apps/console-platform/frontend/src/modules/webchat/services/webchatApi.ts, tests/gateway/test_capacity_webchat_webchat_resource_api.py, tests/agent_runtime/test_capacity_webchat_conversation_scope.py, tests/agent_runtime/test_capacity_webchat_history_queries.py, tests/agent_runtime/test_msswweb_cross_entry_conversation.py, tests/agent_runtime/test_capacity_webchat_conversation_delete.py, tests/frontend/test_capacity_webchat_conversation_state.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_capacity_webchat_frontend_wiring.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-044",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/gateway/test_capacity_webchat_artifact_download.py",
      "tests/gateway/test_capacity_webchat_upload_gateway.py",
      "tests/agent_runtime/test_capacity_webchat_run_controls.py::test_b256_cancelled_waiting_run_closes_the_confirmation",
      "tests/agent_runtime/test_capacity_webchat_activity_read.py::test_b03_event_tailing_and_history_pagination_do_not_skip",
      "tests/agent_runtime/test_scheduled_v2_draft_events.py",
      "tests/agent_runtime/test_conversation_capacity.py",
      "tests/agent_runtime/test_capacity_webchat_public_projection.py",
      "tests/frontend/test_capacity_webchat_chat_route.py",
      "tests/gateway/test_capacity_webchat_webchat_resource_api.py",
      "tests/agent_runtime/test_capacity_webchat_conversation_scope.py",
      "tests/agent_runtime/test_capacity_webchat_history_queries.py",
      "tests/agent_runtime/test_msswweb_cross_entry_conversation.py",
      "tests/agent_runtime/test_capacity_webchat_conversation_delete.py",
      "tests/frontend/test_capacity_webchat_conversation_state.py",
      "tests/frontend/test_capacity_webchat_message_history_ui.py",
      "tests/frontend/test_capacity_webchat_frontend_wiring.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-15 · API-13。入口解析保留身份与 URL 校验，详情和首屏历史统一由 conversationState.select 发起，去掉 ChatPage 初始化时的重复详情读取。G 在详情与消息请求中传受信用户和授权集合，R 利用原会话行核实本人、可见渠道、删除状态及助手授权，从行内取得原入口。保留原历史组装与分页水位。

- **Invariants / Failure cases**　INV-17，RISK-05。§3.7 详情和历史返回。本人撤权 403，他人、已删除或不可见渠道 404。空授权仍需区分。保持跨 Web 入口共享、企微隔离、保留期和本人删除规则。
- **Verification**　TC-18，对应 S-07。按实际页面装配分别核对深链直达、刷新、侧栏选择和独立终态刷新。深链基线另计重复详情，先记录原往返。正常成功选择浏览器详情、首屏历史各一次，G 到 R 合计两次。取消保留原列表刷新。覆盖同用户撤权、另一用户、跨租户、删除、历史翻页新消息、旧响应和完成消息去重。
- **Non-goals / Compatibility**　不移除其他调用所需的 scope，不引入跨请求授权缓存，不通过换入口重试。

### Checklist

- [x] 用公开结果、错误码及内部调用数替换要求重复 scope 的断言，拒绝时不读正文。
- [x] 核对完整可见消息序列、冻结水位、终态与滚动位置。比较一次选中操作的全链路成本。
- [x] 延迟 open、详情或历史期间换身份、入口或选择。每次返回须核对原代次，过期不得继续请求、更新 URL 或覆盖当前页。无会话零详情和历史，详情被拒时只查一次且零历史。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T01:04:53.075Z] started tests=7e84f93854a6

### Verification

- 冻结 043 后的 Gateway、Runtime 和授权包。真实双 HTTP 端点、独立 PG 15 克隆、真实来源账号与 31 条事件，注入已核身份和固定的设置快照。旧/初版/初版/旧各 1 轮，随后复核最终查询两轮，每轮 6 组预热各 1 次后测 12 次。044-{base1,live1,live2,base2,v21,v22}.jsonl 含预热 rep=0。这里重放深链的实际请求顺序，浏览器装配另在 048 核实。
- 深链内部请求 6 → 2，SQL 14 → 7，块中位 30 → 14，P50/P95 43.95/49.82 → 25.64/28.30 ms。按一次正常选中，4 → 2，9 → 7，20 → 14，34.46/39.95 → 25.42/27.84 ms。已删除或他人与撤权区分，先验证真实 Web 来源。企微拒绝 6 → 3 块。他人 1 → 1。本人空授权或撤权原先直接 403，现先核来源以防泄露渠道，2 → 4 → 3 块，撤权 P50 9.72 → 11.11 ms，未满足逐场景零回退。拒绝均无正文查询。
- 页面解析只保留可信入口和 URL，侧栏与路由共用选择，入口、详情、首屏历史分别延迟再切换身份、入口和选择。沿用原冻结水位、去重、滚动锚点、独立终态刷新和删除。新增装配回归。后端 6 个源文件 mypy、前端 tsc --noEmit 通过。
- 2026-12-27T01:14:18.599Z FAIL commands=0/1 executed=1 deduped=0 elapsed=41621ms tests=80ae7307dc20 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-044 FAIL exit=2

- 首轮 154 项中 16 项失败。13 项由 WebChat 的 Console 测试服务误把禁用账号放进启用快照，触发 046 的整轮拒绝。三套同形桩改为复用启用范围投影，补跑另两套。余下三项分别修正冻结分页第二页的授权参数、新会话记录时点及已拆出的输入区加载断言。保留生产快照的严格校验。
- 2026-12-27T01:16:20.778Z PASS commands=1/1 executed=1 deduped=0 elapsed=57353ms tests=e6bf722f46b1 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-044 PASS exit=0
## TASK-045: 让流式与受理请求遵守分池预算并校准归因

- **Status**: done
- **Depends**: TASK-005, TASK-031, TASK-044
- **Source**: agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#337-入站重试与停止--feat-09, agent-loop-performance.backend.design.md#336-先修正计量并剖析-cpu--feat-05
- **Scenarios**: B-07, E-05
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-006, test/harness-test#RULE-002, test/harness-test#RULE-test-001, im/harness-im#RULE-017, logging/harness-log#RULE-log-001
- **Paths**: build/nginx-build/nginx.conf, tests/architecture/test_k8s_deploy_manifests.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/infrastructure/http_clients.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, apps/im-gateway/src/muad_im_gateway/metrics.py, tests/gateway/test_runtime_client.py, tests/gateway/test_capacity_webchat_gateway_wiring.py, tests/gateway/test_capacity_webchat_gateway_sse.py, tests/gateway/test_capacity_webchat_gateway_admission.py, tests/gateway/test_inbound.py, tests/gateway/test_inbound_stream_binding.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-045",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_k8s_deploy_manifests.py",
      "tests/gateway/test_runtime_client.py",
      "tests/gateway/test_capacity_webchat_gateway_wiring.py",
      "tests/gateway/test_capacity_webchat_gateway_sse.py",
      "tests/gateway/test_capacity_webchat_gateway_admission.py",
      "tests/gateway/test_inbound.py",
      "tests/gateway/test_inbound_stream_binding.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-16、FEAT-09 · API-14、API-07。沿用 005 的分池采集和 031 的受理裁决，核对 RuntimeClient 的 create_run、open_events、open_event_stream 和 submit_run。前三条读取事件流，submit_run 读取空 202 和受理头。连接、等池与读写沿用现有 stream 客户端预算，错误按实际池与阶段归因。原入口在回收空闲上游连接时实测出现 502。复核 Nginx 与实际服务端保活窗口，确保上游空闲连接先在代理端退池，保留短间隔复用。

- **Invariants / Failure cases**　INV-18，RISK-06。§3.7「池等待、快照替换和 Webhook 发送」「受理头与首帧」。首个受理响应与持续心跳分别验证，超时、取消和断线只清理本请求资源，不影响其他流与外发请求。
- **Verification**　TC-19、TC-12，对应 B-07、E-05。捕获四条请求实际生效的超时配置，测试池饱和、首包慢、正常心跳、停止心跳、受理拒绝和取消。核对关闭、归还次数和 stream 标签。
- **Non-goals / Compatibility**　不统一缩短读取期限，不扩大连接池，不改变受理和重连语义。

### Checklist

- [x] 对照正常与过载的首字、错误率、等池分位数和连接峰值，确保外发未被挤占。
- [x] 核对同源串行与弱引用锁回收沿用 TASK-032，不增加第二套锁表。
- [x] 独立占用真实 stream、egress 池，验证等待成功、等池超时、下游首包慢分别归因。对照 005 采样边界，不能用首帧耗时替代等池。复跑 031 的受理头后断流、POST 结果未知场景，核对同一 Run、原消息预算及零误报。

- [x] 通过独立 HTTP 实验核对短间隔和空闲关闭临界点的 POST 次数、502 与真实接收数，入站禁止自动重投。记录原入口与修正入口的配置摘要，按构建分别部署。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T01:16:26.335Z] started tests=8d7da6f44467

### Verification

- 2026-12-27 本地 Uvicorn 实际 TCP，两个单连接池，旧、新、新、旧各 1 轮，12 组各 1 预热和 12 次正式请求。045-{base1,live1,live2,base2}.jsonl 中 rep=0 为预热，分配时间按单轮累计桶统计。每池峰值 1，结束时均归零。正常快流耗时 P50/P95 从 3.22/4.00 降至 3.02/3.67 ms，心跳 24/24 成功，P95 110.08 → 110.24 ms。15 ms 占用时均可成功，stream 总耗时 P95 21.23 → 25.02 ms，等池 P95 桶上界 20 ms。小幅回退保留。
- 等池 40 ms、读 50 ms 的校准预算下，旧版覆盖 stream 超时，等待占用 75 ms 仍返回成功，迟到头与停止心跳也未超时。新版各 24/24 在正确阶段拒绝，等池归 PoolTimeout，迟到头与断心跳归 ReadTimeout。两侧各池占满时另一池 24/24 成功。沿用 005 采样和 032 弱引用路由锁。修正临时脚本对 032 之后分片租约注入的调用，真实 HTTP + 隔离 Redis 复跑 031 的失头、坏头、已受理无首帧、断流、明确拒绝均符合预期。见 045-wire.jsonl。
- 历史 AB-4、AB2-2、AB2-4 的 502 均发生在 Nginx 等待 Gateway 上游响应头，Gateway 无重启，Console 没有同期错误。原版与 4 秒上游空闲退池在原 Nginx/Uvicorn 版本独立复现，045-idle-v2/v3 每配置各 576 次，502 分别 58 → 0、54 → 0，目标接收 518 → 576、522 → 576。v2 连接标记误读，v3 另核短间隔均复用 64/64。不能由合成实验推定每次现场失败均同源。两个入口池在 Uvicorn 默认关闭前退池，代理不自动重投，配置摘要随 048 构建记录。保留双 Console。
- 2026-12-27T01:21:47.504Z PASS commands=1/1 executed=1 deduped=0 elapsed=68948ms tests=8d7da6f44467 head=c51b7bd40b79 dirty=1
  - loop-045 PASS exit=0
## TASK-046: 在一致快照下读取机器人配置，跳过版本未变的后续页

- **Status**: done
- **Depends**: TASK-039
- **Source**: agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: B-07
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-002, auth/harness-auth#RULE-005, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/console_client.py, tests/im_connector/test_runtime_inbound.py, tests/gateway/test_wecom_adapter.py, tests/gateway/test_capacity_webchat_webchat_adapter.py, packages/im-core/src/muad_im_core/snapshot.py, apps/console-platform/backend/src/muad_console_platform/application/channel_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/bot_account_repository.py, apps/console-platform/backend/src/muad_console_platform/api/internal_channel.py, tests/gateway/test_bot_snapshot.py, tests/im_connector/test_outbound_runner_snapshot.py, tests/console_channel/test_channel_bots_api.py, tests/gateway/test_readyz.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-046",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/im_connector/test_runtime_inbound.py::test_snapshot_cannot_reacquire_during_old_connection_cleanup",
      "tests/im_connector/test_runtime_inbound.py::test_apply_loop_recovers_selected_bots_before_applying_snapshot",
      "tests/gateway/test_wecom_adapter.py::test_snapshot_revision_change_refreshes_adapter",
      "tests/gateway/test_capacity_webchat_webchat_adapter.py::test_b247_snapshot_dispatch_by_channel_never_touches_wecom_secret_path",
      "tests/gateway/test_bot_snapshot.py",
      "tests/im_connector/test_outbound_runner_snapshot.py",
      "tests/console_channel/test_channel_bots_api.py",
      "tests/gateway/test_readyz.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-16 · API-14。Console 在同一数据库快照内获取每次响应的摘要、总数与当前页，复用 enabled_snapshot_digest 的渠道范围和筛选条件。im-core 共享快照先验证首页。仅已成功应用且租户、渠道、凭据可见范围、版本与总数均一致时停在首页。启动已成功时跳过立即重复刷新。

- **Invariants / Failure cases**　INV-18，RISK-06。§3.7 池等待、快照替换和 Webhook 发送。首次失败仍及时重试。变化后完整核对所有页再原子替换。应用回调失败不推进版本。错误页、页间版本变化或不完整集合不得替换有效快照。
- **Verification**　TC-19，对应 B-07。分别在 G 和 Connector 验证空集合、单页、多页、首读失败、未变化、同总数换内容、凭据轮换和坏页后恢复。检查调用次数与实际生效路由。
- **Non-goals / Compatibility**　沿用 Console 摘要和既有周期，不引入版本服务、额外缓存或明文凭据日志。

### Checklist

- [x] 核对正常启动只取一轮，稳定多页后每轮仅首页，对照 Console 查询及逻辑块。
- [x] 覆盖作用域切换和错误恢复，不能将旧作用域的配置交给新主体。
- [x] 双连接在摘要与页读取之间轮换凭据或更新路由，整页数据与版本须一致。另在跨页期间变更非首页记录，混合版本整轮丢弃，下次完整应用。用脱敏版本核对实际路由，不记录凭据。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T00:15:12.401Z] started tests=93ea000d16fb

### Verification

- [原始 240 次刷新](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.046-page.jsonl) 按对照、候选、候选、对照顺序，分别用空集合、单机器人和 81 个机器人，含凭据和不含凭据各一组。独立 PG15 克隆上用真实 ChannelService 与共享缓存，逐次核对所有生效路由和凭据，未计网络及外部 SDK。分组排除预热。稳定五页刷新每次请求 5→1，SQL 10→1，平均块 45→5，P50 11.94→1.71 ms。非首页凭据轮换时均读五页，SQL 10→5，块 45→25，P50 11.99→6.45 ms。稳定空、单页 SQL 2→1，块 2→1、4→2，P50 2.61→1.52、2.67→1.51 ms。
- 两种 SQL 只复用结构，租户、凭据可见性和渠道等值按请求绑定。空渠道显式传空，不与管理口径省略渠道合并。缓存作用域在构造时固定。每个响应一条语句，摘要、总数与有序页同一快照，未授权明文不离开 PG。无新版本服务。
- 2026-12-27T00:19:53.485Z PASS commands=1/1 executed=1 deduped=0 elapsed=22335ms tests=5bfe36ceac52 head=21944380e88f dirty=1 tests-changed
  - loop-046 PASS exit=0

- task finish 51/51 通过，0 跳过。含双连接轮换凭据、真实 Console HTTP、首轮成功等待与失败立即重试、同版本不同凭据范围、错页、重复账户与路由、混合版本、回调失败、Connector 租约和实际适配器应用。扩充适配器测试导致 tests_changed，Ruff、5 文件 mypy、变更函数长度、差异检查通过。
- [真实跨页漂移](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.046-drift.jsonl) 两个角色分别用 41 个机器人，首页读取后另一连接提交尾页路由和凭据变化。当轮在第二页发现版本不同，继续沿用原路由。下一轮 3 页一起应用，稳定后只取首页。没有外部企微 SDK 实网或人工验收。

## TASK-047: 按声明渠道管理入站消费与 Webhook 连接生命周期

- **Status**: done
- **Depends**: TASK-046
- **Source**: agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: B-07
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-002, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/gateway/test_delivery_stream.py, apps/im-gateway/src/muad_im_gateway/main.py, apps/im-gateway/src/muad_im_gateway/channels/webhook.py, apps/im-gateway/src/muad_im_gateway/channels/registry.py, tests/gateway/test_webhook_channel.py, tests/gateway/test_channel_registry.py, tests/gateway/test_readyz.py, tests/gateway/test_capacity_webchat_gateway_wiring.py, tests/architecture/test_im_gateway_boundaries.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-047",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/gateway/test_delivery_stream.py::test_non_local_adapter_uses_the_stream",
      "tests/gateway/test_webhook_channel.py",
      "tests/gateway/test_channel_registry.py",
      "tests/gateway/test_readyz.py",
      "tests/gateway/test_capacity_webchat_gateway_wiring.py",
      "tests/architecture/test_im_gateway_boundaries.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-16 · API-14。在原装配根按远程渠道或 Webhook 声明决定是否启动入站消费。Webhook 适配器复用现有生命周期管理 HTTP 客户端，身份、目标和请求数据每次独立。

- **Invariants / Failure cases**　INV-18，RISK-06。§3.7 池等待、快照替换和 Webhook 发送。纯 WebChat 继续鉴权、会话、通知和健康检查。配置了渠道但机器人暂为空仍消费。启动失败、在途取消和停机及时释放资源。
- **Verification**　TC-19，对应 B-07。验证纯 WebChat、空机器人、启用远程渠道、仅 Webhook 和组合配置。对照多次请求的连接复用、不同目标凭据隔离、异常响应与停机关闭次数。
- **Non-goals / Compatibility**　不以机器人数量判断部署角色，不关闭 WebChat 依赖的 Redis，不给结果未知的 Webhook 增加自动重发。

### Checklist

- [x] 比较无流量时的入站读取、Redis、CPU 与连接。验证启用时普通和停止分片均正常。
- [x] 用隔离 HTTP 接收端核对连接复用、无跨请求鉴权或 Cookie 泄露及真实送达。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T00:41:42.742Z] started tests=225b8560c095

### Verification

- 复用网关已有的渠道声明判定，纯 WebChat 不启动入站消费，不释放从未领取的分片。Redis 鉴权、通知、配置快照与健康检查原样运行。每个有回调地址的适配器独占生命周期客户端，拒绝响应 Cookie，不重试结果未知的发送。回调身份由当次路由指定。
- [空闲与真实回调](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.047-roles.jsonl) 用原、改、改、原顺序，每种角色每版独立 Redis 6.2.20，空机器人，真实 Gateway、HTTP 和会话，Console 与收件服务为本机替身。每版 6 个 4 秒窗，剔除观测命令，进程 CPU 含本地驱动。纯 WebChat 读流 40→0，Redis 约 6→0 命令/秒，连接 10→3，CPU 每秒 2.78→1.73 ms。远程声明读流 40→40，连接 10→10，CPU 每秒 2.77→2.74 ms。停机后无残余连接。每版两轮各 24 次回调全部送达，每轮 24→1 条连接，发送中位 4.65→1.13 ms，含启停每轮 139/141→48/50 ms。
- [双 Gateway 复跑](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.032-C3.jsonl) 用 032 相同驱动和真实 Redis，Runtime 与渠道用受控替身。4/32 分片释放前处理停止 96/96、32/32，P95 6.06、3.13 ms。同源抢跑 0/12，其他来源 12/12 继续，待确认全排空。普通 480×4 为 1,267.6/s，仍低于 032 原版 1,291/s，含脚本内部 14.3 命令/条和空闲 8.2 命令/秒仍高于原版 9.1、2.2。[额外对照](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.047-redis.md) 与[计数](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.047-redis.jsonl)保留，未采纳不足以证明净收益的两个备选写法，不能用纯 WebChat 的降幅抵销。
- 2026-12-27T00:48:42.026Z FAIL commands=0/1 executed=1 deduped=0 elapsed=26170ms tests=d92192172257 head=4664226f6542 dirty=1 tests-changed
  - loop-047 FAIL exit=2

- 首次 finish 有两处失败。回调经本机代理时服务端见到的是代理的新端口，隔离复现实验中携带和不携带授权的两组都发生。测试对本地回环直连，两个认证场景均核查 TCP 来源端口和请求头，保留生产代理配置。旧装配桩无视无凭据请求，把渠道凭据交给网关，046 的有效性检查正确丢弃整批。改由桩断言查询参数并按真实接口剔除凭据，新增核对轮换版本确已应用且无凭据。
- 2026-12-27T00:50:20.025Z PASS commands=1/1 executed=1 deduped=0 elapsed=24572ms tests=d92192172257 head=4664226f6542 dirty=1 tests-changed
  - loop-047 PASS exit=0

- 第二次 finish 57 项全过、无跳过。含实际生命周期四种渠道组合、空机器人、鉴权、通知、健康、投递流、启动失败、取消、停机、503 与断链。变更 Python 文件 Ruff、两个生产文件 mypy、改动函数行数检查通过。未使用真实外部渠道。

## TASK-048: 对照三组构建并核验完整链路与发布条件

- **Status**: done
- **Depends**: TASK-045, TASK-047
- **Source**: agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#38-自动验证, agent-loop-performance.backend.design.md#41-生产副本和预检, agent-loop-performance.backend.design.md#42-性能对照与判定, agent-loop-performance.backend.design.md#43-发布监控与回退, agent-loop-performance.backend.design.md#5-风险与依赖, agent-loop-performance.frontend.design.md#4-验证与风险
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, S-06, S-07, E-01, E-02, E-03, E-04, E-05, E-06, E-07, B-01, B-02, B-03, B-04, B-05, B-06, B-07
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-014, im/harness-im#RULE-015, im/harness-im#RULE-017, im/harness-im#RULE-006, auth/harness-auth#RULE-auth-003, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/gateway/test_capacity_webchat_gateway_sse.py, tests/acceptance/msswweb/conftest.py, docs/operations/bff-agent-integration.md, tests/acceptance/msswweb/test_platform_config_isolation.py, tests/acceptance/msswweb/test_identity_api.py, tests/acceptance/msswweb/test_full_conversation.py, tests/acceptance/msswweb/test_cross_user_isolation.py, tests/acceptance/msswweb/test_conversation_boundaries.py, tests/acceptance/msswweb/test_auth_surface.py, tests/agent_runtime/test_webchat_channel_types_allowlist.py, tests/agent_runtime/test_msswweb_cross_entry_conversation.py, tests/gateway/test_msswweb_cached_resolution.py, tests/gateway/test_msswweb_chat_auth.py, tests/gateway/test_msswweb_surface.py, tests/capacity/loop_comparison.py, tests/capacity/driver.py, tests/capacity/metrics.py, tests/capacity/report.py, scripts/capacity/loadgen.py, scripts/capacity/PLAYBOOK.md, scripts/capacity/REPORTING.md, tests/capacity/test_capacity_webchat_load_driver.py, tests/capacity/test_capacity_webchat_capacity_report.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_http_probes.py, tests/capacity/test_capacity_tooling.py, tests/architecture/test_capacity_webchat_live_topology.py, tests/agent_worker/test_scheduled_task_hardening_gate.py, .code-flow/tasks/2026-12-26/agent-loop-performance/agent-loop-performance.048-review.md, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-worker/src/muad_agent_worker/application/agentic/async_results.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/console-platform/frontend/src/modules/webchat/ChatPage.tsx, apps/console-platform/frontend/src/modules/webchat/hooks/useNotifications.ts, apps/console-platform/frontend/src/modules/webchat/task-center/PendingPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/pendingState.ts, apps/im-connector/src/muad_im_connector/runtime.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/inbound_ownership.py, apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/application/webchat_uploads.py, build/INTRANET-K8S-DEPLOY.md, build/helm-build/muad-console-platform/templates/console-platform.yaml, deploy/k8s/base/console-platform.yaml, packages/agent-core/src/muad_agent_core/agent/recovery.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/model/attempt_recovery.py, packages/agent-core/src/muad_agent_core/model/attempts.py, packages/artifact-store/src/muad_artifact_store/webchat_staging.py, packages/im-core/src/muad_im_core/inbound_batch.py, packages/im-core/src/muad_im_core/inbound_batch_journal.py, scripts/capacity/README.md, scripts/capacity/chunk_bench.py, scripts/capacity/smoke_report.py, scripts/check_agent_capacity_deployment.py, tests/agent_core/test_model_attempts.py, tests/agent_core/test_runner.py, tests/agent_runtime/test_capacity_webchat_retention.py, tests/agent_runtime/test_capacity_webchat_runtime_wiring.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/agent_runtime/test_capacity_webchat_upload_staging.py, tests/agent_runtime/test_clock_and_checkpoint_folding.py, tests/agent_runtime/test_context_summary.py, tests/agent_runtime/test_event_group_boundaries.py, tests/agent_worker/test_agentic_skill_argv.py, tests/agent_worker/test_scheduled_v2_agentic_summary.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_task_event_group_boundaries.py, tests/architecture/test_capacity_webchat_console_gateway_deploy.py, tests/architecture/test_capacity_webchat_deployment_preflight.py, tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py, tests/architecture/test_capacity_webchat_runtime_worker_deploy.py, tests/architecture/test_multi_worker_state.py, tests/capacity/test_capacity_chunk_bench.py, tests/frontend/test_capacity_webchat_activity_ui.py, tests/frontend/test_capacity_webchat_frontend_wiring.py, tests/frontend/test_capacity_webchat_notification_stream.py, tests/frontend/test_scheduled_v2_pending_ui.py, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/gateway/fakes.py, tests/gateway/test_capacity_webchat_upload_gateway.py, tests/gateway/test_execution_progress.py, tests/gateway/test_inbound.py, tests/gateway/test_inbound_concurrency.py, tests/gateway/test_inbound_dedupe_integration.py, tests/gateway/test_inbound_order.py, tests/gateway/test_inbound_stream_binding.py, tests/gateway/test_inbound_stream_retention.py, tests/gateway/test_message_metrics.py, tests/gateway/test_runtime_client.py, tests/gateway/test_waiting_resume.py, tests/im_connector/test_inbound_capacity.py, tests/im_connector/test_runtime_inbound.py, tests/im_connector/test_runtime_media.py, tests/im_core/test_inbound_batch.py, tests/im_core/test_inbound_batch_redis.py, tests/im_core/test_inbound_publisher.py, .code-flow/tasks/2026-12-26/codebase-simplification/codebase-simplification.048-attribution-probe.json.gz, .code-flow/tasks/2026-12-26/codebase-simplification/codebase-simplification.048-attribution-replay.json.gz, .code-flow/tasks/2026-12-26/codebase-simplification/codebase-simplification.048-attribution-scripts.md, .code-flow/tasks/2026-12-26/codebase-simplification/codebase-simplification.048-attribution.md, packages/im-core/src/muad_im_core/ingress.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-048-msswweb",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/acceptance/msswweb/test_platform_config_isolation.py",
      "tests/acceptance/msswweb/test_identity_api.py",
      "tests/acceptance/msswweb/test_full_conversation.py",
      "tests/acceptance/msswweb/test_cross_user_isolation.py",
      "tests/acceptance/msswweb/test_conversation_boundaries.py",
      "tests/acceptance/msswweb/test_auth_surface.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "loop-048",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
      "tests/gateway/test_capacity_webchat_gateway_sse.py::test_b261_snapshot_parts_share_identity_and_only_complete_groups_apply",
      "tests/gateway/test_capacity_webchat_gateway_sse.py::test_b261_legal_cursor_resumes_by_after_seq_and_last_event_id",
      "tests/gateway/test_capacity_webchat_gateway_sse.py::test_completed_message_is_projected_as_a_history_shaped_assistant_message",
      "tests/agent_runtime/test_webchat_channel_types_allowlist.py",
      "tests/agent_runtime/test_msswweb_cross_entry_conversation.py",
      "tests/gateway/test_msswweb_cached_resolution.py",
      "tests/gateway/test_msswweb_chat_auth.py",
      "tests/gateway/test_msswweb_surface.py",
      "tests/capacity/test_capacity_webchat_load_driver.py",
      "tests/capacity/test_capacity_webchat_capacity_report.py",
      "tests/capacity/test_capacity_webchat_baseline.py",
      "tests/capacity/test_capacity_webchat_http_probes.py",
      "tests/capacity/test_capacity_tooling.py",
      "tests/architecture/test_capacity_webchat_live_topology.py",
      "tests/agent_worker/test_scheduled_task_hardening_gate.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "review-im",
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
      "tests/gateway/test_capacity_webchat_upload_gateway.py",
      "tests/gateway/test_execution_progress.py",
      "tests/gateway/test_inbound.py",
      "tests/gateway/test_inbound_concurrency.py",
      "tests/gateway/test_inbound_dedupe_integration.py",
      "tests/gateway/test_inbound_order.py",
      "tests/gateway/test_inbound_stream_binding.py",
      "tests/gateway/test_inbound_stream_retention.py",
      "tests/gateway/test_message_metrics.py",
      "tests/gateway/test_runtime_client.py",
      "tests/gateway/test_waiting_resume.py",
      "tests/im_connector/test_inbound_capacity.py",
      "tests/im_connector/test_runtime_inbound.py",
      "tests/im_connector/test_runtime_media.py",
      "tests/im_core/test_inbound_batch.py",
      "tests/im_core/test_inbound_batch_redis.py",
      "tests/im_core/test_inbound_publisher.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "review-recovery",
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
      "tests/agent_core/test_model_attempts.py",
      "tests/agent_core/test_runner.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_wiring.py",
      "tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py",
      "tests/agent_runtime/test_capacity_webchat_upload_staging.py",
      "tests/agent_runtime/test_clock_and_checkpoint_folding.py",
      "tests/agent_runtime/test_context_summary.py",
      "tests/agent_runtime/test_event_group_boundaries.py",
      "tests/agent_worker/test_agentic_skill_argv.py",
      "tests/agent_worker/test_scheduled_v2_agentic_summary.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_task_event_group_boundaries.py",
      "tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "review-console",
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
      "tests/architecture/test_capacity_webchat_console_gateway_deploy.py",
      "tests/architecture/test_capacity_webchat_deployment_preflight.py",
      "tests/architecture/test_capacity_webchat_runtime_worker_deploy.py",
      "tests/architecture/test_multi_worker_state.py",
      "tests/capacity/test_capacity_chunk_bench.py",
      "tests/frontend/test_capacity_webchat_activity_ui.py",
      "tests/frontend/test_capacity_webchat_frontend_wiring.py",
      "tests/frontend/test_capacity_webchat_notification_stream.py",
      "tests/frontend/test_scheduled_v2_pending_ui.py",
      "tests/frontend/test_scheduled_v2_task_center_ui.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "review-typecheck",
    "argv": [
      "npm",
      "--prefix",
      "apps/console-platform/frontend",
      "run",
      "typecheck"
    ],
    "timeout": 180,
    "parallel": false
  }
]
```

### Description

FEAT-01 至 FEAT-16 · API-01 至 API-14 · NFR-01 至 NFR-06。复用 005 固定的 A、030 冻结的 B 与完整候选 C，锁定采集器和输入，按 §4.1–4.3 复核 030 的 A/B 证据，在隔离等价集群分时交替实测 B/C、C/B 和 A/C、C/A。仅当两构建、环境、采集器、输入与判定口径的摘要均匹配且原始轮次证据完整时复用 A/B，否则按原矩阵交替重测 A/B、B/A。逐对、逐场景单独报告结果。

- **Invariants / Failure cases**　INV-01 至 INV-18，RISK-01 至 RISK-06。逐项回放 §3.7 的执行和入口故障，对照持久终态、收件、分项、身份、可见数据与页面状态。保留失败轮、超时、未处理输入和排空。证据不齐、方向不稳或任何场景回退均不得判通过。
- **Verification**　TC-01 至 TC-20，覆盖全部 21 个场景。声明测试必须拒绝旧证据错用、基线重复计功、缺构建、漏进程、漏停止、重复收件、单条变慢、漏算刷新和逻辑块不降。真实性能、故障与全部人工旅程另行执行。按同一有效工作量核算，原版漏处理另列正确性。
- **Non-goals / Compatibility**　不在生产压测或发布，不用阶段收益相互抵消。10 倍单列为挑战。模拟收件、声明测试与人工真实渠道验收分列。

### Checklist

- [x] 联合返修覆盖 4 项 P1、8 项 P2 和 3 项性能验收缺陷。新增真实 HTTP、Redis、PostgreSQL 故障测试及页面控制器并发回归。保留独立的仓外、人工和整版性能验收。参见[联合返修与复核](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.048-review.md)。

- [x] 对照外部接入指南核对 MSSWWEB 的 v1 路由和认证、幂等、断线续读、详情与历史水位、标读、跨用户拒绝及 Web 入口隔离。用本机签发的测试断言走真实服务，与仓外 BFF 联调分列。

- **未通过**　A/B 与 A/C 复核 030 的完整执行矩阵、两端成功吞吐提升与每次成功 PG 逻辑块下降、空闲后 8 条到期至完成 P95 下降，空闲和固定到达压力不升。
- **未通过**　B/C 与 A/C 复核长流满载停止开始处理 P95 下降，8 助手千条计划首页 15 条加徽标每次成功的下游 PG 逻辑块下降。核对单助手、已读 1/2/10 条、普通对话、慢卷、进度和资源回收。
- **未通过**　核对成功率和吞吐不降，错误率、分段与端到端 P50/P95/P99 不升。交叉核对采样边界、授权、回执、刷新、PG、Redis、CPU、内存、队列和真实 WebChat、企微记录。
- **未通过**　演练停写、排空、核实未知投递、停止分片切换、旧键过期与成组回退。异常时暂停放量，保留安全修复与原事实。人工结果逐项填入场景文档，缺项明确责任人与复跑条件。
- **部分验证**　重放双副本接管、错误受理分类、旧停止、跨命令换件、双窗口建流间隙、任务页误读、撤权回答、异常修订与并发换页。驱动不得把 ready 计作通知。核对深链请求、真实浏览器校准成本、分池成功等待与峰值。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-27T01:22:00.202Z] started tests=4409b8e1c1db
- [2026-12-27T10:17:07.989Z] reopen: 两次提交联合审查发现受理、续跑、压缩、清理、页面并发和性能核账缺陷，按原验收范围修复并增加故障回归；保留历史对照。

### Verification

- C 的业务包 SHA-256 为 `64c163b235ac4` 开头，A/B2/C 原始指纹存入 048-builds.json。入口切换后首次校验遇到旧 Pod 仍在退出，严格拓扑检查在第一条负载前中止。只补充就绪后等待旧副本实际退出，核实同一入口摘要和未开始采样，再从原有初始化库开始。负载、统计口径与已冻结镜像都未改。
- 独立 Chromium 版 A 和 C 各 11 轮共 55 个操作，保留第一轮预热。两侧 33 次有目标选中，浏览器详情 66 → 33 次，首屏历史均 33 次。空会话均 0 次。计划和徽标每次各 1 次。10 个热样本 P50 毫秒，空页 102.52 → 105.03，深链 208.68 → 206.95，刷新 208.08 → 208.41，侧栏 106.61 → 106.51，计划 212.22 → 111.02。自动校准不替代人工场景。

- 按 docs/operations/bff-agent-integration.md 核对 MSSWWEB。分别从 A、C 业务包提取指南中 14 项方法与路径，包含装饰器及签名的公开 handler 语法树、四个入口装配函数的语法树、十个公共契约/认证/流与辅助模块的字节摘要均一致，见同目录 048-contract-AC.json。两版均无 active_run.confirmation，已纠正指南 §4.7 与 §4.13 冲突的旧句及 §4.14 对 active_run.id 的叫法，保留说明修改前后摘要，未新增恢复接口。变更落在 Gateway 与 Runtime 之间的核属、授权集合与内部传输。外部断言通道仍按 /api/v1/msswweb 挂载，仅 WebChat 挂载通知中心。

- 复核 AB2 的 4 轮并独立完成 B2C、AC 各 4 轮。每轮 31 窗，均完成排空，采样错误 0。三组各 10,152 条输入，成功 10,110 / 10,112 / 10,111，配额跳过各 24，主动断流各 16，其他失败 2 / 0 / 1。AC 的候选在第二轮首个 64 会话窗发生一次 HTTP 500，耗时 294.14 毫秒。Runtime 向 Console 读取受理材料，在读取响应头时发生连接读取错误。没有新 Run、终态或模型调用。与既有 502 分别计入失败，未重投。回放脚本逐窗对账。
- 对照 A → C，积压吞吐 30.71 → 68.13 条/秒，逻辑块下降 19.6%。空闲后 8 条到期 P95 从 7,214.37 降至 311.44 毫秒，计划首页和徽标逻辑块下降 83.6%。64 会话每成功逻辑块下降 7.2%，但失败 1 次、吞吐和 P50/P95 略退。标读 10 条逻辑块上升 9.1%，空闲逻辑块与 Redis 命令增加。只比较入口 B2 → C，聊天每成功逻辑块增加 12.1%。未通过零回退与降 IO 的联合判定。声明测试、独立实测与人工场景分别记录，未批准发布。
- 2026-12-27T02:44:18.460Z FAIL commands=0/2 executed=1 deduped=0 elapsed=131320ms tests=5e9468e641fe head=c51b7bd40b79 dirty=1 tests-changed
  - loop-048 FAIL exit=2
  - loop-048-msswweb NOT-RUN
- 2026-12-27T02:47:00.609Z FAIL commands=1/2 executed=2 deduped=0 elapsed=148158ms tests=5e9468e641fe head=c51b7bd40b79 dirty=1 tests-changed
  - loop-048 PASS exit=0
  - loop-048-msswweb FAIL exit=2
- 2026-12-27T02:53:00.048Z FAIL commands=0/2 executed=1 deduped=0 elapsed=128304ms tests=717d9bab2d88 head=c51b7bd40b79 dirty=1 tests-changed
  - loop-048 FAIL exit=2
  - loop-048-msswweb NOT-RUN
- 2026-12-27T02:56:00.856Z PASS commands=2/2 executed=2 deduped=0 elapsed=154458ms tests=590dafa294ee head=c51b7bd40b79 dirty=1 tests-changed
  - loop-048-msswweb PASS exit=0
  - loop-048 PASS exit=0

- MSSWWEB 43/43，容量、网关与 Runtime 等 176/176，合计 219 例，无跳过。此前两条私有函数测试调用了旧签名，已改为核对内部 HTTP 列表的默认和显式范围、详情及历史的空与非空授权集合。入口授权列表早于路由快照导致停用用例误得 404。以 A、C 两个冻结包独立回放，快照可读后两版停用均立即拒绝，保留原 403 断言。普通回复两版均有 delta 和终态，独立助手消息投影另验。两种续流游标得到同序列，历史和两次标读匹配。第一次复跑中独立测试实例约 4.8 万条语句统计来自已释放临时库，发生淘汰，采集正确拒绝该窗。确认零活跃连接后只重置专用回归实例的语句统计并复跑，压测库和原始结果未改。
- 另跑 13 项故障，全部通过。独立 Redis 停写交接，两流同编号仅重领一条，旧持有者无权确认或增加尝试，空闲键自然过期。5 项 TCP 窗核对原请求只读重放、原 Run 续读及锁释放。内部池与服务端同时到期的额外实验复现读取错误 22/64，客户端提前回收时 0/64，不断言单次 500 已定位或在冻结版已修复。
- 详见 [整版报告](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.comparison.md)、[声明记录](../../../../../.data/acceptance/agent-loop-performance/archived-test-data/agent-loop-performance.048-declared.json)、[场景](agent-loop-performance.scenarios.md)。人工渠道与完整回退仍需验证。未归档或发布。
- 2026-12-27T10:40:35.560Z FAIL commands=2/6 executed=3 deduped=0 elapsed=191957ms tests=5ee8d47fd443 head=690bc2d2da8e dirty=1 tests-changed
  - loop-048-msswweb PASS exit=0
  - loop-048 PASS exit=0
  - review-im FAIL exit=2
  - review-recovery NOT-RUN
  - review-console NOT-RUN
  - review-typecheck NOT-RUN
- 2026-12-27T10:52:19.464Z FAIL commands=1/6 executed=2 deduped=0 elapsed=140423ms tests=5ee8d47fd443 head=690bc2d2da8e dirty=1 tests-changed
  - loop-048-msswweb PASS exit=0
  - loop-048 FAIL exit=2
  - review-im NOT-RUN
  - review-recovery NOT-RUN
  - review-console NOT-RUN
  - review-typecheck NOT-RUN
- 2026-12-27T10:58:42.917Z PASS commands=6/6 executed=6 deduped=0 elapsed=318135ms tests=5ee8d47fd443 head=690bc2d2da8e dirty=1 tests-changed
  - loop-048-msswweb PASS exit=0
  - loop-048 PASS exit=0
  - review-im PASS exit=0
  - review-recovery PASS exit=0
  - review-console PASS exit=0
  - review-typecheck PASS exit=0

## TASK-049: 复核并修复三轮验收暴露的消息、任务和控制台问题

- **Status**: done
- **Depends**: TASK-048
- **Source**: agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.scenarios.md, ../codebase-simplification/codebase-simplification.scenarios.md
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, S-06, S-07, E-01, E-02, E-03, E-06, B-04, B-06
- **Spec-Refs**: frontend/harness-frontend, ui/harness-ui, ui-detail/harness-ui-detail, auth/harness-auth, im/harness-im, test/harness-test, i18n/harness-i18n, model/harness-model, worker/harness-worker#RULE-003, api/harness-api#RULE-004
- **Paths**: apps/console-platform/**, apps/agent-runtime/**, apps/im-connector/**, apps/im-gateway/**, packages/im-core/**, packages/agent-core/**, config/**, tests/**, e2e/tests/webchat/attachments-notifications.spec.ts, e2e/tests/webchat/conversation-lifecycle.spec.ts, e2e/tests/webchat/identity-isolation.spec.ts, e2e/support/webchat-config.ts, e2e/support/webchat-fixtures.ts
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-049",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--",
      "-q",
      "--tb=short",
      "tests/frontend/test_capacity_webchat_browser_harness.py",
      "tests/frontend/test_capacity_webchat_composer_uploads.py",
      "tests/frontend/test_capacity_webchat_conversation_state.py",
      "tests/frontend/test_capacity_webchat_history_sidebar.py",
      "tests/frontend/test_scheduled_v2_task_center_ui.py",
      "tests/frontend/test_scheduled_v2_pending_ui.py",
      "tests/frontend/test_skill_user_scope_contract.py",
      "tests/frontend/test_mcp_user_scope_contract.py",
      "tests/frontend/test_task_schedule_deep_link_contract.py",
      "tests/console_tasks/test_tasks_api.py",
      "tests/agent_runtime/test_attachment_task_owner.py",
      "tests/agent_runtime/test_event_tail_batching.py",
      "tests/agent_runtime/test_context_builder_cancel_fact.py",
      "tests/agent_runtime/test_scheduled_v2_intent_tools.py",
      "tests/gateway/test_wecom_sdk_wiring.py",
      "tests/im_core/test_inbound_batch.py",
      "tests/im_core/test_inbound_batch_redis.py",
      "tests/agent_core/test_openai_provider.py",
      "tests/agent_runtime/test_context_builder_retention.py",
      "tests/agent_runtime/test_context_protection.py",
      "tests/agent_runtime/test_context_summary.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py",
      "tests/agent_runtime/test_finalization_funnel.py",
      "tests/agent_runtime/test_finalize_failed_append_many.py",
      "tests/frontend/test_capacity_webchat_frontend_wiring.py",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py",
      "tests/frontend/test_scheduled_v2_webchat_client.py",
      "tests/gateway/test_scheduled_v2_task_center.py",
      "tests/gateway/test_async_task_center.py",
      "tests/agent_runtime/test_attachment_tools.py::test_original_receipt_fences_force_and_exports",
      "tests/agent_runtime/test_attachment_tools.py::test_cross_run_unconfirmed_delivery_cannot_be_resent_or_redirected",
      "tests/im_connector/test_runtime_media.py",
      "tests/gateway/test_scheduled_v2_surface_contract.py",
      "tests/frontend/test_scheduled_v2_console_ui.py",
      "tests/frontend/test_list_object_actions_contract.py"
    ],
    "timeout": 900
  }
]
```

### Description

按用户 2026-12-28 的复验清单处理 01–15。保留前三版事实与实测边界，修复后另记回归。涵盖 WebChat 草稿、回答、侧栏、任务范围和下载，Console 权限表、筛选和详情，企微入站分批和父子交付，草稿回执、取消与失败上下文及超时诊断。

- **Invariants / Failure cases**: 授权范围不扩大，未知结果不自动重发，不改变外部 BFF 协议，不重跑业务，真实超时保留错误和诊断。
- **Verification**: 分域控制器、真实组件、接收聚合、持久交付及模型历史测试。外部渠道与正式性能结论单独标记。
- **Non-goals / Compatibility**: 不增加兼容层、不扩容掩盖故障、不添加全表轮询。

### Checklist

- [x] 删除运行中会话后收束已打开的 SSE。区分当前窗口的停止按钮与另一旧窗口发送时的忙碌拒绝。
- [x] 切换助手及访问权变化时，清除已拒绝范围的待处理、详情入口与徽标，防止迟到请求回填，网络故障仍可重试。
- [x] 任务发件箱已提交、Runtime 尚未登记时，核对同一目标的同版本附件只投一次，覆盖异目标及强制重发。
- [x] 实际 Redis 接管升级前封存的企微批次，核对命令回执未知后的唯一投递及新数量提示恢复。
- [x] 取消及失败事实不能因长对话截断而复活，本地或同账号远端删除后旧发送槽不得阻塞其他会话。
- [x] 核实并修复 WebChat 与 Console 交互及授权范围问题。
- [x] 复验企微入站、投递去重、草稿拒绝、模型历史和超时保护。
- [x] 记录证据、未覆盖范围与后续 SQL 对照边界。

### Spec Delta

```json
[]
```

### Log

- [2026-12-28] created
- [2026-12-27T23:18:15.511Z] started tests=c9f73166e33b
- [2026-12-27T23:47:20.381Z] reopen: 跨窗口删除时残留失败的发送槽，长对话截断时遗漏取消事实。补充隔离回归后重新核验。
- [2026-12-27T23:55:52.937Z] reopen: 真实 Redis 再现升级前封存批次接管失败，补入旧封存记录重试及非零数量恢复回归。
- [2026-12-28T00:00:46.406Z] reopen: 真实 PostgreSQL 复现任务发件箱尚待交接时相同附件可由交互请求提前送出，补齐在途投递保护。

### Verification

- 修正任务附件交接、助手撤权和运行中删除后的追尾边界。最终隔离回归 641 项通过、0 跳过，Chromium 联跑 10 项通过。详见[复验分项和未覆盖范围](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.049-review.md)。
- 原失败、复现范围、跨窗口与分页边界及隔离验收分项见[三轮场景复核记录](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.049-review.md)。
- 2026-12-27T23:32:58.703Z FAIL commands=0/1 executed=1 deduped=0 elapsed=66566ms tests=910bf56f50be head=bdbfcee1459a dirty=1 tests-changed
  - loop-049 FAIL exit=2
- 2026-12-27T23:34:34.251Z PASS commands=1/1 executed=1 deduped=0 elapsed=65902ms tests=910bf56f50be head=bdbfcee1459a dirty=1 tests-changed
  - loop-049 PASS exit=0
- 2026-12-27T23:55:26.371Z PASS commands=1/1 executed=1 deduped=0 elapsed=87249ms tests=ed086ff71f84 head=bdbfcee1459a dirty=1 tests-changed
  - loop-049 PASS exit=0
- 2026-12-27T23:58:01.836Z PASS commands=1/1 executed=1 deduped=0 elapsed=86706ms tests=704f8dfa6bf8 head=bdbfcee1459a dirty=1 tests-changed
  - loop-049 PASS exit=0
- 2026-12-28T00:12:24.675Z PASS commands=1/1 executed=1 deduped=0 elapsed=116068ms tests=12611ed979a3 head=bdbfcee1459a dirty=1 tests-changed
  - loop-049 PASS exit=0
