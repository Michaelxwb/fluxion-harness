---
{"design_template":"full","description":"数据库 SQL 性能优化后端设计与验证方案","requirement":"database-sql-performance"}
---
# 数据库 SQL 性能优化后端设计

## 1. 文档控制

MOD-DB-SQL · 2026-12-29 · v0.4 浏览器复验后修订稿 · [需求](database-sql-performance.prd.md) · [人工验收](database-sql-performance.scenarios.md)

2026-12-28 实施复核见[修复版复测与未决项](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.004-control.md)。001、002 已修复并发重放问题，003 已实现测量与复算。004 已核查首次写入差额与同版计时波动并[冻结对照](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.004-clones.md)。E 版数据保留，未用于替代正式对照。

### 1.1 责任人

Runtime 负责容量、提交、恢复及发布核验，Worker 负责提交与列表，Console 负责审计。Gateway 与产品验收人员核对主体、重试和可见结果。容量与数据库负责人复核执行计划、并发和资源分项。

### 1.2 修订历史

2026-12-27 首稿。按 `bdbfcee14` 核查 [两项已完需求的联合返修](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.048-review.md) 后的实际入口。文中首稿的“现状”指该版本，“候选”指本地只读实验或拟议改动。未改生产路径。

2026-12-27 修订。根据[实测基线](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.baseline.md)加入两处并发修复、审计出网分支、按场景计量和 WebChat 主验。并发修复独立验证后才冻结 SQL 对照。

2026-12-28 修订。执行入口以[三轮场景返修](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.049-review.md)后的代码为准。历史计划和反例仍对应 E 版。SQL 回退按服务还原到包含场景返修和两项并发修复的版本，不回到 E 版。

2026-12-29 根据 [TASK-021 专项复验](database-sql-performance.scenarios.md#task-021-返修复验)补充了 API-02 的会话创建回执与 API-04 的同时间分页规则。

## 2. 需求分析

### 2.1 需求概述

维持对外契约、授权范围和时间主序，补齐同刻任务的唯一顺序，确保提交重放返回首次决定。在数据库更早排除无关行，避免重复查历史事件，只为页内任务提取展示字段。每项按完整请求或同等工作量的后台周期做小样本对照，正式验收集中在合版。

### 2.2 痛点与价值

本地 PostgreSQL 15.18、迁移 0073。已核对 90 张业务表的 359 个索引。以下为相同快照下的共享块访问次数，左为当前，右为候选。共享读入块中位数均为零，重复命中计次。执行计划仅说明 SQL 做了多少工作，无法据此估算生产磁盘读写或端到端提速。

| 场景 | 定制计划 | 通用计划 | 影响判断 |
|---|---:|---:|---|
| 默认租户单次容量采样 | 217 → 4 | 1,766 → 1,738 | 每个启用采样的副本均有成本。通用计划收益小。 |
| Run 回执、Task 回执、Task 执行分别命中 | 61 → 3、69 → 3、293 → 4 | 同左 | 减少一次查重的工作量，未删任何复核。 |
| 操作审计首页，4,792 个结果，含选项 | 114,230 → 89,450 | 75,875 → 51,095 | 按 §3.2 排除有副作用的候选后重测。 |
| 管理端任务首页，2,508 个结果 | 20,019 → 799 | 20,275 → 1,055 | 包含 Worker 计数和本页进度。 |
| 本人首页 / 偏移 2,200 | 595 → 595 / 19,201 → 2,035 | 2,078 → 2,078 / 20,678 → 3,512 | 首页持平，深页有效。 |
| WebChat 后台任务首页 | 1,126 → 952 | 2,210 → 2,210 | 通用计划持平。 |

只读实验范围见 PRD §2 和本文 §3.7。[原始证据包](../../../../../.data/acceptance/database-sql-performance/archived-test-data/database-sql-performance.baseline.zip)的 `plans/` 保留既有只读实验明细，另列隔离栈 HTTP 采集。表中合计不含鉴权、跨服务请求、名称补全、传输和序列化，这些均纳入正式复测。

### 2.3 功能方案

#### 2.3.1 功能清单

| 来源 | 优先级 | 设计决策 | 验证 |
|---|---|---|---|
| US-01 · FEAT-01 | P0 | 在单条容量 SQL 中先限制活跃 Run 和公开记忆任务状态。 | API-01、TC-01 |
| US-02 · FEAT-02 | P0 | 先保证并发会话和任务返回首次决定，再调整三个普通等值查重的谓词。 | API-02、TC-02、TC-03 |
| US-03 · FEAT-03 | P0 | 保留审计摘要和独立精确计数，按筛选依赖决定何时查历史追踪号。 | API-03、TC-04、TC-05 |
| US-04 · FEAT-04 | P0 | 三个调用入口共用 Worker 同一分页实现，页内构造 Skill 摘要。 | API-04、TC-06、TC-07 |
| US-01、US-02 · FEAT-05 | P1 | 快照冲突、提交失败续跑、到期扫描、学习枚举四处分别决定。 | API-05、TC-08 |
| US-04 · FEAT-06 | P1 | 仅评估 WebChat 跨会话指定版本发布核验。 | API-06、TC-09 |

#### 2.3.2 字段约束

| 数据 | 类型与边界 | 约束来源 |
|---|---|---|
| 租户、用户、助手 | 租户字符串，用户和助手 UUID。可选过滤与明确空集合语义不同。 | 登录账号、可信服务上下文或已授权 Principal。缺少权限不得退化到全租户。 |
| 提交身份 | 租户、幂等键、端点及规范化指纹。执行查重只用租户和键。 | 原服务计算指纹和判断归属。普通记录取未删，停止决策保留已删证据。 |
| 时间、页码与总数 | 带时区的时刻，起止均包含端点。页码从 1 起，页大小沿用现有校验，精确总数为非负整数。 | 查询边界校验和 `paginate`。筛选后再分页，越界返回空列表和真实总数。 |
| 审计列 | 保持 `PROJECTED_COLUMNS`、`LIST_COLUMNS` 的位置、类型、可空性及三项出网汇总。 | `AuditQueryService._project_list_item` 控制字段是否出现。追踪号缺证留空。 |
| 任务摘要 | `list_skill` 只含首个 Skill 的 `name/key`，保留 JSON 原类型。 | `api/tasks.py:_skill_name` 保持值选择、空白处理和类型加短 ID 的回退。 |
| 文件版本 | 会话和产物 UUID、校验值，源与目标归属分别核实。 | 只返回指定版本，禁止换成当前版本。 |

### 2.4 范围与边界

- 以 WebChat 为本地人工主验。Gateway `main.py:mount_webchat_surfaces` 与任务路由装配为 WebChat 和 MSSWWEB 复用聊天和任务处理，通道、入口解析和认证独立，通知中心仅挂 WebChat。维持[外部 BFF 契约](../../../../../docs/operations/bff-agent-integration.md)，含请求头、消息身份、流事件、错误、任务与下载。外部 IM 签发、平台认证与真实客户端交付不列入本地通过条件，仓内契约测试只验证服务端约定。
- 沿用 [AgentLoop](../../2026-12-26/agent-loop-performance/agent-loop-performance.md) 和 [全仓精简](../../2026-12-26/codebase-simplification/codebase-simplification.md) 的 Worker 状态统计、批插、锁序、水位、回传、终态投递、附件、任务中心授权、进度批查、Bot 快照和流清理。仅回归受影响入口。无新业务工具、Prompt、交互或 Worker 人工问答。
- 无表结构、索引、配置、依赖、缓存、双写、兼容层、定时任务回填和全仓软删替换。不调整调度策略、租约、清理、时间线权限或导出粒度。仅 API-04 为同刻任务补充次序。Batch 扇入仅缩列仍为 47 块，保留现状。
- WebChat 历史消息整行物化在隔离库一万条、每条 1 KiB 正文时新增临时读写各 1,399 块。保持原查询。审计同样排除已复现临时文件放大的方案。
- P1 缺调用频率、实际锁开销、完整链路收益或等价证明时保留原实现。不同项不能相互抵扣。

### 2.5 验收条件

#### 2.5.1 业务规则与约束

§3.4 列出 I1～I6 的事实来源及违反时的处理。任一授权、行值、空值、总数、事件数、首次决定、清理或恢复差异，都单独阻止相应改动合入。禁止降低采样次数、压测并发或减少返回内容换取收益。

#### 2.5.2 功能验收场景

[人工场景](database-sql-performance.scenarios.md) 共 15 项，13 项必验。WebChat S-01、S-07、E-01、E-05、E-06 验首段与历史、双窗、指定 Run 停止、丢响应、换人撤权。S-04、S-05、B-02、E-03 验任务权限和进度，S-02、S-03、B-01、E-02 验审计。另两项 S-06、E-04 随 FEAT-06 纳入。真实同键竞争、IM 命令重放、事务中断和后台调度由自动化验证。切换页面不能证明同键重放。

#### 2.5.3 非功能指标

合版时 NFR-01 按 PRD §2.3 区分必降与防退负载，各类正确操作和后台周期分别核账。必降负载的单位总逻辑块须重复下降，吞吐、成功率、P50/P95/P99、首段等待及排空时间在各自适用场景无可重复退化。NFR-02 要求同条件配对、保留失败轮和成本分项。NFR-03 要求单一业务定义、参数绑定和原契约。NFR-04 要求真实隔离存储、服务边界及人工复核。测量与取舍见 §3.7。

#### 2.5.4 验证环境假设

开发库仅用于本机只读分析。正式回归使用隔离 PostgreSQL 15.x、Redis 6.2.20 和真实 HTTP。沿用 `tests/conftest.py` 的模板库克隆及 `tests/acceptance` 独立存储，先停 dev 服务并排查残留 Worker。浏览器使用实际构建。无生产配置，本地样本不能代表线上分布。

## 3. 技术设计

### 3.1 现状与边界

下表路径分别相对 `apps/agent-runtime/src/muad_agent_runtime/`、`apps/agent-worker/src/muad_agent_worker/`、`apps/console-platform/backend/src/muad_console_platform/`、`apps/im-gateway/src/muad_im_gateway/`。前端路径相对 `apps/console-platform/frontend/src/modules/`。

| 入口及调用者 | 已核实的事实 | 拟修改处 |
|---|---|---|
| Runtime `main.py:_start_maintenance` → `application/capacity_metrics.py:capacity_metrics_loop` | 每个启用的副本按配置租户采样。聚合内部判断活跃态，记忆按所有状态分组，应用端只取三态。 | `_read_gauges_row` 及该模块的状态集合。 |
| Runtime `api/runs.py` → `application/run_service.py:_admit`、停止、续跑、`application/attachments/commit_verification.py` | 提交读取跨事务发生。`claim_in` 的旧说明提到锁，实际函数体直接复查。停止与人工续跑另有显式锁。 | `application/run_submission.py:find_replay_in` 普通分支。另在 `run_service.py:_create_conversation` 覆盖回执 flush 冲突并校正说明。 |
| Worker `api/tasks.py:create_task`、其他命令的 `admit` → `application/submissions.py`、`application/task_service.py` | 提交回执与执行分别唯一。创建接口有两层保存点，外层忽略内层已回读的回执。其他命令使用身份锁。 | 先修 `create_task` 的回执与唤醒归属，再改 `_find_row` 与 `_find_by_idempotency_key`。 |
| Console `audit-observability/pages/AuditPage.tsx` → `api/audits.py` → `application/audit_query_service.py` | 首屏为操作视图，15 条并请求筛选项。仓储依次计数、分页、可选查选项。导出服务和种子使用 `all_rows`。 | 仅 `infrastructure/repositories/audit_query_repository.py` 的操作列表及选项投影。 |
| Console `task-schedule/TaskPage.tsx` → `api/tasks.py` → Worker `api/admin_tasks.py` | 管理端通过 Worker Admin API，Console 仍做名称补齐与时间格式化。 | 与以下两行共用 `TaskService.list`。 |
| Runtime `application/task_tools.py:_list_tasks` → `application/task_client.py` | 本人上下文和工具查询参数，按原口径返回摘要与总数。 | Worker `application/task_service.py` 列表投影。 |
| WebChat `webchat/task-center/BackgroundTaskListPanel.tsx` → Gateway `application/task_center.py`、`application/worker_client.py` → Worker `api/tasks.py` | Gateway 先算授权集合，空范围可直接返回。Worker 在原范围内分页，`list_payloads` 批查进度。 | 同上，客户端和权限边界保留。 |
| Runtime 快照、提交失败、到期、学习、文件解析 | 候选查询分别位于写事务、扫描循环或下载授权链。 | §3.6 API-05、API-06 指定的单处读取，按证据决定。 |

### 3.2 方案选型

| 决策 | 比较依据 | 取舍与可逆性 |
|---|---|---|
| 状态按现有索引条件分组 | 本地同版 ORM 对照，记忆三态直接 `IN` 的定制计划仍扫记忆表，217 → 98。两组条件降至 4。两者通用计划均 1,738。 | 两组仍在一条查询内，状态全绑定。固定全部状态虽使该租户通用计划降至 19，空租户却从 4 到 5。保留自动规划。 |
| 局部使用 `== false()` | 三个普通查重的部分唯一索引均以 `is_deleted = false` 为谓词。当前 `IS false` 在本地样本未得到同样的索引路径。 | 复用既有 SQLAlchemy 表达式。在并发修复验证后仅改读取，锁序、约束目标和冲突处理保持修复版语义。 |
| 审计保留 Task 摘要原计算时点 | PRD §2.1 初版同时延后摘要和追踪回查并合并计数，首页仅 4,353 / 14,629 块。但在只读投影中将一条页外历史记录的 `skills` 模拟为对象，原计数和列表均报 PostgreSQL 22023，候选返回正常 15 行。 | 该候选改变已存数据的失败边界，排除。只延后追踪回查可保持该异常。 |
| 审计保留独立精确计数与页面 | 保留摘要后再共用物化结果，首页含选项降至 59,628 / 34,058 块，但 `work_mem` 为 1 MiB 时临时写从 166 增至 250 块，还会改变并发插入时的快照边界。 | 排除整页物化和窗口计数，保持原查询次数与顺序。 |
| Worker 页内解析 JSON | 原查询把首项解析放在分页所在层，顺扫排序或深偏移时可能提前解析。派生页在本机 ORM 下只引用一次执行表。 | 内外两层按同样的时间和 ID 排序，不二次查表、不将计数改为窗口函数。保留精确计数，即使首页没有可减少的读块。 |

### 3.3 架构设计

业务判断留在原服务。Runtime、Worker 使用现有 SQLAlchemy 与 asyncpg，Console 审计保留仓储内参数化 SQL。只复用各自已有的谓词、列定义和结果映射。跨服务沿用 HTTP，不给 Gateway 增加数据库访问。Redis 提示、事件追尾、附件存储与原有指标均沿用原边界，不增加外部依赖或后台作业。

### 3.4 模型与不变量

| 身份与唯一事实 | 允许的状态变化 | 违规或缺证的处理 | 验证 |
|---|---|---|---|
| I1 · 配置租户的未删 Run、记忆任务及本进程准入闸门 | 采样不改变任何状态。真实空集合补零。 | 读取失败告警，跳过本次发布，下一轮恢复。 | TC-01 |
| I2 · 提交回执决定重放，执行记录决定执行去重 | 保留既有受理、已关闭、已拒绝及首次停止裁决。只有新执行追加排队事件。 | 异指纹或归属冲突按原错误拒绝，提交未知先核实。已删停止决定阻止重新选目标。 | TC-02、TC-03 |
| I3 · 审计按来源及执行归属分组 | 筛选和归组结束才决定总数与页。只在原有证据成立时展示摘要与追踪号。 | 无归属保留独立请求。视图冲突拒绝，选项失败不伪造成功。 | TC-04、TC-05 |
| I4 · 任务由租户、本人及授权范围限定 | 读列表不改变执行、等待、租约、投递或快照。 | 空集合不得跳过授权，越界保留总数，缺 Skill 走原展示回退。 | TC-06、TC-07 |
| I5 · 快照内容、原 Run 与操作、数据库到期时间、实际租户 | 冲突只复用相同内容。原事务更新续跑就绪。仅锁后仍到期者收尾，学习按租户开关运行。 | 内容冲突报错，缺续跑记录不补建，过期候选失效则跳过。 | TC-08 |
| I6 · 目标会话发布事实、源归属与不可变版本 | 只解析已有引用。 | 任一授权事实不成立均按原不可见响应处理，禁止降级返回其他版本。 | TC-09 |

### 3.5 数据设计

下图表示读取时的逻辑关联，未新增外键。所有跨表关联保留原租户限定。

```mermaid
erDiagram
    RUN_RECORD o|--o{ RUN_SUBMISSION : "可关联原执行"
    TASK_EXECUTION o|--o{ TASK_SUBMISSION : "命令回执可关联执行"
    TASK_EXECUTION ||--o{ TASK_EVENT : "执行事件"
    TASK_EXECUTION o|--o{ TASK_EXECUTION : "直接子项"
    RUN_RECORD o|--o{ EGRESS_AUDIT : "无 task_id 才计入 Run"
    TASK_EXECUTION o|--o{ EGRESS_AUDIT : "有 task_id 按 Task"
    TASK_EXECUTION o|--o{ ARTIFACT : "当前输出"
    CONVERSATION ||--o{ CANONICAL_EVENT : "目标会话"
    ARTIFACT o|--o{ CANONICAL_EVENT : "发布版本"
```

`runtime.run_record` 与 `runtime.memory_consolidation_job` 独立聚合，避免相乘。`runtime.run_submission`、`task.task_submission`、`task.task_execution` 保持当前三组部分唯一。审计在原来的四类事件及两类操作上投影，分页结果和计数只在语句内存在。无新存储、历史重算或旧数据转换。

### 3.6 接口设计

#### API-01 · Runtime 容量采样

保持 `read_capacity_gauges(factory, *, tenant_id) → CapacityGauges`、列次序、`publish_capacity_gauges`、`db_stage_scope` 与采样周期。仍为一次会话、一个 SELECT、一行结果。

1. 主查询先限定租户、`is_deleted == sa.false()` 及 `status.in_(ACTIVE_RUN_STATUSES)`。该集合覆盖 CREATED、RUNNING、WAITING_TOOL、WAITING_INPUT，匹配本地 `uq_run_record_active_conversation` 的状态范围。去掉队列各 FILTER 中重复的活跃判断，`open_runs` 取过滤后总数。
2. 按 `QUEUE_STAGES` 分别统计 WAITING_RUNTIME 和 WAITING_MODEL 的数量及最大等待秒数。延用 `statement_timestamp() - coalesce(queued_at, create_time)`。执行中仍要求 RUNNING 且 `queue_stage IS NULL`。不能把等待外部结果和等待输入当执行中。
3. 记忆子查询按同一租户、未删及 `(status IN (PENDING, RETRY) OR status = RUNNING)` 限制后分组，继续用原 JSON 标量子查询。用模块内待处理状态和运行状态组成唯一公开集合 `MEMORY_JOB_STATES`，保留既有 PENDING、RUNNING、RETRY 输出及补零。两个条件对应 `ix_memory_job_claim_global`、`ix_memory_job_lease_global`。不引入领取时间、租约过期和前序任务限制。
4. 状态由 ORM 绑定，进程准入数沿用 `admission_gate_stats()`。去重 FILTER 的 ORM 候选已核默认与空租户，空租户两计划均 4 → 4。记忆活跃大样本、跨租户倾斜及混合参数自动规划仍需复测。全局部分索引上的其他租户活跃行也可能有代价。

#### API-02 · Run 与 Task 提交

| 原方法 | 仍需匹配 | 对应部分唯一索引 |
|---|---|---|
| `RunSubmissionService.find_replay_in` 普通分支 | tenant_id、idempotency_key、endpoint、未删 | `uq_run_submission_tenant_key_endpoint` |
| `TaskSubmissionService._find_row` | tenant_id、idempotency_key、endpoint、未删 | `uq_task_submission_tenant_key_endpoint` |
| `TaskService._find_by_idempotency_key` | tenant_id、idempotency_key、未删 | `uq_task_execution_tenant_idempotency_key` |

**返修后的输入。** 同一次创建才接收空白草稿的文件。建会话与提交消息各有独立的幂等键。丢响应时核对键、上传、消息、Run、最终回复各自的次数，禁止用切换会话重发替代。取消和失败的模型历史按同一 Run 的持久事件投影，不能删除真实工具结果或改变用户可见历史。分件送达按父子归属、文件版本和目标核实，整单文本降级不触发附件重投。

**先修首次决定，独立保留修复版本并复测。** E 版两套隔离库各两轮真实 HTTP 双连接实验见证据包 `submit/races/`、`submit/trace/`，约束与计划复现见 `review/`。保留 READ COMMITTED，不增加成功路径的往返。两个服务共用对 PostgreSQL 唯一冲突码和约束名的精确匹配。只读取驱动结构化字段，禁止用异常消息子串判断。

1. Runtime `POST /v1/conversations`。两请求预读均未命中，后者在 `record_in` 立即 flush 就遇到 `uq_run_submission_tenant_key_endpoint` 唯一冲突，当前仅包围 commit，落败方报 500。保持无键分支和入口、指针锁序。将回执写入和 commit 纳入同一冲突边界。回滚落败者临时会话、指针及关联变更，再由 `_find_conversation_replay` 按原租户、端点、键、指纹回读并验证用户、助手、入口和线程。匹配返回首会话，错指纹按原 409，缺赢家走原冲突，非目标约束错误不得伪装成功。未知提交结果按原身份核实。
2. Worker `POST /internal/tasks`。E 版 `TaskService.create` 可返回已领取的执行。内层 `record_in` 捕获冲突并返回赢家，外层却用执行当前状态组装响应并再次唤醒。复用外层保存点作为创建路径唯一冲突边界。首次回执的构造和 flush 统一留在提交服务，创建路径让回执唯一冲突传至外层。回滚本次保存点内的临时执行、事件、投递和关联，复用已有 `replay()` 校验指纹并返回赢家 `response_json`，不再调用 `commit_and_wake`。无赢家保留原异常，其他约束不得被吞。仅首次成功登记回执并提交后发送提示。其余 `admit` 调用保留串行化及原有冲突保护，回归计划、草稿、人工交互、执行和运行操作命令。已有执行尚无回执时，仍核实归属并按原规则首次登记回执，单独核对提示，不能把它当成重放。普通带路由请求在原执行读取中按租户、用户及路由 ID 投影目标指纹，插入遇冲突时复用已解析的路由 ID。复用首次冻结的超时和出站配置核对有效快照，禁止读取当前配置。无路由不投影指纹，保留原查重谓词和索引策略。
3. 先核纯修复版与 E 的成本变化及两个反例，首份回执与同键结果逐字段相等才能进入 SQL 阶段。不通过轮保留。不得用当前状态、内存对象身份或新增 SELECT 推断是否为首次。

**会话已被其他窗口使用时的创建重放。** 归属、指纹与未删除检查通过后，Runtime 的 `conversation_created_view` 用原会话身份、入口、创建时间和初始值投影回执。初始标题和最近 Run 为空，状态为 ACTIVE，序号为零，初始更新时间等于创建时间。只改变响应，不改写会话。Gateway 保留对空会话回执的校验。

WebChat 显式创建成功后照常刷新索引。若仍停在本次创建的会话，且索引显示已有 Run、目标不在索引中或索引加载失败，则按原 ID 读取详情和首屏历史。同一创建视图保留请求信号，用户切换后丢弃迟到响应。已确认的空会话无需额外读取。侧栏单独点击「重试」仍只读索引。

**再改读取。** SQL 优化只将上述未删条件从 `.is_(False)` 改为 `== sa.false()` 或文件已导入的 `== false()`。保留查整行、`scalar_one_or_none`、指纹、返回值和原异常。命中与未命中分别测，未命中候选依次为 2、2、3 块。不可将三种身份抽成一个通用查询。

- `POST /v1/runs` 保留预读、活跃状态预检、回滚释放连接、事务外取材料、`claim_in` 复查及当前执行核对。普通路径依赖部分唯一与冲突后回读，禁止按旧注释补一轮 advisory 锁。人工续跑仍先锁提交身份再复查，之后才锁原问题。`POST /v1/conversations` 仍走独立端点与原归属检查。SSE、最小响应、仅重放和已持久化拒绝沿原路径。
- `POST /v1/runs/cancel-active` 的 `ENDPOINT_CANCEL_ACTIVE` 分支始终按租户、键、端点与 `stop_submission_id(key)` 定位。`lock_identity` 与 `_stop_decision` 保留原位。软删、无效、已停止和没有活跃执行分别按原决定处理。先前记录存在时不能重选当前目标。
- `POST /internal/tasks` 先查首次回执，再在外层保存点内创建并记录响应。`TaskService.create` 仍先校验冻结材料、运行操作，再查执行。冲突不插入时回查执行，无赢家按原冲突处理。只有插入成功者写 QUEUED、按条件创建投递并关联 operation。创建路径的回执写入复用同一保存点。其余命令继续按 `admit` 的锁序。禁止用执行当前状态代替已有回执。

#### API-03 · Console 操作审计

`GET /api/v1/audits` 和 `AuditQueryService.list_audits` 保持入参、返回值与调用顺序。服务仍先 `resolve_view`、`_validate`，再依次 `count`、`page` 和 `_project_list_item`。API 按原开关决定是否查询 `filter_options`。不新增仓储入口。

| 解析后的条件 | 列表和总数 | 筛选选项 |
|---|---|---|
| operation，类型未指定或 RUN，`_where` 参数没有 `keyword` 和 `trace_id` | 仅 Task 执行投影在计数时省略回查，在页面按需回填。摘要仍前置。 | 开启时同样省去 Task 执行投影回查。出网分支另算。 |
| 同一视图和类型，存在关键词或指定追踪号 | 原投影先补齐可能影响筛选的追踪号。 | 完整投影，保留摘要和历史追踪匹配。 |
| operation 显式 EGRESS 或 CONFIG，或 detail | 保持现有查询和粒度。模型、工具类型按原规则进入明细。 | 沿用原逻辑。 |
| 单条详情、`AuditExportService` 导出、测试种子 | 详情按来源，`all_rows` 使用 `_EVENT_PROJECTION_SQL` 的四类明细。 | 不参与列表优化。 |

**一份投影定义。** 沿用 `_where`、`_list_source`、`_operation_source`。用同一个判断决定是否延后追踪回查，依据绑定参数名检查筛选依赖。`keyword` 空字符串不启用模糊匹配，`trace_id` 空字符串仍是精确条件。`filter_options` 另用自身清除两个筛选项后的参数判断。

1. 将 `_TASK_PROJECTION_SQL` 中查 `task_event` 的 LATERAL 及追踪取值拆为仓储内受控片段。完整与精简投影共用原有列顺序、主体、摘要和归属。完整形式沿用 `COALESCE(tx.trace_id, ev.trace_id)`，精简形式只取 `tx.trace_id`，省掉事件关联。选项也复用同一 Task 片段。SQL 只拼接代码持有的固定表达式，禁止替换成品 SQL 文本，所有请求值均绑定。
2. 保留 Task 摘要原逻辑及位置。依次取非空 `prompt`、非空 `text`、冻结数组中与 `tx.skill_id` 相符的首个 `key`，按现有 SQL 截 120 字符。缺字段、空数组和类型异常分别按原查询处理。无需新增校验、历史数据修理或请求前扫描。
3. `_operation_source` 内先过滤再按原归属聚合，保留 `UNION ALL`、配置行及独立出网。对同一来源定义分别执行原精确计数和原排序分页。空租户仍得 `([], 0)`，越界得 `([], 实际总数)`，不加空行或补计数。
4. 仅在精简分页语句中把已完成 `ORDER BY occurred_at DESC, audit_id DESC OFFSET :offset LIMIT :limit` 的页面作为派生表 `p`。在同一条 SQL 中 `LEFT JOIN LATERAL` 补追踪号。只有 `p.audit_type = 'RUN' AND p.task_id IS NOT NULL AND p.trace_id IS NULL` 才查同租户、EXECUTION、同 `task_id`、未删、追踪号非空的事件，按 `seq` 升序取一条。共用原查找片段，租户使用绑定参数。禁止按 `audit_id` 猜来源、借用关联 Run 或回读整张执行表。
5. 最外层仅将追踪列改为 `COALESCE(p.trace_id, ev.trace_id)`，其余列来自 `p`，按原两键再次排序。执行字段为空字符串时不回退。无匹配事件时保留空值。禁止 Python 按行发查询。

**出网归属。** 默认 Run 只统计命中筛选且 `task_id IS NULL` 的请求。仅 RUN 类型按归属统计全部 Run 请求。Task 行始终按本次执行的全部未删请求统计，执行结果不被请求失败覆盖。两个 ID 即使相同也分开。未并入命中执行的请求按 `_group_egress` 分组，Task 优先，完全无归属时每条独立。组内取最新请求，受阻次数含 BLOCKED 和 DENIED，汇总状态优先级为 BLOCKED、DENIED、FAILED。保留单请求和操作行的字段显隐及下钻限制。

**另核出网分支。** `_EVENT_PROJECTION_SQL` 的 EGRESS 还会为关联任务查询历史事件。隔离库 128 个无直接追踪号的任务，各有一条事件、一次出网，页长 15。模拟仅延后 Task 回查，默认计数仍执行 128 次出网回查，分页还有 128 次出网及 15 次执行回查，分别命中 384 和 45 块。仅筛成功出网时页内执行回查为零，出网回查仍有 128 次。以上来自 `review/verified.txt`，不能将全部查找承诺为页大小以内。

先分开记录 count、page、filter_options 下各来源的实际循环与块数。无追踪依赖时再独立评估省去计数和选项中的出网回查。若分页也延后，必须保留筛选与分组、代表请求和原排序，在同一语句内按代表行的租户与 `task_id` 补齐。无任务时沿用 Run 追踪，有任务但执行缺失时仍按出网任务身份找证据，执行空串不回退。关键词、精确追踪、明细与导出保留原路径。若额外分支不能独立证明收益与等价，保留原出网查询并据实核算剩余成本。

**选项独立。** `include_filter_options` 关闭时不查询。开启时仍从全范围的投影清除资源和结果两个条件，用当前结果限定资源、当前资源限定结果，各自去空、去重、排序。保留服务端结果白名单。禁止从已分页或已归组的行推算。首页选项定制计划 38,066 → 29,806，通用计划 25,281 → 17,021。含选项仍为三条业务查询，关闭选项两条。

**修订后实测。** 在同一只读快照内进行 17 组分页对照，覆盖大小与空租户、首页、深页、越界页、时间、运行类型、状态、资源与结果交叉、关键词、追踪号及空字符串追踪号。总数、行值、次序和选项一致。页外异常样本也保留原报错。默认首页另做 12 轮同连接正反顺序配对，含一轮预热。第 2～5 轮定制计划三句合计执行时间中位数约 249 → 238 ms，第 6～12 轮通用计划约 118 → 106 ms。仅为本机 SQL 时间。关键词和追踪号路径保持原查询，不计收益。

#### API-04 · 三个任务列表入口

`GET /api/v1/tasks` 经 `GET /internal/admin/tasks`，本人和 Gateway 经 `GET /internal/tasks`。保持 `TaskService.list(...) → tuple[list[TaskExecution], int]`。SQL 优化不改变返修后的 HTTP 字段、默认页大小、`TaskService.detail` 与文件授权。

内置 WebChat 列表请求带 `include_agents=1`，复用已鉴权的助手集合，不能从当前页任务反推权限。分别测真实页面请求和不带该参数的服务契约。选定助手的请求明确被拒时，丢弃该范围的行、待处理正文、徽标和提交态，旧请求不能回填。普通网络异常保留当前可见页并允许重试。Console 名称批查使用同租户标识，列表选择后复用已有名称，深链单验补齐。筛选框搜索及续页与任务分页分别计数，禁止把漏掉后页用户当作减少请求的收益。

1. 只在原位置构造一次 `conditions`，分页和 `_TASK_COUNT` 共用。保留 `_task_scope` 的租户、未删、状态、触发方式、单助手、授权集合及后台限定，叠加调用者、Skill、计划、UUID 文本包含、创建与到期区间。短 ID 仍用去首尾空白后的 `ILIKE` 绑定，保留原通配符语义。
2. `caller_actor` 仍优先于请求中的 actor。Gateway 无授权助手时直接空页，越权指定助手保持原拒绝。后台限定仍为即时、无计划、无父任务且来源 Run 非空。本人查询和管理列表不套用这个限定。
3. 把 `_LIST_COLUMNS` 的现有映射属性保留成单一元组。内层 `select(*列元组, TaskExecution.execution_snapshot_json)` 只携带展示必需列和快照引用，先过滤，按 `create_time DESC, id DESC` 排序并分页，构造命名子查询。外层 `aliased(TaskExecution, 子查询)` 使用同一元组按属性键映射到别名，`load_only(..., raiseload=True)`。只在外层 `with_expression(别名.list_skill, _LIST_SKILL)`，保留 `populate_existing=True` 和外层同一排序。替换现有 `_TASK_PAGE` 构造，避免重复大列清单。
4. 以下为补充同刻次序前的测量，改动后另见 [TASK-021 复验](database-sql-performance.scenarios.md#task-021-返修复验)。本机 SQLAlchemy 编译已确认 `_LIST_SKILL` 适配内层别名，只有一次执行表引用。定制、通用计划各对照管理首页、本人首页与深页、空授权、后台首页，10 组逐行同序。管理首页列表单句 19,619 → 399，个人深页 18,688 → 1,522。既有 38 组 SQL 对照另见 PRD。正式集成须再核对返回列、别名、同时间行、DTO 以及构造查询的应用 CPU。
5. 新会话列表不能加载完整快照，直接访问未选列应触发 `raiseload`。同一会话已读详情后，现状和候选中的对象都可能保留已加载快照。两种顺序均验证列表只用 `list_skill`，详情仍完整，不强行清理会话中已有的对象。`_FIRST_SKILL` 继续取首项，勿套用审计的 Skill ID 匹配。本地只读对照已核管理首页、本人首页、本人深页和空页的 `list_payloads` 结果，非空页另验证未加载保护和同会话列表、详情、再读列表。
6. `_TASK_COUNT` 和 `page_progress/_PAGE_FACTS` 保持原样。非空页业务查询共三次，空页两次。只计直接子项及终态数，按原当前输出条件合并本行与直接子项文件，父子同页不得把孙项上报给祖父。保持部分失败、等待、错误及无文件的原表示。

#### API-05 · 四个独立的有条件候选

仅评估以下查找中的未删谓词。均先在真实入口记录调用频率和完整成本，单条计划不足以采纳。

| 位置 | 现有证据 | 进入条件和保护边界 |
|---|---|---|
| `infrastructure/runtime_snapshot_store.py:insert_shared` | 无锁读取 203 → 3 | 实测同租户同内容并发冲突、删除竞态、异内容冲突与清理。保留插入兜底、FOR KEY SHARE、逐列和摘要校验、原有有界重试。 |
| `application/async_tools/control_dispatcher.py:_fail_submission` | 续跑定位 139 → 3 | 真实拒绝和提交不明分别测。保留 `_locked` 复核租约、原操作失败、条件取消、失败事件及同一事务将原租户和 Run 的已有续跑行置为就绪。 |
| `application/run_deadline.py:expire_runs` | 空扫 65 → 2，通用 121 → 121 | 既有全租户维护扫描，保留 `ACTIVE_STATUSES` 四态、PG 时钟、`deadline_at, id`、原批量与逐行锁后复核。看空扫、有到期、并发完成和坏行的整轮成本。 |
| `application/learning_scheduler.py:LearningSupervisor._tenants` | 123 个租户，121 → 14 | 所有未删 Run 的租户去重并排序，含只有终态的租户。先枚举再查开关，核开启、关闭、失败混合时的整轮成本和结果。 |

#### API-06 · WebChat 跨会话文件

`application/webchat_artifacts.py:resolve_webchat_artifact` 仍依次核对目标会话与入口、产物归属、跨会话发布、来源用户和助手、`_reference_at` 指定版本。仅评估 `_assert_published`。保留租户、目标会话、事件类型、产物、未删、`payload_json` 校验值与 `LIMIT 1`，原会话直取与任务中心下载各走原授权链。

先测未删谓词，定制计划命中 264 → 14，通用仍为 633。通用计划确有负担时再验证仅对代码所有的 `PUBLISH_EVENT_TYPE` 用 SQLAlchemy 带显式字符串类型的 `literal_execute` 渲染，实验为 14 块。不得直接拼值、固定请求参数或指定索引。实测可选用 `ix_canonical_event_artifacts`，不以索引名判通过。若包括拒绝与文件校验的完整操作无稳定收益，保留原实现。

#### 契约与演进

修改上述内部读路径、会话冲突与回执投影、WebChat 创建后的回读和任务回执归属。维持封套、校验、错误码契约、事件、导出与存储格式。修复同键错误响应和重复提示。无新增 CLI、配置开关、外部接口或版本适配。

### 3.7 质量实现方案

#### 失败与副作用

并发修复复用原回执和事务，SQL 优化不引入写入。以下沿原事务边界验证，禁止以二次执行业务补偿读失败。未提交变更随原事务或保存点回滚，事务锁随事务释放，连接由现有会话生命周期归还。提交结果不明单独处理。

| 步骤 | 失败或中断时的事实和可观察结果 | 重试、证据、清理与恢复 | 验证 |
|---|---|---|---|
| 容量读取与发布 | 读取失败无新样本。发布中断可能已有部分指标更新。 | 原循环记 warning，关闭读会话，下一拍重新取数，不发布假零或额外补采。 | TC-01 |
| Run 预检与取材料 | 预检事务已结束，材料失败时还没有本次新执行。并发请求可能已经提交。 | 重试带原身份复查。已有拒绝按原回执处理，不将暂态错误写成终局。 | TC-02、S-01 |
| 创建会话、受理或续跑落库 | 插入、首事件或提交冲突。未提交执行不能被当成赢家。 | 处理已知失败时丢弃本次入站批次并回滚，覆盖回执 flush 及提交，按原端点查赢家、核主体与指纹，同验入口指针回滚。缺赢家保留各入口原错误。 | TC-02 |
| 附件入站提交回执丢失 | 文件可能已发布，数据库提交结果不明。 | `verify_inbound_commit` 在新短事务核对原提交、Run、用户、会话、首序号及整批文件。缺证告警并保留文件，不发成功或终局拒绝，不擅自删除。 | TC-02 |
| 受理成功后 SSE 断流 | 回执和部分事件可能已持久化，断线不等于执行失败。 | 同键重放首次决定，按原事件水位追尾，关闭旧订阅，禁止新建执行。 | TC-02、S-01 |
| 停止裁决提交后丢响应 | 原目标可能已结束，新执行可能已开始。 | 用原命令锁身份并查含软删的原决定，保留无目标决定。缺证按原规则返回，不把重试投向新执行。 | TC-02，仅 IM 命令 |
| Worker 创建执行、事件、投递、操作关联 | 任一写失败可能仅有未提交变更。 | 原保存点和事务负责回滚。唯一冲突回读，缺执行沿用冲突错误，禁止补发排队事件或投递。 | TC-03 |
| Worker 首次回执写入 | 保存点内冲突可能是并发提交，也可能是其他约束错误。 | 创建方保存点回滚后只对目标冲突回读，核指纹并返回持久化响应，不提示。无赢家传播原异常。 | TC-03 |
| Worker 提交后唤醒或响应失败 | PostgreSQL 可能已有可领取任务。 | `commit_and_wake` 先提交再发提示，保持原轮询恢复。同键核对回执，禁止重新排队或双写。 | TC-03、TC-10 |
| 审计查询、选项读取 | 参数冲突直接拒绝，列表成功后选项仍可能失败。 | 关闭只读会话，整次请求按原错误返回，页面保留已加载数据供重试，无伪空页和部分成功。 | TC-04、TC-05、E-02 |
| 任务页、计数、进度、上游补齐 | 任一步失败不能得出总数为零或无文件的结论。 | 保持原入口错误及已存在的降级策略。重读时重新核权，不补写、不逐项重查。 | TC-06、TC-07、E-03 |
| 快照插入与引用 | 竞争者可能已提交相同内容，清理也可能先完成。 | 依旧锁定并逐列核对，行消失沿用有界重试，冲突明确失败，回滚释放锁。 | TC-08 |
| 控制提交失败结算 | 外部提交可能成功。过期持有者不得提交本地结果。 | 复核租约。明确拒绝与未知分开，未知保留取消命令，失败事件和就绪标记同事务。失败沿原发件记录恢复。 | TC-08 |
| 到期结算及提交后通知 | 单行事务中取消操作、释放准入、终态、事件与等待收尾必须一致。通知失败可能已经提交。 | 单行失败记录并继续下一行，后续重新锁定判定。已提交终态依靠追尾补查，禁止重复释放。 | TC-08 |
| 学习枚举、取设置、执行租户处理 | 设置读取在租户处理的异常捕获之外。已经完成的租户事务可能已提交。 | 枚举或设置失败沿外层循环记录并下轮再试。租户处理失败用原告警、计数与隔离，保留已提交事实。 | TC-08 |
| 文件解析、读取与交付 | 授权失败不读字节，存储或校验失败不得返回其他文件。 | 保留原错误与资源释放，重试重新核实主体、发布及版本。禁止输出存储键。 | TC-09、S-06、E-04 |

#### 并发与一致性

- 维持既有事务隔离。Run 预检、外部读取和回到事务之间，执行或待答问题可能已换。保留二次查重、原问题身份和锁后校验。用两条独立连接控制赢家提交、落败、回滚和回执丢失，验证只产生一次业务副作用。Worker 创建不经过普通命令锁，分别覆盖首个执行刚排队和已领取。
- 审计保持 READ COMMITTED 下计数、列表、选项各自的语句快照。并发提交可能导致不同语句看到不同结果。页后补追踪必须留在分页语句内，不能再开一次查询。用屏障控制插入或软删，核对每个快照允许的结果。
- 任务页、计数和进度仍分语句，期间任务可能完成。按原时间点核对，禁止加读锁或扩大事务。固定样本按创建时间、完整任务 ID 双倒序独立计算预期，逐页核对顺序与成员。唯一排序可消除同刻并列歧义，跨请求的新增或删除仍可能改变偏移分页的边界。
- 后台候选读取后不能据旧行直接结算。快照冲突保护引用，控制命令复核当前 owner 及租约时间，到期逐行加锁复核，学习沿用 leader。授权与文件读取间原有校验均保留，不缓存授权结果。

#### 测试与可执行回归建议

以下为实现时的增补与复用计划。现有测试覆盖部分行为，下列新增断言待实现。使用 `tests/agent_runtime/test_read_path_query_rewrites.py` 的捕获方法核对 SQL 形态，性能结论来自正常规划下的实测。小样本不强制特定索引名。

| 编号 | 测试锚点与必核数据 |
|---|---|
| TC-01 | `test_runtime_capacity_metrics.py` 的 `capacity_db`、`_seed_capacity_rows`。两租户、空集、四活跃态与终态、软删、缺排队时间、两个队列、记忆三态含未来重试和未过期运行、故障后恢复。数量严格相等，等待值按同一数据库时点比较。 |
| TC-02 | `test_run_idempotency.py`、`test_runs_api.py`、`test_capacity_webchat_upload_runtime_api.py`、`tests/gateway/test_stop_integration.py`。通过真实 HTTP 和两个数据库连接控制建会话请求都在预读时未命中，分别在 flush、commit 注入冲突，验首会话 ID、指针、回执各一，另验无键、异指纹、赢家撤回及非目标约束。会话已被使用时逐字段核对创建回执，检查实时状态未回滚及已删会话拒绝。用 `test_capacity_webchat_history_sidebar.py` 验证原键重试后显示历史并保留视图信号。WebChat 复用同一消息键与 message_id 断流重入，核首事件、完整终态、附件整批唯一、撤权、续跑与已拒绝。另用受控 IM 入口重放 /stop，覆盖丢回执、原决定软删、原无目标后有新 Run，不重选。 |
| TC-03 | `test_submission_idempotency.py`、`test_task_service.py`、`test_task_handoff.py`。双连接控制 B 预读未命中，A 提交后分别保持排队、先被领取，再放行 B。核 B 与串行重放等于 A 的整份回执，均为 QUEUED，启用提示时仅发一次。另测不同指纹、租户、端点、软删重建、保存点异常、赢家不可见、提交后提示失败。回执、执行、QUEUED、投递与关联分别核账。 |
| TC-04 | `test_audit_query_api.py` 现有投影与分组种子。构造 Run/Task 同 UUID、双归属请求、无归属、同时间、单条与混合失败、执行失败与请求失败相反、空页、超页和并发插入。逐列逐序比较含可选字段，核查询次数。 |
| TC-05 | 同文件及 `tests/acceptance/audit_observability/`。只匹配摘要、冻结 Skill 非首项、空与缺失 trace、异租户事件、仅历史事件命中、时间端点、关键词加追踪号、资源与结果交叉、开关关闭、故障、明细及导出。加入缺失、空数组、非数组技能的对照。先验无关键词无追踪条件的首页边界和深页，再验搜索。按 API-03 的 128 行反例分别记录执行、归组出网、独立出网的语句及计划，覆盖执行缺失、空串与多个历史事件。 |
| TC-06 | `test_async_task_center_read.py` 的 `_seed_background_tree`、`seed_operation`，以及 `test_task_service.py`、`test_admin_tasks.py`。比较三入口过滤、页首尾、深页、越界、同时间跨页、父子孙和大 JSON。首条游标返回列无完整快照，保留未加载保护、两种读取顺序和原字节断言。 |
| TC-07 | `test_admin_tasks.py`、`test_async_task_center.py`、`test_task_handoff.py`。真实服务核 WebChat 伪造用户或租户参数不能扩权、缺失或错会话上下文、助手与状态交叉及撤权后文件请求。核本人身份覆盖、不同用户和租户、空及撤权助手、后台限定、管理和本人差异、部分失败、当前版本输出及读取失败。 |
| TC-08 | `test_snapshot_sharing.py`、`test_capacity_webchat_reply_generations.py`、`test_run_deadline_deleted_conversation.py`、`test_learning_scheduler.py`。按 API-05 分开增加并发和故障用例，核锁等待、续跑事件、重复释放、唯一结算、启停及失败隔离。 |
| TC-09 | `test_capacity_webchat_artifact_resolve.py`、`test_capacity_webchat_artifact_download.py`。同一 artifact_id 在源会话有可读 v1 与 v2，另一目标只发布 v1。验源 v2、目标 v1 成功，目标 v2 拒绝。仅构造不存在的校验值或复用源会话都无法验证发布边界。另测长短会话、错主体、撤权、删除、内部留档、字节不符及发布缺失，拒绝时核无越权字节。 |
| TC-10 | 单项在隔离栈核对受影响入口的一对小样本，合版执行完整成对负载，使用 `tests/capacity/metrics.py`、`loop_comparison.py`、`report.py` 及已有数据库采集方法。真实 Redis 故障与正常窗口分开，真实 HTTP 覆盖 Runtime、Worker、Gateway、Console。 |

在仓库根目录使用项目隔离夹具，保持共享库逃生开关关闭。下面列出可直接复用的回归入口，新增用例落在对应套件内。依赖缺失导致的跳过不能记为通过。

```sh
uv run python -m pytest -q tests/agent_runtime/test_runtime_capacity_metrics.py tests/agent_runtime/test_run_idempotency.py tests/agent_runtime/test_runs_api.py tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py tests/gateway/test_stop_integration.py
uv run python -m pytest -q tests/gateway/test_capacity_webchat_gateway_admission.py tests/gateway/test_capacity_webchat_gateway_sse.py tests/gateway/test_capacity_webchat_gateway_chat_auth.py tests/gateway/test_capacity_webchat_webchat_resource_api.py tests/gateway/test_capacity_webchat_upload_gateway.py tests/gateway/test_msswweb_surface.py
uv run python -m pytest -q tests/agent_worker/test_submission_idempotency.py tests/agent_worker/test_task_service.py tests/agent_worker/test_admin_tasks.py tests/agent_worker/test_async_task_center_read.py tests/agent_runtime/test_task_handoff.py tests/gateway/test_async_task_center.py
uv run python -m pytest -q tests/console_platform/test_audit_query_api.py tests/acceptance/audit_observability/
uv run python -m pytest -q tests/agent_runtime/test_snapshot_sharing.py tests/agent_runtime/test_capacity_webchat_reply_generations.py tests/agent_runtime/test_run_deadline_deleted_conversation.py tests/agent_runtime/test_learning_scheduler.py
uv run python -m pytest -q tests/agent_runtime/test_capacity_webchat_artifact_resolve.py tests/gateway/test_capacity_webchat_artifact_download.py tests/architecture/test_import_direction.py tests/architecture/test_im_gateway_boundaries.py
```

#### 性能设计

设 N 为原条件候选行数，K 为页大小，D 为偏移量。任务页仍可能扫描 N 行或跳过 D 行，精确计数仍覆盖整个范围。目标是把任务列表快照 JSON 提取限制在至多 K 行。审计保留完整匹配和分组，默认查询仅 Task 执行分支的页后回查目标为至多 K 行。按 API-03 分开核对出网历史回查、完整查询及选项的实际循环次数。容量查询工作量取决于可用索引和活跃记录分布，不承诺恒定成本。

**开发验证。** 2026-12-28 调整。单项保留相关声明测试、真实边界、SQL 等价与计划，选择受影响的最小完整业务路径。普通请求每类每侧 32 个计时输入，按同一预热条件独立克隆 A 和 B 各一次。保留必要的准备、竞争和拒绝路径。采样周期、锁与故障事务按原业务语义复现，不加速时钟。按下列第 1、2、4、5 条核账。只报告观测值、差异和风险，不算尾分位、置信下界或正式防退。成功数、授权、结果、副作用或核账有误立即阻断。小样本不能计入正式轮次。

**合版验收。** TASK-018 负责 Worker 真实调度，TASK-019 使用同一组合核全部 P0 和纳入的 P1，执行以下完整流程。保留 004 同版噪声，条件变化的入口重新校准。独立复算只读已采样本。同一计划下已经核实且两侧版本、种子、环境、仪器、顺序和输入完全一致的整对可复用。中断或缺失只补受影响的整对，保留旧记录。业务失败和回退不得通过补跑替换。

**测量阶段。** PRD §2.3 和[基线报告](../../../../../.data/acceptance/database-sql-performance/archived-test-reports/database-sql-performance.baseline.md)保留 E 版单边诊断。先按 E 版、场景返修后、并发修复后三个版本分别复核受影响入口，冻结最后一个版本。报告分别标注客户端、Gateway、Runtime、Worker 和 Console 的实际变更。每一项 SQL 使用该版作为共同对照。环境、镜像、依赖或口径变化时同步重测对照和候选。本文 AB 表示先基线后候选，BA 表示反向，与前期版本代号分开。

| 入口 | 需要独立保留的完整计量窗口 |
|---|---|
| FEAT-01 | Runtime 启动稳定后依次取空闲、排队、积压，记录副本数、成功采样次数、每轮和每秒成本。 |
| FEAT-02 | Run 和 Task 各自的首次、重放、冲突。Task 单列无执行、已有执行无回执，回执已命中时不应查询执行。计入提交和提示。会话创建首发、重放、同键竞争独立测。 |
| FEAT-03 | 按浏览器的默认操作首页、筛选、翻页计量，覆盖总数、页面、选项开关、空与异常结果。 |
| FEAT-04 | 管理端、本人、后台任务各分首页和深页，计入实际身份验证、上游补充查询、计数、进度、HTTP 与响应组装。 |

1. **冻结对照。** 从同一纯修复提交构建对照 A 和本阶段候选 B。单项只构建对应改动，正式验收使用锁定的合版。记录提交、安装包、镜像、迁移、索引、统计信息、资源、池、预热、时区、请求节奏与样本分布。每轮独立克隆同一种子。核对容器及子进程实际加载的 SDK。开发历史统计混有旧版，不参与收益计算。
2. **SQL 对照。** 捕获实际 ORM 与参数类型，在同一只读快照先核结果再看计划。沿用 `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)`。预备语句按自动模式核长连接与大小租户交错，再在测试事务分别测定制、通用计划。复现本地口径时同参自动规划 10 次，另两组预热一次各测三次取中位数。保留实际行数、循环、过滤量、排序、临时块、计划次数和执行时间。带锁、写入和提交失败均在隔离库用真实事务单测。
3. **放大样本与反例。** 审计从当前规模放大到十倍，分别放大历史事件数、摘要宽度、同一执行出网数和同时间密度。常规和受限 `work_mem` 分别测。本地 1 MiB 下原版与最终候选首页三句临时读均为 332 块、写均为 166 块，另测大样本。Worker 比较大小快照、首末页、页大小上限、偏移 2,200、空授权与大量并列。采样分空租户、终态大历史、跨租户活跃倾斜和积压。提交分首次、重放、异指纹和并发同键。P1 以实际命中频率乘单次成本解释整轮变化。
4. **按输入核账。** 计划数、实际发起、正确、意外失败、超时、重试、重复副作用逐条对齐。复用 `tests/capacity/loop_comparison.py:completed_once` 验证首次完成的 Run。新任务受理核回执、执行和 QUEUED 各一，执行至终态的试验另核领取、完成、租约。重放必须等于原决定且没有新增执行、回执、事件、投递或提示。拒绝按预期 HTTP 和业务码匹配且无副作用。普通查询含合法空页按内容、权限、总数、顺序正确计。后台只计成功发布且全部指标相符的周期。各类独立分母，失败的同窗成本全部保留，零正确不除，任何异常或漏发阻断采纳。
5. **窗口和分项。** 复用仓内 PG 监测。窗外预热，业务池空闲后让涉及的每个业务连接刷新自身统计，或确认全部归还再关池。监视连接在独立管理库。对齐实例、库、重置时间、活动连接、空窗、顶层语句调用和块数。只在监视连接等待可能错窗。差额不可解释时整窗排除并复测。单位逻辑块为 `pg_stat_database` 命中加读入增量除以本类正确数。后台另除以实测秒数，不用高频循环外推。顶层 `pg_stat_statements` 单列规划、执行与块数，不叠加子节点。分列实际存储读写、临时块、WAL、应用与 PG CPU、内存峰值、连接持有、锁等待和 Redis 开销，缺项写明，内存盘不能证明物理 IO。
6. **合版正式样本与顺序。** 下列为本次拟定的正式验收下限，采样前写入清单，不按候选结果追调。先做至少 6 对相同版本、独立克隆的 A/A，按场景与指标记录成对相对差绝对值的 P95 作为噪声，零基数用原单位。随后至少 6 对独立 AB/BA，两个顺序各至少 3 对。空闲、低速、小批、固定放行和突发积压按相同节奏分窗，计至最后一条完成。新建写入按批次同位置比较，禁止把持续增长的前后窗口当成版本差。保留预热、异常及排除理由。
7. **尾部与判定。** 每个入口、负载和版本分别累计正确样本，P50、P95、P99 最少分别为 100、400、2,000，按最近秩计算，首段和完成分开。后台低频按周期和秒，不以两拍推断尾部。样本不足只报观测值。以每对完整轮次为重采样单位，按顺序分层、有放回抽样 10,000 次，固定并记录种子。每次重算单位成本、吞吐及合并分位数的改善比例，耗时和成本取基准减候选，吞吐取候选减基准，均除以基准。以改善分布第 5 百分位作单侧 95% 下界。必降与防退场景按 PRD §2.3 执行。大样本 WebChat 后台任务按第 148 页、偏移 2,205 与首页分别核算。必降项须两序均降且下界高于同版噪声。防退项两序均无重复下降且下界不低于负噪声。成功率和正确性不可放宽。噪声不稳定、顺序敏感、分项不足或成本转移时不得宣称通过，定位后重做对照或放弃候选。撤回单项后重测合版，不加运行时 SQL 切换。

**Worker 独立回归。** 沿用[重测报告](../../../../../.data/acceptance/codebase-simplification/archived-test-reports/codebase-simplification.worker-baseline.md)和[原始窗口](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.worker-baseline.zip)的 E3、E6。4 个 Worker 各 1 核、2 GiB、8 槽，克隆 0073。依次 8 条预热、10 秒空闲、16 条低速、32 条满槽、48 条固定放行、64 条积压。逐窗按 PRD §2.2 对照，计至最后完成，核对一次领取、一次完成、输出、工作区与零残留有效租约。固定放行为 738.46 块/成功、1.385 条/秒、完成 P95 29.22 秒。空闲为 1,357.11 块/秒。该实验预置任务由到期时间放行，未经过 HTTP 创建及提交唤醒。两轮只用于回归对照。前期 C 与 E 的差异单列，不给本期查重或列表归因。

#### 可靠性、安全性与可观测性

沿用现有容量告警、阶段数据库计数、请求追踪、失败事件、调度错误、池等待和租约记录。原链路无明确证据时保留未知结果，授权失败关闭访问。测试在等待后续提交或提示时用有界条件等待，禁止用固定睡眠代替状态检查。SQL 骨架只取受控字段和操作符。采集仅留查询指纹、场景标签、数值和脱敏差异，排除用户输入、快照、文件正文、存储键、令牌和真实身份。

## 4. 部署与运维

### 4.1 部署架构

沿用现有四个逻辑部署单元。变更仅随对应 Runtime、Worker、Console 服务镜像交付。无需调整 Gateway、前端构建配置、资源额度或数据库参数。

### 4.2 发布与回滚

先独立验证两项并发修复并冻结修复版，再做单项小样本和合版正式隔离对照，覆盖修复版、候选版、回到修复版三段读取。SQL 回退保持并发修复。保留同一批业务行和回执，核对重放、文件版本和无重复执行。按服务独立发布。若出现越权、重放错目标、总数错误、额外文件、状态异常或可重复性能回退，停止放量，回退对应镜像或回撤该查询改动后重建。已提交事实保持原样，禁止回放写请求来修复读差异。

### 4.3 监控告警

沿用原服务告警与 NFR-01、NFR-02 的窗口对照。按服务、场景和成功口径核对查询次数、耗时、锁等待、临时文件、数据库成本和业务完成数。区分采集故障、空集合和真实队列下降。异常样本保留版本、分布、窗口、失败阶段及可复算分项。

### 4.4 数据迁移

不适用。复用已有回执、事务和约束，不改持久化格式。无 DDL、数据修正、回填、迁移脚本或双写窗口。回滚不需要恢复数据库。

## 5. 风险与依赖

### 5.1 项目依赖

[PRD v0.4 §2.2 至 §2.4](database-sql-performance.prd.md) 分开定义 Worker 回归、四组 E 版诊断与正式配对基线。需要隔离栈、相同依赖与可复算采样，名单和人工验收使用受控测试账号。无线上连接依赖。

### 5.2 评审优先核对的三项风险

| 风险 | 可能影响 | 判别与处置 |
|---|---|---|
| RISK-01 · 审计追踪回查移到页内 | 摘要、追踪依赖误判或同 UUID 归属错误造成漏行，宽行排序可能落盘。 | TC-04、TC-05、TC-10 对照逐列结果、页外异常、并发快照与临时文件，出现差异撤回。 |
| RISK-02 · 真实负载下读块未下降 | 混合参数转通用计划，跨租户活跃行放大，应用编译或锁开销转移。 | TC-01、TC-06、TC-08、TC-10 分入口长连接、固定放行、宽行和冷热分布重测。无整体正收益不采纳。 |
| RISK-03 · 原有保护被错误合并 | 误停新 Run、重复执行、页外数据泄露或取错文件版本。 | TC-02、TC-03、TC-07、TC-09 对照失败矩阵。提交身份、授权范围、校验值任何差异均撤回对应项。 |

### 5.3 未决问题

| 待确认事项 | 责任方 | 是否阻塞及确认方法 |
|---|---|---|
| 两处并发缺陷与锁规则 | Runtime、Worker | API-02 已修复并通过 TC-02、TC-03 的并发复测。004 复核成本与拟议规则，归档前保留原规范。 |
| P0 正式成本与分布 | 容量负责人、各服务负责人 | 四组已在修复后完成诊断采集。004 已冻结同版噪声，按 §3.7 在合版核全量配对及资源分项，完成前不作性能采纳。 |
| 旧任务 `skills` 形态 | Console、Worker | 本机未删样本为数组 2,528、缺字段 118，生产分布未知。根据页外异常反例保留原摘要处理。无需扫描生产或修复数据，实施后复测该反例。 |
| 并列时间顺序和宽行临时空间 | Worker、Console | 不阻塞方案评审。固定种子、跨页和高密度并列回归不能证明等价时暂停对应查询改动。 |
| P1 真实频率和完整收益 | Runtime、容量负责人 | 仅阻塞各自准入。没有代表性数据时冻结现状。 |

## 6. 需求追溯矩阵

场景编号指向同目录的[人工验收文档](database-sql-performance.scenarios.md)。TC 为拟实施的自动化或实测验证。当前阶段未分配 TASK，均待验证。

| 用户故事及需求 | 设计落点 | 自动化与实测 | 人工验收 |
|---|---|---|---|
| US-01 · FEAT-01 | API-01、I1 | TC-01、TC-10 | 仅自动化及采样 |
| US-02 · FEAT-02 | API-02、I2 | TC-02、TC-03、TC-10 | S-01、S-07、E-01、E-05、E-06 |
| US-03 · FEAT-03 | API-03、I3 | TC-04、TC-05、TC-10 | S-02、S-03、B-01、E-02 |
| US-04 · FEAT-04 | API-04、I4 | TC-06、TC-07、TC-10 | S-04、S-05、B-02、E-03 |
| US-01、US-02 · FEAT-05 | API-05、I5 | TC-08、TC-10 | 后台冲突和循环仅自动化及采样 |
| US-04 · FEAT-06 | API-06、I6 | TC-09、TC-10 | 纳入时执行 S-06、E-04 |
| NFR-01、NFR-02 | §3.7、§4.3 | TC-10、各专项原始窗口 | 用户感受单独观察，不代替性能核算 |
| NFR-03、NFR-04 | §3.4～§3.7、§4.2 | TC-01～TC-10 | 全部适用场景 |

## Spec Compliance Matrix

状态指设计采纳情况。下述 Delta 待下一阶段写入绑定 FEAT-02 的任务，本次不修改已接受规范。

**拟议 Spec Delta · 修改 `api/harness-api#RULE-api-002`**。原规则要求同键请求总是先取得事务级 advisory 锁。保留幂等头、规范化指纹、租户和端点、主体与关键参数、首次持久化响应、SSE 事件重放、异指纹错误及 Console 约束。普通 Runtime 会话、Run 与 Worker Task 创建使用部分唯一约束、原子事务和冲突回滚后核实赢家。需要先裁决目标或修改存量状态的命令保留同键事务锁、锁后复核和原锁序，含停止、人工续跑和现有 Worker 命令。Console 现有锁不变。

✅ 同键同时创建，落败方回滚后核对首次结果，只返回首份回执。停止先锁身份并复查旧决定。
❌ 以当前执行状态替代首次回执，漏接 flush 冲突，为所有读取增加锁，或将普通创建的无锁预读用于重新选择停止目标。

| Spec/Rule | 设计影响与落点 | 验证 | 状态 |
|---|---|---|---|
| `persistence/harness-data#RULE-data-001` | §3.5 保持未删谓词、标识、部分唯一和逻辑引用。 | TC-01～TC-09 | applied |
| `persistence/harness-data#RULE-001` | API-02、API-06 保持写入方及操作归属。 | TC-02、TC-03、TC-09 | applied |
| `api/harness-api#RULE-api-001` | API-03、API-04 保持封套、精确分页及错误。 | TC-04、TC-06 | applied |
| `api/harness-api#RULE-api-002` | API-02 保留端点身份、首次结果、异指纹冲突，按命令区分锁。 | TC-02、TC-03 | pending |
| `im/harness-im#RULE-im-006` | §2.4 共享会话和任务路由，保留通道、认证与通知边界。 | TC-02、TC-07、S-07 | applied |
| `ui/harness-ui#RULE-002` | API-03 保持操作归属、出网计数、明细及下钻。 | S-02、S-03、B-01 | applied |
| `time/harness-time#RULE-time-001` | API-01、API-03、API-04 保持数据库时钟、端点和时区。 | TC-01、B-01、S-04 | applied |
| `im/harness-im#RULE-006` | API-04 使用可信主体和助手范围。 | S-05、E-03 | applied |
| `im/harness-im#RULE-im-005` | API-06 保持已删会话不可见。 | TC-09、E-04 | applied |
| `im/harness-im#RULE-011` | API-06 保持产物类别边界与原核属。 | TC-09 | applied |
| `im/harness-im#RULE-008` | API-02 IM 停止不重选入口和目标。 | TC-02 | applied |
| `im/harness-im#RULE-017` | API-02 原有持久化拒绝继续重放。 | TC-02 | applied |
| `im/harness-im#RULE-018` | §3.7 保留原上传核属与整批提交验证。 | TC-02 | applied |
| `snapshot/harness-snapshot#RULE-snapshot-001` | API-04、API-05 冻结材料完整、共享内容复核。 | TC-06、TC-08 | applied |
| `snapshot/harness-snapshot#RULE-010` | API-03、API-04 沿用冻结的 Skill key。 | TC-05、TC-06 | applied |
| `worker/harness-worker#RULE-worker-001` | API-02、API-04 以 PostgreSQL 为执行事实，保留等待与唤醒。 | TC-03、TC-07 | applied |
| `worker/harness-worker#RULE-001` | API-02、API-05 保留操作身份、持久化回执、重复保护。 | TC-03、TC-08 | applied |
| `worker/harness-worker#RULE-003` | API-02、API-04 读取不改变投递意图和执行状态。 | TC-03、TC-07 | applied |
| `memory/harness-memory#RULE-memory-005` | API-01 只统计记忆任务，领取和写入权不变。 | TC-01 | applied |
| `arch/harness-arch#RULE-001` | §3.3 保留服务及共享包依赖方向。 | TC-07、架构测试 | applied |
| `arch/harness-arch#RULE-002` | API-04、API-06 不给 Gateway 引入数据库。 | TC-07、TC-09 | applied |
| `auth/harness-auth#RULE-auth-001` | API-04、API-06 保留既有授权范围与撤权检查。 | E-03、E-04 | applied |
| `logging/harness-log#RULE-log-001` | §3.7 复用告警、追踪及脱敏日志。 | TC-01、TC-10 | applied |
| `logging/harness-log#RULE-002` | API-03 保留任务追踪与外部业务追踪区别。 | TC-05、B-01 | applied |
| `secret/harness-secret#RULE-secret-001` | §3.7 测量结果不含密钥和敏感材料。 | TC-10 | applied |
| `test/harness-test#RULE-test-001` | §2.5、§3.7 使用隔离真库、Redis、HTTP 及人工浏览器。 | TC-10、适用人工场景 | applied |
| `test/harness-test#RULE-002` | §3.7 两步状态按后续事实有界等待。 | TC-02、TC-03、TC-08 | applied |
