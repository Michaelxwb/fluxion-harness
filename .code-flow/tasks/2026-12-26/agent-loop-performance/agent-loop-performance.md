---
{"version":1,"requirement":"agent-loop-performance"}
---
# Tasks: AgentLoop 与 IM Gateway 的端到端效率与可靠性

[PRD v1.2](agent-loop-performance.prd.md) · [整体与后端设计 v0.4](agent-loop-performance.backend.design.md) · [WebChat 前端设计 v0.4](agent-loop-performance.frontend.design.md) · [21 个人工验收场景](agent-loop-performance.scenarios.md)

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

- **Status**: draft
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

- [ ] 用 kubectl 核对真实 Kustomize 渲染，验证发布 Job 与内网手工迁移的唯一 head 证据。前后快照和窗内成员可对齐，配置只留摘要。
- [ ] 归档约定示例采用 ✅ 按目标核验固定副本并保留原单副本样例，❌ 由同一地址响应推定全部进程已覆盖。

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

### Verification

- 尚未执行

## TASK-002: 校准现有连接池取还与事件组等待计时

- **Status**: draft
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

- [ ] 对账采样个数、时段顺序和持有时间，池间互不抑制。
- [ ] 测量采样自身 CPU 与排队开销，A、B、C 全部使用同一版采集器，已有测点不计作业务收益。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-003: 从独立监控库采集业务库同窗增量

- **Status**: draft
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

- [ ] 用绑定参数对齐 datname、datid、dbid，证明正反两组统计归属正确。
- [ ] 记录统计窗包围业务窗的边界、数据库重启标记、锁等待及无扩展时的缺项。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-004: 按逻辑输入记录超时、实际到达与排空

- **Status**: draft
- **Depends**:
- **Source**: agent-loop-performance.backend.design.md#336-先修正计量并剖析-cpu--feat-05, agent-loop-performance.backend.design.md#42-性能对照与判定
- **Scenarios**: B-03
- **Spec-Refs**: api/harness-api#RULE-api-002, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/capacity/driver.py, tests/capacity/profile.py, tests/capacity/report.py, scripts/capacity/loadgen.py, tests/acceptance/capacity/execution_support.py, tests/acceptance/capacity/probes.py, tests/capacity/test_capacity_webchat_load_driver.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_http_probes.py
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

- [ ] 对照同一输入下的闭环和固定到达，模拟延迟探针证明不污染业务墙钟。
- [ ] 独立验证 Worker 积压、空闲后突发及同用户分布，保留计划槽与跳过原因。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-005: 校准判定、分阶段剖析 CPU 并冻结原业务基线

- **Status**: draft
- **Depends**: TASK-001, TASK-002, TASK-003, TASK-004
- **Source**: agent-loop-performance.backend.design.md#336-先修正计量并剖析-cpu--feat-05, agent-loop-performance.backend.design.md#42-性能对照与判定, agent-loop-performance.backend.design.md#5-风险与依赖, agent-loop-performance.backend.design.md#31-现状与证据, agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16, agent-loop-performance.backend.design.md#339-通知补读计数与已读--feat-11
- **Scenarios**: B-03, B-07, B-05
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, worker/harness-worker#RULE-014, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001, logging/harness-log#RULE-log-001, arch/harness-arch#RULE-002
- **Paths**: scripts/capacity/profile_hook.py, scripts/capacity/diag.py, scripts/capacity/REPORTING.md, scripts/capacity/PLAYBOOK.md, scripts/verify_runtime_pg_io_perf_gate.py, scripts/verify_scheduled_task_hardening_baseline.py, apps/im-gateway/src/muad_im_gateway/infrastructure/http_clients.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/metrics.py, tests/capacity/report.py, tests/capacity/slo.py, tests/capacity/metrics.py, tests/capacity/driver.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_capacity_report.py, tests/capacity/test_capacity_webchat_load_driver.py, tests/capacity/test_capacity_tooling.py, tests/agent_worker/test_scheduled_task_hardening_gate.py, tests/agent_worker/test_scheduled_task_hardening_baseline.py, tests/gateway/test_runtime_client.py, tests/gateway/test_capacity_webchat_gateway_wiring.py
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

### Checklist

- [ ] 列明快照编解码、历史与 Token、模型预占与凭据、事件审计与提交、ORM 与 JSON、SSE 及后台的每成功毫秒和占比，按 `1/(1−f×r)` 排序可省成本。
- [ ] 根据预试验锁定轮数、尾样本、时限与重测规则。保存原业务可复跑构建，分别跑 64 会话短回复和超过 32 槽的持续积压基线，环境不齐时明确诊断范围和待补数据。
- [ ] 按 §4.2 冻结入口分段、单项与多项、满载停止和多助手查询的原始样本与失败反例。先核收件与可见集合，漏处理的时间不得用作有效基线。
- [ ] 逐项核实连接池计时、连续淘汰补读、Schema 复用、快照与活动时间写入、历史估算和空 drain 在 A 的真实行为、成本及回归断言。已在 A 的部分不得再计入 B/C 增益。若单独归因，另存改前构建和差异，不替换 A。
- [ ] 在 G 实际 stream、egress 池取得连接的边界记录等待起止、成功、超时、取消及占用峰值，分开驱动等池、网络、Runtime 受理和首帧。以单连接先占后放、等池超时、下游慢样本核对。不能用超时计数推算等待分位数，缺测不得通过。三组同测点，045 才调整业务超时。
- [ ] 按同一用户操作冻结通知初读、断线和读后刷新样本。驱动识别 API-09 就绪控制帧，不累计为通知、首条可见内容或成功。记录实际浏览器请求、帧、重校及下游成本。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-006: 为工具声明分配执行内唯一身份并保持协议配对

- **Status**: draft
- **Depends**: TASK-005
- **Source**: agent-loop-performance.backend.design.md#331-工具准备派发与恢复--feat-01, agent-loop-performance.backend.design.md#36-接口与演进
- **Scenarios**: E-02
- **Spec-Refs**: arch/harness-arch#RULE-001, snapshot/harness-snapshot#RULE-009, persistence/harness-data#RULE-002, persistence/harness-data#RULE-009, worker/harness-worker#RULE-008, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/contracts/src/muad_contracts/tool_events.py, packages/contracts/src/muad_contracts/__init__.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/agent/recovery.py, packages/agent-core/src/muad_agent_core/model/openai_provider.py, packages/agent-core/src/muad_agent_core/model/provider.py, packages/agent-core/src/muad_agent_core/messages.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/agent-runtime/src/muad_agent_runtime/application/public_events.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/async_dispatch.py, apps/console-platform/backend/src/muad_console_platform/application/run_event_query_service.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/run_query_repository.py, tests/agent_core/test_openai_provider.py, tests/agent_core/test_runner.py, tests/agent_core/test_tool_events.py, tests/agent_runtime/test_execution_audit.py, tests/agent_runtime/test_context_memory.py, tests/agent_worker/test_task_operation_identity.py, tests/console_platform/test_run_event_details.py, tests/architecture/test_import_direction.py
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

- [ ] 用两端已有恢复读取补全已用集合，避免额外逐调用查询。新 ID 不抢占本轮尚未分配的合法 ID。
- [ ] 验证供应商请求配对、工具审计、Console 导出与恢复往返，模块导入方向不变。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-007: 在两宿主确认整组提交后才允许派发

- **Status**: draft
- **Depends**: TASK-006
- **Source**: agent-loop-performance.backend.design.md#331-工具准备派发与恢复--feat-01, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-01
- **Spec-Refs**: arch/harness-arch#RULE-003, arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, arch/harness-arch#RULE-010, snapshot/harness-snapshot#RULE-005, snapshot/harness-snapshot#RULE-006, worker/harness-worker#RULE-worker-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/agent/runner.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/event_batcher.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/errors.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, tests/agent_runtime/test_finalization_funnel.py, tests/agent_runtime/test_runner_executor.py, tests/agent_runtime/test_event_group_boundaries.py, tests/agent_core/test_runner.py, tests/agent_worker/test_task_event_group_boundaries.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py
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
      "tests/agent_runtime/test_finalization_funnel.py",
      "tests/agent_runtime/test_runner_executor.py",
      "tests/agent_runtime/test_event_group_boundaries.py",
      "tests/agent_core/test_runner.py",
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

- [ ] 验证直接遍历、结束信号、代际屏障及终态前尾块，所有 Future 和在途任务均已结束。
- [ ] 检查原提交次数、排队和首字延迟。验证正常并行度与已提交事实的恢复。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-008: 按真实派发折叠审批与写入事实，保护跨 Run 证据

- **Status**: draft
- **Depends**: TASK-007
- **Source**: agent-loop-performance.backend.design.md#331-工具准备派发与恢复--feat-01, agent-loop-performance.backend.design.md#35-数据设计, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-01, E-02
- **Spec-Refs**: arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, arch/harness-arch#RULE-007, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-005, snapshot/harness-snapshot#RULE-008, snapshot/harness-snapshot#RULE-009, persistence/harness-data#RULE-002, persistence/harness-data#RULE-009, rel/harness-rel#RULE-002, worker/harness-worker#RULE-008, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/agent/recovery.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/agent/failure.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, tests/agent_core/test_recovery_states.py, tests/agent_core/test_failure_state.py, tests/agent_runtime/test_clock_and_checkpoint_folding.py, tests/agent_runtime/test_command_review_resume_replay.py, tests/agent_runtime/test_context_memory.py, tests/agent_runtime/test_capacity_webchat_retention.py, tests/agent_worker/test_scheduled_v2_async_resume.py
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

- [ ] 按租户和会话排除当前 Run，在现有序号索引上有序分批窄读并释放已闭合事实。对比计划、SQL、行数、字节、读块、CPU、P95。
- [ ] 清理按候选 Run 批量保护必要关联，已完成事实不被删成假未知，受保护项不阻塞后批。盘点已缺证据。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-009: 统一 Skill、Workspace 和 MCP 的实际资源门禁

- **Status**: draft
- **Depends**: TASK-008
- **Source**: agent-loop-performance.backend.design.md#331-工具准备派发与恢复--feat-01, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-02
- **Spec-Refs**: arch/harness-arch#RULE-004, arch/harness-arch#RULE-006, arch/harness-arch#RULE-010, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-007, auth/harness-auth#RULE-auth-001, artifact/harness-skill#RULE-005, rel/harness-rel#RULE-002, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/agent/failure.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/tools/pipeline.py, packages/agent-tools/src/muad_agent_tools/shared/execute.py, packages/agent-tools/src/muad_agent_tools/shared/skills.py, packages/agent-tools/src/muad_agent_tools/runtime/skills.py, packages/agent-tools/src/muad_agent_tools/worker/execution.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/mcp_runtime_adapter.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, apps/agent-worker/src/muad_agent_worker/application/agentic/mcp.py, tests/agent_core/test_failure_state.py, tests/agent_core/test_runner.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_worker_execute_router.py, tests/agent_worker/test_workspace_assembly.py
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

- [ ] 核对两端省略平台、隐式授权、重复值和多平台交集，确保被拒操作零派发。
- [ ] 比较多工具每调用 CPU 和授权查询数，确认没有新增远端探测。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-010: 按原发送键、交付目标与产物核实附件重入

- **Status**: draft
- **Depends**: TASK-009
- **Source**: agent-loop-performance.backend.design.md#331-工具准备派发与恢复--feat-01, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-02
- **Spec-Refs**: snapshot/harness-snapshot#RULE-007, im/harness-im#RULE-015, arch/harness-arch#RULE-006, secret/harness-secret#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/agent/failure.py, packages/agent-tools/src/muad_agent_tools/runtime/attachments.py, packages/agent-tools/src/muad_agent_tools/runtime/exports.py, packages/agent-tools/src/muad_agent_tools/shared/attachments.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/publication.py, apps/agent-runtime/src/muad_agent_runtime/application/export_ports.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_registration.py, tests/agent_runtime/test_attachment_tools.py, tests/agent_runtime/test_attachment_task_owner.py, tests/agent_runtime/test_export_tools.py, tests/agent_runtime/test_webchat_task_artifact_delivery.py, tests/agent_core/test_failure_state.py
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

- [ ] 用测试收件端和审计分别对账，覆盖版本或校验值错配及独立目标。
- [ ] 复用原交付读取，比较查询和发送次数，汇总第二批派发安全与历史读取成本。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-011: 让 Worker 按真实进展监督领取、心跳与停机

- **Status**: draft
- **Depends**: TASK-010
- **Source**: agent-loop-performance.backend.design.md#332-worker-监督执行权与到期唤醒--feat-02feat-03, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-02, E-03
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-012, worker/harness-worker#RULE-013, worker/harness-worker#RULE-014, arch/harness-arch#RULE-014, time/harness-time#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/supervision.py, apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-worker/src/muad_agent_worker/results/dispatcher.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, tests/agent_worker/test_worker_lifecycle.py, tests/agent_worker/test_scheduled_v2_observability.py, tests/agent_worker/test_capacity_webchat_worker_slots.py, tests/agent_worker/test_task_heartbeat_folding.py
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

- [ ] 只有 `main.lifespan` 退出才按监督、槽及心跳、HTTP 与数据库池顺序关闭，验证旧回调不伤新任务。
- [ ] 记录积压吞吐、空闲查询、满槽 CPU 和恢复后可用槽数，保持队深独立采样。补扫分页按 022 接入相同进展通知。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-012: 补齐 JOIN 取消回传并按原终态事件修复缺件

- **Status**: draft
- **Depends**: TASK-010
- **Source**: agent-loop-performance.backend.design.md#332-worker-监督执行权与到期唤醒--feat-02feat-03, agent-loop-performance.backend.design.md#35-数据设计, agent-loop-performance.backend.design.md#43-发布监控与回退
- **Scenarios**: S-02, E-03
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-007, worker/harness-worker#RULE-008, persistence/harness-data#RULE-002, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/agent-worker/src/muad_agent_worker/application/task_cancel.py, apps/agent-worker/src/muad_agent_worker/application/task_events.py, apps/agent-worker/src/muad_agent_worker/application/schedule_retention.py, apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py, apps/agent-worker/src/muad_agent_worker/api/admin_results.py, packages/contracts/src/muad_contracts/tool_runtime.py, tests/agent_worker/test_runtime_operation_races.py, tests/agent_worker/test_task_cancel.py, tests/agent_worker/test_scheduled_v2_retention.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_async_background_outbox.py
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

- [ ] 根任务和历史缺口先按租户及原事件只读盘点，再对可证实缺口演练定向补写、中断与重入。
- [ ] 确认正常补扫无逐项探测，记录额外投影字节、逻辑块与 WAL，未核实来源保留可追踪状态。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-013: 按到期队首并发回传并隔离迟到确认

- **Status**: draft
- **Depends**: TASK-011, TASK-012
- **Source**: agent-loop-performance.backend.design.md#332-worker-监督执行权与到期唤醒--feat-02feat-03, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-02, E-03
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-007, worker/harness-worker#RULE-012, time/harness-time#RULE-002, api/harness-api#RULE-api-002, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/results/dispatcher.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-worker/src/muad_agent_worker/infrastructure/http_clients.py, apps/agent-worker/src/muad_agent_worker/worker/supervision.py, tests/agent_worker/test_runtime_operation_races.py, tests/agent_worker/test_worker_wakeup_loops.py, tests/agent_worker/test_capacity_webchat_worker_wiring.py, tests/agent_worker/test_async_background_error_delivery.py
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

- [ ] 对账重发同事件与实际消费次数，验证过期处理者无法修改新租约。
- [ ] 比较积压回传延迟、SQL、锁等待和峰值并发，确认无饥饿与遗留 HTTP 请求。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-014: 领取时跳过被锁计划，推进前复核原执行权

- **Status**: draft
- **Depends**: TASK-011
- **Source**: agent-loop-performance.backend.design.md#332-worker-监督执行权与到期唤醒--feat-02feat-03, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#43-发布监控与回退
- **Scenarios**: S-03, E-03
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-004, worker/harness-worker#RULE-013, worker/harness-worker#RULE-014, time/harness-time#RULE-002, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/claimer.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/agent-worker/src/muad_agent_worker/application/task_events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/checkpoints.py, apps/agent-worker/src/muad_agent_worker/application/agentic/cancellation.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/infrastructure/db_clock.py, tests/agent_worker/test_scheduled_v2_claim.py, tests/agent_worker/test_worker_leases.py, tests/agent_worker/test_task_deadline.py, tests/agent_worker/test_task_event_group_boundaries.py, tests/agent_worker/test_task_heartbeat_folding.py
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

- [ ] 比较锁等待、候选往返、空扫与竞争下的每成功读块。核对批量行全部锁定后再读时刻及序号。
- [ ] 归档约定示例采用 ✅ 锁后新语句取时或原子更新依赖锁后实时时刻，❌ 用事务起点或锁前时间续租。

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
    "evidence": "TC-03 在持锁跨租期和截止时间时复核真实执行权，TC-06 和 TC-09 分别核对续跑期限与模型窗口。事务起点和锁前语句时间都可能过期。"
  }
]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-015: 按最近到期时间唤醒调度并在 Fire 锁后授租

- **Status**: draft
- **Depends**: TASK-014
- **Source**: agent-loop-performance.backend.design.md#332-worker-监督执行权与到期唤醒--feat-02feat-03, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-03, S-04, E-03
- **Spec-Refs**: arch/harness-arch#RULE-014, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-006, worker/harness-worker#RULE-016, time/harness-time#RULE-time-001, time/harness-time#RULE-002, api/harness-api#RULE-001, api/harness-api#RULE-004, test/harness-test#RULE-002, test/harness-test#RULE-003, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/scheduler/service.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/infrastructure/wakeup_hint.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-worker/src/muad_agent_worker/api/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/api/admin_schedules.py, apps/agent-worker/src/muad_agent_worker/api/human_interactions.py, apps/agent-worker/src/muad_agent_worker/application/schedule_confirm.py, apps/agent-worker/src/muad_agent_worker/application/schedule_lifecycle.py, apps/agent-worker/src/muad_agent_worker/application/human_interactions.py, apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, tests/agent_worker/test_scheduler.py, tests/agent_worker/test_scheduler_misfire.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_scheduled_v2_delivery.py, tests/agent_worker/test_schedule_precheck_batch.py, tests/agent_worker/test_schedule_bad_revision_isolation.py, tests/agent_worker/test_schedule_hardening_concurrency.py, tests/agent_worker/test_schedule_lease_fencing.py, tests/agent_worker/test_worker_wakeup_loops.py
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

- [ ] 比较空表、未来、坏行和占租队首的执行计划及逻辑块。保留锁后一次批量授租，Fire 生成执行后及时提示领取。
- [ ] 对照空闲后 8 条、48 条及持续积压，分同用户与多用户记录到期至建执行、领取、完成、送达各段及 P95。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-016: 补齐混合游标与空洞处理，回归连续窗口淘汰

- **Status**: draft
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

- [ ] 200、2,000、10,000 条仅缺末条时核对授权、游标和读页，普通路径零额外 SQL，单个缺口每节拍至多一次补读。
- [ ] 0 和 9999 同时或先后接入时尾端不等低位翻完历史。比较首条、页数、读块、峰值内存，验证分序与追加原子。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-017: 按原对象和 epoch 回收 Runtime 槽并协调直领

- **Status**: draft
- **Depends**: TASK-013, TASK-015
- **Source**: agent-loop-performance.backend.design.md#333-重连与排队--feat-04feat-06, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-01, B-02
- **Spec-Refs**: arch/harness-arch#RULE-014, time/harness-time#RULE-002, worker/harness-worker#RULE-002, im/harness-im#RULE-020, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/async_tools/supervisor.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_pump.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/continuation_execution.py, apps/agent-runtime/src/muad_agent_runtime/application/runtime_wakeup.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py, tests/agent_runtime/test_capacity_webchat_clock_lease.py, tests/agent_runtime/test_tool_wait_state_machine.py, tests/agent_runtime/test_runtime_wakeup_topics.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-017",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_capacity_webchat_runtime_slots.py",
      "tests/agent_runtime/test_capacity_webchat_clock_lease.py",
      "tests/agent_runtime/test_tool_wait_state_machine.py",
      "tests/agent_runtime/test_runtime_wakeup_topics.py"
    ],
    "timeout": 300,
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

- [ ] 验证单槽持续直领下旧请求仍推进，提示丢失、满槽及关闭无忙等。
- [ ] 核对监督查询往返不增加，独立统计空闲 SQL 与领取等待，保留回答后的续跑预算。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-018: 按页选择可锁会话并轮转被锁队头

- **Status**: draft
- **Depends**: TASK-017
- **Source**: agent-loop-performance.backend.design.md#333-重连与排队--feat-04feat-06, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-01, B-02
- **Spec-Refs**: arch/harness-arch#RULE-014, time/harness-time#RULE-002, worker/harness-worker#RULE-002, im/harness-im#RULE-020, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_pump.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/local_skill_wait.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/continuation_execution.py, apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py, tests/agent_runtime/test_capacity_webchat_clock_lease.py, tests/agent_runtime/test_capacity_webchat_queue_projection.py, tests/agent_runtime/test_tool_wait_state_machine.py, tests/agent_runtime/test_local_skill_wait.py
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

- [ ] 区分候选页、锁查询与总 SQL，拒绝逐项试锁整页，比较读块、满槽 CPU 及队列年龄。
- [ ] 核对人工回答、异步及本地 Skill 恢复跨首次期限，原提交幂等、冲突与取消均保持。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-019: 用一次事实联查校验首次子任务回执

- **Status**: draft
- **Depends**: TASK-016, TASK-018
- **Source**: agent-loop-performance.backend.design.md#334-异步结果--feat-07, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-02, E-03
- **Spec-Refs**: arch/harness-arch#RULE-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-007, persistence/harness-data#RULE-001, api/harness-api#RULE-api-002, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_facts.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_operations.py, apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py, apps/agent-runtime/src/muad_agent_runtime/api/tool_results.py, packages/contracts/src/muad_contracts/tool_runtime.py, tests/agent_runtime/test_scheduled_v2_task_inbox.py, tests/agent_runtime/test_scheduled_v2_task_operations.py, tests/agent_runtime/test_late_background_result.py, tests/architecture/test_import_direction.py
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

- [ ] 合法回执首次事实读取 2 → 1，重复按已存指纹与归属核对，冲突不得覆盖。
- [ ] 并发重送后只推进一次，迟到不复活终态。记录整个接收事务 SQL 与块访问。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-020: 先核对存量绑定，再消除结果列表逐项查询

- **Status**: draft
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

- [ ] 保留历史样本覆盖、差异数和执行计划。列表目标为核属、计数、关联页共 3 条 SQL，单项不增加。
- [ ] 对比原百项 103 次与候选的实际块、排序、扫描行及耗时，确认查询结果保留原业务状态。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-021: 合并取消水位并串行化子任务创建与取消

- **Status**: draft
- **Depends**: TASK-019
- **Source**: agent-loop-performance.backend.design.md#334-异步结果--feat-07, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-02, E-03
- **Spec-Refs**: worker/harness-worker#RULE-001, worker/harness-worker#RULE-002, worker/harness-worker#RULE-004, worker/harness-worker#RULE-005, worker/harness-worker#RULE-008, api/harness-api#RULE-006, time/harness-time#RULE-002, snapshot/harness-snapshot#RULE-011, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/agentic/async_results.py, apps/agent-worker/src/muad_agent_worker/application/agentic/async_dispatch.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/suspension.py, apps/agent-worker/src/muad_agent_worker/application/runtime_operations.py, apps/agent-worker/src/muad_agent_worker/application/task_cancel.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py, apps/agent-worker/src/muad_agent_worker/api/runtime_operations.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_operations.py, tests/agent_worker/test_async_dispatch.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_runtime_operation_races.py, tests/agent_worker/test_batch_fanout.py, tests/agent_worker/test_scheduled_v2_human_races.py, tests/agent_runtime/test_scheduled_v2_task_operations.py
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
      "tests/agent_worker/test_async_dispatch.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_runtime_operation_races.py",
      "tests/agent_worker/test_batch_fanout.py",
      "tests/agent_worker/test_scheduled_v2_human_races.py",
      "tests/agent_runtime/test_scheduled_v2_task_operations.py"
    ],
    "timeout": 300,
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

- [ ] 复用 `task-operation:{operation_id}:submit`，同事务绑定本地操作、子执行和排队事件，幂等命中仍核属、actor、来源、输入及子身份。
- [ ] 仅通过受信恢复视图复核准备与冻结输入。核对跨服务取消传播及无重复 HTTP、业务派发和结果消费。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-022: 跨页恢复第 101 项并消除无进展补扫写入

- **Status**: draft
- **Depends**: TASK-021
- **Source**: agent-loop-performance.backend.design.md#334-异步结果--feat-07, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-02, E-03, S-04
- **Spec-Refs**: api/harness-api#RULE-api-001, api/harness-api#RULE-006, worker/harness-worker#RULE-001, worker/harness-worker#RULE-002, worker/harness-worker#RULE-008, persistence/harness-data#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001, im/harness-im#RULE-015, worker/harness-worker#RULE-003
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/agentic/async_results.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/suspension.py, apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/infrastructure/task_operation_client.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_operations.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_scheduled_v2_human_races.py, tests/agent_worker/test_async_dispatch.py, tests/agent_worker/test_worker_lifecycle.py, tests/agent_runtime/test_scheduled_v2_task_operations.py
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

- [ ] 无进展时不加行锁、业务行零更新。真实变化锁后重读，全部就绪才提示，提前齐备同租约续行，终态父任务不恢复。
- [ ] 实测 32 个父项各 30 条的 HTTP 分页、总 IO 和监督进展，缺失发件修复与普通空扫分别计数。在 S-04 中独立核对业务终态与实际送达。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-023: 提供只读模型尝试核实接口和可信容量拒因

- **Status**: draft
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

- [ ] 断言只读请求不产生新占额、结算或释放，批内无逐尝试 PG 查询，首尝与续租不查此接口。
- [ ] 同步契约导出、调用方与负例，先部署服务端能力再切执行者。执行者启用以 024 的接管验证为前提。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-024: 关联模型逻辑调用和实际尝试，阻止接管后重发

- **Status**: draft
- **Depends**: TASK-023
- **Source**: agent-loop-performance.backend.design.md#335-每轮-cpu-与-io--feat-08, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-04, S-01
- **Spec-Refs**: arch/harness-arch#RULE-005, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-006, model/harness-model#RULE-002, model/harness-model#RULE-003, persistence/harness-data#RULE-002, persistence/harness-data#RULE-008, worker/harness-worker#RULE-009, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/model/provider.py, packages/agent-core/src/muad_agent_core/model/openai_provider.py, packages/agent-core/src/muad_agent_core/model/errors.py, packages/contracts/src/muad_contracts/tool_events.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/model_call_trace.py, apps/agent-runtime/src/muad_agent_runtime/application/model_gateway.py, apps/agent-runtime/src/muad_agent_runtime/application/model_completion_evidence.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/context_compaction.py, apps/agent-runtime/src/muad_agent_runtime/application/public_events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/model.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/checkpoints.py, apps/agent-worker/src/muad_agent_worker/application/agentic/compaction.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, apps/console-platform/backend/src/muad_console_platform/application/run_event_query_service.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/run_event_query_repository.py, tests/acceptance/capacity/test_model_execution.py, tests/acceptance/capacity/test_worker_delivery.py, tests/acceptance/capacity/probes.py, tests/agent_core/test_runner.py, tests/agent_core/test_openai_provider.py, tests/agent_runtime/test_model_control_missing_evidence.py, tests/agent_runtime/test_model_control_recovery.py, tests/agent_runtime/test_execution_activity.py, tests/agent_runtime/test_model_recovery.py, tests/agent_runtime/test_context_compaction_artifacts.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_worker/test_worker_leases.py, tests/agent_worker/test_task_model_renew.py, tests/console_platform/test_run_event_details.py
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

- [ ] 两端在原事件读取中核对未闭合尝试，补建、工具或模型前先批查。只有匹配的已结算业务事实可续行。未知不释放、不重发，主调用待核实，Worker 不可重试。
- [ ] 验证 PG 先结算、Redis 只重放已提交结论，首尝无新增 PG 查询或提交，续租零 PG。摘要未知不重发，保留历史、告警计量并继续主流程。进程中断使用现有容量服务栈单独实测。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-025: 按完整输入预占并绕过已证实受限的资源

- **Status**: draft
- **Depends**: TASK-024
- **Source**: agent-loop-performance.backend.design.md#335-每轮-cpu-与-io--feat-08, agent-loop-performance.backend.design.md#42-性能对照与判定
- **Scenarios**: E-04, B-03
- **Spec-Refs**: model/harness-model#RULE-002, model/harness-model#RULE-003, snapshot/harness-snapshot#RULE-snapshot-001, worker/harness-worker#RULE-009, time/harness-time#RULE-002, secret/harness-secret#RULE-005, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/model/model_images.py, packages/agent-core/src/muad_agent_core/model/reservation.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/model_allocator.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/agent-worker/src/muad_agent_worker/application/agentic/model.py, apps/agent-worker/src/muad_agent_worker/infrastructure/console_credentials.py, apps/agent-worker/src/muad_agent_worker/infrastructure/task_capacity_client.py, tests/agent_core/test_model_images.py, tests/agent_runtime/test_model_images.py, tests/agent_runtime/test_capacity_webchat_pool_allocator.py, tests/agent_runtime/test_model_control_lua.py, tests/agent_runtime/test_model_capacity_reserve_settle.py, tests/agent_worker/test_model_images.py, tests/agent_worker/test_scheduled_v2_agentic_credential_revision.py, tests/agent_worker/test_task_model_renew.py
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

FEAT-08 · API-05。两端共用 `input_tokens_for_reservation` 计文本、图片、工具定义和历史参数，保留冻结输出预算。仅按需解析冻结候选，用实际 key_resource_id 与 quota_group_id 及可信拒因决定能否换成员。

- **Invariants / Failure cases**　INV-08、INV-09，RISK-01、RISK-03。§3.7 「模型开始、预占与发送」。单次超限排除该组且不等窗口，等于上限仍可选。只有全部合资格组证实容不下才判整体超限。组满先排同组，Key 忙只排同资源。本轮退避后可再竞争。未知组不推定独立，份额与积压不换成员，控制异常不新派发。
- **Verification**　TC-09、TC-11，对应 E-04、B-03。对照短文、21 个工具、历史参数及图片。固定输出 512、TPM 3,000 复核合成超限样本（21 个工具约 3,192，含历史参数约 4,814），另测等于、低于、同组、异组、漂移和取消。按实际生产配额独立记录预占与成功吞吐。
- **Non-goals / Compatibility**　不扩充冻结快照、不并行探测或轮询同组，不用低估 Token、增配额或延长等待掩盖回退。

### Checklist

- [ ] 等待可取消且回到派发前重检期限，同原因不重复写排队投影。未获配同目标不重复写开始，获配后轮换先核实 NOT_SENT 再开启新尝试。
- [ ] 核对 Console 凭据读取、无效预占、实际发送、排队及尾延迟。安全计量带来的成本全部计入。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-026: 验证 Runtime 受理与收尾的写入上限

- **Status**: draft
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

- [ ] 分别保留改动前后 SQL 与事务差异，核对幂等重放及回滚清理。
- [ ] 在相同 64 会话、零工具短回复与长流负载下对照每成功 CPU、提交及首字尾延迟。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-027: 验证历史按页估算与空事件读取上限

- **Status**: draft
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

- [ ] 统计首次与恢复装配次数，空 drain 保留一次含执行权核验的查询，非空不增加额外预读，不把既有合并重复计入收益。
- [ ] 万条历史含审批和大 JSON，核对每行只估算一次、恢复读取次数、传输量、峰值内存、CPU 与 P95。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-028: 复用 Worker 受锁行并原子写回合末事件与检查点

- **Status**: draft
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

- [ ] 对比领取与终态重锁次数、大字段解码、trace、事件顺序和检查点内容，回合合并目标省一笔事务。
- [ ] 使用持续积压和多 Skill 测每成功逻辑块、WAL、提交、CPU 与尾延迟，独立撤回无收益部分。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-029: 验证多工具 Schema 成本，仅保留实测有效的复用

- **Status**: draft
- **Depends**: TASK-025
- **Source**: agent-loop-performance.backend.design.md#335-每轮-cpu-与-io--feat-08, agent-loop-performance.backend.design.md#42-性能对照与判定
- **Scenarios**: B-03, S-01
- **Spec-Refs**: auth/harness-auth#RULE-auth-001, artifact/harness-skill#RULE-005, arch/harness-arch#RULE-001, snapshot/harness-snapshot#RULE-009, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/tools/pipeline.py, packages/agent-core/src/muad_agent_core/tools/registry.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_core/test_hook_lifecycle.py, tests/agent_core/test_tool_contract.py, tests/capacity/test_capacity_tooling.py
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

- [ ] 对照两端多工具与零工具的每成功 CPU、吞吐、峰值内存和尾延迟，不把零工具成本计作工具优化收益。
- [ ] 记录保留或撤回依据，若实施复用，证明稳定定义仅构造一次且不会跨执行串用。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-030: 固定原入口核验执行收益与故障恢复，冻结候选 B

- **Status**: draft
- **Depends**: TASK-020, TASK-026, TASK-027, TASK-028, TASK-029
- **Source**: agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#38-自动验证, agent-loop-performance.backend.design.md#42-性能对照与判定, agent-loop-performance.backend.design.md#43-发布监控与回退, agent-loop-performance.backend.design.md#5-风险与依赖
- **Scenarios**: S-01, S-02, S-03, S-04, E-01, E-02, E-03, E-04, B-01, B-02, B-03
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-014, worker/harness-worker#RULE-003, worker/harness-worker#RULE-007, im/harness-im#RULE-015, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/capacity/report.py, tests/capacity/metrics.py, scripts/capacity/PLAYBOOK.md, scripts/capacity/REPORTING.md, scripts/verify_runtime_pg_io_perf_gate.py, scripts/verify_scheduled_task_hardening_baseline.py, tests/acceptance/capacity/test_capacity_chaos.py, tests/acceptance/capacity/test_model_execution.py, tests/acceptance/capacity/test_worker_delivery.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_capacity_report.py, tests/capacity/test_capacity_tooling.py, tests/architecture/test_capacity_webchat_live_topology.py, tests/agent_worker/test_scheduled_task_hardening_gate.py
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

- [ ] 逐项核对 Runtime 64 个独立会话、10 ms 单段 HTTP 探针与 Worker 超 32 槽持续积压的实测值。两组均须成功吞吐实增、每次成功的全链路 PG 逻辑块下降。空闲和固定到达每秒压力不升。空闲后 8 条到期至完成 P95 下降。
- [ ] 补齐 1/4/8/16 会话、超槽、长流、重连、慢模型、48 条突发、同用户、多工具、异步恢复、配额、投递开关与混合对照。另测跨副本、丢提示、Redis 中断和 PG 提交异常。分开报告空闲、固定到达、饱和、真实模型与探针、正常与故障，留原始失败轮及排空。
- [ ] 核对 32×30 列表目标 96 条 SQL 与补扫总 IO。按 §4.2 同报物理读写、等待、WAL、CPU、限流、峰值、OOM、槽占用和实际投递。列两服务吞吐倍数、万条历史首条延迟比、百项 SQL 比和小批到期 P95 比。
- [ ] 演练暂停领取、核对存量与隔离在途、先上容量核实和拒因再切两端及审计。禁止混合接管。重复副作用、越权、过期成功或不可恢复积压立即停止放量。撤回性能改动保留安全修复，必要时停相关执行向前修复，不清库或重放。
- [ ] 核对 005 的已有补丁清单与实际构建差异。排除重复计功，A/B 证据须足以独立复算执行矩阵。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-031: 按受理事实判定重试，按流和条目隔离死信与确认

- **Status**: draft
- **Depends**: TASK-030
- **Source**: agent-loop-performance.backend.design.md#337-入站重试与停止--feat-09, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16
- **Scenarios**: E-05, B-07
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-017, test/harness-test#RULE-002, test/harness-test#RULE-test-001, api/harness-api#RULE-api-002
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/agent-runtime/src/muad_agent_runtime/api/runs.py, tests/gateway/test_inbound_stream_retention.py, tests/gateway/test_inbound_stream_binding.py, tests/gateway/test_inbound_dedupe_integration.py, tests/gateway/fakes.py, tests/gateway/test_runtime_client.py, tests/gateway/test_inbound.py, tests/gateway/test_capacity_webchat_gateway_admission.py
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

- [ ] 断开再恢复消费组，复核 XAUTOCLAIM 后的预算、待处理量和重复业务次数。
- [ ] 记录旧键自然过期、切换前核对存量 pending 与死信的操作步骤。
- [ ] 从真实客户端到消费端分别注入等池超时、明确拒绝、POST 丢响应头、受理后首帧超时和首帧前空流。核对原身份、槽与锁归还、回复、扣次及入死信次数。已受理始终只有一个 Run，无失败提示、误扣或死信。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-032: 让停止命令只作用于原目标并保障双副本受理顺序

- **Status**: draft
- **Depends**: TASK-031
- **Source**: agent-loop-performance.backend.design.md#337-入站重试与停止--feat-09, agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: B-04, E-05, B-07
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-002, im/harness-im#RULE-008, im/harness-im#RULE-017, test/harness-test#RULE-002, test/harness-test#RULE-test-001, api/harness-api#RULE-api-002, auth/harness-auth#RULE-auth-003, persistence/harness-data#RULE-001
- **Paths**: packages/contracts/src/muad_contracts/im.py, packages/im-core/src/muad_im_core/ingress.py, apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/main.py, apps/agent-runtime/src/muad_agent_runtime/api/runs.py, apps/agent-runtime/src/muad_agent_runtime/application/dto.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py, tests/contracts/test_im_contracts.py, tests/im_core/test_inbound_publisher.py, tests/gateway/test_inbound_concurrency.py, tests/gateway/test_stop_integration.py, tests/gateway/test_inbound_stream_binding.py, tests/gateway/fakes.py, tests/gateway/test_runtime_client.py, tests/gateway/test_inbound_stream_retention.py, tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_cancellation.py, tests/agent_runtime/test_run_idempotency.py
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
      "tests/contracts/test_im_contracts.py",
      "tests/im_core/test_inbound_publisher.py",
      "tests/gateway/test_inbound_concurrency.py",
      "tests/gateway/test_stop_integration.py",
      "tests/gateway/test_inbound_stream_binding.py",
      "tests/gateway/test_runtime_client.py",
      "tests/gateway/test_inbound_stream_retention.py",
      "tests/agent_runtime/test_runs_api.py",
      "tests/agent_runtime/test_cancellation.py",
      "tests/agent_runtime/test_run_idempotency.py"
    ],
    "timeout": 300,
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

- [ ] 验证 Redis Cluster 同槽、每流领取量、裁剪与停机排空，记录满载时命令 P95、普通消息吞吐、积压和内存。
- [ ] 复用弱引用锁表做法。获取前、等待与持有期间保持强引用。测试取消与一万来源结束后回收，同一进程内同来源不得同时持有两把锁。
- [ ] 失权者停止领取和派发，不能扣次、确认或清除新持有者记录。XAUTOCLAIM 按返回游标续扫，暂不能重领的同源前项也须阻止后项越过。验证 InboundPublisher._xadd 的 MAXLEN 与消费端裁剪、交接均不会删除未决项，不为每条消息增加 PG 排序查询。
- [ ] 取消提交后在 G 记录终值或确认前崩溃，等待占位失效，再启动新 Run 并重领。覆盖无活动后新建、回复失败、同键并发、同键异指纹、同一原消息换流条目 ID、不同机器人同一消息号、超期、提交未知及撤权。只返回原裁决或待核实，冲突拒绝，新 Run 零取消。验证 `read_segment_start` 仍选原业务提交。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-033: 统一 Gateway 与 Connector 的有序交付身份和重放校验

- **Status**: draft
- **Depends**: TASK-030
- **Source**: agent-loop-performance.backend.design.md#338-持久投递与审计--feat-10, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: E-05, E-06
- **Spec-Refs**: im/harness-im#RULE-007, im/harness-im#RULE-015, im/harness-im#RULE-021, auth/harness-auth#RULE-005, test/harness-test#RULE-002, test/harness-test#RULE-test-001, api/harness-api#RULE-api-002
- **Paths**: apps/im-gateway/src/muad_im_gateway/infrastructure/dedupe.py, apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/im-gateway/src/muad_im_gateway/api/health.py, apps/im-gateway/src/muad_im_gateway/main.py, packages/message-delivery/src/muad_message_delivery/identity.py, packages/message-delivery/src/muad_message_delivery/__init__.py, packages/contracts/src/muad_contracts/im.py, apps/im-gateway/src/muad_im_gateway/application/connector_outbound.py, apps/im-connector/src/muad_im_connector/outbound.py, apps/im-connector/src/muad_im_connector/reply_store.py, tests/gateway/test_dedupe.py, tests/gateway/test_delivery_api.py, tests/gateway/test_delivery_stream.py, tests/gateway/test_readyz.py, tests/gateway/test_inbound_dedupe_integration.py, tests/message_delivery/test_identity.py, tests/contracts/test_im_contracts.py, tests/im_connector/test_delivery_replay.py, tests/im_connector/test_outbound_retry_safety.py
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
      "tests/gateway/test_dedupe.py",
      "tests/gateway/test_delivery_api.py",
      "tests/gateway/test_delivery_stream.py",
      "tests/gateway/test_readyz.py",
      "tests/gateway/test_inbound_dedupe_integration.py",
      "tests/message_delivery/test_identity.py",
      "tests/contracts/test_im_contracts.py",
      "tests/im_connector/test_delivery_replay.py",
      "tests/im_connector/test_outbound_retry_safety.py"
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

- [ ] 验证每次请求先核服务身份及租户，再按交付与目标隔离。持有者变化后旧请求不可续租、清除或标记。
- [ ] 核对同一身份下变更附件顺序、直传约束及原默认等价值，分别验证冲突 409 和等价重放。
- [ ] 模拟 G 写终值失败、占位过期而 Connector 仍有回执。新命令 ID 重放原 A/B、换序 B/A、替换 A/C 或换收件人，覆盖 intent、全成功和部分成功。仅身份相同可重放已证实结果，冲突零外发、零错审计，旧无序记录待核实。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-034: 按真实发送边界区分附件未发送与送达未知

- **Status**: draft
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

- [ ] 从 Runtime 投递泵到测试收件端核对退避、已知失败、未知和实际份数，保留原降级与仅直传条件。
- [ ] 重放未知时检查未触发业务重跑、整单补发或清除他人占位。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-035: 用原始附件顺序校验分项回执并保护已送达审计

- **Status**: draft
- **Depends**: TASK-034
- **Source**: agent-loop-performance.backend.design.md#338-持久投递与审计--feat-10, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: S-04, E-02, E-06
- **Spec-Refs**: im/harness-im#RULE-007, im/harness-im#RULE-015, im/harness-im#RULE-021, auth/harness-auth#RULE-005, test/harness-test#RULE-002, test/harness-test#RULE-test-001, api/harness-api#RULE-api-002
- **Paths**: packages/contracts/src/muad_contracts/channel.py, apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/im-gateway/src/muad_im_gateway/channels/base.py, apps/console-platform/backend/src/muad_console_platform/application/artifact_delivery_audit_service.py, packages/message-delivery/src/muad_message_delivery/receipts.py, apps/console-platform/backend/src/muad_console_platform/api/internal_channel.py, apps/im-gateway/src/muad_im_gateway/application/console_client.py, packages/message-delivery/src/muad_message_delivery/identity.py, apps/im-connector/src/muad_im_connector/outbound.py, apps/im-connector/src/muad_im_connector/reply_store.py, apps/im-gateway/src/muad_im_gateway/application/connector_outbound.py, tests/gateway/test_delivery_stream.py, tests/gateway/test_artifact_delivery.py, tests/console_channel/test_artifact_delivery_audit.py, tests/message_delivery/test_receipts.py, tests/im_connector/test_delivery_replay.py, tests/contracts/test_im_contracts.py, tests/im_connector/test_outbound_retry_safety.py, tests/message_delivery/test_identity.py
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
      "tests/gateway/test_artifact_delivery.py",
      "tests/console_channel/test_artifact_delivery_audit.py",
      "tests/message_delivery/test_receipts.py",
      "tests/im_connector/test_delivery_replay.py",
      "tests/contracts/test_im_contracts.py",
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

- [ ] Console 使用条件写入并 RETURNING id，仅冲突未更新时回读。验证同键并发、跨租户隔离及写入往返。
- [ ] 记录单件和五件的解析、审计、PG 逻辑块和端到端时间。验证缺路由与审计失败不触发重发。
- [ ] 按实际产物 ID 与路由反查审计。换序或换件不能套用原序号，缺指纹的回执不能映射到新对象。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-036: 修正通知跨页补读、未读基准和失效恢复

- **Status**: draft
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

- [ ] 复用提交后通知与进程启停，验证普通失效仅作用于对应用户。末条发布失败、发布超时及重启后均在预登记窗口内补齐。错峰恢复不重复建流，已提交事实不可回滚或重写。
- [ ] 用真实 PG、Redis 和 HTTP 核对断线重订、帧顺序及未读基准，记录连续推送、空闲、单条已读和故障恢复的成本。回归并发已读只写一次、重放沿用原时间、隐藏项 404。
- [ ] 控制注册前、注册后至权威页返回、补页结束三个时点，另一个窗口已读或删除旧项且此后无新通知。首次和断线恢复均须对齐原行、计数和会话提示。HTTP 响应头不能代替订阅就绪，校准期间的失效不得丢失。
- [ ] 使用 005 同一驱动验证显式游标与 live 模式。分别统计业务帧、校准、重建和读块，不允许双方重复补同一历史或每次建流无条件新增查询。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-037: 让 WebChat 在订阅后校准通知并只标读可见会话

- **Status**: draft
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

- [ ] 单条点击和自动已读共用在途集合，全部在途时零写零刷新，部分成功按原 ID 回执分别落地。
- [ ] 对比 1、2、10 条的写入与刷新次数，未展示旧项及其他会话不变。恢复时按原窗口下界重核，半页失败不误删，计入重新建流和校准的单条总成本。
- [ ] 仅浏览器和聊天面板均可见、当前选择代次授权通过且内容已展示时自动标读。任务 Tab 中收到终态、慢详情快速切走、详情拒绝或历史未就绪均零写，聊天流继续。切回可读会话后只标一次。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-038: 在上传发布前确认写入与关闭，安全处理登记未知

- **Status**: draft
- **Depends**: TASK-030
- **Source**: agent-loop-performance.backend.design.md#3310-上传发布--feat-12, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#33-上传与历史
- **Scenarios**: E-07
- **Spec-Refs**: im/harness-im#RULE-im-003, im/harness-im#RULE-018, frontend/harness-frontend#RULE-front-002, frontend/harness-frontend#RULE-front-003, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/webchat_uploads.py, apps/agent-runtime/src/muad_agent_runtime/api/webchat_history.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_uploads.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, tests/gateway/test_capacity_webchat_upload_gateway.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/agent_runtime/test_capacity_webchat_upload_staging.py, tests/frontend/test_capacity_webchat_composer_uploads.py, tests/frontend/test_capacity_webchat_thinking_indicator.py, tests/agent_runtime/test_capacity_webchat_retention.py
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

- [ ] 保留临时硬链接定位登记未知样本，登记预检和孤儿清理复用同键互斥方式。验证隔离卷宽限、在途保护、迟到登记及重复清理，核属或存储异常保留文件并告警。正常上传不得新增 PG 往返。
- [ ] 先测慢卷对首字、心跳、事件循环与内存的影响。若需卸载，按有界块顺序写入，验证吞吐与取消后无残留写入。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-039: 取消可丢进度的无用回执等待并保留窗口确认

- **Status**: draft
- **Depends**: TASK-032, TASK-035, TASK-037, TASK-038
- **Source**: agent-loop-performance.backend.design.md#3311-企微进度--feat-13, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: B-04
- **Spec-Refs**: im/harness-im#RULE-im-002, im/harness-im#RULE-016, im/harness-im#RULE-022, im/harness-im#RULE-023, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/channels/routed.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, tests/gateway/test_progress_settings.py, tests/gateway/test_execution_progress.py, tests/gateway/test_stream_renderer.py, tests/im_connector/test_outbound_frame_pacing.py, tests/im_connector/test_outbound_retry_safety.py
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

- [ ] 核对窗口续期、继续执行提示、过期回退和重复投递，分开记录业务完成与实际收到的时间。
- [ ] 同负载比较首段等待、Redis 请求、节流与积压，确认未把等待转移到无界队列。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-040: 按可信助手集合分页读取可见计划与精确总数

- **Status**: draft
- **Depends**: TASK-032, TASK-035, TASK-037, TASK-038
- **Source**: agent-loop-performance.backend.design.md#3312-任务中心--feat-14, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#32-任务中心
- **Scenarios**: S-06, B-06
- **Spec-Refs**: im/harness-im#RULE-006, auth/harness-auth#RULE-auth-003, persistence/harness-data#RULE-001, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/task_center.py, apps/im-gateway/src/muad_im_gateway/application/worker_client.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/agent-worker/src/muad_agent_worker/api/tasks.py, apps/agent-worker/src/muad_agent_worker/api/deps.py, apps/agent-worker/src/muad_agent_worker/application/agentic/scheduled_turn.py, apps/im-gateway/src/muad_im_gateway/api/task_center.py, tests/gateway/test_scheduled_v2_task_center.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/agent_worker/test_async_task_center_read.py, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py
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
      "tests/agent_worker/test_scheduled_v2_read_api.py",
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

- [ ] 替换依赖拉全量的请求形状断言。保留执行时按冻结修订核对，禁用当前修订替代。验证正常列表一次 Worker 调用，空集合零调用，禁止暴露 actor_user_id。
- [ ] 隔离 PG 双连接控制创建、删除和状态变化交错，核对同一响应内行与精确总数一致，越界仍返回真实总数。用 EXPLAIN (ANALYZE, BUFFERS) 对照空页、小页与千条样本，核对传输行数、排序和逻辑块，禁止全量物化换一致性。单独回归后台任务原集合查询。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-041: 按可信范围分页待处理、统计徽标并核实回答权限

- **Status**: draft
- **Depends**: TASK-040
- **Source**: agent-loop-performance.backend.design.md#3312-任务中心--feat-14, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#32-任务中心
- **Scenarios**: S-06, B-06
- **Spec-Refs**: im/harness-im#RULE-006, auth/harness-auth#RULE-auth-003, persistence/harness-data#RULE-001, test/harness-test#RULE-test-001, api/harness-api#RULE-api-002, frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-004, test/harness-test#RULE-002
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/task_center.py, apps/im-gateway/src/muad_im_gateway/application/worker_client.py, apps/agent-worker/src/muad_agent_worker/api/task_center.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/im-gateway/src/muad_im_gateway/api/task_center.py, apps/agent-worker/src/muad_agent_worker/api/deps.py, apps/agent-worker/src/muad_agent_worker/api/human_interactions.py, apps/agent-worker/src/muad_agent_worker/application/human_interactions.py, apps/agent-worker/src/muad_agent_worker/application/submissions.py, apps/agent-runtime/src/muad_agent_runtime/application/task_client.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/console-platform/frontend/src/modules/webchat/task-center/pendingState.ts, apps/console-platform/frontend/src/modules/webchat/services/taskCenterApi.ts, tests/gateway/test_scheduled_v2_task_center.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/agent_worker/test_async_task_center_read.py, tests/frontend/test_scheduled_v2_pending_ui.py, tests/agent_worker/test_scheduled_v2_human.py, tests/agent_worker/test_scheduled_v2_human_races.py, tests/agent_runtime/test_task_pending_human_answer.py, tests/frontend/test_scheduled_v2_webchat_client.py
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

- [ ] 验证单类别不读取另一类，单个列表与徽标各至多一次下游请求，空授权为零，失败互不覆盖。
- [ ] 按同一成功操作对照 8 助手空待处理、千条计划及单助手小页的查询、行数、块访问与等待。
- [ ] 用户打开甲的两个问题，其中一个已提交但回执丢失。撤销甲，保留乙丙。首次答另一问题和重放旧键均拒绝，零新增排队且无旧回执泄露。保留单助手聊天的预期任务校验。复用已读交互，正常首次回答不增加 SQL。
- [ ] 双连接交错回答、取消和状态切换，单次响应总数、顺序及本页来自同一时点，徽标与列表独立失败。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-042: 合并触发历史核属并消除选中执行重复刷新

- **Status**: draft
- **Depends**: TASK-041
- **Source**: agent-loop-performance.backend.design.md#3312-任务中心--feat-14, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#32-任务中心
- **Scenarios**: S-06, B-06
- **Spec-Refs**: im/harness-im#RULE-006, auth/harness-auth#RULE-auth-003, frontend/harness-frontend#RULE-004, test/harness-test#RULE-002, test/harness-test#RULE-test-001, persistence/harness-data#RULE-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/task_center.py, apps/im-gateway/src/muad_im_gateway/application/worker_client.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/console-platform/frontend/src/modules/webchat/task-center/taskCenterState.ts, tests/gateway/test_scheduled_v2_task_center.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py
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
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py"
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

- [ ] 按单次操作增量计数，失败不得触发隐式第二次执行读取。切换任务页后原对话仍可完成。
- [ ] 验证四类坏修订与撤权时零保留设置和历史读取。用双连接让新 Fire 在读历史期间提交，核对同一响应快照内总数和页一致，含空页、越界页、原排序与保留窗口。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-043: 将任务产物授权与版本校验收口到一次解析

- **Status**: draft
- **Depends**: TASK-042
- **Source**: agent-loop-performance.backend.design.md#3312-任务中心--feat-14, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#32-任务中心
- **Scenarios**: S-06, B-06
- **Spec-Refs**: im/harness-im#RULE-006, auth/harness-auth#RULE-auth-003, persistence/harness-data#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/task_center.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/agent-runtime/src/muad_agent_runtime/api/artifacts.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/task_artifacts.py, tests/gateway/test_scheduled_v2_artifact_download.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py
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

- [ ] 空授权零次、其余至多一次 Runtime 请求，单次成功只打开指定对象。
- [ ] 核对前端错误反馈和切换身份后的下载结果隔离，比较单助手与多助手的调用及 PG 成本。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-044: 统一会话选择并在详情与历史读取中完成授权裁决

- **Status**: draft
- **Depends**: TASK-043
- **Source**: agent-loop-performance.backend.design.md#3313-会话详情与历史--feat-15, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.frontend.design.md#33-上传与历史
- **Scenarios**: S-07
- **Spec-Refs**: im/harness-im#RULE-im-005, im/harness-im#RULE-im-006, im/harness-im#RULE-019, auth/harness-auth#RULE-auth-003, frontend/harness-frontend#RULE-005, test/harness-test#RULE-test-001, frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-004
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/webchat_service.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/agent-runtime/src/muad_agent_runtime/api/webchat_history.py, apps/agent-runtime/src/muad_agent_runtime/application/webchat_history.py, apps/console-platform/frontend/src/modules/webchat/ChatPage.tsx, apps/console-platform/frontend/src/modules/webchat/conversationState.ts, apps/console-platform/frontend/src/modules/webchat/services/webchatApi.ts, tests/gateway/test_capacity_webchat_webchat_resource_api.py, tests/agent_runtime/test_capacity_webchat_conversation_scope.py, tests/agent_runtime/test_capacity_webchat_history_queries.py, tests/agent_runtime/test_msswweb_cross_entry_conversation.py, tests/agent_runtime/test_capacity_webchat_conversation_delete.py, tests/frontend/test_capacity_webchat_conversation_state.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_capacity_webchat_frontend_wiring.py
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

- [ ] 用公开结果、错误码及内部调用数替换要求重复 scope 的断言，拒绝时不读正文。
- [ ] 核对完整可见消息序列、冻结水位、终态与滚动位置。比较一次选中操作的全链路成本。
- [ ] 延迟 open、详情或历史期间换身份、入口或选择。每次返回须核对原代次，过期不得继续请求、更新 URL 或覆盖当前页。无会话零详情和历史，详情被拒时只查一次且零历史。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-045: 让长流四条调用路径遵守分池预算并校准归因

- **Status**: draft
- **Depends**: TASK-005, TASK-031, TASK-044
- **Source**: agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#337-入站重试与停止--feat-09, agent-loop-performance.backend.design.md#336-先修正计量并剖析-cpu--feat-05
- **Scenarios**: B-07, E-05
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-006, test/harness-test#RULE-002, test/harness-test#RULE-test-001, im/harness-im#RULE-017, logging/harness-log#RULE-log-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/infrastructure/http_clients.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, apps/im-gateway/src/muad_im_gateway/metrics.py, tests/gateway/test_runtime_client.py, tests/gateway/test_capacity_webchat_gateway_wiring.py, tests/gateway/test_capacity_webchat_gateway_sse.py, tests/gateway/test_capacity_webchat_gateway_admission.py, tests/gateway/test_inbound.py, tests/gateway/test_inbound_stream_binding.py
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

FEAT-16、FEAT-09 · API-14、API-07。沿用 005 的分池采集和 031 的受理裁决，核对 RuntimeClient 的 create_run、open_events、open_event_stream、_admit_stream。连接、等池与读写沿用现有 stream 客户端预算，错误按实际池与阶段归因。

- **Invariants / Failure cases**　INV-18，RISK-06。§3.7「池等待、快照替换和 Webhook 发送」「受理头与首帧」。首个受理响应与持续心跳分别验证，超时、取消和断线只清理本请求资源，不影响其他流与外发请求。
- **Verification**　TC-19、TC-12，对应 B-07、E-05。捕获四条请求实际生效的超时配置，测试池饱和、首包慢、正常心跳、停止心跳、受理拒绝和取消。核对关闭、归还次数和 stream 标签。
- **Non-goals / Compatibility**　不统一缩短读取期限，不扩大连接池，不改变受理和重连语义。

### Checklist

- [ ] 对照正常与过载的首字、错误率、等池分位数和连接峰值，确保外发未被挤占。
- [ ] 核对同源串行与弱引用锁回收沿用 TASK-032，不增加第二套锁表。
- [ ] 独立占用真实 stream、egress 池，验证等待成功、等池超时、下游首包慢分别归因。对照 005 采样边界，不能用首帧耗时替代等池。复跑 031 的受理头后断流、POST 结果未知场景，核对同一 Run、原消息预算及零误报。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-046: 在一致快照下读取机器人配置，跳过版本未变的后续页

- **Status**: draft
- **Depends**: TASK-039
- **Source**: agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: B-07
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-002, auth/harness-auth#RULE-005, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: packages/im-core/src/muad_im_core/snapshot.py, apps/console-platform/backend/src/muad_console_platform/application/channel_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/bot_account_repository.py, apps/console-platform/backend/src/muad_console_platform/api/internal_channel.py, tests/gateway/test_bot_snapshot.py, tests/im_connector/test_outbound_runner_snapshot.py, tests/console_channel/test_channel_bots_api.py, tests/gateway/test_readyz.py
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

- [ ] 核对正常启动只取一轮，稳定多页后每轮仅首页，对照 Console 查询及逻辑块。
- [ ] 覆盖作用域切换和错误恢复，不能将旧作用域的配置交给新主体。
- [ ] 双连接在摘要与页读取之间轮换凭据或更新路由，整页数据与版本须一致。另在跨页期间变更非首页记录，混合版本整轮丢弃，下次完整应用。用脱敏版本核对实际路由，不记录凭据。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-047: 按声明渠道管理入站消费与 Webhook 连接生命周期

- **Status**: draft
- **Depends**: TASK-046
- **Source**: agent-loop-performance.backend.design.md#3314-长流与空闲开销--feat-16, agent-loop-performance.backend.design.md#36-接口与演进, agent-loop-performance.backend.design.md#37-失败副作用与并发
- **Scenarios**: B-07
- **Spec-Refs**: arch/harness-arch#RULE-002, im/harness-im#RULE-im-002, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/main.py, apps/im-gateway/src/muad_im_gateway/channels/webhook.py, apps/im-gateway/src/muad_im_gateway/channels/registry.py, tests/gateway/test_webhook_channel.py, tests/gateway/test_channel_registry.py, tests/gateway/test_readyz.py, tests/gateway/test_capacity_webchat_gateway_wiring.py, tests/architecture/test_im_gateway_boundaries.py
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

- [ ] 比较无流量时的入站读取、Redis、CPU 与连接。验证启用时普通和停止分片均正常。
- [ ] 用隔离 HTTP 接收端核对连接复用、无跨请求鉴权或 Cookie 泄露及真实送达。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-048: 对照三组构建并核验完整链路与发布条件

- **Status**: draft
- **Depends**: TASK-045, TASK-047
- **Source**: agent-loop-performance.backend.design.md#37-失败副作用与并发, agent-loop-performance.backend.design.md#38-自动验证, agent-loop-performance.backend.design.md#41-生产副本和预检, agent-loop-performance.backend.design.md#42-性能对照与判定, agent-loop-performance.backend.design.md#43-发布监控与回退, agent-loop-performance.backend.design.md#5-风险与依赖, agent-loop-performance.frontend.design.md#4-验证与风险
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, S-06, S-07, E-01, E-02, E-03, E-04, E-05, E-06, E-07, B-01, B-02, B-03, B-04, B-05, B-06, B-07
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-014, im/harness-im#RULE-015, im/harness-im#RULE-017, im/harness-im#RULE-006, auth/harness-auth#RULE-auth-003, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: tests/capacity/driver.py, tests/capacity/metrics.py, tests/capacity/report.py, scripts/capacity/loadgen.py, scripts/capacity/PLAYBOOK.md, scripts/capacity/REPORTING.md, tests/capacity/test_capacity_webchat_load_driver.py, tests/capacity/test_capacity_webchat_capacity_report.py, tests/capacity/test_capacity_webchat_baseline.py, tests/capacity/test_capacity_webchat_http_probes.py, tests/capacity/test_capacity_tooling.py, tests/architecture/test_capacity_webchat_live_topology.py, tests/agent_worker/test_scheduled_task_hardening_gate.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loop-048",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--require-db", "--require-migrations", "--", "--tb=short", "-rs",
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
  }
]
```

### Description

FEAT-01 至 FEAT-16 · API-01 至 API-14 · NFR-01 至 NFR-06。复用 005 固定的 A、030 冻结的 B 与完整候选 C，锁定采集器和输入，按 §4.1–4.3 复核 030 的 A/B 证据，在隔离等价集群分时交替实测 B/C、C/B 和 A/C、C/A。仅当两构建、环境、采集器、输入与判定口径的摘要均匹配且原始轮次证据完整时复用 A/B，否则按原矩阵交替重测 A/B、B/A。逐对、逐场景单独报告结果。

- **Invariants / Failure cases**　INV-01 至 INV-18，RISK-01 至 RISK-06。逐项回放 §3.7 的执行和入口故障，对照持久终态、收件、分项、身份、可见数据与页面状态。保留失败轮、超时、未处理输入和排空。证据不齐、方向不稳或任何场景回退均不得判通过。
- **Verification**　TC-01 至 TC-20，覆盖全部 21 个场景。声明测试必须拒绝旧证据错用、基线重复计功、缺构建、漏进程、漏停止、重复收件、单条变慢、漏算刷新和逻辑块不降。真实性能、故障与全部人工旅程另行执行。按同一有效工作量核算，原版漏处理另列正确性。
- **Non-goals / Compatibility**　不在生产压测或发布，不用阶段收益相互抵消。10 倍单列为挑战。模拟收件、声明测试与人工真实渠道验收分列。

### Checklist

- [ ] A/B 与 A/C 复核 030 的完整执行矩阵、两端成功吞吐提升与每次成功 PG 逻辑块下降、空闲后 8 条到期至完成 P95 下降，空闲和固定到达压力不升。
- [ ] B/C 与 A/C 复核长流满载停止开始处理 P95 下降，8 助手千条计划首页 15 条加徽标每次成功的下游 PG 逻辑块下降。核对单助手、已读 1/2/10 条、普通对话、慢卷、进度和资源回收。
- [ ] 核对成功率和吞吐不降，错误率、分段与端到端 P50/P95/P99 不升。交叉核对采样边界、授权、回执、刷新、PG、Redis、CPU、内存、队列和真实 WebChat、企微记录。
- [ ] 演练停写、排空、核实未知投递、停止分片切换、旧键过期与成组回退。异常时暂停放量，保留安全修复与原事实。人工结果逐项填入场景文档，缺项明确责任人与复跑条件。
- [ ] 重放双副本接管、错误受理分类、旧停止、跨命令换件、双窗口建流间隙、任务页误读、撤权回答、异常修订与并发换页。驱动不得把 ready 计作通知。核对深链请求、真实浏览器校准成本、分池成功等待与峰值。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行
