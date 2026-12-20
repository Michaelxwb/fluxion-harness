---
{"version":1,"requirement":"scheduled-task-hardening"}
---

# Tasks: 定时任务健壮性修复

[PRD](scheduled-task-hardening.prd.md) · [后端设计（v0.8）](scheduled-task-hardening.backend.design.md) · [人工验收场景](scheduled-task-hardening.scenarios.md)

**执行优先级（不是全部强制依赖；强制依赖以各 TASK `Depends` 为准）**：**TASK-001 真实基线与关键 SQL 查询计划**必须阻塞所有生产代码修改 → **TASK-002 FEAT-01 凭据版本修复**在 TASK-001 后独立验证/发布（使用场景 S-13，不依赖 TASK-003 摘要能力；独立提交后再继续）→ **TASK-003→TASK-004**（同一 `resolve_service.py` 顺序实施；FEAT-02/03 优先功能批次）→ 其余功能实现按依赖推进（含 **TASK-019 FEAT-17 平台侧 Skill 输出边界/终态口径修复**，来源成功 Run `3c3258ae-…` 复盘，与 Skill 脚本生产侧修复并行；**TASK-019 是 TASK-016 的前置依赖**，避免性能验证后才合入共享执行路径改动）→ **TASK-016 并发可靠性验证**（必须真实 DB、禁止 skip 静默通过）→ **TASK-017 性能专项 S-11（硬条件）** → **TASK-018 最终功能验收**。共享文件合并顺序：`resolve_service.py`（002→003→004）、`schedule_quota.py`/`schedule_confirm.py`（008→010→011）、`scheduler/service.py`（009→010→011→012）、`schedule_drafts.py`（013→014）。详细设计与场景回溯见 [后端设计](scheduled-task-hardening.backend.design.md) §2.5.3/§3.4/§3.6/§6 与 [场景](scheduled-task-hardening.scenarios.md)；FEAT→TASK 映射：FEAT-01→002；FEAT-02→003；FEAT-03→004；FEAT-04→008；FEAT-05→005/006；FEAT-06/07→009；FEAT-08/09/14→011；FEAT-10→010；FEAT-11→012；FEAT-12→013；FEAT-13→014；FEAT-15→015；FEAT-16→002/007/012/016；FEAT-17→019；性能门禁→001/016/017；最终验收→018。

---

## TASK-001: 实现前基线、关键 SQL 查询计划与性能门禁采集器

- **Status**: done
- **Depends**:
- **Source**: scheduled-task-hardening.backend.design.md#2.5.3 非功能指标与性能门禁, #3.7.3 性能设计, #3.7.4 可靠性设计, #5.3 未决问题; scheduled-task-hardening.prd.md#5 非功能需求
- **Scenarios**: S-11
- **Spec-Refs**: test/harness-test#RULE-test-001
- **Paths**: .code-flow/tasks/2026-12-19/scheduled-task-hardening/baseline/**, tests/agent_worker/test_scheduled_task_hardening_baseline.py, tests/agent_worker/test_required_pytest_runner.py, scripts/verify_scheduled_task_hardening_baseline.py, scripts/run_required_pytest.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "baseline-collector",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_task_hardening_baseline.py",
      "tests/agent_worker/test_required_pytest_runner.py"
    ],
    "timeout": 300,
    "parallel": true
  },
  {
    "id": "baseline-real-gate",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/verify_scheduled_task_hardening_baseline.py",
      "--manifest",
      ".code-flow/tasks/2026-12-19/scheduled-task-hardening/baseline/baseline-manifest.json"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在修改任何生产代码前，用现有 `runtime-pg-io-reduction` 基线采集/对比能力（`.code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/`，不另建性能框架）采集本需求的同环境基线并固化关键 SQL 查询计划，作为后续所有门禁的唯一改造前对照。历史基线数据不能直接替代本需求同负载 A/B。采集对象：正常 AGENTIC Fire（单任务低负载/同用户集中到期/多用户集中到期）、稳定 QUOTA/OVERLAP 跳过路径、多副本空闲轮询、任务列表/详情最近 Fire、领取查询（大量未来 Schedule + 少量到期 + 0/极少量坏 Revision；含 `OR current_revision_id IS NULL` 候选改造前计划）、Draft 读取；分项记录 SQL 次数、事务数、Buffer 读取、WAL、DB 耗时、吞吐与 P95/P99 口径，以成功处理 occurrence 归一化；同刻到期延迟记录“计划触发→Execution 创建完成”口径。另实现基线产物 schema/比较器校验（缺样/环境/版本不一致/混淆正常与跳过/合成样本冒充必须失败），支持后续 TASK-017 硬门禁；本 TASK 不改变生产行为。

- **Invariants / Failure cases**: 改造前样本不可被后续覆盖；基线缺失/环境不一致/样本不足/合成冒充必须非零失败而非静默通过；不连接生产库或真实外部平台；探针不打印凭据；设计 §2.5.3 判定口径与 RISK-10/RISK-12/RISK-13/RISK-17。**声明测试必须校验真实基线完整性**：真实采集产物存在且可解析、三种负载（单任务低负载/同用户集中/多用户集中）均有有效样本、正常与跳过路径分开、PostgreSQL 指标与 `EXPLAIN(ANALYZE,BUFFERS)`、环境与版本信息、源码版本及工作区摘要可追溯；真实产物缺失、空样本或合成数据冒充时脚本返回非零退出码。同时实现通用必测测试执行器 `scripts/run_required_pytest.py`（供 TASK-010/011/016/017 复用）：缺 `DATABASE_URL`/缺表/迁移版本不符/任何必测用例 skip 均按非零失败/环境阻塞处理，不修改全局 pytest 默认行为（RISK-18）。
- **Verification**: 采集器/比较器/基线完整性脚本单元测试（合成样本、缺样、空样本、环境不一致、合成冒充、退化拒绝均非零失败）+ `scripts/verify_scheduled_task_hardening_baseline.py --manifest baseline/baseline-manifest.json` 真实基线硬校验（TASK-001 声明测试不可跳过）；真实基线与 EXPLAIN 产物路径/摘要/环境记录在 `baseline/**`，由 TASK-017 复用同一校验逻辑；场景 S-11（基线部分，人工复核）。
- **Non-goals / Compatibility**: 不修改 Worker/Console/Runtime 生产逻辑；不引入新压测框架；不把本地结果当生产容量结论；后续任务不得删除/改写本任务基线；不改变全局 pytest 默认 skip 行为。

### Checklist

- [x] 核对并复用 runtime-pg-io-reduction 的采集/比较能力与环境约定，确定本需求同负载基线清单与固定数据规模/索引/配置/并发/预热条件。
- [x] 在隔离环境采集改造前基线并保存原始样本/摘要/环境信息到 `baseline/**`；禁止用改造后数据覆盖。
- [x] 采集并记录关键 SQL 的 `EXPLAIN (ANALYZE, BUFFERS)`：领取查询（含大量未来 + 少量到期 + 坏 Revision）、最近 Fire、配额计数、Draft 读取；明确扫描行数/Buffer/耗时及现有索引是否可用。
- [x] 采集正常 AGENTIC Fire（三种负载）与跳过路径的 SQL 次数、事务数、Buffer、WAL、DB 耗时、吞吐/P95/P99（按成功 occurrence 归一化；正常/跳过分开统计）。
- [x] 实现基线产物 schema/比较器校验与合成测试，覆盖缺样/空样本/环境不一致/合成冒充/退化与非退化对照；不依赖本地压测文件即可在 CI 运行合成测试。
- [x] 实现 `scripts/verify_scheduled_task_hardening_baseline.py` 并在 TASK-001 声明测试中执行真实 `baseline/baseline-manifest.json` 校验：真实产物存在可解析、三种负载有效样本、正常/跳过分开、PG 指标/EXPLAIN/环境版本/源码版本与工作区摘要齐全；缺失/空/合成冒充返回非零退出。
- [x] 实现 `scripts/run_required_pytest.py`（隔离 DB/迁移检查、`--junit` 输出解析、任何必测 skip 失败、executed/failed/skipped 计数校验）与合成回归测试；不改全局 pytest 默认行为。
- [x] 记录基线产物路径与摘要供 TASK-016/TASK-017 使用；确认后续任务可以引用同一采集口径与必测执行器。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:00:42.084Z] started tests=e5b2ede12026

### Verification

- 尚未执行

---
- 2026-12-18T18:04:33.111Z PASS commands=2/2 executed=2 deduped=0 elapsed=12489ms tests=e5b2ede12026 head=77d84306ed9f dirty=1
  - baseline-collector PASS exit=0
  - baseline-real-gate PASS exit=0
## TASK-002: FEAT-01 模型池成员凭据版本冻结修正与 API-09 诊断（可独立发布）

- **Status**: done
- **Depends**: TASK-001
- **Source**: scheduled-task-hardening.backend.design.md#3.6 FEAT-01/02/03 Console 准入材料, #3.4 INV-01, #3.7.1, #3.7.5, #3.7.6; PRD FEAT-01/RULE-01; RISK-01/R-01
- **Scenarios**: S-13, E-01, B-02
- **Spec-Refs**: model/harness-model#RULE-model-001, snapshot/harness-snapshot#RULE-snapshot-001, secret/harness-secret#RULE-secret-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/application/resolve_service.py, packages/contracts/src/muad_contracts/resolve.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/model_deployment_repository.py, apps/console-platform/backend/src/muad_console_platform/application/runtime_credentials.py, apps/agent-worker/src/muad_agent_worker/infrastructure/console_credentials.py, apps/agent-worker/src/muad_agent_worker/application/agentic/model.py, tests/console_internal/test_scheduled_v2_credential_revision.py, tests/console_internal/test_capacity_webchat_resolve_credential.py, tests/agent_worker/test_scheduled_v2_agentic_credential_revision.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "credential-revision-console",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/console_internal/test_scheduled_v2_credential_revision.py",
      "tests/console_internal/test_capacity_webchat_resolve_credential.py"
    ],
    "timeout": 300,
    "parallel": true
  },
  {
    "id": "credential-revision-worker",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_v2_agentic_credential_revision.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

修复定时 AGENTIC 线上 `MODEL_CREDENTIAL_CHANGED` 根因：Console 准入材料冻结池成员版本时必须取 `model_credential.revision`（与 API-09 `_frozen_selection` 同一事实源），用一次 JOIN 查询同时取成员与真实凭据版本（不增加额外数据库往返）；保持 `pool_members[].revision` 字段名与快照 v4 形状不变，更新契约/代码注释语义（`packages/contracts/src/muad_contracts/resolve.py`）。API-09 409 `MODEL_CREDENTIAL_CHANGED` 的响应 `data` 增加非密钥定位字段（`deployment_id`/`credential_id`/`expected_revision`/`actual_revision`，仅存在字段），Worker 保存 context、日志与非密钥错误摘要携带，用户可见错误码/响应封套不变；绝不返回 api_key/base_url 明文。真实轮换竞争仍按既有 `_release_unsent` 与有界重选/显式失败处理。**独立发布边界**：本任务完成后即可针对凭据版本修复独立提交/验证/发布；其独立验收使用 **S-13**（周期 CRON、未配置摘要模型即可完成已有任务更新 Key/成员权重/真实轮换竞争验证），不依赖 TASK-003 的摘要模型能力，也不等待调度/性能任务。

- **Invariants / Failure cases**: 设计 INV-01/RULE-01；成员版本与凭据版本不等时冻结值仍为凭据版本；凭据更新后原定时任务下一次自然触发使用新版本成功（不得要求重建）；修改池成员权重不产生错误版本冲突；冻结后解析前真实更新 Key 仍返回 `MODEL_CREDENTIAL_CHANGED` 并安全释放未发送预占；跨租户/跨用户 404 语义不变；无密钥泄漏（B-02）。
- **Verification**: 新增 Console 测试（版本不同场景冻结为凭据版本、JOIN 单次查询、API-09 409 data 无密钥）；Worker 测试（ID 一致/不一致诊断、真实竞争释放与重选、错误消息非密钥）；独立发布场景 S-13（周期 CRON 已有任务更新 Key/权重无需摘要模型）/E-01/B-02；完整 S-01 的摘要+凭据联合验收留待 TASK-018。
- **Non-goals / Compatibility**: 不改字段名、不加兼容转换/双轨；不处理摘要模型快照（TASK-003）、SKILL 解耦（TASK-004）、调度租约（TASK-010）；不改对外错误码与 HTTP 状态。

### Checklist

- [x] 在 Console 仓储/准入材料实现单次 JOIN 查询取成员 + `credential.revision`，构造 `pool_members[].revision` 来源改为凭据版本；确认不额外多打 DB。
- [x] 更新 `ScheduleModelMaterials` 文档/注释：`pool_members[].revision` 明确为凭据版本；保持字段形状与快照 hash 口径。
- [x] API-09 `_frozen_selection` 409 增加非密钥诊断 data；确认 deployment/credential 错配与版本不符字段准确、不含明文。
- [x] Worker `ConsoleCredentialClient` 保留 data context，`ModelPoolError`/日志/非密钥错误摘要携带；验证既有 `_release_unsent`/重选路径不回归。
- [x] 补回归测试覆盖：deployment.revision ≠ credential.revision、"修改凭据后原任务下一次触发成功"、修改成员权重无冲突、冻结后解析前更新 Key 竞争、跨租户/owner 门控、无密钥输出。
- [x] 验证 TASK-001 基线中涉及的 Console 准入材料调用次数未增加（无额外往返）；记录测试输出。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "model/harness-model",
    "rule": "模型执行快照中的凭据版本必须来自实际凭据记录（model_credential.revision）；模型池成员关系版本（model_deployment.revision）不得替代凭据版本。凭据冻结引用解析与 API-09 版本校验必须使用同一凭据版本事实源。",
    "evidence": "PRD FEAT-01/RULE-01、后端设计 §3.6 FEAT-01、线上故障 task-1021916e-f7ec-4d5f-85c6-5693d05ea96d"
  }
]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:04:37.339Z] started tests=350163f7a630

### Verification

- 尚未执行

---
- 2026-12-18T18:05:52.596Z PASS commands=2/2 executed=2 deduped=0 elapsed=15022ms tests=350163f7a630 head=77d84306ed9f dirty=1
  - credential-revision-console PASS exit=0
  - credential-revision-worker PASS exit=0
## TASK-003: FEAT-02 摘要模型完整快照与 Worker 降级

- **Status**: done
- **Depends**: TASK-002
- **Source**: scheduled-task-hardening.backend.design.md#3.6 FEAT-01/02/03, #3.4 INV-02, #3.7.1, #3.7.4; PRD FEAT-02/RULE-02; RISK-06/R-01
- **Scenarios**: S-01, E-02
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-001, model/harness-model#RULE-model-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/application/resolve_service.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/compaction.py, apps/agent-worker/src/muad_agent_worker/application/agentic/model.py, tests/console_internal/test_scheduled_v2_summary_model_snapshot.py, tests/agent_worker/test_scheduled_v2_agentic_summary.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "summary-snapshot-console",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/console_internal/test_scheduled_v2_summary_model_snapshot.py"
    ],
    "timeout": 300,
    "parallel": true
  },
  {
    "id": "summary-worker",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_v2_agentic_summary.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

使配置了摘要模型的定时 AGENTIC 真正可用并按压缩降级原则容错：Console `_summary_model` 仅对 AGENTIC 解析配置，冻结完整 `SnapshotModel` 形状（`id/revision/deployment_id/model_json{model_id,protocol,params,base_url}/pool_members(credential revision)/summary_model:None`），校验 summary 模型 enabled 与可执行成员；配置了引用但缺失/禁用/无凭据/非法引用时返回永久准入错误（`MODEL_MISSING/MODEL_DISABLED/CREDENTIAL_MISSING` + `admission_code/repair`），未配置/空串才返回 None。Worker `_compactor`：配置启用且快照 summary_model 可解析时实际构造 `SummaryGenerator`；已受理旧快照/损坏数据不可解析时**不终止任务**，保留原始上下文、跳过摘要层、不回退主模型，记录 warning + `context_compaction_total{layer="summary"}` 指标（`FAILED/SKIPPED` 口径按现有指标约定）；运行期摘要调用失败/被拒复用既有 `agentic_summary_call_failed`/`agentic_summary_rejected` 降级。不添加历史快照兼容转换。

- **Invariants / Failure cases**: 设计 INV-02/RULE-02；新任务非法摘要配置准入拒绝不建 Execution；已受理坏/旧快照降级跳过摘要且主任务完成；摘要模型不可用时 CRON 进 NEEDS_ATTENTION/ONCE ENDED(ADMISSION_FAILED)；快照无密钥、大小上限/不可变 hash 保持；不得回退主模型或静默吞掉降级（warning+metric 可见）。
- **Verification**: Console 测试（完整快照形状可被 Worker `summary_from_snapshot` 解析、各失败码/repair、未配置返回 None、无密钥）；Worker 集成测试（摘要层实际被调用、旧快照不可解析降级保留上下文+指标+主任务完成、运行期摘要失败降级）；S-01/E-02。
- **Non-goals / Compatibility**: 不做历史快照转换、不改写既有坏数据；不改 Run 侧摘要模型契约；不扩展摘要模型选择逻辑（沿用 `compaction.summary.model_ref`）。

### Checklist

- [x] Console `_summary_model` 返回完整 SnapshotModel 形状并校验 enabled/可执行成员/引用合法性；失败走永久准入错误与既有修复动作映射；非 AGENTIC 不解析摘要。
- [x] 保证摘要模型池成员版本同样取凭据版本（复用 TASK-002 的 JOIN 查询，无额外往返）。
- [x] Worker `_compactor` 正常路径构造摘要目标；不可解析时记录 warning + 指标并降级为不摘要（不回退主模型、不抛错终止）。
- [x] 测试覆盖 S-01 摘要实际生效、E-02 准入拒绝/恢复、旧快照降级与运行期摘要失败降级；验证无密钥输出与快照 hash/大小校验。
- [x] 更新相关既有测试/fixtures 的快照摘要模型形状（如有），确保全量相关套件通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:07:45.869Z] started tests=1e1b7045e683

### Verification

- 尚未执行

---
- 2026-12-18T18:12:15.201Z PASS commands=2/2 executed=2 deduped=0 elapsed=7228ms tests=1e1b7045e683 head=f41c77ae0a36 dirty=1
  - summary-snapshot-console PASS exit=0
  - summary-worker PASS exit=0
## TASK-004: FEAT-03 SKILL/REMINDER 模型依赖裁剪与最小身份快照

- **Status**: done
- **Depends**: TASK-003
- **Source**: scheduled-task-hardening.backend.design.md#3.6 FEAT-01/02/03, #3.4 INV-03, #3.7.1; PRD FEAT-03/RULE-03; OQ-04
- **Scenarios**: S-02
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001, model/harness-model#RULE-model-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/application/resolve_service.py, tests/console_internal/test_scheduled_v2_mode_model_dependencies.py, tests/console_internal/test_scheduled_v2_admission_materials.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "mode-model-dependencies",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/console_internal/test_scheduled_v2_mode_model_dependencies.py",
      "tests/console_internal/test_scheduled_v2_admission_materials.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

移除 SKILL_PLAN 与 REMINDER 对模型 enabled/凭据/成员池/摘要的无效依赖：`resolve_service._model_materials` 对非 AGENTIC 模式只读 `ModelDefinition` 身份并返回 `pool_members=[]`、`summary_model=None`、无 `deployment_id/base_url`，不调用 `list_members`/selection/摘要解析；模型软删对非 AGENTIC 不阻塞（行缺失才 `MODEL_MISSING`），AGENTIC 仍完整校验 enabled/deleted/selection/summary。保持 Snapshot v4 `SnapshotModel` 形状与历史快照可读，不改快照 schema。

- **Invariants / Failure cases**: 设计 INV-03/RULE-03；模型禁用/无成员/凭据为空时 SKILL_PLAN 预检/确认/Fire 准入通过并正常执行；REMINDER 不依赖 Skill/Model 凭据/工具；AGENTIC 对照仍按规则被拒绝（MODEL_DISABLED/CREDENTIAL_MISSING）并进入待处理；快照合同校验/无密钥/大小/hash 不回归；SKILL 快照仍合法（无成员池时 `SnapshotModel` 字段满足 schema）。
- **Verification**: 三模式准入矩阵测试（模型禁用/删除/无凭据、AGENTIC 对照、REMINDER/SKILL 成功、快照字段断言、无成员池查询发生——可用查询计数/仓库 mock/spy 断言）；S-02 集成场景。
- **Non-goals / Compatibility**: 不改变快照 schema/推理执行器；不改 SKILL 执行器/REMINDER 执行语义；不处理运行时模型调用（SKILL 本就不调用）；不保留旧的“全模式模型池查询”分支。

### Checklist

- [x] 按模式拆分 `_model_materials`：AGENTIC 保留完整校验；REMINDER/SKILL 仅 ModelDefinition 身份（不调用成员/凭据/摘要查询）。
- [x] 确认模型软删/无凭据/无成员时 SKILL 准入与执行可用；AGENTIC 行为不变；REMINDER 行为不变。
- [x] 测试覆盖三模式矩阵、快照字段形状（无 pool/summary、无 base_url）、无多余数据库查询、无密钥；更新受影响既有测试期望。
- [x] 回归相关 Console 准入材料/草稿/快照测试，记录结果。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:12:21.841Z] started tests=807a8e3012ca

### Verification

- 尚未执行

---
- 2026-12-18T18:15:05.067Z PASS commands=1/1 executed=1 deduped=0 elapsed=12622ms tests=807a8e3012ca head=5d68f57c7ece dirty=1
  - mode-model-dependencies PASS exit=0
## TASK-005: 共享契约与设置基础（CRON 校验器、预览依赖标签、Draft 保留与调度配置）

- **Status**: done
- **Depends**: TASK-001
- **Source**: scheduled-task-hardening.backend.design.md#3.6 形态 C 接口, #3.5, #3.2 决策记录; PRD FEAT-05/12/13/14; RULE-05/12/13; OQ-06
- **Scenarios**: S-04, S-08, S-09, S-11
- **Spec-Refs**: time/harness-time#RULE-time-001, api/harness-api#RULE-api-002, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: packages/contracts/src/muad_contracts/scheduling.py, packages/contracts/src/muad_contracts/platform_settings.py, packages/contracts/pyproject.toml, packages/common/src/muad_common/settings.py, apps/console-platform/backend/src/muad_console_platform/application/platform_settings_catalog.py, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/contracts/test_scheduled_v2_cron_validation.py, tests/contracts/test_scheduled_v2_settings.py, tests/contracts/test_scheduled_v2_contracts.py, tests/test_configuration_inventory.py, docs/configuration-inventory.csv, docs/configuration-inventory.md, uv.lock
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "contracts-foundation",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/contracts/test_scheduled_v2_cron_validation.py",
      "tests/contracts/test_scheduled_v2_settings.py",
      "tests/contracts/test_scheduled_v2_contracts.py",
      "tests/test_configuration_inventory.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

建立各实现任务共用的契约/设置基础：① 在 contracts 增加共享 `validate_cron_expression`（严格 5 段 + 仅允许数字/`*`/`,`/`-`/`/` 词法 + 拒绝 `@` 别名与 `R/H/L/#`/字母扩展 + 用固定参考时间由 croniter 验证存在可计算下一槽，如 `0 9 31 2 *` 拒绝），供 `Recurrence` validator 与后续 Worker/Runtime 复用；contracts 增加 croniter 依赖并更新 lock；② `SchedulePreview` 增加 `dependency_labels: list[str] = []`（默认空兼容）并更新材料/快照字段文档语义（pool revision=credential revision；summary_model 为完整 SnapshotModel 形状；非 AGENTIC 最小身份）；③ `ScheduleSettings` 增加 `max_draft_history_days`（元数据 min/max/unit 按设置体系统一风格），同步 Console settings catalog 与前端 zh-CN/en-US 设置字段文案；④ `SharedSettings` 增加 `scheduler_admission_concurrency` 与 `scheduler_fire_lease_sec`，并更新配置清单/文档。本任务不修改业务执行流（后续 TASK-006/013 等接入）。

- **Invariants / Failure cases**: 设计 RULE-05/12/13、决策记录 CRON/草稿设置/大突发配置；非法/6 段/别名/随机/无合法日期一律拒绝；合法 5 段/现有测试通过；新设置字段默认值兼容旧设置文档与旧配置；配置清单/契约测试同步，不留文档漂移；不为新字段引入兼容双轨。
- **Verification**: 契约测试覆盖合法/非法 CRON 矩阵、Recurrence validator、SchedulePreview 默认/带标签序列化、设置字段默认/边界/错误；配置清单测试；前端 i18n 字段 key 校验（现有测试）。
- **Non-goals / Compatibility**: 不实现 authoring/worker 校验接线（TASK-006）；不实现预览渲染/清理业务（TASK-013/TASK-014）；不调整既有设置默认值语义；不改前端页面交互。

### Checklist

- [x] 实现 `validate_cron_expression` 与 `Recurrence` validator；contracts 引入 croniter 依赖并更新 uv.lock，验证与既有 croniter 实例兼容。
- [x] 增加 `SchedulePreview.dependency_labels`；更新 scheduling/resolve 契约注释语义（credential revision、summary_model 形状、非 AGENTIC 身份）。
- [x] 增加 `ScheduleSettings.max_draft_history_days` 并同步 Console catalog 与前端 i18n 文案；补设置契约测试。
- [x] 增加 `SharedSettings.scheduler_admission_concurrency` / `scheduler_fire_lease_sec`（含合理默认/范围），运行配置清单再生与测试，确认 `docs/configuration-inventory.*` 同步。
- [x] 补契约测试矩阵并确保现有 contracts/settings/configuration-inventory 套件通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:15:09.669Z] started tests=799047739d4b

### Verification

- 尚未执行

---
- 2026-12-18T18:21:24.257Z PASS commands=1/1 executed=1 deduped=0 elapsed=61544ms tests=799047739d4b head=f5248db47ab1 dirty=1
  - contracts-foundation PASS exit=0
## TASK-006: CRON 严格五段校验在所有入口统一

- **Status**: done
- **Depends**: TASK-005
- **Source**: scheduled-task-hardening.backend.design.md#3.6 形态 C（CRON）, #3.2 决策记录; PRD FEAT-05/RULE-05; RISK-07
- **Scenarios**: S-04, E-03
- **Spec-Refs**: time/harness-time#RULE-time-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/schedule_authoring.py, apps/agent-worker/src/muad_agent_worker/scheduler/recurrence.py, apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py, tests/agent_runtime/test_schedule_authoring_compiler.py, tests/agent_worker/test_scheduled_v2_recurrence.py, tests/agent_worker/test_scheduled_v2_drafts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "cron-authoring",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_schedule_authoring_compiler.py"
    ],
    "timeout": 300,
    "parallel": true
  },
  {
    "id": "cron-worker",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_v2_recurrence.py",
      "tests/agent_worker/test_scheduled_v2_drafts.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

让 Runtime authoring 编译器、Worker `build_rule`/Draft 预检/失败路径与共享契约使用同一个 `validate_cron_expression`：Runtime 不再只做 `len(cron.split()) != 5`，Worker `build_rule` 复用词法+可计算下一槽校验并保留时区/ONCE 互斥语义；Draft 非法 CRON 返回稳定错误（字段定位/`SCHEDULE_DRAFT_INVALID` 等既有错误体系），不出现“创建成功但计算下一次抛异常”或随机/按月漂移。Fire 路径遇历史非法 Revision 按既有准入/坏行处理（坏行转 `NEEDS_ATTENTION(RECURRENCE_INVALID)`，见 TASK-010 接线，本任务确保 build_rule 抛出预期错误）。

- **Invariants / Failure cases**: RULE-05/RULE-time-001；6 段、`@alias`、随机 `R`、`L/#`、非法范围、无合法日期在所有入口一致拒绝；合法 5 段 DST/时区计算不回归；错误字段/原因可读；非法 recurrence 存量 Schedule 的 Fire 构建显式失败并可被坏行逻辑处理。
- **Verification**: Runtime 编译器测试（合法/非法矩阵含 `0 9 31 2 *`、`R * * * *`、`@hourly`、4/6 段、非法范围）；Worker recurrence/drafts 测试同矩阵与错误码断言；契约层与两层入口结论一致对比；S-04/E-03。
- **Non-goals / Compatibility**: 不自动改写存量数据；不实现完整自研 cron 解析器（复用 croniter + 严格词法）；不改变时区/DST 语义。

### Checklist

- [x] 在 `schedule_authoring._recurrence` 使用共享 `validate_cron_expression` 替代仅段数判断，错误码/字段保持既有稳定契约。
- [x] 在 Worker `build_rule`（及 Draft 预检路径）调用共享校验；非法 cron 抛出统一 `ValueError`/映射为既有错误，不静默。
- [x] 补齐三层一致性与边界测试（含 croniter 无合法下一槽/随机扩展/别名/段数/范围），更新既有测试中依赖旧宽松行为的用例。
- [x] 确认合法表达式在时区/DST 场景的现有测试全部通过；记录测试输出。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:21:31.965Z] started tests=79f260be744f

### Verification

- 尚未执行

---
- 2026-12-18T18:23:26.548Z PASS commands=2/2 executed=2 deduped=0 elapsed=28557ms tests=79f260be744f head=480de9937bd0 dirty=1
  - cron-authoring PASS exit=0
  - cron-worker PASS exit=0
## TASK-007: 可观测性基础（延迟桶族、指标目录与诊断字段约定）

- **Status**: done
- **Depends**: TASK-005
- **Source**: scheduled-task-hardening.backend.design.md#3.7.6 可观测性设计, #3.7.5 安全性设计, #3.7.1; PRD FEAT-16/RULE-13; B-02
- **Scenarios**: B-02, S-11
- **Spec-Refs**: logging/harness-log, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-worker/src/muad_agent_worker/application/agentic/compaction.py, tests/agent_worker/test_scheduled_v2_observability_metrics.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "scheduled-observability-metrics",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_v2_observability_metrics.py",
      "tests/agent_worker/test_scheduled_v2_observability.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

为后续调度/执行任务提供统一可观测性基础：① 在 Worker metrics 抽取/复用与 runtime `record_latency` 同口径的延迟桶 helper（`_le_<bound>`/`_sum`/`_count`，支持 P95/P99），定义 `schedule_admission_duration_seconds` 等延迟指标族并登记 CATALOG（不用最近值 Gauge）；② 新增并登记本需求指标（`schedule_admission_total{status}`、`schedule_fire_lease_lost_total`、`schedule_invalid_state_total{reason}`、`schedule_precheck_raced_total`、`schedule_fire_claim_total{outcome}`、维护协调/业务扫描分开的 `maintenance_leader_coordination_total{source,outcome}` 与 `maintenance_scan_total{loop,runner}`），label 闭集、无 UUID/正文；③ 建立结构化日志字段白名单与诊断约定（tenant/schedule/fire/execution 非密钥 ID、reason/code、凭据版本非密钥字段；禁止 payload/prompt/key/route 内部身份），支持后续任务统一使用与 B-02 泄露测试。

- **Invariants / Failure cases**: 设计 INV-17/NFR-SEC-01/RULE-13；延迟桶可正确计算分位数（样本边界、0/负值截断、多 label 分离）；新指标无流量也出现在 `/metrics` 目录；label 无资源 ID/正文/密钥；日志脱敏与字段约定有测试；不新增外部监控依赖。
- **Verification**: 指标单元测试（bucket/sum/count、分位数计算、catalog 声明、label 闭集与非法 label 防漏）；日志/诊断结构测试（无秘密、字段集合）；既有 observability 测试回归；B-02 场景辅助证据。
- **Non-goals / Compatibility**: 不搭建 Prometheus/Grafana 或新框架；不改旧指标既有名字/口径；不实现具体调度业务逻辑（后续 TASK-010/011/012/016 接入）。

### Checklist

- [x] 抽取/实现共享延迟桶 helper 并接入 worker metrics，登记延迟桶族 CATALOG；验证 `/metrics` 输出与 P95/P99 计算。
- [x] 添加并登记本需求新增指标常量/CATALOG，确保 label 均为封闭取值/常量且无敏感信息。
- [x] 固化结构化日志字段白名单与诊断输出 helper/约定（非密钥版本诊断、失败原因、无正文/密钥），提供测试用例。
- [x] 运行新增与既有 observability 测试，确认无回归；记录结果。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:23:26.730Z] started tests=d3ecc3b56293

### Verification

- 尚未执行

---
- 2026-12-18T18:26:14.320Z PASS commands=1/1 executed=1 deduped=0 elapsed=7231ms tests=d3ecc3b56293 head=0e334c5f7774 dirty=1
  - scheduled-observability-metrics PASS exit=0
## TASK-008: FEAT-04 Schedule 数量配额确认边界复检

- **Status**: done
- **Depends**: TASK-001
- **Source**: scheduled-task-hardening.backend.design.md#3.6 FEAT-04, #3.4 INV-04, #3.7.2; PRD FEAT-04/RULE-04; RISK-02
- **Scenarios**: S-03
- **Spec-Refs**: api/harness-api#RULE-api-002, persistence/harness-data#RULE-data-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/schedule_confirm.py, apps/agent-worker/src/muad_agent_worker/api/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/application/schedule_quota.py, tests/agent_worker/test_scheduled_v2_confirm_quota.py, tests/agent_worker/test_scheduled_v2_confirm.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "confirm-quota",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_v2_confirm_quota.py",
      "tests/agent_worker/test_scheduled_v2_confirm.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

在确认创建 Schedule 的同一事务边界、用户配额 advisory lock 内复检 `PlatformSettings.schedule.max_schedules_per_user`：confirm endpoint 传入 `ScheduleQuota.from_settings(settings)`；`ScheduleConfirmService.confirm` 在锁 Draft 后、`_mark_confirmed` 前对 `kind=CREATE` 调用 `ensure_schedule_capacity`；失败返回 `SCHEDULE_QUOTA_EXCEEDED` 并整体回滚（Draft 保持 PENDING，无 Schedule/Revision 残留）。UPDATE 不占新增名额；reject 不需 quota；幂等重放、确认 ref 唯一、config_version CAS 行为不变。

- **Invariants / Failure cases**: 设计 INV-04/RULE-04；批量创建 N 个 Draft 后逐个确认不可超配额；并发确认不超配额且失败方无半条写入；UPDATE 不受数量限制；Draft 行锁→用户 advisory 锁序无环；错误码/HTTP 状态/消息目录既有约定。
- **Verification**: 真实 PG 集成测试：预建超配额 Draft 逐个确认、并发确认竞争、UPDATE 成功、reject 不影响、回滚无残留、幂等重放一致；保留既有 confirm 测试回归；S-03。
- **Non-goals / Compatibility**: 不移除 Draft 创建时既有前置检查（仍保留提示性拒绝）；不改配额默认值/字段；不改前端。

### Checklist

- [x] `api/schedule_drafts.py` confirm 传入 quota；`ScheduleConfirmService.confirm` 对 CREATE 在锁内调用 `ensure_schedule_capacity`，失败异常上抛回滚。
- [x] 保持 Draft 锁→advisory 锁顺序、UPDATE/reject 路径行为与幂等重放规则不变。
- [x] 新增集成测试覆盖批量/并发确认配额、回滚无残留、UPDATE 不受限、reject 不受影响；运行既有 confirm 测试回归。
- [x] 记录测试输出，确认无新增无意义查询/事务。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:26:14.516Z] started tests=6d6c89f9b83a

### Verification

- 尚未执行

---
- 2026-12-18T18:28:11.875Z PASS commands=1/1 executed=1 deduped=0 elapsed=19185ms tests=6d6c89f9b83a head=04fca7b3fd96 dirty=1
  - confirm-quota PASS exit=0
## TASK-009: FEAT-06/07 统一 OccurrencePlan、枚举截断与原子 write_fire

- **Status**: done
- **Depends**: TASK-001, TASK-006
- **Source**: scheduled-task-hardening.backend.design.md#3.6 FEAT-06/07（统一计划模型与固定事务顺序）, #3.4 INV-06~09, #3.7.1, #3.7.2; PRD FEAT-06/07/RULE-06/07; OQ-01; RISK-04/R-02
- **Scenarios**: S-05, B-01, E-06
- **Spec-Refs**: time/harness-time#RULE-time-001, worker/harness-worker#RULE-worker-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/scheduler/recurrence.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, tests/agent_worker/test_scheduled_v2_plan_entries.py, tests/agent_worker/test_scheduled_v2_recurrence.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_worker/test_scheduler_misfire.py, tests/agent_worker/test_scheduler.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "plan-entries",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_v2_plan_entries.py",
      "tests/agent_worker/test_scheduled_v2_recurrence.py",
      "tests/agent_worker/test_scheduled_v2_fire.py",
      "tests/agent_worker/test_scheduler_misfire.py",
      "tests/agent_worker/test_scheduler.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

按 v0.4 设计重构计划槽模型与 `write_fire`：① `OccurrencePlan` 统一为 `entries`（最多一个 FIRE；MISFIRE/NON_WORKDAY/CALENDAR_UNAVAILABLE 聚合条目含首槽+slots_count/missed_count）+ `dst_events` + `dst_gap_slots` + 派生 `slots_consumed`；删除多字段重复状态与旧兼容分支，直接更新 `SchedulerLoop`/fixtures 调用方。② 槽枚举器只处理到期非 gap 槽参与分类，未来槽只用于 `next_fire_at`；`until`/`max_occurrences` 在枚举阶段截断；`workday_only` 仅作用于到期槽；`recent` 非空执行最近合法槽，其余聚合 MISFIRE；DST gap 只计槽+独立事件，不计入 missed_count，恒等式 `occurrence_count 增量 = Σ(1+missed_count) + dst_gap_slots`。③ `write_fire` 固定判定顺序：锁 Schedule→新语句锁后栅栏（本任务先不引入租约列，只验证现有 status/revision/pointer 条件）→任何业务写入前完成权威配额/重叠判定→需重准入则零业务写入退出→确定结果→统一写全部 Fire/Execution/Event→一次更新计数指针。④ Fire 或 Execution 非预期唯一键冲突整体回滚（移除 Execution 冲突查已有 ID 原行为；删除 `_advance_conflict`）；回滚后重读权威状态，**本任务只验证原指针/Revision/状态仍匹配**才标 `NEEDS_ATTENTION(FIRE_CONFLICT)`，否则 superseded；**租约有效条件由 TASK-010 引入租约列后再叠加**；禁止静默关联历史 Execution。注意：TASK-010 将在此基础上增加租约栅栏/最终复核与并发 claim；本任务需为 `write_fire` 暴露固定顺序的权威判定阶段（供预检竞争零写入复用），测试可直接驱动。

- **Invariants / Failure cases**: INV-06~09/RULE-06/07；所有边界用例（stale+recent、仅 stale、无 stale、`now-grace` 边界、多槽短间隔、DST gap/fold、ONCE、`until`/`max_occurrences` 截断、workday 混合窗口/日历不可用、未来槽不消费）恒等式与台账一致；Fire/Execution 任一冲突整计划回滚不部分推进；冲突重读条件正确；不得跳过仍未处理的合法槽；旧 `write_fire` 调用方/fixture 全部迁移。
- **Verification**: 新纯函数/集成测试 `test_scheduled_v2_plan_entries.py` 锁定 entries 分区、恒等式、枚举截断、workday 到期槽限制、DST gap 不计 missed_count；`test_scheduled_v2_fire.py`/`test_scheduler_misfire.py`/`test_scheduler.py` 更新并覆盖多 Fire 台账、冲突回滚（Fire 与 Execution）、NEEDS_ATTENTION(FIRE_CONFLICT)/superseded；S-05/B-01/E-06（事务顺序部分）。
- **Non-goals / Compatibility**: 不引入旧 action 兼容分支；不实现租约领取/最终锁后复核（TASK-010）、预检批次/渠道（TASK-011）；不改 Fire 唯一键/Execution 幂等键身份；不迁移存量数据。

### Checklist

- [x] 重构 `recurrence.py` 为统一 `entries` 模型与枚举器，实现 `until`/`max_occurrences` 枚举截断、到期槽 workday、DST gap 独立计数，删除旧重复状态字段。
- [x] 重写 `fire.py` 固定判定顺序与整计划原子写入；Fire/Execution 任一非预期唯一键冲突整体回滚并重读权威状态；移除旧 `_advance_conflict` 与 Execution 冲突返回已有 ID 分支。
- [x] 迁移 `scheduler/service.py`/fixtures 直接调用方到新 plan/API；确保 workday/渠道/重准入零写入阶段的接口可供后续任务使用。
- [x] 更新/新增测试覆盖全部边界、恒等式、Fire/Execution 冲突回滚、FIRE_CONFLICT/superseded 语义；更新旧的 DST gap missed_count 口径测试。
- [x] 运行相关套件并记录输出，确保既有调度/重试/准入行为回归通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:28:12.054Z] started tests=3d4fc6047f8c

### Verification

- 尚未执行

---
- 2026-12-18T18:40:55.234Z PASS commands=1/1 executed=1 deduped=0 elapsed=45892ms tests=3d4fc6047f8c head=dfbc9e6d16f9 dirty=1
  - plan-entries PASS exit=0
## TASK-010: FEAT-10 调度租约领取、领取量、锁后/配额锁后最终复核与坏行隔离

- **Status**: done
- **Depends**: TASK-005, TASK-007, TASK-008, TASK-009
- **Source**: scheduled-task-hardening.backend.design.md#3.5 数据设计, #3.6 FEAT-10/14（租约、写栅栏、配额锁等待）, #3.4 INV-11~14/INV-19, #3.7.1/3.7.2; PRD FEAT-10/RULE-09/RULE-13; R2-02/三次评审边界1; RISK-01/RISK-11/RISK-12
- **Scenarios**: E-03, E-04, S-11
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, time/harness-time#RULE-002, persistence/harness-data#RULE-data-001
- **Paths**: migrations/versions/0070_runtime_pg_io_control_schema.py, apps/agent-worker/src/muad_agent_worker/infrastructure/models/task.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/application/schedule_quota.py, apps/agent-worker/src/muad_agent_worker/application/schedule_lifecycle.py, apps/agent-worker/src/muad_agent_worker/application/schedule_confirm.py, tests/agent_worker/test_schedule_lease_fencing.py, tests/agent_worker/test_schedule_bad_revision_isolation.py, tests/agent_worker/test_scheduled_v2_claim.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-lease-fencing",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_schedule_lease_fencing.py",
      "tests/agent_worker/test_schedule_bad_revision_isolation.py",
      "tests/agent_worker/test_scheduled_v2_claim.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

实现多副本调度租约与坏行隔离：① 迁移 0070（合并原 0071/0072） 为 `task.task_schedule` 增加 `fire_lease_owner varchar(128)`、`fire_lease_until timestamptz`（索引先按 TASK-001 的 EXPLAIN 证据决定，不盲目新增）。② 单条 `WITH candidates ... UPDATE ... RETURNING` 领取，`claim_size = min(scheduler_batch_size, scheduler_admission_concurrency)`（无 *2；动态补充只领当前空闲许可数）；租约用 PG 当前时间计算/校验，不自动续租；租约预算覆盖 Revision/渠道读取、设置读取、预检、准入、写事务锁等待余量并有配置校验。③ 写事务：先锁 Schedule 行，**用新的 SQL 语句**取锁后 PG 时间校验 Schedule 行锁栅栏；随后执行权威配额/重叠判定（`pg_advisory_xact_lock` 可能阻塞），并在**全部阻塞锁完成后的首次业务写入前**合并到已有 SQL 取得 PG 当前时间做最终租约复核（统一只使用 `statement_timestamp()`；该时间必须在新语句中取得或合并进全部阻塞锁完成后的已有权威查询，不新增额外往返，不使用 `clock_timestamp()`），过期零写入退出并记 `schedule_fire_lease_lost`；全部栅栏：`status=ACTIVE AND is_deleted=false AND current_revision_id=:revision_id AND next_fire_at=:original_pointer AND fire_lease_owner=:token AND fire_lease_until>PG_now`。④ 生命周期 pause/cancel/update affecting/resume/NEEDS_ATTENTION 迁移在锁内清 lease；旧 token 写入失败。⑤ 坏行处理覆盖 `current_revision_id IS NULL`（含 next_fire_at 为空）与 Revision 缺失/解析失败/非法 recurrence 的 ACTIVE Schedule：领取条件不再排除空 revision；转 `NEEDS_ATTENTION(REVISION_MISSING/RECURRENCE_INVALID)`、清 `next_fire_at`、清 lease、写事件/指标；按 TASK-001 的领取查询 EXPLAIN 证据选择 OR 表达式或拆分有界查询+必要时最小索引，避免索引退化。⑥ 为后续并行 drain 提供可并发调用结构（不实现 TASK-011 的批次预检/渠道/预检竞争逻辑）。

- **Invariants / Failure cases**: 设计 INV-11~14/INV-19、RULE-09/RULE-13/RISK-01/11/12；同 occurrence 正常路径最多一次材料准入；领取量不超过即时并发；Schedule 行锁等待与配额 advisory lock 等待后租约过期均必须零写入拒绝；锁后新语句取时间而非锁前时间；生命周期清 lease 后旧 token 写失败；坏行不热循环、不长期占队头；`next_fire_at` 绑定领取时原始指针；迁移可回滚且旧版本可运行；`EXPLAIN` 证明领取查询有界（若拆分/索引需记录证据）。
- **Verification**: 新测试 `test_schedule_lease_fencing.py`（多副本领取、token 过期/被接管、Schedule 行锁等待、**配额 advisory lock 等待超租约**、原始指针绑定、生命周期清 lease、迁移升级/降级）；`test_schedule_bad_revision_isolation.py`（空 revision 含 next null、缺失 revision、非法 recurrence → NEEDS_ATTENTION、不占队头/不饿死正常任务、resume 恢复）；既有 claim/lifecycle/confirm 测试回归；S-11 领取查询计划与 E-03/E-04 场景。
- **Non-goals / Compatibility**: 不实现渠道校验/批次预检/并行准入/预检竞争（TASK-011）；不加自动续租；不改 claim 槽位与 `WAITING_*` 语义；不提前添加未经验证的索引；旧 Worker 并行滚动期由 CAS/唯一键兜底（见设计发布顺序）。

### Checklist

- [x] 添加迁移 0070（合并原 0071/0072）（lease 列；索引按 TASK-001 EXPLAIN 证据决定与否/拆分）与 ORM 模型字段，验证 upgrade/downgrade idempotent 回滚。
- [x] 实现单 SQL 批量领取（claim_size=min(batch, admission_concurrency)、batch token 长度校验、PG 时间计算租约）与配置校验（租约预算覆盖全流程、不自动续租）。
- [x] 实现写事务锁后新语句栅栏复核、权威判定后（含配额 advisory lock 等待后）首次写入前最终租约复核（仅用 `statement_timestamp()`，合并已有 SQL 取 PG 时间或新语句），过期零写入退出并记指标。
- [x] 生命周期/确认更新路径清理 lease；坏行处理覆盖空/缺失 Revision 与非法 recurrence，写 attention 原因/事件/指标；实现领取查询计划验证后的查询形式。
- [x] 新增并运行测试覆盖 E-03/E-04/锁等待/配额锁等待/原始指针/迁移；回归既有 claim/lifecycle 测试；记录 S-11 查询计划证据引用。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:41:00.153Z] started tests=25c37115f863

### Verification

- 尚未执行

---
- 2026-12-18T18:52:20.569Z PASS commands=1/1 executed=1 deduped=0 elapsed=23045ms tests=25c37115f863 head=b31cc5744c4c dirty=1
  - schedule-lease-fencing PASS exit=0
## TASK-011: FEAT-08/09/14 渠道能力、批次只读预检、权威配额优化评估、预检竞争与并行 drain

- **Status**: done
- **Depends**: TASK-005, TASK-007, TASK-009, TASK-010
- **Source**: scheduled-task-hardening.backend.design.md#3.6 FEAT-08/09/14（含固定事务顺序/统计共享）, #3.4 INV-06/10/12/15, #3.7.1~3.7.4; PRD FEAT-08/09/14/RULE-08/13; R2-03/R-04
- **Scenarios**: S-06, S-07, E-06, S-11
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, api/harness-api#RULE-api-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, apps/agent-worker/src/muad_agent_worker/application/schedule_quota.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/application/schedule_lifecycle.py, tests/agent_worker/test_schedule_channel_admission.py, tests/agent_worker/test_schedule_precheck_batch.py, tests/agent_worker/test_scheduled_v2_quota.py, tests/agent_worker/test_schedule_trigger.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-channel-precheck",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_schedule_channel_admission.py",
      "tests/agent_worker/test_schedule_precheck_batch.py",
      "tests/agent_worker/test_scheduled_v2_quota.py",
      "tests/agent_worker/test_schedule_trigger.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

① FEAT-08：读取当前 Revision 时用同一 LEFT JOIN 查询取得冻结路由的 `delivery_channel/route_active`（不新增往返）；PUSH 路由缺失/非 ACTIVE/通道不在 `OUTBOUND_CHANNELS` 时在锁外直接产生永久准入错误 `SCHEDULE_DELIVERY_UNSUPPORTED` 不调用 Console；通过后传 `delivery_channel` 使 `delivery_capability_error` 真正生效；调度与 lifecycle resume 共用。② FEAT-09：在 `schedule_quota.py` 实现与权威 `admit_fire` **共享统计定义**（有效 Fire 状态集合、AGENTIC 条件、非终态集合、租户/用户过滤、`local_day_window`、拒绝原因/阈值）的批次只读预检（不取 advisory lock；按 `(tenant,owner,timezone,day-window)` 物化分组一次聚合，禁止每用户 N 次相关子查询；overlap 用批次集合 EXISTS），每批执行一次；评估将权威每日 Fire + 每日 Agentic Fire 合并为一次条件聚合（目标 3→2 查询），以真实 `EXPLAIN (ANALYZE, BUFFERS)`+同负载 A/B 决定，不优则保留原实现；正常路径不按 occurrence 复制预检，写事务权威判定 SQL 保持语义。③ 固定事务顺序中权威判定在首次业务写入前：预检拒绝进入写事务，若权威复核恢复允许则**零业务写入退出并保留当前 claim/lease**，调用方在同一 claim 下锁外做正式准入后再写（不释放 lease、无 growing `seen`、不热循环）；预检为允许做准入后写事务内复核变拒绝仍写 SKIPPED。④ 并行 drain：按 TASK-010 的 claim_size 有界并行（Semaphore/空闲许可）处理，单条异常隔离，接入新增指标/日志（TASK-007）。

- **Invariants / Failure cases**: RULE-08/13/INV-06/10/12/15；PUSH 能力失效不建 Execution（CRON NEEDS_ATTENTION/ONCE ENDED(ADMISSION_FAILED)），NONE/路由无关不误报；预检稳定拒绝时材料解析调用为 0（可用计数断言）；预检不取 advisory、正常路径无按 occurrence 重复 advisory/计数查询；预检统计与权威查询规则一致；预检竞争零业务写入（包括计划中 MISFIRE/其他条目不得提交）且不丢不重复/不热循环；同刻批量无重复准入、claim 量不超过并发、端到端等待口径可观测；配额合并采用有 EXPLAIN/A-B 证据。
- **Verification**: 新测试 `test_schedule_channel_admission.py`（PUSH 正常/路由缺失/非 ACTIVE/不支持通道、NONE、resume 路径、Console 调用计数）；`test_schedule_precheck_batch.py`（共享谓词一致性、分组聚合 SQL 次数/无 N 次子查询、overlap EXISTS、预检零 Console、竞争恢复零业务写入含 MISFIRE 计划、仍拒绝写 SKIPPED、并发/租约保留）；既有 quota/trigger 回归；S-06/S-07/E-06/S-11（功能部分）。
- **Non-goals / Compatibility**: 不改配额默认值/拒绝语义/错误码；不新增排队机制或 `WAITING_*` 行为；不实现提前生成；不改渠道消息格式；不建设新查询缓存/中间层。

### Checklist

- [x] 实现 Revision+DeliveryRoute 单查询读取渠道并接入 scheduler/lifecycle 准入；启用 `delivery_capability_error` 与错误落台账；补测试。
- [x] 在 `schedule_quota.py` 实现共享统计定义的批次只读预检（分组物化一次聚合、overlap EXISTS、不取 advisory），并从 `admit_fire`/预检复用同一谓词/窗口/阈值 helpers。
- [x] 用 EXPLAIN/A-B 评估权威每日 Fire + Agentic Fire 合并查询；记录采用与否的证据；不优则保留原 SQL。
- [x] 实现固定事务顺序下的权威判定与零写入 PRECHECK_RACED 退出、同 claim 重新准入/写事务流程；确保前置 MISFIRE/skip 条目在竞争退出时不提交。
- [x] 实现有界并行 drain（claim_size/Semaphore/空闲许可、异常隔离、无 seen）并接入指标/日志；测试覆盖并发、竞争、跳过零调用、无重复准入。
- [x] 回归 quota/trigger/channel 相关测试并记录输出；保留 S-11 所需的 SQL 计数/EXPLAIN 证据口径。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T18:53:04.158Z] started tests=70bfcedbd59f
- [2026-12-19T11:07:19.531Z] reopen: 修复配额锁快照、轮询失败重试和事务范围

### Verification

- 尚未执行

---
- 2026-12-18T19:01:17.484Z PASS commands=1/1 executed=1 deduped=0 elapsed=21023ms tests=70bfcedbd59f head=cc59107c88f9 dirty=1
  - schedule-channel-precheck PASS exit=0
- 2026-12-19T11:15:56.700Z PASS commands=1/1 executed=1 deduped=0 elapsed=29432ms tests=70bfcedbd59f head=830fd692f861 dirty=1
  - schedule-channel-precheck PASS exit=0
## TASK-012: FEAT-11 维护循环 Redis leader 与 PG 跨周期降级、连接安全与扫描指标

- **Status**: done
- **Depends**: TASK-005, TASK-007, TASK-010
- **Source**: scheduled-task-hardening.backend.design.md#3.6 FEAT-11, #3.4 INV-18, #3.7.2/3.7.4; PRD FEAT-11/RULE-10; R2-04/三次评审边界2
- **Scenarios**: E-05, S-11
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, test/harness-test#RULE-test-001
- **Paths**: packages/common/src/muad_common/leader_election.py, apps/agent-worker/src/muad_agent_worker/worker/leader_fallback.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/human_timeouts.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, apps/agent-worker/src/muad_agent_worker/main.py, tests/agent_worker/test_maintenance_leader_fallback.py, tests/agent_runtime/test_background_loop_leadership.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "maintenance-leader-fallback",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_maintenance_leader_fallback.py",
      "tests/agent_runtime/test_background_loop_leadership.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

为三个不变量维护循环（DeadlineSweeper、`WorkerLoop.reclaim_expired`、`HumanTimeoutLoop`）增加故障降级且保证单位时间扫描次数有界：① `LeaderLease` 暴露最近失败原因，区分“Redis 可用但他人持有”与 `LeaderUnavailable`。② 新增维护 helper（`worker/leader_fallback.py` 或复用 shared 注入 engine/session_factory）：Redis 正常保持单 leader；`LeaderUnavailable` 时通过 PG session advisory lock `pg_try_advisory_lock(hashtextextended('muad:maintenance-fallback:<loop>:<scope>',0))` 选一个持有者，**跨维护周期持续持有执行权与专用连接**（不是每 tick 抢/放），按既有间隔执行有界维护批；持有者每周期探测 Redis 恢复，恢复则显式解锁/关闭专用连接并回 Redis leader；循环退出/取消同样释放；未获得者在每 tick 仅一次轻量 try-lock（不扫描业务表）。③ 专用连接来自独立连接预算（与共享业务池分离，每副本每 loop ≤1，长期持有不挤占业务池）；finally 显式 `pg_advisory_unlock`；解锁失败/取消/异常/连接不确定时 `invalidate()`/终止底层会话使 PG 自动释放，绝不把带锁连接归还池；启动/容量核对计入该连接预算。④ 保留清理/工作区维护仍 leader-only 不变。⑤ 接入 TASK-007 的协调/业务扫描分开指标（`maintenance_leader_coordination_total`、`maintenance_scan_total`）与日志。

- **Invariants / Failure cases**: RULE-10/INV-18/RISK-05；Redis 正常单 leader；全 Redis 不可用每维护周期业务扫描 ≤1 执行者；局部分区/短暂双路径 ≤2；**错峰启动/错峰 tick 不导致每周期多次扫描**（跨周期持有）；行锁/CAS 保证无重复状态迁移/事件；Redis 恢复释放降级权回单 leader；取消/异常/断连不泄漏带锁连接、不长期挤占业务池；协调查询与业务扫描分开可统计。
- **Verification**: 新测试 `test_maintenance_leader_fallback.py`（Redis 正常/不可用/PG try 失败/跨周期持有/Redis 恢复释放/取消与异常 invalidate/连接预算/错峰 tick 固定窗口累计扫描次数 ≤1 或分区 ≤2/行锁 CAS 无重复）；既有 leadership/worker_maintenance/human_timeouts 相关测试回归；E-05/S-11（门禁 3）。
- **Non-goals / Compatibility**: 不引入新表/新中间件/完整跨 Redis+PG 选主；不改变保留清理/工作区维护 leader-only 行为；不改维护批大小/业务语义；不追求局部网络分区绝对单 leader（允许有界 ≤2）。

### Checklist

- [x] 扩展 LeaderLease 失败原因区分；实现 PG 降级 helper 跨维护周期持有执行权 + Redis 恢复探测释放，接入三个不变量循环与主装配。
- [x] 实现专用连接预算与释放安全（finally 解锁、失败/取消 invalidate、池归还保证不带锁），核对容量/连接配置。
- [x] 接入协调 vs 业务扫描分开指标与日志，登记 CATALOG；保证无资源 ID/敏感 label。
- [x] 测试覆盖 E-05 全部路径（含错峰 tick 固定时间窗口累计业务扫描次数、分区 ≤2、取消/断连/恢复、保留全局单 leader 回归）。
- [x] 运行新增与既有 leadership/maintenance 测试并记录结果。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T19:01:22.420Z] started tests=08fa06cf9b9f

### Verification

- 尚未执行

---
- 2026-12-18T19:14:13.447Z PASS commands=1/1 executed=1 deduped=0 elapsed=17598ms tests=08fa06cf9b9f head=6b8f7d546711 dirty=1
  - maintenance-leader-fallback PASS exit=0
## TASK-013: FEAT-12 确认预览展示模式、执行内容与业务名称依赖

- **Status**: done
- **Depends**: TASK-005, TASK-007
- **Source**: scheduled-task-hardening.backend.design.md#3.6 FEAT-12, #3.7.5; PRD FEAT-12/RULE-11; RISK-09
- **Scenarios**: S-08, B-02
- **Spec-Refs**: api/harness-api#RULE-api-001, secret/harness-secret#RULE-secret-001, i18n/harness-i18n
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py, apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py, config/api-messages.yaml, tests/agent_runtime/test_schedule_draft_preview_render.py, tests/agent_worker/test_scheduled_v2_drafts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "preview-render",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_schedule_draft_preview_render.py",
      "tests/agent_worker/test_scheduled_v2_drafts.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

确认预览显式展示模式/执行内容/业务名称依赖/预算/投递目标：Worker `build_preview` 从已解析材料生成 `dependency_labels`（Skill 名称/工具业务名称；无名称时仅数量，不输出 UUID/原始 allowlist/内部工具标识）；Runtime `render_schedule_draft_preview` 增加模式行（新增消息键 `schedule_draft_mode` + 三模式标签词条）、执行内容（既有 `schedule_draft_what`，固定上限截断+markdown 转义）、依赖业务名称、预算/投递（既有 keys）；UPDATE 保留差异；预览 payload `draft_id/draft_hash/expires_at` 与确认授权链不变；保留既有 `scan_draft_secrets`。不展示密钥/内部 ID/正文以外的敏感信息。

- **Invariants / Failure cases**: RULE-11/NFR-SEC-01；三种模式渲染正确/中英文 locale 从消息目录取值；长文本/特殊 markdown 转义与截断可读；依赖不显示 UUID/内部工具标识，缺标签仅数量；预览更新不影响 draft_hash/确认重放/确认来源绑定；无密钥泄露；结构化 `SchedulePreview.dependency_labels` 缺省空兼容旧消费者。
- **Verification**: Runtime 预览渲染测试（三模式/中英 locale/转义/长文本/UPDATE diff/密钥不泄漏/UUID 不外露）；Worker 草稿构建测试（dependency_labels 生成/缺省/业务名称）；既有 drafts 回归；S-08/B-02。
- **Non-goals / Compatibility**: 不改确认 UI 交互/确认授权协议/`SchedulePreview` 既有字段语义；不做前端页面改造；不改变 `draft_what` 既有业务内容来源（仅显示安全/转义/模式补充）。

### Checklist

- [x] Worker `check_plan_materials`/`build_preview` 生成安全 `dependency_labels`（业务名称/数量），确保预览 JSON 不含 UUID/内部 key 展示。
- [x] Runtime 预览渲染接入模式/内容/依赖/预算/投递行，新增 i18n 消息键（zh-CN/en-US）并保持 UPDATE diff；实现截断/转义。
- [x] 补测试覆盖三模式、locale、长文本/特殊字符、缺省依赖标签、无 UUID/密钥泄露；更新受影响快照/测试期望。
- [x] 运行相关测试并记录输出。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T19:14:20.910Z] started tests=eee42d4c0348

### Verification

- 尚未执行

---
- 2026-12-18T19:21:53.902Z PASS commands=1/1 executed=1 deduped=0 elapsed=33615ms tests=eee42d4c0348 head=d8e55ca6cb6b dirty=1
  - preview-render PASS exit=0
## TASK-014: FEAT-13 Draft 过期单查询派生、保留清理与设置联动

- **Status**: done
- **Depends**: TASK-005, TASK-007, TASK-013
- **Source**: scheduled-task-hardening.backend.design.md#3.6 FEAT-13, #3.5 数据设计, #3.4 INV-16; PRD FEAT-13/RULE-12; OQ-06; RISK-06
- **Scenarios**: S-09, S-11
- **Spec-Refs**: api/harness-api#RULE-api-002, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/application/schedule_retention.py, apps/agent-worker/src/muad_agent_worker/api/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, migrations/versions/0070_runtime_pg_io_control_schema.py, tests/agent_worker/test_scheduled_v2_draft_expiry.py, tests/agent_worker/test_scheduled_v2_retention.py, tests/agent_worker/test_scheduled_v2_read_api.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "draft-expiry-retention",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_v2_draft_expiry.py",
      "tests/agent_worker/test_scheduled_v2_retention.py",
      "tests/agent_worker/test_scheduled_v2_read_api.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

实现 Draft 过期可见与有界清理：① `owned_draft`/`load_draft` 的单条 SQL 同时返回/派生有效状态（`status=PENDING AND expires_at <= now()` → `EXPIRED`），不单独调用 `database_now` 增加往返；`draft_response` 使用有效状态；确认路径 `_check_state` 仍返回 `SCHEDULE_DRAFT_EXPIRED`；同键同指纹幂等重放优先于状态保持首次响应。② `ScheduleRetentionService/Loop` 新增有界 draft 流：批量将过期 PENDING 置 `EXPIRED`（幂等，`FOR UPDATE SKIP LOCKED LIMIT`）；清理过期/取消/拒绝且超过 `PlatformSettings.schedule.max_draft_history_days` 的 Draft：先摘 `task_submission.schedule_draft_id=NULL` 再删 Draft（保留 CONFIRMED 与提交幂等响应）；报告/日志/指标新增计数并接入游标/批处理；索引先验证既有索引与 EXPLAIN，仅证据必要时加一个最小 partial index（联动 TASK-005 设置）。**索引迁移归属**：迁移统一合并到 `migrations/versions/0070_runtime_pg_io_control_schema.py`（原 0071 lease 列/坏 revision 索引与 0072 Draft retention 索引已并入；后续若需额外索引也只在该迁移中补充）；TASK-015 默认不新增索引。③ 保留清理仍 leader-only（不纳入 TASK-012 降级）。

- **Invariants / Failure cases**: RULE-12/INV-16/RULE-api-002；过期读面不再显示可确认 PENDING；确认返回过期错误不创建 Schedule；清理分批有界、仅删允许终态、不删 CONFIRMED、摘 FK 不删 `task_submission`；幂等重放（含过期/取消后）不变；无 FK 错误/审计丢失；读面不新增独立 `database_now` 往返；索引/查询计划有 EXPLAIN 证据。
- **Verification**: 新测试 `test_scheduled_v2_draft_expiry.py`（读面派生/确认过期/单查询 SQL 计数、幂等重放、清理批/游标/摘 FK/保留 CONFIRMED、设置天数联动、并发/幂等）；既有 retention/read_api 回归；S-09/S-11（Draft 门禁）。
- **Non-goals / Compatibility**: 不改 Draft 创建 TTL/确认协议/错误码；不清理 CONFIRMED；不新增表；不提前加索引；不改前端。

### Checklist

- [x] 在 `owned_draft`/`load_draft` 实现单查询有效状态派生，更新 `draft_response`/读面与测试；确认读取无额外 `database_now` 往返。
- [x] 在保留服务/循环增加 draft expire 与 terminal clean 批（有界、幂等、游标/报告/日志/指标），先摘 task_submission FK 再删除；与 TASK-005 设置字段联动。
- [x] 依据 TASK-001/新 EXPLAIN 证据决定是否需要最小索引；确有证据才在 `migrations/versions/0070_runtime_pg_io_control_schema.py` 中加入（upgrade/downgrade）并记录证据，无证据则不创建迁移；更新保留 wiring/设置测试。
- [x] 测试覆盖 S-09 全部路径（过期读/确认/重放/清理/保留确认草稿）与并发/幂等；回归 retention/read 测试并记录结果。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T19:21:57.545Z] started tests=f4e35520de42

### Verification

- 尚未执行

---
- 2026-12-18T19:31:28.085Z PASS commands=1/1 executed=1 deduped=0 elapsed=21267ms tests=f4e35520de42 head=71704cb7317f dirty=1
  - draft-expiry-retention PASS exit=0
## TASK-015: FEAT-15 任务列表/详情最近 Fire 查询有界（LATERAL + 既有唯一索引）

- **Status**: done
- **Depends**: TASK-001
- **Source**: scheduled-task-hardening.backend.design.md#3.6 FEAT-15, #3.7.3, #3.2 决策; PRD FEAT-15/RULE-13; RISK-10
- **Scenarios**: S-10, S-11
- **Spec-Refs**: persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, tests/agent_worker/test_scheduled_v2_last_fires.py, tests/agent_worker/test_scheduled_v2_read_api.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "last-fires-lateral",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_v2_last_fires.py",
      "tests/agent_worker/test_scheduled_v2_read_api.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

将 `ScheduleReadService._last_fires` 与 detail 最近 Fire 查询改为分页 Schedule 集合 `LEFT JOIN LATERAL (... FROM task.schedule_fire f WHERE f.tenant_id=s.tenant_id AND f.schedule_id=s.id AND f.is_deleted=false ORDER BY f.scheduled_at DESC, f.id DESC LIMIT 1)`；验证复用既有 `uq_schedule_fire_occurrence (tenant_id,schedule_id,scheduled_at)` 反向索引扫描，**默认不新增 Fire 索引**（若 TASK-001/TASK-015 EXPLAIN 证明必要再凭证据加最小索引）；返回的最近 Fire 语义（状态、skip_reason、missed_count、DST、execution_status、duration_ms、artifact_count）与原实现一致；不改 `fire_history` 分页行为。

- **Invariants / Failure cases**: RULE-13/RISK-10；每分页 Schedule 单次索引查找，扫描行数/Buffer 读取不随历史行数增长（以 EXPLAIN 证据为准，不以返回行数判断）；无 Fire 的 Schedule 正常返回空；多 Fire/同 scheduled_at 处理按唯一约束；租户隔离；不改返回 DTO/字段形状；不新增无证据索引造成写放大。
- **Verification**: 新测试覆盖列表/详情结果与逐条查询一致、历史增长前后 `EXPLAIN (ANALYZE, BUFFERS)` 扫描/Buffer 有界（测试或采集证据）、无 Fire/多 Schedule/租户隔离；既有 read_api 回归；S-10/S-11（门禁 5）。
- **Non-goals / Compatibility**: 不改 fire_history 分页/排序；不改 DTO/接口；不新增 Fire 索引除非 EXPLAIN 证据必要；不缓存到进程内存。

### Checklist

- [x] 改写 `_last_fires` 与 detail 为 LATERAL 单行子查询，保留返回 DTO 映射与租户/删除过滤；确认参数化 SQL 与查询计划。
- [x] 用 TASK-001 基线数据做历史增长前后 EXPLAIN 对比，记录扫描行数/Buffer/耗时；确认既有唯一索引可用，不新增索引（或凭证据最小化）。
- [x] 新增测试覆盖最近 Fire 正确性、边界（无 Fire/多 Schedule/租户）、查询计划/扫描有界证据；回归 read_api。
- [x] 记录测试输出与 EXPLAIN 证据路径。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T19:31:32.295Z] started tests=deb578bad9c0

### Verification

- 尚未执行

---
- 2026-12-18T19:36:27.679Z PASS commands=1/1 executed=1 deduped=0 elapsed=14227ms tests=deb578bad9c0 head=89e8864d3590 dirty=1
  - last-fires-lateral PASS exit=0
## TASK-016: 并发可靠性与故障注入专项验证

- **Status**: done
- **Depends**: TASK-002, TASK-003, TASK-004, TASK-005, TASK-006, TASK-007, TASK-008, TASK-009, TASK-010, TASK-011, TASK-012, TASK-013, TASK-014, TASK-015, TASK-019
- **Source**: scheduled-task-hardening.backend.design.md#3.4 不变量, #3.7.1 失败与副作用, #3.7.2 并发与一致性, #3.7.4 可靠性设计, #2.5.3 性能门禁（并发可靠性阶段）; PRD RULE-06/10/13
- **Scenarios**: E-01, E-03, E-04, E-05, E-06, S-05, S-07, S-11
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, time/harness-time#RULE-002, test/harness-test#RULE-test-001
- **Paths**: scripts/run_required_pytest.py, tests/agent_worker/test_schedule_hardening_concurrency.py, tests/agent_worker/test_schedule_hardening_faults.py, tests/agent_worker/test_scheduled_v2_transactions.py, tests/agent_worker/test_scheduled_v2_human_races.py, tests/agent_worker/test_scheduled_v2_async_resume.py, packages/agent-core/src/muad_agent_core/skill/outputs.py, packages/agent-core/src/muad_agent_core/agent/failure.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "concurrency-reliability",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--junit",
      ".code-flow/tasks/2026-12-19/scheduled-task-hardening/evidence/task-016-junit.xml",
      "tests/agent_worker/test_schedule_hardening_concurrency.py",
      "tests/agent_worker/test_schedule_hardening_faults.py",
      "tests/agent_worker/test_scheduled_v2_transactions.py",
      "tests/agent_worker/test_scheduled_v2_human_races.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

在功能实现完成后集中做并发与故障注入验收（真实 PostgreSQL/多 Worker 副本/Redis 故障模拟，不用 mock 替代真实锁与事务；不跑完整性能压测——那是 TASK-017）：覆盖 E-04 多副本去重/崩溃接管/租约超时/行锁等待后新语句租约复核/**配额 advisory lock 等待超出租约**/原始指针栅栏/生命周期清 lease；E-03 坏 Revision（缺失/为空）与非法 recurrence 不热循环、resume 恢复；E-06 跳过路径零 Console 调用、预检竞争零业务写入（含前置 MISFIRE 不提交）、复用当前 claim 不热循环；S-05/B-01 多槽计划 Fire/Execution 冲突整体回滚重读、不丢合法槽、不静默关联历史 Execution、FIRE_CONFLICT/superseded 条件、恒等式/枚举截断/工作日/DST；E-05 多副本错峰启动/tick、Redis 全不可用与局部分区固定窗口累计业务扫描次数有界（≤1/周期、≤2/周期）、跨周期持有、Redis 恢复释放、专用连接取消/断连不泄漏不回池；E-01 真实凭据轮换竞争安全释放；并发确认/配额/claim 顺序回归。输出可复现命令与证据到本需求 evidence 目录。

- **Invariants / Failure cases**: 设计全部并发不变量 INV-06/11/12/13/14/18/19 与失败矩阵；不得出现部分写入 Fire/Execution/事件、重复 Fire/Execution、旧持有者提交过期结果、竞争误 SKIP/热循环、错峰 tick 放大扫描、带锁连接回池、重复状态迁移；所有测试针对错误实现应失败（撤修复即红）而非仅 happy path。
- **Verification**: 使用 TASK-001 的 `scripts/run_required_pytest.py`（`--forbid-skips --require-db --require-migrations --junit ...`）运行本任务声明套件并保存输出/JUnit 证据；脚本必须校验：真实 PostgreSQL 连接与所需迁移版本齐备、解析执行计数（executed/failed/errors/skipped）、**出现任何 skip/deselect/缺 DB/缺迁移/非零退出必须非零失败并归类 ENV_BLOCKED**，不得仅凭退出码 0 判通过；测试库隔离复用项目 acceptance 临时库机制（`muad_acc_*`/`muad_pst_*` 或同等隔离），不修改全局 pytest 默认配置/插件行为。映射 S-11 的租约超时/预检竞争/多槽冲突/枚举截断/分区扫描等门禁的并发证据（真实采集与结果由 TASK-017 汇总）。
- **Non-goals / Compatibility**: 不替代 TASK-017 的性能 A/B/吞吐/P95/P99/EXPLAIN 门禁；不改功能语义/设计；不跑浏览器 E2E。

### Checklist

- [x] 编写/完善真实 PG 集成并发测试：多副本领取（正常无重复准入）、崩溃/租约过期接管、行锁等待与配额锁等待后租约过期零写入、生命周期竞态。
- [x] 编写/完善多槽计划冲突测试（Fire 与 Execution 唯一键预置/并发、整计划回滚、FIRE_CONFLICT/superseded、恒等式/枚举截断/工作日/DST/ONCE）。
- [x] 编写/完善预检竞争测试（含 MISFIRE+FIRE 计划零业务写入、当前 claim 复用、无热循环、跳过零 Console 调用）。
- [x] 编写/完善维护降级测试（错峰启动/ tick、全不可用/局部分区固定窗口累计扫描次数、Redis 恢复释放、取消/断连连接安全、CAS 无重复状态迁移）。
- [x] 编写/完善 E-01 真实轮换竞争、确认/配额并发回归；使用 `run_required_pytest.py` 严门禁运行（核对 executed/failed/skipped 计数，skip/缺 DB/缺迁移=ENV_BLOCKED 非通过，复用 acceptance 隔离，不改全局 pytest 默认）；保存命令/JUnit/证据，确认无残留进程/共享库污染，记录结果。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T20:24:49.935Z] started tests=bfcdd5e607ce

### Verification

- 尚未执行

---
- 2026-12-18T20:29:23.217Z PASS commands=1/1 executed=1 deduped=0 elapsed=39652ms tests=bfcdd5e607ce head=95312fb59c60 dirty=1
  - concurrency-reliability PASS exit=0
## TASK-017: 性能专项 S-11 完整 A/B、EXPLAIN、吞吐/P95/P99 与 11 项硬门禁证据

- **Status**: done
- **Depends**: TASK-001, TASK-016
- **Source**: scheduled-task-hardening.backend.design.md#2.5.3 性能门禁（硬条件/分层执行/判定口径）, #3.7.3 性能设计, #4.4 数据迁移; PRD NFR-PERF-01/RULE-13
- **Scenarios**: S-07, S-10, S-11, E-04, E-05, E-06, B-01
- **Spec-Refs**: test/harness-test#RULE-test-001, time/harness-time#RULE-001, time/harness-time#RULE-002, persistence/harness-data#RULE-data-001
- **Paths**: scripts/run_required_pytest.py, scripts/verify_scheduled_task_hardening_gate.py, scripts/verify_scheduled_task_hardening_baseline.py, .code-flow/tasks/2026-12-19/scheduled-task-hardening/baseline/**, .code-flow/tasks/2026-12-19/scheduled-task-hardening/evidence/**, tests/agent_worker/test_scheduled_task_hardening_gate.py, tests/agent_worker/test_schedule_precheck_batch.py, tests/agent_worker/test_scheduled_v2_last_fires.py, tests/test_configuration_inventory.py, docs/configuration-inventory.csv, docs/configuration-inventory.md, apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, apps/agent-worker/src/muad_agent_worker/application/schedule_quota.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "perf-gate-scheduled-hardening",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/verify_scheduled_task_hardening_gate.py",
      "--manifest",
      ".code-flow/tasks/2026-12-19/scheduled-task-hardening/baseline/scheduled-task-hardening-gate-manifest.json"
    ],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "gate-comparator-synthetic",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_task_hardening_gate.py",
      "tests/test_configuration_inventory.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

执行并归档 S-11 的完整性能门禁（任务完成硬条件）：在同环境/同数据规模/索引/配置/并发/预热下，对比 TASK-001 实现前基线与当前实现，产出真实证据（不合成样本、不覆盖基线、历史基线不替代本需求 A/B）。按交付设计 §2.5.3 判定口径：按成功处理 occurrence 归一化 DB IO；分别记录 SQL 次数、事务数、Buffer、WAL、DB 耗时、吞吐与 P95/P99；正常执行与跳过路径分开；覆盖单任务低负载/同用户集中/多用户集中；同刻到期延迟从计划触发时间到 Execution 创建完成（含排队）。必须覆盖 11 项门禁：① 正常 AGENTIC Fire IO（含预检共享统计/权威查询合并 EXPLAIN 评估）② 跳过路径 0 Console 解析与 SQL 对比 ③ 多副本空轮询 + 局部分区 + 错峰 tick 固定窗口累计扫描次数 ④ 领取查询计划（大量未来+少量到期+坏 Revision，不提前加索引）⑤ 最近 Fire 查询扫描/Buffer ⑥ 同刻批量到期端到端延迟/吞吐 ⑦ 租约超时与锁后新语句复核 ⑧ 预检竞争零写入/不热循环 ⑨ 多槽 Fire/Execution 冲突 ⑩ `max_occurrences`/`until` 枚举截断 ⑪ Draft 读取单查询。实现显式门禁校验脚本：缺真实产物/环境或版本不一致/合成冒充/任一硬门禁退化或证据不全必须非零失败，禁止 skip/静默通过；日常 CI 可运行合成比较器单测，真实产物/清单放本需求目录并在归档后由 CI 不再自动收集真实压测文件。同步配置清单（新增设置/配置）与迁移/回滚检查。

- **Invariants / Failure cases**: 性能门禁为硬条件，任一不达标/证据不足不得宣告完成；数据库 IO 下降不能仅凭减少 SQL 条数判定，必须同时提供 Buffer/WAL/事务数/DB 耗时/吞吐实测；正常 vs 跳过分开评价；禁止伪造/覆盖前置基线；`EXPLAIN` 证据真实；迁移/回滚验证；配置清单无漂移；性能/并发门禁所用的数据库实测证据不得由 skip/缺 DB/缺迁移运行产出，必须复用 TASK-001 的 `run_required_pytest.py` 严门禁与基线校验器口径（核对执行/失败/skip 计数，ENV_BLOCKED 不视为通过）。
- **Verification**: 显式运行 `verify_scheduled_task_hardening_gate.py` 读取本轮真实基线与优化后 raw artifacts 并校验全部 11 项门禁；合成比较器测试覆盖退化/缺样/环境不一致/非退化通过与配置文件清单；完整原始数据/报告归档到 `baseline/`/`evidence/`；失败则回退修复重测。
- **Non-goals / Compatibility**: 不新建性能压测框架（复用 runtime-pg-io-reduction 采集能力）；不重新定义业务验收场景（人工场景 TASK-018）；不因性能门禁修改已确认功能语义（除按证据回退实现方案如配额合并、索引策略）。

### Checklist

- [x] 使用 TASK-001 同环境采集能力运行优化后全场景 A/B 与真实 EXPLAIN，保留原始 JSON/分项/环境摘要与 manifest；覆盖三种负载、正常/跳过、多副本/分区/错峰 tick。
- [x] 逐项核对 11 项门禁并生成证据：正常 IO 归一化不增加且目标下降（Buffer/WAL/事务/DB 耗时/吞吐齐全）、跳过零解析、空轮询与分区扫描有界（≤1/≤2 每周期）、领取查询计划、最近 Fire 扫描/Buffer、批量端到端延迟、租约超时、预检竞争、多槽冲突、枚举截断、Draft 单查询。
- [x] 实现并运行显式门禁校验脚本，验证缺样/环境不一致/合成冒充/退化均非零失败；复用 `run_required_pytest.py` 严门禁与基线校验器核验执行/failed/skipped 计数（skip/缺库/缺迁移=ENV_BLOCKED，不得通过）；运行合成比较器测试与配置清单测试（`scripts/regen_config_inventory.py` 同步如有必要）。
- [x] 验证迁移 0070（合并原 0071/0072） 升级/降级与索引决策证据、回滚步骤；保存 gate manifest/证据摘要；若任何门禁失败，回退方案/修复后重测，不得 skip。
- [x] 记录测试/门禁命令与完整结果，提交最终性能证据供 TASK-018 复核。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T20:52:28.944Z] started tests=ba40fe96d422
- [2026-12-19] 真实 A/B 门禁采集与证据驱动优化：拆分领取 SQL（正常到期 vs 空 revision 坏行，避免坏行部分索引拖累）、合并权威配额与重叠查询/预检聚合、批读 Revision/渠道、Fire+Execution 单语句插入、SchedulerLoop 短事务串行化（Console 准入仍并发）、最近 Fire 去除冗余 id tiebreaker；gate manifest/raw/真实 EXPLAIN/迁移回滚/证据摘要写入 `baseline/`、`evidence/task-017-performance-gate-evidence.json`、`evidence/task-017-migration-rollback.json`、`evidence/task-017-gate-junit.xml`
- [2026-12-19T11:16:02.990Z] reopen: 统一基线与候选采集条件，核验调度 IO 和并发修复

### Verification

- 尚未执行

---
- 2026-12-18T21:29:13.574Z PASS commands=2/2 executed=2 deduped=0 elapsed=13827ms tests=ba40fe96d422 head=b7754546f683 dirty=1
  - perf-gate-scheduled-hardening PASS exit=0
  - gate-comparator-synthetic PASS exit=0
- 2026-12-19T12:23:27.373Z FAIL commands=0/2 executed=1 deduped=0 elapsed=113ms tests=ba40fe96d422 head=830fd692f861 dirty=1
  - perf-gate-scheduled-hardening FAIL exit=1
  - gate-comparator-synthetic NOT-RUN
## TASK-018: 最终功能验收（真实模型、自然触发、更新 Key、场景与证据收口）

- **Status**: done
- **Depends**: TASK-017, TASK-019
- **Source**: scheduled-task-hardening.backend.design.md#2.5.2, #2.5.3, #3.7, #6 需求追溯矩阵; scheduled-task-hardening.scenarios.md; PRD US-01~US-08
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, S-06, S-07, S-08, S-09, S-10, S-11, S-12, S-13, E-01, E-02, E-03, E-04, E-05, E-06, E-07, B-01, B-02
- **Spec-Refs**: test/harness-test#RULE-test-001, worker/harness-worker#RULE-worker-001, time/harness-time#RULE-time-001, time/harness-time#RULE-002, snapshot/harness-snapshot#RULE-snapshot-001, model/harness-model#RULE-model-001, secret/harness-secret#RULE-secret-001, persistence/harness-data#RULE-data-001
- **Paths**: scripts/verify_scheduled_task_hardening_acceptance.py, .code-flow/tasks/2026-12-19/scheduled-task-hardening/evidence/**, .code-flow/tasks/2026-12-19/scheduled-task-hardening/baseline/**, docs/configuration-inventory.md, docs/configuration-inventory.csv, apps/agent-worker/src/muad_agent_worker/application/agentic/session_context.py, apps/console-platform/backend/src/muad_console_platform/application/runtime_credentials.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, tests/agent_worker/test_scheduled_agent_turn.py, tests/console_internal/test_scheduled_v2_task_credentials.py, tests/agent_runtime/test_run_empty_reply.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "acceptance-evidence-check",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/verify_scheduled_task_hardening_acceptance.py",
      "--manifest",
      ".code-flow/tasks/2026-12-19/scheduled-task-hardening/evidence/scheduled-task-hardening-acceptance-manifest.json"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在真实服务/真实模型配置/真实定时自然触发下执行最终功能验收并留档，确认所有用户故事与 PRD 验收条件闭环：特别执行 **FEAT-01 业务场景**（创建周期 CRON 定时任务→首次执行成功→保留原任务不重建、修改模型 Key 使凭据 revision 递增→等待原任务**下一次自然触发**使用最新凭据成功；修改池成员权重无错误版本冲突；快照冻结后、凭据解析前更新 Key 保留真实冲突保护 E-01；独立发布路径由 S-13 覆盖）；FEAT-02 摘要**真实模型调用**生效/不可用配置在准入拒绝、运行期降级保留原文与可观测；FEAT-03 SKILL 无模型依赖；FEAT-04 配额；FEAT-05 CRON 矩阵；FEAT-06/07/08/09/10/11/12/13/14/15/16/17 对应场景 S/E/B 的人工验收步骤按 `scheduled-task-hardening.scenarios.md` 执行并记录运行标记/时间/环境/非密钥证据/结论；特别执行 FEAT-17 的 S-12（stdout/stderr 超限准确诊断、自然完成 vs 强制终止的完整性判定、仅完整产物登记、`deliver_artifact` 关联矩阵与全部必需产物确认交付后解除 pending 且无矛盾失败脚注、导出统一分类依据/限制与失败证据/成功 Run 不虚构 decisive_failure，Runtime 与 Worker 必验）与 E-07（输出目录限额/路径错误及组合故障始终优先不登记/不可补救）；核对 TASK-017 的 11 项性能硬门禁证据与配置清单/迁移/回滚记录；确认无残留缺陷/越界范围；不修改需求范围。

**严格验收结论口径（P1-05）**：每个场景必须落盘一项结论：`PASS`、`FAILED`、`ENV_BLOCKED`、`NOT_RUN` 或“证据缺失”；这五类都可如实记录，但**只有 `PASS` 允许本任务完成**。`S-01` 必须使用周期 CRON（例如每分钟）创建并在首次执行后等待**第二次自然触发**（不得用 ONCE 一次性任务规避第二次触发）；P0 场景（S-01、S-13、S-02、S-05、S-06、S-07、S-11、S-12、E-01、E-02、E-04、E-05、E-07）必须实际 `PASS`：包括更新 Key 后自然触发成功、成员权重无误冲突、真实轮换保护、摘要真实调用+运行期降级、多副本无重复执行、11 项性能门禁真实通过、stdout 限流准确诊断/产物登记/终态/导出；任一 FAILED/ENV_BLOCKED/NOT_RUN/证据缺失即阻塞任务完成，不得伪装成通过。

- **Invariants / Failure cases**: PRD US-01~US-08 与场景 S-01~S-13/E-01~E-07/B-01~B-02 全部记录且仅有 PASS 允许完成；P0 场景全 PASS；FEAT-01 独立发布路径已由 S-13 确认且 S-01 周期 CRON 第二次自然触发成功（原任务不重建、真实轮换保护）；性能门禁硬条件已满足（不复测/不替代）；真实模型/真实服务/自然触发不伪造；无密钥/敏感信息进入证据；任何 FAILED/ENV_BLOCKED/NOT_RUN/证据缺失都显式保留，不被自动视为通过。
- **Verification**: 人工场景执行记录（每场景含目标/前提/步骤/可观察预期/证据/结论 PASS/FAILED/ENV_BLOCKED/NOT_RUN）写入 `evidence/**`；由独立脚本 `scripts/verify_scheduled_task_hardening_acceptance.py`（**不放入 `tests/` 自动收集**，避免归档移动需求目录后破坏 pytest 收集）读取验收 manifest 校验：场景齐全、字段完整、仅 PASS 通过、性能门禁 manifest 通过、证据文件可读且无密钥；脚本对 FAILED/ENV_BLOCKED/NOT_RUN/缺失证据/清单缺失返回非零；配置清单与测试结果核对。
- **Non-goals / Compatibility**: 不扩展设计/需求范围；不新增功能；不替代 CI 项目归档策略；浏览器 E2E 按项目策略人工执行不作为 CI 门禁；不将验收检查脚本放入 `tests/` 自动收集路径。

### Checklist

- [x] 在隔离/批准 staging 环境按 `scenarios.md` 执行全部场景（含 S-01 周期 CRON 第二次自然触发、S-13 独立发布回归、S-02 摘要真实调用+降级、S-11 门禁证据核对、FEAT-17 S-12/E-07 的完整性/交付关联矩阵/导出分类与 Runtime+Worker 双端），记录运行标记/时间/环境/非密钥证据/结论（仅 PASS/FAILED/ENV_BLOCKED/NOT_RUN，缺失项显式标注）。
- [x] 核对 TASK-017 生成的 11 项性能硬门禁证据、真实 EXPLAIN、基线/优化对比数据、迁移升级/降级/回滚与配置清单；确认无退化被隐藏/合成样本冒充。
- [x] 编写并运行 `scripts/verify_scheduled_task_hardening_acceptance.py`（显式脚本、不在 `tests/` 自动收集、归档后仍可独立运行）：校验验收 manifest 场景齐全、仅 PASS 允许通过、P0 场景全 PASS、性能 manifest 通过、无密钥泄漏；`--self-test` 或内置负例验证 FAILED/ENV_BLOCKED/NOT_RUN/缺失证据/缺清单均非零失败。
- [x] 汇总最终验收结论与发布/回滚注意事项；任一场景非 PASS 或证据缺失时不得将 TASK-018 标完成。

### Spec Delta

```json
[]
```

### Log

- [2026-12-19] created
- [2026-12-18T21:29:38.596Z] started tests=e50d23a30f0e
- [2026-12-18T22:08:00Z] executed all 22 scenarios on real local dev stack + isolated real-PG/Redis test tenants; evidence manifest `evidence/scheduled-task-hardening-acceptance-manifest.json`; 496 automated integration tests PASS (9 batches), plus 27 code-fix regression tests PASS; real S-01 period CRON 3 natural fires (credential revision 3->4, member revision follows credential, weight 1->7, summary DeepSeek model actually called with `context-summary-1.txt` artifact + `context_compaction_total{layer="summary",status="FIRED"}`), real S-13 no-summary path (credential 4->5, weight 7->9), real S-02 disabled-model SKILL/REMINDER completed + AGENTIC rejected `MODEL_DISABLED`; TASK-017 11-gate verifier + migration + config inventory (4 passed) checked; verifier `--self-test` PASSED negative cases; dev platform settings, summary deployment, model enabled and both valid keys restored (`evidence/task-018-dev-restore.json`).
- [2026-12-18T22:08:00Z] acceptance found and fixed two FEAT-02 real-path gaps: session-message source_event_seq retained for Worker summary material (`session_context.py`), and API-09 Task owner gate allows the snapshot's frozen summary model in addition to the main model (`runtime_credentials.py`); regression tests added and `docs/configuration-inventory.csv` regenerated (2 rows).
- [2026-12-19T01:33:00Z] 真实企微端到端补充验收（第一阶段，证据 `evidence/wecom-e2e/`）：真实企微机器人连接、入站回复与主动 PUSH；通过真实企微完成 S-01（作者预览→确认→3 次自然触发→摘要真实调用→更新 Key→改权重→每条 PUSH 送达）、S-13（无摘要模型 3 次自然触发/凭据权重更新）、S-02（模型禁用 SKILL 执行并 PUSH）、S-04 非法 6 段 CRON 拒绝、S-06 失效路由准入失败、S-08 预览卡片、S-09 拒绝/过期确认、S-12 stdout 超限诊断与产物登记。发现真实缺陷：确认/拒绝工具回执经 artifact 信封外置后 `_receipt_message` 取不到 message，导致动作成功却回 `MODEL_EMPTY_REPLY`；已修复 `executor.py` 并添加信封形状回归测试（`test_run_empty_reply.py` 6 passed）且企微复验显示本地化回执/COMPLETED。其余故障注入/多副本/导出矩阵仍为 TASK-018 自动化证据，尚待继续真实企微 E2E 收口。
- [2026-12-19T12:23:33.790Z] reopen: S-11 真实严格性能门禁失败，撤销旧验收通过状态

### Verification

- 场景验收结论：22/22 PASS（含 13 个 P0 全 PASS）；每场景记录/运行标记/证据/结论见 `evidence/scenarios/*.json` 与 `evidence/scheduled-task-hardening-acceptance-manifest.json`。
- 独立校验：`scripts/verify_scheduled_task_hardening_acceptance.py --manifest ...` PASSED（22 scenarios / 13 P0 / 11 gates）；`--self-test` 对 FAILED/ENV_BLOCKED/NOT_RUN/缺失证据/缺 manifest/密钥泄漏 6 类负例均拒绝，正例通过。
- 性能/迁移/配置：TASK-017 gate verifier PASSED（11 gates），迁移升级/降级/回滚 evidence passed，配置清单 pytest 4 passed。
- 发布/回滚注意：本次仅补齐 FEAT-02 摘要真实调用链路（会话历史序号与冻结摘要模型凭据归属校验），无 schema/契约变更；回滚仅需撤回上述两处代码与对应测试/清单行，保留 TASK-017 门禁和迁移 0070（含原 0071/0072 内容）。

---
- 2026-12-18T22:09:39.073Z PASS commands=1/1 executed=1 deduped=0 elapsed=125ms tests=e50d23a30f0e head=939f7efcbf91 dirty=1
  - acceptance-evidence-check PASS exit=0
## TASK-019: FEAT-17 Skill 输出边界失败与产物/终态/导出口径修复（平台侧）

- **Status**: done
- **Depends**: TASK-001, TASK-007
- **Source**: scheduled-task-hardening.backend.design.md#3.6 处理逻辑 FEAT-17, #3.2 决策记录, #3.4 INV-20~23, #3.7.1/3.7.4, #3.7.6; scheduled-task-hardening.prd.md US-08/FEAT-17; 复盘 Run `3c3258ae-7d8e-428a-a2c4-be738440b90a`
- **Scenarios**: S-12, E-07, B-02
- **Spec-Refs**: artifact/harness-skill#RULE-006, artifact/harness-skill#RULE-012, artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-018, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001
- **Paths**: scripts/run_required_pytest.py, packages/agent-core/src/muad_agent_core/sandbox/spec.py, packages/agent-core/src/muad_agent_core/sandbox/runner.py, packages/agent-core/src/muad_agent_core/skill/contracts.py, packages/agent-core/src/muad_agent_core/skill/outputs.py, packages/agent-core/src/muad_agent_core/skill/result_profiles.py, packages/agent-core/src/muad_agent_core/skill/sandboxed.py, packages/agent-core/src/muad_agent_core/tools/outcome.py, packages/agent-core/src/muad_agent_core/tools/result.py, packages/agent-core/src/muad_agent_core/agent/termination.py, packages/agent-core/src/muad_agent_core/agent/failure.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/agent/recovery.py, packages/agent-core/src/muad_agent_core/failures.py, packages/api-kit/src/muad_api/error_codes.py, config/api-messages.yaml, config/agent-messages.yaml, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, apps/agent-runtime/src/muad_agent_runtime/application/finalization/facts.py, apps/agent-runtime/src/muad_agent_runtime/application/finalization/render.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, apps/agent-worker/src/muad_agent_worker/worker/skill_outputs.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/application/execution_outcomes.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_render.py, tests/agent_core/test_sandboxed_skill_executor.py, tests/agent_core/test_skill_output_disposition.py, tests/agent_core/test_failure_state.py, tests/agent_core/test_outcome_parser.py, tests/contracts/test_skill_sandbox_contracts.py, tests/agent_runtime/test_skill_output_boundary.py, tests/agent_runtime/test_skill_tools.py, tests/agent_runtime/test_finalization_render.py, tests/agent_runtime/test_run_service.py, tests/agent_worker/test_agentic_artifact_parity.py, tests/console_platform/test_execution_export_run_scope.py, tests/console_platform/test_execution_export_render.py, tests/console_platform/test_execution_export_contract.py, tests/acceptance/user_skill_sandbox/sandboxed_probe.py, tests/acceptance/user_skill_sandbox/test_e_01.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-output-boundary-core",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--junit",
      ".code-flow/tasks/2026-12-19/scheduled-task-hardening/evidence/task-019-core-junit.xml",
      "tests/agent_core/test_sandboxed_skill_executor.py",
      "tests/agent_core/test_skill_output_disposition.py",
      "tests/agent_core/test_outcome_parser.py",
      "tests/agent_core/test_failure_state.py",
      "tests/contracts/test_skill_sandbox_contracts.py"
    ],
    "timeout": 300,
    "parallel": true
  },
  {
    "id": "skill-output-boundary-runtime-worker",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--junit",
      ".code-flow/tasks/2026-12-19/scheduled-task-hardening/evidence/task-019-runtime-worker-junit.xml",
      "tests/agent_runtime/test_skill_output_boundary.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_runtime/test_finalization_render.py",
      "tests/agent_runtime/test_run_service.py",
      "tests/agent_worker/test_agentic_artifact_parity.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "skill-output-boundary-export",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--junit",
      ".code-flow/tasks/2026-12-19/scheduled-task-hardening/evidence/task-019-export-junit.xml",
      "tests/console_platform/test_execution_export_run_scope.py",
      "tests/console_platform/test_execution_export_render.py",
      "tests/console_platform/test_execution_export_contract.py"
    ],
    "timeout": 600,
    "parallel": true
  },
  {
    "id": "skill-output-boundary-acceptance",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--junit",
      ".code-flow/tasks/2026-12-19/scheduled-task-hardening/evidence/task-019-acceptance-junit.xml",
      "tests/acceptance/user_skill_sandbox/test_e_01.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

按 v0.7 最终复核修正实现 Run `3c3258ae-7d8e-428a-a2c4-be738440b90a` 复盘确认的**平台侧** Skill 输出边界/产物/终态/导出问题（具体 Skill 脚本自身 stdout 输出问题由生产侧单独修复，不在本任务范围）：

1. **输出边界拆分与优先级（INV-20）**：`sandboxed.py` 中 `SandboxOutputLimit`（stdout 或 stderr 流溢出）使用新通知 `SKILL_STDOUT_LIMIT`，文案准确表述“技能标准输出或错误输出超过限制”，不拆分两个码；`SkillOutputLimitError` 保持 `SANDBOX_OUTPUT_LIMIT`；`SkillOutputPathError` 保持 `SKILL_OUTPUT_PATH_INVALID`。多故障并存时 `output_notice` 优先级 `SKILL_OUTPUT_PATH_INVALID > SANDBOX_OUTPUT_LIMIT > SKILL_STDOUT_LIMIT`，同时保留 `output_truncated`、`result_error_code` 等诊断事实。新增错误码 `SKILL_STDOUT_LIMIT` 到 `error_codes.py`/`api-messages.yaml`（422、非可重试、zh/en）/契约测试，新增 `failure.SKILL_STDOUT_LIMIT`/`failure.SANDBOX_OUTPUT_LIMIT` 词条与 hint。`result_profiles.validate_result_profile` 区分 `profile_failure_cause=TRUNCATION`（仅由 output_truncated 诱发，保留 `result_error_code` 诊断但工具主 `error_code` 取 `output_notice`，不掩盖超限原因）与 `CONTRACT`（显式结果契约失败，按既有契约语义且不可补救）；`skill_result_outcome(..., output_notice)` 透传准确 error_code/message/diagnostic（闭集入审计/导出 allowlist），不折叠为 `SKILL_EXECUTION_FAILED`。底层 `SandboxError.code`/`SANDBOX_OUTPUT_LIMIT` 异常契约保留。
2. **可信完成事实、契约三态与共享产物登记资格（INV-21）**：`sandbox/runner.py`/`SandboxResult` 记录中性完成事实（如 `process_completed`/`terminated_by_host`）：仅当进程未被宿主强制终止且自然退出 `exit_code=0`（即使同时输出流截断）为真；超限后强制终止/超时/取消/终止未确认均为假；当前溢出即 terminate 的路径需能区分“溢出但自然退出”与“溢出后被强制终止”。`result_profiles` 明确契约三态 `PASSED`/`FAILED`/`UNVERIFIED_DUE_TO_TRUNCATION`：截断无法完成校验时主错误可归因 `SKILL_STDOUT_LIMIT`，但不得仅凭未发现其他契约错误就认定通过；对要求显式结果契约的 Skill，第三态保守按不可补救/不登记处理，`FAILED` 保持既有契约语义且不可补救。在 agent-core Skill 层新增共享纯判定 `skill/outputs.py:assess_skill_outputs(result)`（Runtime/Worker 必须复用），优先级：① `SKILL_OUTPUT_PATH_INVALID`/`SANDBOX_OUTPUT_LIMIT` 始终 `registerable=false, remedy_eligible=false`（即使 status=SUCCEEDED 或同时有 stdout 超限）；② 契约 `FAILED`/`UNVERIFIED_DUE_TO_TRUNCATION` 或安全边界按既有契约处理且 `remedy_eligible=false`；③ `SKILL_STDOUT_LIMIT` 仅当完成事实为真（exit_code=0、未强制终止）、契约 `PASSED` 或无显式契约、且无目录/路径错误时 `registerable=true, remedy_eligible=true`，否则仅保留扫描结果作诊断、不发布 artifact；④ 正常退出且输出完整沿用既有登记逻辑。Runtime `_register_outputs`/Worker `register_skill_outputs` 删除各自条件（含会误放行 `status=SUCCEEDED+SANDBOX_OUTPUT_LIMIT` 的 Worker 条件）改调共享判定；登记仍走既有路径/租约/版本校验；失败 payload 仅返回已登记 outputs（artifact_id/不可变版本/校验和）及必需产物总数/登记失败诊断。不解析业务文件猜测完整性。
3. **失败提示与补救关联解除 pending（INV-22）**：`failure_hint` 对两码给出具体可操作说明。输出边界 CONTENT failure 时，工具结果/失败证据记录本次失败调用产生且完整可补救的中立 `FailureArtifactRef`（artifact_id/不可变 version/checksum/来源 tool_call_id）以及**必需产物集合与全部登记结果**：直接使用当前收集/登记结果判定，必需产物集合非空且全部登记成功才形成完整补救引用集；任一必需产物登记失败时保留所需产物数/失败诊断（可定位 `relative_path`/错误码，非密钥）并置 `all_required_registered=false`，不得因集合缩小而在交付另一产物后错误解除 pending。Runtime `deliver_artifact` 通过中立 `DeliveryFact`（tool_call_id/artifact_id/version/checksum/confirmed/outcome）回传交付事实，仅复用已加载 Artifact 行与登记返回版本，不新增查询，Agent Core 不依赖 Runtime 附件实现；`deliver_artifact(path=...)` 重新登记前必须校验该路径是否属于本次失败调用被共享判定拒绝的不完整/非法输出（Runtime 记录被拒路径与原因），拒绝登记/交付以防绕过共享资格判定。`agent/failure.py` 纯判定函数由 `update_failure_state` 调用，完整补救 = 产物完整性可证明 AND 必需产物集合非空 AND 全部必需产物登记成功 AND 全部对应不可变版本确认交付：pending 为输出边界 CONTENT failure、交付已确认（非 UNCONFIRMED/失败）、交付 `artifact_id+version+checksum` 与失败调用 ref 完全匹配、去重后覆盖全部必需 ref（同一产物重复交付不增加计数；支持多次交付累积；部分交付不解除）时才置 `failure_pending=False`；输出边界失败的关联判定优先，另一次同工具执行其他 Skill 成功不得绕过清除原失败 pending；同 Run 其他产物/历史产物/同路径覆盖版本/未确认交付/普通 Skill 执行失败/目录限额或路径失败均不解除；保留 `last_failure`/unknown_write_targets/blocked attempts/安全 gate，未验证写约束不被清除。`FailureArtifactRef`、`all_required_registered`、必需产物计数/登记失败诊断及已确认交付集合必须纳入 `termination.py` 序列化/反序列化、`agent/recovery.py` 事件重放、`execution_checkpoint.py` 与 Worker `agentic/run.py` 恢复路径（复用现有机制，无新表/查询）：部分交付后 Checkpoint 恢复保留集合、全部交付后事件重放仍 pending=false、新失败替换旧失败不继承旧集合、缺少关联证据保守保留 pending。失败提示文案与 `render_pending_failure` 保持具体，成功终态不再追加矛盾脚注。
4. **导出统一投影与失败证据（INV-23）**：`execution_export_view` 新增一次投影 `_project_model_calls(bundle)`，每条模型调用生成 `scope`（Run：`RUN`/`POST_RUN`，Task：`TASK`）与 `scope_basis`，`_model_calls`/`_summary` 共用该投影：`model_call_count`、`total_model_latency_ms`、模型重试 `retry_count`、`slowest_steps` 中的模型调用、任何模型 Token 汇总只统计 `RUN`；`model_calls` 保留全部明细与 scope/依据。**`BACKGROUND` 不能单独归为 `POST_RUN`**（Run 内上下文压缩摘要 `executor.py:1386` 与 Run 结束后记忆整理 `memory_consolidation.py:229` 均使用 BACKGROUND）；分类顺序固定为：① 明确的记忆整理调用归属 → `POST_RUN`；② 明确的主模型/Run 内摘要调用归属 → `RUN`；③ 缺少业务归属时 Run 结束时间辅助（仅已结束且有完整时间；`create_time > end_time` 为 `POST_RUN`）；④ Run 未结束/时间缺失/证据不足 → `DEFAULT_RUN_UNKNOWN` 计入 `RUN`，不凭空认定后置；⑤ Task 保持自身执行口径；导出 `summary.model_call_scope` 说明依据与限制（当前审计行无 workload 字段、`create_time` 为审计写入时间、BACKGROUND 非业务阶段，不新增逐行查询/数据库字段/复杂关联）。`failure_evidence` 由 Console 既有 `diagnosis`/工具审计投影补齐（不导入 Runtime `finalization/facts.py`），按 `tool_call_id` 去重，保留真实失败时间/错误码/诊断/output_truncated，与 finalization/task 证据合并去重；成功 Run 可含已补救历史失败但 `decisive_failure=null`，不伪造 primary failure。
5. **既有验收测试同步**：`tests/acceptance/user_skill_sandbox/sandboxed_probe.py:304` 与 `test_e_01.py:18` 对旧通知 `SANDBOX_OUTPUT_LIMIT` 的断言同步为 `SKILL_STDOUT_LIMIT`（底层 Sandbox 异常契约测试仍保留 `SANDBOX_OUTPUT_LIMIT`）；不得无差别替换底层异常码。
6. **稳定 Spec 规范**：通过 Spec Delta 向 `artifact/harness-skill` 增加 RULE-019（输出流超限/目录限额/路径安全区分、完整性可证明才登记/补救、交付关联解除条件、导出 Run 口径），具体错误码/容量值由代码契约持有。

- **Invariants / Failure cases**: 设计 INV-20~23/RULE-14/15；stdout/stderr 超限仍 `FAILED`/不得冒充成功，但原因/完整性/产物/提示准确；可信完成事实只由 runner 事实产生，不猜测业务文件内容；输出目录限额/路径违规（含组合故障）始终优先拒绝登记与补救，不因 `status=SUCCEEDED` 或 stdout 超限放宽；结果契约三态明确，截断无法验证可主归因 `SKILL_STDOUT_LIMIT` 但不得视为通过、按既有显式契约保守不可补救/不登记，显式契约失败保持契约语义且不可补救；`SKILL_STDOUT_LIMIT` 不折叠回 `SKILL_EXECUTION_FAILED`；完整补救 = 完整性可证明 AND 必需产物集合非空 AND 全部必需产物登记成功（登记失败不缩小集合） AND 全部不可变版本确认交付；同一产物重复交付不增加计数；部分/其他产物/历史/覆盖版本/未确认/普通失败不解除；输出边界失败关联判定优先于同工具无关成功；强制终止文件不得经 workspace 路径重新登记绕过；FailureState/补救集合随序列化、Checkpoint、事件重放保留，新失败不继承旧集合、缺证据保守；不得清除安全 gate/未验证写/blocked attempts；导出所有 Run 汇总共用一次投影且 Task 口径不变，`BACKGROUND` 不单独归 `POST_RUN`，分类缺失时间/未结束默认 RUN 不误判；`failure_evidence` Console 侧投影按稳定身份去重、成功 Run `decisive_failure=null`；不泄露密钥/正文/宿主路径；错误码/消息目录/契约测试一致；真实 DB 集成测试禁止 skip 静默通过。
- **Verification**: 核心测试覆盖 stdout flood→`SKILL_STDOUT_LIMIT`/FAILED/partial、输出目录限额→`SANDBOX_OUTPUT_LIMIT`、路径错误、组合故障（含一个必需产物登记失败）、自然完成 vs 强制终止的完成事实、共享 `assess_skill_outputs` 判定矩阵、契约三态与截断无法验证保守、outcome 映射 error_code/message/diagnostic、failure hint 文案；`test_failure_state.py` 覆盖交付关联矩阵（完整产物/同 Run 其他产物/历史产物/同路径覆盖版本/未确认/部分交付/多必需产物/登记失败/重复交付/普通执行失败/同工具其他 Skill 成功不绕过/新失败不继承旧集合/缺证据保守/未验证写保持）及 `termination.py` 序列化往返；恢复测试覆盖部分交付后 Checkpoint 恢复、全部交付后事件重放、Worker `agentic/run.py` 恢复；Runtime 新测试 `test_skill_output_boundary.py` 覆盖 stdout 超限自然完成登记/artifact_id/版本回传、强制终止不登记、失败 payload outputs/登记失败诊断、`deliver_artifact(path)` 不能重新登记被拒不完整文件、确认交付解除 pending 且保留技术证据、无矛盾脚注（回归 `_append_pending_failure`）；Worker `test_agentic_artifact_parity.py` 覆盖共享判定、stdout-limit 登记、目录限额/路径/组合不登记且双端一致；导出新测试 `test_execution_export_run_scope.py` 覆盖单次投影、Run 内/后置/未结束/缺时间/Task 口径、`BACKGROUND` 的 Run 内摘要与记忆整理区分、summary 各字段与 slowest_steps/retry 一致性、`failure_evidence` 投影去重/成功 Run decisive_failure=null/与 diagnosis/failures.csv 一致；`sandboxed_probe.py`/`test_e_01.py` 断言同步为 `SKILL_STDOUT_LIMIT`；S-12/E-07 人工场景。真实 PG 集成命令使用 `scripts/run_required_pytest.py --forbid-skips --require-db --require-migrations --junit ...`，核对 executed/failed/skipped，缺 DB/迁移/skip=ENV_BLOCKED 失败（不修改全局 pytest 默认，隔离库复用 acceptance 机制）。
- **Non-goals / Compatibility**: 不修复具体 Skill 脚本（生产侧独立处理）；不改变底层 `SandboxError.code`（保留 `SANDBOX_OUTPUT_LIMIT` 供 sandbox 契约）和输出目录限额/路径不登记部分产物的安全边界；不放宽 stdout/stderr 上限；不为文件完整性新增业务内容解析器；不放宽 pending 解除或弱化未验证写/安全 gate；不为导出分类新增数据库字段/逐行查询，不新增 Console→Runtime 应用层依赖；不新增数据库迁移；不存在旧行为兼容双轨（新通知/错误码/完成事实/交付事实同时更新受影响调用方与测试）；Task 导出保持既有执行口径。

### Checklist

- [x] 拆分 `SandboxOutputLimit`/输出目录限额/路径错误为 `SKILL_STDOUT_LIMIT`/`SANDBOX_OUTPUT_LIMIT`/`SKILL_OUTPUT_PATH_INVALID`，实现通知优先级（路径 > 目录限额 > 流超限）与准确文案（stdout/stderr 超限）；新增错误码、消息目录、契约映射与 `failure.*` 文案/hint。
- [x] 在 runner/SandboxResult/SkillExecutionResult 增加可信完成事实，区分自然完成与宿主强制终止；`result_profiles` 实现契约三态 `PASSED/FAILED/UNVERIFIED_DUE_TO_TRUNCATION`（截断无法验证可主归因 `SKILL_STDOUT_LIMIT` 但保守不可登记/不可补救）；扩展 `skill_result_outcome(..., output_notice)` 透传准确 error_code/message/diagnostic（闭集入审计/导出 allowlist），更新受影响现有测试。
- [x] 在 agent-core Skill 层实现共享 `assess_skill_outputs` 纯判定（目录/路径优先、完成事实、契约三态、正常成功）；Runtime `_register_outputs` 与 Worker `register_skill_outputs` 改调共享判定（不绕过路径/租约/版本校验），删除旧条件；失败 payload 仅返回已登记 outputs/artifact_id/不可变版本/必需产物数与登记失败诊断；Runtime 记录被拒输出路径，`deliver_artifact(path)` 拒绝被拒/不完整文件绕过登记。
- [x] 实现中立 `FailureArtifactRef`/`DeliveryFact`、必需产物完整登记判定与 `FailureState` 已确认补救交付集合，`agent/failure.py` 纯判定函数由 `update_failure_state` 调用：完整性可证明 AND 必需产物非空 AND 全部登记成功 AND 全部不可变版本确认交付才解除 pending，输出边界关联判定优先于同工具成功清除，重复交付去重，保留 last_failure/安全 gate/未验证写/blocked attempts；验证交付关联矩阵、既有失败回归与成功终态无矛盾脚注。
- [x] 将失败产物引用/全部登记标记/已确认交付集合纳入 `termination.py` 序列化、`agent/recovery.py` 事件重放、`execution_checkpoint.py` 与 Worker `agentic/run.py` 恢复；测试部分交付恢复、全部交付重放、新失败不继承旧集合、缺证据保守。
- [x] 实现导出单次 `_project_model_calls` 投影分类（明确记忆整理→POST_RUN、明确主模型/Run 内摘要→RUN、缺归属按 Run 结束时间辅助、未结束/缺时间默认 RUN，**BACKGROUND 不单独判定**、Task 保持口径）并让全部 Run 汇总共用（调用数/耗时/模型重试/slowest_steps/Token）；`summary.model_call_scope` 说明依据与限制；Console 侧 `failure_evidence` 投影按 tool_call_id 去重、成功 Run 不虚构 decisive_failure。
- [x] 同步 `sandboxed_probe.py`/`test_e_01.py` 既有断言；补齐组合故障、完整性与交付关联、导出边界测试；运行四个声明测试命令（真实 DB 命令用 `run_required_pytest.py` 严门禁）并记录输出/JUnit；按 S-12/E-07 核对场景。

### Spec Delta

```json
[
  {
    "id": "DELTA-002",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "Skill 输出流超限（stdout/stderr 合并口径）、输出目录限额与路径/符号链接安全拒绝必须分别识别且目录安全拒绝优先。结果契约必须区分已验证通过、已验证失败、因输出截断无法验证；截断无法验证时可准确归因输出流超限，但不得视为契约通过，要求显式结果契约时保守不可登记/不可补救。仅当正常退出且输出完整，或输出流超限但可信完成事实（进程未被宿主强制终止、正常退出成功）证明输出目录文件完整、契约已验证通过或无显式契约且无目录/路径错误时，才可将输出登记为正常交付物并作为失败补救证据；进程被强制终止/完整性无法证明、目录限额、路径违规或契约失败时不得登记或补救，不解析业务文件猜测完整性；强制终止留下的不完整文件不得经受控 workspace 路径重新登记绕过资格判定。输出边界失败解除 pending 必须满足产物完整性可证明、必需产物集合非空且全部必需产物登记成功、交付已确认且全部对应不可变版本匹配（重复交付去重）；关联判定优先于同工具无关成功，登记失败/新失败替换/缺证据保守保留，失败产物引用与已确认交付集合随现有序列化、Checkpoint 与事件重放保留，并保留安全 gate/未验证写等技术证据。导出 Run 汇总仅统计 Run 执行期模型调用（BACKGROUND 仅表示资源调度类别不得单独判定 POST_RUN），保留后置调用明细与分类限制，成功 Run 的 failure_evidence 不虚构 decisive_failure。",
    "evidence": "PRD FEAT-17/RULE-14/15、后端设计 §3.6 FEAT-17、INV-20~23、Run 3c3258ae-7d8e-428a-a2c4-be738440b90a 复盘"
  }
]
```

### Log

- [2026-12-19] created
- [2026-12-18T19:36:58.682Z] started tests=b7f466d97fbb

### Verification

- 尚未执行
- 2026-12-18T20:24:13.955Z PASS commands=4/4 executed=4 deduped=0 elapsed=110095ms tests=b7f466d97fbb head=22e31ad63b89 dirty=1
  - skill-output-boundary-core PASS exit=0
  - skill-output-boundary-runtime-worker PASS exit=0
  - skill-output-boundary-export PASS exit=0
  - skill-output-boundary-acceptance PASS exit=0
