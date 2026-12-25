---
{"version":1,"requirement":"agent-run-effectiveness"}
---
# Tasks: agent-run-effectiveness

依据同目录 PRD v0.14、`agent-run-effectiveness.backend.design.md` v0.8、`agent-run-effectiveness.frontend.design.md` v0.3 与 `agent-run-effectiveness.scenarios.md`（含联合整改补验）。实现遵循 CLAUDE.md、相关 Spec 与项目约定：最简最优设计、优先封装复用；不做兼容层/双写/过渡适配；改动不引发无关行为；降低 DB IO/往返且性能不降；规范阻塞最优设计时通过 Spec Delta 修正。

**覆盖范围（PRD v0.14 交付项）**：A01–A03、A08–A10、A13、I01–I07、C01–C04、FEAT-15、FEAT-16、FEAT-17/18（以 I 项验收）、FEAT-19、FEAT-21；V01–V03 运维/人工留证。**不纳入本需求**：A04/A05/A06/A07/A11/A12、FEAT-13、FEAT-20/22、S01–S03、agent-tools 整包搬迁、其它同名工具统一。

**原交付任务总览与依赖**：
- 第一批（独立修复/基础，可并行）：TASK-001(A01)、TASK-002(A02)、TASK-003(A03)、TASK-004(A08)、TASK-006(A09)、TASK-007(A10)、TASK-008(I01/I02)、TASK-009(I05/I06)、TASK-010(I03/I04/I07 测量)、TASK-011(C01)、TASK-012(C02)、TASK-015(FEAT-16)
- 依赖链：TASK-005(A13)←TASK-004；TASK-013(C03)←TASK-003,011,012；TASK-014(C04)←TASK-013；TASK-016(FEAT-19)；TASK-017(FEAT-15 基础)→TASK-018(FEAT-15 能力)←TASK-016；TASK-019(FEAT-21)；TASK-020(V01)←TASK-006,010,019；TASK-021(V02)←TASK-006,009,035；TASK-022(V03)←TASK-001–TASK-009、TASK-014、TASK-015、TASK-016、TASK-018、TASK-019、TASK-020、TASK-021（经依赖传递覆盖全部交付 TASK）

**设计追溯**：A01→TASK-001；A02→TASK-002；A03→TASK-003；A08→TASK-004；A13→TASK-005；A09→TASK-006；A10→TASK-007；I01/I02→TASK-008；I05/I06→TASK-009；I03/I04/I07→TASK-010；C01→TASK-011；C02→TASK-012；C03→TASK-013；C04→TASK-014；FEAT-16→TASK-015；FEAT-19→TASK-016；FEAT-15→TASK-017/018；FEAT-21→TASK-019；V01–V03→TASK-020/021/022；FEAT-17/18 以 I01–I07（TASK-008/009/010）验收。

**2026-12-25 联合整改执行计划**

依据 [整改方案](agent-run-effectiveness.remediation.md) §2–5 和后端设计 §3.4.5–6、§3.5.3、§3.7.4、§5.4。表中数字为 TASK 编号，R01–R12 与旧 R-01 等编号独立。按表顺序逐项执行，Depends 记录硬依赖。017 提前提供 018 的持久化基础。032–034 为新增任务，其余表内任务确认后逐个 reopen。其他任务沿用既有交付，相关回归纳入本轮声明测试。

| 执行阶段 | TASK 顺序 | 验收重点 |
|---|---|---|
| 测量 | 019 | PERF 校正失败判定，业务改动前留基线 |
| 生命周期 | 016 → 017 → 018 → 024 → 028 → 032 | R01 调度、R07 索引前置、R06 停止、R09 配额与节拍、R11 占位 |
| 持久化与恢复 | 008 → 023 → 033 → 034 | R02 执行权、R05 整轮正文、R07 恢复、R08 等待查询 |
| 输入与诊断 | 006 → 001 → 003 → 012 → 014 | R03、R04、R10、R12 源码与发布包 |
| 企微入站 | 035 → 021 | §3.4.7 F-01 修复与自动化回归，V02 真实企微复测 |
| 联验 | 020、021 → 022 | V01 目标性能和 V02 企微均通过后执行 V03 发布回滚 |

**执行与留证**

- 既有 Status、已勾选项和 Verification 记录原交付。本轮以各段“联合整改”及待勾选项为准。每项先复现，再修复并执行 task finish。按版本、环境、命令、观测值、失败与复跑结果、证据路径追加记录。
- 复用现有接口，新增或重写函数单一职责且至多 50 行。按整改方案 §2 复查超限函数。保持租户隔离、冻结预算、审计、双检和并发能力，禁止兼容分支、双写和逐项查库。范围沿用 PRD，业务包迁移由各包负责人执行。
- 使用隔离 PG、Redis 和真实跨服务 HTTP 验证并发与提交窗口。人工场景按场景文档独立留证。020–022 沿用人工验收，执行前核实环境，自动跳测结果不能证明验收通过。
- 本轮复用 005、017 既有 Spec Delta。索引和调度实现遵循现行规则，暂未发现需要追加的规则变更。最终由 022 核对实际契约。

---

## TASK-001: A01 工具校验错误补充合法示例

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.1、3.4.2、3.7.1、3.4.5、3.4.6
- **Scenarios**: S-01, E-01, B-06
- **Spec-Refs**: arch/harness-arch, artifact/harness-skill, test/harness-test, logging/harness-log
- **Paths**: packages/agent-core/src/muad_agent_core/tools/pipeline.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_core/test_tool_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "unit",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_core/test_tool_execution_pipeline.py", "tests/agent_core/test_tool_contract.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在 `schema_problem` 中统一补充最小合法示例：仅从 schema 的安全 scalar 约束（enum 首项、type/min/max/default）推导，不读取 description、不回显实例值；覆盖嵌套/oneOf/required/边界范围。

- **Invariants / Failure cases**: 不变量 RULE-01；不合法输入不进入 handler、不产生副作用；合法输入不误拒；错误文本不回显敏感值/实例内容；非法值仍为 `SCHEMA_INVALID`。
- **Verification**: 新/扩测试覆盖 limit/context_lines/offset 越界、enum、嵌套/oneOf/required 示例与无实例泄漏；场景 S-01/E-01。
- **Non-goals / Compatibility**: 不放宽任何 schema、不新增错误码、不改工具描述为长文本。

**联合整改 · R04 有界合法的参数提示**

schema_problem 仅采用公开约束，分配前限制深度、长度、元素数及总字节。候选经原 Schema 校验，删除私有正则反推。

- **Invariants / Failure cases**: 无可证实候选时只描述约束，保持 SCHEMA_INVALID，拒绝前无副作用且不回显实例。
- **Verification**: 大长度、嵌套数组、正则重复、组合约束、multipleOf、非法默认与敏感值逐例校验。测峰值分配、消息大小和事件循环延迟。

### Checklist

- [x] `schema_problem` 生成合法范围与最小示例且不回显实例值
- [x] 嵌套/oneOf/required/越界测试通过，合法样例不误拒
- [x] 场景 S-01/E-01 验证/留档

- [x] 联合整改 · 示例通过原校验，拒绝路径内存有界且无泄漏
- [x] 复审 3cc7ea45 · 枚举约束缺失时保留校验失败信息，避免遍历未设置的值。

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:04:08.761Z] started tests=94c5d4942fa7
- [2026-12-25T09:09:08.627Z] reopen: 联合整改2026-12-25
- [2026-12-25T13:13:23.466Z] reopen: 复审3cc7ea45：校验错误的枚举值读取边界

### Verification

- 2026-12-25 联合整改 · 删除私有正则反推，限制 Schema 遍历与候选，复杂模式仅报告约束。36 项通过，超大长度等用例断言峰值和消息大小。

- 尚未执行

---
- 2026-12-23T16:07:25.804Z PASS commands=1/1 executed=1 deduped=0 elapsed=3928ms tests=94c5d4942fa7 head=077531200c4f dirty=1
  - unit PASS exit=0
- 2026-12-25T09:09:13.102Z PASS commands=1/1 executed=1 deduped=0 elapsed=4072ms tests=94c5d4942fa7 head=077531200c4f dirty=1
  - unit PASS exit=0
- 2026-12-25T13:14:06.110Z PASS commands=1/1 executed=1 deduped=0 elapsed=4861ms tests=94c5d4942fa7 head=3cc7ea459d5d dirty=1
  - unit PASS exit=0
## TASK-002: A02 草稿 expected_revision 统一解析

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.1、3.4.2、3.7.1
- **Scenarios**: S-02, E-02
- **Spec-Refs**: artifact/harness-skill, arch/harness-arch, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, tests/agent_runtime/test_draft_tools.py, tests/agent_runtime/test_draft_import.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "unit",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_draft_tools.py", "tests/agent_runtime/test_draft_import.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

新增 `_resolve_expected_revision` 统一 `write`/`submit`/`import_package`/`delete` 的 revision 解析：按 `key` 省略时用当前 revision；按 `draft_id` 省略时返回明确的“缺少 expected_revision”提示（非“must be positive integer”）；非法值保持拒绝；`import_package` 不再额外调用 `_current_revision`；整份 delete 与文件 delete 一样必须携带 `expected_revision` 并由 Console 内部 API/服务执行 CAS。

- **Invariants / Failure cases**: RULE-02；合法写成功并推进 revision；陈旧 revision 拒绝并提示重读；缺失/非法不写入/不提交。
- **Verification**: 测试覆盖 write/submit/import/delete 的缺省/0/负数/合法/陈旧矩阵；场景 S-02/E-02。
- **Non-goals / Compatibility**: 不改 Console 内部 API/CAS 语义、不自动覆盖、不猜版本。

### Checklist

- [x] 统一 revision 解析 helper 并接入 write/submit/import
- [x] 缺省与非法提示分离、CAS 回归通过
- [x] 场景 S-02/E-02 验证/留档

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:07:31.205Z] started tests=d60bacc17dc2

### Verification

- 尚未执行

---
- 2026-12-23T16:09:14.350Z PASS commands=1/1 executed=1 deduped=0 elapsed=32258ms tests=d60bacc17dc2 head=077531200c4f dirty=1
  - unit PASS exit=0
## TASK-003: A03 SKILL_INVOCATION_INVALID 失败提示与责任归属

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.1、3.4.2、3.7.1、3.4.5、3.4.6
- **Scenarios**: S-03, E-03, S-16, S-30
- **Spec-Refs**: arch/harness-arch, artifact/harness-skill, test/harness-test, snapshot/harness-snapshot, worker/harness-worker, logging/harness-log, secret/harness-secret
- **Paths**: packages/agent-core/src/muad_agent_core/failures.py, config/agent-messages.yaml, tests/agent_core/test_failure_hints.py, tests/agent_core/test_agent_messages.py, tests/agent_runtime/test_skill_tools.py, packages/agent-core/src/muad_agent_core/skill/invocation.py, packages/agent-core/src/muad_agent_core/tools/result.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/finalization/render.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_runtime/test_skill_failure_envelope_contract.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_runtime/test_async_skill_preflight.py, tests/agent_runtime/test_finalization_render.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "unit",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_core/test_failure_hints.py", "tests/agent_core/test_agent_messages.py", "tests/agent_runtime/test_skill_tools.py", "tests/agent_core/test_tool_execution_pipeline.py", "tests/agent_runtime/test_skill_failure_envelope_contract.py", "tests/agent_worker/test_scheduled_v2_agentic_adapter.py", "tests/agent_runtime/test_async_skill_preflight.py", "tests/agent_runtime/test_finalization_render.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在 `failure_hint` 调用 `_schedule_or_gate` 之前增加独立 `_invocation_hint` 处理 `SKILL_INVOCATION_INVALID`：按 `detail.reason`（`CONTRACT_MISSING`/`CONTRACT_INVALID`）与 `detail.repair == REIMPORT_SKILL` 返回对应 zh/en 提示与下一步，`action_owner=ADMIN`；缺 detail 用通用提示不猜原因。

- **Invariants / Failure cases**: RULE-03；旧 effectful 连坐门禁不回退；不可自修契约失败不重复派发；安全核实/独立操作仍继续。
- **Verification**: 覆盖 CONTRACT_MISSING/CONTRACT_INVALID/REIMPORT/缺 detail/双语词条与非 `SKILL_INVOCATION_INVALID` 不误伤；场景 S-03/E-03。
- **Non-goals / Compatibility**: 不恢复全局 effectful 阻断、不改 `SCHEDULE_` 现有特判。

**联合整改 · R10 契约诊断贯通**

agent-core 对可信 SkillContractError 仅投影允许的 reason、repair。Runtime 同步、异步及 Worker 共用 diagnostic，沿用审计字段。

- **Invariants / Failure cases**: 契约缺失或非法归 ADMIN，输入可修正，未知走通用提示。停止与重试按统一控制裁决。禁止透传任意 detail 或新增查询。
- **Verification**: 从真实 pipeline 经审计、检查点恢复、收尾到导出，验证中英文、责任人、重试及敏感值反查。

### Checklist

- [x] `_invocation_hint` 接入并覆盖 reason/repair/owner
- [x] zh/en 消息词条与测试通过
- [x] 场景 S-03/E-03 验证/留档

- [x] 联合整改 · 同步、异步与 Worker 的审计、收尾和导出结论一致

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:09:14.520Z] started tests=49612383491d
- [2026-12-25T09:09:34.773Z] reopen: 联合整改2026-12-25

### Verification

- 2026-12-25 联合整改 · 219 项通过，覆盖同步 pipeline → 审计投影 → 双语收尾，异步拒绝零落库及 Worker 可信异常转换。真实检查点回放与导出待联验。

- 尚未执行

---
- 2026-12-23T16:11:03.904Z PASS commands=1/1 executed=1 deduped=0 elapsed=32579ms tests=49612383491d head=077531200c4f dirty=1
  - unit PASS exit=0
- 2026-12-25T09:12:25.901Z PASS commands=1/1 executed=1 deduped=0 elapsed=81517ms tests=cad1ab70965a head=077531200c4f dirty=1 tests-changed
  - unit PASS exit=0
## TASK-004: A08 生效范围文案与 Agent 详情配置可见性/脱敏

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.5、3.6；agent-run-effectiveness.frontend.design.md#3.4–3.7
- **Scenarios**: S-04, E-04
- **Spec-Refs**: ui/harness-ui, i18n/harness-i18n, frontend/harness-frontend, test/harness-test
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api/agents.py, apps/console-platform/backend/src/muad_console_platform/application/agent_service.py, apps/console-platform/frontend/src/modules/agent-management/AgentDetailSideSheet.tsx, apps/console-platform/frontend/src/modules/agent-management/services/agents.ts, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/console_auth/test_audit.py, tests/console_platform/test_agents_api.py, tests/frontend/test_agent_detail_contract.py, tests/frontend/test_capacity_webchat_settings_ui.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "contract",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/console_auth/test_audit.py", "tests/console_platform/test_agents_api.py", "tests/frontend/test_agent_detail_contract.py", "tests/frontend/test_capacity_webchat_settings_ui.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

后端 `get_agent_detail` 返回前用 `sanitize_payload(agent.runtime_config)`（与 `agent_snapshot` 同口径），不新增字段；前端修改 `settings.appliesTo.new_run` 中英文为“新运行生效/Applies to new runs”，Agent 详情基础 Tab 复用 `DetailGrid`/`EmptyState` 只读展示 `runtime_config`（空态统一“未配置运行参数”）；不展示模型物理 Key。另按运维记录复核 12 个 partial 导出并逐条留档（恢复/未恢复/证据不足），保留 `partial` 命名。

- **Invariants / Failure cases**: RULE-12；API 响应敏感键脱敏属行为变更；详情不含模型 Key；空配置空态不报错；无编辑控件/无新路由。
- **Verification**: 后端测试断言 runtime_config 中 `api_key` 等原值不出现在响应；前端 component/contract 测中英文文案、只读展示、空态/失败态；12 个 partial 导出复核逐条留档；场景 S-04/E-04。
- **Non-goals / Compatibility**: 不做设置编辑/覆盖计算；不改 Agent DTO/写入校验；不新增 UI 设计体系。

### Checklist

- [x] 后端 `get_agent_detail` 脱敏并补 API 测试
- [x] 文案/空态/只读 runtime_config 展示与前端测试
- [x] 12 个 partial 导出复核逐条留档，保留 `partial` 命名
- [x] 场景 S-04/E-04 验证/留档

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:11:10.282Z] started tests=b2d79f3b6b7d

### Verification

- 尚未执行

---
- 2026-12-23T16:12:37.066Z PASS commands=1/1 executed=1 deduped=0 elapsed=21985ms tests=b2d79f3b6b7d head=077531200c4f dirty=1
  - contract PASS exit=0
## TASK-005: A13 模型凭据编辑回显（ADMIN 受控出口）

- **Status**: done
- **Depends**: TASK-004
- **Source**: agent-run-effectiveness.backend.design.md#3.3.10、3.6、3.7.1；agent-run-effectiveness.frontend.design.md#3.4–3.7
- **Scenarios**: S-26, E-18
- **Spec-Refs**: secret/harness-secret, api/harness-api, frontend/harness-frontend, ui/harness-ui, test/harness-test
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api/model_resources.py, apps/console-platform/backend/src/muad_console_platform/application/model_credential_service.py, apps/console-platform/backend/src/muad_console_platform/metrics.py, apps/console-platform/frontend/src/modules/model-management/ModelCredentialPanel.tsx, apps/console-platform/frontend/src/modules/model-management/CredentialFields.tsx, apps/console-platform/frontend/src/modules/model-management/services/modelCredentials.ts, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/console_platform/test_capacity_webchat_credential_api.py, tests/frontend/test_capacity_webchat_credential_ui.py, tests/console_auth/test_audit.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "credential-echo",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/console_platform/test_capacity_webchat_credential_api.py", "tests/frontend/test_capacity_webchat_credential_ui.py", "tests/console_auth/test_audit.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

复用既有 ADMIN `GET /api/v1/model-credentials/{credential_id}` 增加 `include_secret=true` 受控编辑读取（不新增专用编辑端点）：默认/列表仍只返回 `configured` 且无 `api_key`；仅 `include_secret=true` 按需返回当前 `api_key`，响应 `no-store`；除可选的“单次编辑回显事件”低基数指标外不新增审计结构，日志/审计/Snapshot 不落明文；前端编辑弹窗回显当前 Key，仅 dirty（实际修改）才提交 `api_key`，未改保持留空保留原值；更新原“编辑从空值开始”测试为分接口断言。

- **Invariants / Failure cases**: RULE-12/RULE-secret-001；越权/匿名拒绝且无 Key；保存失败不误清空原 Key；canary 日志/审计无明文。
- **Verification**: API 鉴权矩阵（匿名 401/非 ADMIN 403/ADMIN 编辑/列表）、`no-store`、日志与 `config_audit_log` canary、前端回显/dirty/留空/关闭清空；场景 S-26/E-18。
- **Non-goals / Compatibility**: 不改变凭据表/审计结构；不新增路由以外的业务页面；需按 `secret/harness-secret` Spec Delta 记录受控例外。

### Checklist

- [x] 后端受控编辑读取出口与鉴权/no-store/canary/低基数事件指标测试
- [x] 前端编辑回显与仅修改提交、更新旧断言
- [x] Spec Delta 应用检查与场景 S-26/E-18 验证/留档

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "secret/harness-secret",
    "ref": "RULE-secret-001",
    "before": "密钥明文存于各 Owner 表（模型 `control.model_credential.api_key`、Bot `secret`、MCP `auth_secret`、用户/共享凭据 `credential_json`；平台侧只有历史休眠列 `project_platform.auth_secret`，不得读写），跨表以主键引用，不再使用 `secret_ref`/SecretProvider；**平台 Owner 密钥**不得进入日志、`config_audit_log`、Snapshot、LLM Prompt 或 API 响应（对外以 `*_configured` 表达）；Console 凭据编辑弹窗的**按需回显**是下文列出的受控例外，只允许那一条显式路径回明文；**Skill 自带业务配置/密钥不在此禁令范围**，允许随 Skill 包、草稿、`SKILL_DATA_DIR` 上传、保存、读取、执行，平台文件链路不因业务密钥拒绝或强制脱敏；平台全局日志/事件/导出仍按既有 `muad_logging.redaction` 脱敏。",
    "rule": "密钥明文存于各 Owner 表（模型 `control.model_credential.api_key`、Bot `secret`、MCP `auth_secret`、用户/共享凭据 `credential_json`；平台侧只有历史休眠列 `project_platform.auth_secret`，不得读写），跨表以主键引用，不再使用 `secret_ref`/SecretProvider；**平台 Owner 密钥**不得进入日志、`config_audit_log`、Snapshot、LLM Prompt 或 API 响应（对外以 `*_configured` 表达）；仅允许以下受控明文例外：内部 bot 快照（仅带 `X-Internal-Service` 的内部调用可见，匿名/越权必须 403）、`POST /internal/runtime/resolve-definition` 内部门控解析响应（`require_service_identity` 门控，调用方 Worker/Runtime 必须发 `X-Internal-Service`，与 API-08/09 并列）、Console 平台用户凭据编辑弹窗的按需回显（`GET /api/v1/project-platforms/{platform_id}/users/{user_id}/credential?include_secret=true`，ADMIN 组 + 登录租户 + 响应 `no-store`，默认读取/列表/保存/审计仍不回明文）、以及模型凭据 ADMIN 编辑回显（既有 `GET /api/v1/model-credentials/{credential_id}?include_secret=true`，ADMIN 组 + 登录租户 + 响应 `no-store`，列表/默认读取仍只返回 `configured`/`*_configured`，审计/日志不落明文）；Conventions 中旧的『唯一受控例外』『第三条』『第四条』标签口径以本条完整例外清单为准；第三方响应回传前的 Cookie 值擦除按 RULE-003 执行；日志/审计/Snapshot 在全部路径均不得落明文；**Skill 自带业务配置/密钥不在此禁令范围**，允许随 Skill 包、草稿、`SKILL_DATA_DIR` 上传、保存、读取、执行，平台文件链路不因业务密钥拒绝或强制脱敏；平台全局日志/事件/导出仍按既有 `muad_logging.redaction` 脱敏。",
    "evidence": "agent-run-effectiveness.backend.design.md §3.3.10/§3.6；A13；S-26/E-18"
  }
]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:12:37.251Z] started tests=4f7e6150d902

### Verification

- 尚未执行

---
- 2026-12-23T16:15:05.999Z PASS commands=1/1 executed=1 deduped=0 elapsed=16602ms tests=4f7e6150d902 head=077531200c4f dirty=1
  - credential-echo PASS exit=0
## TASK-006: A09 共享附件读取/文档抽取/归档与依赖统一

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.2、3.3.2、3.4.1–3.4.3、3.7、3.4.5、3.4.6
- **Scenarios**: S-05, S-25, E-05, B-01, E-26
- **Spec-Refs**: arch/harness-arch, artifact/harness-skill, test/harness-test, logging/harness-log, worker/harness-worker
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/**, packages/agent-tools/src/muad_agent_tools/ports.py, packages/agent-tools/pyproject.toml, packages/agent-core/src/muad_agent_core/tools/attachments.py, packages/agent-core/src/muad_agent_core/tools/__init__.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/archive_reader.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/member_paths.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/archive_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_import.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-runtime/pyproject.toml, apps/agent-worker/pyproject.toml, uv.lock, tests/agent_core/test_shared_attachment_tools.py, tests/test_attachment_contract.py, tests/agent_runtime/test_attachment_tools.py, tests/agent_runtime/test_archive_tools.py, tests/agent_runtime/test_draft_import.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_worker/test_attachment_resolver.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/final_media.py, tests/agent_runtime/test_artifact_read_scope.py, tests/agent_runtime/test_media_compat.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "attachment-shared",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_core/test_shared_attachment_tools.py", "tests/test_attachment_contract.py", "tests/agent_runtime/test_attachment_tools.py", "tests/agent_runtime/test_archive_tools.py", "tests/agent_runtime/test_draft_import.py", "tests/agent_worker/test_scheduled_v2_agentic_adapter.py", "tests/architecture/test_agent_tools_boundaries.py", "tests/agent_worker/test_attachment_resolver.py", "tests/agent_runtime/test_artifact_read_scope.py", "tests/agent_runtime/test_media_compat.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

将 Runtime/Worker 两套 `read_attachment`/`view_image` 与文档抽取、归档读取、成员路径、文本窗口/常量/按实例缓存迁入 `packages/agent-tools/src/muad_agent_tools/shared/`；`AttachmentPort` 仅承担存储/归属/字节读取；解析库（pypdf/python-docx/openpyxl/python-pptx）只在共享包 pyproject 声明，从 Runtime pyproject 删除重复依赖，Worker 经共享包传递获得；解析库函数内延迟 import；解析走共享包进程级专用有界线程池（固定常量、不新增配置），响应取消/截止/租约，迟到结果不写缓存不返回；通过宿主注入的指标回调在 Runtime/Worker catalog 记录解析排队/耗时/失败/等待数低基数指标（共享包不直接依赖宿主 metrics）；Runtime `search_attachment` 共用抽取/缓存 helper；删除 agent-core/Runtime 重复实现，更新所有 import/测试与架构边界测试。

- **Invariants / Failure cases**: RULE-04；schema/owner scope/跨租户 404、分页/cursor、图片误读引导、`externalizable_result=false`/注册顺序保持；两宿主抽取/限额/错误码/文案一致；解析不占默认线程池、并发不突破常量、取消不返回迟到结果、实例缓存隔离；不 import app/DB/HTTP；顶层不得 import 解析库。
- **Verification**: 双宿主契约矩阵（文本/图片/PDF/DOCX/XLSX/PPTX/压缩包/损坏/加密/限额/错误码/cursor/owner scope）、专用执行器与默认线程池隔离/并发上限、解析排队/耗时/失败/等待指标、import/架构边界测试、`uv.lock` 与镜像/启动基线记录；场景 S-05/S-25/E-05/B-01。
- **Non-goals / Compatibility**: 不迁 `list_attachments`/`search_attachment`/`read_workspace_file`/`write_artifact`/`append_artifact`/`deliver_artifact` 工具本身；不做转发/双写/兼容层；不新增平台配置。

**联合整改 · R03 文档读取前限流**

双宿主核属、查缓存后在延迟 loader 前取得共享解析许可，排队仅持元数据。分列读取、排队、解析耗时与卡死数量。

- **Invariants / Failure cases**: 排队取消零读取，读取失败归还许可。解析超时后由真实完成回调释放，迟到结果禁止缓存。持续全卡死时快速失败并告警。
- **Verification**: 双宿主压入超容量文档并注入取消、异常和卡死。检查 loader 次数、RSS、文本与心跳延迟，验证实例重启恢复。

### Checklist

- [x] 共享附件/抽取/归档/路径 helper 迁入并删除重复实现
- [x] 依赖单一来源、函数内延迟 import、专用有界解析执行器与 Worker/Runtime 装配完成
- [x] 双宿主契约/并发取消/架构测试/解析指标与场景 S-05/S-25/E-05/B-01 通过

- [x] 联合整改 · 排队零读取，真实解析完成才释放容量

- [x] 复审 3cc7ea45 · 共享文件解析、错误映射和有界分段读取。两宿主先核属再传入存储路径解析函数，图片提示和文档缓存命中跳过路径解析。

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:15:06.175Z] started tests=2e2611d15bce
- [2026-12-25T09:04:46.803Z] reopen: 联合整改2026-12-25
- [2026-12-25T09:56:18.245Z] reopen: 联合整改2026-12-25
- [2026-12-25T13:14:22.444Z] reopen: 复审3cc7ea45：双宿主附件装配复用、消除重复读取与类型错误

### Verification

- 2026-12-25 联合整改 · 双宿主共用读取前许可，取消排队零读取，线程实际完成回收许可。首次回归发现取消后的卡死计数归零事件，已分别断言状态与计数。RSS、心跳及实例重启留 V01。

- 尚未执行

---
- 2026-12-23T16:26:40.186Z PASS commands=1/1 executed=1 deduped=0 elapsed=84700ms tests=2e2611d15bce head=077531200c4f dirty=1
  - attachment-shared PASS exit=0
- 2026-12-25T09:06:57.854Z FAIL commands=0/1 executed=1 deduped=0 elapsed=84895ms tests=48f3ac475cbc head=077531200c4f dirty=1 tests-changed
  - attachment-shared FAIL exit=1
- 2026-12-25T09:08:49.220Z PASS commands=1/1 executed=1 deduped=0 elapsed=87319ms tests=48f3ac475cbc head=077531200c4f dirty=1 tests-changed
  - attachment-shared PASS exit=0
- 2026-12-25T09:59:47.261Z PASS commands=1/1 executed=1 deduped=0 elapsed=88103ms tests=48f3ac475cbc head=077531200c4f dirty=1 tests-changed
  - attachment-shared PASS exit=0
- 2026-12-25T13:18:42.100Z PASS commands=1/1 executed=1 deduped=0 elapsed=98099ms tests=84d2dcdec639 head=3cc7ea459d5d dirty=1 tests-changed
  - attachment-shared PASS exit=0
## TASK-007: A10 内容读取默认分页按字节预算主导

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.3、3.7
- **Scenarios**: S-06, E-06
- **Spec-Refs**: artifact/harness-skill, test/harness-test
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/skill_resources.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, tests/agent_core/test_skill_context_window.py, tests/agent_runtime/test_skill_tools.py, tests/agent_runtime/test_draft_tools.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "pagination",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_core/test_skill_context_window.py", "tests/agent_runtime/test_skill_tools.py", "tests/agent_runtime/test_draft_tools.py", "tests/agent_worker/test_scheduled_v2_agentic_adapter.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

默认分页由 `RESOURCE_PAGE_BYTES` 字节上限主导：`read_skill_resource`/`skill_draft read`/Worker 同名工具默认 `limit_lines=MAX_RESOURCE_PAGE_LINES`，超过字节预算仍按页续读；显式 `limit_lines`、既有字段（content/next_offset_line/truncated/total_lines/size/revision/read_hint）、空页/超长行/二进制/revision 边界保持不变；同步清理旧默认常量引用/测试，不留兼容参数。

- **Invariants / Failure cases**: RULE-05；不扩大 24KiB 字节上限/不取消有界读取；大文件可续读无重漏/死循环；E2 轻压力不高于分页前基线且 E2c 收益保持。
- **Verification**: 281 行中等文件单页、超长行/空页/越界 offset/二进制/目录/revision 变化测试；A/B 记录工具数/tokens；场景 S-06/E-06。
- **Non-goals / Compatibility**: 不改 schema/字段名；不改变 `RESOURCE_PAGE_BYTES`/行上限；不引入流式协议变更。

### Checklist

- [x] 默认页策略与共享 helper 双宿主一致
- [x] 边界矩阵与真实模型 A/B 回归/留档
- [x] 场景 S-06/E-06 验证

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:26:48.072Z] started tests=c3cb56837a51

### Verification

- 尚未执行

---
- 2026-12-23T16:29:40.658Z PASS commands=1/1 executed=1 deduped=0 elapsed=63795ms tests=c3cb56837a51 head=077531200c4f dirty=1
  - pagination PASS exit=0
## TASK-008: I01/I02 输出登记分段观测与默认流式双检

- **Status**: done
- **Depends**: TASK-018
- **Source**: agent-run-effectiveness.backend.design.md#3.3.4、3.4.3、3.7.2/3.7.3、3.4.5、3.4.6
- **Scenarios**: S-08, S-09, E-08, S-18, S-27, E-23
- **Spec-Refs**: artifact/harness-skill, persistence/harness-data, logging/harness-log, test/harness-test, time/harness-time, snapshot/harness-snapshot
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/task_artifacts.py, apps/agent-runtime/src/muad_agent_runtime/api/artifacts.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-worker/src/muad_agent_worker/worker/skill_outputs.py, apps/agent-worker/src/muad_agent_worker/metrics.py, packages/agent-core/src/muad_agent_core/skill/contracts.py, packages/artifact-store/src/muad_artifact_store/immutable.py, tests/agent_runtime/test_output_artifacts.py, tests/agent_runtime/test_output_registration_performance.py, tests/agent_runtime/test_artifact_output_registration.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py, tests/agent_core/test_sandboxed_skill_executor.py, apps/agent-runtime/src/muad_agent_runtime/application/local_skill_supervisor.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/local_skill_wait.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tool_results.py, tests/agent_runtime/test_local_skill_wait.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "output-baseline",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_output_artifacts.py", "tests/agent_runtime/test_output_registration_performance.py", "tests/agent_runtime/test_artifact_output_registration.py", "tests/agent_runtime/test_scheduled_v2_task_artifacts.py", "tests/agent_core/test_sandboxed_skill_executor.py", "tests/agent_runtime/test_local_skill_wait.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在现有输出登记边界埋低基数分段指标（collect/trust/precheck/stage/publish/commit、实际哈希字节/逻辑读/缓存命中/暂存与发布字节），覆盖 Runtime `OutputArtifactWriter` 与 Worker Task 产物登记路径（runtime `task_artifacts` + worker `skill_outputs`），Runtime/Worker 各自 catalog 暴露；I02 默认保持 1 MiB 流式双检与无整文件内存，记录双哈希字节/耗时及限制，不提前 staging、不信旧 checksum、不改 Worker 产物协议；方案 A 仅保留隔离 spike 记录不入主路径。

- **Invariants / Failure cases**: RULE-06；内容一致/收集后改写/篡改/截断/symlink/配额拒绝语义不变；无新增表/逐调用 DB 往返；16 MiB 基线可复现（2.0× 哈希）。
- **Verification**: 指标字节/耗时断言语义、篡改/失败清理/重复命中回归；基线记录 S-08/S-09/E-08；方案门禁说明。
- **Non-goals / Compatibility**: 不实现单遍 collect/staging、不改 Worker HTTP 契约、不新增配置。

**联合整改 · R02 登记与执行权原子校验**

文件双检与暂存移出事务，复用 writer 短事务按 Conversation→Run→必要 continuation→operation→产物加锁。核实租户、调用、等待、取消、期限、owner、epoch 和锁后 PG 租约。

- **Invariants / Failure cases**: 保留 trust。登记和结果回执未知按身份核实，已提交复用，明确未提交才清理无引用文件。合并重复读取，成功跳过 aborted audit。
- **Verification**: 在暂存、发布、登记后及结果提交注入失约、崩溃和丢回执。断言拒绝越权、共享引用安全、结果审计各一次，记录 SQL、锁和连接占用。

### Checklist

- [x] 分段指标与哈希字节/缓存统计可观测
- [x] 默认流式双检/失败清理/篡改拒绝回归通过
- [x] S-08/S-09/E-08 基线与场景留档

- [x] 联合整改 · 失约写入被拒绝，提交未知可核实，成功收尾 SQL 减少

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:29:40.829Z] started tests=8c5d574c2314
- [2026-12-25T08:48:19.892Z] reopen: 联合整改2026-12-25
- [2026-12-25T13:33:45.319Z] reopen: 复审3cc7ea45：登记复用归属并收拢流式暂存和取消清理

### Verification

- 尚未执行

---
- 2026-12-23T16:31:42.118Z PASS commands=1/1 executed=1 deduped=0 elapsed=37601ms tests=8c5d574c2314 head=077531200c4f dirty=1
  - output-baseline PASS exit=0
- 2026-12-25T08:50:45.006Z PASS commands=1/1 executed=1 deduped=0 elapsed=74840ms tests=5bfb4ab4cdae head=077531200c4f dirty=1 tests-changed
  - output-baseline PASS exit=0
- 2026-12-25T13:39:24.736Z PASS commands=1/1 executed=1 deduped=0 elapsed=96892ms tests=5bfb4ab4cdae head=3cc7ea459d5d dirty=1 tests-changed
  - output-baseline PASS exit=0
## TASK-009: I05/I06 离线发布与 append 有界流式化

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.4、3.4.3、3.7.2
- **Scenarios**: S-10, S-11, E-09
- **Spec-Refs**: artifact/harness-skill, test/harness-test
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/path_safety.py, packages/agent-core/src/muad_agent_core/skill/sandboxed.py, packages/artifact-store/src/muad_artifact_store/nfs.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, tests/agent_core/test_sandboxed_skill_executor.py, tests/agent_core/test_skill_output_path.py, tests/agent_runtime/test_output_artifacts.py, tests/agent_runtime/test_artifact_output_registration.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "stream-io",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_core/test_sandboxed_skill_executor.py", "tests/agent_core/test_skill_output_path.py", "tests/agent_runtime/test_output_artifacts.py", "tests/agent_runtime/test_artifact_output_registration.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在 `muad_skill_sdk.path_safety` 新增有界流式 helper（同目录临时文件、逐块读写、fsync、os.replace、nofollow、失败清理）；`_publish_offline` 改用它避免 `read_bytes()` 整文件；`NfsArtifactStore`/`_prepare_append_row` 改为流式合并旧文件+追加内容并单遍 sha256，不构造大 `existing+content`；保留现有 pinned 连接/会话锁覆盖 append 暂存（明确例外，测锁等待），CAS/旧版下载/失败清理/错误语义不变；正式 Python/Review 路径不增复制。

- **Invariants / Failure cases**: RULE-07；内存峰值有界；缺失/越界/symlink/配额/取消/失败清理语义保持；旧版本字节不可变；重试/并发输家不丢数据；无额外 DB 往返。
- **Verification**: 16 MiB 峰值/内容/错误/取消/symlink 测试；append 版本/CAS/旧版/并发/锁占用测量；场景 S-10/S-11/E-09。
- **Non-goals / Compatibility**: 不改对外文件内容/版本/错误码；不默认改两阶段锁、不增加 DB 往返；不将内存 bytes 输入记为流式收益。

### Checklist

- [x] 流式 helper 与离线发布接入、内存有界测试
- [x] append 流式合并/校验/失败清理/CAS 与锁等待测量
- [x] S-10/S-11/E-09 验证/留档

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:31:42.285Z] started tests=fc75fb58564b

### Verification

- 尚未执行

---
- 2026-12-23T16:33:20.081Z PASS commands=1/1 executed=1 deduped=0 elapsed=19806ms tests=fc75fb58564b head=077531200c4f dirty=1
  - stream-io PASS exit=0
## TASK-010: I03/I04/I07 输出复制、并发与共享存储基线评估

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.4、3.7.2
- **Scenarios**: S-12, S-13
- **Spec-Refs**: artifact/harness-skill, logging/harness-log, test/harness-test
- **Paths**: scripts/capacity/**, tests/capacity/test_long_io_skill_measurements.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "measurements",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/capacity/test_long_io_skill_measurements.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

建立可复跑测量：I03 对比现有 1 MiB 分块 vs 可用 sendfile/copy_file_range 的净收益/校验语义/跨卷；I04 测多 Run/Worker/慢盘/大小文件混合的并发复制、线程等待、连接池、尾延迟与取消，决定是否需要受限调度；I07 量化共享单树扫描/租约/TTL/凭据可见性边界。仅产出基线、门禁与结论；未证明净收益不改复制路径，未实测争抢不新增限流；如有后续改动另立任务并写回设计。

- **Invariants / Failure cases**: 不改变现有行为/默认并发/配置；测量不改生产路径；结果记录边界，不以本地数字冒充目标 NFS。
- **Verification**: 测量脚本/测试输出含样本、P50/P95、CPU/内存/哈希字节/锁状态；决策记录；场景 S-12/S-13。
- **Non-goals / Compatibility**: 不迁移存储/TTL/共享策略/凭据隔离；不新增固定 Skill/输出并发上限。

### Checklist

- [x] I03/I04/I07 测量脚本与断言测试可复跑
- [x] 基线报告/决策结论留档，阈值门禁明确
- [x] S-12/S-13 验证/留档

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:33:20.247Z] started tests=c0a1b30ff7ca
- [2026-12-25T13:25:38.952Z] reopen: 复审3cc7ea45：隔离复制探针临时文件并保留真实失败证据

### Verification

- 尚未执行

---
- 2026-12-23T16:37:41.928Z PASS commands=1/1 executed=1 deduped=0 elapsed=6706ms tests=c0a1b30ff7ca head=077531200c4f dirty=1
  - measurements PASS exit=0
- 2026-12-25T13:27:55.979Z PASS commands=1/1 executed=1 deduped=0 elapsed=8337ms tests=c0a1b30ff7ca head=3cc7ea459d5d dirty=1
  - measurements PASS exit=0
## TASK-011: C01 Creator 主流程与模板失败信封对齐

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.6、3.7.1
- **Scenarios**: S-14, E-10
- **Spec-Refs**: artifact/harness-skill, secret/harness-secret, test/harness-test
- **Paths**: skills/self-skill-creator/**, skills/_templates/business-skill-python/**, tests/skills/test_self_skill_execute_contract.py, tests/skills/test_creator_contract_examples.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "creator-contract",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/skills/test_self_skill_execute_contract.py", "tests/skills/test_creator_contract_examples.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

统一 `self-skill-creator` 主流程/参考/自检清单与业务模板：真实失败最后一条 stderr JSON 为 `{"ok":false,"error":{"code":非空,"message":安全,"retryable":布尔}}` 并非零退出；明确 argv 长选项/stdin/必填/布尔/CLI 解析失败；大结果有界摘要+附件、必要交付失败不得报已交付、共享状态原子替换/并发版本检查；保持业务配置/密钥不被平台按凭据拒绝（secret 规范）。

- **Invariants / Failure cases**: RULE-08；成功/有效空结果/待选择/真实失败可区分；不执行生产包/不复制生产凭据；示例与模板/解析器一致。
- **Verification**: 新测试解析模板/文档示例并用共享信封解析断言 code/message/retryable；既有 `test_self_skill_execute_contract.py` 回归；场景 S-14/E-10。
- **Non-goals / Compatibility**: 不批量改存量业务包；不改导入/平台凭据策略。

### Checklist

- [x] Creator 主流程/参考/自检清单/模板对齐错误信封与调用契约
- [x] 示例解析测试与既有契约回归通过
- [x] S-14/E-10 验证/留档

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:37:45.308Z] started tests=9fad5cae82bd

### Verification

- 尚未执行

---
- 2026-12-23T16:41:03.408Z PASS commands=1/1 executed=1 deduped=0 elapsed=9829ms tests=9fad5cae82bd head=077531200c4f dirty=1
  - creator-contract PASS exit=0
## TASK-012: C02 Review 规则与检查器（SS-R009 修正/SS-R015–R020）

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.6、3.7.1、3.4.5、3.4.6
- **Scenarios**: S-15, E-11, S-16, B-07
- **Spec-Refs**: artifact/harness-skill, secret/harness-secret, test/harness-test
- **Paths**: skills/self-skill-review/**, tests/skills/self_skill_review/test_check.py, tests/skills/test_creator_contract_examples.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "review-checker",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/skills/self_skill_review/test_check.py", "tests/skills/test_creator_contract_examples.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

更新 `SKILL.md`、`references/rules.md`、`scripts/check.py` 与测试：修正 SS-R009 正例为带 error 对象的失败信封；按设计冻结表实现 SS-R015（error 可证明缺码/格式非法，委托/动态仅提示复核）、SS-R016（error 入口与声明通道/长选项/必填矛盾，缺契约沿 SS-R004）、SS-R017–SS-R020（warning：大结果双输出/共享状态覆盖/体积告警/跨目录重复搬运）；每条发现给 file/line/原因/修复动作；确定性错误阻断、启发式不误反；存量包只读盘点不批量阻断；不绕过无进展保护。

- **Invariants / Failure cases**: RULE-08；正例不误报、反例可定位、相同输入稳定；合法包装/动态生成/纯知识包/临时原子写不误拦；退出码 0/1/2 语义不变。
- **Verification**: `test_check.py` 正反例矩阵、相同输入指纹稳定、严重级别/规则号断言；场景 S-15/E-11。
- **Non-goals / Compatibility**: 不执行目标代码、不自动改写包、不影响导入硬上限；规则编号/表在本 TASK 冻结。

**联合整改 · R12 静态检查准确性**

SS-R016 收集全部别名，动态名称、required 和 action 分别标未知，仍报告可证矛盾。修正 required 行号，SS-R019 达告警线即提示。

- **Invariants / Failure cases**: 静态分析禁止执行入口。保留硬上限、合法包装和纯知识包语义。
- **Verification**: 覆盖动态循环、别名顺序、真位置参数、布尔开关、混合矛盾和 UTF-8 告警线前后各一字节及等值。

### Checklist

- [x] 规则表/SKILL/rules.md 与 check.py 实现一致
- [x] 正反例/误报边界/稳定性测试通过
- [x] S-15/E-11 验证/留档

- [x] 联合整改 · 静态矛盾可检出，动态包装与告警边界判定准确

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:41:07.238Z] started tests=0c32e9da3807
- [2026-12-25T09:12:59.836Z] reopen: 联合整改2026-12-25

### Verification

- 2026-12-25 联合整改 · 49 项通过，含动态名称、别名顺序、动态 action/required、混合静态矛盾及 UTF-8 字节边界。

- 尚未执行

---
- 2026-12-23T16:48:32.144Z PASS commands=1/1 executed=1 deduped=0 elapsed=20706ms tests=0c32e9da3807 head=077531200c4f dirty=1
  - review-checker PASS exit=0
- 2026-12-25T09:13:33.762Z PASS commands=1/1 executed=1 deduped=0 elapsed=33541ms tests=7b3d5809eabf head=077531200c4f dirty=1 tests-changed
  - review-checker PASS exit=0
## TASK-013: C03 Creator/Review/导入/Runtime/Worker 契约一致

- **Status**: done
- **Depends**: TASK-003, TASK-011, TASK-012
- **Source**: agent-run-effectiveness.backend.design.md#3.3.6、3.7.1
- **Scenarios**: S-16
- **Spec-Refs**: artifact/harness-skill, arch/harness-arch, test/harness-test
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_validator.py, packages/agent-core/src/muad_agent_core/tools/outcome.py, packages/agent-core/src/muad_agent_core/failures.py, packages/agent-core/src/muad_agent_core/skill/result_profiles.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, skills/uat-fail-retryable/SKILL.md, skills/uat-fail-retryable/scripts/run.py, skills/uat-self-correct/scripts/run.py, tests/console_skill/test_import_api.py, tests/console_skill/test_javascript_package.py, tests/skills/test_self_skill_execute_contract.py, tests/skills/test_uat_fail_retryable.py, tests/skills/test_uat_self_correct.py, tests/agent_core/test_skill_executor.py, tests/agent_core/test_failure_hints.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_runtime/test_skill_failure_envelope_contract.py, tests/agent_worker/test_agentic_skill_argv.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "contract-parity",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/console_skill/test_import_api.py", "tests/skills/test_self_skill_execute_contract.py", "tests/agent_core/test_skill_executor.py", "tests/agent_core/test_failure_hints.py", "tests/agent_worker/test_scheduled_v2_agentic_adapter.py", "tests/agent_worker/test_agentic_skill_argv.py", "tests/agent_runtime/test_skill_failure_envelope_contract.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

用同一组脱敏样例贯穿 Creator/模板/Review/Console 导入校验/隔离草稿执行/Runtime/Worker 结果判定；对齐 `invocation_contract`、可选 `result_contract`、通用失败信封、argparse 提前退出、嵌套异常、超时、截断、取消、受信 profile 例外，并验证 `failure_hint` 与通用错误码提示一致（有偏差才修改 `failures.py`）；仅修确有偏差处，无偏差处用契约测试锁定。

- **Invariants / Failure cases**: RULE-08；导入拒绝原因稳定可定位；失败信封/退出码/错误码/重试提示/附件状态/失败提示跨层一致；不执行生产包/不复制生产凭据。
- **Verification**: 同一脱敏样例矩阵断言各层结果一致；现有导入/结果与 failure_hint 测试回归；场景 S-16。
- **Non-goals / Compatibility**: 不执行生产包负例；不新增第二套契约；不保留旧宽松解析。UAT 夹具脚本/文档补齐 `ok=false` 以与通用失败信封一致，并清理 JavaScript 包契约测试的未使用 import。

### Checklist

- [x] 样例矩阵与跨层断言测试落地
- [x] 必要代码/文档偏差修复（无偏差处不动）
- [x] S-16 验证/留档

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T16:48:37.165Z] started tests=74a807f433b9
- [2026-12-25T10:04:22.544Z] reopen: 联合整改2026-12-25

### Verification

- 尚未执行

---
- 2026-12-23T16:59:55.546Z PASS commands=1/1 executed=1 deduped=0 elapsed=55813ms tests=74a807f433b9 head=077531200c4f dirty=1
  - contract-parity PASS exit=0
- 2026-12-25T10:06:11.787Z PASS commands=1/1 executed=1 deduped=0 elapsed=58645ms tests=f32696a18894 head=077531200c4f dirty=1 tests-changed
  - contract-parity PASS exit=0
## TASK-014: C04 两个系统 Skill 升版重建与回滚验证

- **Status**: done
- **Depends**: TASK-013, TASK-012
- **Source**: agent-run-effectiveness.backend.design.md#3.3.6、4.2、4.4、3.4.5、3.4.6
- **Scenarios**: S-17, E-12, S-15, S-16, B-07
- **Spec-Refs**: artifact/harness-skill, secret/harness-secret, test/harness-test
- **Paths**: skills/self-skill-creator/muad.skill.json, skills/self-skill-review/muad.skill.json, skills/self-skill-creator.zip, skills/self-skill-review.zip, tests/skills/test_self_skill_release_packages.py, tests/skills/test_self_skill_execute_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "release-packages",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/skills/test_self_skill_release_packages.py", "tests/skills/test_self_skill_execute_contract.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

原交付将 `self-skill-creator`、`self-skill-review` 分别从 0.1.7 升至 0.1.8；重建前保留 0.1.7 可回滚副本/记录摘要；用 `skills/package.sh self-skill-creator self-skill-review` 确定性重打包并校验 ZIP 清单/逐文件摘要/重复打包一致；验证导入、生效快照、新会话创建至提交闭环及旧版本切回；不重打 `self-skill-upload` 与业务包，不覆盖同版本不可变 artifact。

- **Invariants / Failure cases**: RULE-09；ZIP 与工作树一致且可复现；旧 0.1.7 可回滚；旧 Run 冻结；失败不发布半包。
- **Verification**: 新测试断言版本/文件清单/摘要确定性/未改其它 ZIP；人工/集成导入闭环与回滚场景 S-17/E-12。
- **Non-goals / Compatibility**: 不批量发布业务包；不修改 `self-skill-upload`；不做旧版本兼容覆盖。

**联合整改 · R12 系统包发布验证**

从当前 manifest 核实版本，遵循系统包升版流程确定性构建，验证源码与 ZIP 清单、摘要和导入后行为。

- **Invariants / Failure cases**: 先保存可回退版本，禁止覆盖不可变版本，失败切回已验包。旧 Run 按冻结版本执行。
- **Verification**: 重复构建对比摘要，以新会话验证自检与导入，演练回滚。历史版本号仅用于追溯。

### Checklist

- [x] 保留 0.1.7 回滚副本并更新两个 manifest 至 0.1.8
- [x] 重建两 ZIP、核对清单/摘要/确定性测试
- [x] 导入闭环与回滚验证（S-17/E-12）

- [x] 联合整改 · 发布包可复现，导入及回滚留证

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T17:00:00.837Z] started tests=17c4af5b5811
- [2026-12-25T09:13:44.402Z] reopen: 联合整改2026-12-25

### Verification

- 2026-12-25 联合整改 · 6 项通过。先保存两个 0.1.12 ZIP，按导入校验器验证 0.1.13 → 0.1.12 → 0.1.13。新包 SHA256 creator 25f2d35e41c194eeff8dee563ac9fdd919506206b5ed2b3288a37d3c30b6bf70，review 6910690ba0cf374972d63419dc3e436ae83ca60116563c5c78a50b28446f9135。真实环境版本切换留 V03。

- 尚未执行

---
- 2026-12-23T17:01:47.083Z PASS commands=1/1 executed=1 deduped=0 elapsed=7020ms tests=17c4af5b5811 head=077531200c4f dirty=1
  - release-packages PASS exit=0
- 2026-12-25T09:13:58.565Z PASS commands=1/1 executed=1 deduped=0 elapsed=7155ms tests=2cac9986dda0 head=077531200c4f dirty=1 tests-changed
  - release-packages PASS exit=0
## TASK-015: FEAT-16 Skill 缓存只读 pyc 预编译

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.7、3.7
- **Scenarios**: S-19, E-15
- **Spec-Refs**: artifact/harness-skill, arch/harness-arch, test/harness-test
- **Paths**: packages/artifact-store/src/muad_artifact_store/skill_cache.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-worker/src/muad_agent_worker/bootstrap/artifacts.py, apps/agent-worker/src/muad_agent_worker/metrics.py, tests/test_skill_artifact_cache.py, tests/agent_core/test_sandboxed_skill_executor.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "cache-precompile",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/test_skill_artifact_cache.py", "tests/agent_core/test_sandboxed_skill_executor.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在 `SkillArtifactCache._prepare` 解包后、写 `READY` 前对缓存副本 `.py` 只读预编译（`compileall.compile_file` 写副本 `__pycache__`）；不写只读挂载/Artifact Store、不执行代码；版本不匹配/损坏自动忽略或重建；预编译失败 warning+指标后回退原执行（`artifact-store` 不依赖服务 metrics：缓存接收可选预编译状态回调，Runtime/Worker 装配处分别在各自 catalog 记录 `skill_precompile_total{status}`）；不同 checksum 隔离；记录首次编译/重复启动 A/B 与启动 CPU/耗时。

- **Invariants / Failure cases**: RULE-04/安全保持；预编译失败不使主执行失败且可见；缓存不跨 checksum/租户；沙箱只读包不被写入。
- **Verification**: 单元测 pyc 生成/READY 顺序/版本不匹配/损坏降级/只读挂载；场景 S-19/E-15。
- **Non-goals / Compatibility**: 不做 warm runner（OQ-03）；不改变镜像/依赖；不新增配置。

### Checklist

- [x] 缓存准备预编译与降级/指标实现
- [x] 重复执行启动/首次成本 A/B 留档
- [x] S-19/E-15 验证

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T17:01:52.956Z] started tests=8ece0dce6244

### Verification

- 尚未执行

---
- 2026-12-23T17:04:49.968Z PASS commands=1/1 executed=1 deduped=0 elapsed=9223ms tests=8ece0dce6244 head=077531200c4f dirty=1
  - cache-precompile PASS exit=0
## TASK-016: FEAT-19 进程级 tick 批处理（取消探测/续租/Worker 心跳）

- **Status**: done
- **Depends**: TASK-019
- **Source**: agent-run-effectiveness.backend.design.md#3.3.8、3.4.3、3.7、3.4.5、3.4.6
- **Scenarios**: S-20, E-16, E-20
- **Spec-Refs**: arch/harness-arch, worker/harness-worker, logging/harness-log, test/harness-test, time/harness-time
- **Paths**: packages/common/**, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/metrics.py, tests/agent_runtime/test_capacity_cancel.py, tests/agent_runtime/test_process_tick_batcher.py, tests/agent_worker/test_task_heartbeat_folding.py, tests/agent_runtime/test_run_service.py, tests/agent_worker/test_worker_leases.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "batch-control",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_capacity_cancel.py", "tests/agent_runtime/test_process_tick_batcher.py", "tests/agent_worker/test_task_heartbeat_folding.py", "tests/agent_runtime/test_run_service.py", "tests/agent_worker/test_worker_leases.py", "tests/agent_runtime/test_capacity_webchat_runtime_slots.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

新增通用进程内 TickBatcher（无 IO，回调注入，内存活跃注册表 register/unregister，不按 tick 查 DB）供 Runtime/Worker 复用：取消 hint 批量 MGET 保持 250ms 感知 cadence，命中走现有 PG 权威批量核对；Run 续租批量按确定性锁序（tenant/id ORDER BY，不触 conversation 锁避免与 `lock_run_source` 成环）、逐行 owner/epoch/lease/deadline/PG 时钟 verdict 与失败隔离；Worker 心跳同样批量 cancel hint+续租/期限校验；记录每 tick Redis/PG 次数与低基数失败指标。

- **Invariants / Failure cases**: RULE-11；取消延迟/租约语义等价；单个失约/异常不连坐；Redis 故障走 PG fallback 不误判；事务时长受 chunk/时间预算；不新增活跃集合 DB 查询/不放宽安全窗口。
- **Verification**: 操作次数 O(N)→O(1/chunk)、250ms cadence、锁序/死锁、Redis 故障/旧 epoch/并发恢复/失败隔离测试；场景 S-20/E-16。
- **Non-goals / Compatibility**: 不改 Worker 容量配置；不改 PG 唯一权威；不为三处各造循环类；不引入新表/配置。

**联合整改 · R01 统一续租调度**

复用 TickBatcher，宿主注入 SQL 和结果解释。按租户、身份、owner、epoch 合并，入队、取批、重排均剔除已结束项。

- **Invariants / Failure cases**: 同键各自截止且只结算一次。批失败按剩余预算有限并发公平回退，健康结果立即交付，迟到回执无效。
- **Verification**: 模拟整批过期、同键异期限、取消、慢行与持续失败，断言队列清空和往返随批数增长。移除依赖方法身份的测试分支。

### Checklist

- [x] TickBatcher 与 Runtime/Worker 批处理接入
- [x] 锁序/失败隔离/Redis 故障/操作次数测试通过与压测
- [x] S-20/E-16 验证/留档

- [x] 联合整改 · 两宿主共用调度，过期队列清空且健康项及时返回

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T17:04:55.739Z] started tests=6b691acffa04
- [2026-12-25T08:31:45.994Z] reopen: 联合整改2026-12-25

### Verification

- 尚未执行

---
- 2026-12-23T17:18:37.972Z PASS commands=1/1 executed=1 deduped=0 elapsed=11669ms tests=6b691acffa04 head=077531200c4f dirty=1
  - batch-control PASS exit=0
- 2026-12-25T08:35:04.981Z PASS commands=1/1 executed=1 deduped=0 elapsed=94598ms tests=6eb8326ae531 head=077531200c4f dirty=1 tests-changed
  - batch-control PASS exit=0
## TASK-017: FEAT-15 基础：本地长等待持久所有权与结果事实

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.4.4、3.5、3.7.1、3.4.5、3.4.6、3.5.3
- **Scenarios**: B-02, E-25
- **Spec-Refs**: arch/harness-arch, persistence/harness-data, snapshot/harness-snapshot, test/harness-test, time/harness-time
- **Paths**: migrations/versions/**, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/async_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/**, tests/agent_runtime/test_local_skill_wait_foundation.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "local-wait-foundation",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_local_skill_wait_foundation.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

为长执行 Sync Skill 本地持久等待建立数据/所有权基础：新增 migration 给 `runtime.tool_operation` 加显式列 `operation_kind`（TASK/LOCAL_SKILL 默认 TASK）、`execution_owner`、`execution_epoch`、`execution_lease_until`、`result_event_id` 及索引/约束（历史行默认 TASK，无回填）；实现 owner/epoch/lease CAS 领取/fencing 校验与 canonical 工具完成事实的结果引用结构；不建设第二套等待框架，不把所有权放 JSON/task 身份，迁移幂等可回滚。

- **Invariants / Failure cases**: RULE-10/持久化规则；旧 task 操作/等待路径不变；旧 owner/epoch 提交被拒；迁移预检/回滚可执行；无数据回填。
- **Verification**: 迁移升级/回滚、CAS/fencing、旧行兼容、唯一约束测试；场景 B-02。
- **Non-goals / Compatibility**: 本 TASK 不接入 grace/detach/UI 等待（TASK-018）；不改 `ToolResultInbox` task 字段/约束；不复用 `LOCAL_EVENT`。

**联合整改 · R07 活跃索引迁移**

沿主干 0070 → 0071（审核）→ 0072（风险）→ 0073（本地等待）升级。迁移与 ORM 按 execution_lease_until、id 索引未软删且租约非空的 RUNNING LOCAL_SKILL。

- **Invariants / Failure cases**: 0073 直接创建最终索引。降至 0072 前须排空和预检。已部署旧本地 0071 的库须按物理结构核对，禁止直接套用主干版本号。
- **Verification**: 真实 PG 从空库及已部署库升降级，模拟中断重入。以大量终态行和实际绑定参数记录 EXPLAIN、索引大小和写入成本。

### Checklist

- [x] migration 与模型列/索引/约束/回滚
- [x] ownership CAS/fencing 与结果引用基础测试
- [x] 通过 Spec Delta 记录本地等待执行归属规则

- [x] 联合整改 · 升级、重试、回退及参数化执行计划有实测记录

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "arch/harness-arch",
    "rule": "本地长执行 Sync Skill 的持久等待必须复用既有 PG 唯一权威与可恢复等待协议：在 `ToolOperation` 使用显式物理 owner/epoch/lease/result 事实列与唯一调用约束（不得把所有权隐藏在 JSON 或复用 task 身份），启动/提交结果按 owner/epoch/lease fencing 与 Run 状态 CAS 校验，Pod 崩溃由 PG 时钟过期扫描判定未知/恢复，结果按同一 `tool_call_id` 的 canonical 工具完成事实重建为 TOOL 结果而非注入 USER 外部消息；短执行 Sync Skill 保持 inline 快路径，不新增等待/DB 写入。",
    "evidence": "agent-run-effectiveness.backend.design.md §3.4.4/§3.5.2/§3.7.2；FEAT-15 foundation"
  },
  {
    "id": "DELTA-002",
    "op": "update",
    "target": "persistence/harness-data",
    "ref": "RULE-001",
    "before": "共享执行基础设施必须使用显式 owner 联合与互斥归属约束；调用方携带服务身份，由资源所有者复核租户、操作者和 Agent，不能把提交结果的 Task 标识复用为 operation owner。Runtime 持有其容量、异步操作、结果收件箱及产物的写入权，Worker 经所有者内部 API 使用 Task 能力；跨 Owner 引用为逻辑身份，禁止直接写入其它 Owner 表。",
    "rule": "共享执行基础设施必须使用显式 owner 联合与互斥归属约束；调用方携带服务身份，由资源所有者复核租户、操作者和 Agent，不能把提交结果的 Task 标识复用为 operation owner。Runtime 持有其容量、异步操作、结果收件箱及产物的写入权，Worker 经所有者内部 API 使用 Task 能力；跨 Owner 引用为逻辑身份，禁止直接写入其它 Owner 表。本地长执行 Sync Skill 的等待操作在 `runtime.tool_operation` 上以显式物理列承载 `operation_kind/execution_owner/execution_epoch/execution_lease_until/result_event_id` 与过期扫描/唯一调用约束（不得将所有权隐藏于 JSON 或复用 task 身份），提交/恢复须校验 owner/epoch/lease fencing 与 Run 状态 CAS。",
    "evidence": "agent-run-effectiveness.backend.design.md §3.4.4/§3.5.2/§3.7.1；FEAT-15 foundation；OQ-04 定案"
  }
]
```

### Log

- [2026-12-23] created
- [2026-12-23T17:18:46.687Z] started tests=82645039d2c5
- [2026-12-25T08:35:10.414Z] reopen: 联合整改2026-12-25
- [2026-12-25T09:47:32.631Z] reopen: 联合整改2026-12-25
- [2026-12-25T09:57:10.068Z] reopen: 联合整改2026-12-25

### Verification

- 2026-12-25 联合整改 · 合入 main c24cb39b 后主干审核 0071、风险 0072 原样保留，本地等待移至 0073。Alembic 单 head 0073，TASK-017 隔离库 18 项通过，主干迁移和风险持久化复测 22 项通过。此前本地 0071 证据对应合并前结构。

- 2026-12-25 联合整改 · 按发布口径合并至 0071，Alembic 单 head。隔离 PG 升降级、排空保护、重复升级和活跃索引计划等 18 项通过。本地 dev 原为 0071，已单事务替换旧索引，提交后复核有效且就绪，操作记录前后均为 118 条。

- 尚未执行

---
- 2026-12-23T17:28:46.669Z PASS commands=1/1 executed=1 deduped=0 elapsed=15180ms tests=82645039d2c5 head=077531200c4f dirty=1
  - local-wait-foundation PASS exit=0
- 2026-12-25T08:36:28.507Z PASS commands=1/1 executed=1 deduped=0 elapsed=18090ms tests=82645039d2c5 head=077531200c4f dirty=1
  - local-wait-foundation PASS exit=0
- 2026-12-25T09:49:14.750Z PASS commands=1/1 executed=1 deduped=0 elapsed=18210ms tests=82645039d2c5 head=077531200c4f dirty=1
  - local-wait-foundation PASS exit=0
- 2026-12-25T09:58:18.486Z PASS commands=1/1 executed=1 deduped=0 elapsed=17588ms tests=82645039d2c5 head=077531200c4f dirty=1
  - local-wait-foundation PASS exit=0
## TASK-018: FEAT-15 长执行 Sync Skill 释放槽位并同轮续跑

- **Status**: done
- **Depends**: TASK-016, TASK-017
- **Source**: agent-run-effectiveness.backend.design.md#3.3.4、3.4.3–3.4.4、3.5.2、3.7、3.4.5、3.4.6
- **Scenarios**: S-18, S-27, E-13, E-14, B-02, S-20, S-24, E-21
- **Spec-Refs**: arch/harness-arch, persistence/harness-data, snapshot/harness-snapshot, worker/harness-worker, artifact/harness-skill, test/harness-test, time/harness-time
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/agent-runtime/src/muad_agent_runtime/application/local_skill_supervisor.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/**, apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, packages/common/src/muad_common/settings.py, .env.example, deploy/k8s/base/configmap.yaml, docs/configuration-inventory.csv, docs/configuration-inventory.md, tests/agent_runtime/test_local_skill_wait.py, tests/agent_runtime/test_runner_executor.py, tests/agent_runtime/test_capacity_cancel.py, tests/agent_core/test_sandboxed_skill_executor.py, tests/test_configuration_convergence.py, tests/test_configuration_inventory.py, packages/platform-sdk/src/muad_platform_sdk/egress_segment_supervisor.py, tests/sdk/test_egress_segment_supervisor.py, tests/sdk/test_configured_egress.py, packages/platform-sdk/src/muad_platform_sdk/configured_egress.py, packages/agent-core/src/muad_agent_core/agent/runner.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, tests/agent_core/adjudication/test_review_pending_synthesis.py, tests/agent_runtime/test_human_input_resolution_context.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "local-skill-wait",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_local_skill_wait.py", "tests/agent_runtime/test_runner_executor.py", "tests/agent_runtime/test_capacity_cancel.py", "tests/agent_core/test_sandboxed_skill_executor.py", "tests/sdk/test_egress_segment_supervisor.py", "tests/sdk/test_configured_egress.py", "tests/agent_core/adjudication/test_review_pending_synthesis.py", "tests/agent_runtime/test_command_review_resume_replay.py", "tests/agent_runtime/test_human_input_resolution_context.py"],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "config-contract",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/test_configuration_convergence.py", "tests/test_configuration_inventory.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

实现只对超过 inline grace 的长执行 Sync Skill 转持久等待：短 Sync 不写 ToolOperation/等待/DB；inline grace 阈值作为新增启动配置注册到 `SharedSettings`/`.env.example`/`deploy/k8s/base/configmap.yaml`/配置盘点（spec 不写死数值，不新增免登记硬编码常量）；超 grace 同进程不重启子进程，短事务持久化 operation/owner/epoch/lease/trust 事实并进入 WAITING_TOOL 释放 Run lease 与 ExecutionSupervisor 槽；LocalSkillSupervisor 自持有界解析/执行并回收；结果写同形 canonical `TOOL_CALL` 完成事实 + result_event_id，ContinuationPump/context_builder 按 tool_call_id 重建 TOOL 消息并同轮续跑；取消/超时跨 Pod 通过 FEAT-19 批探测杀进程组；崩溃租约过期判未知不重放；Pod 关闭同层清理无孤儿；输出信任跨 Pod 重新校验登记；记录本地长等待 state/退出原因低基数指标。

- **Invariants / Failure cases**: RULE-10/12/13；短 Sync 路径无新增 DB/事件；长等待不占槽、同一 Run/调用只消费一次、不重复副作用/产物；不注入 USER BACKGROUND_RESULT；丢失 ownership 旧执行拒写；取消/超时/崩溃不复活终态、无孤儿进程/临时目录；资源受既有 sandbox/RLIMIT/cgroup 限制，不新增固定 Skill 并发常量。
- **Verification**: 短 Sync 无新行/等待事件；长 Sync 转等待/CAS/fencing/canonical TOOL 重建/跨 Pod 取消/崩溃过期/关闭清理/trust 重校验/产物幂等/等待态指标测试；配置登记/收敛测试；真实 PG/Redis/多 Runtime 故障注入；场景 S-18/S-27/E-13/E-14/B-02。
- **Non-goals / Compatibility**: 不采用 Worker JOIN 路径/不复用 ToolResultInbox/不新建第二套任务框架；不改变正常 SYNC 语义/输出格式/工具契约；不改 Worker 容量配置。

**联合整改 · R06 失约停止与关闭**

成功领取或续租从请求起点计单调停止边界，取业务期限和租约安全余量较早者。复用进程组与出口停止流程，共享关闭截止点。

- **Invariants / Failure cases**: 探测失败不延长授权。父取消清理后传播，子取消单独结算。退出未确认则隔离 workspace、停止出口授权、移交回收并告警，未知副作用禁止重放。
- **Verification**: 注入 PG 中断与恢复、跨 Pod 取消、父子取消和忽略终止，核实进程树、关闭用时、无越权写入及退出后恰好释放一次。

### Checklist

- [x] 长等待与待审同轮先收口本地操作，再逐条审核，批准、拒绝与再挂起复用同一批次执行路径。
- [x] 连续续跑保留已外置结果引用。单行锁冲突仅重试受影响操作，保留原安全停止时限。

- [x] inline grace 快路径与长执行持久转等待实现
- [x] inline grace 配置登记 SharedSettings/.env.example/ConfigMap/配置盘点并通过收敛测试
- [x] ownership/fencing/租约续租/取消/崩溃扫描/关闭清理/trust 登记
- [x] canonical 工具结果重建同轮续跑与幂等测试
- [x] 长等待 state/退出原因低基数指标与测试
- [x] S-18/S-27/E-13/E-14/B-02 验证/留档

- [x] 联合整改 · 失约及时停止，关闭有界且未退出进程保持隔离

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T17:28:59.469Z] started tests=5db7188bd487
- [2026-12-25T08:36:36.680Z] reopen: 联合整改2026-12-25
- [2026-12-25T10:01:00.130Z] reopen: 联合整改2026-12-25
- [2026-12-25T10:06:50.686Z] reopen: 联合整改2026-12-25
- [2026-12-25T12:31:01.060Z] reopen: 复审3cc7ea45：审核与长等待同轮冲突、批准恢复、历史引用及续租隔离
- [2026-12-25T13:43:07.001Z] reopen: 复审3cc7ea45：合并同步执行路径与出站资源清理并联验
- [2026-12-25T13:48:04.959Z] reopen: 复审3cc7ea45：统一输入和审核挂起时的心跳交还与事务边界

### Verification

- 尚未执行

---
- 2026-12-23T18:19:39.203Z PASS commands=2/2 executed=2 deduped=0 elapsed=48349ms tests=5db7188bd487 head=077531200c4f dirty=1
  - local-skill-wait PASS exit=0
  - config-contract PASS exit=0
- 2026-12-25T08:39:04.427Z FAIL commands=1/2 executed=2 deduped=0 elapsed=79987ms tests=77bb93deee2f head=077531200c4f dirty=1 tests-changed
  - local-skill-wait PASS exit=0
  - config-contract FAIL exit=1
- 2026-12-25T08:41:14.975Z PASS commands=2/2 executed=2 deduped=0 elapsed=79202ms tests=77bb93deee2f head=077531200c4f dirty=1 tests-changed
  - local-skill-wait PASS exit=0
  - config-contract PASS exit=0
- 2026-12-25T10:02:47.069Z PASS commands=2/2 executed=2 deduped=0 elapsed=91346ms tests=77bb93deee2f head=077531200c4f dirty=1 tests-changed
  - local-skill-wait PASS exit=0
  - config-contract PASS exit=0
- 2026-12-25T10:09:46.497Z PASS commands=2/2 executed=2 deduped=0 elapsed=104533ms tests=77bb93deee2f head=077531200c4f dirty=1 tests-changed
  - local-skill-wait PASS exit=0
  - config-contract PASS exit=0
- 2026-12-25T12:41:46.208Z FAIL commands=1/2 executed=2 deduped=0 elapsed=114104ms tests=efb3237f7657 head=3cc7ea459d5d dirty=1 tests-changed
  - local-skill-wait PASS exit=0
  - config-contract FAIL exit=1
- 2026-12-25T12:43:52.445Z PASS commands=2/2 executed=2 deduped=0 elapsed=109873ms tests=efb3237f7657 head=3cc7ea459d5d dirty=1 tests-changed
  - local-skill-wait PASS exit=0
  - config-contract PASS exit=0
- 2026-12-25T13:46:09.092Z PASS commands=2/2 executed=2 deduped=0 elapsed=123503ms tests=efb3237f7657 head=3cc7ea459d5d dirty=1 tests-changed
  - local-skill-wait PASS exit=0
  - config-contract PASS exit=0
- 2026-12-25T13:51:46.944Z PASS commands=2/2 executed=2 deduped=0 elapsed=116912ms tests=efb3237f7657 head=3cc7ea459d5d dirty=1 tests-changed
  - local-skill-wait PASS exit=0
  - config-contract PASS exit=0
## TASK-019: FEAT-21 长程 IO 容量 harness、profile 与回归护栏

- **Status**: done
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.3.9、3.7.3、3.4.5、3.4.6、3.7.4
- **Scenarios**: S-21, B-03, E-27
- **Spec-Refs**: arch/harness-arch, logging/harness-log, test/harness-test, persistence/harness-data
- **Paths**: scripts/capacity/**, tests/capacity/**, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-worker/src/muad_agent_worker/metrics.py, tests/capacity/test_long_io_skill_measurements.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "capacity-harness",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/capacity/test_long_io_skill_profile.py", "tests/capacity/test_capacity_tooling.py", "tests/capacity/test_long_io_skill_measurements.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

建立可复跑 1C/2Gi 长 IO Skill 混合负载 harness/profile：真实 PG/Redis/Runtime/Worker + 受控 HTTP/磁盘大文件，N 阶梯、阶段指标（等待/启动/执行/收尾、输出登记字节/并发/排队/背压/回退、文档解析并发/排队/耗时、DB 池/Redis/事件循环 lag/CPU/RSS/admission/first-delta）；输出 JSON+报告（含依赖/启动 import 与镜像体积记录）；架构/回归检查阻断新增固定 Skill 并发上限/降低 executionConcurrency 默认值等“假优化”，锁定输出不整文件读入/不重复哈希（按 I02 默认）、沙箱隔离不退化等不变量；指标低基数脱敏。

- **Invariants / Failure cases**: RULE-12/NFR-PERF 保留；无 mock 业务路径；无高基数/敏感 label；本地/K8s profile 可区分。
- **Verification**: harness 运行输出字段完整、护栏测试拒绝反例；场景 S-21/B-03。
- **Non-goals / Compatibility**: 不改默认 executionConcurrency/Worker 容量；不新增部署单元/存储架构；不为通过指标牺牲功能。

**联合整改 · PERF 校正测量并留基线**

受控租户参数化批查预期 Run，分列采样开销。逐条关联 SSE 首增量与终态、工具业务结果、HTTP 传输、等待恢复和去重提交字节。

- **Invariants / Failure cases**: 缺行、重复、错租户、提前 EOF、工具失败及零产出均保留原始报告并非零退出，异常释放采样资源。
- **Verification**: 验证 CLI 退出码和批查询次数，用修正脚本固定 07753120 的环境、负载、空载噪声及原始样本。新增能力单列。

### Checklist

- [x] harness/profile/报告与指标采集落地
- [x] 回归护栏测试与低基数/脱敏检查
- [x] 本地基线运行记录与 S-21/B-03 验证

- [x] 联合整改 · 测量端识别所有失败样本，基线报告可复跑

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T18:19:41.934Z] started tests=b9ce77ac32be
- [2026-12-25T08:24:39.544Z] reopen: 联合整改2026-12-25
- [2026-12-25T13:21:25.594Z] reopen: 复审3cc7ea45：容量测量职责拆分与流式登记门禁
- [2026-12-25T13:46:57.329Z] reopen: 复审3cc7ea45：补齐容量工具的独立严格类型检查

### Verification

- 2026-12-25 联合整改 · 隔离工作树 07753120 用同版测量脚本、profile 与 delivery_harness。首次缺出口钩子，Skill 失败且零传输，脚本退出 1。按 dev.sh 安装后 uv run --all-packages python scripts/capacity/long_io_skill_profile.py --ladder 1,2 通过。/tmp/muad-base.json，N=1/2 产出 1048576/2097152 B，Skill P95 3854.695/3476.781 ms。目标 PG 和空载噪声对照待 V01。

- 尚未执行

---
- 2026-12-23T18:32:09.693Z PASS commands=1/1 executed=1 deduped=0 elapsed=10582ms tests=b9ce77ac32be head=077531200c4f dirty=1
  - capacity-harness PASS exit=0
- 2026-12-25T08:31:36.722Z PASS commands=1/1 executed=1 deduped=0 elapsed=13223ms tests=7528f2f38c66 head=077531200c4f dirty=1 tests-changed
  - capacity-harness PASS exit=0
- 2026-12-25T13:25:32.422Z PASS commands=1/1 executed=1 deduped=0 elapsed=14113ms tests=7528f2f38c66 head=3cc7ea459d5d dirty=1 tests-changed
  - capacity-harness PASS exit=0
- 2026-12-25T13:47:57.826Z PASS commands=1/1 executed=1 deduped=0 elapsed=15520ms tests=7528f2f38c66 head=3cc7ea459d5d dirty=1 tests-changed
  - capacity-harness PASS exit=0
## TASK-020: V01 目标环境 NFS/多节点容量与混合负载验证

- **Status**: in-progress
- **Depends**: TASK-006, TASK-010, TASK-019, TASK-001, TASK-003, TASK-014, TASK-028, TASK-032, TASK-034
- **Source**: agent-run-effectiveness.backend.design.md#4.1、4.2、5、3.4.5、3.4.6、3.7.4
- **Scenarios**: S-22, S-20, S-21, S-25, S-27, E-27
- **Spec-Refs**: arch/harness-arch, artifact/harness-skill, test/harness-test, persistence/harness-data
- **Paths**:
- **E2E**:
- **Skip-Tests**: true
- **Skip-Reason**: 需要目标 RWX PVC/NFS 多节点与真实混合负载环境，人工场景 S-22 留证，不能用本地模拟替代。

### Tests

```json
[]
```

### Description

在目标 RWX PVC/NFS 多节点执行跨 Pod 可见性、双卷吞吐/IOPS、尾延迟与八项基线、普通短 Run A/B；复核 A09 的 `uv.lock`、Runtime/Worker 镜像体积与启动/import 耗时以及文档解析并发/资源边界；记录 ITEM 所需容量画像与缺口 owner；节点本地盘/对象存储等仅评估不迁移；将结果回填 FEAT-21/设计验证记录。

- **Invariants / Failure cases**: 不使用本地数字冒充生产；失败/缺口明确 owner 与后续动作；不改共享存储策略。
- **Verification**: 人工场景 S-22 证据报告（目标环境、样本、P50/P95/IOPS/CPU/RSS）。
- **Non-goals / Compatibility**: 不迁移存储架构/不新增部署单元。

**联合整改 · PERF 目标环境对照**

以 TASK-019 同一测量端在目标多节点 NFS 交替重复 A/B，匹配各版库结构。覆盖短调用、JOIN、长 IO 混聊、集中完成、大附件、历史堆积和慢盘。

- **Invariants / Failure cases**: 隔离正常、Redis 与 PG 故障组。保留失败和空载噪声，按成功请求归一化 SQL、事务、缓存与实际读写、临时页、WAL，单列锁与连接等待。
- **Verification**: 记录原始报告、CPU、RSS、事件循环、Redis、NFS、吞吐、成功率及首增量和完成 P95/P99。单位 PG 总 I/O 明显下降，满足 SLO 且无重复退化。缺环境或样本保持开放。

### Checklist

- [x] 本地模拟：双卷吞吐/IOPS/尾延迟、跨 Pod 共享卷可见性与长 IO 混合 profile（非目标 NFS）
- [x] 本地模拟：混合负载/八项口径基线与流式短 Run 记录（非 1C/2Gi 目标 A/B）
- [x] A09 `uv.lock`/镜像体积/启动 import 与文档解析资源边界记录
- [x] S-22 本地模拟留档（目标环境 NFS/多节点验证仍待后续环境）

- [ ] 联合整改 · 目标环境 A/B 原始报告及 PG 分项达到验收条件

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T18:32:18.564Z] started tests=4f53cda18c2b
- [2026-12-25T09:14:35.929Z] reopen: 联合整改2026-12-25
- [2026-12-25T09:19:15.857Z] block: 长任务本地样本PG成本增加，缺目标多节点NFS及同口径性能通过证据
- [2026-12-25T09:38:24.807Z] started tests=4f53cda18c2b
- [2026-12-25T09:43:50.161Z] block: 本地 N=2 长任务 PG 开销仍高于 07753120，短任务延迟有波动，缺目标多节点 NFS 性能验收
- [2026-12-25T11:21:22.114Z] started tests=4f53cda18c2b
- [2026-12-25T11:32:52.315Z] block: 目标多节点 K8s/RWX PVC NFS 环境及基线 07753120/候选双部署缺失（仅单节点 OrbStack 与本地栈）；未执行目标 A/B 与容量验收。证据 evidence/task-020-021-webchat-2026-12-25/candidate-environment.json、environment-checks.txt
- [2026-12-25T14:09:43.181Z] started tests=4f53cda18c2b

### Verification

**2026-12-25 第二次优化复测。** 下表沿用前次的独立 PG 库、Redis、受控 HTTP、同一容量脚本和负载。代码差异摘要（同下方命令）为 `2a1eb3f494fe3cd75f670a24403580a9eabd4b4b8fcf7d1c1b989ba7c7e5d16d`。两轮长短交替，短任务延迟波动后各追加一轮。42 个 Run 全部成功，产物字节达标。原始样本见 `/tmp/muad-<样本>.json` 和 `/tmp/muad-<样本>-pg.json`。PG 统计条目淘汰窗口仅保留延迟。

|样本|N|调用|命中|读|脏|写|WAL B|事务|Skill P95 ms|聊天首增量 P95 ms|
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
|opt1|1|1982|4777|12|200|112|154078|532|3505.937|312.886|
|opt1|2|2736|6216|2|6|5|200625|685|3503.167|310.7|
|opt-short1|1|—|—|—|—|—|—|—|1092.923|380.517|
|opt-short1|2|2235|5228|0|1|1|168654|529|1396.596|435.179|
|opt2|1|—|—|—|—|—|—|—|3594.56|346.984|
|opt2|2|2740|6157|2|3|2|205252|560|3614.679|321.195|
|opt-short2|1|—|—|—|—|—|—|—|1273.939|437.854|
|opt-short2|2|2187|5151|0|2|2|168694|406|1122.999|322.364|
|opt-short3|1|1670|4387|12|189|106|137144|357|1045.902|363.162|
|opt-short3|2|2255|5317|0|2|2|172501|564|1033.847|304.644|
|opt3|1|1981|5045|15|204|133|155799|432|3518.754|364.052|
|opt3|2|2731|6100|2|5|4|200676|652|3525.519|317.191|

按 N=2 每阶四个成功 Run 计算前两轮均值，长任务每 Run 调用从 712 降至 684.5，命中从 1651.6 降至 1546.6，WAL 从 51643.3 降至 50734.6 B。对 07753120 的调用与 WAL 增幅仍为 12.3% 和 21.1%。短任务调用从 575.25 降至 552.75。长任务两轮 Skill P95 均值从 3522.4 增至 3558.9 ms，短任务从 1047.6 增至 1259.8 ms。短任务第一轮准入和执行 P95 分别为 156.6 和 898.7 ms，补跑总 P95 回落至 1033.8 ms。保留全部样本，无法确认延迟无回退。

语句归因来自独立的 N=2 诊断轮次。等待、恢复批量分配序号后，四个单独更新等待代次和水位的语句以及两个单独更新完成信任信息的语句消失。空收件箱与收尾检查点的查询数由真实 PG 断言及双宿主端口测试覆盖。新增长等待的操作记录、产物信任及恢复事件仍有持久化成本。目标多节点 NFS 验收仍开放。

**此前本地基线与首次候选。**


2026-12-25 本地隔离 A/B。基线 07753120 与当前工作区使用相同测量端、受控 HTTP 和独立 PG/Redis，每阶 N 个 Skill 加两个聊天。长任务等待 2.5 s，短任务 0.1 s。全部 56 个 Run 完成且每个 Skill 登记 1 MiB。长任务仅候选版进入本地等待。

按独立数据库的 dbid 只读采样 pg_stat_statements，窗口从负载前到业务核验前。调用含事务控制及后台语句。事务数来自 pg_stat_database，短窗口受刷新延迟影响。原始文件 `/tmp/muad-<样本>.json` 和同名前缀 `-pg.json`。测量时 `git diff HEAD -- apps packages migrations skills scripts` SHA256 为 88f07f675201436f51bf55049fac2aa33465e4ce721a24f89c8680200f66ce05，随后修正导入排序和换行。每轮先空载约 3 s，174–215 次调用、42–55 次命中。临时块均为零。首次短任务 N=1 双侧均出现统计淘汰，该项剔除并复跑。

|样本|N|Run|事务|调用|命中|读|脏|写|WAL B|调用/Run|命中/Run|Skill P95 ms|聊天首增量 P95 ms|
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
|candidate|1|3|428|2057|5021|13|203|114|157678|685.7|1673.7| 3504.884 | 356.862 |
|candidate|2|4|594|2885|6598|2|5|4|208676|721.2|1649.5| 3557.492 | 318.102 |
|base2|1|3|425|1884|4576|12|189|106|140198|628.0|1525.3| 3471.442 | 326.647 |
|base2|2|4|495|2500|5340|0|2|2|173540|625.0|1335.0| 3452.891 | 304.752 |
|candidate2|1|3|437|2052|4979|13|203|114|157668|684.0|1659.7| 3514.241 | 365.861 |
|candidate2|2|4|718|2811|6615|4|6|4|204470|702.8|1653.8| 3487.362 | 298.251 |
|base3|1|3|437|1901|4503|12|189|106|140193|633.7|1501.0| 3443.067 | 329.678 |
|base3|2|4|613|2376|5169|0|1|1|161517|594.0|1292.2| 3451.45 | 298.154 |
|short-candidate|2|4|553|2311|5284|0|2|2|169650|577.8|1321.0| 1076.523 | 302.219 |
|short-base|2|4|573|2328|5525|0|2|2|169746|582.0|1381.2| 1035.713 | 298.334 |
|short-candidate2|1|3|370|1745|4288|12|188|105|136457|581.7|1429.3| 1046.603 | 336.964 |
|short-candidate2|2|4|327|2291|5354|0|3|3|168653|572.8|1338.5| 1018.661 | 301.581 |
|short-base2|1|3|269|1744|4506|12|189|106|138825|581.3|1502.0| 1050.473 | 365.558 |
|short-base2|2|4|576|2276|5341|0|2|2|169556|569.0|1335.2| 1025.259 | 311.739 |

长任务 N=2 两轮调用合计从 4876 增至 5696，命中从 10509 增至 13213，WAL 从 335057 增至 413146 B。短任务复跑 N=1、2 合计命中下降约 2.1%，调用增加约 0.4%。长等待新增持久化及续跑成本需按 SQL 分解。小样本无法判定目标吞吐及尾延迟，性能门槛未通过。当前仅有 orbstack 单节点，缺目标多节点 NFS。


- 本地模拟（2026-12-24，用户确认）：`S-22` 本地隔离栈 ladder 1,2,4 全 COMPLETED；OrbStack K8s 双 NFS PV 吞吐/IOPS/尾延迟与跨 Pod 共享卷可见性通过；证据 `evidence/TASK-020-022-local-simulation-summary.json`、`S-22-local-*.json`。边界：非目标 NFS/多节点/1C·2Gi 容量结论，目标环境 V01 仍待后续环境复核。

**2026-12-25 目标环境验收执行尝试（blocked，未通过）。** 候选为 HEAD `3cc7ea45` 加未提交工作区差异（排除 `.code-flow`/`.data` 的 code diff SHA256 `84b6ca050bc20bd0c604ee94d953d58e369055f41ef66b7c9bf0550e41b9966c`）；本地 dev 五单元栈从该工作区启动，DB alembic head `0073`。已自主排查可用环境：`KUBECONFIG` 仅 `orbstack` 单节点且 `~/.kube/config` 也只有该 context，1 node、StorageClass `local-path`；`muad-acceptance` 命名空间的 `muad-artifacts-rwx`/`muad-workspaces-rwx` 是 2 天前的本地 userspace NFS PV，Runtime/Worker 镜像为 2 天前本地构建 `local/muad-suite:ar-final`（`sha256:661c620d…`）/`ar-current`（`sha256:ea7b1ed3…`），不是当前候选构建；无目标多节点 RWX PVC/NFS 集群、无基线 `07753120` 与候选的目标环境部署/双库对。因此本轮未执行目标环境 A/B、故障注入或 SQL/PG/Redis/NFS/镜像容量指标；按规则不以本地 OrbStack 单节点结果替代目标验收，任务保持 blocked（owner：环境/运维提供目标多节点集群、真实 RWX PVC/NFS、候选镜像 digest、基线镜像与隔离双库 Schema）。证据：`.data/acceptance/agent-run-effectiveness/evidence/task-020-021-webchat-2026-12-25/candidate-environment.json`、`environment-checks.txt`。

---
- 2026-12-23T18:32:31.323Z SKIPPED commands=0/0 executed=0 deduped=0 tests=4f53cda18c2b head=077531200c4f dirty=1 reason=需要目标 RWX PVC/NFS 多节点与真实混合负载环境，人工场景 S-22 留证，不能用本地模拟替代。
## TASK-021: V02 企微大附件交付边界复测

- **Status**: blocked
- **Depends**: TASK-006, TASK-009, TASK-035
- **Source**: agent-run-effectiveness.backend.design.md#4.1、4.2、5、3.4.5、3.4.6、3.4.7
- **Scenarios**: S-23, S-25, E-26, S-31, B-08, E-28
- **Spec-Refs**: im/harness-im, test/harness-test, artifact/harness-skill
- **Paths**:
- **E2E**:
- **Skip-Tests**: true
- **Skip-Reason**: 需要真实测试企微通道与大附件，人工场景 S-23 留证；未确认送达不算成功。

### Tests

```json
[]
```

### Description

按 V02 跟进 16 MiB 附件交付边界：核对渠道大小限制、网关/传输超时、回执、重试去重、最终下载哈希；真实企微输入与 Runtime API 分开留证；未确认送达标未知，不伪报成功。

- **Invariants / Failure cases**: 不伪报送达；不泄露凭据/正文；与 A09/I05 输出不互相替代。
- **Verification**: 人工场景 S-23 证据（回执、下载哈希、超时/重试记录）。
- **Non-goals / Compatibility**: 不修改默认超时配置除非需求确认；不重复既有修复为新缺陷。

**联合整改 · R03 企微交付复验**

真实企微复测大附件交付，记录渠道、原始字节、登记和实际可读结果。

- **Invariants / Failure cases**: 越界与读取失败须可定位，核实并发解析时消息交付与权限边界。
- **Verification**: 按 S-23 留存边界两侧的消息和下载证据，缺真实渠道保持开放。

### Checklist

- [x] 本地模拟：16MiB 企微出站/入站、三步上传、回执/哈希与重试去重（协议探针，非真实企微）
- [x] 边界未确认项记录 owner（真实企微 16MiB 平台 UNKNOWN 仍留档）
- [x] S-23 本地模拟留档（真实通道 16MiB 回执/下载哈希尚未确认）

- [ ] 联合整改 · 真实企微边界交付和权限证据齐备
- [ ] F-01 · TASK-035 完成后按 S-31 用三份不同的 16 MiB 文件分别与文字同发。逐次留存真实企微时间线、单 Run、附件校验值、读取标记与回复。按 B-08、E-28 记录边界和异常复测，注明受控注入的样本。

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T18:32:35.943Z] started tests=4f53cda18c2b
- [2026-12-25T09:19:15.924Z] reopen: 联合整改2026-12-25
- [2026-12-25T09:20:15.011Z] block: 缺真实测试企微通道及实际收件下载证据
- [2026-12-25T11:21:22.263Z] started tests=4f53cda18c2b
- [2026-12-25T11:32:52.369Z] block: webchat 端到端 16MiB 出/入站、下载哈希与多附件通过；真实企微内部提交 16MiB 出站 DELIVERED，但真实入站/客户端下载 SHA256 未验证且终态 DEGRADED/REPLY_REF_EXPIRED。证据 evidence/task-020-021-webchat-2026-12-25/acceptance-summary.json
- [2026-12-25T11:48:13.585Z] started tests=4f53cda18c2b
- [2026-12-25T12:09:30.035Z] block: 真实企微桌面端复测：16MiB/小文件出站、小文件入站与客户端下载哈希通过；发现 F-01：16MiB 文件与文字同次发送时文字先启动 Run，文件批到达被 RUN_BUSY 拒绝，附件未登记/读取；真实边界/重试去重/并发解析未复测。证据 evidence/task-020-021-webchat-2026-12-25/wecom-live-e2e-summary.json
- [2026-12-25T14:09:04.083Z] started tests=4f53cda18c2b
- [2026-12-25T15:18:19.078Z] block: F-01 在真实企微 3 份不同 16MiB 文件+文字同发场景 3/3 复现：text 批 members=1 先启动 Run，file push 晚 1.376-1.784s 后命中 RUN_BUSY，无 INBOUND_DOCUMENT/读取；出站16MiB、小文件同发、16MiB单发、多格式多附件、边界/ dedupe/权限/20文档并发自动化通过。报告 evidence/task-021-wecom-retest-20261225-223124/TASK-021-acceptance-report.md

### Verification

- 2026-12-25 联合整改 · 企微媒体及上传、产物登记与配置清单联合回归 72 项通过，SDK 触发 2 条弃用告警。缺真实测试企微目标、发送授权和下载回执。

- 本地模拟（2026-12-24，用户确认）：协议探针下 16MiB 企微出站 32 分片上传哈希一致/回执 0/DELIVERED/重试去重，16MiB 入站解密落库校验一致；证据 `evidence/S-23-local-simulation.json`。真实企微出站仍为 `UNKNOWN/DELIVERY_OUTCOME_UNKNOWN` 留档，真实通道 16MiB 回执/下载哈希仍待渠道环境确认。

**2026-12-25 浏览器 webchat 端到端与真实企微出站复测（部分通过，仍 blocked）。** 候选为 HEAD `3cc7ea45` 加未提交工作区差异（code diff SHA256 `84b6ca050bc20bd0c604ee94d953d58e369055f41ef66b7c9bf0550e41b9966c`）。通过 kimi-webbridge 控制真实 Console webchat（`session=agent-run-acceptance`，tab `394776575`，URL `http://localhost:5173/chat/2ebfbf9b-d7fd-46e9-be91-a867c4fb5494?conversation=7036dd2f-208b-4dce-a648-c5e139cd8eb0`）完成 4 个 Run，全部 `COMPLETED`：① `e2e-baseline-big-output` Run `ea437b31-b82d-4a49-a52c-89b7c10fbbe5` 生成 `OUTPUT` artifact `00328f00-9864-4d34-bd57-c5de39d5aae8`（16,777,216B，`sha256:341aacac661ccb210720bedaa9ead5d668fe5ea41a73532fc147c71e34040df1`），在 UI 点击附件下载按钮，真实客户端落盘大小与 SHA256 完全一致；② 上传 62B 文本附件 Run `fc166750-c35d-4f4b-b2ad-41853facc651`，`read_attachment` 完整读回 40 字符且落库 checksum `d33a3f6a…` 一致；③ 同时上传 2 个附件 Run `0630a656-d591-4299-849f-2258dc866390`（23B `MULTI-A-20261225` 与 24B CSV，artifact `7b6784e3…`/`09d3d0d4…`）均完整读回；④ 上传 16MiB 文本 Run `14334199-3ada-446b-8d4f-8ffba39b3fc4` 落库 16,777,216B、checksum `e6c907c2…` 与源一致，`read_attachment(limit=10)` 仅返回 `AAAAAAAAAA` 未读全文。证据：`.data/acceptance/agent-run-effectiveness/evidence/task-020-021-webchat-2026-12-25/acceptance-summary.json`、`downloaded-big-output.bin`、`webchat-*.png`。说明：Chrome 扩展未开启文件 URL 访问，上传通过在真实 composer file input 注入 File/DataTransfer + 点击真实发送按钮完成（未走系统文件选择器）。
真实企微侧以 Runtime 内部 `/v1/conversations` + `/v1/runs` 携带真实 WECOM 通道身份（entry `e149ef95…`、bot `aiblnVC…`、测试接收人 `XuWenBin`）提交 16MiB Run `9b31c026-238c-4844-a060-8d95d4e87b18`：artifact `f276885b-80b9-4f2b-a77c-c454a45daad1` 16,777,216B/同 checksum，`ARTIFACT` 投递 attempt=1 `DELIVERED`（11:30:13Z），`control.artifact_delivery_audit` `DELIVERED`，connector WebSocket `aibot_send_msg` ack；该提交非真实企微入站，终态消息投递为 `DEGRADED/REPLY_REF_EXPIRED`。未验证：真实企微客户端实际下载后的文件大小/SHA256（WeCom 桌面 UI 不可控、本地缓存无该 16MiB 文件）、真实企微入站 16MiB 及解密登记路径、真实渠道超限两侧/重试去重/并发解析/租户权限本轮复测。缺真实客户端下载哈希与真实入站回执，任务保持 blocked（owner：渠道/测试环境提供真实客户端收件下载核验与新鲜企微入站 reply ref；目标验收需在可交互企微客户端环境复测）。证据：同目录 `real-wecom-16m-internal-run.json`、`.log`、`acceptance-summary.json`。

**2026-12-25 20:00 真实企微桌面端复测补充（发现 F-01，仍 blocked）。** 通过 AppleScript/CoreGraphics 控制已登录企微桌面端「fluxion测试」BOT 会话：① 16MiB 出站：发送自然语言请求 Run `d6ca2f15-59ad-46ca-898b-6fe9f7ed29ac` `COMPLETED`，artifact `0b8fb808-43f4-4217-a9b1-15bdb4241d33` 16,777,216B/`sha256:341aacac…`，`ARTIFACT`+`TERMINAL` 均 `DELIVERED` attempt=1，UI 收到回复与文件卡；此前内部提交 Run `9b31c026…` 的同 checksum 文件卡点击下载后落入 WeCom 客户端缓存 `big-output.bin` 16,777,216B，SHA256 与源一致（live 消息为同内容缓存去重）。② 小文件出站：Run `5820fad5-f7d9-4b15-8570-37bec28156c8` `COMPLETED`，`live-small.txt` artifact `04323760…` 28B `sha256:e7a103ba…`，ARTIFACT+TERMINAL `DELIVERED`，客户端自动落盘哈希一致。③ 小文件入站：在企微 composer 附加 42B 文件并发送提示 Run `6744f9ca-fd2d-418c-93f6-072119883cf1` `COMPLETED`，`INBOUND_DOCUMENT` artifact `ca94a9ae…` 42B `sha256:f8477e1b…` 与源一致，`read_attachment`/`search_attachment` 返回含换行的完整内容，TERMINAL `DELIVERED`。④ **F-01（16MiB 入站+提示词同次发送失败）**：附加 16MiB `wecom-inbound-16m-20261225.txt`（`sha256:e6c907c2…`）并输入提示同次发送；WeCom 将文字与文件推送为两条独立 push（text msgid `9132c987…` 20:06:40.117，300ms quiet 后 20:06:40.436 `members=1` 成批并启动 Run `4988af61-94c5-4604-947e-8cf1885e3f2d`；file msgid `af896adb…` 20:06:41.395 才到达，20:06:45.218 下载 16MiB，20:06:45.529 成批提交时 Run 仍在运行，gateway 20:06:47.126 `inbound_dependency_error code=RUN_BUSY`，无 16MiB `INBOUND_DOCUMENT` 落库）。助手先回复“本条消息里没有检测到附件…”，客户端随后显示“已收到 1 个附件 / 上一条还在处理，这条暂未处理…”。对照 42B 入站文件 push 间隔 64ms、`members=2` 聚合成功，说明大文件上传延迟超过 `im.inbound_batch_quiet_ms` 后文字批先启动 Run，文件批命中单活跃 Run 的 `RUN_BUSY`；影响 16MiB 入站附件下载/解密/登记/读取验收不通过，建议评估批次窗口/同路由紧随媒体合并（详见 `wecom-live-e2e-summary.json` F-01）。验证期间另有本地 dev 并发代码编辑/临时脚本触发 reload 导致辅助 Run `bcbca5fc…` `RUN_SHUTDOWN`（非产品结论）。结论：出站与小文件入站/客户端哈希已验证，但 F-01 未修复且真实渠道边界/重试去重/并发解析未复测，TASK-021 仍 blocked。证据：同目录 `wecom-live-e2e-summary.json`、`wecom-live-*.json`、`wecom-inbound-attachment-e2e.json`、`wecom-inbound-16m-failure.json/.png`、`wecom-client-download-internal-run.json`。

**2026-12-25 23:15 真实企微专项复测（F-01 3/3 复现，FAIL，不满足关闭条件）。** 候选 HEAD `3cc7ea45` + 工作区未提交差异（测试期间 code diff SHA256 由 `0b8af817…` 变为 `42658a3a…`，另一会话修改 scheduling 文件；本会话未改业务代码）；DB Alembic `0073`，生效 `im.inbound_batch_quiet_ms=300`、`max_wait=5000`、`max_attachments=5`。完整报告与脱敏证据目录：`.data/acceptance/agent-run-effectiveness/evidence/task-021-wecom-retest-20261225-223124/`（`TASK-021-acceptance-report.md`、`environment.json`、各场景 JSON/截图/测试日志）。实机对照：A 小文件+文字 **PASS**（Run `cb36f862…`，text/file push 间隔 0.091s，批次 `members=2`，artifact `fc8b86fd…` 51B checksum 匹配，`read_attachment` 返回首行 `S23A_SMALL_EC84736E59CE`，TERMINAL `DELIVERED`）；B 16MiB 单发 **PASS**（Run `6bc72cd3…`，artifact `b2224d59…` 16,777,216B `sha256:12011019…` 匹配，自动读取首行标识 `S23_SOLO_2430FA7ACD66`，TERMINAL `DELIVERED`）；C1–C3 三份不同内容 16MiB 文件+文字同发 **FAIL（F-01 3/3 复现）**：file push 比 text 晚 1.784/1.376/1.716s，text 批均 `members=1` 先启动 Run `6b7a0ca0…`/`0d877153…`/`514fe2a5…`，file 下载完成后批次提交均触发 `inbound_dependency_error code=RUN_BUSY`，无 16MiB `INBOUND_DOCUMENT` 落库、无读取工具调用，Run 仅文字并回复“没有附件”。真实企微出站 16MiB **PASS（缓存限制注记）**：Run `6a0d595c…`，artifact `b5b72b21…` 16,777,216B `sha256:341aacac…`，`ARTIFACT`+`TERMINAL` 均 `DELIVERED` attempt=1，连接器 34 个上传请求（init+32×512KiB+finish）及 34 ack、`aibot_send_msg` 及 ack、审计 `DELIVERED`；当前消息卡右键“另存为…”文件大小/SHA256 与 artifact 一致（客户端同内容缓存去重，fresh-network 区分标 UNKNOWN）。真实企微多附件 **PASS**：TXT/DOCX/XLSX/PDF 4 文件+文字 Run `eb6a7bb9…`，5 条 push 762ms 内到齐、批次 `members=5`，4 个 `INBOUND_DOCUMENT` checksum 全匹配，`read_attachment`/`search_attachment` 返回标识与命中并在回复中报告，TERMINAL `DELIVERED`。自动化/协议回归：G1 85 + G2 12 + G3 86 + G4 11 + G5 8+4 + G6 66 = **272 passed**（边界面值、超限/最小、重试去重、权限隔离、心跳租约）；`automated-multiformat-e26.json` 多格式抽取/分页/损坏文件与 E-26 20 文档受控并发通过（峰值 2 workers、5 个排队取消零读取、事件循环最大延迟 11.45ms、超时/耗尽/恢复通过）。F-01 根因代码位置：`packages/im-core/src/muad_im_core/inbound_batch.py:88,319-350`、`packages/contracts/src/muad_contracts/platform_settings.py:199-206`、`apps/im-gateway/src/muad_im_gateway/application/inbound.py:1603-1610`、`apps/agent-runtime/src/muad_agent_runtime/application/run_service.py:2252/2256`；建议按报告 §4 评估有界合并/挂起修复并补 text→file 延迟 1.5–2s 的协议回归。真实客户端恰好 50MiB/>50MiB 未实际提交（记 BLOCKED，由协议/自动化覆盖）；22:53 外部停止 dev 服务导致 23:07 首次多附件测试无后端处理，23:12 `WITH_CONNECTOR=1 scripts/dev.sh` 重启后重跑通过（非产品缺陷，证据 `env-service-outage-multi-attempt.json`）。结论：除 F-01 外本轮可执行项均通过；F-01 为 P1 高（触发条件：企微同发送动作文字先到、文件 push 延迟 >300ms quiet 窗口；影响 16MiB 入站附件当轮未登记/读取，用户需重发），TASK-021 保持 blocked 待修复复测。

---
- 2026-12-23T18:32:36.063Z SKIPPED commands=0/0 executed=0 deduped=0 tests=4f53cda18c2b head=077531200c4f dirty=1 reason=需要真实测试企微通道与大附件，人工场景 S-23 留证；未确认送达不算成功。
## TASK-022: V03 发布/回滚与在途任务验证

- **Status**: blocked
- **Depends**: TASK-001, TASK-002, TASK-003, TASK-004, TASK-005, TASK-007, TASK-008, TASK-009, TASK-014, TASK-015, TASK-016, TASK-018, TASK-019, TASK-020, TASK-021, TASK-026, TASK-027, TASK-029, TASK-030, TASK-031
- **Source**: agent-run-effectiveness.backend.design.md#4.1、4.2、4.3、5、3.4.5、3.4.6、3.7.4
- **Scenarios**: S-24, S-17, E-12, E-21, E-23, E-25, E-27
- **Spec-Refs**: test/harness-test, arch/harness-arch, artifact/harness-skill, persistence/harness-data, time/harness-time
- **Paths**:
- **E2E**:
- **Skip-Tests**: true
- **Skip-Reason**: 需要最终候选版本、隔离 CI 分片与目标预发发布窗口，人工场景 S-24 留证；本地/CI 分片结果人工记录。

### Tests

```json
[]
```

### Description

最终候选版本重跑隔离 CI 分片与相关组件，记录单进程残留与分片差异；在目标预发执行在途任务排空、滚动发布、镜像/系统 Skill 回滚、共享数据核验；复测 S-12 同步抢占、关闭清理、事件落库与探测恢复，不重复认定既有修复为新缺陷；迁移与 0.1.8 系统包回滚记录。

- **Invariants / Failure cases**: 在途任务排空/回滚可验证；数据一致；既有修复不误报；失败有 owner。
- **Verification**: 人工场景 S-24 报告（分片/发布/回滚/复测证据）。
- **Non-goals / Compatibility**: 不在本 TASK 修新功能；不把未执行项标通过。

**联合整改 · PERF 联合发布验收**

用最终候选汇总每项复现与复测，复核发布包、目标容量及交付证据。核对旧信封业务包整改顺序，保持单一失败契约。

- **Invariants / Failure cases**: 核实各环境 head、在途排空、滚动发布、进程关闭、索引重试与回退。缺关键证据或可重复退化保持开放。
- **Verification**: 记录隔离分片与组件、真实预发回滚和共享数据核验，复查超长函数、脱敏与 Spec Delta。提交用户验收和代码审查。

### Checklist

- [x] 本地模拟：隔离 CI 分片与组件回归记录（分片差异已记录）
- [x] 本地模拟：K8s NFS 滚动升级/迁移 0071/降级 0070/旧镜像回滚与共享数据核验
- [x] S-24 本地模拟留档（目标预发发布窗口未执行；发现旧镜像需先降级 schema）

- [ ] 联合整改 · 最终候选分片、排空、发布回退和共享数据复核通过

### Spec Delta

```json
[]
```

### Log

- [2026-12-23] created
- [2026-12-23T18:32:35.843Z] started tests=4f53cda18c2b
- [2026-12-25T09:20:15.076Z] reopen: 联合整改2026-12-25
- [2026-12-25T09:22:41.603Z] block: TASK-020与021未通过，缺目标预发发布及在途回滚证据

### Verification

- 2026-12-25 联合整改 · 本地补测系统包指导、缓存、0072 升降级及本地 Skill 共 62 项通过。收尾修复导入和换行，重新生成配置清单，清单、容量及共享附件 36 项通过。关键模块 Ruff 与 git diff --check 通过。仍有超过 50 行的函数，包括 _run_step 和 _prepare。缺本轮隔离全量分片、真实预发发布窗口、在途版本回滚和用户验收。

- 本地模拟（2026-12-24，用户确认）：本地 K8s 迁移 0071、四单元滚动升级新镜像、pre-drained 回滚与共享数据核验通过；隔离分片与组件回归通过（合并运行遇到既有 `no current event loop` 跨套件污染，按分片全绿）；证据 `evidence/TASK-020-022-local-simulation-summary.json`、`S-24-*.json/.log`。发现旧镜像回滚需先 downgrade schema，滚动期间未排空 ASYNC Task 会记 `TASK_RESULT_UNVERIFIED`；目标预发发布窗口仍待后续。
- 2026-12-23T18:32:35.985Z SKIPPED commands=0/0 executed=0 deduped=0 tests=4f53cda18c2b head=077531200c4f dirty=1 reason=需要最终候选版本、隔离 CI 分片与目标预发发布窗口，人工场景 S-24 留证；本地/CI 分片结果人工记录。


## TASK-023: R-01 长执行 Skill 完成提交不确定性保护与产物补偿加固

- **Status**: done
- **Depends**: TASK-017, TASK-018, TASK-008
- **Source**: agent-run-effectiveness.review.md / 全量复审 R-01；agent-run-effectiveness.backend.design.md#3.4.5、3.4.6
- **Scenarios**: S-12, S-18, S-27, S-29, B-05, E-24
- **Spec-Refs**: artifact/harness-skill, test/harness-test, persistence/harness-data, snapshot/harness-snapshot
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/local_skill_supervisor.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/local_skill_wait.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, tests/agent_runtime/test_local_skill_wait.py, tests/agent_runtime/test_artifact_output_registration.py, packages/agent-core/src/muad_agent_core/agent/runner.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tool_results.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/materialization.py, tests/agent_core/test_runner.py, tests/agent_runtime/test_artifact_results.py, tests/agent_runtime/test_runner_executor.py, packages/agent-core/src/muad_agent_core/agent/continuation.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/event_port.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, tests/agent_runtime/test_skill_output_boundary.py, tests/agent_runtime/test_context_protection.py, tests/agent_runtime/test_output_registration_performance.py

### Tests

```json
[
  {
    "id": "local-skill-commit-uncertainty",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_local_skill_wait.py", "tests/agent_runtime/test_artifact_output_registration.py", "tests/agent_core/test_runner.py", "tests/agent_runtime/test_artifact_results.py", "tests/agent_runtime/test_runner_executor.py", "tests/agent_runtime/test_tool_result_history.py", "tests/agent_runtime/test_execution_audit.py", "tests/agent_runtime/test_clock_and_checkpoint_folding.py", "tests/agent_runtime/test_tool_result_materialization.py", "tests/agent_runtime/test_run_events.py", "tests/agent_core/test_scheduled_v2_kernel_ports.py", "tests/agent_worker/test_scheduled_v2_agentic_adapter.py", "tests/agent_runtime/test_tool_wait_state_machine.py", "tests/agent_runtime/test_async_background_semantics.py", "tests/agent_runtime/test_context_protection.py", "tests/agent_runtime/test_skill_output_boundary.py", "tests/agent_runtime/test_output_registration_performance.py", "tests/agent_runtime/test_output_artifacts.py", "tests/agent_runtime/test_media_compat.py", "tests/agent_runtime/test_attachment_tools.py"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

修复长执行 Sync Skill 提交 ACK 丢失/取消并发/失约路径的破坏性补偿：新事务锁定并核实 operation/result_event_id/完成事实；已提交保留全部 OUTPUT、TOOL_RESULT 与 trust 引用产物；无法确认时保留文件并告警、不执行 fallback 覆盖；只有明确未提交且无引用时才删除。

- **Invariants / Failure cases**: ACK 丢失不丢用户产物；取消与提交并发不误删；未知结果可见告警并由恢复流程核实；引用保护覆盖 canonical payload、tool_operation trust 与审计/产物元数据 JSON。
- **Verification**: 单产物/多产物/外置工具结果 ACK 丢失、UNKNOWN 保留、取消并发与 JSON 引用保护回归。
- **Non-goals / Compatibility**: 不改变既有 canonical 事件格式与恢复协议。

**联合整改 · R05 整轮正文与引用恢复**

即时回合沿用 finish_round。混合回合领取者按 assistant 声明、Run 和 call_id 归组，在历史装配前按冻结预算用 select_round_persists 和 prepare_round 批量处理。

- **Invariants / Failure cases**: 按来源完成事件 ID 批查并核实 TOOL_RESULT，跳过已消费和已外置正文。事务外准备，锁后复核 epoch 和水位。失败整批回退，保留原文及有效引用，告警计量。失约禁止提交。
- **Verification**: 覆盖预览与外置阈值前后、乱序、跨 Pod 重领、快照覆盖及第二项失败。检查真实模型请求的中段、顺序、跟随消息和引用唯一性，历史仅预览时显式标省略。

### Checklist

- [x] 提交不确定性核实与保留/删除矩阵实现
- [x] 引用保护扩展与故障注入测试补充

- [x] 联合整改 · 模型请求正文完整，重领无重复外置，失败整批回退

- [x] 复审 3cc7ea45 · 文件发布后按数据库时钟复核期限，空输出免预写，补偿批量核对引用并按租户、Run、产物 ID 清缓存，分次批准的结果按差集外置。

### Spec Delta

```json
[]
```

### Log

- [2026-12-24] created
- [2026-12-24T13:32:06.029Z] started tests=4936ccf7fbaf
- [2026-12-25T08:50:52.492Z] reopen: 联合整改2026-12-25
- [2026-12-25T09:32:16.184Z] reopen: 联合整改2026-12-25
- [2026-12-25T09:35:23.420Z] reopen: 联合整改2026-12-25
- [2026-12-25T12:43:58.714Z] reopen: 复审3cc7ea45：登记前租约复核、空输出免预写、补偿引用批查与缓存精确失效

### Verification

- 2026-12-25 联合整改 · 双宿主收尾去重 · 298 项通过。新增结果进入下一轮时只保存已消费水位，正常收尾由 try_wait 同事务保存检查点；覆盖模型回合、Worker 与 Runtime JOIN/DETACH。

- 2026-12-25 联合整改 · 性能复测 · 212 项通过。空收件箱用单条查询验证快照和所有权。完整 Skill 由 Run 快照持有，本地操作保留版本、摘要和不可变标识，完整请求仍参与输入哈希。

- 尚未执行
- 2026-12-24T13:32:48.710Z PASS commands=1/1 executed=1 deduped=0 elapsed=42483ms tests=4936ccf7fbaf head=077531200c4f dirty=1
  - local-skill-commit-uncertainty PASS exit=0
- 2026-12-25T08:56:18.668Z FAIL commands=0/1 executed=1 deduped=0 elapsed=86213ms tests=018b4bc14578 head=077531200c4f dirty=1 tests-changed
  - local-skill-commit-uncertainty FAIL exit=1
- 2026-12-25T08:58:27.085Z PASS commands=1/1 executed=1 deduped=0 elapsed=82944ms tests=018b4bc14578 head=077531200c4f dirty=1 tests-changed
  - local-skill-commit-uncertainty PASS exit=0
- 2026-12-25T09:34:17.392Z PASS commands=1/1 executed=1 deduped=0 elapsed=91147ms tests=52d1c937e7f3 head=077531200c4f dirty=1 tests-changed
  - local-skill-commit-uncertainty PASS exit=0
- 2026-12-25T09:38:02.584Z PASS commands=1/1 executed=1 deduped=0 elapsed=123503ms tests=dc95cf88c30f head=077531200c4f dirty=1 tests-changed
  - local-skill-commit-uncertainty PASS exit=0
- 2026-12-25T12:58:10.456Z PASS commands=1/1 executed=1 deduped=0 elapsed=197307ms tests=fb0eba26c5a5 head=3cc7ea459d5d dirty=1 tests-changed
  - local-skill-commit-uncertainty PASS exit=0
## TASK-024: R-02/R-03/R-06 批处理续租隔离、Tick 探测节拍与 Worker 失约回归

- **Status**: done
- **Depends**: TASK-016
- **Source**: agent-run-effectiveness.review.md / 全量复审 R-02/R-03/R-06；agent-run-effectiveness.backend.design.md#3.4.5、3.4.6
- **Scenarios**: S-12, B-04
- **Spec-Refs**: worker/harness-worker, arch/harness-arch, test/harness-test, persistence/harness-data
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, packages/common/src/muad_common/tick_batcher.py, tests/agent_runtime/test_process_tick_batcher.py, tests/agent_worker/test_task_heartbeat_folding.py, tests/agent_worker/test_capacity_webchat_retry_safety.py, tests/agent_worker/test_worker_leases.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py, tests/agent_runtime/test_local_skill_wait.py, tests/agent_worker/test_task_cancel.py

### Tests

```json
[
  {
    "id": "batch-renewal-tick-isolation",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_process_tick_batcher.py", "tests/agent_worker/test_task_heartbeat_folding.py", "tests/agent_worker/test_capacity_webchat_retry_safety.py", "tests/agent_worker/test_worker_leases.py", "tests/agent_runtime/test_local_skill_wait.py", "tests/agent_worker/test_task_cancel.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

批量续租失败降级改为有界并发逐项回退，独立单项超时，未获执行机会的请求进入后续公平调度；TickBatcher 注册/注销只更新内存集合，取消探测按条目到期频率执行，续租唤醒不重复探测；移除 Worker 按 `_renew_lease` 是否被替换选择路径的分支并修复失约回归测试。

- **Invariants / Failure cases**: 单个慢行不阻塞健康行；整批预算与并发上限保留；失约非幂等任务不重做、终态 TASK_RESULT_UNVERIFIED、子进程停止；错峰注册不产生 O(N^2) 查询放大。
- **Verification**: Runtime/Worker 慢行+健康行隔离、deferred 公平调度、错峰注册/续租唤醒节拍、Worker 失约集成回归。
- **Non-goals / Compatibility**: 不新增持久 token 队列或平台配置；不降低既有租约权威判定。

**联合整改 · R09 后台配额隔离**

在 _capacity 原查询限定租户、Run、活跃 TASK，复用现有配额与拒绝语义。

- **Invariants / Failure cases**: 本地等待和终态行不占后台配额。并发申请按原锁序裁决，禁止额外逐行读取。
- **Verification**: 混合不同租户、Run、类型和状态，实测额度临界及并发争抢，核对配额拒绝和 SQL 次数。

### Checklist

- [x] Runtime/Worker 并发逐项回退与公平重排
- [x] TickBatcher/探测器节拍修正
- [x] Worker 失约测试改走真实批处理路径

- [x] 联合整改 · 后台配额仅统计本租户本 Run 的活跃 TASK

### Spec Delta

```json
[]
```

### Log

- [2026-12-24] created
- [2026-12-24T13:32:54.292Z] started tests=faacf3fe07f0
- [2026-12-25T08:41:20.221Z] reopen: 联合整改2026-12-25

### Verification

- 尚未执行
- 2026-12-24T13:33:48.062Z PASS commands=1/1 executed=1 deduped=0 elapsed=53599ms tests=faacf3fe07f0 head=077531200c4f dirty=1
  - batch-renewal-tick-isolation PASS exit=0
- 2026-12-25T08:43:36.024Z PASS commands=1/1 executed=1 deduped=0 elapsed=103793ms tests=9a9e718952e7 head=077531200c4f dirty=1 tests-changed
  - batch-renewal-tick-isolation PASS exit=0
## TASK-025: R-04/R-05 Review 降级误报与草稿 revision 契约对齐

- **Status**: done
- **Depends**: TASK-002, TASK-012, TASK-013, TASK-014
- **Source**: agent-run-effectiveness.review.md / 全量复审 R-04/R-05
- **Scenarios**: S-16, S-01, S-02
- **Spec-Refs**: artifact/harness-skill, test/harness-test
- **Paths**: skills/self-skill-review/scripts/check.py, skills/self-skill-review/references/rules.md, skills/self-skill-creator/SKILL.md, apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, tests/skills/self_skill_review/test_check.py, tests/agent_runtime/test_draft_tools.py, tests/skills/test_creator_contract_examples.py

### Tests

```json
[
  {
    "id": "review-degradation-draft-contract",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/skills/self_skill_review/test_check.py", "tests/agent_runtime/test_draft_tools.py", "tests/skills/test_creator_contract_examples.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

修正 Review 将未终止业务降级路径普通 stderr 诊断误判为失败：普通诊断不报错，可证明失败信封与终止失败路径继续严格检查，动态不确定只给 warning；同步规则文档。对齐草稿工具模型描述、schema 说明与 Creator 操作示例：write/delete/import/submit 在 draft_id 寻址时必须带 expected_revision，key 寻址可解析当前 revision，保留 CAS 与行为契约测试。

- **Invariants / Failure cases**: 生产降级 Skill 不再被误报；真实缺信封仍 error；模型可见描述与实际参数约束一致；CAS 保护不变。
- **Verification**: 业务降级/状态分支/动态不确定测试、描述/实际调用矩阵测试、生产样例只读复核。
- **Non-goals / Compatibility**: 不放松失败信封要求；不修改 draft CAS 语义。

### Checklist

- [x] Review 降级分类与规则文档更新
- [x] 草稿描述/schema/Creator 示例与契约测试更新

### Spec Delta

```json
[]
```

### Log

- [2026-12-24] created
- [2026-12-24T13:33:51.743Z] started tests=3005571c98a8

### Verification

- 尚未执行
- 2026-12-24T13:34:40.479Z PASS commands=1/1 executed=1 deduped=0 elapsed=48559ms tests=3005571c98a8 head=077531200c4f dirty=1
  - review-degradation-draft-contract PASS exit=0
## TASK-026: R-07 发布包可复现性、配置清单与最终回归

- **Status**: done
- **Depends**: TASK-001, TASK-008, TASK-012, TASK-013, TASK-014, TASK-015, TASK-016, TASK-023, TASK-024, TASK-025
- **Source**: agent-run-effectiveness.review.md / 全量复审 R-07
- **Scenarios**: S-24
- **Spec-Refs**: test/harness-test
- **Paths**: tests/skills/test_self_skill_release_packages.py, tests/skills/fixtures/self_skill_release/**, docs/configuration-inventory.csv, docs/configuration-inventory.md, scripts/regen_config_inventory.py, tests/test_configuration_inventory.py

### Tests

```json
[
  {
    "id": "release-package-config-inventory",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/test_configuration_inventory.py", "tests/skills/test_self_skill_release_packages.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

解除发布包测试对本地 Git 忽略 ZIP 文件的依赖：当前 0.1.8 从源码确定性构建验证，0.1.7 回滚资产固定为受版本控制测试夹具；重新生成配置盘点 CSV 并同步文档计数，确保配置盘点测试与仅跟踪文件环境通过。

- **Invariants / Failure cases**: CI 无本地 skills/*.zip 也能通过发布包测试；回滚 0.1.7 仍可验证；配置清单与源码 AST 一致。
- **Verification**: 配置盘点测试、发布包可复现/回滚测试、仅跟踪文件环境复核。
- **Non-goals / Compatibility**: 不提交 `.gitignore` 忽略的四个 skills ZIP；不重打业务/上传包。

### Checklist

- [x] 发布包测试改源码构建与受控回滚夹具
- [x] 配置盘点重生成并更新文档

### Spec Delta

```json
[]
```

### Log

- [2026-12-24] created
- [2026-12-24T13:34:50.977Z] started tests=3aadb1a2a082

### Verification

- 尚未执行
- 2026-12-24T13:35:02.946Z PASS commands=1/1 executed=1 deduped=0 elapsed=11797ms tests=3aadb1a2a082 head=077531200c4f dirty=1
  - release-package-config-inventory PASS exit=0


## TASK-027: 续租结果即时交付、外层心跳预算协调与真实调用链回归

- **Status**: done
- **Depends**: TASK-024
- **Source**: agent-run-effectiveness.review.md / TASK-023～026 复审 P1-01
- **Scenarios**: S-12
- **Spec-Refs**: worker/harness-worker, arch/harness-arch, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, docs/configuration-inventory.csv, docs/configuration-inventory.md, tests/agent_runtime/test_process_tick_batcher.py, tests/agent_runtime/test_run_service.py, tests/agent_worker/test_task_heartbeat_folding.py, tests/test_configuration_inventory.py

### Tests

```json
[
  {
    "id": "renew-delivery-deadline",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_process_tick_batcher.py", "tests/agent_runtime/test_run_service.py", "tests/agent_worker/test_task_heartbeat_folding.py", "tests/test_configuration_inventory.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

修复续租批处理把健康结果延迟到整批结束才交付的问题：单项 fallback 完成即设置其 future；外层心跳剩余 deadline 传入 coordinator/批次与逐项回退；批量查询按 deadline 预留回退预算；Runtime/Worker 同步保持失约安全期限，并补真实 `_renew_lease_round` 调用链和配置盘点同步回归。

- **Invariants / Failure cases**: 健康项不因慢兄弟被误判 exhausted；外层截止时间早到即停；批量查询不耗尽全部回退时间；不放宽租约安全期限。
- **Verification**: Runtime 真实 `_renew_lease_round` 慢/健康并发、批量查询超时预留回退、Worker retry batch 健康优先及完整相关回归。
- **Non-goals / Compatibility**: 不新增持久队列或改变失约判定；不降低外层心跳预算。

### Checklist

- [x] Runtime/Worker 单项结果即时交付与 deadline 透传
- [x] 批量查询为回退预留时间并同步配置盘点
- [x] 真实心跳调用链回归

### Spec Delta

```json
[]
```

### Log

- [2026-12-24] created
- [2026-12-24T15:55:51.091Z] started tests=2e17cbe457e5

### Verification

- 尚未执行
- 2026-12-24T15:56:47.676Z PASS commands=1/1 executed=1 deduped=0 elapsed=56410ms tests=2e17cbe457e5 head=077531200c4f dirty=1
  - renew-delivery-deadline PASS exit=0
## TASK-028: Runtime/Worker 取消探测周期时间基准修正

- **Status**: done
- **Depends**: TASK-024
- **Source**: agent-run-effectiveness.review.md / TASK-023～026 复审 P2-01；agent-run-effectiveness.backend.design.md#3.4.5、3.4.6
- **Scenarios**: S-12, S-20, B-04
- **Spec-Refs**: worker/harness-worker, arch/harness-arch, test/harness-test, time/harness-time
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, tests/agent_runtime/test_process_tick_batcher.py, tests/agent_worker/test_task_heartbeat_folding.py, tests/agent_worker/test_task_cancel.py, tests/agent_worker/test_worker_leases.py, packages/common/src/muad_common/tick_batcher.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/cancel_hint.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, tests/agent_runtime/test_cancel_hint.py, tests/agent_worker/test_worker_lifecycle.py

### Tests

```json
[
  {
    "id": "cancel-probe-cadence",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_process_tick_batcher.py", "tests/agent_worker/test_task_heartbeat_folding.py", "tests/agent_worker/test_task_cancel.py", "tests/agent_worker/test_worker_leases.py", "tests/agent_runtime/test_cancel_hint.py", "tests/agent_worker/test_worker_lifecycle.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

取消探测到期判断统一使用探测开始时间记录 `last_hint_at`，避免 Redis 查询延迟导致周期从 250ms 退化到约 500ms；保留注册不唤醒与续租唤醒不重复探测优化，补非零 Redis 延迟下连续周期测试。

- **Invariants / Failure cases**: 非零 Redis 延迟下连续探测周期保持节拍；错峰注册不查询放大；续租唤醒不重复探测。
- **Verification**: Runtime/Worker 延迟 hint store 连续三次探测间隔测试及既有节拍回归。
- **Non-goals / Compatibility**: 不改变提示存储协议、不降低取消权威确认。

**联合整改 · R09 Worker 取消节拍**

按取消配置和各任务到期时间批读 hint。心跳唤醒只推动到期项，Redis 失败由 PG 裁决。

- **Invariants / Failure cases**: 错峰注册、强制唤醒与续租不得触发整表探测，失约任务停止且未知结果不重做。
- **Verification**: 对比低负载、突发到期和 Redis 故障下实际命令数、PG 次数与取消延迟，核实续租独立推进。

### Checklist

- [x] Runtime/Worker 探测开始时间作为周期基准
- [x] 延迟 Redis 周期回归测试

- [x] 联合整改 · Worker 按期批查，低负载 Redis 请求无增长

- [x] 复审 3cc7ea45 · 两个宿主复用有界批量读取，Worker 命中提示立即唤醒心跳，用 PG 续租结果确认取消。真实取消 API 回归覆盖 Redis 返回后到停止的时延。

### Spec Delta

```json
[]
```

### Log

- [2026-12-24] created
- [2026-12-24T15:56:53.566Z] started tests=8fe87a3632dd
- [2026-12-25T08:43:45.244Z] reopen: 联合整改2026-12-25
- [2026-12-25T12:58:21.464Z] reopen: 复审3cc7ea45：Worker命中取消提示时立即向PG确认、复用批量读取

### Verification

- 尚未执行
- 2026-12-24T15:57:17.124Z PASS commands=1/1 executed=1 deduped=0 elapsed=23392ms tests=8fe87a3632dd head=077531200c4f dirty=1
  - cancel-probe-cadence PASS exit=0
- 2026-12-25T08:45:02.519Z PASS commands=1/1 executed=1 deduped=0 elapsed=63944ms tests=69e80d185c92 head=077531200c4f dirty=1 tests-changed
  - cancel-probe-cadence PASS exit=0
- 2026-12-25T13:02:48.233Z PASS commands=1/1 executed=1 deduped=0 elapsed=78571ms tests=5ba7be288d1a head=3cc7ea459d5d dirty=1 tests-changed
  - cancel-probe-cadence PASS exit=0
## TASK-029: Review 静态 JSON 信封语义统一与重新打包

- **Status**: done
- **Depends**: TASK-025
- **Source**: agent-run-effectiveness.review.md / TASK-023～026 复审 P2-02
- **Scenarios**: S-16
- **Spec-Refs**: artifact/harness-skill, test/harness-test
- **Paths**: skills/self-skill-review/scripts/check.py, skills/self-skill-review/references/rules.md, tests/skills/self_skill_review/test_check.py, tests/skills/test_self_skill_release_packages.py, skills/self-skill-review/muad.skill.json, tests/skills/test_self_skill_execute_contract.py

### Tests

```json
[
  {
    "id": "review-static-json-semantics",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/skills/self_skill_review/test_check.py", "tests/skills/test_self_skill_release_packages.py", "tests/skills/test_self_skill_execute_contract.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

统一 Review 对结构化 JSON 诊断与静态 JSON 字符串失败信封的语义：按 `ok` 实际值、`error` 对象结构和分支是否非零终止判定；`json.dumps` 字典与字面量 JSON 字符串同内容同结论；动态不确定仍为 warning。修复后回归已有样例并按当前 manifest 重建本地发布包（ZIP 仍不提交）。

- **Invariants / Failure cases**: 普通 JSON 诊断不误报；合法失败信封 return0 报 SS-R009、return1 通过；静态字面量与 json.dumps 一致；既有信封规则不放松。
- **Verification**: 四类 JSON stderr 场景测试、全部 Review 检查器测试、发布包确定性构建与回滚夹具测试。
- **Non-goals / Compatibility**: 不改变规则编号/严重级别，不提交忽略的 ZIP。

### Checklist

- [x] 静态 JSON 语义分类与信封校验统一
- [x] 四类回归测试与生产样例复核
- [x] 本地 0.1.8 发布包重建

- [x] 复审 3cc7ea45 · SS-R016 识别同级 YAML 必填列表，SS-R009/015 对递归调用图单调传播退出事实，末次输出成环降为 warning。对照仓库 12 个 Skill 的规则、行号、严重级别。

### Spec Delta

```json
[]
```

### Log

- [2026-12-24] created
- [2026-12-24T15:57:21.771Z] started tests=a182766c4d6d
- [2026-12-25T13:03:03.432Z] reopen: 复审3cc7ea45：递归辅助函数判定收敛与YAML同级必填项

### Verification

- 2026-12-25 复审 3cc7ea45 · 保留原 0.1.13 包，单独构建 self-skill-review 0.1.14。两次 ZIP 摘要均为 5a898fb344d4d8bfaf7b0811f2b568a279b34cd772fba1cba1bbb4057358d192，均通过导入校验器。

- 尚未执行
- 2026-12-24T15:57:51.071Z PASS commands=1/1 executed=1 deduped=0 elapsed=29144ms tests=a182766c4d6d head=077531200c4f dirty=1
  - review-static-json-semantics PASS exit=0
- 2026-12-25T13:13:09.491Z PASS commands=1/1 executed=1 deduped=0 elapsed=45747ms tests=e9c8aa12304a head=3cc7ea459d5d dirty=1 tests-changed
  - review-static-json-semantics PASS exit=0
## TASK-030: Skill 创作门禁：缺信息先问，禁止默认调研或复制其他业务 Skill

- **Status**: done
- **Depends**: TASK-029
- **Source**: agent-run-effectiveness.backend.design.md §3.3.11（2026-12-25 生产回归补齐）
- **Scenarios**: S-28, S-14
- **Spec-Refs**: artifact/harness-skill, test/harness-test
- **Paths**: skills/self-skill-creator/SKILL.md, skills/self-skill-creator/muad.skill.json, skills/self-skill-review/muad.skill.json, tests/skills/test_self_skill_creator_guidance.py, tests/skills/test_self_skill_release_packages.py, agent-run-effectiveness.backend.design.md, agent-run-effectiveness.frontend.design.md, agent-run-effectiveness.prd.md, agent-run-effectiveness.scenarios.md

### Tests

```json
[
  {
    "id": "creator-clarification-gate",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/skills/test_self_skill_creator_guidance.py", "tests/skills/test_self_skill_release_packages.py", "tests/skills/test_self_skill_execute_contract.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在 `self-skill-creator` 流程中加入开始前门禁：创建草稿前先确认作者、平台/数据来源、输出与入口；缺失时先用 `ask_user` 一次问完；当前会话无 `ask_user`（如 Worker 定时任务）时列出缺失项停止，不猜测、不调研。用户未明确要求基于现有 Skill 修改或对接平台时，禁止读取/搜索其他业务 Skill 源码、配置或脚本，禁止用 workspace/session-manager 探测平台；用户明确要求复用时走 `skill_draft import` 整包复制，避免逐个读文件重建。同步将 `self-skill-creator` 与 `self-skill-review` 统一升版为 `0.1.12` 并更新发布包测试，保持同版本不可覆盖与 0.1.7 回滚夹具不变；发布核对需记录重建 ZIP SHA-256（creator e85108de…bae6dbe、review cee6cb4b…451583f）与当前 artifact checksum 一致。

- **Invariants / Failure cases**: 提示词层门禁：模糊创建请求不得读取/搜索其他业务 Skill 的源码/配置/脚本，不得探测平台；缺信息先问用户/非交互时停止；明确基于现有 Skill/对接平台请求仍保留 `skill_draft import` 合法路径；已知残余（非运行时硬拦截）：首轮可能并行 `load_skill` 其他 Skill 说明或先创建空草稿再询问；creator/review 版本、ZIP 与发布包测试一致；现有 creator/release/execute 契约与测试不回归。
- **Verification**: 门禁稳定关键词回归测试、creator/review 0.1.12 发布包确定性测试、系统 Skill managed review 契约测试、真实模型 P-04/P-04b 复跑证据。
- **Non-goals / Compatibility**: 本轮不做运行时硬拦截；不提交忽略 ZIP；不改 0.1.7 回滚夹具；不修改其他业务 Skill。

### Checklist

- [x] 增加开始前门禁、条件例外、非交互无 ask_user 兜底与 ❌/✅ 反例
- [x] 补充门禁回归测试并保持既有 creator/release 测试通过
- [x] self-skill-creator/self-skill-review 统一升版 0.1.12 并同步发布包测试与 dev 当前 artifact
- [x] 真实模型 P-04/P-04b 复跑并更新场景记录

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T03:00:47.519Z] started tests=5405b25e380b
- [2026-12-25T05:01:24.213Z] started tests=5405b25e380b
- [2026-12-25T05:07:44.842Z] reopen: A14 gate description hint, invariants narrowed, release 0.1.12

### Verification

- 2026-12-25T03:00:58.224Z PASS commands=1/1 executed=1 deduped=0 elapsed=10530ms tests=5405b25e380b head=077531200c4f dirty=1
  - creator-clarification-gate PASS exit=0
- 2026-12-25T05:01:34.577Z FAIL commands=0/1 executed=1 deduped=0 elapsed=10200ms tests=5405b25e380b head=077531200c4f dirty=1
  - creator-clarification-gate FAIL exit=1
- 2026-12-25T05:02:07.727Z PASS commands=1/1 executed=1 deduped=0 elapsed=9340ms tests=5405b25e380b head=077531200c4f dirty=1
  - creator-clarification-gate PASS exit=0
- 2026-12-25T05:07:54.623Z PASS commands=1/1 executed=1 deduped=0 elapsed=9614ms tests=5405b25e380b head=077531200c4f dirty=1
  - creator-clarification-gate PASS exit=0
## TASK-031: 模型单次请求 60 秒总时长上限（收紧 MODEL_UNAVAILABLE 静默阻塞）

- **Status**: done
- **Depends**: TASK-030
- **Source**: agent-run-effectiveness.backend.design.md §3.3.11（生产 P-04 审计 MODEL_UNAVAILABLE 静默阻塞）
- **Scenarios**: E-19
- **Spec-Refs**: test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/model/budget.py, packages/agent-core/src/muad_agent_core/model/openai_provider.py, tests/agent_core/test_openai_provider.py, tests/agent_runtime/test_model_budget_layers.py, docs/configuration-inventory.csv, docs/configuration-inventory.md

### Tests

```json
[
  {
    "id": "model-request-total-timeout",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_core/test_openai_provider.py", "tests/agent_runtime/test_model_budget_layers.py", "tests/agent_core/test_runner.py", "tests/test_configuration_inventory.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

将单次模型请求上限从 120s 收紧到 60s，并在 provider 的 `complete` 与 `stream` 外增加整次 attempt 总时长硬上限，provider 对任意调用方（包括记忆整合等显式传更大 timeout 的路径）统一取 `min(timeout, 60s)`，避免流式慢滴/不结束导致 151s 级静默阻塞；保持现有 429/5xx 重试/退避/取消/deadline 语义不变。

- **Invariants / Failure cases**: 所有模型调用单次 attempt 总时长不超过 60s 全局上限；流式已收到的部分增量不丢；超时统一映射 `ModelUnavailableError`；现有 per-request timeout 覆盖测试、预算层级、runner 与模型重试恢复语义不回归。
- **Verification**: 新增 complete/stream 总超时与全局 60s 上限单元测试；预算层级、runner、配置盘点回归；真实 P-04/P-04b 复跑验证。
- **Non-goals / Compatibility**: 不新增平台设置/事件/前端进度反馈，不改重试次数与退避算法，不统一改造 `MODEL_HTTP_READ_TIMEOUT_SEC` 配置链路。

### Checklist

- [x] `MAX_MODEL_REQUEST_MS` 收紧为 60s
- [x] `complete`/`stream` 总时长硬超时、全局 60s 上限与单测
- [x] 配置盘点同步与相关回归通过
- [x] 真实 P-04/P-04b 复跑验证 60s 超时下经历与结果

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T03:12:05.574Z] started tests=1cbbd1f4f969
- [2026-12-25T05:02:07.860Z] started tests=1cbbd1f4f969

### Verification

- 2026-12-25T03:12:21.095Z PASS commands=1/1 executed=1 deduped=0 elapsed=15358ms tests=1cbbd1f4f969 head=077531200c4f dirty=1
  - model-request-total-timeout PASS exit=0
- 2026-12-25T05:02:22.523Z PASS commands=1/1 executed=1 deduped=0 elapsed=14492ms tests=1cbbd1f4f969 head=077531200c4f dirty=1
  - model-request-total-timeout PASS exit=0

## TASK-032: R11 人工交互占位释放

- **Status**: done
- **Depends**: TASK-018
- **Source**: agent-run-effectiveness.backend.design.md#3.4.5、3.4.6
- **Scenarios**: E-22
- **Spec-Refs**: worker/harness-worker, snapshot/harness-snapshot, memory/harness-memory, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/suspension_slot.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/local_skill_supervisor.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_suspension.py, tests/agent_runtime/test_local_skill_wait.py, tests/agent_runtime/test_memory_redesign_confirmation.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/acceptance/user_skill_sandbox/fixtures/non_interference_baseline.json
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_local_skill_wait.py", "tests/agent_runtime/test_memory_redesign_confirmation.py", "tests/agent_runtime/test_human_question_single_delivery.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

**联合整改 · R11 人工交互占位释放**

复用 SuspensionSlot。Human、Memory 与本地等待互斥，同轮本地调用可并存。每次申请立即保护，暂存后由 suspend 接管。

记忆提议在事务提交后才交给 suspend。显式保存与确认提议按各自的返回类型直接返回，取消终态提交后向调用方报告取消。S-45 同步更新 memory_confirmation.py 指纹，覆盖事务开始及提交失败时占位释放。

- **Invariants / Failure cases**: 申请中断按持有人逆序释放，清理幂等。提交未知按持久问题和检查点核实，已暂存问题只恢复一次。
- **Verification**: 两次申请间、事务内、提交和 suspend 注入异常或取消。断言同轮后续可用、无误释放、无重复提问。
- **Non-goals / Compatibility**: 沿用现有问题协议与持久化结构。

### Checklist

- [x] 联合整改 · 未移交占位全部释放，已移交请求只恢复一次

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T08:45:25.333Z] started tests=42ada8c6d955
- [2026-12-25T13:39:33.454Z] reopen: 复审3cc7ea45：简化记忆提议事务与提交失败释放验证

### Verification

- 尚未执行
- 2026-12-25T08:48:02.048Z PASS commands=1/1 executed=1 deduped=0 elapsed=123790ms tests=42ada8c6d955 head=077531200c4f dirty=1
  - regression PASS exit=0
- 2026-12-25T13:43:00.833Z PASS commands=1/1 executed=1 deduped=0 elapsed=157317ms tests=42ada8c6d955 head=3cc7ea459d5d dirty=1
  - regression PASS exit=0
## TASK-033: R07 过期恢复逐项隔离

- **Status**: done
- **Depends**: TASK-017, TASK-008
- **Source**: agent-run-effectiveness.backend.design.md#3.4.5、3.4.6、3.5.3
- **Scenarios**: E-14, E-25
- **Spec-Refs**: time/harness-time, persistence/harness-data, snapshot/harness-snapshot, artifact/harness-skill, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/async_tools/local_skill_wait.py, tests/agent_runtime/test_local_skill_wait.py, tests/agent_runtime/test_local_skill_wait_foundation.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_local_skill_wait.py", "tests/agent_runtime/test_local_skill_wait_foundation.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

**联合整改 · R07 过期恢复逐项隔离**

按租约和 id 键集分页，只投影候选身份，跨批保留位置，到尾绕回。逐行隔离事务和告警。

- **Invariants / Failure cases**: 锁后复核租户、状态、租约。源确认缺失或删除后按原身份 CAS 关闭孤儿，续租或已完成直接跳过。恢复者核验 trust 后按新权属提交。
- **Verification**: 队首抛错、整页孤儿、同期限跨页、游标重启与双实例争抢，证明健康行有进展，坏行可重试且无重复结果。
- **Non-goals / Compatibility**: 复用现有恢复入口和索引，游标只参与调度。

### Checklist

- [x] 联合整改 · 队首异常和整页孤儿均无法阻断后续恢复

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T08:58:41.665Z] started tests=2337670fb1de
- [2026-12-25T13:28:52.228Z] reopen: 复审3cc7ea45：复用锁内归属信息并消除恢复与登记重复查询

### Verification

- 尚未执行
- 2026-12-25T09:00:39.367Z PASS commands=1/1 executed=1 deduped=0 elapsed=56063ms tests=2337670fb1de head=077531200c4f dirty=1
  - regression PASS exit=0
- 2026-12-25T13:33:15.534Z PASS commands=1/1 executed=1 deduped=0 elapsed=74235ms tests=2337670fb1de head=3cc7ea459d5d dirty=1
  - regression PASS exit=0
## TASK-034: R08 等待就绪与领取查询

- **Status**: done
- **Depends**: TASK-023, TASK-033
- **Source**: agent-run-effectiveness.backend.design.md#3.4.5、3.4.6
- **Scenarios**: S-29, E-25
- **Spec-Refs**: persistence/harness-data, snapshot/harness-snapshot, time/harness-time, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/local_skill_wait.py, tests/agent_runtime/test_local_skill_wait.py, tests/agent_runtime/test_tool_wait_state_machine.py, tests/agent_runtime/test_capacity_webchat_queue_projection.py, tests/agent_runtime/test_async_background_semantics.py, tests/agent_runtime/test_clock_and_checkpoint_folding.py, apps/agent-runtime/src/muad_agent_runtime/application/run_events.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_local_skill_wait.py", "tests/agent_runtime/test_tool_wait_state_machine.py", "tests/agent_runtime/test_capacity_webchat_queue_projection.py", "tests/agent_runtime/test_async_background_semantics.py", "tests/agent_runtime/test_clock_and_checkpoint_folding.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

**联合整改 · R08 等待就绪与领取查询**

try_wait 从已锁依赖一次提取 JOIN、本地状态与事件水位。扫描和领取共享就绪条件，领取保留锁后复核。

- **Invariants / Failure cases**: 存在未完本地调用时屏蔽其他唤醒，全部到齐才按实际水位消费一次。短 Sync 无新增等待写入。
- **Verification**: 覆盖无依赖、普通 JOIN、乱序完成、提前事件、过期与重复领取。真实 PG 断言普通 JOIN 往返不增加，无提前唤醒或重复消费。
- **Non-goals / Compatibility**: 沿用既有事件与领取协议，保持历史装配只读。

### Checklist

- [x] 联合整改 · 普通 JOIN 查询无增长，混合等待只唤醒一次

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T09:00:50.934Z] started tests=48350e1cad6e
- [2026-12-25T09:28:04.799Z] reopen: 联合整改2026-12-25

### Verification

- 2026-12-25 联合整改 · 性能复测 · 批量分配等待/恢复序号，合并 checkpoint 和最终信任写入，锁后一次 PG 取时。72 项通过。N=2 语句采样确认每次等待省两次 continuation UPDATE、每次完成省一次独立 JSONB UPDATE。

- 尚未执行
- 2026-12-25T09:02:37.016Z PASS commands=1/1 executed=1 deduped=0 elapsed=67238ms tests=e2131c8831b7 head=077531200c4f dirty=1 tests-changed
  - regression PASS exit=0
- 2026-12-25T09:30:20.229Z PASS commands=1/1 executed=1 deduped=0 elapsed=65518ms tests=fbc1e200a152 head=077531200c4f dirty=1 tests-changed
  - regression PASS exit=0

---

## TASK-035: F-01 企微文字与晚到大附件合批及截止时间裁决

- **Status**: blocked
- **Depends**:
- **Source**: agent-run-effectiveness.backend.design.md#3.4.7、5.3、6.2
- **Scenarios**: S-31, B-08, E-28
- **Spec-Refs**: im/harness-im, arch/harness-arch, test/harness-test, logging/harness-log, i18n/harness-i18n
- **Paths**: apps/im-connector/src/muad_im_connector/channels/wecom/adapter.py, apps/im-connector/src/muad_im_connector/channels/wecom/sdk_port.py, apps/im-connector/src/muad_im_connector/runtime.py, packages/im-core/src/muad_im_core/inbound_batch.py, packages/im-core/src/muad_im_core/inbound_batch_journal.py, packages/contracts/src/muad_contracts/platform_settings.py, apps/console-platform/backend/src/muad_console_platform/application/platform_settings_catalog.py, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/im_core/test_inbound_batch.py, tests/im_core/test_inbound_batch_redis.py, tests/im_connector/test_runtime_inbound.py, tests/im_connector/test_runtime_media.py, tests/gateway/test_wecom_sdk_wiring.py, tests/gateway/test_wecom_media.py, tests/acceptance/im_gateway/test_connector_attachment_integrity.py, tests/frontend/test_platform_settings_contract.py, docs/configuration-inventory.csv
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv", "run", "python", "-m", "pytest", "-q",
      "tests/im_core/test_inbound_batch.py", "tests/im_core/test_inbound_batch_redis.py",
      "tests/im_connector/test_runtime_inbound.py", "tests/im_connector/test_runtime_media.py",
      "tests/gateway/test_wecom_sdk_wiring.py", "tests/gateway/test_wecom_media.py",
      "tests/gateway/test_inbound_batch_failure.py", "tests/gateway/test_inbound.py",
      "tests/acceptance/im_gateway/test_connector_attachment_integrity.py",
      "tests/acceptance/im_gateway/test_wecom_attachments.py",
      "tests/architecture/test_channel_neutrality.py", "tests/architecture/test_im_gateway_boundaries.py",
      "tests/architecture/test_import_direction.py", "tests/test_platform_settings_schema.py",
      "tests/frontend/test_platform_settings_contract.py", "tests/test_configuration_inventory.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

修复 TASK-021 与本轮协议验证共五次复现的文字提前封批、晚到文件命中 `RUN_BUSY`。在 Connector 发布前聚合有效窗口内的同路由成员，让一轮执行拿到原文和完整附件。

**OQ-07 于 2026-12-26 按验证后开始编码的指令采用定向等待。** 实测企微同发回调缺少可靠的分组标识。按 §3.4.7 由企微适配器识别明确要求读取、提取或核对本次随附文件的指令，仅向共享批次逻辑传递计时提示。命中后仅发文字会等至首帧上限，同路由紧随的独立文件可能误合并。

- **Invariants / Failure cases**: 按建批设置冻结静默时间 Q 和阶段上限 M。仅提示命中的新文字批等待首个媒体至 M，按期登记首个媒体时一次性切换到取件期限，含排队合计最长 2M。全部就绪后静默受剩余期限约束。普通文字按 Q 收口，文件先到、单帧图文沿用原取件期限。无媒体时到期按原文发布，第二段文字或命令隔开前批。
- **并发与恢复**：登记、完成、失败和定时器在同一批次锁内按单调时钟裁决，到点先封批。随首次媒体登记保存 UTC 截止点。重投、追加成员及重试均不得续期。取件失败、超限、超时或接管时成员缺失则整批失败，释放取件名额。复用 journal 按已存成员恢复，发布确认中断按原身份重放，已封批成员固定。
- **Verification**: S-31 用隔离 PG、Redis、HTTP 媒体源和企微协议探针验证单次执行、附件归属、校验值与实际读取。B-08、E-28 用可控时钟和故障注入覆盖隔离、迟到、去重、接管与拒绝回执。按既有脱敏规则记录时间线、成员数、批次原因和性能对照。真实企微验收归 TASK-021。
- **Non-goals / Compatibility**: 复用现有设置、容量、定时器、回执和单活跃 Run 约束。禁止全局加长静默窗口、向已启动 Run 补投、新增模型调用、数据库迁移、双写和兼容层。回退 Connector 构建时按已存成员核对在途批次。

### Checklist

- [x] 按 OQ-07 实施定向等待并同步设计、设置说明及中英文文案，明确每阶段和总等待上限。
- [x] S-31 先复现再修复。回放五组实测时序，含首帧晚 1.278 秒、取件再耗时 3.823 秒。验证两成员、单事件、单 Run、附件可读。覆盖小文件、单发、多附件及重复回调。
- [x] B-08 覆盖两种明确指令及问候、普通咨询、否定、历史引用、生成或发送文件等反例。验证无媒体、第二条文字、命令、文件先到、跨租户和跨用户并发。
- [x] B-08、E-28 在定时器延迟时覆盖静默、首帧和取件截止点前、恰好到点、到点后。验证迟到新帧独立处理、忙碌拒绝回执可重放、迟到完成无法重开原批。
- [x] E-28 覆盖排队超时、部分下载失败、超限、重复帧、发布确认中断及各阶段接管。断言失败零执行，成功只执行一次，资源释放且后续请求可用。
- [x] 同负载对照普通文字封批与首回复延迟、吞吐、批次驻留量、PG 往返和 journal 保存次数。留存基线、候选版本及测试结果。
- [ ] B-08 普通文字性能无回退，数据库 I/O 与同形批次保存次数无增长，无新增 Redis 轮询。同栈复测首回复延迟和吞吐未达标。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created · 来自 TASK-021 真实企微 F-01，实施方案待 OQ-07 确认。
- [2026-12-25T16:30:56.321Z] started tests=6019e98c0d49
- [2026-12-25T17:05:31.334Z] reopen: 声明回归通过，B-08 同栈性能复测显示普通文字首回复和吞吐回退，保留性能阻塞。
- [2026-12-25T17:05:47.645Z] block: B-08 同栈对照普通文字首回复 P50 489.16 → 507.21 ms，吞吐下降 1.89%，全链路性能零回退未通过。声明回归 342 项通过。

### Verification

- 2026-12-26 · 真实回调核验见 `.data/acceptance/agent-run-effectiveness/evidence/task-035-wecom-protocol-20261226-000515/`。按 §3.4.7 实施并回放原四组及新增第五组时序。
- 本地对照见 `.data/acceptance/agent-run-effectiveness/evidence/task-035-batch-performance-20261226/final/summary.json`。基线 7f11a36c 与当前 Connector 快照，五组晚到 16 MiB 文件由两批变一批，每组下载一次且校验一致。含小文件共六组，journal 保存 46 → 30，Redis SET 96 → 84、成员查询 12 → 12。普通文字每批保存 4 → 3，10 轮 256 路回放的峰值驻留均为 256，P95 323.38 → 314.81 ms，吞吐 787.88 → 809.85 条/s。
- 隔离 WS、Redis、PG 与脚本模型，单 Runtime 按 ABBA 顺序各 64 条。封批、入流 P50 分别为 303.60 → 302.78 ms、306.59 → 305.74 ms。首回复 P50 518.39 → 527.53 ms，P95 586.98 → 569.95 ms，吞吐 1.368056 → 1.367843 条/s。Connector SQL 均为零，Runtime 与 Console 按 trace 统计的 SQL 8947 → 8946。首回复变化集中于入流后，正反序方向相反。全链路严格零回退待核验。
- 2026-12-25T16:55:40.101Z FAIL commands=0/1 executed=1 deduped=0 elapsed=192893ms tests=4d58abbf7b9b head=1f2ba84d4959 dirty=1 tests-changed
  - regression FAIL exit=1
- 首轮声明回归 341 项通过，S-31 的终帧数量断言失败。Gateway 对附件接收和业务答复各发一次终帧。修正探针后单项复测通过，验证两个终帧均使用文字回调、首帧为单份附件回执、末帧为预期答复。隔离库仅有一条 Run、一件 16 MiB 附件和一次成功的 read_attachment，SHA-256 一致，工具结果含本次随机首行标记。证据见同目录上级的 finish-first.json、s31.log。
- 可控时钟与故障注入覆盖两阶段到点裁决、异路由、跨机器人同号、失败整批拒绝、命令顺序与失权、重投及发布恢复。Ruff 和生产代码 mypy 通过。
- 2026-12-25T17:05:09.911Z PASS commands=1/1 executed=1 deduped=0 elapsed=235298ms tests=4d58abbf7b9b head=1f2ba84d4959 dirty=1 tests-changed
  - regression PASS exit=0
- 2026-12-26 · 声明回归 342 项通过、零跳过，2 项企微 SDK 引用 websockets 旧接口的弃用警告。见 `task-035-batch-performance-20261226/finish.json`。修复后的企微客户端复测归 TASK-021。
- B-08 同栈复测保留阻塞。隔离 PG、Redis、Gateway、单 Runtime 和脚本模型共用，仅切换 Connector，按 ABBA + BAAB 各测 64 条。普通文字封批 P50 303.06 → 302.84 ms，首回复 P50 489.16 → 507.21 ms，四对均变慢，P95 557.07 → 566.01 ms。吞吐 1.441803 → 1.414572 条/s（下降 1.89%）。journal 保存 256 → 192，Connector SQL 均为零，各组结束时关联 SQL 合计 8868 → 8862。
- 首回复均值增加 11.29 ms，其中 Connector 发布前 0.19 ms，发布到 Runtime 首条 SQL 5.41 ms，首条 SQL 到首个提交钩子 3.81 ms，随后到首回复 1.88 ms。分段计时只能定位增量区间，具体原因待查。见 `task-035-batch-performance-20261226/final/paired/{summary,pairs,phases,sql-shapes}.json`。

## TASK-036: PR #79 后端回归修复

- **Status**: done
- **Depends**: TASK-006, TASK-008, TASK-013, TASK-015, TASK-018
- **Source**: [check #734](https://github.com/Michaelxwb/fluxion-harness/actions/runs/51812032139)
- **Scenarios**: S-05, S-08, S-16, S-18, E-15, E-22
- **Spec-Refs**: logging/harness-log, test/harness-test, arch/harness-arch#RULE-001, snapshot/harness-snapshot#RULE-003, worker/harness-worker#RULE-worker-001, artifact/harness-skill#RULE-006
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/attachments.py, packages/artifact-store/src/muad_artifact_store/skill_cache.py, packages/artifact-store/pyproject.toml, uv.lock, docs/configuration-inventory.csv, tests/architecture/test_learning_wiring_inventory.py, tests/architecture/test_scheduled_v2_lifecycle_wiring.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py, tests/agent_runtime/test_learning_family_wiring.py, tests/agent_runtime/test_scheduled_v2_runtime_adapter.py, tests/agent_worker/test_capacity_webchat_worker_wiring.py, tests/agent_worker/test_scheduled_v2_observability.py

### Tests

```json
[
  {
    "id": "fast",
    "argv": [
      "uv", "run", "python", "-m", "pytest", "-q", "--tb=short", "-m", "not capacity_load",
      "tests/architecture/test_learning_wiring_inventory.py",
      "tests/architecture/test_scheduled_v2_lifecycle_wiring.py",
      "tests/test_logging.py",
      "tests/test_skill_artifact_cache.py",
      "tests/agent_core/test_shared_attachment_tools.py",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/architecture/test_import_direction.py",
      "tests/test_configuration_inventory.py"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "runtime",
    "argv": [
      "uv", "run", "python", "-m", "pytest", "-q", "--tb=short", "-m", "not capacity_load",
      "tests/agent_runtime/test_capacity_webchat_runtime_slots.py",
      "tests/agent_runtime/test_learning_family_wiring.py",
      "tests/agent_runtime/test_scheduled_v2_runtime_adapter.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_wiring.py::test_b294_lifespan_runs_independent_maintenance_loops_and_stops_them_on_exit"
    ],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "worker",
    "argv": [
      "uv", "run", "python", "-m", "pytest", "-q", "--tb=short", "-m", "not capacity_load",
      "tests/agent_worker/test_capacity_webchat_worker_wiring.py",
      "tests/agent_worker/test_scheduled_v2_observability.py",
      "tests/agent_worker/test_execution_outcomes.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

修复附件解析和缓存日志入口。按生产调用验证监督器退出、等待事务回滚、学习族切换和挂起端装配。用合法失败信封验证冻结重试策略，保持指标标签封闭。

### Checklist

- [x] 在隔离环境按分片复现 8 条失败。
- [x] 两个共享包使用统一日志入口，依赖和配置盘点一致。
- [x] 按实际等待与关闭路径验证，保留租约、重试安全性及敏感标签断言。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created · PR #79 复现并确认修复范围。
- [2026-12-25T16:39:54.952Z] started tests=517506a2f6f1

### Verification

- 7f11a36c 按 #734 失败节点分进程复跑，fast、runtime、worker 分别复现 3、3、2 条，错误与 CI 一致。
- 2026-12-25T16:44:48.964Z PASS commands=3/3 executed=3 deduped=0 elapsed=108158ms tests=517506a2f6f1 head=7f11a36c45d6 dirty=1
  - fast PASS exit=0
  - runtime PASS exit=0
  - worker PASS exit=0
