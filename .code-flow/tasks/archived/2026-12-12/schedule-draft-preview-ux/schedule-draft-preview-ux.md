---
{"version":1,"requirement":"schedule-draft-preview-ux"}
---

# 定时任务预览、执行与结果诊断

本人企微为常规推送场景。多目标只覆盖已有授权边界。执行工具统一归 packages/agent-tools，按 agent-tools-package 的单工厂方案接入。声明测试在隔离环境执行，真实浏览器、企微和业务文件由同目录 scenarios 人工核验。

## TASK-001: 共享 execute 工厂与两端工作区平台适配

- **Status**: done
- **Depends**:
- **Source**: schedule-draft-preview-ux.backend.design.md#3. 平台访问与失败事实 · FEAT-04
- **Scenarios**: S-03, E-02
- **Spec-Refs**: arch/harness-arch#RULE-001, platform/harness-project-platform, secret/harness-secret, snapshot/harness-snapshot, worker/harness-worker, artifact/harness-skill, test/harness-test
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/**, packages/agent-tools/src/muad_agent_tools/ports.py, tests/architecture/test_agent_tools_boundaries.py, tests/architecture/test_import_direction.py, apps/agent-worker/src/muad_agent_worker/application/agentic/**, apps/agent-worker/src/muad_agent_worker/worker/**, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, packages/platform-sdk/src/**, packages/agent-core/src/muad_agent_core/sandbox/**, tests/agent_worker/test_workspace_assembly.py, tests/agent_worker/test_task_egress_authority.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/sdk/test_shared_egress_audit.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/architecture/test_import_direction.py",
      "tests/agent_worker/test_workspace_assembly.py",
      "tests/agent_worker/test_task_egress_authority.py",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/sdk/test_shared_egress_audit.py"
    ],
    "timeout": 240
  }
]
```

### Description

在 packages/agent-tools 的 shared/execute.py 统一定义、校验和分派。按 agent-tools-package §4.2 复用或先行落地同一入口，两个宿主仅注册能力、绑定授权和执行适配。

### Checklist

- [x] 同步切换 Runtime、Worker 并删除重复工具定义。用同一工厂验证 workspace、Skill、draft 能力组合与拒绝路径，保留 Worker tool 参数。平台能力新增与原行为基线分开记录。
- [x] 复用 task_egress 与受信身份装配平台上下文、会话和 broker，保持冻结权限、预算、租约与产物隔离。
- [x] 在现有测试补受控 HTTP 成功、越权、未绑定、计量失败、普通 shell 和 Skill 回归，检验没有凭据泄漏。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T02:12:23.400Z] started tests=f5ab20fb3592

### Verification

- 尚未执行
- 2026-12-13T02:14:57.758Z PASS commands=1/1 executed=1 deduped=0 elapsed=28171ms tests=f5ab20fb3592 head=932223bcabc6 dirty=1
  - schedule-1 PASS exit=0
## TASK-002: 保留命令退出事实与取数阻塞原因

- **Status**: done
- **Depends**: TASK-001
- **Source**: schedule-draft-preview-ux.backend.design.md#3. 平台访问与失败事实 · FEAT-04, schedule-draft-preview-ux.backend.design.md#4. 业务窗口与取数失败 · FEAT-05/06
- **Scenarios**: E-02, B-02, S-03
- **Spec-Refs**: arch/harness-arch#RULE-001, snapshot/harness-snapshot, artifact/harness-skill, worker/harness-worker, test/harness-test
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/**, packages/agent-tools/src/muad_agent_tools/ports.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_runtime/test_workspace_shell_tool.py, apps/agent-worker/src/muad_agent_worker/application/agentic/**, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, packages/agent-core/src/muad_agent_core/prompt/unattended.py, tests/agent_worker/test_workspace_assembly.py, tests/agent_worker/test_scheduled_agent_turn.py, tests/agent_core/test_prompt_unattended_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-2",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/agent_worker/test_workspace_assembly.py",
      "tests/agent_worker/test_scheduled_agent_turn.py",
      "tests/agent_core/test_prompt_unattended_contract.py"
    ],
    "timeout": 240
  }
]
```

### Description

共享 handler 构造 ToolResult，宿主负责脱敏与产物登记。Worker 按共享失败控制处理平台阻塞，区分取数失败、真实零条和用户授权的历史复用。

### Checklist

- [x] 在 shared/execute.py 为两端统一调用 agent-core 的 shell_outcome 保留退出码、截断及脱敏证据。验证 127 可诊断、非零探测不误判、恢复不重复未知操作。
- [x] 回放工作区已有旧表且平台不可用的场景，断言停止业务产出、无替代表并说明原因。覆盖合法诊断附件和授权历史数据，记录自由脚本来源验证边界。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T02:15:02.832Z] started tests=daab6afa9abd

### Verification

- 尚未执行
- 2026-12-13T02:15:34.444Z PASS commands=1/1 executed=1 deduped=0 elapsed=8930ms tests=daab6afa9abd head=932223bcabc6 dirty=1
  - schedule-2 PASS exit=0
## TASK-003: 统一统计窗口和后台交付指令

- **Status**: done
- **Depends**: TASK-002
- **Source**: schedule-draft-preview-ux.backend.design.md#4. 业务窗口与取数失败 · FEAT-05/06
- **Scenarios**: S-01, S-03, E-02, B-02
- **Spec-Refs**: time/harness-time, artifact/harness-skill, snapshot/harness-snapshot, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/time_tools.py, packages/agent-core/src/muad_agent_core/prompt/unattended.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/scheduled_turn.py, apps/agent-worker/src/muad_agent_worker/scheduler/templates.py, apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, tests/agent_runtime/test_time_tools.py, tests/agent_core/test_prompt_unattended_contract.py, tests/agent_worker/test_scheduled_agent_turn.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-3",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_time_tools.py",
      "tests/agent_core/test_prompt_unattended_contract.py",
      "tests/agent_worker/test_scheduled_agent_turn.py",
      "tests/agent_runtime/test_scheduled_v2_intent_tools.py"
    ],
    "timeout": 240
  }
]
```

### Description

复用 current_time 转换带时区时间，保留多轮约束并明确后台产物由平台登记。

### Checklist

- [x] 校验跨年、DST、工作日、延迟启动和 09:00 窗口的请求毫秒值。默认自然日只作参考，无工具权限时不绕过授权。
- [x] 验证四字段与三页签要求传至当次输入，查询时间和生成时间不冒用触发时间。只登记校验后的交付物，不指示后台调用聊天发送工具。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T02:15:38.714Z] started tests=26aba06bdffa

### Verification

- 尚未执行
- 2026-12-13T02:16:02.141Z FAIL commands=0/1 executed=1 deduped=0 elapsed=5870ms tests=26aba06bdffa head=932223bcabc6 dirty=1
  - schedule-3 FAIL exit=1
- 2026-12-13T02:16:16.809Z PASS commands=1/1 executed=1 deduped=0 elapsed=5738ms tests=26aba06bdffa head=932223bcabc6 dirty=1
  - schedule-3 PASS exit=0
## TASK-004: 新建可关闭推送，修改默认继承原投递

- **Status**: done
- **Depends**: TASK-003
- **Source**: schedule-draft-preview-ux.backend.design.md#2.1 投递决策表, schedule-draft-preview-ux.backend.design.md#2.2 从工具入参到修订的唯一解析路径, schedule-draft-preview-ux.backend.design.md#2.3 投递边界和回归断言
- **Scenarios**: B-01, B-04, B-05, E-04
- **Spec-Refs**: worker/harness-worker, api/harness-api, auth/harness-auth, im/harness-im, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/schedule_authoring.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_promotion.py, apps/agent-worker/src/muad_agent_worker/application/schedule*.py, apps/agent-worker/src/muad_agent_worker/application/delivery_routes.py, apps/agent-worker/src/muad_agent_worker/api/schedule_drafts.py, packages/contracts/src/muad_contracts/scheduling.py, tests/agent_runtime/test_schedule_authoring_compiler.py, tests/agent_runtime/test_schedule_promotion.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py, tests/agent_worker/test_schedule_delivery_target.py, tests/agent_worker/test_scheduled_v2_drafts.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_schedule_intent_golden.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-4",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_schedule_authoring_compiler.py",
      "tests/agent_runtime/test_schedule_promotion.py",
      "tests/agent_runtime/test_scheduled_v2_intent_tools.py",
      "tests/agent_worker/test_schedule_delivery_target.py",
      "tests/agent_worker/test_scheduled_v2_drafts.py",
      "tests/agent_worker/test_scheduled_v2_confirm.py",
      "tests/agent_worker/test_schedule_intent_golden.py"
    ],
    "timeout": 240
  }
]
```

### Description

常规目标为本人企微，默认不增加选人流程。显式 NONE 优先，UPDATE 省略时继承完整冻结目标。

### Checklist

- [x] 区分省略与显式关闭，校验入参、请求指纹、预检前解析、持久载荷与回执。覆盖从历史生成、跨入口改时间、恢复推送和绑定失效。
- [x] 比较真实目标，复核权限和版本，验证同渠道变更、冲突回滚与重放，已启动执行保留原目标。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "worker/harness-worker",
    "rule": "更新定时任务时，省略投递设置须继承基准修订的投递意图与目标。显式关闭推送优先于入口默认策略。目标变化须可核对并重新确认。✅ 跨入口只改时间仍保留原目标或不推送。❌ 因当前入口或最近绑定变化自动改投。",
    "evidence": "B-04、B-05、E-04 覆盖主动关闭、跨入口修改及失效目标。"
  }
]
```

### Log

- [2026-12-13] created
- [2026-12-13T02:16:25.320Z] started tests=8e3d5dafee85

### Verification

- 尚未执行
- 2026-12-13T02:17:46.479Z PASS commands=1/1 executed=1 deduped=0 elapsed=45746ms tests=8e3d5dafee85 head=932223bcabc6 dirty=1
  - schedule-4 PASS exit=0
## TASK-005: 统一业务结论与消息交付状态

- **Status**: done
- **Depends**: TASK-004
- **Source**: schedule-draft-preview-ux.backend.design.md#5. 详情、业务与交付读取 · FEAT-03/06, schedule-draft-preview-ux.backend.design.md#2.3 投递边界和回归断言
- **Scenarios**: B-04, B-05, E-03, B-03, E-02
- **Spec-Refs**: worker/harness-worker, artifact/harness-skill, api/harness-api, persistence/harness-data, test/harness-test
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/agent-worker/src/muad_agent_worker/application/task_message_outbox.py, apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/agent-worker/src/muad_agent_worker/application/task_service.py, apps/agent-worker/src/muad_agent_worker/delivery/**, packages/contracts/src/muad_contracts/**, apps/console-platform/backend/src/muad_console_platform/**, tests/agent_worker/test_scheduled_v2_read_api.py, tests/agent_worker/test_task_message_outbox.py, tests/agent_worker/test_scheduled_v2_delivery.py, tests/console_tasks/test_scheduled_v2_console_api.py, tests/gateway/test_scheduled_v2_task_center.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-5",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_scheduled_v2_read_api.py",
      "tests/agent_worker/test_task_message_outbox.py",
      "tests/agent_worker/test_scheduled_v2_delivery.py",
      "tests/console_tasks/test_scheduled_v2_console_api.py",
      "tests/gateway/test_scheduled_v2_task_center.py"
    ],
    "timeout": 240
  }
]
```

### Description

扩展 FireItem 和 ExecutionDetail 的业务结果与交付摘要。分页批读当次事实，向导出复用状态映射。

### Checklist

- [x] 分别覆盖纯文本、附件、父任务、部分交付、缺回执、已转交、取消和配置冲突。保留问题正文及合法附件。
- [x] 验证 NONE 下无结果发件箱、推送、聊天通知或未读，任务中心能取结果。no_change 仅抑制正文。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T02:32:07.994Z] started tests=3eb8f5e62ad8

### Verification

- 尚未执行
- 2026-12-13T02:35:29.596Z FAIL commands=0/1 executed=1 deduped=0 elapsed=49443ms tests=3eb8f5e62ad8 head=932223bcabc6 dirty=1
  - schedule-5 FAIL exit=1
- 2026-12-13T02:36:23.898Z FAIL commands=0/1 executed=1 deduped=0 elapsed=48120ms tests=3eb8f5e62ad8 head=932223bcabc6 dirty=1
  - schedule-5 FAIL exit=1
- 2026-12-13T02:37:29.719Z PASS commands=1/1 executed=1 deduped=0 elapsed=46850ms tests=3eb8f5e62ad8 head=932223bcabc6 dirty=1
  - schedule-5 PASS exit=0
## TASK-006: 修正 Task 链路导出与诊断

- **Status**: done
- **Depends**: TASK-005
- **Source**: schedule-draft-preview-ux.backend.design.md#6. 导出与诊断 · FEAT-07
- **Scenarios**: B-03, E-02, E-03, S-03
- **Spec-Refs**: worker/harness-worker, secret/harness-secret, persistence/harness-data, api/harness-api, test/harness-test
- **Paths**: apps/console-platform/backend/src/muad_console_platform/application/execution*.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/execution_export_repository.py, apps/console-platform/backend/src/muad_console_platform/api/execution_export.py, packages/contracts/src/muad_contracts/**, tests/console_platform/execution_export_fixtures.py, tests/console_platform/test_execution_export_task_events.py, tests/console_platform/test_execution_export_business_fields.py, tests/console_platform/test_execution_diagnosis.py, tests/console_platform/test_execution_export_repository.py, tests/console_platform/test_execution_export_render.py, tests/console_platform/test_execution_export_contract.py, tests/contracts/test_execution_export_api_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-6",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/console_platform/test_execution_export_task_events.py",
      "tests/console_platform/test_execution_export_business_fields.py",
      "tests/console_platform/test_execution_diagnosis.py",
      "tests/console_platform/test_execution_export_repository.py",
      "tests/console_platform/test_execution_export_render.py",
      "tests/console_platform/test_execution_export_contract.py",
      "tests/contracts/test_execution_export_api_contract.py"
    ],
    "timeout": 240
  }
]
```

### Description

归一化 Task 完成事件，按实际发送路径补齐回执，保留 Run 统计口径。

### Checklist

- [x] 用脱敏合成样本核对 29 次模型、28 次工具、嵌套参数失败和业务需关注，历史缺失退出码不补造。
- [x] 验证父子范围、恢复去重、截断、缺段、租户隔离及脱敏。CSV、JSON、Markdown 统计与诊断一致。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T02:37:38.597Z] started tests=3d2ef7c948a4

### Verification

- 尚未执行
- 2026-12-13T02:38:51.005Z PASS commands=1/1 executed=1 deduped=0 elapsed=19533ms tests=3d2ef7c948a4 head=932223bcabc6 dirty=1
  - schedule-6 PASS exit=0
## TASK-007: 精简两段预览并展示实际目标

- **Status**: done
- **Depends**: TASK-004, TASK-005
- **Source**: schedule-draft-preview-ux.backend.design.md#2.4 展示与确认职责, schedule-draft-preview-ux.frontend.design.md#1. 范围与信息层级
- **Scenarios**: S-01, S-02, E-01, B-01, B-04, B-05, E-04
- **Spec-Refs**: im/harness-im, worker/harness-worker, time/harness-time, i18n/harness-i18n, frontend/harness-frontend, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-worker/src/muad_agent_worker/application/schedule*.py, packages/contracts/src/muad_contracts/scheduling.py, config/api-messages.yaml, migrations/versions/**, tests/agent_runtime/test_schedule_draft_preview_render.py, tests/agent_runtime/test_scheduled_v2_draft_events.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py, tests/agent_runtime/test_draft_authorization.py, tests/agent_worker/test_scheduled_v2_drafts.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/frontend/test_schedule_preview_contract.py, tests/contracts/test_scheduled_v2_contracts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-7",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_schedule_draft_preview_render.py",
      "tests/agent_runtime/test_scheduled_v2_draft_events.py",
      "tests/agent_runtime/test_scheduled_v2_intent_tools.py",
      "tests/agent_runtime/test_draft_authorization.py",
      "tests/agent_worker/test_scheduled_v2_drafts.py",
      "tests/agent_worker/test_scheduled_v2_confirm.py",
      "tests/frontend/test_schedule_preview_contract.py",
      "tests/contracts/test_scheduled_v2_contracts.py"
    ],
    "timeout": 240
  }
]
```

### Description

Worker 提供有效名称、结构化计划与安全目标。模型说明业务要求，Runtime 独占确认提示。

### Checklist

- [x] 更新创建、修改、提升及确认投影。验证中英文、本人企微、仅任务中心、目标变化和安全差异，不输出内部标识、预算或执行脚本。
- [x] 复核存量 pending 和重放响应。验证预检零执行、最近真实送达绑定、过时与乱序拒绝、混合结果和终态收尾。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T02:39:00.142Z] started tests=34fe04c81ab1

### Verification

- 尚未执行
- 2026-12-13T02:44:01.513Z PASS commands=1/1 executed=1 deduped=0 elapsed=85820ms tests=34fe04c81ab1 head=932223bcabc6 dirty=1
  - schedule-7 PASS exit=0
## TASK-008: Console 区分原始请求与当前执行配置

- **Status**: done
- **Depends**: TASK-007
- **Source**: schedule-draft-preview-ux.frontend.design.md#2. 详情交互 · FEAT-03, schedule-draft-preview-ux.frontend.design.md#4. 接口与状态
- **Scenarios**: S-02, B-03, B-04, B-05, E-04
- **Spec-Refs**: frontend/harness-frontend, ui/harness-ui, ui-detail/harness-ui-detail, i18n/harness-i18n, test/harness-test
- **Paths**: apps/console-platform/frontend/src/modules/task-schedule/**, apps/console-platform/frontend/src/locales/**, apps/console-platform/frontend/src/i18n/**, tests/frontend/test_scheduled_v2_console_ui.py, tests/frontend/test_task_schedule_services.py, tests/frontend/test_schedule_preview_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-8",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/frontend/test_scheduled_v2_console_ui.py",
      "tests/frontend/test_task_schedule_services.py",
      "tests/frontend/test_schedule_preview_contract.py"
    ],
    "timeout": 240
  }
]
```

### Description

按当前修订展示实际结果位置与完整执行 Prompt，WebChat 继续消费普通助手消息。

### Checklist

- [x] 覆盖三种任务模式、长文本折叠与完整复制、键盘、双语及无权限场景，短原始请求不代填执行配置。
- [x] 切换任务清理旧视图，目标缺标签不默认当前会话，日常操作不新增收件人选择控件。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T02:44:11.819Z] started tests=60317a88ba72

### Verification

- 尚未执行
- 2026-12-13T02:45:24.243Z PASS commands=1/1 executed=1 deduped=0 elapsed=14424ms tests=60317a88ba72 head=932223bcabc6 dirty=1
  - schedule-8 PASS exit=0
## TASK-009: 调度历史和任务详情显示当次业务与投递结果

- **Status**: done
- **Depends**: TASK-006, TASK-008
- **Source**: schedule-draft-preview-ux.frontend.design.md#3. 调度历史与任务详情 · FEAT-06/07, schedule-draft-preview-ux.frontend.design.md#4. 接口与状态, schedule-draft-preview-ux.backend.design.md#5. 详情、业务与交付读取 · FEAT-03/06
- **Scenarios**: S-03, E-02, E-03, B-02, B-03, B-04, B-05
- **Spec-Refs**: frontend/harness-frontend, ui/harness-ui, ui-detail/harness-ui-detail, i18n/harness-i18n, worker/harness-worker, test/harness-test
- **Paths**: apps/console-platform/frontend/src/modules/task-schedule/**, apps/console-platform/frontend/src/locales/**, apps/console-platform/frontend/src/i18n/**, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_task_schedule_services.py, tests/frontend/test_execution_export_ui_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-9",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py",
      "tests/frontend/test_scheduled_v2_task_center_ui.py",
      "tests/frontend/test_task_schedule_services.py",
      "tests/frontend/test_execution_export_ui_contract.py"
    ],
    "timeout": 240
  }
]
```

### Description

在原有调度历史和任务详情分别显示运行、业务、发送结论，共用词条与类型。

### Checklist

- [x] 覆盖执行结束但需关注、历史未知、无推送、静默、取消、混合及配置冲突。旧执行不按当前计划重算。
- [x] 验证跳过记录、分页、长文案、任务切换及已有附件入口，保持原操作权限与导出入口。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T02:45:33.916Z] started tests=28e23c6e95e4

### Verification

- 尚未执行
- 2026-12-13T02:56:54.975Z PASS commands=1/1 executed=1 deduped=0 elapsed=24922ms tests=28e23c6e95e4 head=932223bcabc6 dirty=1
  - schedule-9 PASS exit=0

## TASK-010: 端到端发现的状态本地化与预览渲染修复

- **Status**: done
- **Depends**: TASK-009
- **Source**: schedule-draft-preview-ux.e2e-report.md#3. 发现, schedule-draft-preview-ux.backend.design.md#2.4 展示与确认职责
- **Scenarios**: S-02, B-04, E-01
- **Spec-Refs**: im/harness-im, i18n/harness-i18n, frontend/harness-frontend, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/channel_delivery_pump.py, tests/agent_runtime/test_capacity_webchat_delivery_pump.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_proposals.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/activity_messages.py, packages/api-kit/src/muad_api/activity_messages.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/gateway_delivery_client.py, apps/agent-worker/src/muad_agent_worker/api/schedules.py, apps/im-gateway/src/muad_im_gateway/channels/routed.py, tests/agent_runtime/test_draft_authorization.py, tests/agent_runtime/test_gateway_delivery_client.py, tests/agent_runtime/test_task_handoff.py, tests/agent_runtime/test_scheduled_v2_draft_events.py, tests/agent_runtime/test_run_empty_reply.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_schedule_authoring_compiler.py, tests/agent_worker/test_schedule_delivery_target.py, tests/gateway/test_execution_progress.py, tests/gateway/test_progress_settings.py, tests/gateway/test_inbound.py, tests/gateway/test_waiting_resume.py, tests/im_connector/test_outbound_frame_pacing.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py, apps/agent-worker/src/muad_agent_worker/delivery/messages.py, apps/im-connector/src/muad_im_connector/channels/wecom/adapter.py, apps/im-connector/src/muad_im_connector/channels/wecom/reply.py, packages/agent-core/src/muad_agent_core/prompt/builder.py, apps/console-platform/frontend/src/modules/webchat/components/MessageThread.tsx, config/api-messages.yaml, config/agent-messages.yaml, tests/agent_runtime/test_schedule_draft_preview_render.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py, tests/agent_runtime/test_schedule_promotion.py, tests/agent_runtime/test_message_delivery.py, tests/gateway/test_wecom_adapter.py, tests/agent_core/test_failure_hints.py, tests/agent_core/test_prompt_builder.py, tests/agent_worker/test_delivery_messages.py, tests/frontend/test_capacity_webchat_message_history_ui.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-10",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_schedule_draft_preview_render.py",
      "tests/agent_runtime/test_scheduled_v2_intent_tools.py",
      "tests/agent_runtime/test_schedule_promotion.py",
      "tests/agent_runtime/test_message_delivery.py",
      "tests/agent_core/test_failure_hints.py",
      "tests/agent_core/test_prompt_builder.py",
      "tests/agent_worker/test_delivery_messages.py",
      "--tb=short",
      "--show-capture=no",
      "tests/agent_runtime/test_draft_authorization.py",
      "tests/agent_runtime/test_gateway_delivery_client.py",
      "tests/agent_runtime/test_capacity_webchat_delivery_pump.py",
      "tests/agent_runtime/test_task_handoff.py",
      "tests/agent_runtime/test_scheduled_v2_draft_events.py",
      "tests/agent_runtime/test_run_empty_reply.py",
      "tests/agent_runtime/test_human_question_single_delivery.py",
      "tests/agent_runtime/test_run_service.py",
      "tests/agent_runtime/test_schedule_authoring_compiler.py",
      "tests/agent_worker/test_schedule_delivery_target.py",
      "tests/gateway/test_execution_progress.py",
      "tests/gateway/test_progress_settings.py",
      "tests/gateway/test_inbound.py",
      "tests/gateway/test_waiting_resume.py",
      "tests/im_connector/test_outbound_frame_pacing.py",
      "tests/gateway/test_wecom_adapter.py"
    ],
    "timeout": 240
  },
  {
    "id": "schedule-10-ui",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/frontend/test_capacity_webchat_message_history_ui.py"
    ],
    "timeout": 240
  }
]
```

### Description

预览与确认身份保存在持久事件中。模型只说明业务内容，确认与拒绝使用本地化回执。恢复通用 Markdown 语义，并验证企微收尾、投递重试及失败通知。

### Checklist

- [x] 草稿与确认回执隐藏内部 ID，目标按不透明键匹配，绑定、幂等与变更继承通过真实数据库验证。
- [x] 预览名称及差异值按字面展示，普通聊天保留下划线强调语义。
- [x] 过期 ONCE 提示重新选择未来时间，失败详情长度受限，中英文文案来自统一目录。
- [x] 企微进度原位收尾，已关闭流的后续文本独立发送。
- [x] 确定未发送的投递退避后重试，未知结局保留核实。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T03:42:21.266Z] started tests=6a1e354cd2a4
- [2026-12-13T03:59:39.622Z] reopen: 补充投递目标安全显示标签
- [2026-12-13T04:39:41.421Z] reopen: 失败投递文案本地化
- [2026-12-13T05:16:40.758Z] reopen: 失败文案补充平台实际错误
- [2026-12-13T05:34:05.231Z] reopen: 模型第二段只保留业务内容
- [2026-12-13T05:59:29.170Z] reopen: 投递泵槽位饥饿修复
- [2026-12-13T06:10:26.255Z] reopen: 企微收尾写回同一回复流
- [2026-12-13T06:21:56.316Z] reopen: 回复时区禁止 UTC 主展示
- [2026-12-13T06:30:01.163Z] reopen: 修复投递 ACK、企微收尾、回执投影与 Markdown 回归
- [2026-12-13T06:48:12.583Z] reopen: 统一 Gateway 未确认回执和代理错误的重试判断

### Verification

- 2026-12-13T03:55:41.877Z PASS commands=2/2 executed=2 deduped=0 elapsed=15169ms tests=dd07878c6627 head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 PASS exit=0
  - schedule-10-ui PASS exit=0
- 2026-12-13T03:59:57.958Z PASS commands=2/2 executed=2 deduped=0 elapsed=15687ms tests=dd07878c6627 head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 PASS exit=0
  - schedule-10-ui PASS exit=0
- 2026-12-13T04:40:00.680Z PASS commands=2/2 executed=2 deduped=0 elapsed=14969ms tests=996a38c6d4b0 head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 PASS exit=0
  - schedule-10-ui PASS exit=0
- 2026-12-13T05:17:00.076Z PASS commands=2/2 executed=2 deduped=0 elapsed=15331ms tests=996a38c6d4b0 head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 PASS exit=0
  - schedule-10-ui PASS exit=0
- 2026-12-13T05:34:20.425Z PASS commands=2/2 executed=2 deduped=0 elapsed=15004ms tests=f4b131713324 head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 PASS exit=0
  - schedule-10-ui PASS exit=0
- 2026-12-13T05:59:49.292Z PASS commands=2/2 executed=2 deduped=0 elapsed=19932ms tests=44de1af63234 head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 PASS exit=0
  - schedule-10-ui PASS exit=0
- 2026-12-13T06:10:52.460Z PASS commands=2/2 executed=2 deduped=0 elapsed=25996ms tests=8b5785b36a7e head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 PASS exit=0
  - schedule-10-ui PASS exit=0
- 2026-12-13T06:22:22.042Z PASS commands=2/2 executed=2 deduped=0 elapsed=25529ms tests=69efae04721e head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 PASS exit=0
  - schedule-10-ui PASS exit=0
- 2026-12-13T06:36:39.021Z FAIL commands=0/2 executed=1 deduped=0 elapsed=30736ms tests=34d11382a752 head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 FAIL exit=1
  - schedule-10-ui NOT-RUN
- 2026-12-13T06:39:56.488Z PASS commands=2/2 executed=2 deduped=0 elapsed=53802ms tests=87fea9850403 head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 PASS exit=0
  - schedule-10-ui PASS exit=0
- 2026-12-13T06:49:51.308Z PASS commands=2/2 executed=2 deduped=0 elapsed=62288ms tests=d7480d4fc4d9 head=932223bcabc6 dirty=1 tests-changed
  - schedule-10 PASS exit=0
  - schedule-10-ui PASS exit=0
