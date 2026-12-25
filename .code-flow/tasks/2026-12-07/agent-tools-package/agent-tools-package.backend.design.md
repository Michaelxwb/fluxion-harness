---
design_template: full
---

# Agent Tools 统一包 · 后端设计

> v0.3 · 2026-12-23 · 范围调整，待评审
>
> 后台人工交互与企微异常问答已移出本期。其余设计仍待结合[复核报告](agent-tools-package.review.md)评审。
>
> 范围承接（2026-12-23）：`read_attachment`/`view_image` 共享实现及文档抽取/归档 helper 已移交 [agent-run-effectiveness · A09](../../2026-12-23/agent-run-effectiveness/agent-run-effectiveness.prd.md)；落点仍为本文 §2 的 `packages/agent-tools/src/muad_agent_tools/shared/attachments.py` 及共享归档/路径 helper，由 A09 实施，不在本需求排期。依赖边界例外：该共享附件/归档模块可函数内延迟 import 文档解析库（`pypdf`/`python-docx`/`openpyxl`/`python-pptx`，依赖只在 `packages/agent-tools/pyproject.toml` 声明），不得顶层 import，仍不得 import app/DB/HTTP 模块；其余工具边界不变。
>
> 需求：[PRD](agent-tools-package.prd.md)
>
> 基线：[Stage 0](agent-tools-package.baseline.md)

## 1. 范围与决策

**用户功能和体验不退化是首要验收条件。** 同一问题在 Runtime、Worker 或其他入口出现时，在本需求内统一修正，共享逻辑优先在共同实现处修改。对每项优化，用回归用例复现原问题并验证预期结果，按受影响的入口核对调用方、工具契约、提示和副作用。基线比对只允许已说明并验证的预期差异，其他差异须查明并消除。

本设计覆盖：

1. 把内置工具统一到 `packages/agent-tools`（`muad_agent_tools`）；
2. 按 capability/port 保留 Runtime/Worker 差异，纯搬迁行为不变；
3. 同名工具统一：`execute` capability 裁剪、`list_tasks`/`get_task` 共享、`read_skill_resource` 分页（`read_attachment`/`view_image` 已移交 A09）；
4. 定时结果通知与投递失败处理，保留现有任务管理能力。
5. 复用既有导出工具和端口。

| 决策 | 放弃的方案 | 理由 |
|---|---|---|
| 一个 `agent-tools` 包，shared/runtime/worker 三个命名空间 | 两个宿主各留一份 | 统一维护；宿主只保留注册/授权和 port 适配 |
| 纯搬迁 + golden 门禁 | 边搬边优化 | 模型可见 schema/错误/副作用容易漂移 |
| `execute` 一个定义工厂 + capability 裁剪 | 同名两套 schema | 纯搬迁保留各宿主 schema，按真实能力分派 |
| Runtime `ask_user` 保留 | 一起删 | 聊天 Run 的人机回环仍有效（`harness-im#RULE-020`） |
| 定时任务通知走企微 push | 开放任务中心给普通用户 | 普通用户主入口是企微；不新增 UI |
| 业务结论与计划状态分开 | 由 Agent 结论直接停调 | 避免一次判断导致后续漏执行，自动暂停须单独对齐 |

## 2. 目标结构

```text
packages/agent-tools/
  pyproject.toml
  src/muad_agent_tools/
    __init__.py
    ports.py
    shared/
      attachments.py         # 由 A09 实施，不在本需求排期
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
      exports.py             # 复用现有导出工具
    worker/
      result.py              # record_result
```

依赖方向：

```text
agent-runtime ─┐
               ├──> muad-agent-tools ──> muad-agent-core / muad-contracts / muad-logging
agent-worker  ─┘
```

约束：

- 不 import `muad_agent_runtime` / `muad_agent_worker` / `muad_console_platform`；
- 不 import SQLAlchemy/FastAPI/Redis/httpx；A09 移入的共享附件/归档抽取模块是唯一例外：仅在解析函数内延迟 import `pypdf`/`python-docx`/`openpyxl`/`python-pptx`（依赖只在 `packages/agent-tools/pyproject.toml` 声明一次），禁止模块顶层 import；
- 不在模块级持有租户/用户/Run 缓存；
- port 只委托，不新开 session、不改事务边界；
- package 只返回定义；注册、授权、allowlist 仍由宿主负责。

## 3. 宿主边界与接口

Runtime 和 Worker 沿用各自的注册入口，保持注册顺序和权限判断。共享包负责重复的定义、校验、结果构造和分派。每组迁移在同一变更中切换调用方、测试和导入并删除旧实现。禁止转发旧路径、双写、兼容参数和按新旧版本分支。

| 场景 | 最小实现 |
|---|---|
| 已共享的时间工具 | 两端继续使用 `muad_agent_core.time_tools.TimeToolSet`，沿用时区、时钟与工作日历注入 |
| 已有导出能力 | 复用 `runtime/exports.py` 和 `ports.py`。只在语义相同时复用已有接口，避免向导出接口塞入不相关的能力 |
| 任务查询、附件和 Skill | 优先直接传已有函数或类型。确需隔离 HTTP、DB、文件或执行器差异时只定义当前调用所需的窄接口。查询从 Worker 已有的 `TaskQueryPort` 核对起 |
| 宿主专有工具 | 宿主保留事务、锁、授权和外部 I/O。直接注入当前依赖，不建立统一注册器、整套依赖容器或逐方法转发层 |

## 4. 工具契约

### 4.1 共享工具

| 工具 | 方案 | 行为要求 |
|---|---|---|
| `current_time` | 复用已有共享实现 | 输出格式/时区逐字保留 |
| `read_attachment` | 已移交 A09，不在本期实施 | 验收见 agent-run-effectiveness A09 |
| `view_image` | 已移交 A09，不在本期实施 | 验收见 agent-run-effectiveness A09 |
| `load_skill` | 共享 handler + `SkillCatalogPort` | 截断/描述/`manifest` 逐字保留 |
| `search_skills` | 共享 handler | 仅搜索已授权目录，统一键名、名称、描述、平台与多词匹配，保留精确命中、空查询、预算与截断提示 |
| `read_skill_resource` | 共享 handler | 复用 `offset_line/limit_lines` 与 `next_offset_line`，超长行按预算续读，逐页拼接验证无重漏、无死循环 |
| `list_tasks` / `get_task` | 共享 handler + `TaskQueryPort` | 按 `status/page/page_size` 稳定翻页，同时间戳也应无重漏。保留聊天结果和文件线索，Worker 仅返回同租户、创建者、Agent 范围内的有界摘要 |
| `execute` | 一个定义工厂 + capability | 见 §4.2 |

### 4.2 `execute`

| 目标 | Runtime | Worker |
|---|---|---|
| Skill | 默认入口，同步可收紧超时，异步拒绝显式超时 | 冻结工具支持 `tool` 选择。当前接受 `timeout_sec` 但未传给 Skill 执行器 |
| workspace | 按工作区能力注册 | 支持工作区执行和超时，单独可用时不应宣称 Skill 可用 |
| draft | 按草稿能力注册 | 不开放 |

- 说明实际生效的时限，验证未传超时的调用不变，总期限不延长。提前终止或拒绝原可提交的调用需单独对齐。
- 一个 dispatcher，校验 `skill_key`/`input`/`argv`，按 target 分派；
- `skill` target 共享 `SkillExecutionPort`；Runtime 解析默认入口，Worker 解析 `SnapshotTool`；
- schema 由 capabilities 生成，纯搬迁时各宿主生成的 schema 与各自基线一致。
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

### 4.5 查询与工具授权

- 按工具名分别校验列表与详情权限，注册表和实际允许调用的集合一致。覆盖默认、通配、单项、双项、无授权和无查询端口。禁止自动补权。
- 创建、预览及提示按定时 Worker 实际可用能力说明限制。保留聊天中的管理动作，不向后台开放新的写操作。
- 变更前检查依赖旧查询参数、返回结构、额外权限或无效配置的计划及冻结任务。若会影响执行、编辑或恢复，列出受影响用法、修订方式和验证结果，单独对齐。

## 5. 后台人工交互保持现状

[后台任务人工交互与企微异常处理](../../2026-12-12/wecom-background-task-interaction/wecom-background-task-interaction.prd.md)另行规划。Worker `ask_user` 和 Runtime `answer_task` 保留原有装配条件和实现位置。共享任务查询时保留 Runtime 的 `pending_human` 投影及 Worker 的摘要边界。

## 6. 企微-first 定时任务通知（最后阶段）

### 6.1 推送

- 从企微创建 Schedule 默认 `delivery_intent=PUSH` 到当前 bot 会话；WebChat 创建但绑定企微也 PUSH。
- 以下仅适用于 `PUSH`。`NONE` 不主动投递。`no_change` 仅静默正文，有交付文件仍发送。
- `progress` 显示当前进展。企微通知、查询与现有详情分别呈现业务结论和执行状态。
- `done`：任务名 + 摘要；有产物发文件。
- `blocked`：任务名 + “被阻塞” + 原因 + 下一步；有附件时保留正文。
- `needs_attention`：任务名 + “需要你处理” + 原因 + 下一步；有附件时正文必须保留。
- `FAILED`：任务名 + 错误码 + 摘要。
- `CANCELLED`：现有取消文案。

### 6.2 Schedule 状态

- `needs_attention` 给出处理建议。新增自动暂停须单独对齐，保留用户主动管理和计划准入规则。
- `blocked`：只推送，不暂停；
- 满足成功条件且没有显式 `record_result` 时仍默认 `done`，加 warning/指标。
- `TaskDelivery` 和 `TaskMessageOutbox` 共用业务结论文案，使用本次结果。缺少原因时不猜测，保留正常纯文件交付，避免重复通知。
- 两条路径均在目标不可用或重试耗尽时结束当次发送，记录失败，不暂停、不改投、不补发。验证连续两次失败后第三次恢复，只收到第三次结果。

### 6.3 用户主动管理任务

普通用户在企微直接说：

- “我的定时任务” → `list_schedules`/`get_schedule`
- “刚才那个任务怎么样/为什么失败” → `list_tasks`/`get_task`
- “把结果发我” → `list_attachments(scope=task)` + `deliver_artifact`
- “暂停/恢复/修改这个任务” → `pause_schedule`/`resume_schedule`/`draft_schedule_update`

保留任务中心现有 API、UI 和 Human 待处理功能。

### 6.4 规范冲突与修订

`worker/harness-worker` 的 RULE-003 要求执行与投递独立，保留此要求。其 Conventions 将 `task_delivery` 写成唯一投递状态源，与 `artifact/harness-skill` 的 OUTPUT 交付约定及 Worker 的 `terminal_tasks.py` 分支不符。

按一次结果只允许一条生效的投递路径验收。成功终态已有附件发件箱记录时跳过普通推送，其他结果按投递意图和静默规则处理。两条路径分别验证重试、去重、冻结目标及失败不影响后续执行。保留人工问题原有路径。禁止为符合旧表述增加同步记录或第二次发送。

在对应实现任务中声明 Spec Delta，按验证结果修正 Worker 的投递约定，保留稳定规则 ID。其余发现的冲突也要明确具体条款和验证依据，禁止直接降低验收要求。

## 7. 行为门禁

### 7.1 纯搬迁

复用 `tests/architecture/test_agent_tools_boundaries.py` 检查依赖边界，使用 `tests/agent_runtime/test_time_tools.py` 与 `tests/agent_worker/test_schedule_tool_policy.py` 核对装配。新增用例只覆盖现有测试缺口。

- 工具目录 golden：name/description/schema/effect/retry_safety/capabilities/order/model_name；
- handler 行为 golden：合法/非法参数矩阵、错误码/文案、ToolResult；
- 副作用集成：DB/event/artifact/交付调用序列；
- 性能：import/注册/handler/RSS/镜像/测试耗时。

### 7.2 交互和调度回归

同步检查 `tests/agent_worker/test_scheduled_v2_delivery.py` 和 `tests/agent_worker/test_task_message_outbox.py`。现有路由失败用例断言停调，实施时改为验证当次失败可查、计划继续触发、恢复后仅投递新结果。保留其他准入失败和人工暂停用例。

- 定时 Worker 仍不注册 `ask_user`，普通聊天提问和现有后台问答契约保持不变。
- 企微查询、暂停和恢复计划可用，连续投递失败不阻止后续触发。

### 7.3 性能

- 每组变更前后使用同一环境、依赖、样本与并发，分开测冷启动和预热后的调用。交替重复运行基线与候选版本，记录样本、波动范围和差异。旧版单次测量仅供定位。
- 两个宿主分别比较启动、注册、调用 P50/P95、吞吐量与峰值 RSS。对受影响的查询、技能搜索、长文本读取和投递，比对完成同一用户操作的耗时、数据库与网络调用次数、读取量和重复发送。镜像大小及测试耗时分别记录。
- 纯搬迁不得增加每请求 I/O。功能优化同时验证原有流程和新增结果。逐项判断，任何可归因的性能下降均须修复重测。差异未查清或缺少可复现数据时，不判通过。

## 8. 迁移阶段

| 阶段 | 内容 | 门禁 |
|---|---|---|
| 0 | 核对当前工具基线 | 评审通过 |
| 1 | 复用现有包和时间实现，迁移重复的共享工具 | 纯搬迁 golden 为空 |
| 2 | Runtime-only 工具搬迁 | 纯搬迁 golden 为空 |
| 3 | Worker-only 工具搬迁 + task query 共享 | 纯搬迁 golden 为空 |
| 4 | 同名契约统一：`execute`、`list_tasks/get_task`、`read_skill_resource` | 模型可见 diff 审批 |
| 5 | 复查各组切换结果 | 无旧路径、重复实现或兼容分支 |
| 6 | 企微定时任务通知/`record_result` 增强 | 真实企微 + 任务状态回归 |

## 9. 风险

| 风险 | 级别 | 处理 |
|---|---|---|
| 工具注册顺序/model_name 漂移 | 高 | golden 目录含顺序和 `model_tools()` |
| port 改变 session/事务边界 | 高 | port 只委托；副作用集成 |
| 企微推送失败用户无感 | 中 | 记录当次失败，保留后续触发和查询能力 |
| import/冷启动 | 低-中 | 包边界 + importtime 基线 |

## 10. 单独对齐

以 [PRD 的体验清单](agent-tools-package.prd.md#体验优化与单独对齐) 为准，逐项评审可能减少执行、交付或原有可用能力的变更。纯搬迁不得夹带这些变更。
