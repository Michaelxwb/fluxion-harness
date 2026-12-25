# Agent Tools 统一包重构 PRD

2026-12-23 · v0.3 · 范围调整，待评审

> **范围承接说明（2026-12-23）**：附件读取工具（`read_attachment`、`view_image`，含图片误读引导）及共享抽取实现（文档抽取、归档/成员路径 helper、常量与按实例缓存）的统一已由 [agent-run-effectiveness · A09](../../2026-12-23/agent-run-effectiveness/agent-run-effectiveness.prd.md) 承接，实现落点为 `packages/agent-tools/src/muad_agent_tools/shared/attachments.py` 及同目录迁入的归档/路径 helper。**依赖边界例外**：A09 迁入的共享附件/归档模块可在解析函数内延迟 import 文档解析库（`pypdf`/`python-docx`/`openpyxl`/`python-pptx`，依赖只在 `packages/agent-tools/pyproject.toml` 声明一次），仍不得 import SQLAlchemy/FastAPI/Redis/httpx 或任何 app 模块，也不得在模块顶层 import 解析库；其余工具仍只依赖 workspace 基础包。本文其余工具迁移、同名契约统一与定时任务增强范围不变，实施与任务拆解时不再重复纳入附件读取工具。

## 第一原则

**用户功能和体验不退化。** 用户已有的正常操作、存量任务和执行结果应持续可用。对本期范围内已确认的功能缺陷或体验问题，在本需求内统一优化所有受影响的入口。若下文的行为保持要求与已确认的优化冲突，以本原则为准。

纯搬迁按现有行为验收。功能优化按用户场景验收，明确原问题、预期改善和受影响范围，验证问题已解决，其他正常流程、权限边界和性能不受损。

### 设计与变更约束

- 以满足需求的最简设计为准。复用已有共享实现，仅在消除真实重复或隔离宿主依赖时新增抽象。避免为目录整齐而扩大改动范围。
- 每次变更只保留一套有效契约，同步更新直接调用方、提示、测试与导入并删除被替代的实现。禁止旧名转发、双参数解析、双写和过渡适配。保留用户正常能力不要求保留错误实现。
- 变更前核对存量计划、执行中任务和冻结快照。若无法安全切换，先单独对齐受影响场景和切换方式，不改写冻结事实，不添加兼容分支。
- 纯搬迁和功能优化都必须保证性能不降。任何可归因的回归均阻断验收。
- 现行规范若与验证过的最优方案冲突，记录冲突条款、依据和替代规则。通过任务的 Spec Delta 修订，按已验证实现更新规范，不为迁就旧表述增加代码。

### 体验优化与单独对齐

明确改善体验的部分纳入本期，覆盖所有受影响的入口。可能让用户少收到结果、少执行任务、失去原有用法的部分，须单独说明影响和方案并确认。两者可以拆开时，先做正向优化。无法拆开时，暂缓有风险的变更，不扩大授权。编号对应[体验复核的场景与验收证据](agent-tools-package.review.md#用户体验影响清单)。

| 场景 | 本期确定做 | 需要单独对齐的变化 |
|---|---|---|
| 01 投递失败 | 正文、附件投递失败均只跳过当次，保留记录，下次正常执行并尝试投递新结果，不补发旧结果，不改投其他会话 | 无，已确认 |
| 02 受阻却显示完成 | 企微通知、查询和现有详情区分执行状态和业务结论，避免误报完成 | 无 |
| 03 需要用户处理 | 按投递设置告知原因和下一步，保留用户主动暂停、修改和恢复 | 仅凭业务结论自动停掉后续执行 |
| 04 有文件却没原因 | 异常说明与交付文件一起送达，避免漏发、重复发送，保留正常纯文件交付 | 无 |
| 05 无变化 | 保留现有静默范围，按原投递设置交付文件 | 取消原本会发送的文件 |
| 06 任务查询 | 两端支持状态筛选和稳定翻页，保留聊天结果、文件线索和后台摘要权限边界 | 若替换参数或返回结构会使已有调用、冻结任务失效 |
| 07 查询授权 | 列表与详情按授权分别控制，明确提示缺少的权限 | 依赖额外查询能力的存量计划如何修订，禁止自动补权 |
| 08 能力不可用 | 创建、预览时指出后台用不了的工具，提示与实际可用能力一致 | 若新校验会阻止已有计划执行、编辑或恢复 |
| 09 技能搜索 | 在授权范围内统一名称、描述、平台和多词搜索，保留精确命中和结果预算 | 无 |
| 10 执行时限 | 说明各执行方式实际生效的时限，保留现有总期限 | 让原本可完成的任务提前中止，或拒绝原可提交的调用 |
| 11 图片与长文本 | 图片误读时引导查看（附件读图部分已由 A09 承接，不在本期），超长行可完整续读，保留权限校验及行游标 | 无 |

## 背景与目标

Runtime 和 Worker 分别实现了执行、Skill 读取、附件和任务查询等工具。部分同名工具的参数和行为已经漂移，维护时需要同时改两处。

目标是在 `packages/agent-tools` 统一本期工具的定义和 handler。宿主保留注册条件、授权、allowlist 和适配，搬迁阶段行为不变。

## 范围

- 全量内置工具盘点、调用链和副作用分析；
- 复用已有包骨架、导出工具和端口，按 shared、runtime、worker 组织工具。
- 用 port 隔离宿主能力，package 不 import 任何 app 模块；
- 统一任务查询契约，复用 Skill 资源分页，按能力裁剪 `execute`。
- 定时任务问题感知增强放在最后阶段：业务结论展示、异常说明与投递失败处理；
- 工具目录、handler 行为、副作用和性能的 golden/基线测试；
- Runtime/Worker 的 `build_registry` 改为从 package 装配；
- 删除旧位置的重复实现，不做兼容 re-export。

## 非目标

- 不新增工具能力、不改模型可见行为（纯搬迁阶段）；
- 不把 MCP 动态目录变成内置工具；
- 不新增部署单元、数据表或迁移；除 A09 移入的共享附件/归档抽取模块所需的文档解析库（在共享包 `pyproject.toml` 显式声明、函数内延迟 import）外，不新增第三方依赖；
- 不做兼容层、双写、旧路径 re-export；
- 不在本次做运行时工具动态插件加载；
- 不在本次改 Skill 本身的内容或授权模型；
- 后台 Human 链路和企微异常交互合并为独立需求[后台任务人工交互与企微异常处理](../../2026-12-12/wecom-background-task-interaction/wecom-background-task-interaction.prd.md)，后续统一评估。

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

本期纳入统一的同名工具各有一套契约和一套 handler。

| 工具 | 当前差异 | 统一方向 |
|---|---|---|
| `list_tasks` | Runtime：`status/page`；Worker：`limit` | 定一套分页契约，共享 DTO |
| `get_task` | 参数相同，返回内容不同 | 共享参数和 DTO，Worker 返回可选子集 |
| `read_skill_resource` | 两端均支持按行读取 | 复用行分页，验证超长行续读 |
| `execute` | Runtime：`skill/draft/workspace`；Worker 支持 `skill/workspace` 和多工具 Skill | 按目标和执行方式描述能力，保留 Worker 的 `tool` |

调整工具名、参数或返回值前，核对调用方与冻结任务。涉及原有用法失效时单独对齐。

### 已确认决策

- `execute`：一个定义工厂 + capability 裁剪；纯搬迁阶段各宿主 schema 逐字不变，逻辑只有一套；
- `list_tasks` 统一为 `status/page/page_size`，`get_task` 共享参数和 DTO；
- `read_skill_resource` 保留 `offset_line/limit_lines` 和 `next_offset_line`。
- ~~`read_attachment` 共享 `AttachmentResolver`，Runtime 的抽取/缓存留在 adapter/实例，不做模块级全局缓存~~（已由 A09 承接，不在本期实施）；
- 定时任务感知增强放在最后阶段，和本需求一起改；
- `blocked` 不暂停计划。成功条件满足且没有显式 `record_result` 时保留默认 `done`，增加告警日志和指标。

### 保留现有交互和任务管理

本期不迁移、不删除后台问答链路。Worker `ask_user`、Runtime `answer_task`、`get_task.pending_human`、等待与续接、接口、任务中心和数据保持现状。保留聊天提问、参数预检和草稿确认。用户仍可在企微查询、创建、修改、暂停、恢复、取消和删除定时任务。

### 定时任务说明

定时任务是无人值守执行：当前代码不注册 `ask_user`，`UNATTENDED_CONTRACT` 明确“没人能回答”。用户通过任务中心的状态/结果/错误码、推送投递、Schedule 的 `NEEDS_ATTENTION`、任务事件和 Console 详情感知和排查。

已知缺口：`record_result(blocked/needs_attention)` 仍是 `COMPLETED` 执行状态，`result_status` 没有独立展示。最后阶段修复展示。业务结论、计划准入和投递失败分别处理，现有准入规则保持不变。

### WeCom-first 后台任务旅程

普通用户不打开任务中心，主入口就是企微。后台任务的通知和排查必须走同一个企微 bot 会话：

1. **创建**：从企微创建的定时任务默认 `delivery_intent=PUSH`，目标就是当前 bot 的会话；从 WebChat 创建但用户绑定了企微身份，也默认推送到该身份。
2. **执行结果通知**仅适用于 `delivery_intent=PUSH`。`NONE` 不主动投递正文或文件，单次结论不改变后续投递设置。
   - `COMPLETED + no_change`：静默正文，有交付文件仍发送。
   - `COMPLETED + progress` 显示“有进展”和当前进度。
   - `COMPLETED + done`：推送任务名 + 结果摘要，有产物就发文件；
   - `COMPLETED + blocked`：推送“任务被阻塞”+ 原因 + 下一步；有附件也要带正文，不能只发附件；
   - `COMPLETED + needs_attention`：推送“需要你处理”+ 原因 + 下一步。本期不默认新增自动暂停。
   - `FAILED`：推送任务名 + 错误码 + 错误摘要；
   - `CANCELLED`：按现有语义推送取消说明。
3. **用户回复**：用户在企微直接说“我的定时任务”“刚才那个任务怎么样”“把结果发我”“暂停/恢复/修改这个任务”。Agent 用现有 `list_schedules`/`get_schedule`、`list_tasks`/`get_task`、`list_attachments(scope=task)`、`deliver_artifact` 和定时任务工具处理；不要求用户打开任务中心。
4. **推送失败**。当次投递重试耗尽或目标不可用时记录失败并跳过，不暂停计划，不改变执行结论。下次正常执行，对新结果按原配置重新尝试投递。

**不新增任务中心 UI**：本次把企微会话作为普通用户的任务中心。任务中心的现有 API/UI 仍保留给有权访问的用户。

## 性能与质量约束

- 纯搬迁不能引入新的每请求 I/O、DB 查询、网络调用或动态发现；
- port 只做委托，不新开 session、不复制缓存、不改变事务边界；
- package 只依赖 workspace 基础包（`muad-agent-core` / `muad-contracts` / `muad-logging` 等），不 import SQLAlchemy、FastAPI、Redis、httpx 或 app 模块；唯一例外是 A09 迁入的共享附件/归档抽取模块，可函数内延迟导入文档解析库（`pypdf`/`python-docx`/`openpyxl`/`python-pptx`），依赖只在共享包声明一次，禁止顶层 import；
- 性能基线至少覆盖：服务启动/import、`build_registry`、handler P50/P95、RSS、镜像大小、测试耗时；
- 用相同环境、数据和负载交替重复测量变更前后版本，逐项检查两端及受影响的用户流程。出现变慢或资源消耗增长时定位并复测，无法区分波动与回归时不判通过。

## 验收

1. **工具目录 golden**：按典型场景生成 Runtime/Worker 的工具目录，纯搬迁 diff 为空。
2. **handler 行为 golden**：合法/非法参数矩阵，错误码、文案、ToolResult 一致。
3. **副作用集成测试**：DB/event/artifact/交付调用序列一致。
4. **架构测试**。package 无 app/IO 依赖，本期统一的同名工具各有一个定义工厂。
5. **性能基线**：启动、注册、调用、RSS、镜像、测试耗时。
6. **回归**：相关 unit/integration/contract 全绿；模型可见目录变化单独审批。
7. **WeCom 旅程**：定时任务失败/阻塞/需关注各推送一条可读消息；`blocked`/`needs_attention` 有附件时正文不能丢；用户能在企微直接查询和操作任务，不依赖任务中心 UI。
8. **体验回归**按 01–11 逐项验证正向变化和原有可用场景。未确认的减损不纳入预期差异。

## 迁移阶段

| 阶段 | 内容 | 门禁 |
|---|---|---|
| 0 | 只读盘点、契约/调用链/测试/性能基线 | 基线报告评审通过 |
| 1 | 复用已有时间工具，合并 Skill 目录读取的重复实现（附件读图已由 A09 承接，不在本期） | 纯搬迁 diff 为空 |
| 2 | 搬迁 Runtime-only：artifact/archive/draft/schedule/memory | 纯搬迁 diff 为空 |
| 3 | 搬迁 Worker-only：`record_result`、Worker task query | 纯搬迁 diff 为空 |
| 4 | 同名契约统一：`list_tasks`/`get_task`/`read_skill_resource`/`execute` | 模型可见 diff 单独审批 + 回归 |
| 5 | 核对各阶段切换结果和文档 | 无重复实现、旧路径引用或兼容分支 |
| 6 | 定时任务感知增强：业务结论展示、异常说明与投递失败处理 | 真实定时任务验收 + 回归 |

## 已知风险

- 任务查询、执行和资源读取契约的变化必须单独评审。
- 工具注册顺序或 `model_name` 变化会影响模型/审计/恢复，必须 golden 锁定；
- port 化可能改变 session/事务边界，必须集成副作用测试；
- 旧测试可能只覆盖单宿主，缺少跨宿主契约测试；
- 日志/指标模块名变化可能影响看板，需要保留或同步更新。

## Existing Spec Constraints

| 规范 | 约束 |
|---|---|
| `arch/harness-arch#RULE-001` | `packages/*` 不依赖 app 模块；跨部署单元只走 HTTP 契约 |
| `artifact/harness-skill#RULE-010` | `read_attachment`/`view_image` 由共享工具实现（由 A09 承接验收） |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 工具与材料随 Run/Task 冻结；配置变化只影响后续执行 |
| `artifact/harness-skill#RULE-009` | `execute(target=...)` 是唯一执行入口，不存在隐藏别名 |
| `worker/harness-worker#RULE-003` | 执行与投递分离，目标冻结。关联的唯一状态源表述与附件交付冲突，按后端设计 §6.4 修订 |
| `worker/harness-worker#RULE-006` | 投递失败不触发停调，保留独立的执行准入校验 |
| `test/harness-test#RULE-test-001` | 关键流程要有真实边界集成/契约测试，不能只靠 mock |
