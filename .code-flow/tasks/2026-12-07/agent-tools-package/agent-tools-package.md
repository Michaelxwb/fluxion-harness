---
{"version":1,"requirement":"agent-tools-package"}
---
# Tasks: agent-tools-package

2026-12-26 · v0.8 · 待复核。全部为实施声明，未执行 task start/finish。

[PRD](agent-tools-package.prd.md) · [后端设计](agent-tools-package.backend.design.md) · [前端回归](agent-tools-package.frontend.design.md) · [人工场景](agent-tools-package.scenarios.md) · [候选实验](agent-tools-package.review.md#等价优化实测)

- **范围**　每项执行后端 §3.4 的等价要求及 §3.7 的失败与性能对照。既有的 001～009 保留编号并收窄范围。[旧 TASK-010～016 及其他行为变化](agent-tools-package.prd.md#体验优化与单独对齐)不属于本次可执行任务。017～022 为新增优化，023 汇总整链路验证。编号缺口有意保留。
- **顺序**　先用 001 固定基线。优先安排 P0 的 008、017 与 002～006，待两端声明稳定后做 009。007、018、019、020、022 按依赖验证 P1，021 最后评估 P2。只在路径互不冲突时并行，同一文件顺序合入后复测。023 在全部分支汇合后对照同一基线。
- **实施要求**　各组检查调用方、测试、夹具、配置、导入与导出。保留强类型、单一职责、函数不超过 50 行、参数化查询、显式失败与脱敏。纯搬迁及优化分开验证。禁止顺手修改 Prompt、授权、提示、协议、存量或前端，不增加兼容层、双读双写或运行期观测查询。
- **验证纪律**　先在声明的现有测试文件中补足可以发现错误实现的回归。拒绝、故障和并发场景由对应项负责。通过隔离库、真实文件及服务边界测量，严禁用 dev 共享库跑验收。每项在 Verification 记录对照版本、样本、实际差异与收益。未采用、跳过和未测如实记录，不把微测记成业务提速。023 汇总。人工场景不挂接自动测试。当前 Spec Delta 均为空。

## TASK-001: 固定工具行为、模型请求和性能基线

- **Status**: draft
- **Depends**:
- **Source**: agent-tools-package.backend.design.md#31-现状与边界, agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-01
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, artifact/harness-skill#RULE-010, persistence/harness-data#RULE-data-001, worker/harness-worker#RULE-worker-001, snapshot/harness-snapshot#RULE-snapshot-001, auth/harness-auth#RULE-auth-001, secret/harness-secret#RULE-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-002, im/harness-im#RULE-im-002, test/harness-test#RULE-test-001, snapshot/harness-snapshot#RULE-001
- **Paths**: .code-flow/tasks/2026-12-07/agent-tools-package/agent-tools-package.review.md, tests/architecture/test_agent_tools_boundaries.py, tests/agent_core/test_shared_attachment_tools.py, tests/agent_runtime/test_time_tools.py, tests/agent_runtime/test_export_tools.py, tests/agent_runtime/test_export_skill_package.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_agentic_tool_capabilities.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_worker/test_async_task_center_read.py, tests/agent_worker/test_task_message_outbox.py, tests/agent_core/test_prompt_builder.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/agent_runtime/test_memory_tools.py, tests/sdk/test_tool_registry.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "registry-baseline",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/agent_core/test_shared_attachment_tools.py",
      "tests/agent_runtime/test_time_tools.py",
      "tests/agent_runtime/test_export_tools.py",
      "tests/agent_runtime/test_export_skill_package.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_worker/test_agentic_tool_capabilities.py",
      "tests/agent_worker/test_schedule_tool_policy.py",
      "tests/agent_worker/test_async_task_center_read.py",
      "tests/agent_worker/test_task_message_outbox.py",
      "tests/agent_core/test_prompt_builder.py",
      "tests/agent_core/test_tool_execution_pipeline.py",
      "tests/agent_worker/test_scheduled_v2_read_api.py",
      "tests/agent_runtime/test_memory_tools.py",
      "tests/sdk/test_tool_registry.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01～04。以实施时的代码、依赖、构建和数据快照固定对照。在现有架构及两端测试中补基线断言，在复核记录写明版本与样本。分开记录探针、自动回归、端到端对照和未验证项。

- **Invariants / Failure cases**　I-01～05。正常聊天、工作区、空权限、草稿、互斥确认、定时智能计划和内部非定时构造分别取样。核对受信身份与动态 MCP。已知授权、恢复和展示缺陷单列，不能把它们固化成长期要求。
- **Verification**　捕获真实注册、模型请求字节、入口错误、副作用、读写键、审计、调度与交付。固定不同规模任务、计划、文件、技能、记忆及多轮样本，按 §3.7 登记并发、预热、样本权重、对照轮数、波动和资源计量。
- **Non-goals / Compatibility**　不改产品逻辑、配置或历史数据。不为采样增加运行期查询，禁止把 dev 探针当作隔离验收。

### Checklist

- [ ] 对照两端 40 个静态名称的条件并集，覆盖原始请求、钩子改写、拒绝、取消和恢复，补现有测试的缺项。
- [ ] 留存本人、管理、智能、Gateway 与 Console 的原始查询及耗时样本，记录文件、模型及外部执行次数和整批有效业务基准。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。

### Verification

- 尚未执行

## TASK-002: 收拢时间与技能读取工具定义

- **Status**: draft
- **Depends**: TASK-001
- **Source**: agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-04, B-03, B-04
- **Spec-Refs**: arch/harness-arch#RULE-001, time/harness-time#RULE-time-001, artifact/harness-skill#RULE-001, artifact/harness-skill#RULE-003, artifact/harness-skill#RULE-005, artifact/harness-skill#RULE-007, artifact/harness-skill#RULE-009, artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-015, artifact/harness-skill#RULE-019, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-010, worker/harness-worker#RULE-009, test/harness-test#RULE-test-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/**, packages/agent-tools/src/muad_agent_tools/runtime/**, packages/agent-core/src/muad_agent_core/time_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, packages/agent-tools/src/muad_agent_tools/ports.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, packages/agent-tools/src/muad_agent_tools/worker/**, tests/architecture/test_agent_tools_boundaries.py, tests/architecture/test_import_direction.py, tests/agent_runtime/test_time_tools.py, tests/agent_runtime/test_execution_defaults_settings.py, tests/agent_core/test_skill_context_window.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_agentic_skill_package.py, tests/agent_worker/test_agentic_tool_capabilities.py, tests/agent_worker/test_schedule_tool_policy.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-definitions",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/architecture/test_import_direction.py",
      "tests/agent_runtime/test_time_tools.py",
      "tests/agent_runtime/test_execution_defaults_settings.py",
      "tests/agent_core/test_skill_context_window.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_worker/test_agentic_skill_package.py",
      "tests/agent_worker/test_agentic_tool_capabilities.py",
      "tests/agent_worker/test_schedule_tool_policy.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01。将已有 TimeToolSet 整体迁入 shared，更新所有导入。收拢 load_skill、search_skills、read_skill_resource 的真实共性，聊天独有 search_skill_resource 声明归 runtime。保留两端处理器和注入条件。

- **Invariants / Failure cases**　I-01～03。时钟、日历、时区、正式键与冻结入口不变。原 manifest、资源索引、权限、路径校验、外置、并发和错误次序不变。
- **Verification**　比对真实目录及时间转换、空或只读技能、指令型技能、合法读取、越界、符号链接、非文本及不可用日历。对照原处理器调用、SQL、存储访问和模型请求。
- **Non-goals / Compatibility**　不改 execute 工厂、搜索匹配、分页、描述或 SDK。无旧 time_tools 转发和内核反向依赖。

### Checklist

- [ ] 更新导入、导出和夹具，补包边界与两端注册差异断言。
- [ ] 检查多入口、空目录与拒绝顺序，证明无额外读取。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。

### Verification

- 尚未执行

## TASK-003: 整理聊天文件工具并保留交付边界

- **Status**: draft
- **Depends**: TASK-001
- **Source**: agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-05
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-005, artifact/harness-skill#RULE-003, artifact/harness-skill#RULE-010, artifact/harness-skill#RULE-012, artifact/harness-skill#RULE-013, artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-018, persistence/harness-data#RULE-001, im/harness-im#RULE-im-004, im/harness-im#RULE-011, snapshot/harness-snapshot#RULE-snapshot-001, test/harness-test#RULE-test-001, worker/harness-worker#RULE-003
- **Paths**: packages/agent-tools/src/muad_agent_tools/runtime/**, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/archive_tools.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_core/test_shared_attachment_tools.py, tests/agent_runtime/test_attachment_tools.py, tests/agent_runtime/test_archive_tools.py, tests/agent_runtime/test_workspace_file_tool.py, tests/agent_runtime/test_artifact_output_registration.py, tests/agent_runtime/test_export_tools.py, tests/agent_runtime/test_export_skill_package.py, tests/agent_runtime/test_webchat_task_artifact_delivery.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "chat-files",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/agent_core/test_shared_attachment_tools.py",
      "tests/agent_runtime/test_attachment_tools.py",
      "tests/agent_runtime/test_archive_tools.py",
      "tests/agent_runtime/test_workspace_file_tool.py",
      "tests/agent_runtime/test_artifact_output_registration.py",
      "tests/agent_runtime/test_export_tools.py",
      "tests/agent_runtime/test_export_skill_package.py",
      "tests/agent_runtime/test_webchat_task_artifact_delivery.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01。收拢聊天工作区读取、附件检索与枚举、写入、追加、交付、创建归档声明及纯校验。已有共享附件、归档解析、看图与两项导出原位复用。

- **Invariants / Failure cases**　I-01、03～05。保持读图与读附件注册位置、共用抽取缓存、原授权、文件来源、不可变版本和交付键。写锁、存储客户端和发布租约归宿主。
- **Verification**　覆盖正常读写、空结果、越权、路径穿越、压缩包损坏、取消、写入中断、版本冲突和已发未知。断言原有清理、审计、错误、重复请求防护及存储访问次数。
- **Non-goals / Compatibility**　不修改文件可见范围、历史版本排序、当前尝试标记、交付协议或依赖加载方式。

### Checklist

- [ ] 核对每个声明、真实 handler 和授予能力，确保无模块顶层解析库。
- [ ] 验证失败清理和重复交付边界，对比正常及大文件耗时和 I/O。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。

### Verification

- 尚未执行

## TASK-004: 保留草稿、记忆和聊天提问的确认流程

- **Status**: draft
- **Depends**: TASK-002
- **Source**: agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-05, S-07, B-03
- **Spec-Refs**: arch/harness-arch#RULE-001, artifact/harness-skill#RULE-007, artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-015, memory/harness-memory#RULE-memory-001, memory/harness-memory#RULE-memory-002, memory/harness-memory#RULE-memory-003, memory/harness-memory#RULE-memory-004, memory/harness-memory#RULE-001, worker/harness-worker#RULE-002, worker/harness-worker#RULE-010, im/harness-im#RULE-020, snapshot/harness-snapshot#RULE-006, test/harness-test#RULE-test-001, arch/harness-arch#RULE-006
- **Paths**: packages/agent-tools/src/muad_agent_tools/runtime/**, apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_runtime/test_draft_tools.py, tests/agent_runtime/test_draft_authorization.py, tests/agent_runtime/test_memory_tools.py, tests/agent_runtime/test_memory_redesign_confirmation.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/agent_runtime/test_task_pending_human_answer.py, tests/agent_worker/test_scheduled_v2_human_races.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "draft-memory-question",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/agent_runtime/test_draft_tools.py",
      "tests/agent_runtime/test_draft_authorization.py",
      "tests/agent_runtime/test_memory_tools.py",
      "tests/agent_runtime/test_memory_redesign_confirmation.py",
      "tests/agent_runtime/test_human_question_single_delivery.py",
      "tests/agent_runtime/test_task_pending_human_answer.py",
      "tests/agent_worker/test_scheduled_v2_human_races.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01。聊天 skill_draft、recall、forget、remember 和 ask_user 的定义与无状态校验归 runtime，保持原注册条件。复用草稿服务、记忆候选和用户答复入口。

- **Invariants / Failure cases**　I-01～03、05。真实用户确认、槽位互斥、锁顺序、版本、挂起与恢复归宿主。取消、过期、迟到及重复答复不能多写、重复交付或复活终态。
- **Verification**　对照写开关、无授权、草稿试跑冲突、记忆拒绝与遗忘、普通文本提问、双答竞争及单次投递。逐项核对 Schema、错误和事务。
- **Non-goals / Compatibility**　不改后台提问、answer_task、确认交互或记忆检索排序。性能优化由 TASK-020 单独验证。

### Checklist

- [ ] 先验证装配与模型请求等价，再验证状态、权限和待答归属。
- [ ] 确认失败无额外写入和运行成本，覆盖原读写边界。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。

### Verification

- 尚未执行

## TASK-005: 收拢聊天中的计划管理和任务答复定义

- **Status**: draft
- **Depends**: TASK-001
- **Source**: agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-01, S-02, E-04
- **Spec-Refs**: arch/harness-arch#RULE-001, api/harness-api#RULE-api-001, api/harness-api#RULE-001, api/harness-api#RULE-003, api/harness-api#RULE-004, worker/harness-worker#RULE-002, worker/harness-worker#RULE-010, worker/harness-worker#RULE-006, worker/harness-worker#RULE-011, worker/harness-worker#RULE-016, persistence/harness-data#RULE-001, snapshot/harness-snapshot#RULE-snapshot-001, time/harness-time#RULE-time-001, test/harness-test#RULE-test-001, worker/harness-worker#RULE-003
- **Paths**: packages/agent-tools/src/muad_agent_tools/runtime/**, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_runtime/test_task_pending_human_answer.py, tests/agent_runtime/test_schedule_authoring_compiler.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py, tests/agent_runtime/test_scheduled_v2_draft_events.py, tests/agent_runtime/test_schedule_promotion.py, tests/agent_runtime/test_schedule_draft_preview_render.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_scheduled_v2_lifecycle.py, tests/agent_worker/test_schedule_queries_actions.py, tests/agent_worker/test_scheduled_skill_plan_e2e.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-management",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/agent_runtime/test_task_pending_human_answer.py",
      "tests/agent_runtime/test_schedule_authoring_compiler.py",
      "tests/agent_runtime/test_scheduled_v2_intent_tools.py",
      "tests/agent_runtime/test_scheduled_v2_draft_events.py",
      "tests/agent_runtime/test_schedule_promotion.py",
      "tests/agent_runtime/test_schedule_draft_preview_render.py",
      "tests/agent_worker/test_scheduled_v2_confirm.py",
      "tests/agent_worker/test_scheduled_v2_lifecycle.py",
      "tests/agent_worker/test_schedule_queries_actions.py",
      "tests/agent_worker/test_scheduled_skill_plan_e2e.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01。按 §3.3 收拢计划预览、目标枚举、创建与更新草稿、提升为计划、查询与管理、上下文确认及拒绝、取消任务和 answer_task 定义。沿用 HTTP 客户端和预览服务。

- **Invariants / Failure cases**　I-01、03～05。前置校验不执行 Skill。保留最新有效预览、真实用户确认、版本冲突、关闭推送和继承规则。回答既有问题仍核对任务、交互和主体。
- **Verification**　覆盖固定日报原参数与交付、计划操作、过期或重复确认、漂移拒绝、回包丢失、已终态和重复答复。比较原调用次数、幂等键、事件、锁和结果。
- **Non-goals / Compatibility**　不改变计划编译、触发、暂停、授权校验、推送或 Skill。list_tasks/get_task 由 TASK-009 负责。

### Checklist

- [ ] 检查互斥注册、确认来源、各工具说明和模型 Schema。
- [ ] 验证拒绝无业务提交，确认后只执行原定操作，原有投递与查询成本不增加。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。

### Verification

- 尚未执行

## TASK-006: 收拢 Worker 专有声明并保留原注册与裁决时机

- **Status**: draft
- **Depends**: TASK-002
- **Source**: agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: B-02
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-006, arch/harness-arch#RULE-007, artifact/harness-skill#RULE-018, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-009, worker/harness-worker#RULE-002, worker/harness-worker#RULE-010, worker/harness-worker#RULE-007, worker/harness-worker#RULE-009, persistence/harness-data#RULE-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001, worker/harness-worker#RULE-003, snapshot/harness-snapshot#RULE-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/worker/**, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/output_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/turn_result.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_worker/test_task_contracts.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py, tests/agent_worker/test_agentic_output_listing.py, tests/agent_worker/test_agentic_tool_capabilities.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_worker/test_scheduled_agent_turn.py, tests/agent_core/test_tool_execution_pipeline.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "worker-definitions",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/agent_worker/test_task_contracts.py",
      "tests/agent_worker/test_scheduled_v2_agentic_adapter.py",
      "tests/agent_worker/test_agentic_output_listing.py",
      "tests/agent_worker/test_agentic_tool_capabilities.py",
      "tests/agent_worker/test_schedule_tool_policy.py",
      "tests/agent_worker/test_scheduled_agent_turn.py",
      "tests/agent_core/test_tool_execution_pipeline.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01。将 Worker 的 record_result、list_outputs 和仅内部非定时智能分支的 ask_user 声明归 worker。按原处装配，保留允许表复制时点、处理器及裁决链。

- **Invariants / Failure cases**　I-01～05。定时不注册提问。立即提交只接受 Skill。已有内部问题校验、等待与异步挂起互斥、答复幂等和产物尝试范围保持原样。
- **Verification**　核对实际注册、目录、命令裁决与 handler 三处。区分正常入口、直接构造分支与待独立修复的授权差异。验证越权拒绝无新查询、旧尝试不混入、结果记录及中断无额外写入。
- **Non-goals / Compatibility**　不新增人机交互或企微入口。list_outputs 允许表缺陷单独评审，禁止附带改变授权、恢复结论或通知。

### Checklist

- [ ] 对照默认、单选、空材料和测试构造分支的原有可见性及权限。
- [ ] 核对处理器绑定、取消、超时和审计，记录授权风险与未测项。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。

### Verification

- 尚未执行

## TASK-007: 让聊天技能空查询跳过逐项匹配

- **Status**: draft
- **Depends**: TASK-002
- **Source**: agent-tools-package.backend.design.md#技能目录与空查询, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-04
- **Spec-Refs**: arch/harness-arch#RULE-001, artifact/harness-skill#RULE-001, artifact/harness-skill#RULE-007, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-010, auth/harness-auth#RULE-auth-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, tests/agent_runtime/test_skill_tools.py, tests/agent_core/test_prompt_builder.py, tests/agent_core/test_skill_context_window.py, tests/agent_worker/test_agentic_skill_package.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-search",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_core/test_prompt_builder.py",
      "tests/agent_core/test_skill_context_window.py",
      "tests/agent_worker/test_agentic_skill_package.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-03。聊天 search_skills 先走原 query 类型校验和分词，词表为空时直接使用本次完整授权目录，省去无意义的逐项拼接、大小写折叠和匹配。

- **Invariants / Failure cases**　I-02～04。保留 total_matches、目录顺序、整项预算、截断提示和原错误。非空仍按原 _matches 查找，不能从提示词截短目录检索。
- **Verification**　对比省略、空值、空白、非字符串、中文、平台、多词、同名、无匹配及 81 项反例。断言空词不调用逐项匹配，正常结果逐字节相同。计空查与非空耗时及分配。
- **Non-goals / Compatibility**　不改 Worker、授权、匹配范围或排序，无新增索引、外部读取或长期缓存。

### Checklist

- [ ] 扩展现有搜索样本及失败对照，验证大目录原命中和截断边界。
- [ ] 证明空查局部成本下降，非空路径不退化，SQL 与存储访问不增加。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。

### Verification

- 尚未执行

## TASK-008: 合并任务页关联查询并精简详情子任务投影

- **Status**: draft
- **Depends**: TASK-001
- **Source**: agent-tools-package.backend.design.md#任务列表与子任务详情, agent-tools-package.backend.design.md#并发与一致性, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能, agent-tools-package.frontend.design.md#31-现状与边界, agent-tools-package.frontend.design.md#39-可访问性与浏览器验证
- **Scenarios**: S-03, S-06, E-06, B-05
- **Spec-Refs**: arch/harness-arch#RULE-001, artifact/harness-skill#RULE-010, artifact/harness-skill#RULE-018, api/harness-api#RULE-api-001, persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, auth/harness-auth#RULE-auth-001, worker/harness-worker#RULE-010, im/harness-im#RULE-006, im/harness-im#RULE-011, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/task_service.py, apps/agent-worker/src/muad_agent_worker/api/tasks.py, tests/agent_worker/test_async_task_center_read.py, tests/agent_worker/test_task_queries.py, tests/agent_worker/test_task_service.py, tests/agent_worker/test_admin_tasks.py, tests/agent_runtime/test_task_handoff.py, tests/agent_runtime/test_task_pending_human_answer.py, tests/gateway/test_async_task_center.py, tests/console_tasks/test_tasks_api.py, tests/console_tasks/test_worker_client.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-file-queries",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_async_task_center_read.py",
      "tests/agent_worker/test_task_queries.py",
      "tests/agent_worker/test_task_service.py",
      "tests/agent_worker/test_admin_tasks.py",
      "tests/agent_runtime/test_task_handoff.py",
      "tests/agent_runtime/test_task_pending_human_answer.py",
      "tests/gateway/test_async_task_center.py",
      "tests/console_tasks/test_tasks_api.py",
      "tests/console_tasks/test_worker_client.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-02。保留 TaskService.list 页与总数。在本人及管理共用的 list_payloads 中一次批量获取本页和直接子任务状态及文件存在性。详情子任务只投影 id、status、item_key、create_time。

- **Invariants / Failure cases**　I-03～05、RISK-01。复用 CURRENT_TASK_OUTPUT 与逻辑文件 ID 非空要求。父子同页分别计算，只认自身与直接子任务，不跨尝试、不放大计数。保留原权限、排序、错误、事务、详情字段和管理端额外事实。
- **Verification**　逐页比对完整 payload 及总数。覆盖空授权、跨租户、空页、同时间深页、父子孙、多次尝试、多版本、零字节、软删、部分失败、待答与并发提交。检查生成列和失败时无懒加载。对照 Gateway、Console 与前端已有投影。
- **Non-goals / Compatibility**　不调整文件标识、取件优先级、权限或展示，不新增查询补齐详情既有差异。无数据迁移。

### Checklist

- [ ] 隔离库中核实非空业务查询 5→3、空页 2→2，原详情查询不增加。核对已结束、等待态和管理端各自边界。
- [ ] 复测大扇出、存储计划、逻辑读块、WAL、资源及分路径 P50/P95，单列异常波动及复核结论。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。

### Verification

- 尚未执行

## TASK-009: 保留两端任务查询协议并精简定时摘要读取

- **Status**: draft
- **Depends**: TASK-005, TASK-006, TASK-008
- **Source**: agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#智能执行摘要与聊天协议, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-03, E-06, B-02
- **Spec-Refs**: arch/harness-arch#RULE-001, api/harness-api#RULE-api-001, persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-010, worker/harness-worker#RULE-007, worker/harness-worker#RULE-009, worker/harness-worker#RULE-010, auth/harness-auth#RULE-auth-001, time/harness-time#RULE-time-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/runtime/**, packages/agent-tools/src/muad_agent_tools/worker/**, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/task_query.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_worker/test_scheduled_agent_turn_e2e.py, tests/agent_worker/test_scheduled_v2_executors.py, tests/agent_worker/test_task_queries.py, tests/agent_worker/test_async_task_center_read.py, tests/agent_runtime/test_task_handoff.py, tests/agent_runtime/test_task_pending_human_answer.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-query-contract",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/agent_worker/test_schedule_tool_policy.py",
      "tests/agent_worker/test_scheduled_agent_turn_e2e.py",
      "tests/agent_worker/test_scheduled_v2_executors.py",
      "tests/agent_worker/test_task_queries.py",
      "tests/agent_worker/test_async_task_center_read.py",
      "tests/agent_runtime/test_task_handoff.py",
      "tests/agent_runtime/test_task_pending_human_answer.py",
      "tests/agent_runtime/test_scheduled_v2_intent_tools.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01、02。分两步验证。先按各自原协议抽离 list_tasks/get_task 声明，再为 DbTaskQuery 的列表和详情共用原 task_summary 所需的 11 列投影，禁止读入无用输入与快照。

- **Invariants / Failure cases**　I-01～05。聊天 status/page、HTTP 总数、待答与原错误保持。Worker 保留 limit、tasks、FOUND/NOT_FOUND、原排序、页大小与本人同 Agent 范围。沿用摘要字段选择、去空白、截断和时间序列化。
- **Verification**　使用真实查询样本覆盖正常、无结果、无效编号、越权、长结果、大快照、不同状态和旧调用。原错误次序、裁决时机与模型请求相同。检验生成列、各一次 SQL、传输、解码、P50/P95 和完整工具返回。
- **Non-goals / Compatibility**　不增加总数、筛选、翻页参数、摘要字段或汇总工具。不双解析、不改列表与详情单选权限，不调整历史修订。

### Checklist

- [ ] 先比对双端定义、权限及成功失败封套，补实际 DbTaskQuery 回归。
- [ ] 单独证明缩列收益及无延迟补查，保留原聊天和智能计划能力边界。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。

### Verification

- 尚未执行

## TASK-017: 精简计划列表取数并保留原分页结果

- **Status**: draft
- **Depends**: TASK-008
- **Source**: agent-tools-package.backend.design.md#计划列表, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能, agent-tools-package.frontend.design.md#31-现状与边界, agent-tools-package.frontend.design.md#39-可访问性与浏览器验证
- **Scenarios**: S-02, S-06, B-05
- **Spec-Refs**: persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, worker/harness-worker#RULE-worker-001, im/harness-im#RULE-006, auth/harness-auth#RULE-auth-001, api/harness-api#RULE-api-001, time/harness-time#RULE-time-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/agent_worker/test_scheduled_v2_last_fires.py, tests/agent_worker/test_schedule_queries_actions.py, tests/gateway/test_scheduled_v2_task_center.py, tests/console_tasks/test_schedules_api.py, tests/console_tasks/test_worker_client.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-fields",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_scheduled_v2_read_api.py",
      "tests/agent_worker/test_scheduled_v2_last_fires.py",
      "tests/agent_worker/test_schedule_queries_actions.py",
      "tests/gateway/test_scheduled_v2_task_center.py",
      "tests/console_tasks/test_schedules_api.py",
      "tests/console_tasks/test_worker_client.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-02。收窄 ScheduleReadService.list_page 主查询，只取计划展示所需七列、修订 ID、mode 和 timezone。原外连接、独立总数及批量读取不变。

- **Invariants / Failure cases**　I-04、05。保留租户、所有者、Agent 集合、状态、原分页和排序。缺修订仍占页和总数但不生成条目，禁止补页。空授权直接返回。
- **Verification**　用现有计划、触发、执行和待答夹具覆盖同时间、缺失修订、无历史、多页、空页及并发切换。核对最近一次触发、时间、待答标记、授权拒绝和失败。测 Gateway 整体收集和 Console 用户操作。
- **Non-goals / Compatibility**　不变更计划详情、业务结论、暂停准入、投递和前端。禁止延迟加载及逐项回表。

### Checklist

- [ ] 断言投影列、页序、总数和批量语句边界，验证入口各自的原输出。
- [ ] 比较大修订传输、解码成本、读块、内存和完整列表延迟。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-018: 复用本次技能目录的预算判定和行文本

- **Status**: draft
- **Depends**: TASK-007
- **Source**: agent-tools-package.backend.design.md#技能目录与空查询, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-04
- **Spec-Refs**: arch/harness-arch#RULE-001, artifact/harness-skill#RULE-001, snapshot/harness-snapshot#RULE-snapshot-001, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001, snapshot/harness-snapshot#RULE-002
- **Paths**: packages/agent-core/src/muad_agent_core/prompt/builder.py, packages/agent-core/src/muad_agent_core/agent/runner.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, tests/agent_core/test_prompt_builder.py, tests/agent_runtime/test_runner_executor.py, tests/agent_runtime/test_skill_tools.py, tests/agent_core/test_skill_context_window.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "prompt-catalog",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_core/test_prompt_builder.py",
      "tests/agent_runtime/test_runner_executor.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_core/test_skill_context_window.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-03。复用内核目录格式化与预算逻辑，已考察项在本次默认装配中仅渲染一次。保留 Runtime 构造请求时的截断诊断及完整 request.skills。

- **Invariants / Failure cases**　I-01、02、05。自定义构建器收到完整目录，默认构建器单用仍限预算。首丢键、告警时机和计数、条目顺序、字节、空行、语言、时区与模板标记均不变。
- **Verification**　覆盖空目录、恰满、首条超限、条数及 UTF-8 字节越界、早停、独立构造、非默认 builder、不同用户与目录尾部检索。按每次装配计渲染次数，比较完整请求原始字节。
- **Non-goals / Compatibility**　禁止改提示内容、把截断目录用于检索、预渲染全部丢弃项或增加跨请求缓存。

### Checklist

- [ ] 用 test_runner_executor 对照告警和调用时点，test_prompt_builder 锁定原文与边界。
- [ ] 验证重复渲染消除，空及大目录 CPU、内存、完整装配时间和外部访问不退化。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-019: 仅在同次工具调用内复用参数校验器

- **Status**: draft
- **Depends**: TASK-001
- **Source**: agent-tools-package.backend.design.md#参数校验, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: E-04, B-03
- **Spec-Refs**: arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, arch/harness-arch#RULE-007, snapshot/harness-snapshot#RULE-009, secret/harness-secret#RULE-001, artifact/harness-skill#RULE-005, test/harness-test#RULE-test-001, snapshot/harness-snapshot#RULE-001
- **Paths**: packages/agent-core/src/muad_agent_core/tools/pipeline.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_core/test_tool_contract.py, tests/agent_core/test_tool_events.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "validator-reuse",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_core/test_tool_execution_pipeline.py",
      "tests/agent_core/test_tool_contract.py",
      "tests/agent_core/test_tool_events.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-04。ToolExecutionPipeline.prepare_execution 为同一次调用只准备一个同方言的校验器，保留钩子前后两次完整实例校验和原 Schema 自检。

- **Invariants / Failure cases**　I-02、03、05。保留最佳错误选择与脱敏、异常类型、审计时点及钩子后身份重建。原参数无效不能进入钩子，改写无效不得进入受信读操作、授权或执行。
- **Verification**　用原严格注册表和失败样本覆盖 $schema、无格式检查、组合约束、多错、非法 Schema、敏感值、钩子改写/失败、取消、审批重放与并发。校验参数哈希、错误字段、顺序、派发次数及单次准备成本。
- **Non-goals / Compatibility**　不改示例生成，不用首错替代 best_match，不跳过二次校验，不缓存跨调用或可变定义。

### Checklist

- [ ] 对比原始无效、改写无效、成功和重放的调用序列与结果。
- [ ] 证明正常双校验成本下降，拒绝路径不退化，定义稳定性不可证时保留原实现。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-020: 复用静态记忆定义并减少召回序列化

- **Status**: draft
- **Depends**: TASK-004
- **Source**: agent-tools-package.backend.design.md#记忆定义和召回, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-07
- **Spec-Refs**: arch/harness-arch#RULE-001, memory/harness-memory#RULE-memory-001, memory/harness-memory#RULE-memory-002, memory/harness-memory#RULE-memory-003, memory/harness-memory#RULE-memory-004, memory/harness-memory#RULE-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/runtime/**, apps/agent-runtime/src/muad_agent_runtime/application/memory_tools.py, tests/agent_runtime/test_memory_tools.py, tests/agent_runtime/test_execution_defaults_settings.py, tests/agent_runtime/test_memory_redesign_confirmation.py, tests/architecture/test_agent_tools_boundaries.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "memory-cost",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_memory_tools.py",
      "tests/agent_runtime/test_execution_defaults_settings.py",
      "tests/agent_runtime/test_memory_redesign_confirmation.py",
      "tests/architecture/test_agent_tools_boundaries.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-04。分开验证静态记忆工具 Schema 模板和 _recall_payload 的重复序列化。模板只含常量，每次独立深复制并绑定当前处理器。召回输出复用最终编码，按 §3.6 评估逐项计量。

- **Invariants / Failure cases**　I-01～05。沿用原开关和 forget/remember 的注册条件，保持分类、枚举和字段顺序。保留完整授权查询、候选排序、缺行跳过、原两阶段预算、锁序、确认及删除语义。
- **Verification**　交替租户和开关，篡改一份嵌套 Schema 后检查其他执行。覆盖中文、转义、零项、边界恰满、截断、最终封套超限和并发删除。比对原 UTF-8 正文、错误、写入、序列化次数和装配分配。
- **Non-goals / Compatibility**　不缓存用户内容、选择结果、处理器或锁。无配置变更和新序列化协议。

### Checklist

- [ ] 补记忆样本、最终封套超限失败与拒绝无写入断言。
- [ ] 分别记录模板生成和召回编码收益，确认 SQL 与完整读写路径不退化。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-021: 验证并按收益复用注册表内的模型工具定义

- **Status**: draft
- **Depends**: TASK-009, TASK-019
- **Source**: agent-tools-package.backend.design.md#模型工具定义复用, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-05, B-03
- **Spec-Refs**: arch/harness-arch#RULE-001, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-009, auth/harness-auth#RULE-auth-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001, snapshot/harness-snapshot#RULE-001
- **Paths**: packages/agent-core/src/muad_agent_core/tools/registry.py, tests/sdk/test_tool_registry.py, tests/agent_core/test_runner.py, tests/agent_core/test_tool_contract.py, tests/agent_worker/test_agentic_tool_capabilities.py, tests/agent_worker/test_schedule_tool_policy.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "model-tools-reuse",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/sdk/test_tool_registry.py",
      "tests/agent_core/test_runner.py",
      "tests/agent_core/test_tool_contract.py",
      "tests/agent_worker/test_agentic_tool_capabilities.py",
      "tests/agent_worker/test_schedule_tool_policy.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-04。仅在单个 ToolRegistry 内按需复用原 model_tools 元组。成功新增注册时失效，下一次请求包含新工具，已发请求保持原样。

- **Invariants / Failure cases**　I-01、02、05。原顺序、名称冲突分配和反查不变，重复注册仍抛原错。分清冻结定义与嵌套可变 Schema。每个运行的 handler 及授权互相隔离。
- **Verification**　覆盖空表、单轮、多轮重试、追加与重复注册、MCP 碰撞、异常结束、并发实例及旧引用释放。逐轮核对实际请求、构造次数、首次成本、常驻内存和完整调用耗时。
- **Non-goals / Compatibility**　无全局或跨运行缓存，不复用请求负载，不修改注册策略。若无净收益或隔离不可证，记录不采用结论。

### Checklist

- [ ] 证明注册后立即生效，旧请求不变且不会复用其他身份权限。
- [ ] 对照首次请求和多轮，检查内存及回收，记录有依据的取舍。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-022: 减少资源搜索截断后的无效匹配

- **Status**: draft
- **Depends**: TASK-002
- **Source**: agent-tools-package.backend.design.md#技能资源搜索, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: B-04
- **Spec-Refs**: artifact/harness-skill#RULE-003, artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-015, artifact/harness-skill#RULE-019, snapshot/harness-snapshot#RULE-snapshot-001, test/harness-test#RULE-test-001
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/skill_resources.py, tests/agent_core/test_skill_context_window.py, tests/agent_runtime/test_skill_tools.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "literal-search",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_core/test_skill_context_window.py",
      "tests/agent_runtime/test_skill_tools.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-03。沿用 SDK search_literal 的逐行读取与原 UTF-8 解码，确定多于最大命中数后停止后续匹配、折叠与窗口维护。

- **Invariants / Failure cases**　I-02、03。第 N+1 个真实命中才确定截断。命中前后上下文、行号、字面量、返回顺序、尾部解码错误、关闭文件和异常分类保持原样。
- **Verification**　复用临时文件和技能夹具，覆盖无命中、恰好 N、N+1、相邻命中、跨语言、CRLF、上下文边界、截断后非法 UTF-8 和读取失败。对照实际工具正文、逐行错误、读取字节和处理时间。
- **Non-goals / Compatibility**　不提前结束读取、不新增游标、不改变超长行、分页或路径校验。

### Checklist

- [ ] 补尾段异常和恰满不截断回归，验证真实文件与工具两层。
- [ ] 证明高命中 CPU 下降、低命中和无命中不退化，存储与 SQL 无额外访问。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行

## TASK-023: 验证合并后的行为等价、数据库读量和整链路收益

- **Status**: draft
- **Depends**: TASK-003, TASK-017, TASK-018, TASK-020, TASK-021, TASK-022
- **Source**: agent-tools-package.backend.design.md#25-验收条件, agent-tools-package.backend.design.md#42-发布与回滚, agent-tools-package.backend.design.md#44-存量检查与迁移, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能, agent-tools-package.frontend.design.md#31-现状与边界, agent-tools-package.frontend.design.md#39-可访问性与浏览器验证
- **Scenarios**: S-01, S-03, S-04, S-06, B-02, B-05
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, artifact/harness-skill#RULE-010, persistence/harness-data#RULE-data-001, worker/harness-worker#RULE-worker-001, snapshot/harness-snapshot#RULE-snapshot-001, auth/harness-auth#RULE-auth-001, secret/harness-secret#RULE-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-002, im/harness-im#RULE-im-002, test/harness-test#RULE-test-001, snapshot/harness-snapshot#RULE-001, persistence/harness-data#RULE-001, im/harness-im#RULE-006, api/harness-api#RULE-api-001, time/harness-time#RULE-time-001
- **Paths**: .code-flow/tasks/2026-12-07/agent-tools-package/agent-tools-package.review.md, tests/architecture/test_agent_tools_boundaries.py, tests/agent_core/test_prompt_builder.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_runtime/test_skill_tools.py, tests/agent_runtime/test_memory_tools.py, tests/agent_worker/test_async_task_center_read.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/agent_worker/test_schedule_tool_policy.py, tests/gateway/test_async_task_center.py, tests/gateway/test_scheduled_v2_task_center.py, tests/console_tasks/test_tasks_api.py, tests/console_tasks/test_schedules_api.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "combined-equivalence",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/agent_core/test_prompt_builder.py",
      "tests/agent_core/test_tool_execution_pipeline.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_runtime/test_memory_tools.py",
      "tests/agent_worker/test_async_task_center_read.py",
      "tests/agent_worker/test_scheduled_v2_read_api.py",
      "tests/agent_worker/test_schedule_tool_policy.py",
      "tests/gateway/test_async_task_center.py",
      "tests/gateway/test_scheduled_v2_task_center.py",
      "tests/console_tasks/test_tasks_api.py",
      "tests/console_tasks/test_schedules_api.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-01～04、NFR-01～04。集成所有已验证变更，在与 TASK-001 相同的隔离环境执行交叉回归并按后端 §3.7 复测整批有效业务。把版本、差异、结果及未测项更新至复核记录。

- **Invariants / Failure cases**　I-01～05、RISK-01～03。拒绝、错误、恢复和失败路径不能以样本剔除方式提高成功率。只读事务与真实写入分开验证。不得重放真实用户副作用。
- **Verification**　同一身份、脚本和输入对照请求原文、字段、错误、权限、持久化及外部调用。重放原存量契约与等待中的执行。分组核对 SQL、读写块、临时块、WAL、传输、CPU、内存、模型轮次、P50/P95、吞吐、成功率及整批耗时。
- **Non-goals / Compatibility**　不新增基准服务、运行时开关、数据迁移、前端或行为修正。CLI 测试通过不能代替性能证据和用户验收。

### Checklist

- [ ] 以固定业务组合证明数据库逻辑读块和整体耗时均下降，关键路径无退化。排查尾延迟异常，证据不足时不得作通过结论。
- [ ] 逐组列出采用与未采用的候选、原缺陷和回退边界。人工场景状态另记，留待完整验收及审查。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created

### Verification

- 尚未执行
