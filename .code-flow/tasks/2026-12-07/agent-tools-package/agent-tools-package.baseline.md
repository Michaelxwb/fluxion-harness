# Agent Tools 统一包重构 · Stage 0 源码基线

2026-12-07 · v0.1 · 只读分析，未改代码
>
> 需求基线：[PRD](agent-tools-package.prd.md)

## 1. 分析方法和范围

本报告基于当前工作区源码的静态分析、现有测试清单、依赖导入和轻量基准，不执行真实 Run/Task，不改代码。

覆盖范围：

- `apps/agent-runtime` 的内置工具；
- `apps/agent-worker` 的内置工具；
- `packages/agent-core` 中已有的共享工具实现；
- `packages/agent-tools` 的目标边界和 port 设计；
- 现有测试、注册条件、性能基线。

不在范围：MCP 动态工具、Skill 包内部脚本、Console/Gateway 的 HTTP API 本身。

## 2. 结论摘要

1. **同一注册表没有同名重复**：`ToolRegistry.register` 遇到重名直接抛 `ToolAlreadyRegisteredError`。
2. **真正的重复在 Runtime/Worker 之间**：10 个同名工具各有一套实现，其中 5 个契约已经漂移。
3. **Runtime 内部的功能重叠大多是有意拆分**：读附件/读 workspace、写单文件/打包 zip、提问/回答后台任务，不建议合并。
4. **可以把所有工具放进 `packages/agent-tools`**，但必须区分：
   - 纯共享工具（可直接搬）；
   - 共享契约 + 宿主 port（搬实现、宿主适配）；
   - Runtime-only / Worker-only（搬进 package，但只由对应宿主注册）；
   - 同名不同契约（先搬，统一放最后单独评审）。
5. **性能上没有天然的每请求开销**：port 只是 Python 调用；实测 `current_time` handler 约 2.6 µs/次，注册约 0.9 µs/条。真正的风险是 import 时间、注册顺序、事务边界和隐藏 I/O。
6. **现有测试覆盖不完整**：缺少跨宿主工具目录/schema/行为 parity 测试，也没有 golden 工具目录。

## 3. 全量工具清单

### 3.1 Runtime 聊天 Run

典型聊天 Run 约 33 个工具；条件不满足会减少。MCP 动态工具不计。

| 组 | 工具 | Effect | 注册条件 | 主要副作用 | 关键依赖 | 现有测试 |
|---|---|---|---|---|---|---|
| 附件读 | `read_attachment` | READ | 总是 | DB 读、内存文本缓存、文档抽取 | Artifact DB、NFS、抽取库 | `test_attachment_tools.py`、`test_artifact_read_scope.py`、`test_artifact_round_budget.py` |
| 附件读 | `read_workspace_file` | READ | 有 workspace | 文件系统读 | Workspace | `test_workspace_file_tool.py` |
| 附件读 | `view_image` | READ | 总是 | DB 读、图片消息 | Artifact DB、NFS | `test_attachment_tools.py` |
| 附件读 | `search_attachment` | READ | 总是 | DB 读、文本抽取 | Artifact DB、抽取库 | `test_attachment_tools.py` |
| 附件读 | `list_attachments` | READ | 总是 | DB 查询 | Artifact DB | `test_attachment_tools.py`、`test_attachment_task_owner.py` |
| 产物写 | `write_artifact` | WRITE | 总是 | NFS 写 + Artifact 行 + commit | OutputArtifactWriter | `test_output_artifacts.py`、`test_attachment_tools.py` |
| 产物写 | `append_artifact` | WRITE | 总是 | advisory lock + NFS 写 + 新版本行 + commit | Artifact DB、NFS | `test_artifact_round_budget.py`、`test_attachment_tools.py` |
| 产物交付 | `deliver_artifact` | WRITE | 总是 | DB 读、可选路径登记、Gateway 请求或会话发布事件 | Gateway、Artifact DB、Publication | `test_attachment_tools.py`、`test_gateway_delivery_client.py` |
| 归档 | `create_archive` | WRITE | 总是 | CPU zip 构建 + NFS 写 + Artifact 行 | OutputArtifactWriter | `test_archive_tools.py` |
| Skill 执行 | `execute` | EXTERNAL | 有 skills/workspace/draft | 子进程/沙箱、任务提交、草稿 CAS、workspace 命令、输出登记 | SkillExecutor、TaskClient、DraftShell、WorkspaceShell | `test_skill_tools.py`、`test_workspace_shell_tool.py`、`test_async_skill_preflight.py` |
| Skill 读 | `search_skills` | READ | 有生效 Skill | 读目录/包缓存 | SkillArtifactCache | `test_skill_tools.py` |
| Skill 读 | `load_skill` | READ | 有生效 Skill | 读 SKILL.md，可能截断 | SkillArtifactCache | `test_skill_tools.py` |
| Skill 读 | `read_skill_resource` | READ | 有生效 Skill | 读资源，支持 offset | SkillArtifactCache | `test_skill_tools.py` |
| 草稿 | `skill_draft` | EXTERNAL | 有 draft 工具 | Console 内部 HTTP、草稿 revision CAS、review/submit/import | ConsoleSkillDraftClient、Console API | `test_draft_tools.py`、`test_draft_import.py`、`test_draft_authorization.py` |
| 定时/任务 | `list_delivery_targets` | READ | task client + context | Worker HTTP 读 | WorkerTaskClient | `test_scheduled_v2_*` |
| 定时/任务 | `draft_schedule` | WRITE | task client + context | Worker HTTP 写 + Draft 预览事件 | WorkerTaskClient、EventWriter | `test_scheduled_v2_draft_events.py` |
| 定时/任务 | `draft_schedule_update` | WRITE | task client + context | 同上 | 同上 | 同上 |
| 定时/任务 | `promote_run` | WRITE | task client + context | Worker HTTP 写 + Draft 预览事件 | WorkerTaskClient、EventWriter | `test_schedule_promotion.py` |
| 定时/任务 | `list_schedules` | READ | task client + context | Worker HTTP 读 | WorkerTaskClient | `test_scheduled_v2_intent_tools.py` |
| 定时/任务 | `get_schedule` | READ | task client + context | Worker HTTP 读 | WorkerTaskClient | 同上 |
| 定时/任务 | `pause_schedule` | WRITE | task client + context | Worker HTTP 写 | WorkerTaskClient | 同上 |
| 定时/任务 | `resume_schedule` | WRITE | task client + context | Worker HTTP 写 | WorkerTaskClient | 同上 |
| 定时/任务 | `cancel_schedule` | WRITE | task client + context | Worker HTTP 写 | WorkerTaskClient | 同上 |
| 定时/任务 | `delete_schedule` | WRITE | task client + context | Worker HTTP 写 | WorkerTaskClient | 同上 |
| 定时/任务 | `get_task` | READ | task client + context | Worker HTTP 读 | WorkerTaskClient | `test_scheduled_v2_*` |
| 定时/任务 | `list_tasks` | READ | task client + context | Worker HTTP 读 | WorkerTaskClient | 同上 |
| 定时/任务 | `cancel_task` | WRITE | task client + context | Worker HTTP 写 | WorkerTaskClient | 同上 |
| 定时/任务 | `answer_task` | WRITE | task client + context | Worker HTTP 写 | WorkerTaskClient | `test_task_pending_human_answer.py` |
| 确认/拒绝 | `confirm_schedule_draft` / `reject_schedule_draft` | WRITE | 当前消息匹配确认/拒绝动作，二选一 | Worker HTTP 写 | WorkerTaskClient、DraftAction | `test_scheduled_v2_confirm.py` |
| 记忆 | `recall` | READ | 有 memory | DB/cache 读 | MemoryQueries | `test_memory_tools.py`、`test_memory_recall_forget.py` |
| 记忆 | `forget` | WRITE | 有 memory | DB 写、历史版本 | MemoryService | 同上 |
| 记忆 | `remember` | WRITE | memory write 开启 | 确认提案、确认事件/候选写 | MemoryConfirmationService | `test_memory_redesign_confirmation.py`、`test_memory_tools.py` |
| 时间 | `current_time` | READ | 总是 | 无 | ZoneInfo | `test_time_tools.py` |
| 人工提问 | `ask_user` | READ（挂起） | 有执行身份 + submission | suspend 时写 checkpoint、RunInterrupt、canonical ASSISTANT_MESSAGE、run stage、通知 | DB、EventWriter、MemoryConfirmation | `test_human_question_single_delivery.py`、`test_human_input_parser.py` |

### 3.2 Worker / 定时后台 Task

最多约 10–11 个工具；MCP 动态工具不计。

| 组 | 工具 | Effect | 注册条件 | 主要副作用 | 关键依赖 | 现有测试 |
|---|---|---|---|---|---|---|
| Skill | `execute` | EXTERNAL | 有冻结 skills | 沙箱/子进程、异步提交 | SkillExecutionRouter、skill runner | `test_scheduled_v2_agentic_adapter.py`、`test_agentic_skill_argv.py` |
| Skill | `load_skill` | READ | 有冻结 skills 且 runner 支持 | 读冻结包 | skill runner | `test_scheduled_v2_agentic_adapter.py` |
| Skill | `read_skill_resource` | READ | 同上 | 读冻结包 | skill runner | 同上 |
| Skill | `search_skills` | READ | 同上 | 读冻结目录 | skill runner | 同上 |
| 附件 | `read_attachment` | READ | 有 artifacts | DB 读 + NFS 读 | TaskArtifactService、`AttachmentReadTools` | `test_scheduled_v2_agentic_adapter.py`、`test_attachment_contract.py` |
| 附件 | `view_image` | READ | 有 artifacts | DB 读 + NFS 读 | 同上 | 同上 |
| 平台 | `current_time` | READ | scheduled 且 allowlist 开启 | 无 | ZoneInfo | `test_scheduled_agent_turn.py` |
| 平台 | `list_tasks` | READ | scheduled 且 allowlist 开启 | TaskQueryPort 读 | TaskQueryPort | `test_schedule_tool_policy.py`、`test_task_queries.py` |
| 平台 | `get_task` | READ | 同上 | TaskQueryPort 读 | TaskQueryPort | 同上 |
| 平台 | `record_result` | READ（记录） | scheduled | 仅进程内记录，finalization 读取 | ResultRecorder | `test_scheduled_agent_turn.py` |
| 人工 | `ask_user` | READ（挂起） | 非 scheduled + human port | stage_human，暂停执行 | HumanInputPort | `test_scheduled_v2_human.py`、`test_agentic_mcp_budget.py` |

### 3.3 MCP

MCP 工具由 `mcp_runtime_adapter`/`agentic/tools.py` 按目录和 allowlist 动态注册，名字带 server 命名空间，不是内置工具。本次不搬进 `agent-tools`，但 package 的 capability 装配不能影响 MCP 的注册顺序/allowlist。

## 4. 重复与同名分析

### 4.1 同名工具总览

| 名称 | Runtime | Worker | 分类 |
|---|---|---|---|
| `current_time` | `time_tools.py` | `agentic/tools.py::_register_current_time` | 同名近似，可共享 |
| `ask_user` | `human_question.py` | `agentic/tools.py::_register_human` | 同名不同契约 |
| `execute` | `skill_tools.py` | `agentic/tools.py::_register_execute` | 同名不同能力 |
| `load_skill` | `skill_tools.py` | `agentic/tools.py` | 同名近似，可共享 |
| `read_skill_resource` | `skill_tools.py` | `agentic/tools.py` | 同名不同能力（分页） |
| `search_skills` | `skill_tools.py` | `agentic/tools.py` | 同名近似，可共享 |
| `read_attachment` | `attachments/tools.py` | `agent-core/tools/attachments.py` | 同名同 schema，两套实现 |
| `view_image` | `attachments/tools.py` | `agent-core/tools/attachments.py` | 同名同职责，两套实现 |
| `list_tasks` | `task_tools.py` | `agentic/tools.py::_register_task_query` | 同名不同 schema |
| `get_task` | `task_tools.py` | `agentic/tools.py::_register_task_query` | 同名不同返回 |

### 4.2 契约差异明细

**`ask_user`**

| 维度 | Runtime | Worker |
|---|---|---|
| 必填 | `question` | `question` |
| 选项 | `options: [{id,label}]`，最多 10 | 不支持 |
| 多选 | `multi_select: boolean` | 不支持 |
| 结构化答案 | 不支持 | `input_schema: object` |
| question 上限 | 1500 | 2000 |
| 挂起 | RunInterrupt + checkpoint + canonical event | HumanInputPort.stage_human |

**历史**：Worker `ask_user` 是在 scheduled-task-v2 的 Human-in-the-loop 需求里加的（commit `b19286e5`，提交说明“Human had no ask_user tool”）。当时 Agentic 任务可以在回合边界提问，任务进入 `WAITING_HUMAN`，用户回答后恢复同一个 Execution；浏览器验收记录过 `ask_user → WAITING_HUMAN → 待处理自由文本回答 → 同一 Execution resume`。**它有过真实用途，不是一开始就多余。**

**现状**：后续 `wecom-run-human-input` 的产品决定是“定时任务运行时不注册 `ask_user`”，代码里变成 `human = None if frozen.scheduled`。同时：

- `CreateTaskRequest` 明确立即任务只允许 SKILL，传 `task_type='AGENTIC'` 直接校验失败；
- 立即 ASYNC Skill 任务的执行载体是 `TaskType.SKILL`，走 `SkillTaskExecutor`，没有 Agentic 工具循环；
- `wecom-run-human-input` 设计里保留的“聊天触发 ASYNC Skill 可用 `ask_user`”在当前代码中**没有接通**。

所以 Worker `ask_user` 现在是：**有历史用途、有设计意图，但没有当前生产入口**。不能简单说“它没用”，也不能因为它存在就保留一个不可达工具。

**两条路，需要产品选：**

| 方案 | 做法 | 代价/风险 |
|---|---|---|
| A. 删除 Worker `ask_user` | 只保留 Runtime 一套；后台任务继续用 `record_result(blocked/needs_attention)` + 企微推送；保留 `TaskHumanInteraction`/`answer_task` 给未来 | 失去“后台任务中途问人”的能力；如果以后要，需重新设计入口 |
| B. 保留并接通 | 选一个真实入口：重新允许 scheduled Agentic 提问，或给立即 ASYNC Skill 增加 Human-in-the-loop | 定时任务可能半夜等人、占用 lease/槽位到 deadline；ASYNCSkill 入口要改执行器；需要企微推送问题 + `get_task`/`answer_task` 回答 + 同 Execution resume |

如果选 B（scheduled Agentic），现有 `WAITING_HUMAN`、`TaskHumanInteraction`、`get_task.pending_human`、`answer_task` 大部分已经存在；缺的是：

- 取消 `human=None if frozen.scheduled`，改成按任务类型/能力决定；
- `build_human_question_message` 当前文案是“到任务中心查看并回答”，普通用户没有任务中心，要改成“回复我查看并回答”；
- 明确超时/取消/占用槽位的产品口径；
- 企微推送问题、用户回答、同 Execution resume 的完整验收。

如果选 A，删除 Worker `ask_user` 不影响后台任务感知：`ask_user` 只用于“交互式 Agentic 执行中途暂停等人回答”。后台任务（SKILL/BATCH）没有 Agentic 循环，不会调用它；scheduled AGENTIC 现在也不注册。后台任务异常仍通过 `task_execution.status/error_code/error_message/result`、推送 `TaskDelivery`、任务中心、Schedule `NEEDS_ATTENTION`、`task_event` 和 Console/日志感知。

**参数契约解决的是另一类问题**：`wecom-run-human-input` 设计已明确“缺参/非法参数不再用 `ask_user` 补；运行中 `ask_user` 只用于异常决策”。现在所有可执行 Skill 都有 `invocation_contract`，定时任务 Draft 预检、ASYNC `reserve_operation`、Worker `SkillExecutionRouter` 都会在创建 Task 前校验参数，所以：

- 缺必填、类型/枚举错、未知字段、多 tool 未指定 → 预检失败，不创建 Task，不需要 `ask_user`；
- 平台临时错误/凭据失效 → 工具错误/Task 失败，通常也不需要问人；
- 但**业务判断**仍可能在运行中出现：多个客户匹配、范围不明确、需要确认破坏性动作、平台数据变化导致要选择新策略、Agentic 多工具路径的决策。这些不是 schema 能覆盖的，才是 `ask_user` 原本想解决的“异常决策”。

所以“所有 Skill 都有参数描述”基本能保证**参数不会因为缺描述而乱传**，但不能保证运行中的业务决策不需要人。对定时任务，产品选择是不问人，直接 `blocked/needs_attention`；对聊天触发、用户在线且确实需要中途确认的任务，才值得单独设计 Human-in-the-loop。

**当前建议仍是 A**：先删除不可达工具，避免把“历史设计”当成“当前能力”；如果产品确实要后台任务问人，再按 B 单独设计，不要用一个不可达工具假装能力还在。

**`execute`**

| 维度 | Runtime | Worker |
|---|---|---|
| `target` | `skill/draft/workspace`（按能力） | `skill` |
| `tool` | 不支持 | 支持多工具 Skill |
| `timeout_sec` | 支持 SYNC 收紧 | 不支持 |
| 执行语义 | 默认入口；草稿/工作区独立 | 冻结快照的多工具路由 |
| 写目标 | skill/platform/draft/workspace | skill |

统一需要决定：Runtime 是否支持多工具 Skill 的 `tool` 选择；Worker 是否需要 `draft/workspace`。如果两者都不扩，至少 `target=skill` 的核心语义要共享。

**`list_tasks` / `get_task`**

| 维度 | Runtime | Worker |
|---|---|---|
| `list_tasks` 参数 | `status`、`page` | `limit`（1–20） |
| `list_tasks` 返回 | 任务中心分页结构 | `{tasks: [...]}` 有界摘要 |
| `get_task` 参数 | `task_id` | `task_id` |
| `get_task` 返回 | 完整任务视图 | 有界摘要 |
| 数据源 | WorkerTaskClient | TaskQueryPort |

统一需要决定：shared DTO + 一套分页参数；Worker 可返回可选字段，但不能同名两套 schema。

**`read_skill_resource`**

| 维度 | Runtime | Worker |
|---|---|---|
| 参数 | `skill_key/path/offset_bytes` | `skill_key/path` |
| 分页 | 支持 | 不支持 |
| 实现 | `SkillArtifactCache` | skill runner |

统一方向：Worker 补 `offset_bytes`，共享 `SkillCatalogPort`。

**`read_attachment` / `view_image`**

| 维度 | Runtime | Worker |
|---|---|---|
| 解析 | Artifact DB + NFS + 文档抽取 | TaskArtifactService + NFS + `read_text_segment` |
| 缓存 | 进程内 `_text_cache` | 无 |
| 图片 | `view_image` 返回图片消息 | 同 |
| 错误文案 | Runtime 自定义 | `AttachmentReadTools` 自定义 |
| schema | 基本一致 | 基本一致 |

统一方向：共享 `AttachmentResolver` port；Runtime 的抽取/缓存放到 resolver 装饰器，不能变成模块级全局缓存（跨租户/跨 Run 泄漏风险）。

### 4.3 Runtime 内部功能重叠

| 组合 | 判断 | 理由 |
|---|---|---|
| `write_artifact` / `append_artifact` / `create_archive` | 不合并 | 单文件创建、追加、多文件 zip 是三种不同输入/产物 |
| `read_attachment` / `read_workspace_file` | 不合并 | artifact owner scope vs workspace 路径；权限和来源不同 |
| `read_attachment` / `view_image` | 可共享实现，但保留两个工具 | 文本分段 vs 图片消息；模型需要不同输出形态 |
| `read_attachment` / `search_attachment` | 不合并 | 全文分段 vs 关键词定位 |
| `promote_run` / `draft_schedule` | 保留两个 | 前者复用 Run 中已记录参数，后者接受完整参数；确认绑定不同 |
| `ask_user` / `answer_task` | 不合并 | 当前 Run 提问 vs 后台 Task 回答；状态机不同 |
| `deliver_artifact` / 计划中的导出工具 | 生产者与交付分离 | 导出工具只生产 artifact，交付复用同一 `deliver_registered` |
| `skill_draft(review)` / `self-skill-review` | 不合并 | 平台结构校验 vs 内容/规范审查 |
| `list_attachments(scope=task)` / `get_task` | 不合并 | 产物列表 vs 任务状态/结果 |

### 4.4 定时任务问题感知与排查

定时任务天然是无人值守的，当前代码也明确不注册 `ask_user`：

- `apps/agent-worker/.../agentic/run.py`：`human = None if frozen.scheduled else suspension`；
- `packages/agent-core/.../prompt/unattended.py` 的 `UNATTENDED_CONTRACT`：没人能回答问题、澄清需求或批准动作；最终回复就是交付物；`record_result(no_change)` 抑制正文；阻塞时要说明阻塞点和已经尝试的动作。

所以 **`ask_user` 的 `input_schema` 与定时任务无关**：定时任务不会注册 `ask_user`，去掉 Worker 的 `input_schema` 只影响非 scheduled 的 Worker 人工交互，不会让定时任务失去提问能力。

#### 用户怎么感知

| 事实 | 当前落点 | 用户/运维怎么看到 |
|---|---|---|
| 执行状态 | `task_execution.status` | 任务中心 `list_tasks`/`get_task`、Console 任务列表/详情 |
| 失败原因 | `error_code`、`error_message`、`failure_class` | `ExecutionDetail`、任务中心、Console 详情 |
| 业务结论 | `result_json.result_status`（`no_change/progress/done/blocked/needs_attention`）与 `result.text` | 任务结果正文、任务中心详情；`blocked`/`needs_attention` 目前仍是 `COMPLETED` 执行状态 |
| 产物 | `result_artifacts` / `task.task_artifact` | 任务中心、`list_attachments(scope=task)`、Console |
| 推送 | `TaskDelivery` + `task_message_outbox`（`delivery_intent=PUSH`） | 企微推送；投递 `status`/`attempt_count`/错误在投递记录 |
| 调度需关注 | `task_schedule.status=NEEDS_ATTENTION` + `attention_reason` | 任务中心 `needs_attention` 徽标、Console 调度列表 |
| 任务事件 | `task.task_event`（`FAILED`、`NEEDS_ATTENTION`、`TOOL_CALL`、`ASSISTANT_TURN`、`DELIVERY` 等） | 任务详情时间线、导出包 |
| 指标/日志 | `TASKS_METRIC`、任务耗时、投递指标、trace/task/run id | 运维日志与看板 |

#### 用户怎么排查

1. **先看任务状态和错误**：`get_task(task_id)` / Console 任务详情，读 `status`、`error_code`、`error_message`、`failure_class`、`result`。
2. **看业务结论**：`result.result_status` 是 `blocked`/`needs_attention` 时，正文应说明缺什么、试过什么、下一步；不是所有问题都表现为 `FAILED`。
3. **看产物**：`list_attachments(scope=task, task_id=...)` 或任务中心附件；失败任务也可能有部分产物。
4. **看调度**：`get_schedule`/`list_schedules` 的 `needs_attention`、`attention_reason`；路由失效/准入失败会暂停未来触发，等用户修复后 resume。
5. **看事件和投递**：`task_event` 时间线、`TaskDelivery` 的 attempts/status、`task_message_outbox`；投递失败不等于业务失败，但会决定用户是否收到。
6. **看完整链路**：Console/聊天导出（另一个需求）可以打包 Run/Task 全链路；日志按 `task_id`/`run_id`/`trace_id` 检索。

#### 普通用户主入口是企微时

现有能力：

- `schedule_authoring._default_intent`：从 `OUTBOUND_CHANNELS` 入口（企微）创建 Schedule，默认 `delivery_intent=PUSH`；从 WebChat 创建但用户绑定企微身份，也会 `PUSH`。
- `terminal_tasks._enqueue_push_delivery`：非 `no_change` 的终态会建 `TaskDelivery`；`delivery/service.py` 按 `build_delivery_message` 发送。
- `FAILED` 已有明确模板：任务名 + 错误码 + 错误摘要；`COMPLETED` 用 `result.summary/text/message/answer`；`no_change` 不推送。
- 投递失败按 `TaskDelivery` 重试；路由永久失效 `flag_schedule_attention` 把 Schedule 置 `NEEDS_ATTENTION`。

缺口：

1. `COMPLETED + blocked/needs_attention` 的推送仍是普通“已完成”模板，没有“需要你处理”的强提示。
2. `COMPLETED` 有附件时 `build_delivery_message` 只发附件，**正文会被丢掉**；`blocked/needs_attention` 不能只发附件。
3. 任务中心没有对普通用户开放；用户无法在 UI 里看 `result_status`/待处理。
4. 推送失败后用户可能完全不知道；只能在下次对话主动问“我的定时任务”。

建议的企微旅程：

| 时刻 | 系统动作 | 用户看到/可做 |
|---|---|---|
| 从企微创建 Schedule | 默认 PUSH 到当前 bot 会话 | 确认卡片 |
| `no_change` | 不发消息 | 无噪音 |
| `done` | 推送任务名 + 摘要；有产物发文件 | 可回复“结果文件再发我” |
| `blocked` | 推送“任务被阻塞”+ 原因 + 下一步；有附件也带正文 | 回复“查看任务”“修改定时任务” |
| `needs_attention` | 推送“需要你处理”+ 原因 + 下一步；可选暂停 Schedule | 回复“我的定时任务”“恢复/修改” |
| `FAILED` | 推送任务名 + 错误码 + 摘要 | 回复“为什么失败”“最近任务” |
| 推送永久失败 | Schedule `NEEDS_ATTENTION` | 下次对话问“我的定时任务”，Agent 用 `list_schedules` 查到 |

用户回复走普通聊天：Agent 用 `list_schedules`/`get_schedule`、`list_tasks`/`get_task`、`list_attachments(scope=task)`、`deliver_artifact` 和定时任务工具回答/操作。**不新增任务中心 UI**，企微会话就是普通用户的任务中心。

#### 当前缺口

1. **`record_result(blocked/needs_attention)` 不改变执行状态**：任务仍是 `COMPLETED`，只看状态会误以为成功。`result_status` 目前在 `result_json` 里，前端没有专门的 `result_status` 展示（现有前端只读 `needs_attention` 的 Schedule 状态）。
2. **模型可能不调用 `record_result`**：`AgenticOutcome` 在 scheduled 且没有显式 status 时默认 `done`；如果模型只在正文里说“缺少信息”，任务可能被记成 `done`。
3. **`record_result(needs_attention)` 不会自动把来源 Schedule 置为 `NEEDS_ATTENTION`**：目前只有准入失败/投递路由永久失效会 `flag_schedule_attention`。业务层的“需要关注”仍停留在任务结果里。
4. **定时任务没有 `ask_user` 是有意的**：如果业务确实需要中途等人回答，应该改成“先结束并记录 blocked/needs_attention，用户修复后 resume 或新建”，而不是让任务挂到 deadline。

#### 建议

本次工具包重构的纯搬迁阶段**不改变上述行为**，只保证搬迁前后一致。定时任务感知增强放在本需求最后阶段（骨架完成、纯搬迁稳定之后）一起改：

- `UNATTENDED_CONTRACT` 和 `record_result` 描述明确要求：缺业务事实/权限/依赖时调用 `record_result(blocked)`；需要用户修配置/投递路由时调用 `record_result(needs_attention)`；
- 任务中心/Console/企微推送把 `result_status` 显示为独立事实，不只依赖正文；
- `record_result(needs_attention)` 同步 `flag_schedule_attention`，暂停未来触发，等用户修复后 resume；`blocked` 只推送，不暂停；
- 没有显式 status 的 scheduled 任务仍默认 `done`，只加 warning/指标，不改状态。

这些是行为/产品变更，不能混进纯搬迁阶段。

## 5. 宿主依赖与 port 设计

### 5.1 可纯搬迁/共享的工具

| 工具 | 共享依赖 | 备注 |
|---|---|---|
| `current_time` | `ZoneInfo` + 可注入 clock | 无宿主状态 |
| `view_image` | `AttachmentResolver` | Runtime/Worker 解析器不同 |
| `read_attachment` | `AttachmentResolver` + `TextExtractorPort` | 需先统一错误文案/缓存语义 |
| `load_skill` | `SkillCatalogPort` | 需统一截断/描述 |
| `search_skills` | `SkillCatalogPort` | 需统一空查询/预算 |
| `read_skill_resource` | `SkillCatalogPort` | 需给 Worker 补分页 |
| `list_tasks` / `get_task` | `TaskQueryPort` + shared DTO | 需统一 schema/返回 |
| `ask_user` | Runtime 专用 `HumanInputPort` | 删除 Worker 版本，只保留 Runtime |
| `execute` | `SkillExecutionPort` + 可选 `DraftShellPort` / `WorkspaceShellPort` | 差异最大，最后做 |

### 5.2 建议的 port 清单

```text
AttachmentResolver
  - resolve(artifact_id) -> metadata
  - read_bytes(artifact_id) -> bytes
  - read_text_segment(artifact_id, offset, limit, cursor) -> segment
  - extract_text(artifact_id) -> text
TextExtractorPort
  - extract(artifact_id, media_type) -> text
SkillCatalogPort
  - list() -> SkillDescriptor[]
  - read_instructions(key) -> text
  - read_resource(key, path, offset_bytes) -> bytes
  - search(query) -> entries
SkillExecutionPort
  - execute(skill, input, argv, call_id) -> ToolResult
DraftShellPort
  - fetch/apply/review/status/submit/import
WorkspaceShellPort
  - run(command, cwd, platforms, timeout)
TaskQueryPort
  - list_tasks(status, page, page_size) -> TaskPage
  - get_task(task_id) -> TaskDetail | None
HumanInputPort
  - stage(question, options, multi_select, input_schema, deadline)
ArtifactReadPort
  - load(artifact_id) -> ArtifactRef
ArtifactWritePort
  - save(data, filename, media_type, kind, metadata) -> ArtifactRef
  - append(...)
DeliveryPort
  - deliver(artifact_ref) -> DeliveryReceipt
PublicationPort
  - publish(conversation_id, run_id, artifact_id) -> seq
SchedulePort / TaskCenterPort
  - list/read/draft/confirm/reject/pause/resume/cancel/delete/answer
MemoryPort
  - recall/forget/propose
ResultRecorderPort
  - record(status)
```

Port 只做委托；禁止在 port 内新开 DB session、加缓存、改事务边界。

### 5.3 Runtime-only 工具

`write_artifact`、`append_artifact`、`create_archive`、`deliver_artifact`、`skill_draft`、定时/任务管理、记忆工具可以搬进 `muad_agent_tools/runtime/`，但仍由 Runtime 注册。它们需要较宽的 port（ArtifactWrite/Read、Delivery、Draft、Schedule/TaskCenter、Memory）。这是搬迁的主要工作量，不是行为合并。

### 5.4 Worker-only 工具

`record_result`、Worker 版 task query 放 `muad_agent_tools/worker/`；只由 Worker 注册。`record_result` 只写进程内 `ResultRecorder`，无外部副作用。

### 5.5 `execute` 深度剖析

#### Runtime 当前实现

调用链：

```text
execute(target=...+)
  ├─ target=skill  -> execute_skill
  │                   ├─ _require_skill / _require_input / _require_argv
  │                   ├─ ASYNC: _submit_background -> TaskClient.submit_task
  │                   └─ SYNC: _guard_invocation -> _package -> _execute
  │                            -> SandboxedSkillExecutor.execute
  │                            -> result contract / outputs / egress
  ├─ target=draft  -> skill_draft_shell
  └─ target=workspace -> workspace_shell
```

关键事实：

- `ResolvedSkill` 只有一个 artifact、一个默认入口（`select_entry_script`），没有 `SnapshotTool` 列表；
- `execute_skill` 的 `input` 走 stdin，`argv` 是 CLI 参数；`timeout_sec` 只对 SYNC 生效，ASYNC 显式拒绝；
- `target` 由 `_execute_targets()` 按 workspace/draft/skills 能力生成；
- `write_targets` 按 target 生成 `skill:<key>` / `platform:<key>` / `draft:<id>` / `workspace`；
- `retry_safety` 来自 Skill 的 ASYNC 策略；
- 结果通过 `_skill_tool_result`、输出登记和审计进入 Run。

#### Worker 当前实现

调用链：

```text
execute(target=skill, skill_key, tool?, input, argv)
  -> SkillExecutionRouter.resolve
       - SnapshotSkill + SnapshotTool + allowlist + skill_grants
       - 多工具时必须传 tool；单工具可省略
       - allowlist 键 SKILL:<skill_id>:<tool_name>
  -> validate_input（tool.input_schema，或自由 JSON）
  -> validate_argv
  -> skills.call(...)
       -> SkillExecutionRouter / SkillRunner / Task operation
```

关键事实：

- Worker 使用冻结的 `SnapshotSkill` + `SnapshotTool`，一个 Skill 可以暴露多个工具；
- `tool` 是必选/可选取决于可执行工具数量；
- 没有 `timeout_sec`、`draft`、`workspace`；
- 输入 schema 来自 `SnapshotTool.input_schema`，缺失时按自由 JSON；
- 结果和错误由 skill runner 返回，错误码统一转换。

#### 差异矩阵

| 维度 | Runtime | Worker | 能否直接统一 |
|---|---|---|---|
| `target` | `skill/draft/workspace` | `skill` | 能力差异，不能强制相同 |
| `tool` | 不支持 | 支持多工具选择 | Runtime 无 `SnapshotTool`，直接支持需要新功能 |
| `timeout_sec` | SYNC 支持（只收紧） | 不支持 | 能力差异 |
| 输入 schema | 默认入口 invocation contract | `SnapshotTool.input_schema` | 语义不同 |
| 执行单元 | 默认入口 / 草稿 / workspace | 冻结 SnapshotTool | 需要 port |
| 授权 | Run 快照 + `request.skills` | `SnapshotTool` + allowlist + grants | 宿主策略不同 |
| ASYNC | TaskClient.submit_task | skill runner / operation | 需要 port |
| 结果契约 | `result_contract` / outputs / egress | skill runner 结果 | 需要 port |
| 模型上下文 | 完整 Skill 目录 | 冻结目录 | 共享只读部分 |

#### 为什么不能直接“同名同 schema”

Runtime 没有多工具 Skill 的 `SnapshotTool` 结构；Worker 没有 draft/workspace。强行同名同 schema 只有三条路：

1. 给 Runtime 补多工具 Skill（新功能：ResolvedSkill/snapshot/allowlist/result contract 都要改）；
2. 去掉 Worker 的 `tool`（会破坏多工具定时 Skill，且模型行为变化）；
3. 保留同名但 schema 按能力裁剪（本文推荐）。

#### 已确认方案：一个定义工厂 + capability 裁剪

```python
@dataclass(frozen=True)
class ExecuteCapabilities:
    targets: frozenset[str]          # {"skill"} / {"skill","draft","workspace"}
    tool_selection: bool             # Worker True, Runtime False（当前）
    timeout_sec: bool                # Runtime True, Worker False
    draft: bool
    workspace: bool

def build_execute_definition(
    capabilities: ExecuteCapabilities,
    ports: ExecutePorts,
) -> ToolDefinition:
    ...
```

- **一份 dispatcher**：校验 `skill_key`、`input`、`argv`，按 target 分派；
- **一份 skill target 核心**：共享 `SkillExecutionPort`，Runtime adapter 解析默认入口并跑沙箱，Worker adapter 解析 `SnapshotTool` 并调用 skill runner；
- **schema 由 capabilities 生成**：当前各宿主生成的 schema 必须与现状逐字一致；
- **不为差异写第二份 handler**：差异只在 port 实现和 capability 集合；
- **契约测试**：记录每个宿主当前 schema 的 golden；共享字段/语义必须一致，能力差异必须显式列出。

这样：

- 纯搬迁阶段模型看到的 `execute` schema/描述/行为完全不变；
- 逻辑只有一套；
- 将来要给 Runtime 加多工具，只需把 `tool_selection` 打开并实现 port，不用再复制一份工具。

如果评审坚持“同名必须逐字同 schema”，备选是：

- `tool` 和 `timeout_sec` 都放进共同 schema，宿主不支持时返回明确 `TOOL_NOT_SUPPORTED` / `TIMEOUT_NOT_SUPPORTED`；
- 代价是模型会看到当前宿主用不了的字段，可能多一次失败调用。

不推荐为了同 schema 给 Runtime 补多工具或删掉 Worker 的 `tool`；前者是功能变更，后者会破坏现有定时 Skill。

## 6. 注册与授权矩阵

| 工具组 | Runtime 注册条件 | Worker 注册条件 | 授权/过滤 |
|---|---|---|---|
| 附件读 | 总是；workspace 需 workspace | 需要 artifacts | Runtime 无额外 allowlist；Worker 只有 `read_attachment`/`view_image` 在 allowed |
| 附件写/交付 | 总是；交付需 route | 不注册 | Runtime 按 Run 上下文 |
| archive | 总是 | 不注册 | Runtime |
| skill catalog | 有生效 Skill | 有冻结 Skill | Runtime 快照；Worker allowlist |
| execute | 有 skills/workspace/draft | 有 skills | Runtime 快照；Worker `SKILL:execute` |
| skill_draft | 有 draft | 不注册 | Runtime |
| 定时/任务 | task client + context | 只有 read-only task query | Runtime 全量；Worker `PLATFORM:list_tasks/get_task` |
| memory | 有 memory；remember 需 write | 不注册 | Runtime |
| time | 总是 | scheduled + allowlist | Runtime；Worker `PLATFORM:current_time` |
| ask_user | 执行身份 + submission | 非 scheduled + human | Runtime；Worker `PLATFORM:ask_user` |
| record_result | 不注册 | scheduled | Worker |
| MCP | 动态 | 动态 | Runtime/Worker allowlist |

package 只返回定义；注册条件和授权仍在 `build_registry` / `AgenticToolRegistry`。

## 7. 测试覆盖与缺口

### 7.1 已有覆盖

| 组 | 主要测试 |
|---|---|
| 附件 | `test_attachment_tools.py`、`test_workspace_file_tool.py`、`test_artifact_read_scope.py`、`test_artifact_round_budget.py`、`test_attachment_task_owner.py`、`test_output_artifacts.py`、`test_archive_tools.py` |
| 附件架构 | `tests/architecture/test_runtime_attachments.py`、`test_attachment_contract.py` |
| Skill | `test_skill_tools.py`、`test_skill_argv.py`、`test_async_skill_preflight.py`、`test_skill_operation_identity.py`、`test_workspace_shell_tool.py` |
| 草稿 | `test_draft_tools.py`、`test_draft_import.py`、`test_draft_authorization.py`、`test_draft_shell_platform_identity.py`、`console_skill/*` |
| 定时/任务 | `test_scheduled_v2_*`、`test_schedule_*`、`test_worker_error_contract.py`、`test_task_handoff.py`、`test_task_pending_human_answer.py`、`test_scheduled_v2_confirm.py` |
| 记忆 | `test_memory_tools.py`、`test_memory_recall_forget.py`、`test_memory_redesign_*`、`console_platform/test_user_memory_*` |
| 时间 | `test_time_tools.py` |
| 人工提问 | `test_human_question_single_delivery.py`、`test_human_input_parser.py`、`test_human_input_resolution_context.py`、`test_scheduled_v2_human.py` |
| Worker | `test_scheduled_agent_turn.py`、`test_schedule_tool_policy.py`、`test_task_queries.py`、`test_agentic_tool_capabilities.py`、`test_agentic_mcp_parity.py` |

### 7.2 缺口

- 没有“Runtime/Worker 同名工具目录一致”的契约测试；
- 没有工具定义 golden snapshot（name/description/schema/effect/order）；
- 没有跨宿主 handler 行为矩阵；
- 没有统一验证“package 不 import app/IO”的架构测试（现有 `test_import_direction` 只覆盖 app 模块，不覆盖 SQLAlchemy/FastAPI）；
- 同名工具差异只靠现有单元测试间接覆盖，没有显式差异清单；
- Worker `ask_user` 的生产路径实际不注册，但 `test_scheduled_v2_agentic_adapter.py` 仍用合成 immediate 场景覆盖它；删除 Worker 版本时要同步删除/改写该用例；
- 性能没有工具注册/handler 的固定基线脚本。

## 8. 性能基线

环境：macOS，`uv run`，2026-12-07；单次本地测量，仅作初始基线，最终门禁需同环境多次取中位数。

### 8.1 服务 import

| 入口 | `-X importtime` 累计 |
|---|---:|
| `muad_agent_runtime.main` | 725,548 µs（约 0.73 s） |
| `muad_agent_worker.main` | 462,393 µs（约 0.46 s） |

工具相关模块 import 累计（同一入口内）：

| 模块 | 累计 |
|---|---:|
| `application.attachments.tools` | 11.0 ms |
| `application.attachments.archive_tools` | 1.5 ms |
| `application.skill_tools` | 2.2 ms |
| `application.draft_tools` | 0.7 ms |
| `application.task_tools` | 3.5 ms |
| `application.memory_tools` | 0.3 ms |
| `application.time_tools` | 0.24 ms |
| `application.human_question` | 9.5 ms |
| `application.executor` | 197.9 ms（含大量依赖） |

结论：工具模块本身不是 import 大头；`agent-tools` 只要不引入抽取库/SQLAlchemy/FastAPI，纯搬迁对冷启动影响应在噪声内。

### 8.2 注册和调用微基准

| 操作 | 结果 |
|---|---:|
| 1000 次 `ToolRegistry` + `register` | 0.94 ms（约 0.94 µs/条） |
| 10,000 次 `current_time` handler | 25.87 ms（约 2.59 µs/次） |

结论：port 多一层 Python 调用相对于模型/工具执行时间可忽略；但不能在 port 里新增 I/O 或 session。

### 8.3 测试耗时

`uv run pytest tests/agent_runtime/test_time_tools.py -q --durations=10`：

- 3 passed，3.27 s；
- 最大 setup 2.30 s（测试栈/conftest），handler 均 < 0.005 s。

### 8.4 代码维度影响评估

**纯搬迁阶段可以做到行为零 diff**，前提是所有模型可见字段和副作用都由 golden 测试逐项锁定。不能只靠“代码看起来一样”。

可能的负面影响和对应门禁：

| 影响 | 为什么会发生 | 门禁 |
|---|---|---|
| import cycle | `agent-tools` 反向依赖 `agent-core`，或 shared 模块 import app | 依赖方向架构测试 + import 检查 |
| 冷启动变慢 | 新包引入抽取库/DB/FastAPI 等重依赖 | 架构测试禁止 shared 包 import IO 库；`-X importtime` 基线 |
| 每次调用变慢 | port 内新增 DB/网络/动态发现 | handler 微基准；port 只委托；禁止新 I/O |
| 内存变大 | 把实例级缓存搬到模块级，或重复加载 Skill 包 | 缓存留在 adapter/实例；RSS 基线 |
| 事务边界变化 | port 新开 session，或把 commit 移出 handler | 副作用测试断言 session/commit/事件顺序 |
| 模型可见行为变化 | 描述/schema/错误文案/注册顺序漂移 | 工具目录 golden + 行为 golden |
| 取消/超时被吞 | port 包了一层 `except` 或新建 task | 取消/超时测试；禁止吞 `CancelledError` |
| 日志/指标断链 | logger 使用模块 `__name__`，搬家后名字变了 | 保留 logger 名或同步更新看板 |
| 构建遗漏 | 新包未加入 workspace/依赖/镜像 | `uv sync`、Docker build、import 冒烟 |

**性能判断**：多一层 port 是 Python 函数调用；实测 `current_time` 约 2.6 µs/次，和模型/工具执行时间相比可忽略。真正的性能风险是 import 重依赖、port 内新增 I/O、缓存作用域变化，不是“多一个包”。

最终门禁建议：

```text
python -X importtime -c "import muad_agent_runtime.main"
python -X importtime -c "import muad_agent_worker.main"
pytest <tool tests> --durations=20
微基准：registry 注册 1000 条、handler 10k 次
RSS 与镜像大小前后对比
```

## 9. 建议的 package 结构

```text
packages/agent-tools/
  pyproject.toml
  src/muad_agent_tools/
    __init__.py
    ports.py
    shared/
      time.py
      attachments.py
      skills.py
      task_query.py
      human.py
      execute.py
    runtime/
      artifacts.py
      archive.py
      drafts.py
      schedules.py
      memory.py
    worker/
      result.py
    assemble.py
```

装配接口建议：

```python
def build_shared_tools(
    capabilities: SharedToolCapabilities,
    ports: SharedToolPorts,
) -> tuple[ToolDefinition, ...]: ...

def build_runtime_tools(
    capabilities: RuntimeToolCapabilities,
    ports: RuntimeToolPorts,
) -> tuple[ToolDefinition, ...]: ...

def build_worker_tools(
    capabilities: WorkerToolCapabilities,
    ports: WorkerToolPorts,
) -> tuple[ToolDefinition, ...]: ...
```

约束：

- `muad_agent_tools` 只依赖 workspace 基础包（`muad_agent_core` / `muad_contracts` / `muad_logging` 等）；
- 不 import `muad_agent_runtime` / `muad_agent_worker` / `muad_console_platform`；
- 不 import SQLAlchemy/FastAPI/Redis/httpx；
- 不在模块级持有租户/用户/Run 缓存；缓存留在宿主 adapter 或实例；
- 工具定义工厂可以按 capability 生成 schema，但同名工具的语义只能有一套。

## 10. 迁移阶段

| 阶段 | 内容 | 主要风险 | 门禁 |
|---|---|---|---|
| 0 | 本报告 + 契约矩阵 + golden 测试设计 | 分析遗漏 | 评审通过 |
| 1 | 共享工具搬迁：`current_time`、attachment read/view、skill catalog read；有差异的先按 host 分开搬，不合并 | 描述/schema/错误文案漂移 | 工具目录 diff 为空；行为 golden |
| 2 | Runtime-only 搬迁：artifacts/archive/drafts/schedules/memory | session/事务/事件边界 | 副作用集成测试 |
| 3 | Worker-only 搬迁：`record_result`、Worker task query | allowlist/冻结快照 | 工具目录/allowlist diff 为空 |
| 4 | 同名契约统一：删除 Worker `ask_user`；`list_tasks`/`get_task`/`read_skill_resource`/`execute` | 模型可见变化 | 单独评审 + 回归 |
| 5 | 删除旧实现、更新文档、清理 imports | 遗留引用 | 无旧路径引用；全量回归 |
| 6 | 定时任务感知增强：`record_result` 语义、`result_status` 展示、可选 Schedule `NEEDS_ATTENTION` | 行为变化 | 真实定时任务验收 + 回归 |

## 11. 风险登记

| 风险 | 级别 | 证据/影响 | 处理 |
|---|---|---|---|
| 注册顺序/model_name 变化 | 高 | `ToolRegistry` 按注册顺序分配 provider 名 | golden 目录含顺序和 `model_tools()` |
| session/事务边界变化 | 高 | 多个工具直接 `session.add/commit`、advisory lock | port 只委托；副作用测试 |
| import cycle / app 依赖 | 高 | 现有工具直接 import app 服务/DB | 新架构测试；依赖方向单向 |
| 同名契约统一改变模型行为 | 高 | `ask_user`/`execute`/`list_tasks` 差异明显 | Stage 4 单独评审 |
| 缓存跨租户泄漏 | 高 | Runtime `_text_cache` 是实例级；不能变成模块级 | 缓存留在 adapter/实例 |
| 错误类型/文案变化 | 中 | 工具错误是模型可见的 | 行为 golden 逐字比对 |
| 日志/指标模块名变化 | 中 | logger 用 `__name__` | 保留 logger 名或同步更新看板 |
| 冷启动/import 时间 | 低-中 | 新包导入 | importtime 基线 |
| Docker/构建遗漏 | 低-中 | Docker 复制 `packages/*`，自动包含新包；根 workspace/依赖要补 | 构建冒烟 |
| 测试缺口 | 中-高 | 无跨宿主 parity/golden | Stage 0 补契约测试 |
| 导出功能先后顺序 | 中 | 先导出后重构会二次搬迁 | 设计阶段确认 |

## 12. 已确认与待确认

### 已确认

1. `execute`：采用“一个定义工厂 + capability 裁剪”（§5.5）；当前各宿主 schema 逐字不变，逻辑只有一套。
2. `list_tasks` 统一为 `status/page/page_size`，Worker 内部映射有界分页；`get_task` 共享参数和 DTO。
3. `read_skill_resource` 统一 `offset_bytes` 分页，Worker 补分页实现。
4. `read_attachment` 使用共享 `AttachmentResolver`；Runtime 的抽取/文本缓存放在 resolver 或实例上，不上升为模块级全局缓存。
5. 导出需求与重构的先后：先做 `agent-tools` 的 package 骨架和 Runtime artifact/delivery port，再让 `export_execution_record` / `export_skill_package` 直接落在 `runtime/`，避免二次搬迁。
6. 性能门禁按同机/同 CI 三次中位数：启动/注册/调用超出基线 5% 阻断；测试耗时单独看。
7. 定时任务感知增强纳入本需求最后阶段：`record_result` 语义、任务中心/企微 `result_status` 展示、`needs_attention` 同步 Schedule `NEEDS_ATTENTION` 并暂停；放在骨架和纯搬迁稳定之后。
8. 通知边界：`no_change` 不推送；`blocked` 推送但不暂停 Schedule；`needs_attention` 推送并暂停；没有显式 `record_result` 仍默认 `done`，只加 warning/指标。

### 待确认

1. **`current_time` / `load_skill` / `search_skills` / `view_image`**：确认描述和返回格式逐字保留，不做顺手优化。

### 已确认的删除范围

Worker `ask_user` 走 **C：全量删除**，包括 Human-in-the-loop 链路、`TaskHumanInteraction` 表/API/UI、`answer_task`、`pending_human`、timeout/retention 和相关 Spec。详见 [删除影响分析](agent-tools-package.deletion-impact.md)。
