# Agent Tools 统一包重构 · Stage 0 源码基线

2026-12-07 · v0.1 · 只读分析，未改代码
>
> 2026-12-25 更新指引见[本轮复核](agent-tools-package.review.md#本轮复核)及[现行 PRD](agent-tools-package.prd.md)。下文的「当前」均指采样当日，旧工具数量、依赖关系和单次测量不用于本轮验收。
>
> 范围承接（2026-12-23）：本文为历史只读快照；其中附件读取工具（`read_attachment`/`view_image`）部分已由 [agent-run-effectiveness · A09](../../2026-12-23/agent-run-effectiveness/agent-run-effectiveness.prd.md) 承接，不在本需求实施。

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
2. 按两端可达的生产注册路径核对，最多九个同名工具，时间工具已共享，八个仍有独立定义路径。
3. **Runtime 内部的功能重叠大多是有意拆分**：读附件/读 workspace、写单文件/打包 zip、提问/回答后台任务，不建议合并。
4. 复用已有共享实现和注册入口，提取重复契约与逻辑，保留宿主授权、事务和 I/O。
5. 单次微基准无法证明改动后的性能。各阶段须对照变更前的可复现基线。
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
| Skill | `execute` | EXTERNAL | 有冻结 skills 或 workspace | 沙箱/子进程、工作区命令、异步提交 | SkillExecutionRouter、skill runner | `test_scheduled_v2_agentic_adapter.py`、`test_agentic_skill_argv.py` |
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
| `current_time` | `executor.py` | `agentic/tools.py` | 两端均调用 `muad_agent_core.time_tools.TimeToolSet` |
| `ask_user` | `human_question.py` | 定时 Worker 不注册 | 后台人工交互不在本期范围 |
| `execute` | `skill_tools.py` | `agentic/tools.py::_register_execute` | 同名不同能力 |
| `load_skill` | `skill_tools.py` | `agentic/tools.py` | 同名近似，可共享 |
| `read_skill_resource` | `skill_tools.py` | `agentic/tools.py` | 两端已按行分页 |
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

**`execute`**

| 维度 | Runtime | Worker |
|---|---|---|
| `target` | `skill/draft/workspace`（按能力） | `skill/workspace` |
| `tool` | 不支持 | 支持多工具 Skill |
| `timeout_sec` | 支持 SYNC 收紧 | workspace 支持，Skill 收参但未透传 |
| 执行语义 | 默认入口；草稿/工作区独立 | 冻结快照的多工具路由 |
| 写目标 | skill/platform/draft/workspace | skill |

保留两端已有执行能力。按目标和执行方式分别描述超时语义。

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
| 参数 | `skill_key/path/offset_line/limit_lines` | `skill_key/path/offset_line/limit_lines` |
| 分页 | `next_offset_line` | `next_offset_line` |
| 实现 | `SkillArtifactCache` | skill runner |

复用行分页，补充超长行续读验证。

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
- `terminal_tasks` 成功且有 OUTPUT 时优先走 `TaskMessageOutbox`，其他终态按条件走 `TaskDelivery`。
- `FAILED` 已有明确模板：任务名 + 错误码 + 错误摘要；`COMPLETED` 用 `result.summary/text/message/answer`；`no_change` 静默正文，有交付文件仍发送。
- 当前两条投递路径的部分路由错误会通过 `flag_schedule_attention` 暂停活动计划。本期按 PRD 01 修复。

缺口：

1. `COMPLETED + blocked/needs_attention` 的推送仍是普通“已完成”模板，没有“需要你处理”的强提示。
2. 普通单产物分支可能丢失正文。多附件发件箱保留已有正文，仍需覆盖缺少说明的情况。
3. 任务中心没有对普通用户开放；用户无法在 UI 里看 `result_status`/待处理。
4. 推送失败后用户可能完全不知道；只能在下次对话主动问“我的定时任务”。

建议的企微旅程：

| 时刻 | 系统动作 | 用户看到/可做 |
|---|---|---|
| 从企微创建 Schedule | 默认 PUSH 到当前 bot 会话 | 确认卡片 |
| `no_change` | PUSH 下只静默正文 | 仍可收到交付文件 |
| `done` | 推送任务名 + 摘要；有产物发文件 | 可回复“结果文件再发我” |
| `blocked` | 推送“任务被阻塞”+ 原因 + 下一步；有附件也带正文 | 回复“查看任务”“修改定时任务” |
| `needs_attention` | 推送“需要你处理”+ 原因 + 下一步 | 回复“我的定时任务”“恢复/修改” |
| `FAILED` | 推送任务名 + 错误码 + 摘要 | 回复“为什么失败”“最近任务” |
| 推送永久失败 | 记录并跳过当次投递 | 后续继续执行并投递新结果 |

用户回复走普通聊天：Agent 用 `list_schedules`/`get_schedule`、`list_tasks`/`get_task`、`list_attachments(scope=task)`、`deliver_artifact` 和定时任务工具回答/操作。**不新增任务中心 UI**，企微会话就是普通用户的任务中心。

#### 当前缺口

1. **`record_result(blocked/needs_attention)` 不改变执行状态**：任务仍是 `COMPLETED`，只看状态会误以为成功。`result_status` 目前在 `result_json` 里，前端没有专门的 `result_status` 展示（现有前端只读 `needs_attention` 的 Schedule 状态）。
2. **模型可能不调用 `record_result`**：`AgenticOutcome` 在 scheduled 且没有显式 status 时默认 `done`；如果模型只在正文里说“缺少信息”，任务可能被记成 `done`。
3. **`record_result(needs_attention)` 不会自动把来源 Schedule 置为 `NEEDS_ATTENTION`**：目前只有准入失败/投递路由永久失效会 `flag_schedule_attention`。业务层的“需要关注”仍停留在任务结果里。

#### 建议

本次工具包重构的纯搬迁阶段**不改变上述行为**，只保证搬迁前后一致。定时任务感知增强放在本需求最后阶段（纯搬迁稳定之后）一起改：

- `UNATTENDED_CONTRACT` 和 `record_result` 描述明确要求：缺业务事实/权限/依赖时调用 `record_result(blocked)`；需要用户修配置/投递路由时调用 `record_result(needs_attention)`；
- 任务中心/Console/企微推送把 `result_status` 显示为独立事实，不只依赖正文；
- `blocked` 不暂停。`needs_attention` 给出处理建议，自动暂停须单独对齐。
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
| `read_skill_resource` | `SkillCatalogPort` | 两端均按行分页 |
| `list_tasks` / `get_task` | `TaskQueryPort` + shared DTO | 需统一 schema/返回 |
| `ask_user` | Runtime 专用 `HumanInputPort` | 维持现有注册条件 |
| `execute` | `SkillExecutionPort` + 可选 `DraftShellPort` / `WorkspaceShellPort` | 差异最大，最后做 |

### 5.2 接口选择

上表按能力列出候选依赖。优先复用已有函数、类型与导出接口，按实际调用补足宿主边界，见[后端设计](agent-tools-package.backend.design.md)第 3 节。

### 5.3 Runtime-only 工具

`write_artifact`、`append_artifact`、`create_archive`、`deliver_artifact`、`skill_draft`、定时/任务管理、记忆工具可以搬进 `muad_agent_tools/runtime/`，但仍由 Runtime 注册。具体依赖按调用点传入，宿主保留事务和外部 I/O。

### 5.4 Worker-only 工具

`record_result` 只由 Worker 注册。任务查询复用共享逻辑，查询权限和摘要范围由宿主限制。`record_result` 只写进程内 `ResultRecorder`，无外部副作用。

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
- 另有 `workspace`，没有 `draft`。Skill 接受 `timeout_sec` 但未传给执行器。
- 输入 schema 来自 `SnapshotTool.input_schema`，缺失时按自由 JSON；
- 结果和错误由 skill runner 返回，错误码统一转换。

#### 差异矩阵

| 维度 | Runtime | Worker | 能否直接统一 |
|---|---|---|---|
| `target` | `skill/draft/workspace` | `skill/workspace` | 能力差异，不能强制相同 |
| `tool` | 不支持 | 支持多工具选择 | Runtime 无 `SnapshotTool`，直接支持需要新功能 |
| `timeout_sec` | SYNC 支持（只收紧） | workspace 支持，Skill 未透传 | 分目标处理 |
| 输入 schema | 默认入口 invocation contract | `SnapshotTool.input_schema` | 语义不同 |
| 执行单元 | 默认入口 / 草稿 / workspace | 冻结 SnapshotTool | 需要 port |
| 授权 | Run 快照 + `request.skills` | `SnapshotTool` + allowlist + grants | 宿主策略不同 |
| ASYNC | TaskClient.submit_task | skill runner / operation | 需要 port |
| 结果契约 | `result_contract` / outputs / egress | skill runner 结果 | 需要 port |
| 模型上下文 | 完整 Skill 目录 | 冻结目录 | 共享只读部分 |

#### 为什么不能直接“同名同 schema”

Runtime 没有多工具 Skill 的 `SnapshotTool` 结构；Worker 没有 draft。强行同名同 schema 只有三条路：

1. 给 Runtime 补多工具 Skill（新功能：ResolvedSkill/snapshot/allowlist/result contract 都要改）；
2. 去掉 Worker 的 `tool`（会破坏多工具定时 Skill，且模型行为变化）；
3. 保留同名但 schema 按能力裁剪（本文推荐）。

#### 已确认方案：一个定义工厂 + capability 裁剪

超时按目标和执行方式描述，见[后端设计](agent-tools-package.backend.design.md)。

- **一份 dispatcher**：校验 `skill_key`、`input`、`argv`，按 target 分派；
- **一份 skill target 核心**：共享 `SkillExecutionPort`，Runtime adapter 解析默认入口并跑沙箱，Worker adapter 解析 `SnapshotTool` 并调用 skill runner；
- **schema 由 capabilities 生成**：纯搬迁时各宿主生成的 schema 必须与现状逐字一致；
- **不为差异写第二份 handler**：差异只在 port 实现和 capability 集合；
- **契约测试**：记录每个宿主当前 schema 的 golden；共享字段/语义必须一致，能力差异必须显式列出。

只暴露本次执行已授权且实际支持的能力，保留 Worker 多工具选择。

## 6. 注册与授权矩阵

| 工具组 | Runtime 注册条件 | Worker 注册条件 | 授权/过滤 |
|---|---|---|---|
| 附件读 | 总是；workspace 需 workspace | 需要 artifacts | Runtime 无额外 allowlist；Worker 只有 `read_attachment`/`view_image` 在 allowed |
| 附件写/交付 | 总是；交付需 route | 不注册 | Runtime 按 Run 上下文 |
| archive | 总是 | 不注册 | Runtime |
| skill catalog | 有生效 Skill | 有冻结 Skill | Runtime 快照；Worker allowlist |
| execute | 有 skills/workspace/draft | 有 skills 或 workspace | Runtime 快照；Worker `SKILL:execute` |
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
- 包的依赖边界已有 `tests/architecture/test_agent_tools_boundaries.py` 覆盖，新增文件沿用该测试。
- 同名工具差异只靠现有单元测试间接覆盖，没有显式差异清单；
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

单次导入数据仅供定位。重测两个宿主的冷启动与依赖变化。

### 8.2 注册和调用微基准

| 操作 | 结果 |
|---|---:|
| 1000 次 `ToolRegistry` + `register` | 0.94 ms（约 0.94 µs/条） |
| 10,000 次 `current_time` handler | 25.87 ms（约 2.59 µs/次） |

该测量不含新调用链和真实用户操作，不能据此认定新增转发的成本可忽略。

### 8.3 测试耗时

`uv run pytest tests/agent_runtime/test_time_tools.py -q --durations=10`：

- 3 passed，3.27 s；
- 最大 setup 2.30 s（测试栈/conftest），handler 均 < 0.005 s。

### 8.4 代码维度影响评估

**纯搬迁阶段可以做到行为零 diff**，前提是所有模型可见字段和副作用都由 golden 测试逐项锁定。不能只靠“代码看起来一样”。

可能的负面影响和对应门禁：

| 影响 | 为什么会发生 | 门禁 |
|---|---|---|
| import cycle | `agent-core` 反向依赖 `agent-tools`，或 shared 模块 import app | 依赖方向架构测试 + import 检查 |
| 冷启动变慢 | 新包引入抽取库/DB/FastAPI 等重依赖 | 架构测试禁止 shared 包 import IO 库；`-X importtime` 基线 |
| 每次调用变慢 | port 内新增 DB/网络/动态发现 | handler 微基准；port 只委托；禁止新 I/O |
| 内存变大 | 把实例级缓存搬到模块级，或重复加载 Skill 包 | 缓存留在 adapter/实例；RSS 基线 |
| 事务边界变化 | port 新开 session，或把 commit 移出 handler | 副作用测试断言 session/commit/事件顺序 |
| 模型可见行为变化 | 描述/schema/错误文案/注册顺序漂移 | 工具目录 golden + 行为 golden |
| 取消/超时被吞 | port 包了一层 `except` 或新建 task | 取消/超时测试；禁止吞 `CancelledError` |
| 日志/指标断链 | logger 使用模块 `__name__`，搬家后名字变了 | 保留 logger 名或同步更新看板 |
| 构建遗漏 | 新增模块未进入构建产物 | `uv sync`、Docker build、import 冒烟 |

**现行验收依据**见[后端设计的测试与性能](agent-tools-package.backend.design.md#测试与性能)。现有数据不足以判断改动后的性能。

## 9. 包结构与装配

复用 `packages/agent-tools` 现有包、端口和导出工具。保留两端的装配入口，按具体工具提取共享逻辑。结构以[后端设计](agent-tools-package.backend.design.md)第 2、3 节为准。

## 10. 迁移阶段

| 阶段 | 内容 | 主要风险 | 门禁 |
|---|---|---|---|
| 0 | 本报告 + 契约矩阵 + golden 测试设计 | 分析遗漏 | 评审通过 |
| 1 | 复用时间工具，迁移附件和 Skill 目录读取的重复实现 | 描述/schema/错误文案漂移 | 工具目录 diff 为空；行为 golden |
| 2 | Runtime-only 搬迁：artifacts/archive/drafts/schedules/memory | session/事务/事件边界 | 副作用集成测试 |
| 3 | Worker-only 搬迁：`record_result`、Worker task query | allowlist/冻结快照 | 工具目录/allowlist diff 为空 |
| 4 | 同名契约统一：`list_tasks`/`get_task`/`read_skill_resource`/`execute` | 模型可见变化 | 单独评审 + 回归 |
| 5 | 复查各阶段的调用切换与文档 | 遗留引用 | 无旧路径、重复实现或兼容分支 |
| 6 | 定时任务感知增强：`record_result` 语义、`result_status` 展示、投递失败处理 | 行为变化 | 真实定时任务验收 + 回归 |

## 11. 风险登记

| 风险 | 级别 | 证据/影响 | 处理 |
|---|---|---|---|
| 注册顺序/model_name 变化 | 高 | `ToolRegistry` 按注册顺序分配 provider 名 | golden 目录含顺序和 `model_tools()` |
| session/事务边界变化 | 高 | 多个工具直接 `session.add/commit`、advisory lock | port 只委托；副作用测试 |
| import cycle / app 依赖 | 高 | 现有工具直接 import app 服务/DB | 复用包边界测试，依赖方向单向 |
| 同名契约统一改变模型行为 | 高 | `execute`/`list_tasks` 差异明显 | Stage 4 单独评审 |
| 缓存跨租户泄漏 | 高 | Runtime `_text_cache` 是实例级；不能变成模块级 | 缓存留在 adapter/实例 |
| 错误类型/文案变化 | 中 | 工具错误是模型可见的 | 行为 golden 逐字比对 |
| 日志/指标模块名变化 | 中 | logger 用 `__name__` | 保留 logger 名或同步更新看板 |
| 冷启动/import 时间 | 低-中 | 新包导入 | importtime 基线 |
| Docker/构建遗漏 | 低-中 | 复查构建产物是否包含新增模块 | 构建冒烟 |
| 测试缺口 | 中-高 | 无跨宿主 parity/golden | Stage 0 补契约测试 |
| 导出回归 | 中 | 共用端口变更可能影响已有导出 | 复用两种导出的回归测试 |

## 12. 体验决策

正向优化与需单独对齐的行为以 [PRD 体验清单](agent-tools-package.prd.md#体验优化与单独对齐) 为准。各场景的复现与验收依据见[复核报告](agent-tools-package.review.md)。
