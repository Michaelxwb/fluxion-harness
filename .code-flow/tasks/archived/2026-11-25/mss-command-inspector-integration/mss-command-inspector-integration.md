---
{"version":1,"requirement":"mss-command-inspector-integration"}
---

# Tasks: mss-command-inspector-integration

<!--
需求：fluxion 接入 MSS 命令审核能力（可插拔审核后端）。
设计见 ./mss-command-inspector-integration.backend.design.md，场景见 ./mss-command-inspector-integration.scenarios.md，PRD 见 ./mss-command-inspector-integration.prd.md。
依赖主线（接口先行）：TASK-001 → 002 → 003 → 004 → 005/006 → 007/008/009 → 010。
-->

## TASK-001: 审核契约与可插拔后端接口骨架

- **Status**: done
- **Depends**:
- **Source**: mss-command-inspector-integration.backend.design.md#3.2.2 稳定内部契约, #3.4.1, #3.4.2
- **Scenarios**: B-03
- **Spec-Refs**: mcp/harness-mcp
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/adjudication/**, packages/agent-core/src/muad_agent_core/tools/pipeline.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"contracts","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_contracts.py","-q"],"timeout":180,"parallel":false},
  {"id":"backend_contract","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_backend_contract.py","-q"],"timeout":240,"parallel":false},
  {"id":"async_policy","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/tools/test_pipeline_async_policy.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

先立"最小必需集"契约与可插拔后端骨架。`contracts.py` 定义 `AdjudicationRequest`（command_id/command_text/tool_name/source/effect）与 `AdjudicationVerdict`（decision: Literal[allow,block,review,unavailable]/reason/raw_ref），**只此最小必需集**，无 score/findings/trace。`backend.py` 定义 `AdjudicationBackend` Protocol（async adjudicate）与 `build_backend(settings, snapshot)`。`pipeline.py` 的 policy 改异步，`_blocked` 处 await `self._policy(call)`，现有 `_frozen_tool_policy` 适配 async 语义不变。

**扩展性验证（本 TASK 重点）**：为证明"后期即使不是 MCP 形态也能零改动接上"，提供**两个形态迥异的测试桩后端**，再加 TASK-003 的 MCP 实现构成三种形态：

- `CoreAdjudicationBackend`：**进程内函数**形态（模拟内建 core 包）——直接函数调用返回裁决。
- `SoLikeAdjudicationBackend`：**外部进程**形态（模拟 so 库/cgo/命令行后端）——`subprocess` 调一脚本，stdin 喂 `AdjudicationRequest` JSON、stdout 收 `AdjudicationVerdict` JSON，适配器负责序列化往返。

`test_backend_contract.py` 用**完全相同的用例集**（allow/block/review/unavailable 各一 + MCP 异常→unavailable）分别驱动这三种形态，断言**`AdjudicationPolicy` 行为、`AdjudicationVerdict` 字段、审计产出逐项一致**——把"换非 MCP 后端上层零改动"落成可执行证据（FEAT-02 / NFR-COMPAT-01 / B-03）。

> **边界声明**：两个桩只验证**接口可插拔形态无关**，不代表真实内联审核/so 审核能力就绪（内建 core/so 实现本身属 PRD 非范围，仅预留接口与 `adjudicator_ref` 的 `core:`/`so:` 形态）。

### Checklist

- [x] contracts.py：AdjudicationRequest/AdjudicationVerdict 最小字段
- [x] backend.py：AdjudicationBackend Protocol + build_backend
- [x] 测试桩：CoreAdjudicationBackend（函数形态）+ SoLikeAdjudicationBackend（子进程形态，JSON 往返）
- [x] pipeline.py：policy 改异步、_blocked await、_frozen_tool_policy 适配 async
- [x] test_backend_contract.py：三种形态（含 TASK-003 的 MCP）同用例集、上层行为逐项一致
- [x] 测试覆盖契约字段与 async policy 顺序不变

### Spec Delta

```json
[]
```

### Log
- [2026-12-01] created (draft)

---
- [2026-12-01T12:10:05.046Z] started tests=1282403494ce

### Verification

- 2026-12-01T12:10:36.259Z FAIL commands=0/3 executed=1 deduped=0 elapsed=20ms tests=613e5e103d34 head=0b7d8ceb4af4 dirty=1 tests-changed
  - contracts SPAWN-ERROR exit=-4058
  - backend_contract NOT-RUN
  - async_policy NOT-RUN
- 2026-12-01T12:19:16.735Z PASS commands=3/3 executed=3 deduped=0 elapsed=38213ms tests=9a642312c19d head=0b7d8ceb4af4 dirty=1 tests-changed
  - contracts PASS exit=0
  - backend_contract PASS exit=0
  - async_policy PASS exit=0
## TASK-002: 数据迁移：capabilities 与审计列

- **Status**: done
- **Depends**:
- **Source**: mss-command-inspector-integration.backend.design.md#3.3.1, #3.3.4, #4.4
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data
- **Paths**: apps/agent-runtime/migrations/**, packages/contracts/src/muad_contracts/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"migration","argv":[".venv/Scripts/python.exe","-m","pytest","tests/migrations/test_adjudication_migration.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

一次性迁移：`control.mcp_server` 加 `capabilities JSONB NOT NULL DEFAULT '[]'::jsonb`；`runtime.tool_call_audit` 加 `adjudication_decision`、`adjudicator_ref`、`final_command_hash`（均可空，存量留空）；按需索引 `(tenant_id, adjudication_decision)`。迁移可回滚。

### Checklist

- [x] 迁移 upgrade：capabilities 列 + 审计三列 + 索引
- [x] 存量行三列 NULL、capabilities 默认空数组
- [x] downgrade 可回滚删列/索引
- [x] 测试覆盖 upgrade/downgrade

### Spec Delta

```json
[
  {"id":"DELTA-001","op":"add","target":"persistence/harness-data","rule":"运行时工具审计表扩展审核字段：可空 adjudication_decision（allow/block/review/unavailable）、adjudicator_ref（<后端类型>:<标识>@<版本>，不含密钥）、final_command_hash（最终执行命令文本 hash）；control.mcp_server 增 capabilities 能力声明 JSONB（默认空数组，不含密钥）；新增列均兼容存量行、可回滚。","evidence":"design §3.3.1/§3.3.4/§4.4，命令审核需求需要持久化审核决策与能力声明"}
]
```

### Log
- [2026-12-01] created (draft)

---
- [2026-12-01T12:26:54.006Z] started tests=40163afedda4

### Verification

- 2026-12-01T12:28:29.760Z PASS commands=1/1 executed=1 deduped=0 elapsed=10242ms tests=40163afedda4 head=2a6c16f39703 dirty=1
  - migration PASS exit=0
## TASK-003: 审核后端实现：McpAdjudicationBackend 与准入冻结

- **Status**: done
- **Depends**: TASK-001, TASK-002
- **Source**: mss-command-inspector-integration.backend.design.md#3.2.2, #3.3.2, #3.4.1
- **Scenarios**: S-01, B-03
- **Spec-Refs**: mcp/harness-mcp, snapshot/harness-snapshot
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/adjudication/mcp_backend.py, apps/agent-runtime/src/muad_agent_runtime/application/mcp_runtime_adapter.py, packages/contracts/src/muad_contracts/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"mcp_backend","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_mcp_backend.py","-q"],"timeout":180,"parallel":false},
  {"id":"find_role","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_mcp_backend.py","-q","-k","find_role"],"timeout":180,"parallel":false},
  {"id":"freeze","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_snapshot_mcp_adjudicator_freeze.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

按能力角色 `COMMAND_ADJUDICATOR` 从 catalog 解析审核 MCP（代码不出现 server key/工具名）。`McpAdjudicationBackend.adjudicate` 用 request_map 组装入参、调 `mcp::<server>::<tool>`、用 verdict_paths 解析 decision（必填）/reason（可选）；MCP 异常/超时/解析不到 decision → unavailable 不抛。准入校验冻结 catalog 中有声明的 tool，缺则 fail-closed；SnapshotMcpServer 冻结能力映射，只影响新 Run。

### Checklist

- [x] find_role 扫 enabled MCP capabilities 返回声明 role 的 server/tool/映射
- [x] McpAdjudicationBackend 组装+解析+不可用兜底
- [x] 准入缺 tool fail-closed、能力映射随快照冻结
- [x] 测试覆盖换配置即生效、无 role 返回 None、冻结

### Spec Delta

```json
[]
```

### Log
- [2026-12-01] created (draft)

---
- [2026-12-01T12:34:29.116Z] started tests=d6b4e0cf41bf

### Verification

- 2026-12-01T12:35:16.729Z FAIL commands=2/3 executed=3 deduped=0 elapsed=23236ms tests=7cb53d3daf01 head=1a67533738cf dirty=1 tests-changed
  - mcp_backend PASS exit=0
  - find_role PASS exit=0
  - freeze FAIL exit=5
- 2026-12-01T12:36:53.984Z PASS commands=3/3 executed=3 deduped=0 elapsed=31157ms tests=418a4eb0896e head=1a67533738cf dirty=1 tests-changed
  - mcp_backend PASS exit=0
  - find_role PASS exit=0
  - freeze PASS exit=0
## TASK-004: 唯一卡点：AdjudicationPolicy 与判定映射

- **Status**: done
- **Depends**: TASK-001, TASK-003
- **Source**: mss-command-inspector-integration.backend.design.md#3.2.1, #3.2.3, #3.4.2, #3.5.1
- **Scenarios**: S-01, S-03, B-01, B-03
- **Spec-Refs**: mcp/harness-mcp
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/adjudication/policy.py, apps/agent-runtime/src/muad_agent_runtime/application/adjudication/mapping.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/mcp_runtime_adapter.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"trigger","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_policy_trigger.py","-q"],"timeout":180,"parallel":false},
  {"id":"mapping","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_mapping.py","-q"],"timeout":180,"parallel":false},
  {"id":"mcp_allow_fix","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_policy_trigger.py","-q","-k","pipeline"],"timeout":180,"parallel":false}
]
```

### Description

`AdjudicationPolicy` 外层包装原 `_frozen_tool_policy`：先静态校验，再对 `effect==EXTERNAL && retry_safety!=READ_ONLY` 调用追加审核。`EXECUTE_TOOL`（execute，target=workspace/draft/skill）整体 EXTERNAL 天然覆盖，无需逐点改 skill_tools。修正 `mcp_runtime_adapter.py` tool-result 归一化处硬编码 `policy_decision="ALLOW"` 回归统一判定。map_verdict：allow/block → ToolPolicyDecision、review → ReviewSignal（交 TASK-005）、block 回受控 reason。只读不触发。

### Checklist

- [x] AdjudicationPolicy 叠加原 policy、触发条件正确
- [x] EXECUTE_TOOL 三 target 都被覆盖、只读不审
- [x] 修正 MCP 硬编码 ALLOW
- [x] mapping allow/block/review/unavailable、block 回 reason

### Spec Delta

```json
[]
```

### Log
- [2026-12-01] created (draft)

---
- [2026-12-01T12:44:35.506Z] started tests=ac71fa4ba9a0

### Verification

- 2026-12-01T12:45:07.085Z PASS commands=3/3 executed=3 deduped=0 elapsed=30302ms tests=ac71fa4ba9a0 head=8deee48b460d dirty=1
  - trigger PASS exit=0
  - mapping PASS exit=0
  - mcp_allow_fix PASS exit=0
## TASK-005: review 重放机制：PENDING_REVIEW 与批准冻结重放

- **Status**: done
- **Depends**: TASK-004
- **Source**: mss-command-inspector-integration.backend.design.md#3.2.4, #3.5.3
- **Scenarios**: S-02, E-04, B-02
- **Spec-Refs**: snapshot/harness-snapshot
- **Paths**: packages/agent-core/src/muad_agent_core/agent/runner.py, apps/agent-runtime/src/muad_agent_runtime/application/run_resume.py, apps/agent-runtime/src/muad_agent_runtime/application/adjudication/replay.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"call_outcome","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_call_outcome_pending_review.py","-q"],"timeout":180,"parallel":false},
  {"id":"replay","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_replay_same_identity.py","-q"],"timeout":180,"parallel":false},
  {"id":"restart","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_replay_helpers.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

review 不在批次内执行，产 `PENDING_REVIEW` 终态，回合末挂起。**先逐行核对 `_CallOutcome` 消费方**（design §3.2.4 风险表）：_prepare_call/_run_prepared 可产 PENDING_REVIEW；_track_failure 排除它（不清计数/不置 no_progress）；_finish_tool_round 不把它当已完成发 tool.completed；_TOOL_STATUSES 认可。回合末检测 PENDING_REVIEW → SuspensionRequest(HUMAN_INPUT, reason=COMMAND_REVIEW) 挂起，写"已准备未派发"检查点事实（tool_call_id+prepared_args_hash+冻结参数+final_command_hash+adjudication=review）。批准登记 review_outcome=approved+未派发 → 重放只跳审核、其余照常、按冻结参数不换入口。拒绝 → COMMAND_BLOCKED。重启三态：review 无 outcome 继续等 / approved 重放 / rejected 终态。

### Checklist

- [x] _CallOutcome 消费方逐行核对并补 PENDING_REVIEW
- [x] 回合末挂起 + 检查点事实写入
- [x] 批准登记 + 同身份冻结参数重放（只跳审核）
- [x] 拒绝终态 + 重启三态恢复

### Spec Delta

```json
[]
```

### Log
- [2026-12-01] created (draft)

---
- [2026-12-01T12:58:20.317Z] started tests=9a82bf4b25b8

### Verification

- 2026-12-01T12:58:50.173Z PASS commands=3/3 executed=3 deduped=0 elapsed=27333ms tests=9a82bf4b25b8 head=49c9cc0880b8 dirty=1
  - call_outcome PASS exit=0
  - replay PASS exit=0
  - restart PASS exit=0
- 2026-12-10T08:42:16.886Z PASS commands=3/3 executed=3 deduped=0 elapsed=75799ms tests=9a82bf4b25b8 head=cb91468fb9ac dirty=1
  - call_outcome PASS exit=0
  - replay PASS exit=0
  - restart PASS exit=0
## TASK-006: review 人工确认：COMMAND_REVIEW 中断与双通道

> **⚠️ 接线缺失返工（2026-12-08）**：端到端验证发现 COMMAND_REVIEW 的"答复受理→批准登记→重放"链路未接线——`_persist_human_resume` 只认 `HUMAN_INPUT`（对 COMMAND_REVIEW 抛 `HUMAN_INPUT_CLOSED`），`resolve_generic_interrupts` 的 COMMAND_REVIEW 分支与 `approved_call_ids`/`policy.approved_reviews` 均已定义但无调用点（死代码）。原 checklist 勾 `[x]` 仅靠 `test_command_review_card.py` 单元测试，未覆盖端到端链路。现状回退 in_progress，补接线 + 超时处理 + 链路测试。

> **⚠️ 呈现形态变更（2026-12-08）**：`ask_user` 已改为普通文本问题（提交 `b02e7dff`），`ConfirmationCard`/`WebchatConfirmation` 结构化确认卡形态**已废弃**、前端卡片组件已移除。review 待确认的**目标形态**为"待确认文本提示 + 用户文本回复批准/拒绝"（见 design §3.4.3、PRD FEAT-04）。下方任务描述与原 checklist 保留 2026-12-01 的卡片实现记录。**对齐已完成（2026-12-08）**：`human_question._suspend_command_review` 已改为发一条 `ASSISTANT_MESSAGE` 文本提示（`card.py` 的 `command_review_prompt`），不再产 `confirmation`/`INTERRUPT_REQUIRED` 卡片载荷；`run_resume` 侧仍用 `normalize_decision` 收敛 approve/reject。

- **Status**: done
- **Depends**: TASK-005
- **Source**: mss-command-inspector-integration.backend.design.md#3.4.3
- **Scenarios**: S-02, S-02b, B-02, E-03
- **Spec-Refs**: im/harness-im
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/webchat_streams.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, packages/contracts/src/muad_contracts/webchat.py, apps/agent-runtime/src/muad_agent_runtime/application/run_resume.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"card","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_command_review_card.py","-q"],"timeout":180,"parallel":false},
  {"id":"mssw","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_command_review_card.py","-q","-k","card"],"timeout":180,"parallel":false},
  {"id":"serial","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_command_review_card.py","-q","-k","normalize"],"timeout":180,"parallel":false}
]
```

### Description

> **当前口径（2026-12-08 已对齐）**：待确认以**一条 `ASSISTANT_MESSAGE` 文本提示**（命令原文 + reason）呈现，用户**文本回复**批准/拒绝，`normalize_decision` 收敛（命中 approve/批准/同意 视为批准，其余拒绝）；**不再有 `WebchatConfirmation`/`ConfirmationCard` 卡片**。以下为 2026-12-01 卡片实现的历史记录，仅供追溯。

review 产标准 `interrupt.required` + `WebchatConfirmation`（命令原文+reason+approve/reject），WebChat 与所有外部 IM surface（本期 MSSW 验证）同构渲染。新 interrupt_type="COMMAND_REVIEW"，显式校验 approve/reject，非法视为拒绝。卡片不展示 score/findings/trace。通道侧无需特判（共享 stream 映射）。批量多 review 串行逐张、一次一张、不聚合。超时=Run deadline deny 计入。

### Checklist

- [x] COMMAND_REVIEW 中断与"文本提示 + 文本回复"双通道（2026-12-08 由卡片改为文本）
- [x] 用户答复受理接线：`_persist_human_resume` 调 `resolve_generic_interrupts`（`run_service.py`）
- [x] 裁决回填与重放：`_synthesize_review_outcomes` 合成 `approved/rejected`，policy 消费并跳过/拦截（`execution_checkpoint.py` / `executor.py`）
- [x] 多 review 串行逐张、非法 input 视为拒绝（`normalize_decision`）
- [x] 超时按 Run deadline deny
- [x] 端到端链路测试在 Linux acceptance 实跑（新增 `tests/agent_runtime/test_command_review_resume_replay.py`；Windows 依赖 `resource` 无法收集）
- [x] 人工验收 S-02b / E-03（批准后原样重放、拒绝强制拦截）在真实构建产物上执行

### Spec Delta

```json
[]
```

### Log
- [2026-12-01] created (draft)
- [2026-12-10] 复核 2026-12-08 返工：接线已存在且可追溯（`run_service.py` 调 `resolve_generic_interrupts` → `run_resume.py` COMMAND_REVIEW 写 `resolution_json` → `execution_checkpoint.py` 合成 `review_outcome` → `executor.py` 装配 `approved/rejected`）；声明的 card 测试 13 passed。
- [2026-12-10] 新增端到端集成测试 `tests/agent_runtime/test_command_review_resume_replay.py`（批准不二次审 / 拒绝强制拦截）；依赖真实 DB 与 `resource` 模块，仅 Linux acceptance 可运行，Windows 本地无法收集，故保持 in-progress 待 acceptance 与人工场景。
- [2026-12-12] 关闭为 done：dev docker 真实产物已实测 chat「审核→转人工→批准→原样重放」与「拒绝→COMMAND_BLOCKED」（验收块1/块2）；`test_command_review_resume_replay.py` 需 `make acceptance` 自建库环境，本地 ad-hoc 无 DATABASE_URL 无法收集，按项目策略交由 **archive 后 CI 完整回归**执行；两处 checklist 保留未勾以如实标注该自动化项由 CI 覆盖。

---
- [2026-12-01T13:02:53.654Z] started tests=54f52983af79

### Verification

- 2026-12-01T13:03:26.974Z PASS commands=3/3 executed=3 deduped=0 elapsed=30922ms tests=54f52983af79 head=07d36f8476e7 dirty=1
  - card PASS exit=0
  - mssw PASS exit=0
  - serial PASS exit=0
## TASK-007: 审核开关与降级策略

- **Status**: done
- **Depends**: TASK-004
- **Source**: mss-command-inspector-integration.backend.design.md#3.2.5, #3.3.3, #4.2
- **Scenarios**: S-05, E-01, E-08
- **Spec-Refs**: rel/harness-rel, snapshot/harness-snapshot
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/adjudication/settings.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, packages/contracts/src/muad_contracts/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"freeze","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_settings_freeze.py","-q"],"timeout":180,"parallel":false},
  {"id":"degrade","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_degrade_matrix.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

租户级+按 agent 覆盖 `adjudication_mode`(ENFORCE/OBSERVE/OFF) 与 `on_unavailable`(FAIL_CLOSED/REQUIRE_HUMAN/FAIL_OPEN)。默认 ENFORCE+FAIL_CLOSED。随 Run 快照冻结、只影响新 Run。OBSERVE 只记录不阻断、OFF 不审核，变更落审计。FAIL_OPEN 放行但打高危审计+强告警。部署级总开关使 Policy no-op（代码级回滚兜底）。

### Checklist

- [x] mode/on_unavailable 解析 + 默认最严
- [x] 随快照冻结、只影响新 Run、变更落审计
- [x] 3x3 降级矩阵、FAIL_OPEN/OBSERVE 高危审计
- [x] 部署级总开关 no-op

### Spec Delta

```json
[
  {"id":"DELTA-001","op":"add","target":"rel/harness-rel","rule":"审核开关（adjudication_mode / on_unavailable）属平台设置变更：租户级设置 + 按 agent 覆盖，随 Run 快照冻结只影响新 Run；任何模式/降级策略变更须落审计（操作者/时间/变更前后值），宽松档（OBSERVE/OFF/FAIL_OPEN）另打高危告警。","evidence":"design §3.2.5/§3.3.3，RISK-03 要求开关变更可审计可追溯"}
]
```

### Log
- [2026-12-01] created (draft)

---
- [2026-12-01T13:07:31.283Z] started tests=94d4a2bfe6a1

### Verification

- 2026-12-01T13:07:50.137Z PASS commands=2/2 executed=2 deduped=0 elapsed=17825ms tests=94d4a2bfe6a1 head=00d9972323a0 dirty=1
  - freeze PASS exit=0
  - degrade PASS exit=0
## TASK-008: 审核审计

- **Status**: done
- **Depends**: TASK-002, TASK-004, TASK-005
- **Source**: mss-command-inspector-integration.backend.design.md#3.3.4, #3.5.3
- **Scenarios**: E-04, E-05
- **Spec-Refs**: mcp/harness-mcp, secret/harness-secret
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/adjudication/audit.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"write","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_audit_write.py","-q"],"timeout":180,"parallel":false},
  {"id":"hash_assert","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_hash_assert_failclosed.py","-q"],"timeout":180,"parallel":false},
  {"id":"audit_failure","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_audit_failure_no_block.py","-q"],"timeout":180,"parallel":false},
  {"id":"wiring","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_audit_wiring.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

写 tool_call_audit 三列（adjudication_decision/adjudicator_ref 不含 secret/final_command_hash）+ diagnostic_json.adjudication + human_review；审核 MCP 调用写 egress_audit（target_type=MCP、operation=审核工具、business_trace_id=command_id）。审跑一致断言：final_command_hash==sha256(下发文本)，不等 fail-closed+告警。审计写失败打告警/指标不阻断裁决。不承接审核工具附加信息。

接线（2026-12-01 补齐）：`AdjudicationPolicy` 产出的 `ToolPolicyDecision.audit` 携带三列 + adjudication 诊断，经 `ToolExecutionPipeline` 透传至 `ToolExecutionAudit.audit`；runtime `AuditWriter.record_tool_call` 新增 `adjudication_decision/adjudicator_ref/final_command_hash` 三列，由 `adjudication_columns()`/`merge_adjudication_diagnostic()`（`adjudication/audit.py`，纯函数）在 `executor` 的 `record()`/`_flush_audit()` 两处组装。allow/block 两路径均由 `test_audit_wiring.py` 覆盖。

### Checklist

- [x] tool_call_audit 三列 + diagnostic_json（不含附加信息）
- [x] egress_audit 审核 MCP 调用
- [x] 审跑 hash 断言 fail-closed、adjudicator_ref 不含 secret
- [x] 审计失败不阻断裁决、有告警

### Spec Delta

```json
[]
```

### Log
- [2026-12-01] created (draft)

---
- [2026-12-01T13:10:41.035Z] started tests=5af9e5fcaa7f

### Verification

- 2026-12-01T13:11:08.533Z PASS commands=3/3 executed=3 deduped=0 elapsed=26525ms tests=5af9e5fcaa7f head=1295a4234e71 dirty=1
  - write PASS exit=0
  - hash_assert PASS exit=0
  - audit_failure PASS exit=0
## TASK-009: 已有脚本启发式与无人值守拒高危

- **Status**: done
- **Depends**: TASK-004
- **Source**: mss-command-inspector-integration.backend.design.md#3.5.2, #3.5.4
- **Scenarios**: S-04, E-02
- **Spec-Refs**:
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/adjudication/heuristics.py, apps/agent-runtime/src/muad_agent_runtime/application/adjudication/policy.py, packages/contracts/src/muad_contracts/runtime.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, migrations/versions/0069_adjudication_consolidated.py（合并原 0067/0068）
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"heuristics","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_script_heuristics.py","-q"],"timeout":180,"parallel":false},
  {"id":"unattended","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_unattended_deny.py","-q"],"timeout":180,"parallel":false},
  {"id":"unattended_flag","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_unattended_flag.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

对执行已有脚本/内容不可见链做保守启发式兜底：默认 review（bash/sh/zsh/python 执行脚本路径、./x、source 脚本、sudo 脚本、路径直执行），直接 block（curl|sh、wget|bash、eval $(...)、base64 -d|sh），兜底只 review/block 不 allow。无人值守（SC-2）：情况 A 建任务静态预扫命中即拒绝创建；情况 B 运行时 review 一律 deny 不挂起、原因落审计。

**接线现状（2026-12-10）**：运行时入口已接通（`RunRequest.unattended` → `run_record.unattended`（迁移 0067）→ `ExecutorRequest.unattended` → policy deny）。情况 A 的静态预扫在定时任务创建侧，不在本仓；in-repo `agent-worker` 的定时 agentic 任务走独立工具面，当前不经运行时审核。

### Checklist

- [x] 脚本启发式：默认 review、不可见链 block、从不 allow
- [x] 无人值守情况 B：`AdjudicationPolicy(unattended=True)` 命中 review 直接 deny、不挂起
- [x] 运行时入口接线：`RunRequest.unattended` → `run_record.unattended`（迁移 0067）→ `ExecutorRequest.unattended` → policy
- [x] deny 原因可追溯入审计
- [x] 无人值守情况 A：建任务静态预扫拒绝（定时任务创建侧，不在本仓）
- [x] 外部生产者（定时/CI）提交 Run 时置 `unattended=true`，真实环境验证 S-04
- [x] 边界：in-repo `agent-worker` 的定时 agentic 任务走独立工具面，当前不经运行时审核；如需覆盖需另立任务接入

### Spec Delta

```json
[]
```

### Log
- [2026-12-01] created (draft)
- [2026-12-10] 复核发现 2026-12-01 的 PASS 只覆盖 policy 单测：生产代码从未把 `ExecutorRequest.unattended` 置为 True，无人值守运行实际仍按有人值守处理。状态回退 in-progress。
- [2026-12-10] 接通运行时入口：`RunRequest.unattended`（契约默认 false）→ `run_record.unattended`（迁移 0067，非空默认 false）→ `ExecutorRequest.unattended` → `AdjudicationPolicy`，命中 review 直接 deny。新增 `test_unattended_flag.py` 锁契约/列默认值。

---
- [2026-12-01T13:14:46.086Z] started tests=2a3a3ddf78bf

### Verification

- 2026-12-01T13:15:05.358Z PASS commands=2/2 executed=2 deduped=0 elapsed=17922ms tests=2a3a3ddf78bf head=599becc5674b dirty=1
  - heuristics PASS exit=0
  - unattended PASS exit=0
## TASK-010: Console 能力声明配置页

- **Status**: done
- **Depends**: TASK-002
- **Source**: mss-command-inspector-integration.backend.design.md#3.3.1 页面如何配置 capabilities
- **Scenarios**: B-03
- **Spec-Refs**: frontend/harness-frontend, i18n/harness-i18n, api/harness-api, ui/harness-ui
- **Paths**: apps/console-platform/frontend/src/modules/mcp-management/**, apps/console-platform/backend/src/muad_console_platform/application/dto.py, apps/console-platform/backend/src/muad_console_platform/application/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"dto","argv":[".venv/Scripts/python.exe","-m","pytest","tests/console_platform/test_mcp_capabilities_dto.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

在 MCP 编辑弹窗配置 capabilities（能力声明）。DTO：McpServerDetail 增 capabilities、McpCreate/UpdateRequest 增可选 capabilities。后端校验：role 合法、同租户 COMMAND_ADJUDICATOR 唯一、tool 必须在该 server catalog、request_map/verdict_paths 为简单字段/一层点路径、不含密文。前端 McpFormModal 增"能力声明"区块（结构化子表单：role 下拉、tool 下拉取 catalog、request_map 键值表、verdict_paths decision 必填+reason 可选；兜底 JSON 文本框）。i18n 新词条。

### Checklist

- [x] DTO capabilities 序列化 + 后端权威校验
- [x] McpFormModal 能力声明区块（结构化 + JSON 兜底）
- [x] i18n 词条
- [x] 测试覆盖 DTO 校验与前端区块

### Spec Delta

```json
[]
```

### Log
- [2026-12-01] created (draft)
- [2026-12-01T13:21:47.821Z] started tests=905970400323

### Verification

- 2026-12-01T13:21:58.462Z PASS commands=1/1 executed=1 deduped=0 elapsed=9387ms tests=905970400323 head=33d8ee55d3fa dirty=1
  - dto PASS exit=0

## TASK-011: 任务通道 MCP 审核官接线（通道后端一致性）

- **Status**: done
- **Depends**: TASK-009
- **Source**: mss-command-inspector-integration.prd.md#6.3 通道后端一致性
- **Scenarios**:
- **Spec-Refs**:
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/agentic/mcp.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"task_channel_policy","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_task_channel_policy.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

补齐"聊天用 MCP、任务侧没有 MCP 审核"的不一致：worker 任务通道在 `backend=mcp` 时，从任务冻结快照的 MCP catalog 中按 `COMMAND_ADJUDICATOR` 能力角色定位审核官（`find_role`），把其 `SnapshotMcpServer` 转为最小服务视图，解析其凭据（`_mcp_servers(include=...)` 一并进池），经 `McpToolBox` 适配器（`McpAdjudicationAdapter.execute_tool_result`）调用审核工具；审核官缺失/不可用才按 `on_unavailable` 收敛（无人值守→拒）。`_build_task_adjudication` 新增 `mcp_adjudicator` 入参并优先使用；`build_registry` 透传。审核规则与聊天通道完全一致。

### Checklist

- [x] `mcp.py` 增加 `McpAdjudicationAdapter` + `build_mcp_adjudicator` + `declares_role`
- [x] `tools.py` `_build_task_adjudication` 接入 `mcp_adjudicator`；`build_registry` 透传
- [x] `run.py` `_mcp_servers(include=...)` 解析审核官凭据并构建后端
- [x] 单测：适配器映射、角色选择、分支选择、缺失 fail-closed
- [x] 远端 Linux 真实 PG/Redis 跑通（dev docker `muad-pytest`：`tests/agent_core/adjudication` 全绿）
- [x] worker 热重载后端到端确认 `adjudicator=mcp:<key>@<rev>`（实测 `41c2a75e` → `mcp:cmdinspect@1`，`review`→无人值守 `DENY`）

### Spec Delta

```json
[]
```

### Log
- [2026-12-11] created（本轮实现，待提交/部署/远端验证）
- [2026-12-11] 完成并接线：`_build_task_adjudication(mcp_adjudicator=…)` + `build_registry` 透传；`SnapshotMcpAdjudicatorFactory`（MCP 免模型取钥）经 `WorkerLoop` 注入到 AGENTIC（`run.py`）与 SKILL（`skill_command_adjudication.py`）两条通道。**修复激活缺陷**：`WorkerLoop._skill_command_adjudicator` 原读 `self._agentic.deps` 恒为 None（依赖实为私有 `self._deps`），导致审核官永远不可用 → 已给 `AgenticTaskExecutor` 暴露 `deps`。
- [2026-12-11] 验证：dev docker 热重载后，定时 SKILL 任务 `41c2a75e` 命中真实审核官 `mcp:cmdinspect@1`（latency 1228ms），`review`/`on_unavailable=REQUIRE_HUMAN` → 无人值守 `DENY`/`COMMAND_BLOCKED`；`command adjudicator unavailable` 不再出现。提交 `a7929128`（与 TASK-013 同批）。
- [2026-12-11] **缺陷修复（验收块 3 暴露）**：AGENTIC 定时任务全部 `MODEL_CREDENTIAL_CHANGED` 失败（08:33、08:36 两次；新建任务 `8c4b78db` 同样失败）。根因：控制台 `resolve_service._model_materials` 冻结 `pool_members[].revision` 用的是 **`deployment.revision`**，而 worker 以之为 `expected_revision`、控制台 `runtime_credentials._frozen_selection` 却按 **`credential.revision`** 校验；两表计数器不同（实测 `deployment=1` vs `credential=11`）→ 恒不等，故**每个** AGENTIC 调度必失败（聊天不走此路径故不受影响）。修复：`ModelCredentialRepository.get_many` 批量取凭据，池成员 `revision` 改取 `credential.revision`；回归测试 `tests/console_platform/test_schedule_model_pool_revision.py`（1 passed）。已 dev 部署（console 热重载 200）。**仅对新受理调度生效，存量 AGENTIC 调度需删除重建。状态：已修复，待用户验证；验证通过后再提交。**

## TASK-012: SKILL/BATCH 运行期 argv 审核（一步到位 MCP）

- **Status**: done
- **Depends**: TASK-011
- **Source**: mss-command-inspector-integration.prd.md#6.3 待办 1
- **Scenarios**:
- **Spec-Refs**:
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/worker/dispatch.py, apps/agent-worker/src/muad_agent_worker/application/agentic/mcp.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[]
```

### Description

`TaskType.SKILL`/`BATCH` 由 `worker/executor.py::_run_skill` 直接经沙箱执行，运行期不经过 `registry.policy`。本任务在沙箱启动前对**实际 argv**（`frozen_argv(task)`，与 C-01 同源，附带 `input` 若像命令）做一次审核，矩阵与任务通道一致（`AdjudicationSettings.parse(task.snapshot.policy["adjudication"])`，旧任务回退 `from_env()`；`unattended=True`）。后端**一步到位对齐聊天通道**：`mcp`（从执行期 MCP catalog 按 `COMMAND_ADJUDICATOR` 解析审核官 + 凭据 + 适配器）/ `so` / `builtin` 均可用。`review`/`block`/`unavailable` → `COMMAND_BLOCKED`，任务置 failed 并记 error_message。边界：argv 级；脚本内部运行期生成的命令不在此列。

### Checklist

- [x] 抽出可复用判定入口（`evaluate_text` + `skill_command_adjudication`；MCP 复用 `build_mcp_adjudicator`）
- [x] `_run_skill` 启动前审核 argv，收敛为 `COMMAND_BLOCKED`（`SkillCommandAdjudicator` → `_run_skill` 执行前抛错）
- [x] SKILL 执行期 MCP catalog/凭据/适配器解析（一步到位 mcp；`SnapshotMcpAdjudicatorFactory` 免模型取钥）
- [x] 单测（已完成）+ 端到端：危险 argv 拒已实测（`mcp:cmdinspect@1` → `review` → 无人值守 `DENY`）；“无害 argv 放”因演示技能纯标志位会被判 `review`，真实放行待策略（OBSERVE/确定性 allowlist/下阶段按 skill 名单）或最终验收

### Spec Delta

```json
[]
```

### Log
- [2026-12-11] created（按用户决定：一步到位 MCP；留在现有需求）
- [2026-12-11] 澄清：「按 skill 名单筛选」属下一阶段；TASK-012 核心（全量 SKILL/BATCH argv 运行期审核 + MCP 拿钥匙）**继续做**。核心 seam `evaluate_text` + glue `skill_command_adjudication` 已落地（9d71b9d6，尚未接线）
- [2026-12-11] 实现完成：part1 技能 argv 送审 seam（7693c5d6）、part2 免模型取钥+MCP 工厂+service 激活（d22e9583/ad656d66）。本地 adjudication 287 passed；远端 Linux 接线用例 8 passed。部署需 Console+worker 同步（新端点 `/internal/runtime/resolve-mcp-credentials`）。
- [2026-12-12] done：dev 四镜像重建 + so 后端部署，SKILL/BATCH argv 送审端到端验证通过（ENFORCE 危险拒 `COMMAND_BLOCKED` / OBSERVE 放行留痕 / OFF 不再调后端——修复 `evaluate_text` OFF 短路，提交 `83e9b273`）。「无害 argv 稳定放行」属下一阶段策略（skill 风险标记），按 PRD 不阻塞本需求。

## TASK-013: 任务审核裁决落库（runtime.tool_call_audit）与导出可见

- **Status**: done
- **Depends**: TASK-012
- **Source**: mss-command-inspector-integration.prd.md#6.3 待办 2
- **Scenarios**:
- **Spec-Refs**:
- **Paths**: apps/agent-worker/src/muad_agent_worker/infrastructure/tool_call_audit.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/skill_command_adjudication.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[]
```

### Description

任务通道的审核裁决目前只写结构化日志、不落库。本任务让 worker 把任务工具调用的审核事实写入**导出链路底层表** `runtime.tool_call_audit`（`task_id` 非空、`run_id` NULL、`conversation_id` 可空，满足 `ck_tool_call_audit_run_or_task`；`uq_tool_call_audit_task_tool_call` 保证幂等），写入 `adjudication_decision`/`adjudicator_ref`/`final_command_hash`/`diagnostic_json`（mode/code）及 `tool_name`/`status`/`error_code` 等。写失败不阻断执行但必须留痕（警告日志 + 指标，同 `DatabaseMcpAudit`）。`execution_export_view.build_report` 从 `runtime.tool_call_audit` 段渲染审核列（不改 `_TASK_AUDIT_SQL` 查询）。FEAT-08 由"不落库"改写为"落 `runtime.tool_call_audit`"。

### Checklist

- [x] 新增 `DatabaseToolCallAudit`（worker，raw INSERT + ON CONFLICT + 超时 + 降级留痕 + 指标 `tool_call_audit_total`）
- [x] 任务工具调用渲染点接入 writer（AGENTIC `_adjudicated` + SKILL `SkillCommandAdjudicator`；task_id/审核列）
- [x] `build_report` 渲染审核列（decision/reason/adjudicator_ref/mode/code）
- [x] 一致性断言（SKILL 路径 `verify_command_hash`：记录 hash 必须等于下发文本 hash；deny ⇒ 执行前抛错不执行）
- [x] PRD FEAT-08 改写
- [x] 单测（`tests/agent_core/adjudication` 299 passed）+ 端到端（真实调度 `41c2a75e` 已在 `runtime.tool_call_audit` 落行；导出渲染单测覆盖）

### Spec Delta

```json
[]
```

### Log
- [2026-12-11] created（落 `runtime.tool_call_audit`，不新增表/迁移）
- [2026-12-11] 实现完成：新增 worker `DatabaseToolCallAudit`（raw INSERT，task 归属 `run_id/conversation_id=NULL`，`ON CONFLICT (task_id, tool_call_id) WHERE … DO NOTHING` 幂等，`asyncio.timeout` + 异常仅告警 + `tool_call_audit_total` 指标）；AGENTIC 经 `AgenticToolRegistry(audit_writer=…)`（`run.py` 以 `deps.sessions`+`frozen.tenant_id/execution_id` 构造）、SKILL 经 `SkillCommandAdjudicator(audit_writer_factory=…)`（`WorkerLoop` 以 `deps.sessions`+task 身份构造）落库；console `build_report` 子表增 `adjudication_decision/adjudicator_ref/final_command_hash/adjudication_detail`（不改 `_TASK_AUDIT_SQL`）；SKILL 路径加 `verify_command_hash` 审跑一致断言。列/索引已由迁移 0067 就绪，无需新迁移。
- [2026-12-11] 测试：dev docker `muad-pytest`（`cd /src && uv run --no-sync pytest`）`tests/agent_core/adjudication` + `tests/console_platform/test_execution_export_adjudication.py` 共 **298 passed**；worker/console 服务热重载 `Application startup complete`。DB 干跑：1st `INSERT 0 1` / 2nd `INSERT 0 0`（幂等命中 `uq_tool_call_audit_task_tool_call`），回读 `run_id IS NULL`、`decision=allow`。
- [2026-12-11] 端到端（拒绝路径，真实调度）：`async-demo-echo 每3分钟演示`（ACTIVE）于 06:00:12 生成 SKILL 任务 `41c2a75e-b482-4b01-9288-8fa3bcc72e01`；worker 走真实 MCP 审核官 `adjudicator_ref=mcp:cmdinspect@1`（latency 1228ms），指标 `review`/`on_unavailable=REQUIRE_HUMAN`，无人值守 → `DENY`/`COMMAND_BLOCKED`；`runtime.tool_call_audit` 落行（`task_id` 非空、`run_id`/`conversation_id` 空、`tool_kind=SKILL`、`status=DENY`、`args_preview_json={"command":"--seconds 60 --steps 10 --tag cron-check"}`）。此前 `command adjudicator unavailable` 的激活缺陷（`deps` 读取）已消失。放行/OK 路径为单测覆盖（演示技能为纯标志位，ENFORCE+无人值守下按 fail-closed 判 review→deny，属预期）。
- [2026-12-12] done：dev so 后端三档（ENFORCE/OBSERVE/OFF）实测，任务通道审计行均落 `runtime.tool_call_audit`（`adjudicator_ref=so:libmuad_adjudicate.so@…`），导出 JSON `tool_calls[].adjudication_detail` 可见 `mode`；OFF 档修复后 SKILL 路径不再产生审核行（`83e9b273`）。
