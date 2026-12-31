---
{"version":1,"requirement":"restore-tool-dispatch"}
---
# Tasks: restore-tool-dispatch

### 本地验证记录 · 2026-12-31

- TASK-001 通过 171 条核心与运行时测试、62 条 Worker 测试。隔离 PostgreSQL 和 HTTP 测试端覆盖跨 Run 无回执、跨 Run 迟到回执及同 Run 接管。三种情况在基线 `8d4ec7c783a2` 均未进入导出端，修复后每次仅导出和发送新文件一次，旧附件没有重发。
- TASK-002 通过 178 条测试。两个导出技能分别核对非法导入、禁止新增授权、存量名单撤销、切换后按名单生效和解绑失效。没有修改存量数据。
- TASK-003 通过 26 条前端契约测试、类型检查、构建和 10 条原有 Chrome 组件测试。最终版本未改动 `e2e/`。来源、范围即时提交及旧名单操作由 React 契约验证。
- 额外通过 326 条交付、恢复、工具、导出和前端回归，以及 16 条测试收集、架构和审批相关测试。pytest 合计 779 条，重复复跑不计入。Ruff、mypy、差异空白检查通过。
- NFR-01 在内存模型和工具下按相同序列比较，每版每场景各 17,280 次调用。普通派发中位耗时由 88.46 μs 变为 88.32 μs，已有未知写但新目标独立时由 89.61 μs 变为 88.45 μs。两版均未触发 SQL，尾部耗时有波动。此项不衡量数据库、网络或渠道耗时。
- 本地企微实测通过 S-02 的同一 Run 场景。模拟 Skill 连续两次返回拒绝后，三次新调用均执行成功，详见验收场景记录。工作区超时恢复仅在本地 Runner 对照验证，企微原会话未执行该命令。
- 未连接内网生产企微，未执行全量人工验收。原生产 Run 的主模型异常仍需内网日志定位。存量 ALL 须由管理员逐项核对授权后手动切换为 SELECTED。

## TASK-001: 恢复未知写后的新调用派发

- **Status**: done
- **Depends**:
- **Source**: restore-tool-dispatch.backend.design.md#3.1-3.7
- **Scenarios**: S-01, S-02, E-01, E-02, B-01
- **Spec-Refs**: arch/harness-arch, snapshot/harness-snapshot, im/harness-im, worker/harness-worker, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/agent/runner.py, tests/agent_core/test_runner.py, tests/agent_runtime/test_export_dispatch.py, tests/agent_worker/test_scheduled_v2_async_resume.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"runner","argv":[".venv/bin/python","-m","pytest","-q","tests/agent_core/test_runner.py","tests/agent_core/test_failure_state.py","tests/agent_core/test_recovery_states.py","tests/agent_runtime/test_export_dispatch.py","tests/agent_runtime/test_export_delivery.py","tests/agent_runtime/test_tool_error_evidence_flow.py"],"timeout":300,"parallel":true},
  {"id":"retry-safety","argv":[".venv/bin/python","-m","pytest","-q","tests/agent_worker/test_capacity_webchat_retry_safety.py","tests/agent_worker/test_scheduled_v2_async_resume.py"],"timeout":300,"parallel":true}
]
```

### Description

恢复 `9bd67b4b9` 的派发语义，保留当前 `gate(PreparedCall)` 契约。`_dispatch_gate` 只阻止安全读拒绝和宿主拥有的 `ask_user`，不再调用 `unverified_write_sources` 阻止模型发起的新 effectful 调用。未知写事实仍写入 FailureState/checkpoint/finalization，原调用仍不可由宿主自动重试，失败阈值仍有效。

- **Invariants / Failure cases**: 读权限拒绝、审批、取消、期限、预算、执行权丢失和停止未确认保持原行为。`outcome_known=false` 不得进入自动重试。未知写新调用可以真实派发，调用失败按同类失败阈值收口。
- **Verification**: 覆盖同收件人跨工具、同目标改参数、Skill/Workspace 双向切换、恢复/后续 Run、未知写证据保留、读拒绝仍拦和阈值停止。
- **Non-goals / Compatibility**: 不删除 `FailureState.unknown_write_*`，不改交付去重、外部工具幂等或权限模型，不给具体工具加白名单。

### Checklist

- [x] 收窄 runner gate，删除未知写新调用拦截但保留读拒绝与宿主交互拦截。
- [x] 更新过时的 runner 断言，验证跨目标、改参数和达到阈值前的真实派发，补充交付与接管回归。
- [x] 运行声明的 Agent Core 与 retry safety 回归。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "arch/harness-arch",
    "ref": "RULE-006",
    "before": "外部工具的准备、派发与结果须由受信执行事实分别判定。明确不可重试的已知失败约束原操作，未知副作用只约束可能重复该操作的调用。独立的获授权操作仍可继续。自动重试与正常派发使用同一门禁。普通工具或技能作用域的成功须清除该作用域的连续失败计数。",
    "rule": "外部工具的准备、派发与结果须由受信执行事实分别判定。宿主不得自动重做不可重试或副作用未知的原调用。模型发起的新调用按授权、审批、预算、期限、硬停止和进展独立判断，不得仅凭历史失败、参数相同或目标重叠拦截写入。普通工具或技能作用域的成功须清除该作用域的连续失败计数。",
    "evidence": "同收件人跨工具回归和恢复测试，保留原调用证据与防重。"
  },
  {
    "id": "DELTA-002",
    "op": "update",
    "target": "snapshot/harness-snapshot",
    "ref": "RULE-003",
    "before": "已完成工具调用以持久化的规范结果作为恢复事实。实时与恢复使用同一进展判定，并按调用与消费水位去重。已准备但没有可核实完成或未派发事实的调用视为结果未知。重试门禁基于冻结安全性、受信执行阶段和幂等身份，恢复及同一会话后续运行不能靠变参或换能力入口重做未核实的外部操作。识别到沙箱命令未启动（父进程 spawn 失败，或 bwrap 在创建/派生命令前失败；bwrap 按 stderr 前缀识别，子进程可伪造，产品接受该风险）是受信执行阶段事实，可作为安全重试例外：模型宿主把该事实以 retryable 暴露给模型决定，非模型宿主按任务重试预算重试；已进入命令后的失败仍按冻结安全性分流，除已知 bwrap 启动前缀外，不得从普通 stderr 推断未启动。",
    "rule": "已完成工具调用以持久化的规范结果作为恢复事实。实时与恢复使用同一进展判定，并按调用与消费水位去重。已准备但没有可核实完成或未派发事实的调用视为结果未知。重试门禁基于冻结安全性、受信执行阶段和幂等身份，宿主恢复时不得自动重做未核实的外部操作。模型新调用独立校验，不凭目标重叠拒绝派发。识别到沙箱命令未启动（父进程 spawn 失败，或 bwrap 在创建/派生命令前失败；bwrap 按 stderr 前缀识别，子进程可伪造，产品接受该风险）是受信执行阶段事实，可作为安全重试例外：模型宿主把该事实以 retryable 暴露给模型决定，非模型宿主按任务重试预算重试；已进入命令后的失败仍按冻结安全性分流，除已知 bwrap 启动前缀外，不得从普通 stderr 推断未启动。",
    "evidence": "同收件人跨工具回归和恢复测试，保留原调用证据与防重。"
  },
  {
    "id": "DELTA-003",
    "op": "update",
    "target": "snapshot/harness-snapshot",
    "ref": "RULE-005",
    "before": "工具完成事件记录失败控制事实；检查点保留失败状态、待完成操作和调用去重所需事实。实时执行与检查点恢复使用同一控制判定，不能通过重解析当前工具定义或更换入口重做未知外部操作。",
    "rule": "工具完成事件记录失败控制事实，检查点保留失败状态、待完成操作和调用去重所需事实。实时执行与恢复使用同一控制判定，恢复不得重放已派发且结果未知的原调用。允许模型发起新的获授权调用，不以新调用替代原调用的证据。",
    "evidence": "同收件人跨工具回归和恢复测试，保留原调用证据与防重。"
  },
  {
    "id": "DELTA-004",
    "op": "update",
    "target": "snapshot/harness-snapshot",
    "ref": "RULE-007",
    "before": "重放和同会话后续执行须沿用与实时派发一致的外部操作身份及重试判定。规范事件必须区分派发前拒绝、结果已知和待核实副作用。受信操作身份缺失时，以冻结授权资源判断潜在重叠；只有可关联的受信事实可以解除待核实状态。",
    "rule": "重放和同会话后续执行须沿用与实时派发一致的外部操作身份及重试判定。规范事件必须区分派发前拒绝、结果已知和待核实副作用。只有可关联的受信事实可以解除待核实状态，不能仅以目标或收件人重叠拒绝模型发起的新调用。",
    "evidence": "同收件人跨工具回归和恢复测试，保留原调用证据与防重。"
  }
]
```

### Log

- [2026-12-31] created
- [2026-12-31T14:43:56.867Z] started tests=65b1ceb535d2
- [2026-12-31T15:01:10.538Z] reopen: 保留无拒绝或待处理失败时的快速返回，重新验证最终 Runner

### Verification

- 2026-12-31T14:57:10.382Z PASS commands=2/2 executed=2 deduped=0 elapsed=25316ms tests=65b1ceb535d2 head=8d4ec7c783a2 dirty=1
  - runner PASS exit=0
  - retry-safety PASS exit=0
- 2026-12-31T15:02:09.451Z PASS commands=2/2 executed=2 deduped=0 elapsed=31396ms tests=65b1ceb535d2 head=8d4ec7c783a2 dirty=1
  - runner PASS exit=0
  - retry-safety PASS exit=0

## TASK-002: 校验特殊导出 Skill 授权范围

- **Status**: done
- **Depends**:
- **Source**: restore-tool-dispatch.backend.design.md#3.1-3.8
- **Scenarios**: S-03, E-03, B-02, B-03
- **Spec-Refs**: artifact/harness-skill, auth/harness-auth, api/harness-api, i18n/harness-i18n, rel/harness-rel, test/harness-test
- **Paths**: packages/api-kit/src/muad_api/error_codes.py, config/api-messages.yaml, apps/console-platform/backend/src/muad_console_platform/application/skill_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/skill_repository.py, tests/console_skill/**, tests/test_error_catalog.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"console-skill","argv":[".venv/bin/python","-m","pytest","-q","tests/console_skill","tests/agent_runtime/test_export_tools.py","tests/test_error_catalog.py"],"timeout":300,"parallel":true}
]
```

### Description

在 SkillService 的最终 key/scope 确定后、事务提交前校验 `execution-export` 和 `usage-data-export` 只能是 `ADMIN + SELECTED`。导入和编辑 `ALL`/`SYSTEM` 返回 `SKILL_EXPORT_SCOPE_INVALID`，原数据不变。允许读取和撤销存量 ALL 的 grant，禁止以新增 grant 绕过修复。普通 Skill 的 ALL、幂等重放和现有审计保持不变。

- **Invariants / Failure cases**: 校验不能被空 key、导入默认值或直接 API 调用绕过。特殊技能无效提交不产生 Skill、artifact、grant 或审计部分写入。
- **Verification**: 两个 key 各覆盖导入 ALL/SYSTEM、编辑 ALL、SELECTED 生效、普通 Skill ALL 生效和错误码目录双语。
- **Non-goals / Compatibility**: 不自动回填存量 ALL，不清理既有 grant，不改变运行时 `_effective_conditions` 的安全公式。

### Checklist

- [x] 增加特殊导出范围校验和独立错误码/中英文消息。
- [x] 覆盖导入、编辑范围、普通 Skill 和存量授权的 API 回归。
- [x] 运行声明的 Console Skill 与错误目录测试。

### Spec Delta

```json
[
  {
    "id": "DELTA-005",
    "op": "update",
    "target": "artifact/harness-skill",
    "ref": "RULE-013",
    "before": "租户级执行导出能力只对正式 ADMIN Skill、当前 Agent 绑定及显式用户 grant 同时生效的冻结执行开放。系统级或全员可用的 Skill 可见性不得授予该能力。",
    "rule": "执行记录和用量数据导出须分别通过正式 ADMIN Skill、指定用户范围、当前 Agent 绑定和显式用户授权，按冻结能力独立开放。管理端导入和范围修改须拒绝无效配置。存量全员配置不得自动转换，管理员可核对并撤销已有授权。",
    "evidence": "两种导出共用显式授权限制，管理端和运行时需一致。"
  }
]
```

### Log

- [2026-12-31] created
- [2026-12-31T14:43:56.623Z] started tests=f2932afb0c66

### Verification

- 2026-12-31T14:53:58.309Z PASS commands=1/1 executed=1 deduped=0 elapsed=53487ms tests=f2932afb0c66 head=8d4ec7c783a2 dirty=1
  - console-skill PASS exit=0

## TASK-003: 修正特殊导出 Skill 管理界面

- **Status**: done
- **Depends**:
- **Source**: restore-tool-dispatch.frontend.design.md#3.1-3.5
- **Scenarios**: S-03, E-03, B-02, B-03
- **Spec-Refs**: frontend/harness-frontend, i18n/harness-i18n, auth/harness-auth, rel/harness-rel, ui/harness-ui, test/harness-test
- **Paths**: apps/console-platform/frontend/src/modules/skill-management/**, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/frontend/test_skill_user_scope_contract.py, tests/frontend/test_skill_management_ui.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"frontend-contract","argv":[".venv/bin/python","-m","pytest","-q","tests/frontend/test_skill_user_scope_contract.py","tests/frontend/test_skill_management_ui.py"],"timeout":300,"parallel":true},
  {"id":"frontend-build","run":"npm --prefix apps/console-platform/frontend run build && e2e/node_modules/.bin/playwright test --config e2e/playwright.skill-management-ui.config.ts","timeout":300,"parallel":false}
]
```

### Description

范围编辑弹窗对两个特殊 key 只提供 SELECTED，并显示原因。存量特殊 ALL 不隐藏授权名单，管理员可查看和撤销，不显示新增授权；普通 Skill ALL 继续显示原空态。导入界面不解压或猜测包内 key，保留普通 Skill ALL，展示固定提示并显示后端 `SKILL_EXPORT_SCOPE_INVALID`。失败不乐观更新，成功后刷新列表/详情。

- **Invariants / Failure cases**: 前端不能绕过后端授权；存量 ALL 不自动切换或清空名单。新增授权仅 SELECTED 可用，撤销存量授权可用。所有 API 调用经过 skills service，新增文案双语。
- **Verification**: React 契约验证特殊范围选项、即时提交、存量 ALL 名单与撤销，以及普通 Skill ALL。复跑已有组件测试，不增加 E2E。
- **Non-goals / Compatibility**: 不改变 Skill 列表路由、普通 Skill 授权、后端 API 路径或导入包格式。

### Checklist

- [x] 传递 skill key 并限制特殊 Skill 范围编辑选项。
- [x] 显示存量 ALL 不可用提示，保留查看/撤销 grant。
- [x] 增加双语词条和 React 契约回归。
- [x] 选中导入来源和用户范围时立即写入表单，覆盖两个导出技能的范围选项与提交校验。
- [x] 运行声明的前端测试和构建。

### Spec Delta

```json
[]
```

### Log

- [2026-12-31] created
- [2026-12-31T14:43:56.752Z] started tests=ae92635601b1
- [2026-12-31T15:01:10.583Z] reopen: 真实服务复核导入范围提交与历史名单修正，补齐浏览器测试包的调用契约
- [2026-12-31T15:05:33.942Z] reopen: 按用户要求移除本轮 E2E 改动，保留前端契约与原有组件回归，重新验证最终版本

### Verification

- 2026-12-31T14:52:26.455Z PASS commands=2/2 executed=2 deduped=0 elapsed=29315ms tests=ae92635601b1 head=8d4ec7c783a2 dirty=1
  - frontend-contract PASS exit=0
  - frontend-build PASS exit=0
- 2026-12-31T15:04:37.791Z PASS commands=2/2 executed=2 deduped=0 elapsed=26237ms tests=ae92635601b1 head=8d4ec7c783a2 dirty=1
  - frontend-contract PASS exit=0
  - frontend-build PASS exit=0
- 2026-12-31T15:07:59.084Z PASS commands=2/2 executed=2 deduped=0 elapsed=22741ms tests=ae92635601b1 head=8d4ec7c783a2 dirty=1
  - frontend-contract PASS exit=0
  - frontend-build PASS exit=0
