# PRD：Runtime 数据库 IO 优化与 Redis 控制面

## 1. 文档控制

PRD-20261216-01 · v0.1 · 2026-12-16 · 草稿

生产基线：PG 8C/16G/500GB NVMe、1 primary + 1 standby，PG 连接上限 1500；Redis 6 节点（3 master + 3 replica）2C/4G/50GB NVMe。线上用户少，允许排空后直接升级，不做双写与兼容层。现有进程池最大 160 条连接，远低于 PG 上限 1500，连接数不是当前瓶颈；连接数缩减（PgBouncer/缩池）暂缓，不在本需求范围。

## 2. 背景与目标

### 2.1 生产环境与当前链路

生产环境：

- PG：8C/16G/500GB NVMe，1 primary + 1 standby。
- Redis：6 节点（3 master + 3 replica），每节点 2C/4G/50GB NVMe，按 Redis Cluster 使用。
- 线上用户少、流量低；允许排空后直接升级，不做双写和兼容层。连接数缩减（PgBouncer/缩池）暂缓。

仓库基线的连接结构：Runtime 8 副本（每 Pod 1 进程）、Console 1 Pod × 4 worker、Agent Worker 4 副本，共 16 个持库进程；默认每进程 `pool_size=10`、`max_overflow=0`，理论 PG 连接上限 160，且随 Runtime 副本数/HPA 线性增长（`deploy/k8s/base/*.yaml`、`packages/common/src/muad_common/settings.py`）。三个持库服务都启用 `pool_pre_ping=True`（`apps/agent-runtime/src/muad_agent_runtime/infrastructure/db.py:20`、`apps/agent-worker/src/muad_agent_worker/infrastructure/db.py:14`、`apps/console-platform/backend/src/muad_console_platform/infrastructure/db.py:14`）：每次从池中取出已有连接都会额外执行 `SELECT 1`。代码约有 120 处 `async with session_factory()()`/短 Session 调用，单个 Run 生命周期的准备、模型调用、事件、追尾、取消探测、终态会触发几十次 checkout，每次还伴随事务 BEGIN/ROLLBACK 往返。

当前 Run 对话链路的存储操作分布：

- 受理：幂等预检、会话/活跃 Run、策略投影、Run/Snapshot/Submission/事件/用户计数在 PG 同一事务；提交后 Redis `PUBLISH` 唤醒追尾。
- 执行：PG claim/续租；每次模型调用 `select` → `reserve` → `ensure_lease_held` → 心跳 `renew` → `settle`，分别访问 PG 的 `model_dispatch_state`、`model_capacity`、`model_call_lease`；事件走 `EventBatcher` 批量写 `canonical_event` 并更新 `conversation.last_seq`；取消每 Run 定时查 Redis `EXISTS`，未命中按间隔查 PG；审计写入独立短事务。
- 追尾：`EventTailHub` 从 PG 分页读 `canonical_event` + `conversation.last_seq`，事件提交后 Redis Pub/Sub 发唤醒提示，休眠订阅者每 5s 由进程级批量水位查询兜底；每个订阅者在空批上还会查一次 PG 判断 Run 终态。
- 终态：一个 PG 事务里更新 Run、释放准入计数、写终态事件、关闭 submission、写通知/投递、更新会话活动时间、入队记忆提炼，之后 Redis 唤醒与通知发布。
- 历史：`conversation` / `canonical_event` / `artifact` 分页查询，每次对话轮次由 `DbBackedContextBuilder` 读取历史事件并拼装上下文。

### 2.2 问题与现状分析（代码证据）

#### A. 后台轮询与空转扫描（8 个 Runtime Pod 各自执行）

`main.py:420-460` 在每个 Runtime Pod 同时启动 continuation、late results、memory、learning、learning jobs、deadline、control、reaper、execution slot、delivery、capacity metrics、retention 等循环。线上低流量时仍持续发生：

- `ContinuationPump` 每秒调用 `claim_continuation`（`application/async_tools/continuation_pump.py:62`）：无 `run_id` 时按 `status=CREATED/WAITING_TOOL` + snapshot/submission/continuation EXISTS + `ORDER BY update_time, id` 挑选，没有匹配的 partial index；随后对最多 128 个候选逐个 `_claim_one` 开新事务（`application/async_tools/continuation_service.py:368-406, 467-525`），每个候选又重复锁 conversation、锁 run、读 continuation。
- `LateBackgroundResultPump` 每秒查 `ToolResultInbox.late=true AND materialized=false`（`application/async_tools/materialization.py:287-314`），但现有 `ix_tool_result_inbox_ready` 的 partial 谓词是 `materialized=false AND late=false`（`infrastructure/models/async_tools.py:138-145`），查询用不上索引，`tool_result_inbox` 增长后变成反复扫描。
- `MemorySupervisor` 每秒执行三条清理/领取查询（`application/memory_supervisor.py:78`）：`MemoryJobs.claim` 无 tenant 谓词且 `ix_memory_job_claim` 以 `tenant_id` 开头、partial 仅覆盖 `PENDING/RETRY`，还漏掉 `RUNNING lease_until` 过期分支（`application/memory_jobs.py:113-127`、`infrastructure/models/runtime.py:1084-1090`）；`expire_memories` 查询无 tenant 谓词，`ix_user_memory_expiry(tenant_id, expires_at, user_id)` 用不上（`application/memory_expiry.py:20-36`）；`expire_confirmations` 同因，`ix_memory_confirm_expiry` 以 `tenant_id` 开头但查询无 tenant（`application/memory_confirmation_expiry.py:24-44`、`infrastructure/models/runtime.py:563-569`）。
- `ControlDispatcher` / `MessageDeliveryPump` 每秒每 Pod 各开一次 session；delivery pump 即使无投递也先 `database_now` 一次再查（`application/message_delivery_pump.py:247-318`）。
- `_retention_loop` 每 30s 在所有 Runtime Pod 上重复执行（`main.py:440-455`、`application/channel_retention.py:523`）。`cleanup_stream_replay` / `cleanup_visible_history` 按 `CanonicalEvent.create_time` 排序筛选，`cleanup_notifications` 按 `ChannelNotification.create_time` 筛选，但事件/通知表没有单独以 `create_time` 为前导的 partial index（`application/channel_retention.py:300-390`），表增长后每个 30s 都扫全表/全量索引；reaper、deadline、execution slot、capacity metrics 等同样每 Pod 重复。
- SSE `_tail_stop`（`application/run_service.py:4660-4695`）：每个订阅者在空的 caught_up 批次上打开 session 查整行 `RunRecord`，空闲追尾每 5s 产生一次空批；按 800 条活跃流估算约 160 次 `SELECT run_record`/秒。
- 取消探测（`application/executor.py:950-959`、`application/run_service.py:1208-1216, 3407-3423`）：每个 Run 每 1s 查一次 Redis `EXISTS`；Redis 未命中时每 5s 走一次 PG fallback，执行 `SELECT RunRecord` + `SELECT clock_timestamp()` 两条 SQL。600 个运行中 Run ≈ 120 次 session 检出/s + 240 条查询/s，还叠加 `pool_pre_ping`。

#### B. 模型调用控制面热行与多事务写放大

每次模型调用经过 `ModelAllocator._select`、`ModelCapacityService.reserve`、`ensure_lease_held`、`renew`、`settle`（`application/model_allocator.py`、`application/model_capacity_service.py`、`infrastructure/model_capacity_store.py`、`infrastructure/model_dispatch_store.py`），固定产生约 15–25 条 PG SQL、3 个短事务，反复更新少量热行：

- `model_dispatch_state`：dispatch CTE 对 `(tenant, model, policy_hash, deployment)` 行做 `FOR UPDATE` + 计数；
- `model_capacity`：每次调用 `ensure_capacity_row`（INSERT ON CONFLICT DO NOTHING）+ `try_admit_capacity` UPDATE + 结算时 ensure + release UPDATE，KEY 与 QUOTA_GROUP 两个维度各来一遍；
- `model_call_lease`：读 attempt、插入租约、写状态、续租/结算，另有遗留冗余读取（如 `read_lease` 后又 `lock_attempt`）。

历史容量压测的 `pg_stat_statements`（非生产实测，仅作量级参考，`scripts/capacity/ANALYSIS.md` §0.17）：1000 用户稳态下 `model_capacity` INSERT、dispatch CTE、两条 inflight UPDATE 合计约 207s SQL 时间，事件 INSERT+UPDATE 仅约 5s；Run 租约续租 UPDATE 约 87.5s。多个调用在单一 Key/Group 热行上串行等待，已出现过 `transactionid` 排队和 convoy；历史 A/B 也证明加池、PgBouncer、加 Pod、关同步提交都不能解决该结构问题。

#### C. 非 HOT 更新与重复写入

- `conversation` 在每次事件写/批次分配 `last_seq` 的同一 UPDATE 中更新 `update_time=now()`（`application/run_events.py:198, 258`、`application/event_batcher.py:431`）。`ix_conversation_tenant_user_agent_update_time` 包含 `update_time`（`infrastructure/models/runtime.py:17-23`），阻挡 HOT 更新，每个事件批次都产生索引写入、页分裂与 bloat。业务上“当前会话”排序已改用 `USER_MESSAGE.create_time`，不依赖 `update_time`（`application/channel_conversations.py:161-180`）。
- `run_record` 租约续租（`application/async_tools/continuation_service.py:342-366`）每 20s 更新 `lease_until/heartbeat_at/update_time`；`ix_run_record_running_lease_until` 索引了 `lease_until`（`infrastructure/models/runtime.py:399-403`），每次都是非 HOT 更新 + 索引项重写，而且 `run_record` 是包含 `input_text/channel_json` 的宽行。
- `RuntimeSnapshot` 对 `run_id` 唯一（`infrastructure/models/runtime.py:468-474`），同时已有 `content_hash` 与索引（`ix_runtime_snapshot_content_hash`）；同一 Agent/模型/技能/策略下每个新 Run 仍重复插入完整 `agent_json/model_json/skill_catalog_json/mcp_catalog_json/policy_json`。读路径又反复整行取：`execution_checkpoint.py:195-223`、`memory_job_enqueue.py:59-63`、`memory_jobs.py:127-132`、`get_run`（`application/run_service.py:1833-1855`）。
- `canonical_event` 每行有多个索引/约束（`conversation_id, seq` 唯一、`run_id, seq`、`conversation_id, create_time`、history partial、source_event_id partial、memory_consolidated partial、publication partial）及 `submission_id` 外键，写入与保留清理均有索引/WAL/FK 成本（`infrastructure/models/runtime.py:494-546`）。
- 终态事务 `_finalize_run`（`application/run_service.py:4000-4170`）包含大量串行语句：先查 Run 再 `lock_run_source` 又锁 conversation/run/continuation；`release_admission_in` 再次更新 Run、`lock_counter` 的 INSERT + SELECT FOR UPDATE + UPDATE；通知 feed 的 INSERT + SELECT FOR UPDATE + UPDATE；`_run_output_attachments` 固定 3 条查询；`enqueue_completed` 在事务内再做队列 count、整行查 Snapshot、USER_MESSAGE count、memory scope、resume events 与 INSERT；正常路径约 25+ 条 SQL。失败路径 `_finalize_failed` 连续三次 `EventWriter.append`，每次各自更新一次 `conversation.last_seq`。

#### D. 缺失索引与读放大

- `latest_summary()`（`application/context_events.py:87`）每轮 `load_history` 查询 `CONTEXT_SUMMARY`；`pending_options()`（`application/memory_resume_queries.py:42`）每次 `append_inbound` 查询 `MEMORY_RESUME_OPTIONS`。`canonical_event` 索引中没有这两个事件类型的 partial index（`infrastructure/models/runtime.py:494-533` 的 `ix_canonical_event_history` 不含它们），没有记录时会沿 `(conversation_id, seq)` 倒扫整段会话历史。
- `ModelCallLease` 只有 `(tenant_id, call_attempt_id)` 唯一与 `(tenant_id, key_resource_id) WHERE state IN ('ACTIVE','UNKNOWN')` 索引（`infrastructure/models/runtime.py:1379-1387`）；`read_workload_inflight` 按 `tenant_id + deployment_id + state='ACTIVE' + lease_until` 分组（`infrastructure/model_dispatch_store.py:313-337`），`lock_expired_active` 按 `state='ACTIVE' AND lease_until <= now` 排序（`model_capacity_store.py:579-598`），均无匹配索引；UNKNOWN 租约保留占用还会持续堆积。
- `_read_previous_exchange`（`application/context_builder.py:235-296`）使用两个相关标量子查询，按 `payload_json->>'message_id'` 过滤 `USER_MESSAGE`，该 JSONB 字段无索引；`_earlier_records`（469-507）对 gap 区间做带 `NOT id IN (...)` 的 COUNT；`load_history`（102-232）在同一 session 内串行执行归属校验、摘要、tail 翻页（每页 20 条）、material 翻页、head anchor、protected、previous exchange、artifact reference、earlier count，长会话下多次往返并读取完整 JSONB 行。
- 历史分页 `_message_page`（`application/webchat_history.py:535-568`）用一条 SQL 同快照取 total COUNT + 分页；过滤事件类型包含 `ARTIFACT_CREATED`（181 行），但 history partial index 不含该类型，planner 无法用其覆盖 total/分页；`_notification_snapshot` 按 `tenant_id, user_id, conversation_id` 聚合 max/count，现有索引前缀不含 conversation。
- `execution_checkpoint._inherit_unverified_writes`（`application/execution_checkpoint.py:135-208`）在每个 Run 构建 Executor 时扫描会话历史中的 `TOOL_CALL` 并做多组 JSONB 比较 + 相关 EXISTS，没有对应的表达式/partial index。
- `get_run` 在 Gateway 取消归属核验时也被调用（`apps/im-gateway/src/muad_im_gateway/application/webchat_service.py:367, 541`），会读完整 `RuntimeSnapshot` 与等待聚合，随后 cancel 又再读一次 Run。

#### E. Redis 当前用法与低效点

- Redis 目前主要承担 WebChat/外部断言会话缓存、通知/追尾 Pub/Sub 唤醒、取消 hint、MCP catalog 缓存等；高性能 Redis 没有承担任何高频写入的业务状态，模型控制面仍全在 PG。
- 已用 Redis 的路径也存在放大：`EventBatcher` 批提交后按每条事件 `await` 一次 `publish`（同会话 32 条事件可能串行 32 次 Redis `PUBLISH`，`application/event_batcher.py:260-267, 464-472`）；`_create_run` 在返回 202 前等待 `_wake_tail` 的 Redis RTT（`application/run_service.py:2473`）；`NotificationPublisher.publish` 串行执行 `SET` 水位 + `PUBLISH` 两条命令；取消探测按 Run 逐 key `EXISTS`；Gateway 鉴权路径每条请求先 `GET` 会话再 `EXPIRE` 续期、外部断言缓存多步串行 `GET/EXPIRE`。

#### F. 结论

代码 review 已足以确定上述四类结构性根因（8 副本重复轮询/缺索引扫描、模型控制面热行多事务、非 HOT 更新与重复大 JSONB、缺失索引读放大），不依赖生产采样才能成立；生产 `pg_stat` 仅用于验证各类占比、建立优化前后验收基线，不作为启动阻塞项。历史容量 A/B 也证明仅调池/加 PgBouncer/加 Pod 不能解决。结合本次生产配置：

- PG 8C/16G + NVMe + 主从：去掉模型控制热行写与非 HOT/重复写入后，主库锁等待、WAL、索引与 vacuum 压力下降，从库回放同步减轻；连接层 PgBouncer 暂缓。
- Redis 3 master + 3 replica（2C/4G/50GB NVMe）：控制面 key 体积很小，Lua 原子脚本按少量 key 操作即可完成模型选择/容量/租约；当前线上低流量下单 master 足以承载。`{tenant_id}` hash tag 会把同租户控制面放在同一 slot（单 master），这是 3 master 集群下需要确认的扩展边界；50GB NVMe 需用于 AOF/RDB 持久化，控制面 key 必须禁止淘汰并验证主从切换。

#### G. 头部场景专项深挖

**场景一：用户通过对话执行 Skill（Runtime Run 路径）**

1. 模型调用控制面仍是每次模型调用的固定 PG 热路径（选择/预占/结算/续租多事务），Skill 多轮工具循环会放大为多次模型调用；同时每次模型调用的 `model_invocation_audit` 是独立 session+commit，每次后续模型请求的 memory 注入刷新还会单独开 session 查 `memory_scope` 版本（`application/memory_cache.py:100`、`application/memory_queries.py:253`）。
2. Skill / workspace_shell 每次同步执行都走完整 workspace 生命周期：`_acquire_execution_workspace` / `WorkspaceStore.acquire` 一次事务（upsert workspace、`SELECT … FOR UPDATE`、更新 workspace、upsert lease、读 lease），`_ensure_quota` 再开两个 session 查 `workspace_usage` 与 `user_usage`，执行结束 `refresh_usage` 与 `release` 各一个事务（`skill_tools.py:1157-1204`、`packages/agent-core/.../sandbox/workspace_shell.py:120-190`、`infrastructure/workspace_store.py:54-220`）。一次 Skill/Shell 调用约 5 个独立 PG 事务/多语句，即使 Skill 本身没有 workspace 写入也要付。
3. 审计写入按条独立提交：一个工具回合的 `_flush_audit` 逐 call `record_tool_call`，每次独立 session+commit（`executor.py:2145-2195`、`infrastructure/audit_writer.py:150-200`）；每个模型 attempt `record_model_invocation` 独立 session+commit；平台 Skill 的外部 HTTP 尝试经 `DatabaseAttemptObserver` 每次写一条 `egress_audit` 并单独提交（`egress_execution.py:36-50`）。Skill-heavy 对话的工具/外呼越多，短事务与 checkout 越多。
4. Skill 产物登记每个文件两次 session：`SkillOutputArtifactRegistrar.register` 先 `find_registered` 查询再 `save` 插入并 commit（`attachments/output_service.py:58-112,170-190`）。
5. 对话轮次历史加载的重复读/缺索引（`latest_summary`、`pending_options`、`previous_exchange`、`load_history` 多次分页）在 Skill 多事件会话里增长更快；全局后台轮询/SSE `_tail_stop`/取消探测/`pool_pre_ping` 同样作用在对话链路上。

**场景二：设置定时任务执行（Agent Worker Scheduler + TaskExecution 路径）**

1. **Task 模型容量走跨服务 HTTP + 每次重查 PG**：Worker 的 `CapacityModelPool` 每次模型调用发 `reserve` HTTP，Runtime `TaskCapacityPort.reserve` 先开两个 session 分别查 `task.task_execution` 归属与 `control.model_deployment/credential` 冻结目标，再进 `ModelCapacityService.reserve` 的 PG 容量事务；`renew`/`settle` HTTP 各再开 session 查 `model_call_lease` 与 `task_execution` 归属，再进容量服务事务（`api/model_capacity.py:257-417`）。一次定时任务的模型调用因此比对话多出 3 次内部 HTTP、约 6–8 个 Runtime PG session/读出，且同样争抢容量热行。
2. **Agentic TaskEvent 每事件一个事务 + 锁 TaskExecution 行**：`TaskEventSink._append` 每条事件 `async with session.begin()`（`application/agentic/events.py:141-158`）；`append_events` 每次都 `SELECT TaskExecution … FOR UPDATE` 锁实体行并查 `max(seq)`（`application/task_events.py:175-285`）。一个模型回合带一个工具调用至少产生 `MODEL_CALL STARTED / ASSISTANT_TURN / TOOL_CALL prepared / TOOL_CALL completed / MODEL_CALL COMPLETED` 5 条事件 = 5 个事务 + 5 次实体行锁 + 5 次 seq 查询，并与 heartbeat/checkpoint/终态争同一 `task_execution` 行锁。
3. **Checkpoint 每回合 5 条 SQL 且锁宽行**：`TaskCheckpointStore.persist` 每次 `database_now` + `SELECT TaskExecution … FOR UPDATE` + `SELECT latest checkpoint … FOR UPDATE` + INSERT + UPDATE `TaskExecution.last_checkpoint_id`（`application/agentic/checkpoints.py:112-165`）；回合边界由 Kernel 多次触发，与心跳续租竞争同一行。
4. **Worker 心跳续租非 HOT 宽行**：`_renew_lease` 每 `task_heartbeat_sec`(默认 20s) 开事务先 `database_now`，UPDATE `TaskExecution`（`lease_until` 在 partial index `ix_task_execution_running_lease_until` 中，宽行含大 JSONB 快照），再单独 SELECT `cancel_requested/deadline_at`（`worker/service.py:1370-1415`）；每段开始/结束还有独立 `_pg_clock` session、`_reload_task` session。取消 hint 每 `task_cancel_check_sec`(2s) 逐 Task 查 Redis。
5. **Worker 4 副本重复轮询/扫描**：`main.py:345-392` 在每个 Worker Pod 运行 claim(5s)、queue_depth(5s，`sample_queue_depth` 重复执行含 JSONB `jsonb_path_exists` 与相关占槽计数的 claim 条件)、async_sweep(5s，`database_now` + 按 `update_time` 扫 `WAITING_EXTERNAL/ASYNC_OPERATION`，现有 partial index 不覆盖该排序谓词)、scheduler fire(10s，先 `_pg_clock` session 再查 due schedule)、scheduler deadline(10s，独立 `_pg_clock`)、delivery/message_outbox(5s)、results(1s)、human timeouts/retention/workspace maintenance(30s，workspace maintenance 每轮还开 2 个 session + 事务)、state gauges(10s 聚合)。空闲时也按副本数重复。
6. **共享 Workspace/产物路径**：定时任务 SKILL 与 Agentic 工具调用同样走上述 `WorkspaceStore.acquire/refresh_usage/release` 5 事务路径；产物经 `TaskArtifactClient` 每文件一次 HTTP multipart 到 Runtime 登记 artifact；`TaskExecution` 每次 occurrence 冻结完整 `execution_snapshot_json`（有 `snapshot_hash`）并随每次心跳/checkpoint/状态更新重写宽行。

**两场景共通结论**：第一优先仍是模型调用控制面（对定时任务还需一起改掉 Task 容量 API 的重复 PG 归属/目标校验路径）；第二优先是 Skill/任务执行期的短事务写放大（workspace 5 事务、TaskEvent 每事件事务、checkpoint/heartbeat 宽行、审计逐条提交）；第三优先是 Worker/Runtime 多副本轮询与缺索引扫描。三者都不需要 PgBouncer/调池。

**真实生产执行样例（2026-12-15 Run `2adbcc5a-f0ef-450b-ae0e-952ebcf238e4`，SUCCEEDED）**：

- 规模：总耗时 1966.9s（32.8 分钟）；195 次模型调用（194 次主循环 + 1 次开场摘要调用，全部 OK 无重试；模型总耗时 801.6s = 40.8% wall，P50 3.23s / P95 8.80s / max 21.73s；累计输入 18.66M tokens，稳态单次约 10 万输入 tokens）；193 次工具调用（174 次 `execute`：draft shell 94、workspace shell 78、skill 2；工具总耗时 1095.5s = 55.7% wall，P50 1.61s / P95 22.19s / max 103.7s；7 次工具 ≥60s 合计 642s）；240 次 egress HTTP（合计 66.3s，全部成功）；16 条非致命失败候选（参数错误/草稿路径/2 次 Skill 失败）。模型+工具耗时合计 1897.1s = 96.4% wall，服务事件间隔中非工作间隙约 60.1s（3.1% wall，低于该大头的模型/真实工具耗时）。
- 事件写放大：一次对话轮次产生 **1186 条 DB canonical_event 行**（导出 1171 条不含最终 15 条 `ASSISTANT_DELTA`；seq 14063–15248）；其中 99% 是每回合机器事件：`MODEL_CALL_STARTED/COMPLETED` 各 194、`ASSISTANT_TURN` 193、`TOOL_CALL_STARTED` 192、`TOOL_CALL` 193、`CONTEXT_COMPACTED` 194（占 16%+，其中 34 条为 `groups=0/bytes_saved=0` 的零变化预算审计）。低并发单 Run 逐事件 `await` 下基本每条事件一批（每批 3 个源行锁 + 取时钟 + 更新 `conversation.last_seq/update_time` + INSERT），约 **1,186 次事件批事务 / ~7,100 条 SQL**。
- 其他按代码路径的操作量：模型控制 195×3 事务 ≈ 585 事务/约 4,000 SQL（含容量热行更新）；每回合 checkpoint ≈195 事务 / ~2,000 SQL（每次 10–12 条 SQL + conversation/run/continuation 锁）；workspace/draft 生命周期：94 draft ×6（含 guard 长事务） + 78 workspace ×5 + 2 skill ×5 ≈ 964 事务 / ~1,660 SQL；审计独立单行提交 195 model + 193 tool + 240 egress = **628 事务**。合计约 **3,500+ PG 事务、15,000+ SQL** / 单个 Skill 会话。
- 最重要新发现：`execute target=draft` 的 94 次调用通过 `SqlDraftTestWorkspaceStore.guard` 在 `session.begin()` 内持 `pg_try_advisory_xact_lock` 跨越完整工具执行（包括 Console archive HTTP、workspace 生命周期与沙箱命令，单次最长 103s；94 次合计 751s ≈ 38% 总时长），等于每次 draft shell 都长期占用连接并持有事务，阻塞 vacuum horizon、放大 bloat/连接压力。必须用 Redis 租约/fencing（或短事务 claim + Console revision CAS，不跨执行持 PG 事务）替换。
- 该样例按前述优化后预计：PG 事务从 ~3,500 降到 ~800–1,000（降 ~72–78%）、SQL 从 ~15,000 降到 ~3,000–4,000（降 ~73–80%）；长期 draft 事务与容量/源行热锁消除；但模型 801.6s + 真实工具/沙箱命令 1095.5s 是绝对大头（96.4% wall），日志可归因的非模型/非工具服务开销约 70s，优化可将其压约 70–80%，单 Run 墙钟预计省约 50–80s（约 3–4%），主要收益在 PG IO/连接/并发尾部与吞吐。
- **2026-12-16 优化前单 Run 隔离栈基线实测**（`baseline/run_profile_baseline.py`，脚本化 0ms 模型 + 真实四单元链路，194 次主循环模型调用 + 1 次非工具调用 + 193 次工具调用；两次结果均 COMPLETED，运行 `64e9821e...` / `1a69aca4...`，详见 `baseline/current-baseline.md`）：
  - 墙钟 33.3–38.8s（上游/工具命令≈0，纯服务侧参考；宿主噪声约 ±5s）；事件 1,131（`CONTEXT_COMPACTED` 155、`MODEL_CALL_STARTED/COMPLETED` 各 194、`TOOL_CALL/_STARTED` 各 193），`model_invocation_audit` 195、`tool_call_audit` 193。
  - PG `xact_commit` 3,445–3,467 raw（扣 10s 空闲背景 3,305 net，验证了“~3,500 提交事务”量级）；但 `xact_rollback` 12,004–12,103、`BEGIN` 15.4–15.6k；`pg_stat_statements` calls 52.2–52.5k raw / 50.5k net，其中事务控制语句 ~30.9k、业务 SQL ~21.3k。**此前“~3,500 事务 / ~15,000 SQL”只对应提交型事务/业务 SQL 量级，真实 PG 负载还包括约 1.2 万只读回滚事务和大量 BEGIN/ROLLBACK，优化验收必须同时统计 commits、全部事务与业务 SQL。**
  - Runtime 分段：968 次 event persist 15.6–16.7s（平均 ~17ms/批，约占服务侧墙钟 47%）、194 次 checkpoint 1.4–1.6s、195 次 model call `total` 5.3–6.7s；主要语句为事件每批 5 个源读取/锁/更新（run_record/conversation/continuation FOR UPDATE、conversation UPDATE、run_submission FOR KEY SHARE 各 ~968）+ `canonical_event` INSERT 1,131 + 水位/翻页 SELECT ~1,938；模型控制 `model_call_lease` ~1,365、`model_capacity` ~975、审计 195/193；workspace 相关 ~1,678、checkpoint 196、draft advisory lock 94。
  - 该加速基线未覆盖 `deliver_artifact` 2 次与 240 次 egress 审计，且工具命令为 `true`（无长事务压力，最长事务仅 37–60ms）；其用途是后续优化同脚本 A/B 的操作量与服务侧墙钟对比，不改变线上 32.8 分钟墙钟估算（仍以模型 801.6s + 工具 1095.5s 为主导）。
  - **磁盘 / PG WAL / Redis 补采（Run 3 `b0ac0f77...`，同一 profile，wall 33.0s，详见 `baseline/current-baseline.md`）**：PG `blks_read` 258 net、`blks_hit` 1,091,730 net、`temp_bytes` 0、`blk_read_time` 0.44ms、`blk_write_time` 0；WAL `wal_bytes` 3.06MB、`wal_records` 26,127、`wal_write`/`wal_sync` 各 3,006（约 91 次/s），Run 中无 checkpoint；PG 容器 cgroup `rbytes` 9.55MB、`wbytes` 0（bind mount 写未计入 cgroup）。宿主 `iostat` disk0 空闲均值 5.36MB/s/248 tps → Run 均值 13.78MB/s/1,864 tps、峰值 76.16MB/s（整机含其它进程，本地非生产参考）。隔离 Redis 7.4 单节点配置 `appendonly=yes/appendfsync=everysec/maxmemory=0`：Run net 命令 1,059.9 条（raw 1,132），其中 `publish` 971 条（事件 SSE hint），CPU 净 66.84ms（≈0.20% 单核）、网络入 116KB/出 79KB、AOF 仅 +135B、无 RDB/AOF rewrite/驱逐/拒绝；隔离 DB 34 keys、used_memory 22.5MB；现有 EVAL/EVALSHA P99 156.7µs/91.1µs。初步判断 2C/4G Redis 对当前非模型控制面负载余量很大；优化后新增模型控制 Lua 命令需用同脚本复测命令数/CPU/AOF，且保持 key 有界 TTL、不依赖 Redis 配置变更。本地 PG 15 不支持 `pg_stat_io`，生产按版本补采；以上磁盘/Redis 为本地隔离栈基线，不能替代生产节点采样与高并发压测。

### 2.3 目标与价值

目标：用 Redis 接管高频、可重建/可回压的调度态，让 PG 只保留事实、账本、执行权与低频配置；同时消除 PG 空转扫描、重复写入与非 HOT 更新，使 PG IO 与连接占用明显下降，业务延迟与正确性不退化。

## 3. 用户与场景

- US-01 平台管理员希望降低生产 PG 的 IO、锁等待与连接压力，支撑更多用户而不先扩 PG。
- US-02 聊天用户希望模型调用、流式回复、取消与历史读取的延迟和成功率不因架构调整下降。
- US-03 研发与运维希望权威边界清晰，Redis 故障、切主、进程崩溃时有确定且可验证的行为，不需要双写或兼容分支。

## 4. 功能需求

| ID | 需求与验收 |
|---|---|
| FEAT-01 | 模型调用的实时控制面迁到 Redis：成员选择与 dispatch 计数、KEY/QUOTA_GROUP 容量与窗口、调用租约（ACTIVE/UNKNOWN/SETTLED、续租、结算、过期清扫、attempt 幂等）由同一 slot 的 Redis Lua 原子完成。模型配置、凭据与不可变调用审计仍由 PG 保存；Console 的额度组/凭据排空检查读取 Redis 活跃租约。Redis key 布局归 contracts，兼容 3 master/3 replica 的 Redis Cluster；模型控制失败时显式回压，不静默超发。 |
| FEAT-02 | 后台协调改用 Redis：维护类循环通过 Redis 租约 leader-only 执行；实时泵以事件唤醒为主、保留慢兜底；SSE 追尾停止判定不再逐订阅者周期查 PG；取消通过 Redis 提示即时触发并由每进程批量查询兜底。保留的轮询/claim/清理查询必须有匹配的 partial index，空闲时不再扫描业务表。 |
| FEAT-03 | PG 写入去放大：事件序列分配不再更新带索引的 `conversation.update_time`；Run 租约续租不再每轮重写带索引的宽表行（窄租约表或不破坏 HOT 的索引设计）；`RuntimeSnapshot` 按 `content_hash` 共享完整只读快照，读路径只选所需列；保留的模型控制/受理/终态语句合并冗余往返。 |
| FEAT-04 | PG 读取去放大与基础项：移除三服务每次连接 checkout 的 `pool_pre_ping` 额外查询（保留连接失效恢复验证）；补齐摘要/恢复选项/保留清理/迟到结果/记忆过期等缺失的 partial index；消除历史加载、追尾、`get_run` 的重复整行/全文读取。 |
| FEAT-05 | 直接升级：排空旧在途模型调用后切换，删除 PG 的模型实时控制表与旧实现，不保留双写/双读/兼容层；同步更新 Runtime、Console、测试与 Spec。上线前具备回滚到上一版本镜像与数据库备份的明确步骤；旧完成审计保留，新控制面从空状态启动。 |

## 5. 非功能需求

- NFR-PERF-01 相同硬件、数据与并发下，400/600/800 容量阶梯及真实对话场景的关键延迟（受理、首字、取消、历史读取）与成功率不劣化；以 `pg_stat_statements`、`db_statements_total`、`pg_stat_activity`、WAL/`blks_read`/`seq_scan` 与 Redis 延迟/吞吐对比证明 PG IO 下降。Redis 控制面的额外延迟不能成为首字瓶颈。性能对比按目标场景标定：单次 Skill 执行按 50 次模型调用 + 50 次工具调用估算 PG 事务/SQL/行锁/提交与 Redis 操作，并分别测量单任务与并发下的服务侧固定开销、端到端时长与资源占用。
- NFR-REL-01 Redis 真实主从/集群故障、切主、不可用与数据重建下：不超发容量、不重复结算/计数、不产生丢失或乱序的 canonical 事实；进程崩溃后过期租约按既有 UNKNOWN 语义保留占用；Redis fail-closed 的错误对用户可重试且有界。PG 仍是 Run 执行权、Run 准入、canonical 事件与审计的权威。
- NFR-ARCH-01 Redis 只承载高频调度/提示/可重建状态，不承载需要与 PG 事务原子提交的事实；所有 Redis key 布局集中在 contracts 并满足既有集群 hash tag 与客户端规范，禁止双写、补偿回退与兼容读取。配置读取保持实时语义（停用/轮换不产生陈旧窗口），模型审计不丢失。

## 6. 范围与边界

权限与持久化边界（Redis 不是“只是缓存”，也不是“最终数据搬去 Redis”）：

- **PG 唯一权威/最终数据**：模型与额度配置、Agent/快照、Run/会话状态与输入、提交与幂等记录、interrupt/continuation/checkpoint、ToolOperation 与结果收件箱、canonical_event（用户消息、助手消息、工具事件、终态与历史重放）、通知/投递、artifact、memory、所有审计（含 `model_invocation_audit`、工具/出站审计）等。用户可见结果与崩溃后恢复所需事实永远先在 PG 提交，Redis 不作为它们的缓存或唯一存储。
- **Redis 唯一实时控制态（非缓存、不是 PG 的副本）**：模型调用的实时 dispatch 计数、KEY/QUOTA_GROUP 在飞与窗口计数、调用租约的当前状态/TTL/续租/结算/attempt 幂等、活跃/UNKNOWN 集合（供 Console 排空检查）；以及 leader 租约、唤醒/取消提示、会话缓存等。PG 不再保存 `model_capacity` / `model_dispatch_state` / `model_call_lease` 副本，因此不能“回源 PG”重建当前在飞状态；它必须依靠 Redis 集群复制与持久化（AOF）、禁止淘汰并在不可用时 fail-closed，这是设计明确的运行态存储，不是可穿透缓存。
- **模型调用结果与用量不丢**：每次调用的不可变审计（及必要的结算结果/用量记录）仍写 PG；即使 Redis 故障只影响当前控制态的可达性，历史调用结果、用量与业务数据仍可从 PG 追溯。若业务需要把每次结算/释放也作为持久账本审计，另行在 PG 增加不可变结算记录（批量/异步写入），不把最终账本留在 Redis。
- **最终对话内容与运行审计的查询路径不变，仍全部查 PG**：对话历史/SSE 重放读 `runtime.canonical_event`、`runtime.conversation`、`runtime.artifact`；Run 观测与审计读 `runtime.run_record`、`runtime.runtime_snapshot`、`runtime.run_submission`、`runtime.canonical_event`、`runtime.model_invocation_audit`、`runtime.tool_call_audit`、`runtime.egress_audit` 等 PG 表。Redis 只替换模型调用的实时控制态（`model_capacity/model_dispatch_state/model_call_lease` 三张 live 表）及协调提示；Console 的额度组/凭据排空检查查 Redis 租约集合，但调用历史、用量与审计查询仍查 PG。后续即使评估 Redis Stream 承载实时增量，终态/快照/审计与历史仍以 PG 为唯一查询源，且该事项不在本需求范围。

覆盖：模型调用实时控制面（选择/容量/租约/结算/排空）、后台循环 leader 与事件唤醒、SSE/取消探测、PG 的 HOT/索引/快照/预检查询优化、直接升级与 Spec/Console/测试同步。

排除：PgBouncer 与连接池缩容（暂缓）；Run/Task 执行权与准入计数迁出 PG；canonical 事件改为 Redis 持久化或 Redis Stream 实时流（若事件 WAL 仍需处理，另立需求）；UI 改版；新渠道/新业务能力。

## 7. 依赖与风险

依赖生产 Redis 集群具备集群模式与主从复制能力；Redis 故障/切主/控制态丢失期间模型调用 fail-closed。**不要求修改中台 Redis 服务端配置**：Lua 使用标准内置 `EVAL/EVALSHA`，不引入模块/自定义参数；所有脚本操作只访问同一 hash slot 的 key（`{tenant_id}` hash tag），无需改集群配置。现有平台凭证 Redis 会话已在生产使用 `EVAL`（`packages/platform-sdk/src/muad_platform_sdk/session/redis_manager.py` 的 `_TOUCH` / `_PUBLISH` / `_RELEASE` Lua 脚本），说明现有账号已具备脚本执行权限，无需新增权限或配置项。中台 Redis 若无法调整淘汰/持久化策略，则方案按“控制态可被淘汰/丢失”设计：控制 key 保持极小体积与有界 TTL，服务检测到控制态缺失时 fail-closed 并经过一个租约 TTL 冷却后重建，避免丢失后超发；若平台已提供复制/AOF 则更稳，但不作为改配置的前提。当前 `{tenant_id}` 单 slot 会把同一租户模型控制集中到一个 master，需在设计中确认低流量/多租户下容量与扩展边界。直接升级需短暂维护窗口，旧在途 Run 先排空；需验证旧表删除后的 Console/容量验收与回滚步骤。Snapshot 共享后需保证保留清理不会删除仍被 Run 引用的行。

Redis 容量评估（3 master + 3 replica，2C/4G/50GB NVMe）：模型控制每次调用约 2–3 次短 Lua 脚本（选成员+计数+容量预占、续租约 20s 一次、结算一次），按 600 用户每分钟 6–8 轮估算约几十次模型调用/秒、总 Redis 操作量在数百次/秒量级，远低于单 2C master 的吞吐；控制面 key 只保存容量计数、dispatch 计数、短 TTL attempt 租约与活跃集合，内存为 MB 级以下（attempt key 需有界 TTL，UNKNOWN 需有界清理/人工核对，避免无界增长）。50GB NVMe 对复制/AOF 足够；`{tenant_id}` hash tag 使单租户控制面落在同一 master（单 slot），当前低流量和单/少租户下足够；若后续多租户或控制面 QPS 上升，再按租户/模型拆分 key 布局。3 副本部署可容忍单 master 故障切主，切主窗口模型调用 fail-closed。

## 8. Existing Spec Constraints

| Spec/Rule | 约束及验收 | 状态 |
|---|---|---|
| model/harness-model | 现要求容量判定只在 `ModelCapacityService`（PG 固定锁序）、PG 租约为权威；需改为 Redis 实时控制面 + PG 配置/审计 | 待 Spec Delta |
| time/harness-time#RULE-002 | Run/Task 租约使用 PG 时间；模型调用实时租约/窗口改用 Redis 服务端时间，需明确边界 | 待 Spec Delta |
| arch/harness-arch | 需补充 Redis 控制面边界、后台循环 leader/事件唤醒与容量口径 | 待 Spec Delta |
| persistence/harness-data | 需补充 partial index、模型 live 表下线、快照共享约束 | 待 Spec Delta |
| snapshot/harness-snapshot#RULE-snapshot-001 | 快照冻结内容仍完整保存，只允许按 `content_hash` 共享只读行，不能用 hash 替代内容 | 待 Spec Delta |
| test/harness-test#RULE-test-001 | 真实 PG/Redis/HTTP 验证模型控制、故障与容量；容量验收断言从 PG 表迁到 Redis/指标 | 待 Spec Delta |
