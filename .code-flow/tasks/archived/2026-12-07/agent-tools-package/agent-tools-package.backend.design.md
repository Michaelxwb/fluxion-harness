---
design_template: full
---

# Agent Tools 统一包与等价性能优化 · 后端设计

## 1. 文档控制

v0.8 · 2026-12-26 · 待复核。按用户确认的等价范围修订 v0.7。Runtime、Worker 和内核各自对装配、授权和性能负责，测试负责人复测真实边界，产品负责人确认可见行为。

[需求](agent-tools-package.prd.md) · [测量与复核](agent-tools-package.review.md#等价优化实测) · [前端回归](agent-tools-package.frontend.design.md) · [人工场景](agent-tools-package.scenarios.md) · [任务](agent-tools-package.md)

## 2. 需求分析

### 2.1 需求概述

在现有包内收拢静态工具声明，减少数据库取数和重复 CPU 工作。企微、WebChat、Console 和后台执行的能力、调用方式、确认次数、内容、权限、事务及外发结果保持原样。范围以 [PRD §4～6](agent-tools-package.prd.md#4-功能与验收) 为准。

### 2.2 痛点与价值

任务列表同一页对子任务读两次，摘要读入无需对外提供的大字段。技能目录为统计和展示反复渲染。工具调用重复准备校验器、生成相同的静态 Schema、构造整张模型工具表。对照时固定有效工作量，避免把遗漏数据、跳过校验或改变模型选择计为性能改进。

### 2.3 功能方案

| 需求 | 交付与归属 | 验证入口 |
|---|---|---|
| US-01 / FEAT-01 | §3.3 工具包静态声明和纯逻辑。宿主保留原装配与副作用 | 两端真实注册、模型请求、调用和回执 |
| US-02 / FEAT-02 | §3.5 Worker 页面关联读取、详情子任务、智能任务摘要、计划页 | 真实数据库及 HTTP、Gateway 和 Console 消费方 |
| US-03 / FEAT-03 | §3.6 技能目录、空查询、字面量检索 | 模型输入原始字节、工具输出、真实文件及边界错误 |
| US-04 / FEAT-04 | §3.6 调用内校验器、静态记忆 Schema、召回输出、注册表复用 | 钩子改写、冲突、跨执行隔离、重复调用与动态注册 |

### 2.4 范围与边界

不改 Prompt 文案、示例、分隔符和顺序，不统一两端不同协议，不调整注册时机、授权或默认值。不引入新参数、游标、总数、开关、表、索引、外部依赖、兼容路径或前端变更。原计划中授权、附件排序、草稿准入、执行目标和时限、结论恢复、投递、停调及展示修正均在[单独评审清单](agent-tools-package.prd.md#体验优化与单独对齐)。本次不重写已存数据和历史快照。

### 2.5 验收条件

1. **NFR-01** 在固定时间、身份、会话、材料、模型脚本、输入和外部回包下，对照 §3.4 的不变量。识别确定性差异时先停止该项。真实模型输出有随机性，另用同一用户旅程核对效果。
2. **NFR-02/03** 先固定样本及负载，按 §3.7 逐项和整体验收。关键路径不得变慢，整个需求须同时证明逻辑读块和同批有效业务总耗时下降。局部微测或 SQL 条数不能单独达标。
3. **NFR-04** 静态依赖、强类型、单一职责、每函数至多 50 行、显式异常、参数化查询均沿用仓库规则。调用方、导入、导出、测试和夹具同批切换。已有实现能满足要求就原位复用。
4. 使用匹配构建、隔离的 PostgreSQL、Redis、HTTP 服务和产物存储。准备多租户、同租户多用户、多个 Agent、真实多页和不同冻结版本。真实渠道与浏览器分别按场景记录。未执行、跳过及只有模拟的部分单列。

## 3. 技术设计

### 3.1 现状与边界

路径分别相对 Runtime `apps/agent-runtime/src/muad_agent_runtime`、Worker `apps/agent-worker/src/muad_agent_worker`、内核 `packages/agent-core/src/muad_agent_core` 和工具包 `packages/agent-tools/src/muad_agent_tools`。

- Runtime 的 `application/executor.py` 装配工具和请求。Worker 的 `application/agentic/run.execute_agentic` 与 `agentic/tools.build_registry` 组装智能执行。两端经 `ToolRegistry`、`AgentRunner`、`ToolExecutionPipeline` 进入模型和真实处理器。动态 MCP 依赖冻结目录、命名分配与权限，不静态化。
- `scheduler/fire.py` 冻结计划，`worker/dispatch.py` 分派。`SKILL_PLAN` 的指定 Skill 生成日报，提醒直接返回提醒。两者不组装智能执行目录。`AGENT_TURN` 始终无人值守，仅按本次允许范围调用工具。任务表读取与业务报告生成无隐式依赖。
- `TaskService.list/detail` 供本人及管理 API 使用。`ScheduleReadService.list_page` 服务计划页。`DbTaskQuery` 在智能执行内独立查库。本人列表、管理列表、Gateway 聚合和智能摘要不共用授权谓词，不能互换。
- [目录复核](agent-tools-package.review.md#内置工具清单与搜索复测)基于 `7f11a36c`，后续 `1f2ba84d` 涉及共享附件日志等。TASK-001 应以实际实施版本重采，包括可能影响比较的工作区差异。历史探针不直接用作门槛。

### 3.2 方案选型

| 决策 | 依据与取舍 |
|---|---|
| 复用现有包，按共享、聊天和 Worker 三处分组 | 定义可脱离宿主独测。合并同名但意义不同的参数会改变模型输入。保留两端真实处理器，不造统一转发层 |
| 保留分页和总数，只合并页内关联查询 | 现有索引下的三次查询方案有本地实测支持。整表窗口计数、按条回查、文件与子任务直接多对多连接可能放大读块或计数。若大扇出退化，重评执行计划，不留双路径 |
| 按访问字段缩窄 ORM 投影 | 保留现有序列化、错误映射和授权，避免新 DTO 层和数据库内重新实现摘要语义。缺字段直接在测试中失败，禁止懒加载补救 |
| 只在所属调用、请求或注册表内复用 | 无需全局失效协议。只有不含运行数据的静态 Schema 可作模板，传给每个调用方独立副本。无实证的复杂缓存不落地 |

### 3.3 架构设计与搬迁清单

依赖方向为 `Runtime / Worker → muad_agent_tools → 内核及契约`。包负责静态定义、无状态校验和确定性格式化。处理器可直接注入。授权、上下文、物理 I/O、事务、锁、审计、幂等和挂起由原宿主掌握。保持原注册顺序与条件，删除已替代的源定义，禁止旧导入转发。下表覆盖当前全部 40 个静态名称，实际可见数量按场景核对。

| 当前定义或调用点 | 设计落点 | 保留的差异和副作用 |
|---|---|---|
| `muad_agent_core.time_tools.TimeToolSet` | TASK-002 将现有 `current_time` 实现整体移到 `shared/`。同步替换 Runtime、Worker 和测试导入，不留旧路径 | 时钟、时区和工作日历仍按原入口注入。`WorkdayCalendar`、`resolve_zone` 继续直接引用内核原定义，禁止内核反向依赖工具包 |
| `shared/{attachments,archive_reader,member_paths,execute}.py`、`runtime/exports.py` | 原位复用 `read_attachment/view_image/execute` 及 `export_execution_record/export_skill_package` | `register_read/register_view` 间的其他工具、搜索共用实例缓存、`_register_export_tools` 的路由、目录、草稿、grant 及客户端条件 |
| Runtime `application/skill_tools.py`，Worker `application/agentic/tools.py`、`worker/agentic_skills.py` | `shared/` 收拢 `load_skill/search_skills/read_skill_resource`，`runtime/` 收拢 `search_skill_resource` 定义 | Runtime manifest 的入口与 invocation、Worker 的精简清单、路径校验、外置与并发语义。`search_skill_resource` 仍仅 Runtime 字面量搜索 |
| Runtime `application/task_tools.py`、Worker `application/agentic/{tools,task_query}.py` | TASK-009 按 `runtime/` 与 `worker/` 分开声明 `list_tasks/get_task`，沿用现有 `TaskQueryPort`。仅提取真正相同的常量和纯函数 | Runtime 经 `WorkerTaskClient`，Worker 用 `DbTaskQuery`。权限在数据源处落实 |
| Runtime `application/attachments/{tools,archive_tools}.py` | `runtime/` 的 `read_workspace_file/search_attachment/list_attachments/write_artifact/append_artifact/deliver_artifact/create_archive` | 宿主解析可见附件、校验成员路径、持有写锁及不可变版本、登记交付。读归档已共享 |
| Runtime `application/draft_tools.py`、`memory_tools.py`、`human_question.py` 与 `executor._agent_runner` | `runtime/` 的 `skill_draft`、`recall/forget/remember` 和聊天 `ask_user` 定义 | 草稿工作区、用户确认、记忆锁序、待答槽、等待和取消留宿主。提问沿用身份、上下文和提交门控 |
| Runtime `BackgroundTaskToolSet` | `runtime/` 的 `list_delivery_targets/draft_schedule/draft_schedule_update/promote_run/list_schedules/get_schedule/pause_schedule/resume_schedule/cancel_schedule/delete_schedule/cancel_task/answer_task`，保留按上下文绑定的 `confirm_schedule_draft/reject_schedule_draft` | 预检与真实用户确认分离。保持最近预览、同会话、回执顺序、确认来源、拒绝和幂等校验 |
| Worker `application/agentic/tools.py` 的 `_register_human` | `worker/` 收拢非定时智能执行分支的 `ask_user` 声明 | 仅构造测试覆盖此分支。保留原注册条件。保留问题及 `input_schema` 校验、期限、与异步挂起互斥和回答后的原执行恢复 |
| Worker `application/agentic/{turn_result,output_tools}.py` | `worker/` 收拢 `record_result/list_outputs` 定义。注册先后和现有裁决时点均不动 | 状态归执行所有。产物读取沿用 `load_task_outputs`，只列本执行本次尝试的最新 OUTPUT，隐藏存储键。终态空结果检查和交付可汇集符合条件的直接子任务文件 |

**后台提问的可达范围。** `CreateTaskRequest._require_skill_columns` 限制立即提交为 `SKILL`，走 `SkillTaskExecutor`。调度创建的 `AGENTIC` 带 `SCHEDULED`，`execute_agentic` 将 `human` 置空。仅在绕过创建接口构造非定时智能执行时能验证 Worker 的提问分支。保留该声明不改变当前用户能力，详见[入口复核](agent-tools-package.review.md#后台提问入口复核)。

同名 `ask_user` 分别保留聊天的 `options/multi_select` 与后台的 `input_schema`，不可合并参数。`answer_task` 的身份校验和原子答复、`pending_human`、问答 API、等待与恢复留在宿主。定时 `human=None`，不开放提问或管理动作。MCP 目录和调用仍按授权快照动态装配。Skill 业务脚本不进入工具包。

外部依赖沿用宿主的 DB、Redis、HTTP、文件系统、模型、平台、Runtime 投递泵及 Gateway。包内禁止 app、SQLAlchemy、FastAPI、Redis、httpx 和全局租户缓存。唯有共享附件及归档解析函数可懒加载共享包已声明的文档库。保留专用线程池，不新增依赖或每次调用的发现请求。

### 3.4 模型与不变量

| 编号 | 唯一事实来源与不变量 | 违反时处理及验证 |
|---|---|---|
| I-01 | 本次授权与冻结材料决定暴露范围。逐项核对注册顺序、内部名与 `model_name`、描述、Schema、`effect`、`retry_safety`、`capabilities`、执行模式、结果外置、并发、资源键、读操作及写目标和业务键 | 走真实注册与裁决，回放空授权、工作区、草稿、默认与互斥动作、单项授权和 MCP 名碰撞。差异阻止该组迁移 |
| I-02 | 以实际送往模型的内容为准。比较系统提示、工具数组、字段顺序、示例、Unicode、空白和字节。保持语言、时区、截断提示、首个丢弃键和告警次数 | 固定消息与时间，捕获提供方请求。不能用排序后 JSON 或仅比较工具集合掩盖差异 |
| I-03 | 同一工具保持校验顺序、错误码与文案、可重试性、`ToolResult` 内容和 outcome、响应封套、状态转换与事件顺序 | 对照失败矩阵。拒绝不能进入后续处理，重复或不明结果按原业务身份核对，不补发、不猜成功 |
| I-04 | 原授权谓词、页内顺序、总数、字段有无、空值、进度、尝试及文件标记保持各自原义 | 固定同一数据快照逐页比对，包括空页、缺修订和部分结果。严禁对未授权主体扩大可读内容 |
| I-05 | 共享内容无运行身份。时钟、凭据、题目、待答槽、锁、记忆所有者、事件及外部执行均沿用宿主的执行生命周期 | 交替运行不同用户和并发实例，验证错误、取消、超时后无残留。发现越权或泄露立即停用对应变更并独立处置 |

#### 并发与一致性

沿用现有事务、隔离级别、会话和租约。列表页与总数仍由原有两条查询取得。合并后的进度和产物判定使用**同一条关联查询**的可见事实，不拼接多个时刻的子任务。正常并发下分页、计数和关联之间仍可有提交，不承诺跨请求一致快照。并发增删、终态提交和尝试切换下验证已提交事实及原可见范围，不能依靠加锁、延长事务或额外重查追平。

保持 `Conversation → Run → memory_scope` 的写入锁顺序、原子问题答复、用户预览确认、草稿版本检查和发布租约。异步恢复仍用现有事件和操作标识，不新增状态机。钩子、注册变更和重试前后不得共享可变输入，见 §3.6。


### 3.5 数据设计

沿用 PostgreSQL 原表、索引、软删除条件和访问主体。以下为内部读取投影，外部对象保持原字段和序列化。绑定全部参数。列数按当前代码记录，实际验收以原消费者依赖和 SQL 捕获为准。

#### 任务列表与子任务详情

**TASK-008**。`api/tasks.list_payloads` 是本人和 `api/admin_tasks.py` 列表的汇合点。以 `test_async_task_center_read._seed_background_tree`、`test_task_queries` 和 `test_admin_tasks` 增加真实父子及文件样本。

1. `TaskService.list` 保留原有权限、筛选、分页、创建时间排序及精确总数。无结果时跳过关联查询，不将总数置零。同时间戳不新增排序键或改写分页。
2. 用一次页内批量查询替换 `child_progress` 与 `artifact_presence` 中的三次查询。只取同租户未删除，且 ID 或直接父 ID 在当前页的执行。每行取 ID、父 ID、状态及文件存在标记。只传原页 ID，禁止扩大可见范围或逐条查库。
3. 使用关联 `EXISTS`，按任务 ID 复用 `muad_common.task_delivery.CURRENT_TASK_OUTPUT` 的租户、有效产物、非零大小和对应执行尝试条件，保留逻辑文件 ID 非空要求，等价于原去重计数大于零。只判断存在，不返回文件材料。多文件不能倍增子任务计数。
4. 按本页 ID 初始化零进度和无文件。命中本页任务时记录自身文件。父 ID 在页内时累加一次子任务数、按原 `TERMINAL_STATUSES` 统计完成数，直接子任务的自身文件可标记父任务。父子同页时两种身份分别计算，禁止将孙任务标记向上递推。按原页顺序传给 `_payload`。应用层遍历成本随页及直接子任务数线性变化，另测大量子任务下的查询计划和峰值内存。
5. `TaskService.detail` 的直接子任务查询限定 `id/status/item_key/create_time` 四列，保持原排序和状态统计，测试启用禁止延迟加载的列检查。父任务、时间线、待答查询、管理端 `execution_facts` 及各入口 `has_artifacts` 当前投影不改。不同入口既有差异独立记录。附件枚举、版本排序、取件授权和交付均不在此查询中修改。

**验证**。非空页 5 次业务 SELECT 降至 3 次，空页维持 2 次，已结束本人详情的原三次读取不增加。管理侧、等待态及 Gateway 按各自调用原数核对。无关联、同页父子、多层树、软删、越权、跨尝试、零字节、多版本、待答、终态、失败/取消与空页均逐字段对照。减少语句的同时检查相关子查询的实际循环、索引访问、共享块、临时块和 P95。

#### 智能执行摘要与聊天协议

**TASK-009**。先按 §3.3 迁移两端声明并比对契约，再单独测 `application/agentic/task_query.DbTaskQuery` 投影。`list_tasks/get_task` 保留租户、创建者、Agent 及未删除条件，详情再限定任务 ID。复用 `task_summary`，取 `id/task_type/trigger_type/status/schedule_id/scheduled_at/create_time/finished_at/error_code/error_message/result_json`。保留原摘要关键词顺序、字符串判定、去空白、截断、时区及缺值处理。禁止为取摘要另查结果或在 SQL 内改写文本。

| 入口 | 必须保留 |
|---|---|
| 聊天 `BackgroundTaskToolSet → WorkerTaskClient` | `status/page`，沿用 HTTP 页大小和精确总数，详情按原身份和字段过滤，保留待答投影与未找到错误 |
| 智能执行 `_register_task_query → DbTaskQuery` | 列表仍为 `limit` 和 `tasks`，默认取 10 条，上限 20 条，按创建时间倒序、ID 升序。详情保持 `FOUND/NOT_FOUND` 与原无效参数处理。无页码、总数或统计参数，列表与详情各一条查询 |

不能把以上两端改成同一外部契约。单选误授权的既有缺陷按 PRD 单列，迁移不得新增放行或阻断。使用 `test_schedule_tool_policy` 和实际查询夹具对照模型声明、调用参数、准入与返回。空范围、无效 UUID、越权、不存在、不同结果类型和大输入快照均需覆盖。

#### 计划列表

**TASK-017**。`api/schedules.py → ScheduleReadService.list_page` 的主查询保留现有外连接。计划侧取 `id/agent_id/owner_user_id/name/status/config_version/next_fire_at`，修订侧取 `id/mode/timezone`。沿用原租户、所有者、授权 Agent 集、Agent 和状态筛选、更新时间倒序和 ID 次序。空授权集合直接返回。保留缺当前修订时占页且计入总数、构造列表项时跳过的原有语义，不能过滤后补页。

原 `_last_fires`、`_pending_human_schedule_ids` 仍按页批量读取。禁止循环内回表、延迟读取大 JSON 或额外查询修订。测试实际生成的列、总数、最近触发与等待标志、缺失修订、跨 Agent 拒绝及空页。复用 `test_scheduled_v2_read_api`、`test_scheduled_v2_last_fires`。按 Console 单页和 Gateway `_collect_schedules` 完整收集分别核对调用次数和代价。

### 3.6 接口设计与演进

外部签名、模型请求和存量数据格式均不演进。包内新位置同批替换所有直接调用与导入，无别名、双协议或转发。以下优化独立对照，任何未证实的候选都不能借搬迁直接启用。

#### 技能目录与空查询

- **TASK-018**。`executor._catalog_skills` 为告警计算一次 `bounded_catalog`，`DefaultPromptBuilder.build` 再计算并渲染。复用内核 `render_skill_entry` 的唯一行格式和现有预算规则，一次按顺序渲染到首个越界项，按 UTF-8 字节及换行计费。保留完整授权 `request.skills`，仅为本次装配复用已生成的有界行、截断边界和首丢项。保留请求构造时的告警及计数，不推迟到模型调用。默认构建器是预算规则所有者，独立调用同样执行预算。自定义构建器仍收到原完整目录，不改变对外协议或要求新增参数。不能保留跨请求缓存，也不能预渲染全部被丢弃项。
- **TASK-007**。聊天 `SkillToolSet.search_skills` 先按原逻辑处理省略、空值、非字符串错误及 `casefold().split()`。仅词表为空时跳过逐项 `_matches`，直接使用本次完整 `_catalog()`。保留原总匹配数、显示前缀、顺序、截断标志和提示。非空搜索仍逐词匹配，Worker 仍按原键或名称查找。不得用 Prompt 前缀替代搜索源、插入排序或增加外部读取。
- **验证**。空目录、首条超限、恰好达到条数/字节边界、中文、平台标签、超出目录后仍可按键找到、空白、多词、同名与无命中。`test_prompt_builder` 与 `test_runner_executor` 比较原字节及唯一告警，`test_skill_tools` 比较返回和错误。分别计渲染、匹配、分配和耗时。

#### 技能资源搜索

**TASK-022**。SDK `skill_resources.search_literal` 在第 N+1 次实际命中时才能确定 `truncated`，恰好 N 条不能提前判定。后续跳过大小写折叠、字面量匹配和上下文维护，复用原逐行读取与增量 UTF-8 解码，尾段错误仍按原路径抛出并关闭文件。禁止提前返回、引入新解码规则、重排匹配或改动 `line_page`。验证首尾命中、连续行、上下文、换行、非 ASCII、N/N+1、尾部非法字节和无命中全扫描。此项节省 CPU，文件读取量不应增加。

#### 参数校验

**TASK-019**。`ToolExecutionPipeline` 在 `PRE_TOOL_USE` 前后分别调用 `jsonschema.validate`。仅在一次调用内按该定义的方言准备同一个 validator，保留 schema 自检、原格式处理及 `best_match` 的错误选择。不能套用示例生成时额外启用的格式检查，也不能用首错代替最佳匹配。动态 Schema 在本次调用期间必须稳定，不能证明时放弃该项。无全局校验器池。

先验证原参数，再运行钩子并重新构造调用身份和参数摘要，仍按原时机处理审计，然后完整验证改写值，通过后才能解析受信读操作、授权和执行。禁止按参数相等跳过第二次校验。对照非法 Schema、格式注解、组合约束、多错、非对象改写、敏感字段、钩子失败/取消、重放和并发不同定义。对照异常类型、首个可见字段、脱敏、幂等键与执行次数。

#### 记忆定义和召回

**TASK-020**。在 TASK-004 的定义归属上只复用没有身份、会话与配置的静态 `recall/forget/remember` Schema 模板，保留 `_remember_schema` 的分类描述、枚举和字段顺序。每次按原开关构造独立深副本并绑定当前处理器，不能缓存模型输入、查询结果或锁。避免为关闭的能力引入额外启动成本。

`_recall_payload` 保留原候选选择、排序、缺行跳过和逐项纳入规则。各项按现有 JSON 设置编码一次，按同样的空封套、分隔符及转义后 UTF-8 字节累计预算。完成时仅序列化一次最终文档并复用其检查结果。原先先按 `items`、再含 `truncated` 检查，最终封套超限仍须报原错。若增量计量导致格式规则重复或得不偿失，只保留已验证的最终序列化复用。验证中文和转义、零项、恰满、最终超限、不同租户与开关交替、嵌套变更隔离、确认与遗忘。

#### 模型工具定义复用

**TASK-021 · P2**。`AgentRunner._call_model` 每轮调用 `ToolRegistry.model_tools`。仅在同一个注册表实例内复用已按原顺序分配 `model_name` 的不可变元组。首次请求按需构造，成功新增注册后失效。重复注册仍抛原错，既有请求不被后续注册改变。保留 MCP 名碰撞和反向查找。`ToolDefinition` 外层冻结不代表深层映射不可变，必须核查 Schema 的原有引用关系和所有消费者，不能以跨执行缓存换取速度。单轮成本、内存驻留、异常和回收均需测试。多轮无净收益或不能证明隔离时不采用。


### 3.7 质量实现方案

#### 失败与副作用

| 环节 | 中断时的既有事实和可见结果 | 重试、保留证据与清理 | 验证 |
|---|---|---|---|
| 装配与提示 | 材料缺失按原策略拒绝或不注册，尚未派发。目录超限仍有原提示和一次诊断 | 不放宽授权，不携带失败请求的对象进入下一次。保留受信上下文与脱敏日志 | S-04、B-03，TASK-001、002、018、021 |
| 前后校验与裁决 | 原输入无效不运行钩子。钩子改写后失败不得进入读判定、授权或 handler。按原错误反馈 | 保留原审计节点与安全错误字段。修正参数走新调用，不以审批为由跳过校验 | E-04、B-03，TASK-019。多错和注入故障仅自动 |
| 任务和计划读取 | 空授权、查无结果、数据库失败及部分字段缺失各按原入口处理。不得把错误伪造成空列表或无文件 | 只读失败关闭或回滚原会话。用户重试重新鉴权，不补查未授权对象，不缓存失败 | S-02、S-03、S-06、E-06、B-02、B-05，TASK-008、009、017 |
| 资源读取与搜索 | 截断保留原标识，后段解码、路径、符号链接或读取失败仍按原错误分类 | 无写入。用原文件上下文释放句柄，不拼接不同版本，不隐藏尾段异常 | S-04、B-04，TASK-002、007、022 |
| 写入、归档与交付 | 部分写入不得伪造已提交版本或成功回执。交付请求已发出且结果未知时禁止再次盲发 | 沿用原事务、锁、版本和交付键，核对已登记事实，清理临时文件、释放句柄和租约。恢复原有可见状态 | S-05，TASK-003。故障注入与重复投递仅自动 |
| 计划预览、确认和管理 | 预检失败不创建业务。确认、取消提交后回包丢失时以既有记录为准 | 真实用户及最新预览校验，沿用来源幂等，冲突重读，失败回滚释放锁，不自动逆向操作 | S-01、S-02、E-04，TASK-005 |
| 记忆、聊天问题和草稿 | 未经用户确认不得落记忆或生效。过期问题、草稿版本冲突、预算不足保留原失败 | 原槽、用户、版本和幂等键控制一次消费。释放锁和临时工作区，删除后旧提议不复活 | S-05、S-07、B-03，TASK-004、020 |
| Worker 工具与外部执行 | 原受信事件区分未派发、已发未知、等待、取消、部分结果和终态。既有权限缺陷单列，不纳入本次修改 | 沿用原调用标识、检查点、重试安全性、租约及清理。不得重复提交、覆盖终态、触发补发或改变下次准入 | B-02、E-06，TASK-001、006、009。恢复与派发次数仅自动 |

#### 测试与性能

**记录方法**。TASK-001 先把基准版本、依赖、数据分布及样本权重、运行资源、并发、预热、轮数、测量范围、常态波动和原始结果位置写入[复核记录](agent-tools-package.review.md#实施时复核)。使用现有测试和隔离夹具，先对基线重复执行评估噪声。实施时每项先补差异测试，再在相同环境交替运行基线和候选，记录每轮、总体及离群原因。搬迁、单项优化、所有变更合并后分别对照。不可事后改变样本比例或放宽标准。

| 验证面 | 样本和计量 | 通过条件 |
|---|---|---|
| NFR-01 契约及副作用 | 固定时钟、种子、标识、模型脚本和可控外部响应，逐字节比对模型可见请求片段和工具正文。对照 JSON 原字段与顺序、异常、受信事件、状态、模型及工具轮数、事务和外部执行次数 | 每项确定性结果无差异。使用真实服务边界验证授权、锁、文件和持久化。已有缺陷单列，不制造伪成功测试 |
| NFR-02 真实访问 | 使用 SQLAlchemy 已有事件捕获业务 SQL 和参数化执行计划。对合法只读查询用 `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)`，累计每条根节点共享命中与读入、临时块。另计事务、物理读写、写入及 WAL，勿重复累加子节点。对照缺修订、空/非空、深页、同时间、大小租户、大 JSON、多子多文件、重试及并发写入 | 相同有效业务量下总逻辑读块严格下降，各入口无补查、写放大或 I/O 退化。窄列另计传输字节、解码和内存。无物理读样本不宣称磁盘改善 |
| NFR-03 运行成本 | 小目录和满目录、正常与异常文件、单轮与多轮、读写权限开关、拒绝/重试分层。记录 CPU、分配、峰值内存、渲染次数、校验准备及序列化次数。覆盖首次访问与稳态 | 优化须有可复现的目标成本下降，纯搬迁不增加访问或延迟。无益的复杂实现不采用 |
| NFR-03 完整操作 | 按固定业务组合复跑 HTTP、Gateway 汇集、Console 补充名称、用户查询到结果、文件读完和多轮工具执行。按同一成功标准分别统计 P50、P95、吞吐、总耗时、错误率与资源占用。真实企微与浏览器由人工记录 | 整体同批有效操作总耗时下降。各关键路径 P50/P95 不上升，吞吐、成功率不下降，资源不退化。某轮反向波动需排查负载和残留、重复验证。持续退化或证据不充分不得算通过 |
| NFR-04 边界 | 复跑导入方向、包依赖、已有处理器、夹具和导出。核对规范矩阵与未测项 | 无兼容层、新服务、通用框架、双路径或跨身份复用。按项目规范运行相关测试 |

[本地候选实测](agent-tools-package.review.md#等价优化实测)用于安排优先级。5→3 的列表合计样本有一轮 P95 反向波动。定时摘要缩列不等于减少数据页访问，固定日报不计入智能查询提速。不得以局部 CPU 节省覆盖端到端退化。测试命令按任务声明，浏览器步骤不纳入 CLI 自动测试。测试通过与性能达标、人工观察分开记录。

#### 安全与可观测性

身份、授权和策略始终来自可信宿主，使用现有日志、审计及截断计数。真实样本只留脱敏汇总，合成输入用于字节对照。不得记录提示正文、凭据、用户内容、原始 SQL 绑定值或未授权材料。不得新增运行时查询或高维指标为本次测量服务。

## 4. 部署与运维

### 4.1 部署架构

沿用当前逻辑单元和打包依赖，Runtime 与 Worker 分别携带同版工具包及内核。无需部署新服务或改配置。前端只回归。

### 4.2 发布与回滚

按组验证后替换匹配的宿主、共享包、内核与 SDK 构建。分组核对旧执行恢复、相同模型请求、错误、I/O 和延迟。若观察到差异或无收益，撤下对应变更，回退同组匹配构建并复测。不得回滚业务数据、重新投递或补跑历史执行。

### 4.3 监控告警

沿用现有调用失败、授权拒绝、执行耗时、目录截断、存储、等待和投递诊断。复核模块迁移不改变现有看板所需的日志及追踪身份。异常按任务、入口和执行阶段定位。

### 4.4 存量检查与迁移

无结构或数据迁移。重放合成的旧 `limit` 调用、已存修订、未终结执行和待确认预览，按原契约核对原始结果、授权和幂等。只读观察与未知样本分列。禁止历史改写、批量修正脚本、补权或通过双参数解释存量。缺生产配置时维持[本地证据边界](agent-tools-package.review.md#本地存量与模拟核验)，不推断线上影响量。

## 5. 风险与依赖

### 5.1 依赖

现有工具包、内核、SDK、Worker 读服务、Gateway、Console 及真实隔离测试环境。各调用者和真实测试入口见 §3 及任务文档。未依赖其他需求的新协议或新组件。

### 5.2 最需复核的三项风险

| 风险 | 影响 | 措施与责任人 |
|---|---|---|
| RISK-01 大扇出或不同数据分布改变查询计划 | 相关子查询循环放大、P95 退化、延迟补查 | Worker 和性能负责人按 §3.5、§3.7 重测实际计划。TASK-008、009、017，S-06、B-05 |
| RISK-02 静态声明夹带可变运行数据 | 权限污染、旧处理器或工具目录过期 | 内核和 Runtime 负责人验证跨注册表、用户、租户及取消隔离。TASK-004、019～021，S-07、B-03 |
| RISK-03 重用计算改变边界或错误顺序 | 模型选择、截断、资源错误、诊断或重复执行发生变化 | 两端负责人比对字节、告警、文件尾错误、真实派发和权限。TASK-001～007、009、018～022，S-01、S-04、B-02、B-04 |

### 5.3 未决问题

首项基线没有待定契约。真实大扇出、并发和长尾收益由性能负责人在对应优化合入前确认。自定义提示构造、可变 Schema 和处理器生命周期由内核负责人在相关优化前复核。均不阻塞基线。不能证明等价或收益的候选维持现状并记录原因，不得标为已实现。旧权限缺陷由安全与 Worker 负责人另行评估，不能安全隔离时停止涉及部分。

## 6. 需求追溯矩阵

| 用户与功能 | 设计、任务与验证 | 人工场景 |
|---|---|---|
| US-01 / FEAT-01 | TASK-001 基线，§3.3～3.4 I-01～05，RISK-03，真实装配及副作用 | S-01 |
| US-01 / FEAT-01 | TASK-002 时间与技能，TASK-003 文件，TASK-004 草稿、记忆、聊天，§3.3 注册、确认与归属 | S-04、B-03、B-04 / S-05 / S-05、S-07、B-03 |
| US-01 / FEAT-01 | TASK-005 计划管理与答复，TASK-006 Worker，§3.3 与失败矩阵 | S-01、S-02、E-04 / B-02 |
| US-02 / FEAT-02 | TASK-008 §3.5 进度、文件、子任务详情，I-04，RISK-01 | S-03、S-06、E-06、B-05 |
| US-01、US-02 / FEAT-01、02 | TASK-009 §3.3、§3.5 双端查询声明与定时摘要，I-01、04 | S-03、E-06、B-02 |
| US-02 / FEAT-02 | TASK-017 §3.5 计划列表，I-04，RISK-01 | S-02、S-06、B-05 |
| US-03 / FEAT-03 | TASK-007、018 §3.6 目录和空查询，TASK-022 字面量检索，I-02、03 | S-04 / B-04 |
| US-04 / FEAT-04 | TASK-019 校验，TASK-020 记忆，TASK-021 注册表，§3.6 I-01～03、05，RISK-02 | E-04、B-03 / S-07 / S-05、B-03 |

TASK-023 由测试和服务负责人使用 TASK-001 的同批基线复测合并版本，覆盖 S-01、S-03、S-04、S-06、B-02、B-05 的完整操作和全部单项成本。NFR-01～04 和 §3.7 的自动对照适用全部任务。异常注入、查询数、资源计量和请求字节以自动化或隔离测量验证，用户可见路径以人工场景复核。


## Spec Compliance Matrix

矩阵覆盖本期任务引用。验收列标出规则的检查方式，适用并不代表已经执行。已知的原有偏差按范围单独跟进。

| Spec/Rule | 设计落点与约束 | 验收 |
|---|---|---|
| `arch/harness-arch#RULE-arch-001` | §4.1 复用四个逻辑单元 | 构建检查 |
| `arch/harness-arch#RULE-001` | §3.3 共享包无宿主依赖和跨服务直连 | 架构测试 |
| `arch/harness-arch#RULE-005` | §3.7 区分禁止重试、等待及安全收尾 | 失败与取消测试 |
| `arch/harness-arch#RULE-006` | §3.7 依据准备及派发事实判重 | 异步恢复测试 |
| `arch/harness-arch#RULE-007` | §3.4 结构化结果判定调用成败 | 调用链回归 |
| `artifact/harness-skill#RULE-001` | §3.6 整项预算与截断提示 | S-04 |
| `artifact/harness-skill#RULE-003` | §3.7 限制存储根和路径 | 路径测试 |
| `artifact/harness-skill#RULE-005` | §3.6 执行前校验输入与调用通道 | B-03 |
| `artifact/harness-skill#RULE-007` | §3.3 已生效目标契约，既有差异独立审查 | B-03 |
| `artifact/harness-skill#RULE-009` | §3.3 保持唯一执行入口 | 目录对照 |
| `artifact/harness-skill#RULE-010` | §3.3 共享读图与任务归属 | S-05 |
| `artifact/harness-skill#RULE-012` | §3.3 交付件与过程文件隔离，原包导出 | S-05、导出测试 |
| `artifact/harness-skill#RULE-013` | §3.3 保留导出授权门控 | 导出权限测试 |
| `artifact/harness-skill#RULE-014` | §3.7 拒绝输出及草稿路径符号链接 | 真实存储测试 |
| `artifact/harness-skill#RULE-015` | §3.6 有界读取、行语义和字面量搜索 | B-04 |
| `artifact/harness-skill#RULE-018` | §3.3 当前尝试与不可变版本 | S-05 |
| `artifact/harness-skill#RULE-019` | §3.7 资源超限和安全拒绝保留分类 | 失败映射测试 |
| `persistence/harness-data#RULE-data-001` | §3.5 沿用归属、软删及已有索引 | 访问计划与跨租户回归 |
| `persistence/harness-data#RULE-001` | §3.5 执行与产物各由原所有者写入，只读核属 | S-03、S-05 |
| `auth/harness-auth#RULE-auth-001` | §3.4 主体、绑定与授权交集 | B-02、B-03 |
| `snapshot/harness-snapshot#RULE-snapshot-001` | §4.4 执行材料冻结 | 在途快照回归 |
| `snapshot/harness-snapshot#RULE-001` | §3.3 内核中立，不复制执行循环 | 架构测试 |
| `snapshot/harness-snapshot#RULE-002` | §3.6 沿用冻结回复语言 | 双语测试 |
| `snapshot/harness-snapshot#RULE-006` | §3.7 未确认停止时安全收尾 | 取消测试 |
| `snapshot/harness-snapshot#RULE-009` | §3.4 原调用身份和完成事件 | 工具事件回归 |
| `snapshot/harness-snapshot#RULE-010` | §3.4 使用冻结正式键及风险 | B-03 |
| `worker/harness-worker#RULE-worker-001` | §3.4 数据库权威和执行租约 | 并发终态测试 |
| `worker/harness-worker#RULE-002` | §3.3 保留人工等待及原子恢复 | 回答测试 |
| `worker/harness-worker#RULE-003` | §3.7 交付独立、目标冻结、明确送达 | S-01、S-05 |
| `worker/harness-worker#RULE-006` | §3.1、3.7 保持原有触发准入 | S-01 |
| `worker/harness-worker#RULE-007` | §3.3 原结果和结论单独保留 | B-02 |
| `worker/harness-worker#RULE-009` | §3.3 按冻结工具路由 | B-03 |
| `worker/harness-worker#RULE-010` | §3.3 后台人工答复和最小投影保留 | 回答回归 |
| `worker/harness-worker#RULE-011` | §3.3 真实用户确认最近预览 | S-01、S-02 |
| `worker/harness-worker#RULE-016` | §3.3 省略配置时继承，显式关闭优先 | S-02、预览测试 |
| `api/harness-api#RULE-api-001` | §3.5 保留接口封套与错误映射 | HTTP契约 |
| `api/harness-api#RULE-001` | §3.7 完整草稿后才可确认 | S-01 |
| `api/harness-api#RULE-003` | §3.7 预检失败零写入零投递 | E-04 |
| `api/harness-api#RULE-004` | §3.7 确认重跑预检 | 依赖漂移测试 |
| `memory/harness-memory#RULE-memory-001` | §3.3 保留真实用户确认 | S-07 |
| `memory/harness-memory#RULE-memory-002` | §3.7 记忆写入所有权和锁序 | 并发测试 |
| `memory/harness-memory#RULE-memory-003` | §3.3 保留授权内召回 | 记忆查询回归 |
| `memory/harness-memory#RULE-memory-004` | §3.7 删除后旧提议不可复活 | 记忆删除回归 |
| `memory/harness-memory#RULE-001` | §3.3 普通消息确认与消费 | S-07 |
| `im/harness-im#RULE-im-002` | §3.3 渠道特性留在适配器 | 架构检查 |
| `im/harness-im#RULE-im-004` | §3.3 归档安全边界保持 | 归档读取测试 |
| `im/harness-im#RULE-006` | §3.5 任务中心可信主体与授权范围 | B-05 |
| `im/harness-im#RULE-011` | §3.3 标注产物来源 | S-05 |
| `im/harness-im#RULE-020` | §3.3 聊天提问保留普通消息交互 | S-05 |
| `secret/harness-secret#RULE-secret-001` | §3.7 平台凭据不入日志和对外内容 | 脱敏测试 |
| `secret/harness-secret#RULE-001` | §3.7 凭据不得进入事件或审计 | 脱敏测试 |
| `logging/harness-log#RULE-log-001` | §3.7 统一日志设施 | 诊断测试 |
| `time/harness-time#RULE-time-001` | §3.3、§3.6 保留带时区时间契约 | S-03 |
| `test/harness-test#RULE-test-001` | §2.5 保留真实边界和人工浏览器验收 | S-01、S-06 |
| `test/harness-test#RULE-002` | §3.7 等待分步写入的最终事实 | S-01、集成测试 |
