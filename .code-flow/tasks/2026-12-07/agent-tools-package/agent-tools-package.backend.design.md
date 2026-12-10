---
design_template: full
---

# Agent Tools 统一包与后台任务 Human 移除 · 后端设计

> v0.1 · 2026-12-07 · 待评审
>
> **状态**：设计骨架。C 的逐文件删除 manifest 尚未完成；任务拆分前必须先补齐，不能直接把本文当实现清单。
>
> 需求：[PRD](agent-tools-package.prd.md)
>
> 基线：[Stage 0](agent-tools-package.baseline.md) · [删除影响](agent-tools-package.deletion-impact.md)

## 1. 范围与决策

本设计覆盖：

1. 把内置工具统一到 `packages/agent-tools`（`muad_agent_tools`）；
2. 按 capability/port 保留 Runtime/Worker 差异，纯搬迁行为不变；
3. 同名工具统一：`execute` capability 裁剪、`list_tasks`/`get_task` 共享、`read_skill_resource` 分页、`read_attachment` 共享 resolver；
4. **C 方案全量删除 Worker `ask_user` 和后台 Human-in-the-loop**：工具、挂起、表、API、任务中心 Human UI、状态机、Spec；
5. 定时任务感知增强（最后阶段）：`record_result` 语义、企微推送模板、`needs_attention` 暂停 Schedule；
6. 先做 `chat-export-and-skill-files` 的最小垂直切片：只建 `runtime/exports.py` 和导出 ports；其余工具和 C 删除后续再做。

已确认没有存量 `WAITING_HUMAN`/`TaskHumanInteraction` 数据，C 的迁移直接 drop 表，不做回填、不保留旧读路径。

| 决策 | 放弃的方案 | 理由 |
|---|---|---|
| 一个 `agent-tools` 包，shared/runtime/worker 三个命名空间 | 两个宿主各留一份 | 统一维护；宿主只保留注册/授权和 port 适配 |
| 纯搬迁 + golden 门禁 | 边搬边优化 | 模型可见 schema/错误/副作用容易漂移 |
| `execute` 一个定义工厂 + capability 裁剪 | 同名两套 schema | 当前各宿主 schema 不变，逻辑一套 |
| 删除 Worker `ask_user` 和整个 Human 链路 | 保留不可达工具 | 无生产入口；C 已确认，无存量数据 |
| Runtime `ask_user` 保留 | 一起删 | 聊天 Run 的人机回环仍有效（`harness-im#RULE-020`） |
| 定时任务通知走企微 push | 开放任务中心给普通用户 | 普通用户主入口是企微；不新增 UI |
| `needs_attention` 暂停 Schedule | 所有异常都暂停 | 只有需要用户修配置时才停；`blocked` 可能下次自愈 |

## 2. 目标结构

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
      execute.py
    runtime/
      attachments_extra.py   # read_workspace_file/search/list/write/append/deliver
      archive.py
      drafts.py
      schedules.py
      memory.py
      human.py               # Runtime ask_user
      exports.py             # 首个垂直切片：执行记录/Skill 包导出
    worker/
      result.py              # record_result
    assemble.py
```

依赖方向：

```text
agent-runtime ─┐
               ├──> muad-agent-tools ──> muad-agent-core / muad-contracts / muad-logging
agent-worker  ─┘
```

约束：

- 不 import `muad_agent_runtime` / `muad_agent_worker` / `muad_console_platform`；
- 不 import SQLAlchemy/FastAPI/Redis/httpx/抽取库；
- 不在模块级持有租户/用户/Run 缓存；
- port 只委托，不新开 session、不改事务边界；
- package 只返回定义；注册、授权、allowlist 仍由宿主负责。

## 3. Port 设计

按领域合并，不按方法拆：

| Port | 能力 | Runtime adapter | Worker adapter |
|---|---|---|---|
| `ClockPort` | now + IANA zone | 系统时钟 + Run 冻结时区 | Worker 冻结时区 |
| `AttachmentPort` | resolve/read/extract text | Artifact DB + NFS + 抽取库 | TaskArtifactService + NFS + `read_text_segment` |
| `SkillCatalogPort` | list/instructions/resource/search | `ResolvedSkill` + `SkillArtifactCache` | `SnapshotSkill` + skill runner |
| `SkillExecutionPort` | execute default entrypoint / snapshot tool | 沙箱 + 结果契约 + outputs | `AgenticSkillTools` + ASYNC 子 Task |
| `TaskQueryPort` | list/get task | `WorkerTaskClient` | `DbTaskQuery` |
| `ArtifactReadPort` | load metadata/bytes | Artifact DB + NFS | 不需要（Worker 只读） |
| `ArtifactWritePort` | save/append | `OutputArtifactWriter` | 不需要 |
| `DeliveryPort` | send/publish artifact | `AttachmentToolSet` 交付路径 | 不需要 |
| `DraftPort` | create/read/write/review/submit/import | `ConsoleSkillDraftClient` | 不需要 |
| `SchedulePort` | draft/list/get/pause/resume/cancel/delete/promote | `WorkerTaskClient` + Draft 事件 | 不需要 |
| `MemoryPort` | recall/forget/propose | Memory service | 不需要 |
| `ResultRecorderPort` | record status | 不需要 | `ResultRecorder` |

`shared` 工具只依赖 shared ports；`runtime` 工具依赖 runtime ports；`worker` 工具依赖 worker ports。宿主负责构造并注入。

## 4. 工具契约

### 4.1 共享工具

| 工具 | 方案 | 行为要求 |
|---|---|---|
| `current_time` | 纯共享 | 输出格式/时区逐字保留 |
| `read_attachment` | 共享 handler + `AttachmentPort` | 校验、分页、错误文案、图片重定向逐字保留；Runtime 的文本缓存留在 adapter/实例 |
| `view_image` | 共享 handler | 输出图片消息，描述逐字保留 |
| `load_skill` | 共享 handler + `SkillCatalogPort` | 截断/描述/`manifest` 逐字保留 |
| `search_skills` | 共享 handler | 空查询、预算、截断字段逐字保留 |
| `read_skill_resource` | 共享 handler | 统一 `offset_bytes`；Worker 补分页；错误文案保留 |
| `list_tasks` / `get_task` | 共享 handler + `TaskQueryPort` | 统一 `status/page/page_size`；共享 DTO；Worker 返回可选子集 |
| `execute` | 一个定义工厂 + capability | 见 §4.2 |

### 4.2 `execute`

```python
ExecuteCapabilities(
    targets={"skill", "draft", "workspace"},  # Runtime
    tool_selection=False,
    timeout_sec=True,
)
ExecuteCapabilities(
    targets={"skill"},                        # Worker
    tool_selection=True,
    timeout_sec=False,
)
```

- 一个 dispatcher，校验 `skill_key`/`input`/`argv`，按 target 分派；
- `skill` target 共享 `SkillExecutionPort`；Runtime 解析默认入口，Worker 解析 `SnapshotTool`；
- schema 由 capabilities 生成，当前各宿主生成的 schema 必须逐字一致；
- `tool` 仅 Worker 可见；`timeout_sec` 仅 Runtime 可见；
- 不新增 Runtime 多工具能力；不删 Worker `tool`。

### 4.3 Runtime-only

- `read_workspace_file`、`search_attachment`、`list_attachments`、`write_artifact`、`append_artifact`、`deliver_artifact`；
- `create_archive`；
- `skill_draft`；
- 定时/任务管理；
- `recall`/`forget`/`remember`；
- Runtime `ask_user`。

这些搬进 `runtime/`，但只由 Runtime 注册；port 适配现有服务，行为不变。

### 4.4 Worker-only

- `record_result` 放 `worker/result.py`，只由 Worker 注册；
- Worker 的 task query 使用共享 `TaskQueryPort`，不再是独立工具实现。

## 5. C：删除 Worker Human-in-the-loop

### 5.1 删除范围

- Worker `ask_user`、`_register_human`、`ASK_USER_*`、`HumanInputPort`、`human` 参数；
- `stage_human`、Worker `SuspensionKind.HUMAN_INPUT` 使用、`HUMAN_INPUT` Agentic 信封、`_wait_human`；
- `TaskHumanInteraction` 模型/表/API、`answer_task`、`get_task.pending_human`、任务中心 Human UI、timeout/retention；
- `TaskStatus.WAITING_HUMAN`、`TaskEventType.WAITING_HUMAN`、`HUMAN` 实体事件、`HUMAN_QUESTION` 投递类型、`human:{id}` 投递键；
- 相关测试、前端类型、i18n、Spec/设计口径。

保留：

- Runtime 聊天 Run 的 `ask_user`（`runtime/human.py`）；
- Kernel `SuspensionRequest`/`SuspensionKind.TOOL_OPERATION`；
- 任务中心 `NEEDS_ATTENTION`；
- 历史已完成执行/审计事实（无存量 Human 数据，直接 drop 表）。

### 5.2 迁移

新增 revision（`0067_drop_task_human_interaction`）：

1. drop `task.task_human_interaction` 表及索引；
2. 不删除 `task.task_execution` 行；没有 `WAITING_HUMAN` 数据，无需回填；
3. 迁移测试用空库验证 drop 后 schema parity；
4. 不保留旧表读路径/兼容视图。

`TaskStatus` 合同移除 `WAITING_HUMAN`；所有状态集合、容量、调度、取消、保留、事件投影同步移除。

### 5.3 API/UI

- 删除 Worker `/internal/human-interactions/*` 和 `human_interactions.py`；
- 删除 Runtime `answer_task`、`get_task.pending_human`；
- 删除任务中心 pending Human 分支/组件/类型/i18n，保留 `NEEDS_ATTENTION`；
- `build_human_question_message`、`HUMAN_QUESTION` delivery、human timeout/retention 删除；
- 其他 surface 不再挂载 Human 待处理。

### 5.4 Spec

- `worker/harness-worker#RULE-010` 改为：
  - 后台任务无人值守；
  - 运行中异常用 `record_result(blocked/needs_attention)` 结束；
  - 不创建 Human interaction；不要求 `answer_task`；
  - 参数问题仍由 invocation_contract preflight 拦截。
- `wecom-run-human-input` 设计标注废弃/更新；
- `im/harness-im` 任务中心 Human 约定移除，保留 `NEEDS_ATTENTION`；
- `test/harness-test`/`e2e` 相关场景更新。

## 6. 企微-first 定时任务通知（最后阶段）

### 6.1 推送

- 从企微创建 Schedule 默认 `delivery_intent=PUSH` 到当前 bot 会话；WebChat 创建但绑定企微也 PUSH。
- `no_change` 不推送。
- `done`：任务名 + 摘要；有产物发文件。
- `blocked`：任务名 + “被阻塞” + 原因 + 下一步；有附件时 `DeliveryMessage(type="message", text=..., attachments=[...])`，不能只发附件。
- `needs_attention`：任务名 + “需要你处理” + 原因 + 下一步；有附件时正文必须保留。
- `FAILED`：任务名 + 错误码 + 摘要。
- `CANCELLED`：现有取消文案。

### 6.2 Schedule 状态

- `needs_attention`：同步 `flag_schedule_attention`，置 `NEEDS_ATTENTION`、停未来触发；
- `blocked`：只推送，不暂停；
- 没有显式 `record_result`：仍默认 `done`，加 warning/指标。

### 6.3 用户回复

普通用户在企微直接说：

- “我的定时任务” → `list_schedules`/`get_schedule`
- “刚才那个任务怎么样/为什么失败” → `list_tasks`/`get_task`
- “把结果发我” → `list_attachments(scope=task)` + `deliver_artifact`
- “暂停/恢复/修改这个任务” → `pause_schedule`/`resume_schedule`/`draft_schedule_update`

不新增任务中心 UI；任务中心 API/UI 继续留给有权限的用户，但移除 Human 待处理。

## 7. 行为门禁

### 7.1 纯搬迁

- 工具目录 golden：name/description/schema/effect/retry_safety/capabilities/order/model_name；
- handler 行为 golden：合法/非法参数矩阵、错误码/文案、ToolResult；
- 副作用集成：DB/event/artifact/交付调用序列；
- 性能：import/注册/handler/RSS/镜像/测试耗时。

### 7.2 C 删除

- 工具目录 diff 只允许删除 Worker `ask_user`、Runtime `answer_task`；
- 断言 scheduled/worker registry 不含 `ask_user`；
- 断言 `WAITING_HUMAN` 不再出现在状态机/容量/调度/API/UI；
- 迁移测试：drop 表后 schema parity；无 `task_human_interaction`；
- 真实后台任务：失败/blocked/needs_attention 推送；用户企微查询/操作；
- Spec 机检：`worker#RULE-010` 新口径。

### 7.3 性能

沿用 Stage 0 基线：同机/同 CI 三次中位数，启动/注册/调用超出 5% 阻断；测试耗时单独看。

## 8. 迁移阶段

| 阶段 | 内容 | 门禁 |
|---|---|---|
| 0 | 本文 + 逐文件删除清单 | 评审通过 |
| 1 | `agent-tools` 包骨架 + shared tools 搬迁 | 纯搬迁 golden 为空 |
| 2 | Runtime-only 工具搬迁 | 纯搬迁 golden 为空 |
| 3 | Worker-only 工具搬迁 + task query 共享 | 纯搬迁 golden 为空 |
| 4 | C 删除：Worker Human 链路、表/API/UI/状态机/Spec | 迁移 + registry + UI 回归 |
| 5 | 同名契约统一：`execute`、`list_tasks/get_task`、`read_skill_resource` | 模型可见 diff 审批 |
| 6 | 企微定时任务通知/`record_result` 增强 | 真实企微 + 任务状态回归 |

## 9. 风险

| 风险 | 级别 | 处理 |
|---|---|---|
| C 删除跨 Runtime/Worker/Console/前端/Spec | 高 | 逐文件清单、迁移测试、全量回归 |
| `TaskStatus.WAITING_HUMAN` 移除遗漏 | 高 | grep/contract 测试、状态机/容量/调度/前端类型 |
| 工具注册顺序/model_name 漂移 | 高 | golden 目录含顺序和 `model_tools()` |
| port 改变 session/事务边界 | 高 | port 只委托；副作用集成 |
| 企微推送失败用户无感 | 中 | Delivery 重试 + Schedule NEEDS_ATTENTION + 下次查询 |
| 删表后历史/审计缺口 | 低 | 已确认无数据；执行/审计行保留 |
| import/冷启动 | 低-中 | 包边界 + importtime 基线 |

## 10. 待确认

1. `current_time`/`load_skill`/`search_skills`/`view_image` 描述和返回格式逐字保留；
2. C 的逐文件删除清单评审后，进入任务拆分；
3. 企微模板的最终文案（可由 i18n/消息目录维护）。
