---
{"version":1,"requirement":"agent-tools-package"}
---
# Tasks: agent-tools-package

[PRD](agent-tools-package.prd.md) · [后端设计](agent-tools-package.backend.design.md) · [前端设计](agent-tools-package.frontend.design.md) · [人工场景](agent-tools-package.scenarios.md) · [现状证据](agent-tools-package.review.md#本轮复核)

2026-12-25 · 待复核。此处的测试为实施时的声明，现状复核不计作任务通过。

- **实施顺序**　先固定基线，再按工具组收拢。迁移与行为修正分开验证。操作同一文件的任务顺序合入并复测。查询与执行契约稳定后再处理恢复、通知和展示。TASK-012 仅影响超长行，不能达标时单独暂缓。
- **变更边界**　优先复用已有定义、处理器和数据访问入口。单一职责、强类型、函数不超过 50 行，参数化查询，显式处理失败。按组核对调用方、测试、夹具、提示、导入和导出。禁止无关改动、过渡接口、双读双写或静默改动权限。当前无须修订已接受规范。
- **存量与回退**　切换和回退前按后端 §4.4 复核受影响的计划、模板、草稿和在途执行。区分配置线索、已证实依赖和未知项。仅暂缓无法安全切换的部分，按组回退匹配版本。不提供批量修正脚本，不改写已存修订、快照、历史和回执。
- **验收**　按后端 §3.7 和前端 §3.9 留存同等负载、同等结果的对照。纯搬迁零行为差异、零额外访问。优化需证明整体数据库 I/O 下降，关键路径性能不降。测试使用隔离库及既有夹具，跳过和未测不算通过。各项自动化只验证声明范围，性能和真实渠道、浏览器观察分别记录。

## TASK-001: 固定两端行为、权限和数据库访问基线

- **Status**: draft
- **Depends**:
- **Source**: agent-tools-package.backend.design.md#31-现状与边界, agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-01, S-03, S-05, B-02, B-03, B-07
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-001, arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, artifact/harness-skill#RULE-010, persistence/harness-data#RULE-data-001, worker/harness-worker#RULE-worker-001, snapshot/harness-snapshot#RULE-snapshot-001, auth/harness-auth#RULE-auth-001, secret/harness-secret#RULE-001, logging/harness-log#RULE-log-001, test/harness-test#RULE-002, im/harness-im#RULE-im-002, test/harness-test#RULE-test-001
- **Paths**: .code-flow/tasks/2026-12-07/agent-tools-package/agent-tools-package.review.md, tests/architecture/test_agent_tools_boundaries.py, tests/agent_core/test_shared_attachment_tools.py, tests/agent_runtime/test_time_tools.py, tests/agent_runtime/test_export_tools.py, tests/agent_runtime/test_export_skill_package.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_agentic_tool_capabilities.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_worker/test_async_task_center_read.py, tests/agent_worker/test_task_message_outbox.py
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
      "tests/agent_worker/test_task_message_outbox.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

为 FEAT-01 至 FEAT-06 固定现状。用真实装配入口和既有隔离夹具保存可重复比较的目录、处理器、副作用与成本样本。在本需求复核记录中注明版本、在途差异、数据分布、负载和复测方式。

- **Invariants / Failure cases**　对聊天、定时、非定时、空授权、仅工作区、草稿和多入口逐一验证。标出已知的权限、恢复和通知缺陷，不能将待修复缺陷写成永续要求。
- **Verification**　比较顺序、model_name、描述、schema、风险、并发、读写键、结果外置、同一错误及多错输入。用同一业务量记录 SQL、事务、读写块、WAL、吞吐、延迟和资源占用。
- **Non-goals / Compatibility**　不修改用户行为，不新增运行期埋点查询、通用测试框架或部署配置。沿用既有脚本和项目测试工具。

### Checklist

- [ ] 补两端差异断言与真实边界记录，确认无效输入没有执行副作用。
- [ ] 复测非空及空页、详情、等待恢复和入箱。将本地观察、隔离测试、未验证项分开记录。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-002: 共用技能读取的定义和输入校验

- **Status**: draft
- **Depends**: TASK-001
- **Source**: agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-04, S-05, B-03, B-04
- **Spec-Refs**: arch/harness-arch#RULE-001, artifact/harness-skill#RULE-001, artifact/harness-skill#RULE-003, artifact/harness-skill#RULE-005, artifact/harness-skill#RULE-007, artifact/harness-skill#RULE-009, artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-015, artifact/harness-skill#RULE-019, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-010, worker/harness-worker#RULE-009, test/harness-test#RULE-test-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/**, packages/agent-tools/src/muad_agent_tools/ports.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_core/test_skill_context_window.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_agentic_skill_package.py, tests/agent_worker/test_agentic_tool_capabilities.py, tests/agent_worker/test_schedule_tool_policy.py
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

FEAT-01、04。收拢 load_skill、search_skills、read_skill_resource 的共用声明和确定性校验。复用 SDK 与既有 Skill 读取函数，宿主注入本次可读目录、资源解析和原处理器。

- **Invariants / Failure cases**　首个错误、清单、执行入口、路径和二进制拒绝、线程调度、外置、缓存及取消传播不变。沿用各端注册条件，能力裁剪由 TASK-011 完成。启动与装配不查库。
- **Verification**　对比目录与合法、越界、空目录、受限路径和资源不可读用例。验证原读缓存、并发行为和调用次数，防止模块顶层加载额外依赖。
- **Non-goals / Compatibility**　不动 A09、A10 常规页和 Runtime 字面量检索。不为保留两端旧搜索形状引入临时分支，差异随 TASK-007 消除。

### Checklist

- [ ] 将相同声明和校验放在共享包，原位保留本期仍不同的处理逻辑，删去已替换导入。
- [ ] 验证两端定义逐字段不变，路径失败不读取越权资源，文件读取及内存无新增开销。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-003: 整理聊天文件工具并保留交付边界

- **Status**: draft
- **Depends**: TASK-001
- **Source**: agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-01, S-05, B-07
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-005, artifact/harness-skill#RULE-003, artifact/harness-skill#RULE-010, artifact/harness-skill#RULE-012, artifact/harness-skill#RULE-013, artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-018, persistence/harness-data#RULE-001, im/harness-im#RULE-im-004, im/harness-im#RULE-011, snapshot/harness-snapshot#RULE-snapshot-001, test/harness-test#RULE-test-001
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

FEAT-01。按 §3.3 迁移工作区文件、搜索、枚举、写入、追加、交付和归档的工具定义与纯校验。直接绑定宿主已有处理器，读图和导出仍用原实现。

- **Invariants / Failure cases**　注册位置、抽取缓存、任务与附件归属、不可变版本、路径校验、写锁、写操作身份和原始包字节均不变。并发写、登记失败、中断与重试不能覆盖旧文件或重复交付。
- **Verification**　用真实文件夹具验证读图误用、检索缓存命中、追加和压缩包内容、越权拒绝、符号链接、交付中断与清理。核对存储与数据库调用序列。
- **Non-goals / Compatibility**　不移动文件服务、解析库和存储客户端。不重做已共享的读取、看图、归档解析和导出。

### Checklist

- [ ] 按定义清单比对调用方、注册顺序与权限，移除原重复定义。
- [ ] 确认失败后临时文件、句柄和锁释放，已登记产物仍按原权限可取。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-004: 保留草稿、记忆和聊天提问的确认流程

- **Status**: draft
- **Depends**: TASK-001
- **Source**: agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-05, B-03, B-04
- **Spec-Refs**: arch/harness-arch#RULE-001, artifact/harness-skill#RULE-007, artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-015, memory/harness-memory#RULE-memory-001, memory/harness-memory#RULE-memory-002, memory/harness-memory#RULE-memory-003, memory/harness-memory#RULE-memory-004, memory/harness-memory#RULE-001, worker/harness-worker#RULE-002, worker/harness-worker#RULE-010, im/harness-im#RULE-020, snapshot/harness-snapshot#RULE-006, test/harness-test#RULE-test-001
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

FEAT-01。将 skill_draft、记忆工具和聊天 ask_user 的模型定义与无状态校验放入 runtime 子包。复用草稿服务、候选确认、提问和回答入口。

- **Invariants / Failure cases**　草稿版本冲突、误授权、缺参数、拒绝、超时、取消和重复回复沿用原裁决。保留记忆锁序、提问槽位、等待事件、普通文本回答以及身份复核。未确认不写入。
- **Verification**　对照草稿目录、二进制、文本和预览，重放普通回答和过时确认。并发回答最多一次恢复，删除后旧候选不能复活。核对事务数与外部调用次数。
- **Non-goals / Compatibility**　不改变非定时 ask_user、answer_task、人工交互接口或定时无人值守规则。本项不引入新游标。

### Checklist

- [ ] 核对提问和确认的注册条件与输入校验，不移动写服务或增加转发层。
- [ ] 验证真实确认、拒绝、重复与取消四类结果，断言等待和释放无额外写入。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-005: 收拢聊天中的计划管理定义

- **Status**: draft
- **Depends**: TASK-001
- **Source**: agent-tools-package.backend.design.md#31-现状与边界, agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#44-存量检查与迁移
- **Scenarios**: S-01, S-02, E-04, B-01, B-09
- **Spec-Refs**: arch/harness-arch#RULE-001, api/harness-api#RULE-api-001, api/harness-api#RULE-001, api/harness-api#RULE-003, api/harness-api#RULE-004, worker/harness-worker#RULE-006, worker/harness-worker#RULE-011, worker/harness-worker#RULE-016, persistence/harness-data#RULE-001, snapshot/harness-snapshot#RULE-snapshot-001, time/harness-time#RULE-time-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/runtime/**, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_authoring.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_promotion.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_runtime/test_schedule_authoring_compiler.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py, tests/agent_runtime/test_scheduled_v2_draft_events.py, tests/agent_runtime/test_schedule_promotion.py, tests/agent_runtime/test_schedule_draft_preview_render.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_scheduled_v2_lifecycle.py, tests/agent_worker/test_schedule_queries_actions.py, tests/agent_worker/test_scheduled_skill_plan_e2e.py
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

FEAT-01。按 §3.3 列表收拢计划创建、修改、提升、查管、目标枚举、任务取消和上下文确认拒绝定义，保留原 HTTP 客户端与预览确认服务。

- **Invariants / Failure cases**　同会话最近预览、真实确认来源、版本校验、幂等和渠道默认选择保持一致。更新省略目标继承原修订，显式关闭优先。过期、拒绝、权限漂移和并发确认不得误建计划。
- **Verification**　对比企微与 WebChat 首建、修改和管理。用 S-01 的固定日报核对 `SKILL_PLAN`、客户、前一天的业务日期、脚本输出与附件，重试沿用冻结参数。检查预检无执行或投递，重复确认和提交后超时均无第二次写入，拒绝不改状态。
- **Non-goals / Compatibility**　不改固定 Skill 的执行器、业务逻辑或入参。保留 list_schedules 的参数与行为。list_tasks/get_task 随 TASK-009 原子切换，后台人工问答不迁移。

### Checklist

- [ ] 核对条件注册、名称、描述、错误和确认顺序，删除已替换定义。
- [ ] 覆盖从预览到确认的成功和失效分支，管理操作前后核对计划时间、目标及历史。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-006: 修正定时产物查询的注册和授权顺序

- **Status**: draft
- **Depends**: TASK-002
- **Source**: agent-tools-package.backend.design.md#33-架构设计与搬迁清单, agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#失败与副作用
- **Scenarios**: B-07, B-08, E-03
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-006, arch/harness-arch#RULE-007, artifact/harness-skill#RULE-018, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-009, worker/harness-worker#RULE-007, worker/harness-worker#RULE-009, persistence/harness-data#RULE-001, secret/harness-secret#RULE-secret-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/worker/**, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/output_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/turn_result.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_worker/test_agentic_output_listing.py, tests/agent_worker/test_agentic_tool_capabilities.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_worker/test_scheduled_agent_turn.py, tests/agent_core/test_tool_execution_pipeline.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "output-policy",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/architecture/test_agent_tools_boundaries.py",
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

FEAT-01、02。先将 record_result 和 list_outputs 定义绑定到现有记录器和读取函数，再单独修正允许项被复制的时机。所有注册完成后构造 AgenticToolRegistry 和命令裁决。

- **Invariants / Failure cases**　保持目录顺序和注入条件，实际调用仅能读取本执行本次尝试最新产物，拒绝时不查询。终态交付可汇集的直接子任务文件不因此进入工具清单。
- **Verification**　沿 model_tools、allowlist_decision 和真实调用链验证成功、无文件、旧版本、失败尝试、跨任务和无 Agent 权限。读取故障不得伪装成空列表。
- **Non-goals / Compatibility**　不新增发布或取件能力，不改变 record_result 语义，不改最终交付范围。

### Checklist

- [ ] 先核对两项定义原样迁移，再用通过策略的调用替换仅直调处理器的覆盖缺口。
- [ ] 验证产物无存储键，授权决策与目录一致，未授权读取为零，不重复装配。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-007: 让精确技能在大目录中仍能查到

- **Status**: draft
- **Depends**: TASK-006
- **Source**: agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#测试与性能, agent-tools-package.backend.design.md#44-存量检查与迁移, agent-tools-package.backend.design.md#42-发布与回滚
- **Scenarios**: S-04, B-03
- **Spec-Refs**: arch/harness-arch#RULE-001, artifact/harness-skill#RULE-001, artifact/harness-skill#RULE-007, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-010, auth/harness-auth#RULE-auth-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/**, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_core/test_prompt_builder.py, tests/agent_core/test_skill_context_window.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_agentic_skill_package.py, tests/agent_worker/test_agentic_tool_capabilities.py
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
      "tests/architecture/test_agent_tools_boundaries.py",
      "tests/agent_core/test_prompt_builder.py",
      "tests/agent_core/test_skill_context_window.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_worker/test_agentic_skill_package.py",
      "tests/agent_worker/test_agentic_tool_capabilities.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-04。对完整的已授权目录复用 PromptSkill、匹配规则、render_skill_entry 和 bounded_catalog。两端统一返回 total_matches、skills，仅截断时附 truncated 和 hint。同步更新定时端原键名对象的使用方和说明。

- **Invariants / Failure cases**　先按整串精确键、精确名称、其他多词匹配稳定分组，再按双重预算取整项。空查询、同级次序与常驻目录不变，未授权条目不计数。单项过大要明确提示截断。
- **Verification**　复现描述干扰遮住末尾精确键，核对大小写、重名、描述、平台、无匹配及单项超限。线性遍历，无新索引、数据库或外部读取，对照大目录和普通请求耗时。
- **Non-goals / Compatibility**　不在截短目录上搜索，不扩大技能权限和预算。核对旧工具返回值依赖及在途调用，无双格式或额外搜索入口。

### Checklist

- [ ] 在两端覆盖同一组大目录与短目录，验证精确键能放下时可直接加载。
- [ ] 检查截断提示、总命中数、目录原序及授权隔离，核对调用方与已有提示。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-008: 合并任务页关联读取并统一文件线索

- **Status**: draft
- **Depends**: TASK-003, TASK-005
- **Source**: agent-tools-package.backend.design.md#降低数据库-io-的落点, agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-01, S-03, B-07
- **Spec-Refs**: arch/harness-arch#RULE-001, artifact/harness-skill#RULE-010, artifact/harness-skill#RULE-018, api/harness-api#RULE-api-001, persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, auth/harness-auth#RULE-auth-001, worker/harness-worker#RULE-010, im/harness-im#RULE-006, im/harness-im#RULE-011, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/task_service.py, apps/agent-worker/src/muad_agent_worker/application/task_outputs.py, apps/agent-worker/src/muad_agent_worker/api/tasks.py, apps/agent-worker/src/muad_agent_worker/api/admin_tasks.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/task_artifacts.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, packages/agent-tools/src/muad_agent_tools/runtime/**, packages/common/src/muad_common/task_delivery.py, tests/agent_worker/test_async_task_center_read.py, tests/agent_worker/test_task_queries.py, tests/agent_worker/test_task_service.py, tests/agent_worker/test_admin_tasks.py, tests/agent_runtime/test_task_handoff.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py, tests/agent_runtime/test_attachment_task_owner.py, tests/agent_runtime/test_attachment_tools.py, tests/agent_runtime/test_webchat_task_artifact_delivery.py, tests/agent_runtime/test_task_pending_human_answer.py, tests/gateway/test_async_task_center.py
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
      "tests/agent_runtime/test_scheduled_v2_task_artifacts.py",
      "tests/agent_runtime/test_attachment_task_owner.py",
      "tests/agent_runtime/test_attachment_tools.py",
      "tests/agent_runtime/test_webchat_task_artifact_delivery.py",
      "tests/agent_runtime/test_task_pending_human_answer.py",
      "tests/gateway/test_async_task_center.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-02。在 TaskService 限页后一次处理直接子任务，复用当前有效 OUTPUT 判定，同时得到进度与文件存在性。详情在已有受权读取中取得文件事实。同步列表、详情、管理调用和聊天投影。`list_attachments(scope=task)` 在原查询中限定授权范围，按逻辑文件取最新版，标明本次可交付文件并在分页前优先排列。

- **Invariants / Failure cases**　同一文件多版本、多文件及多个子任务不放大进度。父子任务各自核验尝试和归属。软删、越权、旧尝试、缺尝试、空文件及内部结果不计入本次交付件。仅查询不发送，索取本次文件不以旧件替代。保留时间线、完整结果及最小待答字段。读取故障不能报无文件。
- **Verification**　复测取件对照样本、仅子任务有文件、权限变化和查询失败。对比非空页、空页、等待中与已结束详情、按任务取件的 SQL、往返、读块和耗时，回归管理员与 Gateway。
- **Non-goals / Compatibility**　不逐件补查，不增加独立详情查询或全量文件计数。保留 HTTP 分页与总数、其他附件范围、历史文件的授权访问和原有防重发规则。查询工具的输入和授权在 TASK-009 切换。

### Checklist

- [ ] 断言空页无关联查询，详情不套用整页聚合。用同名重试和仅有旧件的样本核对文件标记、实际发送的文件 ID 和显式索取历史件。
- [ ] 与 TASK-001 基线对照，证明同等查询量下实际数据库 I/O 下降、性能不降。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-009: 统一任务查询分页并分开授权列表与详情

- **Status**: draft
- **Depends**: TASK-006, TASK-008
- **Source**: agent-tools-package.backend.design.md#31-现状与边界, agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#降低数据库-io-的落点, agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#44-存量检查与迁移, agent-tools-package.backend.design.md#42-发布与回滚
- **Scenarios**: S-01, S-03, B-02, B-09, S-02, E-03
- **Spec-Refs**: arch/harness-arch#RULE-001, api/harness-api#RULE-api-001, persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-010, worker/harness-worker#RULE-007, worker/harness-worker#RULE-009, worker/harness-worker#RULE-010, auth/harness-auth#RULE-auth-001, time/harness-time#RULE-time-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/**, packages/agent-tools/src/muad_agent_tools/ports.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/task_client.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/task_query.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/task_service.py, apps/agent-worker/src/muad_agent_worker/api/tasks.py, tests/architecture/test_agent_tools_boundaries.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_worker/test_scheduled_agent_turn_e2e.py, tests/agent_worker/test_scheduled_v2_executors.py, tests/agent_worker/test_task_queries.py, tests/agent_worker/test_async_task_center_read.py, tests/agent_worker/test_admin_tasks.py, tests/agent_runtime/test_task_handoff.py, tests/agent_runtime/test_task_pending_human_answer.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py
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
      "tests/agent_worker/test_admin_tasks.py",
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

FEAT-01、02、05。一次替换列表和详情定义、TaskQueryPort、两端数据源调用、模型示例与夹具。list_tasks 共用 status/page/page_size，按创建时间倒序、ID 升序取页。get_task 按 UUID 返回一条。共享核心字段和业务结论，扩展字段沿用各端权限。

- **Invariants / Failure cases**　聊天保持本人范围、原精确总数和结果。智能计划调用时限定租户、本人、Agent 与未删除记录，按需取有界摘要，`total=null`。保持各端默认条数，短页结束。列表与详情按名独立授权。授权拒绝时不查库，参数非法、记录不可见和数据源故障分开处理。
- **Verification**　覆盖默认、通配、单选、双选、仅时间、无端口和无访问权。验证非法分页、空集合、越界页、同时间跨页及并发刷新。用脚本化 `AGENT_TURN` 验证查询参数和权限，列表与详情各一次读取。核对 `SKILL_PLAN` 和提醒直接分派，不装配模型工具或查询任务历史。用户追问报告时只查执行记录，不重跑 Skill。
- **Non-goals / Compatibility**　不增加定时汇总、全量计数、自动遍历或统计参数。保留 HTTP、`list_schedules` 和人工问答。移除 `limit`、`tasks` 及 `FOUND/NOT_FOUND` 旧封套，禁止双解析、自动补权或改写历史。

### Checklist

- [ ] 按 §4.4 验证正确单选、越项依赖、旧模板、未知和在途样本，在允许切换前核对新旧版本各自的冻结调用。
- [ ] 核对两端目录、真实策略、SQL 和回答内容。比较同等结果下的读取块、传输、模型输入量及问答延迟。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-010: 在草稿和确认阶段校验定时可选工具

- **Status**: draft
- **Depends**: TASK-009
- **Source**: agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#44-存量检查与迁移
- **Scenarios**: S-01, S-02, E-04, B-02, B-09
- **Spec-Refs**: arch/harness-arch#RULE-001, api/harness-api#RULE-001, api/harness-api#RULE-003, api/harness-api#RULE-004, worker/harness-worker#RULE-006, worker/harness-worker#RULE-009, worker/harness-worker#RULE-011, worker/harness-worker#RULE-016, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-010, auth/harness-auth#RULE-auth-001, test/harness-test#RULE-003, i18n/harness-i18n#RULE-i18n-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/**, apps/agent-runtime/src/muad_agent_runtime/application/schedule_authoring.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py, apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/application/schedule_confirm.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/api/schedule_drafts.py, config/api-messages.yaml, tests/agent_runtime/test_schedule_authoring_compiler.py, tests/agent_runtime/test_schedule_draft_preview_render.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py, tests/agent_worker/test_scheduled_v2_drafts.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_worker/test_scheduled_v2_revisions.py, tests/agent_worker/test_schedule_intent_golden.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_worker/test_schedule_authoring_e2e.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "schedule-preview",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_runtime/test_schedule_authoring_compiler.py",
      "tests/agent_runtime/test_schedule_draft_preview_render.py",
      "tests/agent_runtime/test_scheduled_v2_intent_tools.py",
      "tests/agent_worker/test_scheduled_v2_drafts.py",
      "tests/agent_worker/test_scheduled_v2_confirm.py",
      "tests/agent_worker/test_scheduled_v2_revisions.py",
      "tests/agent_worker/test_schedule_intent_golden.py",
      "tests/agent_worker/test_schedule_tool_policy.py",
      "tests/agent_worker/test_schedule_authoring_e2e.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-03。仅对智能计划的 `tools_allow` 校验可选平台项。编写端和 Worker 复用同一集合，区分 current_time、列表、详情、内建能力及实际 Skill/MCP 范围。新建、编辑和直接创建草稿时逐项检查，确认时重验当前依赖。

- **Invariants / Failure cases**　未知项和管理动作明确拒绝。仅选平台项时如实展示外部范围仍可能跟随所有者。预检失败不创建草稿、不执行、不投递。确认失效、过期、并发和放弃不覆盖已生效版本。
- **Verification**　核对可选项与冻结目录。覆盖预览后撤权、版本冲突、旧计划只读、正确单选不改、依赖另一项时所有者确认或放弃。检查幂等、调用次数、事务回滚和无多余读写。
- **Non-goals / Compatibility**　不在反序列化历史修订时施加新拒绝，不改外部工具空清单或通配准入语义。不批量修正历史，不跳过版本检查。

### Checklist

- [ ] 覆盖聊天与直接 Draft 路径，比较预览、确认和实际可用集合。
- [ ] 复现本地分类中两类错误平台项及越项依赖，验证用户确认前无计划更改、补权或改投。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-011: 按真实能力声明执行目标和时限

- **Status**: draft
- **Depends**: TASK-007, TASK-010
- **Source**: agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#44-存量检查与迁移
- **Scenarios**: B-03, E-04, S-04
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, artifact/harness-skill#RULE-005, artifact/harness-skill#RULE-007, artifact/harness-skill#RULE-009, artifact/harness-skill#RULE-019, worker/harness-worker#RULE-009, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-006, snapshot/harness-snapshot#RULE-010, auth/harness-auth#RULE-auth-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/**, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/snapshot.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/assembly.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_core/test_prompt_unattended_contract.py, tests/agent_runtime/test_skill_tools.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_worker/test_agentic_tool_capabilities.py, tests/agent_worker/test_workspace_assembly.py, tests/agent_worker/test_agentic_skill_argv.py, tests/agent_worker/test_agentic_skill_package.py, tests/agent_worker/test_scheduled_v2_snapshot.py, tests/agent_worker/test_schedule_tool_policy.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "execution-capabilities",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_core/test_tool_execution_pipeline.py",
      "tests/agent_core/test_prompt_unattended_contract.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/agent_worker/test_agentic_tool_capabilities.py",
      "tests/agent_worker/test_workspace_assembly.py",
      "tests/agent_worker/test_agentic_skill_argv.py",
      "tests/agent_worker/test_agentic_skill_package.py",
      "tests/agent_worker/test_scheduled_v2_snapshot.py",
      "tests/agent_worker/test_schedule_tool_policy.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-03。沿用单一 execute 工厂，读和执行分别按冻结材料、入口、授权和真实处理器判断。无可执行目标时跳过注册。说明各宿主实际生效的超时及目标限制。

- **Invariants / Failure cases**　空目录不能靠 runner 存在误报可用。说明型可读不可执行，保留工作区平台条件、多工具选择和原路由裁决。聊天同步可收紧、异步拒绝显式超时，定时 Skill 按任务剩余期限，工作区按已有规则收紧。
- **Verification**　覆盖仅工作区、仅说明、无目标、多入口、草稿试跑、越权、原有超时输入、取消与重试。比较定义、调用身份、调用路径、实际时限和装配开销，无新查询。
- **Non-goals / Compatibility**　不改变技能执行指纹、截止时间或外部授权。保留草稿 reset_data 的可用条件，不新增超时拒绝和通用提示。

### Checklist

- [ ] 比对冻结能力、最终目录、策略和实调，缺能力时不进入处理器。
- [ ] 回归旧版合法调用、失败分类和取消清理，核对相邻提示需求的最终文案。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-012: 支持超长行无损续读并核对草稿版本

- **Status**: draft
- **Depends**: TASK-004, TASK-007
- **Source**: agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能, agent-tools-package.backend.design.md#44-存量检查与迁移, agent-tools-package.backend.design.md#42-发布与回滚
- **Scenarios**: B-04, S-05
- **Spec-Refs**: arch/harness-arch#RULE-001, arch/harness-arch#RULE-005, artifact/harness-skill#RULE-003, artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-015, artifact/harness-skill#RULE-019, worker/harness-worker#RULE-009, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-010, auth/harness-auth#RULE-auth-001, test/harness-test#RULE-test-001
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/skill_resources.py, packages/agent-tools/src/muad_agent_tools/shared/**, packages/agent-tools/src/muad_agent_tools/runtime/**, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, tests/agent_core/test_skill_context_window.py, tests/agent_runtime/test_skill_tools.py, tests/agent_runtime/test_draft_tools.py, tests/agent_runtime/test_draft_authorization.py, tests/agent_worker/test_agentic_skill_package.py, tests/agent_worker/test_agentic_tool_capabilities.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "long-lines",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_core/test_skill_context_window.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_runtime/test_draft_tools.py",
      "tests/agent_runtime/test_draft_authorization.py",
      "tests/agent_worker/test_agentic_skill_package.py",
      "tests/agent_worker/test_agentic_tool_capabilities.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-04。先评估端到端可行性。仅单行超过整页预算时沿用行号并按码点续读，新增 offset_char 和仅行内返回的 next_offset_char。同步 SDK、正式资源两端、草稿 read、提示、解包和夹具。

- **Invariants / Failure cases**　UTF-8 字节预算计入换行。每个非末页推进，普通页无新增返回字段。草稿续片核对同一草稿、路径和 expected_revision，缺失或版本已变拒绝拼接。非法偏移、二进制、目录及路径保持安全语义。
- **Verification**　逐页拼接核对多字节、混合换行、空文件、越界、末尾无换行和重读。分别测首段、读完和变更失败的扫描量、传输、数据库、轮次、耗时及成功率，核对助手无需用户补操作。
- **Non-goals / Compatibility**　不改 A10 的普通分页或字面量搜索，不引入另一套协议、越权缓存或跨版本拼接。不能避免重复拉取或全程退化则仅暂缓本项，其他组独立验证。

### Checklist

- [ ] 先验证完整读取预算及在途消费者，评审后再同步替换超长首行的旧断言。
- [ ] 对照四段以上的长行与普通短页，验证无丢失、重读、死循环、额外数据库访问或隐藏模型调用。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-013: 在定时执行恢复时保留已记录的业务结论

- **Status**: draft
- **Depends**: TASK-011
- **Source**: agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#35-数据设计, agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-02, E-03, B-01, B-08
- **Spec-Refs**: arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, arch/harness-arch#RULE-007, snapshot/harness-snapshot#RULE-snapshot-001, snapshot/harness-snapshot#RULE-001, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-005, snapshot/harness-snapshot#RULE-006, snapshot/harness-snapshot#RULE-007, snapshot/harness-snapshot#RULE-009, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-001, worker/harness-worker#RULE-007, worker/harness-worker#RULE-008, persistence/harness-data#RULE-001, logging/harness-log#RULE-log-001, logging/harness-log#RULE-002, time/harness-time#RULE-002, secret/harness-secret#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/agentic/events.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/turn_result.py, apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py, apps/agent-worker/src/muad_agent_worker/metrics.py, tests/agent_core/test_recovery_states.py, tests/agent_core/test_tool_events.py, tests/agent_core/test_tool_execution_pipeline.py, tests/agent_worker/test_scheduled_v2_async_resume.py, tests/agent_worker/test_scheduled_agent_turn.py, tests/agent_worker/test_scheduled_agent_turn_e2e.py, tests/agent_worker/test_task_event_group_boundaries.py, tests/agent_worker/test_scheduled_v2_observability.py, tests/agent_worker/test_worker_metrics.py, tests/agent_worker/test_task_lease_epoch.py, tests/agent_worker/test_task_operation_identity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "resume-result",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_core/test_recovery_states.py",
      "tests/agent_core/test_tool_events.py",
      "tests/agent_core/test_tool_execution_pipeline.py",
      "tests/agent_worker/test_scheduled_v2_async_resume.py",
      "tests/agent_worker/test_scheduled_agent_turn.py",
      "tests/agent_worker/test_scheduled_agent_turn_e2e.py",
      "tests/agent_worker/test_task_event_group_boundaries.py",
      "tests/agent_worker/test_scheduled_v2_observability.py",
      "tests/agent_worker/test_worker_metrics.py",
      "tests/agent_worker/test_task_lease_epoch.py",
      "tests/agent_worker/test_task_operation_identity.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-05。仅对 `AGENT_TURN` 沿现有事件折叠、FoldedHistory、ResumeState 和 ResultRecorder 恢复同一执行最后一次有效 record_result。成功且全程无有效记录才保留默认 done，并记录一次可关联告警和低基数指标。

- **Invariants / Failure cases**　按内部工具名、身份、顺序、完成事实和 RECORDED 枚举判定。声明、正文、失败或未知不可当成功。损坏显式处理。沿用原操作身份、租约、取消、结算和最近有意义结果的时序保护。
- **Verification**　在原异步等待夹具覆盖多次等待、无检查点、迟到及重复回执、失败不覆盖、后续成功覆盖、旧租约、取消和重启。有效文字、只有文件、无变化、真空结果、文件读取故障逐一断言。比较恢复查询和事件写入。
- **Non-goals / Compatibility**　不另查或改写事件，不重放工具，不新增状态表。不为固定 Skill 和提醒增加默认结论或告警，不改变非定时执行、准入、最近有效结果或外发策略。

### Checklist

- [ ] 先复现等待后误记完成，再断言受阻、需要处理及无变化可恢复，重复恢复无重复副作用。
- [ ] 核对默认告警、不泄露内容、无额外数据库访问，真正空结果仍报错，无变化不覆盖原有效结果。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-014: 让直接投递和重建使用同一份当次结果

- **Status**: draft
- **Depends**: TASK-013
- **Source**: agent-tools-package.backend.design.md#35-数据设计, agent-tools-package.backend.design.md#降低数据库-io-的落点, agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-01, S-02, E-03, E-06, B-01, B-06, B-08
- **Spec-Refs**: arch/harness-arch#RULE-003, arch/harness-arch#RULE-005, arch/harness-arch#RULE-011, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-007, worker/harness-worker#RULE-012, worker/harness-worker#RULE-016, snapshot/harness-snapshot#RULE-002, snapshot/harness-snapshot#RULE-005, persistence/harness-data#RULE-data-001, persistence/harness-data#RULE-001, im/harness-im#RULE-012, im/harness-im#RULE-015, i18n/harness-i18n#RULE-i18n-001, logging/harness-log#RULE-log-001, secret/harness-secret#RULE-secret-001, time/harness-time#RULE-002, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/task_message_outbox.py, apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, apps/agent-worker/src/muad_agent_worker/application/task_outputs.py, apps/agent-worker/src/muad_agent_worker/delivery/messages.py, apps/agent-worker/src/muad_agent_worker/delivery/message_outbox.py, config/api-messages.yaml, tests/agent_worker/test_task_message_outbox.py, tests/agent_worker/test_delivery_messages.py, tests/agent_worker/test_scheduled_v2_delivery.py, tests/agent_worker/test_async_background_outbox.py, tests/agent_worker/test_task_lease_epoch.py, tests/agent_worker/test_scheduled_v2_transactions.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/agent_runtime/test_message_delivery_registration.py, tests/message_delivery/test_summary.py, tests/message_delivery/test_receipts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "scheduled-payload",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_task_message_outbox.py",
      "tests/agent_worker/test_delivery_messages.py",
      "tests/agent_worker/test_scheduled_v2_delivery.py",
      "tests/agent_worker/test_async_background_outbox.py",
      "tests/agent_worker/test_task_lease_epoch.py",
      "tests/agent_worker/test_scheduled_v2_transactions.py",
      "tests/agent_worker/test_scheduled_v2_read_api.py",
      "tests/agent_runtime/test_message_delivery_registration.py",
      "tests/message_delivery/test_summary.py",
      "tests/message_delivery/test_receipts.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-06。复用终态发件箱和现有消息分类，按冻结修订合并读取目标和标题，沿用已解析的语言与当次产物。能直接组装就写 PENDING，需补齐时沿用 PREPARING 和现有租约。直接与重建路径使用同一组文案和材料。

- **Invariants / Failure cases**　根任务 CAS、冻结目标与终态键唯一。进展及正常正文保留任务名和内容。异常仅有文件仍说明状态、已知原因及下一步，未知不编造。正常纯文件、无变化时有或无文件、关闭推送、部分失败和取消分别处理。保留附件顺序及大小限制。
- **Verification**　对照中英文、租约失效、保存点失败、重启、重复结算及目标缺失。核对业务事实、结果回传与入箱可独立失败。验证同一载荷、无重复外发、无旧结果填充，检查完整入箱和准备重试的读写块、事务及延迟。
- **Non-goals / Compatibility**　不重建队列、不增加第二条通知，不改普通即时结果、批量或人工问题交付。不因文案补查全部材料，不补发旧结果。发送失败的停调副作用由 TASK-015 处理。

### Checklist

- [ ] 同一执行对照直接组装与重建内容、附件和幂等身份，分别模拟写入前失败与提交后中断。
- [ ] 验证默认目标、继承与 NONE，证明同负载下已消除重复读取、数据库 I/O 下降且性能不降。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-015: 隔离当次发送失败并保留下次触发准入

- **Status**: draft
- **Depends**: TASK-014
- **Source**: agent-tools-package.backend.design.md#34-模型与不变量, agent-tools-package.backend.design.md#36-接口设计与演进, agent-tools-package.backend.design.md#失败与副作用, agent-tools-package.backend.design.md#42-发布与回滚, agent-tools-package.backend.design.md#测试与性能
- **Scenarios**: S-02, E-01, E-02, E-05, E-06, B-01, B-06
- **Spec-Refs**: arch/harness-arch#RULE-003, arch/harness-arch#RULE-005, arch/harness-arch#RULE-006, arch/harness-arch#RULE-011, worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-006, worker/harness-worker#RULE-007, worker/harness-worker#RULE-012, worker/harness-worker#RULE-016, persistence/harness-data#RULE-001, im/harness-im#RULE-im-002, im/harness-im#RULE-015, snapshot/harness-snapshot#RULE-005, snapshot/harness-snapshot#RULE-007, time/harness-time#RULE-002, logging/harness-log#RULE-log-001, logging/harness-log#RULE-002, secret/harness-secret#RULE-secret-001, secret/harness-secret#RULE-001, test/harness-test#RULE-002, test/harness-test#RULE-003, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/delivery/message_outbox.py, apps/agent-worker/src/muad_agent_worker/delivery/service.py, apps/agent-worker/src/muad_agent_worker/scheduler/fire.py, apps/agent-worker/src/muad_agent_worker/application/schedule_attention.py, apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, apps/agent-worker/src/muad_agent_worker/application/schedule_lifecycle.py, apps/agent-worker/src/muad_agent_worker/application/task_message_outbox.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_registration.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py, tests/agent_worker/test_scheduled_v2_delivery.py, tests/agent_worker/test_delivery.py, tests/agent_worker/test_task_message_outbox.py, tests/agent_worker/test_schedule_channel_admission.py, tests/agent_worker/test_scheduled_v2_fire.py, tests/agent_worker/test_scheduled_v2_lifecycle.py, tests/agent_worker/test_schedule_lease_fencing.py, tests/agent_worker/test_scheduled_v2_observability.py, tests/agent_runtime/test_message_delivery_registration.py, tests/agent_runtime/test_message_delivery_recovery.py, tests/message_delivery/test_summary.py, tests/message_delivery/test_receipts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-isolation",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/agent_worker/test_scheduled_v2_delivery.py",
      "tests/agent_worker/test_delivery.py",
      "tests/agent_worker/test_task_message_outbox.py",
      "tests/agent_worker/test_schedule_channel_admission.py",
      "tests/agent_worker/test_scheduled_v2_fire.py",
      "tests/agent_worker/test_scheduled_v2_lifecycle.py",
      "tests/agent_worker/test_schedule_lease_fencing.py",
      "tests/agent_worker/test_scheduled_v2_observability.py",
      "tests/agent_runtime/test_message_delivery_registration.py",
      "tests/agent_runtime/test_message_delivery_recovery.py",
      "tests/message_delivery/test_summary.py",
      "tests/message_delivery/test_receipts.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-06。逐处核查 flag_schedule_attention 调用，去掉定时最终结果在准备、发送或耗尽失败时改计划的副作用。保留本次诊断、分项回执及下一次 Fire 和恢复计划的独立准入。

- **Invariants / Failure cases**　受理不算送达。设置不可用、明确失败、结果未知和部分成功分别记录。未知不重发，明确可重试才沿原身份重试。无可信目标不造路由。永久准入失败仍无执行，周期任务待处理，一次性任务结束。
- **Verification**　三次准入都成功时模拟前两次发送失败、第三次成功。另测触发前路由失效、暂停、并发领取、接收超时、重启和重复受理。检查租约释放、失败可查、仅新结果一次送达，数据库读写、发送次数和延迟不增加。
- **Non-goals / Compatibility**　不改准入规则、人工暂停、历史计划或业务状态，不自动恢复、补发或改投。不向真实用户发送测试消息。

### Checklist

- [ ] 替换错误停调断言，逐条覆盖准备、交接与真实投递各阶段失败，保留永久准入失败回归。
- [ ] 比对每次计划时间、执行身份、消息与目标分项，确认旧结果不重跑，回退版本不重放已受理消息。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行

## TASK-016: 在 WebChat 既有详情区分执行、业务和送达

- **Status**: draft
- **Depends**: TASK-015
- **Source**: agent-tools-package.frontend.design.md#34-组件设计, agent-tools-package.frontend.design.md#36-状态与数据流, agent-tools-package.frontend.design.md#39-可访问性与浏览器验证
- **Scenarios**: S-02, S-06, E-01, E-02, E-03, E-05, E-06, B-01, B-05, B-06
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, frontend/harness-frontend#RULE-004, ui/harness-ui#RULE-ui-001, im/harness-im#RULE-006, im/harness-im#RULE-015, worker/harness-worker#RULE-003, worker/harness-worker#RULE-007, api/harness-api#RULE-api-001, time/harness-time#RULE-time-001, i18n/harness-i18n#RULE-i18n-001, test/harness-test#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/webchat/types.ts, apps/console-platform/frontend/src/modules/webchat/task-center/labels.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/ScheduleDetailPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/ScheduleListPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/taskCenterState.ts, apps/console-platform/frontend/src/modules/task-schedule/services/schedules.ts, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/frontend/test_scheduled_v2_task_center_ui.py, tests/frontend/test_scheduled_v2_console_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_async_skill_background_task_center_ui.py, tests/frontend/test_task_schedule_i18n.py, tests/gateway/test_scheduled_v2_task_center.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "webchat-status",
    "argv": [
      "uv", "run", "python", "scripts/run_required_pytest.py", "--forbid-skips", "--", "--tb=short", "-rs",
      "tests/frontend/test_scheduled_v2_task_center_ui.py",
      "tests/frontend/test_scheduled_v2_console_ui.py",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py",
      "tests/frontend/test_async_skill_background_task_center_ui.py",
      "tests/frontend/test_task_schedule_i18n.py",
      "tests/gateway/test_scheduled_v2_task_center.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

FEAT-05、06。复用已有 ExecutionResult 和 Gateway 投影，为历史、执行详情及 executionAsFire 补齐可空业务结论与回执。完成状态用中性文案。分开显示推送配置、执行、业务结论、总回执及文件状态。

- **Invariants / Failure cases**　最近摘要只取已加载且执行 ID 一致的内容，缺失保留未知。当页统计注明范围。切换身份或选择时丢弃迟到响应，刷新失败明确过期并允许重试。保留复制、取件、焦点、键盘和流式聊天。
- **Verification**　组件覆盖纯文字、纯文件、部分、冲突、未知、无执行和旧记录。控制器覆盖乱序、跨页、切换 Agent、卸载和下载失败。按场景另行人工核对双语、窄屏、键盘、Console 与 WebChat 语义及同操作请求数和交互耗时。
- **Non-goals / Compatibility**　不增加页面、接口、轮询或逐行补查。不根据附件或正文推断送达，不扩展 LastFireSummary，不改 Console 管理流程。

### Checklist

- [ ] 检查服务端投影、前端类型和实际渲染，覆盖已结束却受阻与旧记录无结论。
- [ ] 验证选择旧执行不影响最近提示，核对每种状态和原下载权限。记录请求与性能对照，浏览器结果单独记录。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created

### Verification

- 尚未执行
