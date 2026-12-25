---
design_template: full
---

# Agent Tools 统一包 · 后端设计

## 1. 文档控制

v0.6 · 2026-12-25 · 待评审。Runtime、Worker 维护者负责实现与跨端契约，任务中心维护者负责读模型，测试负责人负责真实边界验收。本版以[数据库访问实测](agent-tools-package.review.md#数据库访问实测)修正查询及投递设计。

[PRD](agent-tools-package.prd.md) · [源码与复现实验](agent-tools-package.review.md#本轮复核) · [前端设计](agent-tools-package.frontend.design.md) · [人工场景](agent-tools-package.scenarios.md) · [任务拆解](agent-tools-package.md)

## 2. 需求分析

### 2.1 需求概述

用户在聊天中可以查自己的任务与交付结果。智能计划在有权且需要时能按状态翻页读取当前 Agent 范围的任务摘要。两端都应能找到获授权的技能。保留现有正常功能，降低数据库 I/O，保证性能不降。纯搬迁和改变可见行为的修正分别验证。

### 2.2 痛点与价值

同名工具有的已共享，有的还各自声明。现在最容易出错的是宿主给共享实现传错能力、登记后策略看不到工具，以及执行恢复后丢失业务结论。用真实装配、持久化和用户入口验收，避免只比目录。

### 2.3 功能方案

| 功能 | 体验编号 | 交付边界及字段约束 |
|---|---|---|
| FEAT-01 工具收拢 | 全部的共同约束 | 迁移 §3.3 列出的定义及可复用处理器。保留名称、调用身份、注册顺序、失败及副作用 |
| FEAT-02 查询与授权 | 06、07 | 同一分页输入、结果核心和确定排序。分别判定两项权限，修正已注册产物查询的策略遗漏 |
| FEAT-03 能力对齐 | 08、10 | 定时可选项与执行端一致。按快照区分读和执行，说明超时的生效位置 |
| FEAT-04 技能读取 | 09、11 | 授权内统一多词检索及目录预算，超长行按 UTF-8 字节限额续读 |
| FEAT-05 定时业务结论 | 02、03 | 同一执行已记结论跨等待恢复。沿用可空 `result_status` 与 `delivery_summary` |
| FEAT-06 当次投递 | 01、04、05 | 同一投递身份保留异常说明、交付件和回执。发送失败隔离于触发准入 |

### 2.4 范围与边界

不新建包、宿主、存储、通用注册器或投递队列。不重做共享附件、时间、导出、常规资源分页、Console 管理页、动态 MCP、后台 Human 交互或通用提示改版。后两项分别见[后台人工交互](../../2026-12-12/wecom-background-task-interaction/wecom-background-task-interaction.prd.md)及[调度快照与工具提示](../../2026-12-25/schedule-snapshot-schema-and-tool-prompts/schedule-snapshot-schema-and-tool-prompts.prd.md)。保留聊天提问、管理、人工确认、后台待处理和回复能力。

### 2.5 验收条件

纯搬迁按 §3.7 比对逐宿主零差异。体验修正按 §6 逐项验收，只允许事先说明的差异。同负载下单位业务的数据库 I/O 必须下降，各关键流程性能不得退化。真实操作见[人工场景](agent-tools-package.scenarios.md)，内部拒绝、崩溃窗口和竞态走自动化。

| 环境假设 | 验证及缺失处理 |
|---|---|
| 当前版本真实构建，隔离 PostgreSQL、Redis、HTTP 服务及产物存储 | 测试负责人确认非开发共享库和无抢占进程，关键持久化、锁、HTTP、权限不可用 mock 替代 |
| 两个租户，跨用户、跨 Agent、同时间戳多页任务，空与多工具快照，独立企微测试会话 | 分别验证隔离、续跑、文件与回执。真实模型、通道或故障环境缺失时由对应负责人登记未测项 |
| 同一机器、版本依赖、样本和负载，覆盖冷启动、稳态、边界大小及并发 | 性能负责人记录硬件、并发、样本和波动。容量与耗时基准待在切换版本复测，历史单次测量不作为验收值 |

## 3. 技术设计

### 3.1 现状与边界

详见[复核表与七组隔离库观察](agent-tools-package.review.md#本轮复核)。下文 Runtime、Worker 路径分别相对 `apps/agent-runtime/src/muad_agent_runtime`、`apps/agent-worker/src/muad_agent_worker`，共享工具相对 `packages/agent-tools/src/muad_agent_tools`。

- `muad_contracts/scheduling.py` 的 `PAYLOAD_MODE` 区分固定技能、智能计划和提醒。Worker `scheduler/fire.py` 按修订冻结本次输入，`worker/dispatch.py` 的 `TaskTypeExecutor` 分派执行器。`SKILL_PLAN` 直接由 `SkillTaskExecutor` 执行指定 Skill，保留原参数、业务日期、产物和重试语义。`REMINDER` 只返回提醒文本。两者均不组装模型工具目录。
- `AGENT_TURN` 走智能执行。获准时可经 `execute(target=skill)` 调用业务 Skill，或经 `list_tasks/get_task` 读取任务记录。两者按各自的权限校验。S-01 的值守日报由指定 Skill 读取业务数据生成，无需查询平台任务历史。以下 Worker 工具注册、查询、能力裁剪和 `record_result` 恢复均限于智能执行，最终投递按各类任务的既有配置处理。
- Runtime `application/executor.py` 的 `build_registry` 和 `_agent_runner`，Worker `application/agentic/run.py` 的 `execute_agentic` 及 `tools.build_registry` 是实际装配入口。时间、附件读取、看图和执行分派已经共用。宿主条件仍决定最终目录。
- `shared/execute.py` 已按注入处理器生成 schema。Worker `worker/assembly.py` 即使技能快照为空也可能提供 runner。`agentic/tools.py` 以对象存在和方法存在决定可用性，另有一处合并两个查询权限、一处先复制授权表再注册 `list_outputs`。
- Worker `application/agentic/turn_result.py` 的记录器只存内存结论，`run.load_resume_state` 未恢复该值。`worker/agentic_executor._envelope` 和 `application/schedule_read.py` 已写读结论。`application/terminal_tasks.write_terminal` 已将最终外发交给 `task_message_outbox`，保留既有异步结果回传。
- [本地存量与模拟核验](agent-tools-package.review.md#本地存量与模拟核验)与[三项体验复核](agent-tools-package.review.md#三项体验复核)已完成。目标环境存量、真实消息分段、完整操作性能和邻案最终提示内容需在切换时核对。

### 3.2 方案选型

按[项目设计约束](agent-tools-package.prd.md#设计与变更约束)选最简的最优方案。先明确数据和行为归谁，再在该层封装共用逻辑。每个新增端口必须能指出现有的不同实现或依赖边界。只转发调用的包装、为旧接口保留的分支、无实际调用的扩展点都不保留。每组变更先列预期差异，验证相邻调用方没有额外副作用。

| 决策 | 取舍与可逆性 |
|---|---|
| 沿用 Python、现有 ToolDefinition、ToolResult、宿主和窄端口 | 只提取实际重复或需隔离依赖的代码。整套依赖容器会复制会话和状态。按组替换调用点及导入，可按组回退 |
| 共享定义，宿主按已授权事实提供能力及受限数据 | 统一模型契约，但不让共享代码查库或持有身份。拒绝将两端输出取宽松并集。可见变化与纯迁移分开切换 |
| 复用事件恢复及同一发件箱 | 以已提交记录恢复结论，不从模型正文猜测。单独新增通知会绕过去重和分项回执。停止变更时保留原执行和已受理的消息 |
| 普通行继续按行读取，超长行保留行内位置 | 整行放行会突破预算，直接截断并跳行会丢内容。新增游标是待评审的模型契约，受影响旧执行处置前暂缓切换 |

### 3.3 架构设计与搬迁清单

`Runtime / Worker → muad_agent_tools → workspace 内核、契约及日志包`。共享包持有工具定义、输入校验、确定性输出和可复用分派。宿主在原顺序注册并负责租户、权限、会话、审计、幂等键、I/O、锁、执行器和挂起。优先注入现有函数或缩窄已有端口，不搬服务类和跨服务客户端。单端工具只抽取可独立测试的定义、校验和纯逻辑。保留原业务处理器，禁止对每个方法再建一个端口。两端查询的旧契约差异大，随 §3.6 一次替换，不为纯搬迁临时统一旧格式。

| 当前定义或调用点 | 设计落点 | 保留的差异和副作用 |
|---|---|---|
| `TimeToolSet`、`shared/{attachments,archive_reader,member_paths,execute}.py`、`runtime/exports.py` | 原位复用，含 `export_execution_record`、`export_skill_package` | 时间与工作日历注入、`register_read/register_view` 间的其他工具、搜索共用实例缓存、`_register_export_tools` 的路由、目录、草稿、grant 及客户端条件 |
| Runtime `application/skill_tools.py`，Worker `application/agentic/tools.py`、`worker/agentic_skills.py` | `shared/` 收拢 `load_skill/search_skills/read_skill_resource` | Runtime manifest 的入口与 invocation、Worker 的精简清单、路径校验、外置与并发语义。`search_skill_resource` 仍仅 Runtime 字面量搜索 |
| Runtime `application/task_tools.py`、Worker `application/agentic/{tools,task_query}.py` | `shared/` 收拢 `list_tasks/get_task`。沿用 `TaskQueryPort` 的查询边界，将共享签名移到包内 | Runtime 经 `WorkerTaskClient`，Worker 用 `DbTaskQuery`。权限在数据源处落实 |
| Runtime `application/attachments/{tools,archive_tools}.py` | `runtime/` 的 `read_workspace_file/search_attachment/list_attachments/write_artifact/append_artifact/deliver_artifact/create_archive` | 宿主解析可见附件、校验成员路径、持有写锁及不可变版本、登记交付。读归档已共享 |
| Runtime `application/draft_tools.py`、`memory_tools.py`、`human_question.py` 与 `executor._agent_runner` | `runtime/` 的 `skill_draft`、`recall/forget/remember` 和聊天 `ask_user` 定义 | 草稿工作区、用户确认、记忆锁序、待答槽、等待和取消留宿主。提问沿用身份、上下文和提交门控 |
| Runtime `BackgroundTaskToolSet` | `runtime/` 的 `list_delivery_targets/draft_schedule/draft_schedule_update/promote_run/list_schedules/get_schedule/pause_schedule/resume_schedule/cancel_schedule/delete_schedule/cancel_task`，保留按上下文绑定的 `confirm_schedule_draft/reject_schedule_draft` | 预检与真实用户确认分离。保持最近预览、同会话、回执顺序、确认来源、拒绝和幂等校验 |
| Worker `application/agentic/{turn_result,output_tools}.py` | `worker/` 收拢 `record_result/list_outputs` 定义 | 状态归执行所有。产物读取沿用 `load_task_outputs`，只列本执行本次尝试的最新 OUTPUT，隐藏存储键。终态空结果检查和交付可汇集符合条件的直接子任务文件 |

Worker 非定时 `ask_user`、Runtime `answer_task`、`pending_human`、问答 API 和原子等待恢复原位保留。定时 `human=None`。平台管理动作不进入定时端。动态 MCP 保持原路径。

外部依赖沿用宿主的 DB、Redis、HTTP、文件系统、模型、平台、Runtime 投递泵及 Gateway。包内禁止 app、SQLAlchemy、FastAPI、Redis、httpx 和全局租户缓存。唯有共享附件及归档解析函数可懒加载共享包已声明的文档库。保留专用线程池，不新增依赖或每次调用的发现请求。

### 3.4 模型与不变量

| 对象与权威事实 | 必须成立 | 违反时及验证 |
|---|---|---|
| Run / Task 快照及授权 | 模型可见工具、策略和已冻结能力一致。命令裁决仍可进一步拒绝 | 缺身份、授权或所需端口时拒绝且不调用受限能力，不自动补权。B-02、B-03、B-07 及策略矩阵 |
| 工具调用 | 同一执行和调用身份只按已验证的准备、派发和完成事实恢复 | 声明、失败、未知副作用不作成功证据，禁止重发未知写入。异步恢复及重放集成测试 |
| 定时智能执行 | `RUNNING → WAITING_EXTERNAL → 续跑 → 终态` 沿用同一执行。最近有效结论可被随后成功记录覆盖 | 无记录且满足成功条件才默认 `done`。缺失结果不伪造成功。E-03、B-08 和恢复矩阵 |
| 计划、修订与触发 | 计划和下一次时间归调度与用户管理。`needs_attention` 是业务结论，独立于计划 `NEEDS_ATTENTION` | 迟到结果、异常结论和发送失败不能更改当前计划。永久准入失败单独处理。S-02、E-01、E-02 |
| 发件箱与回执 | 每个根执行的逻辑终态消息及冻结目标有稳定身份。仅明确回执证明送达 | 拒绝改投、重复投递和凭受理推断成功。无有效目标时保留安全诊断。E-01、E-05、B-01、B-06 |

### 3.5 数据设计

沿用 PostgreSQL 的 Schedule/Revision、Fire、TaskExecution、任务事件、产物和 TaskMessageOutbox，以及 Runtime 的投递尝试、分项和回执。`result_json.result_status` 是终态业务结论。执行中择取同一执行已提交、按序去重的成功记录。`_remember_meaningful_result` 保留已有时序保护，`no_change` 不覆盖有意义结果。不得以历史摘要代替本次正文。

`muad_common.task_delivery.FINAL_MESSAGES_SQL` 与 `muad_message_delivery.summary` 负责汇总最终外发事实。缺失字段保持未知。沿用已存事实，无新增表和索引，不重写历史事件、修订、快照或投递。

#### 降低数据库 I/O 的落点

| 入口 | 封装与复用 | 需要消除的成本及边界 |
|---|---|---|
| Worker `TaskService.list`、`api/tasks.list_payloads` | 在数据访问层封装本页父子任务与可见 OUTPUT 的判定。复用 `CURRENT_TASK_OUTPUT` 和既有身份条件。按本页任务集合一次处理直接子任务，复用该结果计算子进度和文件存在性 | 合并 `child_progress` 与 `artifact_presence` 对子任务的重复读取。只判断文件是否存在，不做完整文件去重计数。先限定页再聚合，避免多文件放大子任务数。无结果不查关联。回归共用此入口的 Gateway 和管理列表 |
| `TaskService.detail`、`api/tasks.py` 和 `api/admin_tasks.py` 的任务详情投影 | 将文件存在性放入已有的受权读取，只提取所需字段。复用同一可见性谓词，保留完整详情契约、时间线、直接子任务与最小待答信息 | 禁止在详情末尾再调用整套列表聚合。Console 管理详情已由 `ScheduleReadService.execution_facts` 给出文件、结论和回执，不能重复查。核对无文件、跨主体及文件读取失败 |
| Runtime `list_attachments(scope=task)` | 在原查询内先限定有权访问的任务和文件，再按逻辑文件取最新版。父任务和每个直接子任务分别按自己的尝试核对 `muad_common.task_delivery.CURRENT_TASK_OUTPUT`，与文件标记共用判定 | 避免对整租户文件做版本排序，不按文件补查或另算总数。对照同一租户中无关文件多、同名重试、多版本和跨页样本的读块与耗时 |
| 智能计划 `DbTaskQuery` | 只选摘要需要的字段，避免将输入、快照和无关大字段送回进程。列表与详情都限定可信租户、用户、Agent 以及未软删，列表可按状态筛选 | 列表和详情各保留一次查询。列表只取所需页，不做全量计数或预取。不在提醒、固定技能或推送路径添加任务列表查询 |
| 定时智能执行恢复 | 在 `_fold_events` 当前遍历中恢复最后一次有效结论 | 不为恢复结论另查事件、追加一轮写入、重放工具或新建状态表 |
| 定时结果入箱 | 仿照 `schedule_admission.load_revision_delivery` 的关联读取方式，按同租户、计划及冻结修订一次取目标和所需标题。复用原有路由验证、当次产物读取和消息插入 | 消除按修订取 ID 再查路由的往返。区分关闭推送与目标失效，不复用准入失败的停调处理。正常通知只组装一次，不能为补文案引入额外的逐条读取、更新或第二次发送 |

所有 SQL 参数化。查询实现留在数据所有者一侧，工具包不持有数据库客户端。`TaskService` 与 `DbTaskQuery` 只复用相同的过滤和投影逻辑。后台摘要无需加载完整任务详情，不能因共用接口扩大数据范围。

### 3.6 接口设计与演进

模型工具是本次变更的接口。HTTP 沿用 Worker `/internal/tasks` 列表、详情及任务中心读取服务和现有封套，不新增路由。CLI 变更 N/A，本需求不提供命令入口。所有可见差异都在纯迁移后单独切换。

#### 查询和授权（06、07）

**默认读取量。** 模型侧的列表参数、校验和投影共用一个定义。注册时使用已有宿主默认值，Runtime 省略页大小沿用 `TaskListQuery` 的 20 条，Worker 沿用现有 10 条。页大小作为定义的受信参数，不由提示词猜测。显式指定时两端均支持 1 至现有 `MAX_LIST_TASKS`（20），只在工具契约内声明一次该上限。现有 HTTP 的默认值及 1 至 100 上限不变。这样保留聊天首屏、定时摘要预算和原来允许的显式取数范围。旧 `limit` 参数不会被解析。

**查询边界。** 智能计划在执行指令需要时可以调用已有的只读平台工具。普通提醒、固定技能和发送当次结果均不依赖它们。[样例与查询实测](agent-tools-package.review.md#定时端查询计划实测)区分了提示中的日期和实际查询条件。本计划上次结果仍由 `load_scheduled_turn` 提供。状态筛选和翻页解决固定集合中较早任务无法取回的问题。本期不增加按日汇总、触发类型筛选、全量计数或统计开关。

- `list_tasks(status?, page?, page_size?)` 返回 `{items, page, page_size, total}`。状态按 `TaskStatus`，页号从 1 开始，返回实际页大小。分页整数拒绝布尔值、字符串数字和越界，拒绝未知字段。聊天保留 HTTP 的精确整数总数，越界页同样返回总数。定时端的 `total=null` 表示未统计，不以本页长度或零代替。短页或空页结束，满页且仍需更多摘要才继续，不自动遍历计数。
- `get_task(task_id)` 校验 UUID 后直接返回单条。非法输入为明确参数错误，越权、软删、记录不存在统一为不可见，数据源故障单独报错。
- 核心投影为 `task_id/status/result_status/trigger_type/schedule_id/create_time/finished_at/error_code/error_message`，按事实可空，错误信息脱敏。业务结论用已有枚举校验。Runtime 从 `api/tasks._payload` 的结果取值，保留 `TASK_SUMMARY_KEYS`、本地化类型、完整授权结果、文件线索及详情最小 `pending_human`，文件仍用 `list_attachments(scope=task)`。Worker 保留 `task_type/scheduled_at/summary` 等有界字段，禁止透传完整结果、提示、参数、原始快照及待处理内容。
- Runtime 继续以可信租户和用户调用 `WorkerTaskClient`，不另加 Agent 限制。Worker 以同租户、创建者、Agent 和未软删为硬条件。`TaskService.list` 和 `DbTaskQuery` 统一 `create_time DESC, id ASC`，聊天的取页和计数共用全部权限与状态谓词，禁止全局计数。查询端口和模型描述、调用样例及夹具在同一变更中替换 Worker 的 `limit/tasks/FOUND/NOT_FOUND`，不接受两套参数。只承诺固定集合翻页不重不漏，并发增删时允许刷新。`_query` 也供 `list_schedules` 使用，不能一并改变其 schema。
- 聊天列表与详情按 §3.5 的同一规则投影 `has_artifacts`。查找失败保留未知和安全诊断，不能用默认假值冒充无文件。任务可查与附件可读分开判权。沿用 Runtime `application/attachments/task_artifacts.py` 的 `task_scope_predicate/task_owner_predicate`，核对租户、用户、Agent 和任务。当前聊天无读取权限时不展示受限文件标记，不扩大定时 Worker 的查询范围。
- [重试后按任务取件](agent-tools-package.review.md#重试后按任务取件)时，`scope=task` 在分页前优先排列本次可交付文件，同组按创建时间倒序、ID 稳定排序。保留原有 ID、方向筛选和可见范围，只有已核验的本次非空 OUTPUT 才加本次标记。旧件、缺尝试信息的文件及内部结果不得冒充本次交付件。工具说明引导助手按标记选取用户索要的文件，不能按同名或时间猜测。仅查询不触发交付。明确索要历史件时仍按原 ID 取回，`deliver_artifact` 继续校验归属和重复发送。清单标记不授予额外权限。
- 定时端把 `PLATFORM:list_tasks` 与 `PLATFORM:get_task` 分开传入 `ScheduledPlatformTools.register`。默认跟随所有者、已有通配分支、单项、两项、仅时间、缺端口、无 Agent 访问逐一验证。可见集合由授权与能力交集产生，工具拒绝要在查询前完成。注册阶段的通配测试不改变新计划的通配准入约束。
- 保持 `list_outputs` 现有顺序及注入条件，在复制 `allowed` 和创建命令裁决前完成所有注册。测试同时检查 `model_tools()`、`allowlist_decision` 和真实 pipeline。只读本次产物，不增加发布、交付或跨任务读取能力。

#### 定时工具与执行（08、10）

| 入口 | 目标及限制 |
|---|---|
| Runtime `schedule_authoring._platform_tools/_platform_tool_entry`，Worker `schedule_drafts.check_agent_turn/check_plan_materials` | 复用同一可选平台名集合，逐项检查 `current_time/list_tasks/get_task` 及实际依赖。未知项或聊天管理动作在新建、编辑预览、直接 Draft 时返回清晰错误。确认用当前材料重验，无效则不创建或修改计划。不得在历史 Revision 反序列化时施加新的拒绝 |
| 预览与提示 | 分开列出可选平台项、内建能力、实际授权的 Skill/MCP。只选平台项时，外部清单投影为空仍可能沿用所有者范围，预览须说明。保留 `record_result`、工作区等既有装配条件。草稿预检不得启动技能、落执行或投递 |
| Runtime `SkillToolSet` | 沿用共享工厂，正式 Skill 默认入口，草稿试跑及 `reset_data` 只在允许的目标，工作区按能力。同步可收紧时限，异步沿用拒绝显式超时的现有校验 |
| Worker `_register_execute` | 从冻结可读目录、入口、allowlist、grant 和实际 runner 判定能力，分别传给已有工厂和读工具注册。空目录仅工作区可用时不声明 Skill。纯说明型可读，不虚报可执行。没有可执行目标时跳过 `execute` 注册，避免将全空处理器传入工厂。保留 `SkillExecutionRouter` 对 `key/tool`、schema、重试安全与不可执行错误的裁决 |
| Worker 时限 | 保留 `multi_tool`、工作区 `supports_platforms` 条件。工作区按 `workspace._timeout` 收紧。Skill 的 `timeout_sec` 当前没有传给 `AgenticSkillTools.call`，明确调用按任务剩余期限执行。此次不新增提前终止、不放宽总期限、不改指纹或直接拒绝旧调用 |

#### 技能搜索与资源读取（09、11）

**技能搜索。** `load_skill` 复用有界清单和原读端口。用 `PromptSkill` 和已冻结、已授权的完整目录作为输入，不能拿系统提示里已经截短的目录二次筛选。复用 `_matches` 的大小写折叠与多词全部命中规则，匹配键、名称、描述、平台标签。两端统一返回 `total_matches`、`skills`，仅截断时带 `truncated/hint`。Worker 的旧键名对象改为 `render_skill_entry` 的整项文本，同步核对旧提示和在途调用。

1. 非空查询按整串去首尾空白并折叠大小写，只遍历一次。精确键、精确名称、其他合格匹配按此先后稳定分组。同一条目只进最高优先组。目录内原序用于同级决胜，重名仍靠键区分。空查询按原序，常驻目录完全不动。
2. 在分组之后复用 `bounded_catalog`，沿用两项预算及截断信号。禁止先截后排、半条结果或泄露未授权项数量。精确键本身可装入时必须出现。单项已超预算或同名项放不下时保留真实命中数和明确的截断提示，不放大预算或误报不存在。日志和指标不带检索原文。
3. 搜索时间随授权目录总文本长度线性增长，按原序保存条目引用，不给每次请求建索引，不增加数据库、文件或网络访问。回归用描述干扰、尾部精确键、重名、大小写、多词、空串、无授权和预算边界，见 S-04。

**超长行续读。** 复用 `muad_skill_sdk.skill_resources.line_page/line_page_text` 和 `_line_page`，不重做 A10。在同一变更中更新 SDK 的返回解包、Runtime、Worker 的 `read_skill_resource`、`skill_draft read`、说明、调用示例和测试。用户无须手动输入游标。

1. 保留 `offset_line/limit_lines/next_offset_line`。当前页先容纳完整行，下一行放不下时在下一页处理。仅单行超出整页预算时按完整 Unicode 码点切段，计入换行符，不拆 UTF-8 字节序列。
2. 行内使用从零开始的非负整数 `offset_char`，省略即行首。`next_offset_char` 表示行内下一个码点位置，仅在该行未结束时返回。此时行号不变且字符位置严格递增。该行结束后进入下一行，字符位置归零，剩余预算可容纳后续完整行。普通页不增加返回字段。仅当还有内容时标记截断，行号越界按现行规则空页结束。
3. 同一不可变资源或同一草稿版本才能拼页。草稿带行内偏移时须沿用同一 `draft_id`、路径及上页 `expected_revision`，核对 `SkillDraftService.read` 本次返回的 revision，缺失或变化不交出续片，也不额外查询元数据。正式资源保持二进制拒绝，草稿原有目录及二进制返回形状不变。沿用路径、版本和权限校验，非法行内偏移或草稿已变更明确报错并提示重读。任何非末页都要推进，超长行、混合换行、多字节、末行无换行、空文件、越界和逐页拼接用自动测试覆盖。不能让只识别行号的旧消费者原地循环。
4. 只在行内续读或单行确实超限时处理字符边界。非整数、布尔值、负值或无效行内位置不得静默回卷。正文按 UTF-8 字节计量，分别核对文件与草稿原有换行语义。先用真实 SDK 和脚本化调用模拟逐页拼接，再对同一任务比较完整读取。当前每页为统计行数扫描全文，草稿每次还会向 Console 取全文。若有 P 页、文件 N 字节，直接循环可能处理 P × N 字节。不得用逐页重复拉取、未受权缓存、隐藏模型调用或额外数据库读取来满足单页约束。
5. B-04 同时对比首段可用、完整阅读、草稿更新及原普通页。新游标必须在现有总时限和轮次内自动推进。只读一部分、迟到、增加用户操作或整体性能下降都不通过。先评估可行性，不能达标时不发布该组，不引入第二条读取协议。

#### 结论恢复与当次通知（01–05，最后阶段）

1. Worker 在 `TaskEventSink.on_tool_completed` 写入的事件和 `agent-core` 的 `fold_events` 上复用已完成事实。沿 `_fold_events → FoldedHistory → ResumeState → ResultRecorder` 传回同一执行按事件顺序最后一次已核验的有效结论。匹配内部工具名、调用身份、完成状态及受信 `RECORDED` 回执的枚举。只从已判定成功的工具回执提取业务字段，禁止通过正文判定调用成功、从 assistant 声明推断或重放参数。多次恢复去重，后续成功记录覆盖，失败尝试不覆盖。关键事实损坏沿用安全失败，不静默回落。
2. 仅定时智能执行满足 `execute_agentic` 的成功条件且全程没有有效记录时默认 `done`，记录一次可关联 warning 和低基数计量。非 `no_change` 且无可见正文、无当次文件时仍报 `AGENTIC_EMPTY_RESULT`。产物查找失败沿用独立错误。失败、取消、拒绝和部分结果按原执行事实收尾。
3. `write_terminal` 对根任务按既有 CAS 结算。创建默认沿用有效来源会话，WebChat 选择排序后首个有效出站目标，无目标为 `NONE`。更新时未指定则继承，显式关闭优先，变更目标要重新确认。`enqueue_task_message_outbox` 沿用 `execution_final_key` 及冻结目标。`_terminal_payload` 与 `_rebuild_completed_payload` 共用 `delivery/messages.py` 的分类和 `config/api-messages.yaml` 词条。复用当前执行已解析的回复语言、任务标题和当次产物，能直接组装时一次写入 `PENDING`。缺少必要信息或准备阶段出现可恢复错误时沿用 `PREPARING`，按原租约补齐，不能只因需本地化就重新查询全部材料。普通即时结果、站内入箱、批量汇总及人工问题保留原路径。`TaskDelivery` 不承担第二次定时文字发送。
4. `progress` 标明任务及当前进展，`done` 有正文时含任务名和当次摘要。`blocked/needs_attention` 即使只有文件也注明任务、结论、已知原因和下一步。`record_result` 仅提供状态，原因取本次可公开内容，缺失时明确未提供并引导询问该任务，不以旧结果或原始结果 JSON 填空。保留正文预算、部分结果、单文件标记和附件顺序。`done` 正常纯文件不补正文。`no_change` 无文件不入箱，有文件只发文件。`NONE` 不产生主动投递。失败沿用任务名、允许公开的错误码及脱敏摘要，完整技术诊断留详情，取消保留既有说明。
5. `TaskMessageOutboxLoop` 交给 Runtime `message_delivery_registration.enqueue_task_message_delivery` 或批量入口，`message_delivery_pump` 经 Gateway 真正发送。`APPLIED` 仅表示受理。检查 `delivery/message_outbox.py` 的准备失败和终态失败分支，以及 `delivery/service.py` 的遗留分支。针对定时最终结果移除触发 `flag_schedule_attention` 的副作用，不能误删人工处理或其他准入分支。对无可信目标且无法建立外发行的情况保留现有可信执行上的安全诊断和可查询的缺失回执，禁止伪造目标或补发。
6. 每次 Fire 及恢复计划仍检查 `schedule_admission.delivery_error_for_revision` 和实际执行材料。后续触发时冻结路由非 ACTIVE、无支持的出站能力或永久契约错误时，按现有规则拒绝。永久准入失败不创建执行，周期计划进入 `NEEDS_ATTENTION`，一次性计划结束。连续两次发送失败后第三次可送达的前提是三次准入均成功。

### 3.7 质量实现方案

#### 失败与副作用

均按「操作报错」和「成功后、下一步前中断」测试。自动化项不要求人工制造进程崩溃。

| 步骤 | 失败或中断后的事实与可见结果 | 重试、证据、补偿及清理 | 验证 |
|---|---|---|---|
| 注册、鉴权、参数校验及只读查询 | 拒绝时无业务读写。查询失败有错误，不能显示为零条或不存在 | 保留脱敏拒绝审计。只读可按预算重试，释放会话、文件和抽取资源 | B-02、B-03、B-04、B-07，拒绝零调用断言 |
| 技能匹配与续读 | 预算不足时保留截断事实，不把未返回当成未命中。行内偏移非法或草稿变化时拒绝拼接并提示重读 | 不在循环中查询。原不可变版本可按同一位置重试，版本变化必须重新读取，不保留跨身份内容 | S-04、B-04、逐页拼接 |
| 草稿生成和预检 | 失败不落草稿、不启动业务。已展示预览仍待用户确认 | 回滚事务，记录安全原因。修订后可重新预览，不重放确认 | S-01、E-04，直接 Draft 测试 |
| 用户确认、拒绝、管理或取消 | 预检失败不改计划。提交后响应丢失时以已存修订和动作结果为准 | 同一来源幂等，校验最新预览和修订。冲突重读，释放行锁，不自动逆向操作 | S-02，重放与过期确认测试 |
| 记忆、聊天提问和等待 | 未确认不写入，已挂起保留原槽与事件。超时或取消按原状态收尾 | 原用户及版本确认一次，重复回答不再执行，清理等待者与锁。保留后台 Human CAS | S-05，记忆及回答回归 |
| Fire 准入及创建执行 | 依赖漂移、目标失效按准入失败记录，不能产生半个执行 | 沿用触发身份、事务和永久或暂时分类。重复领取不新建，不发送补偿消息 | E-02，Fire 并发测试 |
| 工具准备、外部调用与异步等待 | 已派发但返回未知时保留准备事件及 Operation，明确拒绝与结果未知分开 | 用原调用身份对账，未证明可安全重试不得重做。取消释放租约与子进程，未确认停止时安全收尾 | E-03，声明、准备、派发和恢复矩阵 |
| 写入、追加、打包或登记产物 | 未提交版本不对外可见，已提交可查，失败不伪造交付 | 按原写身份和版本去重。保留登记证据，回滚时清临时文件和孤儿版本，释放句柄与锁 | S-05、B-07，真实存储回归 |
| 记录结论和完成事件 | 中断前只有内存值时无持久成功证据。成功回执已提交则同执行可恢复 | 复用调用身份和事件水位，失败不覆盖。证据破损保留诊断，禁止猜测或重跑 | E-03、B-08，重复恢复测试 |
| 写终态和最近有意义结果 | CAS 未命中时旧执行者不写终态和消息。提交后终态保留 | 事务失败回滚，释放树锁。重查已提交事件，避免迟到覆盖及重复结算 | B-01，过期租约和并发终态测试 |
| 终态结果回传 | 独立保存点失败可留业务终态及告警，不能当作已回传 | 保存点回滚。只按现有回传身份核对，不重跑业务，不妨碍外发意图写入 | 结果回传故障注入 |
| 冻结外发意图和载荷 | 保存点失败或可信目标缺失时可能无行，保留终态和安全原因。明确静默不造失败 | 回滚局部写入，保留终态键与诊断。冲突不重复插入，无目标不猜收件人，不补发旧结果 | E-01、B-01、B-06，无路由及保存点测试 |
| 准备本地化正文及附件 | 读取失败保留准备状态或明确失败。无效目标只影响当次结果 | 可恢复错误按租约重试，耗尽结算。载荷同源重建，释放持有资源，不丢附件或降为笼统完成 | E-01、B-06，直接与重建对照 |
| Worker 交接受理 | 超时可能已受理，终态拒绝保留失败。批次中按目标分别核对 | 原消息和目标键幂等重放受理，禁止直接重发渠道。设置不可用单独退避，释放领取权 | E-01、E-05，批量重放测试 |
| Runtime 发往渠道并结算回执 | 可能部分成功、失败或未知。用户按目标和分项查看，执行和计划不变 | 仅明确未发且可恢复时重试。保留尝试、租约和分项，未知不重发，释放发送资源。禁止改投或重跑任务 | E-01、E-05、E-06、S-06 |

#### 并发、一致性与安全

- 跨等待、事务和锁边界重新核验租户、主体、授权作用域、当前修订或执行身份。保留 PostgreSQL 服务端时间、owner/epoch、未过期租约、取消条件和现有锁序。不得持锁发网络请求或在循环内逐条请求。
- 全部外部输入严格按 schema、枚举及上限校验。路径拒绝绝对路径、越界和符号链接。授权范围在过滤、计数、读取前绑定，不能由模型提供。用户可见错误复用安全映射，不外泄原始异常、凭据、路由、存储键和其他主体的数据。
- 监测默认结论、恢复冲突、授权拒绝、准备失败、最终失败、未知和部分送达。沿用现有结构化日志、Trace ID 及低基数指标。日志和指标都不能携带正文、原始输入或密钥。租户、任务等高基数身份不作指标标签。

#### 测试与性能

| 对象 | 对照与新增验证 |
|---|---|
| 纯搬迁 | 对典型聊天、无权限、含草稿与确认、导出、定时、非定时、仅工作区和多工具场景比对最终 `registry.model_tools()`。锁定顺序、`name/model_name`、描述、schema、effect、retry_safety、capabilities、externalizable_result、concurrency、resource_key、write_targets、write_operation_key、read_operation |
| 处理器 | 同一合法、非法和多错输入逐一验证校验顺序、错误码与文案、ToolResult 内容及 outcome、超时和取消。锁定 DB、事件、挂起、文件、交付和幂等身份的调用序列。回调字段用同一组实际参数比较输出，不比较函数地址。复用 `tests/architecture/test_agent_tools_boundaries.py`，确认两端仅一处共享定义且无旧导入 |
| 定时分派 | `test_scheduled_skill_plan_e2e.py` 对照固定 Skill 的日期参数、实际输出、附件和重试。`test_scheduled_v2_executors.py` 验证分派隔离。`test_scheduled_agent_turn_e2e.py` 单独验证智能计划的平台查询。固定技能与提醒不进入工具注册，不因查询工具调整新增模型调用或任务历史查询 |
| 能力与资源 | 扩展 `test_schedule_tool_policy.py`、`test_agentic_output_listing.py`、`test_schedule_authoring_compiler.py`、`test_skill_tools.py` 及 `test_skill_context_window.py`。覆盖真实注册链、所有权限组合、固定集翻页、越权、空快照、说明型、双端搜索、严格预算及草稿。超长首行旧断言仅在新契约获准后替换 |
| 文件线索 | 用 `test_async_task_center_read.py` 的父子任务与产物数据，扩展 `test_task_queries.py` 和 `test_task_handoff.py`，再用 `test_attachment_task_owner.py` 和 `test_webchat_task_artifact_delivery.py` 验证同一用户的列表、详情与实际取件。覆盖父子尝试不同、重试同名、仅旧件、零字节、缺尝试、内部结果、多版本、软删与跨主体拒绝。核对实际文件 ID、授权历史取件及无重复发送 |
| 结论与外发 | 扩展 `test_scheduled_v2_async_resume.py`、`test_scheduled_agent_turn.py` 和 `test_task_message_outbox.py`，固定复现实验。另测失败记录、多条覆盖、无检查点、回复迟到、重复终态、部分回执。将路由错误导致停调的旧断言改为验证本次失败可查、下次正常准入。保留准入失败及人工暂停断言 |
| 真实边界 | 复用[已运行回归文件](agent-tools-package.review.md#本轮验证边界)。隔离数据库、服务间 HTTP、Redis 行为、存储和租约用集成测试，分步写入等待最终事实。真实浏览器和企微按场景独立记录 |

**数据库与性能验收**以同等业务操作为单位。复用仓库现有隔离夹具和 SQL 采样方式，参考 `scripts/verify_scheduled_task_hardening_baseline.py` 的指标口径。该脚本的场景属于调度专项，不直接用其通过结果代替工具链验证。

1. 固定版本、依赖、机器、数据分布、并发、负载和业务成功条件，交替多轮测基准与候选。覆盖非空页、空页、同时间戳深页、大快照、多子任务多文件、等待后恢复、正文与文件交付。将正常路径、拒绝、重试和故障分开统计。对两端共用查询的调用者做回归。
2. 在[实测入口](agent-tools-package.review.md#数据库访问实测)用真实 SQL 计数对比往返和事务。用 `EXPLAIN (ANALYZE, BUFFERS)` 与隔离窗口统计对照每次有效操作的读取块、缓存命中、脏块与写入、临时读写、WAL 字节和数据库耗时。各指标分别报告，区分缓存访问与物理读写，避免混加。覆盖完整查询、恢复和投递链，不能将开销移到预热、补查或重试阶段。
3. 两端分别记录冷启动、import、注册、处理器及端到端 P50/P95、吞吐、成功率、峰值 RSS、镜像及测试耗时。注册随工具数线性增长。搜索覆盖同词大量命中、尾部精确键和原有唯一命中。查询比较默认与显式页的返回行数、投影字节、传输字节、模型输入量及整次问答时延。长文本按普通页、长行首段、完整读取及版本失效分别测模型与工具轮次、累计扫描字节、Console 请求、数据库访问、峰值内存和读取成功率。新旧两组都要正确取回指定标记才可对比。
4. 纯搬迁的数据库访问、网络与事务不得增加。优化后须用同一业务量证明数据库 I/O 下降，保留分项和原始样本，且各关键流程性能不降。禁止靠减少授权检查、功能、结果、事件、回执或负载达标。仅 SQL 条数下降、样本缺失、差异落在噪声内或有未解释的回归都不能判通过，须调整方案并复测。

## 4. 部署与运维

### 4.1 部署架构

沿用四个现有逻辑单元、工作区依赖和构建链。共享包随 Runtime、Worker 产物发布，任务中心沿用 Gateway 和 Console 部署。不新增环境变量或部署单元。

### 4.2 发布与回滚

先复测当前基线，再按工具组原子替换定义、直接调用方、提示、测试、夹具、导入与导出。纯搬迁差异为零后单独切换行为，定时增强最后交付。出现意外授权、结果丢失、重复发送、数据库 I/O 回升或性能退化时停止扩大范围，回退匹配版本的宿主和包。切回前同样核对新契约在途调用，不重放已受理消息或重置执行事实。

### 4.3 监控告警

按 §3.7 观察应用日志、拒绝、恢复与投递结果，按执行和目标核对异常。对比发布前同负载指标，误报成功、越权与重复发送立即处置，不用受理成功率代替送达率。

### 4.4 存量检查与迁移

[本地统计](agent-tools-package.review.md#本地存量与模拟核验)仅验证分类与现有实现。启用、暂停或待处理的 65 份里，29 份有当前修订且均不使用智能工具，另 36 份缺少当前修订。合成单选 5 份中只有 2 份成功使用另一项。单选、旧调用和真正需要修订的计划必须分开统计。

| 现象 | 处理与验证 |
|---|---|
| 跟随所有者、正确单选、无越项证据且配置有效 | 保持原计划和授权。非智能任务不参与工具修订。无事件或缺修订单列未知，不能自动选历史修订 |
| 仅有旧参数调用记录、旧字段文本命中或只有声明、被拒绝 | 按当前修订核对真正依赖，在隔离样本重放无副作用查询。不得因模型使用过旧目录就改计划 |
| 成功使用未选择项、确认依赖旧参数或不可用平台动作 | 列出受影响功能，所有者走现有 Draft 预览、确认及版本校验。不得自动扩大授权或删除配置。B-09 验证已确认和放弃两条路径 |
| 已删除、终结、过期或执行仍在途 | 历史只读，在途保留冻结事实并排空。旧执行完成之前不切换受影响契约，未解决项不得靠兼容分支绕过 |

本期不写修正脚本。确有多份同类、变换可确定、权限含义不变且逐份修订成本高时才单独评估。候选工具应先输出脱敏预览，仅经授权创建可确认草稿，按租户、计划和基准版本幂等，冲突跳过并报告。撤销靠放弃草稿或所有者确认新的修订，禁止原地更新修订、快照或回执。

- 发布前只读核对调用模板、现行及可恢复修订、待确认草稿和未终结 Run/Task，按租户与当前修订去重，分别统计依赖 `limit/tasks/FOUND/NOT_FOUND`、技能检索旧返回形状、误获另一查询权限、不可用平台名、超时假设和仅行游标的样本。核对在途恢复能否继续使用同一调用与快照。不得从本地测试推断线上数量。
- 对存在影响的计划，先列影响和处理方式，由所有者经现有预览确认修订。对在途执行优先等待原版本完成，无法安全切换就暂缓对应变更。禁止自动补权、静默改计划、批量恢复、旧路径转发、双参数或双写。
- 数据库迁移、回填及数据回滚 N/A，存储格式不变。已接受的 `worker/harness-worker#RULE-003` 已覆盖投递职责，不再提出旧版 Spec Delta。若现行规范妨碍更优设计，先记录规则 ID、冲突证据及替代规则。按最优设计实现和验证，经 Task 的 Spec Delta 随归档修正规范，不为保留旧表述添加代码。

## 5. 风险与依赖

### 5.1 依赖

受 Runtime、Worker 当前装配、公共 SDK、任务中心既有读模型和相邻提示需求影响。接口及实际装配以切换时的工作树复核。对跨端变更按同一版输入与测试矩阵一起审查。

### 5.2 最需复核的三项风险

| 风险 | 影响及应对 | 验证 |
|---|---|---|
| 旧计划依赖越界查询或旧返回值 | 收紧后可能漏执行或漏查。先盘点并单独确认存量修订方式，禁止隐式补权 | S-03、B-02、E-04 |
| 恢复或旧执行写回覆盖真实结论 | 可能误报完成、错误通知。使用持久事件及租约条件，核对同一执行、迟到和重复 | E-03、B-01、B-08 |
| 发送失败和准入拒绝混淆 | 可能停调或误发。逐阶段验证稳定身份与独立状态，不绕过下一次准入 | E-01、E-02、E-05 |

### 5.3 未决问题

| 问题与建议 | 阻塞范围 | 负责人及确认方式 |
|---|---|---|
| 目标环境是否有受影响的模板、有效计划、草稿或在途调用 | 本地已模拟。仅阻塞实际受影响的契约切换，其他任务可独立验证 | 调度与运维负责人按 §4.4 提供只读清单和修订验证 |
| 超长行方案能否在单页上限内完整读完且不增加全程耗时和读写 | 仅阻塞超长行发布。先在隔离环境验证 §3.6 的字符位置与草稿版本方案 | SDK、Runtime、Worker 负责人用 B-04、拼接测试和 §3.7 的完整操作对照验证 |
| 仅选择平台项时保留现行外部范围并明示，Worker Skill 超时仅如实说明 | 不阻塞现有正向优化。改变外部范围、拒绝旧调用或缩短执行需另行确认 | 产品及授权负责人核对 E-04、B-03 和实际快照 |

## 6. 需求追溯矩阵

| PRD | 功能及落点 | 人工场景 | 自动验证及状态 |
|---|---|---|---|
| 验收 1–6，行为保持 | FEAT-01，§3.3、§3.7 | S-05、B-07 | TASK-001 至 TASK-006、TASK-009。目录、处理器、副作用、架构和性能对照。已共享项仅回归 |
| 06、07 | FEAT-02，查询与授权 | S-01、S-03、B-02、B-07、B-09 | TASK-006、TASK-008、TASK-009。分页、权限矩阵、注册策略、存量模拟与数据库 I/O 对照 |
| 08、10 | FEAT-03，预览和执行 | E-04、B-03、B-09 | TASK-010、TASK-011。新建、编辑、确认、冻结装配、时限和授权漂移 |
| 09、11 | FEAT-04，搜索与资源 | S-04、S-05、B-04 | TASK-002、TASK-003、TASK-004、TASK-007、TASK-012。精确项截断、同级原序、常规页、拼接与累计成本 |
| 02、03 | FEAT-05，恢复、查询及现有详情 | S-02、S-06、E-03、B-05、B-08 | TASK-009、TASK-013、TASK-016。结论重建、投影、乱序刷新与双语组件 |
| 01、04、05，验收 7–8 | FEAT-06，定时外发及管理 | S-01、S-02、E-01、E-02、E-05、E-06、B-01、B-06 | TASK-005、TASK-014、TASK-015、TASK-016。直接与重建载荷、失败隔离、准入、分项回执与管理回归 |

## Spec Compliance Matrix

以下均为适用约束，验证列指验收方式，实际执行范围见[复核记录](agent-tools-package.review.md#本轮验证边界)。

| Spec/Rule | 设计落点与约束 | 验证 |
|---|---|---|
| `arch/harness-arch#RULE-arch-001` | §4.1 复用四个逻辑单元 | 构建检查 |
| `arch/harness-arch#RULE-001` | §3.3 共享包无宿主依赖和跨服务直连 | 架构测试 |
| `arch/harness-arch#RULE-003` | §3.7 失败保留可交付部分与真实障碍 | E-06 |
| `arch/harness-arch#RULE-005` | §3.7 区分禁止重试、等待及安全收尾 | 失败与取消测试 |
| `arch/harness-arch#RULE-006` | §3.7 依据准备及派发事实判重 | 异步恢复测试 |
| `arch/harness-arch#RULE-007` | §3.6 结构化结果判定调用成败 | E-03 |
| `arch/harness-arch#RULE-011` | §3.6 用户文案与技术诊断分离 | E-06 |
| `artifact/harness-skill#RULE-001` | §3.6 整项预算与截断提示 | S-04 |
| `artifact/harness-skill#RULE-003` | §3.7 限制存储根和路径 | 路径测试 |
| `artifact/harness-skill#RULE-005` | §3.6 执行前校验输入与调用通道 | B-03 |
| `artifact/harness-skill#RULE-007` | §3.6 仅声明可执行目标 | B-03 |
| `artifact/harness-skill#RULE-009` | §3.6 保持唯一执行入口 | 目录对照 |
| `artifact/harness-skill#RULE-010` | §3.3 共享读图与任务归属 | S-05 |
| `artifact/harness-skill#RULE-012` | §3.3 交付件与过程文件隔离，原包导出 | B-07、导出测试 |
| `artifact/harness-skill#RULE-013` | §3.3 保留导出授权门控 | 导出权限测试 |
| `artifact/harness-skill#RULE-014` | §3.7 拒绝输出及草稿路径符号链接 | 真实存储测试 |
| `artifact/harness-skill#RULE-015` | §3.6 有界读取、行语义和字面量搜索 | B-04 |
| `artifact/harness-skill#RULE-018` | §3.3 当前尝试与不可变版本 | B-07 |
| `artifact/harness-skill#RULE-019` | §3.7 资源超限和安全拒绝保留分类 | 失败映射测试 |
| `persistence/harness-data#RULE-data-001` | §3.5 沿用归属、软删及已有索引 | 访问计划与跨租户回归 |
| `persistence/harness-data#RULE-001` | §3.5 执行与产物各由原所有者写入，只读核属 | S-03、B-07 |
| `auth/harness-auth#RULE-auth-001` | §3.6 主体、绑定与授权交集 | B-02、B-03 |
| `snapshot/harness-snapshot#RULE-snapshot-001` | §4.4 执行材料冻结 | 在途快照回归 |
| `snapshot/harness-snapshot#RULE-001` | §3.3 内核中立，不复制执行循环 | 架构测试 |
| `snapshot/harness-snapshot#RULE-002` | §3.6 沿用冻结回复语言 | 双语测试 |
| `snapshot/harness-snapshot#RULE-003` | §3.6 按已持久化完成事实恢复 | E-03 |
| `snapshot/harness-snapshot#RULE-005` | §3.6 失败和水位不丢失 | 事件重放测试 |
| `snapshot/harness-snapshot#RULE-006` | §3.7 未确认停止时安全收尾 | 取消测试 |
| `snapshot/harness-snapshot#RULE-007` | §3.7 同一操作恢复与重试门禁 | 重放测试 |
| `snapshot/harness-snapshot#RULE-009` | §3.6 使用规范声明及完成事件 | E-03 |
| `snapshot/harness-snapshot#RULE-010` | §3.6 使用冻结正式键及风险 | B-03 |
| `worker/harness-worker#RULE-worker-001` | §3.4 数据库权威和执行租约 | 并发终态测试 |
| `worker/harness-worker#RULE-001` | §3.7 异步调用按真实身份对账 | E-03 |
| `worker/harness-worker#RULE-002` | §3.3 保留人工等待及原子恢复 | 回答测试 |
| `worker/harness-worker#RULE-003` | §3.6 交付独立、目标冻结、明确送达 | E-01、E-05、B-01 |
| `worker/harness-worker#RULE-006` | §3.6 每次触发重新准入 | E-02 |
| `worker/harness-worker#RULE-007` | §3.5 执行事实与业务结论分别保留 | S-02 |
| `worker/harness-worker#RULE-008` | §3.6 逐调用恢复，不重放声明 | E-03 |
| `worker/harness-worker#RULE-009` | §3.6 按冻结工具路由 | B-03 |
| `worker/harness-worker#RULE-010` | §3.3 后台人工答复和最小投影保留 | 回答回归 |
| `worker/harness-worker#RULE-011` | §3.3 真实用户确认最近预览 | S-01、S-02 |
| `worker/harness-worker#RULE-012` | §3.7 区分设置不可用、发送失败与耗尽 | E-01、发送计数测试 |
| `worker/harness-worker#RULE-016` | §3.6 省略配置时继承，显式关闭优先 | S-02、B-01 |
| `api/harness-api#RULE-api-001` | §3.6 保留接口封套与错误映射 | HTTP契约 |
| `api/harness-api#RULE-001` | §3.6 完整草稿后才可确认 | S-01 |
| `api/harness-api#RULE-003` | §3.6 预检失败零写入零投递 | E-04 |
| `api/harness-api#RULE-004` | §3.6 确认重跑预检 | 依赖漂移测试 |
| `memory/harness-memory#RULE-memory-001` | §3.3 保留真实用户确认 | S-05 |
| `memory/harness-memory#RULE-memory-002` | §3.7 记忆写入所有权和锁序 | 并发测试 |
| `memory/harness-memory#RULE-memory-003` | §3.3 保留授权内召回 | 记忆查询回归 |
| `memory/harness-memory#RULE-memory-004` | §3.7 删除后旧提议不可复活 | 记忆删除回归 |
| `memory/harness-memory#RULE-001` | §3.3 普通消息确认与消费 | S-05 |
| `im/harness-im#RULE-im-002` | §3.3 渠道特性留在适配器 | 架构检查 |
| `im/harness-im#RULE-im-004` | §3.3 归档安全边界保持 | 归档读取测试 |
| `im/harness-im#RULE-006` | §3.6 任务中心可信主体与授权范围 | B-05 |
| `im/harness-im#RULE-011` | §3.3 标注产物来源 | B-07 |
| `im/harness-im#RULE-012` | §3.6 固定文案来自本地化配置 | S-02 |
| `im/harness-im#RULE-015` | §3.6 业务、产物、送达独立核对 | E-05 |
| `im/harness-im#RULE-020` | §3.3 聊天提问保留普通消息交互 | S-05 |
| `secret/harness-secret#RULE-secret-001` | §3.7 平台凭据不入日志和对外内容 | 脱敏测试 |
| `secret/harness-secret#RULE-001` | §3.7 凭据不得进入事件或审计 | 脱敏测试 |
| `logging/harness-log#RULE-log-001` | §3.7 统一日志设施 | 诊断测试 |
| `logging/harness-log#RULE-002` | §3.7 续跑保持同一追踪身份 | E-03、追踪测试 |
| `i18n/harness-i18n#RULE-i18n-001` | §3.6 中英文本地化 | S-06 |
| `time/harness-time#RULE-time-001` | §3.6 保留带时区时间契约 | S-03 |
| `time/harness-time#RULE-002` | §3.7 使用数据库时钟验证执行权 | 过期租约测试 |
| `test/harness-test#RULE-test-001` | §2.5 保留真实边界和人工浏览器验收 | S-01、S-06 |
| `test/harness-test#RULE-002` | §3.7 等待分步写入的最终事实 | E-05、集成测试 |
| `test/harness-test#RULE-003` | §3.7 预检、确认、触发与契约回归 | E-02、E-04、提醒回归 |
