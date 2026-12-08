# C 方案逐文件删除清单

2026-12-07 · v0.1 · 只读分析
>
> 需求：[PRD](agent-tools-package.prd.md) · [设计](agent-tools-package.backend.design.md) · [删除影响](agent-tools-package.deletion-impact.md)
>
> 决策：**C 全量删除 Worker `ask_user` 和后台 Human-in-the-loop**；无存量 `WAITING_HUMAN`/`TaskHumanInteraction` 数据；不做兼容，直接 drop 表。

## 1. 使用方式

- “删除文件”= 整个文件移除；
- “删符号”= 文件保留，移除指定类/函数/常量/分支；
- “改”= 保留功能，改状态集合、类型、文案或测试；
- “保留”= 同名但属于 Runtime 聊天 `ask_user`/通知，不能删。

执行顺序建议：**C 删除 → package 骨架/搬迁**，避免先把即将删除的 Worker `ask_user` 搬进新包。

## 2. 契约层

| 文件 | 动作 | 内容 |
|---|---|---|
| `packages/contracts/src/muad_contracts/enums.py` | 删符号 | `TaskStatus.WAITING_HUMAN`；同步 docstring。保留 `RunStatus.WAITING_INPUT`。 |
| `packages/contracts/src/muad_contracts/scheduling.py` | 删符号 | `TaskCenterBadges.pending_human` / `pending_human` 字段；保留 `needs_attention`。 |
| `packages/contracts/src/muad_contracts/delivery.py` | 删符号 | `HUMAN_DELIVERY_KEY` 正则、`human:{interaction_id}` 文档/校验；保留 Runtime `DeliveryMessage.type="question"`。 |
| `packages/contracts/src/muad_contracts/tasks.py` | 检查 | 无直接 Human 字段则不动。 |
| `packages/contracts/src/muad_contracts/task_events.py`（如存在） | 删符号 | Human 实体/事件类型。 |

## 3. Worker 生产者链路

| 文件 | 动作 | 内容 |
|---|---|---|
| `apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py` | 删符号 | `ASK_USER_TOOL`、`ASK_USER_ALLOWLIST_KEY`、`ASK_USER_SCHEMA`、`HumanInputPort`、`build_registry(human=...)`、`_register_human`；保留 MCP/Skill/平台工具。 |
| `apps/agent-worker/src/muad_agent_worker/application/agentic/run.py` | 删符号 | `human = None if frozen.scheduled else suspension`；`build_registry(... human=human)` 参数。保留 `suspension` 给 TOOL_OPERATION。 |
| `apps/agent-worker/src/muad_agent_worker/application/agentic/suspension.py` | 删符号 | `HUMAN_INPUT_REASON`、`stage_human`、`SuspensionKind.HUMAN_INPUT` 分支；保留 TOOL_OPERATION。 |
| `packages/agent-core/src/muad_agent_core/agent/suspension.py` | 改 | 删除 `SuspensionKind.HUMAN_INPUT`，修正 `SuspensionRequest` 默认/校验；保留 `TOOL_OPERATION`。 |
| `apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py` | 删符号 | `HUMAN_INPUT_KIND`、`_suspension_envelope` HUMAN_INPUT 分支、`_with_human_answer`；保留 tool-operation/checkpoint。 |
| `apps/agent-worker/src/muad_agent_worker/worker/execution_outcomes.py` | 删符号 | `HumanQuestion`、`OutcomeKind.WAITING_HUMAN`、`_human_outcome`、`AGENTIC_QUESTION_KEY`/`INPUT_SCHEMA`/`DEADLINE`；保留 TOOL_OPERATION。 |
| `apps/agent-worker/src/muad_agent_worker/worker/service.py` | 删符号 | `OutcomeKind.WAITING_HUMAN` 分支、`_wait_human`、`TaskHumanInteraction` 创建；保留其他 wait/claim/terminal。 |

## 4. Worker API / DB / 交付 / 超时 / 保留

| 文件 | 动作 | 内容 |
|---|---|---|
| `apps/agent-worker/src/muad_agent_worker/application/human_interactions.py` | 删除文件 | Human respond/load/answer 服务。 |
| `apps/agent-worker/src/muad_agent_worker/api/human_interactions.py` | 删除文件 | `/internal/human-interactions/*`。 |
| `apps/agent-worker/src/muad_agent_worker/worker/human_timeouts.py` | 删除文件 | Human timeout sweeper。 |
| `apps/agent-worker/src/muad_agent_worker/infrastructure/models/task.py` | 删符号 | `TaskHumanInteraction` 模型；`TaskStatus` 是字符串列，无需改列。 |
| `apps/agent-worker/src/muad_agent_worker/api/tasks.py` | 删符号 | `pending_human` 查询/响应；保留任务详情/结果/产物。 |
| `apps/agent-worker/src/muad_agent_worker/api/executions.py` | 改 | 删除 `WAITING_HUMAN` 文档/状态处理。 |
| `apps/agent-worker/src/muad_agent_worker/application/schedule_read.py` | 删符号 | `pending_human`、`_pending_human_schedule_ids`、Human interaction 查询；保留 `needs_attention`。 |
| `apps/agent-worker/src/muad_agent_worker/application/schedule_lifecycle.py` | 改 | 从非终态/取消/恢复集合移除 `WAITING_HUMAN`；删除 `TaskHumanInteraction` 相关查询。 |
| `apps/agent-worker/src/muad_agent_worker/application/schedule_retention.py` | 改 | 删除 `task_human_interaction` 清理 SQL、Human delivery 清理；保留其他保留逻辑。 |
| `apps/agent-worker/src/muad_agent_worker/application/task_cancel.py` | 改 | 从可取消集合移除 `WAITING_HUMAN`。 |
| `apps/agent-worker/src/muad_agent_worker/application/task_service.py` | 改 | 从状态集合移除 `WAITING_HUMAN`。 |
| `apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py` | 改 | 从终态/保留判断移除 `WAITING_HUMAN`。 |
| `apps/agent-worker/src/muad_agent_worker/application/task_events.py` | 删符号 | `EntityType.HUMAN`、`TaskEventType.WAITING_HUMAN`、Human `REQUESTED`/`RESOLVED`（确认无其他使用者）。 |
| `apps/agent-worker/src/muad_agent_worker/application/batch_fanin.py` | 改 | 从非终态集合移除 `WAITING_HUMAN`。 |
| `apps/agent-worker/src/muad_agent_worker/delivery/messages.py` | 删符号 | `build_human_question_message`、`HUMAN_QUESTION` 文案/分支；保留完成/失败/取消/BATCH 文案。 |
| `apps/agent-worker/src/muad_agent_worker/delivery/records.py` | 删符号 | `DeliveryKind.HUMAN_QUESTION`、`HUMAN_DELIVERY_KEY`、`human_delivery_key`。 |
| `apps/agent-worker/src/muad_agent_worker/delivery/service.py` | 删符号 | Human question 查询/准备/发送/解释/取消；保留 PUSH/最终结果/产物。 |
| `apps/agent-worker/src/muad_agent_worker/worker/claimer.py` | 改 | 从等待/占槽集合移除 `WAITING_HUMAN`。 |
| `apps/agent-worker/src/muad_agent_worker/scheduler/fire.py` | 改 | 从非终态集合移除 `WAITING_HUMAN`。 |
| `apps/agent-worker/src/muad_agent_worker/scheduler/service.py` | 改 | 从状态集合移除 `WAITING_HUMAN`。 |
| `apps/agent-worker/src/muad_agent_worker/main.py` | 改 | 删除 HumanInteractionService/HumanTimeoutSweeper 装配；保留其他 worker 组件。 |
| `apps/agent-worker/src/muad_agent_worker/metrics.py` | 删符号 | `task_waiting_human_count` 指标。 |

## 5. Runtime 侧

| 文件 | 动作 | 内容 |
|---|---|---|
| `apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py` | 删符号 | `ANSWER_TASK_TOOL`、`get_task.pending_human`、`_answer_task`、相关描述；保留任务/定时管理其他工具。 |
| `apps/agent-runtime/src/muad_agent_runtime/application/task_artifact_retention.py` | 改 | 从保留集合移除 `WAITING_HUMAN`。 |
| `apps/agent-runtime/src/muad_agent_runtime/application/run_service.py` | 保留 | `pending_human` 是 Runtime 聊天 Run 的中断投影，不是 Worker Human；不动。 |
| `apps/agent-runtime/src/muad_agent_runtime/application/human_question.py` | 保留 | Runtime 聊天 `ask_user`。 |
| `apps/agent-runtime/src/muad_agent_runtime/application/checkpoint.py` | 保留 | Runtime 聊天待答注释/逻辑。 |
| `apps/agent-runtime/src/muad_agent_runtime/application/executor.py` | 保留 | Runtime `HumanQuestion` 挂起。 |
| `apps/agent-runtime/src/muad_agent_runtime/application/schedule_authoring.py` | 保留 | 仍应拒绝 `PLATFORM:ask_user` 作为定时任务工具。 |
| `apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py` | 保留 | 聊天 `ask_user` 确认文案；不是 Worker Human。 |
| `apps/agent-runtime/src/muad_agent_runtime/application/suspension_slot.py` | 保留 | Runtime 聊天挂起槽。 |
| `apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py` | 保留 | Runtime `HUMAN_QUESTION` 通知。 |
| `apps/agent-runtime/src/muad_agent_runtime/application/message_delivery*.py` | 保留 | Runtime 聊天待答投递。 |
| `apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py` | 保留 | `MessageDelivery.kind` 的 `HUMAN_QUESTION` 是 Runtime 通知。 |

## 6. Console / Gateway / 前端

| 文件 | 动作 | 内容 |
|---|---|---|
| `apps/console-platform/backend/.../application/task_view.py` | 改 | 移除 `WAITING_HUMAN` 状态映射/文案。 |
| `apps/console-platform/backend/.../infrastructure/repositories/artifact_retention_repository.py` | 改 | 移除 `WAITING_HUMAN` 保留判断。 |
| `apps/console-platform/backend/.../infrastructure/repositories/overview_sql.py` | 改 | 移除 `WAITING_HUMAN` 统计。 |
| `apps/im-gateway/src/muad_im_gateway/application/task_center.py` | 改 | 移除 `pending_human` 聚合；保留 `needs_attention`。 |
| `apps/im-gateway/src/muad_im_gateway/main.py` | 保留 | Runtime 聊天 `ask_user` 的任务中心取回说明。 |
| `console-platform/frontend/src/modules/task-schedule/SchedulePage.tsx` | 改 | 移除 `pending_human` 徽标；保留 `needs_attention`。 |
| `.../task-schedule/ScheduleDetailPanel.tsx` | 改 | 移除 Human 待处理。 |
| `.../task-schedule/TaskDetailSideSheet.tsx` | 改 | 移除 `WAITING_HUMAN` 展示。 |
| `.../task-schedule/TaskStatusIcons.tsx` | 改 | 移除 `WAITING_HUMAN` 图标。 |
| `.../task-schedule/TaskTimeline.tsx` | 改 | 移除 Human 事件。 |
| `.../task-schedule/scheduleCatalog.ts` | 改 | 移除 `WAITING_HUMAN` 状态/文案。 |
| `.../task-schedule/services/tasks.ts` | 改 | 移除 `WAITING_HUMAN` 类型/服务投影。 |
| `.../task-schedule/services/schedules.ts` | 改 | 移除 `pending_human`。 |
| `.../webchat/task-center/PendingPanel.tsx` | 改 | 删除 Human 分支/表单；保留 `NEEDS_ATTENTION`。 |
| `.../webchat/task-center/pendingState.ts` | 改 | 移除 `HUMAN` kind。 |
| `.../webchat/task-center/ScheduleListPanel.tsx` | 改 | 移除 `pending_human`。 |
| `.../webchat/task-center/TaskCenterPage.tsx` | 改 | 移除 `pending_human`。 |
| `.../webchat/task-center/TaskResultSection.tsx` | 改 | 移除 `WAITING_HUMAN`。 |
| `.../webchat/task-center/labels.tsx` | 改 | 移除 `WAITING_HUMAN` 标签/颜色。 |
| `.../webchat/types.ts` | 改 | 移除 `pending_human`/`WAITING_HUMAN`。 |
| `.../webchat/services/taskCenterApi.ts` | 改 | 移除 Human pending kind。 |
| `locales/en-US.json`、`zh-CN.json` | 改 | 删除 Human pending/waiting human 词条；保留 `needs_attention`。 |

## 7. 迁移与数据

| 文件/动作 | 内容 |
|---|---|
| 新 revision `0067_drop_task_human_interaction.py` | drop `task.task_human_interaction` 表及索引。 |
| `0050_scheduled_task_v2.py` | 历史迁移不改；新建表的历史保留。 |
| `task.task_execution.status` | 字符串列，无 check 约束；无需改列；代码/合同移除 `WAITING_HUMAN`。 |
| `task.task_delivery.delivery_kind` | 不新增列；删除 `HUMAN_QUESTION` 代码路径；如存在旧行，迁移可删除/保留由数据检查决定（本环境无数据）。 |
| 空库迁移测试 | drop 后 schema parity，确认表不存在。 |

## 8. 测试

### 8.1 删除/改写

| 测试 | 动作 |
|---|---|
| `tests/agent_worker/test_scheduled_v2_human.py` | 删除 |
| `tests/agent_worker/test_scheduled_v2_human_races.py` | 删除 |
| `tests/agent_runtime/test_task_pending_human_answer.py` | 删除 |
| `tests/gateway/test_human_question_delivery_filter.py` | 删除（Worker Human 通知） |
| `tests/frontend/test_scheduled_v2_pending_ui.py` | 删除 Human 部分 |
| `tests/agent_worker/test_scheduled_v2_agentic_adapter.py` | 删除 `ask_user`/Human 用例；保留其余 adapter |
| `tests/agent_worker/test_agentic_mcp_budget.py` | 把 `ask_user` 场景改为非 Human 预算场景 |
| `tests/agent_worker/test_scheduled_v2_lifecycle.py`、`test_scheduled_v2_read_api.py`、`test_scheduled_v2_retention.py`、`test_scheduled_v2_transactions.py`、`test_scheduled_v2_wecom_route.py`、`test_scheduled_v2_quota.py`、`test_scheduled_v2_observability.py` | 移除 `WAITING_HUMAN`/Human fixture/断言 |
| `tests/agent_worker/test_task_contracts.py`、`test_task_events.py`、`test_worker_leases.py`、`test_task_schema_parity.py` | 移除 `WAITING_HUMAN`/Human 表/事件 |
| `tests/console_tasks/*`、`tests/acceptance/*`、`tests/console_platform/execution_export_fixtures.py` | 移除 `task_human_interaction` 清理/种子/Human 断言 |
| `tests/migrations/test_scheduled_v2_*.py` | 更新 schema parity：无 `task_human_interaction` |
| `tests/frontend/*task-center*`、`test_task_schedule_*`、`test_task_status_icons.py` | 移除 Human/pending 断言；保留 `needs_attention` |
| `tests/agent_core/test_scheduled_v2_kernel_ports.py` | 移除 HUMAN_INPUT port 用例；保留 TOOL_OPERATION |

### 8.2 保留

| 测试 | 原因 |
|---|---|
| `tests/agent_runtime/test_human_input_resolution_context.py` | Runtime 聊天 `ask_user` |
| `tests/agent_runtime/test_human_question_single_delivery.py` | Runtime 待答投递 |
| `tests/agent_runtime/test_message_delivery.py` | Runtime `HUMAN_QUESTION` 通知 |
| `tests/agent_runtime/test_memory_redesign_confirmation.py` | 记忆确认（Runtime） |
| `tests/agent_runtime/test_scheduled_v2_runtime_adapter.py` | Runtime ask_user/挂起 |
| `tests/agent_core/test_runner.py` | 通用 Kernel 假工具，不是 Worker 生产实现 |
| `tests/agent_core/test_scheduled_v2_kernel_ports.py` 中的 TOOL_OPERATION 用例 | 异步工具挂起仍需 |
| `tests/agent_worker/test_scheduled_agent_turn.py` 的“无 ask_user”断言 | 变成永久回归；保留/更新 |
| `tests/agent_worker/test_schedule_tool_policy.py` 的“无 ask_user”断言 | 同上 |

### 8.3 新增

- `test_worker_registry_never_exposes_ask_user`（scheduled/immediate）；
- `test_task_status_has_no_waiting_human`；
- `test_task_schema_has_no_human_interaction`；
- `test_wecom_blocked_attention_push`（phase 6）；
- `test_runtime_chat_ask_user_still_works`（防误删）。

## 9. Spec / 文档

| 文件 | 动作 |
|---|---|
| `.code-flow/specs/worker/harness-worker.md#RULE-010` | 改为“后台任务无人值守；异常用 `blocked/needs_attention` + 通知；不创建 Human interaction”。 |
| `.code-flow/specs/im/harness-im.md#RULE-020` | 保留 Runtime `ask_user` 规则；更新任务中心 Human 约定，保留 `NEEDS_ATTENTION`。 |
| `.code-flow/specs/im/harness-im.md` 任务中心 convention | 移除 Human pending，保留 needs_attention。 |
| `.code-flow/specs/test/harness-test.md` / `e2e/harness-e2e.md` | 如引用 Human 场景，改为企微通知/查询场景。 |
| `.code-flow/tasks/archived/.../wecom-run-human-input.*` | 历史归档；标注 Worker Human 口径已废弃，不改历史事实。 |
| `docs/基础模块/10-Agent-Worker与异步任务.md`、`docs/基础文档/02/08/15`、`docs/operations/scheduled-task-v2-release.md` | 更新 `WAITING_HUMAN`/Human 描述。 |
| `docs/01-总体设计图/tools/生成配图.py` | 移除 `WAITING_HUMAN` 图状态。 |

## 10. 推荐执行顺序

1. Contracts/status + 新迁移 drop 表（空库验证）；
2. Worker 生产者链路（tools/run/suspension/executor/service）；
3. Worker API/DB/delivery/timeout/retention/metrics；
4. Runtime `answer_task`/`pending_human`；
5. Console/前端/Gateway/i18n；
6. 测试删除/改写 + Spec/文档；
7. 再进 `agent-tools` package 骨架和搬迁（避免搬即将删除的代码）。

## 11. 验收

- `task.task_human_interaction` 不存在；
- `TaskStatus.WAITING_HUMAN` 在合同/代码/前端/文档无残留；
- Worker registry 无 `ask_user`；
- Runtime 聊天 `ask_user` 测试仍通过；
- `record_result(blocked/needs_attention)` + 企微通知（phase 6）；
- 迁移、schema parity、contract/unit/integration 回归。

## 12. 待评审

- 是否保留 `TaskStatus` 历史字符串兼容？本环境无数据，建议不保留。
- `TaskDelivery.delivery_kind='HUMAN_QUESTION'` 旧行是否需要迁移清理？本环境无数据，建议无。
- Runtime `HUMAN_QUESTION` 通知、`pending_human` Run 中断、`ask_user` 保留清单是否同意。
