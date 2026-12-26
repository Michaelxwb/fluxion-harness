---
{"version":1,"requirement":"agent-tools-package"}
---
# Tasks: agent-tools-package

2026-12-26 · v0.8 · 按下列依赖顺序实施，执行记录见各项 Log 和 Verification。

[PRD](agent-tools-package.prd.md) · [后端设计](agent-tools-package.backend.design.md) · [前端回归](agent-tools-package.frontend.design.md) · [人工场景](agent-tools-package.scenarios.md) · [候选实验](agent-tools-package.review.md#等价优化实测)

- **范围**　每项执行后端 §3.4 的等价要求及 §3.7 的失败与性能对照。既有的 001～009 保留编号并收窄范围。[旧 TASK-010～016 及其他行为变化](agent-tools-package.prd.md#体验优化与单独对齐)不属于本次可执行任务。017～022 为新增优化，023 汇总整链路验证。编号缺口有意保留。
- **顺序**　先用 001 固定基线。优先安排 P0 的 008、017 与 002～006，待两端声明稳定后做 009。007、018、019、020、022 按依赖验证 P1，021 最后评估 P2。只在路径互不冲突时并行，同一文件顺序合入后复测。023 在全部分支汇合后对照同一基线。
- **实施要求**　各组检查调用方、测试、夹具、配置、导入与导出。保留强类型、单一职责、函数不超过 50 行、参数化查询、显式失败与脱敏。纯搬迁及优化分开验证。禁止顺手修改 Prompt、授权、提示、协议、存量或前端，不增加兼容层、双读双写或运行期观测查询。
- **验证纪律**　先在声明的现有测试文件中补足可以发现错误实现的回归。拒绝、故障和并发场景由对应项负责。通过隔离库、真实文件及服务边界测量，严禁用 dev 共享库跑验收。每项在 Verification 记录对照版本、样本、实际差异与收益。未采用、跳过和未测如实记录，不把微测记成业务提速。023 汇总。人工场景不挂接自动测试。当前 Spec Delta 均为空。

## TASK-001: 固定工具行为、模型请求和性能基线

- **Status**: done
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

- [x] 对照两端 40 个静态名称的条件并集，覆盖原始请求、钩子改写、拒绝、取消和恢复，补现有测试的缺项。
- [x] 留存本人、管理、智能、Gateway 与 Console 的原始查询及耗时样本，记录文件、模型及外部执行次数和整批有效业务基准。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。
- [2026-12-25T17:16:16.662Z] started tests=3419f306a0cc

### Verification

- 对照 03454706，已记录真实 Provider 请求、互斥授权、失败及副作用边界。隔离库 12 项与消费端 6 项分别完成 1,440 及 720 次调用，完整口径与基线见 review.md「实施基线」。仅使用合成身份与测试端口，不推断线上分布。
- 2026-12-25T17:25:06.241Z PASS commands=1/1 executed=1 deduped=0 elapsed=112285ms tests=3419f306a0cc head=034547069cf5 dirty=1
  - registry-baseline PASS exit=0
## TASK-002: 收拢时间与技能读取工具定义

- **Status**: done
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

- [x] 更新导入、导出和夹具，补包边界与两端注册差异断言。
- [x] 检查多入口、空目录与拒绝顺序，证明无额外读取。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。
- [2026-12-25T17:25:21.789Z] started tests=1c712d8d41ff

### Verification

- 对照 03454706，两端使用同一时间工具，时区解析仍从内核直接导入。三项共享声明保留各端键顺序、必填项、并发、外置及空权限分支。宿主 manifest、路径、日历、命令和全部存储调用未改。已增加内核反向依赖检查。
- 2026-12-25T17:28:14.082Z PASS commands=1/1 executed=1 deduped=0 elapsed=71324ms tests=1c712d8d41ff head=034547069cf5 dirty=1
  - skill-definitions PASS exit=0
## TASK-003: 整理聊天文件工具并保留交付边界

- **Status**: done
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

- [x] 核对每个声明、真实 handler 和授予能力，确保无模块顶层解析库。
- [x] 验证失败清理和重复交付边界，对比正常及大文件耗时和 I/O。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。
- [2026-12-25T17:25:22.013Z] started tests=6948c4e9349a

### Verification

- 以 03454706 为对照，启用及禁用工作区的注册次序、声明、处理器和读写键一致。原线程池和存储调用保持原位。1 KiB / 1 MiB 的各 100 次 ZIP 打包解包内容一致，打包 CPU 中位数 25.35→16.33 / 2133.81→1637.04 μs，独立批次的波动不作为搬迁收益。
- 2026-12-25T17:33:03.982Z PASS commands=1/1 executed=1 deduped=0 elapsed=159136ms tests=6948c4e9349a head=034547069cf5 dirty=1
  - chat-files PASS exit=0
## TASK-004: 保留草稿、记忆和聊天提问的确认流程

- **Status**: done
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

- [x] 先验证装配与模型请求等价，再验证状态、权限和待答归属。
- [x] 确认失败无额外写入和运行成本，覆盖原读写边界。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。
- [2026-12-25T17:28:34.015Z] started tests=ca02acdd2ab6

### Verification

- 对照 03454706，草稿写键优先级和原处理器绑定新增断言。聊天参数校验在占用待答槽前完成，记忆写开关仍由宿主决定。九项 CPU 对照的有序结果摘要一致，数据访问及事务边界未改，记忆的生成开销另在 020 评估。
- 2026-12-25T17:33:36.254Z PASS commands=1/1 executed=1 deduped=0 elapsed=190890ms tests=ca02acdd2ab6 head=034547069cf5 dirty=1
  - draft-memory-question PASS exit=0
## TASK-005: 收拢聊天中的计划管理和任务答复定义

- **Status**: done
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

- [x] 检查互斥注册、确认来源、各工具说明和模型 Schema。
- [x] 验证拒绝无业务提交，确认后只执行原定操作，原有投递与查询成本不增加。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。
- [2026-12-25T17:25:37.425Z] started tests=d6fcf24a880f

### Verification

- 03454706 普通、允许确认、允许拒绝三类装配的定义及元数据合计 63,871 字节，迁移前后逐字节相同。测试核对只读资源键、写操作串行及互斥动作，宿主保留预检、确认身份、错误映射与投递。
- 2026-12-25T17:33:51.637Z PASS commands=1/1 executed=1 deduped=0 elapsed=147334ms tests=d6fcf24a880f head=034547069cf5 dirty=1
  - schedule-management PASS exit=0
## TASK-006: 收拢 Worker 专有声明并保留原注册与裁决时机

- **Status**: done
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

- [x] 对照默认、单选、空材料和测试构造分支的原有可见性及权限。
- [x] 核对处理器绑定、取消、超时和审计，记录授权风险与未测项。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。
- [2026-12-25T17:28:34.179Z] started tests=f2236c263252

### Verification

- 在 03454706 基线上仅迁移三项 Worker 声明。record_result 的非法状态不暂存，实例不共享结果。保留原 allowlist 复制时点和单选查询授权风险，定时依旧没有 ask_user。未接企微。
- 2026-12-25T17:34:33.681Z PASS commands=1/1 executed=1 deduped=0 elapsed=74008ms tests=f2236c263252 head=034547069cf5 dirty=1
  - worker-definitions PASS exit=0
## TASK-007: 让聊天技能空查询跳过逐项匹配

- **Status**: done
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

- [x] 扩展现有搜索样本及失败对照，验证大目录原命中和截断边界。
- [x] 证明空查局部成本下降，非空路径不退化，SQL 与存储访问不增加。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。
- [2026-12-25T17:28:34.331Z] started tests=28c26f4a3526

### Verification

- 与 03454706 同设备交替跑三批，各 300 轮。100 个技能空查询的 CPU P50/P95 从 126.33/144.67 降至 85.46/101.67 μs，多词查询从 104.33/122.58 到 102.83/121.96 μs。输出摘要一致，无外部访问。省略与 Unicode 空白输入均断言不调用匹配器。
- 2026-12-25T17:35:06.280Z PASS commands=1/1 executed=1 deduped=0 elapsed=58596ms tests=28c26f4a3526 head=034547069cf5 dirty=1
  - skill-search PASS exit=0
## TASK-008: 合并任务页关联查询并精简详情子任务投影

- **Status**: done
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

- [x] 隔离库中核实非空业务查询 5→3、空页 2→2，原详情查询不增加。核对已结束、等待态和管理端各自边界。
- [x] 复测大扇出、存储计划、逻辑读块、WAL、资源及分路径 P50/P95，单列异常波动及复核结论。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。
- [2026-12-25T17:25:37.592Z] started tests=a80071df9f41

### Verification

- 03454706 与候选同库交替，8 条路径三批各 40 轮，双方各 960 次有序结果和事务全等。每轮 34→24 SELECT，6,103→4,365 个共享命中，行体积 2,245,308→785,812 字节，合计 11,414→9,656 ms，CPU 7,102→6,523 ms，峰值 RSS 三批均降。除详情子行外按两端实际消费的 35 列加载列表，禁止延迟补查。后台高扇出 P95 16.47→13.32 ms，小租户 12.68→11.80 ms。空页另测 3×160 次，均 2 条 SELECT、1,124 块，合池 P50/P95 为 10.71/15.86→10.68/15.17 ms，总时长波动 +0.5%。物理读取、临时读写、WAL 均为零。
- 2026-12-25T17:35:11.996Z PASS commands=1/1 executed=1 deduped=0 elapsed=63791ms tests=a80071df9f41 head=034547069cf5 dirty=1
  - task-file-queries PASS exit=0
## TASK-009: 保留两端任务查询协议并精简定时摘要读取

- **Status**: done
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

- [x] 先比对双端定义、权限及成功失败封套，补实际 DbTaskQuery 回归。
- [x] 单独证明缩列收益及无延迟补查，保留原聊天和智能计划能力边界。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-26] 按功能等价与性能约束修订范围和验收。
- [2026-12-25T17:35:32.640Z] started tests=86abe0d3e5c6

### Verification

- 隔离 PostgreSQL，列表、详情分别 360 对，原有结果和事务一致，各 1 条 SQL，行体积 90,912→1,752 B、9,081→169 B。首次仅缩列时单条尾延迟波动，改用共用的参数化查询后，合并样本 P50/P95 分别 2.06/2.99→1.65/2.43 ms、1.55/2.31→1.38/2.05 ms。原工具契约、身份隔离和同时间排序由回归校验。
- 2026-12-25T17:42:58.420Z PASS commands=1/1 executed=1 deduped=0 elapsed=75314ms tests=86abe0d3e5c6 head=034547069cf5 dirty=1
  - task-query-contract PASS exit=0
## TASK-017: 精简计划列表取数并保留原分页结果

- **Status**: done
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

- [x] 断言投影列、页序、总数和批量语句边界，验证入口各自的原输出。
- [x] 比较大修订传输、解码成本、读块、内存和完整列表延迟。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-25T17:35:32.801Z] started tests=67be5dca8d7c

### Verification

- 隔离 PostgreSQL，每路径 360 对。计划列表行体积 182,940→6,280 B，4 条 SQL、82 个命中块不变。空页 2 条、空授权 0 条，缺修订不补页。三批 P50/P95 中位 5.56/7.18→5.02/6.92 ms，合并样本 P95 7.49→7.67 ms 存在波动，留待整批再测。
- 2026-12-25T17:42:32.419Z PASS commands=1/1 executed=1 deduped=0 elapsed=48802ms tests=67be5dca8d7c head=034547069cf5 dirty=1
  - schedule-fields PASS exit=0
## TASK-018: 复用本次技能目录的预算判定和行文本

- **Status**: done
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

- [x] 用 test_runner_executor 对照告警和调用时点，test_prompt_builder 锁定原文与边界。
- [x] 验证重复渲染消除，空及大目录 CPU、内存、完整装配时间和外部访问不退化。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-25T17:35:32.954Z] started tests=3e2d11027db4

### Verification

- 100 个中文技能，三批各 300 次配对，完整默认装配 CPU P50/P95 79.56/89.58→53.88/66.42 μs，输出摘要一致。共用有界行生成逻辑也用于 Runtime 的技能检索，空查询 P50 109.15→64.83 μs，多词 90.50→89.58 μs。保留全量技能元组，截断时只渲染到首条越界，仍在构造请求时告警。
- 2026-12-25T17:45:12.886Z PASS commands=1/1 executed=1 deduped=0 elapsed=57603ms tests=3e2d11027db4 head=034547069cf5 dirty=1
  - prompt-catalog PASS exit=0
## TASK-019: 仅在同次工具调用内复用参数校验器

- **Status**: done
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

- [x] 对比原始无效、改写无效、成功和重放的调用序列与结果。
- [x] 证明正常双校验成本下降，拒绝路径不退化，定义稳定性不可证时保留原实现。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-25T17:43:04.459Z] started tests=d581a7290aca

### Verification

- 三批各 300 次，同一成功调用保持双校验，CPU P50/P95 628.21/684.25→359.71/500.04 μs。原参不通过不生成快照。钩子前后比较 Schema 的有序 JSON，发生变化或无法比较就重新自检并构建。回归包括方言、格式、错误选择、审计、授权、审批重放和调用间隔离。
- 2026-12-25T17:46:01.162Z PASS commands=1/1 executed=1 deduped=0 elapsed=4226ms tests=d581a7290aca head=034547069cf5 dirty=1
  - validator-reuse PASS exit=0
## TASK-020: 复用静态记忆定义并减少召回序列化

- **Status**: done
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

- [x] 补记忆样本、最终封套超限失败与拒绝无写入断言。
- [x] 分别记录模板生成和召回编码收益，确认 SQL 与完整读写路径不退化。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-25T17:45:27.539Z] started tests=d2da79db7239

### Verification

- 三批各 300 次，三份定义装配 CPU P50 426.04→45.13 μs，15 条中文召回 145.90→40.81 μs，字节摘要一致。只按需持有静态 Schema，逐个注册表深拷贝。测试覆盖可变嵌套、写开关和跨用户隔离、完整候选查询、缺行、截断与最终封套超限。
- 2026-12-25T17:48:57.005Z PASS commands=1/1 executed=1 deduped=0 elapsed=114592ms tests=d2da79db7239 head=034547069cf5 dirty=1
  - memory-cost PASS exit=0
## TASK-021: 验证并按收益复用注册表内的模型工具定义

- **Status**: done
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

- [x] 证明注册后立即生效，旧请求不变且不会复用其他身份权限。
- [x] 对照首次请求和多轮，检查内存及回收，记录有依据的取舍。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-25T17:47:02.831Z] started tests=c3432b1cb2b2

### Verification

- 三批各 300 次，30 工具含 MCP 冲突，首轮完整请求 CPU P50 89.36→86.88 μs，五轮 413.85→221.17 μs，35,280 字节请求及追加后摘要相同。构造次数 150→30，128 个注册表在途峰值每表约 4,865 B 不变，轮间每表多持有约 4,840 B，回收后无存活处理器和注册表。只在实例内复用，嵌套 Schema 仍引用原定义。
- 2026-12-25T17:48:13.858Z PASS commands=1/1 executed=1 deduped=0 elapsed=27972ms tests=c3432b1cb2b2 head=034547069cf5 dirty=1
  - model-tools-reuse PASS exit=0
## TASK-022: 减少资源搜索截断后的无效匹配

- **Status**: done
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

- [x] 补尾段异常和恰满不截断回归，验证真实文件与工具两层。
- [x] 证明高命中 CPU 下降、低命中和无命中不退化，存储与 SQL 无额外访问。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-25T17:47:46.297Z] started tests=a0ffad62d8a6

### Verification

- 2,000 行 168,890 B 中文文本，三批各 300 次，隔行命中 CPU P50 700.13→367.04 μs，无命中 690.06→604.73 μs。处理至 EOF，未增加读取，真实 Skill 和 SDK 校验恰满、额外命中、CRLF、前文、读失败与截断后解码错误。
- 2026-12-25T17:49:22.760Z PASS commands=1/1 executed=1 deduped=0 elapsed=36347ms tests=a0ffad62d8a6 head=034547069cf5 dirty=1
  - literal-search PASS exit=0
## TASK-023: 验证合并后的行为等价、数据库读量和整链路收益

- **Status**: done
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

- [x] 以固定业务组合证明数据库逻辑读块和整体耗时均下降，关键路径无退化。排查尾延迟异常，证据不足时不得作通过结论。
- [x] 逐组列出采用与未采用的候选、原缺陷和回退边界。人工场景状态另记，留待完整验收及审查。

### Spec Delta

```json
[]
```

### Log

- [2026-12-26] created
- [2026-12-25T17:49:55.008Z] started tests=dc0ad3630111
- [2026-12-25T18:10:38.796Z] reopen: 合并检查发现三处已切换包调用的存量函数仍超出 50 行，收敛职责并复跑集成和 WebChat 回归。

### Verification

- 在 03454706 和本次工作区交替复测，12 个入口各 120 对结果和事务一致。每轮 SQL 42→32，命中块 6,208→4,470，行体积下降 68.6%，整批耗时下降 15.8%。消费端每版 720 次，命中块下降 39.2%。六组工具及请求原文相同。各组 P50/P95、空页波动、CPU、内存代价和未测边界见 review.md「合并复测」。真实浏览器与人工验收状态另见 scenarios.md。
- 2026-12-25T18:03:18.326Z PASS commands=1/1 executed=1 deduped=0 elapsed=141310ms tests=dc0ad3630111 head=034547069cf5 dirty=1
  - combined-equivalence PASS exit=0
- 2026-12-25T18:14:55.235Z PASS commands=1/1 executed=1 deduped=0 elapsed=158573ms tests=dc0ad3630111 head=034547069cf5 dirty=1
  - combined-equivalence PASS exit=0
- 收尾复查后重新通过 202 项联合回归及 546 项 Runtime 补充回归。核对两端工具原文一致、无身份时不注册聊天提问、空白导入来源无读写。按文件去重共 1,168 项通过，无跳过。
- 2026-12-26 上海时间，最终工作区完成 5 组 WebChat 浏览器对照，合计 74 次发送。13 个场景中 12 个完成 WebChat 对应步骤，B-05 的助手筛选只在单独挂载的组件中核对。真实企微、外部模型及人工验收未执行。
