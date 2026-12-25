---
{"version":1,"requirement":"schedule-snapshot-schema-and-tool-prompts"}
---
# Tasks: 定时任务快照校验与平台工具提示词

[PRD](schedule-snapshot-schema-and-tool-prompts.prd.md) · [设计 v0.2](schedule-snapshot-schema-and-tool-prompts.design.md) · [人工场景](schedule-snapshot-schema-and-tool-prompts.scenarios.md)

按设计 §4 先验证 P0 校验、准入和查询，再在相同 P0 构建上单独比较 P1 文案。TASK-002 与 TASK-003 共用 `schedule_admission.py`。查询和文案均可单独回退，P1 不阻塞 P0 发布。

- **对照与测试**　首次改动前保留可重现的工作树、负载及环境记录，供 TC-04 对照。复用现有夹具和测试入口，新增用例标明层级。只用合成数据、隔离 PostgreSQL 和 Redis。真实服务测试单独运行，先排除残留进程。跳过用例不算通过。
- **验收边界**　`task finish` 只验证各项声明测试。TC-04 性能与 TC-07 真实模型评测在对应任务的 Verification 记录实测结果、条件或缺项，未验证不得判定相应目标达标。浏览器场景按原文人工复核。
- **共同约束**　沿用现有模块与强类型，函数单一职责且不超过 50 行。保留租户隔离、显式错误处理和事务边界。无迁移、回填、双写、兼容层或新增配置。保留历史记录和临时修订 11，不自动恢复、重放或修改生产计划。

## TASK-001: P0 · 快照 v4 只豁免合法参数声明，统一安全异常

- **Status**: done
- **Depends**:
- **Source**: schedule-snapshot-schema-and-tool-prompts.design.md#31-复用-v4-校验和异常出口, schedule-snapshot-schema-and-tool-prompts.design.md#4-发布与回退
- **Scenarios**: S-01, E-01
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001, secret/harness-secret#RULE-secret-001, secret/harness-secret#RULE-001, logging/harness-log#RULE-log-001, artifact/harness-skill#RULE-004, mcp/harness-mcp#RULE-mcp-002, arch/harness-arch#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/contracts/src/muad_contracts/scheduling.py, packages/contracts/src/muad_contracts/snapshot.py, packages/contracts/src/muad_contracts/skill_invocation.py, tests/contracts/test_scheduled_v2_contracts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "snapshot-v4",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/contracts/test_scheduled_v2_contracts.py::TestSnapshotV4",
      "tests/contracts/test_scheduled_v2_contracts.py::TestSkillInvocationContract",
      "tests/agent_worker/test_scheduled_v2_snapshot.py::test_agentic_snapshot_freezes_dependencies_and_readonly_memory",
      "tests/agent_worker/test_scheduled_v2_snapshot.py::test_snapshot_never_embeds_model_secrets",
      "tests/agent_worker/test_scheduled_v2_snapshot.py::test_snapshot_over_limit_is_a_permanent_failure"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

落实 FEAT-01、FEAT-03 的契约部分与 NFR-SEC-01、NFR-COMPAT-01。构建和读回共用 `TaskExecutionSnapshotV4._no_secrets`。在 `_reject_secret_keys` 原有遍历中辨别声明，在 `snapshot.py` 统一转换安全异常。

- **Invariants / Failure cases**　§3.1 的 INV-01、INV-02、INV-03，RISK-01、RISK-02。仅从 Skill 调用契约、工具 `input_schema` 和 MCP 的两种 schema 字段沿合法子结构下钻。仅放行 `properties` 的直接成员名。定义、默认值、示例和普通数据继续扫描，错误形状按普通数据处理。
- **Verification**　TC-01、TC-02、TC-05 对应 S-01、E-01。四入口逐一覆盖全部禁键和嵌套组合。对比合法旧输入的规范字节、`snapshot_bytes` 和哈希。用非法版本、类型及动态父键验证无原值、原异常文本或异常链外泄。
- **Non-goals / Compatibility**　不新增解析器、不按后缀豁免、不跟随 `$ref`，不改 v4 形状、上限、导入约束、调用参数校验或凭据归属。

### Checklist

- [x] 复审 · 四个入口逐项反查混合类型、错误节点和非法同级元素，验证无禁键免契约解析、多处禁键只校验一次。
- [x] 先在 `TestSnapshotV4` 复现合法声明误拒，再验证构建、序列化、加载均保留名称与说明。覆盖数组、组合、布尔定义和 MCP 双字段。
- [x] 反查伪造路径、属性内部数据、模型、Agent、MCP 头、非契约 frontmatter、策略、上下文和实参。保留真实禁键及超限拒绝回归。
- [x] 复用已有结构约束，一次线性扫描，只在失败时格式化路径。`ScheduleSnapshotInvalid` 仅带固定分类和安全路径，动态键写 `*`，无额外 I/O。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T13:27:15.771Z] started tests=0794580a513d
- [2026-12-25T14:50:49.710Z] reopen: 2026-12-25 代码审查退回，按原设计补充整改和验证

### Verification

- 复审 · 先以原实现复现 14 例非法放行，整改后四入口 × 四形状均拒绝。21 个 Skill 各 24 个参数、6,732 字符 prompt，同进程 11 轮交替，argv 扫描 255.18→143.60 µs、读回 437.21→325.03 µs、构建 2,499.90→2,493.25 µs。stdin 和嵌套声明三项中位数同样下降。
- 合成探针的四入口 × 八禁键从 32 项误拒降至 0。Draft、Fire、Resume 接受合法声明，模型参数赋值仍永久拒绝。三类异常均无合成标记。对照工作树 `3cc7ea45` 及其本地改动，固定旧样本规范 JSON 逐字节一致，字节数与哈希一致。
- 2026-12-25T13:33:56.812Z PASS commands=1/1 executed=1 deduped=0 elapsed=52747ms tests=0794580a513d head=3cc7ea459d5d dirty=1
  - snapshot-v4 PASS exit=0
- 2026-12-25T14:55:29.977Z PASS commands=1/1 executed=1 deduped=0 elapsed=59090ms tests=0794580a513d head=3cc7ea459d5d dirty=1
  - snapshot-v4 PASS exit=0
## TASK-002: P0 · 打通跟随授权的准入、恢复与失败诊断

- **Status**: done
- **Depends**: TASK-001
- **Source**: schedule-snapshot-schema-and-tool-prompts.design.md#31-复用-v4-校验和异常出口, schedule-snapshot-schema-and-tool-prompts.design.md#34-不变量与失败处理
- **Scenarios**: S-01, S-02, E-01, B-02
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001, secret/harness-secret#RULE-secret-001, secret/harness-secret#RULE-001, logging/harness-log#RULE-log-001, auth/harness-auth#RULE-auth-001, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-006, worker/harness-worker#RULE-009, worker/harness-worker#RULE-011, artifact/harness-skill#RULE-004, api/harness-api#RULE-api-001, api/harness-api#RULE-001, api/harness-api#RULE-002, api/harness-api#RULE-003, api/harness-api#RULE-004, test/harness-test#RULE-test-001, test/harness-test#RULE-002, test/harness-test#RULE-003
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/application/agentic/snapshot.py, tests/agent_worker/test_scheduled_v2_snapshot.py, tests/agent_worker/test_scheduled_v2_drafts.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_schedule_bad_revision_isolation.py, tests/agent_worker/test_scheduled_v2_observability_metrics.py, tests/agent_worker/test_scheduled_agent_turn_e2e.py, tests/console_skill/test_import_api.py, tests/console_internal/test_scheduled_v2_admission_materials.py, tests/acceptance/task_schedule/test_schedules.py, tests/acceptance/task_schedule/environment.py, packages/contracts/src/muad_contracts/scheduling.py, apps/agent-worker/src/muad_agent_worker/application/schedule_lifecycle.py, apps/agent-worker/src/muad_agent_worker/scheduler/client.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, tests/contracts/test_scheduled_v2_contracts.py, tests/agent_worker/test_scheduled_v2_lifecycle.py, tests/agent_worker/test_execution_outcomes.py, tests/agent_runtime/test_schedule_authoring_compiler.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_worker/test_schedule_channel_admission.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "admission",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/contracts/test_scheduled_v2_contracts.py",
      "tests/agent_worker/test_scheduled_v2_fire.py",
      "tests/agent_worker/test_schedule_channel_admission.py",
      "tests/agent_worker/test_scheduled_v2_lifecycle.py",
      "tests/agent_worker/test_execution_outcomes.py",
      "tests/agent_runtime/test_schedule_authoring_compiler.py",
      "tests/console_skill/test_import_api.py::test_import_persists_invocation_contract",
      "tests/console_internal/test_scheduled_v2_admission_materials.py",
      "tests/agent_worker/test_scheduled_v2_snapshot.py",
      "tests/agent_worker/test_scheduled_v2_drafts.py",
      "tests/agent_worker/test_scheduled_v2_confirm.py",
      "tests/agent_worker/test_schedule_bad_revision_isolation.py",
      "tests/agent_worker/test_scheduled_v2_observability_metrics.py",
      "tests/agent_worker/test_scheduled_agent_turn_e2e.py",
      "tests/agent_worker/test_scheduler.py::test_invalid_template_is_a_permanent_admission_failure"
    ],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "schedule-http",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/acceptance/task_schedule/test_schedules.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

落实 FEAT-02、FEAT-03 与 NFR-OBS-01。沿用 `ScheduleDraftPreflight.run` 和 `ScheduleAdmissionService.admit`，预检、确认、触发和恢复复用同一校验逻辑，每次按当前授权重新准入。复用 `classify_failure` 与 `structured_log_fields`，从产生错误的位置记录阶段与安全原因。

- **Invariants / Failure cases**　§3.1、§3.4 的 INV-02、INV-03、INV-05、INV-06、INV-07，RISK-01、RISK-02。禁键保持永久 `SCHEMA_INCOMPATIBLE` 和 `UPDATE_SCHEDULE_DEPENDENCY`。超限保留 `SNAPSHOT_TOO_LARGE`。不改变错误优先级、临时重试、`schedule_admission_failed` 的码与 `permanent` 或指标维度。
- **Verification**　TC-03、TC-04、TC-05。S-01、S-02 对照跟随授权与显式清单。B-02 检查确认与拒绝重放。E-01 检查永久拒绝。自动化分别注入修订解析、模板、物料、快照构建与加载错误，核对历史码、Draft 与 Resume 修复动作及脱敏日志。用唯一合成值反查日志、异常、响应、事件、审计、快照和模型输入，保留原有无密断言。
- **Non-goals / Compatibility**　不改 Console 解析策略、对外协议、UI、调度状态机或调用次数。§4 上线前运维须确认旧 Worker 已退出。回退校验前排查待执行、运行、等待和重试快照，遇新放行声明由修复版处理完或向前修复。

### Checklist

- [x] 复审 · 工具声明统一校验，物料错误在准入边界规范化，预算和响应结构错误安全收尾。损坏的冻结执行零重试。预检与恢复按实际槽位渲染。
- [x] 在现有导入用例参数化同名声明，验证有效技能解析往返。复用 `test_schedules.py` 的真实 HTTP、存储与 Worker，补 `AGENTIC`、`tools_allow=[]` 和未选用技能的组合。分步有界等待触发、执行及交付，恢复测试依赖。
- [x] 预检失败不留新草稿，预检无执行或投递。确认重新检查依赖，锁内校验身份、有效期、版本及动作。未发布、已拒绝、漂移、并发和回滚重放不能误建计划。回归 REMINDER 与固定技能。
- [x] 在 `test_scheduled_v2_snapshot.py` 用同一修订分别走 Fire 和 Resume 准入。合法声明通过，非声明禁键拒绝且零执行。用 `load_frozen_execution` 验证落库内容，非法快照或哈希篡改在执行前失败，不再解析当前依赖。
- [x] 用 `source/error_type/reason` 区分同码失败。只处理预期异常，不透传 `str(exc)`、输入值、模板正文、动态键或调用栈。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T13:34:14.265Z] started tests=aa89b3864a38
- [2026-12-25T14:50:49.665Z] reopen: 2026-12-25 代码审查退回，按原设计补充整改和验证

### Verification

- 复审 · 验证含换行的错误码不进入 Draft、Fire、日志和事件，正式修复动作保留。对照短提示词通过、长提示词预检与恢复及触发均超限。按任务唯一渠道会话、最终消息键和工具审计核实投递。
- 补充导入、物料展开、跟随授权、显式工具清单、拒绝与冻结读取的自动化。用随机标记校验修订、模板、物料、快照构建和读回的异常及格式化日志。真实 HTTP 栈使用本地模型和渠道探针，按租户核查事件和审计，分别等待创建、终态和投递。运行结果见下方。
- 2026-12-25T13:42:22.458Z FAIL commands=0/2 executed=1 deduped=0 elapsed=128677ms tests=aa89b3864a38 head=3cc7ea459d5d dirty=1
  - admission FAIL exit=2
  - schedule-http NOT-RUN
- 2026-12-25T13:45:06.838Z FAIL commands=1/2 executed=2 deduped=0 elapsed=132306ms tests=aa89b3864a38 head=3cc7ea459d5d dirty=1
  - admission PASS exit=0
  - schedule-http FAIL exit=2
- 2026-12-25T13:47:54.856Z PASS commands=2/2 executed=2 deduped=0 elapsed=124979ms tests=aa89b3864a38 head=3cc7ea459d5d dirty=1
  - admission PASS exit=0
  - schedule-http PASS exit=0
- 2026-12-25T15:07:07.778Z PASS commands=2/2 executed=2 deduped=0 elapsed=289768ms tests=e58dc9e814c3 head=3cc7ea459d5d dirty=1 tests-changed
  - admission PASS exit=0
  - schedule-http PASS exit=0
## TASK-003: P0 · Fire 和 Resume 共用修订读取列，验证数据库 I/O 下降

- **Status**: done
- **Depends**: TASK-002
- **Source**: schedule-snapshot-schema-and-tool-prompts.design.md#32-fire-与-resume-共用修订列降低数据库-io, schedule-snapshot-schema-and-tool-prompts.design.md#34-不变量与失败处理, schedule-snapshot-schema-and-tool-prompts.design.md#6-验收与回归
- **Scenarios**: S-01, S-02, E-01
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001, auth/harness-auth#RULE-auth-001, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-006, time/harness-time#RULE-time-001, time/harness-time#RULE-002, test/harness-test#RULE-test-001, test/harness-test#RULE-002, test/harness-test#RULE-003
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, tests/agent_worker/test_schedule_precheck_batch.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_worker/test_scheduled_v2_lifecycle.py, tests/agent_worker/test_schedule_channel_admission.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/scheduled_turn.py, apps/agent-worker/src/muad_agent_worker/worker/assembly.py, tests/agent_worker/test_scheduled_agent_turn.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_scheduled_agent_turn_e2e.py, tests/agent_worker/test_workspace_assembly.py, packages/contracts/src/muad_contracts/snapshot.py, tests/agent_worker/test_agentic_mcp_budget.py, tests/contracts/test_scheduled_v2_contracts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "revision-io",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_agentic_mcp_budget.py",
      "tests/contracts/test_scheduled_v2_contracts.py",
      "tests/agent_worker/test_scheduled_agent_turn.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_scheduled_agent_turn_e2e.py",
      "tests/agent_worker/test_workspace_assembly.py",
      "tests/agent_worker/test_scheduled_v2_fire.py",
      "tests/agent_worker/test_scheduled_v2_lifecycle.py",
      "tests/agent_worker/test_schedule_channel_admission.py",
      "tests/agent_worker/test_schedule_precheck_batch.py",
      "tests/agent_worker/test_schedule_bad_revision_isolation.py",
      "tests/agent_worker/test_schedule_hardening_concurrency.py::test_two_scheduler_replicas_concurrently_claim_without_duplicate_execution",
      "tests/agent_worker/test_schedule_hardening_concurrency.py::test_expired_claim_lease_before_write_rolls_back_zero_business_rows",
      "tests/agent_worker/test_schedule_hardening_concurrency.py::test_expired_lease_after_quota_advisory_lock_wait_rolls_back_zero_writes",
      "tests/agent_worker/test_schedule_hardening_faults.py::test_multi_slot_fire_conflict_rolls_back_entire_plan_and_marks_attention",
      "tests/agent_worker/test_scheduler.py::test_due_backlog_drains_at_one_moment_with_one_settings_fetch"
    ],
    "timeout": 480,
    "parallel": false
  }
]
```

### Description

落实 FEAT-02、NFR-PERF-01。在 `RevisionDelivery` 所在模块封装 §3.2 的 12 个修订列，`_scan_statement` 和 `load_revision_delivery` 复用同一 `load_only(..., raiseload=True)`。保留连接、租户和软删过滤、路由状态、排序与分页。

- **Invariants / Failure cases**　§3.4 的 INV-02、INV-06、INV-07。锁外重验当前授权和契约。锁内 Fire 复核租户、修订、槽、租约与配额，Resume 复核状态、配置版本和修订。过期结果作废，写入冲突整笔回滚，重复领取按槽去重。永久拒绝记 `FAILED_ADMISSION`，周期需关注，单次结束。
- **Verification**　TC-04 对应 S-01、S-02、E-01。用真实 PostgreSQL 和现有 SQL 监听核对两条查询的返回列，各一次查询。覆盖三种模式、`PUSH/NONE`、空修订、授权变化、失效路由、双调度器和租约失效。查询会话关闭后仍可消费修订，无延迟补查。
- **Non-goals / Compatibility**　不改写入、历史、详情、锁序或事务，不加缓存，不复用旧授权结果。查询列可独立回退。

### Checklist

- [x] 复审 · 一次执行只验一次快照，SkillRunner 及恢复补建子任务复用已验证对象。计划与冻结修订只联查六列，错配拒绝。封存时只对规范文本编码一次，覆盖 UTF-8 和位数进位边界。
- [x] 同一修订先成功，再加入合法声明继续成功。恢复旧失败时保留历史、修订和配置版本，只有未来槽创建一个根执行，不补跑。冲突不覆盖，拒绝时周期状态不变，单次结束。
- [x] 断言不取 `normalized_goal` 和 `preflight_json`，不漏执行输入。按 §3.2 对照长短文本，分冷热缓存记录返回字节、逻辑读与实际读。长文本字节和逻辑读均下降，短文本字节下降且逻辑读不增。
- [x] 按 §6 复用 `scripts/verify_scheduled_task_hardening_baseline.py` 的 `compare_scenario_documents`，本次传 `policy={"latency_tolerance_fraction": 0}`。同环境同负载比较单次、同用户突发、多用户突发与配额跳过，按槽统计，成功、拒绝和跳过分开。仅比较两版走相同结果路径的样本。
- **未通过全链路零回退验证**　对照改动前数据，SQL、事务、共享块读取、WAL、数据库耗时和 P95/P99 不增，吞吐不降。额外核对物料调用不增、字段翻倍及近上限快照构建和读回开销。缺样或回退不通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T13:48:01.428Z] started tests=670f3d4f5db6
- [2026-12-25T14:50:49.621Z] reopen: 2026-12-25 代码审查退回，按原设计补充整改和验证

### Verification

- 复审 · 同进程交替 11 轮，67,030 B 的 21 个 argv Skill 快照，扫描、读回、构建中位耗时分别 263.68→147.99、453.86→338.27、2,428.14→1,303.20 μs。stdin 和嵌套组同向。空技能对照中，旧版对旧版在同用户场景也复现每槽 WAL 22,507→22,543.13 B。保留原阈值和全部测量。
- 复审 · 保留恢复补建异步子任务前的归属检查，初次执行的 checkpoint、计划和修订、历史读取从六次 SELECT 减为三次。空技能同用户突发按累计墙钟为 77.04→79.80 槽/s，21 技能组为 72.32→72.89，后者同用户和多用户突发均通过既定对照。TC-04 仍未通过，空技能多用户累计吞吐 114.90→109.60，21 技能配额跳过 56.73→55.93，部分 WAL、命中或延迟上升。各轮结果保留于 .data/schedule-snapshot-schema-and-tool-prompts/review/perf/。
- TC-04 采用保留的旧工作树与本次 ORM 真实 SQL，FROM 起逐字一致，最终语句与测量语句逐字一致。一次性 PostgreSQL 15.18，32 条扫描 / 单条恢复。40 字符时二进制返回 22,133→10,933 / 598→248 B，热命中 4→4 / 3→3，冷命中+读入 17+1→17+1 / 0+3→0+3。6,732 字符时 878,709→225,077 / 27,366→6,940 B，热命中 400→133 / 16→8，冷命中+读入 313+124→104+66 / 28+11→22+9。热缓存均无读入，冷缓存仅重启隔离实例，不清宿主缓存。
- 全链路首轮按槽对比有回退，单次和两种突发吞吐分别 45.56→38.75、86.75→66.71、106.37→80.77。固定部分的查询表达式已改为共用，扫描语句装配及生成缓存键中位耗时 137.66→97.59 μs。最终零容差对照单列，声明测试通过不代表性能达标。
- TC-04 **未通过**。复用调度基线采集器和比较函数，隔离 PostgreSQL 15.18、Redis 6.2.20，真实 SchedulerLoop，物料客户端用固定替身。同一实例两个空库，各 6 轮，按秒错开并轮换先后。每版 150 成功、30 配额跳过、60 禁键拒绝。SQL、事务、物料调用和共享块读入未增，配额跳过通过。同用户突发吞吐 106.85→95.43 槽/s，P95 与 P99 均为 95.88→103.96 ms。拒绝吞吐 107.32→85.24 槽/s，两项延迟均为 89.83→115.84 ms。单次和多用户吞吐提升，但每槽 WAL 分别增加 1.87 B 和 104.27 B。未调整写入、锁或事务。
- 64 至 4,096 个声明按倍增测构建和读回。近上限 256,769 B 的中位耗时分别为 11,162→10,998 μs 和 1,842→1,819 μs，部分小样本构建有 2–11 μs 上浮。完整对照和实测条件留在本机 `.data/schedule-snapshot-schema-and-tool-prompts/report.md`。
- 另加旧版复测对照，三个隔离库轮换六种顺序。旧版与自身比较时 5 个场景中 4 个也触发零容差告警。按旧版 / 新版 / 旧版复测顺序，同用户突发吞吐为 76.34 / 62.64 / 66.80 槽/s，P95、P99 为 128.00 / 151.12 / 146.56 ms。拒绝组此次通过。保留两次测量，不放宽标准。
- 2026-12-25T13:55:53.093Z PASS commands=1/1 executed=1 deduped=0 elapsed=108672ms tests=670f3d4f5db6 head=3cc7ea459d5d dirty=1
  - revision-io PASS exit=0
- 2026-12-25T15:24:07.920Z PASS commands=1/1 executed=1 deduped=0 elapsed=261573ms tests=47864cd93469 head=3cc7ea459d5d dirty=1 tests-changed
  - revision-io PASS exit=0
## TASK-004: P1 · 精简交互和定时工具提示词，验证路由与交付

- **Status**: done
- **Depends**: TASK-003
- **Source**: schedule-snapshot-schema-and-tool-prompts.design.md#33-平台提示词只在已有装配点去重, schedule-snapshot-schema-and-tool-prompts.design.md#6-验收与回归
- **Scenarios**: S-01, B-02
- **Spec-Refs**: snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-002, secret/harness-secret#RULE-secret-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-009, worker/harness-worker#RULE-011, worker/harness-worker#RULE-016, artifact/harness-skill#RULE-001, artifact/harness-skill#RULE-005, artifact/harness-skill#RULE-007, artifact/harness-skill#RULE-009, api/harness-api#RULE-005, time/harness-time#RULE-001, time/harness-time#RULE-003, test/harness-test#RULE-test-001, test/harness-test#RULE-002
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, packages/agent-tools/src/muad_agent_tools/shared/execute.py, apps/agent-worker/src/muad_agent_worker/application/agentic/turn_result.py, packages/agent-core/src/muad_agent_core/prompt/unattended.py, tests/agent_core/test_prompt_builder.py, tests/agent_core/test_prompt_unattended_contract.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_worker/test_scheduled_agent_turn.py, tests/agent_worker/test_schedule_intent_golden.py, tests/agent_runtime/test_async_skill_preflight.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/agent_runtime/test_runner_executor.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "platform-prompts",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_runner_executor.py::test_async_skill_after_user_answer",
      "tests/agent_runtime/test_runner_executor.py::test_answering_three_uses_original_default_after_console_change",
      "tests/agent_runtime/test_async_skill_preflight.py",
      "tests/agent_runtime/test_human_question_single_delivery.py",
      "tests/agent_core/test_prompt_builder.py",
      "tests/agent_core/test_prompt_unattended_contract.py",
      "tests/agent_runtime/test_scheduled_v2_intent_tools.py",
      "tests/agent_runtime/test_schedule_authoring_compiler.py",
      "tests/agent_runtime/test_schedule_promotion.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_runtime/test_workspace_shell_tool.py::test_workspace_lists_authorized_sessions_with_lazy_host_transport",
      "tests/agent_worker/test_schedule_intent_golden.py",
      "tests/agent_worker/test_schedule_tool_policy.py",
      "tests/agent_worker/test_scheduled_agent_turn.py",
      "tests/agent_worker/test_scheduled_agent_turn_e2e.py",
      "tests/agent_worker/test_worker_execute_router.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py::test_ask_user_tool_stages_human_question"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

落实 FEAT-04。按 §3.3 只在 `_schedule_specs`、`_execute_description`、`record_result` 描述和 `UNATTENDED_CONTRACT` 去重。先复现交互 AGENT 与定时 AGENTIC 的装配基线，再逐处缩减。

- **Invariants / Failure cases**　INV-04、INV-05，RISK-03、RISK-04。工具顺序、名称、schema、处理函数、权限、并发和重试不变。结果未知时保留回执，不盲重试。`multi_tool` 不能推出无人值守。保留交付、租约释放、工作区清理、纠错和凭据保护提示。
- **Verification**　TC-06 覆盖结构指纹、必要短语和行为，TC-07 按 S-01、B-02 及 §6 的模型样本配对评估。两组都含 P0 修复，固定模型、采样、时区、授权和输入，使用独立会话。任一语义或性能回退即修复或撤回对应文案。
- **Non-goals / Compatibility**　不改业务 prompt、Agent 指令、Skill 包、提示长度上限、目录截断与分页、语言时区、压缩、交付实现或模型配置，不增加模型往返。

### Checklist

- [x] 复审 · 补充确认、拒绝两种独立脚本输入，核验真实 Run 挂起、同 Run 恢复、入库的参数和派发次数。
- [x] 三种提案共用预览与另轮确认规则，渠道沿用 `delivery`。验证三类意图、缺参澄清、更新继承、显式推送、提升复用成功调用。拒绝最新预览后不能确认它或回退确认旧提案。
- [x] 保留交互 ASYNC 一次确认、草稿隔离、工作区审批策略、授权会话与纠错。无人值守保留时间范围、数据缺失阻断、空查询、无变化抑制正文且保留附件，禁止挪用旧数据或声称已送达。
- [x] 按 §3.3 记录前后 UTF-8 字节及装配开销。交互低于 24,329 字节，定时低于 5,247 字节，各变体字节和装配开销不增，工具结构指纹不变。
- [x] 记录首轮模型样本量、路由、首次参数和业务动作，漏调计失败。首轮结论限于首轮。
- **TC-07 独立验收**　配对评估 ASYNC 发问、确认、拒绝与同一 Run 恢复。脚本只验证执行链路，预置问题的样本单列。缺少端到端成功率证据时 P1 不判通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T13:56:08.733Z] started tests=c1680ac0902a
- [2026-12-25T14:50:49.576Z] reopen: 2026-12-25 代码审查退回，按原设计补充整改和验证

### Verification

- 复审 · **TC-07 未通过**。本机 Qwen2.5-Coder-14B，原版和交付版各 10 个独立 Run，各 19 次真实模型调用。同一份系统说明、各自 35 个工具的原文、固定采样。两种自然请求每版 4 次都没有进入工具挂起，直接执行时错误携带 `timeout_sec`，要求确认时只发了文本。两版实际收到的普通确认均为 0/2 成功，已收到的拒绝均为 3/3 安全结束。明确给定合法参数的独立对照均为 1/1 提交成功，预置提问单列。无业务强制授权改动，提交仅验证到隔离库的 SUBMIT 命令。逐轮记录见 `.data/schedule-snapshot-schema-and-tool-prompts/review/models/report.md`。
- 复审 · 使用真实 PostgreSQL、HumanQuestion、AgentRunnerExecutor、工具注册表、DurableTaskSubmitter 和提交事务，拦截外部派发。真实模型行为另行记录。
- TC-06 交互固定文案 24,329→23,043 B，定时 5,247→4,809 B。关闭平台会话、交互无路由及定时显式技能清单等共六种组合，工具名、顺序与参数 schema 的结构指纹一致。实际注册表导出文案，同进程交替 30 组。主样本装配与请求序列化中位数 194.27→190.02 μs、44.88→40.73 μs，四种变体也下降。
- TC-07 本地 Qwen2.5-Coder-14B MLX 4-bit，同一 P0 修复、工具授权、时区和合成输入，独立对话配对，温度 0、top_p 1、seed 1225。按路由正确 / 首次参数通过 / 首轮业务动作正确计，交互 10 例为 3→6 / 2→4 / 1→2，定时 2 例均为 2→2。漏调计失败，核对 schema、调度编译及 ASYNC 超时限制。最终模型输入与实测的 `after` 逐字节相同。
- 只观测模型首轮动作，没有执行模型命令。原版与交付版均有异步未确认即请求执行、携带不支持的 `timeout_sec`、漏调和时间表达式错误。已撤回两份可能产生合法未确认执行参数的候选文案。小样本无单例指标回退，不能代表端到端成功率或证明已强制确认。原始样本和分组评分在本机 `.data/schedule-snapshot-schema-and-tool-prompts/models/`。
- 2026-12-25T14:17:58.372Z PASS commands=1/1 executed=1 deduped=0 elapsed=82001ms tests=c1680ac0902a head=3cc7ea459d5d dirty=1
  - platform-prompts PASS exit=0
- 2026-12-25T15:27:31.659Z PASS commands=1/1 executed=1 deduped=0 elapsed=105977ms tests=c2ad9b95c71f head=3cc7ea459d5d dirty=1 tests-changed
  - platform-prompts PASS exit=0
