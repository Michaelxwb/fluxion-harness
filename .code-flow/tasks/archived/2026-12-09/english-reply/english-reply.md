---
{"version":1,"requirement":"english-reply"}
---
# 英文场景回复修复任务

**问题清单 08 · HTTP 422 参数校验失败**（归入现有 FEAT-08）。清单已复现 HTTP 层，聊天窗口的实际输出待验证。TASK-002 负责上游中文错误的渠道回执，TASK-005 负责 API 语言协商，TASK-006 在 TASK-005 完成后负责浏览器请求和可见反馈。三个环节均有验证记录后，再按 E-04 联验。依据见[问题清单](../../../../../docs/issues/english-reply-issues.md)。

统一使用仓库测试环境。TASK-002 的专项文件从原工作区用例复用并扩展，其余声明指向现有测试模块，实施时在对应模块补充断言。涉及前端构建依赖的用例须实际执行，跳过项单独记录。全部 TASK 完成后提交完整功能与代码评审，并按已确认的场景进行人工验收。

## TASK-001: 网关过载与租户语言回退

- **Status**: done
- **Depends**:
- **Source**: english-reply.backend.design.md#语言来源与故障处理
- **Scenarios**: E-03
- **Spec-Refs**: im/harness-im, i18n/harness-i18n, test/harness-test
- **Paths**: apps/im-gateway/**, config/api-messages.yaml, tests/gateway/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/gateway/test_delivery_locale_fallback.py",
      "tests/gateway/test_inbound_concurrency.py",
      "tests/gateway/test_inbound.py"
    ],
    "timeout": 300
  }
]
```

### Description

FEAT-04、05。由可信路由取得租户，在入站与终态共享最近有效语言。过载处理限制同路由并发查询，沿用既有繁忙指标和重发语义。

### Checklist

- [x] 用两个租户、两个实例和乱序 revision 验证隔离、恢复及更新。首次无可信值时核对目录默认与告警。
- [x] 触发真实入站拒绝与空正文终态，断言渠道实际发出的中英文；有正文的终态直接投递。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "im/harness-im",
    "ref": "RULE-012",
    "before": "所有用户可见固定文案（任务受理、停止、断流、附件回执等）必须按回复 locale 从 config/api-messages.yaml 的 activity_messages 模板取，不得硬编码中文；终态正文为空时才读取租户 locale 兜底，读取失败回落目录默认并留 warning。",
    "rule": "所有用户可见固定文案（任务受理、停止、断流、附件回执等）必须按回复 locale 从 config/api-messages.yaml 的 activity_messages 模板取，不得硬编码中文；终态正文为空时才读取租户 locale 兜底，设置读取失败时，入站错误与空正文终态优先使用同一租户最近有效语言，无可信语言线索时使用目录默认并留 warning。",
    "evidence": "已确认 PRD FEAT-05，场景 E-03。"
  }
]
```

### Log

- [2026-12-09] 创建，待任务拆解评审。
- [2026-12-09T03:40:58.839Z] started tests=5948725f7ce7

### Verification

- 尚未执行。
- 2026-12-09T04:01:03.869Z PASS commands=1/1 executed=1 deduped=0 elapsed=14387ms tests=5948725f7ce7 head=1e9f1dc758df dirty=1
  - regression PASS exit=0
## TASK-002: 附件拒收与上游错误回执

- **Status**: done
- **Depends**: TASK-001
- **Source**: english-reply.backend.design.md#错误与附件
- **Scenarios**: E-01, B-01, E-04
- **Spec-Refs**: im/harness-im, api/harness-api, i18n/harness-i18n, test/harness-test
- **Paths**: packages/contracts/**, packages/api-kit/**, packages/im-core/**, apps/im-connector/**, apps/im-gateway/**, apps/agent-runtime/**, config/api-messages.yaml, tests/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/gateway/test_english_reply_policy.py",
      "tests/gateway/test_inbound_batch_failure.py",
      "tests/gateway/test_inbound_attachment_flow.py",
      "tests/test_attachment_contract.py"
    ],
    "timeout": 300
  }
]
```

### Description

FEAT-02、07。透传允许公开的结构化错误参数，按回复语言重新渲染；旧响应只从已知模板提取可信值。类型随对应失败项送达回执渲染处。

### Checklist

- [x] 在新 worktree 复用并增强原网关专项。经 HTTP 错误信封和仅有已渲染文字的分支分别验证不同真实上限及无法取值的兜底。
- [x] 验证类型存在和缺失的单项、部分接收及整批重发，检查数量、类型、重发指引与无裸占位符；覆盖既有附件原因。
- [x] 清单 08：在 test_english_reply_policy.py 输入真实 HTTP 错误信封形状（422、COMMON_VALIDATION_ERROR、中文 msg），经网关错误处理后断言渠道实际发出的整句。英文为 Request validation failed，中文为“请求参数校验失败”。复用本任务的按错误码渲染路径。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] 创建，待任务拆解评审。
- [2026-12-09T04:01:18.688Z] started tests=d90f6974b389

### Verification

- 尚未执行。
- 2026-12-09T04:04:29.962Z PASS commands=1/1 executed=1 deduped=0 elapsed=8950ms tests=d90f6974b389 head=1e9f1dc758df dirty=1
  - regression PASS exit=0
## TASK-003: Runtime 平台失败正文

- **Status**: done
- **Depends**:
- **Source**: english-reply.backend.design.md#错误与附件
- **Scenarios**: E-02, S-01
- **Spec-Refs**: i18n/harness-i18n, snapshot/harness-snapshot, test/harness-test
- **Paths**: apps/agent-runtime/**, packages/agent-core/**, config/agent-messages.yaml, tests/agent_runtime/**, tests/agent_core/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_finalization_render.py",
      "tests/agent_runtime/test_finalization_funnel.py",
      "tests/agent_core/test_memory_language.py"
    ],
    "timeout": 300
  }
]
```

### Description

FEAT-03。由归一化原因或已知映射渲染平台失败原因，保留原始业务码。历史偏好与当前轮覆盖作为既有行为回归。

### Checklist

- [x] 核对中英文完整最终正文，覆盖 9002、未知码、技术详情开关和阻断说明。
- [x] 回归当前轮明确语言、历史偏好及平台默认优先级。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] 创建，待任务拆解评审。
- [2026-12-09T04:05:01.323Z] started tests=eb5aaa806713

### Verification

- 尚未执行。
- 2026-12-09T04:06:24.443Z FAIL commands=0/1 executed=1 deduped=0 elapsed=2072ms tests=eb5aaa806713 head=1e9f1dc758df dirty=1
  - regression FAIL exit=4
- 2026-12-09T04:10:13.836Z FAIL commands=0/1 executed=1 deduped=0 elapsed=93799ms tests=eb5aaa806713 head=1e9f1dc758df dirty=1
  - regression FAIL exit=1
- 2026-12-09T04:15:32.222Z PASS commands=1/1 executed=1 deduped=0 elapsed=75794ms tests=eb5aaa806713 head=1e9f1dc758df dirty=1
  - regression PASS exit=0
## TASK-004: 计划与记忆的双语确认

- **Status**: done
- **Depends**:
- **Source**: english-reply.backend.design.md#计划与记忆确认
- **Scenarios**: S-03
- **Spec-Refs**: api/harness-api, memory/harness-memory, i18n/harness-i18n, test/harness-test
- **Paths**: apps/agent-runtime/**, config/api-messages.yaml, tests/agent_runtime/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_draft_authorization.py",
      "tests/agent_runtime/test_scheduled_v2_draft_events.py",
      "tests/agent_runtime/test_memory_redesign_confirmation.py::test_b15_gateway_short_verb_consumes_the_only_pending_confirmation",
      "tests/agent_runtime/test_memory_redesign_resume.py",
      "tests/agent_runtime/test_memory_redesign_proposals.py"
    ],
    "timeout": 300
  }
]
```

### Description

FEAT-06。让提示、文本解析和 WebChat 选项使用一致的中英文操作词，关联原预览或提案。

### Checklist

- [x] 逐字使用预览与记忆提示的操作词，验证接受与拒绝的持久状态及既有授权、有效期约束。
- [x] 回归大小写、标点、带提案 ID、旧中文选项；无效输入可澄清并继续。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] 创建，待任务拆解评审。
- [2026-12-09T04:08:24.729Z] started tests=0237962d13fe

### Verification

- 尚未执行。
- 2026-12-09T04:17:59.148Z PASS commands=1/1 executed=1 deduped=0 elapsed=100951ms tests=75e9e81c62e4 head=1e9f1dc758df dirty=1 tests-changed
  - regression PASS exit=0
## TASK-005: WebChat 入口语言与错误协商

- **Status**: done
- **Depends**:
- **Source**: english-reply.backend.design.md#webchat-契约与验证
- **Scenarios**: S-02, E-04
- **Spec-Refs**: im/harness-im, api/harness-api, i18n/harness-i18n, test/harness-test
- **Paths**: packages/contracts/**, apps/console-platform/backend/**, apps/im-gateway/**, tests/contracts/**, tests/console_platform/**, tests/gateway/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/contracts/test_capacity_webchat_webchat_schema.py",
      "tests/acceptance/test_foundation_api_envelope.py",
      "tests/console_platform/test_capacity_webchat_webchat_entry.py",
      "tests/gateway/test_capacity_webchat_webchat_resource_api.py::test_b252_entries_list_projects_only_enabled_authorized_webchat_entries",
      "tests/gateway/test_capacity_webchat_webchat_resource_api.py::test_invalid_chat_message_uses_reply_locale",
      "tests/gateway/test_capacity_webchat_upload_gateway.py",
      "tests/gateway/test_capacity_webchat_gateway_admission.py"
    ],
    "timeout": 300
  }
]
```

### Description

FEAT-08 服务端。已授权入口提供所属租户的 reply_locale；用真实聊天 HTTP 入口验证错误语言协商。

### Checklist

- [x] 验证入口身份与语言来源，保持既有授权和拒绝结果。
- [x] 分别请求上传与发送错误，断言两种语言的 msg、状态与业务码，覆盖显式头优先。
- [x] 清单 08：向整数参数提交 abc，断言四组 HTTP 响应均为数值状态 422、业务码 COMMON_VALIDATION_ERROR。无语言头及 X-Locale 中文与 Accept-Language 英文冲突时，Content-Language 为 zh-CN，msg 为“请求参数校验失败”；仅 X-Locale 英文或仅 Accept-Language 英文时为 en-US 和 Request validation failed。另用真实聊天入口的无效载荷验证该契约。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] 创建，待任务拆解评审。
- [2026-12-09T04:14:30.991Z] started tests=55d8d7c237f1

### Verification

- 尚未执行。
- 2026-12-09T04:20:09.694Z FAIL commands=0/1 executed=1 deduped=0 elapsed=92157ms tests=22b0a5a91691 head=1e9f1dc758df dirty=1 tests-changed
  - regression FAIL exit=1
- 2026-12-09T04:25:22.277Z PASS commands=1/1 executed=1 deduped=0 elapsed=71322ms tests=22b0a5a91691 head=1e9f1dc758df dirty=1 tests-changed
  - regression PASS exit=0
## TASK-006: WebChat 上传、聊天错误与页面语言

- **Status**: done
- **Depends**: TASK-005
- **Source**: english-reply.frontend.design.md#组件与数据流
- **Scenarios**: S-02, E-04
- **Spec-Refs**: frontend/harness-frontend, ui/harness-ui, i18n/harness-i18n, test/harness-test
- **Paths**: apps/console-platform/frontend/**, tests/frontend/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/frontend/test_capacity_webchat_composer_uploads.py",
      "tests/frontend/test_capacity_webchat_chat_transport.py",
      "tests/frontend/test_capacity_webchat_chat_route.py",
      "tests/frontend/test_capacity_webchat_webchat_i18n.py"
    ],
    "timeout": 300
  }
]
```

### Description

FEAT-08 浏览器端。由入口快照为每次操作固定语言，复用上传与发送时的请求选项。沿用现有错误展示位置。

### Checklist

- [x] 验证两组相反语言下的扩展名与大小预检、上传和发送请求头、服务端 msg 与挂载组件可见文本，以及普通 UI 请求。
- [x] 覆盖同一操作重试、切换入口及迟到响应；按 S-02、E-04 准备真实浏览器人工验收。
- [x] 清单 08 / E-04：在中文页面、英文 Bot 下触发能到达服务端的无效聊天请求，记录实际请求头、响应的 422 / COMMON_VALIDATION_ERROR / Content-Language / msg，以及用户可见的完整提示。分别验证聊天请求携带英文头、上游已返回中文 msg 两条路径，最终均显示 Request validation failed。对调页面与 Bot 语言后，最终显示“请求参数校验失败”。自动化断言挂载后可见文本，人工验收保留网络记录和聊天截图。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] 创建，待任务拆解评审。
- [2026-12-09T04:25:35.899Z] started tests=fba1f07076f9

### Verification

- 尚未执行。
- 2026-12-09T04:28:00.047Z FAIL commands=0/1 executed=1 deduped=0 elapsed=59232ms tests=fba1f07076f9 head=1e9f1dc758df dirty=1
  - regression FAIL exit=1
- 2026-12-09T04:37:36.185Z PASS commands=1/1 executed=1 deduped=0 elapsed=50648ms tests=fba1f07076f9 head=1e9f1dc758df dirty=1
  - regression PASS exit=0
