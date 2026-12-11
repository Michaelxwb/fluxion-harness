---
{"version":1,"requirement":"schedule-prompt-constraint-regression"}
---

# 定时任务创建保留多轮对话中的列约束

## TASK-001: 覆盖模型侧定时任务创建提示

- **Status**: done
- **Depends**:
- **Source**: schedule-prompt-constraint-regression.design.md#2. 设计
- **Scenarios**: S-01
- **Spec-Refs**: test/harness-test#RULE-test-001, worker/harness-worker#RULE-011
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py, tests/agent_worker/test_scheduled_agent_turn.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-authoring-and-turn",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_runtime/test_scheduled_v2_intent_tools.py", "tests/agent_worker/test_scheduled_agent_turn.py"],
    "timeout": 180
  }
]
```

### Description

从真实注册表的模型工具定义验证 `draft_schedule` 要求生成可独立执行的 `payload.prompt`，并保留会话中已声明的列约束。沿用工作区现有 Runtime 提示改动和 Worker 透传测试。S-01 单独用真实测试模型和浏览器检查实际草稿。

### Checklist

- [x] 复用现有 Runtime 测试夹具，从 `model_tools()` 取得 `draft_schedule`，检查嵌套提示字段给模型的独立执行、前序约束与列约束指引。
- [x] 在独立进程中使用修复前工具描述，确认新回归在预期断言失败并记录结果。
- [x] 用隔离 PostgreSQL 和 Redis 执行本 TASK 声明的两组定向回归，检查目标用例实际执行。
- [x] 使用 kimi-webbridge + 真实 WebChat/模型执行 S-01（无记忆路径）：AGENT_TURN 草稿保留三列与两项排除，回复「拒绝」后确认未创建 Schedule；无 `remember` 调用、活跃记忆为 0。
- [x] 按用户真实顺序执行 S-05：先用已有 Skill 取数出表 → 去掉 6 列 → 建每天 09:10 任务 → 补文件名 → 补工作日/周一窗口 → 确认创建 Schedule `e246674f…`（cron `10 9 * * 1-5`）。
- [x] 立即触发一次 S-05 副本（S-06）验证最终效果：Execution `fc6c3a45…` COMPLETED 但 `result_status=blocked`，0 文件；原因是 AGENT_TURN 工具面无法读取 Skill xlsx 产物且无 `deliver_artifact`。已取消每日任务 `e246674f…`。

### Spec Delta

```json
[]
```

### Log

- [2026-12-11] 已拆解，待复核。
- [2026-12-10T16:18:16.158Z] started tests=276390362234
- [2026-12-11T00:46:00+08:00] S-01 真实 WebChat/模型 E2E PASS（无记忆路径，会话 `96dccaad…`）：AGENT_TURN 草稿 `14289e10…` 保留三列与两项排除，已拒绝且未创建 Schedule；补充 S-02（列数更新）PASS（有“三列”旧文案瑕疵），S-03 确认固定 SKILL_PLAN 无法承载列裁剪。首次“先记下”触发 remember 的草稿 `6518e3ab…` 已作废并从结论移除。
- [2026-12-11T01:09:00+08:00] S-05 用户真实流程 PASS（草稿层）：已有 Skill 取数（本地 fixtures 无病毒事件）→ 去 6 列 → 09:10 任务 → 文件名 → 工作日/周一窗口；最终草稿 `28de9d63…` 全量保留，已确认创建 Schedule `e246674f…`（`10 9 * * 1-5`，下次 2026-12-11 09:10）。
- [2026-12-11T01:18:00+08:00] S-06 立即执行 BLOCKED：临时加病毒 fixture 后，一次性任务 `8b19703e…` 触发 Execution `fc6c3a45…`，Skill 取数成功但无法读 xlsx/交付文件（无 outputs/artifact_id、无 deliver_artifact），结果 `result_status=blocked`、0 文件，拒绝编造；已取消每日任务 `e246674f…`。

### Verification

- 使用 `HEAD` 中的旧工具描述做进程内替换，新回归在 `self-contained` 断言处按预期失败。
- 2026-12-10T16:19:14.349Z PASS commands=1/1 executed=1 deduped=0 elapsed=20490ms tests=276390362234 head=7b9eca29475f dirty=1
  - schedule-authoring-and-turn PASS exit=0
- 2026-12-11 S-01 真实 WebChat/模型 PASS（无记忆路径）：AGENT_TURN 草稿 `14289e10-…` 保留三列与两项排除，拒绝后未创建 Schedule；`runtime.user_memory` 活跃数为 0、无 `remember` 调用。补充 S-02 列数更新 PASS（有旧“三列”文案瑕疵），S-03 确认固定 `SKILL_PLAN` 无法承载列裁剪。
- 2026-12-11 S-05 用户真实流程 PASS（草稿层）：按“先取数 → 去列 → 建任务 → 文件名 → 工作日规则”顺序，最终 AGENT_TURN 草稿 `28de9d63-…` 全量保留；Schedule `e246674f-…` 已创建（cron `10 9 * * 1-5`，下次 2026-12-11 09:10）。本地 fixtures 无病毒事件，实际执行结果待 09:10 后用真实数据复验。
- 2026-12-11 S-06 立即执行 BLOCKED：Execution `fc6c3a45-…` 成功取数但无法读取 Skill xlsx 产物/交付文件，`result_status=blocked`、0 文件；每日任务 `e246674f-…` 已取消，待补足 Agentic 工具面或改为 Skill 侧导出。

## TASK-002: 定时 AGENT_TURN 产物读取与交付（Phase 1）

- **Status**: done
- **Depends**: TASK-001
- **Source**: schedule-prompt-constraint-regression.design.md#4. 后续设计
- **Scenarios**: S-06
- **Spec-Refs**: artifact/harness-skill#RULE-012, artifact/harness-skill#RULE-018
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, apps/agent-worker/src/muad_agent_worker/worker/assembly.py
- **E2E**: S-06
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "agentic-artifact-parity",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_agentic_skill_package.py", "tests/agent_worker/test_scheduled_v2_agentic_adapter.py", "tests/agent_worker/test_agentic_artifact_parity.py"],
    "timeout": 300
  }
]
```

### Description

让定时 AGENT_TURN 与交互式聊天在“读 Skill 产物、写 workspace 文件、交付文件”上具备最小能力对齐：

1. Skill 执行产出登记为 Task-owned `TOOL_RESULT` artifact，`execute(target=skill)` 返回 `artifact_id`，模型可 `read_attachment`；
2. 注册 `execute(target=workspace)`，运行受控 workspace shell；命令写入 `$SKILL_OUTPUT_DIR` 的文件自动登记为 `OUTPUT` artifact；
3. 成功终态继续复用 `task_message_outbox` 投递所有 `OUTPUT` artifact，不新增中途交付通道。

### Checklist

- [x] 抽出 `register_skill_outputs` 并让 SKILL 任务与 Agentic Skill 共用。
- [x] Agentic Skill 结果带 `outputs`，且以 `TOOL_RESULT` 登记。
- [x] 注册 `execute(target=workspace)`，受限 workspace shell，自动登记 `OUTPUT`。
- [x] 定向测试覆盖：Skill 产物可读、workspace 生成文件可交付、无产物时行为不变。
- [x] 全量 `tests/agent_worker` 与相关 acceptance 回归。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-10T18:52:42.980Z PASS commands=1/1 executed=1 deduped=0 elapsed=16572ms tests=c0d6603fd239 head=7b9eca29475f dirty=1
  - agentic-artifact-parity PASS exit=0
- 2026-12-10T19:15:13.132Z PASS commands=1/1 executed=1 deduped=0 elapsed=19214ms tests=b9e4d2f95708 head=7b9eca29475f dirty=1
  - agentic-artifact-parity PASS exit=0
- 2026-12-10T19:20:14.192Z PASS commands=1/1 executed=1 deduped=0 elapsed=18313ms tests=b9e4d2f95708 head=7b9eca29475f dirty=1
  - agentic-artifact-parity PASS exit=0

### Log

- [2026-12-10T19:14:53.809Z] reopen: workspace 产物相对路径修正后复验
- [2026-12-10T19:19:55.770Z] reopen: workspace 产物登记去重缓存后复验
## TASK-003: 工作日/节假日事实与 current_time 重构

- **Status**: done
- **Depends**: TASK-001
- **Source**: schedule-prompt-constraint-regression.design.md#5. 工作日/节假日设计
- **Scenarios**: S-05
- **Spec-Refs**: time/harness-time#RULE-time-001, artifact/harness-skill#RULE-012
- **Paths**: packages/agent-core/src/muad_agent_core/calendar.py, packages/agent-core/src/muad_agent_core/time_tools.py, packages/contracts/src/muad_contracts/platform_settings.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/console-platform/backend/src/muad_console_platform/application/platform_settings_catalog.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workday-calendar-time",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_core/test_calendar.py", "tests/agent_runtime/test_time_tools.py", "tests/agent_worker/test_scheduled_agent_turn.py"],
    "timeout": 180
  }
]
```

### Description

新增 `WorkdayCalendar`（`holidays`），把 `current_time` 收敛到共享 `TimeToolSet` 并返回结构化工作日事实；`locale.workday_calendar` 进入平台设置与 Console 设置目录。

### Checklist

- [x] `holidays` 依赖与 `WorkdayCalendar`。
- [x] `LocaleSettings.workday_calendar` + 设置目录枚举。
- [x] 共享 `TimeToolSet`，Runtime/Worker 替换，返回结构化 JSON。
- [x] 单测：周末、节假日、跨年、非法地区、`previous_workday`。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-10T18:52:52.441Z PASS commands=1/1 executed=1 deduped=0 elapsed=4287ms tests=bee331d7307c head=7b9eca29475f dirty=1
  - workday-calendar-time PASS exit=0
- 2026-12-10T19:18:56.011Z PASS commands=1/1 executed=1 deduped=0 elapsed=4537ms tests=bee331d7307c head=7b9eca29475f dirty=1
  - workday-calendar-time PASS exit=0

### Log

- [2026-12-10T19:18:51.358Z] reopen: 工作日日历收敛为 ISO alpha-2 后复验
## TASK-004: workday_only 调度与 previous_workday 模板

- **Status**: done
- **Depends**: TASK-003
- **Source**: schedule-prompt-constraint-regression.design.md#5.3
- **Scenarios**: S-05
- **Spec-Refs**: time/harness-time#RULE-time-001
- **Paths**: packages/contracts/src/muad_contracts/scheduling.py, packages/contracts/src/muad_contracts/enums.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/scheduler/templates.py, apps/agent-worker/src/muad_agent_worker/application/schedule_confirm.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workday-schedule",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_scheduler.py", "tests/agent_worker/test_scheduled_v2_fire.py", "tests/agent_worker/test_schedule_authoring_e2e.py"],
    "timeout": 300
  }
]
```

### Description

`SchedulePolicy.workday_only` + `SkipReason.NON_WORKDAY`；非工作日不创建 Execution；`{{previous_workday}}` 由 `WorkdayCalendar` 渲染；`draft_schedule` 暴露 `workday_only`。

### Checklist

- [x] 契约：`workday_only`、`NON_WORKDAY`。
- [x] `fire.py` 跳过非工作日并留事件/指标。
- [x] `previous_workday` 模板变量与 Authoring 白名单。
- [x] `draft_schedule` schema/确认链路。
- [x] 前端跳过原因标签与类型。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-10T18:53:51.962Z PASS commands=1/1 executed=1 deduped=0 elapsed=56184ms tests=8cdc719aca73 head=7b9eca29475f dirty=1
  - workday-schedule PASS exit=0
- 2026-12-10T19:21:30.080Z PASS commands=1/1 executed=1 deduped=0 elapsed=56602ms tests=8cdc719aca73 head=7b9eca29475f dirty=1
  - workday-schedule PASS exit=0

### Log

- [2026-12-10T19:20:33.369Z] reopen: 工作日日历 alpha-2 收敛后复验调度链路
## TASK-005: P0 缺陷修正（文件-only 成功与 workspace egress）

- **Status**: done
- **Depends**: TASK-002
- **Source**: schedule-prompt-constraint-regression.design.md#4.5 P0 缺陷修正
- **Scenarios**: S-06
- **Spec-Refs**: artifact/harness-skill#RULE-009
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, apps/agent-worker/src/muad_agent_worker/worker/assembly.py, tests/agent_worker/test_scheduled_agent_turn.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "agentic-file-only",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_scheduled_agent_turn.py"],
    "timeout": 300
  }
]
```

### Description

文件-only 结果按成功收口；workspace shell 未接 egress 时 `network=false`。

### Checklist

- [x] 有 OUTPUT artifact 时允许空正文成功。
- [x] 无正文且无附件仍报 `AGENTIC_EMPTY_RESULT`。
- [x] workspace shell fail-closed 断网。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-10T18:54:04.293Z PASS commands=1/1 executed=1 deduped=0 elapsed=9981ms tests=0bb5f4af6399 head=7b9eca29475f dirty=1
  - agentic-file-only PASS exit=0
- 2026-12-10T19:21:44.504Z PASS commands=1/1 executed=1 deduped=0 elapsed=9373ms tests=0bb5f4af6399 head=7b9eca29475f dirty=1
  - agentic-file-only PASS exit=0

### Log

- [2026-12-10T19:21:35.020Z] reopen: 文件-only 与 workspace 修复最终复验

## TASK-006: workspace 作为 AGENT_TURN 基线能力

- **Status**: done
- **Depends**: TASK-002
- **Source**: schedule-prompt-constraint-regression.design.md#6.2 workspace 基线能力
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-009
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_worker/test_scheduled_agent_turn.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workspace-baseline",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_schedule_tool_policy.py", "tests/agent_worker/test_scheduled_agent_turn.py"],
    "timeout": 300
  }
]
```

### Description

把 workspace 定义为 `AGENT_TURN` 的任务类型基线，不再要求 `tools_allow` 声明；`tools_allow` 只约束 Skill/MCP/平台工具。用测试钉住“显式只给 MCP 工具也仍有 workspace”的最终语义。

### Checklist

- [x] 移除 `PLATFORM:execute_workspace` 相关假设与描述。
- [x] `build_registry` 对 `AGENT_TURN` 注册 workspace 与工具白名单解耦。
- [x] 测试覆盖显式 MCP-only 仍有 workspace。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T02:41:29.463Z PASS commands=1/1 executed=1 deduped=0 elapsed=10434ms tests=067c89a3c897 head=7b9eca29475f dirty=1
  - workspace-baseline PASS exit=0
## TASK-007: 产物登记的可信路径边界

- **Status**: done
- **Depends**: TASK-002
- **Source**: schedule-prompt-constraint-regression.design.md#6.1 可信路径与产物登记
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-018
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/task_artifacts.py, apps/agent-runtime/src/muad_agent_runtime/api/artifacts.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, packages/agent-core/src/muad_agent_core/skill/contracts.py, packages/skill-sdk/src/muad_skill_sdk/path_safety.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py, tests/agent_worker/test_agentic_artifact_parity.py, tests/agent_worker/test_task_executor.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "artifact-path-boundary",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_runtime/test_scheduled_v2_task_artifacts.py", "tests/agent_worker/test_agentic_artifact_parity.py"],
    "timeout": 300
  }
]
```

### Description

Runtime 从部署配置的 workspace root 逐级无跟随打开 `tenant/user/agent/outputs/<execution_id>/<relative>`；Worker checksum 使用同一安全打开。拒绝 output root、中间目录或最终文件的任何 symlink。

### Checklist

- [x] 去掉 `canonical_root(output_root)` 的二次解析。
- [x] Worker checksum 不再直接 `path.open()`。
- [x] root/中间目录/最终文件 symlink 均有负向用例。
- [x] 跨租户/宿主路径继续拒绝。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T02:41:46.915Z PASS commands=1/1 executed=1 deduped=0 elapsed=14627ms tests=83b33b96616c head=7b9eca29475f dirty=1
  - artifact-path-boundary PASS exit=0
## TASK-008: 交付物分类与同名版本

- **Status**: done
- **Depends**: TASK-002
- **Source**: schedule-prompt-constraint-regression.design.md#6.3 交付物分类与版本
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-012, artifact/harness-skill#RULE-018
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, apps/agent-worker/src/muad_agent_worker/application/agentic/outputs.py, apps/agent-worker/src/muad_agent_worker/worker/skill_outputs.py, packages/agent-core/src/muad_agent_core/sandbox/workspace_shell.py, tests/agent_worker/test_agentic_artifact_parity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "deliverable-versioning",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_agentic_artifact_parity.py"],
    "timeout": 300
  }
]
```

### Description

`changed_files` 只返回本次命令新增/修改的文件；Skill 源文件保持 `TOOL_RESULT`。同名文件改写用 `base_version=当前版本` 追加，终态交付取最新版本。

### Checklist

- [x] 命令前后快照，Skill 源文件不登记 `OUTPUT`。
- [x] `RegisteredSkillOutput` 带 version，缓存按 size/mtime 失效。
- [x] 同名改写生成 v2，outbox 取最新版本。
- [x] 回归覆盖“源 xlsx/report.txt 不投递”。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T02:41:56.085Z PASS commands=1/1 executed=1 deduped=0 elapsed=6014ms tests=ba60d6865997 head=7b9eca29475f dirty=1
  - deliverable-versioning PASS exit=0
- 2026-12-11T02:46:05.943Z PASS commands=1/1 executed=1 deduped=0 elapsed=6211ms tests=ba60d6865997 head=7b9eca29475f dirty=1
  - deliverable-versioning PASS exit=0

### Log

- [2026-12-11T02:45:59.617Z] reopen: workspace 登记缓存改为 checksum 判等
## TASK-009: 共享任务产物查询与 list_outputs

- **Status**: done
- **Depends**: TASK-008
- **Source**: schedule-prompt-constraint-regression.design.md#6.4 list_outputs 与空结果
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-018
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/task_outputs.py, apps/agent-worker/src/muad_agent_worker/application/task_message_outbox.py, apps/agent-worker/src/muad_agent_worker/application/task_outputs.py, apps/agent-worker/src/muad_agent_worker/application/agentic/output_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, tests/agent_worker/test_agentic_output_listing.py, tests/agent_worker/test_scheduled_agent_turn.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-output-listing",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_agentic_output_listing.py", "tests/agent_worker/test_scheduled_agent_turn.py"],
    "timeout": 300
  }
]
```

### Description

抽出 `load_task_outputs`，outbox、`list_outputs`、终态空结果兜底共用；范围为本执行 + 直接子任务、`OUTPUT` 最新版本。查询失败以模型可见错误回投，不静默成功。

### Checklist

- [x] 删除 outbox 私有查询与 `_has_output_artifacts` 独立 SQL。
- [x] `list_outputs` 只返回模型可见字段。
- [x] 父 + 直接子任务、最新版本、零字节过滤一致。
- [x] 查询失败有明确回投路径。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T02:42:10.987Z PASS commands=1/1 executed=1 deduped=0 elapsed=10281ms tests=1eb5a97c1a10 head=7b9eca29475f dirty=1
  - task-output-listing PASS exit=0
## TASK-010: 配额告警字段修正

- **Status**: done
- **Depends**: TASK-002
- **Source**: schedule-prompt-constraint-regression.design.md#6.5 配额告警
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-018
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, packages/agent-core/src/muad_agent_core/sandbox/workspace.py, tests/agent_worker/test_agentic_artifact_parity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workspace-quota-warning",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_agentic_artifact_parity.py"],
    "timeout": 300
  }
]
```

### Description

用 `WorkspaceQuotaWarning.reason/ratio/workspace/user/limits` 构造告警载荷，复用 Runtime 现有口径；达到告警阈值时命令和文件登记仍正常返回。

### Checklist

- [x] 删除 `kind/used_bytes/limit_bytes` 读取。
- [x] 告警字段与 Runtime 现有一致。
- [x] 告警用例断言无 AttributeError、结果正常。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T02:42:20.971Z PASS commands=1/1 executed=1 deduped=0 elapsed=5839ms tests=7cd7f229b0b3 head=7b9eca29475f dirty=1
  - workspace-quota-warning PASS exit=0
## TASK-011: UPDATE 保留未提供的调度策略

- **Status**: done
- **Depends**: TASK-004
- **Source**: schedule-prompt-constraint-regression.design.md#6.6 更新策略合并
- **Scenarios**: S-09
- **Spec-Refs**: api/harness-api#RULE-001, time/harness-time#RULE-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/application/schedule_confirm.py, packages/contracts/src/muad_contracts/scheduling.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_schedule_authoring_e2e.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "update-policy-merge",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_scheduled_v2_confirm.py", "tests/agent_worker/test_schedule_authoring_e2e.py", "tests/agent_runtime/test_scheduled_v2_intent_tools.py"],
    "timeout": 300
  }
]
```

### Description

UPDATE 读取 base Revision 的完整 `SchedulePolicy`，只覆盖模型显式提供的字段；`workday_only` 可缺省。`DIFF_FIELDS` 增加 `policy`，预览展示策略差异，`execution_affecting` 自动纳入。

### Checklist

- [x] `workday_only` 改为未提供即保留。
- [x] 完整 policy 合并，不只 workday_only。
- [x] 预览 diff 与执行影响判断包含 policy。
- [x] 只改名称/时间不丢失工作日限制。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T02:42:51.773Z PASS commands=1/1 executed=1 deduped=0 elapsed=27556ms tests=710012a8e5b0 head=7b9eca29475f dirty=1
  - update-policy-merge PASS exit=0
## TASK-012: 工作日 MISFIRE 审计保留

- **Status**: done
- **Depends**: TASK-004
- **Source**: schedule-prompt-constraint-regression.design.md#6.7 MISFIRE 审计
- **Scenarios**: S-09
- **Spec-Refs**: time/harness-time#RULE-time-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/scheduler/recurrence.py, tests/agent_worker/test_scheduled_v2_fire.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workday-misfire-audit",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_scheduled_v2_fire.py"],
    "timeout": 300
  }
]
```

### Description

MISFIRE 错过区间不再因首槽是非工作日而改写成 `NON_WORKDAY`；保留 `SKIPPED(MISFIRE)`、`missed_count` 与错过首槽，必要时在事件 payload 附带区间工作日明细。单槽非工作日仍写 `SKIPPED(NON_WORKDAY)`。

### Checklist

- [x] MISFIRE 不再被 workday 分支吞掉。
- [x] Fire/事件保留 `missed_count` 与首槽。
- [x] 覆盖周六开始跨周一的聚合 case。
- [x] 单槽 non-workday 行为不变。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T02:43:09.800Z PASS commands=1/1 executed=1 deduped=0 elapsed=15494ms tests=424d08897e37 head=7b9eca29475f dirty=1
  - workday-misfire-audit PASS exit=0

## TASK-013: 交付目录语义、可信扫描与性能

- **Status**: done
- **Depends**: TASK-008
- **Source**: schedule-prompt-constraint-regression.design.md#6.3 交付物分类与版本
- **Scenarios**: S-06, S-08
- **Spec-Refs**: artifact/harness-skill#RULE-012, artifact/harness-skill#RULE-014
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/workspace_shell.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_worker/test_agentic_artifact_parity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "deliver-scan-boundary",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_runtime/test_workspace_shell_tool.py", "tests/agent_worker/test_agentic_artifact_parity.py"],
    "timeout": 300
  }
]
```

### Description

workspace 最终交付写入 `deliverables/<execution_id>/`，与 Skill 输出根 `outputs/<execution_id>/` 互不包含；扫描从可信 workspace 根用 dirfd 打开交付目录，达到上限即停，异步执行；Worker 只登记最终目录。

### Checklist

- [x] deliver 目录与 SKILL_OUTPUT_DIR 注入。
- [x] dirfd 递归扫描、拒绝 symlink 起点。
- [x] 单次有界扫描，不再全目录双扫。
- [x] 源 Skill 文件不进入 workspace 扫描范围。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T05:32:33.922Z PASS commands=1/1 executed=1 deduped=0 elapsed=12692ms tests=8edf94a93800 head=7b9eca29475f dirty=1
  - deliver-scan-boundary PASS exit=0
- 2026-12-11T05:36:31.215Z PASS commands=1/1 executed=1 deduped=0 elapsed=12359ms tests=8edf94a93800 head=7b9eca29475f dirty=1
  - deliver-scan-boundary PASS exit=0
- 2026-12-11T05:38:07.571Z PASS commands=1/1 executed=1 deduped=0 elapsed=12319ms tests=8edf94a93800 head=7b9eca29475f dirty=1
  - deliver-scan-boundary PASS exit=0
- 2026-12-11T05:53:28.131Z PASS commands=1/1 executed=1 deduped=0 elapsed=12286ms tests=8edf94a93800 head=7b9eca29475f dirty=1
  - deliver-scan-boundary PASS exit=0

### Log

- [2026-12-11T05:36:18.728Z] reopen: 单次 deliver 扫描与 ctime 判等复验
- [2026-12-11T05:37:55.143Z] reopen: 最终实现复验
- [2026-12-11T05:53:15.730Z] reopen: 本地 dirfd helper 与 probe 兼容后复验
## TASK-014: Runtime 产物账本决定同名版本

- **Status**: done
- **Depends**: TASK-013
- **Source**: schedule-prompt-constraint-regression.design.md#6.3 交付物分类与版本
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-018
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/task_artifacts.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "runtime-output-ledger",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_runtime/test_scheduled_v2_task_artifacts.py"],
    "timeout": 300
  }
]
```

### Description

workspace 产物登记由 Runtime 在租约事务内读取当前逻辑版本：存在则追加，不存在则 v1；请求不再携带 base_version，续接/重启后同名改写仍交付 v2。

### Checklist

- [x] Runtime 账本解析当前版本。
- [x] base_version=0 的续接仍能追加 v2。
- [x] Worker 缓存只作展示，不作为版本权威。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T05:32:51.691Z PASS commands=1/1 executed=1 deduped=0 elapsed=12876ms tests=3c8fd5762c72 head=7b9eca29475f dirty=1
  - runtime-output-ledger PASS exit=0
- 2026-12-11T05:48:54.762Z PASS commands=1/1 executed=1 deduped=0 elapsed=16418ms tests=3c8fd5762c72 head=7b9eca29475f dirty=1
  - runtime-output-ledger PASS exit=0

### Log

- [2026-12-11T05:48:38.224Z] reopen: 同内容 replay 修复后复验
## TASK-015: workspace 写入身份与 target 字段校验

- **Status**: done
- **Depends**: TASK-013
- **Source**: schedule-prompt-constraint-regression.design.md#6.2 workspace 基线能力
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-009
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, tests/agent_worker/test_schedule_tool_policy.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workspace-write-identity",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_schedule_tool_policy.py"],
    "timeout": 300
  }
]
```

### Description

workspace 使用宿主确定的 `workspace:<execution_id>` 写入身份；execute 按 target 拒绝跨字段，skill_key 不再影响 workspace 的门禁目标。

### Checklist

- [x] workspace 写入身份固定。
- [x] target 字段交叉校验。
- [x] 测试覆盖 skill_key 被忽略/拒绝。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T05:33:01.694Z PASS commands=1/1 executed=1 deduped=0 elapsed=4909ms tests=3fc569940162 head=7b9eca29475f dirty=1
  - workspace-write-identity PASS exit=0
## TASK-016: 策略变更的原子差异与卡片展示

- **Status**: done
- **Depends**: TASK-011
- **Source**: schedule-prompt-constraint-regression.design.md#6.6 更新策略合并
- **Scenarios**: S-09
- **Spec-Refs**: api/harness-api#RULE-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py, config/api-messages.yaml, tests/agent_worker/test_scheduled_v2_drafts.py, tests/agent_runtime/test_schedule_draft_preview_render.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "policy-atomic-diff",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_scheduled_v2_drafts.py", "tests/agent_runtime/test_schedule_draft_preview_render.py"],
    "timeout": 300
  }
]
```

### Description

SchedulePolicy 按字段生成 `policy.workday_only` 等原子差异，卡片直接显示「仅工作日：false → true」，不再被 120 字符截断。

### Checklist

- [x] policy 字段级 diff。
- [x] workday_only 中英文标签。
- [x] 卡片正文差异可区分 true/false。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T05:33:25.324Z PASS commands=1/1 executed=1 deduped=0 elapsed=18471ms tests=5e051b1803ce head=7b9eca29475f dirty=1
  - policy-atomic-diff PASS exit=0
- 2026-12-11T05:38:27.127Z PASS commands=1/1 executed=1 deduped=0 elapsed=19387ms tests=5e051b1803ce head=7b9eca29475f dirty=1
  - policy-atomic-diff PASS exit=0

### Log

- [2026-12-11T05:38:07.623Z] reopen: 最终实现复验
## TASK-017: 时间变量按需计算并冻结

- **Status**: done
- **Depends**: TASK-012
- **Source**: schedule-prompt-constraint-regression.design.md#6.1 可信路径与产物登记
- **Scenarios**: S-05
- **Spec-Refs**: time/harness-time#RULE-time-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/scheduler/templates.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, packages/agent-core/src/muad_agent_core/prompt/unattended.py, apps/agent-worker/src/muad_agent_worker/application/agentic/scheduled_turn.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_core/test_prompt_unattended_contract.py, tests/agent_worker/test_scheduled_agent_turn.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "time-frozen-once",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_scheduled_v2_fire.py", "tests/agent_core/test_prompt_unattended_contract.py", "tests/agent_worker/test_scheduled_agent_turn.py"],
    "timeout": 300
  }
]
```

### Description

模板只计算实际使用的变量；准入渲染结果冻结进 Execution，事务内不再二次渲染；AGENT_TURN 支持 `{{previous_workday}}` 并在 fire 时冻结。

### Checklist

- [x] previous_workday 按需计算。
- [x] 准入渲染结果复用。
- [x] AGENT_TURN previous_workday 支持并冻结。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T05:33:35.845Z PASS commands=1/1 executed=1 deduped=0 elapsed=5483ms tests=9d8f1749748e head=7b9eca29475f dirty=1
  - time-frozen-once PASS exit=0
- 2026-12-11T05:36:41.261Z PASS commands=1/1 executed=1 deduped=0 elapsed=5330ms tests=9d8f1749748e head=7b9eca29475f dirty=1
  - time-frozen-once PASS exit=0

### Log

- [2026-12-11T05:36:35.818Z] reopen: AGENT_TURN prompt fire 冻结后复验
## TASK-018: list_outputs 范围、上限与提示词

- **Status**: done
- **Depends**: TASK-014
- **Source**: schedule-prompt-constraint-regression.design.md#6.4 list_outputs 与空结果
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-018
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/task_outputs.py, apps/agent-worker/src/muad_agent_worker/application/agentic/output_tools.py, apps/agent-worker/src/muad_agent_worker/application/task_message_outbox.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, packages/agent-core/src/muad_agent_core/prompt/unattended.py, tests/agent_worker/test_agentic_output_listing.py, tests/agent_worker/test_scheduled_agent_turn.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "list-outputs-scope",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_agentic_output_listing.py", "tests/agent_worker/test_scheduled_agent_turn.py"],
    "timeout": 300
  }
]
```

### Description

正常路径使用登记回执，不强制 list_outputs；工具只列当前执行、上限 20，与 outbox 实际投递范围区分；查询失败仍回投模型。

### Checklist

- [x] 去掉强制查询提示。
- [x] list_outputs 只列当前执行。
- [x] 上限 20，与投递上限一致。
- [x] 子任务仍由 outbox 投递。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T05:33:51.187Z PASS commands=1/1 executed=1 deduped=0 elapsed=10701ms tests=94ecbbe5ebb9 head=7b9eca29475f dirty=1
  - list-outputs-scope PASS exit=0
- 2026-12-11T05:36:58.158Z PASS commands=1/1 executed=1 deduped=0 elapsed=10752ms tests=94ecbbe5ebb9 head=7b9eca29475f dirty=1
  - list-outputs-scope PASS exit=0

### Log

- [2026-12-11T05:36:47.290Z] reopen: list_outputs 当前执行/20 上限后复验
## TASK-019: 生命周期名称匹配不再取详情

- **Status**: done
- **Depends**: TASK-011
- **Source**: schedule-prompt-constraint-regression.design.md#6.6 更新策略合并
- **Scenarios**: S-09
- **Spec-Refs**: api/harness-api#RULE-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py, tests/agent_worker/test_scheduled_v2_confirm.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "lifecycle-match-without-detail",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_runtime/test_scheduled_v2_intent_tools.py", "tests/agent_worker/test_scheduled_v2_confirm.py"],
    "timeout": 300
  }
]
```

### Description

`_match_schedule` 默认返回列表项；只读详情和更新草稿取完整配置，pause/resume/cancel/delete 按名称不再多一次串行 HTTP。

### Checklist

- [x] 名称匹配默认列表项。
- [x] get/update 显式取详情。
- [x] 生命周期沿用 schedule_id。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T05:34:22.622Z PASS commands=1/1 executed=1 deduped=0 elapsed=26068ms tests=64cc4836e62c head=7b9eca29475f dirty=1
  - lifecycle-match-without-detail PASS exit=0


## TASK-020: 交付根与 Skill 输出根分离

- **Status**: done
- **Depends**: TASK-013
- **Source**: schedule-prompt-constraint-regression.design.md#6.10 第二轮复审收敛
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-012, artifact/harness-skill#RULE-014
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/workspace_shell.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, apps/agent-runtime/src/muad_agent_runtime/api/artifacts.py, tests/agent_worker/test_agentic_artifact_parity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "deliver-root-separation",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_agentic_artifact_parity.py", "tests/agent_runtime/test_workspace_shell_tool.py"],
    "timeout": 300
  }
]
```

### Description

workspace 最终交付写入 `deliverables/<execution_id>/`，Skill 输出根保持 `outputs/<execution_id>/`；两棵目录互不包含，Skill 源文件不会被 workspace 扫描误登记为 OUTPUT。

### Checklist

- [x] `SKILL_OUTPUT_DIR` 指向 `deliverables/<execution_id>`。
- [x] Runtime workspace 登记基准同步为交付根。
- [x] Skill 递归收集器与 workspace 扫描不再重叠。
- [x] 源目录使用 `deliver/` 子目录的回归测试。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T07:34:29.569Z PASS commands=1/1 executed=1 deduped=0 elapsed=18361ms tests=0cdff615ec4d head=7b9eca29475f dirty=1
  - deliver-root-separation PASS exit=0
## TASK-021: 有界扫描、fd 归属与缓存签名

- **Status**: done
- **Depends**: TASK-020
- **Source**: schedule-prompt-constraint-regression.design.md#6.10 第二轮复审收敛
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-018
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/workspace_shell.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_worker/test_agentic_artifact_parity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "deliver-scan-bounded-cache",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_runtime/test_workspace_shell_tool.py", "tests/agent_worker/test_agentic_artifact_parity.py"],
    "timeout": 300
  }
]
```

### Description

扫描达到 limit 即停，目录 fd 由扫描函数显式关闭；不再用 `os.dup` 泄漏 fd，也不为每个文件采集无人消费的元数据。Worker 用 `(size, mtime_ns, ctime_ns)` 签名命中缓存时跳过内容读取，只对新增/变化文件计算 checksum。

### Checklist

- [x] 扫描无 fd 泄漏，重复扫描回归通过。
- [x] 扫描达到上限即停止。
- [x] 只读命令不重复读文件内容。
- [x] 新增/变化文件仍计算 checksum 并登记。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T07:34:29.581Z PASS commands=1/1 executed=1 deduped=0 elapsed=18361ms tests=133875d5dcf1 head=7b9eca29475f dirty=1
  - deliver-scan-bounded-cache PASS exit=0
## TASK-022: AgentTurn 提示预检与准入冻结

- **Status**: done
- **Depends**: TASK-017
- **Source**: schedule-prompt-constraint-regression.design.md#6.10 第二轮复审收敛
- **Scenarios**: S-05
- **Spec-Refs**: time/harness-time#RULE-time-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, apps/agent-worker/src/muad_agent_worker/scheduler/templates.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, tests/agent_worker/test_scheduled_v2_drafts.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_worker/test_scheduled_agent_turn_e2e.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "agent-turn-prompt-frozen",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_scheduled_v2_drafts.py", "tests/agent_worker/test_scheduled_v2_fire.py", "tests/agent_worker/test_scheduled_agent_turn_e2e.py"],
    "timeout": 300
  }
]
```

### Description

草稿预检按白名单拒绝未知提示变量；Fire 在锁外准入阶段渲染一次 prompt 并冻结 prompt 与 DAY 窗口，事务内只读冻结值。未知变量/日历不可用走现有 `FAILED_ADMISSION`，不会回滚后反复占住队列。

### Checklist

- [x] 草稿未知变量返回 `SCHEDULE_PARAMETER_INCOMPLETE`。
- [x] 准入冻结渲染后的 prompt。
- [x] 周一 `previous_workday` 冻结周五窗口（offset=-3）。
- [x] 准入失败持久化并停止/推进调度。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T07:35:06.385Z PASS commands=1/1 executed=1 deduped=0 elapsed=34157ms tests=8db4e804f636 head=7b9eca29475f dirty=1
  - agent-turn-prompt-frozen PASS exit=0
## TASK-023: Fire 复用准入渲染的 Skill 参数

- **Status**: done
- **Depends**: TASK-022
- **Source**: schedule-prompt-constraint-regression.design.md#6.10 第二轮复审收敛
- **Scenarios**: S-05
- **Spec-Refs**: time/harness-time#RULE-time-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_worker/test_scheduled_skill_plan.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "fire-reads-rendered-snapshot",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_scheduled_v2_fire.py", "tests/agent_worker/test_scheduled_skill_plan.py"],
    "timeout": 300
  }
]
```

### Description

Fire 直接读取准入快照的 `input`/`argv`，删除按 `plan_input` 判断的兜底重渲染分支；事务内不再执行模板渲染。

### Checklist

- [x] 读取 snapshot `input`/`argv`。
- [x] 删除兜底渲染。
- [x] 冻结日期与参数测试通过。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T07:35:31.359Z PASS commands=1/1 executed=1 deduped=0 elapsed=22632ms tests=04b56f18e7b2 head=7b9eca29475f dirty=1
  - fire-reads-rendered-snapshot PASS exit=0
- 2026-12-11T07:52:44.960Z PASS commands=1/1 executed=1 deduped=0 elapsed=23514ms tests=04b56f18e7b2 head=7b9eca29475f dirty=1
  - fire-reads-rendered-snapshot PASS exit=0

### Log

- [2026-12-11T07:52:21.304Z] reopen: 补渲染次数回归
## TASK-024: 删除 workspace 登记请求的 base_version

- **Status**: done
- **Depends**: TASK-014
- **Source**: schedule-prompt-constraint-regression.design.md#6.10 第二轮复审收敛
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-018
- **Paths**: packages/contracts/src/muad_contracts/scheduling.py, apps/agent-worker/src/muad_agent_worker/infrastructure/task_artifact_client.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py, tests/agent_worker/test_agentic_artifact_parity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workspace-no-base-version",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_runtime/test_scheduled_v2_task_artifacts.py", "tests/agent_worker/test_agentic_artifact_parity.py", "tests/agent_worker/test_task_executor.py"],
    "timeout": 300
  }
]
```

### Description

`TaskWorkspaceArtifactWriteRequest` 删除 `base_version`；Runtime 账本是 workspace 产物版本的唯一权威，显式版本写入接口保留自己的 CAS 契约。

### Checklist

- [x] 契约/客户端/Worker 不再传 `base_version`。
- [x] Runtime 账本仍产出 v1→v2。
- [x] 测试断言 workspace 调用无该字段。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T07:35:50.441Z PASS commands=1/1 executed=1 deduped=0 elapsed=16808ms tests=9506b12d19dc head=7b9eca29475f dirty=1
  - workspace-no-base-version PASS exit=0
- 2026-12-11T07:51:01.455Z PASS commands=1/1 executed=1 deduped=0 elapsed=24289ms tests=b564efa8a3e0 head=7b9eca29475f dirty=1
  - workspace-no-base-version PASS exit=0

### Log

- [2026-12-11T07:50:37.047Z] reopen: 补充 Skill origin 与测试断言
## TASK-025: 规范、配置清单与定向回归

- **Status**: done
- **Depends**: TASK-020, TASK-021, TASK-022, TASK-023, TASK-024
- **Source**: schedule-prompt-constraint-regression.design.md#6.10 第二轮复审收敛
- **Scenarios**: S-08, S-09
- **Spec-Refs**: artifact/harness-skill#RULE-012
- **Paths**: .code-flow/specs/artifact/harness-skill.md, config, tests/test_configuration_inventory.py, tests/test_docs_scheduled_skill_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "docs-config-targeted",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/test_configuration_inventory.py", "tests/test_docs_scheduled_skill_contract.py"],
    "timeout": 300
  }
]
```

### Description

交付目录规范更新为 `deliverables/<execution_id>/`；配置清单重新生成；文档与定向回归确认新契约没有残留旧路径。

### Checklist

- [x] spec/design/PRD 同步新目录。
- [x] 配置清单重新生成。
- [x] 文档契约与定向回归通过。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T07:36:01.193Z PASS commands=1/1 executed=1 deduped=0 elapsed=7968ms tests=4e24c722a85c head=7b9eca29475f dirty=1
  - docs-config-targeted PASS exit=0

## TASK-026: dev-unsafe 的 workspace 挂载路径一致

- **Status**: done
- **Depends**: TASK-020
- **Source**: E2E 场景 B 失败暴露的装配差异
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-012
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/assembly.py, tests/agent_worker/test_workspace_assembly.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "dev-unsafe-host-mount",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_workspace_assembly.py"],
    "timeout": 300
  }
]
```

### Description

Worker 的 workspace store 与 Runtime 同口径：dev-unsafe 使用宿主真实路径，`SKILL_OUTPUT_DIR` 不再指向不存在的 `/workspace`；生产仍只暴露 `/workspace`。

### Checklist

- [x] dev-unsafe store sandbox_mount=None。
- [x] 生产 store 保持 `/workspace`。
- [x] 装配回归通过。

### Spec Delta

```json
[]
```

### Verification

- 2026-12-11T08:24:21.038Z PASS commands=1/1 executed=1 deduped=0 elapsed=4586ms tests=f71546beb62d head=7b9eca29475f dirty=1
  - dev-unsafe-host-mount PASS exit=0

## TASK-027: 修复镜像依赖与任务产物交付边界

- **Status**: done
- **Depends**: TASK-026
- **Source**: TASK-026 后的代码复审
- **Scenarios**: S-08
- **Spec-Refs**: artifact/harness-skill#RULE-018, worker/harness-worker#RULE-worker-001, test/harness-test#RULE-test-001
- **Paths**: requirements.txt, apps/agent-worker/src/muad_agent_worker, apps/agent-runtime/src/muad_agent_runtime/api/artifacts.py, packages/agent-core/src/muad_agent_core, tests/agent_worker, tests/agent_runtime/test_scheduled_v2_task_artifacts.py
- **E2E**: S-08
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-output-attempt-and-delivery",
    "argv": ["uv", "run", "--locked", "python", "-m", "pytest", "-q", "-rs", "tests/agent_worker/test_agentic_artifact_parity.py", "tests/agent_worker/test_agentic_output_listing.py", "tests/agent_worker/test_scheduled_agent_turn.py", "tests/agent_worker/test_scheduled_agent_turn_e2e.py", "tests/agent_worker/test_task_executor.py", "tests/agent_worker/test_workspace_assembly.py", "tests/agent_worker/test_task_message_outbox.py", "tests/agent_worker/test_async_task_center_read.py", "tests/agent_worker/test_scheduled_v2_read_api.py", "tests/agent_runtime/test_workspace_shell_tool.py", "tests/agent_runtime/test_scheduled_v2_task_artifacts.py", "tests/agent_core/test_calendar.py", "tests/agent_core/test_skill_output_path.py", "tests/agent_core/test_sandboxed_skill_executor.py", "tests/agent_worker/test_scheduled_skill_plan.py", "tests/agent_worker/test_scheduled_v2_async_resume.py"],
    "timeout": 300
  },
  {
    "id": "image-requirements-match-lock",
    "argv": ["bash", "-c", "diff -u <(tail -n +3 requirements.txt) <(uv export --frozen --no-dev --no-hashes --no-emit-workspace --no-emit-project --all-packages --format requirements-txt)"],
    "timeout": 60
  }
]
```

### Description

从锁文件同步镜像依赖。无效文件的登记错误按单文件处理，任务产物按当前执行尝试定位与展示，同一尝试的续接共享目录。Agentic 发起的异步 Skill 子任务将源文件登记为内部工具结果。

### Checklist

- [x] 镜像依赖清单与锁文件一致。
- [x] 空文件与有效报表同批时，有效报表可以登记。
- [x] 重试排除旧产物，续接仍能读取同一尝试的产物。
- [x] 异步 Skill 源文件不会进入父任务最终投递。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "artifact/harness-skill",
    "ref": "RULE-018",
    "before": "登记共享工作区输出时，宿主基于可信执行归属和有效租约定位相对输出文件，经受控读取发布为独立不可变版本；只有版本提交后才产生可下载引用。",
    "rule": "登记共享工作区输出时，宿主基于可信执行归属、当前尝试和有效租约定位相对输出文件，经受控读取发布为独立不可变版本；只有版本提交后才产生可下载引用。续接使用同一次尝试的目录和已登记版本。任务交付和交付列表只读取各产物所有者当前尝试的交付产物。",
    "evidence": "TASK-027 的真实 workspace 执行、Runtime 工作区登记、任务中心与终态投递回归。"
  }
]
```

### Verification
- 2026-12-11T09:55:35.080Z FAIL commands=0/2 executed=1 deduped=0 elapsed=11586ms tests=51fb49909f88 head=7b9eca29475f dirty=1 tests-changed
  - task-output-attempt-and-delivery FAIL exit=1
  - image-requirements-match-lock NOT-RUN
- 2026-12-11T09:56:34.725Z PASS commands=2/2 executed=2 deduped=0 elapsed=13735ms tests=acfb8f61e583 head=7b9eca29475f dirty=1 tests-changed
  - task-output-attempt-and-delivery PASS exit=0
  - image-requirements-match-lock PASS exit=0

### Log

- [2026-12-11T09:51:09.711Z] started tests=31fd674e3958
