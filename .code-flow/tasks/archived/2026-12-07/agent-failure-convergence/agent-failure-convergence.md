---
{"version":1,"requirement":"agent-failure-convergence"}
---
# Agent 失败收敛与错误暴露

需求、设计分别见 [PRD](agent-failure-convergence.prd.md)、[设计](agent-failure-convergence.design.md)，人工验收见 [场景](agent-failure-convergence.scenarios.md)。

| 依赖批次 | TASK | 可验收的交付 |
|---|---|---|
| 1 | TASK-001 | 同一失败签名重复（含交替）时停止，不依赖平台响应字段 |
| 2 | TASK-002 | 预算/期限/无进展/正常完成收尾都能看到真实阻塞的直白原因 |
| 3 | TASK-003 | 假平台具名失败场景，MSSP/MSSW 共用，生产不引入契约 |
| 4 | TASK-004 | 原事故回归：workspace 重复 9002 不再耗尽 200 轮 |

范围收缩：删除 `target=mssp`、admission `mssp_queries`、MSSP 查询契约和 Runtime 平台分支；平台场景只保留在 `tools/fake-business-platform` 与测试代码。

## TASK-001: 失败重复收敛

- **Status**: done
- **Depends**:
- **Source**: agent-failure-convergence.design.md#3-通用收敛
- **Scenarios**: S-01, S-02, E-01
- **Spec-Refs**: arch/harness-arch, snapshot/harness-snapshot, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/failures.py, tests/agent_core/test_runner.py, tests/agent_core/test_failure_state.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "generic-repetition-convergence",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_runner.py", "tests/agent_core/test_failure_state.py"],
    "timeout": 180,
    "parallel": false
  }
]
```

### Description

复用既有 failure state：同一失败签名（`tool + error_code + failure_layer`）累计达到冻结的 `agent.max_identical_failures` 时设置 `no_progress`，停止继续模型回合；交替失败 A-B-A-B 同样按签名累计。成功调用/结果不参与重复检测，合法轮询和重读不得被卡住。收尾事实带 `repeat_count`，提示用户补充更明确的参数。

### Checklist

- [x] 成功调用/结果的重复不触发停止，合法循环不被卡住。
- [x] 同一失败签名达到冻结阈值停止；交替失败 A-B-A-B 也停止。
- [x] 失败证据来自 tool audit，不写合成 FailureEvidence；收尾能选到真实失败。
- [x] 收尾事实带 `repeat_count`，用户看到同类失败次数和补参数提示。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "arch/harness-arch",
    "rule": "同一失败签名（tool + error_code + failure_layer）重复达到阈值时，Run 必须停止并保留最后一次失败证据；交替失败同样累计。成功调用/结果不得触发重复收敛，该判定不得依赖具体平台的响应字段。",
    "evidence": "agent-failure-convergence.design.md §3，失败重复回归"
  }
]
```

### Log

- [2026-12-07] created
- [2026-12-07] 失败场景专用：删除成功调用/结果重复检测，复用 failure state；交替失败累计；收尾带 repeat_count。成功轮询/重读不再触发停止。
- [2026-12-06T17:20:36.911Z] reopen: E2E finalization wording and fake-platform scenario message
- [2026-12-07T06:21:50.803Z] reopen: Failure-only convergence, message_key, contract review fixes
- [2026-12-07T06:28:13.710Z] reopen: Failure-only convergence, message_key, review fixes

### Verification

- 尚未执行
- 2026-12-06T16:59:13.104Z PASS commands=1/1 executed=1 deduped=0 elapsed=3760ms tests=c0d35c7928c8 head=aa8ed42f1858 dirty=1
  - generic-repetition-convergence PASS exit=0
- 2026-12-06T17:20:45.482Z PASS commands=1/1 executed=1 deduped=0 elapsed=3749ms tests=c0d35c7928c8 head=aa8ed42f1858 dirty=1
  - generic-repetition-convergence PASS exit=0
- 2026-12-07T06:21:54.788Z PASS commands=1/1 executed=1 deduped=0 elapsed=3759ms tests=c0d35c7928c8 head=aa8ed42f1858 dirty=1
  - generic-repetition-convergence PASS exit=0
- 2026-12-07T06:28:17.616Z PASS commands=1/1 executed=1 deduped=0 elapsed=3690ms tests=c0d35c7928c8 head=aa8ed42f1858 dirty=1
  - generic-repetition-convergence PASS exit=0
## TASK-002: 收尾暴露真实阻塞与直白原因

- **Status**: done
- **Depends**: TASK-001
- **Source**: agent-failure-convergence.design.md#4-错误感知与用户收尾
- **Scenarios**: S-01, S-03, S-04, E-01
- **Spec-Refs**: arch/harness-arch, platform/harness-project-platform, secret/harness-secret, snapshot/harness-snapshot
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/finalization, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, packages/agent-core/src/muad_agent_core/failures.py, packages/agent-core/src/muad_agent_core/messages.py, packages/contracts/src/muad_contracts/agent_error.py, config/agent-messages.yaml, scripts/check_agent_message_hardcode.py, tests/agent_core/test_agent_messages.py, tests/agent_runtime/test_finalization_facts.py, tests/agent_runtime/test_finalization_render.py, tests/agent_runtime/test_run_service.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "failure-finalization-blocks",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_runtime/test_finalization_facts.py", "tests/agent_runtime/test_finalization_render.py", "tests/agent_runtime/test_run_service.py", "tests/agent_core/test_agent_messages.py"],
    "timeout": 180,
    "parallel": false
  }
]
```

### Description

预算、期限、无进展和正常完成收尾都从已持久化事实生成用户可见阻塞：显示提示、直白原因和下一步；原始平台报文、技术码留在运行详情。正常完成仍有未解决失败时由宿主追加披露，不信任模型一定会写。

### Checklist

- [x] 预算停止带“阻塞”和直白原因，不再只报轮次。
- [x] 无进展/失败重复收尾展示平台返回的 code/message、同类失败次数；未知场景走统一兜底，不按平台码做分类。
- [x] 正常完成仍有未解决失败时追加补充说明。
- [x] 用户正文可以出现平台业务码（数字或平台字符串）和消息；Agent 内部错误码、原始报文和完整诊断只在技术详情/运行记录。
- [x] 收尾模板与失败码族文案统一从 `config/agent-messages.yaml` 读取，代码只保留目录键；`scripts/check_agent_message_hardcode.py` 阻止新增 `_pick` 和内联中文文案，英文 key 由目录完整性测试覆盖。
- [x] 平台/Skill 错误由 Skill 适配层归一化为 `AgentErrorEnvelope`；agent-runtime 只读 `error.platform.code/message`、`message_key` 或安全 `message`，不再递归猜平台 JSON、文本或 HTML。
- [x] `message_key` 按 Run locale 从 `config/agent-messages.yaml` 解析；未登记 key 回退安全 `message`。
- [x] `RunService._append_pending_failure` 有方法级追加/去重用例。
- [x] 非标准响应（HTML/纯文本/空 body/嵌套结构）由 Skill 适配层兜底；新增假平台场景 `html_error`、`text_error`、`empty_body`，不要求框架认识平台码。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "arch/harness-arch",
    "rule": "预算、期限、无进展和正常完成收尾必须包含实际阻塞的直白原因；原始平台报文、完整技术码和诊断只进入运行详情。",
    "evidence": "agent-failure-convergence.design.md §4，预算/无进展/正常完成收尾回归"
  },
  {
    "id": "DELTA-002",
    "op": "update",
    "target": "i18n/harness-i18n",
    "ref": "RULE-i18n-001",
    "before": "后端错误消息与前端页面必须支持 zh-CN/en-US；新增业务仅新增配置/词条，不改框架代码；语言经 `X-Locale`/`Accept-Language` 协商。Agent 的默认回复语言取平台设置 locale.default_locale，当前用户消息的显式语言要求优先，用户 memory 的 language 偏好次之；工具/平台错误码必须同时提供 zh-CN/en-US 直白描述，错误码本身不翻译，未知码必须有通用描述与回退；API/入口错误仍只用 config/api-messages.yaml，Agent 失败收尾的码族描述可由 agent-core 维护。",
    "rule": "后端错误消息与前端页面必须支持 zh-CN/en-US；新增业务仅新增配置/词条，不改框架代码；语言经 `X-Locale`/`Accept-Language` 协商。Agent 的默认回复语言取平台设置 locale.default_locale，当前用户消息的显式语言要求优先，用户 memory 的 language 偏好次之；工具/平台错误码必须同时提供 zh-CN/en-US 直白描述，错误码本身不翻译，未知码必须有通用描述与回退；API/入口错误仍只用 config/api-messages.yaml；Agent 失败收尾的模板文案与码族描述统一从 config/agent-messages.yaml 读取，代码只保留目录键，不得在 agent-runtime/agent-core 内联中英文文案。",
    "evidence": "config/agent-messages.yaml、scripts/check_agent_message_hardcode.py；scenarios.md S-12"
  },
  {
    "id": "DELTA-003",
    "op": "add",
    "target": "arch/harness-arch",
    "rule": "Skill/平台适配层必须把任意平台错误归一化为 AgentErrorEnvelope（通用 code、安全 message、可选 platform.code/message）；agent-runtime 只展示归一化后的 platform 或 message，不得递归猜测平台响应结构，也不得识别平台/Skill 专属错误码。",
    "evidence": "packages/contracts/src/muad_contracts/agent_error.py；scenarios.md S-13"
  }
]
```

### Log

- [2026-12-07] created
- [2026-12-06T17:20:36.952Z] reopen: E2E finalization wording and fake-platform scenario message
- [2026-12-07T01:08:36.966Z] reopen: E2E WeCom false parameter cause fixed; structured error envelope only
- [2026-12-07T02:56:48.855Z] reopen: Skill 0.1.4 events-only and multi-failure finalization
- [2026-12-07T04:09:03.008Z] reopen: Platform exception matrix: next-step wording, pagination scenarios, skill 0.1.6
- [2026-12-07T04:13:50.109Z] reopen: Add 401 login-expired scenario and next-step wording
- [2026-12-07] A 方案：删除 `_failure_next_step`/`_plain_cause` 场景分类，平台 code/message 原样展示，未知场景统一兜底；S-12 run `07e121eb-e527-43bc-b186-f0e2bbc73dd1` 验证未登记 `7777` 不需要改 agent。
- [2026-12-07] i18n 收口：新增 `config/agent-messages.yaml`，`render.py` 模板与 `failures.py` 码族描述迁移为目录键；新增 `scripts/check_agent_message_hardcode.py`、Makefile/CI 门禁和 `tests/agent_core/test_agent_messages.py`。
- [2026-12-07] 错误契约归一化：新增 `AgentErrorEnvelope`；Skill 0.1.10 把 9002/401/403/非 JSON/空 body 归一化为通用 `SKILL_EXECUTION_FAILED` + `platform` + `message_key`；agent-runtime 删除递归平台 JSON 猜测和 `MSSP_` 前缀，只读归一化封套，并按 Run locale 解析 `message_key`。假平台新增 `html_error`/`text_error`/`empty_body`。结果见 S-13。
- [2026-12-07T04:35:35.666Z] reopen: A plan: show platform code/message with one generic fallback
- [2026-12-07T04:59:27.815Z] reopen: Migrate finalization/failure copy to config/agent-messages.yaml
- [2026-12-07T05:01:28.923Z] reopen: Validate agent message catalog at startup
- [2026-12-07T05:21:05.493Z] reopen: Normalized AgentErrorEnvelope and non-standard platform responses
- [2026-12-07T06:21:50.846Z] reopen: Failure-only convergence, message_key, contract review fixes
- [2026-12-07T06:23:04.073Z] reopen: Add static skill message-key catalog check
- [2026-12-07T06:28:13.751Z] reopen: Failure-only convergence, message_key, review fixes

### Verification

- 尚未执行
- 2026-12-06T16:59:38.931Z PASS commands=1/1 executed=1 deduped=0 elapsed=19642ms tests=16d3909943af head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-06T17:21:04.466Z PASS commands=1/1 executed=1 deduped=0 elapsed=18884ms tests=16d3909943af head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T01:08:56.182Z PASS commands=1/1 executed=1 deduped=0 elapsed=19074ms tests=16d3909943af head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T02:57:09.326Z PASS commands=1/1 executed=1 deduped=0 elapsed=20328ms tests=16d3909943af head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T04:09:25.034Z PASS commands=1/1 executed=1 deduped=0 elapsed=21843ms tests=16d3909943af head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T04:14:13.215Z PASS commands=1/1 executed=1 deduped=0 elapsed=22911ms tests=16d3909943af head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T04:35:57.963Z PASS commands=1/1 executed=1 deduped=0 elapsed=22138ms tests=16d3909943af head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T04:59:31.377Z PASS commands=1/1 executed=1 deduped=0 elapsed=3423ms tests=9c46d608f6d4 head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T05:01:32.300Z PASS commands=1/1 executed=1 deduped=0 elapsed=3231ms tests=9c46d608f6d4 head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T05:21:08.925Z PASS commands=1/1 executed=1 deduped=0 elapsed=3279ms tests=9c46d608f6d4 head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T06:21:59.390Z PASS commands=1/1 executed=1 deduped=0 elapsed=4494ms tests=e80b70ea45df head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T06:23:08.694Z PASS commands=1/1 executed=1 deduped=0 elapsed=4519ms tests=e80b70ea45df head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
- 2026-12-07T06:28:22.141Z PASS commands=1/1 executed=1 deduped=0 elapsed=4421ms tests=e80b70ea45df head=aa8ed42f1858 dirty=1
  - failure-finalization-blocks PASS exit=0
## TASK-003: 假平台具名失败场景

- **Status**: done
- **Depends**: TASK-001
- **Source**: agent-failure-convergence.design.md#5-平台与测试边界
- **Scenarios**: S-05
- **Spec-Refs**: test/harness-test, platform/harness-project-platform
- **Paths**: tools/fake-business-platform, tests/tools/test_fake_mssp_platform.py, tests/tools/test_fake_mssp_scenarios.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "fake-platform-failure-scenarios",
    "argv": ["uv", "run", "pytest", "-q", "tests/tools/test_fake_mssp_platform.py", "tests/tools/test_fake_mssp_scenarios.py"],
    "timeout": 180,
    "parallel": false
  }
]
```

### Description

在假平台维护具名失败场景：HTTP 拒绝、HTTP 非 200 + 零码、200 + 9002、缺码、非法码、结构异常、后续页失败、延迟。`POST /__control/faults` 用 `scenario` 选择并允许覆盖 path/company/offset/times；`GET /__fixtures` 列出场景。MSSP/MSSW 模式共用；生产代码不 import 假平台。

### Checklist

- [x] 场景数据在 `fixtures/failure-scenarios.json`，不在 Runtime/contracts。
- [x] 控制面支持场景名、覆盖和复位。
- [x] MSSP/MSSW 模式均可选同一套场景。
- [x] 请求计数可核对命中页和未命中。

### Spec Delta

```json
[]
```

### Log

- [2026-12-07] created
- [2026-12-06T17:20:36.990Z] reopen: E2E finalization wording and fake-platform scenario message
- [2026-12-07T04:09:03.050Z] reopen: Platform exception matrix: next-step wording, pagination scenarios, skill 0.1.6
- [2026-12-07T04:13:50.152Z] reopen: Add 401 login-expired scenario and next-step wording
- [2026-12-07T06:21:50.885Z] reopen: Failure-only convergence, message_key, contract review fixes
- [2026-12-07T06:28:13.789Z] reopen: Failure-only convergence, message_key, review fixes

### Verification

- 尚未执行
- 2026-12-06T16:59:57.180Z PASS commands=1/1 executed=1 deduped=0 elapsed=18143ms tests=90d794f4c4d7 head=aa8ed42f1858 dirty=1
  - fake-platform-failure-scenarios PASS exit=0
- 2026-12-06T17:21:26.541Z PASS commands=1/1 executed=1 deduped=0 elapsed=17343ms tests=90d794f4c4d7 head=aa8ed42f1858 dirty=1
  - fake-platform-failure-scenarios PASS exit=0
- 2026-12-07T04:09:44.528Z PASS commands=1/1 executed=1 deduped=0 elapsed=19355ms tests=90d794f4c4d7 head=aa8ed42f1858 dirty=1
  - fake-platform-failure-scenarios PASS exit=0
- 2026-12-07T04:14:31.083Z PASS commands=1/1 executed=1 deduped=0 elapsed=17747ms tests=90d794f4c4d7 head=aa8ed42f1858 dirty=1
  - fake-platform-failure-scenarios PASS exit=0
- 2026-12-07T06:22:16.799Z PASS commands=1/1 executed=1 deduped=0 elapsed=17301ms tests=90d794f4c4d7 head=aa8ed42f1858 dirty=1
  - fake-platform-failure-scenarios PASS exit=0
- 2026-12-07T06:28:39.354Z PASS commands=1/1 executed=1 deduped=0 elapsed=17108ms tests=90d794f4c4d7 head=aa8ed42f1858 dirty=1
  - fake-platform-failure-scenarios PASS exit=0
## TASK-004: 原事故回归与生产代码清理

- **Status**: done
- **Depends**: TASK-001, TASK-002, TASK-003
- **Source**: agent-failure-convergence.design.md#7-验证
- **Scenarios**: S-01, S-02, S-03, S-04, E-01
- **Spec-Refs**: arch/harness-arch, test/harness-test, secret/harness-secret
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application, packages/platform-sdk/src/muad_platform_sdk, packages/agent-core/src/muad_agent_core/agent, tests/agent_core/test_runner.py, tests/agent_runtime/test_finalization_render.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "failure-convergence-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_runner.py", "tests/agent_runtime/test_finalization_render.py", "tests/agent_worker/test_local_report_skill.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

用 Run `7aa2d2dd-fbd1-474b-9da9-0253cdf7545b` 的同型样本回归：workspace 反复返回 `code=9002`，伴随资源缺失和参数错误时，Run 在重复阈值内停止，最终正文展示平台返回的 code/message 和统一兜底下一步。确认 `target=mssp`、`mssp_queries` admission 字段、MSSP 查询契约和 platform-sdk 专用改动已移除。

### Checklist

- [x] 删除 `target=mssp`、`mssp_queries`、MSSP 契约和 Runtime 分支。
- [x] 假平台场景保留，生产无平台响应 schema 假设。
- [x] 重复 9002 样本在少量重复内停止。
- [x] 最终正文可见阻塞；技术码在运行详情。

### Spec Delta

```json
[]
```

### Log

- [2026-12-07] created
- [2026-12-07] 按 A 方案收敛 agent 收尾：删除 `_failure_next_step` 和 `_plain_cause` 的场景分类，只展示结构化错误封套里的平台 code/message，下一步统一为“请根据返回的信息处理；若持续失败，请联系管理员查看运行记录”；未知 `7777` 场景 run `07e121eb-e527-43bc-b186-f0e2bbc73dd1` 未改 agent 即可展示。结果见 scenarios.md S-12。
- [2026-12-07] 平台异常矩阵：Skill 0.1.7 区分 401 登录态与 403 权限，增加分页完整性校验和缺少业务码文案；假平台增加 `9003` 事件分页客户、`http_unauthorized`/`event_total_conflict` 场景，并把 `page_*` 故障改到第 2 页（offset 100）；WebChat 验证 401/403/503/9001/9002/缺 code/结构异常/总数冲突/第 2 页 503/第 2 页 9002/空数据共 11 种，收尾文案按失败类型给下一步。结果见 scenarios.md S-11。
- [2026-12-07] 企微 UI 重新测试：Skill 0.1.5 支持客户名称解析 + `events-only`；干净会话“fluxion测试02”原始问法 run `a9c4f961-6534-4732-a051-79f35315ac9e` 最终正文显示 `平台取数失败`、`code=9002（权限不足）` 和下一步，无 Agent 内部码。
- [2026-12-07] Skill 0.1.4：`daily-duty-report-mssp-local` 增加 `--events-only`，只输出客户/日期/事件总数/二级类型；原始问法 run `3af2aad4-3c9e-43f0-b64d-9868d7319156` 最终正文显示 `code=9002（权限不足）`。
- [2026-12-07] 真实企微 UI E2E：通过 AppleScript/System Events 在“fluxion测试”会话发送；run `2fc80a7d-ef8e-4108-afe6-c5ff703555f1` 对客户 1002 返回 `code=9002（权限不足）`。同时修复重复 `load_skill` 被误判为参数错误的 false positive（只解析结构化错误封套）。
- [2026-12-07] 企微 E2E：run `b053897b-2300-48b9-b303-104082831ccc`（失败收敛）、`e09ea5ca-5016-460e-a4f3-a56b2fa28d61`（正常回复）、`4ebf451a-8a7f-4472-9138-5013f0a256ec`（无 code）经本地企微协议探针 + 真实 Connector/Gateway/Runtime；测试后 Connector 已恢复真实企微连接。
- [2026-12-07] E2E（kimi-webbridge + dev）：run `87a9124d-fd2e-4066-be42-1918e31678f3` 在 workspace 重复 9002 时第 2 次停止；run `e4b5c331-8e8c-4ee3-b5eb-f21c061b96b4` 由模型自行说明 9002，无死循环。结果见 scenarios.md“本次验收记录”。
- [2026-12-06T17:20:37.030Z] reopen: E2E finalization wording and fake-platform scenario message
- [2026-12-07T01:08:37.008Z] reopen: E2E WeCom false parameter cause fixed; structured error envelope only
- [2026-12-07T02:56:48.899Z] reopen: Skill 0.1.4 events-only and multi-failure finalization
- [2026-12-07T04:09:03.088Z] reopen: Platform exception matrix: next-step wording, pagination scenarios, skill 0.1.6
- [2026-12-07T04:13:50.193Z] reopen: Add 401 login-expired scenario and next-step wording
- [2026-12-07T04:35:35.709Z] reopen: A plan: show platform code/message with one generic fallback
- [2026-12-07T04:59:27.855Z] reopen: Migrate finalization/failure copy to config/agent-messages.yaml
- [2026-12-07T05:01:28.967Z] reopen: Validate agent message catalog at startup
- [2026-12-07T05:21:05.538Z] reopen: Normalized AgentErrorEnvelope and non-standard platform responses
- [2026-12-07T06:21:50.928Z] reopen: Failure-only convergence, message_key, contract review fixes
- [2026-12-07T06:28:13.827Z] reopen: Failure-only convergence, message_key, review fixes

### Verification

- 尚未执行
- 2026-12-06T17:00:09.301Z PASS commands=1/1 executed=1 deduped=0 elapsed=7735ms tests=e4e0e58744db head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-06T17:21:34.408Z PASS commands=1/1 executed=1 deduped=0 elapsed=7760ms tests=e4e0e58744db head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-07T01:09:03.815Z PASS commands=1/1 executed=1 deduped=0 elapsed=7525ms tests=e4e0e58744db head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-07T02:57:17.015Z PASS commands=1/1 executed=1 deduped=0 elapsed=7585ms tests=e4e0e58744db head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-07T04:09:56.464Z PASS commands=1/1 executed=1 deduped=0 elapsed=11823ms tests=50cbbd74ecc5 head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-07T04:14:42.899Z PASS commands=1/1 executed=1 deduped=0 elapsed=11704ms tests=50cbbd74ecc5 head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-07T04:36:09.630Z PASS commands=1/1 executed=1 deduped=0 elapsed=11558ms tests=50cbbd74ecc5 head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-07T04:59:43.412Z PASS commands=1/1 executed=1 deduped=0 elapsed=11933ms tests=50cbbd74ecc5 head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-07T05:01:44.053Z PASS commands=1/1 executed=1 deduped=0 elapsed=11643ms tests=50cbbd74ecc5 head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-07T05:21:20.760Z PASS commands=1/1 executed=1 deduped=0 elapsed=11733ms tests=50cbbd74ecc5 head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-07T06:22:25.491Z PASS commands=1/1 executed=1 deduped=0 elapsed=8578ms tests=f97c332f86d1 head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
- 2026-12-07T06:28:47.656Z PASS commands=1/1 executed=1 deduped=0 elapsed=8197ms tests=f97c332f86d1 head=aa8ed42f1858 dirty=1
  - failure-convergence-regression PASS exit=0
