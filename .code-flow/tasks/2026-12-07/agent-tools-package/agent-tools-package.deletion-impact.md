# Worker `ask_user` 删除影响分析

2026-12-07 · 只读分析，未改代码
>
> 关联需求：[PRD](agent-tools-package.prd.md) · [Stage 0 基线](agent-tools-package.baseline.md)

## 1. 目的

用户已决定删除 Worker `ask_user`，不做兼容性改造。本文回答三个问题：

1. Worker `ask_user` 的直接代码和依赖是什么；
2. “相关代码”删到什么边界；
3. 删除会不会破坏现有 Spec、测试、数据或其他功能。

## 2. 直接生产者链路

```text
build_registry(human=...)
  -> _register_human
      -> ASK_USER_SCHEMA / ASK_USER_TOOL / ASK_USER_ALLOWLIST_KEY
      -> HumanInputPort.stage_human
          -> AgenticSuspension.stage_human
              -> SuspensionRequest(kind=HUMAN_INPUT)
                  -> AgentRunner checkpoint
                      -> AgenticOutcome.boundary
                          -> agentic_executor._suspension_envelope(kind=HUMAN_INPUT)
                              -> execution_outcomes._human_outcome
                                  -> OutcomeKind.WAITING_HUMAN
                                      -> worker/service.py::_wait_human
                                          -> TaskHumanInteraction(OPEN)
                                          -> TaskExecution WAITING_HUMAN
                                          -> TaskEvent WAITING_HUMAN / HUMAN REQUESTED
```

关键事实：这条链的**唯一入口**是 Worker `_register_human`。没有它，`HUMAN_INPUT` 挂起不会产生，`TaskHumanInteraction` 不会新建，`WAITING_HUMAN` 不会进入。

## 3. 直接代码清单

### 3.1 Worker `ask_user`

| 文件 | 内容 |
|---|---|
| `apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py` | `ASK_USER_TOOL`、`ASK_USER_ALLOWLIST_KEY`、`ASK_USER_SCHEMA`、`HumanInputPort`、`build_registry(human=...)`、`_register_human` |
| `apps/agent-worker/src/muad_agent_worker/application/agentic/run.py` | `human = None if frozen.scheduled else suspension`；`build_registry(... human=human)` |
| `apps/agent-worker/src/muad_agent_worker/application/agentic/suspension.py` | `HUMAN_INPUT_REASON`、`stage_human`、`SuspensionKind.HUMAN_INPUT` 分支 |
| `packages/agent-core/.../agent/suspension.py` | `SuspensionKind.HUMAN_INPUT` 枚举值（通用 Kernel 契约） |
| `apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py` | `HUMAN_INPUT_KIND`、`_suspension_envelope` 的 HUMAN_INPUT 分支、`_with_human_answer` |
| `apps/agent-worker/src/muad_agent_worker/worker/execution_outcomes.py` | `HumanQuestion`、`OutcomeKind.WAITING_HUMAN`、`_human_outcome`、`AGENTIC_QUESTION_KEY`/`INPUT_SCHEMA`/`DEADLINE` |
| `apps/agent-worker/src/muad_agent_worker/worker/service.py` | `OutcomeKind.WAITING_HUMAN` 分支、`_wait_human`、`TaskHumanInteraction` 创建 |
| `apps/agent-worker/src/muad_agent_worker/worker/human_timeouts.py` | `WAITING_HUMAN` 超时扫描 |
| `apps/agent-worker/src/muad_agent_worker/application/human_interactions.py` | Human respond/load/answer 服务 |
| `apps/agent-worker/src/muad_agent_worker/api/tasks.py` | `pending_human` 投影 |
| `apps/agent-worker/src/muad_agent_worker/application/schedule_read.py` | `pending_human`、`_pending_human_schedule_ids`、任务中心 badge |
| `apps/agent-runtime/.../application/task_tools.py` | `get_task.pending_human`、`answer_task` |
| `apps/console-platform/frontend/src/modules/webchat/task-center/PendingPanel.tsx` 等 | 任务中心 Human 待处理 UI |
| `migrations/**`、`task.task_human_interaction` | 表、索引、保留策略 |
| `tests/agent_worker/test_scheduled_v2_human.py`、`test_scheduled_v2_agentic_adapter.py`、`test_task_pending_human_answer.py`、`tests/frontend/test_scheduled_v2_pending_ui.py` 等 | Human 相关测试 |

### 3.2 只与 Worker 删除相关、但可保留的

- `TaskHumanInteraction` 表/读取/回答 API：如果保留历史数据和审计，可以只删生产者，不删表/读取/answer；
- `SuspensionKind.HUMAN_INPUT`：通用 Kernel 枚举，删 Worker 使用后可以保留为未来能力，也可以一起删；
- `packages/agent-core` 的 `SuspensionRequest`：ToolOperation 仍需要，不能删。

## 4. 现有 Spec/设计冲突

### `worker/harness-worker#RULE-010`

当前规则明确要求：

> 聊天触发的 ASYNC SKILL 只在运行中异常决策时保留 Human 交互；参数问题必须在触发前由 invocation_contract preflight 拦截。任务详情向聊天暴露最小 pending_human……聊天回答通过 answer_task……恢复同一个 Execution。

这正好是 Worker `ask_user` 的目标能力。**删除 Worker `ask_user` 必须同步改这条 Spec**，否则代码和规范冲突。可选改法：

- 改为“背景任务统一无人值守；运行中异常用 `blocked/needs_attention` 结束并通知；不创建 Human interaction”；
- 或保留“未来如支持 Human，须重新设计入口”，删除当前强制要求。

### `wecom-run-human-input` 设计

该设计说“保留范围：聊天触发的 ASYNC SKILL 在运行中遇到无法预先知道的异常决策时，Worker 仍可用 `ask_user`”。当前代码没有接通这条路径，但设计文本仍在。删除时需要同步更新/废弃这条设计口径。

### `im/harness-im#RULE-020` / 任务中心

`RULE-020` 讲的是 **Runtime 聊天 Run** 的 `ask_user`，与 Worker 无关，保留。任务中心的 `pending_human`/Human UI 如果保留历史读取，相关 Spec 可以保留；如果连表和 UI 一起删，需要单独更新。

## 5. 删除范围选项

| 方案 | 删除内容 | 保留内容 | 风险/代价 |
|---|---|---|---|
| **A. 只删工具** | Worker `ask_user`、`_register_human`、`HumanInputPort`、`human` 参数 | `stage_human`、`HUMAN_INPUT` envelope、`TaskHumanInteraction`、`answer_task`、UI | 最少改动；但留下一条没有生产者的死链路 |
| **B. 删生产者链路（推荐）** | A + `stage_human`、HUMAN_INPUT envelope、`_wait_human`、`TaskHumanInteraction` 新建、`answer_task` 新入口 | `task_human_interaction` 表/历史读取/保留策略（存量数据可读） | 不再产生 Human interaction；历史数据仍可审计；不破坏表/数据 |
| **C. 全量删 Human-in-the-loop** | B + `TaskHumanInteraction` 表/API/UI/timeout/retention/migration、任务中心 pending UI、相关 Spec | 无 | 产品能力整体移除，涉及数据表/迁移/UI/规范，属于破坏性变更，必须单独确认数据处置 |

### 5.1 系统扫描结果（2026-12-07）

对 `apps/`、`packages/`、`tests/`、`migrations/`、`config/`、`.code-flow/specs/`、`docs/` 做了一次符号扫描，避免只凭文件名判断：

| 符号组 | 命中 | 文件 | 处理 |
|---|---:|---:|---|
| `ask_user` / `ASK_USER` | 36 | 19 | Worker 删除；Runtime/IM 聊天 `ask_user` 保留 |
| `HumanInputPort` / `stage_human` | 7 | 3 | Worker 全删 |
| `WAITING_HUMAN` | 161 | 71 | Worker Task 全删；Runtime `WAITING_INPUT` 不受影响 |
| `TaskHumanInteraction` / `task_human_interaction` | 170 | 30 | 全删 |
| `pending_human` / `pendingHuman` | 85 | 26 | Worker 任务中心全删；Runtime Run 的 `pending_human` 保留 |
| `answer_task` | 13 | 3 | 全删 |
| `HUMAN_QUESTION` / `human_interactions` / `human_timeouts` | 72 | 27 | Worker Task 投递/Human 全删；Runtime `HUMAN_QUESTION` 通知保留 |
| `SuspensionKind.HUMAN_INPUT` / `HumanQuestion` | 30 | 11 | Worker Human 全删；Runtime `HumanQuestion` 保留 |
| `human:{interaction_id}` 投递键 | 10 | 6 | Worker Task 全删；Runtime 通知键保留 |

这说明 C 不是“删一个 Worker 工具”，而是跨 Worker / Runtime / Console / 前端 / 迁移 / Spec 的删除。设计文档目前只是骨架，不能直接当实现清单。

### 5.2 同名但必须保留（防止误删）

| 符号 | 保留位置 | 原因 |
|---|---|---|
| `ask_user` | Runtime `human_question.py`、`checkpoint.py`、`suspension_slot.py`、`skill_tools.py`、Gateway `main.py`、agent-core `runner.py` | 聊天 Run 的 `ask_user` 仍有效，`harness-im#RULE-020` |
| `HumanQuestion` | Runtime `application/human_question.py`、`executor.py` | Runtime 聊天 Run 的挂起适配器 |
| `HUMAN_QUESTION` 通知 | Runtime `channel_notifications.py`、`message_delivery*.py`、`run_service.py`、`models/runtime.py` | Runtime 聊天待答通知 |
| `pending_human` | Runtime `run_service.py` 的 Run 中断投影 | 不是 Worker `TaskHumanInteraction` |
| `WAITING_INPUT` | Runtime Run 状态 | 与 Worker `WAITING_HUMAN` 不同 |
| `SuspensionKind.TOOL_OPERATION` | agent-core / Worker | 异步工具挂起仍需要 |

### 5.3 C 删除分层

| 层 | 删除内容 | 保留 |
|---|---|---|
| Contracts | `TaskStatus.WAITING_HUMAN`、Worker Human 事件/交付键 | Runtime `RunStatus.WAITING_INPUT`、`HUMAN_QUESTION` 通知类型 |
| Worker producer | `ask_user`、`HumanInputPort`、`stage_human`、HUMAN_INPUT envelope、`_wait_human` | TOOL_OPERATION 挂起 |
| Worker API/DB | `task_human_interaction` 表/模型/API/timeout/retention、`pending_human` | 任务 `NEEDS_ATTENTION` |
| Runtime API | `answer_task`、`get_task.pending_human` | Runtime 聊天 `ask_user` |
| Console/前端 | 任务中心 Human 待处理、`HUMAN` 类型/i18n、`WAITING_HUMAN` 状态 | `NEEDS_ATTENTION` |
| Spec/文档 | `worker#RULE-010` 旧口径、`wecom-run-human-input` 的 Worker Human 承诺、任务中心 Human 约定 | Runtime `ask_user` 规则 |

## 6. 已确认：方案 C

用户已确认 **C：全量删除 Worker `ask_user` 和整个 Human-in-the-loop 链路**，不做兼容性优化。

删除范围：

- Worker `ask_user`、`_register_human`、`HumanInputPort`、`human` 参数；
- `stage_human`、Worker `SuspensionKind.HUMAN_INPUT` 使用、`HUMAN_INPUT` Agentic 信封、`_wait_human`；
- `TaskHumanInteraction` 模型/表/API、`answer_task`、`get_task.pending_human`、任务中心 Human UI、timeout/retention；
- 相关测试、i18n、前端类型、Spec/设计口径。

不删除：

- Runtime 聊天 Run 的 `ask_user`（`harness-im#RULE-020` 仍有效）；
- 通用 Kernel 的 `SuspensionRequest`/`SuspensionKind.TOOL_OPERATION`；
- 任务中心的 `NEEDS_ATTENTION`（它不是 Human interaction）。

## 7. C 方案的数据迁移

已确认没有存量 `WAITING_HUMAN` / `TaskHumanInteraction` 数据。因此不做回填、不保留历史 Human 记录：

1. 新迁移直接 drop `task.task_human_interaction` 表及其索引；
2. 从 `TaskStatus` 合同、状态机、容量/调度查询、前端类型移除 `WAITING_HUMAN`；
3. 不写兼容迁移、不保留旧读路径；
4. 空库迁移测试验证 drop 后 schema parity。

## 8. 删除后的测试/文档动作

- 删除：
  - `tests/agent_worker/test_scheduled_v2_human.py`；
  - `tests/agent_worker/test_task_pending_human_answer.py`；
  - `tests/frontend/test_scheduled_v2_pending_ui.py` 中 Human 部分；
  - `test_scheduled_v2_agentic_adapter.py` 的 `ask_user` 合成用例；
- 改写/保留：
  - 断言 scheduled registry 不含 `ask_user`；
  - 断言 `record_result(blocked/needs_attention)` + 企微推送旅程；
  - 断言任务中心只剩 `NEEDS_ATTENTION`，没有 `HUMAN` 待处理；
- Spec：
  - `worker/harness-worker#RULE-010` 改为“后台任务无人值守；运行中异常用 `blocked/needs_attention` + 通知；不创建 Human interaction”；
  - `wecom-run-human-input` 设计文本标注废弃；
  - `im/harness-im` 任务中心 Human 相关约定同步移除，保留 `NEEDS_ATTENTION`；
  - `e2e/harness-e2e` / `test/harness-test` 如果引用了 Human 场景，同步更新。

## 9. 下一步

1. 先改需求/设计，明确 `worker#RULE-010` 新口径和迁移数据处置；
2. 出逐文件删除任务和测试清单；
3. 先删生产者链路和表/API/UI，再进 `agent-tools` package 迁移；
4. 用真实迁移 + 真实任务中心回归验证。

这不是“再盘一遍全仓”，而是围绕 Worker `ask_user` 的**删除影响分析**；范围已经收敛。
