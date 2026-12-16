---
{"version":1,"requirement":"runtime-pg-io-reduction"}
---

# Runtime PG IO 优化与 Redis 控制面

[PRD](runtime-pg-io-reduction.prd.md) · [后端设计](runtime-pg-io-reduction.backend.design.md) · [人工验收](runtime-pg-io-reduction.scenarios.md) · [基线](baseline/current-baseline.md)

TASK 按依赖顺序推进：001/002 为基线与契约，003/004 为直接升级迁移基础，005–010 为消息控制与证据/恢复核心，011–017 为事务边界、读路径、事件、Draft、后台循环与收尾，018 为强制性能门禁与最终证据，019 为 500 执行槽位口径下的模型控制主动清理吞吐/保留量上限/恢复加固与证据路径收口（设计见后端设计 §3.5 v0.8/v0.9）。设计与场景回溯：FEAT-01→002/003/005–010；FEAT-02→008/015/016；FEAT-03→004/011–015/017；FEAT-04→015/017；FEAT-05→001/003/004/018；DR-001–017 与 RISK-01–09 均落在对应 TASK 的 Description/Checklist/Scenarios/Tests 中。

## TASK-001: 性能基线、探针与强制门禁采集

- **Status**: done
- **Depends**:
- **Source**: runtime-pg-io-reduction.backend.design.md#2.5.3 非功能指标, #3.7 质量实现方案; runtime-pg-io-reduction.prd.md#5 非功能需求
- **Scenarios**: S-01, S-02, S-03, S-04, S-07, S-08, B-02, B-03, B-04, B-05, B-06
- **Spec-Refs**: test/harness-test#RULE-test-001, test/harness-test#RULE-001
- **Paths**: scripts/probe_runtime_pg.py, scripts/probe_runtime_redis_control.py, .code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/run_profile_baseline.py, .code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/current-baseline.md, tests/agent_runtime/test_runtime_pg_io_baseline.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "baseline-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_runtime_pg_io_baseline.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

冻结改造前同环境基线，并升级基线采集/比较器，使本需求所有后续任务与最终性能门禁使用同一真实采集口径。已有基线可复用，先核验环境/指标完整性，仅补采缺失项；保留原始样本，禁止用改造后数据覆盖改造前基线；本任务 pytest 只验证采集器/比较器/缺样拒绝与合成样本，真实压测与硬门禁在 TASK-018 执行。目标：PG 逻辑+物理 IO、事务/SQL/WAL/blocks/temp_bytes、长事务、连接池回滚、Runtime/Redis 指标、正常 IO 分阶段预算（配置+证据、renew、完成、API 往返、空闲零查询）、证据 INSERT/UPDATE/清理周期 WAL/索引/HOT、Redis 完整脚本 P50/P95/P99 与同租户最热 master；输出原始 JSON 与可比报告。检查探针不打印凭据且 PG 探针强制只读。

### Checklist

- [x] 在改动任何生产代码前核验已有基线并仅补采缺失项（单 Run 195/193、50×50、长 Draft、Egress+产物、空闲多副本、400/600/800、Redis 故障/PG 断连环境注记），原始改造前样本不可被覆盖；旧 Redis 7.4 仅作历史参考并在 6.2.20 复测。
- [x] 扩展 run_profile_baseline.py 采集/序列化：逻辑与物理 IO、PG/Redis/Runtime 指标、每阶段 SQL/事务、evidence 写入与清理 WAL/索引/HOT、Redis 每调用往返/完整脚本分位/每 master 与同租户最热 master/稳态内存；字段缺失或噪声项可视化标注。
- [x] 实现门禁比较器：单位成功请求 PG 总 IO 下降、主要场景吞吐/成功率/关键延迟无重复退化、不许少审计/事件/功能/并发/提前失败掩盖、Redis 故障与正常性能分开评价；缺失必填样本/指标或基线不一致报告失败而非静默通过。
- [x] 保留并校验 probe_runtime_pg.py / probe_runtime_redis_control.py 的只读、无凭据输出与 Redis 6.2.20 兼容；不连接生产库/生产外部平台。
- [x] 补充 pytest 回归覆盖基线指标 schema/比较器拒绝退化与缺样/正常合成样本通过与探针解析（仅采集器/比较器测试，不替代 TASK-018 真实 A/B）；不把本地数字当生产容量结论；TASK-002 依赖本任务以约束所有生产改造。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "test/harness-test",
    "ref": "RULE-test-001",
    "before": "跨 API/DB/Runtime 的关键流程必须由自动化集成/契约测试覆盖，并明确“不得 mock 的真实边界”（真实 PostgreSQL、真实 Redis 行为、真实 HTTP）；浏览器流程由人工场景（`S-*`/`E-*`/`B-*`）在真实构建产物、真实浏览器和真实服务上验证并记录，E2E 不再是 CI 门禁。单元测试覆盖纯逻辑与状态机，契约测试覆盖枚举/错误码/迁移一致性。",
    "rule": "跨 API/DB/Runtime 的关键流程必须由自动化集成/契约测试覆盖，并明确“不得 mock 的真实边界”（真实 PostgreSQL、真实 Redis 行为、真实 HTTP）；浏览器流程由人工场景（`S-*`/`E-*`/`B-*`）在真实构建产物、真实浏览器和真实服务上验证并记录，E2E 不再是 CI 门禁。单元测试覆盖纯逻辑与状态机，契约测试覆盖枚举/错误码/迁移一致性。 模型控制与存储优化的自动化集成必须跑真实 PostgreSQL 15.x 与 Redis 6.2.20，覆盖 READ COMMITTED 恢复栅栏、PG 证据终态前置校验、ACTIVE/UNKNOWN 对账、缺失 PG 证据预占恢复、管理结算授权顺序与强制性能门禁（单位成功请求 PG 总 IO 明显下降、主要场景吞吐/成功率/关键延迟无重复退化；原始数据/分项完整呈现，必要 evidence/锁分项局部上升计入总成本；近零/噪声项单独解释；Redis 故障与正常性能分开评价）；不得通过减少功能、审计、事件或并发量掩盖退化。",
    "evidence": "PRD NFR-PERF-01/NFR-REL-01、design §2.5.3/§3.7/§4.3：测试真实 PG15/Redis6.2.20 与强制性能门禁口径"
  }
]
```

### Log

- [2026-12-16] created
- [2026-12-16T09:25:47.978Z] started tests=0940ec7a96b0

### Verification

- 尚未执行
- 2026-12-16T09:30:23.012Z PASS commands=1/1 executed=1 deduped=0 elapsed=12275ms tests=0940ec7a96b0 head=8844bd411c99 dirty=1
  - baseline-1 PASS exit=0
## TASK-002: 模型控制 contracts、显式 KEYS 与路由/禁密契约

- **Status**: done
- **Depends**: TASK-001
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 数据设计, #3.6 接口设计, #3.4 模型与不变量; PRD FEAT-01
- **Scenarios**: S-03, S-04, E-01, E-05, E-08, B-01, B-02, B-06
- **Spec-Refs**: model/harness-model, secret/harness-secret, test/harness-test#RULE-test-001
- **Paths**: packages/contracts/src/muad_contracts/model_control.py, packages/contracts/src/muad_contracts/__init__.py, .code-flow/specs/model/harness-model.md, tests/contracts/test_model_control_contract.py, tests/contracts/test_model_control_slot_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "contracts-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/contracts/test_model_control_contract.py",
      "tests/contracts/test_model_control_slot_contract.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

在 contracts 集中定义模型控制 Redis key 命名空间（`muad:modelctl:{{{tenant_id}}}:...`）、显式 KEYS 构造器、compact reservation routing identity 编解码、Lua ARGV 编码与封套错误映射；覆盖 meta/cap/dispatch/lease/reservation/active/workload/live/unknown/settled/leader/wake 与重建 key 清单、同 slot CRC16 校验、值字段/长度边界、禁止动态拼 key 的契约。禁止在 key/value 中存 API key、token、Cookie、凭据或正文；不修改业务端调用方。

### Checklist

- [x] 定义 contracts key builder：所有脚本 key 由显式函数生成，返回 `KEYS` 列表与 routing 拆解；校验所有 key 同一 hash tag/CRC16 slot，拒绝未知/跨租户/跨 slot key。
- [x] 定义路由身份映射（attempt_id、owner_type/owner_id、workload、deployment_id、key_resource_id、quota_group_id、credential_id、Task actor/execution 最小字段）与 reservation 编解码；保留 Lua 对真实 lease 校验所需字段。
- [x] 定义 TTL/保留期字段与解析（不得用被动 TTL 兜底活跃 key；retention_until = max(settled_at+最小保留期, deadline+结算宽限)）、脚本显式 KEYS 与 no-WAIT/INFO guard 契约注释。
- [x] 补充 contracts 回归：slot 合同、编解码 round-trip、非法/缺失字段拒绝、禁密字段扫描；更新架构/配置清单要求的导出，不保留旧 PG 容量 store 的私有 key 构造。
- [x] 同步修订 `.code-flow/specs/model/harness-model.md` Conventions 中 `ModelCapacityService` PG 两短事务/`runtime.model_call_lease` 排空旧机制为 Redis Lua/routing/reserve PG 短事务+证据/Redis live 排空，并补 ✅ 正确机制与 ❌ 旧机制正反例（Spec Delta 仅改 Rules；Convention 在任务内直接修订并在归档审查核对）。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "model/harness-model",
    "rule": "模型实时容量/调度/租约由 Runtime 的 Redis 同租户 hash tag Lua 原子实现；所有脚本访问的 key 必须由 contracts 显式列入 KEYS 且同 slot，脚本内不得动态拼 key；PG 保留模型配置、凭据、不可变审计与精简 model_call_evidence，renew 不写 PG；attempt 幂等只保证至 max(settled_at+最小保留期, deadline+结算宽限)，不得用更晚 deadline 延长或超原 deadline 新预占；Redis 控制态丢失必须按 READ COMMITTED 配置行恢复栅栏与两个 PG 读取集合重建，PG 终态提交前必须校验身份/状态/证据合法，不能依赖提交后的 Lua 拒绝来阻止污染。",
    "evidence": "PRD FEAT-01、design §3.2/§3.4/§3.5/§3.6"
  },
  {
    "id": "DELTA-002",
    "op": "add",
    "target": "secret/harness-secret",
    "rule": "Redis 模型控制 key/value 只允许非密控制字段（容量/dispatch 计数、租约状态/owner/资源标识、routing 最小身份、时间戳、UNKNOWN/SETTLED 索引与 tombstone）；API key、token、Cookie、base64 凭据、消息正文与凭据明文/指纹不得进入任何 Redis 控制 key/value、脚本 ARGV、日志或审计摘要；验收以 Redis key 扫描与 secret canary 反查覆盖。",
    "evidence": "PRD FEAT-01、design §3.5/§3.7 安全与 §3.4 INV-03"
  }
]
```

### Log

- [2026-12-16] created
- [2026-12-16T09:30:32.091Z] started tests=f02cb0914555

### Verification

- 尚未执行
- 2026-12-16T09:33:26.998Z PASS commands=1/1 executed=1 deduped=0 elapsed=3678ms tests=f02cb0914555 head=ad1112cd5461 dirty=1
  - contracts-1 PASS exit=0
## TASK-003: PG 证据表、草稿占用与新增索引迁移基础

- **Status**: done
- **Depends**: TASK-002
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 数据设计（PG 数据变更/索引迁移清单）; PRD FEAT-01/FEAT-03/FEAT-05
- **Scenarios**: S-06, S-08, E-03, E-11, B-03, B-04, B-06
- **Spec-Refs**: persistence/harness-data, model/harness-model, worker/harness-worker#RULE-worker-001
- **Paths**: migrations/versions/0070_runtime_pg_io_control_schema.py, .code-flow/specs/persistence/harness-data.md, tests/migrations/test_runtime_pg_io_migration.py, tests/migrations/test_runtime_pg_io_schema_parity.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/async_tools.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/models/control.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "migration-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/migrations/test_runtime_pg_io_migration.py",
      "tests/migrations/test_runtime_pg_io_schema_parity.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

本任务只做非破坏性新增 schema/ORM 基础：新增 runtime.model_call_evidence（StandardColumnsMixin，PK `id=call_attempt_id`；字段与 open/settled_retention 两 partial 索引；不建 lease_until/重复 reservation/无效全状态 partial）；`control.skill_draft` 增加 `test_lease_owner_token/test_execution_id/test_run_id/test_lease_until` 专用占用字段；新增 artifact 输出登记唯一表达式索引及 canonical/channel/memory/tool_result 等 §3.5 查询匹配 partial/表达式索引。**本任务不删除旧三张模型 live 表/ORM/旧 store，不删除 `last_checkpoint_id`、不替换 run/task running lease 索引或改 fillfactor**：旧控制面表/ORM/调用方/旧 fixture 与旧测试清理统一归 TASK-007（控制面切换同一可验证合入边界），`last_checkpoint_id`/running partial/fillfactor 归 TASK-015（Worker checkpoint/心跳改造）；最终发布仍一次性直接升级，不引入兼容层、双写或 fallback。

### Checklist

- [x] 编写合并后的 0070 migration（生产 0067 经 0068/0069 后到达；含原 0070-0073 全部变更）：新增精简 evidence 表与 open(tenant_id,id) WHERE state IN (ACTIVE,UNKNOWN)、settled_retention(tenant_id,retention_until,id) WHERE state=SETTLED 两 partial 索引；不建 lease_until/重复 reservation/无效全状态 partial；测试空库与带旧三表/旧数据 schema 的升级。
- [x] 新增 Draft 专用占用列、artifact 输出登记唯一表达式索引与 §3.5 查询匹配 partial/表达式索引；保持 StandardColumnsMixin/partial unique/命名约定；快照表 schema 留 TASK-004，旧模型表/ORM 暂保留供 TASK-007 统一切换删除。
- [x] 更新 runtime/control ORM models 与 parity，新增 Evidence 模型；不删旧模型容量/租约 ORM、不删除任何旧表/旧列；核验旧运行时导入与测试仍可正常收集（不因前置删除产生 ImportError）。
- [x] 迁移测试覆盖旧 schema 数据、新增索引存在/谓词、模型 parity、迁移失败/预检；禁止新建 Run/Task 窄租约表，不保留旧表只读 fallback；不对生产库执行测试。
- [x] 同步修订 `.code-flow/specs/persistence/harness-data.md` Conventions 旧的 `runtime.model_capacity`/lease 索引示例与新 evidence/Draft/running 索引口径，补 ✅ 正确与 ❌ 旧机制/退路示例。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "persistence/harness-data",
    "rule": "模型调用压缩证据使用 runtime.model_call_evidence（StandardColumnsMixin，主键直接用 call_attempt_id；只建 open(tenant_id,id) WHERE state IN ('ACTIVE','UNKNOWN') 与 settled_retention(tenant_id,retention_until,id) WHERE state='SETTLED' 两个 partial index；不建 lease_until 轮询索引、重复 attempt/reservation 唯一索引或覆盖全部状态的无过滤 partial index）；不新建 Run/Task 窄租约表，续租靠不含 lease_until 的 running partial 索引与 fillfactor；Draft 测试占用使用 control.skill_draft 专用字段与同行短事务；旧 model_capacity/model_dispatch_state/model_call_lease 随直接升级删除；所有索引遵循 partial/表达式策略并以 EXPLAIN 验证。",
    "evidence": "PRD FEAT-01/03/05、design §3.5 与 §4.4"
  }
]
```

### Log

- [2026-12-16] created
- [2026-12-16T09:33:33.882Z] started tests=54749e2b77e2

### Verification

- 尚未执行
- 2026-12-16T09:37:09.636Z PASS commands=1/1 executed=1 deduped=0 elapsed=11455ms tests=54749e2b77e2 head=deb9a2d889d5 dirty=1
  - migration-1 PASS exit=0
## TASK-004: RuntimeSnapshot 共享迁移、存储与引用保护

- **Status**: done
- **Depends**: TASK-003
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 数据设计（runtime_snapshot 共享改造）; PRD FEAT-03/FEAT-05
- **Scenarios**: S-06, S-09, B-04, B-06
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001, persistence/harness-data
- **Paths**: migrations/versions/0070_runtime_pg_io_control_schema.py, .code-flow/specs/snapshot/harness-snapshot.md, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_job_enqueue.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_jobs.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_job_effects.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_consolidation.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_consolidation_effects.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/materialization.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/finalization/maintenance.py, apps/agent-runtime/src/muad_agent_runtime/application/learning_case_runner.py, apps/agent-runtime/src/muad_agent_runtime/application/admin_run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/golden_set.py, apps/agent-runtime/src/muad_agent_runtime/application/dto.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/admin_run_repository.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/run_event_query_repository.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, tests/migrations/test_runtime_snapshot_sharing.py, tests/agent_runtime/test_snapshot_sharing.py, tests/agent_runtime/test_snapshot_freeze.py, tests/agent_runtime/test_memory_redesign_snapshot.py, tests/console_platform/test_snapshot_sharing_queries.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/runtime_snapshot_store.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/learning_repository.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/execution_export_repository.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/async_tools.py, tests/acceptance/audit_observability/test_audit_acceptance.py, tests/acceptance/capacity/webchat_browser_seed.py, tests/acceptance/dfx/test_dfx_authorization_scope.py, tests/acceptance/dfx/test_dfx_journeys.py, tests/acceptance/dfx/test_dfx_stateless.py, tests/acceptance/im_gateway/test_recovery.py, tests/acceptance/im_gateway/test_runtime_stream.py, tests/acceptance/runtime/test_capability_snapshot.py, tests/acceptance/runtime/test_redis_unavailable.py, tests/acceptance/runtime/test_run_lifecycle.py, tests/agent_runtime/learning_wiring_support.py, tests/agent_runtime/test_admin_run_api.py, tests/agent_runtime/test_capacity_webchat_admission_create.py, tests/agent_runtime/test_capacity_webchat_pool_snapshot.py, tests/agent_runtime/test_capacity_webchat_queue_projection.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py, tests/agent_runtime/test_context_compaction_config.py, tests/agent_runtime/test_execution_defaults_settings.py, tests/agent_runtime/test_learning_case_runner.py, tests/agent_runtime/test_learning_family_wiring.py, tests/agent_runtime/test_mcp_headers.py, tests/agent_runtime/test_run_finalization_wait.py, tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_runtime_schema_parity.py, tests/async_tool_submissions.py, tests/console_platform/test_agents_api.py, tests/console_platform/test_model_event_context.py, tests/console_platform/test_runs_api.py, tests/console_skill/test_snapshot_freeze.py, tests/contracts/test_egress_budget.py, tests/contracts/test_skill_sandbox_contracts.py, tests/e2e/seed_run_observability.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "snapshot-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/migrations/test_runtime_snapshot_sharing.py",
      "tests/agent_runtime/test_snapshot_sharing.py",
      "tests/agent_runtime/test_snapshot_freeze.py",
      "tests/agent_runtime/test_memory_redesign_snapshot.py",
      "tests/console_platform/test_snapshot_sharing_queries.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

把 RuntimeSnapshot 改为租户内 `(tenant_id, content_hash) WHERE is_deleted=false` 共享不可变完整内容：迁移 preflight 逐列比较全部冻结列（hash 覆盖 schema_version/revisions/catalog/policy/prompt_template_version）不一致即中止；每个 hash 保留最早 `(create_time,id)` 规范行，批量重指向 run_record/run_continuation/memory_consolidation_job.snapshot_id 并校验行数，删除重复行（生产 1,649→112），删除 run_id/旧唯一约束及冗余 ix_runtime_snapshot_content_hash，建立新 partial unique。写路径 ON CONFLICT DO NOTHING + 冲突读回 FOR KEY SHARE 逐列校验；引用创建持快照行锁至引用提交；读路径全部改为 `(tenant_id, snapshot_id)` 并按需列投影（不加载整行 24KB TOAST）；清理 FOR UPDATE SKIP LOCKED + 三类引用含软删保守 NOT EXISTS 后物理删除；所有旧 snapshot.run_id 归属依赖删除（无兼容）。

### Checklist

- [x] 使用合并后的 0070 migration 中 RuntimeSnapshot 共享段：旧数据按 `(tenant_id,content_hash)` 分组严格全列 canonical 比较，冲突/损坏中止并输出可定位差异；保留最早规范行、批量重指向三类 snapshot_id、删重复、去 run_id/旧约束/旧 hash 索引、建 shared partial unique；测试含重复/冲突/并发/空表/历史引用。
- [x] 实现统一 RuntimeSnapshot 写入/读取接口与 `FOR KEY SHARE`/`FOR UPDATE` 锁协议；写冲突读回逐列校验；读路径 tenant+snapshot_id 归属校验且只 select 所需列（execution_checkpoint 仅 policy_json 等）。
- [x] 全量改掉 run_record/run_continuation/memory_consolidation_job/Console 事件 JOIN 等旧 snapshot.run_id 依赖；保留清理只物理删除无三类引用且超期的共享行，含软删引用行保守计入；补齐引用保护并发测试。
- [x] 验证历史 Run/Task/审计/记忆导出/学习/golden 读路径结果与改造前一致；当前 snapshot.hash 覆盖全部列且 api_key 仍剥离；更新 snapshot Spec Delta，不保留 run_id fallback 或旧唯一约束。
- [x] 同步修订 `.code-flow/specs/snapshot/harness-snapshot.md` Conventions 的“快照随 Execution 保留期释放”为共享不可变内容行随最后一个引用释放，并补引用保护/物理删除 ✅ 与误删共享行/依赖 run_id ❌ 示例（Delta 仅 Rules，Convention 在任务内更新）。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "snapshot/harness-snapshot",
    "ref": "RULE-snapshot-001",
    "before": "每个新 Run/Task 在执行前冻结其执行契约要求的完整非密钥材料，包括 Agent/Model、模型池与摘要模型、Prompt 模板、执行策略、工具定义及依赖内 Skill/MCP 材料；Task 快照按执行模式约束依赖集合，不能用固定单 Skill 假设覆盖所有模式，也不能以 hash 替代恢复所需内容。任务预算归 execution snapshot，Run 的等价策略载体保持其自身契约。定时任务冻结实际只读记忆块及版本，等待与恢复使用原块；读取失败显式记录降级。快照大小按设置所有者约束，超限拒绝而非截断；快照、检查点随执行保留，配置变化只影响后续新执行，非终态与终态写入均受状态及执行权 CAS 保护。",
    "rule": "每个新 Run/Task 在执行前冻结其执行契约要求的完整非密钥材料，包括 Agent/Model、模型池与摘要模型、Prompt 模板、执行策略、工具定义及依赖内 Skill/MCP 材料；Task 快照按执行模式约束依赖集合，不能用固定单 Skill 假设覆盖所有模式，也不能以 hash 替代恢复所需内容。任务预算归 execution snapshot，Run 的等价策略载体保持其自身契约。定时任务冻结实际只读记忆块及版本，等待与恢复使用原块；读取失败显式记录降级。快照大小按设置所有者约束，超限拒绝而非截断；快照内容按租户内容哈希共享只读不可变行，随最后一个引用（Run/Continuation/MemoryJob）释放；检查点随执行保留，配置变化只影响后续新执行，非终态与终态写入均受状态及执行权 CAS 保护。 共享行 content_hash 仅作共享索引不替代完整内容且覆盖全部冻结列；写入冲突读回逐列校验，读路径按 (tenant_id, snapshot_id) 校验归属并按需列读；引用创建持行锁至引用提交，清理只在无引用超期时物理删除。",
    "evidence": "PRD FEAT-03/05、design §3.5：生产 93.2% 重复率、共享不可变内容与最后引用释放"
  }
]
```

### Log

- [2026-12-16] created
- [2026-12-16T11:09:35.397Z] started tests=b44318137bb6

### Verification

- 尚未执行
- 2026-12-16T11:28:14.750Z PASS commands=1/1 executed=1 deduped=0 elapsed=22186ms tests=b44318137bb6 head=5af6818c01b1 dirty=1
  - snapshot-1 PASS exit=0
## TASK-005: 最小证据仓库与 PG 终态前置校验/完成写入

- **Status**: done
- **Depends**: TASK-003
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 数据设计（model_call_evidence）, #3.4 不变量, #3.6 接口; PRD FEAT-01
- **Scenarios**: S-01, S-02, E-06, E-07, E-08, E-09, E-10, E-12, B-01, B-06
- **Spec-Refs**: model/harness-model, persistence/harness-data, worker/harness-worker#RULE-worker-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_call_evidence.py, apps/agent-runtime/src/muad_agent_runtime/application/model_completion_evidence.py, tests/agent_runtime/test_model_call_evidence.py, tests/agent_runtime/test_completion_evidence.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "evidence-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_model_call_evidence.py",
      "tests/agent_runtime/test_completion_evidence.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

实现精简 `model_call_evidence` 仓库和 `CompletionEvidenceWriter`：reserve 提交前插入（含 Task actor/初始 lease_until/deadline/资源，不存 dispatch 历史/实时计数/续租），同 attempt replay 校验身份/不改写原 deadline/超期拒绝；终态写入使用条件 `UPDATE ... WHERE tenant/attempt/owner/actor/epoch/state/证据合法 RETURNING`，SUCCEEDED/FAILED 需完成证据，NOT_SENT 仅 state=ACTIVE+可信未派发证据，相同结果幂等、不同结果/矛盾拒绝且 PG 不变，UNKNOWN→SETTLED 单调不可逆；PG state UNKNOWN 标记必须先于 Redis UNKNOWN 提交并批量幂等；`CompletionEvidenceWriter` 支持可选调用方 AsyncSession，与模型审计/完成事实同事务提交后通知调用方可执行 Redis SETTLE。

### Checklist

- [x] 实现证据插入/读取（PK=call_attempt_id、按 tenant/attempt、按批 ids）与初始字段校验；reserve 路径同事务提交前校验不变量，过期 deadline/更晚 deadline 拒绝。
- [x] 实现条件 UPDATE/RETURNING 的终态校验：identity/epoch/owner/actor/tenant/state/证据合法性；相同 outcome+usage 幂等回放，不同结果或非法证据显式拒绝且不修改 PG；UNKNOWN+NOT_SENT 由 PG 状态/可信未派发证据共同阻止。
- [x] 实现 `CompletionEvidenceWriter` session-aware：有调用方事务用同一 session，不嵌套、不持锁等待批处理器；独立短事务完成；与模型审计/完成事实同事务；返回已提交 outcome/usage 给 Redis SETTLE；PG 失败保守保留。
- [x] 实现 PG-first state ACTIVE→UNKNOWN 条件批量更新与幂等（sweep/mark/恢复共用）及 retention_until 计算/批量保留期查询辅助；覆盖 PG 失败/事务未结束/重复更新不污染。
- [x] 测试真实 PG：合法/非法/矛盾/重复/ack丢失、UNKNOWN 保护、Task actor/owner/epoch 不匹配零变化、并发结算与批更新；不保存密钥/正文，不新增旧三表逻辑。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T09:37:22.844Z] started tests=ae4e66d6da03

### Verification

- 尚未执行
- 2026-12-16T09:40:29.921Z PASS commands=1/1 executed=1 deduped=0 elapsed=11367ms tests=ae4e66d6da03 head=0ed62e20af14 dirty=1
  - evidence-1 PASS exit=0
## TASK-006: Redis 模型控制 Lua 脚本与显式 KEYS 状态机

- **Status**: done
- **Depends**: TASK-002
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 Lua 脚本契约, #3.4 状态迁移/不变量; PRD FEAT-01
- **Scenarios**: S-03, S-04, E-01, E-05, E-06, E-08, E-11, B-01, B-02, B-06
- **Spec-Refs**: model/harness-model, time/harness-time#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_lua.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_store.py, tests/agent_runtime/test_model_control_lua.py, tests/agent_runtime/test_model_control_cluster.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "model-lua-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_model_control_lua.py",
      "tests/agent_runtime/test_model_control_cluster.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

实现 Redis 6.2.20 Lua 状态机与 redis-py 调用层：RESERVE/RENEW/SETTLE/SWEEP_EXPIRED/REBUILD_BEGIN/SEED/FINISH/LEADER_ACQUIRE/RENEW/RELEASE；所有 key 由 contracts 显式 KEYS 且同 slot；脚本内 TIME（不客户端墙钟）、INFO server run_id 校验与 AUTO_RECOVERING 守卫；无 WAIT；原子维护 capacity/dispatch/lease/reservation routing/active/workload/live/unknown/settled 索引；SETTLED 持久 tombstone+retention_until；原 deadline 不延长/超期拒绝新占；公共 UNKNOWN+NOT_SENT 拒绝、内部受信证据对账/已提交 outcome/usage 释放；Sweep/REBUILD 批量 KEYS 与重放幂等；不接业务服务。

### Checklist

- [x] 实现脚本与 contracts key 构造绑定：显式 KEYS 列表校验/同 slot 路由、EVALSHA 首次 SCRIPT LOAD 全 master、INFO server/TIME 封装、错误状态映射；禁止脚本内拼 key、不依赖全局 WAIT。
- [x] 实现 RESERVE/RENEW/SETTLE 状态机：容量/窗口 2 桶保守规则、dispatch 轮转、reservation routing 映射、attempt 幂等/原 deadline 限制、SETTLED tombstone/retention、UNKNOWN 上限及内部证据对账；RENEW 零 PG/客户端时钟。
- [x] 实现 SWEEP_EXPIRED 批处理契约、REBUILD_* 原子 READY 切换/旧 recovery_id 拒绝/批量种子、LEADER 锁 compare-owner；所有脚本对 AUTO_RECOVERING/缺 meta 返回可重试控制错误。
- [x] 用真实 Redis 6.2.20 standalone+Cluster 测试：slot/KEYS、Lua TIME/INFO、原子并发、状态机/幂等/矛盾/过期/清理、SCRIPT LOAD/EVALSHA 与故障错误映射；不测试业务 API。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T09:56:29.583Z] started tests=2c3ac0555eed

### Verification

- 尚未执行
- 2026-12-16T09:59:35.745Z PASS commands=1/1 executed=1 deduped=0 elapsed=7325ms tests=2c3ac0555eed head=b816131f9c37 dirty=1
  - model-lua-1 PASS exit=0
## TASK-007: ModelControlService reserve/renew/settle、真实调用链与旧控制面删除

- **Status**: done
- **Depends**: TASK-005, TASK-006, TASK-009, TASK-011, TASK-015
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 编排, #3.6 接口/API-17/29, #3.7 失败矩阵/并发; PRD FEAT-01/FEAT-05
- **Scenarios**: S-01, S-02, S-05, E-01, E-06, E-09, E-11, B-01, B-02, B-06
- **Spec-Refs**: model/harness-model, time/harness-time#RULE-002, worker/harness-worker#RULE-worker-001, api/harness-api, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/agent-runtime/src/muad_agent_runtime/application/model_allocator.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_capacity_store.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_dispatch_store.py, apps/agent-runtime/src/muad_agent_runtime/api/model_capacity.py, apps/agent-worker/src/muad_agent_worker/application/agentic/model.py, apps/agent-worker/src/muad_agent_worker/infrastructure/task_capacity_client.py, packages/common/src/muad_common/settings.py, migrations/versions/0070_runtime_pg_io_control_schema.py, tests/agent_runtime/conftest.py, tests/acceptance/runtime/conftest.py, tests/acceptance/gateway/conftest.py, tests/acceptance/task_schedule/environment.py, tests/acceptance/im_gateway/test_memory_flow.py, tests/acceptance/capacity/**, tests/agent_runtime/test_capacity_webchat_*.py, tests/agent_runtime/test_scheduled_v2_task_capacity.py, tests/console_platform/test_capacity_webchat_console_probe.py, tests/migrations/test_capacity_webchat_runtime_pool_schema.py, tests/agent_runtime/test_model_control_service.py, tests/agent_runtime/test_model_capacity_api.py, tests/agent_runtime/test_model_capacity_reserve_settle.py, tests/agent_runtime/test_model_control_renew_loop.py, tests/agent_worker/test_task_model_renew.py, tests/agent_runtime/test_model_control_reserve_drain_concurrency.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "model-service-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_model_control_service.py",
      "tests/agent_runtime/test_model_capacity_api.py",
      "tests/agent_runtime/test_model_capacity_reserve_settle.py",
      "tests/agent_runtime/test_model_control_renew_loop.py",
      "tests/agent_worker/test_task_model_renew.py",
      "tests/console_platform/test_capacity_webchat_console_probe.py",
      "tests/migrations/test_capacity_webchat_runtime_pool_schema.py",
      "tests/agent_runtime/test_model_control_reserve_drain_concurrency.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

切换模型调用实时控制面到 Redis/精简证据，并在同一可验证合入边界删除旧控制表/ORM/旧 store/全部旧调用方：reserve 在短 PG 事务对容量相关配置行 `FOR SHARE` 读取并复核 Task actor/target，调用 RESERVE Lua 后同事务提交 `model_call_evidence` 才返回 allocation（失败 release_unsent/绝不发上游）；renew 只核 Redis（reservation routing 最多 2 RTT、内部 1 Lua，零 PG evidence）；settle 先 PG 条件校验/提交终态 evidence+模型审计/完成事实，再 Redis SETTLE 严格使用已提交 outcome/usage；API-17/29 保持路径/DTO/错误码，Task 软删/终态后 reserve 拒绝、存量 renew/settle 按冻结 actor 收口。**真实调用链**：Runtime executor `_renew_loop`/Worker `agentic/model.py` 等实际模型调用路径使用 RENEW 返回值更新本地 lease_until，Redis 持续不可用超过已知有效期有界停手，迟到结果按完成证据结算，验证 renew 零 PG 查询；已有正确部分只补验证不改写。**旧资产删除**：合并后的 0070 迁移删除 runtime.model_capacity/model_dispatch_state/model_call_lease 及旧 ORM/store；同步移除 executor/run_service 旧 ModelDispatchStore 导入、Runtime/验收 CLEANUP_ORDER/清理 SQL、Redis 测试隔离与旧容量测试的失效存储断言（保留业务正确性断言）；**接管真实 Probe 端到端/跨服务预占与排空并发测试**（`tests/console_platform/test_capacity_webchat_console_probe.py` 与新增 `tests/agent_runtime/test_model_control_reserve_drain_concurrency.py`），替换旧 `model_call_lease`/`model_capacity` 清理与查询断言为 Redis/evidence/API 断言；**迁移旧测试** `tests/migrations/test_capacity_webchat_runtime_pool_schema.py` 固定在对应 Alembic revision 以历史数据库结构/fixture 验证，不保留旧生产 ORM 供历史测试插入旧租约，最新 schema parity 验证新 evidence/旧表不存在并保留历史迁移回滚保护断言；**从 `infrastructure/models/runtime.py` 删除旧 `ModelCallLease`/`ModelCapacity`/`ModelDispatchState` ORM**；Console 旧查询已由 TASK-009 切换，避免前置删除造成 ImportError 或旧 fixture 失效 SQL；最终发布仍一次性直接升级，不双写/回退/兼容层。

### Checklist

- [x] 实现 reserve：配置 `FOR SHARE` 短事务（模型/部署/成员/凭据/额度组）合并读取、Task 归属/actor 复核、Redis RESERVE、同事务 evidence 插入/提交、失败 release_unsent；配置共享锁保持到 evidence commit，重试同 attempt 校验身份/原 deadline。
- [x] 实现 renew Redis-only 路径、本地 lease_until 跟踪/失约有界停手；API-17/29 通过 reservation routing 一次读取+主要 Lua（≤2 Redis RTT），内部上下文 1 次 Lua；审查 Runtime executor `_renew_loop`、Worker `agentic/model.py`、Probe 调用链，续租成功后更新本地有效期，控制不可达超过已知有效期停止本地调用，迟到结果按完成证据结算，断言真实调用链 renew 零 PG 查询。
- [x] 实现 settle PG-first 校验/提交（调用 CompletionEvidenceWriter + TASK-011 AuditBatcher session-aware 模型审计）→Redis SETTLE 幂等；取消旧 PG 事务结算/锁路径，Task actor/owner/epoch 身份不匹配零 PG 变化；Task 软删/终态后 reserve 拒绝、存量 renew/settle 可释放。
- [x] 更新 ModelAllocator/API-17/29 与 Worker/Console 客户端适配，删除旧 model_capacity_store/model_dispatch_store 与旧 ORM 导入，严格删除 runtime.py 的 ModelCallLease/ModelCapacity/ModelDispatchState；合并后的 0070 迁移在所有调用方切换后删除旧三表与约束；同步更新 tests/agent_runtime/conftest.py、tests/acceptance/{runtime,gateway,task_schedule}/conftest/env 等 CLEANUP_ORDER/清理 SQL、Redis 隔离与现有容量测试，保留业务断言并显式标注存储实现更新。
- [x] 接管真实 Probe 端到端/跨服务预占与排空并发测试：更新 tests/console_platform/test_capacity_webchat_console_probe.py 的旧控制表清理/查询断言为 Redis/evidence/API 结果；新增跨服务并发回归验证真实 Runtime Redis 预占与 Console Redis drain 的竞态。
- [x] 重写 tests/migrations/test_capacity_webchat_runtime_pool_schema.py：历史迁移固定对应 revision + 历史结构/fixture，不使用当前 ORM 向历史版本库写入旧租约；最新 schema parity 断言 evidence/Draft/索引存在及旧三表/旧 ORM 不存在；保留历史迁移回滚保护断言。
- [x] 新增设置由 SharedSettings 持有并登记 docs/configuration-inventory.csv（最终 TASK-018 复跑 regen/check）；测试真实 PG+Redis：reserve/renew/settle 状态机、并发容量上限、凭据轮换/排空竞态、真实调用链续租零 PG/停手、Task actor/权限/软删终态、非法/矛盾结算 PG 不变、RTT 预算、旧表不存在/旧 fixture 清扫可用。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "time/harness-time",
    "ref": "RULE-002",
    "before": "Run/Task 的租约、迟到、排队期限判断统一使用 PostgreSQL now()/statement_timestamp；取消检查在同一行锁事务内完成；宿主时钟只用于计时、退避和展示。",
    "rule": "Run/Task 的租约、迟到、排队期限判断统一使用 PostgreSQL now()/statement_timestamp；取消检查在同一行锁事务内完成；宿主时钟只用于计时、退避和展示。 例外：模型调用实时容量/租约窗口、续租、清扫与重建的原子判定使用 Redis 6.2.20 服务端 Lua TIME（不依赖客户端墙钟），Run/Task 执行权、准入、业务期限与取消仍使用 PostgreSQL 时间。",
    "evidence": "PRD FEAT-01、design §3.4/§3.5：模型实时租约/窗口使用 Redis TIME，Run/Task 仍 PG 时间"
  }
]
```

### Log

- [2026-12-16] created
- [2026-12-16T11:46:28.908Z] started tests=e10fbdcaf536

### Verification

- 尚未执行
- 2026-12-16T12:23:07.571Z PASS commands=1/1 executed=1 deduped=0 elapsed=43301ms tests=e10fbdcaf536 head=555a93396125 dirty=1
  - model-service-1 PASS exit=0
## TASK-008: 自动恢复栅栏、两 PG 读取集合、SWEEP 对账与缺失证据恢复

- **Status**: done
- **Depends**: TASK-007
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 自动恢复/编排, #3.6 接口, #3.7 故障矩阵; PRD FEAT-01/02
- **Scenarios**: S-03, S-04, E-05, E-06, E-07, E-08, E-09, B-01, B-05, B-06
- **Spec-Refs**: model/harness-model, worker/harness-worker#RULE-worker-001, time/harness-time#RULE-002, persistence/harness-data
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/model_control_recovery.py, apps/agent-runtime/src/muad_agent_runtime/application/model_control_sweep.py, apps/agent-runtime/src/muad_agent_runtime/main.py, tests/agent_runtime/test_model_control_recovery.py, tests/agent_runtime/test_model_control_sweep.py, tests/agent_runtime/test_model_control_missing_evidence.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_store.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_lua.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, tests/agent_runtime/test_capacity_webchat_capacity_settle.py, tests/agent_runtime/test_capacity_webchat_runtime_wiring.py, tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py, tests/agent_runtime/model_control_support.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "recovery-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_model_control_recovery.py",
      "tests/agent_runtime/test_model_control_sweep.py",
      "tests/agent_runtime/test_model_control_missing_evidence.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

实现模型控制自动重建与维护对账：AUTO_RECOVERING 下每租户 leader 用 READ COMMITTED 事务先按固定顺序配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 短事务结束，随后另起新 SQL 语句（禁止 REPEATABLE READ/同语句 CTE）读两个 PG 集合（open ACTIVE/UNKNOWN UNION ALL SETTLED retention_until>now），内存分窗口/重放，释放 PG 锁后分批种子 Redis（仅初始 lease_until 有效 ACTIVE、过期 UNKNOWN 且 PG state UNKNOWN 先提交、窗口聚合、replay 紧凑墓碑、dispatch 重置），原子 READY；SWEEP 合并过期 ACTIVE 与 unknown:index 有界轮转 UNKNOWN 批量按 PK 查 PG evidence，终态幂等内部对账释放、无终态保守保留、无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成不重复 UPDATE、不按年龄释放、evidence 清理在必要对账后且 Redis 无待释放占用/可用才执行；缺失 PG evidence 的过期 ACTIVE 触发既有恢复流程，栅栏后仍无证据排除预占/释放容量，PG 失败/事务未结束/真实 UNKNOWN 不直接释放；leader 失约幂等重做。

### Checklist

- [x] 实现恢复 leader 与 READ COMMITTED 两阶段 SQL：配置行 `FOR UPDATE` 锁、另起语句 `UNION ALL` 两 PG 读取集合、有界流式读取、窗口/重放分类；释放 PG 锁后 `REBUILD_BEGIN/SEED/FINISH` 分批种子，仅初始 lease 有效 ACTIVE，过期 UNKNOWN（PG-first state UNKNOWN），dispatch 重置，replay-only 不计容量。
- [x] 实现 SWEEP：过期 ACTIVE + unknown:index 有界轮转批、批量 lease/routing/PG PK 查询；终态证据幂等内部对账释放（NOT_SENT 仅内部受信），无终态保守保留；本批无过期 ACTIVE 且无待核对 UNKNOWN（无候选）时不查 PG；未完成 UNKNOWN 不重复 UPDATE；不按年龄释放；evidence 清理顺序与 Redis occupancy/可用性保护。
- [x] 实现缺失证据分支：过期 ACTIVE 查无 PG evidence 不直接释放/不标 UNKNOWN，置 AUTO_RECOVERING 触发既有恢复；恢复栅栏等待在途 reserve 事务结束后重查，仍无证据排除预占/释放容量；PG 查询失败/事务未结束/证据存在（含 UNKNOWN）不直接释放。
- [x] 将恢复/维护循环接入 Runtime 启动与 leader 租约，保留无待对账项空闲零 evidence 查询与批量 RTT；测试真实 PG/Redis 双连接阻塞点/READ COMMITTED 可见性、两读取集合、ACTIVE/UNKNOWN/重建 UNKNOWN 对账、missing evidence 两分支、leader 失约/重试。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "worker/harness-worker",
    "ref": "RULE-worker-001",
    "before": "PostgreSQL 是 Schedule、Fire、Task Execution 与 lease 的唯一权威，Redis 仅作独立 wake-up/cancel hint。任务执行类型与等待状态由共享 contracts 持有，Reminder、Skill、Agentic 与内部 Batch 使用同一执行权模型；等待释放执行 lease，恢复同一 Execution 不消耗业务重试。Scheduler 在锁外准入、锁内复检，原子写唯一 occurrence Fire、冻结 Execution 与调度进度，Fire 不持有第二套 claim/lease。Worker 使用数据库 claim 与 owner/epoch/有效 lease CAS，按 Schedule 策略原子控制根执行并发及顺序；全局遵守 operation→Schedule→Fire→任务树→事件/发件锁序。claim 与收尾均执行绝对 deadline，过期任务不得执行或提交成功；取消、回收、等待续接及终态共享原子状态/事件边界。",
    "rule": "PostgreSQL 是 Schedule、Fire、Task Execution 与 lease 的唯一权威，Redis 仅作独立 wake-up/cancel hint。任务执行类型与等待状态由共享 contracts 持有，Reminder、Skill、Agentic 与内部 Batch 使用同一执行权模型；等待释放执行 lease，恢复同一 Execution 不消耗业务重试。Scheduler 在锁外准入、锁内复检，原子写唯一 occurrence Fire、冻结 Execution 与调度进度，Fire 不持有第二套 claim/lease。Worker 使用数据库 claim 与 owner/epoch/有效 lease CAS，按 Schedule 策略原子控制根执行并发及顺序；全局遵守 operation→Schedule→Fire→任务树→事件/发件锁序。claim 与收尾均执行绝对 deadline，过期任务不得执行或提交成功；取消、回收、等待续接及终态共享原子状态/事件边界。 模型调用实时控制例外：Run/Task 执行权、PG lease、准入与业务状态仍以 PostgreSQL 为唯一权威；模型选择/dispatch/容量窗口/实时租约可由同租户 Redis Lua 原子承载，所有 key 显式 KEYS 且同 slot，reserve 在 PG 配置行共享锁内复核并提交精简证据后才发上游，renew 零 PG IO，settle 先 PG 条件校验/提交终态证据再 Redis SETTLE（Redis 使用已提交 outcome/usage）；Redis 控制态丢失时 READ COMMITTED 恢复栅栏以两个 PG 读取集合重建，缺失 PG 证据的过期预占经恢复栅栏确认未提交后排除；Task 事件/checkpoint 按模型/工具/终态边界成组且不更新 last_checkpoint_id；HPA 指标保持每 Pod 发布。",
    "evidence": "PRD FEAT-01/02、design §3.4/§3.5/§3.7：Task/Worker 接入模型控制实时租约与恢复语义"
  }
]
```

### Log

- [2026-12-16] created
- [2026-12-16T12:29:47.801Z] started tests=af5e1fd7cc56

### Verification

- 尚未执行
- 2026-12-16T12:46:00.074Z PASS commands=1/1 executed=1 deduped=0 elapsed=11994ms tests=af5e1fd7cc56 head=e331b06ea20c dirty=1
  - recovery-1 PASS exit=0
## TASK-009: Console 配置行锁、既有 requires_drain 策略与 Redis 排空读取

- **Status**: done
- **Depends**: TASK-006
- **Source**: runtime-pg-io-reduction.backend.design.md#3.2 配置排空并发, #3.6 接口, #3.7 并发; PRD FEAT-01/NFR-COMPAT-01
- **Scenarios**: S-05, E-11, B-06
- **Spec-Refs**: model/harness-model, persistence/harness-data, api/harness-api, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/application/model_credential_service.py, apps/console-platform/backend/src/muad_console_platform/application/model_quota_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/model_credential_repository.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/model_quota_group_repository.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/model_control_drain_reader.py, tests/console_platform/test_capacity_webchat_credential_api.py, tests/console_platform/model_control_drain_support.py, tests/console_platform/test_model_control_drain_concurrency.py, tests/console_platform/test_capacity_webchat_credential_service.py, tests/console_platform/test_capacity_webchat_quota_groups.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "console-drain-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/console_platform/test_model_control_drain_concurrency.py",
      "tests/console_platform/test_capacity_webchat_credential_service.py",
      "tests/console_platform/test_capacity_webchat_quota_groups.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

保持 Console 现有差异化排空语义：所有影响 reserve 的配置变更（模型/部署/成员/凭据/额度组更新、停用、删除）在 PG 配置行 `FOR UPDATE` 事务内串行，但只在既有 `requires_drain` 规则成立时（降 max_inflight、收紧 RPM/TPM、换 quota group、换 provider/endpoint）检查 Redis live/UNKNOWN 并拒绝降额/换归属/换 endpoint；扩容、同目标纯值密钥轮换、紧急停用按既有语义实时生效，不被在途阻塞；Console 排空改读 Redis live 索引并校验 meta/server_run_id/control_state=READY，Redis 不可用/缺失/恢复中 fail-closed；**删除旧 PG `model_call_lease` live 查询与 repository 路径并同步现有 Console 测试/fixture**；本任务在 TASK-007 删旧表前完成 Console 旧查询切换，保持业务断言、更新存储实现断言。**测试归属**：本任务验证 Console 配置锁、Redis 排空读取、真实 Redis 状态与拒绝语义；真实 Runtime HTTP Probe 端到端/跨服务预占与排空并发测试及旧表断言替换归 TASK-007（不在此提前依赖新 Runtime 控制面）。

### Checklist

- [x] 在 Console 配置更新/停用/删除路径按固定顺序 `FOR UPDATE` 锁容量相关配置行（与 Runtime reserve 的 `FOR SHARE` 全局同序，防死锁）；保持 revision CAS/乐观锁/幂等语义与原错误码。
- [x] 严格保留 `requires_drain(credential/group)` 现有规则：扩容/同目标密钥轮换/紧急停用不额外排空；降并发/收紧 RPM/TPM/换额度归属/provider/endpoint 在配置行锁内调用 Redis drain reader 检查 live/UNKNOWN。
- [x] 实现 Console Redis drain reader（复用受信 Redis 客户端/contracts key），校验 meta 存在、server_run_id 匹配、control_state=READY，失败/恢复中显式 fail-closed，不把读不到当排空；删除 `model_credential_repository`/`model_quota_group_repository` 旧 `runtime.model_call_lease` SQL 查询与相关测试 fixture 引用。
- [x] 同步现有 Console 凭据/额度测试（保留业务正确性断言，更新存储实现断言/Redis 测试隔离），不声明不运行真实 Probe 测试（由 TASK-007 接管）；测试 Console 配置行锁/Redis live 排空读取/拒绝语义、扩容/轮换/停用实时生效、降额/换归属被拒绝、Redis 不可用/恢复中 fail-closed、revision/CAS 和审计保持。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T09:59:44.451Z] started tests=90548dee1170

### Verification

- 尚未执行
- 2026-12-16T10:04:02.062Z PASS commands=1/1 executed=1 deduped=0 elapsed=11950ms tests=90548dee1170 head=f2ba69b7c41d dirty=1
  - console-drain-1 PASS exit=0
## TASK-010: API-30 UNKNOWN 管理结算、授权审计顺序与 action_id 绑定

- **Status**: done
- **Depends**: TASK-005, TASK-006, TASK-007
- **Source**: runtime-pg-io-reduction.backend.design.md#3.6 API-30, #3.7 失败矩阵/并发; PRD FEAT-01
- **Scenarios**: E-12, B-01, B-06
- **Spec-Refs**: model/harness-model, api/harness-api, secret/harness-secret, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/api/model_capacity.py, apps/agent-runtime/src/muad_agent_runtime/application/model_control_admin.py, apps/console-platform/backend/src/muad_console_platform/application/model_control_admin_service.py, apps/console-platform/backend/src/muad_console_platform/api/internal_model_control.py, tests/agent_runtime/test_model_control_admin_settle.py, tests/console_platform/test_model_control_admin_audit.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "admin-settle-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_model_control_admin_settle.py",
      "tests/console_platform/test_model_control_admin_audit.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

实现受信 API-30：Console 管理员鉴权/租户校验→先写 `control.config_audit_log` 授权审计并 COMMIT（确定性 PK=uuid5(tenant+action_id)，绑定 tenant/actor/attempt/操作类型/证据摘要/override 原因；同 action_id 已有记录内容不一致拒绝）→Runtime PG evidence 条件终态更新（UNKNOWN→SETTLED 校验授权事实/action_id/身份/证据合法）COMMIT→Redis SETTLE 幂等（按已提交 outcome/usage）→Console 结果审计（确定性 PK=uuid5(tenant+action_id+result)，可幂等补写）；授权审计失败不释放，普通 API 仍拒 UNKNOWN+NOT_SENT；无 UI 新页面/后台队列。

### Checklist

- [x] 实现 Console 管理员入口鉴权/租户/参数校验与授权审计先提交（确定 PK、字段绑定）；同 action_id 重复但 tenant/actor/attempt/操作/证据摘要/override 任一变化拒绝。
- [x] 实现 Runtime 受信管理结算：仅 UNKNOWN、证据或显式 admin_override+reason、PG 条件更新校验身份/状态/授权事实后提交，再 Redis SETTLE 使用已提交 outcome/usage；幂等/单调/失败显式。
- [x] 实现结果审计确定 PK 可补写；Console 在授权后各点崩溃/Redis 失败/审计失败可同 action_id 重试且不重复释放/不丢授权；普通 API 拒 UNKNOWN+NOT_SENT。
- [x] 测试真实 PG/Redis+Console：授权前/后/结算/结果审计故障注入、内容绑定拒绝、权限/跨租户/非 UNKNOWN、不泄露密钥/正文。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T12:47:50.498Z] started tests=b9cf2589ee6e

### Verification

- 尚未执行
- 2026-12-16T12:58:05.962Z PASS commands=1/1 executed=1 deduped=0 elapsed=10744ms tests=b9cf2589ee6e head=01e81b2c1a3a dirty=1
  - admin-settle-1 PASS exit=0
## TASK-011: AuditBatcher 事务归属、RuntimeAuditWriter 接入与补偿链移除

- **Status**: done
- **Depends**: TASK-005
- **Source**: runtime-pg-io-reduction.backend.design.md#3.6 事件与审计边界协议, #3.7 失败矩阵/并发; PRD FEAT-03
- **Scenarios**: S-01, S-02, E-04, E-10, B-06
- **Spec-Refs**: secret/harness-secret, test/harness-test#RULE-test-001, arch/harness-arch
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/audit_batcher.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/audit_writer.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/egress_spool.py, tests/agent_runtime/test_audit_batcher.py, tests/agent_runtime/test_execution_audit.py, tests/agent_runtime/test_tool_audit_business.py, tests/agent_runtime/test_egress_observability.py, tests/agent_runtime/test_shared_egress_audit_store.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "audit-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_audit_batcher.py",
      "tests/agent_runtime/test_execution_audit.py",
      "tests/agent_runtime/test_tool_audit_business.py",
      "tests/agent_runtime/test_egress_observability.py",
      "tests/agent_runtime/test_shared_egress_audit_store.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

实现 session-aware AuditBatcher 与 RuntimeAuditWriter 重构：工具回合多 ToolCallAudit 直接批插到调用方工具结果事务；有完成事务的 model 审计用该事务并与模型最小完成证据同事务优先提交；独立模型调用/Probe 无事件事务审计按审计表进程级微批合并已就绪请求；EgressAudit 保持请求前后契约独立批处理；entry 入队前预生成稳定 ID/幂等键，重试/提交结果不确定复用原 ID `INSERT ... ON CONFLICT`；同表分类、低并发直接 flush、有界队列背压、caller 等待提交、批失败回退单条隔离坏行、关闭 drain；主事务持锁时不调用/等待 AuditBatcher；移除未接线 EgressAuditSpool，不建 Redis 审计队列/双写/补偿链/通用批处理框。

### Checklist

- [x] 实现 session-aware 批写能力（接受调用方 AsyncSession/事务）与独立 AuditBatcher 分表微批；稳定 ID/幂等键在入队前生成，ON CONFLICT 幂等，坏行独立事务/保存点重试隔离不扩散。
- [x] 重构 RuntimeAuditWriter：tool 回合边界批量写入、model 审计随完成事务/独立批、egress 独立批；保留脱敏/唯一键幂等，禁止持锁事务等待批处理器。
- [x] 删除/禁用未接线 EgressAuditSpool 及其调用/测试补偿语义并同步更新现有审计/egress 测试（保留业务正确性断言与秘密脱敏）；进程关闭 drain 且未完成显式失败；低并发无就绪直接 flush、队列满背压；不新增通用 GenericBatchWriter/Redis 队列。
- [x] 测试真实 PG：工具回合/模型完成/独立/Probe/Egress 路径、同 ID 重试、批失败坏行隔离健康提交、关闭 drain、持锁事务不触发死锁/额外连接等待、无 spool 补偿与秘密脱敏。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T09:51:02.342Z] started tests=3e11ad28703d

### Verification

- 尚未执行
- 2026-12-16T09:54:31.837Z PASS commands=1/1 executed=1 deduped=0 elapsed=21309ms tests=3e11ad28703d head=c75a4ca7af5d dirty=1
  - audit-1 PASS exit=0
## TASK-012: Run/Task 事件组边界协议、TaskEvent 批写与同步工具语义

- **Status**: done
- **Depends**: TASK-007, TASK-011
- **Source**: runtime-pg-io-reduction.backend.design.md#3.6 事件与审计边界协议, #3.4 不变量, #3.7; PRD FEAT-03
- **Scenarios**: S-01, S-02, E-02, E-04, E-10, B-06
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001, worker/harness-worker#RULE-worker-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/event_batcher.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/task_events.py, tests/agent_runtime/test_event_group_boundaries.py, tests/agent_runtime/test_run_events.py, tests/agent_worker/test_task_event_group_boundaries.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "event-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_event_group_boundaries.py",
      "tests/agent_runtime/test_run_events.py",
      "tests/agent_worker/test_task_event_group_boundaries.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

实现 Run/Task 事件组边界：`EventBatcher.submit_group` / `TaskEventBatcher.submit_group` 单事务锁源只读 fence 列/身份/lease 一次、连续 seq、批插事件、更新 last_seq（保留 update_time 语义但删索引 HOT）、提交后按会话/执行去重一次唤醒；微批只合并已就绪并发请求（跨 Run 可合并、串行组不自等、低并发/无就绪直接 flush、flush_now 不入窗口）；副作用前提交意图/前置事件（仅已有 ToolOperation 的异步工具维护既有 intent，同步工具沿用事件/结果边界不新增 ToolOperation）；结果/审计/完成事件完成边界按调用方事务提交；delta/SSE 逐帧即时不被组批延迟；失败整组回滚；副作用后崩溃按既有恢复语义不盲目重放；TaskEvent 不再每事件一事务/逐次锁 TaskExecution。

### Checklist

- [x] 实现 EventBatcher.submit_group 与 TaskEventBatcher.submit_group：单事务源锁/校验/连续 seq/批插/一次 last_seq 更新/提交后按会话去重唤醒；source_event 幂等复用原 seq；无 run_lease 窄表。
- [x] 调整 emitter/executor/worker 事件边界：model.completed+assistant.turn+tool.started 在工具前、tool.completed+下一 model.started 在下一模型调用前、checkpoint/终态/人工等待/关闭前显式 flush；delta/SSE 即时输出；同步工具不创建 ToolOperation。
- [x] 明确崩溃语义与关闭失败：边界前未提交组可丢且无新副作用；副作用后崩溃按 ToolOperation/result inbox/lease reclaim，不重放未知非幂等副作用；进程关闭未提交 Future 显式失败；幂等重试测试。
- [x] 测试真实 PG：Run/Task 事件组 seq 连续/锁序/失败整组回滚/边界前 flush/SSE 顺序与实时性/微批低并发与跨 Run 合并/同步工具无额外 ToolOperation/崩溃恢复。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T12:58:20.508Z] started tests=e0859300c937

### Verification

- 尚未执行
- 2026-12-16T13:11:04.358Z PASS commands=1/1 executed=1 deduped=0 elapsed=11095ms tests=e0859300c937 head=09f577a84f6f dirty=1
  - event-1 PASS exit=0
## TASK-013: Workspace 两事务与 Draft Shell Console PG 占用/绝对期限

- **Status**: done
- **Depends**: TASK-003
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 Draft 占用迁移, #3.6 接口, #3.7 RISK-07; PRD FEAT-03
- **Scenarios**: S-08, E-03, B-06
- **Spec-Refs**: persistence/harness-data, test/harness-test#RULE-test-001, secret/harness-secret
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/infrastructure/draft_test_workspace.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/workspace_store.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/workspace_shell.py, apps/console-platform/backend/src/muad_console_platform/api/internal_skill_drafts.py, apps/console-platform/backend/src/muad_console_platform/application/skill_draft_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_draft_store.py, tests/agent_runtime/test_draft_shell_occupancy.py, tests/agent_runtime/test_workspace_lifecycle_transactions.py, tests/console_platform/test_draft_test_occupancy.py, packages/agent-core/src/muad_agent_core/skill/draft_shell.py, packages/agent-core/src/muad_agent_core/sandbox/workspace.py, packages/agent-core/src/muad_agent_core/sandbox/workspace_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_draft_client.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/infrastructure/workspace_store.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "draft-workspace-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_draft_shell_occupancy.py",
      "tests/agent_runtime/test_workspace_lifecycle_transactions.py",
      "tests/console_platform/test_draft_test_occupancy.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

消除 Draft Shell 跨 Shell PG 事务和 Redis draft lease：Console 在 `control.skill_draft` 专用占用字段（owner token/execution/run/绝对操作期限）上用同行 `FOR UPDATE` 短事务 acquire/release/delete/archive；acquire 与返回归档同事务，执行期间不持 PG 事务/连接；占用期限覆盖获取归档/解包/Workspace 准备/命令/差异扫描/回写/释放整链，启动前检查剩余预算、sandbox timeout 收紧到剩余、超时停止且禁止回写，无高频 PG 续租；过期按 PG 时钟回收，release compare-token，delete/archive 活跃占用 DRAFT_TEST_BUSY；Workspace 生命周期 acquire+quota 1 短事务、finish(usage+release) 1 短事务且 usage 未变不更新，保留配额实时与 revision CAS。

### Checklist

- [x] 实现 Console dump 草稿测试占用服务/内部 HTTP acquire/release：短事务锁草稿行、校验未删/无未过期占用、写专用字段并返回归档、compare-token release、过期回收；删除/归档同锁 busy。
- [x] 替换 Runtime SqlDraftTestWorkspaceStore 跨 Shell `session.begin()/advisory xact lock` 为 Console 调用；计算并传递完整受保护链路的绝对 deadline，执行前检查剩余、缩减 timeout/超时停止、失败清理；移除 Redis draft lease 全部引用。
- [x] 合并 WorkspaceStore acquire+quota 与 finish usage+release 事务；usage 未变化不做无效 UPDATE；FS 失败有界补偿、配额显式错误与 revision CAS 保持。
- [x] 测试真实 PG/Console/Runtime：长命令期间无长事务/idle-in-tx、并发 acquire/delete/archive busy、过期/崩溃/token compare、绝对期限覆盖准备/回写、配额/usage 事务计数与无 Redis draft key 依赖。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T10:43:14.977Z] started tests=68c3f6d982e3

### Verification

- 尚未执行
- 2026-12-16T10:43:23.677Z PASS commands=1/1 executed=1 deduped=0 elapsed=8573ms tests=68c3f6d982e3 head=1493767eddfd dirty=1
  - draft-workspace-1 PASS exit=0
## TASK-014: 终态/准入/通知/计数/记忆入队 SQL 合并与失败路径 append_many

- **Status**: done
- **Depends**: TASK-011, TASK-012
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 索引/终态, #3.6 接口, #3.7 性能; PRD FEAT-03
- **Scenarios**: S-01, S-02, E-02, B-06
- **Spec-Refs**: arch/harness-arch, worker/harness-worker#RULE-worker-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_admission.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/run_admission_store.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_job_enqueue.py, tests/agent_runtime/test_finalize_run_sql.py, tests/agent_runtime/test_finalize_failed_append_many.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "finalize-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_finalize_run_sql.py",
      "tests/agent_runtime/test_finalize_failed_append_many.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

合并 Run 终态/受理/通知/计数/附件/记忆入队 SQL：`_finalize_run` 移除重复 Run 读取与重复锁，保持 conversation→run_record→continuation 固定锁序；终态状态更新与准入释放条件语句/CTE，通知 feed/状态 UPSERT 替代 INSERT+SELECT FOR UPDATE+UPDATE，`_run_output_attachments` 单查询，`enqueue_completed` 只读所需列并合并队列 count/scope/resume 查询；`_finalize_failed` 改用一次 `append_many` 仅更新一次 conversation.last_seq；结果/通知/计数/审计/事件与优化前一致。

### Checklist

- [x] 按设计合并 `_finalize_run` 重复 Run 锁/读取与准入释放更新，使用条件 UPDATE/CTE/UPSERT 保持原子与锁序；通知 feed/状态不存在 SELECT FOR UPDATE 串行竞争。
- [x] 将 `_run_output_attachments` 固定三查询合成一查询，`enqueue_completed` 移除整行快照/重复 count/scope queries，按需列读取；不改变通知/记忆触发语义。
- [x] `_finalize_failed`/失败收尾改用 `append_many` 一次写事件/一次 last_seq 更新；终态事务结果、幂等重放/并发锁序测试与 SQL 数下降回归。
- [x] 测试真实 PG：成功/失败/取消/等待/并发终态、通知/计数一致性、幂等重试、锁序与无重复/漏事件；对比优化前后 SQL 语句数但不以 SQL 数替代性能门禁。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T13:12:23.235Z] started tests=e6833ed11fa9

### Verification

- 尚未执行
- 2026-12-16T13:21:43.270Z PASS commands=1/1 executed=1 deduped=0 elapsed=8317ms tests=e6833ed11fa9 head=b304a1a3c8be dirty=1
  - finalize-1 PASS exit=0
## TASK-015: Checkpoint/心跳/HOT 索引、时钟折叠与通知/投递 SQL 收尾

- **Status**: done
- **Depends**: TASK-004
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 PG 数据变更/索引, #3.6 接口, #3.7 性能; PRD FEAT-03/04
- **Scenarios**: S-01, S-02, S-07, B-03, B-06
- **Spec-Refs**: time/harness-time#RULE-002, worker/harness-worker#RULE-worker-001, test/harness-test#RULE-test-001
- **Paths**: migrations/versions/0070_runtime_pg_io_control_schema.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/control_dispatcher.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/notification_publisher.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_cache.py, apps/agent-worker/src/muad_agent_worker/application/agentic/checkpoints.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/human_interactions.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/infrastructure/models/task.py, tests/agent_runtime/test_clock_and_checkpoint_folding.py, tests/agent_runtime/test_background_read_batching.py, tests/agent_runtime/test_memory_cache_scope_realtime.py, tests/agent_worker/test_task_heartbeat_folding.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_worker/test_scheduled_v2_human.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, tests/agent_runtime/test_message_delivery_settle_interval.py, tests/agent_runtime/test_notification_publisher.py, tests/agent_runtime/test_runtime_schema_parity.py, tests/agent_worker/test_task_schema_parity.py, tests/migrations/test_runtime_checkpoint_hot_migration.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "small-paths-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_clock_and_checkpoint_folding.py",
      "tests/agent_runtime/test_background_read_batching.py",
      "tests/agent_runtime/test_memory_cache_scope_realtime.py",
      "tests/agent_worker/test_task_heartbeat_folding.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_worker/test_scheduled_v2_human.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

完成不改变业务语义的 checkpoint/时钟/通知/投递收尾：`_write_checkpoint` 将 max(CanonicalEvent.seq) 折入插入/单事务且不更新 last_checkpoint_id/不重复 FOR UPDATE；**Worker checkpoint 全调用方覆盖**——`agentic/checkpoints.py` 不再更新 last_checkpoint_id，`agentic/run.py` 与 `application/human_interactions.py` 恢复改按已有 `(execution_id, checkpoint_no DESC)` 索引读最新 checkpoint，`worker/service.py` 去掉 last_checkpoint_id 更新；合并后的 0070 迁移替换 run_record/task_execution running lease 索引为不含 lease_until 的 running-id 部分索引、fillfactor=80、删除 `last_checkpoint_id`（并测试已有 `test_scheduled_v2_agentic_adapter.py`/`test_scheduled_v2_human.py` 的字段读写断言更新）；心跳/续租、MessageDeliveryPump、ControlDispatcher 将 database_now 折入同语句，心跳单 UPDATE RETURNING，ControlDispatcher 用 PG 时钟且 cursor 空批不二次扫描；NotificationPublisher 单次连接往返顺序 SET→PUBLISH；memory_cache scope realtime 无 TTL。**本任务不负责 EventTailHub/SSE/取消批查（TASK-016）与读路径列投影/索引查询（TASK-017）**。

### Checklist

- [x] 实现 checkpoint 写入单事务/插入 max(seq) 折入、移除 last_checkpoint_id 读写与额外 FOR UPDATE；合并后的 0070 迁移完成 running partial index/fillfactor/drop last_checkpoint_id；心跳/Worker 续租单条条件 UPDATE RETURNING 保持 PG 时钟与 lease 校验。
- [x] 更新 Worker checkpoint 全部读写调用方与模型：agentic/checkpoints.py、agentic/run.py、application/human_interactions.py、worker/service.py；同步更新 test_scheduled_v2_agentic_adapter.py/test_scheduled_v2_human.py 中 last_checkpoint_id 断言为最新 checkpoint 查询，覆盖人工等待恢复正确性（耗时可排除 Runtime 性能评价但恢复必须验证）。
- [x] 折叠 MessageDeliveryPump/ControlDispatcher DB 时钟到 SQL；消除 ControlDispatcher cursor 空批双查询且使用 PG 时钟；NotificationPublisher 单次往返顺序 SET→PUBLISH 并显式告警失败；memory_cache 保持实时无 TTL；不修改 EventTailHub/cancel/SSE 或读路径查询。
- [x] 测试真实 PG/Redis：SQL/往返次数、checkpoint 恢复/人工等待、并发/回滚、通知顺序与失败、memory 变更立即可见、迁移旧 schema 数据；保留业务结果且不与其他任务重叠。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T11:35:54.097Z] started tests=f44565fb6b2d

### Verification

- 尚未执行
- 2026-12-16T11:46:06.184Z PASS commands=1/1 executed=1 deduped=0 elapsed=27483ms tests=f44565fb6b2d head=22aaa0b98909 dirty=1
  - small-paths-1 PASS exit=0
## TASK-016: 后台循环 leader／事件唤醒／HPA 每 Pod 与 SSE/取消协调

- **Status**: done
- **Depends**: TASK-006, TASK-008, TASK-015
- **Source**: runtime-pg-io-reduction.backend.design.md#3.3 后台循环分类, #3.2 决策, #3.7 性能/可靠性; PRD FEAT-02
- **Scenarios**: S-07, E-04, B-03, B-06
- **Spec-Refs**: arch/harness-arch, worker/harness-worker#RULE-worker-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-runtime/src/muad_agent_runtime/application/leader_election.py, apps/agent-runtime/src/muad_agent_runtime/application/runtime_wakeup.py, apps/agent-runtime/src/muad_agent_runtime/application/run_events.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_wake.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_supervisor.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_job_enqueue.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_pump.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/late_results.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/control_dispatcher.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py, apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py, apps/agent-runtime/src/muad_agent_runtime/application/leader_election.py, packages/common/src/muad_common/leader_election.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_jobs.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, apps/agent-runtime/src/muad_agent_runtime/application/event_tail_hub.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/claimer.py, apps/agent-worker/src/muad_agent_worker/worker/supervision.py, apps/agent-worker/src/muad_agent_worker/delivery/service.py, apps/agent-worker/src/muad_agent_worker/application/task_message_outbox.py, tests/agent_runtime/test_background_loop_leadership.py, tests/agent_runtime/test_event_tail_batching.py, tests/agent_runtime/test_runtime_wakeup_topics.py, tests/agent_worker/test_worker_wakeup_loops.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "loops-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_background_loop_leadership.py",
      "tests/agent_runtime/test_event_tail_batching.py",
      "tests/agent_runtime/test_runtime_wakeup_topics.py",
      "tests/agent_worker/test_worker_wakeup_loops.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

收敛后台协调：纯维护/清理/回收循环（reaper、retention、memory expiry/confirmation、learning scheduler、schedule retention、workspace maintenance 等）使用 TASK-006 提供的 leader 原语 leader-only；工作领取/投递（Run continuation/late result/memory job/task worker claim/delivery/message_outbox/results）保持多 Pod 竞争，复用 PG commit 后的轻量 Pub/Sub/本地 wake hint + 有界慢兜底，不建持久 token 队列/通用 WakeupBus；HPA 指标（runtime_queue_depth、runtime_oldest_queue_age_seconds、task_queue_depth）保持每 Pod 发布并合并查询；**EventTailHub `_tail_stop` 共享/活跃 Run 集合批量终态检查与进程级取消集合批量查询归本任务唯一负责**；leader 失约每批停止破坏性清理。**不负责数据库时钟折叠（TASK-015）与查询投影/索引命中（TASK-017）**。

**重开补充（2026-12-16，v0.10）**：1000×1 压测发现 wake hint 实现为单一全局 channel 且 `run_events.py` 每次 canonical event 提交都 arm，导致一次事件提交唤醒所有 Runtime Pod 的所有泵；`MemorySupervisor` 被反复唤醒做 DB claim/Redis leader lease 并在非 leader 时每轮 INFO 打 `maintenance_leader_skipped`（40 秒内每 Pod 450–520 条，runtime bg:unlabeled ~2.55 万 SQL，admission/first-delta 显著变慢）。改为封闭 topic 定向唤醒（continuation/late_results/control/delivery/memory），只在各自 durable 写入提交点 arm，去除 canonical event 通用 arm；本地按 topic waiter + Redis 单 Pub/Sub 连接携带 topic，提交后合并 pending topics；非 leader skip 日志降噪；保留有界慢轮询兜底，不建持久队列/通用 WakeupBus。

**第二轮 Review 补充（2026-12-17）**：memory hint 只立即尝试领取 job；expiry/confirmation 纯维护按本地 monotonic 维护节拍执行且仅维护节拍内申请 leader，重复 memory hint 不得线性放大 leader 申请/过期扫描；LearningJobRunner 保持独立轮询不接入。WakeHint 只在最外层事务成功提交后发布：SAVEPOINT/嵌套 `after_commit` 不提前发布或清空 pending，回滚丢弃 topic，同事务同 topic 仅一次，Session 复用不继承，发布期间新到 topic 保留；真实写入点覆盖 `tool_result_receipts`（普通结果使 continuation 可领取→continuation，迟到结果入 inbox→late_results，等待时已有可消费结果→continuation）、`continuation_service` `saved.ready=True`、message_delivery、ToolControlOutbox 插入、memory job 新增入队；重复回执无状态变化/无关 canonical event/入队冲突未新增/事务回滚不唤醒。

### Checklist

- [x] 实现 Runtime/Worker 共用 Redis leader elector（TASK-006 compare-owner Lua 原语）与纯维护循环 leader-only 包装；每批检查 leader token/有界批清理；leader 失约/Redis 不可用跳过并告警。
- [x] 将工作领取/投递/追尾/取消改为 PG durable 提交后轻量 wake hint（现有 Redis Pub/Sub/进程内 event 模式）+ 有界慢轮询兜底；去除多副本 1s/2s/5s 重复全表扫描；保留 claim/lease/投递幂等与锁序；纠正 Worker 入口为 `apps/agent-worker/src/muad_agent_worker/delivery/service.py` 及实际 claimer/supervision 路径。
- [x] 实现 EventTailHub `_tail_stop` 按共享追尾通道/活跃 Run 集合批量查终态（空闲订阅零查询），取消探测按进程活跃集合批量查询；SSE 空订阅不查 PG；HPA 三个指标每 Pod 发布（不因 leader-only 缺失）。
- [x] 测试多实例真实 PG/Redis/HTTP：leader 唯一/失约切换/旧 leader 停止破坏性清理、工作领取多 Pod 不丢、wake 丢失慢兜底、SSE/取消批量与恢复、HPA 每 Pod series、空闲扫描/查询下降；加入架构规则 Delta；不覆盖 TASK-015/017 负责的时钟/查询投影内容。
- [x] `RuntimeWakeupHint` 支持封闭 topic（`continuation`/`late_results`/`control`/`delivery`/`memory`）定向本地+Redis 唤醒；单 Pub/Sub 连接携带 topic（或同连接多 topic 订阅）；提交后合并 pending topics；仍不建持久 token 队列/通用 WakeupBus，慢轮询兜底保持。
- [x] 只在对应 durable writer commit 点 arm topic：移除 `run_events.py` 每次 canonical event 的通用 arm；`delivery` 在 message_delivery 写入提交、`control` 在 ToolControlOutbox 插入提交、`memory` 在 memory job 入队提交、`continuation`/`late_results` 在结果/续跑可领取写入提交；SSE 追尾保持独立 EventTailHub hint。
- [x] 非 leader `maintenance_leader_skipped` 不再每 tick INFO（改 DEBUG/状态切换）；保留 leader unavailable/lost 告警；验证 1000×1 同配置下 wake 唤醒量/后台 SQL/CPU 与 admission/first-delta 恢复。
- [x] 新增真实 PG/Redis 测试：事件提交不跨 topic 唤醒其他泵、正确 topic 唤醒/跨进程发布、慢轮询丢 hint 兜底、非 leader 不刷 INFO；并复测 1000×1 容量 profile 记录前后指标。
- [x] **TASK16-R01 维护节拍隔离**：MemorySupervisor 收到 memory hint 只尝试 claim job；expiry/confirmation 维护仅在本地 monotonic 维护间隔到达时 leader-only 执行；同维护周期连续大量 memory hint 下 job 及时领取，leader 申请/过期扫描次数不随 hint 数量线性增长；LearningJobRunner 不接入 wake hint。
- [x] **TASK16-R02 提交语义**：仅在 Session 最外层事务成功提交后发布 topic；嵌套 SAVEPOINT `after_commit` 不得提前发布/清空 pending；回滚不发布且清空；同事务同 topic 只一次；Session 复用不继承；发布期间新 topic 不被覆盖；真实 SQLAlchemy 嵌套实验/集成测试覆盖上述不变量。
- [x] **TASK16-R03 真实入口**：`tool_result_receipts` 普通结果/迟到结果/等待时已有可消费结果与 `continuation_service` `saved.ready=True` 显式发布对应 continuation/late_results topic；重复回执无状态变化、无关 canonical event、memory 入队冲突未新增、事务回滚均不唤醒；测试覆盖这些分支及真实 PG/Redis 提交。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "arch/harness-arch",
    "rule": "Redis 模型控制面属于四部署单元共享基础设施，不放宽固定四逻辑部署单元与 Runtime/Worker 无 Pod 绑定约束；纯维护/清理循环可由 Redis leader 租约单实例执行，工作领取/投递/追尾保持多 Pod 竞争 + PG durable 提交后的轻量事件 wake hint + 有界慢兜底（不建持久 token 队列/通用 WakeupBus）；HPA 指标保持每 Pod 发布；Run/Task 执行权与准入仍以 PostgreSQL 唯一权威，Redis 仅存可重建实时控制/提示。",
    "evidence": "PRD FEAT-02、design §3.2/§3.3/§3.7"
  }
]
```

### Log

- [2026-12-16] created
- [2026-12-16T13:26:32.082Z] started tests=c7a4a355a97b
- [2026-12-16T15:58:38.684Z] reopen: v0.10 wake hint 全局广播风暴修复与设计补充

### Verification

- 尚未执行
- 2026-12-16T13:40:02.587Z PASS commands=1/1 executed=1 deduped=0 elapsed=12003ms tests=c7a4a355a97b head=0b6185093319 dirty=1
  - loops-1 PASS exit=0
- 2026-12-16T16:39:34.673Z PASS commands=1/1 executed=1 deduped=0 elapsed=14878ms tests=9a8233c767dc head=5d433cf57274 dirty=1 tests-changed
  - loops-1 PASS exit=0
## TASK-017: 读路径查询/索引改写、列裁剪与产物登记单事务

- **Status**: done
- **Depends**: TASK-004, TASK-014, TASK-015, TASK-016
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 索引迁移清单, #3.6 接口, #3.7 性能; PRD FEAT-04/FEAT-03
- **Scenarios**: S-01, S-02, S-09, B-03, B-06
- **Spec-Refs**: persistence/harness-data, test/harness-test#RULE-test-001, snapshot/harness-snapshot
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/materialization.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_conversations.py, apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_queries.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_expiry.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation_expiry.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, apps/agent-runtime/src/muad_agent_runtime/application/webchat_history.py, tests/agent_runtime/test_read_path_query_rewrites.py, tests/agent_runtime/test_artifact_output_registration.py, tests/agent_runtime/test_memory_expiry_indexes.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "read-path-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_read_path_query_rewrites.py",
      "tests/agent_runtime/test_artifact_output_registration.py",
      "tests/agent_runtime/test_memory_expiry_indexes.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

完成读路径/查询与产物登记优化：`claim_continuation` 改 EXISTS/拆分支避免 outerjoin 扫整表；channel_notification 快照/retention 使用 exact partial/INCLUDE 索引与窄列；`conversation_recency_key` 保持 USER_MESSAGE 语义并走 `idx_canonical_event_user_message_recency` 改写（不误用 last_message_at）；memory claim/expiry/confirmation 使用全局 partial 索引与按需列；`execution_checkpoint`/`get_run`/历史/context/`_inherit_unverified_writes`/`_read_previous_exchange` 只选所需列并走匹配表达式/partial索引；`SkillOutputArtifactRegistrar.register` 单事务 + artifact 输出登记唯一表达式索引/冲突回读/清理多余文件/无孤儿；不改变查询结果与权限语义。

### Checklist

- [x] 改写 claim_continuation 查询为 EXISTS/两分支并验证 EXPLAIN 命中 ix_run_continuation_ready/唯一索引；不改变锁序/领取结果。
- [x] 将 channel_notification 快照/未读/retention 与 canonical_event 摘要/恢复/可见历史/USER_MESSAGE recency 查询对齐索引谓词/列投影；修复 conversation_recency_key 查询但保持 USER_MESSAGE 语义。
- [x] 对 execution_checkpoint、get_run、load_history、context builder previous exchange、memory queries/expiry/confirmation、materialization、learning_case_runner 等按需选择列并改写可命中表达式/partial索引的查询；不加载整行 Snapshot TOAST/无关 JSONB。
- [x] 实现 `SkillOutputArtifactRegistrar.register` 单事务：唯一表达式索引查重/INSERT ON CONFLICT DO NOTHING RETURNING/冲突读回并清理多余文件、失败清理与显式错误；同 Run 同路径同检查通过只产生一行/同一 id。
- [x] 测试真实 PG：结果等价/权限归属、索引使用计划、列投影断言、空表/重复/并发/失败文件清理、无孤儿/重复卡片/错误成功；不删除审计事实。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T13:40:09.884Z] started tests=5c3eff3627cf

### Verification

- 尚未执行
- 2026-12-16T13:56:32.156Z PASS commands=1/1 executed=1 deduped=0 elapsed=8388ms tests=5c3eff3627cf head=4fff7a8fae01 dirty=1
  - read-path-1 PASS exit=0
## TASK-018: 强制性能门禁、全量回归与最终验收证据

- **Status**: done
- **Depends**: TASK-001, TASK-002, TASK-003, TASK-004, TASK-005, TASK-006, TASK-007, TASK-008, TASK-009, TASK-010, TASK-011, TASK-012, TASK-013, TASK-014, TASK-015, TASK-016, TASK-017
- **Source**: runtime-pg-io-reduction.backend.design.md#2.5.3 非功能指标, #3.7 性能设计/可靠性, #4 部署与运维; PRD NFR-PERF-01/NFR-REL-01
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, S-06, S-07, S-08, S-09, S-10, E-01, E-02, E-03, E-04, E-05, E-06, E-07, E-08, E-09, E-10, E-11, E-12, B-01, B-02, B-03, B-04, B-05, B-06
- **Spec-Refs**: test/harness-test#RULE-test-001, model/harness-model, worker/harness-worker#RULE-worker-001
- **Paths**: scripts/verify_runtime_pg_io_perf_gate.py, scripts/capacity/smoke_report.py, .code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/current-baseline.md, .code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/**, scripts/regen_config_inventory.py, docs/configuration-inventory.csv, docs/configuration-inventory.md, tests/test_configuration_inventory.py, tests/agent_runtime/test_runtime_pg_io_baseline.py, tests/acceptance/capacity/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "perf-gate-real-1",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/verify_runtime_pg_io_perf_gate.py",
      "--manifest",
      ".code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/perf-gate-manifest.json"
    ],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "config-inventory-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/test_configuration_inventory.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

执行并归档强制性能门禁与全量回归证据：同环境/硬件/profile/版本重复 A/B（单 Run 195/193、50×50、真实长 Draft、真实 Egress+产物、空闲多副本、400/600/800、Redis 重启/切主/不可用、PG 断连恢复），完整呈现原始数据/分项与逻辑+物理 IO；验证单位成功请求 PG 总 IO 明显下降，主要场景吞吐/成功率/关键延迟无重复退化；正常 IO 预算（配置+证据 1 PG 短事务+1 Lua、renew 0 PG+1 Lua、完成 1 短事务+1 Lua、API ≤2 Redis RTT、空闲且无过期/待对账不查 evidence）与 Redis 完整脚本 P50/P95/P99/最热 master/稳态内存/证据 WAL/索引/HOT；不得通过减少审计/事件/功能/并发/提前失败掩盖退化；可重复退化必须定位修复后重测；验证迁移/回滚/故障场景与全量相关 pytest/CI 分片。**真实产物门禁显式执行（R07/R11 提醒）**：`scripts/verify_runtime_pg_io_perf_gate.py --manifest baseline/perf-gate-manifest.json` 不在 `tests/` 自动收集目录，由 TASK-018 显式运行并读取本轮真实基线与优化后 raw artifacts 路径/摘要/环境信息；缺少实际产物、环境/版本不一致、合成样本冒充或性能退化时非零退出，禁止 skip/静默通过；TASK-001 保持日常 CI 可运行的比较器/采集器合成测试（`tests/agent_runtime/test_runtime_pg_io_baseline.py`），日常 CI 不依赖本地压测文件；真实门禁产物/清单放在任务 baseline 目录并保留摘要/归档位置，归档后普通 CI 不自动收集真实压测文件。压测本身可独立执行，脚本只快速校验真实结果；配置盘点 `scripts/regen_config_inventory.py` 与 `tests/test_configuration_inventory.py` 同步核对新增设置/配置，不允许滞后。出现性能不达标不得宣告完成。

### Checklist

- [x] 按 TASK-001 采集器在同环境重复运行全场景 A/B，保存真实原始 JSON/分项/硬件/软件版本/副本/Redis 6.2.20/PG 15.x/环境摘要与 `baseline/perf-gate-manifest.json`；历史 7.4 参考仅标注参考并补齐 6.2.20 对照；禁止合成样本或覆盖原始改造前基线。
- [x] 显式运行 `scripts/verify_runtime_pg_io_perf_gate.py --manifest .code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/perf-gate-manifest.json` 读取本轮真实基线与优化后 raw artifacts，校验环境一致、必需指标齐全、单位成功请求 PG 总 IO 下降、吞吐/成功率/关键延迟无重复退化与禁作弊约束；缺实际产物、合成样本、环境不一致或退化必须非零失败，不以比较器合成样本单测替代，不放入 tests/ 自动收集，不 skip；TASK-001 的合成比较器日常 CI 照常运行且不依赖本地压测文件。
- [x] 核对 PG 逻辑+物理 IO/WAL/blocks/temp_bytes/事务/SQL/长事务、workspace 5→2、Draft 跨 Shell 长事务 0、旧模型热行写消除、Snapshot 重复写消除、evidence INSERT/UPDATE/清理 WAL/索引体积/HOT；分项完整呈现且单位成功请求总 IO 下降。
- [x] 核对 Runtime 首字/总耗时/模型前置调度/工具/事件/审计/受理/取消/历史与 CPU/内存/连接池等待/事件循环；Redis 往返预算/完整脚本 P50/P95/P99/每 master/同租户最热 master/稳态内存/对其他服务影响；成功/吞吐/延迟无重复退化，Redis 故障与正常性能分开评价。
- [x] 执行相关自动化集成/迁移/验收与静态检查（真实 PG 15.x/Redis 6.2.20，E-05..E-12 故障注入；不含浏览器全量 E2E），记录未覆盖项/环境差异/owner；运行 `scripts/regen_config_inventory.py` 并校验 `tests/test_configuration_inventory.py` 覆盖新增设置/配置；更新基线记录与 Spec Delta 审查，不无策略删除审计，不保留兼容层；有回归回退修复重测后再完成。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T13:56:38.615Z] started tests=bdfaff578057

### Verification

- 尚未执行
- 2026-12-16T14:10:11.059Z PASS commands=2/2 executed=2 deduped=0 elapsed=7919ms tests=bdfaff578057 head=ca84e16260ae dirty=1
  - perf-gate-real-1 PASS exit=0
  - config-inventory-1 PASS exit=0

## TASK-019: 模型控制主动清理吞吐、保留量硬上限、恢复加固与证据路径收口（500 槽位口径）

- **Status**: done
- **Depends**: TASK-008, TASK-016, TASK-018
- **Source**: runtime-pg-io-reduction.backend.design.md#3.5 主动清理、保留量上限与恢复加固（v0.8/v0.9）, #3.7 性能设计/可靠性设计; NFR-CAP-01, NFR-REL-01
- **Scenarios**: B-01, B-02
- **Spec-Refs**: model/harness-model, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/model_control_sweep.py, apps/agent-runtime/src/muad_agent_runtime/application/model_control_recovery.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_lua.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_control_store.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/model_call_evidence.py, packages/contracts/src/muad_contracts/model_control.py, packages/common/src/muad_common/settings.py, docs/configuration-inventory.csv, docs/configuration-inventory.md, scripts/verify_runtime_pg_io_perf_gate.py, .code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/**, tests/agent_runtime/test_model_control_sweep.py, tests/agent_runtime/test_model_control_lua.py, tests/agent_runtime/test_model_control_recovery.py, tests/agent_runtime/test_model_control_cluster.py, tests/agent_runtime/test_model_capacity_reserve_settle.py, tests/agent_runtime/test_completion_evidence.py, tests/agent_runtime/test_model_control_cleanup_capacity.py, tests/agent_runtime/test_model_call_evidence.py, tests/test_configuration_inventory.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "cleanup-drain-1",
    "argv": [
      "uv", "run", "python", "-m", "pytest", "-q", "-rs",
      "tests/agent_runtime/test_model_control_sweep.py",
      "tests/agent_runtime/test_model_control_cleanup_capacity.py"
    ],
    "timeout": 600,
    "parallel": true
  },
  {
    "id": "model-control-lua-1",
    "argv": [
      "uv", "run", "python", "-m", "pytest", "-q", "-rs",
      "tests/agent_runtime/test_model_control_lua.py",
      "tests/agent_runtime/test_model_control_cluster.py"
    ],
    "timeout": 300,
    "parallel": true
  },
  {
    "id": "model-control-recovery-1",
    "argv": [
      "uv", "run", "python", "-m", "pytest", "-q", "-rs",
      "tests/agent_runtime/test_model_control_recovery.py",
      "tests/agent_runtime/test_model_capacity_reserve_settle.py",
      "tests/agent_runtime/test_completion_evidence.py",
      "tests/agent_runtime/test_model_call_evidence.py"
    ],
    "timeout": 600,
    "parallel": true
  },
  {
    "id": "config-inventory-1",
    "argv": [
      "uv", "run", "python", "-m", "pytest", "-q", "-rs",
      "tests/test_configuration_inventory.py"
    ],
    "timeout": 300,
    "parallel": true
  },
  {
    "id": "perf-gate-real-1",
    "argv": [
      "uv", "run", "python",
      "scripts/verify_runtime_pg_io_perf_gate.py",
      "--manifest",
      ".code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/perf-gate-manifest.json"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

按 500 执行槽位与最新生产只读探针（`build/REDIS-ENVIRONMENT.md`：6.2.20 Cluster 4M2R、每 master `maxmemory=2,791,000,000`、volatile-lfu、无 AOF）收敛 GPT Review 的 P0/P1/P2 与 CODE-R01/R02/R03，保持无被动 TTL、既有 SETTLED retention、ACTIVE/UNKNOWN/恢复幂等语义不变。当前每 30 秒每租户 sweep 只清一批 50 个 tombstone/evidence（~1.67/s），500 槽位样本约 50 calls/s、纯模型约 122 calls/s，追不上到达速率；本次仍复用现有 leader sweep，不新增定时器/调度器/新 PG 表/索引/兼容层。清理改为 **Redis 服务端时间按 score 筛到期 → PG 条件批量 DELETE ... RETURNING（PG-first）→ PG 提交后 Redis Lua 再次校验并删除 tombstone/reservation/index**；PG 失败保留 Redis tombstone 下轮重试，Redis 失败由下一轮重试、PG 删除幂等；低频 PG 独立兜底清理覆盖无 tombstone 的历史过期 evidence。确定性 reservation ID 构造收敛 contracts 共享给 reserve/恢复/清理；清理与 ACTIVE/UNKNOWN 轮转分离，避免重复全量 HGETALL/重复 PG 读；无到期项零 lease 读、零正常 PG 清理且 `evidence_queried` 准确。恢复流程按有界 SCAN 分批受围栏删除、按固定 recovery_time 分页有界读取/分批种子，全程持续 leader 续租/校验，失权立即停止；同步收口 CODE-R01（续租后同 attempt 重放只验稳定身份/原 deadline/epoch/有效状态，不比较 PG 初始 lease_until 与 Redis 实时 lease_until）、CODE-R02（过期 ACTIVE 不能 REUSE，需 lease_until 仍有效且 state=ACTIVE）、CODE-R03（reserve `INSERT ... ON CONFLICT DO NOTHING RETURNING`、finalize 条件 `UPDATE ... RETURNING`、无命中才读原行分类、时间折入 SQL，正常路径 6→2 SQL）。新增 `SharedSettings.model_control_max_retained_attempts` 候选默认 500,000，`RESERVE` 现有 Lua 原子检查三索引 ZCARD 总量，超限可重试 `MODEL_CAPACITY_UNAVAILABLE` reason `CONTROL_BACKLOG`，有效 ACTIVE REUSE 不受限、已有 ACTIVE 仍可 RENEW/SETTLE；500,000 仅候选，必须以 10 万/50 万真实数据、持续到期流量、快速失败风暴和恢复规模实测校准，且该上限只约束单租户 attempt 数。TASK-019 直接含最终真实候选复测/校验器、不改历史基线、不新增 TASK-020；现有性能成果保留，最终用包含本任务的代码重新生成候选与清理专项结果。

**第二轮 Review 补充（2026-12-17）**：清理 PG 条件 DELETE 未命中（0 行）不得一律幂等继续：正常返回行直接清理；仅对未命中身份做一次批量 SELECT 分类，记录不存在允许继续，仍 ACTIVE/UNKNOWN 或 retention_until 未到期/查询异常不允许清理 Redis（禁止逐 attempt 查询）。恢复改为「AUTO_RECOVERING → 配置行栅栏短事务等待在途 reserve 后释放 → 另开 READ COMMITTED 读取事务执行单条 UNION ALL + 服务端游标按同一语句快照分批读取 → 逐批构造/写种子」；禁止固定 recovery_time + 多次独立 READ COMMITTED keyset SQL（会混入状态变化造成索引/容量重复或漏算），游标事务持单条 PG 连接并计量占用/时长；快照后到达的结算由既有 SWEEP/对账幂等收敛。所有破坏性恢复 Lua（BEGIN/clear/SEED/容量写入/FINISH）在脚本内原子校验实际 leader owner/gen/recovery_id；恢复容量按资源聚合后绝对值 HSET 幂等（第三轮 Review R04，替代早期“SEED 不确定放弃本轮”的描述），attempt 种子同值幂等；FINISH 确认本轮全部种子与最终容量完成才 READY。最终性能门禁绑定本轮生产源码版本/摘要与完整场景（含 1000×1 wake/后台 SQL/CPU/admission/first-delta），缺场景或复用旧候选即失败，正常性能与故障恢复分别判定；128/64/500,000 数值在实测前保持候选不调整。

**第三轮 Review 补充（2026-12-17）**：恢复容量按资源聚合后用绝对值 HSET 写入（移除 REBUILD_SEED 的 HINCRBY 增量，attempt 种子同值幂等），使 redis-py 内部 retry/重复执行不重复累加；不改全局 Redis retry 配置、不增批次去重表、保留 Lua 内实际 leader/gen/recovery_id 原子围栏与 FINISH 完整性。恢复读取事务（只有单条 UNION ALL + 服务端游标，不 UPDATE/不中途 commit）与过期 ACTIVE 的 PG-first 条件更新短事务分离：只有存在过期 ACTIVE 才开第二连接/短事务，条件 UPDATE RETURNING 提交后才写 Redis UNKNOWN；未命中时同短事务一次批量 SELECT 核实最新状态（SETTLED 不覆盖/按终态处理，缺失不种子）。增加低成本确定性不变量测试（new evidence 1 INSERT、finalize 1 UPDATE、renew 0 PG、硬上限 0 额外 Redis RTT、未到期 tombstone 0 正常 PG 清理、无业务变化 0 wake hint、同维护节拍扫描有界）。

### Checklist

- [x] **P1-02/P1-03 到期筛选与 IO**：`settled:index` 使用 Redis 服务端 TIME 按 score 筛到期（Lua/ZRANGEBYSCORE），移除 `ZRANGE 0 limit-1` 前缀取法；无到期项不读 lease、不触发正常 PG 清理、不查 evidence 且 `evidence_queried` 准确；确定性 reservation ID 构造收敛 contracts 并在恢复种子验证；清理按需读最小字段/不重复完整 HGETALL，PG 条件批量 `DELETE ... RETURNING`，Redis Lua 最终校验并删 lease/reservation/ZREM；ACTIVE/UNKNOWN 轮转与清理批次分离。
- [x] **P1-01 PG-first 清理顺序与低频兜底**：过期 SETTLED 身份先在 PG 条件 `DELETE ... RETURNING` 批删并提交，正常返回行直接清理；未命中身份用一次批量 SELECT 分类——记录不存在允许继续，仍 ACTIVE/UNKNOWN 或 retention 未到期/查询异常不允许清理 Redis；仅 PG 确认后 Redis Lua 校验清理，PG 异常保留 tombstone 下轮重试，Redis 失败重试幂等；现有维护循环加入节流低频 PG 独立兜底清理（无 tombstone 历史过期 evidence，不每 tick 查询、不新增后台任务/表）。
- [x] **P0-01 恢复一致快照与规模**：配置行栅栏短事务只等待在途 reserve 后释放；恢复随后另开 READ COMMITTED 读取事务执行单条 UNION ALL（A open + B SETTLED retention>recovery_time）并以服务端游标按同一语句快照分批读取，禁止固定 recovery_time 多次独立 keyset SQL；逐批构造种子写入，不同时保留全量 rows+seeds，游标事务持单条 PG 连接并量化占用/时长；覆盖第一批 ACTIVE 后真实结算、UNKNOWN 恢复中变 SETTLED、同 attempt 不漏算/不重复计容量、最终三索引互斥与容量一致。
- [x] **P0-01 恢复原子围栏与幂等（TASK19-R04）**：`clear_control_state_for_rebuild` 有界 SCAN 分批删除且每批显式 KEYS 围栏 Lua 校验实际 recovery_id/gen/leader；`REBUILD_BEGIN`/清理/种子/容量写入/`REBUILD_FINISH` 均在各自 Lua 内原子校验实际 leader owner/recovery_id/gen（Python 续租不可替代）；**恢复容量按资源聚合后使用绝对值 HSET 写入，移除 `HINCRBY` 增量**（attempt 种子 DEL/HSET/SET/ZADD/SADD 同值幂等）；不改全局 Redis retry 配置、不建批次去重表；同一 SEED 批次客户端内部重复执行两次/响应丢失重试后容量、窗口计数与索引与执行一次完全一致；FINISH 确认本轮全部种子与最终容量写入完成才 READY；测试覆盖 leader 校验后调用前失权旧 Lua 不写入、旧 leader 失权停止删除/种子；真实恢复测量 10k/100k/500k 峰值 RSS/耗时/配置锁时长/游标连接占用/leader 切换。
- [x] **TASK19-R05 UNKNOWN 更新事务归属**：恢复读取事务只执行单条 UNION ALL + 服务端游标，不 UPDATE/不中途 commit；若批内有初始 lease_until 过期的 ACTIVE，另开条件更新短事务（仅该异常分支使用第二条连接，记录连接池需求）条件 `UPDATE ... WHERE state='ACTIVE' RETURNING` 标 UNKNOWN 并提交后才构造/写 Redis UNKNOWN（PG-first）；条件更新未命中时同短事务一次批量核实最新状态，SETTLED 不再按 UNKNOWN 种子、缺失不种子，禁止陈旧快照覆盖已提交终态；无过期 ACTIVE 批次零额外事务/查询；游标耗尽后结束读取事务。
- [x] **P1-04/P1-05 上限校准与吞吐验证**：`model_control_max_retained_attempts` 候选默认 500,000 经 1 万/10 万/50 万 SETTLED、混合 ACTIVE/UNKNOWN/SETTLED、热点 master、真实字段/deadline、满载 reserve/settle/恢复实测校准；127/128/129、8192/8193 边界、受保护 ACTIVE/UNKNOWN 混入到期候选不饿死可删 evidence、持续 50/s 与 122/s 到期流量 backlog 收敛、快速失败风暴达上限拒绝且有效 ACTIVE 可 settle/renew、释放后恢复，在线 P95/P99/Redis CPU/PG WAL 无不可接受退化；按结果校准批次数/节拍/上限，优先不加新配置/调度器。
- [x] **CODE-R01/R02 模型控制重放语义**：PG evidence 初始 `issued_at`/`lease_until` 冻结不覆写；同 attempt RESERVE 重放只校验稳定身份/原 deadline/epoch/有效状态，不比较 Redis 实时 lease_until 与 PG 初始值；RESERVE ACTIVE REUSE 同时校验 deadline、lease_until>now、state=ACTIVE，过期 ACTIVE 返回 `MODEL_CALL_LEASE_LOST` 交 SWEEP；真实回归覆盖 reserve→renew→reserve 返回同一 reservation 且容量不重复、过期 ACTIVE 重放拒绝。
- [x] **CODE-R03 Evidence 正常路径 SQL**：reserve `INSERT ... ON CONFLICT DO NOTHING RETURNING`、冲突才读原记录校验；finalize 条件 `UPDATE ... RETURNING`、无命中才读原行分类幂等/缺失/身份错误/非法状态；数据库时间折入 SQL 保持 PG 服务端时钟与 PG-first 校验/矛盾拒绝语义；SQL 捕获测试证明正常路径 6→2 条并实测 195 调用 SQL 收益。
- [x] **P1-06/P2-02 最终门禁与文档统一**：修正设计/任务拓扑为最新探针 4M2R（不改历史基线）；扩展现有 B-01；强化性能门禁校验器：候选产物必须绑定本轮实际生产源码版本/源码摘要（禁止复用 TASK-018 旧候选或单 Run 通过即整体通过），缺失必测场景即失败，正常性能与故障恢复分别判定；必测清单覆盖单 Run 195/193、**1000×1（wake 放大/后台 SQL/CPU/admission/first-delta）**、50×50、400/600/800、长 Draft、50/s+122/s 持续到期吞吐、10 万/50 万保留记录内存/恢复/leader 切换、Redis Cluster 切主/不可用；用包含 TASK-016/TASK-019 的代码重新生成候选并运行校验，成功率/吞吐/关键延迟无重复退化；同步 `docs/configuration-inventory.*` 与声明测试（含 `tests/agent_runtime/test_model_control_cleanup_capacity.py`）；128/64/500,000 实测前不改数值。
- [x] **低成本确定性不变量测试**：reserve 正常新增 evidence 恰 1 条 INSERT；finalize 正常完成恰 1 条 UPDATE；renew 零 PG 查询；硬上限检查零新增 Redis RTT；未到期 tombstone 零正常 PG 清理查询；无业务变化零 wake hint；同一维护节拍内扫描次数有界；防止后续需求重新引入 IO/唤醒放大。

### Spec Delta

```json
[]
```

### Log

- [2026-12-16] created
- [2026-12-16T16:47:40.765Z] started tests=28f480180347

### Verification

- 尚未执行
- 2026-12-16T17:35:40.682Z PASS commands=5/5 executed=5 deduped=0 elapsed=36384ms tests=28f480180347 head=afa35985363a dirty=1
  - cleanup-drain-1 PASS exit=0
  - model-control-lua-1 PASS exit=0
  - model-control-recovery-1 PASS exit=0
  - config-inventory-1 PASS exit=0
  - perf-gate-real-1 PASS exit=0
