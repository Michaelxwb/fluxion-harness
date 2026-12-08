# Agent Tools 统一包重构 PRD

2026-12-07 · v0.1 · 待评审

## 背景与目标

Runtime 和 Worker 目前各自实现了一批同名内置工具（`current_time`、`ask_user`、`execute`、`load_skill`、`read_skill_resource`、`search_skills`、`read_attachment`、`view_image`、`list_tasks`、`get_task`）。部分工具 schema 和行为已经漂移，维护时要同时改两处，新增工具也没有统一的落点。

目标：把所有内置工具的定义和 handler 统一到 `packages/agent-tools`（Python 包 `muad_agent_tools`），Runtime/Worker 只保留自己的注册条件、授权、allowlist 和宿主适配；搬迁过程行为不变，同名工具最终只有一套契约和一套逻辑。

## 范围

- 全量内置工具盘点、调用链和副作用分析；
- 新建 `packages/agent-tools`，包含 `shared/`、`runtime/`、`worker/` 三类工具；
- 用 port 隔离宿主能力，package 不 import 任何 app 模块；
- 同名不同契约的工具逐个统一：**C 方案全量删除 Worker `ask_user` 和整个 Human-in-the-loop 链路**（工具、挂起、`task_human_interaction`、`answer_task`、任务中心 Human UI、相关 Spec/迁移）；`list_tasks`、`get_task` 共享契约；`read_skill_resource` 统一分页；`execute` 采用 capability 裁剪；
- 定时任务问题感知增强放在最后阶段（骨架完成后）：`record_result` 语义、`result_status` 展示、可选 Schedule `NEEDS_ATTENTION`；
- 工具目录、handler 行为、副作用和性能的 golden/基线测试；
- Runtime/Worker 的 `build_registry` 改为从 package 装配；
- 删除旧位置的重复实现，不做兼容 re-export。

已确认先做 `chat-export-and-skill-files`：先建最小 `agent-tools` 骨架，只放 `runtime/exports.py` 和导出所需 ports；导出工具直接落在新包，不做旧结构实现再搬。本重构后续再搬其余工具和做 C 删除。

## 非目标

- 不新增工具能力、不改模型可见行为（纯搬迁阶段）；
- 不把 MCP 动态目录变成内置工具；
- 不新增部署单元、第三方依赖、数据表或迁移；
- 不做兼容层、双写、旧路径 re-export；
- 不在本次做运行时工具动态插件加载；
- 不在本次改 Skill 本身的内容或授权模型；
- **不做兼容性改造**：不保留 Worker `ask_user` 别名、不保留 `HumanInputPort`/`answer_task` 的兼容入口、不保留旧表读路径；
- 定时任务感知增强放在本需求最后阶段，先完成 package 骨架和纯搬迁；不把它塞进纯搬迁 PR。

## 行为不变口径

纯搬迁和重复合并必须保持：

- 工具名、描述、`input_schema`、`effect`、`retry_safety`、`capabilities`；
- `externalizable_result`、`concurrency`、`resource_key`、`write_targets`、`write_operation_key`；
- 注册顺序和 `ToolRegistry` 分配的 `model_name`；
- 错误码、错误文案、`ToolResult` content/outcome；
- DB 写入、canonical event、RunInterrupt、artifact/文件写入、交付请求、幂等键；
- 校验顺序、拒绝时机、取消/超时传播、事务边界；
- 同一场景下 Runtime/Worker 暴露的工具集合和顺序。

任何模型可见差异都必须单独评审并记录，不能混在搬迁里。

## 同名统一

同名最终只能有一套契约和一套 handler：

| 工具 | 当前差异 | 统一方向 |
|---|---|---|
| `ask_user` | Runtime：`question/options/multi_select`；Worker：`question/input_schema` | **删除 Worker `ask_user`**：AGENTIC 只由 Schedule 触发，立即任务只有 SKILL，Worker 生产路径不注册 `ask_user`；只保留 Runtime 一套 |
| `list_tasks` | Runtime：`status/page`；Worker：`limit` | 定一套分页契约，共享 DTO |
| `get_task` | 参数相同，返回内容不同 | 共享参数和 DTO，Worker 返回可选子集 |
| `read_skill_resource` | Runtime 支持 `offset_bytes`；Worker 只能全文 | 统一分页参数，Worker 补分页 |
| `execute` | Runtime：`skill/draft/workspace`；Worker：`skill + tool` | 共享 dispatcher 和 target 语义；`tool` 是否两边都支持单独定 |

如果语义确实不同且无法统一，改名，不保留同名双契约。

### 已确认决策

- `execute`：一个定义工厂 + capability 裁剪；当前各宿主 schema 逐字不变，逻辑只有一套；
- `list_tasks` 统一为 `status/page/page_size`，`get_task` 共享参数和 DTO；
- `read_skill_resource` 统一 `offset_bytes` 分页，Worker 补分页实现；
- `read_attachment` 共享 `AttachmentResolver`，Runtime 的抽取/缓存留在 adapter/实例，不做模块级全局缓存；
- 先做 `packages/agent-tools` 骨架和 Runtime artifact/delivery port，再让导出工具落在 `runtime/`；
- 性能门禁按同机/同 CI 三次中位数，启动/注册/调用超出 5% 阻断；
- 定时任务感知增强放在最后阶段，和本需求一起改；
- 通知边界：`no_change` 不推送；`blocked` 推送但不暂停 Schedule；`needs_attention` 推送并把来源 Schedule 置 `NEEDS_ATTENTION`、暂停未来触发；没有显式 `record_result` 仍默认 `done`，只加 warning/指标。

### Worker `ask_user`：已确认 C 方案

Worker `ask_user` 是 scheduled-task-v2 的 Human-in-the-loop 加的，历史上支持“Agentic 任务提问 → WAITING_HUMAN → 任务中心回答 → 同 Execution resume”。后续产品决定定时任务不问人，立即 AGENTIC 被合同拒绝，立即 ASYNC Skill 也没有 Agentic 循环，当前无生产入口。

已确认 **C：全量删除**，包括：

- Worker `ask_user`、`_register_human`、`HumanInputPort`、`human` 参数；
- `stage_human`、`SuspensionKind.HUMAN_INPUT` 的 Worker 使用、`HUMAN_INPUT` Agentic 信封、`_wait_human`；
- `TaskHumanInteraction` 表/模型、`task_human_interaction` 相关 API、`answer_task`、`pending_human`、任务中心 Human UI、timeout/retention；
- `worker/harness-worker#RULE-010` 改为“后台任务无人值守，运行中异常用 `blocked/needs_attention` + 通知”，并更新 `wecom-run-human-input` 等过时设计口径；
- 不保留兼容别名、旧读路径或双写。

参数契约/预检覆盖缺参、类型/枚举错、未知字段；运行中的业务判断不再通过后台任务问人，而是 `record_result(blocked/needs_attention)` 结束并通知。

### 定时任务说明

定时任务是无人值守执行：当前代码不注册 `ask_user`，`UNATTENDED_CONTRACT` 明确“没人能回答”。用户通过任务中心的状态/结果/错误码、推送投递、Schedule 的 `NEEDS_ATTENTION`、任务事件和 Console 详情感知和排查。

已知缺口：`record_result(blocked/needs_attention)` 仍是 `COMPLETED` 执行状态，`result_status` 没有独立展示，`needs_attention` 不会自动把来源 Schedule 置为 `NEEDS_ATTENTION`，模型可能不调用 `record_result`。这些在最后阶段一起改，不混进纯搬迁。

### C 方案的数据处置

已确认**没有存量 `WAITING_HUMAN` / `TaskHumanInteraction` 数据**。因此不做数据回填，也不保留历史 Human 记录：

1. 新迁移直接 drop `task.task_human_interaction` 表及其索引；
2. 从 `TaskStatus` 合同、状态机、容量/调度查询、前端类型移除 `WAITING_HUMAN`；
3. 不写兼容迁移、不保留旧读路径；
4. 空库迁移测试验证 drop 后 schema parity。

### WeCom-first 后台任务旅程

普通用户不打开任务中心，主入口就是企微。后台任务的通知和排查必须走同一个企微 bot 会话：

1. **创建**：从企微创建的定时任务默认 `delivery_intent=PUSH`，目标就是当前 bot 的会话；从 WebChat 创建但用户绑定了企微身份，也默认推送到该身份。
2. **执行结果通知**：
   - `COMPLETED + no_change`：不推送，避免噪音；
   - `COMPLETED + done`：推送任务名 + 结果摘要，有产物就发文件；
   - `COMPLETED + blocked`：推送“任务被阻塞”+ 原因 + 下一步；有附件也要带正文，不能只发附件；
   - `COMPLETED + needs_attention`：推送“需要你处理”+ 原因 + 下一步；可选把来源 Schedule 置 `NEEDS_ATTENTION` 并暂停；
   - `FAILED`：推送任务名 + 错误码 + 错误摘要；
   - `CANCELLED`：按现有语义推送取消说明。
3. **用户回复**：用户在企微直接说“我的定时任务”“刚才那个任务怎么样”“把结果发我”“暂停/恢复/修改这个任务”。Agent 用现有 `list_schedules`/`get_schedule`、`list_tasks`/`get_task`、`list_attachments(scope=task)`、`deliver_artifact` 和定时任务工具处理；不要求用户打开任务中心。
4. **推送失败**：投递按既有 `TaskDelivery` 重试；永久失败把来源 Schedule 置 `NEEDS_ATTENTION`，用户下次在企微问“我的定时任务”时能查到；必要时在下一轮对话提示有待处理项。

**不新增任务中心 UI**：本次把企微会话作为普通用户的任务中心。任务中心的现有 API/UI 仍保留给有权访问的用户。

## 性能与质量约束

- 纯搬迁不能引入新的每请求 I/O、DB 查询、网络调用或动态发现；
- port 只做委托，不新开 session、不复制缓存、不改变事务边界；
- package 只依赖 workspace 基础包（`muad-agent-core` / `muad-contracts` / `muad-logging` 等），不 import SQLAlchemy、FastAPI、Redis、httpx 或 app 模块；
- 性能基线至少覆盖：服务启动/import、`build_registry`、handler P50/P95、RSS、镜像大小、测试耗时；
- 同条件前后对比，不能有可归因的回归；超出测量噪声必须先定位。

## 验收

1. **工具目录 golden**：按典型场景生成 Runtime/Worker 的工具目录，纯搬迁 diff 为空。
2. **handler 行为 golden**：合法/非法参数矩阵，错误码、文案、ToolResult 一致。
3. **副作用集成测试**：DB/event/artifact/交付调用序列一致。
4. **架构测试**：package 无 app/IO 依赖；同名工具只有一个定义工厂。
5. **性能基线**：启动、注册、调用、RSS、镜像、测试耗时。
6. **回归**：相关 unit/integration/contract 全绿；模型可见目录变化单独审批。
7. **WeCom 旅程**：定时任务失败/阻塞/需关注各推送一条可读消息；`blocked`/`needs_attention` 有附件时正文不能丢；用户能在企微直接查询和操作任务，不依赖任务中心 UI。

## 迁移阶段

| 阶段 | 内容 | 门禁 |
|---|---|---|
| 0 | 只读盘点、契约/调用链/测试/性能基线 | 基线报告评审通过 |
| 1 | 搬迁共享工具：`current_time`、`read_attachment`/`view_image`、Skill 目录读取 | 纯搬迁 diff 为空 |
| 2 | 搬迁 Runtime-only：artifact/archive/draft/schedule/memory | 纯搬迁 diff 为空 |
| 3 | 搬迁 Worker-only：`record_result`、Worker task query | 纯搬迁 diff 为空 |
| 4 | 同名契约统一：删除 Worker `ask_user`；`list_tasks`/`get_task`/`read_skill_resource`/`execute` | 模型可见 diff 单独审批 + 回归 |
| 5 | 删除旧实现、更新文档、清理导入 | 无旧路径引用、全量回归 |
| 6 | 定时任务感知增强：`record_result` 语义、`result_status` 展示、可选 Schedule `NEEDS_ATTENTION` | 真实定时任务验收 + 回归 |

## 已知风险

- `ask_user`、`list_tasks`、`execute`、`read_skill_resource`、`get_task` 的统一会改变模型可见行为，必须单独评审；
- 工具注册顺序或 `model_name` 变化会影响模型/审计/恢复，必须 golden 锁定；
- port 化可能改变 session/事务边界，必须集成副作用测试；
- 旧测试可能只覆盖单宿主，缺少跨宿主契约测试；
- 日志/指标模块名变化可能影响看板，需要保留或同步更新。

## Existing Spec Constraints

| 规范 | 约束 |
|---|---|
| `arch/harness-arch#RULE-001` | `packages/*` 不依赖 app 模块；跨部署单元只走 HTTP 契约 |
| `artifact/harness-skill#RULE-010` | `read_attachment`/`view_image` 由共享工具实现 |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 工具与材料随 Run/Task 冻结；配置变化只影响后续执行 |
| `artifact/harness-skill#RULE-009` | `execute(target=...)` 是唯一执行入口，不存在隐藏别名 |
| `test/harness-test#RULE-test-001` | 关键流程要有真实边界集成/契约测试，不能只靠 mock |
